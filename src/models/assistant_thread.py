# models/assistant_thread.py

from __future__ import annotations

from sqlalchemy import Boolean, ForeignKey, Integer, String, Text, JSON, Index
from sqlalchemy.orm import Mapped, mapped_column, relationship

from db.database import Base

class AssistantProjectModel(Base):
    __tablename__ = "assistant_projects"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    org_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)  # tenant scope (multi-tenancy phase 1)

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Useful for routing/memory decisions
    domain: Mapped[str | None] = mapped_column(String(160), nullable=True)
    status: Mapped[str] = mapped_column(String(40), nullable=False, default="active")
    is_archived: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    # Teams v1 (§8a): "org" = open for every org member (legacy behaviour);
    # "restricted" = only effective members (project_members ∪ assigned teams).
    visibility: Mapped[str] = mapped_column(String(20), nullable=False, default="org")

    # Opt-in prompt/answer logging for this project (privacy-sensitive, default
    # OFF): when enabled, every chat turn's question + answer is recorded in
    # prompt_logs and inspectable in the Usage view. Applies to personal
    # workspaces too — each is its own project with its own switch.
    prompt_logging: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    # Optional references to external systems
    repository_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    local_path: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Flexible future metadata
    metadata_: Mapped[dict] = mapped_column("metadata", JSON, nullable=False, default=dict)

    created_at: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(64), nullable=False)

    threads = relationship(
        "AssistantThreadModel",
        back_populates="project",
        passive_deletes=True,
    )

    __table_args__ = (
        Index("idx_assistant_projects_name", "name"),
        Index("idx_assistant_projects_status", "status"),
        Index("idx_assistant_projects_archived", "is_archived"),
        Index("idx_assistant_projects_domain", "domain"),
    )

class ThreadCategoryModel(Base):
    """User-defined sub-category WITHIN a project to organise chats (multi-tenancy
    phase 7). The sidebar groups a project's threads by category; a NULL
    category_id on a thread means "uncategorised"."""
    __tablename__ = "thread_categories"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("assistant_projects.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_by: Mapped[int | None] = mapped_column(Integer, nullable=True)

    created_at: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(64), nullable=False)

    __table_args__ = (
        Index("idx_thread_categories_project", "project_id"),
        Index("idx_thread_categories_position", "project_id", "position"),
    )


class AssistantThreadModel(Base):
    __tablename__ = "assistant_threads"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    org_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)  # tenant scope (multi-tenancy phase 1)

    title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)

    project_id: Mapped[str | None] = mapped_column(
        String(128),
        ForeignKey("assistant_projects.id", ondelete="SET NULL"),
        nullable=True,
    )

    # Phase 7: optional sub-category within the project (NULL = uncategorised).
    # Deletion of a category keeps its threads and clears this in service code —
    # legacy databases get the column without the FK constraint (add-only reconciler).
    category_id: Mapped[str | None] = mapped_column(
        String(128),
        ForeignKey("thread_categories.id", ondelete="SET NULL"),
        nullable=True,
    )

    # Playground-binding (docs/PLAYGROUND.md, fase 2): gebonden thread → de
    # shell/bestands-tools van de agent voeren uit in die container. Bewust
    # zonder FK (net als org_id): de service cleart de binding bij verwijderen.
    playground_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)

    status: Mapped[str] = mapped_column(String(40), nullable=False, default="active")
    is_archived: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    metadata_: Mapped[dict] = mapped_column("metadata", JSON, nullable=False, default=dict)

    created_at: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(64), nullable=False)
    last_turn_at: Mapped[str | None] = mapped_column(String(64), nullable=True)

    project = relationship(
        "AssistantProjectModel",
        back_populates="threads",
    )

    __table_args__ = (
        Index("idx_assistant_threads_project", "project_id"),
        Index("idx_assistant_threads_category", "category_id"),
        Index("idx_assistant_threads_status", "status"),
        Index("idx_assistant_threads_archived", "is_archived"),
        Index("idx_assistant_threads_updated", "updated_at"),
    )


class AssistantThreadMessageModel(Base):
    __tablename__ = "assistant_thread_messages"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)

    thread_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("assistant_threads.id", ondelete="CASCADE"),
        nullable=False,
    )

    # Only visible user/assistant messages.
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)

    turn_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # User-flagged "important" — forces this message into cognition
    # (memory/belief/curiosity) regardless of the triviality router.
    important: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    # The agent's running commentary (narration + tool steps) that produced this
    # assistant message — so the Claude-Code-style step thread survives a reload.
    steps: Mapped[list | None] = mapped_column(JSON, nullable=True)

    created_at: Mapped[str] = mapped_column(String(64), nullable=False)

    thread = relationship("AssistantThreadModel")

    __table_args__ = (
        Index("idx_thread_messages_thread", "thread_id"),
        Index("idx_thread_messages_thread_seq", "thread_id", "sequence"),
        Index("idx_thread_messages_created", "created_at"),
    )