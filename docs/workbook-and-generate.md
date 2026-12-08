# The workbook and generating it

How the Excel output is built from live formulas, and the generate pipeline. Part of the documentation set: see the [README](../README.md).

## Formula-linked schedules

The generated workbook doesn't just contain Python-computed numbers - every
figure on the TB Lead Schedule, control account rollforwards, P&L, Balance
Sheet, Corporation Tax computation, category-level fixed asset register,
asset-level fixed asset register, and nominal activity matrix is a live
Excel formula, the way a manually-built working paper is. Change a figure
on one of the hidden `DATA_*` sheets and everything downstream
recalculates - a reviewer can trace any number back to its source by
following the formula chain, not just trust a pasted value.

How it works: every job's raw canonical data (TB current/comparative,
nominal activity, aged debtors/creditors, P&L, B/S) is written once onto
hidden `DATA_*` sheets (`app/workbook/data_sheets.py`). Every schedule sheet then
references those ranges - mostly via `SUMPRODUCT`-based exact-match and
OR-across-values sums (`app/workbook/xlformulas.py`), not `SUMIFS`, because the
verification library this was tested against (see below) mishandles
`SUMIFS` on certain text criteria; `SUMPRODUCT` is standard, equally-safe
Excel syntax with no known downside, so it's used everywhere instead. A few
schedules cross-reference each other directly - the Balance Sheet's
"current year profit" line and the Corporation Tax sheet's "profit per
accounts" line both point straight at the P&L sheet's own NET PROFIT cell,
rather than each holding their own copy of that number.

Python still owns anything that's a genuine shaping/classification decision
rather than arithmetic - which fixed asset category an account belongs to
(parsing an inconsistently-formatted account name), which contra account a
nominal transaction gets bucketed under and which accounts make the "top N
by value" cut on the matrix, which control accounts exist at all. Those
groupings are computed once in Python and then referenced by formula (e.g.
by account code or by a synthetic per-transaction `row_id`), so the
*number* in every cell is live, even where the *structure* of the schedule
isn't something a spreadsheet formula should be deriving.

Because this sandbox can't run LibreOffice to recalculate a workbook, every
formula-linked schedule is verified with the `formulas` Python library (a
real, independent formula evaluator) against the equivalent Python
computation - not just "the string looks like a formula", but "a formula
engine computes the same number" (`tests/workbook/test_formulas.py`, dev-only:
`pip install -r requirements-dev.txt`). Two library-specific formula bugs
were found and worked around this way (documented in `workbook/xlformulas.py`):
`SUMIFS` mishandling leading-zero-looking text criteria, and wrapping an
OR'd boolean condition in `>0` before multiplying returning all-TRUE
regardless of the underlying condition.

**Asset-level fixed asset register** (`build_asset_register_sheet_formulas`):
each still-held asset's own row is a live lookup against the hidden
`DATA_FixedAssetRegister` sheet - `SUMPRODUCT` keyed on that asset's own
Asset ID (the same "OR-across-values"-style exact-match technique used
everywhere else in this codebase, just keyed on a single unique value
here rather than a list of codes) pulls its cost, brought-forward
accumulated depreciation, and rate straight from the raw upload, and this
year's depreciation charge, accumulated depreciation c/fwd, and both NBV
figures all recalculate live from those looked-up cells - reducing
balance vs straight line decided by a formula `IF()` on the row's own
(Python-normalised) Method cell, prorated by the same period fraction
Python used. A 0%-rate freehold-style asset correctly charges nothing
without erroring (`MAX(...,0)` + a plain multiply, no divide-by-zero
anywhere in the chain). The summary block's TB tie-out is live too - a
`SUMPRODUCT` matching every `DATA_TB_Current` row whose own Account Type
text says "Fixed Asset", case-insensitively (Excel's `=` comparison
ignores case by default; verified against the `formulas` test library
specifically, since two *other* library-specific text-matching quirks
had already turned up real bugs here before - see below) - so the
variance figure recalculates from the TB the same way every other
tie-out on this workbook does. Same treatment as category-level's system-
estimate columns for anything that isn't raw source data: which assets
are still held (parsing the register's own free-text "Disposed?" column
is a Python-side text decision, not something a formula should attempt)
and the new-additions/possible-disposals tables (including the disposal
asset-ID suggestion - free-text advisory content, not a number a formula
could derive) stay Python-computed values below the live rollforward.
Falls back to the plain Python-value sheet when there's no register
upload for the workbook to link against, same gating pattern as the
nominal matrix's Xero-native-only formula path below.

Not yet formula-linked: the reconciliation check sheets (TB self-balance,
debtors/creditors/bank/VAT recon, nominal review) and the closing fixed
asset register - these still write Python-computed values today.

The nominal activity matrix's formula-linked sheet is Xero-native-only:
its contra-account bucketing (`contra_code`/`contra_name`) is only ever
derived by `xero_reports.parse_account_transactions`' structural parse of
a genuine Xero "Account Transactions" export - the canonical
`nominal_activity` schema itself has no such fields, so a generically-
mapped upload (QBO/Sage/manual export, or any Xero file whose columns
didn't structurally match) never has them. `build_workbook`/
`build_workbook_into_template` check for that column before choosing the
formula-linked builder over the plain one, falling back to the same
Python-computed matrix sheet `nominal_matrix.build_matrix` already shows
for that case - a real crash found live where the formula-linked path
crashed the *entire* workbook build with a bare `KeyError('contra_code')`
the moment any generically-mapped nominal activity was present at all,
not just left that one schedule showing "n/a" the way the Python path
already correctly did.

## Live progress during Generate

Generating a working paper runs ten real steps in sequence - loading
uploads, three check modules, the optional AI notes step, control account
rollforwards, the nominal matrix, Corporation Tax, fixed asset registers,
then building the workbook itself (see `GENERATE_STEPS` /
`generate_workbook_steps()` in `app/pipeline/generate.py`, the one place this logic
lives). Clicking **Generate working paper** now opens a small progress
page (`job_generate.html`) instead of just waiting on a blank load: it
opens a Server-Sent Events connection to `GET /jobs/{id}/generate/stream`
and lights up each step as it starts and finishes, redirecting to the job
page the moment the workbook is saved. A step that didn't run (AI notes,
when not enabled for that template) shows as skipped rather than stuck.

The original `POST /jobs/{id}/generate` still exists, unchanged in
behaviour - it just exhausts the same generator without looking at the
intermediate events, so nothing that depended on the old classic
request/redirect contract (including the test suite) needed to change.

**Known unverified risk:** SSE depends on the response actually being
streamed to the browser incrementally rather than buffered until the
whole thing finishes. This is confirmed working locally
(`uvicorn`/Starlette stream it correctly), but Vercel's Python runtime's
streaming behaviour hasn't been verified against the real deployment from
this environment - if it turns out to buffer the whole response, the
progress page will still work (it'll just show everything at once, right
before the redirect, rather than live) rather than break.

**Persisted, not just streamed.** Every step event is written onto
`job["progress"]` as it happens (`storage.save_job()` per event), whether or
not anyone is watching the live stream - so the classic POST route persists
the same trail as the SSE route, and a run that nobody watched live is still
reviewable afterwards. The job detail page reads this back through
`_summarize_progress()` and shows a collapsed **Last generation** panel
under the Generate button: per-step status (done/skipped/still-running) and
duration in seconds, a total run time, and - if the run errored out - the
error message in place of a timing. This is the first item from the Pipeline
Map's action plan (`§05`): a foundation for spotting which step is
consistently slow or where a run tends to die, without having to have had
the progress page open when it happened.

**Retries transient failures automatically.** Only steps 1 (loading
confirmed uploads) and 10 (loading the template and saving the workbook +
job) touch Postgres - everything else runs on data already in memory, so a
failure there is deterministic and retrying it would never change the
outcome. Those two steps run through `_run_step_with_retry()`: up to two
retries with a short, growing backoff before the step's error is allowed to
fail the run, same as before this existed. A "retrying" event fires between
attempts (with the attempt number and the error), persisted alongside every
other progress event, so a run that needed a retry still shows up in the
**Last generation** panel with a `retried Nx` badge next to the step,
instead of either failing outright on a one-off blip or silently hiding
that it happened. This is the third item from the Pipeline Map's action
plan (`§05`) - persist and time were combined into one item above.
