"""Generating the working paper (with live progress) and downloading it."""
import json
from datetime import datetime, timezone
from fastapi import Depends, Request
from fastapi.responses import RedirectResponse, Response, StreamingResponse
from app.web import auth
from app import storage
from fastapi import APIRouter
from app.web.templating import templates

from app.pipeline.generate import GENERATE_STEPS, generate_workbook_steps
from app.web.access import authorize_job

router = APIRouter()


@router.post("/jobs/{job_id}/generate")
def generate(job_id: str, user: dict = Depends(auth.current_user_dep)):
    job, client = authorize_job(user, job_id)
    for _event in generate_workbook_steps(job_id, job, client):
        pass
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@router.get("/jobs/{job_id}/generate/progress")
def generate_progress(request: Request, job_id: str, user: dict = Depends(auth.current_user_dep)):
    job, _client = authorize_job(user, job_id)
    return templates.TemplateResponse("job_generate.html", {
        "request": request, "current_user": user, "job": job, "generate_steps": GENERATE_STEPS,
    })


@router.get("/jobs/{job_id}/generate/stream")
def generate_stream(job_id: str, user: dict = Depends(auth.current_user_dep)):
    """Server-Sent Events: the same ten-step generation as the POST route
    above, but each step's progress is pushed to the browser as it
    happens instead of only being visible once the whole thing finishes.
    A GET that triggers real work is unusual REST-wise, but it's what
    SSE/EventSource (the simplest way to stream progress without adding a
    JS framework or a job queue) requires, it's auth-gated the same as
    every other route, and it's only ever reached via the button on
    job_detail.html - never linked or crawlable."""
    job, client = authorize_job(user, job_id)

    def event_source():
        try:
            for evt in generate_workbook_steps(job_id, job, client):
                yield f"data: {json.dumps(evt)}\n\n"
        except Exception as exc:
            error_evt = {"step": "error", "message": str(exc), "at": datetime.now(timezone.utc).isoformat()}
            job["progress"].append(error_evt)
            storage.save_job(job)
            yield f"data: {json.dumps(error_evt)}\n\n"

    return StreamingResponse(
        event_source(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/jobs/{job_id}/download")
def download(job_id: str, user: dict = Depends(auth.current_user_dep)):
    job, _client = authorize_job(user, job_id)
    content = storage.load_file(job["output_file_id"])
    filename = f"{job['client_name']} - Working Papers - {job['current_label']}.xlsx"
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
