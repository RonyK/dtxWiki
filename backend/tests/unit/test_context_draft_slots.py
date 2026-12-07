from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

from backend.context_versions.domain import VersionNode
from backend.context_versions.history import HistoryGraph
from backend.services import (
    context_draft_workflow,
    context_drafts,
    document_references,
    temporal_read,
)
from backend.services.context_draft_workflow import DraftMergePreview, plan_bring_in
from backend.services.context_drafts import ContextDraftSlots


def test_draft_defaults_and_bring_in_follow_direct_parent_keys(monkeypatch):
    workspace_id = uuid4()
    a, b, c, t, x, f, d, overlap, root_draft = (uuid4() for _ in range(9))
    page = SimpleNamespace(id=uuid4(), current_published_version_id=t)
    parents = {
        a: [],
        b: [a],
        c: [b],
        t: [c],
        x: [c],
        f: [c, b],
        d: [t],
        overlap: [c],
        root_draft: [],
    }
    history = HistoryGraph(
        VersionNode(workspace_id, page.id, key, tuple(edges))
        for key, edges in parents.items()
    )
    draft_ids = [f, d, overlap, root_draft]
    rows = {
        key: SimpleNamespace(
            id=key,
            version_status="draft" if key in draft_ids else "closed",
            commit_oid=None if key in draft_ids else str(key),
            editing_revision=1,
        )
        for key in parents
    }
    slots = ContextDraftSlots(parents, draft_ids)
    assert slots.default_draft_of(None) == root_draft
    assert slots.default_draft_of(b) == slots.default_draft_of(c) == f
    assert slots.default_draft_of(t) == d
    assert slots.default_draft_of(a) is None
    assert slots.is_ancestor(a, f)

    def preview(version, target):
        return DraftMergePreview(
            version,
            1,
            t,
            tuple(parents[version]),
            "automatic_merge",
            None,
            None,
            None,
            target_version_id=target,
        )

    combine = Mock(return_value=(preview(f, t), (t, f)))
    monkeypatch.setattr(context_drafts, "load_draft_slots", lambda *_: slots)
    monkeypatch.setattr(
        context_draft_workflow, "history_for", lambda *_: (history, rows)
    )
    monkeypatch.setattr(context_draft_workflow, "_combined_preview", combine)
    monkeypatch.setattr(
        context_draft_workflow,
        "preview_merge",
        lambda _session, _page, version, *, commit_version_id, **_: preview(
            version.id, commit_version_id
        ),
    )
    monkeypatch.setattr(
        context_draft_workflow, "_bring_in_review_state", lambda *_, **__: ((), (), [])
    )
    monkeypatch.setattr(document_references, "document_references_hash", lambda *_: "")
    monkeypatch.setattr(temporal_read, "publish_timeline", lambda *_: [])

    def plan(source, target):
        return plan_bring_in(
            None,
            page,
            rows[source],
            basis=rows[source],
            commit_version_id=target,
            prepare=None,
        )

    # Start at immutable C with a default for each of C and T.
    brought = plan(c, t)
    assert brought.mode == "combine"
    assert brought.destination is rows[d]
    assert brought.source_to_close is rows[f]
    assert brought.parents == (t, f)
    assert combine.call_args.args[2:5] == (rows[f], rows[d], t)

    # A newer draft now wins the pre-existing overlap on C. That overlap
    # has no effect when F adds the unoccupied key X.
    slots = ContextDraftSlots(parents, [overlap, d, f, root_draft])
    assert slots.default_draft_of(c) == overlap
    assert slots.default_draft_of(b) == f
    in_place = plan(f, x)
    assert in_place.mode == "bring_in"
    assert in_place.destination is rows[f]
    assert in_place.source_to_close is None
    assert in_place.parents == (c, x)
    assert combine.call_count == 1
