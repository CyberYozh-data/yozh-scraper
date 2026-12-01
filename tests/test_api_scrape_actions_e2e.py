"""E2E: per-scrape actions through the public API.

Excluded from `make test` (needs a live browser and real network, like
the other files carrying the e2e mark). Submits a /scrape/page job whose
actions settle and scroll a real page, then asserts the job completed
without a single soft skip and captured the post-action HTML.
"""
import time

import pytest
from fastapi.testclient import TestClient

from src.app import create_app


pytestmark = pytest.mark.e2e


@pytest.fixture(scope="session")
def client():
    app = create_app()
    with TestClient(app) as client:
        yield client


def wait_done(client: TestClient, job_id: str, timeout_s: float = 30.0):
    deadline = time.time() + timeout_s

    while time.time() < deadline:
        response = client.get(f"/api/v1/scrape/{job_id}")
        assert response.status_code == 200
        data = response.json()

        if data["status"] in ("done", "failed"):
            return data

        time.sleep(0.5)

    raise TimeoutError("job did not finish in time")


def test_actions_run_on_the_rendered_page(client: TestClient):
    response = client.post(
        "/api/v1/scrape/page",
        json={
            "url": "https://example.com/",
            "proxy_type": "none",
            "raw_html": True,
            "actions": [
                {"op": "wait_for_timeout", "ms": 300},
                {"op": "scroll", "count": 2},
            ],
        },
    )
    assert response.status_code == 200
    job_id = response.json()["job_id"]

    status = wait_done(client, job_id)
    assert status["status"] == "done", status

    results_response = client.get(f"/api/v1/scrape/{job_id}/results")
    assert results_response.status_code == 200
    results = results_response.json()["results"]
    assert len(results) == 1

    result = results[0]
    assert not any("action_skipped" in w for w in result.get("warnings", [])), result
    assert result.get("raw_html"), result
