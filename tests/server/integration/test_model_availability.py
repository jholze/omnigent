import json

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
@pytest.mark.parametrize(
    "status,exhausted",
    [(402, True), (402, False), (429, False), (503, False), ("tool", False), ("broken", False)],
)
async def test_sdk_provider_chain(status, exhausted, monkeypatch):
    from omnigent.inner.executor import ExecutorError, FallbackDecision, TurnComplete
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
    if status == "broken":
        monkeypatch.delenv("FALLBACK_1_HARNESS_OPENAI_AGENTS_GATEWAY_BASE_URL")
    calls = []

    transport = httpx.ASGITransport(app=app)

    async def send(self, request):
        calls.append(request.url.host)
        return await transport.handle_async_request(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    monkeypatch.setenv("OPENAI_AGENTS_DISABLE_TRACING", "1")
    fault = {
        "error": "request rejected",
        "status_code": status if isinstance(status, int) else 402,
    }
    attempts = 2 if status == 429 else 1
    async with httpx.AsyncClient(
        transport=transport, base_url="https://provider.example"
    ) as client:
        await client.post(
            "/mock/configure",
            json={
                "key": "small",
                "responses": [fault] * attempts + [fault if exhausted else {"text": "ok"}],
            },
        )
    if status == "tool":
        async with httpx.AsyncClient(
            transport=transport, base_url="https://provider.example"
        ) as client:
            await client.post(
                "/mock/configure",
                json={
                    "key": "small",
                    "responses": [
                        {
                            "tool_calls": [
                                {"call_id": "call_1", "name": "example", "arguments": "{}"}
                            ]
                        },
                        fault,
                    ],
                },
            )
    messages = [{"role": "user", "content": "hello"}]
    executor = _build_openai_agents_sdk_executor()
    try:
        # AC-11 Exercise the real SDK tool callback before the second HTTP request.
        invoked = []

        async def tool(name, args):
            invoked.append(name)
            assert executor.fallback.effect_seen
            return {"output": "done"}

        executor._tool_executor = tool
        tools = [{"name": "example", "description": "Example"}] if status == "tool" else []
        events = [event async for event in executor.run_turn(messages, tools, "")]
        if status == "tool":
            assert invoked == ["example"]
            assert calls == ["first.example"] * 2
            assert isinstance(events[-1], ExecutorError) and not events[-1].retryable
            return
        if status == "broken":
            assert calls == ["first.example"] and "402" in events[-1].message
            recovered = [event async for event in executor.run_turn(messages, [], "")]
            assert calls == ["first.example"] * 2 and isinstance(recovered[-1], TurnComplete)
            return
        if status == 503:
            assert calls == ["first.example"] * 2 and isinstance(events[-1], TurnComplete)
            return
        # AC-13
        decision = next(event for event in events if isinstance(event, FallbackDecision))
        from unittest.mock import Mock

        from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
        from omnigent.server.routes._sessions.helpers import _routing_decision_item_from_sse

        ctx = Mock()
        ExecutorAdapter(lambda: executor)._translate_event(decision, ctx)
        stored = _routing_decision_item_from_sse(ctx.emit.call_args.args[0].model_dump())
        assert stored.data.source == "fallback" and stored.data.applied
        assert decision.item["applied"] and decision.item["chain_id"] == "pool"
        assert (
            decision.item["source"] == "fallback"
            and decision.item["would_switch_to"] == "reserve/small"
        )
        assert calls == ["first.example"] * attempts + ["reserve.example"]
        if exhausted:
            assert "No available provider" in events[-1].message
            assert not events[-1].retryable
            assert "402" in events[-1].message
            async for _event in executor.run_turn(messages, [], ""):
                pass
            assert calls == ["first.example", "reserve.example", "reserve.example"]
        else:
            assert isinstance(events[-1], TurnComplete) and events[-1].response == "ok"
    finally:
        await executor.close()


# AC-1, AC-12
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "block",
    [
        None,
        {"enabled": False, "unknown": True},
        {"enabled": True, "mode": "observe"},
        {"enabled": True},
        {"enabled": True, "max_switches_per_turn": 0},
    ],
)
async def test_inactive_plan_is_identical(monkeypatch, block):
    from omnigent.fallback import configure_acp_fallback
    from omnigent.inner.openai_agents_sdk_harness import _build_openai_agents_sdk_executor
    from omnigent.runtime.workflow import _configure_sdk_fallback
    from omnigent.spec.types import RetryPolicy

    config = {} if block is None else {"fallback": block}
    monkeypatch.setattr("omnigent.runtime.workflow.load_config", lambda: config)
    base = {
        "HARNESS_OPENAI_AGENTS_MODEL": "small",
        "HARNESS_OPENAI_AGENTS_API_KEY": "unused",
        "HARNESS_OPENAI_AGENTS_GATEWAY_BASE_URL": "https://first.example/v1",
    }
    env = base.copy()
    configure_acp_fallback(config, env, "first", "small")
    _configure_sdk_fallback(env, "first")
    assert list(env.items()) == list(base.items())
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    executor = _build_openai_agents_sdk_executor()
    try:
        assert executor.fallback is None and executor._retry_policy == RetryPolicy()
    finally:
        await executor.close()


# AC-001, AC-005 A primary the server knows is exhausted gets no request at all.
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("caps", "effort", "sent", "routed"),
    [
        (None, None, None, False),
        (None, "max", "xhigh", True),
        ({"small": {"fallback": "medium", "unsupported": ["high"]}}, "high", "medium", False),
        ({"small": {"unsupported": ["high"]}}, "high", None, False),
    ],
)
async def test_sdk_precheck_skips_known_exhausted_primary(monkeypatch, caps, effort, sent, routed):
    from omnigent.inner.executor import ExecutorConfig, FallbackDecision, TurnComplete
    from omnigent.inner.openai_agents_sdk_harness import _build_openai_agents_sdk_executor
    from omnigent.runtime.workflow import _configure_sdk_fallback

    chain = [{"provider": name, "model": "small"} for name in ["first", "reserve"]]
    config = {
        "fallback": {"enabled": True, "chains": {"economy": chain}},
        "providers": {
            name: {
                "kind": "key",
                "openai": {
                    "base_url": f"https://{name}.example/v1",
                    "api_key": "unused",
                    "models": {"default": "small"},
                },
            }
            for name in ["first", "reserve"]
        },
    }
    if caps is not None:
        config["routing"] = {"effort_caps": caps}
    monkeypatch.setattr("omnigent.runtime.workflow.load_config", lambda: config)
    env = {
        "HARNESS_OPENAI_AGENTS_MODEL": "small",
        "HARNESS_OPENAI_AGENTS_API_KEY": "unused",
        "HARNESS_OPENAI_AGENTS_GATEWAY_BASE_URL": "https://first.example/v1",
    }
    _configure_sdk_fallback(env, "first")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("OPENAI_AGENTS_DISABLE_TRACING", "1")
    calls = []
    efforts = []
    transport = httpx.ASGITransport(app=app)

    async def send(self, request):
        calls.append(request.url.host)
        efforts.append((json.loads(request.content).get("reasoning") or {}).get("effort"))
        return await transport.handle_async_request(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    async with httpx.AsyncClient(transport=transport, base_url="https://x.example") as client:
        await client.post(
            "/mock/configure", json={"key": "small", "responses": [{"text": "ok"}] * 2}
        )
    health = [
        {"provider": "first", "model": "small", "quota_pool": None}
        | {"reason": "credit", "open_for_s": 840}
    ]
    executor = _build_openai_agents_sdk_executor()
    try:
        events = [
            event
            async for event in executor.run_turn(
                [{"role": "user", "content": "hello"}],
                [],
                "",
                ExecutorConfig(
                    extra={"provider_health": health}
                    | ({"reasoning_effort": effort} if effort else {})
                    | ({"reasoning_effort_routed": True} if routed else {})
                ),
            )
        ]
        assert calls == ["reserve.example"]
        assert isinstance(events[-1], TurnComplete) and events[-1].response == "ok"
        (decision,) = [event.item for event in events if isinstance(event, FallbackDecision)]
        assert decision["reason"] == "credit" and decision["skipped_before_request"]
        assert decision["would_switch_to"] == "reserve/small"
        # The effort is refitted to the fallback model, and recorded when it changed.
        assert efforts == [sent]
        assert decision.get("reasoning_effort") == sent
        source = "smart_routing" if routed else "caller"
        assert decision.get("reasoning_effort_source") == (source if sent else None)
    finally:
        await executor.close()


# AC-11
@pytest.mark.asyncio
async def test_policy_is_checked_again_before_the_alternate_runs(monkeypatch):
    from types import SimpleNamespace

    from omnigent.inner.executor import ExecutorError
    from omnigent.inner.openai_agents_sdk_harness import _build_openai_agents_sdk_executor
    from omnigent.runtime.workflow import _configure_sdk_fallback

    names = ["first", "reserve"]
    config = {
        "fallback": {
            "enabled": True,
            "chains": {"pool": [{"provider": name, "model": "small"} for name in names]},
        },
        "providers": {
            name: {
                "kind": "key",
                "openai": {
                    "base_url": f"https://{name}.example/v1",
                    "api_key": "unused",
                    "models": {"default": "small"},
                },
            }
            for name in names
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
    monkeypatch.setenv("OPENAI_AGENTS_DISABLE_TRACING", "1")
    calls = []
    transport = httpx.ASGITransport(app=app)

    async def send(self, request):
        calls.append(request.url.host)
        return await transport.handle_async_request(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    async with httpx.AsyncClient(transport=transport, base_url="https://x.example") as client:
        fault = {"error": "request rejected", "status_code": 402}
        await client.post("/mock/configure", json={"key": "small", "responses": [fault]})
    verdicts = iter(["POLICY_ACTION_ALLOW", "POLICY_ACTION_DENY"])

    async def evaluate(phase, data):
        return SimpleNamespace(action=next(verdicts), reason="not allowed there", data=None)

    executor = _build_openai_agents_sdk_executor()
    executor._policy_evaluator = evaluate
    try:
        messages = [{"role": "user", "content": "hello"}]
        events = [event async for event in executor.run_turn(messages, [], "")]
        assert calls == ["first.example"]
        assert isinstance(events[-1], ExecutorError)
        assert "not allowed there" in events[-1].message
    finally:
        await executor.close()
