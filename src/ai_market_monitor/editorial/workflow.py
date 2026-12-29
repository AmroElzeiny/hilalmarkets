"""Editorial state transitions. All mutations run under the singleton policy row lock."""

import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from difflib import SequenceMatcher
from urllib.parse import urlsplit
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, model_validator
from sqlalchemy import func, insert, select, update

from ai_market_monitor.editorial import schema as db
from ai_market_monitor.services.passport_page import passport_headline
from ai_market_monitor.services.public_passports import open_passport
from ai_market_monitor.services.sharia_research import FetchTarget
from ai_market_monitor.services.sharia_screening import ShariaScreeningError


def enabled(settings, feature):
    from ai_market_monitor.services.feature_control import (
        Feature,
        FeatureControlService,
        rollout_config_from_settings,
    )

    return FeatureControlService(rollout_config_from_settings(settings)).is_enabled(
        Feature("editorial_" + feature)
    )


def now():
    return datetime.now(UTC)


def utc(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def fingerprint(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()
    ).hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Policy(Strict):
    flow: bool = True
    ai: bool = False
    publication: bool = False
    scheduling: bool = False
    notifications: bool = False
    social: bool = False
    paid: bool = False
    timezone: str = "Africa/Cairo"
    target: int = Field(2, ge=1, le=3)
    discovery_interval_hours: int | None = Field(None, ge=1, le=24)
    slots: list[int] = Field(default_factory=lambda: [11, 16, 21], min_length=3, max_length=3)
    writer: str = "glm-5.3"
    critic: str = "minimax-m3"
    processing: str = "glm-5.3-flash"
    premium: str = "kimi-k3.1-pro"
    preferences: str = Field("", max_length=2000)

    @model_validator(mode="after")
    def check(self):
        require(
            self.slots == sorted(set(self.slots)) and all(0 <= h < 24 for h in self.slots),
            "Choose three distinct hours.",
        )
        require(self.writer != self.critic, "Use an independent critic.")
        try:
            ZoneInfo(self.timezone)
        except (KeyError, ValueError):
            raise ValueError("Invalid timezone.") from None
        return self


class Idea(Strict):
    headline: str = Field(min_length=12, max_length=130)
    category: str
    question: str = Field(min_length=10, max_length=350)
    angles: list[str] = Field(min_length=2, max_length=5)
    angle: str = Field(min_length=10, max_length=400)
    contribution: str = Field(min_length=10, max_length=500)
    reason: str = Field(min_length=10, max_length=500)
    overlooked: str
    comparison: str
    counterargument: str
    invalidation: str
    keyword: str = Field(min_length=3, max_length=100)
    sources: list[UUID] = Field(min_length=1, max_length=10)
    missing: str = ""
    visual: str = ""
    risk: str = ""
    words: int = Field(1100, ge=150, le=5000)
    urgent: bool = False
    featured: bool = False

    @model_validator(mode="after")
    def check(self):
        require(self.category in db.CATEGORIES, "Unknown category.")
        require(
            self.angle in self.angles and len(set(self.angles)) >= 2, "Choose one distinct angle."
        )
        require(
            all([self.overlooked, self.comparison, self.counterargument, self.invalidation]),
            "Complete the brief.",
        )
        require(
            not re.search(
                r"\b(?:is .{1,35} halal|halal or haram|halal status)\b", self.keyword, re.I
            ),
            "Use a question complementary to the Evidence Passport.",
        )
        return self


class Source(Strict):
    publisher: str = Field(min_length=2, max_length=100)
    url: HttpUrl
    published: datetime
    expires: datetime
    excerpt: str = Field(min_length=20, max_length=4000)
    disputed: bool = False

    @model_validator(mode="after")
    def check(self):
        require(
            self.url.scheme == "https"
            and not self.url.username
            and not self.url.password
            and not self.url.query
            and not self.url.fragment,
            "Use a clean HTTPS source.",
        )
        require(
            self.published.tzinfo
            and self.expires.tzinfo
            and self.published <= now() < self.expires,
            "Check the source dates.",
        )
        return self


class Paragraph(Strict):
    text: str = Field(min_length=10, max_length=3500)
    heading: str = Field("", max_length=110)
    citations: list[int] = Field(min_length=1, max_length=8)


class Draft(Strict):
    title: str = Field(min_length=12, max_length=130)
    summary: str = Field(min_length=20, max_length=300)
    paragraphs: list[Paragraph] = Field(min_length=1, max_length=50)
    keywords: list[str] = Field(default_factory=list, max_length=12)


class Finding(Strict):
    severity: str
    sentence: str
    evidence: str
    explanation: str
    correction: str


class Review(Strict):
    findings: list[Finding] = Field(max_length=30)


async def one(s, table, *filters, lock=False):
    stmt = select(table).where(*filters)
    if lock:
        stmt = stmt.with_for_update()
    return (await s.execute(stmt)).mappings().one_or_none()


async def policy(s, lock=False):
    row = await one(s, db.settings, db.settings.c.id == 1, lock=lock)
    require(row, "Apply the editorial migration first.")
    return Policy.model_validate(row.data)


async def add(s, table, **values):
    ident = uuid4()
    await s.execute(insert(table).values(id=ident, created=now(), **values))
    return ident


async def audit(s, event, article=None, actor=None, **data):
    await add(s, db.audit, event=event, actor=actor, article=article, data=data)


async def change(s, article, **values):
    await s.execute(update(db.articles).where(db.articles.c.id == article.id).values(**values))


async def version(s, article, table=db.revisions, number=None):
    n = number or (article.idea if table is db.ideas else article.draft)
    return await one(s, table, table.c.article == article.id, table.c.version == n)


async def propose(s, idea, actor=None, article=None):
    require(
        not article
        or article.state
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
        "Reopen the idea before changing its scope.",
    )
    data = idea.model_dump(mode="json")
    topic = fingerprint(sorted(re.findall(r"\w+", idea.keyword.casefold())))
    for row in (
        await s.execute(
            select(db.ideas)
            .join(db.articles)
            .where(
                db.ideas.c.version == db.articles.c.idea,
                db.articles.c.state.not_in(["archived", "rejected"]),
            )
        )
    ).mappings():
        if article and row.article == article.id:
            continue
        require(
            row.fingerprint != topic
            and SequenceMatcher(
                None, row.data["headline"].casefold(), idea.headline.casefold()
            ).ratio()
            < 0.84,
            "Similar topic. Update the existing article.",
        )
    records = [await one(s, db.sources, db.sources.c.id == sid) for sid in idea.sources]
    require(all(records), "Unknown source.")
    first_party = any("passport" in r.data for r in records)
    require(
        idea.category != "screening" or all("passport" in r.data for r in records),
        "Screening requires published Passports.",
    )
    data["score"] = {
        "Audience relevance": 25 if first_party else 15,
        "Search demand": None,
        "Original research": 20 if first_party and len(records) > 1 else 10,
        "Product relevance": 15 if first_party else 0,
        "Timeliness": 10 if any(now() - utc(r.created) < timedelta(days=1) for r in records) else 0,
        "Ranking opportunity": None,
    }
    data["evidence"] = [r.url for r in records]
    data["priority"] = sum(v or 0 for v in data["score"].values())
    n = article.idea + 1 if article else 1
    if article:
        ident = article.id
        await change(
            s,
            article,
            idea=n,
            state="proposed",
            authorization=None,
            due=None,
            category=idea.category,
        )
    else:
        ident = await add(
            s, db.articles, category=idea.category, state="proposed", idea=n, language="en"
        )
    await add(s, db.ideas, article=ident, version=n, fingerprint=topic, data=data)
    await audit(s, "Idea proposed", ident, actor, version=n)
    return ident


async def approve_idea(s, article, actor, expected):
    require(
        actor and article.state in ("proposed", "deferred") and article.idea == expected,
        "Review the current idea first.",
    )
    idea = await version(s, article, db.ideas)
    await add(
        s,
        db.approvals,
        article=article.id,
        actor=actor,
        kind="idea",
        version=expected,
        digest=fingerprint(idea.data),
        data=idea.data,
    )
    await change(s, article, state="approved")
    await audit(s, "Idea approved", article.id, actor, version=expected)


async def passport(s, settings, symbol, method=None):
    require("market" not in settings.stage_exposure.hidden_pages, "Passports are unavailable.")
    try:
        p, _ = await open_passport(s, settings, symbol, UUID(method) if method else None)
    except ShariaScreeningError:
        raise ValueError("Passport unavailable.") from None
    a = p.assessment
    if p.identity is None:
        raise ValueError("Passport needs review.")
    require(
        p.evidence_available and not a.safety_hold and p.freshness == "current",
        "Passport needs review.",
    )
    for date in (p.evidence_expires_at, a.valid_until, p.next_review_at):
        require(not date or utc(date) > now(), "Passport evidence expired.")
    headline = passport_headline(p)
    return dict(
        passport=symbol,
        method=str(a.methodology_id),
        identity=p.identity.model_dump(mode="json"),
        assessment=a.model_dump(mode="json"),
        sources=[x.model_dump(mode="json") for x in p.evidence_sources],
        coverage=[x.model_dump(mode="json") for x in p.use_coverage],
        expires=p.evidence_expires_at.isoformat() if p.evidence_expires_at else None,
        restriction=p.restriction_explanation,
        answer=headline.answer,
        standard=headline.standard,
        publisher="Hilal Markets",
        excerpt=headline.identity_line,
        version=str(p.passport_version_id),
        integrity=p.integrity_hash,
    )


async def verify(s, settings, record, fetcher=None):
    data = record.data
    if "passport" in data:
        current = await passport(s, settings, data["passport"], data["method"])
        require(
            fingerprint(current) == fingerprint(data), "Passport changed. Request new research."
        )
    else:
        require(datetime.fromisoformat(data["expires"]) > now(), "Source expired.")
        if fetcher:
            import asyncio

            from ai_market_monitor.editorial.research import allowed

            require(allowed(record.url), "Publisher host needs operator approval.")
            try:
                body, _, status = await asyncio.wait_for(
                    fetcher.fetch(FetchTarget(record.url)), timeout=30
                )
            except Exception as exc:
                raise ValueError("Source verification failed.") from exc
            require(
                status == 200 and isinstance(body, str) and data["excerpt"] in body,
                "Source missing or changed.",
            )
    return data


async def research(s, settings, article, actor=None):
    require(
        article.state in ("approved", "research", "update", "blocked"), "Approve the idea first."
    )
    idea = await version(s, article, db.ideas)
    approval = await one(
        s,
        db.approvals,
        db.approvals.c.article == article.id,
        db.approvals.c.kind == "idea",
        db.approvals.c.version == article.idea,
    )
    require(approval and approval.digest == fingerprint(idea.data), "Idea approval missing.")
    from ai_market_monitor.editorial.research import EvidenceFetcher

    fetcher = EvidenceFetcher(settings)
    package = []
    for sid in idea.data["sources"]:
        source = await one(s, db.sources, db.sources.c.id == UUID(sid))
        require(source, "Source missing.")
        data = await verify(s, settings, source, fetcher)
        digest = fingerprint(data)
        snapshot = await one(
            s, db.snapshots, db.snapshots.c.source == source.id, db.snapshots.c.digest == digest
        )
        ident = (
            snapshot.id
            if snapshot
            else await add(s, db.snapshots, source=source.id, digest=digest, data=data)
        )
        package.append(dict(id=str(ident), url=source.url, data=data, retrieved=now().isoformat()))
    require(
        len({urlsplit(x["url"]).hostname for x in package}) >= 2
        or not any(x["data"].get("disputed") for x in package),
        "Independent corroboration needed.",
    )
    if article.category == "markets":
        from ai_market_monitor.editorial.research import market

        identities = [item for item in package if "identity" in item["data"]]
        require(identities, "Select an identified public asset.")
        for item in identities:
            item["market"] = await market(settings, item["data"]["identity"])
    await audit(s, "Research", article.id, actor, package=package, idea=article.idea)
    await change(s, article, state="writing", authorization=None, due=None)
    return package


async def package_for(s, article):
    row = (
        (
            await s.execute(
                select(db.audit)
                .where(db.audit.c.article == article.id, db.audit.c.event == "Research")
                .order_by(db.audit.c.created.desc())
                .limit(1)
            )
        )
        .mappings()
        .first()
    )
    require(row and row.data["idea"] == article.idea, "Research required.")
    return row.data["package"]


def validate(draft, package):
    text = " ".join(
        [
            draft.title,
            draft.summary,
            *draft.keywords,
            *(p.heading + " " + p.text for p in draft.paragraphs),
        ]
    )
    require(
        not re.search(
            r"\b(halal|haram|eligible|ineligible|fatwa|buy|sell|guaranteed|risk.free|price target|"
            r"game changer|let.s dive in|in conclusion|delve into|unlock the potential|"
            r"navigate the complexities)\b|[0-9]|https?://|[<>]",
            text,
            re.I,
        ),
        "Use verified tables for numbers and published Passport components for screening results.",
    )
    from ai_market_monitor.core.copy_rules import (
        FORBIDDEN_CLAIM_PHRASES,
        FORBIDDEN_PRODUCT_PHRASES,
        SHARIA_SPELLING_PATTERN,
    )

    require(
        not any(
            phrase in text.casefold()
            for phrase in FORBIDDEN_CLAIM_PHRASES + FORBIDDEN_PRODUCT_PHRASES
        )
        and not re.search(SHARIA_SPELLING_PATTERN, text),
        "Check brand wording.",
    )
    require(
        len({p.text.casefold() for p in draft.paragraphs}) == len(draft.paragraphs),
        "Repeated paragraph.",
    )
    for p in draft.paragraphs:
        require(all(0 <= i < len(package) for i in p.citations), "Unknown citation.")
        if any(package[i]["data"].get("disputed") for i in p.citations):
            require(
                len({urlsplit(package[i]["url"]).hostname for i in p.citations}) >= 2,
                "Cite independent sources.",
            )


async def save(s, article, draft, actor=None, review=None):
    require(
        article.state
        in ("writing", "review", "ready", "scheduled", "published", "update", "blocked"),
        "Research must be complete.",
    )
    package = await package_for(s, article)
    validate(draft, package)
    idea = await version(s, article, db.ideas)
    n = (article.draft or 0) + 1
    links = {}
    for entry in package:
        identity = entry["data"].get("identity")
        if identity:
            links[identity["name"]] = entry["url"]
            links[entry["data"]["assessment"]["methodology_name"]] = entry["url"]
    for row in (
        await s.execute(
            select(db.articles.c.slug, db.revisions.c.data)
            .join(db.revisions)
            .where(
                db.articles.c.id != article.id,
                db.articles.c.published == db.revisions.c.version,
                db.articles.c.state == "published",
            )
        )
    ).mappings():
        links[row.data["idea"]["keyword"]] = "/blog/" + row.slug
    parts = []
    for paragraph in draft.paragraphs:
        matches = [
            (m.start(), m.end(), name, target)
            for name, target in links.items()
            if (m := re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", paragraph.text, re.I))
        ]
        chunks: list[dict[str, str]] = []
        start = 0
        for left, right, name, target in sorted(matches):
            if left < start or len(chunks) >= 6:
                continue
            chunks.append({"text": paragraph.text[start:left]})
            chunks.append({"text": paragraph.text[left:right], "href": target})
            links.pop(name)
            start = right
        chunks.append({"text": paragraph.text[start:]})
        parts.append(chunks)
    data = dict(
        parts=parts,
        draft=draft.model_dump(),
        package=package,
        idea=idea.data,
        review=review.model_dump() if review else None,
    )
    ident = await add(
        s,
        db.revisions,
        article=article.id,
        version=n,
        idea=article.idea,
        digest=fingerprint(data),
        data=data,
    )
    for index, p in enumerate(draft.paragraphs):
        for citation in set(p.citations):
            await s.execute(
                insert(db.claims).values(
                    revision=ident, snapshot=UUID(package[citation]["id"]), paragraph=index
                )
            )
    state = "review" if review is None else "blocked" if review.findings else "ready"
    await change(s, article, state=state, draft=n, authorization=None, due=None)
    await audit(s, "Revision " + state, article.id, actor, version=n)
    return ident


async def verify_revision(s, settings, revision, online=False):
    require(revision and revision.digest == fingerprint(revision.data), "Revision integrity error.")
    package = revision.data["package"]
    validate(Draft.model_validate(revision.data["draft"]), package)
    from ai_market_monitor.editorial.research import EvidenceFetcher

    fetcher = EvidenceFetcher(settings) if online else None
    for item in package:
        if item.get("market"):
            require(
                datetime.fromisoformat(item["market"]["cutoff"]) + timedelta(days=2) > now(),
                "Market analysis expired.",
            )
        snapshot = await one(s, db.snapshots, db.snapshots.c.id == UUID(item["id"]))
        require(
            snapshot
            and snapshot.digest == fingerprint(item["data"])
            and snapshot.data == item["data"],
            "Evidence snapshot changed.",
        )
        record = await one(s, db.sources, db.sources.c.url == item["url"])
        require(record and record.data == item["data"], "Evidence changed.")
        await verify(s, settings, record, fetcher)


async def authorize(s, settings, article, actor, expected, due=None, slug=""):
    require(
        actor and article.state == "ready" and expected == article.draft,
        "Review the latest version first.",
    )
    rev = await version(s, article)
    require(
        rev.idea == article.idea and rev.data["review"] == {"findings": []},
        "Independent review required.",
    )
    await verify_revision(s, settings, rev, True)
    require(not due or due.tzinfo and due > now(), "Choose a future time with a timezone.")
    if due:
        config = await policy(s, True)
        slot = due.astimezone(ZoneInfo(config.timezone))
        require(
            config.scheduling
            and slot.hour in config.slots[: config.target]
            and not (slot.minute or slot.second or slot.microsecond),
            "Choose an enabled publication slot.",
        )
        occupied = await s.scalar(
            select(func.count())
            .select_from(db.articles)
            .where(db.articles.c.state == "scheduled", db.articles.c.due == due)
        )
        require(not occupied, "Slot already reserved.")
    name = (
        slug
        or article.slug
        or re.sub("[^a-z0-9]+", "-", rev.data["draft"]["title"].lower()).strip("-")
    )
    require(
        re.fullmatch("[a-z][a-z0-9]*(?:-[a-z0-9]+)*", name)
        and len(name) < 150
        and name != "category",
        "Use a descriptive slug.",
    )
    root = name
    for i in range(2, 102):
        existing = await one(s, db.slugs, db.slugs.c.slug == name)
        if not existing or existing.article == article.id:
            break
        name = f"{root}-{i}"
    else:
        raise ValueError("Choose another slug.")
    if not existing:
        await s.execute(insert(db.slugs).values(article=article.id, slug=name))
    instruction = {"slug": name, "due": due.isoformat() if due else None, "revision": rev.digest}
    approval = await add(
        s,
        db.approvals,
        article=article.id,
        actor=actor,
        version=expected,
        kind="final",
        digest=fingerprint(instruction),
        data=instruction,
    )
    await change(s, article, state="scheduled", authorization=approval, due=due)
    await audit(s, "Final approval", article.id, actor, **instruction)
    if due is None:
        await publish(s, settings, await one(s, db.articles, db.articles.c.id == article.id))


async def publish(s, settings, article):
    config = await policy(s, True)
    require(
        config.flow and config.publication and enabled(settings, "publication"),
        "Publication paused.",
    )
    article = await one(s, db.articles, db.articles.c.id == article.id, lock=True)
    require(article.state == "scheduled" and article.authorization, "Final approval required.")
    approval = await one(s, db.approvals, db.approvals.c.id == article.authorization)
    rev = await version(s, article)
    require(
        approval
        and approval.kind == "final"
        and approval.article == article.id
        and approval.version == article.draft
        and rev.idea == article.idea
        and approval.digest == fingerprint(approval.data)
        and approval.data["revision"] == rev.digest,
        "Approval invalid.",
    )
    due = approval.data["due"]
    require(
        (not due and not article.due)
        or (due and article.due and utc(article.due) == datetime.fromisoformat(due) <= now()),
        "Publication time mismatch.",
    )
    await verify_revision(s, settings, rev, True)
    stamp = now()
    await change(
        s,
        article,
        state="published",
        published=article.draft,
        first_live=article.first_live or stamp,
        modified=stamp,
        slug=approval.data["slug"],
        authorization=None,
        due=None,
    )
    await audit(s, "Published", article.id, approval.actor, version=rev.version)
