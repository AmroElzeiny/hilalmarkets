"""Check the existing OpenCode Go account; --enable starts the editorial workflow.

Preflight uses only model/usage reads. It neither generates nor publishes content.
Final publication remains bound to explicit approval of the reviewed article version.
"""

import argparse
import asyncio
import json

from sqlalchemy import update

from ai_market_monitor.core.config import get_settings
from ai_market_monitor.core.database import SessionFactory, engine
from ai_market_monitor.editorial import schema as db
from ai_market_monitor.editorial.provider import LIMITS, OpenCodeGo
from ai_market_monitor.editorial.telegram import configured_admin_chat
from ai_market_monitor.editorial.workflow import Policy, audit, enabled, policy, require


async def commission(*, enable=False, pause=False):
    settings = get_settings()
    if pause:
        async with SessionFactory() as session, session.begin():
            current = await policy(session, True)
            changed = Policy.model_validate({**current.model_dump(), "flow": False, "ai": False})
            await session.execute(
                update(db.settings).where(db.settings.c.id == 1).values(data=changed.model_dump())
            )
            await audit(session, "Operator paused editorial", source="server command")
        print(json.dumps({"flow": False, "ai": False}))
        return
    provider = OpenCodeGo(settings)
    async with SessionFactory() as session:
        before = await policy(session)
    reports = []
    for role in ("writer", "critic", "processing", "premium"):
        model = getattr(before, role)
        meters, maximum = await provider.quote(model, "Editorial account preflight", LIMITS[role])
        require(
            all(m["status"] == "ok" and m["percent"] < 80 for m in meters.values()),
            "Go account protection is active.",
        )
        reports.append({"role": role, "model": model, "maximum_allowance_millionths": maximum})
    if enable:
        require(
            settings.telegram_enabled
            and settings.telegram_adapter == "http"
            and settings.telegram_bot_token is not None
            and configured_admin_chat(settings),
            "Configure the existing Telegram bot and administrator chat first.",
        )
        require(
            all(
                enabled(settings, key)
                for key in ("ai", "scheduling", "publication", "notifications")
            ),
            "An environment ceiling disables editorial operations.",
        )
        async with SessionFactory() as session, session.begin():
            current = await policy(session, True)
            require(current == before, "Editorial settings changed during preflight. Run again.")
            changed = Policy.model_validate(
                {
                    **current.model_dump(),
                    "flow": True,
                    "ai": True,
                    "scheduling": True,
                    "publication": True,
                    "notifications": True,
                }
            )
            await session.execute(
                update(db.settings).where(db.settings.c.id == 1).values(data=changed.model_dump())
            )
            await audit(session, "Operator commissioned editorial", source="server command")
    print(
        json.dumps(
            {"provider": "opencode_go", "models": reports, "enabled": enable, "inference_calls": 0},
            indent=2,
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    controls = parser.add_mutually_exclusive_group()
    controls.add_argument("--enable", action="store_true")
    controls.add_argument("--pause", action="store_true")
    args = parser.parse_args()

    async def main():
        try:
            await commission(enable=args.enable, pause=args.pause)
        finally:
            await engine.dispose()

    asyncio.run(main())
