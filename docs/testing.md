# Testing

What the tests cover and how to run them. Part of the documentation set: see the [README](../README.md).

## How the tests are laid out

The folders under `tests/` mirror the packages under `app/`: `tests/reconciliation/` tests `app/reconciliation/`, and so
on. Two folders need a real Postgres database and are skipped automatically when none is reachable: `tests/storage/`
(the storage layer directly) and `tests/web/` (the HTTP routes, grouped by area: accounts, admin, access control,
deletion, clients, uploads, VAT, generate, standalone checks, Xero). They share one `http_client` fixture in
`tests/conftest.py`, which builds a throwaway schema per test. `tests/architecture/` keeps the package layering
honest (see [ARCHITECTURE.md](ARCHITECTURE.md)), and `tests/regression/` checks the generated paper against a real
client's files when they exist on the machine (it skips itself elsewhere).

```bash
pytest --ignore=tests/web --ignore=tests/storage          # everything that needs no database
TEST_DATABASE_URL=postgresql://... pytest                 # the whole suite, including the database-backed tests
```

The notes below describe what each area of the suite proves. File names are the current ones.

## Tests

```bash
pytest tests/ -v
```

`tests/pipeline/test_end_to_end.py` runs the full pipeline (parse → reconcile → build
workbook) against `sample_data/`, which mirrors the real Xero export
structures (grouped reports, embedded comparative TB, un-evaluated formula
subtotals) for a fictional client - no real client data is in this repo.

`tests/workbook/test_formulas.py` additionally verifies the formula-linked schedules
recalculate correctly, using the `formulas` library (a real, independent
Excel formula evaluator) rather than trusting that a formula string merely
looks right - see "Formula-linked schedules" above. It's skipped
automatically unless that dev-only dependency is installed:

```bash
pip install -r requirements-dev.txt
pytest tests/ -v
```

`tests/reconciliation/test_fixed_assets.py` covers the fixed asset register robustness
features directly (in-memory DataFrames, no database): the transaction-
level additions detail behind a category's total, the system-estimated
depreciation columns (specific-before-generic keyword matching, period
proration, never itself flagging a category "review"), the capex-
miscoding suggestion (client's-own-category vocabulary, the generic
fallback vocabulary for a client with no fixed asset categories yet,
threshold filtering, and correctly ignoring postings already coded to a
fixed asset account), the "Disposed?" text-column regression above -
"No"/"Yes"/"Y"/"true"/"1" and a real Python `bool` all parsed correctly
in either direction - and the disposal asset-ID suggestion above: a
clean unique match, the ambiguous-between-two-similar-assets case left
blank, the no-match case left blank, the preparer-owned "Matched to
asset ID (to complete)" column staying untouched, and the full
`asset_level_rollforward` wiring end-to-end.

`tests/reconciliation/test_bank_reconciliation.py` covers `recon.bank_reconciliation`'s
account-name matching directly (in-memory DataFrames, no database): an
exact name match, the fuzzy-match regression above (a statement account
name that's a substring of - or contains - the TB's actual account name
now ties out correctly), the ambiguous-match case correctly refusing to
guess when a fuzzy match could hit more than one TB account, a statement
account with no TB match at all reporting its full balance as a
variance, and the "n/a" case with no bank statement uploaded.

`tests/reconciliation/test_control_accounts.py` covers the control account rollforward
robustness features directly (in-memory DataFrames, no database): the
movement transaction detail, the movement-by-contact breakdown appearing
only when there's no aged-listing breakdown to conflict with, the
control-account miscoding suggestion - including the regression case
that matters most, that a normal double-entry contra-leg (a receipt
through Bank, an invoice's Sales leg) is never mistaken for a miscoding,
and the aged-listing-wins-regardless-of-account-order regression above -
and account-type discovery covering Prepayment/Inventory/Non-current
Asset/Non-current Liability while still excluding Fixed Asset (which
gets its own dedicated treatment elsewhere).

`tests/reconciliation/test_nominal_matrix.py` covers the nominal analysis matrix
robustness features directly (in-memory DataFrames, no database): the
OTHER-bucket breakdown, the regression case that UNALLOCATED itself
folding into OTHER (with enough distinct contra accounts) is never
double-reported alongside its own already-stated message clause, the
material-OTHER note never flipping status to "review" by itself, and the
unallocated-transaction suggestion (a dominant contact history producing
a suggestion, a 50/50 split or too little history correctly producing
none).

`tests/review/test_statutory_deadlines.py` covers the filing deadline
calculator's date arithmetic directly (pure functions, no data or
database at all): the Companies House Accounting Reference Date special
case for a period end that IS the last day of its calendar month
(31 December, 28 February in a non-leap year) landing on the last day of
the target month rather than the same day-of-month, the plain case where
it isn't, and that HMRC's CT600/CT payment deadlines don't share that
special case.

`tests/reconciliation/test_accruals_prepayments.py` covers the consolidated Accruals &
Prepayments schedule directly (in-memory DataFrames, no database):
discovering Prepayment-typed and accrual-named accounts, excluding an
account already covered by its own dedicated schedule ("Accrued
Corporation Tax") to avoid double-counting the same balance, flagging a
line that doesn't tie to the TB, and the transaction-level detail behind
each line's movement.

`tests/review/test_going_concern.py` covers the Going Concern indicators check
directly (in-memory DataFrames, no database): a healthy balance sheet
producing no flags, both indicators firing together, a working-capital
deficit that doesn't imply negative net assets overall producing only
one flag - and specifically the sign-convention regression that matters
most, since `financial_statements.build_bs_statement`'s own "Current
liabilities" line is displayed flipped to a positive number (not
negative the way "NET ASSETS" is genuinely signed) - a real bug found
and fixed while building this feature, which would otherwise have
silently inverted the whole analysis.

`tests/review/test_related_party_transactions.py` covers the Related Party
Transactions check directly (in-memory DataFrames, no database): a
posting to a DLA-identified contact landing outside the DLA account
correctly flagged, the double-entry contra-leg of that same posting
correctly deduplicated rather than counted twice, an unrelated contact
and a below-threshold posting both correctly ignored, and "n/a" when
there's no DLA account or no named DLA contacts to build a related-party
list from at all.

`tests/ingest/test_document_detection.py` covers the auto-detection/PDF-extraction
unit logic directly (no database needed): Xero-native matching, the
column-corruption regression (see git history - a failed Xero-native
parse attempt used to permanently corrupt a file's cached column headers
for every later use on the same upload), report-type/platform/period
guessing, and PDF table extraction (including a scanned/no-table PDF
raising a clear error). Its PDF cases build a real test PDF via
`reportlab`, a dev-only dependency (`requirements-dev.txt`) - they skip
automatically if it isn't installed. Also covers the `format="mixed"`
date-parsing regression (see "Upload safety" above): an ISO date in a
generic-mapped upload's first row no longer swaps day/month on later
rows in the same column, and a genuinely ambiguous UK-style date still
reads day-first as intended.

`tests/reconciliation/test_recon_vat.py` covers the VAT cross-check's candidate-
reconciling-items enhancement in isolation (in-memory DataFrames, no
database) - flagged vs. ok, with/without nominal activity, matching vs.
non-matching postings.

`tests/reconciliation/test_vat_reconciliation.py` covers the VAT Reconciliation
workspace's matching engine directly (in-memory DataFrames, no
database): the three one-to-one passes in isolation (reference match
ignoring amount tolerance and still surfacing the variance, the date/
amount/contact and amount/contact fallback passes, tolerance absorbing
small differences without hiding genuine ones), cash vs accrual basis
changing which pass a match resolves through, each General Ledger row
claimed at most once, Box 1/Box 4 sharing one pool without cross-box
false positives, and multi-file `Source File` tagging surviving into
the unmatched-items table - plus the matched-detail/implied-VAT-rate
advisory (a non-standard rate stated in the message without flipping
status) and the GL-coverage-gap box suggestion (a dominant contact
history producing a suggestion, too little or too mixed history
correctly producing none). Also covers the cash-basis combination-
matching passes both directions (several filed rows summing to one GL
posting, and several GL legs summing to one filed line - both to a
`Match basis` naming the combination), that combination matching is
Accrual-basis-only, never crosses contacts, never reuses a row a
one-to-one pass already claimed earlier in the same run, and respects
the configured tolerance on the combined total.

`tests/ingest/test_brightpay_reports.py` covers the BrightPay native report
parsers directly (in-memory CSV text, no database): one row per employee
per month for Payroll Summary and Pensions with TOTAL rows and the
trailing annual-summary block correctly excluded, one row per tax month
for P32, native-detection returning the right report type per file (and
`None` for an unrelated file), and a clear error rather than silent
garbage when a file's shape doesn't match.

`tests/reconciliation/test_paye_reconciliation.py` covers the PAYE Reconciliation
workspace's matching engine directly (in-memory DataFrames, no
database): fuzzy employee-name matching (BrightPay's full legal name vs
a shorter General Ledger contact), the double-entry-leg deduplication
found by testing against a real export, zero-net-pay months correctly
skipped, the date window as a hard requirement (not a soft preference -
a regression test for a real bug caught while writing these tests),
tolerance absorbing small differences, HMRC/pension keyword-contact
matching, monthly aggregation across employees for pension, the
closest-same-contact diagnostic on an unmatched item, the cash-
settlement-vs-accrual-only filter (an unpaid invoice correctly excluded
rather than falsely matched, an invoice paid on a separate later date
correctly matching only via its payment row, and the graceful fallback
- with its own stated-in-the-message warning - when a General Ledger
upload doesn't carry a `Source` column at all).

`tests/review/test_reconciliation_agent.py` covers the AI-assisted-notes agent
directly, with the Anthropic client mocked throughout - no test in this
suite ever calls the real API. Verifies the contract that must hold no
matter what a model says: no API key degrades to a diagnosable message
rather than silence, an API error degrades to a note rather than a raise,
and the "nothing useful to add" marker becomes an empty note rather than
clutter.

`tests/pipeline/test_serialization.py` covers `app/pipeline/serialization.py`'s `jsonable`/`df_to_records`/
`df_columns` conversion directly (no database needed): a real Timestamp, NaN, and numpy
scalars all convert correctly, the `pd.NaT` regression above - a bare
`NaT` now converts to `None` instead of reaching `json.dumps()`
unconverted - and the jsonb key-order regression below: `df_columns`
captures a DataFrame's real column order, and `recon_result_to_dict`
stores it alongside every one of its three tables.

The database-backed tests (`tests/storage/` and `tests/web/`) exercise the Postgres-backed storage
layer, the full practice -> template -> client -> job -> upload ->
generate -> download HTTP flow (including a bulk upload of mixed Xero/
CSV/PDF files walked through the auto-detect confirm chain, a multi-sheet
workbook expanding into one upload per sheet, the SSE progress stream
reporting all ten generate steps in order and leaving the job in the same
generated state as the classic POST route, the VAT Reconciliation
workspace end to end (General Ledger + two multi-file Filed Return
uploads, settings, the standalone Run button, and the same results
landing in the generated workbook's own tabs), cash-basis combination
matching through the same real upload -> mapping-confirm -> run path
(both directions - several GL legs summing to one filed row, and several
filed rows summing to one GL row - plus the missing-date-column
regression above), the PAYE Reconciliation
workspace end to end (a Xero-native General Ledger upload plus three
auto-detected BrightPay uploads, settings, the standalone Run button,
results landing in the generated workbook's own tabs), Control Accounts,
Debtors & Creditors, the Fixed Asset Register, and Bank Reconciliation as
their own standalone sections end to end (reusing the job's existing
Trial Balance/Nominal Activity/Aged Debtors/Aged Creditors/Fixed Asset
Register/Bank Closing Statement uploads rather than needing any of their
own, each with its own independent "Run" button and results shown on the
job page - the Fixed Asset Register test also confirms a disposed asset
from a real upload is correctly excluded from the still-held schedule,
the regression case for the "Disposed?" text-column bug above), the
Nominal Analysis Matrix and Accruals & Prepayments schedule first through
a full Generate run (a Xero-native "Account Transactions" export with 14
rows against one account exercises the OTHER-bucket top-10 cap, a multi-
code-split "and N more" related-account entry, an unallocated entry, and
a dominant-history suggestion, alongside a clean single-row account as an
"ok" contrast; a generic-mapped TB/nominal activity pair exercises
Accruals & Prepayments' prepayment/accrual discovery and its exclude-
keyword logic - an "Accrued Expenses" account that's actually a VAT
account correctly left out of the schedule entirely) and then as their
own standalone sections (same reused-fixture data, now via their own
"Run" buttons - this test also asserts the real Postgres-stored
`detail_columns` order directly, the regression case for the jsonb key-
order bug below, not just that the right cell values are present), and
- with a mocked Anthropic client - an AI-assisted note actually reaching the downloaded
workbook end to end), the Practice/
Clients/Client/Job breadcrumb chain
and the job page's sticky section-jump nav (see "Navigation" above), and
the access-control model (signup, login, wrong
password, unauthenticated redirect, a preparer scoped to only their
granted clients, a manager blocked from user management, and cross-
practice access denied) against a real (throwaway) Postgres schema
- the part of the app the other tests never touch, since they all work
with in-memory DataFrames/fixtures directly. It's skipped automatically
if no test database is reachable; point `TEST_DATABASE_URL` at one (or
run Postgres locally on the default port with a `wpa_test`/`wpa_test`
role and database) to run it.
