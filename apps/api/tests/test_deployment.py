"""What hosting FORG behind another address needs from the API."""

import asyncio

from fastapi import HTTPException
from fastapi.testclient import TestClient
import pytest

from forg_api.api.v1.routes import tasks
from forg_api.main import app


def test_the_supervisors_check_needs_no_sign_in_and_tells_nothing(monkeypatch) -> None:
    monkeypatch.setattr(app, "dependency_overrides", {})  # The other tests are signed in.
    with TestClient(app) as client:
        answer = client.get("/healthz")
        assert (answer.status_code, answer.json()) == (200, {"status": "ok"})
        # Only this one is open. 503: signing in is not configured.
        assert client.get("/api/v1/health").status_code in (401, 503)


def test_a_quick_plan_is_the_answer() -> None:
    async def plan() -> str:
        return "plan"

    assert asyncio.run(tasks.answer_in_time(plan(), 5)) == "plan"


def test_a_quick_failure_is_the_answer() -> None:
    async def plan() -> str:
        raise ValueError("no")

    with pytest.raises(ValueError, match="no"):
        asyncio.run(tasks.answer_in_time(plan(), 5))


@pytest.mark.parametrize("fails", [False, True])
def test_a_slow_plan_goes_on_after_its_request(fails: bool, caplog) -> None:
    finished = []

    async def plan() -> str:
        await asyncio.sleep(0.05)
        finished.append(True)
        if fails:
            raise ValueError("private detail")
        return "plan"

    async def scenario() -> None:
        with pytest.raises(HTTPException) as refused:
            await tasks.answer_in_time(plan(), 0.001)
        assert refused.value.status_code == 504 and "goes on" in refused.value.detail
        assert not finished and len(tasks._unfinished_plans) == 1
        await asyncio.sleep(0.2)
        assert finished and not tasks._unfinished_plans

    asyncio.run(scenario())
    assert ("A plan failed after its request (ValueError)." in caplog.text) is fails
    assert "private detail" not in caplog.text
