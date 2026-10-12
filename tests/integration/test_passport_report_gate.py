"""A Passport's Full Report is for members; the Passport itself stays public.

What is asserted, through the real app:

* a visitor who opens a Full Report is sent to sign up, and ``next`` carries the exact
  report — the coin **and** the chosen standard — for every standard the coin has;
* that address survives every way in: the sign-up screens, the sign-in form, the
  sign-in page's own links, and the Google door — and the person lands on that report,
  on that standard;
* a member opens the report straight away;
* with two hostnames, a visitor on the website is first sent to the report on the
  product's hostname (where the session cookie lives), and from there to sign up —
  never in a loop;
* search engines: the report and its door say ``noindex``, the report names the
  Passport as its canonical page, the sitemap never lists a report, and the Passport is
  still open, indexable and in the sitemap.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

import pytest
from pydantic import AnyHttpUrl, SecretStr

from ai_market_monitor.core.config import get_settings
from ai_market_monitor.core.dashboard_paths import passport_path
from tests.integration.test_dashboard_web import _signup_and_verify
from tests.integration.test_public_passports import STANDARDS, _seed, _sitemap

PASSWORD = "CorrectHorse123!"
SITE = "http://testserver"
APP = "http://app.testserver"


def _next_of(location: str) -> str:
    (value,) = parse_qs(urlsplit(location).query)["next"]
    return value


def _with_hosts(test_context):
    changed = test_context["settings"].model_copy(
        update={"public_base_url": AnyHttpUrl(SITE), "app_base_url": AnyHttpUrl(APP)}
    )
    test_context["app"].dependency_overrides[get_settings] = lambda: changed
    return changed


@pytest.mark.parametrize("index", range(len(STANDARDS)))
async def test_a_visitor_is_sent_to_sign_up_with_the_exact_report(test_context, index):
    methodologies = await _seed(test_context, count=len(STANDARDS))
    report = passport_path("btc", methodology_id=methodologies[index].id, report=True)

    door = await test_context["client"].get(report, follow_redirects=False)

    assert door.status_code == 303
    location = door.headers["location"]
    assert urlsplit(location).path == "/signup"
    assert _next_of(location) == report
    # Nothing about the coin is handed to the visitor on the way.
    assert "Shariah Evidence report" not in door.text
    assert door.headers["x-robots-tag"] == "noindex,follow"
    assert "no-store" in door.headers["cache-control"]


async def test_a_report_without_a_standard_carries_the_one_it_opens_on(test_context):
    methodologies = await _seed(test_context, count=len(STANDARDS))
    door = await test_context["client"].get("/passports/btc/report", follow_redirects=False)

    carried = _next_of(door.headers["location"])
    assert carried.startswith("/passports/btc/report?methodology_id=")
    assert carried.rsplit("=", 1)[1] in {str(item.id) for item in methodologies}


@pytest.mark.parametrize("index", range(len(STANDARDS)))
async def test_signing_up_lands_on_that_report_on_that_standard(test_context, index):
    methodologies = await _seed(test_context, count=len(STANDARDS))
    chosen = methodologies[index]
    name = STANDARDS[index][0]
    report = passport_path("btc", methodology_id=chosen.id, report=True)
    client = test_context["client"]
    email = f"report-signup-{index}@example.com"

    door = await client.get(report, follow_redirects=False)
    carried = _next_of(door.headers["location"])
    # The sign-up page keeps it, and its "sign in instead" link keeps it too.
    page = await client.get(door.headers["location"])
    assert f'name="next" value="{carried}"'.replace("&", "&amp;") in page.text

    step_two = await client.post(
        "/signup/password",
        data={
            "email": email,
            "display_name": "Report Reader",
            "password": PASSWORD,
            "repeat_password": PASSWORD,
            "next": carried,
        },
        follow_redirects=False,
    )
    assert step_two.status_code == 303
    assert _next_of(step_two.headers["location"]) == report
    code = test_context["settings"].email_test_outbox[-1]["code"]
    verified = await client.post(
        "/signup/verify",
        data={"email": email, "code": code, "next": carried},
        follow_redirects=False,
    )
    assert verified.status_code == 303
    assert verified.headers["location"] == report

    opened = await client.get(verified.headers["location"])
    assert opened.status_code == 200
    assert f"{name} v{chosen.version}" in opened.text
    assert "data-report-page" in opened.text


@pytest.mark.parametrize("index", range(len(STANDARDS)))
async def test_signing_in_lands_on_that_report_on_that_standard(test_context, index):
    methodologies = await _seed(test_context, count=len(STANDARDS))
    chosen = methodologies[index]
    email = f"report-signin-{index}@example.com"
    await _signup_and_verify(test_context, email=email, password=PASSWORD)
    client = test_context["client"]
    client.cookies.clear()
    report = passport_path("btc", methodology_id=chosen.id, report=True)

    door = await client.get(report, follow_redirects=False)
    signup_page = (await client.get(door.headers["location"])).text
    # The sign-up page's link to sign in carries the same report.
    signin_link = re.search(r'href="(/signin\?[^"]*)"', signup_page)
    assert signin_link
    assert _next_of(signin_link.group(1).replace("&amp;", "&")) == report

    signed_in = await client.post(
        "/signin",
        data={"email": email, "password": PASSWORD, "next": _next_of(door.headers["location"])},
        follow_redirects=False,
    )
    assert signed_in.status_code == 303
    assert signed_in.headers["location"] == report
    opened = await client.get(report)
    assert opened.status_code == 200
    assert f"{STANDARDS[index][0]} v{chosen.version}" in opened.text


async def test_the_google_door_keeps_the_report_too(test_context):
    methodologies = await _seed(test_context, count=len(STANDARDS))
    changed = test_context["settings"].model_copy(
        update={
            "google_oauth_client_id": "test-client.apps.googleusercontent.com",
            "google_oauth_client_secret": SecretStr("test-secret"),
        }
    )
    test_context["app"].dependency_overrides[get_settings] = lambda: changed
    report = passport_path("btc", methodology_id=methodologies[1].id, report=True)
    client = test_context["client"]
    door = await client.get(report, follow_redirects=False)
    page = await client.get(door.headers["location"])
    google = re.search(r'href="(/auth/google/start\?[^"]*)"', page.text)
    assert google, "the sign-up page offers no Google door"
    start = google.group(1).replace("&amp;", "&")
    assert _next_of(start) == report
    # And Google is really asked, with the report still on board for the way back.
    sent = await client.get(start, follow_redirects=False)
    assert sent.status_code in {302, 303, 307}
    assert "accounts.google.com" in sent.headers["location"]


async def test_a_member_opens_the_report_at_once(test_context):
    methodologies = await _seed(test_context, count=len(STANDARDS))
    await _signup_and_verify(test_context, email="report-member@example.com")
    report = passport_path("btc", methodology_id=methodologies[0].id, report=True)

    opened = await test_context["client"].get(report, follow_redirects=False)

    assert opened.status_code == 200
    assert "data-report-page" in opened.text
    assert opened.headers["x-robots-tag"] == "noindex,follow"


async def test_the_passport_stays_public_indexable_and_in_the_sitemap(test_context):
    methodologies = await _seed(test_context, count=len(STANDARDS))
    client = test_context["client"]

    for item in (None, *methodologies):
        path = passport_path("btc", methodology_id=item.id if item else None)
        page = await client.get(path, follow_redirects=False)
        assert page.status_code == 200, path
        assert "x-robots-tag" not in page.headers
        assert re.search(r'<meta name="robots" content="index,follow', page.text)
        # Its own canonical address, never the report's.
        assert re.search(r'<link rel="canonical" href="[^"]*/passports/btc">', page.text)
        assert "/report" not in re.search(r'<link rel="canonical" href="([^"]*)"', page.text)[1]
        # The link to the report asks crawlers not to follow it to the sign-up door.
        link = re.search(r"<a [^>]*data-passport-report-link[^>]*>", page.text)
        assert link and 'rel="nofollow"' in link.group(0)

    base = str(test_context["settings"].public_base_url).rstrip("/")
    locations = await _sitemap(test_context)
    assert f"{base}/passports/btc" in locations
    assert not [loc for loc in locations if "/report" in loc]


async def test_on_the_website_host_a_visitor_goes_to_the_product_host_first(test_context):
    methodologies = await _seed(test_context, count=len(STANDARDS))
    _with_hosts(test_context)
    report = passport_path("btc", methodology_id=methodologies[1].id, report=True)
    client = test_context["client"]

    first = await client.get(f"{SITE}{report}", follow_redirects=False)
    assert first.status_code == 303
    assert first.headers["location"] == f"{APP}{report}"

    second = await client.get(first.headers["location"], follow_redirects=False)
    assert second.status_code == 303
    location = second.headers["location"]
    assert location.startswith(f"{APP}/signup?")
    assert _next_of(location) == report
    assert second.headers["x-robots-tag"] == "noindex,follow"


async def test_on_the_product_host_a_member_opens_the_report(test_context):
    methodologies = await _seed(test_context, count=len(STANDARDS))
    await _signup_and_verify(test_context, email="report-app-host@example.com")
    client = test_context["client"]
    # The session cookie as the browser holds it for the product's hostname.
    session_cookie = dict(client.cookies)
    client.cookies.clear()
    _with_hosts(test_context)
    report = passport_path("btc", methodology_id=methodologies[0].id, report=True)

    opened = await client.get(
        f"{APP}{report}",
        headers={"Cookie": "; ".join(f"{k}={v}" for k, v in session_cookie.items())},
        follow_redirects=False,
    )

    assert opened.status_code == 200
    assert "data-report-page" in opened.text
