from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy import select

from ai_market_monitor.db.models import (
    ReviewCase,
    ReviewDecision,
    TelegramNotificationAttempt,
    User,
)
from ai_market_monitor.services.sharia_governance import OPEN_REMINDER_STATES
from scripts import delete_pending_system_brain_cases as cleanup


@pytest.mark.asyncio
async def test_cleanup_removes_only_unfinished_undecided_cases_and_cancels_unsent_notifications(
    test_context, monkeypatch
):
    factory = test_context["session_factory"]
    monkeypatch.setattr(cleanup, "SessionFactory", factory)
    stamp = datetime.now(UTC)
    async with factory() as s:
        admin = User(locale="en", timezone="UTC")
        s.add(admin)
        await s.flush()

        def case(state, **extra):
            key = str(uuid4())
            return ReviewCase(
                case_reference=key,
                idempotency_key=key,
                title="Synthetic test case",
                case_type="new_asset",
                state=state,
                human_review_reason="Test fixture",
                **extra,
            )

        pending = [case(state) for state in sorted(OPEN_REMINDER_STATES)]
        decided = case("ready_for_review")
        published = case("ready_for_review", publication_state="published")
        done = case("draft", done_at=stamp)
        completed = case("approved", done_at=stamp)
        kept = [decided, published, done, completed]
        s.add_all([*pending, *kept])
        await s.flush()
        s.add(
            ReviewDecision(
                review_case_id=decided.id,
                admin_user_id=admin.id,
                decision="approved",
                reason="Retain recorded history",
                evidence_snapshot_ids=[],
                decision_version=1,
                created_at=stamp,
            )
        )
        # Use the retained case so cancellation can be checked after the deletion.
        for status in ("pending", "retryable", "sent"):
            s.add(
                TelegramNotificationAttempt(
                    review_case_id=decided.id,
                    notification_type="review_reminder",
                    idempotency_key=status,
                    chat_id="synthetic",
                    status=status,
                    next_retry_at=stamp if status != "sent" else None,
                    created_at=stamp,
                )
            )
        await s.commit()
        expected_kept = {item.id for item in kept}

    preview = await cleanup.remove_pending_cases(execute=False)
    assert preview["removed"] == 0 and preview["safe_to_delete"] == len(pending)
    assert preview["notifications_to_cancel"] == 2 and preview["notifications_cancelled"] == 0
    result = await cleanup.remove_pending_cases(execute=True)
    assert result["removed"] == len(pending) and result["notifications_cancelled"] == 2
    assert result["protected_by_decision_or_publication"] == 2
    assert result["closed_with_history_kept"] == 2 and result["pending_after"] == 0
    async with factory() as s:
        assert set((await s.scalars(select(ReviewCase.id))).all()) == expected_kept
        assert len((await s.scalars(select(ReviewDecision))).all()) == 1
        for ident in (decided.id, published.id):
            preserved = await s.get(ReviewCase, ident)
            assert preserved.state == "superseded" and preserved.done_at is not None
        attempts = (await s.scalars(select(TelegramNotificationAttempt))).all()
        assert {a.idempotency_key: a.status for a in attempts} == {
            "pending": "cancelled",
            "retryable": "cancelled",
            "sent": "sent",
        }
        assert all(a.next_retry_at is None for a in attempts)
    again = await cleanup.remove_pending_cases(execute=True)
    assert again["removed"] == 0 and again["notifications_cancelled"] == 0
