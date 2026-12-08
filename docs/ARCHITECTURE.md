# Architecture

How the code is organised, why, and where new things go. The dependency rules below are enforced by
`tests/architecture/test_layering.py`, so this document and the code cannot quietly drift apart.

## The idea in one paragraph

A **job** (one client, one period) gathers source data, either pulled from Xero or uploaded as exports. That data is
turned into a fixed set of **canonical tables** (trial balance, nominal ledger, aged lists and so on). Independent
**engines** reconcile and scrutinise those tables, each returning a `ReconResult`. A **workbook builder** writes the
raw tables to hidden sheets and builds every schedule as live Excel formulas over them. The **web layer** is a thin
shell around all of that.

```
 Xero API / uploaded files                                   web (routes, pages, auth)
        |                                                          |
        v                                                          v
     ingest  ---->  canonical tables  ---->  pipeline  <----  (loads a job, runs the steps)
  (parse, detect)   (core.schemas)             |   |
                                               |   +--> reconciliation / review / tax   (engines -> ReconResult)
                                               |
                                               +------> workbook  (hidden DATA sheets + live-formula schedules)
                                                           |
                                                           v
                                                  Excel working paper
```

## The packages

| Package | What it is for | Key modules |
|---|---|---|
| `app/core` | Shared domain model. Imports nothing else from the app. | `results` (`ReconResult`, shared thresholds), `schemas` (canonical report layouts), `account_types` (profit and loss vs balance sheet), `financial_statements` |
| `app/ingest` | Turning source files into canonical DataFrames. | `parsers`, `mapping`, `document_detection`, `xero_reports`, `brightpay_reports`, `pdf_extraction`, `vat_periods` |
| `app/integrations` | Outside services. | `xero/api` (OAuth, client, converters), `xero/pull` (pulling into a job), `mailer` |
| `app/reconciliation` | Tie-outs and rollforwards: reconcile one source of figures against another. | `recon`, `tb_tieout`, `control_accounts`, `fixed_assets`, `accruals_prepayments`, `interco`, `nominal_matrix`, `vat_reconciliation`, `paye_reconciliation` |
| `app/review` | Scrutiny and risk checks that flag things for the accountant. | `anomaly_detection`, `compliance_checks`, `going_concern`, `related_party_transactions`, `statutory_deadlines`, `pl_variance`, `reconciliation_agent` (opt-in AI notes) |
| `app/tax` | UK tax calculations. Room for director personal tax planning. | `corporation_tax`, `tax_rates` |
| `app/workbook` | The Excel output. | `assembly` (decides what to build and numbers it), `data_sheets`, `xlformulas`, `styles`, `layout`, and `sheets/` (one module per family of sheets) |
| `app/pipeline` | Orchestration between the web layer and the engines. Imports nothing from `web`. | `canonical_data` (load a job's data), `generate` (the ten generate steps), `serialization` |
| `app/storage` | Postgres persistence. Callers use the flat surface, e.g. `storage.get_job(...)`. | `db` (connection, schema, entity primitives), `files`, `practices`, `users`, `tokens`, `templates`, `clients`, `jobs` |
| `app/web` | The HTTP layer. | `routers/` (one module per area of the site), `access` (authorisation), `auth` (sessions), `views` (page view-models), `templating`, `errors`, plus `templates/` and `static/` |
| `app/main.py` | Creates the FastAPI app and includes the routers. | |

`api/index.py` is the Vercel entry point and just re-exports `app.main:app`.

## Dependency rules

A package may only import from the packages listed for it. Everything points downwards; nothing points back up.

```
main -> web -> pipeline -> workbook -> review -> reconciliation -> core
                   |           |          |
                   |           +----------+--> tax -> core
                   +--> ingest, integrations -> storage / core
```

| Package | May import |
|---|---|
| `core`, `storage` | nothing else in the app |
| `reconciliation`, `tax` | `core` |
| `review` | `core`, `reconciliation` |
| `ingest`, `integrations` | `core`, `storage` |
| `workbook` | `core`, `reconciliation`, `review`, `tax` |
| `pipeline` | everything except `web` |
| `web` | everything below it |

Also enforced: no import cycles, no module importing another module's private (`_name`) items, and nothing outside
`app/storage` importing its submodules (use `from app import storage`, or `storage.db` in tests).

## Conventions

- **Every check returns a `ReconResult`** (`app/core/results.py`): a status (`ok` / `review` / `error` / `n/a`), a human
  message and optional supporting tables. The workbook builder and the job page both consume that one type.
- **Engines are pure.** They take DataFrames and return results; they never touch the database, the web layer or an
  outside service. The one opt-in exception, AI-drafted notes, is called from `pipeline/generate.py`, never from a check.
- **Sheet builders mirror engines.** `workbook/sheets/control_accounts.py` draws what `reconciliation/control_accounts.py`
  computes. Builders write live formulas that read the hidden `DATA_*` sheets, so a journal typed on the Journals sheet
  flows through every schedule.
- **Sources are interchangeable.** Everything downstream of `ingest` consumes canonical DataFrames, so where they came
  from does not matter: a file upload (`ingest/parsers.DataSource`) and a Xero API pull (`integrations/xero`) produce the
  same shapes, and a file uploaded for a report always overrides a pulled one.
- **Public means shared.** A name another module imports has no leading underscore.
- **Tests mirror packages.** `tests/<package>/` tests `app/<package>/`. Database-backed tests live in `tests/web` and
  `tests/storage` and share one fixture in `tests/conftest.py`.

## Where does new work go?

| I want to add... | Put it in | Then |
|---|---|---|
| A new report type or platform parser | `app/ingest/` | Register the type in `core/schemas.py`, teach `document_detection.py` to recognise it, add a branch in `pipeline/canonical_data.py` |
| A new reconciliation or rollforward | `app/reconciliation/` | Return a `ReconResult`; run it in `pipeline/generate.py` |
| A new scrutiny or risk flag | `app/review/` | Same |
| A new schedule in the workbook | a builder in `app/workbook/sheets/` | Wire it into `workbook/assembly.py` and add its config key in `storage/templates.py` |
| A new page or action | a module in `app/web/routers/` | Include its router in `app/main.py` |
| A new outside service | `app/integrations/` | Keep credentials encrypted; add fake-service tests |
| Proposed year-end journals (stage 2) | a new package, `app/proposals/`, depending on `core`, `reconciliation`, `review` | Add it to the layering rules, and call it from the pipeline |
| Director personal tax planning (stage 3) | `app/tax/` | Same package as Corporation Tax |

## Known follow-ups

The structure is now sound, but 17 of the app's 467 functions are over 100 lines and are worth breaking up when next
touched. The largest:

- `workbook/assembly.py::_generate_schedules` (about 345 lines): works out which schedules to build and then builds
  them. Planning and building could be separate steps.
- `workbook/sheets/tax.py::build_corporation_tax_sheet_formulas` (about 225 lines), and several other single-sheet
  builders over 130 lines.
- `pipeline/canonical_data.py::load_canonical_data` (about 175 lines) and `web/routers/uploads.py::_ingest_one_upload`
  (about 160 lines).
- `pipeline/generate.py::generate_workbook_steps` (about 170 lines): the ten steps are inline rather than separate functions.
- `ingest/mapping.py` reads saved column mappings from `storage`, so `ingest` is not fully independent of persistence.
- The reconciliation check sheets (`workbook/sheets/result.py`) still write computed values rather than live formulas.
