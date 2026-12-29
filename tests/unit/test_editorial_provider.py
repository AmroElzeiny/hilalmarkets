from copy import deepcopy
from decimal import Decimal

import httpx
import pytest
from pydantic import SecretStr

from ai_market_monitor.core.config import Settings
from ai_market_monitor.editorial import provider as go


def catalog(model="glm-5.3"):
    return {
        "data": [
            {
                "id": model,
                "type": "chat",
                "limit": {"context": 200000, "output": 10000},
                "go": {"monthly_usage": {"go": 20, "go-plus": 80, "go-teams": 30}},
                "cost": {"text": {"input": {"price": 1}, "output": {"price": 2}}},
            }
        ]
    }


def client():
    return go.OpenCodeGo(Settings(_env_file=None, opencode_go_api_key=SecretStr("synthetic-test")))


@pytest.mark.parametrize("model", ["glm-5.3", "glm-5.3-flash", "minimax-m3", "kimi-k3.1-pro"])
async def test_real_go_contract_quotes_and_reads_reported_allowance(monkeypatch, model):
    calls = []

    async def request(settings, method, url, **kwargs):
        calls.append((method, url, kwargs))
        if url.endswith("/models"):
            data = catalog(model)
        elif url.endswith("/usage"):
            data = {"usage": {"monthly": {"percent": 10}}}
        else:
            data = {
                "model": model,
                "choices": [{"finish_reason": "stop", "message": {"content": '{"findings": []}'}}],
                "usage": {
                    "cost": 0,
                    "opencode": {"billing_source": "go", "allowance": 0.0001},
                },
            }
        return httpx.Response(200, json=data, request=httpx.Request(method, url))

    monkeypatch.setattr(go, "provider_request", request)
    c = client()
    _, maximum = await c.quote(model, "prompt", 100)
    assert maximum == 113  # ceil(((6 + 2048) * 1 + 100 * 2) / 20)
    raw, actual, _ = await c.generate(model, "prompt", 100)
    assert raw == '{"findings": []}' and actual == 5
    assert [url for _, url, _ in calls] == [go.GO + "/models", go.GO + "/usage", go.CHAT]
    assert all(not kwargs["retry"] for _, _, kwargs in calls)
    assert len({kwargs["headers"]["x-opencode-session"] for _, _, kwargs in calls}) == 1
    assert calls[-1][2]["json"]["model"] == model


@pytest.mark.parametrize("source,cost", [("balance", 0), ("go", 0.1), ("free", 0)])
async def test_go_never_accepts_a_balance_billed_fallback(monkeypatch, source, cost):
    async def request(*args):
        return {
            "model": "glm-5.3",
            "usage": {"cost": cost, "opencode": {"billing_source": source, "allowance": 0.001}},
        }

    c = client()
    c.allowances["glm-5.3"] = Decimal(20)
    monkeypatch.setattr(c, "request", request)
    with pytest.raises(ValueError, match="Balance billing"):
        await c.generate("glm-5.3", "prompt", 100)


@pytest.mark.parametrize("field", ["go", "cost", "limit"])
async def test_metadata_loss_stops_generation_before_any_completion(monkeypatch, field):
    data = deepcopy(catalog())
    data["data"][0].pop(field)

    async def request(url, payload=None):
        assert payload is None
        return data

    c = client()
    monkeypatch.setattr(c, "request", request)
    with pytest.raises(ValueError):
        await c.quote("glm-5.3", "prompt", 100)
