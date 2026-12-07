"""Shared projections of saved Context drafts; never changes editing state."""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from graphlib import TopologicalSorter
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, load_only

from backend.models.audit import AuditEvent
from backend.models.change import ChangeOperation
from backend.models.context import ContextPage, ContextPageVersion, ContextVersionParent
from backend.models.review import ReviewItem
from backend.policy.trust_boundaries import actor_can_read_drafts
from backend.repositories.context_visibility import PUBLISHED_CONTEXT_VERSION_STATUSES
from backend.repositories.workspace_scoped import (
    get_in_workspace,
    select_in_workspace,
)
from backend.schemas.context_drafts import (
    ContextDraftAuthor,
    ContextDraftInfo,
    ContextDraftReview,
    ContextDraftSummary,
    OpenDrafts,
)
from backend.services.context_review_disposition import (
    OPEN_CONTEXT_REVIEW_STATUSES,
    select_context_version_reviews,
)
from backend.services.context_version_refs import (
    context_version_ref,
    written_context_version_id,
)
from backend.services.list_pagination import keyset_utc_timestamp
from backend.services.read_errors import ReadNotFoundError, ReadValidationError
from backend.services.temporal_read import TimelineEvent, publish_timeline


def _reviews_for_versions(session, workspace_id, versions):
    by_ref = {context_version_ref(version.id): version.id for version in versions}
    if not by_ref:
        return {}
    query = select_context_version_reviews(
        workspace_id,
        {version.page_id for version in versions},
        conditions=(ChangeOperation.diff_ref.in_(by_ref),),
    )
    by_version = {}
    for diff_ref, review in session.execute(
        query.with_only_columns(ChangeOperation.diff_ref, ReviewItem)
    ):
        by_version.setdefault(by_ref[diff_ref], {})[review.id] = review
    return {
        version_id: list(reviews.values()) for version_id, reviews in by_version.items()
    }


def _review_info(reviews):
    if not reviews:
        return None
    review = max(
        reviews,
        key=lambda row: (
            row.status in OPEN_CONTEXT_REVIEW_STATUSES,
            row.created_at,
            str(row.id),
        ),
    )
    return ContextDraftReview(id=review.id, status=review.status)


def _topology(session, workspace_id, page_ids):
    """Read parent IDs for selected pages without hydrating history bodies."""
    parents = {
        version_id: (page_id, [parent_id] if parent_id else [])
        for version_id, page_id, parent_id in session.execute(
            select_in_workspace(
                ContextPageVersion,
                workspace_id=workspace_id,
                conditions=(
                    ContextPageVersion.page_id.in_(page_ids),
                    ContextPageVersion.version_status != "discarded",
                ),
            ).with_only_columns(
                ContextPageVersion.id,
                ContextPageVersion.page_id,
                ContextPageVersion.parent_version_id,
            )
        )
    }
    for version_id, parent_id in session.execute(
        select_in_workspace(
            ContextVersionParent,
            workspace_id=workspace_id,
            conditions=(ContextVersionParent.page_id.in_(page_ids),),
        )
        .with_only_columns(
            ContextVersionParent.version_id, ContextVersionParent.parent_version_id
        )
        .order_by(ContextVersionParent.version_id, ContextVersionParent.ordinal)
    ):
        if version_id in parents:
            parents[version_id][1].append(parent_id)
    return parents


def _behind(page, version_id, parents):
    if page.current_published_version_id is None:
        return False
    pending, seen, active = [(version_id, False)], set(), set()
    while pending:
        current, leaving = pending.pop()
        if leaving:
            active.remove(current)
            seen.add(current)
            continue
        if current == page.current_published_version_id:
            return False
        if current in active:
            return None
        if current in seen:
            continue
        row = parents.get(current)
        if row is None or row[0] != page.id:
            return None
        active.add(current)
        pending.append((current, True))
        pending.extend((parent, False) for parent in row[1])

    return True


def _last_savers(session, workspace_id, versions):
    """Resolve opaque system/MCP principal IDs from existing save audit rows."""
    wanted = [version for version in versions if version.actor_id is None]
    if not wanted:
        return {}
    version_id = AuditEvent.payload["version_id"].as_string()
    events = (
        select(
            version_id.label("version_id"),
            AuditEvent.actor_kind,
            AuditEvent.actor_id,
            func.row_number()
            .over(
                partition_by=version_id,
                order_by=(
                    AuditEvent.payload["editing_revision"]
                    .as_integer()
                    .desc()
                    .nulls_last(),
                    AuditEvent.created_at.desc(),
                    AuditEvent.id.desc(),
                ),
            )
            .label("ordinal"),
        )
        .where(
            AuditEvent.workspace_id == workspace_id,
            AuditEvent.target_kind == "context_page",
            AuditEvent.target_id.in_({version.page_id for version in wanted}),
            AuditEvent.action == "context_page.draft.save",
            version_id.in_([str(version.id) for version in wanted]),
        )
        .subquery()
    )
    return {
        UUID(version_id): (kind, actor_id)
        for version_id, kind, actor_id in session.execute(
            select(events.c.version_id, events.c.actor_kind, events.c.actor_id).where(
                events.c.ordinal == 1
            )
        )
    }


def project_context_drafts(session, pages, versions, actor, *, review_states=None):
    """Batch selected draft facts, parents and last-saver identities."""
    if not actor_can_read_drafts(actor):
        return {}
    by_page = {page.id: page for page in pages}
    drafts = [
        version
        for version in versions
        if version.version_status == "draft" and version.page_id in by_page
    ]
    result = {}
    for start in range(0, len(drafts), 350):
        selected = drafts[start : start + 350]
        workspace_id = selected[0].workspace_id
        reviews = (
            _reviews_for_versions(session, workspace_id, selected)
            if review_states is None
            else {}
        )
        parents = _topology(
            session, workspace_id, {version.page_id for version in selected}
        )
        savers = _last_savers(session, workspace_id, selected)
        for version in selected:
            page = by_page[version.page_id]
            kind, actor_id = (
                (version.actor_type, str(version.actor_id))
                if version.actor_id
                else savers.get(
                    version.id,
                    (version.created_by_actor_kind, version.created_by_actor_id),
                )
            )
            result[version.id] = ContextDraftInfo(
                author=ContextDraftAuthor(
                    actor_kind=kind,
                    actor_id=actor_id,
                    display_name=version.actor_display_name,
                ),
                parent_version_ids=list(parents.get(version.id, (None, []))[1]),
                last_saved_at=version.last_saved_at,
                is_editing=review_states[version.id][0]
                if review_states is not None
                else not any(
                    review.status in OPEN_CONTEXT_REVIEW_STATUSES
                    for review in reviews.get(version.id, [])
                ),
                review=review_states[version.id][1]
                if review_states is not None
                else _review_info(reviews.get(version.id, [])),
                is_behind=_behind(page, version.id, parents),
            )
    return result


def context_draft_review_states(session, workspace_id, versions):
    """Read only the review facts required to order candidate draft versions."""
    result = {}
    drafts = [version for version in versions if version.version_status == "draft"]
    for start in range(0, len(drafts), 350):
        selected = drafts[start : start + 350]
        reviews = _reviews_for_versions(session, workspace_id, selected)
        result.update(
            (
                version.id,
                (
                    not any(
                        review.status in OPEN_CONTEXT_REVIEW_STATUSES
                        for review in reviews.get(version.id, [])
                    ),
                    _review_info(reviews.get(version.id, [])),
                ),
            )
            for version in selected
        )
    return result


def project_context_draft(session, page, version, actor):
    """Facts about one explicitly selected draft."""
    if version is None:
        return None
    return project_context_drafts(session, [page], [version], actor).get(version.id)


def _decode_cursor(cursor, workspace_id, page_id):
    if cursor is None:
        return None
    try:
        payload = json.loads(
            base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        )
        if (
            payload["v"] != 1
            or payload["workspace_id"] != str(workspace_id)
            or payload["page_id"] != str(page_id)
        ):
            raise ValueError
        saved_at = datetime.fromisoformat(payload["last_saved_at"])
        if saved_at.tzinfo is None or not isinstance(payload["version_id"], str):
            raise ValueError
        return saved_at, UUID(payload["version_id"])
    except (
        ValueError,
        KeyError,
        TypeError,
        binascii.Error,
        UnicodeDecodeError,
        RecursionError,
    ) as exc:
        raise ReadValidationError(
            "cursor must be an opaque draft pagination token"
        ) from exc


def _encode_cursor(page, version):
    payload = {
        "v": 1,
        "workspace_id": str(page.workspace_id),
        "page_id": str(page.id),
        "last_saved_at": version.last_saved_at.isoformat(),
        "version_id": str(version.id),
    }
    return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")


def _select_open_drafts(
    session: Session,
    workspace_id: UUID,
    page_id: UUID,
    boundary: tuple[datetime, UUID] | None,
):
    """Apply the saved-draft ordering and its exclusive continuation boundary."""
    saved_at_column = keyset_utc_timestamp(
        ContextPageVersion.last_saved_at, dialect_name=session.get_bind().dialect.name
    )
    conditions = [
        ContextPageVersion.page_id == page_id,
        ContextPageVersion.version_status == "draft",
    ]
    if boundary is not None:
        saved_at, version_id = boundary
        conditions.append(
            or_(
                saved_at_column < saved_at,
                (saved_at_column == saved_at) & (ContextPageVersion.id > version_id),
            )
        )
    return select_in_workspace(
        ContextPageVersion, workspace_id=workspace_id, conditions=conditions
    ).order_by(saved_at_column.desc(), ContextPageVersion.id.asc())


def list_context_drafts(session, *, workspace_id, page_id, actor, limit=5, cursor=None):
    """Count and page open drafts without loading their Markdown bodies."""
    from backend.services.actor_visible_read import context_page_visible

    if not 1 <= limit <= 100:
        raise ReadValidationError("limit must be between 1 and 100")
    boundary = _decode_cursor(cursor, workspace_id, page_id)
    page = get_in_workspace(
        session, ContextPage, workspace_id=workspace_id, resource_id=page_id
    )
    if not context_page_visible(page, actor, workspace_id=workspace_id):
        raise ReadNotFoundError("context page not found")
    return _project_open_drafts(session, page, actor, limit=limit, boundary=boundary)


def shared_context_draft_id(session, page, actor) -> UUID | None:
    """The draft Edit continues: the most recently saved open draft that
    already contains the published version, under the open-draft list's
    rules (draft readers, pages in ordinary discovery)."""
    from backend.services.actor_visible_read import context_page_visible

    if not actor_can_read_drafts(actor) or not context_page_visible(
        page, actor, workspace_id=page.workspace_id
    ):
        return None
    return latest_shared_draft_id(session, page)


def latest_shared_draft_id(session, page) -> UUID | None:
    """Select the shared draft for callers that already authorized access."""
    parents = _topology(session, page.workspace_id, [page.id])
    for version_id in session.scalars(
        _select_open_drafts(
            session, page.workspace_id, page.id, None
        ).with_only_columns(ContextPageVersion.id)
    ):
        if _behind(page, version_id, parents) is False:
            return version_id
    return None


def _slots_by_version(
    versions: Mapping[UUID, tuple[str, int]],
    parents: Mapping[UUID, Sequence[UUID]],
    timeline: Sequence[TimelineEvent],
) -> dict[UUID, UUID | None]:
    """Find the most recently published ancestor of each version, including itself."""
    return _assign_draft_slots(
        versions, parents, _publication_ranks(versions, timeline)
    )


def _publication_ranks(versions, timeline):
    ranks: dict[UUID | None, tuple[int, int]] = {None: (0, 0)}
    for version_id, (status, version_no) in versions.items():
        if status in PUBLISHED_CONTEXT_VERSION_STATUSES:
            ranks[version_id] = (1, version_no)
    # The timeline is already in publication order, including its tie-breaks.
    for order, event in enumerate(timeline):
        if event.is_publish and event.version_id in versions:
            ranks[event.version_id] = (2, order)
    return ranks


def _assign_draft_slots(versions, parents, ranks):
    graph = {
        version_id: [
            parent for parent in parents.get(version_id, ()) if parent in versions
        ]
        for version_id in versions
    }
    slots: dict[UUID, UUID | None] = {}
    # An existing draft can bring in a commit with a higher version_no.
    for version_id in TopologicalSorter(graph).static_order():
        slot = version_id if version_id in ranks else None
        for parent in graph[version_id]:
            ancestor_slot = slots[parent]
            if ranks[ancestor_slot] > ranks[slot]:
                slot = ancestor_slot
        slots[version_id] = slot
    return slots


class ContextDraftSlots:
    """A page's version slots and default drafts from one set of reads."""

    def __init__(
        self,
        slots: dict[UUID, UUID | None],
        shared_drafts: dict[UUID | None, UUID],
        parents: dict[UUID, list[UUID]],
        ranks: dict[UUID | None, tuple[int, int]],
    ) -> None:
        self._slots = slots
        self._shared_drafts = shared_drafts
        self._parents = parents
        self._ranks = ranks

    def slot_of(self, version_id: UUID | None) -> UUID | None:
        """Return the slot of a version on this page. None denotes the root."""
        return self._slots[version_id] if version_id is not None else None

    def shared_draft_in_slot(self, slot: UUID | None) -> UUID | None:
        return self._shared_drafts.get(slot)

    def resulting_slot(self, source: UUID, commit: UUID | None) -> UUID | None:
        """Rank the union of both sides' ancestry in actual publication order."""
        return max(
            (self.slot_of(source), self.slot_of(commit)), key=self._ranks.__getitem__
        )

    def is_ancestor(self, ancestor: UUID, descendant: UUID) -> bool:
        """Check ancestry, including the version itself, using the loaded edges."""
        pending = [descendant]
        seen: set[UUID] = set()
        while pending:
            version_id = pending.pop()
            if version_id == ancestor:
                return True
            if version_id not in seen:
                seen.add(version_id)
                pending.extend(self._parents.get(version_id, ()))
        return False


def load_draft_slots(session: Session, page: ContextPage) -> ContextDraftSlots:
    """Read slot ancestry and eligible draft IDs with five page-scoped queries."""
    versions: dict[UUID, tuple[str, int]] = {}
    parents: dict[UUID, list[UUID]] = {}
    for version_id, parent_id, status, version_no in session.execute(
        select_in_workspace(
            ContextPageVersion,
            workspace_id=page.workspace_id,
            conditions=(ContextPageVersion.page_id == page.id,),
        ).with_only_columns(
            ContextPageVersion.id,
            ContextPageVersion.parent_version_id,
            ContextPageVersion.version_status,
            ContextPageVersion.version_no,
        )
    ):
        versions[version_id] = (status, version_no)
        parents[version_id] = [parent_id] if parent_id is not None else []
    for version_id, parent_id in session.execute(
        select_in_workspace(
            ContextVersionParent,
            workspace_id=page.workspace_id,
            conditions=(ContextVersionParent.page_id == page.id,),
        ).with_only_columns(
            ContextVersionParent.version_id, ContextVersionParent.parent_version_id
        )
    ):
        if version_id in parents:
            parents[version_id].append(parent_id)
    timeline = publish_timeline(
        session,
        page.id,
        published_status_ids={
            version_id
            for version_id, (status, _) in versions.items()
            if status in PUBLISHED_CONTEXT_VERSION_STATUSES
        },
    )
    ranks = _publication_ranks(versions, timeline)
    slots = _assign_draft_slots(versions, parents, ranks)

    # Lint repairs and restores start their own drafts for review; those are
    # opened by name, never chosen as a slot's shared draft.
    separate_ids = {
        UUID(value)
        for value in session.scalars(
            select(AuditEvent.payload["version_id"].as_string()).where(
                AuditEvent.workspace_id == page.workspace_id,
                AuditEvent.target_kind == "context_page",
                AuditEvent.target_id == page.id,
                AuditEvent.action.in_(("page.lint_autofix", "page.restore_version")),
            )
        )
        if value
    }
    candidates = _select_open_drafts(
        session, page.workspace_id, page.id, None
    ).with_only_columns(ContextPageVersion.id)
    shared_drafts: dict[UUID | None, UUID] = {}
    for version_id in session.scalars(candidates):
        if version_id in slots and version_id not in separate_ids:
            shared_drafts.setdefault(slots[version_id], version_id)
    return ContextDraftSlots(slots, shared_drafts, parents, ranks)


def count_drafts_in_review(session, page, actor) -> int:
    """Open drafts of a page that carry an open review request.

    Follows the open-draft list's rules: draft readers only, and only for a
    page in ordinary discovery. The query starts from the page's open reviews,
    so its cost follows the review queue, not the number of drafts.
    """
    from backend.services.actor_visible_read import context_page_visible

    if (
        page is None
        or not actor_can_read_drafts(actor)
        or not context_page_visible(page, actor, workspace_id=page.workspace_id)
    ):
        return 0
    query = select_context_version_reviews(
        page.workspace_id,
        {page.id},
        conditions=(ReviewItem.status.in_(OPEN_CONTEXT_REVIEW_STATUSES),),
    )
    version_ids = {
        version_id
        for diff_ref in session.scalars(
            query.with_only_columns(ChangeOperation.diff_ref)
        )
        if (version_id := written_context_version_id(diff_ref)) is not None
    }
    if not version_ids:
        return 0
    return (
        session.scalar(
            select_in_workspace(
                ContextPageVersion,
                workspace_id=page.workspace_id,
                conditions=(
                    ContextPageVersion.page_id == page.id,
                    ContextPageVersion.id.in_(version_ids),
                    ContextPageVersion.version_status == "draft",
                ),
            ).with_only_columns(func.count(), maintain_column_froms=True)
        )
        or 0
    )


def project_open_drafts(session, page, actor):
    """Embed discovery metadata without denying an independently allowed read.

    Archived review evidence and explicit version reads keep their existing
    body access. A page outside ordinary discovery simply has no open list.
    """
    from backend.services.actor_visible_read import context_page_visible

    if page is None or not context_page_visible(
        page, actor, workspace_id=page.workspace_id
    ):
        return OpenDrafts()
    return _project_open_drafts(session, page, actor)


def _project_open_drafts(session, page, actor, *, limit=5, boundary=None):
    if not actor_can_read_drafts(actor):
        return OpenDrafts()
    workspace_id, page_id = page.workspace_id, page.id
    total = session.scalar(
        _select_open_drafts(session, workspace_id, page_id, None)
        .order_by(None)
        .with_only_columns(func.count(), maintain_column_froms=True)
    )
    query = _select_open_drafts(session, workspace_id, page_id, boundary).options(
        load_only(
            ContextPageVersion.id,
            ContextPageVersion.version_no,
            ContextPageVersion.page_id,
            ContextPageVersion.workspace_id,
            ContextPageVersion.parent_version_id,
            ContextPageVersion.version_status,
            ContextPageVersion.created_by_actor_kind,
            ContextPageVersion.created_by_actor_id,
            ContextPageVersion.actor_type,
            ContextPageVersion.actor_id,
            ContextPageVersion.actor_display_name,
            ContextPageVersion.last_saved_at,
        )
    )
    rows = list(session.scalars(query.limit(limit + 1)))
    selected = rows[:limit]
    projections = project_context_drafts(session, [page], selected, actor)
    items = []
    for row in selected:
        info = projections[row.id]
        items.append(
            ContextDraftSummary(
                **info.model_dump(),
                version_id=row.id,
                version_no=row.version_no,
                version_status=row.version_status,
                is_mine=(
                    row.created_by_actor_kind == getattr(actor, "actor_kind", None)
                    and row.created_by_actor_id == getattr(actor, "actor_id", None)
                ),
                state="reviewing"
                if info.review is not None
                and info.review.status in OPEN_CONTEXT_REVIEW_STATUSES
                else "writing",
            )
        )
    return OpenDrafts(
        total=total or 0,
        items=items,
        next_cursor=_encode_cursor(page, selected[-1]) if len(rows) > limit else None,
    )
