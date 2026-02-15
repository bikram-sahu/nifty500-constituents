# NSE 500 Daily Constituents Builder

Reconstructs daily Nifty 500 index membership from August 1998 to March 2022 by fusing two complementary NSE data sources into a single survivorship-bias-free binary membership matrix.

## Motivation

Point-in-time constituent data is critical for backtesting equity strategies without survivorship bias. NSE does not publish a single historical membership file. This project reconstructs it by combining an event log (who was added/removed and when) with periodic ground-truth snapshots (who was in the index on a given date).

## Data Sources

### Source 1 — Event Log (`IndexInclExcl.xls`)

Downloaded from `archives.nseindia.com`. A single Excel file recording every index reconstitution event across all NSE indices.

| Column | Description |
|---|---|
| Index Name | Target index (filtered to sheet containing "500") |
| Event Date | DD-MM-YYYY string |
| Scrip Name | Company name (e.g. "Reliance Industries Ltd.") |
| Description | "Inclusion into Index" or "Exclusion from Index" |

- **Coverage:** 1998-08-01 (index inception) to 2020-09-14
- **Events:** 2,495 total (1,498 additions, 997 removals)
- **Identifier:** Company name (not ticker symbol)

### Source 2 — Monthly Weightage Snapshots (niftyindices.com)

Monthly ZIP archives, each containing a PDF (or CSV for early months) listing all ~500 constituents with their market cap and weightage.

- **URL pattern:** `niftyindices.com/Indices_-_Market_Capitalisation_and_Weightage/indices_data{Mon}{YYYY}.zip`
- **Coverage:** April 2013 to March 2022 (108 months, all 108 successfully parsed)
- **File formats inside ZIP:** PDF (parsed via `pdfplumber` table extraction), CSV, or Excel
- **Identifier:** "Security Name" column (company name), falling back to "Symbol" if unavailable
- **Role:** Ground-truth anchors that correct drift accumulated from the event log

## Reconstruction Methodology

A single forward pass over all business days from inception to the last available date:

```
1. BOOTSTRAP
   On 1998-08-01 (index inception), the event log contains ~500 simultaneous
   "add" events. These seed the initial constituent set.

2. FORWARD PASS (for each business day t)
   a. ANCHOR — If a monthly snapshot exists for date t, REPLACE the current
      constituent set with the snapshot. This corrects accumulated errors
      from missing events, name mismatches, or event log gaps.
   b. APPLY EVENTS — Apply any add/remove events dated t on top of the
      current set (whether freshly anchored or carried forward).
   c. RECORD — Store a copy of the constituent set for date t.

3. MATERIALIZE
   Convert the dict-of-sets into a (dates x securities) binary matrix,
   int8 1/0, sorted by security name.
```

### Why snapshot-then-events?

Snapshots are published as of the 1st of each month. If an event also occurs on that date (e.g. a reconstitution effective on the snapshot date), the event should take precedence since it reflects the most recent action. Anchoring first, then overlaying events, ensures this.

### Why both sources are needed

**Event log alone is insufficient** because it ends in September 2020 while the index continued evolving. The snapshots extend coverage to March 2022 and patch naming inconsistencies in the event log for the overlapping period (Apr 2013 -- Sep 2020).

**Snapshots alone are insufficient** because they only start in April 2013, missing 15 years of history. They also only provide monthly granularity -- the event log fills in the exact day of each change.

### Date alignment

Snapshot dates are keyed to the 1st of each month. Event dates come from the Excel file as-is. Both are rolled forward to the next business day (Monday) if they fall on a weekend, so they align with the `pd.bdate_range` iteration grid.

## Output

CSV and Excel files in `data/output/` with dates as rows, security names as columns, and 1/0 for membership.

| Metric | Value |
|---|---|
| Date range | 1998-08-03 to 2022-03-01 |
| Trading days | 6,152 |
| Unique security names | 1,472 |
| Members per day | min 500, max 505, avg 500 |

## Data Quality Issues and Known Flaws

### 1. Name mismatch between sources (most significant)

The event log uses "Scrip Name" and the snapshots use "Security Name". Both are company names, but from different databases with no shared key. Spelling variations are inevitable:

- "Ltd." vs "Limited" vs "Ltd"
- "& " vs "and"
- Extra whitespace, punctuation differences
- Corporate name changes over time

**Impact:** When a snapshot anchors the set with name spelling A, and a subsequent event adds spelling B for the same company, both coexist in the set -- the company is double-counted. When the next snapshot anchors, it resets to ~500 and the phantom disappears. This is the likely cause of the max=505 overshoot between anchor dates. No name normalization or fuzzy matching is applied.

**Observable symptom:** The member count should be exactly 500 on every snapshot-anchored day and may drift slightly above between anchors. Days with count >500 in the pre-2013 period (event-log-only era) indicate reconstitution overlap where additions precede removals.

### 2. Three distinct reliability regimes

The reconstruction quality varies significantly across the timeline:

| Period | Sources active | Daily precision | Anchor frequency |
|---|---|---|---|
| Aug 1998 -- Mar 2013 | Event log only | Yes (event-day granularity) | None -- errors accumulate indefinitely |
| Apr 2013 -- Sep 2020 | Both | Yes | Monthly resets correct drift |
| Oct 2020 -- Mar 2022 | Snapshots only | No -- membership frozen between months | Monthly, but intra-month changes are missed |

The pre-2013 period is the most fragile: any missing event, data entry error, or name change in the event log accumulates without correction for up to 15 years.

### 3. PDF parsing is heuristic

`pdfplumber.extract_tables()` uses layout heuristics to detect table boundaries. Failure modes:

- Rows at page boundaries may be split or missed
- Merged cells can confuse column detection
- If no "Security Name" header is found, column index 1 is used as fallback (may be wrong for some PDF layouts)
- Parsing errors are logged but the snapshot is skipped -- no partial snapshots are used

### 4. Business day calendar is approximate

`pd.bdate_range` generates Mon-Fri dates. The actual NSE trading calendar has ~15-20 additional holidays per year (Republic Day, Holi, Diwali, etc.). Consequences:

- The output contains rows for ~15-20 non-trading days per year where no actual trading occurred
- If an event is dated on a market holiday that falls on a weekday, it's applied to that non-trading day in the matrix (semantically wrong but harmless for backtesting if the consumer also uses bdate_range)

### 5. Identifier is company name, not ticker

The output matrix uses company names as column headers (e.g. "Reliance Industries Ltd."), not NSE ticker symbols (e.g. "RELIANCE"). Joining with price data requires an external name-to-symbol mapping, which is non-trivial due to the same spelling variation issues described above.

### 6. Snapshot effective date ambiguity

When the ZIP is labeled "Apr2013", it's keyed to April 1, 2013 (rolled to the next business day). But the actual effective date of the snapshot could be:
- End of the previous month (March 31)
- The publication date (may lag by days)
- The data capture date within the month

A 1-2 day misalignment in the anchor date means the snapshot could overwrite a legitimate intra-day event that already fired.

### 7. No data beyond March 2022

NiftyIndices.com stopped serving the monthly ZIP archives in the URL pattern used here. The event log from NSE Archives ends in September 2020. Extending coverage requires finding alternative data sources.

### 8. Exception handling in snapshot downloads

Each monthly ZIP download is wrapped in a try/except. If a ZIP is corrupted, the PDF is unparseable, or the network request fails, that month's snapshot is skipped with a warning. The reconstruction proceeds without it, falling back to event-log-only for that month.

### 9. Event ordering within a single day

Multiple events on the same date are applied in the order they appear in the Excel file (row order). If a stock is both removed and re-added on the same day (e.g., index reconstitution), the final state depends on this arbitrary ordering. The code uses set operations (add/discard), so only the last action for a given security on a given day survives.

## Project Structure

```
constituents/
├── nse500_constituents.py    # Single-file entry point
├── requirements.txt
├── README.md
└── data/
    ├── raw/                  # Cached downloads (IndexInclExcl.xls)
    └── output/               # Generated membership matrices
```

## Usage

```bash
pip install -r requirements.txt
python nse500_constituents.py
```

The script caches `IndexInclExcl.xls` in `data/raw/` on first run. Monthly ZIPs are fetched on every run (not cached) since they are streamed and parsed in memory. A full run takes ~3 minutes, dominated by the 108 ZIP downloads.
