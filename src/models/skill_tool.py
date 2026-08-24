from __future__ import annotations

from sqlalchemy import Boolean, Column, ForeignKey, Integer, Text, UniqueConstraint

from db.database import Base


class SkillTool(Base):
    __tablename__ = "skill_tool"

    id = Column(Integer, primary_key=True, index=True)

    skill_id = Column(
        Integer,
        ForeignKey("skills.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    tool_id = Column(
        Integer,
        ForeignKey("tool.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    is_enabled = Column(Boolean, nullable=False, default=True)

    # Per-skill leidraad voor déze tool (Skill Wizard, issue "per Tool moet ik
    # instructies kunnen opgeven"): hoe de agent de tool binnen deze skill
    # hoort te gebruiken. Rendert als `skill rules:` in het tool-manifest.
    # Nullable — schema_reconciler voegt de kolom automatisch toe bij boot.
    instructions = Column(Text, nullable=True)

    __table_args__ = (
        UniqueConstraint("skill_id", "tool_id", name="uq_skill_tool"),
    )