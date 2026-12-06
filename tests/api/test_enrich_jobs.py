"""POST /enrich/jobs and GET /enrich/jobs/{id} (services/enrichment_jobs.py)."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

os.environ["ENV"] = "local"
os.environ["MOCK_EXTERNAL_CALLS"] = "true"
os.environ.setdefault("OPENAI_API_KEY", "test-key-for-mocks")

from api.app import app
from services import enrichment_jobs

PAYLOAD = {
    "records": [
        {"record_id": "JOB_001", "name1": "Massachusetts Institute of Technology", "country": "US"},
        {"record_id": "JOB_002", "name1": "Stanford University", "country": "US"},
    ],
    "options": {"max_concurrency": 2},
}


@pytest.fixture(autouse=True)
def job_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("ENRICH_JOB_DIR", str(tmp_path / "jobs"))
    return tmp_path / "jobs"


@pytest_asyncio.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    await enrichment_jobs.wait_idle()


def _strip_timing(body):
    for r in body["results"]:
        r.pop("processing_time_ms", None)
    body["summary"].pop("processing_time_ms", None)
    return body


async def _poll(client, url, timeout=60.0):
    deadline = time.time() + timeout
    while True:
        resp = await client.get(url)
        if resp.status_code != 202 or time.time() > deadline:
            return resp
        await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_job_answers_202_then_the_enrich_body(client):
    direct = await client.post("/enrich", json=PAYLOAD)
    assert direct.status_code == 200

    created = await client.post("/enrich/jobs", json=PAYLOAD)
    assert created.status_code == 202
    location = created.headers["Location"]
    assert location.startswith("http://test/enrich/jobs/")
    assert created.headers["Retry-After"]
    assert created.json()["records"] == 2

    done = await _poll(client, location)
    assert done.status_code == 200
    assert _strip_timing(done.json()) == _strip_timing(direct.json())


@pytest.mark.asyncio
async def test_poll_answers_202_while_running(client, monkeypatch):
    from services import enrichment_service

    gate = asyncio.Event()
    real = enrichment_service.get_orchestrator

    class Slow:
        def __init__(self, inner):
            self.inner = inner

        async def enrich_batch(self, records, options):
            await gate.wait()
            return await self.inner.enrich_batch(records, options)

    monkeypatch.setattr(enrichment_service, "get_orchestrator", lambda s=None: Slow(real(s)))
    created = await client.post("/enrich/jobs", json=PAYLOAD)
    running = await client.get(created.headers["Location"])
    assert running.status_code == 202
    assert running.json()["status"] == enrichment_jobs.RUNNING
    assert running.headers["Location"] == created.headers["Location"]
    gate.set()
    assert (await _poll(client, created.headers["Location"])).status_code == 200


@pytest.mark.asyncio
async def test_failed_job_answers_500(client, monkeypatch):
    from services import enrichment_service

    class Broken:
        async def enrich_batch(self, records, options):
            raise RuntimeError("boom")

    monkeypatch.setattr(enrichment_service, "get_orchestrator", lambda s=None: Broken())
    created = await client.post("/enrich/jobs", json=PAYLOAD)
    failed = await _poll(client, created.headers["Location"])
    assert failed.status_code == 500
    assert "boom" in failed.json()["detail"]


@pytest.mark.asyncio
async def test_orphaned_job_is_run_again_from_the_saved_request(client):
    import json

    from config import get_settings

    direct = await client.post("/enrich", json=PAYLOAD)
    store = enrichment_jobs.store_from_settings(get_settings())
    job = enrichment_jobs.create_job(store, json.dumps(PAYLOAD).encode(), 2)
    store.update(
        job["id"], status=enrichment_jobs.RUNNING, worker="gone", heartbeat=time.time() - 10_000
    )
    done = await _poll(client, f"/enrich/jobs/{job['id']}")
    assert done.status_code == 200
    assert _strip_timing(done.json()) == _strip_timing(direct.json())
    assert store.read(job["id"])["attempts"] == 1


@pytest.mark.asyncio
async def test_running_job_with_a_live_heartbeat_is_left_alone(client):
    import json

    from config import get_settings

    store = enrichment_jobs.store_from_settings(get_settings())
    job = enrichment_jobs.create_job(store, json.dumps(PAYLOAD).encode(), 2)
    store.update(job["id"], status=enrichment_jobs.RUNNING, worker="other", heartbeat=time.time())
    resp = await client.get(f"/enrich/jobs/{job['id']}")
    assert resp.status_code == 202
    assert store.read(job["id"])["attempts"] == 0


@pytest.mark.asyncio
async def test_unknown_job_and_bad_body(client):
    assert (await client.get("/enrich/jobs/" + "0" * 32)).status_code == 404
    assert (await client.get("/enrich/jobs/not-a-job")).status_code == 404
    assert (await client.post("/enrich/jobs", json={"records": []})).status_code == 422


def test_purge_old_deletes_only_old_jobs(tmp_path):
    store = enrichment_jobs.JobStore(tmp_path)
    old = enrichment_jobs.create_job(store, b"{}", 0)
    new = enrichment_jobs.create_job(store, b"{}", 0)
    stamp = time.time() - 10 * 3600
    os.utime(store.path(old["id"]) / "job.json", (stamp, stamp))
    enrichment_jobs.purge_old(store, keep_hours=5)
    assert store.ids() == [new["id"]]
