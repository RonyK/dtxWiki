from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

from backend.domain.context_close_reasons import CLOSE_REASON_REJECTED
from backend.repositories.context_review_disposition import context_closed_reasons
from backend.utils.context_version_refs import context_version_ref


def test_closed_reasons_come_from_close_records_then_rejected_reviews():
    workspace_id = uuid4()

    def version():
        return SimpleNamespace(
            id=uuid4(), workspace_id=workspace_id, version_status="closed"
        )

    rejected, rejected_review, plain = version(), version(), version()
    session = Mock()
    session.execute.return_value = [
        (context_version_ref(rejected.id), CLOSE_REASON_REJECTED)
    ]
    reasons = context_closed_reasons(
        session,
        [rejected, rejected_review, plain],
        # Closed without a record (converted history, an undone approval):
        # only a rejected review gives a reason.
        dispositions={rejected_review.id: "rejected", plain.id: "approved"},
    )
    assert reasons == {
        rejected.id: "rejected",
        rejected_review.id: "rejected",
    }
