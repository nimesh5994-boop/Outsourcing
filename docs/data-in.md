# Getting data in

Xero's report layouts, pulling from Xero directly, uploads, and how files are checked and mapped. Part of the documentation set: see the [README](../README.md).

## Why Xero gets special handling

Real Xero exports aren't flat tables - a naive "map these columns" approach
silently produces wrong numbers on them. What was true on real client data:

- **Trial Balance** carries the comparative year as a single net column
  (e.g. `31 Dec 2024`) embedded in the same file, not a separate export.
  It also already categorises every account (`Sales`, `Direct Costs`,
  `Overhead`, `Bank`, `Current Asset`, `Current Liability`, `Equity`, ...),
  so P&L and B/S are derived directly from the TB rather than requiring
  separate uploads.
- **Account Transactions** and **Aged Payables/Receivables Detail** are
  grouped reports: a section header row per account/contact, detail rows,
  then a `Total <name>` subtotal row - and that subtotal row uses
  un-evaluated formulas (e.g. `=E9`) in Xero's own export, which read back
  as blank/zero. Totals are computed by summing the detail rows directly
  instead of trusting the subtotal row.
- Some accounts (typically directly-connected bank feeds) have **no
  nominal code at all** in the export - identified by name only. Rows
  aren't dropped for this; the account name is used as a fallback key.
- The `Account Transactions` report doesn't include bank accounts at all
  (Xero puts those in a separate report) - so bank movement analysis isn't
  available yet; bank is covered by the simpler statement-vs-TB balance
  check instead.
- **Aged Payables Detail and Aged Receivables Detail are structurally
  identical past the title row** - same grouped-by-contact shape, same
  Current/1 Month/.../Total bucket columns - so `parse_aged_report` used
  to happily parse EITHER file as EITHER party_field, and auto-detection
  (which just returns the first Xero-native parser that doesn't raise)
  picked whichever of `aged_debtors`/`aged_creditors` it tried first,
  regardless of which one the file actually was. Found live against a
  real client: an Aged Receivables Detail export got classified as
  `aged_creditors`, mixing debtor invoices into the creditors control
  account check (which then showed a large bogus variance) while debtors
  reconciliation showed "no aged report uploaded" despite one being
  confirmed. `parse_aged_report` now reads the file's own title text
  (`Aged Payables Detail` / `Aged Receivables Detail`) - via
  `source.raw_columns()[0]`, since pandas treats a Xero report's very
  first row as the column header, not row data - and raises rather than
  silently parsing a mismatched file, so `try_xero_native`'s "first
  parser that doesn't error wins" logic can no longer pick the wrong one.
- **Two separate Xero-native TB uploads for one job used to silently mix
  up current and comparative.** A Xero TB export already embeds both
  years in one file, but a job can also receive two separate Xero-native
  TB uploads (this year's export, plus last year's kept as its own file
  rather than relying on this year's embedded comparative column) -
  `_load_canonical_data` used to overwrite `data["tb_current"]` on every
  confirmed `trial_balance` upload with no regard for that upload's own
  period tag, so whichever of the two happened to be processed last
  silently became "current," regardless of which year it actually was.
  Found live against a real client whose two years came as genuinely
  separate exports - the entire workbook (P&L, B/S, Corporation Tax,
  every control account, the fixed asset register) computed against last
  year's figures as "current." Now keyed by each upload's own
  `period`: a `"current"`-tagged upload's own current-year figures become
  `data["tb_current"]`, a `"comparative"`-tagged upload's own current-year
  figures (i.e. what that file itself calls "current," which is exactly
  the job's comparative period) become `data["tb_comparative"]` - correct
  regardless of upload order.

- **A PDF export with no drawn table gridlines used to raise "no table
  found" on a perfectly real, non-scanned file.** pdfplumber's default
  table detection only looks for ruled borders; found live on a real
  client's Aged Payables Detail PDF, whose data rows have none (only the
  Total/Percentage summary rows happened to sit on a line). PDF table
  extraction now falls back to a text-position-based strategy when the
  line-based one finds nothing, and picks the real header row (most
  filled cells in the first few rows) rather than mistaking a
  title/client-name/period row swept into the same region for it - see
  `app/ingest/pdf_extraction.py`.
- **One unparseable file in a batch upload used to take the whole batch
  down as a raw 500**, including any other files dropped in the same
  action that parsed fine. A file that genuinely can't be read now
  becomes its own upload record, clearly marked with a `parse_error`
  instead of a "Confirm mapping" link, so one bad file doesn't block the
  rest.
- **An Aged Payables/Receivables Detail PDF (not a genuine Xero-native
  export) had no protection at all against the payables/receivables
  ambiguity** described above - `classify_report_type` only scores
  column headers, which carry no debtor/creditor signal for this report,
  and the file's title text never reached the classifier (table
  extraction already drops it as pre-header noise). The PDF's first page
  is now sniffed independently for its title and used to override the
  guess when it clearly says otherwise - the same fix as the Xero-native
  case above, reached through the generic upload path this time.
- **A report that's genuinely empty of data rows** (e.g. a PDF aged
  receivables export for a client with zero outstanding receivables -
  just a title/client-name/period/footer block, no table) used to be
  misread as a bogus one-column "table" by the text-strategy fallback
  above (it clusters that leftover text into several 1-cell rows, which
  passes a naive "at least 2 rows" sanity check). This landed the upload
  in Unclassified with nothing sensible to map. Table extraction now
  rejects a candidate whose header row has only one filled cell - a real
  tabular report's header has one cell per column - so this now raises
  the same clear "no table found" error instead.
- **Xero's exported VAT Return isn't a table either** - it's a vertical
  label/box-number/value listing (one row per HMRC box), with title and
  scheme-detail rows above it that carry no box number. Found live: a
  real client's VAT Return upload came through as a 3-sheet workbook
  (the box summary plus two unrelated detail sheets), and the generic
  column-mapper found nothing to map on any of the three - the top-level
  VAT cross-check silently had nothing to work with. `vat_return` is now
  a Xero-native report type (`parse_vat_return_box_summary` in
  `ingest/xero_reports.py`) that reads the box-number column directly; the two
  non-matching sheets still fail to match and fall back to a manual
  confirm as before. Because a type_hint forces every sheet of a
  multi-sheet upload to share one report_type, a sibling sheet that
  isn't a genuine match could otherwise still silently overwrite the
  native match's good data during canonical-data assembly (whichever
  sheet's upload happened to be processed last) - `_load_canonical_data`
  now refuses to let a non-native upload overwrite a key a genuine
  native match on the same job already populated.
- **A client who files quarterly (or monthly) needs several VAT Return
  uploads combined into one annual figure** before the VAT cross-check
  against the TB means anything - `_load_canonical_data` now sums every
  confirmed VAT Return upload's box1..box9 figures into a single combined
  row per year (current vs comparative), rather than the single latest
  upload silently overwriting every earlier one under the same key. Which
  year a given quarter belongs to is decided by its own title-row dates,
  not upload order - which surfaced two further real bugs while verifying
  this against six real periods for the same client:
  - `extract_period_info`'s "For the period X to Y" regex only matched
    the word "to" - but every real VAT Return export actually writes "For
    the period 01 Feb 2025 - 28 Feb 2025" (a dash), so it silently
    returned "unknown" for every VAT Return file, with no exception and
    no visible symptom beyond wrong numbers downstream. With no date
    found, `guess_period` fell back to its date-blind "second upload of
    this type = comparative" heuristic - so which year a quarter landed
    in depended on upload *order*, not its own dates, silently combining
    the wrong quarters into the wrong year's total. Fixed by accepting
    "to", "-", "–" and "—" as the separator.
  - Even once a date is found, comparing it against the *nearer* of the
    job's two period-end dates is the wrong algorithm for a sub-annual
    period: a real client's Mar-May quarter - genuinely the first quarter
    of the *current* year - sat only 92 days from the *comparative*
    year-end but 273 days from the current year-end, so "closest wins"
    filed it as comparative. `guess_period` now checks whether the file's
    date actually falls *within* each year's declared start/end span
    first, only falling back to closest-end-date when neither span
    contains it (e.g. no comparative period was set up at all).

See `app/ingest/xero_reports.py` for the parsers and the docstrings for the exact
quirks each one works around.

## Pulling from Xero directly (no exports to upload)

Instead of exporting reports from Xero and uploading them, a client's Xero
organisation can be connected once and a job's data pulled straight in
(`app/integrations/xero/api.py`, `app/integrations/xero/pull.py`).

**There is no static API key.** Xero uses OAuth 2.0: an app registered in
the [Xero developer portal](https://developer.xero.com) has a client id +
secret, and each client organisation is connected by a user consenting once.
Setup, one time per deployment:

1. Create an app in the Xero developer portal (type: "Web app").
2. Add the redirect URI `https://<your-host>/xero/callback` (and
   `http://localhost:3400/xero/callback` for local dev) - it must match
   `XERO_REDIRECT_URI` exactly.
3. Set `XERO_CLIENT_ID`, `XERO_CLIENT_SECRET`, `XERO_REDIRECT_URI` (and
   `SECRET_KEY`, already required - stored refresh tokens are encrypted with
   a key derived from it, so rotating it requires reconnecting clients).
4. Optionally set `XERO_SCOPES` (default: `offline_access accounting.settings
   accounting.reports.trialbalance.read`). Add `accounting.journals.read` only
   if the app is entitled to it (see below) - requesting a scope the app
   isn't entitled to makes Xero reject the whole authorization.

Then: client page -> **Connect to Xero** (partner/manager) -> job page ->
**Pull Trial Balance** (and **Pull ledger** if granted). Pulled data is the
base layer of the job's data; a file uploaded for the same report replaces
it, so a figure can always be corrected by uploading an export.

What is pulled: the Trial Balance as at the job's period end and comparative
period end (year-to-date columns - the same figures as an exported TB),
Xero's own account type per account (so P&L/Balance Sheet split, bank,
stock, non-current liabilities etc. are detected exactly as with an export),
the organisation's financial year end (a warning is shown when the job's
period can't be what a year-to-date TB represents, e.g. a part year), and -
only when the connection has ledger access - every posting, converted to the
same shape as the Account Transactions export (contra account derived from
the journal's other lines; contact is not available from Journals).

**Xero tier constraints (verified against Xero's published terms, 2026):**
- The Journals endpoint - the only full-ledger source - requires Xero's
  top developer tier plus a security assessment and use-case approval; it is
  not available to a normal app. Without it the TB-driven schedules (ETB,
  Bank, Prepayments & Accruals, Stock, Creditors > 1yr, DLA balance, P&L,
  Balance Sheet, Corporation Tax, fixed asset category totals, variance
  review) work from the pull, and nominal-ledger schedules (TB Tie-Out, DLA
  Activity, nominal matrix, duplicate/coding checks, control-account
  movements) keep using an uploaded Account Transactions export.
- The free Starter tier allows 5 connected organisations; more needs a paid
  tier with app certification.
- Apps registered on/after 2 March 2026 can only use granular scopes (the
  scope names above).

Credentials: access tokens last 30 minutes and are refreshed automatically;
the refresh token is single-use, so every refresh's result is saved before
use. Revoked/expired access shows as "reconnect Xero" rather than a crash.
The raw JSON Xero returned for each pulled report is stored with the pull
and downloadable from the job page (partner/manager) for tracing a figure.

Verified with fake-server tests only (`tests/integrations/test_xero_api.py`,
`tests/web/test_xero.py`): the API JSON shapes are Xero's documented
structure, and the converters key off column header names and the account
id attribute rather than fixed positions - but the **first pull against a
real organisation (Xero's free Demo Company is ideal) should be checked
against the stored raw reports** before relying on it.

## Uploading: bulk, auto-detected, PDF-aware

Staff don't pick a report type, platform, or period before uploading -
they just drop in every file they have for the job at once (CSV, XLSX, or
PDF, in any order), and the system works out what each one is:

1. **Xero-native detection first** (`app/ingest/document_detection.py`,
   `try_xero_native`): each file is actually run through the Xero-specific
   parsers (see above) - if one parses cleanly, that's a structural
   validation, not a guess, so the file auto-confirms immediately with no
   review step, exactly as before this feature existed.
2. **Otherwise, guess and confirm**: report type is scored against every
   report type's column-alias dictionary (reusing `mapping.ALIASES`);
   platform falls back to a light column-name heuristic (mostly "other",
   since only Xero has a dedicated parser); period is guessed from
   whatever date signal is available (Xero-style title-row text, or the
   latest date in a date-shaped column), falling back to "a second upload
   of this same report type is probably last year's comparative" when the
   report type has no per-row dates at all (a TB, an aged listing, a VAT
   return). None of this is trusted blind - each file that isn't a
   Xero-native match is queued for a one-page confirm (report type/
   platform/period + column mapping, all editable) before it's used,
   chained one file after another until every upload from that batch is
   confirmed.
3. **PDF support** (`app/ingest/pdf_extraction.py`, via `pdfplumber`): for a
   client who only has a PDF, the largest table found across the PDF's
   pages is extracted into the same shape as a CSV/XLSX upload and flows
   through the identical detection/mapping/confirm path. Deliberately
   narrow: one dominant table per file, text-based PDFs only (no OCR - a
   scanned/image-only PDF raises a clear error asking for a re-export
   instead of silently extracting nothing).
4. **Every sheet of a multi-sheet workbook is read**, not just the first
   one - a VAT return export with separate Summary and Detail tabs (a real
   failure mode this fixed: only the first tab was ever seen) expands into
   one classified sub-upload per sheet through the identical pipeline.
5. **Fixed sections, not a dropdown**: the job page shows one permanent
   section per report type (TB, Aged Debtors, Nominal Activity, VAT
   Return, ...), each with its own upload form (dropping a file there
   sets its report type directly, no guessing needed for that part) and
   an editable instruction note - free text describing how *this client's*
   exports of that type should be read (e.g. "VAT export has a Detail tab
   - use it to reconcile against nominal activity"). Notes persist per
   client (`client["report_notes"]`), reused job after job, and are shown
   right there when uploading.

## Upload safety

Two checks run automatically on every upload, so a wrong file doesn't
silently produce a wrong working paper:

- **Report-type confirmation**: if a file's columns don't look like the
  report type selected (e.g. an aged debtors export uploaded as a VAT
  return), a warning is raised before you map anything.
- **Period check**: a job is created with real start/end dates, not just a
  label. Xero exports state their own period in the title rows (`As at 31
  December 2025`, `For the period 1 January 2025 to 31 December 2025`) -
  extracted and compared against the job's declared period, flagging a
  mismatch if someone uploads the wrong year/quarter.

Generic-mapped date columns are parsed with `pandas.to_datetime(...,
dayfirst=True, format="mixed")` (`parsers.apply_mapping`,
`document_detection._latest_date_in_columns`) - the `format="mixed"` part
matters: without it, `pd.to_datetime` infers ONE format from a column's
first row and forces every other row through it, so an unambiguous ISO
date in row 1 (`2025-06-01`) could make it commit to day-first parsing
for the *whole column*, silently corrupting later ISO-format rows (a
real bug found live: `2025-06-15` became a blank date entirely, and
`2025-06-01` itself became 6 January instead of 1 June). `format="mixed"`
infers each row's format individually, so both an ISO export and a
genuinely ambiguous UK-style `D/M/Y` export in the same column parse
correctly.

**A blank date could crash the whole standalone-section save** - a
separate, real bug: whatever produces a blank date cell (an unmapped
required field left blank, a source row with no date at all, a
combined-match summary row with nothing to show) leaves it as
`pd.NaT` in the DataFrame, and `app/pipeline/serialization.py`'s `jsonable` helper (which
converts a result's DataFrame cells to plain JSON before storing them as
Postgres JSONB) checked `isinstance(value, pd.Timestamp)` to catch dates
- but `pd.NaT` is its own singleton type (`NaTType`), never a
`pd.Timestamp` subclass, so that check silently let a bare `NaT` straight
through to `json.dumps()`, which crashed with an unhandled 500 rather
than saving the result. Found live running VAT Reconciliation's cash-
basis combination matching against a General Ledger upload with one
field left unmapped. Fixed with an explicit `value is pd.NaT` check
before the `isinstance` one - this protects every standalone section
that runs through `_jsonable`, not VAT alone, since any of them could hit
a blank date cell the same way.

## Reusable client mapping profiles

For non-Xero (generic) uploads, once you confirm how a file's columns map
to the working paper's fields for a client, that mapping is saved
(`data/clients/<id>/mapping_profiles/`) and auto-applied next time you
upload the same report type/platform for that client - so recurring
monthly/quarterly/annual work doesn't mean remapping columns every time.
