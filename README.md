# NSE 500 Daily Constituents Builder

Reconstructs daily Nifty 500 index membership from August 1998 to present as a survivorship-bias-free binary membership matrix with **NSE symbols** as identifiers.

## Motivation

Point-in-time constituent data is critical for backtesting equity strategies without survivorship bias. NSE does not publish a single historical membership file. This project reconstructs it by combining an event log (who was added/removed and when) with periodic ground-truth snapshots, resolving everything to NSE ticker symbols for direct joining with price data.

## Data Sources

### Source 1 — Event Log (`IndexInclExcl.xls`)

Downloaded from `archives.nseindia.com`. Records every index reconstitution event.

| Column | Description |
|---|---|
| Index Name | Target index (filtered to sheet containing "500") |
| Event Date | DD-MM-YYYY string |
| Scrip Name | Company name (resolved to NSE symbol via registry) |
| Description | "Inclusion into Index" or "Exclusion from Index" |

- **Coverage:** 1998-08-01 (index inception) to 2020-09-14
- **Identifier:** Company name, resolved to NSE symbol

### Source 2 — Monthly Weightage Snapshots (niftyindices.com)

Monthly ZIP archives containing PDFs/CSVs with constituent details.

- **URL pattern:** `niftyindices.com/.../indices_data{Mon}{YYYY}.zip`
- **Coverage:** April 2013 to March 2022 (108 months)
- **Extracts:** Both Symbol and Security Name columns — symbols used directly, names feed the registry

### Source 3 — Reference Data

| File | Source | Purpose |
|---|---|---|
| `EQUITY_L.csv` | NSE Archives | All listed equities: SYMBOL, NAME, ISIN |
| `delisted.csv` | NSE Archives | Delisted equities: SYMBOL, NAME |
| `delisted.xlsx` | NSE Archives | Delisted equities (supplementary, more entries) |
| `ind_nifty500list.csv` | NiftyIndices | Current N500 constituents: Symbol, ISIN, Company Name |

### Source 4 — NSDL ISIN Master

Auto-updated daily from NSDL via [`captn3m0/india-isin-data`](https://github.com/captn3m0/india-isin-data).

- **Columns:** ISIN, Description, Issuer, Type, Status
- **Covers:** All Indian ISINs including deleted/suspended securities
- **Used for:** ISIN bridge resolution — matching unresolved company names to NSDL Issuer field, then cross-referencing the ISIN against EQUITY_L to find the current NSE symbol. Resolves corporate renames where the ISIN survived (e.g. "Bajaj Auto Finance" → ISIN → "Bajaj Finance" → BAJFINANCE).

### Source 5 — Manual Overrides (`data/raw/name_to_symbol.csv`)

Optional CSV with `name,symbol` columns for pre-2013 companies that can't be automatically resolved (renamed, merged, or delisted before reference data coverage).

## Symbol Resolution

Company names from the event log are resolved to NSE symbols via a layered registry (later sources overwrite earlier for the same normalized name):

1. Delisted companies (`delisted.csv` + `delisted.xlsx`)
2. Listed companies (`EQUITY_L.csv`)
3. Snapshot name-to-symbol maps (108 monthly files)
4. Current N500 list (`ind_nifty500list.csv`)
5. Manual overrides (`name_to_symbol.csv`) — highest priority

After building the registry, an **ISIN bridge** pass resolves remaining unmatched names by matching against the NSDL ISIN master's Issuer field, then looking up the ISIN in EQUITY_L to find the current symbol.

Name normalization: collapse whitespace/newlines, lowercase, strip periods, plus common abbreviations ("limited" → "ltd", "company" → "co", "industries" → "inds", "corporation" → "corp", "international" → "intl", "private" → "pvt", "and" → "&"). No fuzzy matching — aggressive normalization handles known patterns without false-positive risk.

Unresolvable names (typically pre-2013 companies that left the index and changed names) are prefixed `_NAME:` in the output and logged for manual override.

## Reconstruction Methodology

A single forward pass over all **NSE trading days** (via `pandas_market_calendars`, which correctly excludes Republic Day, Diwali, Holi, etc.):

```
1. BOOTSTRAP
   On inception day, the event log contains ~500 simultaneous "add" events.
   These seed the initial constituent set. Validated: warns if < 450 members.

2. FORWARD PASS (for each NSE trading day t)
   a. APPLY EVENTS — Apply add/remove events dated t.
   b. ANCHOR — If a snapshot exists for date t, REPLACE the current set.
      Snapshots are applied AFTER events because they represent observed
      state at month-end, already incorporating any reconstitution events.
   c. RECORD — Store a copy of the constituent set for date t.

3. MATERIALIZE
   Convert to (dates x symbols) binary matrix, int8 1/0.
```

Event and snapshot dates that fall on non-trading days are rolled forward to the next NSE trading day.

**Snapshot dating:** Each monthly ZIP contains data as of the **last trading day** of the labeled month (verified empirically). The effective date is extracted from the file content when possible; otherwise defaults to the last calendar day of the month.

## Symbol-Time Assumption

The output uses **current NSE symbols retroactively** for the entire history. A company that traded as `SYMBOL_A` before a corporate rename will appear as `SYMBOL_B` (its current symbol) for all dates, including pre-rename. This matches the convention used by Yahoo Finance and most Indian price databases that apply ISINs as the stable identifier.

If your price data uses **point-in-time symbols** (i.e., the symbol changes at the rename date), use the `isin` column from `nse500_symbol_map.csv` to join across rename boundaries.

## Output

### `nse500_daily_constituents.csv`

Dates as rows, NSE symbols as columns (e.g. "RELIANCE", "TCS", "INFY"), 1/0 for membership.

### `nse500_symbol_map.csv`

Symbol-to-metadata mapping for downstream joining:

| Column | Description |
|---|---|
| isin | ISIN code (where available from EQUITY_L, N500 list, or NSDL bridge) |
| nse_symbol | NSE ticker symbol |
| yahoo_ticker | Yahoo Finance ticker (`SYMBOL.NS`) for price data fetching |
| company_name | Company name (best known) |
| status | `active` (in EQUITY_L), `delisted` (in delisted sources), or `historical` |

## Data Quality

### Reliability regimes

| Period | Sources active | Precision |
|---|---|---|
| Aug 1998 – Mar 2013 | Event log only | Event-day granularity, no anchor correction |
| Apr 2013 – Sep 2020 | Event log + monthly snapshots | Monthly resets correct drift |
| Oct 2020 – Mar 2022 | Snapshots only | Monthly granularity, intra-month changes missed |
| Mar 2022 – present | Current snapshot only | Membership frozen at last known state, reset to current on final day |

### Known limitations

- **~200+ unresolvable names** from pre-2013 companies that left the index and were renamed/merged/delisted before any reference data. These appear as `_NAME:` columns. Populate `data/raw/name_to_symbol.csv` to resolve them.
- **Name collisions between sources** may cause count > 500 in the pre-2013 event-log-only era.
- **PDF parsing is heuristic** — `pdfplumber.extract_tables()` may miss rows at page boundaries. Snapshots with < 450 members are rejected as likely parse failures.
- **Mar 2022 – present gap** — no monthly snapshots or events available. Membership carries forward from last known state.
- **Symbol-time assumption** — all symbols are resolved to their current (or most recent) NSE ticker. See [Symbol-Time Assumption](#symbol-time-assumption) above.

## Project Structure

```
nifty500-constituents/
├── nse500_constituents.py    # Single-file entry point
├── requirements.txt
├── README.md
├── LICENSE
└── data/
    ├── raw/                  # Cached downloads + manual overrides
    │   └── name_to_symbol.csv  # Optional manual name→symbol overrides
    └── output/               # Generated files
        ├── nse500_daily_constituents.csv
        └── nse500_symbol_map.csv
```

## Usage

```bash
pip install -r requirements.txt
python nse500_constituents.py
python nse500_constituents.py --force-refresh   # re-download all reference data
```

Dependencies: `pandas`, `numpy`, `pandas_market_calendars`, `pdfplumber`, `requests`, `tqdm`, `openpyxl`, `xlrd`.

The script caches all reference files in `data/raw/` on first run. Monthly ZIPs are fetched on every run (streamed, not cached). A full run takes ~3-5 minutes, dominated by the 108 ZIP downloads.

## License

MIT. The script downloads data from NSE, NiftyIndices and NSDL at run time; no exchange data is redistributed in this repository. Use of the downloaded data is subject to those providers' terms.
