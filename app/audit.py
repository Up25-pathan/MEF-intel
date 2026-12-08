from sqlalchemy.orm import Session
from .models import AuditEvent, User


def record(db: Session, user: User, entity_type: str, entity_id: str, event: str, details: dict | None = None):
    db.add(AuditEvent(organization_id=user.organization_id, actor_id=user.id, entity_type=entity_type,
                      entity_id=entity_id, event=event, details=details or {}))
