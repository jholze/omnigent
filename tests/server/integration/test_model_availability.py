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
