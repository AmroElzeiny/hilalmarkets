"""Private editorial controls on the existing authenticated Telegram webhook."""

import os
import re
from uuid import UUID

from sqlalchemy import delete, insert, select, update

from ai_market_monitor.core.app_links import app_link
from ai_market_monitor.db.models import TelegramConversationState, User
from ai_market_monitor.db.models.enums import UserRole, UserStatus
from ai_market_monitor.editorial import schema as db
from ai_market_monitor.editorial.jobs import enqueue
from ai_market_monitor.editorial.workflow import (
    Policy,
    approve_idea,
    audit,
    authorize,
    change,
    now,
    one,
    policy,
    require,
)
from ai_market_monitor.telegram.types import (
    KEYBOARD_INLINE,
    TelegramButton,
    TelegramCallback,
    TelegramInboundMessage,
    TelegramOutboundMessage,
)

PREFIX = "ed:"
PROMPT_PREFIX = "editorial-prompt:"


def configured_admin_chat(settings=None):
    return (os.getenv("EDITORIAL_ADMIN_CHAT_ID") or
            getattr(settings, "sharia_admin_telegram_chat_id", "") or "").strip()


def prompt_key(chat_id, telegram_user_id):
    return PROMPT_PREFIX + chat_id + ":" + telegram_user_id


async def has_pending_prompt(session, chat_id, telegram_user_id, settings=None):
    if not await admin_actor(session, chat_id, telegram_user_id, settings):
        return False
    return bool(await one(session, db.jobs, db.jobs.c.key == prompt_key(chat_id, telegram_user_id)))


async def admin_actor(session, chat_id, telegram_user_id, settings=None):
    configured = configured_admin_chat(settings)
    if not re.fullmatch(r"-?\d+", configured) or chat_id != configured:
        return None
    if not configured.startswith("-") and chat_id != telegram_user_id:
        return None
    conversation = await session.scalar(
        select(TelegramConversationState).where(
            TelegramConversationState.telegram_user_id == telegram_user_id,
            TelegramConversationState.chat_id == telegram_user_id,
        )
    )
    if not conversation or not conversation.user_id:
        return None
    user = await session.get(User, conversation.user_id)
    if not user or user.role != UserRole.ADMIN or user.status != UserStatus.ACTIVE:
        return None
    return user.id


def reply(chat, text, buttons=None):
    return TelegramOutboundMessage(
        chat_id=chat, text=text, buttons=buttons or [], keyboard=KEYBOARD_INLINE
    )


def article_buttons(article, settings):
    ident = str(article.id)
    version = article.idea
    base = f"{PREFIX}"
    buttons = []
    if article.state in ("proposed", "deferred"):
        buttons.extend(
            [
                TelegramButton("Approve idea", f"{base}a:{ident}:{version}"),
                TelegramButton("Reject idea", f"{base}d:{ident}:{version}"),
            ]
        )
    if article.state in (
        "proposed",
        "deferred",
        "rejected",
        "approved",
        "writing",
        "review",
        "ready",
        "blocked",
        "scheduled",
        "update",
        "published",
    ):
        buttons.extend(
            [
                TelegramButton("Regenerate idea", f"{base}r:{ident}:{version}"),
                TelegramButton("Edit idea with prompt", f"{base}e:{ident}:{version}"),
            ]
        )
    if article.state in (
        "writing",
        "review",
        "ready",
        "blocked",
        "scheduled",
        "update",
        "published",
    ):
        buttons.append(
            TelegramButton("Regenerate text", f"{base}w:{ident}:{version}:{article.draft or 0}")
        )
        if article.draft:
            buttons.append(
                TelegramButton(
                    "Edit text with prompt", f"{base}t:{ident}:{version}:{article.draft}"
                )
            )
    if article.state == "ready":
        buttons.append(
            TelegramButton("Approve and publish", f"{base}f:{ident}:{version}:{article.draft}")
        )
        buttons.append(
            TelegramButton(
                "Preview article",
                "",
                app_link(
                    settings,
                    f"/dashboard/system-brain/content-studio/preview/{ident}/{article.draft}",
                ),
            )
        )
        buttons.append(TelegramButton("Reject draft", f"{base}d:{ident}:{version}:{article.draft}"))
    buttons.append(
        TelegramButton(
            "Content Studio",
            "",
            app_link(settings, f"/dashboard/system-brain/content-studio?article={ident}"),
        )
    )
    return buttons


async def overview(session, settings, chat):
    config = await policy(session)
    rows = (
        (
            await session.execute(
                select(db.articles, db.ideas.c.data)
                .join(db.ideas, db.ideas.c.article == db.articles.c.id)
                .where(db.ideas.c.version == db.articles.c.idea)
                .order_by(db.articles.c.created.desc())
                .limit(5)
            )
        )
        .mappings()
        .all()
    )
    lines = [
        f"Content Studio · {'on' if config.flow else 'off'}",
        f"AI {'on' if config.ai else 'off'} · Scheduling {'on' if config.scheduling else 'off'} "
        f"· Publication {'on' if config.publication else 'off'}",
        "Idea discovery · "
        + (
            f"every {config.discovery_interval_hours} hours from 07:00 Cairo"
            if config.discovery_interval_hours
            else "07:00, 13:00, 18:00 Cairo"
        ),
    ]
    lines.extend(f"{row.state} · {row.data['headline']} · {row.id}" for row in rows)
    buttons = [
        TelegramButton(
            "Turn flow off" if config.flow else "Turn flow on", "ed:off" if config.flow else "ed:on"
        ),
        TelegramButton("Idea interval", "ed:interval"),
    ]
    buttons.extend(
        TelegramButton(f"Open · {row.data['headline'][:32]}", f"ed:o:{row.id}:{row.idea}")
        for row in rows
    )
    return reply(chat, "\n".join(lines), buttons)


async def handle_message(session, settings, message: TelegramInboundMessage):
    actor = await admin_actor(session, message.chat_id, message.telegram_user_id, settings)
    if actor is None:
        return reply(
            message.chat_id, "Editorial controls require the linked administrator account."
        )
    text = message.text.strip()
    key = prompt_key(message.chat_id, message.telegram_user_id)
    if text == "/editorial cancel":
        await session.execute(delete(db.jobs).where(db.jobs.c.key == key))
        await audit(session, "Telegram prompt canceled", actor=actor)
        return await overview(session, settings, message.chat_id)
    if text.startswith("/editorial"):
        return await overview(session, settings, message.chat_id)
    pending = await one(session, db.jobs, db.jobs.c.key == key, lock=True)
    if not pending:
        return await overview(session, settings, message.chat_id)
    require(0 < len(text) <= 2000, "Send an editing instruction of at most 2,000 characters.")
    article = await one(session, db.articles, db.articles.c.id == pending.article)
    require(
        article and article.idea == pending.data["idea"], "Idea changed. Open the latest version."
    )
    require(article.draft == pending.data["draft"], "Draft changed. Open the latest version.")
    config = await policy(session, True)
    require(config.flow and config.ai, "Enable editorial generation first.")
    stage = pending.data["stage"]
    if stage == "idea_revision":
        require(
            article.state
            in (
                "proposed",
                "deferred",
                "rejected",
                "approved",
                "writing",
                "review",
                "ready",
                "blocked",
                "scheduled",
                "update",
                "published",
            ),
            "Reopen the idea in Content Studio first.",
        )
    else:
        require(
            article.state
            in ("writing", "review", "ready", "blocked", "scheduled", "update", "published"),
            "Complete research first.",
        )
    await enqueue(session, article, stage, instruction=text)
    await session.execute(delete(db.jobs).where(db.jobs.c.key == key))
    await audit(
        session, "Telegram edit requested", article.id, actor, stage=stage, instruction=text
    )
    return reply(message.chat_id, "Edit queued. The new version will require review and approval.")


async def handle_callback(session, settings, callback: TelegramCallback):
    actor = await admin_actor(session, callback.chat_id, callback.telegram_user_id, settings)
    if actor is None:
        return reply(
            callback.chat_id, "Editorial controls require the linked administrator account."
        )
    parts = callback.data.split(":")
    op = parts[1] if len(parts) > 1 else ""
    config = await policy(session, True)
    if op in ("on", "off"):
        new = Policy.model_validate({**config.model_dump(), "flow": op == "on"})
        await session.execute(
            update(db.settings).where(db.settings.c.id == 1).values(data=new.model_dump())
        )
        await audit(session, "Telegram flow changed", actor=actor, enabled=new.flow)
        return await overview(session, settings, callback.chat_id)
    if op == "interval":
        buttons = [TelegramButton("Default times", "ed:i:0")]
        buttons += [TelegramButton(f"Every {h} hours", f"ed:i:{h}") for h in (4, 6, 8, 12, 24)]
        return reply(
            callback.chat_id,
            "Choose the idea discovery interval, starting at 07:00 Cairo.",
            buttons,
        )
    if op == "i" and len(parts) == 3:
        hours = int(parts[2])
        require(hours in (0, 4, 6, 8, 12, 24), "Choose an offered interval.")
        new = Policy.model_validate(
            {**config.model_dump(), "discovery_interval_hours": hours or None}
        )
        await session.execute(
            update(db.settings).where(db.settings.c.id == 1).values(data=new.model_dump())
        )
        await audit(
            session, "Discovery interval changed", actor=actor, hours=new.discovery_interval_hours
        )
        return await overview(session, settings, callback.chat_id)
    require(
        len(parts) in (4, 5) and op in ("a", "d", "r", "e", "w", "t", "o", "f"),
        "This button has expired.",
    )
    ident = UUID(parts[2])
    expected = int(parts[3])
    article = await one(session, db.articles, db.articles.c.id == ident, lock=True)
    require(article and article.idea == expected, "Idea changed. Open the latest version.")
    if op in ("w", "t", "f") or len(parts) == 5:
        require(
            len(parts) == 5 and article.draft == int(parts[4]),
            "Draft changed. Open the latest version.",
        )
    if op == "o":
        idea = await one(
            session, db.ideas, db.ideas.c.article == ident, db.ideas.c.version == expected
        )
        return reply(
            callback.chat_id,
            f"{idea.data['headline']}\n{idea.data['question']}\n"
            f"Angle: {idea.data['angle']}\nState: {article.state}",
            article_buttons(article, settings),
        )
    if op == "a":
        await approve_idea(session, article, actor, expected)
        return reply(callback.chat_id, "Idea approved. The flow will prepare research and a draft.")
    if op == "f":
        await authorize(session, settings, article, actor, article.draft)
        return reply(callback.chat_id, "Article approved and published. The decision is recorded.")
    if op == "d":
        require(
            article.state != "ready" or len(parts) == 5, "Draft changed. Open the latest version."
        )
        require(
            article.state
            in (
                "proposed",
                "deferred",
                "approved",
                "writing",
                "review",
                "ready",
                "blocked",
                "scheduled",
            ),
            "Review this article in Content Studio.",
        )
        await change(
            session, article,
            state="published" if article.published is not None else "rejected",
            authorization=None, due=None,
        )
        await audit(session, "Telegram rejected", ident, actor, version=expected)
        return reply(callback.chat_id, "Rejected. The decision is recorded in Content Studio.")
    require(config.flow and config.ai, "Enable editorial generation first.")
    if op in ("r", "e"):
        require(
            article.state
            in (
                "proposed",
                "deferred",
                "rejected",
                "approved",
                "writing",
                "review",
                "ready",
                "blocked",
                "scheduled",
                "update",
                "published",
            ),
            "Reopen the idea in Content Studio first.",
        )
    else:
        require(
            article.state
            in ("writing", "review", "ready", "blocked", "scheduled", "update", "published"),
            "Complete research first.",
        )
    stage = "idea_revision" if op in ("r", "e") else "revision" if op == "t" else "writer"
    if op in ("e", "t"):
        key = prompt_key(callback.chat_id, callback.telegram_user_id)
        await session.execute(delete(db.jobs).where(db.jobs.c.key == key))
        await session.execute(
            insert(db.jobs).values(
                key=key,
                article=ident,
                state="waiting",
                created=now(),
                data={"stage": stage, "idea": expected, "draft": article.draft},
            )
        )
        return reply(
            callback.chat_id,
            "Send the editing instruction in this chat. English or Egyptian Arabic is supported. "
            "Send /editorial cancel to cancel.",
        )
    await enqueue(session, article, stage)
    await audit(session, "Telegram regeneration requested", ident, actor, stage=stage)
    return reply(callback.chat_id, "Regeneration queued. The result requires review and approval.")
