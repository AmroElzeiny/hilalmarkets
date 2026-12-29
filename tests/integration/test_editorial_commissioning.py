import json

import pytest
from pydantic import SecretStr

from ai_market_monitor.editorial import schema as db
from ai_market_monitor.editorial.workflow import policy
from scripts import commission_editorial as commissioning


@pytest.mark.asyncio
@pytest.mark.parametrize("accessible", [True, False])
async def test_enablement_checks_go_access_before_enabling_flow(
    test_context, monkeypatch, capsys, accessible
):
    factory = test_context["session_factory"]
    monkeypatch.setattr(commissioning, "SessionFactory", factory)
    settings = test_context["settings"].model_copy(update={
        "opencode_go_api_key": SecretStr("synthetic-secret-never-print"),
        "telegram_enabled": True, "telegram_adapter": "http",
        "telegram_bot_token": SecretStr("synthetic-bot-token"),
        "sharia_admin_telegram_chat_id": "-1009876543210",
    })
    monkeypatch.setattr(commissioning, "get_settings", lambda: settings)
    roles = []

    class Go:
        def __init__(self, settings):
            pass

        async def quote(self, model, prompt, limit):
            if not accessible:
                raise ValueError("Go access refused")
            roles.append(model)
            return {"monthly": {"status": "ok", "percent": 1}}, 100

    monkeypatch.setattr(commissioning, "OpenCodeGo", Go)
    async with factory() as s:
        await s.execute(db.settings.insert().values(id=1, data={}))
        await s.commit()
    if accessible:
        await commissioning.commission(enable=True)
        output = capsys.readouterr().out
        assert json.loads(output)["inference_calls"] == 0
        assert "synthetic-secret" not in output and "synthetic-bot" not in output
        assert set(roles) == {"glm-5.3", "minimax-m3", "glm-5.3-flash", "kimi-k3.1-pro"}
    else:
        with pytest.raises(ValueError, match="Go access refused"):
            await commissioning.commission(enable=True)
    async with factory() as s:
        config = await policy(s)
        assert config.ai == accessible and config.notifications == accessible
        assert config.publication == accessible and config.scheduling == accessible
