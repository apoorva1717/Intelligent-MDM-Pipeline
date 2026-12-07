"""Shared HTTP side of the background jobs in services/enrichment_jobs.py:
the 202 answer with its ``Location``, and the poll."""

from __future__ import annotations

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from config import get_settings
from services import enrichment_jobs

#: Seconds a poller is asked to wait before the next poll.
POLL_AFTER_SECONDS = "10"

_NAMES = {
    enrichment_jobs.ENRICH: "enrichment",
    enrichment_jobs.DEDUP: "dedup",
    enrichment_jobs.ISSUES: "issues",
}


def _job_url(http_request: Request, route_name: str, job_id: str) -> str:
    """The absolute URL to poll. Behind a proxy that ends TLS, the forwarded
    scheme and host are the ones the caller used."""
    url = http_request.url_for(route_name, job_id=job_id)
    proto = http_request.headers.get("x-forwarded-proto")
    host = http_request.headers.get("x-forwarded-host")
    if proto:
        url = url.replace(scheme=proto.split(",")[0].strip())
    if host:
        url = url.replace(netloc=host.split(",")[0].strip())
    return str(url)


def accepted(http_request: Request, route_name: str, job: dict) -> JSONResponse:
    return JSONResponse(
        status_code=202,
        content=enrichment_jobs.status(job),
        headers={
            "Location": _job_url(http_request, route_name, job["id"]),
            "Retry-After": POLL_AFTER_SECONDS,
        },
    )


async def create(http_request: Request, kind: str, request, records: int) -> dict:
    """Save and start a job; returns the job as stored."""
    settings = get_settings()
    store = enrichment_jobs.store_from_settings(settings)
    enrichment_jobs.purge_old(store, settings.enrich_job_keep_hours)
    job = enrichment_jobs.create_job(store, await http_request.body(), records, kind)
    enrichment_jobs.start(store, job["id"], settings.enrich_job_lease_seconds, request)
    return store.read(job["id"])


def poll(http_request: Request, route_name: str, kind: str, job_id: str) -> JSONResponse:
    """``202`` while the job runs, ``200`` with the synchronous route's body
    when done, ``500`` when it failed, ``404`` when unknown (or of another kind)."""
    settings = get_settings()
    store = enrichment_jobs.store_from_settings(settings)
    name = _NAMES[kind]
    try:
        job = enrichment_jobs.poll(store, job_id, settings.enrich_job_lease_seconds)
    except KeyError:
        job = None
    if job is None or enrichment_jobs.kind_of(job) != kind:
        raise HTTPException(status_code=404, detail=f"No {name} job {job_id}.")
    if job["status"] == enrichment_jobs.DONE:
        return JSONResponse(status_code=200, content=enrichment_jobs.result(store, job_id))
    if job["status"] == enrichment_jobs.FAILED:
        return JSONResponse(
            status_code=500,
            content={"detail": f"{name.capitalize()} job {job_id} failed: {job.get('error')}"},
        )
    return accepted(http_request, route_name, job)
