# Practices, templates and access

How practices, templates, clients and users fit together, and who can do what. Part of the documentation set: see the [README](../README.md).

## Practices, templates, and clients

The data model is **Practice → Template(s) → Client(s) → Job(s)**: a
practice uploads its own working paper template(s) (`.xlsx`), sets one as
the default, and every client created under that practice inherits it
(overridable per client). Each client is then processed job-by-job,
period-by-period, building up history over time.

A client's template can be changed after creation too (`POST /clients/
{client_id}/template`, partner/manager only) - a dropdown on the client
page, including a "System default (no custom template)" option that clears
`client["template_id"]` so future jobs build into the system's own generic
layout instead of a bespoke one. Only affects jobs generated *after* the
change; an already-generated job's output is untouched, since it was built
into whatever template was active at the time.

A job can be deleted (`POST /jobs/{job_id}/delete`, partner/manager only,
with a confirm prompt) - removes the job and every file that belongs to it
(every confirmed upload, plus the generated output workbook if one exists)
so a preparer can start it over from scratch, e.g. after a bug fix lands
and the existing job's output needs regenerating against the corrected
logic, or after switching the client onto a different template. The client
itself, its other jobs, and its saved mapping profiles are untouched.
Neither of these existed before a real user found out the hard way: an
already-generated job kept showing stale output after a fix landed, with
no way in the app to discard it and start clean.

## Navigation

Every page in the Practice → Client → Job hierarchy carries a breadcrumb
back to its parents (`base.html`, driven by a `breadcrumbs` list each
route passes in) - added after real usage feedback that opening a client
and going into a job left no way to move back up without the browser's
own back button. The job page additionally gets a "← Back to {client}"
link at the top, matching the pattern the client and clients-list pages
already used.

The job page itself is the one page in the system with many independent
sections on it (Generate, VAT/PAYE/Control Accounts/Debtors & Creditors/
Fixed Asset Register/Bank Reconciliation/Nominal Analysis Matrix/
Accruals & Prepayments, then every report type's upload area) - a sticky
jump-link bar (`.section-nav`, pinned to the top
of the viewport on scroll) sits right below the breadcrumb with one link
per section, so any one of them is one click away regardless of how far
down the page it sits. The standalone-check cards and the upload cards
are also visually split into two labelled groups ("Reconciliation checks
— run independently, any time" and "Source documents — uploads by report
type") so it's clear which cards run a check and which just hold a file.

## Access control

Every user belongs to exactly one practice, with one of three roles:

- **Partner** - full access: manage users, templates, and every client/job
  in the practice.
- **Manager** - the same client/job/template access as a Partner, minus
  user management (can't add, remove, or re-scope other users).
- **Preparer** - only the specific clients a Partner has explicitly granted
  via **Manage Users → client access**; no template or user management.
  Un-granted clients return a 403, not a 404, so a preparer can tell "not
  mine" from "doesn't exist."

There's no cross-practice access at all - a user from one practice gets a
404 (not a 403) on another practice's pages, so practices can't even be
distinguished from "doesn't exist" by someone outside them.

**Signing up** (`/practices`, logged out) creates a new practice and its
first user (a Partner) together - that's the only way a Partner account is
ever created; every other user is added from that Partner's **Manage
Users** page (name, email, a password the Partner sets and shares
out-of-band, and a role - client access for Preparers is set from the same
page afterward).

Sessions are a signed cookie (`app/web/auth.py`, via `itsdangerous`), not a
server-side session table - deliberately stateless so there's nothing to
clean up on a serverless platform. Verifying the signature requires
**`SECRET_KEY`**, a required environment variable alongside `DATABASE_URL`
(see [operations.md](operations.md)) - generate one with
`python3 -c "import secrets; print(secrets.token_hex(32))"` and never
commit it to git. Passwords are hashed with `bcrypt`; nothing is ever
compared or stored as plaintext.

The UI splits **Setup** (`/practices/{id}` - templates and their config,
where a practice admin works) from **Clients** (`/practices/{id}/clients` -
the day-to-day job workflow), since they're different jobs done by
different people at different cadences.

A template is normalised once, at upload, not on every job: loading and
re-saving it through openpyxl reduces its stored size substantially
(confirmed on a real 63-sheet template: 24MB down to 11MB, cell data/
formulas/formatting all intact) so every later generation off that
template is fast. The trade-off - openpyxl round-tripping strips embedded
images and dropdown data-validation lists - is paid once per template, not
once per job; the practice re-adds a logo/validations to the template
after upload if it needs them, not every time a job runs.

Each template carries a JSON **customisation config** (edited from its
detail page) controlling which schedules get generated for that template,
where each one should be inserted, the header-cell convention used for the
CLIENT NAME/PERIOD/SCHEDULE TITLE block, and materiality thresholds. This
is the seam for supporting more than one template format without new code -
adding a second template is configuration, not a rebuild.

**Generating into the real template file.** When a client has a template
set, `generate` builds the working paper pack as new sheets inserted
directly into a copy of that practice's actual uploaded `.xlsx`
(`app/workbook/assembly.py: build_workbook_into_template`) - not the system's
own generic layout. The template's own sheets (cover page, firm notes,
whatever else is already in the file) are never modified: every generated
schedule is a brand new sheet, positioned per that schedule's
`insert_after_sheet` config (or left wherever it's created if unset), with
numbering starting from `numbering.start_at`. A schedule with
`"enabled": false` is skipped entirely - no sheet, no index entry. A
client with no template configured still gets the system's own generic
layout (`build_workbook`) exactly as before. If a generated sheet's name
collides with one already in the template (e.g. the template already has
its own "Index"), openpyxl auto-suffixes the new one rather than erroring
or overwriting anything.

`header_cells` controls which cell each generated schedule's CLIENT NAME/
PERIOD/SCHEDULE TITLE header block lands in - defaults to A1/A2/A3 (the
generic layout's convention) but is overridable per template, since real
templates vary: studying three of the practice's own real working paper
formats (Xero Ltd, Sage/QBO/FreeAgent Ltd, Manual Job Partnership/Sole
Trader) found a shared "Client"/"Year End"/"Subject" labelled-row
convention with values in a different column, and a newer template found
since uses yet another convention ("Name of company:"/"Start period:"/
"End period:" key-value pairs). `header_cells` configures *where the
value goes* (a cell reference per field); it doesn't write label text of
its own - a template's own surrounding labels, if any, are part of the
template's untouched sheets, not something a generated schedule adds.

**Configurable materiality.** `materiality` (`{"default_amount": 500,
"variance_pct_threshold": 0.10}` by default) sets the £ and % thresholds
every check flags against - a practice tightens or loosens it per template
rather than living with the system's £500/10% defaults everywhere.
`app/pipeline/generate.py`'s `generate_workbook_steps` reads it once per job
(`template["config"]["materiality"]`, falling back to each module's own
constant when a job has no template) and threads the resulting
`materiality`/`variance_pct_threshold` through every check that flags on a
variance: `reconciliation/recon.py` (TB variance analysis, nominal activity review,
debtors/creditors control recon, bank recon, VAT cross-check),
`reconciliation/control_accounts.py`, `reconciliation/nominal_matrix.py`, `core/financial_statements.py`
(the Balance Sheet's own balance check), `review/going_concern.py`,
`reconciliation/fixed_assets.py` (both the category and asset-level rollforwards),
`reconciliation/accruals_prepayments.py`, `review/related_party_transactions.py`, and
`tax/corporation_tax.py`. It reaches the generated workbook too, not just the
Recon summary: the live Excel formulas on the formula-linked TB Lead
Schedule (the variance flag) and the fixed asset category sheet (the cost/
depreciation diff highlight) bake in the same configured value, so editing
a figure on a `DATA_*` sheet after the fact still flags against the
practice's chosen threshold, not a hardcoded one.
