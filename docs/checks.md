# Checks and flags

What the platform checks automatically, and how each flag is decided. Part of the documentation set: see the [README](../README.md).

## What gets checked

| Check | What it does |
|---|---|
| TB self-balance | Debits = credits for both years |
| Balance Sheet balance check | Net Assets vs Total Equity, with the current year's profit/(loss) explicitly bridged in (it isn't closed to retained earnings in the TB itself) - shown on the B/S sheet, not just the Index. Any account whose Account Type this system doesn't recognise as one of the five B/S categories is named explicitly as a likely cause, since it's excluded from every total, not just one side of the check |
| Variance analysis | Every nominal code, current vs comparative, flagged if it moves >10% and >£500 |
| Nominal activity review | Flags suspense postings, round-sum manual journals, and descriptions that read like pending corrections |
| Debtors/creditors control recon | Aged listing total vs TB control account balance, with the full client-wise listing (every customer/supplier, every ageing bucket, exactly as submitted) attached - runnable and viewable on its own as its own "Debtors & Creditors" card, same treatment as VAT/PAYE - see below |
| Control account rollforwards | B/fwd + movements = c/fwd for any balance-sheet account with nominal detail, with the aged listing attached as a breakdown of debtors/creditors closing balances specifically - plus the actual postings behind the movement and, where there's no aged listing, a movement-by-contact view - runnable and viewable on its own as its own "Control Accounts" card, same treatment as VAT/PAYE - see below |
| Control accounts - possible miscoding | Postings coded to the wrong balance-sheet control account, found by contact identity - see below |
| Nominal analysis matrix | Every transaction against an account allocated to its contra nominal code; multi-way splits and unallocated amounts flagged for manual review - plus what's actually inside the OTHER catch-all, and suggested allocations for unallocated items based on that contact's own history - runnable and viewable on its own as its own "Nominal Analysis Matrix" card, same treatment as VAT/PAYE - see below |
| Bank reconciliation | Statement closing balance vs TB - runnable and viewable on its own as its own "Bank Reconciliation" card, same treatment as VAT/PAYE - see below |
| VAT cross-check | VAT return boxes vs P&L turnover and VAT control account |
| VAT Reconciliation (Box 1 & 4) | General Ledger matched transaction-by-transaction against the filed return's Sales and Purchases detail - a dedicated workspace, see below |
| PAYE Reconciliation | BrightPay payroll data matched against the General Ledger - Net Pay per employee per month, HMRC PAYE & NI and Pension Contributions as monthly totals - a dedicated workspace, see below |
| Corporation Tax computation | Current UK rates (small profits/marginal relief/main rate) applied to accounting profit, checked against the booked tax charge |
| Statutory filing deadlines | Companies House accounts filing, CT600 filing, and CT payment deadlines - computed purely from the job's period end, no upload needed - see below |
| Fixed asset register (category) | Cost/depreciation rollforward per asset category, derived from TB + nominal activity, checked against the TB - runnable and viewable on its own as its own "Fixed Asset Register" card, same treatment as VAT/PAYE - see below |
| Fixed asset register (asset detail) | Prior-year register rolled forward asset-by-asset, new additions/possible disposals flagged from nominal activity, totals checked against TB - same standalone card as above |
| Accruals & Prepayments schedule | Every Prepayment-typed and accrual-named account, side by side in one table, b/fwd + movement = c/fwd checked against TB - runnable and viewable on its own as its own "Accruals & Prepayments" card, same treatment as VAT/PAYE - see below |
| P&L Variance Review | Every P&L account, current vs comparative, flagged beyond materiality - with the contacts/nominal codes driving a flagged movement and, once a client has prior years on record, whether the swing is a recurring pattern or new - runnable on its own, plus a separate plain-English client-facing summary to download - see below |
| Contact coding consistency | A contact whose postings are mostly on one nominal code but a small minority land on a different one - the "BT: 10 postings to Telephone, 2 to Light & Heat" pattern - flags the minority transactions with the likely correct code |
| Duplicate transaction check | Same contact+date+amount(+VAT, when the upload carries it) posted more than once, or the same reference/invoice number reused on the same nominal code, amount and date - excludes the natural double-entry legs of one transaction (same reference on different codes, or an invoice and its later payment, which share a reference but have opposite signs); flags (but doesn't exclude) postings that look like Xero's own opening-balance migration pairs - see below |
| Unusual posting date check | Manual journals (not bank feed or trading transactions, which legitimately happen any day) posted on a weekend |

Every check produces a status (`ok` / `review` / `error` / `n/a`) and a
plain-English message, shown on the workbook's Index sheet and again on
each schedule.

The last three (`app/review/anomaly_detection.py`) are a different kind of check
from the rest of the table: everything else compares a total against
another total (TB vs aged listing, VAT return vs nominal ledger); these
look across *many* transactions for the same contact to find a pattern a
single row can't reveal on its own. They're deliberately conservative -
each requires a decent transaction sample and a genuinely lopsided pattern
before flagging anything, specifically to avoid drowning a reviewer in
noise from transactions that only look similar (see the double-entry
exclusion above, found by running this against real sample data and
noticing every ordinary invoice was getting flagged as its own duplicate).
They surface candidates for a human to confirm, the same as every other
check in this system - not an auto-fixer.

The duplicate check's keys were tightened after running it against a real
client's file: reference numbers there are short, reused sequence numbers
(order/pallet numbers, not unique invoice IDs), and the reference-based
rule didn't require a matching date - so the same reference recurring for
the same contact on genuinely unrelated invoices weeks apart alone produced
3489 flagged "duplicates," the overwhelming majority not duplicates at all.
The reference rule now also requires the same date, and the amount-based
rule additionally keys on VAT when the upload carries a `vat_amount` column
(a real Xero Account Transactions export does - Net/VAT/Gross columns per
line - even though it isn't part of the base `nominal_activity` schema
other platforms are expected to fill in). Together these cut the same real
file's flagged count from 3489 to 2395. The remaining flagged rows also get
an Advisory column: Xero's own opening-balance import posts a mirrored pair
of lines (the real control account + a suspense "Opening Balance" account)
for every migrated historic balance, sharing date/contact/amount/reference
by design - a known, expected artifact of the import, not a risk. Reusing
the same signal `reconciliation/fixed_assets.py` already uses to tell a genuine addition
from a migration entry, 1416 of that file's 2395 remaining flags are
labelled this way, so a preparer isn't required to individually
re-investigate every one to reach that conclusion - purely advisory, never
excluded from the list.

### VAT filing period wizard

A client who files quarterly or monthly VAT returns needs several uploads
combined into one annual total (see "Why Xero gets special handling"
above) - working out which quarters/months to expect and chasing down
whichever hasn't turned up yet used to be entirely manual. The VAT Return
upload section now has a one-time setup: pick a VAT scheme (Quarterly or
Monthly) and save, and the system works out the expected period-end dates
itself from the job's own current period dates (required) and comparative
period dates (optional, only shown if the job has a comparative period at
all) - walking backward from each year's own period-end in exact 3-month
(or 1-month) steps, so a part-year first job still gets a sensible,
non-overlapping set of expected dates rather than assuming a clean 4/12
split (`app/ingest/vat_periods.py`, `expected_period_ends`).

Each expected period is shown as **uploaded** or **missing**, matched
against the detected period-end date of every confirmed VAT Return upload
(the same date `extract_period_info` already reads from the file's own
title row to decide current vs comparative - see above - now also stored
per upload and compared against each expected date within a few days'
tolerance, one upload satisfying at most one expected period so a
duplicate upload can't mask a genuinely missing quarter). This is purely
a visibility/coverage checklist on top of the existing single VAT Return
upload zone (already the "one place to drop files for this category" the
rest of the report-type sections use) - it doesn't gate uploading or
generation, just tells a preparer at a glance what's still outstanding
before trusting the combined annual total.

The same uploaded/missing visibility is also shown, without a scheme
picker, on the Trial Balance and Aged Debtors/Aged Creditors sections -
these are always exactly one file per period (no quarterly/monthly
frequency to choose), so it's just a simple checklist: **Current period
(required)** always shown, plus **Comparative period (optional)** for
Trial Balance specifically when the job has a comparative period set up
(`app/web/views.py`, `SIMPLE_CHECKLIST_TYPES`/`simple_period_coverage`).
Aged Debtors/Aged Creditors only ever show the current-period row - a
comparative aged listing isn't wired into any check (the debtors/
creditors control recon only ever needs the current listing against the
current TB - see the table below), so the checklist says so explicitly
rather than offering a row that would never do anything.

### VAT Reconciliation workspace

The VAT cross-check above compares totals (VAT return boxes vs the P&L
and the VAT control account) - good for a first sanity check, but it
can't tell you *which* transaction is missing when it doesn't tie out.
The VAT Reconciliation workspace (its own card on the job page, `app/
reconciliation/vat_reconciliation.py`) does that at transaction level: it matches the
General Ledger against the filed VAT return's actual Sales (Box 1) and
Purchases (Box 4) detail, one invoice/bill at a time, and reconciles
each box independently - runnable on its own, with its own "Run VAT
Reconciliation" button, before a full working paper is ready to
generate (and it's also folded into the main results list during
Generate, so it shows on the Index sheet and gets its own tabs in the
workbook either way).

**Three upload zones**, each accepting Excel/CSV/PDF and multi-sheet
workbooks (same auto-expansion as the rest of the app - a file with
separate Summary/Detail tabs becomes two uploads automatically):

- **General Ledger** - the QBO/Xero general ledger for the period.
- **Filed Return, Sales Detail (Box 1)** and **Filed Return, Purchases
  Detail (Box 4)** - each accepts up to 10 files together (e.g. one per
  VAT quarter across the year); every file's rows are combined into one
  dataset for that box, with each row kept tagged with the file it came
  from (`Source File`) so a finding can be traced back to a specific
  return.

Dropped into any of the three zones (report type is structurally
detected, not read from which zone it landed in), Xero's own "Transactions
by VAT Box" export - the third sheet of the same workbook the VAT Return
box summary (see "Why Xero gets special handling") comes from - is
recognised natively and needs no manual mapping: it's the actual
transaction-level detail behind boxes 1 and 4, which is exactly the Filed
Return Sales/Purchases data above, normally sourced from a separately-
exported filed-return file the client may not readily have. One upload
auto-splits into BOTH the Box 1 and Box 4 pools at once
(`xero_reports.parse_vat_box_transactions`), so a client's ordinary VAT
Return export alone can feed the whole workspace. Found live on a real
client's file: a real "Box 4" section had FOUR separate tax-rate sub-
groups (standard-rated, an "adjusted" standard-rated group, zero-rated,
and manual adjustments with no accounting transactions behind them -
e.g. VAT reclaimed on a vehicle purchase entered as a standalone
adjustment), each with its own repeated column header row - parsing
re-enters detail mode on every repeated header rather than assuming one
per box. Boxes 6/7 (net sales/purchases) repeat the same underlying
transactions as 1/4 without a VAT column, so they're skipped as
duplicates rather than double-counted. The workbook's third sheet,
"Transactions by Tax Rate", covers largely the same transactions grouped
by VAT rate instead of by box - not natively parsed, since box 1/4's own
detail already covers what VAT Reconciliation needs; it still uploads
fine as an ordinary generic-mapped file if a practice wants it for
something else.

Verified against six real periods for the same client (monthly and
quarterly, spanning two tax years) after two further real-data bugs
surfaced parsing was originally blind to:

- **A longer (quarterly) period's export shifts every column one place
  right** - it inserts an extra leading column holding the *current* box
  number, repeated on every single row of that box's section (not just
  its header), where a shorter (monthly) period's export puts the actual
  Date value there instead. Fixed-column reading turned this into a
  double bug: a "does this cell say 'Box N'" check kept matching on
  every ordinary data row (since that leading column repeats the label
  for 160+ rows straight), immediately discarding each one as a false
  "new section boundary." Parsing no longer trusts a fixed column at
  all: every header row is found by content (`Date` immediately followed
  by `Account`, wherever that pair actually sits), each one's data is
  read relative to *its own* column offset, and which box a header
  belongs to is resolved by scanning backwards for the nearest `Box N`
  cell anywhere in the sheet - correct whether that cell appears once or
  is repeated down every row of the section.
- **A Northern Ireland/EU acquisition affects boxes 2 and 4 (and 9) from
  the same underlying transaction**, so the export cross-references it
  into the Box 4 section as a duplicated pair of tax-rate sub-groups
  sharing the identical VAT figure - "EC Acquisitions (NN%)" (the
  acquisition-due side, genuinely Box 2's own transaction) immediately
  followed by "EC Acquisitions (NN%) Reclaimed VAT" (the actual Box 4
  input-VAT reclaim). Collecting both double-counted it into Box 4's
  total by exactly that transaction's VAT amount - a real file's Box 4
  sum came out £33.38 over its own VAT Return summary because of this
  one pair. Only the "Reclaimed VAT" sub-group is counted now.

All six files' Box 1 and Box 4 VAT totals now tie out exactly to the same
file's own VAT Return box summary.

**Matching** cascades through five passes per box, strongest and least
ambiguous first: (1) invoice/reference number alone (deliberately not
gated on amount, so a real invoice with the *wrong* VAT amount posted
against it is still recognised as the same transaction and its
variance reported, rather than showing up as two unrelated "unmatched"
rows); (2) date + amount (within the configured tolerance) + contact;
(3) amount + contact alone, flagged `(verify)` since it's the least
certain one-to-one pass. Box 1 is matched first and claims its General
Ledger rows before Box 4 runs against what's left, so a sales
transaction can never also get claimed as a purchase; whatever General
Ledger activity neither box's filed return accounts for is reported
once, as its own **General Ledger Coverage** check - not duplicated as
a false "exception" under both boxes just because a sale doesn't appear
in the purchases detail (or vice versa).

**Cash-basis combination matching** (passes 4 and 5, Cash basis only):
a genuine cash-accounting shape where the two sides split a single VAT
amount differently doesn't fit a one-to-one pass at all - an invoice
recognised piecemeal in the General Ledger as it was actually paid in
instalments, filed as one line; or the reverse, filed at a finer grain
than the General Ledger posted it. Both directions are searched, same
contact required, no date requirement (matching Cash basis's own date
tolerance): (4) a still-unmatched filed row against a **combination of
several remaining General Ledger rows** summing to it; (5), run once
after every filed row has had its turn, the mirror case - a still-
unclaimed General Ledger row against a **combination of several
still-unmatched filed rows** summing to it. Pass 4 always gets first
claim on a row either pass could explain, so the outcome stays
deterministic. Bounded on every axis so a large same-contact cluster
can't turn into a runaway search: only the 25 rows closest in amount to
the target are even considered, combinations are capped at 8 rows,
sizes are tried smallest-first with an immediate return on the first
valid combination found, and a hard ceiling on combinations examined
guarantees the search always terminates quickly regardless of input
shape (see `MAX_COMBINATION_SIZE`/`MAX_COMBINATION_CANDIDATES`/
`MAX_COMBINATIONS_EXAMINED` in `reconciliation/vat_reconciliation.py`). A combination
match's row in the matched detail shows `Match basis` as "combined GL
postings, cash basis (N legs)" or "combined filed items, cash basis (N
items)", with the combined side's date/reference fields summarised
(a joined reference list, and either the shared date or a "N dates
(earliest to latest)" note) rather than picking one row's values
arbitrarily. Never attempted under Accrual basis: there, a split VAT
amount is more likely a real discrepancy than a legitimate
combination, and silently combining it away would hide that.

Same "read the GL in depth, surface the assumption" treatment applied to
FAR/control accounts/the nominal matrix, translated here:

- **Full matched-pairs detail**: each box's result now attaches every
  matched GL-row/filed-return-row pair - not just the exceptions - as
  `matched_detail` (a new field on `ReconResult`, generic enough that any
  check can use it: extra_detail was already the exceptions table, this
  is the proof behind "142 matched" so it's never just a trusted number).
  Each pair also shows its **implied VAT rate** (VAT ÷ net, from the
  actual GL posting) - when one doesn't correspond to a standard UK rate
  (0%/5%/20%), that's stated in the box's message. Advisory only, same
  discipline as FAR's system-estimated depreciation: never flips a box
  to "review" by itself, since a partial-exemption or flat-rate-scheme
  client can legitimately post other rates.
- **Suggested box for General Ledger Coverage gaps**
  (`_suggest_box_for_gl_coverage_gap`): for a GL transaction that matched neither box, checks that SAME
  contact's other GL transactions that DID match - this client's own
  pattern, not a guess, the same approach as FAR's capex suggestion,
  control accounts' miscoding suggestion, and the nominal matrix's
  unallocated-transaction suggestion. Only suggested when one box
  clearly dominates that contact's matched history (a real majority,
  over a real sample). Runs as its own check ("VAT Recon - suggested box
  for unmatched General Ledger items") with a candidate table; never
  moves or matches anything itself.

**Settings** (saved per job): **VAT Accounting Basis** (Accrual - the
General Ledger's own transaction/invoice date; Cash - a payment date
column when the export actually has one, falling back to the
transaction date row-by-row where it doesn't) picks which date the
date-based matching pass compares against. **VAT Matching Tolerance**
(Exact Match, or a small £ tolerance) sets how close two amounts need
to be to count as the same transaction - and doubles as the threshold
below which a found match's residual difference isn't worth flagging
as a variance in the first place.

This is the first of a small family of these - see PAYE Reconciliation
next, same shape: its own dedicated section, its own settings,
testable on its own before it's relied on.

### PAYE Reconciliation workspace

BrightPay payroll data matched against the General Ledger. Built
against a real client's exports (BrightPay's Payroll Summary, P32, and
Pensions reports, plus the matching Xero Account Transactions/Trial
Balance), which turned up two things worth knowing before reading the
design: this client's books had ~10 days of the year posted against a
BrightPay export covering the full year (the reconciliation correctly
reports that as "no General Ledger match" for almost everything - a
real gap in the books, not a bug), and there is no formal payroll
accrual journal at all - no Gross Wages or NI control account exists;
net pay is paid straight to each employee (contact = employee name,
no reference numbers), and PAYE/NI and pension are each paid to HMRC/
the provider as one lump sum a month. The engine is built around that
reality rather than an assumed textbook chart of accounts:

- **Net Pay** is reconciled **employee-by-employee-by-month**: each
  BrightPay employee/month is matched against a General Ledger posting
  by contact name (fuzzy - first and last word, so BrightPay's full
  legal name "Jamie Francis Doe" still matches a ledger contact of
  "Jamie Doe") and amount, searching the *whole* ledger rather than
  one assumed account, since a bookkeeper coding things differently
  than expected is exactly the scenario this needs to survive.
- **HMRC PAYE & NI** and **Pension Contributions** are reconciled as
  **monthly company-wide totals** - P32's "Amount due" and each
  month's total employee+employer pension contribution, matched
  against a General Ledger posting whose contact looks like HMRC or a
  pension provider (a short built-in keyword list per check, same
  pattern as `vat_control_names` in the checks table above). There's
  no per-employee trace of either in real books, so matching at
  employee level isn't meaningful for these two.

No reference/invoice numbers exist anywhere in this domain - BrightPay
doesn't generate them and neither does a bank payment run - so
matching is a single pass: contact + amount within tolerance, picking
whichever candidate's date is closest when more than one qualifies
(**Date window**, a setting: how many days after the period end to
search - HMRC and pension payments trail the tax month by days to
weeks, never land the same day), and never letting one General Ledger
posting settle two different months.

Two distinct things can put a same-contact, same-amount posting in the
ledger, and only one of them is a real payment: a **cash settlement**
(money that actually left the bank) or an **accrual booking** (an
invoice or bill recorded as owed, with no payment yet). Found by
inspecting a real export directly: an invoice raised in March and paid
in April shows up as two separate ledger rows on two different dates,
and a second invoice with no payment row at all by year end is
genuinely still outstanding. Confusing the two would let an unpaid
invoice masquerade as a paid one, or split one real payment's two
double-entry legs (same contact, same date, equal-and-opposite
debit/credit - Xero lists a payment once per account it touches) into
what looks like two payments. So before matching, the General Ledger
pool is narrowed using Xero's own `Source` column: rows reading
"Payment", "Receivable Payment", "Spend Money" or "Receive Money" are
kept as cash-settlement candidates; rows like "Payable Invoice" or a
manual journal are excluded as accrual-only. What survives that filter
is then deduplicated by (date, contact, amount) to collapse a single
payment's two double-entry legs into one candidate. **This assumption
is never applied silently** - every PAYE Recon result message states
how many postings were excluded as accrual-only, so a preparer can
check the judgement call rather than just trust it. If a General
Ledger upload doesn't carry a `Source` column at all, the system says
so plainly in the message and falls back to treating every same-
contact posting as a candidate, rather than guessing.

An item that doesn't find a within-tolerance match still gets the
*nearest same-contact posting* reported as a diagnostic (ignoring
amount) - "no match" alone is rarely as useful to a preparer as "here's
the closest thing, look at the difference yourself".

**Three uploads**, auto-detected from BrightPay's own column layout
(no mapping step, the same way a genuine Xero export auto-confirms) -
Payroll Summary, P32, and Pensions. **No separate General Ledger
upload**: this workspace reuses the job's existing Nominal Activity /
General Ledger Detail upload rather than asking for the same file
twice. A client's tax year can span more than one BrightPay export
(a new one each BrightPay tax year); upload as many as needed, they're
combined automatically the same way VAT Reconciliation's filed-return
uploads are.

### AI-assisted reconciliation notes (opt-in)

Off by default. When a practice turns it on for a template
(`ai_reconciliation_notes.enabled` in that template's config), every check
flagged `review`/`error` gets one more attempt at being useful: a short
suggestion from an LLM (`app/review/reconciliation_agent.py`, via the Anthropic
API), shown as a distinctly-styled "AI-ASSISTED NOTE" block on that
check's sheet, right below the deterministic detail tables.

What it's given is exactly what a reviewer already sees on that sheet -
the flagged check's own message and detail table, any `extra_detail` a
check attaches (e.g. the VAT cross-check's candidate nominal postings),
and the practice's own instruction note for that report type (see
Uploading above) - nothing it wasn't already shown elsewhere. It's told
explicitly to hedge, cite only what's in the data it was given, and
respond with a fixed marker if it has nothing useful to add (in which
case no note is written at all - it doesn't pad output for the sake of
it).

This is deliberately kept separate from the deterministic engine:
`reconciliation/recon.py` and friends make no API calls and never will; `ReconResult`
just carries an extra `ai_note` field that the generate pipeline (`app/pipeline/generate.py`) fills
in from outside, after all the real checks have already run and produced
their real numbers. A note is a hint for the reviewer, not a finding -
every number in the workbook is exactly what the deterministic checks
computed, with or without this feature on. Any failure (missing API key,
API error, timeout) degrades to no note - or a diagnosable one-line
message in its place - never to a broken generation.

Requires `ANTHROPIC_API_KEY` as an environment variable (see Running it /
Deployment below) only if the feature is actually turned on for a
template; the app runs fully without it otherwise.

## Compliance checklist

Distilled from a real manual-job review checklist covering fixed assets,
bank, stock, debtors, creditors, VAT, PAYE, pensions, loans, DLA, and
dividends - split into the two kinds of item it actually contains:

**Data-driven checks** (`app/review/compliance_checks.py`) - answerable from data
already ingested, so the system flags them automatically:

| Check | What it does |
|---|---|
| Directors' loan account review | Flags any calendar month where net DLA withdrawals exceed £10,000 (the point HMRC treats it as a loan needing a benefit-in-kind/interest review, not routine drawings), and - separately - flags an S455 consideration with a drafted year-end balance note whenever the account is in debit (the director owes the company) |
| Dividend vs distributable reserves review | Compares dividends declared this year against retained earnings b/fwd + this year's profit; flags a potential unlawful dividend if declared amounts exceed what's available |
| Petty cash running balance review | Rolls the petty cash account's balance forward transaction by transaction through the year; flags any point it goes negative (physically impossible for cash, so it means a mis-dated/mis-posted entry or cash fronted by the business) |
| Loan facility review | Detects Bounce Back Loan / Hire Purchase / Bank Loan-style accounts and lists the specific checklist points that apply to each (BBL's 12-month interest holiday, HP's within/after-one-year split, agreement/statement received) - a reminder, not a computed check, since there's no repayment schedule or agreement in the data this system has |
| Going concern indicators (`app/review/going_concern.py`) | Negative net current assets (a working-capital deficit) and negative net assets (balance sheet insolvency), from the already-derived Balance Sheet statement - purely an arithmetic fact about the balance sheet shape, explicitly never presented as a verdict on going concern itself, which needs judgement and forward-looking information this system has no way to derive from historical accounting data alone |
| Related party transactions (`app/review/related_party_transactions.py`) | Postings to a contact already identified as a related party (from Directors' Loan Account activity) landing on some other account - candidates for FRS 102 Section 33 disclosure. Explicitly not a completeness check - only catches a related party who also transacted through the DLA this year, since that's the only source of related-party identity this system has |

**Manual checklist tab** (`app/workbook/sheets/review.py: build_compliance_checklist_sheet`,
config key `compliance_checklist`) - a static, editable pro-forma sheet
for everything in that source checklist that *can't* be answered from
data: "was the HP agreement received?", "does the CT liability agree to
the HMRC online account?", "was a bank statement received for every
account?". ~28 items across fixed assets, bank, stock, debtors,
creditors, VAT, PAYE/wages, pensions, loans, DLA, dividends, government
grants, and corporation tax, each with a blank Status and Notes column for
the preparer to complete. Deliberately doesn't repeat anything the
data-driven checks above already cover.

## Statutory filing deadlines

Built from `app/review/statutory_deadlines.py`: a real job file always states
somewhere when the accounts and Corporation Tax return are due - this
system had nowhere at all for that until now, despite needing nothing
but the period end date already set when the job was created. Computes
three dates for an ordinary UK private limited company:

- **Companies House accounts filing deadline** - normally 9 months after
  the period end, but governed by the Companies Act 2006 s.442
  Accounting Reference Date rule: if the period end is itself the last
  day of its calendar month (e.g. 31 December, or 28 February in a
  non-leap year), the deadline is the *last day* of the target month 9
  months later - regardless of how many days that month actually has -
  not just the same day-of-month. Both cases are handled explicitly
  (`_add_months_ch_style`), since getting this wrong silently would be
  worse than not having the feature at all.
- **Corporation Tax return (CT600) filing deadline** - 12 months after
  the period end, HMRC's plain anniversary date (no ARD-style special
  case).
- **Corporation Tax payment deadline** - 9 months and 1 day after the
  period end - stated explicitly as assuming the company pays by a
  single instalment (augmented profits under £1.5m, scaled down for a
  short period or associated companies), not the quarterly instalment
  regime a large company must use instead.

Always status `ok` (these are facts, not findings), so it never gets in
the way of what actually needs review - just states the three dates on
the Index sheet and its own schedule. Deliberately doesn't attempt a
first set of accounts (its own 21-months-from-incorporation rule) or the
confirmation statement (due from the incorporation/last-statement
anniversary, not the accounting period) - neither is derivable from the
job's period dates alone, and guessing either would be worse than
leaving it out.

## P&L Variance Review

Built from `app/review/pl_variance.py` - every Profit & Loss account, current
vs comparative year, flagged if it moves beyond materiality (same
mechanics as the TB-wide variance analysis, scoped to just the P&L this
time), with two pieces of context a bare two-column variance table can't
give a reviewer on its own:

**Which contacts/nominal codes are actually driving a flagged
movement.** For every contact who posted to a flagged account this year,
shows every OTHER nominal code that same contact also posted to
(`extra_detail`, "posted to multiple codes") - the shape a genuine
misallocation usually leaves behind (a supplier's invoice coded to the
wrong overhead line), though just as often it's a contact whose spend
genuinely spans several real categories. Left for the reviewer to judge
which; a contact who only ever posted to the one flagged account isn't
shown at all, since there's nothing to compare.

**Whether this year's swing has happened before for THIS client.** A
single job only ever sees two years (current vs comparative) - it has no
way to tell a recurring seasonal pattern from a first-time anomaly.
Solved with a small year-on-year history kept per client
(`client["pl_history"]`, keyed by accounting year-end): every time the
review runs, this year's own account figures are snapshotted into it
(`pl_variance.snapshot_into_history`), and the next job for the same
client checks its own flagged accounts against that history
(`pl_variance.annotate_with_history`) - "Recurring - flagged in N of M
prior year(s) too - may be normal for this client" vs "New this year -
not flagged in N prior year(s) on record" vs "No prior-year history yet"
for a client's first job. Purely descriptive, same as everything else in
this system - it tells the reviewer what's on record, never an automatic
accept/reject.

**Runnable and viewable on its own**, same treatment as every other
standalone section: a "P&L Variance Review" card on the job page reuses
whatever Profit & Loss (uploaded directly, or derived from a Trial
Balance the same way the Profit & Loss/Balance Sheet sheets already are)
and Nominal Activity uploads are already confirmed, with its own "Run"
button independent of the full Generate pipeline - and also folds into
Generate itself as its own numbered sheet, same as every other check.

**A separate client-facing copy.** The internal review above is a
working-paper schedule - review status, materiality-driven flags, the
nominal-code investigation detail. `pl_variance.build_client_report`
builds a deliberately simpler standalone workbook meant to go straight to
the client for their own comment/confirmation: every P&L account in
normal P&L order (category, then account name), a one-line plain-English
comment only on the lines that moved meaningfully ("Increased by 17,000
(212%) compared to last year. First time this account has moved by this
much."), no internal jargon at all. Downloadable from the same card
(`GET /jobs/{id}/pl-variance/client-report`), computed fresh on every
download so it always reflects whatever's currently uploaded - it
deliberately does NOT touch the client's history snapshot, so pulling a
client copy never silently affects next year's comparison; only an
explicit "Run" on the review itself records one.
