import difflib
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.context_media.application import SyncVersionUsage
from backend.context_media.domain import (
    ContextMediaError,
    MarkdownMediaPolicyError,
    validate_markdown_media_policy,
)
from backend.context_media.ports import ContextMediaRepository
from backend.domain.prepared_body import PreparedBody
from backend.models.audit import AuditEvent
from backend.models.change import ChangeOperation, ChangeSet
from backend.models.context import (
    ContextCitation,
    ContextClaim,
    ContextPage,
    ContextPageVersion,
)
from backend.models.job import Job
from backend.models.library import LibraryArtifact, LibraryItem, LibraryItemVersion
from backend.models.mcp_chat import (
    McpChatArtifactKind,
    McpChatArtifactLink,
    McpChatSession,
)
from backend.models.review import ReviewItem
from backend.models.workspace import Workspace
from backend.repositories.context_page_repo import (
    get_page_by_id_for_update,
    get_page_by_slug_for_update,
    insert_version,
)
from backend.repositories.db_write_intent import acquire_write_intent
from backend.repositories.workspace_scoped import (
    get_in_workspace,
    join_in_workspace,
    select_in_workspace,
)
from backend.schemas.common import EnvelopeWarning
from backend.schemas.context_write import (
    CitationInput,
    DraftReviewReason,
    PublishContextPageRequest,
    PublishContextPageResult,
    WriteDraftRequest,
    WriteDraftResult,
)
from backend.schemas.input_policy import validate_request_inputs
from backend.schemas.page import PageMetadataPatch
from backend.services.audit_service import AuditService
from backend.services.context.body_preparer import (
    BodyInput,
    BodyPreparer,
    WriteContext,
)
from backend.services.context.lifecycle import (
    assert_context_publish_candidate,
    record_context_decision,
    record_metadata_snapshot,
)
from backend.services.context.media_legacy_cutover import (
    require_no_visible_legacy_media,
)
from backend.services.context.page_name_lookup import unique_visible_page_name_match
from backend.services.context.page_service import (
    PageMediaPolicyError,
    refresh_page_links,
)
from backend.services.context.push import (
    changed_ids_between_maps,
)
from backend.services.context.visibility import (
    editable_head_context_version_expression,
    editable_head_context_version_id,
)
from backend.services.jobs.job_queue import (
    JobQueueService,
    context_page_embed_idempotency_key,
)
from backend.services.library.canonical import (
    canonical_library_artifact_belongs_to_item,
    get_canonical_library_version,
)
from backend.services.library.storage import INLINE_TEXT_PREFIX
from backend.services.lint import publish_floor_findings
from backend.services.lint.rules_format import (
    body_relative_message,
)
from backend.services.mcp_chat.mcp_client_service import find_trace_mcp_client
from backend.services.read.actor_visible_read import (
    context_page_visible,
    context_version_is_visible,
)
from backend.services.read.okf import EXCLUDED_LIBRARY_LIFECYCLE_STATUSES
from backend.services.read_errors import (
    PageNameOccupiedError,
    ReadNotFoundError,
    RejectedByPolicyError,
    StaleBaseVersionError,
    StaleContextDraftError,
)
from backend.services.review.auto_approval import (
    evaluate_context_write,
)
from backend.services.review.change_propagation import process_page_publish_maintenance
from backend.services.review.risk_policy import (
    ReviewRiskResolution,
    ReviewRiskResolver,
    review_risk_snapshot,
)
from backend.services.workspace.tree_service import ensure_primary_tree_placement
from backend.spi.types import AI_PROVENANCES, ActorContext
from backend.utils.block_identity import (
    block_map_for_version,
)
from backend.utils.content_hash import canonicalize_markdown, same_authored_markdown
from backend.utils.context_version_refs import context_version_ref
from backend.utils.page_frontmatter import validate_page_markdown_input
from backend.utils.uuid import parse_uuid_or_none


@dataclass(frozen=True)
class StaleConversationPage:
    """One actor-visible page whose conversation base trails its linear head."""

    page_id: UUID
    read_version_id: UUID
    head_version_id: UUID
    changed_block_ids: tuple[str, ...]
    omitted_changed_block_count: int
    changed_by_actor_kind: str
    changed_by_actor_id: str
    changed_by_actor_display_name: str | None
    changed_in_chat_session_id: UUID | None


_STALE_CONVERSATION_SCAN_LIMIT = 16
_STALE_CONVERSATION_RESULT_LIMIT = 4
_STALE_CONVERSATION_MESSAGE_PAGE_LIMIT = 3
_STALE_CONVERSATION_BLOCK_ID_LIMIT = 5
_STALE_CONVERSATION_BLOCK_ID_MAX_CHARS = 80
_STALE_CONVERSATION_ACTOR_LABEL_MAX_CHARS = 80
_STALE_CONVERSATION_MAX_VERSION_GAP = 512


def _bounded_actor_label(value: str | None) -> str | None:
    """Keep actor provenance useful without injecting multiline warning text."""

    if value is None:
        return None
    label = " ".join(value.split())
    if not label:
        return None
    return label[:_STALE_CONVERSATION_ACTOR_LABEL_MAX_CHARS]


def stale_pages_for_conversation(
    session: Session,
    *,
    workspace_id: UUID,
    conversation_token: str,
    actor: ActorContext,
    excluded_page_ids: frozenset[UUID] = frozenset(),
) -> list[StaleConversationPage]:
    """Return a bounded, actor-visible block delta for stale read pointers.

    The token lookup repeats the ownership boundary used during protocol
    resolution so this helper cannot become a token or cross-Workspace oracle
    when called from a future surface.  A page/version/map inconsistency is
    skipped (fail closed) rather than reflected into the warning.
    """

    chat = session.scalar(
        select(McpChatSession).where(
            McpChatSession.workspace_id == workspace_id,
            McpChatSession.mcp_session_id == conversation_token,
        )
    )
    if chat is None or not _conversation_chat_is_owned_by_actor(
        session,
        chat=chat,
        workspace_id=workspace_id,
        actor=actor,
    ):
        return []

    visible_head_id = editable_head_context_version_expression(actor)
    # One conversation can observe the same page through different semantic
    # relations (for example VIEWED by a body read, then EDITED by a patch).
    # Rank the correctness-bearing observations per page so the stale scan is
    # page-based and never emits duplicates or lets an older verb-specific row
    # shadow the conversation's actual latest base.
    ranked_links = (
        select(
            McpChatArtifactLink.id.label("link_id"),
            func.row_number()
            .over(
                partition_by=McpChatArtifactLink.resource_id,
                order_by=(
                    McpChatArtifactLink.last_read_at.desc(),
                    McpChatArtifactLink.id.desc(),
                ),
            )
            .label("read_rank"),
        )
        .where(
            McpChatArtifactLink.workspace_id == workspace_id,
            McpChatArtifactLink.chat_session_id == chat.id,
            McpChatArtifactLink.resource_kind == McpChatArtifactKind.CONTEXT_PAGE.value,
            McpChatArtifactLink.last_read_version_id.is_not(None),
        )
        .subquery()
    )
    links = session.scalars(
        select(McpChatArtifactLink)
        .join(ranked_links, ranked_links.c.link_id == McpChatArtifactLink.id)
        .join(
            ContextPage,
            (ContextPage.workspace_id == McpChatArtifactLink.workspace_id)
            & (ContextPage.id == McpChatArtifactLink.resource_id),
        )
        .where(
            McpChatArtifactLink.workspace_id == workspace_id,
            McpChatArtifactLink.chat_session_id == chat.id,
            McpChatArtifactLink.resource_kind == McpChatArtifactKind.CONTEXT_PAGE.value,
            ranked_links.c.read_rank == 1,
            ContextPage.lifecycle_status != "archived",
            visible_head_id.is_not(None),
            McpChatArtifactLink.last_read_version_id != visible_head_id,
        )
        .order_by(McpChatArtifactLink.last_read_at.desc())
        .limit(_STALE_CONVERSATION_SCAN_LIMIT)
    ).all()

    stale: list[StaleConversationPage] = []
    for link in links:
        if link.resource_id in excluded_page_ids:
            continue
        page = session.scalar(
            select(ContextPage).where(
                ContextPage.workspace_id == workspace_id,
                ContextPage.id == link.resource_id,
            )
        )
        if not context_page_visible(page, actor, workspace_id=workspace_id):
            continue
        assert page is not None
        read_version = session.scalar(
            select(ContextPageVersion).where(
                ContextPageVersion.workspace_id == workspace_id,
                ContextPageVersion.page_id == page.id,
                ContextPageVersion.id == link.last_read_version_id,
            )
        )
        head_version_id, _is_draft = editable_head_context_version_id(page, actor)
        head_version = (
            session.scalar(
                select(ContextPageVersion).where(
                    ContextPageVersion.workspace_id == workspace_id,
                    ContextPageVersion.page_id == page.id,
                    ContextPageVersion.id == head_version_id,
                )
            )
            if head_version_id is not None
            else None
        )
        if (
            read_version is None
            or head_version is None
            or read_version.id == head_version.id
            or read_version.workspace_id != workspace_id
            or head_version.workspace_id != workspace_id
            or read_version.page_id != page.id
            or head_version.page_id != page.id
            or not context_version_is_visible(read_version, actor)
            or not context_version_is_visible(head_version, actor)
            or not _version_is_linear_ancestor(
                session,
                ancestor=read_version,
                descendant=head_version,
            )
        ):
            continue
        try:
            changed_ids = (
                []
                if read_version.block_map is None
                else sorted(
                    str(changed_id)[:_STALE_CONVERSATION_BLOCK_ID_MAX_CHARS]
                    for changed_id in changed_ids_between_maps(
                        block_map_for_version(
                            read_version.block_map,
                            read_version.body_md,
                        ),
                        block_map_for_version(
                            head_version.block_map,
                            head_version.body_md,
                        ),
                        base_body_md=read_version.body_md,
                        candidate_body_md=head_version.body_md,
                    )
                )
            )
        except (KeyError, TypeError, ValueError):
            # A malformed historical map is not safe evidence for a block-level
            # warning.  Skip this page instead of leaking raw parser/DB details.
            continue
        changed_in_chat_session_id = (
            session.scalar(
                select(ChangeSet.origin_chat_session_id).where(
                    ChangeSet.workspace_id == workspace_id,
                    ChangeSet.id == head_version.change_set_id,
                )
            )
            if head_version.change_set_id is not None
            else None
        )
        stale.append(
            StaleConversationPage(
                page_id=page.id,
                read_version_id=read_version.id,
                head_version_id=head_version.id,
                changed_block_ids=tuple(
                    changed_ids[:_STALE_CONVERSATION_BLOCK_ID_LIMIT]
                ),
                omitted_changed_block_count=max(
                    0,
                    len(changed_ids) - _STALE_CONVERSATION_BLOCK_ID_LIMIT,
                ),
                changed_by_actor_kind=head_version.created_by_actor_kind,
                changed_by_actor_id=head_version.created_by_actor_id,
                changed_by_actor_display_name=_bounded_actor_label(
                    head_version.actor_display_name
                ),
                changed_in_chat_session_id=changed_in_chat_session_id,
            )
        )
        if len(stale) >= _STALE_CONVERSATION_RESULT_LIMIT:
            break
    return stale


def stale_conversation_warning_message(
    pages: list[StaleConversationPage],
) -> str:
    """Format only bounded server identities; never page-authored text."""

    summaries: list[str] = []
    for page in pages[:_STALE_CONVERSATION_MESSAGE_PAGE_LIMIT]:
        changed = ", ".join(page.changed_block_ids) or "none"
        if page.omitted_changed_block_count:
            changed += f" (+{page.omitted_changed_block_count} omitted)"
        actor = page.changed_by_actor_display_name or page.changed_by_actor_id
        provenance = f"changed by {actor} ({page.changed_by_actor_kind})"
        if page.changed_in_chat_session_id is not None:
            provenance += f", conversation {page.changed_in_chat_session_id}"
        summaries.append(
            f"page {page.page_id}, version {page.read_version_id} -> "
            f"{page.head_version_id}, changed block IDs: {changed}, {provenance}"
        )
    omitted_pages = max(0, len(pages) - _STALE_CONVERSATION_MESSAGE_PAGE_LIMIT)
    if omitted_pages:
        summaries.append(f"+{omitted_pages} additional stale page(s) omitted")
    return (
        "This conversation's page base is behind the visible head: "
        + "; ".join(summaries)
        + ". Re-read each page with read_structure_map before editing it."
    )


def _conversation_chat_is_owned_by_actor(
    session: Session,
    *,
    chat: McpChatSession,
    workspace_id: UUID,
    actor: ActorContext,
) -> bool:
    if actor.user_id is not None:
        return chat.owner_user_id == actor.user_id
    client = find_trace_mcp_client(
        session,
        workspace_id=workspace_id,
        actor=actor,
    )
    return (
        client is not None
        and chat.owner_user_id is None
        and chat.client_id == client.id
    )


def _version_is_linear_ancestor(
    session: Session,
    *,
    ancestor: ContextPageVersion,
    descendant: ContextPageVersion,
) -> bool:
    """Prove ancestry with one bounded query; branch siblings are not stale."""

    version_gap = descendant.version_no - ancestor.version_no
    if version_gap <= 0 or version_gap > _STALE_CONVERSATION_MAX_VERSION_GAP:
        return False
    rows = session.execute(
        select(
            ContextPageVersion.id,
            ContextPageVersion.parent_version_id,
        ).where(
            ContextPageVersion.workspace_id == ancestor.workspace_id,
            ContextPageVersion.page_id == ancestor.page_id,
            ContextPageVersion.version_no > ancestor.version_no,
            ContextPageVersion.version_no <= descendant.version_no,
        )
    ).all()
    parents = {row.id: row.parent_version_id for row in rows}
    current_id = descendant.id
    for _ in range(version_gap):
        parent_id = parents.get(current_id)
        if parent_id == ancestor.id:
            return True
        if parent_id is None:
            return False
        current_id = parent_id
    return False


class ContextWriteService:
    def __init__(
        self,
        audit_service: AuditService | None = None,
        job_queue: JobQueueService | None = None,
        context_media_repository_factory: Callable[[Session], ContextMediaRepository]
        | None = None,
        media_installer_factory: Callable[[Session, UUID], object] | None = None,
        body_preparer: BodyPreparer | None = None,
        actor_context: ActorContext | None = None,
        context_version_writer=None,
    ) -> None:
        self.context_version_writer = context_version_writer
        self.audit_service = audit_service or AuditService()
        self.actor_context = actor_context
        self.risk_resolver = ReviewRiskResolver()
        self.job_queue = job_queue or JobQueueService()
        self.context_media_repository_factory = context_media_repository_factory
        self.media_installer_factory = media_installer_factory
        self.body_preparer = body_preparer or BodyPreparer()

    def _refresh_page_links(
        self, session: Session, *, page: ContextPage, version: ContextPageVersion
    ) -> None:
        refresh_page_links(
            session,
            page=page,
            version=version,
            self_origins=self.body_preparer.self_origins,
        )

    def _prepare_body(
        self,
        markdown: str,
        *,
        workspace: Workspace,
        actor_kind: str,
        actor_id: str,
        actor_provenance: str,
        session: Session,
        page: ContextPage | None = None,
        version: ContextPageVersion | None = None,
    ) -> PreparedBody:
        try:
            return self.body_preparer.prepare(
                BodyInput(markdown),
                WriteContext(
                    actor=self.actor_context,
                    workspace=workspace,
                    actor_kind=actor_kind,
                    actor_id=actor_id,
                    actor_provenance=actor_provenance,
                    page=page,
                    version=version,
                    source_version=version,
                    link_source="draft",
                    session=session,
                ),
            )
        except MarkdownMediaPolicyError as exc:
            raise RejectedByPolicyError(str(exc), error_code=exc.error_code) from exc

    def preview_body(
        self,
        session: Session,
        *,
        workspace_id: UUID,
        markdown: str,
        actor_kind: str,
        actor_id: str,
        actor_provenance: str,
        actor: ActorContext | None = None,
    ) -> PreparedBody:
        return self.body_preparer.preview(
            markdown,
            WriteContext(
                actor=actor if actor is not None else self.actor_context,
                workspace=self._require_workspace(session, workspace_id),
                actor_kind=actor_kind,
                actor_id=actor_id,
                actor_provenance=actor_provenance,
                link_source="draft",
                session=session,
            ),
        )

    def _enqueue_embed(
        self,
        session: Session,
        *,
        page: ContextPage,
        version: ContextPageVersion,
        marker: str,
        decision_id: UUID | None = None,
    ) -> None:
        # Auto-index the page for vector retrieval (Epic-1 §6): the worker's
        # embed handler re-chunks + re-embeds the page's published + draft
        # scopes (a no-op when no embedding provider is configured). The key is
        # version-addressed, or decision-addressed when review can undo and
        # reapply that version. The worker resolves the current page head.
        # The enqueue shares the domain transaction so content and its trigger
        # commit atomically. In a split deployment the row is workspace-local;
        # S0 outbox/EventSink relays it to the control-side worker. Overlay jobs
        # must not reuse this core Job table.
        self.job_queue.enqueue(
            session=session,
            workspace_id=page.workspace_id,
            job_type="embed",
            trigger_type=f"context_{marker}",
            idempotency_key=context_page_embed_idempotency_key(
                page.id,
                marker,
                version.id,
                version.content_hash,
                decision_id=decision_id,
            ),
            target_ref={"kind": "context_page", "id": str(page.id)},
        )

    def enqueue_head_reindex(
        self,
        session: Session,
        *,
        page: ContextPage,
        transition_version: ContextPageVersion,
        decision_id: UUID | None = None,
    ) -> None:
        """Queue the publish-path reindex after a visible-head transition.

        A review decision has its own key so a rejection repeated after undo
        still runs. Other callers retain the version-addressed published key.
        """

        self._enqueue_embed(
            session,
            page=page,
            version=transition_version,
            marker="published",
            decision_id=decision_id,
        )

    def write_draft(
        self,
        session: Session,
        workspace_id: UUID,
        request: WriteDraftRequest,
        actor_kind: str,
        actor_id: str,
        actor_role: str,
        origin_chat_session_id: UUID | None = None,
        force_new_page: bool = False,
        *,
        actor_provenance: str = "internal",
        risk_notes_code: str | None = None,
    ) -> WriteDraftResult:
        # B-P1-4 Sprint_6 Fix_4: wrap the entire write_draft body in a
        # SAVEPOINT so a mid-write exception rolls back every partial
        # INSERT/UPDATE (page, version, change_set, claim, citations,
        # tree placement, review, audit) without affecting the outer
        # request transaction. Without the savepoint, the intermediate
        # ``session.flush()`` calls only push pending state to the DB —
        # they don't commit it — but a caller that catches the exception
        # and continues using the session would still see the dirty
        # in-session rows and risk emitting them on a later flush.
        # SQLite: FOR UPDATE is a no-op and pysqlite defers BEGIN until the first
        # DML, so take write intent before the guarded reads and the version_no
        # allocation in insert_version. Outside the SAVEPOINT on purpose: the
        # writer lock belongs to the whole transaction, not to the rollback
        # scope. PostgreSQL keeps using the narrower row locks below.
        validate_request_inputs(request)
        acquire_write_intent(session)
        self._lock_context_media_usage_intent(session, workspace_id)
        with session.begin_nested():
            workspace = self._require_workspace(session, workspace_id)
            prepared_body = self._prepare_body(
                request.body_markdown,
                workspace=workspace,
                session=session,
                actor_kind=actor_kind,
                actor_id=actor_id,
                actor_provenance=actor_provenance,
            )
            request = request.model_copy(update={"body_markdown": prepared_body.body})
            missing_citation_warnings = self._citation_warnings(
                workspace,
                request.citations,
            )
            citation_warnings = [
                *missing_citation_warnings,
                *self._workflow_warnings(request.citations),
                *self._dead_end_warnings(session, request.citations),
            ]
            if self._is_strict(workspace) and missing_citation_warnings:
                raise RejectedByPolicyError(
                    "core claim missing citation under strict policy"
                )
            manual_citation = any(
                citation.created_via == "manual_input" for citation in request.citations
            )
            gate = evaluate_context_write(
                session,
                workspace_id=workspace_id,
                needs_review=request.needs_review,
                body=request.body_markdown,
                lint_registry=self.body_preparer.registry,
            )
            risk_resolution = self.risk_resolver.resolve(
                workspace=workspace,
                event="context_draft_create",
                signals={
                    "citation_warning": bool(citation_warnings),
                    "manual_citation": manual_citation,
                    "risk_notes_present": bool(request.risk_notes),
                    "review_required": True,
                    **gate.force_signals(),
                },
            )
            page, page_created = self._get_or_create_page(
                session=session,
                workspace_id=workspace_id,
                title=request.title,
                page_type=request.page_type,
                actor_kind=actor_kind,
                actor_id=actor_id,
                actor_role=actor_role,
                force_new_page=force_new_page,
            )
            parent_version_id = page.current_published_version_id
            parent_version = (
                get_in_workspace(
                    session,
                    ContextPageVersion,
                    workspace_id=workspace_id,
                    resource_id=parent_version_id,
                )
                if parent_version_id is not None
                else None
            )
            metadata_patch = (
                {} if page_created else self._write_draft_metadata_patch(page, request)
            )
            change_set = self._create_change_set(
                session=session,
                workspace_id=workspace_id,
                reason=request.reason,
                trigger_type="mcp_write_draft",
                actor_kind=actor_kind,
                actor_id=actor_id,
                risk_level=risk_resolution.risk_level,
                cite_call_skipped=manual_citation,
                origin_chat_session_id=origin_chat_session_id,
            )
            version = self._insert_version(
                session=session,
                page=page,
                parent_version_id=parent_version_id,
                body=prepared_body,
                actor_kind=actor_kind,
                actor_id=actor_id,
                change_set_id=change_set.id,
            )
            page.current_version_id = page.current_published_version_id
            page.lifecycle_status = (
                "published" if page.current_published_version_id else "draft"
            )
            if page_created:
                page.page_type = request.page_type
                page.placement_parent_node_id = request.placement_parent_node_id
            else:
                self._record_metadata_patch(
                    session=session,
                    change_set_id=change_set.id,
                    page=page,
                    version=version,
                    metadata_patch=metadata_patch,
                )
            ensure_primary_tree_placement(
                session=session,
                workspace_id=workspace_id,
                target_kind="context_page",
                target_id=page.id,
                title=page.title,
                slug=page.slug,
                section="context",
                parent_id=(
                    request.placement_parent_node_id
                    if page_created
                    else page.placement_parent_node_id
                ),
                default_parent_slug="inbox",
                actor_kind=actor_kind,
                actor_id=actor_id,
                can_have_children=True,
            )
            claim = self._insert_claim(
                session=session,
                version=version,
                body_markdown=request.body_markdown,
                has_citation=bool(request.citations),
            )
            self._insert_citations(
                session=session,
                workspace_id=workspace_id,
                version=version,
                claim=claim,
                citations=request.citations,
            )
            operation = ChangeOperation(
                workspace_id=change_set.workspace_id,
                change_set_id=change_set.id,
                target_type="context_page",
                target_id=page.id,
                operation="create_draft",
                diff_summary=request.reason,
                diff_ref=context_version_ref(version.id),
            )
            session.add(operation)
            record_metadata_snapshot(
                session, change_set_id=change_set.id, page=page, version=version
            )
            review = self._create_review_item(
                session=session,
                workspace_id=workspace_id,
                change_set_id=change_set.id,
                risk_level=change_set.risk_level,
                risk_resolution=risk_resolution,
                decision_summary=(
                    request.risk_notes or "context draft requires review"
                ),
                # `risk_notes` is caller-supplied free text with no fixed
                # translation unless an internal caller names its fixed copy;
                # the fallback copy always has a code.
                decision_summary_code=(
                    risk_notes_code
                    if request.risk_notes
                    else "context_draft_requires_review"
                ),
            )
            self.audit_service.emit(
                session=session,
                workspace_id=workspace_id,
                actor_kind=actor_kind,
                actor_id=actor_id,
                action="context_page.draft.create",
                target_kind="context_page",
                target_id=page.id,
                payload={
                    "version_id": str(version.id),
                    "change_set_id": str(change_set.id),
                    "citation_warnings": citation_warnings,
                },
            )
            session.flush()
            self._refresh_page_links(session, page=page, version=version)
            self._enqueue_embed(session, page=page, version=version, marker="draft")
            return WriteDraftResult(
                page_id=page.id,
                draft_version_id=version.id,
                change_set_id=change_set.id,
                review_item_id=review.id,
                persisted_content_hash=version.content_hash,
                persisted_character_count=len(version.body_md),
                outcome="created_draft" if page_created else "updated_draft",
                body_changed=(
                    parent_version is None
                    or not same_authored_markdown(
                        parent_version.body_md, version.body_md
                    )
                ),
                metadata_changed=page_created or bool(metadata_patch),
                version_status=version.version_status,
                latest_draft_version_id=page.latest_draft_version_id,
                current_published_version_id=page.current_published_version_id,
                review_status=review.status,
                editing_revision=version.editing_revision,
                citation_warnings=citation_warnings,
                review_reasons=[
                    DraftReviewReason(code=reason.code, message=reason.message)
                    for reason in gate.reasons
                ],
                next_action=(
                    "more_citation_needed"
                    if missing_citation_warnings
                    else "review_required"
                ),
            )

    def publish_draft(
        self,
        session: Session,
        workspace_id: UUID,
        page_id: UUID,
        request: PublishContextPageRequest,
        actor_kind: str,
        actor_id: str,
        *,
        publish_despite_findings: bool = False,
        publish_chain_ancestor: bool = False,
        review_decision_id: UUID | None = None,
        actor_provenance: str | None = None,
    ) -> PublishContextPageResult:
        # `publish_chain_ancestor` lets review approval publish an earlier
        # linear draft of the chain (the changes up to the reviewed version)
        # while newer drafts stay pending; it is never a request field.
        # `publish_despite_findings` is an argument rather than a request field
        # so that only a caller holding a reference to this service can set it.
        # The REST publish route and the review-approval path both bind
        # PublishContextPageRequest and pass nothing, so neither can waive the
        # floor; the browser publish surface passes it after the author
        # acknowledged the finding.
        # B-P1-4 Sprint_6 Fix_4: wrap publish_draft in a SAVEPOINT so a
        # failure during change_set/audit emission rolls back the
        # version_status flip + page pointer updates atomically.
        # SQLite: see write_draft. page_service.publish_draft already holds write
        # intent, and review.service also reaches this entry point directly.
        # Repeating the statement in one transaction is safe.
        validate_request_inputs(request)
        acquire_write_intent(session)
        self._lock_context_media_usage_intent(session, workspace_id)
        with session.begin_nested():
            page = get_page_by_id_for_update(session, page_id)
            if page is None or page.workspace_id != workspace_id:
                raise ReadNotFoundError("context page not found")
            # A locked SELECT may resolve to an identity already present in the
            # Session. Refresh while the lock is held so archive/head checks do
            # not use the pre-lock snapshot.
            session.refresh(page)
            version = get_in_workspace(
                session,
                ContextPageVersion,
                workspace_id=workspace_id,
                resource_id=request.version_id,
            )
            if version is None or version.page_id != page.id:
                raise ReadNotFoundError("context page version not found")
            from backend.services.context.lifecycle import (
                combined_context_draft_target_id,
                combined_draft_requires_human_review,
            )

            if combined_context_draft_target_id(session, version) is not None:
                raise StaleContextDraftError("a combined draft cannot be published")
            if (
                version.version_status == "draft"
                and (review_decision_id is None or actor_kind == "system")
                and combined_draft_requires_human_review(session, version)
            ):
                raise RejectedByPolicyError(
                    "The combined changes require human review before publication",
                    error_code="human_approval_required",
                )
            draft_reviews = self._reviews_for_version(session, version)
            current_reviews = [
                review for review in draft_reviews if review.status != "superseded"
            ]
            if any(review.status != "approved" for review in current_reviews):
                raise StaleContextDraftError(
                    "Context draft review must be approved before publish"
                )
            provenance = actor_provenance or getattr(
                self.actor_context, "provenance", "internal"
            )
            if provenance in AI_PROVENANCES and not current_reviews:
                from backend.services.review.risk_policy import (
                    ai_writes_require_human_review,
                )

                if ai_writes_require_human_review(
                    self._require_workspace(session, workspace_id)
                ):
                    raise RejectedByPolicyError(
                        "This workspace requires review before publishing an AI write",
                        error_code="human_approval_required",
                    )
            # A draft row is mutable, so without this a concurrent session of
            # the same author can change the body between staging and
            # publishing. PublishContextPageRouteRequest (the externally
            # bound subclass) makes the field mandatory; in-process callers
            # (review approval, PageService.publish_draft) construct the base
            # PublishContextPageRequest and pass None, since they already
            # hold the version object under this write lock.
            if (
                request.expected_content_hash is not None
                and version.content_hash != request.expected_content_hash
            ):
                raise StaleBaseVersionError(
                    "published content hash mismatch",
                    latest_version_id=version.id,
                    latest_content_hash=version.content_hash,
                )
            require_no_visible_legacy_media(
                workspace_id=workspace_id, body_markdown=version.body_md
            )
            try:
                self._prepare_body(
                    version.body_md,
                    workspace=self._require_workspace(session, workspace_id),
                    session=session,
                    page=page,
                    version=version,
                    actor_kind=actor_kind,
                    actor_id=actor_id,
                    actor_provenance=getattr(
                        self.actor_context, "provenance", "internal"
                    ),
                )
            except PageMediaPolicyError as exc:
                raise RejectedByPolicyError(
                    str(exc), error_code=exc.error_code
                ) from exc
            from backend.services.citation.document_references import (
                lock_live_merge_reference_targets,
            )
            from backend.services.context.draft_workflow import (
                direct_publication_risk,
                matches_reference_result,
                materialize_publication,
                merge_write_candidate,
                metadata_for,
            )
            from backend.services.context.page_service import PageService

            lock_live_merge_reference_targets(session, page)
            preview_preparer = PageService(
                lambda: None,
                body_preparer=self.body_preparer,
                actor_context=self.actor_context,
            )
            merge_preview, candidate = merge_write_candidate(
                session,
                page,
                version,
                request,
                prepare=lambda candidate: preview_preparer._prepare_merge_candidate(
                    session,
                    page,
                    version,
                    candidate,
                    actor_kind,
                    actor_id,
                    provenance,
                ),
                self_origins=self.body_preparer.self_origins,
            )
            approved_result = (
                bool(current_reviews)
                and candidate.body_md == version.body_md
                and candidate.metadata == metadata_for(page, version)
                and matches_reference_result(
                    session,
                    merge_preview,
                    candidate,
                    version,
                    self_origins=self.body_preparer.self_origins,
                )
            )
            if (
                provenance in AI_PROVENANCES
                and review_decision_id is None
                and not approved_result
            ):
                resolution = direct_publication_risk(
                    session,
                    page,
                    candidate,
                    workspace=self._require_workspace(session, workspace_id),
                    reviews=current_reviews,
                    actor_provenance=provenance,
                    risk_resolver=self.risk_resolver,
                    lint_registry=self.body_preparer.registry,
                )
                if resolution.review_required:
                    raise RejectedByPolicyError(
                        "The selected publication result requires human review",
                        error_code="human_approval_required",
                    )
            version = materialize_publication(
                session,
                page,
                version,
                merge_preview,
                candidate,
                writer=self.context_version_writer,
                actor_kind=actor_kind,
                actor_id=actor_id,
                self_origins=self.body_preparer.self_origins,
            )
            validate_page_markdown_input(version.body_md)
            # The historical resolver is permanently disabled. Give attempts
            # to re-expose those references the stable cutover conflict
            # before the general media lexical policy so REST and MCP
            # callers receive the migration-specific recovery signal.
            require_no_visible_legacy_media(
                workspace_id=workspace_id,
                body_markdown=version.body_md,
            )
            # Publication is a fresh authorization decision over the exact
            # stored bytes. Re-run lexical policy and replace Usage in this
            # same transaction so stale/missing/foreign assets cannot become
            # public merely because the request carries no body.
            self._sync_media_usage_for_publish(
                session=session,
                page=page,
                version=version,
            )
            # Human approval publishes the reviewed draft. A client can still
            # race that decision (or retry the former explicit publish step),
            # so replaying the publish of the *current* published head is a
            # successful no-op. Do not broaden this to historical published,
            # superseded, or archived versions: only pointer identity proves
            # that the requested transition has already completed.
            if (
                version.version_status == "published_snapshot"
                and page.current_published_version_id == version.id
                and page.lifecycle_status == "published"
            ):
                publish_operation = session.scalar(
                    join_in_workspace(
                        select_in_workspace(
                            ChangeOperation,
                            workspace_id=workspace_id,
                            conditions=(
                                ChangeSet.trigger_type == "context_page_publish",
                                ChangeOperation.target_type == "context_page",
                                ChangeOperation.target_id == page.id,
                                ChangeOperation.operation == "publish",
                                ChangeOperation.diff_ref
                                == context_version_ref(version.id),
                            ),
                        ),
                        ChangeOperation,
                        ChangeSet,
                        workspace_id=workspace_id,
                        on=ChangeSet.id == ChangeOperation.change_set_id,
                    ).order_by(ChangeOperation.created_at.desc())
                )
                if publish_operation is None:
                    raise StaleContextDraftError(
                        "current published ContextPage version has no publish record"
                    )
                # Name the audit by what it recorded -- this version, published
                # by this change set -- never by being the page's newest one.
                # `created_at` is wall-clock time, which is not monotonic (NTP
                # or hypervisor time steps, a resumed VM, app nodes whose
                # clocks differ by more than the gap between two publishes), so
                # the previous publish's audit can carry the later timestamp
                # and would be returned for this version's replay.
                audit_event = session.scalar(
                    select(AuditEvent)
                    .where(
                        AuditEvent.workspace_id == workspace_id,
                        AuditEvent.action == "context_page.draft.publish",
                        AuditEvent.target_kind == "context_page",
                        AuditEvent.target_id == page.id,
                        AuditEvent.payload["version_id"].as_string() == str(version.id),
                        AuditEvent.payload["change_set_id"].as_string()
                        == str(publish_operation.change_set_id),
                    )
                    .order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc())
                    .limit(1)
                )
                if audit_event is None:
                    raise StaleContextDraftError(
                        "current published ContextPage version has no publish audit"
                    )
                previous_id = parse_uuid_or_none(
                    audit_event.payload.get("previous_published_version_id")
                )
                record_context_decision(
                    session,
                    action="replay",
                    page=page,
                    version=version,
                    context_version_writer=self.context_version_writer,
                    reason=request.reason,
                    existing_change_set=get_in_workspace(
                        session,
                        ChangeSet,
                        workspace_id=workspace_id,
                        resource_id=publish_operation.change_set_id,
                    ),
                    existing_audit_event=audit_event,
                )
                return PublishContextPageResult(
                    page_id=page.id,
                    published_version_id=version.id,
                    previous_published_version_id=previous_id,
                    change_set_id=publish_operation.change_set_id,
                    audit_event_id=audit_event.id,
                    findings=[
                        DraftReviewReason(
                            code=finding.rule_id,
                            message=body_relative_message(
                                finding.suggested_action or finding.rule_id,
                                version.body_md,
                            ),
                        )
                        for finding in publish_floor_findings(
                            version.body_md, registry=self.body_preparer.registry
                        )
                    ],
                )
            assert_context_publish_candidate(
                session,
                page=page,
                version=version,
                require_latest_draft=True,
                allow_chain_ancestor=publish_chain_ancestor,
            )
            if version.version_status not in {"draft", "closed", "superseded_snapshot"}:
                raise RejectedByPolicyError(
                    "only a Context draft or commit can publish"
                )
            workspace = self._require_workspace(session, workspace_id)
            # The objective floor is rechecked at the one place that moves the
            # published pointer. Everything upstream can be wrong or stale -- an
            # approval recorded before the body was revised, a review row that
            # should not exist -- and none of it may put a malformed body live.
            findings = [
                DraftReviewReason(
                    code=finding.rule_id,
                    message=body_relative_message(
                        finding.suggested_action or finding.rule_id,
                        version.body_md,
                    ),
                )
                for finding in publish_floor_findings(
                    version.body_md, registry=self.body_preparer.registry
                )
            ]
            if findings and not publish_despite_findings:
                # Carry the defects out with the refusal: the author is looking
                # at the editor and needs the line to go fix, not just a "no".
                raise RejectedByPolicyError(
                    "cannot publish a draft whose body has a format error",
                    warnings=[
                        EnvelopeWarning(
                            code="lint_publish_blocked",
                            message=f"Not published. {finding.message}",
                        )
                        for finding in findings
                    ],
                )
            risk_resolution = self.risk_resolver.resolve(
                workspace=workspace,
                event="context_publish",
                signals={"review_required": True},
            )

            was_archived = page.lifecycle_status == "archived"
            # Inherited placement fields do not override moves made in the
            # tree. Capture an explicit return before publication consumes it.
            placement_reasserted = metadata_for(page, version).placement_reasserted
            previous_metadata = metadata_for(
                page,
                get_in_workspace(
                    session,
                    ContextPageVersion,
                    workspace_id=workspace_id,
                    resource_id=page.current_published_version_id,
                )
                if page.current_published_version_id
                else None,
            )
            recorded = record_context_decision(
                session,
                action="publish",
                page=page,
                version=version,
                context_version_writer=self.context_version_writer,
                actor=self.actor_context,
                actor_kind=actor_kind,
                actor_id=actor_id,
                reason=request.reason,
                risk_level=risk_resolution.risk_level,
                audit_service=self.audit_service,
                self_origins=self.body_preparer.self_origins,
                review_decision_id=review_decision_id,
            )
            previous_published_version_id = recorded.previous_published_version_id
            change_set, audit_event = recorded.change_set, recorded.audit_event
            published_metadata = metadata_for(page, version)
            placement_changed = (
                placement_reasserted
                or published_metadata.placement_parent_node_id
                != previous_metadata.placement_parent_node_id
            )
            # Publishing an archived page (draft created before the folder
            # cascade archived it, then approved) resurrects it — revive its
            # tree node too, or it becomes a searchable-but-tree-invisible
            # ghost (B-8). A title change syncs the node label; only a changed
            # placement moves a node the tree may have moved since.
            if (
                was_archived
                or placement_changed
                or published_metadata.title != previous_metadata.title
            ):
                PageService._ensure_context_tree_placement(
                    session=session,
                    workspace_id=workspace_id,
                    page=page,
                    parent_id=page.placement_parent_node_id,
                    actor_kind=actor_kind,
                    actor_id=actor_id,
                    move_existing=placement_changed,
                )
            change_set.status = "applied"
            # The publishing draft's own change sets move approved -> applied:
            # their reviewed change is now the live published content.
            for review in draft_reviews:
                draft_change_set = get_in_workspace(
                    session,
                    ChangeSet,
                    workspace_id=workspace_id,
                    resource_id=review.change_set_id,
                )
                if (
                    draft_change_set is not None
                    and draft_change_set.status == "approved"
                ):
                    draft_change_set.status = "applied"
            session.flush()
            self._refresh_page_links(session, page=page, version=version)
            process_page_publish_maintenance(
                session,
                page=page,
                published_version_id=version.id,
                reason=request.reason,
            )
            self._enqueue_embed(
                session,
                page=page,
                version=version,
                marker="published",
                decision_id=review_decision_id,
            )
            return PublishContextPageResult(
                page_id=page.id,
                published_version_id=version.id,
                previous_published_version_id=previous_published_version_id,
                change_set_id=change_set.id,
                audit_event_id=audit_event.id,
                findings=findings,
            )

    def _require_workspace(self, session: Session, workspace_id: UUID) -> Workspace:
        workspace = session.get(Workspace, workspace_id)
        if workspace is None:
            raise ReadNotFoundError("workspace not found")
        return workspace

    @staticmethod
    def _reviews_for_version(
        session: Session,
        version: ContextPageVersion,
        *,
        only_open: bool = False,
    ) -> list[ReviewItem]:
        """Select source reviews directly, without a growing list of save IDs."""
        produced_version = (
            select_in_workspace(
                ChangeOperation,
                workspace_id=version.workspace_id,
                conditions=(
                    ChangeOperation.change_set_id == ReviewItem.change_set_id,
                    ChangeOperation.target_type == "context_page",
                    ChangeOperation.target_id == version.page_id,
                    ChangeOperation.diff_ref == context_version_ref(version.id),
                ),
            )
            .with_only_columns(ChangeOperation.id)
            .correlate(ReviewItem)
            .exists()
        )
        conditions = [
            produced_version
            | (
                ReviewItem.change_set_id == version.change_set_id
                if version.change_set_id
                else False
            )
        ]
        if only_open:
            conditions.append(ReviewItem.status.in_(("pending", "changes_requested")))
        # Latest first, the order the reader projects a draft's review in, so
        # a publish that approves "the open review" approves the shown one.
        reviews = session.scalars(
            select_in_workspace(
                ReviewItem,
                workspace_id=version.workspace_id,
                conditions=conditions,
            ).order_by(ReviewItem.created_at.desc(), ReviewItem.id.desc())
        ).all()
        return [
            review
            for review in reviews
            if not (
                isinstance(
                    correction := (review.risk_signals or {}).get(
                        "migration_parent_repaired"
                    ),
                    dict,
                )
                and correction.get("inspection_only")
            )
        ]

    def _get_or_create_page(
        self,
        session: Session,
        workspace_id: UUID,
        title: str,
        page_type: str,
        actor_kind: str,
        actor_id: str,
        actor_role: str,
        force_new_page: bool = False,
    ) -> tuple[ContextPage, bool]:
        if not force_new_page:
            actor = ActorContext(
                actor_kind=actor_kind,
                actor_id=actor_id,
                workspace_role=actor_role,
                role=actor_role,
                workspace_id=workspace_id,
            )
            # Detect occupancy independently of visibility so a hidden draft
            # cannot produce a duplicate "-2" page. Reuse is a separate,
            # actor-visible decision: finding a name is not authorization to
            # move the occupying page's editable head.
            match = unique_visible_page_name_match(
                session,
                workspace_id,
                name=title,
                actor=actor,
                include_unpublished=True,
            )
            if match is not None:
                from backend.policy.trust_boundaries import actor_can_read_drafts

                if (
                    match.version.id != match.page.current_published_version_id
                    and not actor_can_read_drafts(actor)
                ):
                    raise PageNameOccupiedError()
                return match.page, False
        base_slug = unicodedata.normalize("NFKC", slugify(title))[:64].rstrip("-")
        base_slug = base_slug or "context-page"
        slug = base_slug
        suffix = 2
        while True:
            page = get_page_by_slug_for_update(session, workspace_id, slug)
            if page is not None:
                if page.title == title and not force_new_page:
                    return page, False
                suffix_text = f"-{suffix}"
                slug = f"{base_slug[: 64 - len(suffix_text)].rstrip('-')}{suffix_text}"
                suffix += 1
                continue
            page = ContextPage(
                workspace_id=workspace_id,
                slug=slug,
                title=title,
                page_type=page_type,
                lifecycle_status="draft",
                created_by_actor_type=actor_kind,
                created_by_actor_id=parse_uuid_or_none(actor_id),
            )
            try:
                with session.begin_nested():
                    session.add(page)
                    session.flush()
            except IntegrityError:
                # Concurrent first-touch already inserted this slug
                # (uq_page_ws_slug; Postgres READ COMMITTED — FOR UPDATE
                # cannot lock an absent row). Re-read the surviving row and
                # converge on it, or keep uniquifying when its title differs.
                if page in session:
                    session.expunge(page)
                existing = get_page_by_slug_for_update(session, workspace_id, slug)
                if existing is None:
                    raise
                if existing.title == title and not force_new_page:
                    return existing, False
                suffix_text = f"-{suffix}"
                slug = f"{base_slug[: 64 - len(suffix_text)].rstrip('-')}{suffix_text}"
                suffix += 1
                continue
            return page, True

    @staticmethod
    def _is_strict(workspace: Workspace) -> bool:
        return workspace.citation_policy.get("strictness") == "strict"

    @staticmethod
    def _citation_warnings(
        workspace: Workspace,
        citations: list[CitationInput],
    ) -> list[str]:
        if citations:
            return []
        if workspace.citation_policy.get("strictness") in {"standard", "strict"}:
            return ["citation_missing"]
        return []

    @staticmethod
    def _workflow_warnings(citations: list[CitationInput]) -> list[str]:
        if any(citation.created_via == "manual_input" for citation in citations):
            return ["workflow_sequence_incomplete"]
        return []

    @staticmethod
    def _dead_end_warnings(
        session: Session,
        citations: list[CitationInput],
    ) -> list[str]:
        """Warn when a context_page citation targets a page that does not
        transitively reach a raw source — a provenance dead-end (Codex #15).

        Surfaced as a (non-blocking) warning so ungrounded context-to-context
        chains are visible to review without rejecting otherwise-valid writes.
        """
        for citation in citations:
            if citation.citation_type != "context_page":
                continue
            version_id = citation.cited_context_page_version_id
            if version_id is None:
                continue
            if not ContextWriteService._has_raw_lineage(session, version_id, set()):
                return ["provenance_dead_end"]
        return []

    @staticmethod
    def _has_raw_lineage(
        session: Session,
        version_id: UUID,
        visited: set[UUID],
    ) -> bool:
        """True if ``version_id`` transitively reaches a raw_source/derived
        artifact citation. Cycle-safe via ``visited``."""
        if version_id in visited:
            return False
        visited.add(version_id)
        claim_ids = session.scalars(
            select(ContextClaim.id).where(ContextClaim.page_version_id == version_id)
        ).all()
        target_ids = [version_id, *claim_ids]
        citations = session.scalars(
            select(ContextCitation).where(ContextCitation.target_id.in_(target_ids))
        ).all()
        for citation in citations:
            if citation.citation_type in ("raw_source", "derived_artifact"):
                return True
            cited = citation.cited_context_page_version_id
            if (
                citation.citation_type == "context_page"
                and cited is not None
                and ContextWriteService._has_raw_lineage(session, cited, visited)
            ):
                return True
        return False

    def _insert_version(
        self,
        session: Session,
        page: ContextPage,
        parent_version_id: UUID | None,
        body: PreparedBody,
        actor_kind: str,
        actor_id: str,
        change_set_id: UUID,
    ) -> ContextPageVersion:
        try:
            version = insert_version(
                session,
                page_id=page.id,
                parent_version_id=parent_version_id,
                body=body,
                actor_kind=actor_kind,
                actor_id=actor_id,
                version_status="draft",
                graph_status="linear",
                change_set_id=change_set_id,
                context_media_repository=(
                    self.context_media_repository_factory(session)
                    if self.context_media_repository_factory is not None
                    else None
                ),
            )
            from backend.services.context.draft_workflow import (
                metadata_dict,
                metadata_for,
            )

            # Prepared values override the source snapshot; an explicit empty
            # tag or alias list is a value, only None means "not supplied".
            metadata = metadata_dict(metadata_for(page, None))
            for field in ("title", "page_type", "tags", "aliases"):
                value = getattr(body.metadata, field)
                if value is not None and value != "":
                    metadata[field] = (
                        list(value) if field in {"tags", "aliases"} else value
                    )
            version.page_metadata = metadata
            return version
        except MarkdownMediaPolicyError as exc:
            raise RejectedByPolicyError(str(exc), error_code=exc.error_code) from exc
        except ContextMediaError as exc:
            raise RejectedByPolicyError(str(exc), error_code=exc.error_code) from exc
        except ValueError as exc:
            if "dtx-media://asset/" in body.body:
                raise RejectedByPolicyError(
                    str(exc),
                    error_code=MarkdownMediaPolicyError.error_code,
                ) from exc
            raise

    def _lock_context_media_usage_intent(
        self,
        session: Session,
        workspace_id: UUID,
    ) -> None:
        """Acquire the media Usage intent before any ContextPage row lock."""

        if self.context_media_repository_factory is None:
            return
        self.context_media_repository_factory(session).lock_workspace_for_usage(
            workspace_id
        )

    @staticmethod
    def _insert_claim(
        session: Session,
        version: ContextPageVersion,
        body_markdown: str,
        has_citation: bool,
    ) -> ContextClaim:
        claim = ContextClaim(
            workspace_id=version.workspace_id,
            page_version_id=version.id,
            claim_text=first_claim_text(body_markdown),
            location_in_page={"kind": "whole_page"},
            claim_type="summary",
            confidence="unknown",
            status="active",
            is_core=not has_citation,
            created_by_actor_type=version.actor_type,
        )
        session.add(claim)
        session.flush()
        return claim

    def _insert_citations(
        self,
        session: Session,
        workspace_id: UUID,
        version: ContextPageVersion,
        claim: ContextClaim,
        citations: list[CitationInput],
    ) -> None:
        for citation_input in citations:
            self._validate_citation_ref(
                session,
                workspace_id,
                citation_input,
                media_installer_factory=self.media_installer_factory,
            )
            citation = ContextCitation(
                workspace_id=workspace_id,
                target_kind=citation_input.target_kind,
                target_id=claim.id
                if citation_input.target_kind == "context_claim"
                else version.id,
                target_location=citation_input.target_locator or {},
                library_item_version_id=citation_input.library_item_version_id,
                library_artifact_id=citation_input.library_artifact_id,
                cited_context_page_version_id=(
                    citation_input.cited_context_page_version_id
                ),
                location=citation_input.location or {},
                snippet=citation_input.snippet,
                citation_type=citation_input.citation_type,
                verification_status="weak",
                created_via=citation_input.created_via,
                created_by_actor_type=version.actor_type,
            )
            session.add(citation)

    @staticmethod
    def _validate_citation_ref(
        session: Session,
        workspace_id: UUID,
        citation: CitationInput,
        *,
        media_installer_factory: Callable[[Session, UUID], object] | None = None,
    ) -> None:
        if citation.citation_type == "raw_source":
            version = get_in_workspace(
                session,
                LibraryItemVersion,
                workspace_id=workspace_id,
                resource_id=citation.library_item_version_id,
            )
            source = (
                get_in_workspace(
                    session,
                    LibraryItem,
                    workspace_id=workspace_id,
                    resource_id=version.library_item_id,
                )
                if version
                else None
            )
            if source is None or version is None:
                raise ReadNotFoundError("source version not found")
            canonical_version = (
                get_canonical_library_version(session, source) if source else None
            )
            if canonical_version is None or canonical_version.id != version.id:
                ContextWriteService._promote_legacy_inline_citation_source(
                    session=session,
                    source=source,
                    version=version,
                    media_installer_factory=media_installer_factory,
                )
                canonical_version = get_canonical_library_version(session, source)
            if canonical_version is None or canonical_version.id != version.id:
                raise ReadNotFoundError("source version not found")
            return
        if citation.citation_type == "derived_artifact":
            artifact = get_in_workspace(
                session,
                LibraryArtifact,
                workspace_id=workspace_id,
                resource_id=citation.library_artifact_id,
            )
            version = (
                get_in_workspace(
                    session,
                    LibraryItemVersion,
                    workspace_id=workspace_id,
                    resource_id=artifact.library_item_version_id,
                )
                if artifact
                else None
            )
            source = (
                get_in_workspace(
                    session,
                    LibraryItem,
                    workspace_id=workspace_id,
                    resource_id=version.library_item_id,
                )
                if version
                else None
            )
            if (
                source is None
                or artifact is None
                or not canonical_library_artifact_belongs_to_item(
                    session,
                    item=source,
                    artifact_id=artifact.id,
                )
            ):
                raise ReadNotFoundError("source artifact not found")
            return
        cited = get_in_workspace(
            session,
            ContextPageVersion,
            workspace_id=workspace_id,
            resource_id=citation.cited_context_page_version_id,
        )
        page = (
            get_in_workspace(
                session,
                ContextPage,
                workspace_id=workspace_id,
                resource_id=cited.page_id,
            )
            if cited
            else None
        )
        if page is None:
            raise ReadNotFoundError("cited context page version not found")

    @staticmethod
    def _promote_legacy_inline_citation_source(
        *,
        session: Session,
        source: LibraryItem,
        version: LibraryItemVersion,
        media_installer_factory: Callable[[Session, UUID], object] | None = None,
    ) -> None:
        """Synchronously finish only the old trusted inline-text write lane.

        Legacy callers register raw text and cite the returned version in one
        transaction. The binary/converter lane remains asynchronous and must
        never gain canonical visibility through this compatibility bridge.
        """

        if (
            source.lifecycle_status in EXCLUDED_LIBRARY_LIFECYCLE_STATUSES
            or version.processing_status != "pending"
            or version.source_blob_id is not None
            or version.selected_conversion_attempt_id is not None
            or version.raw_storage_ref is None
            or not version.raw_storage_ref.startswith(INLINE_TEXT_PREFIX)
        ):
            return
        if media_installer_factory is None:
            raise RuntimeError(
                "ContextWriteService requires media_installer_factory to "
                "promote a pending inline-text Library source"
            )
        extraction_job = session.scalar(
            select(Job).where(
                Job.workspace_id == source.workspace_id,
                Job.job_type == "extraction",
                Job.idempotency_key == str(version.id),
            )
        )
        from backend.services.library.extraction_service import (
            ExtractionError,
            ExtractionService,
        )

        try:
            ExtractionService(
                media_installer_factory=media_installer_factory,
            ).extract_library_item_version(
                session=session,
                library_item_version_id=version.id,
                job=extraction_job,
            )
        except ExtractionError:
            # The ordinary canonical check below returns the public not-found
            # result; extraction already persisted safe failure provenance.
            return

    @staticmethod
    def _create_change_set(
        session: Session,
        workspace_id: UUID,
        reason: str,
        trigger_type: str,
        actor_kind: str,
        actor_id: str,
        risk_level: str,
        cite_call_skipped: bool,
        origin_chat_session_id: UUID | None = None,
    ) -> ChangeSet:
        change_set = ChangeSet(
            workspace_id=workspace_id,
            reason=reason,
            trigger_type=trigger_type,
            actor_type=actor_kind,
            actor_id=parse_uuid_or_none(actor_id),
            # T15/F2: origin chat session for chat_owner review routing,
            # resolved lookup-only from the conversation token (Option A). NULL
            # is expected on the first write of a brand-new conversation (the
            # chat session row is created later by trace capture) and for
            # non-MCP/human writes with no token — chat_owner routing falls
            # back to unavailable for those changes.
            origin_chat_session_id=origin_chat_session_id,
            status="draft_created",
            risk_level=risk_level,
            cite_call_skipped=cite_call_skipped,
        )
        session.add(change_set)
        session.flush()
        return change_set

    @staticmethod
    def _create_review_item(
        session: Session,
        workspace_id: UUID,
        change_set_id: UUID,
        risk_level: str,
        decision_summary: str,
        risk_resolution: ReviewRiskResolution | None = None,
        # I18N-08a: a stable code for a fixed-copy `decision_summary`, so the
        # frontend can localize it. Leave unset for caller-supplied free text
        # (e.g. `risk_notes`) that has no fixed translation -- the frontend
        # falls back to `decision_summary` whenever this is None.
        decision_summary_code: str | None = None,
    ) -> ReviewItem:
        review = ReviewItem(
            workspace_id=workspace_id,
            change_set_id=change_set_id,
            review_type="context_update",
            status="pending",
            risk_level=risk_level,
            **review_risk_snapshot(risk_resolution),
            decision_summary=decision_summary,
            decision_summary_code=decision_summary_code,
        )
        session.add(review)
        session.flush()
        return review

    @staticmethod
    def _validate_media_markdown(body_markdown: str) -> tuple[UUID, ...]:
        try:
            return validate_markdown_media_policy(body_markdown)
        except MarkdownMediaPolicyError as exc:
            raise RejectedByPolicyError(str(exc), error_code=exc.error_code) from exc

    def _sync_media_usage_for_publish(
        self,
        *,
        session: Session,
        page: ContextPage,
        version: ContextPageVersion,
    ) -> None:
        references = self._validate_media_markdown(version.body_md)
        if self.context_media_repository_factory is None:
            if references:
                raise RejectedByPolicyError(
                    "Context media references require an available Usage writer.",
                    error_code=MarkdownMediaPolicyError.error_code,
                )
            return
        try:
            SyncVersionUsage().execute(
                self.context_media_repository_factory(session),
                workspace_id=page.workspace_id,
                page_id=page.id,
                page_version_id=version.id,
                body_markdown=version.body_md,
            )
        except MarkdownMediaPolicyError as exc:
            raise RejectedByPolicyError(str(exc), error_code=exc.error_code) from exc
        except ContextMediaError as exc:
            raise RejectedByPolicyError(str(exc), error_code=exc.error_code) from exc

    @staticmethod
    def _write_draft_metadata_patch(
        page: ContextPage,
        request: WriteDraftRequest,
    ) -> dict:
        patch: dict = {}
        if request.page_type != page.page_type:
            patch["page_type"] = request.page_type
        if (
            request.placement_parent_node_id is not None
            and request.placement_parent_node_id != page.placement_parent_node_id
        ):
            patch["placement_parent_node_id"] = str(request.placement_parent_node_id)
        return patch

    def _record_metadata_patch(
        self,
        session: Session,
        change_set_id: UUID,
        page: ContextPage,
        version: ContextPageVersion,
        metadata_patch: dict | PageMetadataPatch | None,
    ) -> None:
        from backend.services.context.draft_workflow import metadata_dict, metadata_for

        patch = (
            metadata_patch.model_dump(mode="json", exclude_none=True)
            if isinstance(metadata_patch, PageMetadataPatch)
            else dict(metadata_patch or {})
        )
        metadata = metadata_for(page, version)
        stored = metadata_dict(metadata)
        if (
            "placement_parent_node_id" in patch
            and parse_uuid_or_none(patch["placement_parent_node_id"])
            != metadata.placement_parent_node_id
        ):
            stored.pop("placement_reasserted", None)
        stored.update(patch)
        version.page_metadata = stored


# D-3: thresholds for the update-event classifier below. This is a
# WHITELIST -- the default measured event is always "context_full_rewrite"
# (medium); a change only measures as "context_partial_update" (low) when it
# is provably small along every dimension checked.
_HEADING_LINE_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_STRICT_APPEND_MAX_CHARS = 8192
_SMALL_EDIT_MAX_CHANGED_CHARS = 1024
_SMALL_EDIT_MAX_RATIO = 0.10
_SMALL_EDIT_MAX_SECTIONS = 1


def _measure_update_event(
    before_raw: str,
    after_raw: str,
) -> str:
    """Classify what an update ACTUALLY did.

    This measures the real delta between the stored base body and the body
    about to be persisted: `context_partial_update` only for a provably small
    change, `context_full_rewrite` for everything else (see module constants
    above for the exact whitelist thresholds).
    """
    if before_raw == after_raw:
        return "context_partial_update"

    # Whole delta lives in the tail: the entire unchanged prefix matches, so
    # nothing outside the appended tail could have been touched.
    if after_raw.startswith(before_raw):
        appended_chars = len(after_raw) - len(before_raw)
        return (
            "context_partial_update"
            if appended_chars <= _STRICT_APPEND_MAX_CHARS
            else "context_full_rewrite"
        )

    before_n = canonicalize_markdown(before_raw)
    after_n = canonicalize_markdown(after_raw)
    if before_n == after_n:
        # Only line-ending / trailing-whitespace churn survives
        # canonicalization, so it is not a semantic-content risk by itself.
        return "context_partial_update"

    before_lines = before_n.splitlines(keepends=True)
    after_lines = after_n.splitlines(keepends=True)
    prefix_lines = 0
    shared_line_count = min(len(before_lines), len(after_lines))
    while (
        prefix_lines < shared_line_count
        and before_lines[prefix_lines] == after_lines[prefix_lines]
    ):
        prefix_lines += 1
    suffix_lines = 0
    while (
        suffix_lines < shared_line_count - prefix_lines
        and before_lines[len(before_lines) - suffix_lines - 1]
        == after_lines[len(after_lines) - suffix_lines - 1]
    ):
        suffix_lines += 1
    before_middle_end = len(before_lines) - suffix_lines
    after_middle_end = len(after_lines) - suffix_lines
    middle_opcodes = difflib.SequenceMatcher(
        a=before_lines[prefix_lines:before_middle_end],
        b=after_lines[prefix_lines:after_middle_end],
        # Repeated-line pages make autojunk=False quadratic under the page row
        # lock. Ignoring popular lines can only coarsen hunks here; the
        # whitelist then counts more changed characters/sections and falls
        # back to full_rewrite, never to a lower-risk classification.
        autojunk=True,
    ).get_opcodes()
    opcodes = [
        (
            tag,
            i1 + prefix_lines,
            i2 + prefix_lines,
            j1 + prefix_lines,
            j2 + prefix_lines,
        )
        for tag, i1, i2, j1, j2 in middle_opcodes
    ]

    changed_chars = _diff_hunk_chars(before_lines, after_lines, opcodes)
    ratio = changed_chars / max(1, len(before_n))
    before_sections = _section_index_by_line(before_lines)
    changed_sections = _diff_touched_sections(opcodes, before_sections)
    structure_changed = _headings(before_n) != _headings(after_n)
    small_in_place_edit = (
        changed_chars <= _SMALL_EDIT_MAX_CHANGED_CHARS
        and ratio <= _SMALL_EDIT_MAX_RATIO
        and changed_sections <= _SMALL_EDIT_MAX_SECTIONS
        and not structure_changed
    )
    return "context_partial_update" if small_in_place_edit else "context_full_rewrite"


def _diff_hunk_chars(
    before_lines: list[str],
    after_lines: list[str],
    opcodes: list[tuple[str, int, int, int, int]],
) -> int:
    """Sum of deleted + inserted characters across non-equal diff hunks.

    Counted per whole line within each hunk rather than per changed
    character inside a line: cheap on large bodies (avoids a char-level
    diff over up to BODY_MD_MAX_LENGTH characters) and it only ever
    overcounts, which biases toward the safer "full_rewrite" classification
    rather than under-counting a real change as small.
    """
    changed = 0
    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal":
            continue
        changed += sum(len(line) for line in before_lines[i1:i2])
        changed += sum(len(line) for line in after_lines[j1:j2])
    return changed


def _section_index_by_line(lines: list[str]) -> list[int]:
    """Section id (0 = preamble) each line belongs to, by heading boundary."""
    section_of = []
    current = 0
    for line in lines:
        if _HEADING_LINE_RE.match(line):
            current += 1
        section_of.append(current)
    return section_of


def _insertion_anchor_section(sections: list[int], i1: int) -> int:
    """Section a pure insertion (no before-lines consumed) attaches to."""
    if i1 < len(sections):
        return sections[i1]
    return sections[-1] if sections else 0


def _diff_touched_sections(
    opcodes: list[tuple[str, int, int, int, int]],
    before_sections: list[int],
) -> int:
    touched: set[int] = set()
    for tag, i1, i2, _j1, _j2 in opcodes:
        if tag == "equal":
            continue
        if i1 < i2:
            touched.update(before_sections[i1:i2])
        else:
            touched.add(_insertion_anchor_section(before_sections, i1))
    return len(touched)


def _headings(text: str) -> list[str]:
    return [line.rstrip() for line in text.splitlines() if _HEADING_LINE_RE.match(line)]


def slugify(title: str) -> str:
    normalized = unicodedata.normalize("NFKC", title).lower()
    slug = re.sub(r"[\W_]+", "-", normalized).strip("-")
    return slug or "context-page"


def first_claim_text(body_markdown: str) -> str:
    for line in body_markdown.splitlines():
        stripped = line.strip().lstrip("#").strip()
        if stripped:
            return stripped[:500]
    return "Untitled claim"
