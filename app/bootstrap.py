from getpass import getpass
from sqlalchemy import func, select
from .database import Base, SessionLocal, engine
from .models import Organization, User
from .security import hash_password
from .config import settings
from .starter import install_starter_library


def main():
    if len(settings.jwt_secret) < 32:
        raise SystemExit("Configure a unique JWT_SECRET of at least 32 characters before creating an administrator.")
    Base.metadata.create_all(bind=engine)
    name = input("Organization name: ").strip()
    email = input("Administrator email: ").strip().lower()
    person = input("Administrator name: ").strip()
    password = getpass("Administrator password (12+ characters): ")
    confirm = getpass("Confirm password: ")
    if not name or not email or not person or len(password) < 12 or password != confirm:
        raise SystemExit("Organization, email and name are required; passwords must match and be at least 12 characters.")
    additional = input("Create a second account now? [y/N]: ").strip().lower() in {"y", "yes"}
    second_user = None
    if additional:
        second_email = input("Second account email: ").strip().lower()
        second_name = input("Second account name: ").strip()
        second_role = input("Second account role [Operator]: ").strip() or "Operator"
        second_password = getpass("Second account password (12+ characters): ")
        second_confirm = getpass("Confirm second account password: ")
        valid_roles = {"Administrator", "Manufacturing Manager", "Process Engineer", "Quality Engineer", "Operator", "Viewer"}
        if not second_email or not second_name or second_role not in valid_roles or len(second_password) < 12 or second_password != second_confirm:
            raise SystemExit("Second account details, role or password are invalid.")
        if second_email.lower() == email.lower():
            raise SystemExit("The second account must use a different email address.")
        second_user = (second_email, second_name, second_role, second_password)
    with SessionLocal.begin() as db:
        if db.scalar(select(Organization).where(func.lower(Organization.name) == name.lower())):
            raise SystemExit("An organization with this name already exists.")
        org = Organization(name=name)
        db.add(org)
        db.flush()
        admin = User(organization_id=org.id, email=email, name=person, role="Administrator", password_hash=hash_password(password))
        db.add(admin)
        db.flush()
        install_starter_library(db, org.id, admin.id)
        if second_user:
            second_email, second_name, second_role, second_password = second_user
            db.add(User(organization_id=org.id, email=second_email, name=second_name, role=second_role,
                        password_hash=hash_password(second_password)))
    print("Organization administrator, requested user accounts and editable starter KPI/template catalog created.")
    print("No machine, product, evaluation, measurement, inspection or defect records were added.")


if __name__ == "__main__":
    main()
