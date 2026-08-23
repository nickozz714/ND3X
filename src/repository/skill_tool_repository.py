from __future__ import annotations

from sqlalchemy.orm import Session

from models.skill_tool import SkillTool
from models.tool import Tool


class SkillToolRepository:
    def __init__(self, db: Session):
        self.db = db

    def get_for_skill(self, skill_id: int, *, enabled_only: bool = True):
        q = (
            self.db.query(SkillTool, Tool)
            .join(Tool, Tool.id == SkillTool.tool_id)
            .filter(SkillTool.skill_id == skill_id)
        )

        if enabled_only:
            q = q.filter(
                SkillTool.is_enabled == True,
                Tool.is_enabled == True,
            )

        return q.order_by(Tool.name.asc()).all()

    def link(self, *, skill_id: int, tool_id: int, instructions: str | None = None):
        existing = (
            self.db.query(SkillTool)
            .filter(
                SkillTool.skill_id == skill_id,
                SkillTool.tool_id == tool_id,
            )
            .first()
        )

        if existing:
            existing.is_enabled = True
            if instructions is not None:
                existing.instructions = instructions or None
            self.db.commit()
            self.db.refresh(existing)
            return existing

        row = SkillTool(
            skill_id=skill_id,
            tool_id=tool_id,
            is_enabled=True,
            instructions=(instructions or None),
        )
        self.db.add(row)
        self.db.commit()
        self.db.refresh(row)
        return row

    def set_for_skill(self, skill_id: int, items: list[dict]) -> list[SkillTool]:
        """Volledige gewenste toolset in één keer (wizard-submit) — als UPSERT
        die bestaande rij-id's behoudt: promote-check, import/export en
        gateway-scoping verwijzen naar deze rijen, dus delete-all (zoals LabX
        doet) zou daar stille breuken geven. Niet-genoemde koppelingen worden
        verwijderd."""
        existing = {r.tool_id: r for r in
                    self.db.query(SkillTool).filter(SkillTool.skill_id == skill_id).all()}
        wanted_ids = set()
        out: list[SkillTool] = []
        for item in items:
            tool_id = int(item["tool_id"])
            wanted_ids.add(tool_id)
            row = existing.get(tool_id)
            if row is None:
                row = SkillTool(skill_id=skill_id, tool_id=tool_id)
                self.db.add(row)
            row.is_enabled = bool(item.get("is_enabled", True))
            row.instructions = (item.get("instructions") or None)
            out.append(row)
        for tool_id, row in existing.items():
            if tool_id not in wanted_ids:
                self.db.delete(row)
        self.db.commit()
        for row in out:
            self.db.refresh(row)
        return out

    def unlink(self, *, skill_id: int, tool_id: int) -> bool:
        row = (
            self.db.query(SkillTool)
            .filter(
                SkillTool.skill_id == skill_id,
                SkillTool.tool_id == tool_id,
            )
            .first()
        )

        if not row:
            return False

        self.db.delete(row)
        self.db.commit()
        return True