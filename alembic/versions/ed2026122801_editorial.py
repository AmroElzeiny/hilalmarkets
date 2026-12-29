"""Frozen initial editorial store migration."""

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    Uuid,
)

from alembic import op

metadata = MetaData()


def table(name, *columns):
    return Table("editorial_" + name, metadata, *columns)


def key():
    return Column("id", Uuid, primary_key=True)


def ref(name, target, nullable=False):
    return Column(
        name, Uuid, ForeignKey("editorial_" + target + ".id"), nullable=nullable, index=True
    )


def data():
    return Column("data", JSON, nullable=False)


def timestamp(name="created", nullable=False):
    return Column(name, DateTime(timezone=True), nullable=nullable)


settings = table("settings", Column("id", Integer, primary_key=True), data())
categories = table(
    "categories",
    Column("slug", String(40), primary_key=True),
    Column("label", String(100), nullable=False),
    Column("target", Integer, nullable=False),
)
articles = table(
    "articles",
    key(),
    Column("category", String(40), ForeignKey("editorial_categories.slug"), nullable=False),
    Column("state", String(24), index=True, nullable=False),
    Column("idea", Integer, nullable=False),
    Column("draft", Integer),
    Column("published", Integer),
    Column("slug", String(160), unique=True),
    timestamp("first_live", True),
    timestamp("modified", True),
    timestamp("due", True),
    Column("authorization", Uuid),
    Column("language", String(8), nullable=False),
    ref("original", "articles", True),
    timestamp(),
)
slugs = table("slugs", Column("slug", String(160), primary_key=True), ref("article", "articles"))
ideas = table(
    "ideas",
    key(),
    ref("article", "articles"),
    Column("version", Integer, nullable=False),
    Column("fingerprint", String(64), nullable=False, index=True),
    data(),
    timestamp(),
    UniqueConstraint("article", "version"),
)
sources = table(
    "sources", key(), Column("url", String(1024), unique=True, nullable=False), data(), timestamp()
)
snapshots = table(
    "snapshots",
    key(),
    ref("source", "sources"),
    Column("digest", String(64), nullable=False),
    data(),
    timestamp(),
    UniqueConstraint("source", "digest"),
)
revisions = table(
    "revisions",
    key(),
    ref("article", "articles"),
    Column("version", Integer, nullable=False),
    Column("idea", Integer, nullable=False),
    Column("digest", String(64), nullable=False),
    data(),
    timestamp(),
    UniqueConstraint("article", "version"),
)
claims = table(
    "claims",
    ref("revision", "revisions"),
    ref("snapshot", "snapshots"),
    Column("paragraph", Integer, nullable=False),
    UniqueConstraint("revision", "snapshot", "paragraph"),
)
media = table(
    "media",
    ref("revision", "revisions"),
    Column("width", Integer, nullable=False),
    Column("image", LargeBinary, nullable=False),
    UniqueConstraint("revision", "width"),
)
approvals = table(
    "approvals",
    key(),
    ref("article", "articles"),
    Column("actor", Uuid, nullable=False),
    Column("kind", String(20), nullable=False),
    Column("version", Integer, nullable=False),
    Column("digest", String(64), nullable=False),
    data(),
    timestamp(),
)
audit = table(
    "audit",
    key(),
    ref("article", "articles", True),
    Column("actor", Uuid),
    Column("event", String(64), nullable=False, index=True),
    data(),
    timestamp(),
)
jobs = table(
    "jobs",
    Column("key", String(180), primary_key=True),
    ref("article", "articles", True),
    Column("state", String(24), nullable=False, index=True),
    data(),
    timestamp(),
)
usage = table(
    "usage",
    key(),
    ref("article", "articles", True),
    Column("model", String(80), nullable=False),
    Column("stage", String(40), nullable=False),
    Column("state", String(20), nullable=False),
    Column("reserved", Integer, nullable=False),
    Column("actual", Integer),
    timestamp("reset"),
    data(),
    timestamp(),
    CheckConstraint("reserved > 0", name="positive_reservation"),
)
tables = (
    settings,
    categories,
    articles,
    slugs,
    ideas,
    sources,
    snapshots,
    revisions,
    claims,
    media,
    approvals,
    audit,
    jobs,
    usage,
)
CATEGORIES = {
    "screening": ("Shariah screening and cryptocurrency", 35),
    "markets": ("Cryptocurrency market analysis", 25),
    "economics": ("Global economics and geopolitics", 15),
    "education": ("Educational content", 15),
    "research": ("Original Hilal Markets research", 10),
}


revision = "ed2026122801"
down_revision = "b7e2d4c9a1f3"
branch_labels = None
depends_on = None


def upgrade():
    for item in tables:
        item.create(op.get_bind())
    op.bulk_insert(
        categories, [dict(slug=k, label=v[0], target=v[1]) for k, v in CATEGORIES.items()]
    )
    op.bulk_insert(settings, [dict(id=1, data={})])


def downgrade():
    for item in reversed(tables):
        item.drop(op.get_bind())
