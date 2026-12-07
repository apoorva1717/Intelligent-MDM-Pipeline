"""POST /api/dedup/cluster-block/jobs and GET .../jobs/{id}
(services/enrichment_jobs.py, kind "dedup")."""

from __future__ import annotations

import asyncio
import json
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

URL = "/api/dedup/cluster-block"

PAYLOAD = {
    "rows": [
        {"row_id": "r1", "block_id": "b1", "name1": "Acme GmbH", "name2": "Chemistry"},
        {"row_id": "r2", "block_id": "b1", "name1": "Acme GmbH", "name2": "Chemistry"},
        {"row_id": "r3", "block_id": "b1", "name1": "Acme GmbH", "name2": "Physics"},
        {"row_id": "r4", "block_id": "b2", "name1": "Beta Labs Inc", "name2": None},
        {"row_id": "r5", "block_id": "b2", "name1": "Beta Laboratories", "name2": None},
    ]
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


async def _poll(client, url, timeout=60.0):
    deadline = time.time() + timeout
    while True:
        resp = await client.get(url)
        if resp.status_code != 202 or time.time() > deadline:
            return resp
        await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_job_answers_202_then_the_cluster_block_body(client):
    direct = await client.post(URL, json=PAYLOAD)
    assert direct.status_code == 200

    created = await client.post(URL + "/jobs", json=PAYLOAD)
    assert created.status_code == 202
    location = created.headers["Location"]
    assert location.startswith("http://test/api/dedup/cluster-block/jobs/")
    assert created.json()["records"] == 5
    assert created.json()["kind"] == enrichment_jobs.DEDUP

    done = await _poll(client, location)
    assert done.status_code == 200
    assert done.json() == direct.json()


@pytest.mark.asyncio
async def test_failed_dedup_job_answers_500(client, monkeypatch):
    from services import dedup_service

    async def broken(rows, llm, settings):
        raise RuntimeError("boom")

    monkeypatch.setattr(dedup_service, "cluster_rows", broken)
    created = await client.post(URL + "/jobs", json=PAYLOAD)
    failed = await _poll(client, created.headers["Location"])
    assert failed.status_code == 500
    assert "boom" in failed.json()["detail"]
    assert failed.json()["detail"].startswith("Dedup job")


@pytest.mark.asyncio
async def test_orphaned_dedup_job_is_run_again_from_the_saved_request(client):
    from config import get_settings

    direct = await client.post(URL, json=PAYLOAD)
    store = enrichment_jobs.store_from_settings(get_settings())
    job = enrichment_jobs.create_job(store, json.dumps(PAYLOAD).encode(), 5, enrichment_jobs.DEDUP)
    store.update(
        job["id"], status=enrichment_jobs.RUNNING, worker="gone", heartbeat=time.time() - 10_000
    )
    done = await _poll(client, f"{URL}/jobs/{job['id']}")
    assert done.status_code == 200
    assert done.json() == direct.json()
    assert store.read(job["id"])["attempts"] == 1


@pytest.mark.asyncio
async def test_a_job_is_only_found_at_its_own_url(client):
    created = await client.post(URL + "/jobs", json=PAYLOAD)
    job_id = created.headers["Location"].rsplit("/", 1)[1]
    assert (await _poll(client, created.headers["Location"])).status_code == 200
    assert (await client.get(f"/enrich/jobs/{job_id}")).status_code == 404

    enrich = await client.post(
        "/enrich/jobs", json={"records": [{"record_id": "X1", "name1": "Stanford University"}]}
    )
    enrich_id = enrich.headers["Location"].rsplit("/", 1)[1]
    assert (await client.get(f"{URL}/jobs/{enrich_id}")).status_code == 404


@pytest.mark.asyncio
async def test_unknown_dedup_job_and_bad_body(client):
    assert (await client.get(f"{URL}/jobs/" + "0" * 32)).status_code == 404
    assert (await client.post(URL + "/jobs", json={"rows": []})).status_code == 422


def test_jobs_written_before_kinds_existed_are_enrichment(tmp_path):
    store = enrichment_jobs.JobStore(tmp_path)
    job = enrichment_jobs.create_job(store, b"{}", 0)
    data = store.read(job["id"])
    data.pop("kind")
    assert enrichment_jobs.kind_of(data) == enrichment_jobs.ENRICH
