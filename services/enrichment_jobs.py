"""``POST /enrich``, ``POST /api/dedup/cluster-block`` and ``POST
/issues/json`` as background jobs, for callers that cannot wait.

``/enrich`` answers only when the whole batch is done, and Azure's HTTP front
end drops a request after about 230 s. A job takes the same request body,
answers at once with ``202 Accepted`` and a ``Location`` to poll, and runs
the batch in the background of this process. The poll answers ``202`` while
it runs and, when it is done, ``200`` with exactly the body ``/enrich``
would have returned. This is the asynchronous pattern Azure Data Factory's
Web activity follows by itself: it keeps polling ``Location`` until the
answer is not 202, and that answer is the activity's output.

Nothing about the work differs: an enrichment job calls the same
``get_orchestrator(settings).enrich_batch(records, options)`` as ``/enrich``,
a dedup job the same ``cluster_rows(rows, get_dedup_llm(settings), settings)``
as ``/api/dedup/cluster-block``, an issues job the same ``audit_json(records)``
as ``/issues/json``, on the request as validated by the route, and
the result is serialised the way FastAPI serialises that route's
``response_model`` (by alias, as JSON). ``job.json``'s ``kind`` says which.

State is plain files in ``ENRICH_JOB_DIR/<job id>/`` — ``job.json``,
``request.json`` (the body as received) and ``result.json`` — so a poll that
lands on another instance, or comes after a restart, finds the job when the
folder is on shared, persistent storage (``/home/...`` on Azure). A running
job writes a heartbeat into ``job.json``; a job whose heartbeat is older
than ``ENRICH_JOB_LEASE_SECONDS`` lost its worker (a restart, a recycle, a
deployment), and the next poll runs it again from ``request.json`` in its
own process. Folders older than ``ENRICH_JOB_KEEP_HOURS`` are deleted when a
new job is created.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from typing import Any

from vat.jobs import JobStore

logger = logging.getLogger(__name__)

QUEUED, RUNNING, DONE, FAILED = "QUEUED", "RUNNING", "DONE", "FAILED"
ENRICH, DEDUP, ISSUES = "enrich", "dedup", "issues"

#: This process, in ``job.json``'s ``worker``.
WORKER = uuid.uuid4().hex
#: The background tasks this process runs, held so none is garbage collected
#: while it runs.
_TASKS: dict[str, asyncio.Task] = {}


def _now() -> float:
    return time.time()


def store_from_settings(settings: Any) -> JobStore:
    return JobStore(settings.enrich_job_dir)


def _write_file(store: JobStore, job_id: str, name: str, text: str) -> None:
    """Write *name* whole (write, then rename), so a reader never sees half."""
    folder = store.path(job_id)
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / f"{name}.{uuid.uuid4().hex}.tmp"
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, folder / name)


def create_job(
    store: JobStore, raw_body: bytes, records: int, kind: str = ENRICH
) -> dict[str, Any]:
    """A new QUEUED job holding the request body exactly as received."""
    job_id = uuid.uuid4().hex
    _write_file(store, job_id, "request.json", raw_body.decode("utf-8"))
    job = {
        "id": job_id,
        "kind": kind,
        "status": QUEUED,
        "records": records,
        "created": _now(),
        "started": None,
        "finished": None,
        "heartbeat": None,
        "worker": None,
        "attempts": 0,
        "error": None,
    }
    store.write(job)
    return job


def kind_of(job: dict[str, Any]) -> str:
    """The job's kind; jobs written before kinds existed are enrichment."""
    return job.get("kind") or ENRICH


def result(store: JobStore, job_id: str) -> Any:
    """The finished job's response body (what the synchronous route returns)."""
    path = store.path(job_id) / "result.json"
    return json.loads(path.read_text(encoding="utf-8"))


def status(job: dict[str, Any]) -> dict[str, Any]:
    """What a poll answers about a job that is not done."""
    out = {k: job.get(k) for k in ("id", "status", "records", "attempts", "error")}
    out["kind"] = kind_of(job)
    for key in ("created", "started", "finished"):
        out[key] = job.get(key)
    return out


def _orphaned(job: dict[str, Any], lease_seconds: int) -> bool:
    """A QUEUED or RUNNING job no live worker is working on."""
    if job["status"] not in (QUEUED, RUNNING):
        return False
    if job.get("worker") == WORKER and job["id"] in _TASKS:
        return False
    beat = job.get("heartbeat") or job.get("created") or 0
    return _now() - beat > lease_seconds


async def _heartbeat(store: JobStore, job_id: str, lease_seconds: int) -> None:
    every = max(5.0, lease_seconds / 3)
    while True:
        await asyncio.sleep(every)
        try:
            store.update(job_id, heartbeat=_now())
        except Exception:  # noqa: BLE001 - a missed beat is retried next time
            logger.debug("Job %s: heartbeat not written", job_id, exc_info=True)


def _saved_request(store: JobStore, job_id: str) -> Any:
    return json.loads((store.path(job_id) / "request.json").read_text(encoding="utf-8"))


async def _enrich(store: JobStore, job_id: str, request: Any) -> tuple[Any, int]:
    """Enrich the batch exactly as ``/enrich`` does."""
    from config import get_settings
    from services.enrichment_service import get_orchestrator

    if request is None:
        from api.models.enrichment import EnrichmentRequest

        request = EnrichmentRequest.model_validate(_saved_request(store, job_id))
    orchestrator = get_orchestrator(get_settings())
    response = await orchestrator.enrich_batch(request.records, request.options)
    return response, len(request.records)


async def _dedup(store: JobStore, job_id: str, request: Any) -> tuple[Any, int]:
    """Cluster the rows exactly as ``/api/dedup/cluster-block`` does."""
    from config import get_settings
    from services.dedup_service import cluster_rows, get_dedup_llm

    if request is None:
        from dedup.clustering.models import DedupRequest

        request = DedupRequest.model_validate(_saved_request(store, job_id))
    settings = get_settings()
    response = await cluster_rows(request.rows, get_dedup_llm(settings), settings)
    return response, len(request.rows)


async def _issues(store: JobStore, job_id: str, request: Any) -> tuple[Any, int]:
    """Audit the records exactly as ``/issues/json`` does."""
    from services.issues_service import audit_json

    if request is None:
        from api.models.issues import IssueDetectionRequest

        request = IssueDetectionRequest.model_validate(_saved_request(store, job_id))
    return audit_json(request.records), len(request.records)


_WORK = {ENRICH: _enrich, DEDUP: _dedup, ISSUES: _issues}


async def _run(store: JobStore, job_id: str, request: Any, lease_seconds: int) -> None:
    """Do the job's work and save the response body."""
    beat = asyncio.create_task(_heartbeat(store, job_id, lease_seconds))
    try:
        kind = kind_of(store.read(job_id))
        response, count = await _WORK[kind](store, job_id, request)
        body = response.model_dump(mode="json", by_alias=True)
        _write_file(store, job_id, "result.json", json.dumps(body, ensure_ascii=False))
        store.update(job_id, status=DONE, finished=_now(), heartbeat=_now())
        logger.info("Job %s (%s) done: %d records", job_id, kind, count)
    except Exception as exc:  # noqa: BLE001 - the poll reports it as a failed job
        logger.exception("Job %s failed", job_id)
        try:
            store.update(
                job_id, status=FAILED, finished=_now(), error=f"{type(exc).__name__}: {exc}"[:500]
            )
        except Exception:  # noqa: BLE001
            logger.debug("Job %s: failure not written", job_id, exc_info=True)
    finally:
        beat.cancel()
        _TASKS.pop(job_id, None)


def start(store: JobStore, job_id: str, lease_seconds: int, request: Any = None) -> None:
    """Run the job in the background of this process. *request* is the
    validated request (the first run); None reads ``request.json`` (a job
    taken over from a worker that is gone)."""
    job = store.read(job_id)
    store.update(
        job_id,
        status=RUNNING,
        worker=WORKER,
        started=job.get("started") or _now(),
        heartbeat=_now(),
        attempts=int(job.get("attempts") or 0) + 1,
    )
    _TASKS[job_id] = asyncio.get_running_loop().create_task(
        _run(store, job_id, request, lease_seconds)
    )


def poll(store: JobStore, job_id: str, lease_seconds: int) -> dict[str, Any]:
    """The job (KeyError when unknown). A job whose worker is gone is
    started again here first."""
    job = store.read(job_id)
    if _orphaned(job, lease_seconds):
        logger.warning("Job %s: no heartbeat for %ds, running it again", job_id, lease_seconds)
        start(store, job_id, lease_seconds)
        job = store.read(job_id)
    return job


def purge_old(store: JobStore, keep_hours: int) -> None:
    """Delete job folders not touched for *keep_hours*."""
    if keep_hours <= 0 or not store.root.is_dir():
        return
    cutoff = _now() - keep_hours * 3600
    for job_id in store.ids():
        try:
            if (store.path(job_id) / "job.json").stat().st_mtime < cutoff:
                store.delete(job_id)
        except (KeyError, OSError):
            continue


async def wait_idle() -> None:
    """Until this process's jobs are done (tests)."""
    await asyncio.gather(*list(_TASKS.values()), return_exceptions=True)
