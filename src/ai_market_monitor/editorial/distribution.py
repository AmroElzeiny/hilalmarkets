"""Create private derivatives and deliver opt-in, authenticated admin reminders."""

from datetime import timedelta

from sqlalchemy import insert, select, update

from ai_market_monitor.core.app_links import app_link, site_link
from ai_market_monitor.editorial import schema as db
from ai_market_monitor.editorial.workflow import (
    audit,
    enabled,
    now,
    one,
    policy,
    require,
    verify_revision,
    version,
)
from ai_market_monitor.telegram.adapter import TelegramHttpAdapter
from ai_market_monitor.telegram.types import (
    KEYBOARD_INLINE,
    TelegramButton,
    TelegramOutboundMessage,
)


async def derivatives(s, settings, article, actor):
    config = await policy(s, True)
    require(
        config.social and enabled(settings, "social") and article.state == "published",
        "Enable social drafts for a published article.",
    )
    rev = await version(s, article, number=article.published)
    await verify_revision(s, settings, rev)
    key = f"social:{rev.id}"
    require(not await one(s, db.jobs, db.jobs.c.key == key), "Drafts already exist.")
    draft = rev.data["draft"]
    url = site_link(settings, "/blog/" + article.slug)
    body = draft["summary"]
    paragraphs = [p["text"] for p in draft["paragraphs"]]
    short = draft["title"] + "\n" + url
    data = {
        "X": short,
        "X thread": [short, *paragraphs],
        "LinkedIn": body + "\n" + url,
        "Instagram": [draft["title"], *paragraphs, url],
        "Video script": [body, *paragraphs],
        "Newsletter": body + "\n" + url,
        "Founder": short + "\n" + body,
    }
    await s.execute(
        insert(db.jobs).values(key=key, article=article.id, state="draft", created=now(), data=data)
    )
    await audit(s, "Social drafts prepared", article.id, actor, version=rev.version)


async def notify(factory, settings):
    from ai_market_monitor.editorial.telegram import configured_admin_chat

    chat = configured_admin_chat(settings)
    if not chat or settings.app_env == "test":
        return
    async with factory() as s:
        config = await policy(s, True)
        if not config.flow or not config.notifications:
            return
        events = (
            await s.execute(
                select(db.audit)
                .where(
                    db.audit.c.created > now() - timedelta(days=1),
                    db.audit.c.event.in_(
                        [
                            "Digest",
                            "Idea proposed",
                            "Revision ready",
                            "Revision blocked",
                            "Published",
                            "Final approval",
                            "Evidence needs review",
                            "Generation blocked",
                            "Budget warning",
                            "Publication blocked",
                            "Performance",
                        ]
                    ),
                )
                .order_by(db.audit.c.created.desc())
                .limit(30)
            )
        ).mappings()
        for event in events:
            key = f"telegram:{event.id}"
            if await one(s, db.jobs, db.jobs.c.key == key):
                continue
            await s.execute(
                insert(db.jobs).values(
                    key=key,
                    state="sending",
                    article=event.article,
                    data={"event": event.event},
                    created=now(),
                )
            )
            await s.commit()
            break
        else:
            return
    link = app_link(settings, "/dashboard/system-brain/content-studio")
    if event.article:
        link += "?article=" + str(event.article)
    async with factory() as s:
        config = await policy(s, True)
        state = "paused"
        if config.flow and config.notifications:
            try:
                from ai_market_monitor.editorial.telegram import article_buttons

                article = (
                    await one(s, db.articles, db.articles.c.id == event.article)
                    if event.article
                    else None
                )
                message = f"Hilal Markets · {event.event}\n{link}"
                buttons = article_buttons(article, settings) if article else []
                if event.event == "Digest":
                    ideas = (
                        await s.execute(
                            select(db.articles, db.ideas.c.data)
                            .join(db.ideas, db.ideas.c.article == db.articles.c.id)
                            .where(
                                db.ideas.c.version == db.articles.c.idea,
                                db.articles.c.state == "proposed",
                            )
                            .order_by(db.articles.c.created.desc())
                            .limit(5)
                        )
                    ).mappings().all()
                    message = "Hilal Markets · Ideas awaiting review\n" + "\n".join(
                        f"{item.data['headline']} · {item.data['priority']} points"
                        for item in ideas
                    )
                    if not ideas:
                        message += "No proposed ideas today."
                    buttons = [
                        TelegramButton(
                            f"Review · {item.data['headline'][:28]}",
                            f"ed:o:{item.id}:{item.idea}",
                        )
                        for item in ideas
                    ]
                await TelegramHttpAdapter(settings).deliver(
                    TelegramOutboundMessage(
                        chat_id=chat,
                        text=message,
                        buttons=buttons,
                        keyboard=KEYBOARD_INLINE,
                    )
                )
                state = "sent"
            except Exception:
                state = "uncertain"
                await audit(s, "Notification failed", event.article)
        await s.execute(update(db.jobs).where(db.jobs.c.key == key).values(state=state))
        await s.commit()
