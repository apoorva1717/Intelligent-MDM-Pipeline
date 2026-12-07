"""POST /issues/json/jobs and GET .../jobs/{id}
(services/enrichment_jobs.py, kind "issues")."""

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

URL = "/issues/json"

PAYLOAD = {
    "records": [
        {"Customer": "1001", "Name 1": "UNIV OF CALIF", "Postal Code": "9410", "City": "berkeley"},
        {"Customer": "1002", "Name 1": "Stanford University", "Postal Code": "94305", "City": ""},
        {"Customer": "1003", "Name 1": "", "Postal Code": 12345.0, "City": "Boston"},
        {},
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
async def test_job_answers_202_then_the_issues_json_body(client):
    direct = await client.post(URL, json=PAYLOAD)
    assert direct.status_code == 200
    assert any(r["issues"] for r in direct.json()["results"])

    created = await client.post(URL + "/jobs", json=PAYLOAD)
    assert created.status_code == 202
    location = created.headers["Location"]
    assert location.startswith("http://test/issues/json/jobs/")
    assert created.json()["records"] == 4
    assert created.json()["kind"] == enrichment_jobs.ISSUES

    done = await _poll(client, location)
    assert done.status_code == 200
    assert done.json() == direct.json()


@pytest.mark.asyncio
async def test_failed_issues_job_answers_500(client, monkeypatch):
    from services import issues_service

    def broken(records):
        raise RuntimeError("boom")

    monkeypatch.setattr(issues_service, "audit_json", broken)
    created = await client.post(URL + "/jobs", json=PAYLOAD)
    failed = await _poll(client, created.headers["Location"])
    assert failed.status_code == 500
    assert failed.json()["detail"].startswith("Issues job")
    assert "boom" in failed.json()["detail"]


@pytest.mark.asyncio
async def test_orphaned_issues_job_is_run_again_from_the_saved_request(client):
    from config import get_settings

    direct = await client.post(URL, json=PAYLOAD)
    store = enrichment_jobs.store_from_settings(get_settings())
    job = enrichment_jobs.create_job(store, json.dumps(PAYLOAD).encode(), 4, enrichment_jobs.ISSUES)
    store.update(
        job["id"], status=enrichment_jobs.RUNNING, worker="gone", heartbeat=time.time() - 10_000
    )
    done = await _poll(client, f"{URL}/jobs/{job['id']}")
    assert done.status_code == 200
    assert done.json() == direct.json()
    assert store.read(job["id"])["attempts"] == 1


@pytest.mark.asyncio
async def test_issues_job_not_found_at_another_kinds_url(client):
    created = await client.post(URL + "/jobs", json=PAYLOAD)
    job_id = created.headers["Location"].rsplit("/", 1)[1]
    assert (await _poll(client, created.headers["Location"])).status_code == 200
    assert (await client.get(f"/enrich/jobs/{job_id}")).status_code == 404
    assert (await client.get(f"/api/dedup/cluster-block/jobs/{job_id}")).status_code == 404
    assert (await client.get(f"{URL}/jobs/" + "0" * 32)).status_code == 404
