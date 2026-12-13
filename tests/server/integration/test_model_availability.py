import httpx
import pytest

from omnigent.server.model_availability import classify_failure
from tests.server.integration.mock_llm_server import app


# AC-2
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected"), [(402, "credit"), (429, "rate_limit"), (401, "auth")]
)
async def test_ac_2_provider_status(status, expected):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://provider.example"
    ) as client:
        fault = {"error": "request failed", "status_code": status}
        configured = await client.post(
            "/mock/configure", json={"key": "small", "responses": [fault]}
        )
        configured.raise_for_status()
        response = await client.post("/v1/responses", json={"model": "small", "input": "hello"})
        assert (
            classify_failure(response.json()["error"]["message"], status=response.status_code)
            == expected
        )


# AC-3, AC-5, AC-9
@pytest.mark.asyncio
@pytest.mark.parametrize("exhausted", [True, False])
async def test_sdk_provider_chain(exhausted, monkeypatch):
    from unittest.mock import Mock

    from omnigent.inner.executor import ExecutorError, TurnComplete
    from omnigent.inner.openai_agents_sdk_executor import OpenAIAgentsSDKExecutor
    from omnigent.inner.openai_agents_sdk_harness import _build_openai_agents_sdk_executor
    from omnigent.runtime.workflow import _configure_sdk_fallback

    chain = [{"provider": name, "model": "small"} for name in ["first", "reserve"]]
    config = {
        "fallback": {"enabled": True, "chains": {"pool": chain}},
        "providers": {
            name: {
                "kind": "key",
                "openai": {
                    "base_url": f"https://{name}.example/v1",
                    "api_key": "unused",
                    "models": {"default": "small"},
                },
            }
            for name in ["first", "reserve", "outside"]
        },
    }
    monkeypatch.setattr("omnigent.runtime.workflow.load_config", lambda: config)
    env = {
        "HARNESS_OPENAI_AGENTS_MODEL": "small",
        "HARNESS_OPENAI_AGENTS_API_KEY": "unused",
        "HARNESS_OPENAI_AGENTS_GATEWAY_BASE_URL": "https://first.example/v1",
    }
    _configure_sdk_fallback(env, "first")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    calls = []

    async def attempt(self, *args):
        host = self._client.base_url.host
        calls.append(host)
        if exhausted or host == "first.example":
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=f"https://{host}"
            ) as client:
                await client.post(
                    "/mock/configure",
                    json={
                        "key": "small",
                        "responses": [{"error": "no balance", "status_code": 402}],
                    },
                )
                result = await client.post(
                    "/v1/responses", json={"model": "small", "input": "hello"}
                )
                yield ExecutorError(message=f"HTTP {result.status_code}")
        else:
            yield TurnComplete(response="ok")

    monkeypatch.setattr(OpenAIAgentsSDKExecutor, "_attempt", attempt)
    monkeypatch.setattr(
        "omnigent.inner.openai_agents_sdk_harness._sdk_prewarm",
        lambda: Mock(is_alive=lambda: False),
    )
    executor = _build_openai_agents_sdk_executor()
    try:
        events = [event async for event in executor.run_turn([], [], "")]
        assert calls == ["first.example", "reserve.example"]
        if exhausted:
            assert "No available provider" in events[-1].message
            assert not events[-1].retryable
            assert [event async for event in executor.run_turn([], [], "")] == events
            assert len(calls) == 2
        else:
            assert events == [TurnComplete(response="ok")]
    finally:
        await executor.close()
