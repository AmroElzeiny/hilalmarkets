from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID
from xml.sax.saxutils import escape as xml_escape

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ai_market_monitor.api.dependencies import get_market_data_provider
from ai_market_monitor.api.template_env import register as register_template_helpers
from ai_market_monitor.core.app_links import (
    absolute_passport_link,
    app_host,
    app_link,
    site_link,
)
from ai_market_monitor.core.config import Settings, get_settings
from ai_market_monitor.core.csrf import csrf_token
from ai_market_monitor.core.dashboard_paths import (
    HOME_PATH,
    MARKET_PATH,
    PASSPORTS_PATH,
    PRICING_PATH,
    RETIRED_PRICING_PAGE_PATH,
    passport_path,
)
from ai_market_monitor.core.database import get_db_session
from ai_market_monitor.core.plans import (
    PLAN_DEFINITIONS,
    PUBLIC_PLAN_PRESENTATIONS,
    PURCHASABLE_PLAN_CODES,
    money_back_headline,
    promotion_ends_at,
    promotion_is_active,
    visible_plan_comparison,
    visible_public_plan_codes,
)
from ai_market_monitor.core.site_content import (
    COOKIE_CONSENT_VERSION,
    COOKIE_SETTINGS_PATH,
    PUBLIC_PAGE_BY_PAGE,
    PUBLIC_PAGES,
    PURCHASE_FAQS,
    SHARIA_STATUS_PRESENTATION,
    SITE_DESCRIPTION,
    SITE_NAME,
    SOCIAL_LINKS,
    SOCIAL_PREVIEW_DESCRIPTION,
    SOCIAL_PREVIEW_TITLE,
    WAITLIST_ANCHOR,
    WAITLIST_BODY,
    WAITLIST_CTA_LABEL,
    WAITLIST_EYEBROW,
    WAITLIST_HEADLINE,
    HelpArticle,
    PurchaseFaq,
    footer_navigation,
    market_screener_faqs,
    public_help_categories,
    public_navigation,
)
from ai_market_monitor.core.site_content import (
    social_image_url as build_social_image_url,
)
from ai_market_monitor.services.ai_provider import (
    AIProviderConfigError,
    is_configured,
)
from ai_market_monitor.services.ai_setup_evaluator_control import (
    evaluator_fault_control_available,
)
from ai_market_monitor.services.billing import (
    annual_billing_available,
    billing_method_provider,
    billing_provider_capabilities,
    payment_method_offers,
    plan_sale_payload,
)
from ai_market_monitor.services.hilal_methodology import (
    page_payload as hilal_page_payload,
)
from ai_market_monitor.services.interfaces import MarketDataProvider
from ai_market_monitor.services.passport_page import (
    passport_examples,
    passport_headline,
    related_passports,
    standard_name,
)
from ai_market_monitor.services.public_market import (
    MARKET_EXCHANGE_PATTERN,
    MARKET_EXCHANGES,
    PUBLIC_MARKET_QUOTE,
    PublicMarketService,
    market_account_links,
)
from ai_market_monitor.services.public_page_snapshots import (
    landing_bundle_fingerprint,
    load_snapshot,
    render_key,
)
from ai_market_monitor.services.public_passports import (
    linkable_passports,
    open_passport,
    public_passport_assets,
)
from ai_market_monitor.services.public_site import PublicSiteReadService
from ai_market_monitor.services.screened_market import followed_coins
from ai_market_monitor.services.sharia_screening import (
    STATUS_LABELS,
    ShariaScreeningError,
)
from ai_market_monitor.services.web_auth import SESSION_COOKIE_NAME, WebAuthService

PACKAGE_DIR = Path(__file__).resolve().parents[2]
templates = Jinja2Templates(directory=str(PACKAGE_DIR / "templates"))
router = APIRouter(tags=["public"])

# The same helpers the dashboard templates use. Installed from one place, because a
# shared macro must not behave differently — or fail to load at all — depending on which
# router rendered it. See ``api/template_env.py``.
register_template_helpers(templates)


def _absolute_url(settings: Settings, path: str) -> str:
    return f"{str(settings.public_base_url).rstrip('/')}/{path.lstrip('/')}"


def _breadcrumb_json_ld(
    settings: Settings,
    trail: Sequence[tuple[str, str]],
) -> dict[str, Any]:
    """Home, then each (name, path) in ``trail``: the way down to this page."""

    return {
        "@context": "https://schema.org",
        "@type": "BreadcrumbList",
        "itemListElement": [
            {
                "@type": "ListItem",
                "position": position,
                "name": name,
                "item": _absolute_url(settings, path),
            }
            for position, (name, path) in enumerate([("Home", "/"), *trail], start=1)
        ],
    }


def _base_json_ld(settings: Settings) -> list[dict[str, Any]]:
    return [
        {
            "@context": "https://schema.org",
            "@type": "Organization",
            "name": SITE_NAME,
            "url": _absolute_url(settings, "/"),
            "logo": _absolute_url(settings, "/static/hilal-markets-symbol.svg"),
            "email": settings.support_email,
        },
        {
            "@context": "https://schema.org",
            "@type": "WebSite",
            "name": SITE_NAME,
            "url": _absolute_url(settings, "/"),
            "description": SITE_DESCRIPTION,
        },
    ]


def _faq_json_ld(
    items: Sequence[PurchaseFaq | HelpArticle],
) -> dict[str, Any]:
    return {
        "@context": "https://schema.org",
        "@type": "FAQPage",
        "mainEntity": [
            {
                "@type": "Question",
                "name": item["question"],
                "acceptedAnswer": {
                    "@type": "Answer",
                    "text": item["answer"],
                },
            }
            for item in items
        ],
    }


def _status_definitions() -> list[tuple[str, dict[str, str]]]:
    """Every Shariah status with its name and plain meaning, as (status, words) pairs.

    How We Screen and the Market page both explain the statuses from this one table
    (`core/site_content.SHARIA_STATUS_PRESENTATION`), in its order.
    """

    return list(SHARIA_STATUS_PRESENTATION.items())


def _public_context(
    request: Request,
    settings: Settings,
    *,
    page: str,
    title: str,
    description: str,
    path: str,
    legal_review_required: bool = False,
    breadcrumbs: Sequence[tuple[str, str]] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """What every public page is rendered with.

    ``breadcrumbs`` is the way down from the home page, as (name, path) pairs, when it
    is longer than "Home, then this page" — a Passport sits under the Market page.
    """

    waitlist_mode = settings.waitlist_mode
    # One owner for the preview address, in core/site_content.py. It forces HTTPS for
    # any real host, which the previous inline expression did not: it copied
    # PUBLIC_BASE_URL's scheme, so a plain-HTTP base published an image no social
    # scraper will fetch.
    social_image_url = build_social_image_url(
        str(settings.public_base_url),
        str(settings.public_og_image_url) if settings.public_og_image_url else None,
    )
    telegram_username = (
        settings.telegram_bot_username.lstrip("@").strip()
        if settings.telegram_bot_username
        else None
    )
    json_ld = _base_json_ld(settings)
    if path != "/":
        json_ld.append(_breadcrumb_json_ld(settings, breadcrumbs or [(title, path)]))
    help_categories = public_help_categories(waitlist_mode=waitlist_mode)
    # Resolved once: the Jinja footer and the React footer are handed the same groups,
    # so a page hidden by the stage is hidden in both or in neither.
    footer_groups = footer_navigation(hidden_pages=settings.stage_exposure.hidden_pages)
    if page == "landing":
        json_ld.append(_faq_json_ld(PURCHASE_FAQS))
    elif page == "market":
        # The same questions the page answers in its own FAQ section, from one list.
        json_ld.append(_faq_json_ld(market_screener_faqs()))
    elif page == "help":
        json_ld.append(
            _faq_json_ld(
                [
                    article
                    for category in help_categories
                    for article in category["articles"]
                ]
            )
        )
    if page in {"landing", "features"}:
        application: dict[str, Any] = {
            "@context": "https://schema.org",
            "@type": "SoftwareApplication",
            "name": SITE_NAME,
            "applicationCategory": "FinanceApplication",
            "operatingSystem": "Web",
            "url": _absolute_url(settings, path),
            "description": description,
        }
        if settings.stage_exposure.advertises_pricing:
            # An Offer tells search engines the product can be bought today. Before the
            # product is open there is nothing to buy, so the claim is left out rather
            # than published with a price no visitor can act on.
            #
            # Gated on the stage, not on `waitlist_mode`. The boolean is false in three
            # of the four stages, so `internal` and `private_beta_invite` both published
            # a purchasable Offer for a product nobody could open an account on.
            application["offers"] = {
                "@type": "Offer",
                "price": str(PLAN_DEFINITIONS["demo"].monthly_price),
                "priceCurrency": PLAN_DEFINITIONS["demo"].currency,
            }
        json_ld.append(application)
    json_ld.append(
        {
            "@context": "https://schema.org",
            "@type": "WebPage",
            "name": title,
            "description": description,
            "url": _absolute_url(settings, path),
            "isPartOf": {
                "@type": "WebSite",
                "name": SITE_NAME,
                "url": _absolute_url(settings, "/"),
            },
            "primaryImageOfPage": {
                "@type": "ImageObject",
                "url": social_image_url,
                "width": 1200,
                "height": 630,
            },
            }
        )
    card_provider = billing_method_provider(settings, "card")
    crypto_provider = billing_method_provider(settings, "crypto")
    primary_billing_provider = card_provider or crypto_provider or settings.billing_provider
    plan_codes = visible_public_plan_codes(billing_enabled=settings.billing_enabled)
    # In waitlist mode the landing page shows no prices, so it is not handed any. A price
    # sitting in the source of a page that displays none is a price nobody maintains, and
    # it is the one that ends up quoted after the real one changes.
    public_pricing_plans = [] if waitlist_mode else [
        {
            "code": code,
            "name": PLAN_DEFINITIONS[code].name,
            "button": PUBLIC_PLAN_PRESENTATIONS[code].cta_label,
            "badge": PUBLIC_PLAN_PRESENTATIONS[code].badge,
            "trialNote": PUBLIC_PLAN_PRESENTATIONS[code].trial_note,
            # The bold line above that sentence. Sent rather than written into the React
            # card, which held the number 7 by hand while the sentence under it came from
            # here — so a changed refund window would have left the two disagreeing.
            "moneyBackHeadline": money_back_headline(code),
            "visibleFeatures": list(PUBLIC_PLAN_PRESENTATIONS[code].visible_features),
            "additionalFeatures": list(
                PUBLIC_PLAN_PRESENTATIONS[code].additional_features
            ),
            "highlightedFeature": PUBLIC_PLAN_PRESENTATIONS[code].highlighted_feature,
            # `monthlyPrice`, `originalMonthlyPrice` and the two availability flags all
            # come from `plan_sale_payload`, so the landing page cannot show a price the
            # dashboard disagrees with — nor call a plan available that the dashboard
            # calls "coming soon" because no payment company can take money for it.
            **plan_sale_payload(settings, code),
        }
        for code in plan_codes
    ]
    # Whether a year at a time can really be bought for every paid plan. This used to be
    # worked out here, from the Creem and Stripe product maps directly — a second copy of
    # a rule the dashboard also holds, and the two could disagree about the same day.
    annual_billing_supported = annual_billing_available(settings)
    public_payment_offers = payment_method_offers(
        settings,
        plan_codes=PURCHASABLE_PLAN_CODES,
        billing_cycle="monthly",
    )
    context: dict[str, Any] = {
        "request": request,
        "settings": settings,
        "site_name": SITE_NAME,
        "page": page,
        "title": title,
        "description": description,
        "canonical_url": _absolute_url(settings, path),
        "social_title": SOCIAL_PREVIEW_TITLE,
        "social_description": SOCIAL_PREVIEW_DESCRIPTION,
        "og_image_url": social_image_url,
        "og_image_alt": (
            "Hilal Markets: Halal Trading With Clarity, from screened assets "
            "to user-defined monitoring rules."
        ),
        "robots_content": (
            "index,follow,max-image-preview:large,max-snippet:-1,"
            "max-video-preview:-1"
        ),
        "json_ld": json_ld,
        # The stage decides what a menu may point at, not `waitlist_mode`. Those two
        # only agree in the `public_waitlist` stage; in `internal` and
        # `private_beta_invite` the boolean is false while the stage still hides
        # Pricing and Halal Assets.
        "public_navigation": public_navigation(hidden_pages=settings.stage_exposure.hidden_pages),
        "footer_navigation": footer_groups,
        # Where the footer's "Cookie settings" link goes. One address, handed to both
        # footers, so the two cannot point at different places.
        "cookie_settings_path": COOKIE_SETTINGS_PATH,
        "social_links": SOCIAL_LINKS,
        # The copyright year. Computed, not written into the template: a hard-coded year
        # is wrong every January and nobody notices until a customer does.
        "current_year": datetime.now(UTC).year,
        # The same menu and the same channels, as plain paths, for the React pages.
        #
        # The React site draws its own header and footer, so without this it would hold
        # a second copy of the menu written by hand — and the two would disagree the
        # first time a page was added to one of them. They read one list now: this one.
        "site_chrome_runtime_config": {
            "footerGroups": [
                {
                    "label": group.label,
                    "items": [
                        {
                            "label": item.label,
                            "href": site_link(settings, "/blog") if item.page == "blog"
                            else request.url_for(item.endpoint).path,
                        }
                        for item in group.items
                    ],
                }
                for group in footer_groups
            ],
            "social": [
                {"label": link.label, "handle": link.handle, "href": link.href}
                for link in SOCIAL_LINKS
            ],
            # Absolute, on the product's own hostname, whenever it has one. A plain path
            # here kept every visitor who pressed "Start free" on the marketing hostname
            # and served them the whole dashboard from there.
            "dashboardEntryHref": app_link(settings, "/dashboard-entry"),
            "signInHref": app_link(settings, "/signin"),
            # The home page, absolute when the product has its own hostname: the React
            # logo and its `#pricing` / `#faq` links are built from it.
            "homeHref": site_link(settings, "/"),
            "blogHref": site_link(settings, "/blog"),
            "cookieSettingsHref": COOKIE_SETTINGS_PATH,
            "primaryCtaLabel": settings.stage_exposure.primary_cta_label,
            # The React header's "Markets" link, or null while the stage hides the page.
            # The React header writes its own links, so it is told this one fact rather
            # than left to show a link the Jinja header has already removed.
            "marketHref": (
                None
                if "market" in settings.stage_exposure.hidden_pages
                else request.url_for("public_market").path
            ),
        },
        # Pre-launch state of the public site. While it is on, every public page asks
        # the visitor to join the waitlist instead of offering an account or a plan.
        # The wording comes from one place so the header, the closing section on every
        # page and the assistant cannot describe the same state in three different ways.
        "waitlist_mode": waitlist_mode,
        "waitlist_url": site_link(settings, WAITLIST_ANCHOR),
        "waitlist_eyebrow": WAITLIST_EYEBROW,
        "waitlist_headline": WAITLIST_HEADLINE,
        "waitlist_body": WAITLIST_BODY,
        "waitlist_cta_label": WAITLIST_CTA_LABEL,
        # The two ways into the product, on the product's own hostname when it has one.
        # See `app_link` below for why these are not plain paths.
        "dashboard_entry_url": app_link(settings, "/dashboard-entry"),
        "signin_url": app_link(settings, "/signin"),
        "signup_url": app_link(settings, "/signup"),
        "support_email": settings.support_email,
        "privacy_email": settings.site_privacy_contact_email or settings.support_email,
        "security_email": settings.site_security_contact_email,
        "telegram_url": (
            f"https://t.me/{telegram_username}?start=landing"
            if telegram_username
            else None
        ),
        # What each plan costs today and whether it can be bought, for the Pricing
        # section of the home page — the only place prices are shown on the public site.
        "promotion_ends_at": promotion_ends_at(),
        "promotion_active": promotion_is_active(),
        "public_pricing_plans": public_pricing_plans,
        "public_plan_comparison": (
            []
            if waitlist_mode
            else [
                list(row)
                for row in visible_plan_comparison(
                    billing_enabled=settings.billing_enabled
                )
            ]
        ),
        "billing_enabled": settings.billing_enabled,
        "billing_provider": primary_billing_provider,
        "billing_capabilities": billing_provider_capabilities(primary_billing_provider),
        # "Available" means a visitor can really buy something this way, not merely that a
        # payment company is named in the settings. Those are different facts, and the
        # second one told the public site card checkout was open while every card checkout
        # was refused.
        **{
            f"{offer.method}_checkout_available": offer.available
            for offer in public_payment_offers
        },
        "whatsapp_operational": settings.whatsapp_enabled,
        "annual_billing_supported": annual_billing_supported,
        "purchase_faqs": PURCHASE_FAQS,
        "help_categories": help_categories,
        "cookie_consent_version": (
            settings.cookie_consent_version or COOKIE_CONSENT_VERSION
        ),
        "legal_review_required": legal_review_required,
        "legal_name": settings.site_legal_name,
        "company_address": settings.site_company_address,
        "governing_law": settings.site_governing_law,
        "gtm_container_id": settings.google_tag_manager_container_id,
        "optional_analytics_enabled": settings.optional_analytics_enabled,
        "marketing_consent_enabled": settings.marketing_consent_enabled,
        "public_analytics_enabled": settings.public_analytics_enabled,
        "analytics_runtime_config": {
            "enabled": settings.public_analytics_enabled,
            "gtmId": settings.public_gtm_id,
            "metaPixelId": settings.vite_meta_pixel_id,
            "metaPixelEnabled": settings.vite_meta_pixel_enabled,
            "xPixelId": settings.vite_x_pixel_id,
            "xPixelEnabled": settings.vite_x_pixel_enabled,
            "siteUrl": settings.public_site_url,
            "debug": settings.vite_analytics_debug,
        },
        "public_chat_enabled": settings.public_chat_enabled,
        "site_visit_measurement_enabled": settings.site_visit_measurement_enabled,
        # Null on every page but the methodology one, which replaces it through `extra`.
        # Declared here rather than only there so the shared template can read it
        # unconditionally — a Jinja name that exists on one page and not on another is
        # an `UndefinedError` waiting for the next page to be added.
        "methodology_runtime_config": None,
        **extra,
    }
    runtime_config = _react_runtime_config(context)
    context["react_runtime_config"] = runtime_config
    # The page's version key: a kept copy of the drawn page is used only under this key.
    context["react_render_key"] = render_key(runtime_config)
    context["landing_asset_version"] = landing_bundle_fingerprint()[:16]
    context["page_snapshot"] = {}
    return context


#: What search engines are told about a Passport's Full Report.
REPORT_ROBOTS = "noindex,follow"


def _report_sign_up_door(request: Request, settings: Settings, report_path: str) -> Response:
    """Where a reader who is not signed in goes when they open a Passport's Full Report.

    The Passport itself stays open to everybody, and it is the page search engines list.
    The Full Report is for members: a visitor is sent to sign up, and ``next`` carries the
    exact report — coin and chosen standard — so they land on it once their account is
    made. Sign-in is one link away on the sign-up page and keeps the same ``next``.

    The session cookie belongs to the product's own hostname. On the website's hostname
    nobody looks signed in, so the visitor is first sent to the same report on the
    product's hostname: a member is shown it there at once, and anybody else is sent on
    to sign up from there. Never on the product's hostname itself — that would loop.
    """

    if app_host(settings) is not None and not is_app_host(request, settings):
        target = app_link(settings, report_path)
    else:
        target = market_account_links(settings, report_path)["signup"]
    door = RedirectResponse(target, status_code=303)
    # Who is asking decides the answer, so no shared cache may keep it, and the address
    # stays out of search results even when a crawler only ever sees the redirect.
    door.headers["Cache-Control"] = "private, no-store"
    door.headers["Vary"] = "Cookie"
    door.headers["X-Robots-Tag"] = REPORT_ROBOTS
    return door


def _react_runtime_config(context: dict[str, Any]) -> dict[str, Any]:
    """`window.HilalMarketsRuntimeConfig`: everything the landing bundle is handed.

    Built here rather than in the template so the page's version key is worked out from
    the very object the bundle receives, not from a second description of it.
    """

    return {
        "analytics": context["analytics_runtime_config"],
        "legal": {
            "legalName": context["legal_name"],
            "companyAddress": context["company_address"],
            "governingLaw": context["governing_law"],
            "privacyEmail": context["privacy_email"],
            "supportEmail": context["support_email"],
            "reviewRequired": context["legal_review_required"],
        },
        "chrome": context["site_chrome_runtime_config"],
        "methodology": context["methodology_runtime_config"],
        "waitlist": {
            "mode": context["waitlist_mode"],
            "eyebrow": context["waitlist_eyebrow"],
            "headline": context["waitlist_headline"],
            "body": context["waitlist_body"],
            "ctaLabel": context["waitlist_cta_label"],
            "href": context["waitlist_url"],
        },
        "commerce": {
            "billingEnabled": context["billing_enabled"],
            "cardCheckoutAvailable": context["card_checkout_available"],
            "cryptoCheckoutAvailable": context["crypto_checkout_available"],
            "whatsappOperational": context["whatsapp_operational"],
            "annualBillingSupported": context["annual_billing_supported"],
            "plans": context["public_pricing_plans"],
            "comparisonRows": context["public_plan_comparison"],
            "promotionEndsAt": context["promotion_ends_at"],
            "promotionActive": context["promotion_active"],
        },
    }


async def _with_page_snapshot(
    context: dict[str, Any], settings: Settings, path: str
) -> dict[str, Any]:
    """``context`` with the kept copy of the drawn page, when one matches it."""

    context["page_snapshot"] = await load_snapshot(
        settings, path, context["react_render_key"]
    )
    return context


async def _render_public_page(
    *,
    request: Request,
    session: AsyncSession,
    settings: Settings,
    page: str,
) -> HTMLResponse:
    metadata = PUBLIC_PAGE_BY_PAGE[page]
    service = PublicSiteReadService(session, settings)
    extra: dict[str, Any] = {}
    if page == "how_we_screen":
        methodology = await service.active_methodology()
        extra["active_methodology"] = (
            service.methodology_view(methodology) if methodology else None
        )
        extra["status_definitions"] = _status_definitions()
        # The public screener, when the stage shows it: the list this page explains.
        extra["public_market_href"] = (
            None
            if "market" in settings.stage_exposure.hidden_pages
            else request.url_for("public_market").path
        )
        if extra["public_market_href"]:
            extra["passport_examples"] = passport_examples(
                await linkable_passports(session, settings)
            )
    if page == "hilal_methodology":
        # Handed to the page at render time, never built into the bundle. The page says
        # how many conditions are approved and which coins were judged; both change when
        # the owner edits a decision file, and a number baked into a JavaScript bundle
        # would keep saying the old one until somebody remembered to rebuild it.
        extra["methodology_runtime_config"] = hilal_page_payload()
    if metadata.search_title:
        # A page with its own search title previews as itself when shared.
        extra["social_title"] = metadata.page_title
        extra["social_description"] = metadata.description
    context = _public_context(
        request,
        settings,
        page=metadata.page,
        title=metadata.page_title,
        description=metadata.description,
        path=metadata.path,
        legal_review_required=metadata.legal_review_required,
        **extra,
    )
    return templates.TemplateResponse(
        request=request,
        name=metadata.template,
        context=await _with_page_snapshot(context, settings, metadata.path),
    )


#: Where the product itself is served, when it has its own address.
#:
#: `APP_BASE_URL` is already the origin the product uses for its own links, its own
#: allowed request origins and its own payment return URLs. Naming the host in one place
#: and reading it here means the app hostname is configured once, not written twice and
#: left to drift.
#:
#: The path is the shared one, not a third copy of the string. This file used to hold
#: `"/main"` of its own, beside identical constants in two dashboard routers, so renaming
#: the page would have left the marketing host redirecting to an address nothing served.
MAIN_DASHBOARD_PATH = HOME_PATH


def is_app_host(request: Request, settings: Settings) -> bool:
    """Whether this request arrived on the dashboard's own hostname.

    The port is ignored on purpose: `app.hilalmarkets.com` and
    `app.hilalmarkets.com:8000` are the same site, and a local run that forgets the port
    would otherwise be served the marketing page instead of the product.
    """

    wanted = app_host(settings)
    if wanted is None:
        return False
    return (request.url.hostname or "").strip().lower() == wanted


@router.get("/", response_class=HTMLResponse, include_in_schema=False, name="public_home")
async def landing_page(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> Response:
    """The marketing home page — or the product, on the product's own hostname.

    One deployment answers on two names. On `hilalmarkets.com` the root is the landing
    page; on `app.hilalmarkets.com` it is the dashboard, and somebody who is not signed
    in is taken to sign-in from there by the dashboard's own guard rather than by a
    second copy of that rule here.
    """

    if is_app_host(request, settings):
        return RedirectResponse(MAIN_DASHBOARD_PATH, status_code=307)
    context = _public_context(
        request,
        settings,
        page="landing",
        title=SOCIAL_PREVIEW_TITLE,
        description=SOCIAL_PREVIEW_DESCRIPTION,
        path="/",
    )
    return templates.TemplateResponse(
        request=request,
        name="hilal/public/index.html",
        context=await _with_page_snapshot(context, settings, "/"),
    )


@router.get(
    "/features",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="public_features",
)
async def features(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    return await _render_public_page(
        request=request,
        session=session,
        settings=settings,
        page="features",
    )


@router.get(
    "/how-it-works",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="public_how_it_works",
)
async def how_it_works(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    return await _render_public_page(
        request=request,
        session=session,
        settings=settings,
        page="how_it_works",
    )


@router.get(
    "/how-we-screen",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="public_how_we_screen",
)
async def how_we_screen(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    return await _render_public_page(
        request=request,
        session=session,
        settings=settings,
        page="how_we_screen",
    )


@router.get(
    "/hilal-methodology",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="public_hilal_methodology",
)
async def hilal_methodology(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    """What the Hilal Markets automated standard is, in public and in full.

    Public on purpose. Every surface that shows a result from this standard says it is
    automated and links here; a page explaining the limits of a screen would be worth
    very little if only people who already have an account could read it.
    """

    return await _render_public_page(
        request=request,
        session=session,
        settings=settings,
        page="hilal_methodology",
    )


@router.get("/market", include_in_schema=False, name="public_market_old_address")
async def market_old_address(request: Request) -> RedirectResponse:
    """The address the page opened at first, kept so links already shared still work.

    Permanent, and the query is carried over, so a shared link to one exchange or one
    standard lands on that same view.
    """

    target = request.url_for("public_market").path
    if request.url.query:
        target = f"{target}?{request.url.query}"
    return RedirectResponse(target, status_code=308)


@router.get("/markets", response_class=HTMLResponse, include_in_schema=False, name="public_market")
async def market(
    request: Request,
    methodology_id: str | None = Query(default=None, max_length=64),
    exchange: str = Query(default=MARKET_EXCHANGES[0], pattern=MARKET_EXCHANGE_PATTERN),
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
    provider: MarketDataProvider = Depends(get_market_data_provider),
) -> Response:
    """The screened market, open to everyone.

    The dashboard's Halal Assets list, the same coins in the same order — every one of
    them, for a visitor exactly as for a member on the free plan.

    Somebody who is already signed in sees this same page: the "Markets" link in the
    site's header is a promise of this page, and sending a member to the dashboard
    instead broke it for exactly the people most likely to press it. What is stored on
    an account — following a coin, Favorites — opens in their dashboard, and a visitor
    pressing it is asked to open a free account.
    """

    if "market" in settings.stage_exposure.hidden_pages:
        return RedirectResponse(
            site_link(settings, settings.stage_exposure.primary_cta_href), status_code=303
        )
    user = await WebAuthService(session, settings).current_user(
        request.cookies.get(SESSION_COOKIE_NAME)
    )
    requested: UUID | None
    try:
        requested = UUID(methodology_id) if methodology_id else None
    except ValueError:
        requested = None
    favorite_watchlist_id, favorites = (
        await followed_coins(session, user.id) if user is not None else (None, [])
    )
    service = PublicMarketService(session, settings, provider)
    methodologies = await service.methodologies()
    chosen = await service.choose(methodologies, requested)
    metadata = PUBLIC_PAGE_BY_PAGE["market"]
    hidden = settings.stage_exposure.hidden_pages
    passports = await linkable_passports(session, settings)
    context = _public_context(
        request,
        settings,
        page=metadata.page,
        title=metadata.page_title,
        description=metadata.description,
        path=metadata.path,
        # The breadcrumb keeps the page's name, the one the Passports' breadcrumbs use.
        breadcrumbs=[(metadata.title, metadata.path)],
        # A shared link previews as the screener, not as the home page.
        social_title=metadata.page_title,
        social_description=metadata.description,
        # Plain links in the page as sent, so a crawler reaches every Passport from the
        # screener: the same list, and the same rule, as the sitemap.
        market_passports=passports,
        passport_examples=passport_examples(passports),
        market_faqs=market_screener_faqs(),
        status_definitions=_status_definitions(),
        market_read_next=[
            {
                "title": item.title,
                "description": item.description,
                "href": request.url_for(item.endpoint).path,
            }
            for item in (
                PUBLIC_PAGE_BY_PAGE[key] for key in ("how_we_screen", "hilal_methodology")
            )
            if item.page not in hidden
        ],
        methodologies=methodologies,
        selected_methodology_id=chosen.id if chosen else None,
        selected_exchange=exchange,
        selected_quote_asset=PUBLIC_MARKET_QUOTE,
        market_account_links=market_account_links(settings),
        market_signed_in=user is not None,
        market_dashboard_href=app_link(settings, MARKET_PATH),
        favorite_assets=favorites,
        favorite_watchlist_id=favorite_watchlist_id,
    )
    page = templates.TemplateResponse(
        request=request,
        name=metadata.template,
        context=await _with_page_snapshot(context, settings, metadata.path),
    )
    # Who is reading decides what the page says, so no shared cache may keep it.
    page.headers["Cache-Control"] = "private, no-store"
    page.headers["Vary"] = "Cookie"
    return page


def _standard_label(name: str, version: str, code: str, status_label: str) -> str:
    """One line in the standard picker: which standard, and what it decided.

    Named by :func:`standard_name`, the same words the answer under the heading uses.
    """

    return f"{standard_name(name, version, code)} \u00b7 {status_label}"


async def _passport_page(
    *,
    request: Request,
    asset_slug: str,
    methodology_id: str | None,
    session: AsyncSession,
    settings: Settings,
    report: bool,
) -> Response:
    """One coin's Passport — or its printable report — on the public website.

    **One page per coin.** The standard is a choice on the page, not a second page: the
    coin's published results under every standard fill the picker, and the one chosen is
    the one in the address. A link that names a standard which no longer covers the coin,
    or names it wrongly, still lands on the coin's Passport, on its default standard,
    rather than on an error.

    The Passport is the same page for every reader. The published record is read without
    an account (`user_id=None`), so a visitor and a member see the same evidence; the only
    thing a signed-in reader adds is the form for reporting a problem. The Full Report is
    for members: a visitor is sent to sign up and brought back to it (see
    :func:`_report_sign_up_door`).
    """

    if "market" in settings.stage_exposure.hidden_pages:
        # Before launch the Market page is hidden, and its Passports with it.
        return RedirectResponse(
            site_link(settings, settings.stage_exposure.primary_cta_href), status_code=303
        )
    requested: UUID | None = None
    if methodology_id:
        try:
            requested = UUID(methodology_id)
        except ValueError:
            return RedirectResponse(passport_path(asset_slug, report=report), status_code=303)
    if asset_slug != asset_slug.lower():
        # One address per coin: `/passports/BTC` and `/passports/btc` are the same page.
        return RedirectResponse(
            passport_path(asset_slug, methodology_id=requested, report=report), status_code=308
        )
    try:
        passport, comparison = await open_passport(session, settings, asset_slug, requested)
    except ShariaScreeningError as exc:
        if requested is not None:
            try:
                await open_passport(session, settings, asset_slug, None)
            except ShariaScreeningError:
                pass
            else:
                # A standard that no longer covers this coin: the coin's own page.
                return RedirectResponse(passport_path(asset_slug, report=report), status_code=303)
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    user = await WebAuthService(session, settings).current_user(
        request.cookies.get(SESSION_COOKIE_NAME)
    )
    asset = passport.assessment.canonical_asset
    chosen_id = passport.assessment.methodology_id
    if report and user is None:
        return _report_sign_up_door(
            request, settings, passport_path(asset, methodology_id=chosen_id, report=True)
        )
    standards = [
        {
            "id": str(item.methodology.id),
            "label": _standard_label(
                item.methodology.name,
                item.methodology.version,
                item.methodology.code,
                STATUS_LABELS[item.status],
            ),
            "href": passport_path(asset, methodology_id=item.methodology.id, report=report),
            "selected": item.methodology.id == chosen_id,
            "reviewed_at": item.review_date,
        }
        for item in comparison.results
        if item.status is not None
    ]
    if not any(item["selected"] for item in standards):
        # The standard being shown is always in the picker, even when the list of
        # published results leaves it out — a picker that cannot show what is on the page
        # would claim the page is about some other standard.
        standards.insert(
            0,
            {
                "id": str(chosen_id),
                "label": _standard_label(
                    passport.assessment.methodology_name,
                    passport.assessment.methodology_version,
                    passport.assessment.methodology_code,
                    STATUS_LABELS[passport.assessment.approved_status]
                    if passport.assessment.approved_status else passport.assessment.status_label,
                ),
                "href": passport_path(asset, methodology_id=chosen_id, report=report),
                "selected": True,
                "reviewed_at": passport.assessment.reviewed_at,
            },
        )
    # The page's words are made from this record by one owner (`services/passport_page.py`),
    # the same for every coin: nothing on a Passport is written for one coin by hand.
    headline = passport_headline(passport)
    if report:
        title = headline.report_title
        description = (
            f"How {headline.coin} was screened under a published Shariah standard: the "
            "result, the reasons, the sources and the date it was reviewed."
        )
    else:
        title = headline.page_title
        description = headline.description
    page_path = passport_path(asset)
    market_page = PUBLIC_PAGE_BY_PAGE["market"]
    # Other pages worth reading next, each only while the stage shows it.
    read_next = [
        PUBLIC_PAGE_BY_PAGE[key]
        for key in ("how_we_screen", "market")
        if key not in settings.stage_exposure.hidden_pages
    ]
    related = (
        []
        if report
        else related_passports(asset, await linkable_passports(session, settings))
    )
    context = _public_context(
        request,
        settings,
        page="passport",
        title=title,
        description=description,
        path=page_path,
        breadcrumbs=[
            (market_page.title, market_page.path),
            (headline.eyebrow, page_path),
        ],
        # A shared Passport link previews as this coin's Passport, not as the home page.
        social_title=title,
        social_description=description,
        passport_headline=headline,
        passport_read_next=[
            {
                "title": item.title,
                "description": item.description,
                "href": request.url_for(item.endpoint).path,
            }
            for item in read_next
        ],
        passport_related=related,
        passport_signed_in=user is not None,
        passport_account_links=market_account_links(settings),
        passport_dashboard_href=app_link(settings, MARKET_PATH),
        passport_how_we_screen_href=(
            None
            if "how_we_screen" in settings.stage_exposure.hidden_pages
            else request.url_for("public_how_we_screen").path
        ),
        passport=passport,
        passport_standards=standards,
        passport_timezone=user.timezone if user and user.timezone else "UTC",
        passport_page_href=passport_path(asset, report=report),
        passport_live_href=passport_path(asset, methodology_id=chosen_id),
        passport_report_href=passport_path(asset, methodology_id=chosen_id, report=True),
        passport_absolute_url=absolute_passport_link(settings, asset),
        passport_list_href=request.url_for("public_market").path,
        passport_csrf_token=csrf_token(settings, user.id) if user else None,
    )
    if report:
        # The Full Report is the Passport laid out for reading and printing, not a second
        # page about the coin. Kept out of search results, so the coin has one page there
        # — its Passport — and the two never compete. Links on it are still followed.
        context["robots_content"] = REPORT_ROBOTS
    page = templates.TemplateResponse(
        request=request,
        name="hilal/public/passport_report.html" if report else "hilal/public/passport.html",
        context=await _with_page_snapshot(context, settings, page_path),
    )
    if user is not None:
        # The problem form carries this reader's own token, so no shared cache may keep it.
        page.headers["Cache-Control"] = "private, no-store"
    page.headers["Vary"] = "Cookie"
    if report:
        page.headers["X-Robots-Tag"] = REPORT_ROBOTS
    return page


@router.get(
    PASSPORTS_PATH + "/{asset_slug}",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="public_passport",
)
async def passport_page(
    request: Request,
    asset_slug: str,
    methodology_id: str | None = Query(default=None, max_length=64),
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> Response:
    return await _passport_page(
        request=request,
        asset_slug=asset_slug,
        methodology_id=methodology_id,
        session=session,
        settings=settings,
        report=False,
    )


@router.get(
    PASSPORTS_PATH + "/{asset_slug}/report",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="public_passport_report",
)
async def passport_report_page(
    request: Request,
    asset_slug: str,
    methodology_id: str | None = Query(default=None, max_length=64),
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> Response:
    """The Passport as one printable record. Same read model, laid out flat."""

    return await _passport_page(
        request=request,
        asset_slug=asset_slug,
        methodology_id=methodology_id,
        session=session,
        settings=settings,
        report=True,
    )


@router.get(RETIRED_PRICING_PAGE_PATH, include_in_schema=False, name="retired_pricing_page")
async def retired_pricing_page(settings: Settings = Depends(get_settings)) -> RedirectResponse:
    """The old Pricing page. Taken down on 4 October 2026: it had gone stale.

    There is no page here any more, only a forward. Prices are shown in one place, the
    Pricing section of the home page, so a second copy cannot fall out of date again.
    The forward is permanent (301), which tells search engines to drop this address and
    keep the home page instead. A bookmark or an old search result still lands somewhere
    useful rather than on an error.
    """

    if settings.waitlist_mode:
        # Before launch the home page has no prices either, so an old link lands on the
        # waitlist. Temporary (303), because it changes back the day the site opens.
        return RedirectResponse(site_link(settings, WAITLIST_ANCHOR), status_code=303)
    return RedirectResponse(site_link(settings, PRICING_PATH), status_code=301)


@router.get(
    "/help",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="public_help",
)
async def help_center(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    return await _render_public_page(
        request=request,
        session=session,
        settings=settings,
        page="help",
    )


@router.get(
    "/contact",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="public_contact",
)
async def contact(
    request: Request,
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    metadata = PUBLIC_PAGE_BY_PAGE["contact"]
    return templates.TemplateResponse(
        request=request,
        name=metadata.template,
        context=_public_context(
            request,
            settings,
            page=metadata.page,
            title=metadata.title,
            description=metadata.description,
            path=metadata.path,
        ),
    )


@router.get(
    "/about",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="public_about",
)
async def about(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    return await _render_public_page(
        request=request,
        session=session,
        settings=settings,
        page="about",
    )


@router.get(
    "/trust-safety",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="public_trust_safety",
)
async def trust_safety(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    return await _render_public_page(
        request=request,
        session=session,
        settings=settings,
        page="trust_safety",
    )


@router.get(
    "/risk-disclosure",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="public_risk_disclosure",
)
async def risk_disclosure(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    return await _render_public_page(
        request=request,
        session=session,
        settings=settings,
        page="risk_disclosure",
    )


@router.get(
    "/privacy",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="public_privacy",
)
async def privacy(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    return await _render_public_page(
        request=request,
        session=session,
        settings=settings,
        page="privacy",
    )


@router.get(
    "/terms",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="public_terms",
)
async def terms(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    return await _render_public_page(
        request=request,
        session=session,
        settings=settings,
        page="terms",
    )


@router.get(
    "/cookies",
    response_class=HTMLResponse,
    include_in_schema=False,
    name="public_cookies",
)
async def cookies(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    return await _render_public_page(
        request=request,
        session=session,
        settings=settings,
        page="cookies",
    )


@router.get("/faq", include_in_schema=False, name="legacy_faq")
async def legacy_faq() -> RedirectResponse:
    return RedirectResponse("/help", status_code=308)


@router.get("/risk", include_in_schema=False, name="legacy_risk")
async def legacy_risk() -> RedirectResponse:
    return RedirectResponse("/risk-disclosure", status_code=308)


@router.get("/sitemap.xml", include_in_schema=False, name="public_sitemap")
async def sitemap(
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> Response:
    """Every public page a search engine should index, by its one canonical address.

    The website's pages, then one Passport per coin. A Passport is listed exactly when
    its page opens (`services/public_passports.py`), under its clean address: never a
    standard written into the address, never the printable report — both are the same
    Passport, and their pages name this address as the canonical one.
    """

    # A page that redirects is not a page to index. The same hidden-page set that empties
    # the menus keeps those addresses out of the sitemap, so the header, the footer and
    # search engines are told the same thing.
    hidden = settings.stage_exposure.hidden_pages
    paths = ["/", *(item.path for item in PUBLIC_PAGES if item.page not in hidden)]
    if "market" not in hidden:
        # Passports are hidden with the Market page, and shown with it.
        coins = await public_passport_assets(session, settings)
        paths.extend(passport_path(asset) for asset in coins)
    from ai_market_monitor.editorial.public import blog_paths
    paths.extend(await blog_paths(session, settings))
    locations = "".join(
        f"<url><loc>{xml_escape(_absolute_url(settings, path))}</loc></url>" for path in paths
    )
    payload = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"{locations}</urlset>"
    )
    return Response(payload, media_type="application/xml")


@router.get("/robots.txt", include_in_schema=False, name="public_robots")
async def robots(settings: Settings = Depends(get_settings)) -> PlainTextResponse:
    payload = "\n".join(
        (
            "User-agent: *",
            "Allow: /",
            "Disallow: /dashboard",
            "Disallow: /system-brain",
            "Disallow: /api/",
            f"Sitemap: {_absolute_url(settings, '/sitemap.xml')}",
            "",
        )
    )
    return PlainTextResponse(payload)


@router.get("/dashboard-entry", include_in_schema=False, name="public_dashboard_entry")
async def dashboard_entry(
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> RedirectResponse:
    user = await WebAuthService(session, settings).current_user(
        request.cookies.get(SESSION_COOKIE_NAME)
    )
    return RedirectResponse("/dashboard" if user is not None else "/signup", status_code=303)


@router.get("/health")
async def health(settings: Settings = Depends(get_settings)) -> dict[str, object]:
    return {
        "status": "ok",
        "service": "hilalmarkets",
        "environment": settings.app_env,
        # This exposes no credential or control surface. It lets the evaluator
        # reject a misconfigured target before any paid run, instead of inferring
        # availability solely from APP_ENV=test.
        "evaluator_fault_control_available": evaluator_fault_control_available(settings),
    }


def _sharia_research_configured(settings: Settings) -> bool:
    """Whether the Sharia research model holds a usable key. Never raises."""

    try:
        return is_configured(settings, settings.sharia_ai_model)
    except AIProviderConfigError:
        return False


@router.get("/health/deep")
async def deep_health(
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    checks: dict[str, str] = {
        "database": "ok",
        "redis": "ok",
        # Checking the market is the whole job. A deployment with live scanning switched
        # off answers every other check with "ok" while doing nothing at all, so a
        # monitor sat for hours saying "Not looked yet" and the only way to find out why
        # was to read an environment file on the server. It is answerable from here now.
        "market_scanning": "ok" if settings.scanning_enabled else "off",
        "sharia_admin_notifications": (
            "ok"
            if settings.telegram_enabled and settings.sharia_admin_telegram_chat_id
            else "degraded"
        ),
        "sharia_ai_research": (
            "ok"
            if _sharia_research_configured(settings)
            and settings.sharia_ai_service_tier == "flex"
            else "degraded"
        ),
        "sharia_source_policy": (
            "ok"
            if settings.sharia_scraper_obey_robots
            and settings.sharia_scraper_concurrency == 1
            else "degraded"
        ),
    }

    try:
        await session.execute(text("SELECT 1"))
    except Exception:
        checks["database"] = "error"

    redis_client = Redis.from_url(
        settings.redis_url,
        socket_connect_timeout=2,
        socket_timeout=2,
    )
    try:
        await redis_client.ping()
    except Exception:
        checks["redis"] = "error"
    finally:
        await redis_client.aclose()

    status = "ok" if all(value == "ok" for value in checks.values()) else "degraded"
    return {
        "status": status,
        "service": "hilalmarkets",
        "environment": settings.app_env,
        "checks": checks,
    }

from ai_market_monitor.editorial import public as editorial_public  # noqa: E402,F401
