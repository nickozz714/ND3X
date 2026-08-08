# app/repositories/notification_recipient_repository.py

from sqlalchemy.orm import Session

from models.notification_recipient import NotificationRecipient
from schemas.notification_recipient import (
    NotificationRecipientCreate,
    NotificationRecipientUpdate,
)


class NotificationRecipientRepository:
    """Org+project-gescoped (fase 6/7): project_id NULL = org-breed; zonder
    scope-argumenten ongescoped (interne callers zoals de notifier)."""

    def __init__(self, db: Session, org_id: int | None = None, project_id: str | None = None):
        self.db = db
        self.org_id = org_id
        self.project_id = project_id

    def _scoped(self):
        q = self.db.query(NotificationRecipient)
        if self.org_id is not None:
            q = q.filter((NotificationRecipient.org_id == self.org_id) | (NotificationRecipient.org_id.is_(None)))
        if self.project_id:
            q = q.filter((NotificationRecipient.project_id == self.project_id) | (NotificationRecipient.project_id.is_(None)))
        return q

    def get_all(self) -> list[NotificationRecipient]:
        return (
            self._scoped()
            .order_by(NotificationRecipient.id.desc())
            .all()
        )

    def get_active(self) -> list[NotificationRecipient]:
        return (
            self._scoped()
            .filter(NotificationRecipient.is_active.is_(True))
            .order_by(NotificationRecipient.id.desc())
            .all()
        )

    def get_by_id(self, recipient_id: int) -> NotificationRecipient | None:
        return (
            self._scoped()
            .filter(NotificationRecipient.id == recipient_id)
            .first()
        )

    def create(
        self,
        data: NotificationRecipientCreate,
    ) -> NotificationRecipient:
        recipient = NotificationRecipient(
            org_id=self.org_id,
            project_id=self.project_id,
            name=data.name,
            email=str(data.email),
            is_active=data.is_active,
        )

        self.db.add(recipient)
        self.db.commit()
        self.db.refresh(recipient)

        return recipient

    def update(
        self,
        recipient_id: int,
        data: NotificationRecipientUpdate,
    ) -> NotificationRecipient | None:
        recipient = self.get_by_id(recipient_id)

        if not recipient:
            return None

        update_data = data.model_dump(exclude_unset=True)

        for field, value in update_data.items():
            setattr(recipient, field, value)

        self.db.commit()
        self.db.refresh(recipient)

        return recipient

    def delete(self, recipient_id: int) -> bool:
        recipient = self.get_by_id(recipient_id)

        if not recipient:
            return False

        self.db.delete(recipient)
        self.db.commit()

        return True