# models/playground.py

from __future__ import annotations

from sqlalchemy import Boolean, Float, ForeignKey, Integer, JSON, String, Text, Index
from sqlalchemy.orm import Mapped, mapped_column

from db.database import Base


class Playground(Base):
    """Een geïsoleerde Docker-werkruimte van een project (docs/PLAYGROUND.md).
    De agent (en straks de terminal) werkt BINNEN de container; /workspace staat
    op een named volume zodat stop/start niets verliest. Gedeeld tussen
    (effectieve) projectleden; de TTL-reaper ruimt verlopen playgrounds op."""
    __tablename__ = "playgrounds"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    project_id: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("assistant_projects.id", ondelete="CASCADE"),
        nullable=False,
    )

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    # creating | running | stopped | error | expired
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="creating")
    image: Mapped[str] = mapped_column(String(255), nullable=False)
    container_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    volume_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_by: Mapped[int | None] = mapped_column(Integer, nullable=True)

    cpu_limit: Mapped[float] = mapped_column(Float, nullable=False, default=1.0)
    mem_limit_mb: Mapped[int] = mapped_column(Integer, nullable=False, default=2048)
    allow_network: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    ttl_hours: Mapped[int] = mapped_column(Integer, nullable=False, default=24)
    expires_at: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # Repositories die bij aanmaak in /workspace zijn gecloond:
    # [{name, url, source: registry|url, authenticated}] — tokens worden NOOIT opgeslagen.
    repos: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # Container-poorten die op localhost gepubliceerd worden (voor API's/MCP-
    # servers die geïsoleerd in de playground draaien): [8000, ...].
    ports: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    # Data-egress-guard: container-output richting het LLM wordt gescreend op
    # klant-/bulkdata (services/playground/data_guard.py). Default AAN.
    data_guard: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Spoor B: lokale-model-tweedecheck (data_guard_llm.py) bovenop de regels —
    # vangt de subtiele aggregatie-staart. Per playground, default AAN.
    llm_guard: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Per-playground ALLOWLIST: bij binding kleedt de gateway de CLI uit tot alleen
    # ND3X-builtins + container-shell. Deze lijsten staan gericht EXTERNE MCP-servers
    # (slugs), specifieke tools (namen) en skills (namen) tóch toe. Leeg = default
    # (volledig uitgekleed). Tools horen bij hun MCP-server (server → tools).
    allowed_mcp: Mapped[list] = mapped_column(JSON, nullable=True, default=list)
    allowed_tools: Mapped[list] = mapped_column(JSON, nullable=True, default=list)
    allowed_skills: Mapped[list] = mapped_column(JSON, nullable=True, default=list)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[str] = mapped_column(String(64), nullable=False)
    last_used_at: Mapped[str | None] = mapped_column(String(64), nullable=True)

    __table_args__ = (
        Index("idx_playgrounds_project", "project_id"),
        Index("idx_playgrounds_status", "status"),
        Index("idx_playgrounds_expires", "expires_at"),
    )
