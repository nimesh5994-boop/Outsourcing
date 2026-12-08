# Schedules and reconciliations

The schedules built from the trial balance and ledger, one section each. Part of the documentation set: see the [README](../README.md).

## Nominal analysis matrix

Built from `app/reconciliation/nominal_matrix.py`: for a chosen account (Bank, or the
accounts with the most transaction volume by default), every transaction
is allocated to its contra nominal code as a matrix column - the pattern
used in schedules like "Bank Receipt Analysis" / "Purchases & Expenses"
in the real working paper - so a reviewer sees at a glance where the
money went. Requires a Xero Account Transactions export (its "Related
account" field is what makes contra-account allocation possible at all);
generic-mapped uploads won't have this schedule. Contra accounts beyond
the top 10 by value are folded into a single OTHER column so the matrix
stays readable, and any transaction with no contra code at all is
flagged UNALLOCATED.

Two more features, same "read the GL in depth, surface the assumption"
philosophy as FAR and control accounts above:

**What's actually inside OTHER**: every matrix now attaches, as
`extra_detail`, exactly which contra accounts got folded together - each
with its own net amount and transaction count - so OTHER is never a dead
end for a reviewer. When one of those folded-in accounts is itself
individually material (> £500), the result message says so explicitly:
folding into OTHER is purely a display-column cap, not a materiality
judgement, and a large contra account that only missed the top-10 cut
shouldn't read as immaterial. Advisory only - like FAR's system-estimated
depreciation, this never by itself flags the matrix "review".

**Suggested allocations for unallocated transactions**
(`suggest_unallocated_reallocations`): for a transaction with no contra
code at all, checks that SAME contact's other, already-allocated
transactions on the same account - this client's own transaction
history, not a generic guess, the same "client's own data as vocabulary"
approach as FAR's capex suggestion and control accounts' miscoding
suggestion. Only suggested when one contra account clearly dominates
that contact's history (a real majority, over a real sample) - otherwise
left as a genuine unallocated item with no guess attached. Runs as its
own check across every matrix account with a candidate table of exactly
what's suggested and why; never allocates anything itself.

**Runnable and viewable on its own**, same treatment as every other
standalone section: a "Nominal Analysis Matrix" card on the job page
reuses whatever Trial Balance/Nominal Activity uploads are already
confirmed for the job and has its own "Run Nominal Matrix" button,
computing and showing every account's matrix - plus the suggested-
reallocations check - independently of the full Generate pipeline and
of every other section. Still needs the Xero-native Nominal Activity
export described above; a generic-mapped one comes back with no
matrices to show rather than erroring.

## Control account rollforwards

Built from `app/reconciliation/control_accounts.py`: for every balance-sheet account
with nominal-ledger detail, balance b/fwd + movements during the year
should equal balance c/fwd per the current year TB - any difference is
exactly what needs journalling or investigating. Debtors/creditors
control accounts also carry the full aged listing as a breakdown of the
closing balance, so a reader sees what the balance is actually made up
of, not just its total. Covers every standard Xero balance-sheet account
type with a rollforward that makes sense generically - Current Asset,
Current Liability, Liability, **Prepayment, Inventory, Non-current
Asset, Non-current Liability** - so a prepayment schedule, a stock
account, or a long-term loan each get the same rollforward as a trade
debtors control account, not just the handful of types this originally
shipped with. Fixed Asset accounts are deliberately excluded here - they
get their own, more sophisticated treatment in `reconciliation/fixed_assets.py` (see
below).

**Runnable and viewable on its own**, same treatment as VAT/PAYE
Reconciliation: a "Control Accounts" card on the job page reuses whatever
Trial Balance/Nominal Activity/Aged Debtors/Aged Creditors uploads are
already confirmed for the job (no separate upload for this section) and
has its own "Run Control Accounts" button, computing and showing every
account's rollforward - plus the possible-miscoding scan below -
independently of the full Generate pipeline and of every other section,
so a preparer can upload just the accounts they're working on and see
this specific check's real output straight away, rather than having to
wait through the whole 10-step pipeline (or have every other section's
inputs ready) just to look at one. The Debtors & Creditors aged-listing-
vs-TB check (below "What gets checked") gets the identical treatment as
its own card, separate from Control Accounts since it's a different
check on the same underlying accounts.

Two features - the same "read the GL in depth, surface the assumption"
philosophy applied to FAR above - make this more robust:

**The actual postings, not just the movement total**: every rollforward
now attaches the real nominal-activity transactions behind its single
"MOVEMENTS DURING YEAR" figure as `extra_detail`, so a preparer can check
real postings instead of trusting an aggregate.

**Movement-by-contact, for control accounts with no aged listing**: only
debtors/creditors get the authoritative closing-balance-by-party
breakdown (there's no independent aged listing for a Directors Loan or
Wages Control account). Every *other* control account now gets a
different, honestly-scoped view instead: the year's net movement grouped
by contact - explicitly labelled as the movement only, not the closing
balance make-up (there's no opening-balance-by-contact data to add to
it), and never checked against the TB the way the aged-listing breakdown
is, since it isn't a claim about the full balance.

**Possible postings coded to the wrong control account**
(`suggest_control_account_miscoding`): scans nominal activity for a
contact known to one control account (from its own postings this year,
plus - for debtors/creditors - the aged listing itself, independent
ground truth that doesn't depend on this year's postings at all) turning
up on a *different* balance-sheet control-account-shaped account above
materiality - e.g. a director's loan repayment coded to "Other
Creditors" instead of "Directors Loan Account". Deliberately never looks
at Bank or P&L accounts: in a double-entry export, a genuine transaction
already shows the same contact under at least one other account (an
invoice's contra is Sales, a receipt's contra is Bank) - that's normal,
not a miscoding, and flagging it would just be noise on every correctly-
coded posting. Runs as its own check with a candidate table of exactly
what matched and why; never reclassifies anything itself.

**The aged listing wins outright, not just by going first** - a real bug
found via a live smoke test with deliberately reversed account ordering:
a contact's "home" control account used to be built by iterating every
control account in TB row order and letting whichever one got there
first claim the contact, with this year's own postings on equal footing
with the aged listing. Since the very posting under test for miscoding
is itself one of "wherever they post this year", a single miscoded
posting sitting on an account that happened to be processed *before* the
contact's true (aged-listing) home could win that race and flip the
finding backwards - flagging the *correctly*-coded transaction on the
true home account as the anomaly, while missing the actual miscoding
entirely. Aged-listing home assignment now runs as its own pass, before
any posting-based fallback, so it wins outright regardless of account
order.

**Excludes opening-balance migration postings** - found live against a
real client's file, where every single one of 643 flagged "possible
miscodings" was actually every contact's migrated opening balance
landing on Xero's own generic "Opening Balance" suspense account, not a
genuine posting to another contact's control account. That account is
typed as a current asset/liability (so it otherwise passes the balance-
sheet-account filter above) but it's a shared clearing bucket for every
contact's historic-balance import by design, not "a different control
account this contact normally clears through" in any meaningful sense -
so postings to it are excluded outright now, using the same suspense/
migration keyword signal `reconciliation/fixed_assets.py` already uses (see below). The
whole 100%-false-positive finding disappeared entirely once excluded -
this check now correctly reports "ok" on that file instead of 643
candidates that were never worth a preparer's time.

## Fixed asset register

Built from `app/reconciliation/fixed_assets.py`, in two parts that work independently,
plus two features that make both of them more robust by reading the
General Ledger in depth rather than trusting the TB's own totals:

**Category-level** (always available, no upload needed): real charts of
accounts commonly split each fixed asset category into a cost/additions
code and a depreciation code (naming varies a lot in practice - some use
"COMPUTER EQUIPMENT - COST", others run words together with no separator
at all, e.g. "IT EQUIPMENT COST BROUGHT FORWARD" - both are handled by
stripping structural words like cost/additions/depreciation/brought/
forward wherever they appear, rather than matching a fixed suffix
pattern). Paired-up cost and depreciation accounts become a cost /
accumulated depreciation / NBV rollforward per category, cross-checked
against the TB, brought forward from the comparative TB.

**Asset-level** (needs a prior-year register upload - report type "Fixed
Asset Register", generic column mapping since there's no standard
software export for this): rolls each asset forward using its own
depreciation method (straight line or reducing balance) and rate,
flags nominal-activity transactions against fixed asset cost codes that
aren't yet in the register as candidate new additions, flags credit
movements on those codes as possible disposals to match and remove, and
reconciles the register's total NBV to the TB.

**Additions, shown as real transactions, not just a total**
(`far_additions_detail`): every debit posted during the year to a
category's cost code, listed line-by-line - date, reference, description,
contact, amount - attached below the category rollforward as its
`extra_detail` (both in the fallback sheet and the formula-linked one).
This is the first, no-inference step of making the register more robust:
anything the client's own chart of accounts already says is a fixed
asset shows up as a checkable addition, not just an aggregate a preparer
has to trust.

**Genuine addition vs. opening-balance migration** (`_addition_type`):
a debit to a fixed asset cost code looks identical in nominal activity
whether it's a real in-year purchase or a data-migration journal that
simply re-established a prior bookkeeping system's opening balances in
this one - found against real client data, where entries in a TB's own
"Opening Balance" section got flagged as additions needing review,
which was the right call (they do need reviewing) but misled a
preparer into looking for a purchase invoice that was never posted.
Every row in both additions tables (`far_additions_detail`'s category-
level listing and `asset_level_rollforward`'s "new additions" table)
now carries an "Addition type" label, using only signals the client's
own posting habits already carry - the same "client's own data as
vocabulary" idea as the capex-reclassification suggestion below: the
transaction's own description/reference text first (a genuine migration
entry is nearly always labelled as one - "Opening Balance", "B/Fwd",
"Data Migration", and similar), falling back to its date and source
type together when the text gives no clue (a migration is
characteristically a single journal struck within about two weeks of
the period start, not a Bill/Invoice/Spend Money transaction spread
through the year the way a real purchase is). Purely advisory - never
changes whether a row is counted, flagged, or included in the existing
"review" status, only which of the two explanations it's shown with, so
a preparer isn't misled about *why* something needs reviewing.

**System-estimated depreciation** (`DEFAULT_CATEGORY_DEPRECIATION`,
`_infer_category_rate`): each category's brought-forward cost/NBV is run
through a default depreciation rate and method inferred from the
category's own name (computer/IT equipment 25% reducing balance, motor
vehicles 25% reducing balance, fixtures/fittings/furniture 15% straight
line, plant/machinery/equipment 20% reducing balance, leasehold
improvements 10% straight line, buildings 2% straight line, 20% straight
line otherwise), prorated for a period shorter than a full year. Shown as
its own "System est." columns next to what's actually booked, and stated
in the result message every time - deliberately never a reason to flag a
category "review" by itself, since real accounting policies vary far too
much for a keyword-inferred rate to be authoritative. It's a sanity-check
number to look at, not a finding.

**Runnable and viewable on its own**, same treatment as VAT/PAYE
Reconciliation, Control Accounts, and Debtors & Creditors: a "Fixed Asset
Register" card on the job page reuses whatever Trial Balance/Nominal
Activity uploads are already confirmed for the job - the category-level
rollforward and the capex-miscoding scan need nothing else - and has its
own "Run Fixed Asset Register" button. The asset-level detail runs in
the same click; it additionally uses a prior-year Fixed Asset Register
upload when one is confirmed, and comes back "n/a" (rather than blocking
the other two checks) when it isn't yet. All three checks compute and
show independently of the full Generate pipeline and of every other
section, same "test one section on its own" workflow as the rest.

**Real "No" text in a "Disposed?" column no longer reads as disposed**:
a prior-year register uploaded as an actual file round-trips its
"Disposed?" column through the generic mapper as text, never a Python
`bool` - and `bool("No")` is exactly as `True` as `bool("Yes")`, since
any non-empty string is truthy. The old `asset_level_rollforward` did
`reg["disposed"].astype(bool)` directly on that text column, so a real
upload with an explicit "No" in every still-held row's `Disposed?` cell
silently marked *every* asset disposed, emptying the asset schedule
entirely - found via a live HTTP smoke test using a real upload rather
than the hand-built Python `bool` values every existing unit test passed
directly. `_parse_disposed_flag` now recognises actual affirmative text
("Yes", "Y", "True", "1", "Disposed", "Sold", "Written off" - case-
insensitive) as disposed and treats everything else (including "No",
blank, and an already-Python `False`) as not disposed.

**Suggested asset ID for a possible disposal**
(`_suggest_disposal_matches`): a credit movement on a fixed asset cost
code only tells a preparer *that* something was disposed, not *which*
register line it was - until now that meant reading the posting's own
description/reference text and comparing it against the register by eye,
every time. This does that comparison automatically, using the same
"client's own data as vocabulary" idea as the capex-reclassification
check below: it takes each still-held asset's own description in the
register, and checks whether that description's significant words show
up in the disposal posting's own description/reference text. A clean,
unique match ("Disposal - Ford Transit Van AB12 CDE sold at auction"
against a register line literally described "Ford Transit Van AB12
CDE") fills in a "Suggested asset ID" column with the match's reasoning
alongside it, right next to the existing preparer-owned "Matched to
asset ID (to complete)" column. Left blank - never a guess - whenever
nothing clears the match threshold, or whenever two or more still-held
assets score comparably well against the same posting (e.g. a fleet with
two near-identical "Ford Transit Van" entries distinguished only by
registration plate: if the disposal text doesn't repeat the plate, this
correctly can't tell which one was sold and says nothing rather than
picking one). Purely advisory: it never writes to "Matched to asset ID
(to complete)" and never marks anything disposed in the register itself
- that stays a preparer decision, same as the underlying "possible
disposals" flag always has been.

**Capital expenditure coded elsewhere**
(`suggest_capital_expenditure_reclassification`): the other direction -
scans nominal activity coded to an ordinary expense account (Xero's
Overhead/Direct Costs/Expense types) for postings above the £500
materiality threshold that look like capital expenditure someone
miscoded, e.g. a laptop put through "IT Costs" instead of "Computer
Equipment", or a van through "Repairs and Maintenance" instead of "Motor
Vehicles". The vocabulary it matches against is built from *this
client's own* fixed asset categories - both the TB's cost/depreciation
account names and, if uploaded, the prior year register's own category
column - topped up with a short list of generic capex nouns (laptop,
van, machinery, furniture, renovation, and similar). This is "nature of
business" read from what the client actually owns already, not a
generic industry guess: a garage's existing "Workshop Equipment"
category is what catches its own miscoded tool purchases; a different
client's categories catch different things. Runs as its own check
("Fixed asset register - possible capital expenditure coded elsewhere")
with a candidate table of exactly what matched and why - never
reclassifies anything itself, since a keyword match on a description is
a starting point for the preparer to check, not proof of capital nature.

**Word-boundary matching, and a stopword list wide enough to cover
generic accounting vocabulary** - two compounding bugs found live
against a real client's file that together produced 9 flagged postings,
8 of them false positives. First: matching was a plain substring check
(`keyword in text`), so the generic keyword "car" matched inside "CAREY"
(a contact's own company name, "Carey Transport"), and "van" matched
inside "ADVANCE" ("OFFICE RENT- ADVANCE-MAY-25") - neither posting had
anything to do with a vehicle. Now word-boundary matching (`\bcar\b`).
Second: this client's own fixed asset category "INVESTMENTS IN NON-
CURRENT FINANCIAL ASSETS" - a perfectly ordinary category - tokenises
word-by-word into "investments", "non", "current", "financial", none of
which say anything capex-specific once split from the rest of the
phrase; "financial" alone matched a routine audit fee's "financial
statements" description. The stopword list that filters out category-
derived words now also excludes this kind of generic accounting
vocabulary (current, financial, investment(s), value(s), total(s),
cost(s), capital, account(s), balance(s)) that a real category name can
easily contain without being distinctively about a fixed asset. Together
these cut the same file's flagged count from 9 to 1 - the one remaining
match ("VEHICLE (VAN) INSURANCE") is a genuine word match a preparer can
dismiss in seconds, not eight unrelated postings to wade through first.

## Bank Reconciliation (standalone section)

The simplest of the standalone sections - `recon.bank_reconciliation`
matches every account on the uploaded Bank Closing Statement to the
Trial Balance by account name and compares balance-for-balance, flagging
any account whose unreconciled variance exceeds materiality. Same
"runnable and viewable on its own" treatment as VAT/PAYE Reconciliation,
Control Accounts, Debtors & Creditors, and the Fixed Asset Register: a
"Bank Reconciliation" card on the job page reuses whatever Bank Closing
Statement/Trial Balance uploads are already confirmed for the job (no
separate upload for this section) and has its own "Run Bank
Reconciliation" button, computing and showing the result independently
of the full Generate pipeline and of every other section. Last of the
four sections built for the "every check open and testable on its own"
phase - every check on the job page (VAT/PAYE/FAR/Bank/Control
Accounts/Debtors/Creditors) can now be run and reviewed independently,
without needing every other section's inputs ready first.

**Fuzzy account-name matching actually works now** - a real bug found by
deep-testing this section with realistic (non-exact-match) data: the
account-name matcher always tried an exact match first, correctly, but
its substring-based fallback for the normal case where a bank
statement's account name doesn't read byte-for-byte identical to the
TB's (e.g. "NATWEST CURRENT ACCOUNT" on the statement vs "BANK -
NATWEST CURRENT ACCOUNT" in the TB) was gated behind a `bank_account_
names` parameter that no caller anywhere in the app ever actually
passed - and even when supplied, its own content played no part in the
match; it was purely an always-off toggle. So the fallback was dead
code: any client whose bank export named its accounts even slightly
differently from the TB got a bogus "unreconciled" finding for the
account's *entire* balance, every single time, rather than a clean tie-
out. Fixed by making the substring fallback available unconditionally
(no parameter to wire up) - but only when it identifies exactly ONE TB
account: a bare "Bank" fuzzy-matching both a "Bank Current Account" and
a "Bank Deposit Account" must never be silently summed into a
meaningless combined balance, so an ambiguous match is left unresolved
(reported as a full variance, same as no match at all) rather than
guessed.

## Accruals & Prepayments schedule

Built from `app/reconciliation/accruals_prepayments.py` - a section every real working
paper file has, that this system had no equivalent of at all until now.
Widening `reconciliation/control_accounts.py`'s account-type coverage to include
Prepayment (see "Control account rollforwards" above) already gives a
prepayment account its own individual rollforward tab; this is the
other view a preparer also expects - every prepayment and accrual line
side by side in **one consolidated table**, not scattered one-tab-per-
account, the same two-views relationship reconciliation/fixed_assets.py already has
between its category summary and its asset-level detail.

Two categories, found differently since Xero doesn't have a distinct
"Accrual" account type the way it has a genuine "Prepayment" one:
**Prepayments** are TB accounts of that exact Xero account type - no
ambiguity, the platform already says what these are. **Accruals** are
Current Liability accounts whose name reads like one (specific keyword
phrases - "accrued expenses", "accruals", and similar - the same
reasoning as `reconciliation/control_accounts.py`'s debtor/creditor keyword matching:
a loose "accrue" substring would also catch "Accrued Corporation Tax",
which already has its own dedicated CT schedule and is deliberately
excluded here to avoid double-counting the same balance under two
schedules).

Each line rolls forward - balance b/fwd + movement = balance c/fwd,
checked against the TB, flagged if it doesn't tie - and the actual
nominal-activity postings behind every line's movement are attached as
`extra_detail`, the same "real transactions, not just a trusted total"
treatment as the rest of this session's robustness work.

**Runnable and viewable on its own**, same treatment as every other
standalone section: an "Accruals & Prepayments" card on the job page
reuses whatever Trial Balance/Nominal Activity uploads are already
confirmed for the job and has its own "Run Accruals & Prepayments"
button, independent of the full Generate pipeline and of every other
section. Unlike the Nominal Matrix, this one works off ordinary generic-
mapped uploads - no Xero-native export required.

**A standalone table's column order used to come back scrambled** - a
real bug found live via a screenshot of the Nominal Matrix's own
standalone section, not caught by any test that only checked cell
values: PostgreSQL's `jsonb` type does NOT preserve an object's key
insertion order on a save/reload round trip - it silently re-orders keys
by length, then lexicographically - so a wide table like the nominal
matrix's contra-account pivot (several columns of a similar name length)
came back with Date/Reference/Contact no longer first, TOTAL/DIFF no
longer last, and contra-account columns out of the rank-by-value order
the check itself put them in. Every row's *values* still lined up
correctly under their own equally-scrambled keys - only the *column
order* was wrong, easy to miss unless you're actually looking at the
rendered table rather than just its numbers. Fixed by storing each
table's real column order alongside its records (`df_columns` in
`app/pipeline/serialization.py`) and having the results-rendering macro in `job_detail.html`
render columns in that stored order rather than trusting a JSONB-
reloaded record's own key order - this fix applies to every standalone
section's on-screen tables, not just the Nominal Matrix, since all of
them round-trip through the same Postgres JSONB storage.

## Corporation Tax computation

Built from `app/tax/tax_rates.py` (the current rates, as a config - not
hardcoded inside the calculator) and `app/tax/corporation_tax.py` (the standard
small profits rate / marginal relief / main rate rules, verified against
the well-known £150,000 → 24% effective rate reference point). It takes
accounting profit (from the derived P&L) through preparer-entered
adjustments - disallowable expenses and capital allowances, both editable
via a form on the job page since they need a fixed asset register / expense
review this system doesn't have - to taxable profit, applies the current
rate band automatically, and flags a variance against whatever's booked as
Corporation Tax in the trial balance. It's a computation proforma and
reasonableness check, not a full tax return.

**Keeping the rates current**: a scheduled Routine ("HMRC Corporation Tax
rate watch", quarterly, timed around UK Budget/Autumn Statement season)
checks gov.uk for rate/threshold changes and sends a push+email notification
if it finds one - it reports what changed rather than auto-updating the
repo, so a real change gets a human decision before it reaches `tax/tax_rates.py`.
Every generated CT schedule also states the rates used and when they were
last verified, so a stale config is visible on the workbook itself even
between routine checks.
