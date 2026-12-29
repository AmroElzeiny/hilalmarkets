from datetime import UTC, datetime
from uuid import uuid4

import pytest

from ai_market_monitor.api.routers.telegram import process_telegram_update
from ai_market_monitor.db.models import TelegramConversationState, User
from ai_market_monitor.db.models.enums import UserRole, UserStatus
from ai_market_monitor.editorial import schema as db
from ai_market_monitor.editorial import telegram as bot
from ai_market_monitor.editorial import workflow as w
from ai_market_monitor.editorial.jobs import process
from ai_market_monitor.telegram.types import TelegramCallback, TelegramInboundMessage
from tests.integration.test_editorial import Offline, ready, seed

pytestmark = pytest.mark.asyncio


async def admin_session(ctx, monkeypatch):
    monkeypatch.setenv("EDITORIAL_ADMIN_CHAT_ID", "123456789")
    async with ctx["session_factory"]() as s:
        user = User(role=UserRole.ADMIN, status=UserStatus.ACTIVE, locale="en", timezone="UTC")
        s.add(user)
        await s.flush()
        s.add(
            TelegramConversationState(
                user_id=user.id,
                telegram_user_id="123456789",
                chat_id="123456789",
                flow="main_menu",
                step="idle",
                state_data={},
                correlation_id="editorial-test",
            )
        )
        await s.commit()
        return user.id


def callback(data, user="123456789", chat="123456789"):
    return TelegramCallback(
        callback_query_id=str(uuid4()), telegram_user_id=user, chat_id=chat, data=data
    )


async def test_private_linked_admin_controls_flow_and_interval(test_context, monkeypatch):
    await seed(test_context, monkeypatch)
    await admin_session(test_context, monkeypatch)
    settings = test_context["settings"]
    async with test_context["session_factory"]() as s:
        refused = await bot.handle_callback(s, settings, callback("ed:off", user="other"))
        assert "linked administrator" in refused.text
        assert (await w.policy(s)).flow
        await bot.handle_callback(s, settings, callback("ed:off"))
        assert not (await w.policy(s)).flow
        await bot.handle_callback(s, settings, callback("ed:on"))
        await bot.handle_callback(s, settings, callback("ed:i:6"))
        assert (await w.policy(s)).flow
        assert (await w.policy(s)).discovery_interval_hours == 6
        await s.commit()


async def test_telegram_idea_approval_binds_current_version(test_context, monkeypatch):
    ident = await seed(test_context, monkeypatch)
    actor = await admin_session(test_context, monkeypatch)
    async with test_context["session_factory"]() as s:
        await bot.handle_callback(s, test_context["settings"], callback(f"ed:a:{ident}:1"))
        article = await w.one(s, db.articles, db.articles.c.id == ident)
        assert article.state == "approved"
        approval = await w.one(s, db.approvals, db.approvals.c.article == ident)
        assert approval.actor == actor and approval.kind == "idea" and approval.version == 1
        with pytest.raises(ValueError, match="Review the current idea"):
            await bot.handle_callback(s, test_context["settings"], callback(f"ed:a:{ident}:1"))
        assert not await w.one(s, db.approvals, db.approvals.c.kind == "final")
        await s.commit()


async def test_telegram_edit_prompt_queues_a_new_unapproved_idea(test_context, monkeypatch):
    ident = await seed(test_context, monkeypatch)
    await admin_session(test_context, monkeypatch)
    settings = test_context["settings"]
    async with test_context["session_factory"]() as s:
        await bot.handle_callback(s, settings, callback(f"ed:e:{ident}:1"))
        assert await w.one(s, db.jobs, db.jobs.c.key == bot.prompt_key("123456789", "123456789"))
        response = await bot.handle_message(
            s,
            settings,
            TelegramInboundMessage(
                telegram_user_id="123456789",
                chat_id="123456789",
                text="اختصر الفكرة وقارن المصادر المنشورة",
            ),
        )
        assert "queued" in response.text
        assert not await w.one(
            s, db.jobs, db.jobs.c.key == bot.prompt_key("123456789", "123456789")
        )
        job = (
            (
                await s.execute(
                    db.jobs.select().where(db.jobs.c.article == ident, db.jobs.c.state == "pending")
                )
            )
            .mappings()
            .one()
        )
        assert job.data["stage"] == "idea_revision"
        assert "اختصر" in job.data["instruction"]
        assert (await w.one(s, db.articles, db.articles.c.id == ident)).state == "proposed"
        await s.commit()


async def test_regenerated_idea_requires_a_fresh_approval(test_context, monkeypatch):
    ident = await seed(test_context, monkeypatch)
    await admin_session(test_context, monkeypatch)

    class IdeaWriter(Offline):
        async def generate(self, model, prompt, limit):
            import json

            data = json.loads(prompt)
            assert data["stage"] == "idea_revision"
            idea = data["input"]["idea"].copy()
            for key in ("score", "evidence", "priority"):
                idea.pop(key)
            idea["headline"] = "A different view of market report periods"
            idea["keyword"] = "report period comparison"
            return json.dumps(idea), 50, {"completion_tokens": 30, "reasoning_tokens": 2}

    factory = test_context["session_factory"]
    async with factory() as s:
        await bot.handle_callback(s, test_context["settings"], callback(f"ed:r:{ident}:1"))
        await s.commit()
    await process(factory, test_context["settings"], IdeaWriter())
    async with factory() as s:
        article = await w.one(s, db.articles, db.articles.c.id == ident)
        assert article.idea == 2 and article.state == "proposed"
        assert not await w.one(s, db.approvals, db.approvals.c.article == ident)


async def test_regenerated_idea_cannot_add_unprovided_sources(test_context, monkeypatch):
    ident = await seed(test_context, monkeypatch)
    await admin_session(test_context, monkeypatch)

    class InventedSource(Offline):
        async def generate(self, model, prompt, limit):
            import json

            data = json.loads(prompt)["input"]["idea"].copy()
            for key in ("score", "evidence", "priority"):
                data.pop(key)
            data["sources"] = [str(uuid4())]
            return json.dumps(data), 50, {"completion_tokens": 30, "reasoning_tokens": 2}

    factory = test_context["session_factory"]
    async with factory() as s:
        await bot.handle_callback(s, test_context["settings"], callback(f"ed:r:{ident}:1"))
        await s.commit()
    await process(factory, test_context["settings"], InventedSource())
    async with factory() as s:
        article = await w.one(s, db.articles, db.articles.c.id == ident)
        job = (await s.execute(db.jobs.select().where(db.jobs.c.article == ident))).mappings().one()
        assert article.idea == 1 and article.state == "proposed"
        assert job.state == "failed"


async def test_existing_webhook_routes_editorial_updates_once(test_context, monkeypatch):
    await seed(test_context, monkeypatch)
    await admin_session(test_context, monkeypatch)
    sent = []

    class Adapter:
        async def deliver(self, message):
            sent.append(message)
            return type("Result", (), {"message_ids": [str(len(sent))]})()

        async def answer_callback(self, callback_query_id):
            return None

    update = {
        "update_id": 987654,
        "callback_query": {
            "id": "editorial-callback-1",
            "from": {"id": 123456789},
            "message": {"message_id": 45, "chat": {"id": 123456789}},
            "data": "ed:off",
        },
    }
    async with test_context["session_factory"]() as s:
        kwargs = dict(
            session=s,
            settings=test_context["settings"],
            previewer=None,
            adapter=Adapter(),
        )
        first = await process_telegram_update(update, **kwargs)
        second = await process_telegram_update(update, **kwargs)
        assert first["ok"] and second["replayed"]
        assert len(sent) == 1
        assert not (await w.policy(s)).flow


async def test_idea_regeneration_clears_scheduled_publication(test_context, monkeypatch):
    ident = await seed(test_context, monkeypatch)
    await admin_session(test_context, monkeypatch)
    async with test_context["session_factory"]() as s:
        await s.execute(
            db.articles.update()
            .where(db.articles.c.id == ident)
            .values(state="scheduled", authorization=uuid4(), due=w.now())
        )
        await bot.handle_callback(s, test_context["settings"], callback(f"ed:r:{ident}:1"))
        article = await w.one(s, db.articles, db.articles.c.id == ident)
        assert article.state == "blocked"
        assert article.authorization is None and article.due is None


async def test_custom_idea_interval_runs_once_per_cairo_slot(test_context, monkeypatch):
    from ai_market_monitor.editorial import jobs

    factory = test_context["session_factory"]
    async with factory() as s:
        await s.execute(
            db.settings.insert().values(
                id=1, data={"scheduling": True, "discovery_interval_hours": 6}
            )
        )
        await s.commit()
    discovered = []

    async def record(s, settings):
        discovered.append(True)

    monkeypatch.setattr(jobs, "discover", record)
    for hour, expected in ((5, 1), (5, 1), (10, 1), (11, 2), (17, 3)):
        monkeypatch.setattr(jobs, "now", lambda hour=hour: datetime(2027, 1, 1, hour, tzinfo=UTC))
        await jobs.tick(factory, test_context["settings"])
        assert len(discovered) == expected


async def test_stale_telegram_text_controls_do_not_touch_newer_draft(test_context, monkeypatch):
    ident = await seed(test_context, monkeypatch)
    await admin_session(test_context, monkeypatch)
    settings = test_context["settings"]
    async with test_context["session_factory"]() as s:
        await s.execute(
            db.articles.update().where(db.articles.c.id == ident).values(state="ready", draft=1)
        )
        await bot.handle_callback(s, settings, callback(f"ed:t:{ident}:1:1"))
        await s.execute(db.articles.update().where(db.articles.c.id == ident).values(draft=2))
        with pytest.raises(ValueError, match="Draft changed"):
            await bot.handle_message(
                s,
                settings,
                TelegramInboundMessage(
                    telegram_user_id="123456789", chat_id="123456789", text="Shorten the opening"
                ),
            )
        with pytest.raises(ValueError, match="Draft changed"):
            await bot.handle_callback(s, settings, callback(f"ed:w:{ident}:1:1"))
        with pytest.raises(ValueError, match="Draft changed"):
            await bot.handle_callback(s, settings, callback(f"ed:d:{ident}:1:1"))
        assert not (
            await s.execute(
                db.jobs.select().where(db.jobs.c.article == ident, db.jobs.c.state == "pending")
            )
        ).first()


async def test_telegram_final_approval_publishes_only_the_current_reviewed_draft(
    test_context, monkeypatch
):
    ident = await ready(test_context, monkeypatch)
    actor = await admin_session(test_context, monkeypatch)
    async with test_context["session_factory"]() as s:
        with pytest.raises(ValueError, match="Draft changed"):
            await bot.handle_callback(s, test_context["settings"], callback(f"ed:f:{ident}:1:2"))
        await bot.handle_callback(s, test_context["settings"], callback(f"ed:f:{ident}:1:1"))
        article = await w.one(s, db.articles, db.articles.c.id == ident)
        assert article.state == "published" and article.published == 1
        approval = await w.one(
            s, db.approvals, db.approvals.c.article == ident, db.approvals.c.kind == "final"
        )
        assert approval.actor == actor and approval.version == 1
        with pytest.raises(ValueError, match="latest version"):
            await bot.handle_callback(s, test_context["settings"], callback(f"ed:f:{ident}:1:1"))


async def test_telegram_final_approval_respects_flow_pause(test_context, monkeypatch):
    ident = await ready(test_context, monkeypatch)
    await admin_session(test_context, monkeypatch)
    async with test_context["session_factory"]() as s:
        await bot.handle_callback(s, test_context["settings"], callback("ed:off"))
        with pytest.raises(ValueError, match="Publication paused"):
            async with s.begin_nested():
                await bot.handle_callback(
                    s, test_context["settings"], callback(f"ed:f:{ident}:1:1")
                )
        article = await w.one(s, db.articles, db.articles.c.id == ident)
        assert article.published is None and article.state == "ready"
        assert not await w.one(s, db.approvals, db.approvals.c.kind == "final")


async def test_custom_interval_continues_across_midnight(test_context, monkeypatch):
    from ai_market_monitor.editorial import jobs

    async with test_context["session_factory"]() as s:
        await s.execute(db.settings.insert().values(
            id=1, data={"scheduling": True, "discovery_interval_hours": 6}
        ))
        await s.commit()
    discovered = []

    async def record(s, settings):
        discovered.append(True)

    monkeypatch.setattr(jobs, "discover", record)
    for day, hour, count in ((1, 17, 1), (1, 22, 1), (1, 23, 2), (2, 4, 2), (2, 5, 3)):
        monkeypatch.setattr(jobs, "now", lambda day=day, hour=hour:
            datetime(2027, 1, day, hour, tzinfo=UTC))
        await jobs.tick(test_context["session_factory"], test_context["settings"])
        assert len(discovered) == count


async def test_approved_idea_advances_to_research_and_writer_queue(test_context, monkeypatch):
    from ai_market_monitor.editorial.jobs import prepare_approved

    ident = await seed(test_context, monkeypatch)
    await admin_session(test_context, monkeypatch)
    factory = test_context["session_factory"]
    async with factory() as s:
        await bot.handle_callback(s, test_context["settings"], callback(f"ed:a:{ident}:1"))
        await s.commit()
    await prepare_approved(factory, test_context["settings"])
    async with factory() as s:
        article = await w.one(s, db.articles, db.articles.c.id == ident)
        assert article.state == "writing"
        job = await w.one(s, db.jobs, db.jobs.c.article == ident)
        assert job.state == "pending" and job.data["stage"] == "writer"
        assert not await w.one(s, db.approvals, db.approvals.c.kind == "final")


async def test_group_controls_require_a_linked_active_admin(test_context, monkeypatch):
    await seed(test_context, monkeypatch)
    await admin_session(test_context, monkeypatch)
    monkeypatch.setenv("EDITORIAL_ADMIN_CHAT_ID", "-1009876543210")
    async with test_context["session_factory"]() as s:
        refused = await bot.handle_callback(
            s, test_context["settings"], callback("ed:off", user="987654321", chat="-1009876543210")
        )
        assert "linked administrator" in refused.text and (await w.policy(s)).flow
        await bot.handle_callback(
            s, test_context["settings"], callback("ed:off", chat="-1009876543210")
        )
        assert not (await w.policy(s)).flow
        assert bot.prompt_key("-1009876543210", "123") != bot.prompt_key("-1009876543210", "456")


async def test_existing_admin_chat_can_be_used_without_new_env_value(test_context, monkeypatch):
    await seed(test_context, monkeypatch)
    await admin_session(test_context, monkeypatch)
    monkeypatch.delenv("EDITORIAL_ADMIN_CHAT_ID")
    settings = test_context["settings"].model_copy(
        update={"sharia_admin_telegram_chat_id": "-1009876543210"}
    )
    async with test_context["session_factory"]() as s:
        await bot.handle_callback(s, settings, callback("ed:off", chat="-1009876543210"))
        assert not (await w.policy(s)).flow


async def test_idea_digest_uses_working_inline_callbacks(test_context, monkeypatch):
    from ai_market_monitor.editorial import distribution
    from ai_market_monitor.telegram.types import KEYBOARD_INLINE

    await seed(test_context, monkeypatch)
    monkeypatch.setenv("EDITORIAL_ADMIN_CHAT_ID", "123456789")
    delivered = []

    class Adapter:
        def __init__(self, settings):
            pass

        async def deliver(self, message):
            delivered.append(message)

    monkeypatch.setattr(distribution, "TelegramHttpAdapter", Adapter)
    async with test_context["session_factory"]() as s:
        config = await w.policy(s)
        await s.execute(db.settings.update().values(
            data={**config.model_dump(), "notifications": True}
        ))
        await w.audit(s, "Digest")
        await s.commit()
    settings = test_context["settings"].model_copy(update={"app_env": "production"})
    await distribution.notify(test_context["session_factory"], settings)
    assert len(delivered) == 1 and delivered[0].keyboard == KEYBOARD_INLINE
    assert delivered[0].buttons and all(
        b.callback_data.startswith("ed:o:") for b in delivered[0].buttons
    )
