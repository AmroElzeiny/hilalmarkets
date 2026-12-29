"""Blind comparison of imported model outputs on the same approved evidence."""

from secrets import SystemRandom

from pydantic import Field
from sqlalchemy import insert, update

from ai_market_monitor.editorial import schema as db
from ai_market_monitor.editorial.workflow import (
    Draft,
    Strict,
    audit,
    now,
    one,
    require,
    validate,
    verify_revision,
    version,
)

MODELS = ("glm-5.3", "minimax-m3", "kimi-k3.1-pro")
BRIEFS = {
    "screening": (
        "Compare two standards on the same network.",
        "Explain the limits of a dated review.",
    ),
    "markets": (
        "Compare daily closes and volatility.",
        "Examine whether one session drove the change.",
    ),
    "economics": ("Compare two policy announcements.", "Check the timing of an inflation release."),
    "education": (
        "Explain spot liquidity through one example.",
        "Explain the limits of a market benchmark.",
    ),
    "research": (
        "Compare the scope of two published reviews.",
        "Examine a documented change in the screened universe.",
    ),
}


class Rating(Strict):
    factual: int = Field(ge=0, le=30)
    writing: int = Field(ge=0, le=20)
    originality: int = Field(ge=0, le=20)
    brand: int = Field(ge=0, le=15)
    readability: int = Field(ge=0, le=10)
    effort: int = Field(ge=0, le=5)
    editing_seconds: int = Field(ge=0)
    disqualified: bool = False


async def compare(s, settings, article, actor, outputs):
    rev = await version(s, article)
    require(rev and rev.idea == article.idea, "Select a researched revision.")
    await verify_revision(s, settings, rev)
    require(isinstance(outputs, dict) and set(outputs) == set(MODELS), "Supply all three outputs.")
    key = "evaluation:" + str(rev.id)
    require(not await one(s, db.jobs, db.jobs.c.key == key), "Evaluation already started.")
    ordering = list(MODELS)
    SystemRandom().shuffle(ordering)
    entries = []
    for model in ordering:
        try:
            draft = Draft.model_validate(outputs[model])
            validate(draft, rev.data["package"])
            entries.append(dict(model=model, draft=draft.model_dump(), rating=None))
        except ValueError:
            entries.append(dict(model=model, draft=None, rating={"disqualified": True}))
    await s.execute(
        insert(db.jobs).values(
            key=key,
            article=article.id,
            state="blind",
            created=now(),
            data={"entries": entries, "revision": rev.digest},
        )
    )
    await audit(s, "Blind comparison", article.id, actor, version=rev.version)


async def rate(s, article, actor, ratings):
    rev = await version(s, article)
    key = "evaluation:" + str(rev.id)
    job = await one(s, db.jobs, db.jobs.c.key == key)
    require(job and job.state == "blind" and isinstance(ratings, list), "Open a blind comparison.")
    entries = job.data["entries"]
    require(len(ratings) == len(entries), "Rate each candidate.")
    for item, raw in zip(entries, ratings, strict=True):
        if item["draft"]:
            rating = Rating.model_validate(raw)
            item["rating"] = rating.model_dump()
            if not rating.disqualified:
                item["score"] = sum(
                    rating.model_dump(exclude={"editing_seconds", "disqualified"}).values()
                )
    await s.execute(
        update(db.jobs).where(db.jobs.c.key == key).values(state="rated", data=job.data)
    )
    await audit(s, "Evaluation rated", article.id, actor, version=rev.version)
