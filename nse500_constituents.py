"""
NSE 500 Daily Index Constituents Builder
=========================================
Reconstructs daily Nifty 500 membership from Aug 1998 to Mar 2022.

Data sources:
    1. IndexInclExcl.xls (NSE Archives) — add/remove events, Aug 1998 – Sep 2020
    2. Monthly weightage ZIPs (niftyindices.com) — snapshots, Apr 2013 – Mar 2022
    3. EQUITY_L.csv (NSE Archives) — all listed equities (SYMBOL, NAME, ISIN)
    4. delisted.csv + delisted.xlsx (NSE Archives) — delisted equities
    5. ind_nifty500list.csv (niftyindices.com) — current N500 constituents
    6. NSDL ISIN master (captn3m0/india-isin-data) — all Indian ISINs

Resolution strategy:
    Build a symbol registry from all reference sources, then use NSDL ISIN
    master as a bridge to resolve corporate renames (old name → ISIN → new
    symbol in EQUITY_L). Daily membership tracks symbols, not names.

Symbol-time assumption:
    The output uses CURRENT NSE symbols retroactively for the entire history.
    A company that traded as SYMBOL_A before a rename will appear as SYMBOL_B
    (its current symbol) for all dates including pre-rename. This matches the
    convention used by Yahoo Finance and most Indian price databases. If your
    price data uses point-in-time symbols, you will need the ISIN column from
    the symbol map to join correctly across rename boundaries.

Output:
    nse500_daily_constituents.csv — dates as rows, NSE symbols as columns, 1/0
    nse500_symbol_map.csv — isin, nse_symbol, yahoo_ticker, company_name, status

Usage:
    pip install -r requirements.txt
    python nse500_constituents.py
    python nse500_constituents.py --force-refresh   # re-download all reference data
"""

import argparse
import calendar
import io
import os
import re
import warnings
import zipfile

import numpy as np
import pandas as pd
import pandas_market_calendars as mcal
import pdfplumber
import requests
from tqdm import tqdm

warnings.filterwarnings("ignore")

MIN_SNAPSHOT_SIZE = 450  # reject snapshots with fewer members (likely parse failure)

# ── Configuration ────────────────────────────────────────────────────────────

DATA_DIR = os.path.join("data", "raw")
OUTPUT_DIR = os.path.join("data", "output")
OUTPUT_CSV = os.path.join(OUTPUT_DIR, "nse500_daily_constituents.csv")
SYMBOL_MAP_CSV = os.path.join(OUTPUT_DIR, "nse500_symbol_map.csv")
MANUAL_MAP_FILE = os.path.join(DATA_DIR, "name_to_symbol.csv")

INCL_EXCL_URL = "https://archives.nseindia.com/content/indices/IndexInclExcl.xls"
INCL_EXCL_FILE = os.path.join(DATA_DIR, "IndexInclExcl.xls")

EQUITY_L_URL = "https://archives.nseindia.com/content/equities/EQUITY_L.csv"
EQUITY_L_FILE = os.path.join(DATA_DIR, "EQUITY_L.csv")

DELISTED_URL = "https://archives.nseindia.com/content/equities/delisted.csv"
DELISTED_FILE = os.path.join(DATA_DIR, "delisted.csv")

CURRENT_N500_URL = "https://www.niftyindices.com/IndexConstituent/ind_nifty500list.csv"
CURRENT_N500_FILE = os.path.join(DATA_DIR, "ind_nifty500list.csv")

DELISTED_XLSX_URL = "https://archives.nseindia.com/content/equities/delisted.xlsx"
DELISTED_XLSX_FILE = os.path.join(DATA_DIR, "delisted.xlsx")

ISIN_MASTER_URL = (
    "https://raw.githubusercontent.com/captn3m0/india-isin-data/main/ISIN.csv"
)
ISIN_MASTER_FILE = os.path.join(DATA_DIR, "isin_master.csv")

WEIGHTAGE_URL_TEMPLATE = (
    "https://www.niftyindices.com/Indices_-_Market_Capitalisation_and_Weightage/"
    "indices_data{month_year}.zip"
)

HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}


# ── Name normalization ───────────────────────────────────────────────────────


def normalize_name(name: str) -> str:
    """Normalize company name for lookup matching.

    Steps:
        1. Collapse whitespace/newlines, lowercase, strip periods
        2. Strip event-log annotation suffixes (-sus, -delisted, -merged, etc.)
        3. Normalize common abbreviations: limited->ltd, company->co, etc.
    Used only as a lookup key, not for display.
    """
    s = re.sub(r"\s+", " ", name).strip().lower()
    s = s.replace(".", "")
    # Strip event-log annotation suffixes (editorial, not part of company name)
    s = re.sub(
        r"\s*[-–]\s*(?:sus|suspended|delisted|merged|merge|merger|old|erstwhile|arrangement)\s*$",
        "",
        s,
    )
    s = re.sub(r"\s*\((?:old|erstwhile)\)\s*$", "", s)
    s = re.sub(r"\blimited\b", "ltd", s)
    s = re.sub(r"\bcompany\b", "co", s)
    s = re.sub(r"\bindustries\b", "inds", s)
    s = re.sub(r"\bcorporation\b", "corp", s)
    s = re.sub(r"\binternational\b", "intl", s)
    s = re.sub(r"\bprivate\b", "pvt", s)
    s = re.sub(r"\s*\(india\)\s*", " ", s)
    s = re.sub(r"\band\b", "&", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


# ── Download helpers ─────────────────────────────────────────────────────────


def _download_file(url, filepath, description, force=False):
    """Download a file if not already cached (or if force=True)."""
    if os.path.exists(filepath) and not force:
        print(f"  [cached] {filepath}")
        return
    label = "Re-downloading" if force else "Downloading"
    print(f"  {label} {description} ...")
    resp = requests.get(url, headers=HTTP_HEADERS, timeout=60)
    resp.raise_for_status()
    with open(filepath, "wb") as f:
        f.write(resp.content)
    print(f"  Saved to {filepath}")


def _find_column(columns, *keywords):
    """Find first column whose lowercased name contains all keywords."""
    for c in columns:
        cl = str(c).lower()
        if all(kw in cl for kw in keywords):
            return c
    return None


# ── Source downloads ─────────────────────────────────────────────────────────


def download_events_file(force=False):
    """Download IndexInclExcl.xls from NSE archives (if not already cached)."""
    _download_file(INCL_EXCL_URL, INCL_EXCL_FILE, "IndexInclExcl.xls", force=force)


def download_equity_l(force=False):
    """Download and parse EQUITY_L.csv (all listed equities).

    Returns DataFrame with columns stripped of whitespace.
    """
    _download_file(EQUITY_L_URL, EQUITY_L_FILE, "EQUITY_L.csv", force=force)
    df = pd.read_csv(EQUITY_L_FILE)
    df.columns = df.columns.str.strip()
    print(f"  EQUITY_L: {len(df)} rows")
    return df


def download_delisted(force=False):
    """Download and parse delisted.csv (delisted equities).

    Returns DataFrame with columns stripped of whitespace.
    """
    _download_file(DELISTED_URL, DELISTED_FILE, "delisted.csv", force=force)
    df = pd.read_csv(DELISTED_FILE, encoding="latin-1")
    df.columns = df.columns.str.strip()
    print(f"  Delisted: {len(df)} rows")
    return df


def download_current_snapshot(force=False):
    """Download current Nifty 500 constituent list.

    Returns:
        (symbols, name_to_symbol, symbol_to_isin) where:
        - symbols: set of current N500 NSE symbols
        - name_to_symbol: {normalized_name: symbol} for registry
        - symbol_to_isin: {symbol: isin} from ISIN Code column
    """
    _download_file(CURRENT_N500_URL, CURRENT_N500_FILE, "ind_nifty500list.csv", force=force)
    df = pd.read_csv(CURRENT_N500_FILE)
    df.columns = df.columns.str.strip()

    sym_col = _find_column(df.columns, "symbol")
    name_col = _find_column(df.columns, "company", "name")
    isin_col = _find_column(df.columns, "isin")

    symbols = set()
    name_to_symbol = {}
    symbol_to_isin = {}
    for _, row in df.iterrows():
        sym = str(row[sym_col]).strip() if pd.notna(row.get(sym_col)) else ""
        name = str(row[name_col]).strip() if name_col and pd.notna(row.get(name_col)) else ""
        isin = str(row[isin_col]).strip() if isin_col and pd.notna(row.get(isin_col)) else ""
        if sym and sym != "nan":
            symbols.add(sym)
            if name and name != "nan":
                name_to_symbol[normalize_name(name)] = sym
            if isin and isin != "nan":
                symbol_to_isin[sym] = isin

    print(f"  Current N500: {len(symbols)} symbols, {len(symbol_to_isin)} ISINs")
    return symbols, name_to_symbol, symbol_to_isin


def download_delisted_xlsx(force=False):
    """Download delisted.xlsx from NSE archives (more entries than delisted.csv).

    Returns DataFrame or None if download/parse fails.
    """
    try:
        _download_file(DELISTED_XLSX_URL, DELISTED_XLSX_FILE, "delisted.xlsx", force=force)
        df = pd.read_excel(DELISTED_XLSX_FILE, engine="openpyxl")
        df.columns = df.columns.str.strip()
        print(f"  Delisted XLSX: {len(df)} rows")
        return df
    except Exception as e:
        print(f"  [warn] delisted.xlsx unavailable: {e}")
        return None


def download_isin_master(force=False):
    """Download NSDL ISIN master from captn3m0/india-isin-data.

    Filters to equity shares only (Type == "EQUITY SHARES").

    Returns:
        DataFrame with columns: ISIN, Description, Issuer, Type, Status
    """
    _download_file(ISIN_MASTER_URL, ISIN_MASTER_FILE, "NSDL ISIN master (~10MB)", force=force)
    df = pd.read_csv(ISIN_MASTER_FILE)
    df.columns = df.columns.str.strip()
    total = len(df)
    df = df[df["Type"].str.strip() == "EQUITY SHARES"].copy()
    print(f"  ISIN master: {len(df)} equity rows (from {total} total)")
    return df


# ── Event parsing ────────────────────────────────────────────────────────────


def parse_events():
    """Parse Nifty 500 add/remove events from IndexInclExcl.xls.

    Returns:
        DataFrame with columns [security, action, date], sorted by date.
        security = raw company name (not yet resolved to symbol).
    """
    print("  Parsing IndexInclExcl.xls ...")
    xls = pd.ExcelFile(INCL_EXCL_FILE, engine="xlrd")

    sheet = None
    for name in xls.sheet_names:
        if "500" in name:
            sheet = name
            break
    if sheet is None:
        raise ValueError(f"No Nifty 500 sheet found. Sheets: {xls.sheet_names}")

    df = pd.read_excel(xls, sheet_name=sheet)
    print(f"  Sheet '{sheet}' — {len(df)} rows, columns: {list(df.columns)}")

    events = []
    for _, row in df.iterrows():
        name = str(row["Scrip Name"]).strip()
        if not name or name == "nan":
            continue

        desc = str(row["Description"]).lower()
        if "incl" in desc:
            action = "add"
        elif "excl" in desc:
            action = "remove"
        else:
            continue

        date = pd.to_datetime(row["Event Date"], dayfirst=True)
        events.append({"security": name, "action": action, "date": date})

    events_df = pd.DataFrame(events).sort_values("date").reset_index(drop=True)

    adds = (events_df["action"] == "add").sum()
    removes = (events_df["action"] == "remove").sum()
    print(f"  {len(events_df)} events ({adds} adds, {removes} removes)")
    print(f"  Range: {events_df['date'].min().date()} to {events_df['date'].max().date()}")
    return events_df


# ── Snapshot parsing ─────────────────────────────────────────────────────────


_PDF_GARBAGE_WORDS = frozenset({
    "pdf", "page", "total", "nifty", "index", "date", "symbol", "security",
    "industry", "close", "price", "weightage", "mcap", "sr", "no", "name",
    "market", "capitalisation", "cap", "source", "disclaimer", "note",
})


def _parse_pdf_snapshot(pdf_bytes):
    """Extract symbols, name->symbol mapping, and effective date from a PDF.

    PDF table layout (repeats per page):
        Symbol | Security Name | Industry | Close Price | Mcap | Weightage

    Returns:
        (symbols, name_to_symbol, effective_date) where:
        - symbols: set of NSE symbols from the Symbol column
        - name_to_symbol: {normalized_name: symbol} for registry building
        - effective_date: Timestamp extracted from PDF text, or None
    """
    symbols = set()
    name_to_symbol = {}
    effective_date = None

    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        # Extract effective date from first page text
        if pdf.pages:
            first_text = pdf.pages[0].extract_text() or ""
            # Match patterns like "January 31, 2020" or "31 January 2020"
            # or "December 31, 2018" etc.
            m = re.search(
                r"(\b(?:January|February|March|April|May|June|July|August|"
                r"September|October|November|December)\s+\d{1,2},?\s+\d{4}\b)",
                first_text,
            )
            if m:
                try:
                    effective_date = pd.to_datetime(m.group(1).replace(",", ""))
                except Exception:
                    pass
            if effective_date is None:
                m = re.search(
                    r"(\b\d{1,2}\s+(?:January|February|March|April|May|June|July|"
                    r"August|September|October|November|December)\s+\d{4}\b)",
                    first_text,
                )
                if m:
                    try:
                        effective_date = pd.to_datetime(m.group(1))
                    except Exception:
                        pass

        for page in pdf.pages:
            for table in page.extract_tables():
                if not table:
                    continue
                header = [str(h).lower().strip() if h else "" for h in table[0]]

                # Find Symbol column (avoid "security name" which also contains "sym" sometimes)
                sym_idx = None
                for i, h in enumerate(header):
                    if h == "symbol" or (h.startswith("symbol") and "name" not in h):
                        sym_idx = i
                        break
                if sym_idx is None:
                    sym_idx = 0

                # Find Security Name column
                name_idx = None
                for i, h in enumerate(header):
                    if "security" in h and "name" in h:
                        name_idx = i
                        break
                if name_idx is None:
                    name_idx = 1

                for row in table[1:]:
                    if not row or len(row) <= max(sym_idx, name_idx):
                        continue

                    sym_val = row[sym_idx]
                    name_val = row[name_idx]

                    if sym_val:
                        sym = str(sym_val).strip()
                        # Filter out header repeats, numeric values, and PDF garbage
                        if (
                            sym
                            and sym.lower() != "symbol"
                            and sym.lower() not in _PDF_GARBAGE_WORDS
                            and not sym.replace(".", "").replace(",", "").isdigit()
                            and len(sym) <= 20
                        ):
                            symbols.add(sym)
                            if name_val:
                                name = str(name_val).strip()
                                if name and name.lower() != "security name":
                                    name_to_symbol[normalize_name(name)] = sym

    return symbols, name_to_symbol, effective_date


def _parse_tabular_snapshot(file_bytes, filename):
    """Extract symbols, name->symbol mapping, and effective date from CSV/Excel.

    Returns:
        (symbols, name_to_symbol, effective_date)
    """
    if filename.lower().endswith(".csv"):
        df = pd.read_csv(io.BytesIO(file_bytes))
    else:
        df = pd.read_excel(io.BytesIO(file_bytes))

    symbols = set()
    name_to_symbol = {}
    effective_date = None

    # Extract effective date from a Date column if present
    date_col = _find_column(df.columns, "date")
    if date_col is not None:
        dates = df[date_col].dropna()
        if len(dates) > 0:
            try:
                effective_date = pd.to_datetime(dates.iloc[0], dayfirst=True)
            except Exception:
                pass

    sym_col = _find_column(df.columns, "symbol")
    name_col = _find_column(df.columns, "security", "name")
    if name_col is None:
        name_col = _find_column(df.columns, "company", "name")

    if sym_col:
        syms = df[sym_col].dropna().astype(str).str.strip()
        symbols = set(syms[syms != ""]) - {"nan"}

    if sym_col and name_col:
        for _, row in df.iterrows():
            sym = str(row[sym_col]).strip() if pd.notna(row[sym_col]) else ""
            name = str(row[name_col]).strip() if pd.notna(row[name_col]) else ""
            if sym and sym != "nan" and name and name != "nan":
                name_to_symbol[normalize_name(name)] = sym
    elif name_col and not sym_col:
        # No symbol column — return names in symbols set (need resolution later)
        names = set(df[name_col].dropna().astype(str).str.strip())
        names -= {"", "nan"}
        symbols = names

    return symbols, name_to_symbol, effective_date


def _month_keys(start=(2013, 4), end=(2022, 3)):
    """Generate URL month keys: 'Apr2013', 'May2013', ..., 'Mar2022'."""
    keys = []
    y, m = start
    while (y, m) <= end:
        keys.append(f"{calendar.month_abbr[m]}{y}")
        m += 1
        if m > 12:
            m, y = 1, y + 1
    return keys


def _last_day_of_month(year, month):
    """Return a Timestamp for the last calendar day of the given month."""
    _, last_day = calendar.monthrange(year, month)
    return pd.Timestamp(year, month, last_day)


def download_snapshots():
    """Download monthly weightage ZIPs and extract Nifty 500 constituents.

    Snapshot date logic:
        Each ZIP contains data as of the LAST TRADING DAY of the labeled month.
        "Apr2013" → data as of ~April 30, 2013, not April 1.
        If the file contains an explicit date, we use that. Otherwise we
        default to the last calendar day of the labeled month (which gets
        rolled to the nearest trading day during reconstruction).

    Returns:
        dict mapping Timestamp (effective date) -> (symbols, name_to_symbol)
    """
    snapshots = {}
    month_keys = _month_keys()
    print(f"  Downloading {len(month_keys)} monthly weightage ZIPs ...")

    skipped_small = 0
    for mk in tqdm(month_keys, desc="  Downloading"):
        url = WEIGHTAGE_URL_TEMPLATE.format(month_year=mk)
        try:
            resp = requests.get(url, headers=HTTP_HEADERS, timeout=20)
            if resp.status_code != 200:
                continue
            if "html" in resp.headers.get("Content-Type", ""):
                continue

            with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
                target = None
                for fname in zf.namelist():
                    fl = fname.lower()
                    if "500" in fl and (
                        fl.endswith(".pdf")
                        or fl.endswith(".csv")
                        or fl.endswith(".xlsx")
                        or fl.endswith(".xls")
                    ):
                        target = fname
                        break
                if target is None:
                    continue

                file_bytes = zf.read(target)

                if target.lower().endswith(".pdf"):
                    syms, name_map, eff_date = _parse_pdf_snapshot(file_bytes)
                else:
                    syms, name_map, eff_date = _parse_tabular_snapshot(file_bytes, target)

                if len(syms) < MIN_SNAPSHOT_SIZE:
                    tqdm.write(
                        f"  [SKIP] {mk}: only {len(syms)} members "
                        f"(< {MIN_SNAPSHOT_SIZE}), likely parse failure"
                    )
                    skipped_small += 1
                    continue

                if syms:
                    month_num = list(calendar.month_abbr).index(mk[:3])
                    year_num = int(mk[3:])
                    # Use extracted date if available, else last day of month
                    if eff_date is None:
                        snap_date = _last_day_of_month(year_num, month_num)
                    else:
                        snap_date = eff_date
                    snapshots[snap_date] = (syms, name_map)
                    tqdm.write(f"  {mk}: {len(syms)} members, date={snap_date.date()}")

        except Exception as e:
            tqdm.write(f"  [warn] {mk}: {e}")
            continue

    print(f"  Parsed {len(snapshots)} / {len(month_keys)} snapshots")
    if skipped_small:
        print(f"  Skipped {skipped_small} snapshots with < {MIN_SNAPSHOT_SIZE} members")
    return snapshots


# ── Symbol resolution ────────────────────────────────────────────────────────


def build_symbol_registry(
    equity_l_df, delisted_df, snapshot_maps, current_map, delisted_xlsx_df=None
):
    """Build normalized_name -> symbol registry from all sources.

    Layer order (later overwrites earlier for same normalized name):
        1. delisted.csv + delisted.xlsx (lowest — many are stale/renamed)
        2. EQUITY_L.csv (current listings)
        3. All snapshot name->symbol maps (direct observation)
        4. Current N500 list (most current automated source)
        5. Manual overrides (highest — user corrections always win)

    Returns:
        (registry, isin_map, symbol_to_name, delisted_symbols)
    """
    registry = {}
    isin_map = {}  # symbol -> isin
    symbol_to_name = {}  # symbol -> display company name
    delisted_symbols = set()  # track all delisted symbols

    # 1. Delisted companies (lowest priority)
    for df_label, df in [("CSV", delisted_df), ("XLSX", delisted_xlsx_df)]:
        if df is None:
            continue
        sym_col = _find_column(df.columns, "symbol")
        name_col = _find_column(df.columns, "company") or _find_column(
            df.columns, "name"
        )
        if sym_col and name_col:
            for _, row in df.iterrows():
                sym = str(row[sym_col]).strip() if pd.notna(row[sym_col]) else ""
                name = str(row[name_col]).strip() if pd.notna(row[name_col]) else ""
                if sym and name and sym != "nan" and name != "nan":
                    registry[normalize_name(name)] = sym
                    symbol_to_name[sym] = name
                    delisted_symbols.add(sym)
    print(f"  Delisted: {len(registry)} entries")

    # 2. EQUITY_L (currently listed)
    before = len(registry)
    sym_col = _find_column(equity_l_df.columns, "symbol")
    name_col = _find_column(equity_l_df.columns, "name")
    isin_col = _find_column(equity_l_df.columns, "isin")

    if sym_col and name_col:
        for _, row in equity_l_df.iterrows():
            sym = str(row[sym_col]).strip() if pd.notna(row[sym_col]) else ""
            name = str(row[name_col]).strip() if pd.notna(row[name_col]) else ""
            if sym and name and sym != "nan" and name != "nan":
                registry[normalize_name(name)] = sym
                symbol_to_name[sym] = name
                if isin_col and pd.notna(row[isin_col]):
                    isin_map[sym] = str(row[isin_col]).strip()
    print(f"  EQUITY_L: +{len(registry) - before} entries (total {len(registry)})")

    # 3. Snapshot name->symbol maps
    before = len(registry)
    for snap_date in sorted(snapshot_maps.keys()):
        _, name_map = snapshot_maps[snap_date]
        for norm_name, sym in name_map.items():
            registry[norm_name] = sym
            if sym not in symbol_to_name:
                symbol_to_name[sym] = norm_name
    print(f"  Snapshots: +{len(registry) - before} entries (total {len(registry)})")

    # 4. Current N500 list
    before = len(registry)
    for norm_name, sym in current_map.items():
        registry[norm_name] = sym
    print(f"  Current N500: +{len(registry) - before} entries (total {len(registry)})")

    # 5. Manual overrides (highest priority — user corrections always win)
    if os.path.exists(MANUAL_MAP_FILE):
        try:
            manual = pd.read_csv(MANUAL_MAP_FILE)
            if len(manual) > 0:
                n_overrides = 0
                for _, row in manual.iterrows():
                    name = str(row.iloc[0]).strip()
                    sym = str(row.iloc[1]).strip()
                    if name and sym and name != "nan" and sym != "nan":
                        registry[normalize_name(name)] = sym
                        n_overrides += 1
                print(f"  Manual overrides: {n_overrides} entries (total {len(registry)})")
        except pd.errors.EmptyDataError:
            pass

    return registry, isin_map, symbol_to_name, delisted_symbols


def isin_bridge_resolve(
    unresolved_names, registry, isin_master_df, equity_l_df, isin_map, symbol_to_name
):
    """Resolve unresolved names via NSDL ISIN master → EQUITY_L cross-reference.

    Resolution chain:
        unresolved name → normalize → match NSDL Issuer → ISIN
                                                           ↓
        EQUITY_L has same ISIN under (possibly different) name → symbol

    This catches corporate renames where the ISIN survived.

    Args:
        unresolved_names: set of normalized names not yet in registry.
        registry: {normalized_name: symbol} — mutated in-place.
        isin_master_df: NSDL ISIN data (equity rows only).
        equity_l_df: EQUITY_L DataFrame with SYMBOL, ISIN columns.
        isin_map: {symbol: isin} — mutated in-place.
        symbol_to_name: {symbol: display_name} — mutated in-place.

    Returns:
        Number of newly resolved names.
    """
    # Build {normalized_issuer: isin} from NSDL master
    issuer_to_isin = {}
    for _, row in isin_master_df.iterrows():
        issuer = str(row["Issuer"]).strip() if pd.notna(row["Issuer"]) else ""
        isin = str(row["ISIN"]).strip() if pd.notna(row["ISIN"]) else ""
        if issuer and isin:
            norm = normalize_name(issuer)
            # Prefer active ISINs, but keep any as fallback
            status = str(row.get("Status", "")).strip().upper()
            if norm not in issuer_to_isin or status == "ACTIVE":
                issuer_to_isin[norm] = isin

    # Build {isin: symbol} reverse lookup from EQUITY_L
    isin_to_symbol = {}
    sym_col = _find_column(equity_l_df.columns, "symbol")
    isin_col = _find_column(equity_l_df.columns, "isin")
    if sym_col and isin_col:
        for _, row in equity_l_df.iterrows():
            sym = str(row[sym_col]).strip() if pd.notna(row[sym_col]) else ""
            isin_val = str(row[isin_col]).strip() if pd.notna(row[isin_col]) else ""
            if sym and isin_val and sym != "nan" and isin_val != "nan":
                isin_to_symbol[isin_val] = sym

    # Resolve: unresolved name → NSDL issuer → ISIN → EQUITY_L symbol
    n_resolved = 0
    for norm_name in list(unresolved_names):
        isin = issuer_to_isin.get(norm_name)
        if not isin:
            continue
        sym = isin_to_symbol.get(isin)
        if not sym:
            continue
        registry[norm_name] = sym
        isin_map[sym] = isin
        if sym not in symbol_to_name:
            symbol_to_name[sym] = norm_name
        n_resolved += 1

    print(f"  ISIN bridge: resolved {n_resolved}/{len(unresolved_names)} names")
    return n_resolved


def resolve_events(events_df, registry):
    """Resolve event-log company names to NSE symbols.

    Returns:
        DataFrame with columns [symbol, action, date].
        Unresolved names get '_NAME:normalized_name' prefix.
    """
    resolved = []
    unresolved_names = set()

    for _, row in events_df.iterrows():
        norm = normalize_name(row["security"])
        sym = registry.get(norm)
        if sym is None:
            sym = f"_NAME:{norm}"
            unresolved_names.add(norm)
        resolved.append({"symbol": sym, "action": row["action"], "date": row["date"]})

    result = pd.DataFrame(resolved)

    total = len(events_df["security"].apply(normalize_name).unique())
    resolved_count = total - len(unresolved_names)
    print(f"  Resolved {resolved_count}/{total} unique event names to symbols")
    if unresolved_names:
        print(f"  Unresolved: {len(unresolved_names)} names (prefixed _NAME:)")

    return result, unresolved_names


def resolve_snapshot_symbols(raw_snapshots, registry):
    """Resolve snapshot constituent sets to symbols.

    For snapshots that already have NSE symbols (from the Symbol column),
    those pass through directly. For snapshots with company names (from
    fallback to Security Name), names are resolved via the registry.

    Returns:
        dict {Timestamp: set_of_symbols}
    """
    known_symbols = set(registry.values())
    resolved = {}

    for snap_date, (raw_syms, _) in raw_snapshots.items():
        syms = set()
        for s in raw_syms:
            if s in known_symbols:
                syms.add(s)
            else:
                norm = normalize_name(s)
                if norm in registry:
                    syms.add(registry[norm])
                elif (
                    s.isupper()
                    and " " not in s
                    and len(s) <= 20
                    and len(s) >= 2
                    and s.lower() not in _PDF_GARBAGE_WORDS
                    and not s.replace(".", "").replace(",", "").isdigit()
                ):
                    # Looks like a valid symbol not in our reference set
                    syms.add(s)
                else:
                    syms.add(f"_NAME:{norm}")
        resolved[snap_date] = syms

    return resolved


# ── Trading calendar ─────────────────────────────────────────────────────────


def get_nse_trading_days(start, end):
    """Get NSE trading days using pandas_market_calendars."""
    nse = mcal.get_calendar("NSE")
    schedule = nse.schedule(start_date=start, end_date=end)
    trading_days = schedule.index.tz_localize(None)
    return pd.DatetimeIndex(trading_days)


def _roll_to_trading_day(date, trading_days):
    """Roll a date forward to the next trading day."""
    idx = trading_days.searchsorted(date, side="left")
    if idx < len(trading_days):
        return trading_days[idx]
    return trading_days[-1]


# ── Reconstruction ───────────────────────────────────────────────────────────


def build_membership_matrix(events_df, snapshots, trading_days):
    """Reconstruct daily Nifty 500 membership as a binary matrix.

    Algorithm (single forward pass):
        1. Start with an empty set. The ~500 "add" events on inception day
           bootstrap the initial constituent set.
        2. Walk forward through every NSE trading day.
        3. On each day:
           a. Apply any add/remove events for this date.
           b. If a snapshot exists, REPLACE the current set (ground truth anchor).
              Snapshots are applied AFTER events because snapshot data represents
              the state at month-end (the observation point), so any events on or
              before that date are already reflected in the snapshot.
        4. Record the constituent set for each day.

    Args:
        events_df: DataFrame[symbol, action, date] — already resolved to symbols.
        snapshots: dict {Timestamp: set_of_symbols}, or empty dict.
        trading_days: DatetimeIndex of NSE trading days.

    Returns:
        DataFrame with DatetimeIndex, symbols as columns, int8 1/0 values.
    """
    print("\n  Building daily membership matrix ...")

    # Determine coverage range from data sources only.
    # Roll end forward to the next trading day so that snapshots/events
    # falling on holidays are included after forward-rolling.
    start = events_df["date"].min()
    end = events_df["date"].max()
    if snapshots:
        end = max(end, max(snapshots.keys()))
    end = _roll_to_trading_day(end, trading_days)

    td = trading_days[(trading_days >= start) & (trading_days <= end)]
    print(f"  Coverage: {td[0].date()} to {td[-1].date()}")
    print(f"  Trading days: {len(td)}")

    # Index events by trading day (roll non-trading dates forward)
    events_by_date = {}
    for _, row in events_df.iterrows():
        d = _roll_to_trading_day(row["date"], trading_days)
        events_by_date.setdefault(d, []).append((row["symbol"], row["action"]))

    # Index snapshots by nearest trading day
    snap_by_td = {}
    if snapshots:
        for snap_date, syms in snapshots.items():
            td_date = _roll_to_trading_day(snap_date, trading_days)
            snap_by_td[td_date] = syms

    # Forward pass
    current = set()
    daily = {}
    bootstrap_validated = False
    for day in tqdm(td, desc="  Replaying"):
        # Apply events first (snapshot supersedes if present on same day)
        for sym, action in events_by_date.get(day, []):
            if action == "add":
                current.add(sym)
            else:
                current.discard(sym)

        # Snapshot anchors AFTER events: the snapshot is observed at month-end
        # and already incorporates any reconstitution events up to that date.
        if day in snap_by_td:
            current = snap_by_td[day].copy()

        # Validate bootstrap: on the first day, events should seed ~500 members
        if not bootstrap_validated and len(current) > 0:
            bootstrap_validated = True
            if len(current) < 450:
                print(
                    f"  WARNING: Day 1 ({day.date()}) has only {len(current)} members "
                    f"(expected ~500). Event log may be missing inception-day additions."
                )
            else:
                print(f"  Bootstrap: {len(current)} members on {day.date()}")

        daily[day] = current.copy()

    # Convert to binary matrix
    print("  Building matrix ...")
    all_symbols = sorted(set().union(*daily.values()))
    sym_to_col = {s: i for i, s in enumerate(all_symbols)}

    dates = sorted(daily)
    matrix = np.zeros((len(dates), len(all_symbols)), dtype=np.int8)
    for i, day in enumerate(dates):
        for sym in daily[day]:
            matrix[i, sym_to_col[sym]] = 1

    result = pd.DataFrame(matrix, index=dates, columns=all_symbols)
    result.index.name = "Date"

    counts = result.sum(axis=1)
    print(f"\n  Summary:")
    print(f"    Date range  : {result.index[0].date()} to {result.index[-1].date()}")
    print(f"    Trading days: {len(result)}")
    print(f"    Unique symbols: {len(all_symbols)}")
    print(f"    Members/day : min={counts.min()}, max={counts.max()}, avg={counts.mean():.0f}")

    return result


# ── Validation ───────────────────────────────────────────────────────────────


def validate(result, snap_by_td, last_event_date, isin_map=None, n_bridge_resolved=0):
    """Validate the membership matrix and report quality metrics."""
    print("\n  Validation:")

    counts = result.sum(axis=1)

    # Count distribution
    print("    Count distribution:")
    for label, mask in [
        ("== 500", counts == 500),
        ("< 500", counts < 500),
        ("> 500", counts > 500),
    ]:
        n = mask.sum()
        pct = 100 * n / len(counts)
        print(f"      {label}: {n} days ({pct:.1f}%)")

    # Check snapshot-anchored days
    if snap_by_td:
        checked = 0
        exact = 0
        for td_date in snap_by_td:
            if td_date in result.index:
                checked += 1
                if result.loc[td_date].sum() == 500:
                    exact += 1
        if checked:
            print(f"    Snapshot-anchored days: {exact}/{checked} have exactly 500")

    # Reliability regimes
    first_snap = min(snap_by_td) if snap_by_td else None
    last_snap = max(snap_by_td) if snap_by_td else None
    print("    Reliability regimes:")
    if first_snap:
        n_event_only = (result.index < first_snap).sum()
        print(f"      Event-log only:    {result.index[0].date()} to {first_snap.date()} ({n_event_only} days)")
    if first_snap and last_event_date and last_event_date >= first_snap:
        n_both = ((result.index >= first_snap) & (result.index <= last_event_date)).sum()
        print(f"      Events + snapshots: {first_snap.date()} to {last_event_date.date()} ({n_both} days)")
    if last_event_date and last_snap and last_snap > last_event_date:
        n_snap_only = ((result.index > last_event_date) & (result.index <= last_snap)).sum()
        print(
            f"      Snapshots only:    {last_event_date.date()} to {last_snap.date()} "
            f"({n_snap_only} days, membership frozen between monthly anchors)"
        )

    # Unresolved names
    unresolved = [c for c in result.columns if c.startswith("_NAME:")]
    if unresolved:
        print(f"    Unresolved names: {len(unresolved)} columns")
        for name in sorted(unresolved)[:10]:
            print(f"      {name}")
        if len(unresolved) > 10:
            print(f"      ... and {len(unresolved) - 10} more")
    else:
        print("    All names resolved to symbols")

    # Check for newlines in column names
    newline_cols = [c for c in result.columns if "\n" in c]
    if newline_cols:
        print(f"    WARNING: {len(newline_cols)} columns contain embedded newlines")
    else:
        print("    No embedded newlines in column names")

    # ISIN coverage
    if isin_map is not None:
        resolved_syms = [c for c in result.columns if not c.startswith("_NAME:")]
        n_with_isin = sum(1 for s in resolved_syms if s in isin_map)
        pct = 100 * n_with_isin / len(resolved_syms) if resolved_syms else 0
        print(f"    ISIN coverage: {n_with_isin}/{len(resolved_syms)} symbols ({pct:.1f}%)")
        print(f"    Yahoo tickers: {len(resolved_syms)}/{len(resolved_syms)} (all resolved symbols)")
        if n_bridge_resolved:
            print(f"    ISIN bridge resolved: {n_bridge_resolved} names")


# ── Output ───────────────────────────────────────────────────────────────────


def save_output(result, isin_map, symbol_to_name, equity_l_symbols, delisted_symbols):
    """Save the membership matrix and symbol map.

    Output schema for nse500_symbol_map.csv:
        isin, nse_symbol, yahoo_ticker, company_name, status
    where status is: active (in EQUITY_L), delisted (in delisted sources), historical (neither).
    """
    print(f"\n  Saving {OUTPUT_CSV} ...")
    result.to_csv(OUTPUT_CSV)

    # Build symbol map for all resolved symbols
    resolved_symbols = [c for c in result.columns if not c.startswith("_NAME:")]
    map_rows = []
    for sym in sorted(resolved_symbols):
        if sym in equity_l_symbols:
            status = "active"
        elif sym in delisted_symbols:
            status = "delisted"
        else:
            status = "historical"
        map_rows.append(
            {
                "isin": isin_map.get(sym, ""),
                "nse_symbol": sym,
                "yahoo_ticker": f"{sym}.NS",
                "company_name": symbol_to_name.get(sym, ""),
                "status": status,
            }
        )
    map_df = pd.DataFrame(map_rows)
    print(f"  Saving {SYMBOL_MAP_CSV} ({len(map_df)} symbols) ...")
    map_df.to_csv(SYMBOL_MAP_CSV, index=False)

    print("  Done.")


# ── Main ─────────────────────────────────────────────────────────────────────


def main():
    parser = argparse.ArgumentParser(description="NSE 500 Daily Constituents Builder")
    parser.add_argument(
        "--force-refresh",
        action="store_true",
        help="Re-download all reference data (ignore cache)",
    )
    args = parser.parse_args()
    force = args.force_refresh

    print("=" * 60)
    print("  NSE 500 Daily Constituents Builder")
    if force:
        print("  (--force-refresh: re-downloading all reference data)")
    print("=" * 60)

    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(OUTPUT_DIR, exist_ok=True)

    # 1. Download all sources
    print("\n[1/8] Event log (IndexInclExcl.xls)")
    download_events_file(force=force)
    raw_events = parse_events()

    print("\n[2/8] Reference data (EQUITY_L, delisted)")
    equity_l_df = download_equity_l(force=force)
    delisted_df = download_delisted(force=force)
    delisted_xlsx_df = download_delisted_xlsx(force=force)

    print("\n[3/8] NSDL ISIN master")
    isin_master_df = download_isin_master(force=force)

    print("\n[4/8] Monthly snapshots (niftyindices.com)")
    raw_snapshots = download_snapshots()

    print("\n[5/8] Current Nifty 500 list")
    current_symbols, current_map, current_isin_map = download_current_snapshot(force=force)

    # 2. Build symbol registry
    print("\n[6/8] Building symbol registry")
    registry, isin_map, symbol_to_name, delisted_symbols = build_symbol_registry(
        equity_l_df, delisted_df, raw_snapshots, current_map, delisted_xlsx_df
    )

    # Merge ISINs from current N500 list (supplements EQUITY_L coverage)
    for sym, isin in current_isin_map.items():
        if sym not in isin_map and isin:
            isin_map[sym] = isin

    # ISIN bridge: resolve unresolved names via NSDL ISIN → EQUITY_L cross-reference
    event_names = set(raw_events["security"].apply(normalize_name).unique())
    unresolved_for_bridge = event_names - set(registry.keys())
    n_bridge = isin_bridge_resolve(
        unresolved_for_bridge, registry, isin_master_df, equity_l_df, isin_map, symbol_to_name
    )

    # 3. Resolve event log names -> symbols
    print("\n[7/8] Resolving events to symbols")
    events_df, unresolved_names = resolve_events(raw_events, registry)

    # Log unresolved names for manual override file
    if unresolved_names:
        print(f"\n  Unresolved names (add to {MANUAL_MAP_FILE} to fix):")
        for name in sorted(unresolved_names):
            print(f"    {name}")

    # 4. Resolve snapshot symbol sets
    resolved_snapshots = resolve_snapshot_symbols(raw_snapshots, registry)

    # Coverage ends at the last source with data — NOT today.
    # Monthly snapshots end Mar 2022, event log ends Sep 2020.
    # Extending beyond the last snapshot would freeze stale membership
    # across years of unobserved reconstitutions.
    last_event = raw_events["date"].max()
    last_snapshot = max(raw_snapshots.keys()) if raw_snapshots else last_event
    coverage_end = max(last_event, last_snapshot)

    # 5. Get NSE trading calendar
    # Extend calendar 1 week past coverage_end so that snapshot/event dates
    # falling on holidays can roll forward to the next trading day.
    start = raw_events["date"].min()
    end = coverage_end + pd.Timedelta(days=7)
    print(f"\n  Loading NSE trading calendar ({start.date()} to {coverage_end.date()}) ...")
    trading_days = get_nse_trading_days(start, end)
    print(f"  {len(trading_days)} trading days")

    # 6. Reconstruct daily membership
    print("\n[8/8] Reconstruction")
    result = build_membership_matrix(events_df, resolved_snapshots, trading_days)

    # Index snapshots by actual trading day for validation
    snap_by_td = {}
    for snap_date, syms in resolved_snapshots.items():
        td_date = _roll_to_trading_day(snap_date, trading_days)
        snap_by_td[td_date] = syms

    # Build equity_l symbol set for status classification
    sym_col = _find_column(equity_l_df.columns, "symbol")
    equity_l_symbols = set(
        equity_l_df[sym_col].dropna().astype(str).str.strip()
    ) if sym_col else set()

    # 7. Validate
    validate(
        result, snap_by_td, last_event_date=last_event,
        isin_map=isin_map, n_bridge_resolved=n_bridge,
    )

    # 8. Save
    save_output(result, isin_map, symbol_to_name, equity_l_symbols, delisted_symbols)

    print("\n" + "=" * 60)
    print(f"  Output: {OUTPUT_CSV}")
    print(f"          {SYMBOL_MAP_CSV}")
    print("=" * 60)

if __name__ == "__main__":
    main()
