"""One-time account setup from protected Render environment variables."""
import logging
import os
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .database import SessionLocal
from .models import AuditEvent, BootstrapEvent, Organization, User
from .security import hash_password

ROLES = {"Administrator", "FDE Engineer", "SME Reviewer", "Release Approver", "Viewer"}
logger = logging.getLogger(__name__)


def apply_environment_bootstrap(db: Session, env: dict[str, str]) -> bool:
    setup_id = env.get("SINAMONT_BOOTSTRAP_ID", "").strip()
    if not setup_id:
        return False
    if len(setup_id) > 100:
        raise RuntimeError("SINAMONT_BOOTSTRAP_ID must be 100 characters or fewer")
    if db.scalar(select(BootstrapEvent.id).where(BootstrapEvent.bootstrap_id == setup_id)):
        return False

    org_name = env.get("SINAMONT_BOOTSTRAP_ORG", "SINAMONT org").strip()
    admin_email = env.get("SINAMONT_BOOTSTRAP_ADMIN_EMAIL", "").strip().lower()
    admin_name = env.get("SINAMONT_BOOTSTRAP_ADMIN_NAME", "").strip()
    admin_password = env.get("SINAMONT_BOOTSTRAP_ADMIN_PASSWORD", "")
    reset = env.get("SINAMONT_BOOTSTRAP_RESET_EXISTING", "false").strip().lower() in {"1", "true", "yes"}
    if not org_name or not admin_email or not admin_name or len(admin_password) < 12:
        raise RuntimeError("Account bootstrap requires org, admin email/name, and an admin password of at least 12 characters")

    second_email = env.get("SINAMONT_BOOTSTRAP_SECOND_EMAIL", "").strip().lower()
    second_name = env.get("SINAMONT_BOOTSTRAP_SECOND_NAME", "").strip()
    second_role = env.get("SINAMONT_BOOTSTRAP_SECOND_ROLE", "SME Reviewer").strip()
    second_password = env.get("SINAMONT_BOOTSTRAP_SECOND_PASSWORD", "")
    if second_email and (not second_name or len(second_password) < 12 or second_role not in ROLES):
        raise RuntimeError("Second account needs a name, a supported role, and a password of at least 12 characters")

    org = db.scalar(select(Organization).where(func.lower(Organization.name) == org_name.lower()))
    if not org:
        org = Organization(name=org_name)
        db.add(org)
        db.flush()

    def provision(email: str, name: str, password: str, role: str):
        user = db.scalar(select(User).where(User.organization_id == org.id, func.lower(User.email) == email))
        action = "created"
        if user:
            if not reset:
                raise RuntimeError(f"Account {email} already exists. Set SINAMONT_BOOTSTRAP_RESET_EXISTING=true to explicitly reset it")
            user.password_hash = hash_password(password)
            user.name = name
            user.role = role
            user.active = True
            action = "reset"
        else:
            user = User(organization_id=org.id, email=email, name=name, role=role, password_hash=hash_password(password), active=True)
            db.add(user)
            db.flush()
        db.add(AuditEvent(organization_id=org.id, actor_id=None, entity_type="user", entity_id=user.id,
                          event=f"bootstrap_{action}", details={"email": email, "role": role}))

    provision(admin_email, admin_name, admin_password, "Administrator")
    if second_email:
        provision(second_email, second_name, second_password, second_role)
    db.add(BootstrapEvent(bootstrap_id=setup_id))
    db.flush()
    return True


def bootstrap_from_environment() -> bool:
    if not os.getenv("SINAMONT_BOOTSTRAP_ID"):
        return False
    with SessionLocal.begin() as db:
        completed = apply_environment_bootstrap(db, dict(os.environ))
    if completed:
        logger.info("One-time account bootstrap completed successfully")
    return completed
