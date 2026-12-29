# Editorial implementation checklist

**Current release guide:** [docs/REQUESTED_RELEASE.md](docs/REQUESTED_RELEASE.md).
The owner selected the existing OpenCode Go account on December 29. The current
adapter uses its documented model, usage and inference APIs and reuses the
existing key. The custom-provider setup below records the earlier development
package and is superseded. Telegram now also supports final article approval,
configured admin groups, and intervals across midnight. Chromium is optional.

- [x] Inspect current source, governance, local Notion export and OpenCode documentation.
- [ ] Capture reference screenshots. The inventory is complete. Chromium startup is blocked.
- [x] Add persistent editorial records and reversible migration.
- [x] Implement approval, evidence, budget and publication gates.
- [x] Connect scheduling, research, writing, review and maintenance.
- [x] Integrate shared navigation, public blog and System Brain.
- [x] Run workflow, migration and regression checks. Record the browser startup blocker.
- [x] Record all 35 requirements, limitations, configuration and rollback.
- [x] Package changes against the original working tree.
- [x] Add private Telegram editorial controls, exact-version idea approval, rejection,
  regeneration, edit prompts, and a configurable idea discovery interval.
- [x] Verify the four requested model IDs against the public OpenCode Go catalog.
- [ ] Apply to the live checkout. The sandbox blocks writes to `/opt/hilalmarkets` and
  access to `/run/docker.sock`. The public `/blog` route returned HTTP 404 on 28 Dec 2026.
- [ ] Verify PostgreSQL concurrency, live provider entitlement, live Telegram delivery,
  and production HTML after a deployment. No credentials were used in local testing.
- [x] Confirm from host output that API, worker, scheduler, PostgreSQL, Redis and Caddy
  are running, that Alembic is at parent revision b7e2d4c9a1f3, and that the patch
  applies cleanly. The host checks did not change production.
- [x] Fix the live source fetch path to acquire the existing provider pool semaphore,
  then test it against a local HTTP mock. Mypy passes on the editorial modules.

## Component reuse inventory

| Surface | Existing source |
| --- | --- |
| Navigation, logo, mobile menu, footer | SiteChrome.tsx SiteNav and SiteFooter through App.tsx and main.tsx, react_site.html root and hm-site-footer slots. public_header.html and public_footer.html for Jinja pages. |
| Fonts, colors, consent, analytics | react_site.html, hilalmarkets-fonts.css, landing.css, hilalmarkets-consent.js and site analytics |
| Content | hilalmarkets-public.css public-hero, container, section, section-heading, eyebrow, grid grid-3, card, chip-row, legal-callout, link-arrow |
| Actions | btn btn-primary, btn btn-secondary, existing public form controls |
| Administration | system_brain.html, system-brain.css brain-panel, brain-user-filters, brain-action-button, brain-secondary-button, brain-status, brain-check and book icon |
| Media | Existing hilal-markets-og.png and self-hosted faces, quantitative tables with native HTML |
| Responsive behavior | Existing public and System Brain stylesheets, no new breakpoints |


## Operator guide

This is a staging candidate. The original checkout was read-only. The implementation is in a separate copy of the active source tree. Apply the patch only to the same baseline after checking for local changes. Keep the existing working tree and its uncommitted changes.

Latest local verification after the Telegram changes covered the editorial workflow and
the existing Telegram webhook and account-link suites. The combined adjacent run passed
99 checks. A later focused editorial run passed 27 checks, including the custom interval
and stale-button checks. The repository release-invariant script passed using the original Git
index as a read-only reference. Ruff passed for the changed Python files. These runs
overlap and do not establish live deployment behavior. The public website returned
HTTP 404 for `/blog` during this check. Chromium is optional for this delivery at the
owner's direction. Visual comparisons remain unverified.

A later regression run passed 1,026 checks across editorial, Telegram, public navigation,
Passports, System Brain and adjacent invariants with zero failures, errors or skips.
Mypy passed across 403 application source files. A separate local mock verified the
editorial source reader's shared provider pool slot. PostgreSQL execution and concurrent
reservation behavior remain unverified. See evidence/junit-final.xml.

The host operator reported healthy API, worker, scheduler, PostgreSQL, Redis and Caddy
containers. The running database is at b7e2d4c9a1f3. `git apply --check` completed
without an error. This establishes that the patch matches the current live source and
that the database is at the migration's parent. It does not show the migration running
on PostgreSQL or the new application image serving traffic.

The host reported 3.3 GB free on the filesystem shared by the code and Docker. The
repository build guard requires at least 5 GB. Image inventory is needed to choose
specific unused images for cleanup. No volume pruning or database deletion is needed.

Host access commands for the owner to run without exposing environment secrets

```bash
cd /opt/hilalmarkets
docker compose --env-file .env.production -f docker-compose.prod.yml ps
docker compose --env-file .env.production -f docker-compose.prod.yml exec -T api alembic current
git apply --check /root/hilal-editorial/editorial.patch
```

The first two commands establish the live service and migration state. The third checks
whether the package still applies to the deployment checkout. The AI integration must
remain disabled until the account entitlement, provider workload terms and hard spend
limits are confirmed. The existing public blog can run without an AI provider.

Host build sequence once the final patch and checks are accepted

```bash
cd /opt/hilalmarkets
df -h /opt/hilalmarkets /var/lib/docker
docker system df
umask 077
mkdir -p /root/hilal-editorial/backups
stamp=$(date -u +%Y%m%dT%H%M%SZ)
docker compose --env-file .env.production -f docker-compose.prod.yml exec -T db sh -c 'PGPASSWORD="$POSTGRES_PASSWORD" pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "/root/hilal-editorial/backups/pre-editorial-${stamp}.dump"
test -s "/root/hilal-editorial/backups/pre-editorial-${stamp}.dump"
git apply --check /root/hilal-editorial/editorial.patch
git apply /root/hilal-editorial/editorial.patch
docker compose --env-file .env.production -f docker-compose.prod.yml build api worker scheduler
docker compose --env-file .env.production -f docker-compose.prod.yml run --rm --no-deps api alembic heads
```

The build leaves the current containers running. Review its output and inspect the new
image before migrating or restarting services. The repository's `deploy/deploy.sh`
pulls from Git and stops services before migration, so it is unsuitable for this
uncommitted patch. If the build fails, restore the source with `git apply -R
/root/hilal-editorial/editorial.patch`. Keep the database dump until the release is
fully verified. A later production activation needs an explicit migration, service
restart, authenticated Content Studio check, public route smoke check and rollback
decision.

The migration adds 14 editorial tables. It seeds the five planning categories and one settings row. The database tracks the working idea, latest draft and public revision separately. Source snapshots, paragraph references, approval records and audit events retain the decision history. A row lock on the settings record serializes budget reservation and publication. Run PostgreSQL concurrency tests before enabling the worker. The initial migration contains its own frozen table definitions.

Staging steps

1. Check the patch with `git apply --check editorial.patch`. Inspect the file list in evidence/files.txt. Apply the patch in a clean staging copy.
2. Build the landing project with Node 22 and its pinned pnpm dependencies. Run `pnpm typecheck` and `pnpm build` inside Hilal-Markets-Website. Copy the produced landing.js and landing.css from dist/assets into src/ai_market_monitor/static/landing/assets. The included JS was built by Vite. Verify the four runtime font files and refresh the existing public snapshots.
3. Back up the staging DB. Confirm the parent revision b7e2d4c9a1f3. Run `PYTHONPATH=src alembic upgrade ed2026122801`. Run the focused and adjacent tests. Use an isolated staging PostgreSQL and Redis for worker and lock tests.
4. Start the existing API, Celery worker and Beat with the same configuration. The editorial tick runs every minute. A missing migration blocks the studio. The public reader uses no inference provider. Keep all switches off until checks pass.
5. Sign in as an administrator through the existing System Brain access path. Open /dashboard/system-brain/content-studio. Use the source library to load public Passports or register an approved source. External publisher hosts require an operator allowlist. Use the provided JSON form to create a brief with source IDs. Admins can approve a selected idea or a batch, then prepare research.
6. Only after verifying an eligible provider and the spending cap, enable the AI switch. Request writing or submit a manual draft and request independent review. Inspect the private preview, evidence, changes and findings. Review the current revision before approving it. For scheduled publication use an ISO timestamp with an explicit UTC offset at an enabled local hour. Default slots are 11 and 16 in Africa/Cairo, with 21 available when target is three. Publication and scheduling require independent enablement. Archive to withdraw.
7. For suspected bad evidence pause publication and archive affected articles. Refresh the source, reopen the idea for update, prepare research and review a new version. A fresh approval is required. Check the audit and usage rows before retrying interrupted calls. The worker does not automatically retry uncertain requests.

Server-only configuration example

```dotenv
EDITORIAL_SOURCE_HOSTS=
EDITORIAL_GO_READ_KEY=
EDITORIAL_API_BASE=
EDITORIAL_API_KEY=
EDITORIAL_CAPPED_API=
EDITORIAL_ADMIN_CHAT_ID=
```

The operator must supply exact approved HTTPS hosts separated by commas. Enforce public address resolution and egress filtering at the network layer. Publisher read limits are 2 MB, a 30-second outer timeout and no redirects. The fetcher accepts UTF-8 text and HTML and checks robots.txt. Only verified excerpts enter the research package. Keep source documents and model outputs out of logs.

Telegram editorial controls use the existing bot webhook. Configure
`EDITORIAL_ADMIN_CHAT_ID` to the owner's numeric private chat ID. The owner must link
that Telegram conversation to an active application ADMIN account. `/editorial`
opens the controls. The flow toggle stops discovery, generation, scheduled publication
and editorial reminders. The AI, scheduling and publication switches remain separate
in Content Studio, so switching the flow on cannot activate an unverified provider or
authorize publication. The interval menu offers the default 07:00, 13:00 and 18:00
Africa/Cairo schedule or a 4, 6, 8, 12 or 24 hour interval starting at 07:00.
Idea and article buttons queue regeneration or accept an English or Egyptian Arabic
edit instruction in the private chat. A new idea version requires a fresh idea approval.
Queued idea regeneration clears any scheduled publication authorization. Telegram idea
approval is recorded against the current version and linked ADMIN identity. Final
article approval remains in Content Studio with the public renderer preview. Telegram
can reject an unpublished draft and provides the private review link.

The initial template uses a shared brand image. Market charts use closed contiguous daily candles for verified spot pairs. The chart and table come from the same series. Price and screening statements belong in the deterministic components. Free prose blocks numerals, common promotional phrases, status terms and direct recommendations. An editor must still verify claims, context and attribution. Model review cannot establish truth by itself.

The compatible provider requires a separately approved HTTPS endpoint with hard account limits, a dedicated editorial key and explicit `EDITORIAL_CAPPED_API=verified`. The catalog must expose data records with id, included, json, max_input, max_output, input_millionths and output_millionths. The usage response must contain rolling, weekly and monthly meters with status, percent and resetsAt. Completion usage must include allowance_millionths in integer millionths of monthly capacity. Confirm token pricing and the full upper bound, including reasoning, before setting the flag. This is a custom adapter contract. Standard OpenAI-compatible endpoints may lack these fields.

The policy uses the provider clock, a 10% editorial ceiling, a conservative 80% account guard and a remaining-days pace. The guard adds local ledger usage to reported consumption and can double-count. No real usage projection has been validated. A reserved or uncertain row stops new calls during that cycle. Resolve it only against authoritative provider records under a database transaction with an audit trail. The application lacks an automated reconciliation workflow. Premium and auxiliary assignments need additional integration. Do not approve a provider with overage billing.

OpenCode Go is read-only here. Its documented client guidance covers coding agents and specific decision and embedding uses. Unattended editorial generation remains unconfirmed. The optional key is for the catalog and meters only. The Go adapter uses no conversation header. The compatible adapter rejects the Go hostname. No live credentials, requests or billing actions were used in testing.

Official documentation reviewed

- [OpenCode Go](https://opencode.ai/docs/console/go/)
- [Model catalog](https://opencode.ai/docs/console/api/models/)
- [Inference API](https://opencode.ai/docs/console/api/inference/)
- [Web search](https://opencode.ai/docs/console/websearch/)
- [Terms of service](https://opencode.ai/legal/terms-of-service)

Emergency controls

The settings row defaults to disabled AI, publication, scheduling, notifications, paid services and social drafts. The shared feature service accepts editorial_ai, editorial_publication, editorial_scheduling, editorial_notifications and editorial_social in the existing disabled-feature setting. Stop in-flight tasks through the approved operator workflow. Existing leases can still be active until their bounded operation ends. The social action creates private text drafts only. Notifications require the existing Telegram bot configuration and a private admin chat ID.

Rollback

Pause generation, delivery, publication and scheduling. Drain editorial jobs and preserve
the editorial tables and audit exports. Back up PostgreSQL before a downgrade. The old
image cannot start against the new Alembic revision because it does not contain this
migration. While the editorial image is still available, run `alembic downgrade
b7e2d4c9a1f3` only after explicit approval to remove editorial data. The downgrade drops
all editorial tables. Then restore the earlier application and landing bundle together,
refresh public snapshots and check home, Markets, Passports, System Brain and sitemap.

## Requirement status

The following table covers the requested scope. IMPLEMENTED identifies a working source path. TESTED identifies local evidence. BLOCKED identifies missing authorization or environment access. NOT VERIFIED identifies untested live behavior. Partial requirements list their outstanding work. There are no LIVE VERIFIED integrations.

| Requirement | Status and remaining work |
| --- | --- |
| 1 Product | IMPLEMENTED and TESTED for the two approvals. The target production rate, quality, workload and organic traffic remain NOT VERIFIED. |
| 2 Inspection | Reviewed the current source, local Notion export, project instructions and governance material. The original workspace is read-only. |
| 3 Design | IMPLEMENTED with shared templates, site chrome and existing classes. BLOCKED for screenshots, computed styles, mobile overflow and visual signoff. |
| 4 Navigation | IMPLEMENTED in React, Jinja and server config. TESTED for public paths, slug redirects and sitemap. Browser activation and width behavior are NOT VERIFIED. |
| 5 Homepage | IMPLEMENTED and TESTED for category pages, search, latest, featured and empty states. Measured popular items require five recorded visits. Newsletter integration, error handling and browser checks remain open. |
| 6 Categories | IMPLEMENTED five categories and target weights. A 30-day published and pipeline mix is supplied during commissioning as guidance. Enforcement of quality and final allocation remains editorial. |
| 7 Models | IMPLEMENTED settings for the requested model IDs, writer and independent critic. The four IDs were verified in the public Go catalog on 28 Dec 2026. Flash processing, premium selection and account entitlements remain open. |
| 8 Provider | BLOCKED for Go editorial inference. IMPLEMENTED read-only Go and a separate capped compatible endpoint. Offline tests use deterministic fixtures. No live entitlement or inference verification. |
| 9 Budget | IMPLEMENTED reservations, settlement, three account windows, monthly capacity, daily pacing and alerts. TESTED offline. PostgreSQL concurrency, per-window normalization, other-workload attribution, reconciliation UI and workload forecasting remain open. |
| 10 Efficiency | IMPLEMENTED structured output, reusable evidence, request limits, targeted edits and two bounded corrections. Full token planning, caching across runs and measured tuning remain open. |
| 11 Discovery | IMPLEMENTED default three discovery windows, configurable interval, first-party Passport import, approved source register, batch commissioning, rolling category context and duplicate checks. External feeds, Search Console, trends, question aggregation and automatic daily ranking need more work. |
| 12 Originality | IMPLEMENTED multi-angle briefs, comparisons, counterarguments and invalidation fields. Originality, generic topic rejection and competitor research remain dependent on human judgment. |
| 13 Ideas | IMPLEMENTED and TESTED exact-version approval, rejection, deferral, editing, batch approval and prompted idea regeneration. Estimated subscription consumption per idea remains open. |
| 14 Research | IMPLEMENTED source snapshots, excerpt verification, expiration, paragraph citations and disputed-source requirements. TESTED missing evidence and source changes. Claim-level semantic verification, PDF extraction and live source checks remain open. |
| 15 Writing | IMPLEMENTED English structured prose, citations, headings and restrained wording controls. Live quality, genre-specific structures and language compliance are NOT VERIFIED. |
| 16 Screening | IMPLEMENTED and TESTED current Passport lookup, identity, methodology, dates, usage and hold checks. Published claims are withheld when a dependency fails. Full comparison of all authorities and historical safety warnings remain open. |
| 17 Markets | IMPLEMENTED and TESTED daily closes, returns, sample volatility and a chart/table from the same series. Live markets, correlations, capitalization, event windows and scenario analysis remain open. |
| 18 Media | IMPLEMENTED shared 1200 × 630 image and accessible price charts. Custom covers, media library, responsive image variants and social compositions remain open. |
| 19 Links | IMPLEMENTED contextual links from asset identity, methodology and existing article keywords. Reverse linking proposals, broken-link monitoring and broader entity matching remain open. |
| 20 SEO | IMPLEMENTED and TESTED canonical routes, BlogPosting, breadcrumb and sitemap integration, dates and disclosure. Keyword overlap checks are basic. Search decay and rich-result validation remain open. |
| 21 Review | IMPLEMENTED structured independent review, deterministic checks and two correction rounds. TESTED offline. A clean critic result cannot guarantee factual accuracy. Live adversarial review remains NOT VERIFIED. |
| 22 Final approval | IMPLEMENTED and TESTED private preview, manual editing, article and idea prompts, regeneration, version history, line-level comparison, restoration and bound publication. Arabic support tested using a fixture. Dedicated headline, summary, graphic and section controls remain open. |
| 23 Studio | IMPLEMENTED and TESTED existing admin access, CSRF, inbox, filtering, settings, log and review pages. The editor uses JSON forms. Calendar, media management, mobile usability and administrator time remain open. |
| 24 Scheduling | IMPLEMENTED Beat tick, timezone slots, duplicate prevention, target limit, master flow pause and configurable idea interval. TESTED simulated due times and pause. Running Celery, DST, concurrent workers and recovery from actual outages are NOT VERIFIED. |
| 25 Maintenance | IMPLEMENTED rechecks of current Passports and expiration, with update status and public suppression. Full link checks, external source refresh, automatic correction proposals and historical warnings remain open. |
| 26 Telegram | IMPLEMENTED private reminders, idea digest, admin-only controls, flow switch, idea interval, idea approval/rejection, draft rejection, regeneration and edit prompts. TESTED with a fake adapter and the existing webhook receipt path. Live delivery is NOT VERIFIED. Final publication still requires Content Studio approval. |
| 27 Derivatives | IMPLEMENTED seven private text formats using existing copy. No external posting. Separate distribution approvals and model-based transformation remain open. |
| 28 Feedback | IMPLEMENTED explicit preference settings and audited changes. Automated feedback mining and suggested policy updates remain open. |
| 29 Analytics | IMPLEMENTED existing visit measurement and usage ledger. Search Console, conversion attribution, engagement and editorial performance analysis remain open. |
| 30 Languages | English only. Language and original-article fields exist. Translation review, invalidation and hreflang are future work. |
| 31 Data | IMPLEMENTED and TESTED reversible SQLite migration and existing SQLAlchemy, FastAPI and Celery integration. PostgreSQL and Redis integration remains NOT VERIFIED. |
| 32 Security | IMPLEMENTED admin guards, CSRF, existing admin rate limits, private no-store rendering, escaped structured content, publisher restrictions and emergency controls. Production egress, access isolation and concurrent approvals need validation. |
| 33 Evaluation | IMPLEMENTED and TESTED blind import, disqualification, weighted scoring and reveal. Ten prompt topics cover all five categories. Live evaluation, measured token comparison and complete source packages remain open. |
| 34 Acceptance | TESTED isolated workflows and adjacent suites. Visual screenshots were not captured because the local browser could not start. The owner waived Chromium as a mandatory condition. Real database concurrency and live route behavior remain NOT VERIFIED. |
| 35 Delivery | Source patch, ZIP, migration, test commands, file inventory, operator guide and rollback are included. Production deployment remains blocked by incomplete features and verification. |

## Verification

Run the commands from the writable copy with the project virtual environment. Use the source checkout on PYTHONPATH. The provided sandbox runner bounds idle selector waits and runs SQLite's queued operations synchronously in the test process. It leaves product code and existing test assertions intact. The original runner stalled on a minimal aiosqlite call. These results do not validate cross-thread execution, production transactions or concurrent spending.


- TESTED 937 combined checks, including the first 13 editorial tests. Zero failures, errors or skips. This run began before the last snapshot, worker recovery and HTML fallback changes.
- TESTED 18 editorial tests after those changes. Zero failures, errors or skips.
- TESTED TypeScript, Vite, Ruff for the new modules and Alembic head resolution.
- BLOCKED Chromium startup. The browser denied a socket operation before loading a page. Installed Chrome failed on a socket option. No screenshots or computed-style comparison were produced. See evidence/browser.log and evidence/browser.py. The harness routes only to the isolated ASGI test client and aborts external requests. Run it at 320, 390, 768, 1024 and 1440 pixels in a browser-enabled environment. Compare desktop and mobile nav width, typography, overflow, cards, footer, controls and preview before release.
- NOT VERIFIED Real PostgreSQL, Redis, live inference, market feeds, Telegram, account subscription limits or production browser behavior.

The combined run and the final editorial run overlap. See evidence/junit.xml and evidence/editorial.xml for the precise cases. The source manifest is evidence/files.txt. Existing public navigation order in the Jinja shell now matches the React sequence and retains Help Center. Public pages use the existing React shell with a server-rendered Jinja fallback when the snapshot is missing.

### Commands

```bash
PYTHONPATH=src:. python -m alembic heads
PYTHONPATH=src:. python -u evidence/runner.py pytest -q -p no:randomly --tb=short tests/integration/test_editorial.py --junitxml=evidence/editorial.xml
PYTHONPATH=src:. python -u evidence/runner.py pytest -q -p no:randomly --tb=short tests/integration/test_editorial.py tests/unit/test_invariant_feature_control.py tests/integration/test_public_market_screener.py tests/integration/test_public_passports.py tests/unit/test_invariant_public_waitlist_surface.py tests/integration/test_system_brain_stats_and_bulk.py tests/integration/test_public_page_snapshots.py tests/unit/test_invariant_database_identifiers.py tests/integration/test_hilal_public_site.py tests/unit/test_invariant_passport_headline.py tests/unit/test_invariant_passport_address.py tests/integration/test_passport_report_gate.py --junitxml=evidence/junit.xml
ruff check src/ai_market_monitor/editorial tests/integration/test_editorial.py alembic/versions/ed2026122801_editorial.py
node Hilal-Markets-Website/node_modules/typescript/bin/tsc --noEmit -p Hilal-Markets-Website
node node_modules/vite/bin/vite.js build
PYTHONPATH=src:. python -u evidence/runner.py evidence/browser.py reference
PYTHONPATH=src:. python -u evidence/runner.py evidence/browser.py
```

The Vite build ran inside Hilal-Markets-Website. The cached Linux native bindings were copied into the isolated node_modules. Capture references on the unmodified baseline first. Use a standard test runner on staging for release checks.
