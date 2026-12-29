"""Only closed, contiguous daily candles for an identified public spot market."""

import asyncio
import math
import os
from datetime import timedelta
from html.parser import HTMLParser
from statistics import stdev
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

from ai_market_monitor.editorial.workflow import now, require, utc
from ai_market_monitor.services.market_provider import market_data_provider
from ai_market_monitor.services.provider_runtime import provider_pool


def allowed(url):
    host = urlsplit(url)
    return (
        host.scheme == "https"
        and host.port in (None, 443)
        and host.hostname in os.getenv("EDITORIAL_SOURCE_HOSTS", "").lower().split(",")
    )


class Document(HTMLParser):
    def __init__(self):
        super().__init__()
        self.visible = []
        self.hidden = False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "template", "head"):
            self.hidden = True

    def handle_endtag(self, tag):
        if tag in ("script", "style", "template", "head"):
            self.hidden = False

    def handle_data(self, data):
        if not self.hidden:
            self.visible.append(data)


class EvidenceFetcher:
    """Only operator-approved origins. Never follow a redirect or read oversized files."""

    def __init__(self, settings):
        self.settings = settings
        self.cache = {}

    async def read(self, url):
        require(allowed(url), "Publisher host needs operator approval.")
        pool = await provider_pool(self.settings)
        origin = "https://" + urlsplit(url).netloc
        client = await pool.client(origin)
        async with (
            pool.slot(),
            client.stream(
                "GET",
                url,
                follow_redirects=False,
                timeout=10,
                headers={"User-Agent": "HilalMarketsEditorial/1.0"},
            ) as response,
        ):
            if response.status_code == 404 and url.endswith("/robots.txt"):
                return ""
            require(response.status_code == 200, "Source unavailable.")
            mime = response.headers.get("content-type", "").split(";")[0]
            require(mime in ("text/plain", "text/html"), "Unsupported document format.")
            body = bytearray()
            async for chunk in response.aiter_bytes(16384):
                require(len(body) + len(chunk) <= 2_000_000, "Document too large.")
                body.extend(chunk)
            text = body.decode("utf-8")
            if mime == "text/html":
                doc = Document()
                doc.feed(text)
                text = " ".join(doc.visible)
            return text

    async def fetch(self, target):
        url = target.source_url
        if url not in self.cache:
            rules = RobotFileParser()
            rules.parse(
                (await self.read("https://" + urlsplit(url).netloc + "/robots.txt")).splitlines()
            )
            require(
                rules.can_fetch("HilalMarketsEditorial", url),
                "Publisher excludes automated retrieval.",
            )
            self.cache[url] = " ".join((await self.read(url)).split())
        return self.cache[url], {}, 200


async def market(settings, identity):
    require(
        settings.tracedge_market_data_mode != "fixture"
        and not settings.tracedge_fixture_market_data_enabled,
        "Live price data required.",
    )
    markets = [
        m
        for m in identity["exchange_markets"]
        if m["is_active"] and m["market_type"] == "spot" and m["quote_asset"] == "USDT"
    ]
    require(markets, "No verified spot pair.")
    pair = markets[0]
    provider = market_data_provider(settings)
    candles = await asyncio.wait_for(
        provider.fetch_ohlcv(pair["exchange"], pair["market_symbol"], "1d", 31), timeout=20
    )
    return calculate(pair, candles)


def calculate(pair, candles):
    closed = [c for c in candles if c.is_closed and utc(c.timestamp) + timedelta(days=1) <= now()]
    require(len(closed) >= 3, "Insufficient closed observations.")
    require(all(math.isfinite(c.close) and c.close > 0 for c in closed), "Invalid prices.")
    require(
        all(
            utc(b.timestamp) - utc(a.timestamp) == timedelta(days=1)
            for a, b in zip(closed, closed[1:], strict=False)
        ),
        "Incomplete daily series.",
    )
    prices = [c.close for c in closed]
    returns = [b / a - 1 for a, b in zip(prices, prices[1:], strict=False)]
    low = min(prices)
    span = max(prices) - low
    points = " ".join(
        f"{i * 600 / (len(prices) - 1):.4f},{180 - 180 * (p - low) / span if span else 90:.4f}"
        for i, p in enumerate(prices)
    )
    return dict(
        exchange=pair["exchange"],
        pair=pair["market_symbol"],
        cutoff=(utc(closed[-1].timestamp) + timedelta(days=1)).isoformat(),
        rows=[[utc(c.timestamp).date().isoformat(), c.close] for c in closed],
        change=100 * (prices[-1] / prices[0] - 1),
        volatility=100 * stdev(returns),
        points=points,
    )
