"""Remove unpublished, undecided System Brain cases after automatic coin jobs stop.

Run without arguments to inspect counts. Pass --execute to commit the deletion.
Cases with a recorded human decision or publication are left for manual review so
their decision history cannot be destroyed by a queue cleanup.
"""

from __future__ import annotations

import argparse
import asyncio
import json

from sqlalchemy import delete, func, select

from ai_market_monitor.core.database import SessionFactory
from ai_market_monitor.db.models import ReviewCase, ReviewDecision
from ai_market_monitor.services.sharia_governance import OPEN_REMINDER_STATES


async def remove_pending_cases(*, execute: bool) -> dict[str, int | bool]:
    open_case = ReviewCase.state.in_(OPEN_REMINDER_STATES)
    no_decision = ~select(ReviewDecision.id).where(
        ReviewDecision.review_case_id == ReviewCase.id
    ).exists()
    deletable = open_case & (ReviewCase.publication_state == "unpublished") & no_decision

    async with SessionFactory() as session, session.begin():
        pending_before = await session.scalar(
            select(func.count()).select_from(ReviewCase).where(open_case)
        )
        safe_to_delete = await session.scalar(
            select(func.count()).select_from(ReviewCase).where(deletable)
        )
        removed = 0
        if execute:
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
