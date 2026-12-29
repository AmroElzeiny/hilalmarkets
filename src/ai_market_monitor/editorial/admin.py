import json
from datetime import datetime
from difflib import unified_diff
from uuid import UUID

from fastapi import Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select, update
from starlette.datastructures import FormData

from ai_market_monitor.api.routers.system_brain import (
    _base_context,
    _protect,
    _require_application_admin,
    _verify_csrf,
    get_db_session,
    get_settings,
    router,
    templates,
)
from ai_market_monitor.db.models.site_analytics import SiteVisit
from ai_market_monitor.editorial import schema as db
from ai_market_monitor.editorial.jobs import discover, enqueue
from ai_market_monitor.editorial.public import render
from ai_market_monitor.editorial.workflow import (
    Draft,
    Idea,
    Policy,
    Source,
    add,
    approve_idea,
    audit,
    authorize,
    change,
    now,
    one,
    policy,
    propose,
    require,
    research,
    save,
    version,
)

PATH = "/dashboard/system-brain/content-studio"


def field(form: FormData, name: str) -> str:
    value = form.get(name, "")
    if not isinstance(value, str):
        raise HTTPException(422, detail="Text field required.")
    return value


async def get_article(s, ident):
    article = await one(s, db.articles, db.articles.c.id == ident)
    if not article:
        raise HTTPException(404)
    return article


@router.get(PATH, include_in_schema=False)
async def studio(
    request: Request,
    article: UUID | None = None,
    q: str = "",
    state: str = "",
    s=Depends(get_db_session),
    settings=Depends(get_settings),
    principal=Depends(_require_application_admin),
):
    ctx = await _base_context(request, s, settings, principal, section="content-studio")
    rows = (
        (
            await s.execute(
                select(db.articles, db.ideas.c.data)
                .join(db.ideas)
                .where(db.ideas.c.version == db.articles.c.idea)
                .order_by(db.articles.c.created.desc())
            )
        )
        .mappings()
        .all()
    )
    rows = [
        r
        for r in rows
        if (not state or r.state == state) and q.casefold() in r.data["headline"].casefold()
    ]
    rows.sort(key=lambda r: r.data["priority"], reverse=True)
    config = await policy(s)
    sources = (
        (await s.execute(select(db.sources).order_by(db.sources.c.created.desc()).limit(100)))
        .mappings()
        .all()
    )
    usage = (
        (await s.execute(select(db.usage).order_by(db.usage.c.created.desc()).limit(100)))
        .mappings()
        .all()
    )
    events = (
        (await s.execute(select(db.audit).order_by(db.audit.c.created.desc()).limit(50)))
        .mappings()
        .all()
    )
    visits = dict(
        (
            await s.execute(
                select(SiteVisit.path, func.count())
                .where(SiteVisit.path.like("/blog/%"))
                .group_by(SiteVisit.path)
            )
        ).all()
    )
    from ai_market_monitor.editorial.provider import dashboard

    ctx.update(
        budget=await dashboard(s),
        rows=rows,
        config=config.model_dump(),
        sources=sources,
        usage=usage,
        events=events,
        visits=visits,
        q=q,
        state=state,
        path=PATH,
    )
    if article:
        row = await get_article(s, article)
        idea = await version(s, row, db.ideas)
        revisions = (
            (
                await s.execute(
                    select(db.revisions)
                    .where(db.revisions.c.article == article)
                    .order_by(db.revisions.c.version.desc())
                )
            )
            .mappings()
            .all()
        )
        current = revisions[0] if revisions else None
        diff = []
        if len(revisions) > 1:
            before = json.dumps(revisions[1].data["draft"], indent=2, ensure_ascii=False)
            after = json.dumps(revisions[0].data["draft"], indent=2, ensure_ascii=False)
            diff = list(unified_diff(before.splitlines(), after.splitlines(), lineterm=""))
        social = await one(s, db.jobs, db.jobs.c.key == f"social:{current.id}") if current else None
        from ai_market_monitor.editorial.evaluation import BRIEFS

        evaluation = (
            await one(s, db.jobs, db.jobs.c.key == f"evaluation:{current.id}") if current else None
        )
        ctx.update(
            evaluation=evaluation,
            briefs=BRIEFS,
            social=social,
            item=row,
            idea=idea.data,
            revisions=revisions,
            current=current,
            diff=diff,
        )
    return _protect(
        templates.TemplateResponse(request=request, name="system_brain.html", context=ctx)
    )


@router.get(PATH + "/preview/{ident}/{number}", include_in_schema=False)
async def preview(
    request: Request,
    ident: UUID,
    number: int,
    s=Depends(get_db_session),
    settings=Depends(get_settings),
):
    row = await get_article(s, ident)
    rev = await version(s, row, number=number)
    if not rev:
        raise HTTPException(404)
    item = dict(row, **rev.data, first_live=row.first_live or now(), modified=row.modified or now())
    return _protect(
        await render(
            request,
            settings,
            item["draft"]["title"],
            item["draft"]["summary"],
            "/blog",
            article=item,
            preview=True,
            available_links=set(),
        )
    )


@router.post(PATH, include_in_schema=False)
async def action(
    request: Request,
    s=Depends(get_db_session),
    settings=Depends(get_settings),
    principal=Depends(_require_application_admin),
):
    form = await request.form(max_fields=45, max_files=0)
    actor = principal.user_id
    _verify_csrf(settings, actor, field(form, "csrf_token"))
    op = field(form, "op")
    raw = field(form, "payload")
    ident = field(form, "article")
    try:
        require(len(raw) <= 100000, "Input too long.")
        config = await policy(s, True)
        article = await get_article(s, UUID(ident)) if ident else None
        if article:
            require(
                int(field(form, "idea")) == article.idea
                and int(field(form, "draft")) == (article.draft or 0),
                "Refresh to see the latest version.",
            )
        if op == "settings":
            updated = Policy.model_validate_json(raw)
            await s.execute(
                update(db.settings).where(db.settings.c.id == 1).values(data=updated.model_dump())
            )
            await audit(
                s,
                "Settings changed",
                actor=actor,
                previous=config.model_dump(),
                current=updated.model_dump(),
            )
        elif op == "toggle_flow":
            require(raw in ("on", "off"), "Choose a flow state.")
            updated = Policy.model_validate({**config.model_dump(), "flow": raw == "on"})
            await s.execute(
                update(db.settings).where(db.settings.c.id == 1).values(data=updated.model_dump())
            )
            await audit(s, "Flow changed", actor=actor, enabled=updated.flow)
        elif op == "discovery_interval":
            hours = int(raw)
            require(hours in (0, 4, 6, 8, 12, 24), "Choose an offered interval.")
            updated = Policy.model_validate(
                {**config.model_dump(), "discovery_interval_hours": hours or None}
            )
            await s.execute(
                update(db.settings).where(db.settings.c.id == 1).values(data=updated.model_dump())
            )
            await audit(
                s, "Discovery interval changed", actor=actor, hours=updated.discovery_interval_hours
            )
        elif op == "go_usage":
            from ai_market_monitor.editorial.provider import go_readonly

            result = await go_readonly(settings)
            await audit(
                s,
                "Go usage",
                actor=actor,
                meters=result["usage"]["usage"],
                models=[m["id"] for m in result["models"]["data"]],
            )
        elif op == "discover":
            require(config.flow, "Editorial flow is paused.")
            await discover(s, settings)
        elif op == "source":
            data = Source.model_validate_json(raw).model_dump(mode="json")
            url = data.pop("url")
            from ai_market_monitor.editorial.research import allowed

            require(allowed(url), "Publisher host needs operator approval.")
            existing = await one(s, db.sources, db.sources.c.url == url)
            if existing:
                require("passport" not in existing.data, "Use the Passport refresh.")
                await s.execute(
                    update(db.sources)
                    .where(db.sources.c.id == existing.id)
                    .values(data=data, created=now())
                )
                await audit(
                    s,
                    "Source updated",
                    actor=actor,
                    source=str(existing.id),
                    previous=existing.data,
                )
            else:
                await add(s, db.sources, url=url, data=data)
        elif op == "idea":
            payload = json.loads(raw)
            for key in ("score", "evidence", "priority"):
                payload.pop(key, None)
            ident = await propose(s, Idea.model_validate(payload), actor, article)
        elif op == "bulk":
            selected = form.getlist("selection")
            require(0 < len(selected) <= 20, "Select up to twenty ideas.")
            for entry in selected:
                if not isinstance(entry, str):
                    raise ValueError("Select an idea.")
                key, n = entry.split(":")
                await approve_idea(s, await get_article(s, UUID(key)), actor, int(n))
        elif article:
            if op == "approve":
                await approve_idea(s, article, actor, article.idea)
            elif op in ("compare", "rate"):
                from ai_market_monitor.editorial.evaluation import compare, rate

                if op == "compare":
                    await compare(s, settings, article, actor, json.loads(raw))
                else:
                    await rate(s, article, actor, json.loads(raw))
            elif op == "social":
                from ai_market_monitor.editorial.distribution import derivatives

                await derivatives(s, settings, article, actor)
            elif op == "research":
                await research(s, settings, article, actor)
            elif op == "save":
                await save(s, article, Draft.model_validate_json(raw), actor)
            elif op == "restore":
                old = await version(s, article, number=int(field(form, "restore")))
                require(old and old.idea == article.idea, "Choose a version for the current idea.")
                await save(s, article, Draft.model_validate(old.data["draft"]), actor)
            elif op == "idea_revision":
                require(config.flow and config.ai, "Enable editorial AI first.")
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
                    "Reopen the idea before revising it.",
                )
                require(len(raw) <= 2000, "Instruction too long.")
                await enqueue(s, article, op, instruction=raw)
            elif op in ("writer", "critic", "revision"):
                require(config.flow and config.ai, "Enable editorial AI first.")
                require(
                    article.state
                    in (
                        "writing",
                        "review",
                        "ready",
                        "blocked",
                        "published",
                        "update",
                        "scheduled",
                    ),
                    "Complete research first.",
                )
                require(op == "writer" or article.draft, "Choose a draft.")
                if op == "revision":
                    require(0 < len(raw.strip()) <= 2000, "Provide revision instructions.")
                    index = int(field(form, "index")) - 1 if field(form, "index") else None
                    rev = await version(s, article)
                    require(
                        index is None or 0 <= index < len(rev.data["draft"]["paragraphs"]),
                        "Choose a paragraph.",
                    )
                    await enqueue(s, article, op, index=index, instruction=raw)
                else:
                    await enqueue(s, article, op)
            elif op in ("publish", "schedule"):
                due = datetime.fromisoformat(field(form, "due")) if op == "schedule" else None
                await authorize(
                    s, settings, article, actor, article.draft, due, field(form, "slug")
                )
            elif op in ("rejected", "deferred", "archived", "update"):
                require(
                    op != "deferred" or article.state == "proposed",
                    "Only new ideas can be deferred.",
                )
                await change(
                    s,
                    article,
                    state=op,
                    authorization=None,
                    due=None,
                    published=None if op == "archived" else article.published,
                )
            else:
                raise ValueError("Invalid action.")
        else:
            raise ValueError("Select an article.")
        await audit(s, op, UUID(str(ident)) if ident else None, actor)
        await s.commit()
    except (ValueError, KeyError, TypeError) as exc:
        await s.rollback()
        message = str(exc) if type(exc) is ValueError else "Check the form fields."
        return _protect(
            templates.TemplateResponse(
                request=request,
                name="editorial_error.html",
                context={"message": message},
                status_code=422,
            )
        )
    return _protect(RedirectResponse(PATH + ("?article=" + str(ident) if ident else ""), 303))
