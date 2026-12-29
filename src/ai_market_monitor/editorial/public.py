from datetime import timedelta
from urllib.parse import urlencode

from fastapi import Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select

from ai_market_monitor.api.routers.public import (
    _absolute_url,
    _public_context,
    _with_page_snapshot,
    get_db_session,
    get_settings,
    is_app_host,
    router,
    templates,
)
from ai_market_monitor.db.models.site_analytics import SiteVisit
from ai_market_monitor.editorial import schema as db
from ai_market_monitor.editorial.workflow import now, utc, verify_revision, version


async def visible(s, settings):
    rows = (
        await s.execute(
            select(db.articles)
            .where(db.articles.c.published.is_not(None))
            .order_by(db.articles.c.modified.desc())
        )
    ).mappings()
    items = []
    for article in rows:
        rev = await version(s, article, number=article.published)
        try:
            await verify_revision(s, settings, rev)
        except ValueError:
            continue
        items.append(dict(article, **rev.data, path="/blog/" + article.slug))
    return items


async def blog_paths(s, settings):
    items = await visible(s, settings)
    return [
        "/blog",
        *sorted({"/blog/category/" + x["idea"]["category"] for x in items}),
        *(x["path"] for x in items),
    ]


async def render(request, settings, title, description, path, article=None, preview=False, **data):
    if is_app_host(request, settings) and not preview:
        return RedirectResponse(
            _absolute_url(settings, path) + ("?" + request.url.query if request.url.query else ""),
            308,
        )
    trail = [("Blog", "/blog")]
    if article or path != "/blog":
        trail.append((title, path))
    ctx = _public_context(
        request,
        settings,
        page="blog",
        title=title,
        description=description,
        path=path,
        breadcrumbs=trail,
        social_title=title,
        social_description=description,
        blog_article=article,
        preview=preview,
        categories=db.CATEGORIES,
        **data,
    )
    if article:
        ctx["public_market_href"] = ctx["site_chrome_runtime_config"]["marketHref"]
        ctx["json_ld"].append(
            {
                "@context": "https://schema.org",
                "@type": "BlogPosting",
                "headline": title,
                "description": description,
                "url": ctx["canonical_url"],
                "mainEntityOfPage": ctx["canonical_url"],
                "author": {"@type": "Organization", "name": "Hilal Markets"},
                "publisher": {"@type": "Organization", "name": "Hilal Markets"},
                "image": ctx["og_image_url"],
                "datePublished": utc(article["first_live"]).isoformat(),
                "dateModified": utc(article["modified"]).isoformat(),
            }
        )
    if preview:
        ctx["site_visit_measurement_enabled"] = False
        ctx["public_chat_enabled"] = False
        ctx["public_analytics_enabled"] = False
    if preview or data.get("q") or data.get("page_number", 1) > 1:
        ctx["robots_content"] = "noindex, nofollow"
    if not preview:
        await _with_page_snapshot(ctx, settings, "/markets")
    result = templates.TemplateResponse(request=request, name="hilal/public/blog.html", context=ctx)
    result.headers["Cache-Control"] = "private, no-store"
    return result


@router.get("/blog", name="public_blog", include_in_schema=False)
@router.get("/blog/category/{category}", include_in_schema=False)
async def blog(
    request: Request,
    category: str = "",
    q: str = Query("", max_length=100),
    page: int = Query(1, ge=1),
    s=Depends(get_db_session),
    settings=Depends(get_settings),
):
    if category and category not in db.CATEGORIES:
        raise HTTPException(404)
    items = await visible(s, settings)
    if category:
        items = [x for x in items if x["idea"]["category"] == category]
    if q:
        terms = q.casefold().split()
        items = [
            x
            for x in items
            if all(
                term
                in str(
                    [
                        x["draft"],
                        x["idea"]["keyword"],
                        db.CATEGORIES[x["idea"]["category"]][0],
                        [e["data"].get("identity") for e in x["package"]],
                    ]
                ).casefold()
                for term in terms
            )
        ]
    if page > 1 and len(items) <= (page - 1) * 12:
        raise HTTPException(404)
    path = "/blog/category/" + category if category else "/blog"
    title = db.CATEGORIES[category][0] if category else "Blog"
    results = items[(page - 1) * 12 : page * 12]
    groups = []
    if not q and not category and page == 1 and results:
        featured = next((x for x in results if x["idea"]["featured"]), results[0])
        groups.append(("Featured article", [featured]))
        results.remove(featured)
        if settings.site_visit_measurement_enabled:
            visits = dict(
                (
                    await s.execute(
                        select(SiteVisit.path, func.count())
                        .where(
                            SiteVisit.path.in_([r["path"] for r in results]),
                            SiteVisit.started_at >= now() - timedelta(days=30),
                        )
                        .group_by(SiteVisit.path)
                    )
                ).all()
            )
            popular = sorted(
                [r for r in results if visits.get(r["path"], 0) >= 5],
                key=lambda r: -visits[r["path"]],
            )[:3]
            if popular:
                groups.append(("Most read", popular))
                results = [r for r in results if r not in popular]
        research = [r for r in results if r["idea"]["category"] == "research"][:3]
        if research:
            groups.append((db.CATEGORIES["research"][0], research))
            results = [r for r in results if r not in research]
    if results:
        groups.append(("Search results" if q else "Latest articles", results))

    def page_url(n):
        return path + "?" + urlencode({"page": n, "q": q})

    return await render(
        request,
        settings,
        title,
        "Research on crypto markets, Shariah screening and the evidence behind each review.",
        path,
        groups=groups,
        q=q,
        category=category,
        page_number=page,
        prev_page=page_url(page - 1) if page > 1 else None,
        next_page=page_url(page + 1) if len(items) > page * 12 else None,
    )


@router.get("/blog/{slug}", include_in_schema=False)
async def article_page(
    request: Request, slug: str, s=Depends(get_db_session), settings=Depends(get_settings)
):
    from ai_market_monitor.editorial.workflow import one

    alias = await one(s, db.slugs, db.slugs.c.slug == slug)
    if not alias:
        raise HTTPException(404)
    items = await visible(s, settings)
    item = next((x for x in items if x["id"] == alias.article), None)
    if not item:
        raise HTTPException(404)
    if item["slug"] != slug:
        return RedirectResponse(_absolute_url(settings, item["path"]), 301)
    related = [x for x in items if x != item and x["idea"]["category"] == item["idea"]["category"]][
        :3
    ]
    return await render(
        request,
        settings,
        item["draft"]["title"],
        item["draft"]["summary"],
        item["path"],
        article=item,
        related=related,
        available_links={x["path"] for x in items},
    )
