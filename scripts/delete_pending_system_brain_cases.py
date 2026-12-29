"""Remove unpublished, undecided System Brain cases after automatic coin jobs stop.

Run without arguments to inspect counts. Pass --execute to commit the deletion.
Cases with a recorded human decision or publication are left for manual review so
their decision history cannot be destroyed by a queue cleanup.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import UTC, datetime

from sqlalchemy import delete, func, select, text, update

from ai_market_monitor.core.database import SessionFactory
from ai_market_monitor.db.models import ReviewCase, ReviewDecision, TelegramNotificationAttempt
from ai_market_monitor.services.sharia_governance import OPEN_REMINDER_STATES


async def remove_pending_cases(*, execute: bool) -> dict[str, int | bool]:
    open_case = ReviewCase.state.in_(OPEN_REMINDER_STATES) & ReviewCase.done_at.is_(None)
    no_decision = ~select(ReviewDecision.id).where(
        ReviewDecision.review_case_id == ReviewCase.id
    ).exists()
    deletable = (
        open_case & (ReviewCase.publication_state == "unpublished")
        & ReviewCase.done_at.is_(None) & no_decision
    )

    async with SessionFactory() as session, session.begin():
        if execute and session.bind is not None and session.bind.dialect.name == "postgresql":
            await session.execute(text("SET LOCAL lock_timeout = '15s'"))
            await session.execute(text(
                "LOCK TABLE sharia_review_cases, sharia_review_decisions "
                "IN SHARE ROW EXCLUSIVE MODE"
            ))
        pending_before = await session.scalar(
            select(func.count()).select_from(ReviewCase).where(open_case)
        )
        safe_to_delete = await session.scalar(
            select(func.count()).select_from(ReviewCase).where(deletable)
        )
        queued_notification = TelegramNotificationAttempt.status.in_({"pending", "retryable"})
        notifications_before = await session.scalar(
            select(func.count()).select_from(TelegramNotificationAttempt).where(queued_notification)
        )
        removed = 0
        if execute:
            await session.execute(
                update(TelegramNotificationAttempt).where(queued_notification).values(
                    status="cancelled", next_retry_at=None,
                    last_error_code="coin_automation_stopped",
                )
            )
            await session.execute(
                update(ReviewCase).where(open_case).values(next_reminder_at=None)
            )
            # A pending case with a decision/publication belongs to history. Close
            # its queue entry instead of deleting the retained decision record.
            await session.execute(
                update(ReviewCase).where(open_case & ~deletable).values(
                    state="superseded", done_at=datetime.now(UTC)
                )
            )
            removed = len(
                (
                    await session.scalars(
                        delete(ReviewCase).where(deletable).returning(ReviewCase.id)
                    )
                ).all()
            )
        pending_after = await session.scalar(
            select(func.count()).select_from(ReviewCase).where(open_case)
        )
        return {
            "executed": execute,
            "pending_before": pending_before or 0,
            "pending_after": pending_after or 0,
            "safe_to_delete": safe_to_delete or 0,
            "removed": removed,
            "closed_with_history_kept": (
                (pending_before or 0) - (safe_to_delete or 0) if execute else 0
            ),
            "notifications_to_cancel": notifications_before or 0,
            "notifications_cancelled": (notifications_before or 0) if execute else 0,
            "protected_by_decision_or_publication": (pending_before or 0)
            - (safe_to_delete or 0),
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="Commit deletion")
    args = parser.parse_args()
    print(json.dumps(asyncio.run(remove_pending_cases(execute=args.execute)), sort_keys=True))


if __name__ == "__main__":
    main()
