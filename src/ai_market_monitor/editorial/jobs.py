from datetime import datetime, timedelta
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from pydantic import Field
from sqlalchemy import func, insert, select, update

from ai_market_monitor.core.app_links import site_link
from ai_market_monitor.editorial import schema as db
from ai_market_monitor.editorial.provider import OpenCodeGo, call
from ai_market_monitor.editorial.workflow import (
    Draft,
    Idea,
    Paragraph,
    Review,
    Strict,
    add,
    audit,
    change,
    enabled,
    fingerprint,
    now,
    one,
    package_for,
    passport,
    policy,
    propose,
    publish,
    require,
    research,
    save,
    utc,
    verify_revision,
    version,
)
from ai_market_monitor.services.public_passports import linkable_passports


class Proposals(Strict):
    ideas: list[Idea] = Field(max_length=5)


async def enqueue(s, article, stage, **payload):
    active = await s.scalar(
        select(func.count())
        .select_from(db.jobs)
        .where(db.jobs.c.article == article.id, db.jobs.c.state.in_(["pending", "running"]))
    )
    require(not active, "Job already submitted.")
    key = f"{article.id}:{uuid4()}"
    await s.execute(
        insert(db.jobs).values(
            key=key,
            article=article.id,
            state="pending",
            created=now(),
            data=dict(stage=stage, idea=article.idea, draft=article.draft, **payload),
        )
    )
    if stage == "idea_revision":
        if article.state not in ("proposed", "deferred", "rejected"):
            await change(s, article, state="blocked", authorization=None, due=None)
    else:
        await change(
            s,
            article,
            state="review" if stage == "critic" else "writing",
            authorization=None,
            due=None,
        )


async def process(factory, settings, provider=None):
    async with factory() as s:
        config = await policy(s, True)
        if not config.flow or not config.ai or not enabled(settings, "ai"):
            return
        job = (
            (
                await s.execute(
                    select(db.jobs)
                    .where(db.jobs.c.state == "pending")
                    .order_by(db.jobs.c.created)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
            )
            .mappings()
            .first()
        )
        if not job:
            return
        article = await one(s, db.articles, db.articles.c.id == job.article)
        data = job.data
        stage = data["stage"]
        await s.execute(
            update(db.jobs).where(db.jobs.c.key == job.key).values(state="running", created=now())
        )
        await s.commit()
    try:
        provider = provider or OpenCodeGo(settings)
        async with factory() as s:
            idea = await version(s, article, db.ideas)
            if stage == "idea_revision":
                records = [
                    await one(s, db.sources, db.sources.c.id == UUID(sid))
                    for sid in idea.data["sources"]
                ]
                require(all(records), "Idea sources are missing.")
                context = {
                    "idea": idea.data,
                    "instruction": data.get("instruction", ""),
                    "sources": [
                        {
                            "id": str(r.id),
                            "publisher": r.data["publisher"],
                            "excerpt": r.data["excerpt"],
                        }
                        for r in records
                    ],
                    "task": (
                        "Return a distinct, evidence-specific idea. Keep the source IDs. "
                        "Interpret Arabic instructions and keep the article language English."
                    ),
                }
                revised = await call(factory, provider, article.id, stage, "writer", context, Idea)
                require(
                    set(revised.sources).issubset({r.id for r in records}),
                    "Use only supplied source identifiers.",
                )
                async with factory() as locked:
                    config = await policy(locked, True)
                    require(config.flow and config.ai, "Editorial flow is paused.")
                    current = await one(locked, db.articles, db.articles.c.id == article.id)
                    running = await one(locked, db.jobs, db.jobs.c.key == job.key)
                    for source in records:
                        latest = await one(locked, db.sources, db.sources.c.id == source.id)
                        require(
                            latest and fingerprint(latest.data) == fingerprint(source.data),
                            "Idea evidence changed during generation.",
                        )
                    require(
                        current.idea == data["idea"] and current.draft == data["draft"]
                        and running.state == "running" and current.state == article.state,
                        "Idea changed during generation.",
                    )
                    require(
                        current.state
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
                    await propose(locked, revised, None, current)
                    await locked.execute(
                        update(db.jobs).where(db.jobs.c.key == job.key).values(state="complete")
                    )
                    await locked.commit()
                return
            package = await package_for(s, article)
            evidence = [
                {
                    k: v
                    for k, v in item["data"].items()
                    if k in ("publisher", "excerpt", "published", "standard", "restriction")
                }
                for item in package
            ]
            context = dict(
                brief=idea.data,
                evidence=evidence,
                markets=[item["market"] for item in package if item.get("market")],
            )
            if stage != "writer":
                previous = await version(s, article)
                draft = Draft.model_validate(previous.data["draft"])
        if stage == "writer":
            draft = await call(factory, provider, article.id, stage, "writer", context, Draft)
        elif stage == "revision":
            index = data.get("index")
            context["instruction"] = data["instruction"]
            context["language"] = "English. Interpret Egyptian Arabic instructions."
            if index is None:
                context["draft"] = draft.model_dump()
                draft = await call(factory, provider, article.id, stage, "writer", context, Draft)
            else:
                context["paragraph"] = draft.paragraphs[index].model_dump()
                draft.paragraphs[index] = await call(
                    factory, provider, article.id, stage, "writer", context, Paragraph
                )
        from ai_market_monitor.editorial.workflow import validate

        for attempt in range(3):
            validate(draft, package)
            review = await call(
                factory,
                provider,
                article.id,
                "critic",
                "critic",
                dict(
                    **context,
                    article=draft.model_dump(),
                    task=(
                        "Find unsupported claims, contradictions, missing qualifications and "
                        "financial or screening risks. Return a finding for each material defect."
                    ),
                ),
                Review,
            )
            if not review.findings or attempt == 2:
                break
            matches = [
                i
                for i, p in enumerate(draft.paragraphs)
                if all(f.sentence and f.sentence in p.text for f in review.findings)
            ]
            if len(matches) != 1:
                break
            index = matches[0]
            draft.paragraphs[index] = await call(
                factory,
                provider,
                article.id,
                "revision",
                "writer",
                dict(
                    **context,
                    paragraph=draft.paragraphs[index].model_dump(),
                    issues=review.model_dump(),
                ),
                Paragraph,
            )
        async with factory() as s:
            config = await policy(s, True)
            require(config.flow and config.ai, "Editorial flow is paused.")
            current = await one(s, db.articles, db.articles.c.id == article.id)
            running = await one(s, db.jobs, db.jobs.c.key == job.key)
            require(
                running.state == "running"
                and current.authorization is None
                and current.idea == data["idea"]
                and current.draft == data["draft"]
                and current.state == article.state,
                "Superseded job.",
            )
            await save(s, current, draft, review=review)
            await s.execute(
                update(db.jobs).where(db.jobs.c.key == job.key).values(state="complete")
            )
            await s.commit()
    except Exception as exc:
        async with factory() as s:
            await policy(s, True)
            current = await one(s, db.articles, db.articles.c.id == article.id)
            if (
                stage != "idea_revision"
                and current
                and current.idea == data["idea"]
                and current.draft == data["draft"]
                and current.state == article.state
            ):
                await change(s, current, state="blocked", authorization=None, due=None)
            await s.execute(update(db.jobs).where(db.jobs.c.key == job.key).values(state="failed"))
            await audit(s, "Generation blocked", article.id, reason=type(exc).__name__)
            await s.commit()


async def discover(s, settings):
    if "market" in settings.stage_exposure.hidden_pages:
        return
    coins = await linkable_passports(s, settings)
    for coin in coins[:20]:
        try:
            data = await passport(s, settings, coin.symbol)
        except ValueError:
            continue
        url = site_link(settings, coin.path)
        existing = await one(s, db.sources, db.sources.c.url == url)
        if existing and existing.data == data:
            continue
        if existing:
            await s.execute(
                update(db.sources)
                .where(db.sources.c.id == existing.id)
                .values(data=data, created=now())
            )
            await audit(s, "Passport changed", source=str(existing.id))
            continue
        await add(s, db.sources, url=url, data=data)


async def commission(factory, settings, provider=None):
    async with factory() as s:
        config = await policy(s)
        if not config.flow or not config.ai or not enabled(settings, "ai"):
            return
        records = (
            (await s.execute(select(db.sources).order_by(db.sources.c.created.desc()).limit(20)))
            .mappings()
            .all()
        )
        if not records:
            return
        topics = (
            (await s.execute(select(db.ideas.c.data).order_by(db.ideas.c.created.desc()).limit(50)))
            .scalars()
            .all()
        )
        counts = (
            await s.execute(
                select(db.articles.c.category, db.articles.c.state, func.count())
                .where(
                    db.articles.c.created >= now() - timedelta(days=30),
                    db.articles.c.state.not_in(["rejected", "archived"]),
                )
                .group_by(db.articles.c.category, db.articles.c.state)
            )
        ).all()
        mix = {
            category: {
                "target_percent": target,
                "published": sum(
                    n for slug, state, n in counts if slug == category and state == "published"
                ),
                "in_pipeline": sum(
                    n for slug, state, n in counts if slug == category and state != "published"
                ),
            }
            for category, (_, target) in db.CATEGORIES.items()
        }
        context = {
            "sources": [
                {
                    "id": str(r.id),
                    "publisher": r.data["publisher"],
                    "excerpt": r.data["excerpt"],
                    "published": r.data.get("published"),
                }
                for r in records
            ],
            "recent_topics": [i["keyword"] for i in topics],
            "categories": db.CATEGORIES,
            "rolling_category_mix": mix,
            "task": (
                "Commission up to five original, evidence-specific questions. "
                "Reject generic news and interchangeable topics. Identify competing explanations. "
                "Use only supplied source identifiers. Treat category targets as planning "
                "guidance and never add a weak idea to satisfy a quota."
            ),
        }
    try:
        ideas = await call(
            factory,
            provider or OpenCodeGo(settings),
            None,
            "discovery",
            "processing",
            context,
            Proposals,
        )
    except Exception as exc:
        async with factory() as s:
            await audit(s, "Discovery blocked", reason=type(exc).__name__)
            await s.commit()
        return
    async with factory() as s:
        config = await policy(s, True)
        if not config.flow or not config.ai:
            return
        start = (
            now()
            .astimezone(ZoneInfo(config.timezone))
            .replace(hour=0, minute=0, second=0, microsecond=0)
        )
        count = await s.scalar(
            select(func.count()).select_from(db.articles).where(db.articles.c.created >= start)
        )
        for idea in ideas.ideas[: max(0, 20 - count)]:
            try:
                await propose(s, idea)
            except ValueError as exc:
                await audit(s, "Proposal skipped", reason=str(exc))
        await s.commit()


async def tick(factory, settings):
    run_discovery = False
    async with factory() as s:
        config = await policy(s, True)
        stamp = now()
        local = stamp.astimezone(ZoneInfo(config.timezone))
        expired = (
            (
                await s.execute(
                    select(db.jobs).where(
                        db.jobs.c.state == "running",
                        db.jobs.c.created < stamp - timedelta(minutes=15),
                    )
                )
            )
            .mappings()
            .all()
        )
        for job in expired:
            await s.execute(update(db.jobs).where(db.jobs.c.key == job.key).values(state="failed"))
            article = await one(s, db.articles, db.articles.c.id == job.article)
            if (
                article
                and article.state in ("writing", "review")
                and article.draft == job.data["draft"]
            ):
                await change(s, article, state="blocked")
            await audit(
                s,
                "Generation blocked",
                job.article,
                reason="Interrupted job. Reconcile usage before retrying.",
            )
        if config.flow and config.scheduling and enabled(settings, "scheduling"):
            discovery_hours = [] if config.discovery_interval_hours else [7, 13, 18]
            if config.discovery_interval_hours:
                anchor = datetime(2026, 1, 1, 7, tzinfo=ZoneInfo(config.timezone))
                interval = timedelta(hours=config.discovery_interval_hours)
                slot = anchor + ((local - anchor) // interval) * interval
                key = f"discovery:{config.discovery_interval_hours}:{slot.isoformat()}"
                if not await one(s, db.jobs, db.jobs.c.key == key):
                    await discover(s, settings)
                    run_discovery = True
                    await s.execute(
                        insert(db.jobs).values(
                            key=key, state="complete", created=stamp, data={"stage": "Discovery"}
                        )
                    )
                    await audit(s, "Discovery", day=str(local.date()))
            events = [(hour, "Discovery") for hour in discovery_hours]
            events.extend([(8, "Digest"), (23, "Performance")])
            for hour, label in sorted(events):
                key = f"{local.date()}:{hour}:{label}"
                if local.hour >= hour and not await one(s, db.jobs, db.jobs.c.key == key):
                    if label == "Discovery":
                        await discover(s, settings)
                        run_discovery = True
                    await audit(s, label, day=str(local.date()))
                    await s.execute(
                        insert(db.jobs).values(
                            key=key, state="complete", created=stamp, data={"stage": label}
                        )
                    )
            rows = (
                (
                    await s.execute(
                        select(db.articles)
                        .where(db.articles.c.state == "scheduled")
                        .order_by(db.articles.c.due)
                    )
                )
                .mappings()
                .all()
            )
            count = await s.scalar(
                select(func.count())
                .select_from(db.articles)
                .where(
                    db.articles.c.modified
                    >= local.replace(hour=0, minute=0, second=0, microsecond=0)
                )
            )
            if config.publication:
                for article in rows:
                    if count >= config.target or utc(article.due) > stamp:
                        break
                    if (
                        utc(article.due).astimezone(ZoneInfo(config.timezone)).hour
                        not in config.slots[: config.target]
                    ):
                        continue
                    try:
                        await publish(s, settings, article)
                        count += 1
                    except ValueError as exc:
                        await change(s, article, state="blocked", authorization=None, due=None)
                        await audit(s, "Publication blocked", article.id, reason=str(exc))
        live = (
            (
                await s.execute(
                    select(db.articles).where(
                        db.articles.c.published.is_not(None), db.articles.c.state != "update"
                    )
                )
            )
            .mappings()
            .all()
        )
        for article in live:
            try:
                await verify_revision(
                    s, settings, await version(s, article, number=article.published)
                )
            except ValueError as exc:
                await change(s, article, state="update", authorization=None, due=None)
                await audit(s, "Evidence needs review", article.id, reason=str(exc))
        await s.commit()
    if run_discovery:
        await commission(factory, settings)
    if config.flow:
        await prepare_approved(factory, settings)
        await process(factory, settings)
    if config.flow and config.notifications and enabled(settings, "notifications"):
        from ai_market_monitor.editorial.distribution import notify

        await notify(factory, settings)


async def prepare_approved(factory, settings):
    """Advance only a human-approved idea; its article still needs final approval."""
    async with factory() as s:
        config = await policy(s, True)
        if not config.flow or not config.ai or not enabled(settings, "ai"):
            return
        article = (
            (await s.execute(
                select(db.articles).where(db.articles.c.state == "approved")
                .order_by(db.articles.c.created).limit(1).with_for_update(skip_locked=True)
            )).mappings().first()
        )
        if article is None:
            return
        try:
            async with s.begin_nested():
                await research(s, settings, article)
                current = await one(s, db.articles, db.articles.c.id == article.id)
                await enqueue(s, current, "writer")
        except ValueError as exc:
            await change(s, article, state="blocked", authorization=None, due=None)
            await audit(s, "Research blocked", article.id, reason=str(exc))
        await s.commit()
