# Running and deploying

Running it locally and deploying to Vercel and Neon. Part of the documentation set: see the [README](../README.md).

## Running it

Storage is Postgres-backed (see [ARCHITECTURE.md](ARCHITECTURE.md)), so a `DATABASE_URL` is
required even for local runs - point it at a local Postgres or a free Neon
branch. Tables are created automatically on first connection (see
`SCHEMA_STATEMENTS` in `app/storage/db.py`); there's no separate migration step.
`SECRET_KEY` is also required, to sign session cookies (see
[tenancy-and-access.md](tenancy-and-access.md)). `ANTHROPIC_API_KEY` is only needed if you turn on
AI-assisted reconciliation notes for a template (see [checks.md](checks.md)) - the app runs fine without it otherwise.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export DATABASE_URL="postgresql://user:password@host:5432/dbname"
export SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
uvicorn app.main:app --reload
```

Then open http://127.0.0.1:8000 - create a client, start a job with the
period dates, upload the reports you have, confirm any mapping that needs
review, and generate.

## Deployment (Vercel + Neon)

The app runs as a single FastAPI ASGI app behind Vercel's Python runtime:
`api/index.py` re-exports `app.main:app`, and `vercel.json` routes every
request to it. Because serverless invocations don't share a filesystem,
all state (practices, templates, clients, jobs, uploaded/generated files)
lives in Postgres rather than on disk - see `app/storage/`.

To deploy:

1. Create a Postgres database (a [Neon](https://neon.tech) project works
   well - serverless, scales to zero, has a generous free tier). Use a
   pooled connection string (Neon's `-pooler` host) since each serverless
   invocation opens its own connection.
2. In the Vercel project settings, set the environment variables
   `DATABASE_URL` (that connection string) and `SECRET_KEY` (a random
   value, e.g. `python3 -c "import secrets; print(secrets.token_hex(32))"`
   - used to sign session cookies, see [tenancy-and-access.md](tenancy-and-access.md)). Tick
   Production for both, at minimum. Never commit either to git. Add
   `ANTHROPIC_API_KEY` too if any practice will turn on AI-assisted
   reconciliation notes - otherwise skip it, nothing needs it.
3. `vercel deploy` (or connect the repo in the Vercel dashboard for
   git-push deploys). No other build step is needed - `requirements.txt`
   is installed automatically by the Python runtime.

On first request after deploy, `app/storage/db.py` creates its tables
(`entities`, `files`, `mapping_profiles`) if they don't already exist, so
there's nothing else to provision.

**Reconnecting after a dropped connection.** A serverless instance reuses
one Postgres connection across invocations rather than reconnecting every
time (`storage._get_conn`) - cheaper, but means that connection can go
stale between requests (Neon's own idle timeout, or a cold start resuming
a half-dead socket). `_get_conn`'s own `.closed` check only catches a drop
psycopg has already noticed locally; a connection closed silently by the
server still reports `.closed == False` right up until the next real
query hits it, which then fails with a bare
`psycopg.OperationalError: SSL connection has been closed unexpectedly`
on an otherwise-correct request - seen live in production (rare, ~1 in
150 requests over a day, but a real avoidable 500). Every function that
touches the connection (`_get_entity`, `_put_entity`, `save_file`,
`get_user`, etc.) is now wrapped in `storage._with_reconnect`, which
retries exactly once against a freshly-opened connection if it hits this
specific error - transparent to every caller, no route code changed.
Verified against the real failure mode, not just the already-handled
`.closed` case: killing the Postgres backend mid-session from a second
connection (`pg_terminate_backend`) leaves `conn.closed` reporting `False`
- exactly what a real idle timeout looks like - and the next call still
succeeds (see `test_storage_reconnects_after_a_silently_dropped_connection`).

**Known constraint:** uploaded/template/generated files are stored as
Postgres `BYTEA` rather than in a separate object store, to keep the
credential footprint to just `DATABASE_URL`. This is simplest-thing-that-
works for typical working-paper file sizes (tens of KB to a few MB), but
two limits are worth knowing about: Vercel serverless functions cap
response payload size (currently 4.5MB on the default plan), and very
large template/output workbooks will hit that before Postgres itself
becomes a problem. If that happens, move `save_file`/`load_file` in
`app/storage/files.py` to an object store (Vercel Blob or S3) - callers already
just pass/receive bytes, so the swap is contained to those two functions.
