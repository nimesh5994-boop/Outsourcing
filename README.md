# Working Paper Automation

Turns a client's bookkeeping data into a prefilled Excel working paper with the reconciliations already run. The data
comes either straight from Xero (connect a client once, then pull) or from the exports you already collect (trial
balance, nominal activity/GL detail, aged debtors and creditors, VAT return, bank closing statement and so on).

The paper includes the trial balance and extended trial balance, a journals sheet whose entries flow through every
schedule, profit and loss and balance sheet, balance sheet note schedules (bank, directors' loan, creditors over one year,
stock, intercompany, prepayments and accruals), control account rollforwards, a fixed asset register, a UK Corporation Tax
computation, and reconciliations and scrutiny checks (bank, VAT, payroll, debtors and creditors, duplicates, unusual
postings, variance against last year and more). Every figure is a live Excel formula over hidden data sheets, so it traces
to source and recalculates when a journal is posted.

It is a small web app: staff set up a client, start a job for a period, bring in the data, confirm how any columns map,
and generate a downloadable `.xlsx`.

## Documentation

| Read | For |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | How the code is organised, the dependency rules, and where new work goes. **Start here if you are changing code.** |
| [docs/PLATFORM_REQUIREMENTS.md](docs/PLATFORM_REQUIREMENTS.md) | What the platform is for, the desired outcome and what is built versus not |
| [docs/data-in.md](docs/data-in.md) | Xero report layouts, pulling from Xero directly, uploads, and mapping |
| [docs/workbook-and-generate.md](docs/workbook-and-generate.md) | How the Excel output is built, and the generate pipeline |
| [docs/checks.md](docs/checks.md) | What is checked automatically and how each flag is decided |
| [docs/schedules.md](docs/schedules.md) | The schedules and reconciliations, one section each |
| [docs/tenancy-and-access.md](docs/tenancy-and-access.md) | Practices, templates, clients, users and roles |
| [docs/operations.md](docs/operations.md) | Running locally and deploying to Vercel and Neon |
| [docs/testing.md](docs/testing.md) | What the tests cover and how to run them |
| [docs/roadmap.md](docs/roadmap.md) | Status, known limitations and what comes next |

## Quick start

Storage is Postgres-backed, so a `DATABASE_URL` is required even locally (a local Postgres or a free Neon branch).
Tables are created on first connection. `SECRET_KEY` signs session cookies. `ANTHROPIC_API_KEY` is only needed for the
optional AI-drafted notes, and the `XERO_*` variables only for the direct Xero connection (see
[docs/data-in.md](docs/data-in.md)).

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export DATABASE_URL="postgresql://user:password@host:5432/dbname"
export SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
uvicorn app.main:app --reload
```

Open http://127.0.0.1:8000, create a client, start a job with the period dates, bring in the reports, confirm any
mapping that needs review, and generate. Deployment to Vercel and Neon is in [docs/operations.md](docs/operations.md).

## Project structure

```
app/
  main.py            creates the FastAPI app and includes the routers
  core/              shared domain model: ReconResult, canonical schemas, account types, financial statements
  ingest/            source files -> canonical tables (Xero and other exports, PDFs, payroll reports)
  integrations/      Xero API (OAuth and pull) and email
  reconciliation/    tie-outs and rollforwards that reconcile one source against another
  review/            scrutiny and risk checks that flag things for the accountant
  tax/               UK tax calculations (Corporation Tax today)
  workbook/          the Excel output: data sheets, formula helpers, and sheets/ (one module per family)
  pipeline/          loading a job's data, the generate steps, serialising results
  storage/           Postgres persistence (db, files, practices, users, tokens, templates, clients, jobs)
  web/               routes (routers/), authorisation, page templates and static files
api/index.py         Vercel entry point
tests/               mirrors app/; tests/web and tests/storage need a database
docs/                the documentation above
sample_data/         small invented sample exports used by the tests
```

## Running the tests

```bash
pip install -r requirements-dev.txt
pytest --ignore=tests/web --ignore=tests/storage          # no database needed
TEST_DATABASE_URL=postgresql://... pytest                 # everything, including the database-backed tests
```
