from datetime import UTC, datetime, timedelta
from uuid import uuid4

from backend.services.context_drafts import _slots_by_version
from backend.services.temporal_read import TimelineEvent


def test_draft_slots_follow_publication_order_across_all_parents():
    page_id = uuid4()
    root, legacy, legacy_head, a, discarded, merged, draft, m = (
        uuid4() for _ in range(8)
    )
    versions = {
        root: ("closed", 1),
        legacy: ("superseded_snapshot", 2),
        legacy_head: ("published_snapshot", 3),
        a: ("closed", 4),
        discarded: ("discarded", 5),
        merged: ("closed", 6),
        draft: ("draft", 7),
        m: ("superseded_snapshot", 8),
    }
    parents = {
        legacy: [root],
        legacy_head: [legacy],
        a: [legacy_head],
        discarded: [a],
        merged: [legacy],
        draft: [m, discarded],
        m: [legacy_head, merged],
    }
    start = datetime(2026, 1, 1, tzinfo=UTC)
    timeline = [
        TimelineEvent(
            page_id,
            version_id,
            operation,
            start + timedelta(seconds=order),
            uuid4(),
            None,
        )
        for order, (version_id, operation) in enumerate(
            [
                (m, "publish"),
                (legacy_head, "publish_revert"),
                (a, "publish"),
                (legacy_head, "publish_revert"),
                (legacy_head, "archive"),
                (legacy_head, "unarchive"),
            ]
        )
    ]

    slots = _slots_by_version(versions, parents, timeline)

    assert slots[draft] == a
    assert slots[m] == m
    assert slots[legacy_head] == legacy_head
    assert slots[root] is None
