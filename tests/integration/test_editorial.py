import json
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import insert, select, update

from ai_market_monitor.editorial import schema as db
from ai_market_monitor.editorial import workflow as w
from ai_market_monitor.editorial.admin import PATH
from ai_market_monitor.editorial.jobs import enqueue, process, tick
from ai_market_monitor.editorial.provider import reserve, settle
from ai_market_monitor.editorial.research import EvidenceFetcher
from tests.integration.test_system_brain_stats_and_bulk import _admin, _csrf

pytestmark = pytest.mark.asyncio


async def seed(ctx, monkeypatch):
    monkeypatch.setenv("EDITORIAL_SOURCE_HOSTS", "example.org")

    async def fetch(self, target):
        return "The official report describes the test period.", {}, 200

    monkeypatch.setattr(EvidenceFetcher, "fetch", fetch)
    async with ctx["session_factory"]() as s:
        await s.execute(
            insert(db.settings).values(
                id=1, data={"ai": True, "publication": True, "scheduling": True}
            )
        )
        await s.execute(
            insert(db.categories).values(slug="education", label="Educational content", target=15)
        )
        source = await w.add(
            s,
            db.sources,
            url="https://example.org/report",
            data={
                "publisher": "Example",
                "published": "2020-01-01",
                "expires": "2099-01-01T00:00:00Z",
                "excerpt": "The official report describes the test period.",
            },
        )
        idea = w.Idea(
            headline="Reading a market report",
            question="How long is the test period?",
            category="education",
            keyword="test period",
            angles=["Understanding the period", "Reading the report"],
            angle="Understanding the period",
            contribution="Explain the time covered",
            reason="Readers need the dates",
            overlooked="Period",
            comparison="Time periods",
            counterargument="Length",
            invalidation="New report",
            sources=[source],
        )
        article = await w.propose(s, idea)
        await s.commit()
    return article


class Offline:
    async def quote(self, model, prompt, limit):
        return meters(), 100

    async def generate(self, model, prompt, limit):
        stage = json.loads(prompt)["stage"]
        if stage == "critic":
            answer = {"findings": []}
        elif stage == "revision":
            assert "اختصر" in prompt
            answer = {"text": "Check the period first.", "citations": [0]}
        else:
            answer = {
                "title": "Reading a market report",
                "summary": "A guide to checking the period in a report.",
                "paragraphs": [{"text": "The report describes a test period.", "citations": [0]}],
            }
        return json.dumps(answer), 50, {"completion_tokens": 12, "reasoning_tokens": 2}


RESET = (w.now() + timedelta(days=10)).isoformat()


def meters():
    return {
        k: dict(status="ok", percent=10, resetsAt=RESET) for k in ("monthly", "weekly", "rolling")
    }


async def row(s, key):
    return await w.one(s, db.articles, db.articles.c.id == key)


async def ready(ctx, monkeypatch):
    key = await seed(ctx, monkeypatch)
    factory = ctx["session_factory"]
    async with factory() as s:
        a = await row(s, key)
        with pytest.raises(ValueError):
            await w.research(s, ctx["settings"], a)
        await w.approve_idea(s, a, uuid4(), 1)
        await w.research(s, ctx["settings"], await row(s, key))
        await enqueue(s, await row(s, key), "writer")
        await s.commit()
    await process(factory, ctx["settings"], Offline())
    async with factory() as s:
        assert (await row(s, key)).state == "ready"
    return key


async def test_publication(test_context, monkeypatch):
    ctx = test_context
    key = await ready(ctx, monkeypatch)
    client = ctx["client"]
    assert "Reading a market report" not in (await client.get("/blog")).text
    async with ctx["session_factory"]() as s:
        a = await row(s, key)
        with pytest.raises(ValueError):
            await w.publish(s, ctx["settings"], a)
        await w.authorize(s, ctx["settings"], a, uuid4(), 1)
        await s.commit()
    for path in [
        "/blog",
        "/blog/reading-a-market-report",
        "/blog/category/education",
        "/blog?q=period",
        "/sitemap.xml",
    ]:
        result = await client.get(path)
        assert result.status_code == 200
        assert "reading-a-market-report" in result.text
    assert "BlogPosting" in (await client.get("/blog/reading-a-market-report")).text
    async with ctx["session_factory"]() as s:
        await s.execute(update(db.sources).values(data={"expires": "2020-01-01T00:00:00Z"}))
        await s.commit()
    assert (await client.get("/blog/reading-a-market-report")).status_code == 404


async def test_revision_invalidates_approval(test_context, monkeypatch):
    ctx = test_context
    key = await ready(ctx, monkeypatch)
    factory = ctx["session_factory"]
    async with factory() as s:
        await w.authorize(
            s,
            ctx["settings"],
            await row(s, key),
            uuid4(),
            1,
            (w.now() + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0),
        )
        await enqueue(s, await row(s, key), "revision", index=0, instruction="اختصر المقدمة")
        await s.commit()
    await process(factory, ctx["settings"], Offline())
    async with factory() as s:
        a = await row(s, key)
        assert a.draft == 2 and a.authorization is None
        with pytest.raises(ValueError):
            await w.authorize(s, ctx["settings"], a, uuid4(), 1)
        assert (await w.version(s, a)).data["draft"]["paragraphs"][0][
            "text"
        ] == "Check the period first."


async def test_budget(test_context, monkeypatch):
    key = await seed(test_context, monkeypatch)
    async with test_context["session_factory"]() as s:
        with pytest.raises(ValueError):
            await reserve(s, key, "writer", "glm", meters(), 100001)
        ident = await reserve(s, key, "writer", "glm", meters(), 1)
        await settle(s, ident, None, {})
        with pytest.raises(ValueError):
            await reserve(s, key, "writer", "glm", meters(), 1)


async def test_admin(test_context, monkeypatch):
    ctx = test_context
    key = await ready(ctx, monkeypatch)
    client = ctx["client"]
    preview = f"{PATH}/preview/{key}/1"
    assert (await client.get(preview)).status_code in (401, 403, 303, 307)
    admin = await _admin(ctx)
    headers = {"X-User-ID": str(admin.id)}
    page = await client.get(PATH + "?article=" + str(key), headers=headers)
    assert page.status_code == 200 and "Approve and publish now" in page.text
    assert (
        (await client.get(preview, headers=headers)).headers["cache-control"].startswith("no-store")
    )
    data = dict(op="archived", article=str(key), idea=1, draft=1)
    assert (await client.post(PATH, headers=headers, data=data)).status_code == 403
    data["csrf_token"] = _csrf(page.text)
    assert (await client.post(PATH, headers=headers, data=data)).status_code == 303


async def test_scheduled_once(test_context, monkeypatch):
    ctx = test_context
    key = await ready(ctx, monkeypatch)
    factory = ctx["session_factory"]
    slot = (w.now() + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
    async with factory() as s:
        await w.authorize(s, ctx["settings"], await row(s, key), uuid4(), 1, slot)
        await s.commit()
    assert "reading-a-market-report" not in (await ctx["client"].get("/sitemap.xml")).text
    monkeypatch.setattr(w, "now", lambda: slot)
    from ai_market_monitor.editorial import jobs

    monkeypatch.setattr(jobs, "now", lambda: slot)
    await tick(factory, ctx["settings"])
    await tick(factory, ctx["settings"])
    async with factory() as s:
        assert (await row(s, key)).published == 1
        assert (
            len((await s.execute(select(db.audit).where(db.audit.c.event == "Published"))).all())
            == 1
        )


async def test_source_change_after_approval(test_context, monkeypatch):
    ctx = test_context
    key = await ready(ctx, monkeypatch)
    factory = ctx["session_factory"]
    slot = (w.now() + timedelta(days=1)).replace(hour=9, minute=0, second=0, microsecond=0)
    async with factory() as s:
        await w.authorize(s, ctx["settings"], await row(s, key), uuid4(), 1, slot)
        await s.execute(update(db.sources).values(data={"expires": "2020-01-01T00:00:00Z"}))
        await s.commit()
    monkeypatch.setattr(w, "now", lambda: slot)
    async with factory() as s:
        with pytest.raises(ValueError, match="Evidence changed"):
            await w.publish(s, ctx["settings"], await row(s, key))


async def test_editorial_source_reader_uses_shared_pool_slot(test_context, monkeypatch):
    import asyncio

    import httpx

    from ai_market_monitor.editorial import research

    monkeypatch.setenv("EDITORIAL_SOURCE_HOSTS", "example.org")
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, text="Verified source document")
        )
    ) as client:
        class Pool:
            def slot(self):
                return asyncio.Semaphore(1)

            async def client(self, origin):
                assert origin == "https://example.org"
                return client

        async def fake_pool(settings):
            return Pool()

        monkeypatch.setattr(research, "provider_pool", fake_pool)
        fetcher = research.EvidenceFetcher(test_context["settings"])
        assert await fetcher.read("https://example.org/report") == "Verified source document"


async def test_provider_failure(test_context, monkeypatch):
    ctx = test_context
    key = await ready(ctx, monkeypatch)
    factory = ctx["session_factory"]

    class Failed(Offline):
        async def generate(self, *args):
            raise TimeoutError

    async with factory() as s:
        await enqueue(s, await row(s, key), "critic")
        await s.commit()
    await process(factory, ctx["settings"], Failed())
    async with factory() as s:
        assert (await row(s, key)).state == "blocked"
        assert (
            len((await s.execute(select(db.usage).where(db.usage.c.state == "uncertain"))).all())
            == 1
        )


async def test_duplicate_and_missing_source(test_context, monkeypatch):
    key = await seed(test_context, monkeypatch)
    async with test_context["session_factory"]() as s:
        article = await row(s, key)
        data = (await w.version(s, article, db.ideas)).data.copy()
        for field in ("evidence", "score", "priority"):
            data.pop(field)
        with pytest.raises(ValueError, match="Similar topic"):
            await w.propose(s, w.Idea.model_validate(data))
        await w.approve_idea(s, article, uuid4(), 1)

        async def missing(*args):
            return "", {}, 404

        monkeypatch.setattr(EvidenceFetcher, "fetch", missing)
        with pytest.raises(ValueError, match="missing or changed"):
            await w.research(s, test_context["settings"], await row(s, key))


async def test_market_calculation():
    from ai_market_monitor.editorial.research import calculate
    from ai_market_monitor.services.interfaces import Candle

    series = [
        Candle(
            w.now().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=4 - i),
            v,
            v,
            v,
            v,
            1,
        )
        for i, v in enumerate([10, 12, 15])
    ]
    result = calculate({"exchange": "Test", "market_symbol": "TEST/USDT"}, series)
    assert result["change"] == 50 and len(result["rows"]) == 3
    with pytest.raises(ValueError):
        calculate({"exchange": "Test", "market_symbol": "TEST/USDT"}, series + [series[-1]])


async def test_migration():
    import importlib.util

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    from sqlalchemy import create_engine, inspect

    spec = importlib.util.spec_from_file_location(
        "editorial_migration", "alembic/versions/ed2026122801_editorial.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    with create_engine("sqlite://").begin() as conn:
        mod.op = Operations(MigrationContext.configure(conn))
        mod.upgrade()
        assert conn.scalar(select(db.settings.c.id)) == 1
        assert len(conn.execute(select(db.categories)).all()) == 5
        mod.downgrade()
        assert not inspect(conn).get_table_names()


async def test_passport_dependency(test_context):
    from ai_market_monitor.db.models import AssetShariaAssessment
    from tests.integration.test_public_passports import _seed

    ctx = test_context
    await _seed(ctx, count=1)
    async with ctx["session_factory"]() as s:
        data = await w.passport(s, ctx["settings"], "BTC")
        assert data["identity"]["name"] == "Bitcoin"
        source = await w.add(s, db.sources, url="/passports/btc", data=data)
        record = await w.one(s, db.sources, db.sources.c.id == source)
        await w.verify(s, ctx["settings"], record)
        await s.execute(update(AssetShariaAssessment).values(summary="New evidence review."))
        with pytest.raises(ValueError, match="Passport changed"):
            await w.verify(s, ctx["settings"], record)


async def browser_fixture(ctx):
    """Populate only the isolated browser test database."""
    with pytest.MonkeyPatch.context() as monkey:
        key = await ready(ctx, monkey)
        factory = ctx["session_factory"]
        async with factory() as s:
            await enqueue(s, await row(s, key), "revision", index=0, instruction="اختصر")
            await s.commit()
        await process(factory, ctx["settings"], Offline())
        async with factory() as s:
            await w.authorize(s, ctx["settings"], await row(s, key), uuid4(), 2)
            await s.commit()
    user = await _admin(ctx)
    ctx["client"].headers["X-User-ID"] = str(user.id)
    return {
        "blog": "/blog",
        "article": "/blog/reading-a-market-report",
        "category": "/blog/category/education",
        "studio": PATH,
        "preview": f"{PATH}/preview/{key}/2",
        "comparison": f"{PATH}?article={key}",
        "subscription": PATH,
    }


async def test_studio_and_comparison(test_context):
    paths = await browser_fixture(test_context)
    for name, path in paths.items():
        page = await test_context["client"].get(path)
        assert page.status_code == 200, name
        if name == "comparison":
            assert "<ins>" in page.text and "<del>" in page.text
        if name == "studio":
            assert "Subscription usage" in page.text


async def test_blind_evaluation(test_context, monkeypatch):
    from ai_market_monitor.editorial.evaluation import MODELS, compare, rate

    ctx = test_context
    key = await ready(ctx, monkeypatch)
    actor = uuid4()
    async with ctx["session_factory"]() as s:
        article = await row(s, key)
        rev = await w.version(s, article)
        outputs = {model: rev.data["draft"] for model in MODELS}
        outputs[MODELS[0]] = {"title": "Unsupported"}
        await compare(s, ctx["settings"], article, actor, outputs)
        await s.commit()
    user = await _admin(ctx)
    headers = {"X-User-ID": str(user.id)}
    path = PATH + "?article=" + str(key)
    html = (await ctx["client"].get(path, headers=headers)).text
    assert "Candidate 1" in html and "Disqualified" in html
    assert all(model not in html for model in MODELS)
    async with ctx["session_factory"]() as s:
        await rate(
            s,
            article,
            actor,
            [
                dict(
                    factual=1,
                    writing=1,
                    originality=1,
                    brand=1,
                    readability=1,
                    effort=1,
                    editing_seconds=5,
                )
            ]
            * 3,
        )
        await s.commit()
    html = (await ctx["client"].get(path, headers=headers)).text
    assert all(model in html for model in MODELS)
    assert "6 points" in html


@pytest.mark.parametrize("window", ["rolling", "weekly", "monthly"])
async def test_window_limit(test_context, monkeypatch, window):
    key = await seed(test_context, monkeypatch)
    clock = meters()
    clock[window]["percent"] = 80
    async with test_context["session_factory"]() as s:
        with pytest.raises(ValueError, match="Account protection"):
            await reserve(s, key, "writer", "glm", clock, 10)


@pytest.mark.parametrize("window,maximum", [("rolling", 2001), ("weekly", 5001)])
async def test_window_headroom_is_measured_in_monthly_allowance_units(
    test_context, monkeypatch, window, maximum
):
    key = await seed(test_context, monkeypatch)
    clock = meters()
    clock[window]["percent"] = 79
    async with test_context["session_factory"]() as s:
        with pytest.raises(ValueError, match="Account reserve"):
            await reserve(s, key, "writer", "glm", clock, maximum)


async def test_rejection_and_no_paid_fallback(test_context, monkeypatch):
    from ai_market_monitor.editorial.provider import OpenCodeGo

    ctx = test_context
    key = await seed(ctx, monkeypatch)
    async with ctx["session_factory"]() as s:
        article = await row(s, key)
        await w.change(s, article, state="rejected")
        with pytest.raises(ValueError):
            await w.approve_idea(s, await row(s, key), uuid4(), 1)
    # The owner selected the existing Go account. Missing Go credentials still fail
    # closed, even if an unrelated endpoint key is present in the environment.
    monkeypatch.setenv("EDITORIAL_API_KEY", "test-only")
    with pytest.raises(ValueError, match="OPENCODE_GO_API_KEY"):
        OpenCodeGo(ctx["settings"].model_copy(update={"opencode_go_api_key": None}))


async def test_stale_publication_slug(test_context, monkeypatch):
    ctx = test_context
    key = await ready(ctx, monkeypatch)
    async with ctx["session_factory"]() as s:
        a = await row(s, key)
        await w.authorize(s, ctx["settings"], a, uuid4(), 1)
        a = await row(s, key)
        rev = await w.version(s, a)
        draft = w.Draft.model_validate(rev.data["draft"])
        draft.title = "How to read a market report"
        await w.save(s, a, draft, uuid4())
        assert (await row(s, key)).published == 1
        await enqueue(s, await row(s, key), "critic")
        await s.commit()
    await process(ctx["session_factory"], ctx["settings"], Offline())
    async with ctx["session_factory"]() as s:
        a = await row(s, key)
        await w.authorize(
            s, ctx["settings"], a, uuid4(), a.draft, slug="how-to-read-a-market-report"
        )
        await s.commit()
    response = await ctx["client"].get("/blog/reading-a-market-report")
    assert response.status_code == 301
    assert response.headers["location"].endswith("/blog/how-to-read-a-market-report")
