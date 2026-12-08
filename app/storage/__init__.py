"""Postgres-backed storage for practices, templates, clients, jobs, and the
files that belong to them (uploaded reports, template .xlsx files,
generated working papers).

Started out as JSON files on the local filesystem - fine for a single
long-running server, but broken on a serverless platform (Vercel): each
invocation can land on a different instance with its own ephemeral
filesystem, so a file written during upload might not be there when
generate() runs a moment later. Postgres (Neon) fixes that by making state
shared and durable across invocations; small/medium files (uploaded
reports, template workbooks, generated packs) are stored as BYTEA in the
same database rather than adding a second storage service - simplest
architecture that actually works on Vercel, with a documented upgrade path
to real object storage (Vercel Blob / S3) if file sizes grow enough that
BYTEA and response-size limits become a real constraint (see README).

Two generic tables back nearly everything:
  entities(kind, id, parent_id, data JSONB) - practices/templates/clients/jobs,
    each just a dict, the same shape they were as JSON files.
  files(id, job_id, kind, filename, content BYTEA) - the raw bytes for an
    upload, a template, or a generated output workbook.
mapping_profiles is its own small table (composite key, not a blob) since
it's looked up by (client, report_type, platform), not by id.

This package splits that into one module per kind of thing (db, files, practices, users, tokens, templates,
clients, jobs). Callers use the flat names re-exported here, e.g. `storage.get_job(job_id)`.
"""
from app.storage import db  # noqa: F401  (tests reset the connection via storage.db)
from app.storage.clients import (
    create_client,
    delete_client,
    delete_xero_connection,
    get_client,
    get_xero_connection,
    list_clients,
    load_mapping_profile,
    save_client,
    save_mapping_profile,
    save_xero_connection,
)
from app.storage.files import delete_file, load_file, save_file
from app.storage.jobs import add_upload, create_job, delete_job, get_job, list_jobs, save_job
from app.storage.practices import create_practice, delete_practice, get_practice, list_practices, save_practice
from app.storage.templates import DEFAULT_TEMPLATE_CONFIG, create_template, get_template, list_templates, save_template
from app.storage.tokens import (
    create_invite,
    create_password_reset,
    create_user_setup,
    get_invite,
    get_password_reset,
    get_user_setup,
    list_invites,
    mark_invite_used,
    mark_password_reset_used,
    mark_user_setup_used,
    revoke_invite,
    user_setup_pending,
)
from app.storage.users import (
    count_users,
    create_user,
    delete_user,
    get_user,
    get_user_by_email,
    has_client_access,
    list_client_access,
    list_users,
    set_client_access,
    set_user_password,
)
