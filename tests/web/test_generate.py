"""Generating the working paper: the end-to-end flow, live progress, retries and the AI-note path."""
import pytest

from tests import SAMPLE_DIR
from tests.helpers import requires_database
from tests.web.helpers import make_template_bytes, signup

pytestmark = requires_database


def test_full_http_flow_practice_to_download(http_client):
    """signup (practice + partner login) -> template upload (normalised) ->
    client -> job -> report upload -> generate -> download, all over real
    HTTP requests against a real Postgres-backed app instance, as the
    logged-in partner."""
    c = http_client
    practice_id = signup(c)

    resp = c.post(
        f"/practices/{practice_id}/templates",
        data={"name": "Standard Template"},
        files={"file": ("template.xlsx", make_template_bytes(),
                         "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        follow_redirects=False,
    )
    assert resp.status_code == 303

    from app import storage
    templates_list = storage.list_templates(practice_id)
    assert len(templates_list) == 1
    template_id = templates_list[0]["id"]
    assert templates_list[0]["normalisation"]["normalised"] is True

    resp = c.post(
        f"/practices/{practice_id}/clients",
        data={"name": "Sample Client Ltd", "template_id": template_id},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    client_id = resp.headers["location"].rsplit("/", 1)[-1]

    resp = c.post(
        f"/clients/{client_id}/jobs",
        data={"current_period_start": "2024-01-01", "current_period_end": "2024-12-31"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    tb_path = SAMPLE_DIR / "trial_balance_current_xero.xlsx"
    with open(tb_path, "rb") as fh:
        resp = c.post(
            f"/jobs/{job_id}/uploads",
            files={"files": (tb_path.name, fh,
                              "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            follow_redirects=False,
        )
    assert resp.status_code == 303  # Xero-native TB auto-confirms straight through, no mapping-confirm redirect

    job = storage.get_job(job_id)
    assert len(job["uploads"]) == 1
    upload = next(iter(job["uploads"].values()))
    assert storage.load_file(upload["file_id"]) is not None

    resp = c.post(f"/jobs/{job_id}/generate", follow_redirects=False)
    assert resp.status_code == 303

    resp = c.get(f"/jobs/{job_id}/download")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert len(resp.content) > 1000

    import io

    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(resp.content))
    assert "Cover Page" in wb.sheetnames  # the template's own sheet survived untouched
    assert wb["Cover Page"]["A1"].value == "FIRM TEMPLATE COVER"


def test_ai_reconciliation_note_reaches_the_generated_workbook(http_client, monkeypatch):
    """Full wiring, end to end: template config opts in -> generate() calls
    the (mocked) agent for a flagged check -> the note lands on that
    check's sheet in the actual downloaded workbook. The Anthropic API is
    never really called in tests - see test_reconciliation_agent.py for
    the agent's own unit tests; this just proves the generate pipeline -> workbook builder
    wiring works, using a mock at the same patch point."""
    from unittest.mock import MagicMock, patch

    c = http_client
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    practice_id = signup(c, admin_email="ainotes@acme.test")

    resp = c.post(
        f"/practices/{practice_id}/templates",
        data={"name": "AI Notes Template"},
        files={"file": ("template.xlsx", make_template_bytes(),
                         "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        follow_redirects=False,
    )
    from app import storage
    template = storage.list_templates(practice_id)[0]
    template["config"]["ai_reconciliation_notes"]["enabled"] = True
    storage.save_template(template)

    resp = c.post(f"/practices/{practice_id}/clients", data={
        "name": "AI Notes Client", "template_id": template["id"],
    }, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2025-01-01", "current_period_end": "2025-12-31",
    }, follow_redirects=False)
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    resp = c.post(f"/clients/{client_id}/notes/vat_return", data={
        "note": "Detail tab has the transaction-level data.", "next": f"/jobs/{job_id}",
    }, follow_redirects=False)
    assert resp.status_code == 303

    # a VAT return with no TB/P&L uploaded alongside it - guaranteed to
    # flag (turnover and the VAT control balance both default to 0)
    vat_csv = b"Box 1,Box 2,Box 3,Box 4,Box 5,Box 6,Box 7,Box 8,Box 9\n1000,0,1000,200,800,15000,5000,0,0\n"
    resp = c.post(
        f"/jobs/{job_id}/uploads", data={"section_report_type": "vat_return"},
        files={"files": ("vat.csv", vat_csv, "text/csv")}, follow_redirects=False,
    )
    location = resp.headers["location"]
    assert "/mapping" in location
    upload_id = location.rsplit("/", 2)[-2]
    job = storage.get_job(job_id)
    upload = job["uploads"][upload_id]
    # real form submissions resubmit the pre-filled (auto-suggested)
    # column mapping; a bare {"action": "confirm"} would silently map
    # every column to None, zeroing out the VAT figures and defeating
    # the point of this test (nothing would ever flag).
    confirm_data = {"action": "confirm"}
    confirm_data.update({f"col__{col}": field for col, field in (upload["mapping"] or {}).items() if field})
    resp = c.post(location, data=confirm_data, follow_redirects=False)
    assert resp.status_code == 303

    mock_client = MagicMock()
    block = MagicMock()
    block.type = "text"
    block.text = "The £800 Box 5 figure has no nominal ledger postings to compare against - nothing was uploaded."
    response = MagicMock()
    response.content = [block]
    mock_client.messages.create.return_value = response

    with patch("anthropic.Anthropic", return_value=mock_client):
        resp = c.post(f"/jobs/{job_id}/generate", follow_redirects=False)
    assert resp.status_code == 303
    assert mock_client.messages.create.called

    resp = c.get(f"/jobs/{job_id}/download")
    assert resp.status_code == 200

    import io as _io

    import openpyxl
    wb = openpyxl.load_workbook(_io.BytesIO(resp.content))
    vat_sheet_names = [s for s in wb.sheetnames if "VAT" in s.upper()]
    assert vat_sheet_names, wb.sheetnames
    sheet_text = "\n".join(
        str(cell.value) for row in wb[vat_sheet_names[0]].iter_rows() for cell in row if cell.value
    )
    assert "AI-ASSISTED NOTE" in sheet_text
    assert "no nominal ledger postings" in sheet_text


def test_generate_progress_stream_reports_all_ten_steps_in_order(http_client):
    """The SSE progress endpoint (added so the person generating a
    working paper can see what's happening instead of staring at a
    blocked page) must report every one of the ten real steps, in the
    right order, ending with a completion event - and must leave the job
    in exactly the same generated state as the classic POST route does."""
    c = http_client
    practice_id = signup(c, admin_email="progress@acme.test")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "Progress Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2025-01-01", "current_period_end": "2025-12-31",
    }, follow_redirects=False)
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    resp = c.get(f"/jobs/{job_id}/generate/progress")
    assert resp.status_code == 200
    assert "EventSource" in resp.text

    resp = c.get(f"/jobs/{job_id}/generate/stream")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")

    import json as _json
    events = [
        _json.loads(line[len("data: "):])
        for line in resp.text.split("\n") if line.startswith("data: ")
    ]
    assert events[-1]["step"] == "complete"
    assert events[-1]["redirect"] == f"/jobs/{job_id}"
    assert "at" in events[-1]

    from app.pipeline.generate import GENERATE_STEPS
    step_events = [e for e in events[:-1] if e["step"] != 5]  # step 5 (AI notes) is off by default -> "skipped" only
    seen_steps = [e["step"] for e in step_events]
    assert seen_steps == sorted(seen_steps)  # strictly non-decreasing: steps arrive in order
    for n in range(1, len(GENERATE_STEPS) + 1):
        if n == 5:
            assert any(e["step"] == 5 and e["status"] == "skipped" for e in events)
            continue
        assert any(e["step"] == n and e["status"] == "running" for e in events)
        assert any(e["step"] == n and e["status"] == "done" for e in events)

    from app import storage
    job = storage.get_job(job_id)
    assert job["status"] == "generated"
    assert job["output_file_id"]


def test_generate_progress_is_persisted_and_summarized_with_timings(http_client):
    """Progress events aren't just streamed live and thrown away - each one
    is saved onto the job as it happens, so a page loaded after the run (or
    after a stream that nobody watched) can still show what happened and how
    long each step took. This also covers the classic synchronous POST route,
    which shares the same generator and must persist identically."""
    c = http_client
    practice_id = signup(c, admin_email="persist-progress@acme.test")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "Persisted Progress Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2025-01-01", "current_period_end": "2025-12-31",
    }, follow_redirects=False)
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    resp = c.post(f"/jobs/{job_id}/generate", follow_redirects=False)
    assert resp.status_code == 303

    from app import storage
    from app.pipeline.generate import GENERATE_STEPS, summarize_progress

    job = storage.get_job(job_id)
    progress = job.get("progress")
    assert progress, "generate() must persist progress events onto the job even on the classic POST route"
    assert progress[-1] == {"step": "complete", "redirect": f"/jobs/{job_id}", "at": progress[-1]["at"]}
    for evt in progress:
        assert "at" in evt

    summary = summarize_progress(progress)
    assert summary["finished"] is True
    assert summary["error_message"] is None
    assert summary["total_seconds"] is not None and summary["total_seconds"] >= 0

    rows_by_step = {r["step"]: r for r in summary["rows"]}
    for n in range(1, len(GENERATE_STEPS) + 1):
        row = rows_by_step[n]
        assert row["label"] == GENERATE_STEPS[n - 1]
        if n == 5:  # AI notes: off by default -> skipped, no duration
            assert row["status"] == "skipped"
            assert row["seconds"] is None
        else:
            assert row["status"] == "done"
            assert row["seconds"] is not None and row["seconds"] >= 0

    resp = c.get(f"/jobs/{job_id}")
    assert resp.status_code == 200
    assert "Last generation" in resp.text
    assert f"finished in {summary['total_seconds']:.1f}s" in resp.text


def test_run_step_with_retry_recovers_from_a_transient_failure(monkeypatch):
    """The retry helper itself (used by steps 1 and 10, the only two that
    touch Postgres): a step whose work raises once and then succeeds must
    end up "done" with the right result, having emitted exactly one
    "retrying" event in between - and never sleep for real in tests."""
    from app.pipeline import generate as generate_pipeline

    monkeypatch.setattr(generate_pipeline.time, "sleep", lambda *_: None)

    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("simulated transient DB blip")
        return "workbook built"

    events = []

    def event_fn(n, status, **extra):
        evt = {"step": n, "status": status, **extra}
        events.append(evt)
        return evt

    gen = generate_pipeline.run_step_with_retry(event_fn, 10, flaky)
    result = None
    try:
        while True:
            next(gen)
    except StopIteration as stop:
        result = stop.value

    assert result == "workbook built"
    assert calls["n"] == 2
    statuses = [e["status"] for e in events]
    assert statuses == ["running", "retrying", "done"]
    assert events[1]["attempt"] == 1
    assert events[1]["max_attempts"] == generate_pipeline.STEP_RETRY_ATTEMPTS
    assert "simulated transient DB blip" in events[1]["error"]


def test_run_step_with_retry_gives_up_after_max_attempts(monkeypatch):
    """A persistent (not transient) failure must still surface as a real
    error once every attempt is exhausted - retry must never silently
    swallow a genuine failure."""
    from app.pipeline import generate as generate_pipeline

    monkeypatch.setattr(generate_pipeline.time, "sleep", lambda *_: None)

    calls = {"n": 0}

    def always_fails():
        calls["n"] += 1
        raise ConnectionError("still down")

    events = []

    def event_fn(n, status, **extra):
        evt = {"step": n, "status": status, **extra}
        events.append(evt)
        return evt

    gen = generate_pipeline.run_step_with_retry(event_fn, 1, always_fails)
    with pytest.raises(ConnectionError, match="still down"):
        list(gen)

    assert calls["n"] == generate_pipeline.STEP_RETRY_ATTEMPTS
    statuses = [e["status"] for e in events]
    assert statuses == ["running"] + ["retrying"] * (generate_pipeline.STEP_RETRY_ATTEMPTS - 1)


def test_generate_recovers_from_a_transient_storage_blip(http_client, monkeypatch):
    """End-to-end: a real generate run where step 1's storage.load_file
    call fails once (simulating a transient Postgres blip) must still
    finish successfully via one retry - and the retry must be visible in
    the persisted progress trail, not just silently absorbed."""
    c = http_client
    practice_id = signup(c, admin_email="retry-recover@acme.test")
    resp = c.post(f"/practices/{practice_id}/clients", data={"name": "Retry Client"}, follow_redirects=False)
    client_id = resp.headers["location"].rsplit("/", 1)[-1]
    resp = c.post(f"/clients/{client_id}/jobs", data={
        "current_period_start": "2025-01-01", "current_period_end": "2025-12-31",
    }, follow_redirects=False)
    job_id = resp.headers["location"].rsplit("/", 1)[-1]

    tb_path = SAMPLE_DIR / "trial_balance_current_xero.xlsx"
    with open(tb_path, "rb") as fh:
        resp = c.post(
            f"/jobs/{job_id}/uploads",
            files={"files": (tb_path.name, fh,
                              "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            follow_redirects=False,
        )
    assert resp.status_code == 303  # Xero-native TB auto-confirms

    from app import storage
    from app.pipeline import generate as generate_pipeline

    monkeypatch.setattr(generate_pipeline.time, "sleep", lambda *_: None)
    original_load_file = storage.load_file
    calls = {"n": 0}

    def flaky_load_file(file_id):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("simulated transient DB blip")
        return original_load_file(file_id)

    monkeypatch.setattr(storage, "load_file", flaky_load_file)

    resp = c.post(f"/jobs/{job_id}/generate", follow_redirects=False)
    assert resp.status_code == 303
    assert calls["n"] == 2  # one failed attempt, one that succeeded

    job = storage.get_job(job_id)
    assert job["status"] == "generated"
    retry_events = [e for e in job["progress"] if e.get("status") == "retrying"]
    assert len(retry_events) == 1
    assert retry_events[0]["step"] == 1
    assert "simulated transient DB blip" in retry_events[0]["error"]

    summary = generate_pipeline.summarize_progress(job["progress"])
    step1_row = next(r for r in summary["rows"] if r["step"] == 1)
    assert step1_row["status"] == "done"
    assert step1_row["retries"] == 1


def test_summarize_progress_reports_failure(http_client):
    """If a run blew up partway through, the summary must say so plainly
    rather than silently reporting 'finished' - this is what the job detail
    page's failure banner is driven from."""
    from app.pipeline.generate import summarize_progress

    progress = [
        {"step": 1, "total": 10, "label": "Load data", "status": "running", "at": "2026-01-01T00:00:00+00:00"},
        {"step": 1, "total": 10, "label": "Load data", "status": "done", "at": "2026-01-01T00:00:01+00:00"},
        {"step": 2, "total": 10, "label": "Reconcile", "status": "running", "at": "2026-01-01T00:00:01+00:00"},
        {"step": "error", "message": "boom", "at": "2026-01-01T00:00:02+00:00"},
    ]
    summary = summarize_progress(progress)
    assert summary["finished"] is False
    assert summary["error_message"] == "boom"
    assert summary["total_seconds"] is None
    row2 = next(r for r in summary["rows"] if r["step"] == 2)
    assert row2["status"] == "running"
    assert row2["seconds"] is None


def test_summarize_progress_empty_is_none(http_client):
    from app.pipeline.generate import summarize_progress
    assert summarize_progress(None) is None
    assert summarize_progress([]) is None


def test_generate_stream_unauthenticated_redirects_to_login(http_client):
    c = http_client
    c.cookies.clear()
    resp = c.get("/jobs/job_doesnotmatter/generate/stream", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/login")
