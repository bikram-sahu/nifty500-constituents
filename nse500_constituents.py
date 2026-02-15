"""
NSE 500 Daily Index Constituents Builder
=========================================
Reconstructs daily Nifty 500 membership from two NSE data sources:

Source 1 — IndexInclExcl.xls (NSE Archives)
    Records every addition/removal event from Aug 1998 to Sep 2020.
    Columns: Event Date (DD-MM-YYYY), Scrip Name, Description.
    Identifier: company name (e.g. "Reliance Industries Ltd.").

Source 2 — Monthly weightage ZIPs (niftyindices.com)
    Point-in-time constituent snapshots from Apr 2013 to Mar 2022.
    Each ZIP contains a PDF (or CSV for early months) listing all ~500 members.
    Identifier: company name extracted from "Security Name" column.

Reconstruction strategy:
    1. Bootstrap initial set from the ~500 "add" events on 1998-08-01 (inception).
    2. Walk forward through every business day, applying add/remove events.
    3. On snapshot dates (1st of each month, Apr 2013 – Mar 2022), reset to the
       snapshot as ground truth, then apply any events for that date on top.

Output:
    CSV + Excel with dates as rows, securities as columns, 1/0 for membership.

Usage:
    pip install pandas openpyxl xlrd requests tqdm pdfplumber
    python nse500_constituents.py
"""

import calendar
import io
import os
import warnings
import zipfile

import numpy as np
import pandas as pd
import pdfplumber
import requests
from tqdm import tqdm

warnings.filterwarnings("ignore")

# ── Configuration ────────────────────────────────────────────────────────────

DATA_DIR = os.path.join("data", "raw")
OUTPUT_CSV = os.path.join("data", "output", "nse500_daily_constituents.csv")
OUTPUT_XLSX = os.path.join("data", "output", "nse500_daily_constituents.xlsx")

INCL_EXCL_URL = "https://archives.nseindia.com/content/indices/IndexInclExcl.xls"
INCL_EXCL_FILE = os.path.join(DATA_DIR, "IndexInclExcl.xls")

WEIGHTAGE_URL_TEMPLATE = (
    "https://www.niftyindices.com/Indices_-_Market_Capitalisation_and_Weightage/"
    "indices_data{month_year}.zip"
)

HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}


# ── Source 1: Inclusion/Exclusion events ─────────────────────────────────────


def download_events_file():
    """Download IndexInclExcl.xls from NSE archives (if not already cached)."""
    if os.path.exists(INCL_EXCL_FILE):
        print(f"  [cached] {INCL_EXCL_FILE}")
        return
    print("  Downloading IndexInclExcl.xls ...")
    resp = requests.get(INCL_EXCL_URL, headers=HTTP_HEADERS, timeout=30)
    resp.raise_for_status()
    with open(INCL_EXCL_FILE, "wb") as f:
        f.write(resp.content)
    print(f"  Saved to {INCL_EXCL_FILE}")


def parse_events():
    """Parse Nifty 500 add/remove events from IndexInclExcl.xls.

    The file has columns: Index Name | Event Date | Scrip Name | Description.
    - Event Date is in DD-MM-YYYY format (string).
    - Description contains "Inclusion into Index" or "Exclusion from Index".

    Returns:
        DataFrame with columns [security, action, date], sorted by date.
        security = company name (e.g. "Reliance Industries Ltd.")
        action   = "add" or "remove"
        date     = Timestamp
    """
    print("  Parsing IndexInclExcl.xls ...")
    xls = pd.ExcelFile(INCL_EXCL_FILE, engine="xlrd")

    # Find the Nifty 500 sheet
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


# ── Source 2: Monthly weightage snapshots ────────────────────────────────────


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


def _names_from_pdf(pdf_bytes):
    """Extract security names from a Nifty 500 weightage PDF.

    Table layout (repeats on each page with header):
        Symbol | Security Name | Industry | Close Price | Mcap | Weightage

    We extract "Security Name" (company name) to match the event log identifiers.
    """
    names = set()
    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        for page in pdf.pages:
            for table in page.extract_tables():
                if not table:
                    continue
                # Detect "Security Name" column index from header
                header = [str(h).lower().strip() if h else "" for h in table[0]]
                try:
                    col = next(
                        i for i, h in enumerate(header)
                        if "security" in h and "name" in h
                    )
                except StopIteration:
                    col = 1  # fallback: second column

                for row in table[1:]:
                    if row and len(row) > col and row[col]:
                        val = row[col].strip()
                        if val:
                            names.add(val)
    return names


def _names_from_tabular(file_bytes, filename):
    """Extract security names from a CSV or Excel file inside a ZIP."""
    if filename.lower().endswith(".csv"):
        df = pd.read_csv(io.BytesIO(file_bytes))
    else:
        df = pd.read_excel(io.BytesIO(file_bytes))

    # Prefer "Security Name" column (matches event log company names)
    for c in df.columns:
        cl = str(c).lower()
        if "security" in cl and "name" in cl:
            values = set(df[c].dropna().astype(str).str.strip())
            values -= {"", "nan"}
            return values

    # Fallback to "Symbol" column
    for c in df.columns:
        if "symbol" in str(c).lower():
            values = set(df[c].dropna().astype(str).str.strip())
            values -= {"", "nan"}
            return values

    return set()


def download_snapshots():
    """Download monthly weightage ZIPs and extract Nifty 500 constituent names.

    Returns:
        dict mapping Timestamp (1st of month) -> set of security names.
    """
    snapshots = {}
    month_keys = _month_keys()
    print(f"  Downloading {len(month_keys)} monthly weightage ZIPs ...")

    for mk in tqdm(month_keys, desc="  Downloading"):
        url = WEIGHTAGE_URL_TEMPLATE.format(month_year=mk)
        try:
            resp = requests.get(url, headers=HTTP_HEADERS, timeout=20)
            if resp.status_code != 200:
                continue
            # Skip HTML error pages masquerading as 200
            if "html" in resp.headers.get("Content-Type", ""):
                continue

            with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
                # Find the Nifty 500 file (PDF, CSV, or Excel)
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
                    names = _names_from_pdf(file_bytes)
                else:
                    names = _names_from_tabular(file_bytes, target)

                if names:
                    month_num = list(calendar.month_abbr).index(mk[:3])
                    year_num = int(mk[3:])
                    # Key to next business day so it aligns with bdate_range
                    snap_date = pd.Timestamp(year_num, month_num, 1)
                    if snap_date.weekday() >= 5:  # Sat=5, Sun=6
                        snap_date += pd.offsets.BDay(1)
                    snapshots[snap_date] = names

        except Exception as e:
            tqdm.write(f"  [warn] {mk}: {e}")
            continue

    print(f"  Parsed {len(snapshots)} / {len(month_keys)} snapshots")
    return snapshots


# ── Reconstruction ───────────────────────────────────────────────────────────


def build_membership_matrix(events_df, snapshots):
    """Reconstruct daily Nifty 500 membership as a binary matrix.

    Algorithm (single forward pass):
        1. Seed the constituent set from the ~500 "add" events on the earliest
           event date (index inception, Aug 1998).
        2. Walk forward through every business day from inception to the last
           available date (max of event dates and snapshot dates).
        3. On each day:
           a. If a monthly snapshot exists, RESET to it (ground truth anchor).
           b. Apply any add/remove events for this date.
        4. Record the constituent set for each day.

    Args:
        events_df: DataFrame[security, action, date] from parse_events().
        snapshots: dict {Timestamp: set} from download_snapshots(), or None.

    Returns:
        DataFrame with DatetimeIndex, security names as columns, int8 1/0 values.
    """
    print("\n  Building daily membership matrix ...")

    # Date range: cover events + snapshots
    start = events_df["date"].min()
    end = events_df["date"].max()
    if snapshots:
        end = max(end, max(snapshots))
    print(f"  Coverage: {start.date()} to {end.date()}")

    # Bootstrap: the first event date has ~500 "add" events (index inception)
    inception_date = events_df["date"].min()
    inception = events_df[
        (events_df["date"] == inception_date) & (events_df["action"] == "add")
    ]
    current = set(inception["security"])
    print(f"  Inception ({inception_date.date()}): {len(current)} stocks")

    # Index events by date for O(1) lookup, rolling weekend dates to Monday
    events_by_date = {}
    for _, row in events_df.iterrows():
        d = row["date"]
        if d.weekday() >= 5:
            d = d + pd.offsets.BDay(1)
        events_by_date.setdefault(d, []).append(
            (row["security"], row["action"])
        )

    # Forward pass
    trading_days = pd.bdate_range(start, end)
    print(f"  Trading days: {len(trading_days)}")

    daily = {}
    for day in tqdm(trading_days, desc="  Replaying"):
        # Anchor: reset to snapshot if one exists for this date
        if snapshots and day in snapshots:
            current = snapshots[day].copy()

        # Apply events on top
        for security, action in events_by_date.get(day, []):
            if action == "add":
                current.add(security)
            else:
                current.discard(security)

        daily[day] = current.copy()

    # Convert dict-of-sets to binary matrix
    print("  Building matrix ...")
    all_securities = sorted(set().union(*daily.values()))
    sec_to_col = {s: i for i, s in enumerate(all_securities)}

    dates = sorted(daily)
    matrix = np.zeros((len(dates), len(all_securities)), dtype=np.int8)
    for i, day in enumerate(dates):
        for sec in daily[day]:
            matrix[i, sec_to_col[sec]] = 1

    result = pd.DataFrame(matrix, index=dates, columns=all_securities)
    result.index.name = "Date"

    # Summary
    counts = result.sum(axis=1)
    print(f"\n  Summary:")
    print(f"    Date range  : {result.index[0].date()} to {result.index[-1].date()}")
    print(f"    Trading days: {len(result)}")
    print(f"    Unique names: {len(all_securities)}")
    print(f"    Members/day : min={counts.min()}, max={counts.max()}, avg={counts.mean():.0f}")

    return result


# ── Output ───────────────────────────────────────────────────────────────────


def save_output(df):
    """Save the membership matrix as CSV and Excel."""
    print(f"\n  Saving {OUTPUT_CSV} ...")
    df.to_csv(OUTPUT_CSV)

    print(f"  Saving {OUTPUT_XLSX} ...")
    df.to_excel(OUTPUT_XLSX, engine="openpyxl")

    print("  Done.")


# ── Main ─────────────────────────────────────────────────────────────────────


def main():
    print("=" * 60)
    print("  NSE 500 Daily Constituents Builder")
    print("=" * 60)

    os.makedirs(DATA_DIR, exist_ok=True)
    os.makedirs(os.path.dirname(OUTPUT_CSV), exist_ok=True)

    # Source 1: add/remove events from IndexInclExcl.xls
    print("\n[1/3] Event log (IndexInclExcl.xls)")
    download_events_file()
    events_df = parse_events()

    # Source 2: monthly constituent snapshots
    print("\n[2/3] Monthly snapshots (niftyindices.com)")
    snapshots = download_snapshots()

    # Reconstruct daily membership
    print("\n[3/3] Reconstruction")
    result = build_membership_matrix(events_df, snapshots or None)

    # Save
    save_output(result)

    print("\n" + "=" * 60)
    print(f"  Output: {OUTPUT_CSV}, {OUTPUT_XLSX}")
    print("=" * 60)


if __name__ == "__main__":
    main()
