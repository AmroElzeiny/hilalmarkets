"""Emergency Celery entrypoint for an existing image, before the release is merged.

Mount this file at /app/coin_automation_off.py and select coin_automation_off.app.
Only automatic coin research/review jobs are disabled. Customer monitors and their
delivery queues continue using the existing application and persistent volumes.
"""

from ai_market_monitor.worker import app

STOPPED = {
    "ai_market_monitor.send_compliance_digests",
    "ai_market_monitor.process_sc_malaysia_imports",
    "ai_market_monitor.process_sharia_authority_imports",
    "ai_market_monitor.resolve_official_sources",
    "ai_market_monitor.recheck_official_sources_for_open_cases",
    "ai_market_monitor.send_sharia_review_reminders",
    "ai_market_monitor.retry_sharia_admin_telegram",
    "ai_market_monitor.monitor_published_sharia_sources",
    "ai_market_monitor.research_unscreened_coins",
    "ai_market_monitor.screen_researched_coins",
}


def stopped(*args, **kwargs):
    return {"status": "disabled", "disabled": True, "reason": "coin_automation_stopped"}


for name in STOPPED:
    if name in app.tasks:
        app.tasks[name].run = stopped

app.conf.beat_schedule = {
    key: entry for key, entry in app.conf.beat_schedule.items() if entry["task"] not in STOPPED
}
