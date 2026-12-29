"""Read-only deployment checks. Prints configuration names, never secret values."""

import asyncio
import json
import urllib.request
from urllib.parse import urlsplit

from sqlalchemy import func, select

from ai_market_monitor.core.config import get_settings
from ai_market_monitor.core.database import SessionFactory
from ai_market_monitor.db.models import ReviewCase, TelegramNotificationAttempt
from ai_market_monitor.editorial.telegram import configured_admin_chat
from ai_market_monitor.editorial.workflow import policy
from ai_market_monitor.services.feature_control import STOPPED_COIN_TASKS
from ai_market_monitor.services.sharia_governance import OPEN_REMINDER_STATES
from ai_market_monitor.worker import app


async def inspect():
    settings = get_settings()
    scheduled = {entry["task"] for entry in app.conf.beat_schedule.values()}
    assert not STOPPED_COIN_TASKS.intersection(scheduled), "Automatic coin jobs still scheduled"
    assert "ai_market_monitor.schedule_due_scans" in scheduled, "Customer scan scheduler missing"
    assert "ai_market_monitor.retry_telegram_deliveries" in scheduled, "Customer delivery missing"
    assert "ai_market_monitor.editorial_tick" in scheduled, "Editorial scheduler missing"
    async with SessionFactory() as session:
        eligible = ReviewCase.state.in_(OPEN_REMINDER_STATES) & ReviewCase.done_at.is_(None)
        pending = await session.scalar(select(func.count()).select_from(ReviewCase).where(eligible))
        notifications = await session.scalar(
            select(func.count())
            .select_from(TelegramNotificationAttempt)
            .where(TelegramNotificationAttempt.status.in_({"pending", "retryable"}))
        )
        config = await policy(session)
    assert pending == 0, f"Pending cases still eligible for deletion: {pending}"
    assert notifications == 0, f"Unsent Shariah notifications still queued: {notifications}"
    for path in ("/health", "/blog"):
        with urllib.request.urlopen("http://127.0.0.1:8000" + path, timeout=15) as response:
            assert response.status == 200, path
    models = {
        name: getattr(settings, name, None)
        for name in (
            "ai_interpreter_provider",
            "openai_model",
            "ai_setup_simple_model",
            "ai_setup_complex_model",
            "sharia_ai_model",
            "sharia_source_ai_model",
            "coin_terms_ai_model",
            "hilal_chat_ai_model",
            "public_chat_ai_model",
            "system_brain_ai_model",
            "capability_embedding_model",
            "capability_extension_draft_model",
            "capability_extension_implementation_model",
            "capability_extension_review_model",
        )
    }
    endpoint = urlsplit(str(settings.openai_base_url))
    models["setup_provider_host"] = endpoint.hostname
    print(
        json.dumps(
            {
                "pending_cases_to_delete": pending,
                "queued_shariah_notifications": notifications,
                "coin_automation": "off",
                "customer_monitor_schedule": "retained",
                "blog_http": 200,
                "editorial": {
                    "flow": config.flow,
                    "ai": config.ai,
                    "publication": config.publication,
                    "scheduling": config.scheduling,
                    "notifications": config.notifications,
                    "telegram_chat_configured": bool(configured_admin_chat(settings)),
                    "provider": "opencode_go",
                    "provider_key_configured": settings.opencode_go_api_key is not None,
                    "writer": config.writer,
                    "critic": config.critic,
                },
                "ai_models": models,
            },
            indent=2,
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    asyncio.run(inspect())
