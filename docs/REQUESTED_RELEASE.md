# Requested release

This file is the current operator guide. The earlier `EDITORIAL.md` records the
development package and its wider roadmap; its old custom-provider deployment
instructions are superseded by this guide.

| Request | Implementation | Production evidence |
| --- | --- | --- |
| Stop automatic Shariah checks, new coin discovery and reminders | Removed schedules, disabled old task names, removed screening self-requeue, stopped coin compliance digests | The saved 2026-12-28 23:08 UTC operator check reports disabled jobs in API, worker and scheduler. A fresh runtime check still requires Docker access. |
| Clear pending System Brain cases and keep completed history | Transactional cleanup deletes unfinished undecided cases, closes pending entries with decisions/publications, cancels unsent notifications | Saved operator output: 567 pending before, 564 deleted, 3 closed with history kept, zero pending after. |
| Keep customer price and indicator monitors | Customer scanning and delivery schedules remain | Covered by worker schedule tests. |
| Publish reviewed website and Passport work | Included in PR #1 with the matching landing bundle | Awaiting the full release. |
| Telegram flow on/off | `/editorial`, linked active ADMIN only; private chat or configured admin group | Tested with synthetic Telegram updates. |
| Regenerate idea or text | Separate buttons; new versions need fresh approval | Tested with a fake model adapter. |
| Approve or deny | Idea approval/rejection; final Approve and publish / Reject draft; exact idea and draft version checks | Tested through the existing webhook and publication gates. |
| Change idea generation interval | Default Cairo times or every 4, 6, 8, 12 or 24 hours, including overnight | Tested with a fixed clock. |
| Edit with instructions | Edit idea/text buttons accept English or Arabic instructions; group prompts belong to the requesting admin | Tested with synthetic instructions. |
| Use the existing OpenCode Go account | Reuses `OPENCODE_GO_API_KEY`; live catalog, usage, Chat Completions and reported allowance contracts | Mock HTTP tests pass. Live account access needs the server preflight. |
| Chromium optional | Release build passes `INSTALL_CHROMIUM=false`; the blog has server-rendered HTML | Build and HTTP tests pass without a browser. Visual comparisons are unverified. |

No production deployment was performed by this session. The public `/blog` check
returned 404 on December 29. GitHub's check annotation says the account is locked
because of a billing issue. This is separate from application code.

## Deploy after the GitHub billing lock is resolved

The account owner must resolve the payment issue in GitHub Settings → Billing.
No terminal command can supply a replacement payment method on their behalf.

Run on the application server, in a shell with Docker access. If `gh auth status`
fails, run `gh auth login --web` first. Do not paste credentials into chat.

```bash
bash /root/hm-stop-coin-jobs/deploy/release-after-billing.sh /opt/hilalmarkets
```

This retries the current PR's failed checks, stops on any failing check, merges
only the reviewed head, waits for the main release gate, then deploys that exact
main commit. Until the checks pass, PR #1 stays open.

The deploy builds from an archived commit in `/root/hilalmarkets-releases/`.
It preserves the dirty `/opt/hilalmarkets` checkout, its environment file and Caddy
configuration. It checks the existing Compose project and PostgreSQL volume,
requires 5 GB of free space, takes a private database dump, migrates, clears any
remaining pending coin cases and restarts the application services. It never
purges the shared Redis queue or removes a volume. Customer jobs pause briefly
while the worker is replaced.

The Go preflight reads the four configured models and the account usage meters
without an inference call. If successful, the operator command enables editorial
generation, scheduling, notifications and publication eligibility. Every article
still requires the administrator's final approval. If preflight fails, editorial
is paused and the customer workers still start; the command exits unsuccessfully
so that the missing provider access remains visible.

Use the printed release Compose files for later service changes. Running the old
checkout's plain `docker compose up` can select an old image.

## Check the live release

The deploy runs this check automatically. Use the same Compose files printed by
the deploy if repeating it manually:

```bash
docker compose --env-file /opt/hilalmarkets/.env.production \
  --project-directory /opt/hilalmarkets -p hilalmarkets \
  -f /root/hilalmarkets-releases/COMMIT/docker-compose.prod.yml \
  -f /root/hilalmarkets-releases/COMMIT/release.compose.json \
  exec -T api python scripts/verify_requested_release.py
```

Replace `COMMIT` with the printed deployed commit and use the printed project
name if it differs. The check asserts zero pending cases and unsent coin review
messages, the absence of coin schedules, retention of customer schedules and a
working blog route. It prints configured AI model names and provider status,
without keys or other credentials.

## Telegram

Open the existing bot and link the private conversation to an active application
ADMIN account through the existing Connect flow. Send `/editorial` in the
configured administrator chat. If `EDITORIAL_ADMIN_CHAT_ID` is empty, the existing
`SHARIA_ADMIN_TELEGRAM_CHAT_ID` is used. A group member cannot use the controls
unless their own private bot conversation is linked to an active ADMIN account.

The controls provide flow on/off, idea interval, idea approval/rejection,
regeneration, prompted edits, article preview and final approval/rejection.
Reply to the bot's edit prompt when using a group with Telegram privacy mode.
`/editorial cancel` cancels your pending edit prompt.

Turning the flow off stops new discovery, model calls, publication and editorial
notifications. A request already accepted by the AI provider cannot be recalled;
its output cannot publish or update an idea after the pause. Turning editorial
on never turns coin review automation back on.

Idea approval advances the approved idea to research and writing on the next
worker tick. Final publication binds the exact reviewed revision and rechecks
its evidence. A stale button cannot approve a replacement draft.

## OpenCode Go

The default roles are GLM-5.3 for writing and edits, MiniMax M3 for independent
review, and GLM-5.3 Flash for idea proposals. Kimi K3.1 Pro is configured as the
premium option; it is not an automatic fallback. There is no separate API key.

The adapter follows the documented [model catalog](https://opencode.ai/docs/console/api/models/),
[usage meters](https://opencode.ai/docs/console/go/#usage), and
[inference accounting](https://opencode.ai/docs/console/api/inference/#cost).
Reservations include maximum output and conservative input estimates. Missing
metadata or uncertain usage blocks further calls. The editorial ceiling is at
most 10% of the smallest published plan allowance, with daily pacing and a
separate 80% account guard for each usage window. Larger plans can therefore
receive a smaller effective editorial share. Account-wide activity can change
between reads; keep Go's Use balance option off to prevent provider overage billing.
Unexpected balance-billed responses stop further generation and require usage
reconciliation; the application cannot reverse an already accepted provider charge.

For a provider access failure, the operator can repeat preflight and enablement
inside the deployed API image:

```bash
python scripts/commission_editorial.py
python scripts/commission_editorial.py --enable
```

## Immediate coin shutdown, if a fresh check finds it has been undone

```bash
bash /root/hm-stop-coin-jobs/deploy/stop-coin-automation-now.sh /opt/hilalmarkets
```

This applies only the shutdown to the current images without a full build. It
backs up the database, stops old in-flight coin work, cancels pending reminders,
cleans pending cases and restarts customer workers with a mounted shutdown
entrypoint. Keep its printed Compose override until the full release is deployed.

## Validation limits

The local database suites use the existing sandbox test harness, which executes
SQLite operations without a cross-thread hop. They verify application behavior,
not PostgreSQL concurrency. CI also upgrades the real PostgreSQL schema. Live
model entitlement, Telegram delivery, production migration and browser appearance
remain unverified until the operator runs the release and checks the bot.
