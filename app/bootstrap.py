"""Idempotently create a first organization/account without resetting existing passwords."""
import argparse
from getpass import getpass
from sqlalchemy import func, select
from .config import settings
from .database import Base, SessionLocal, engine
from . import models  # register all tables
from .models import Organization, User
from .security import hash_password

ROLES = {"Administrator", "FDE Engineer", "SME Reviewer", "Release Approver", "Viewer"}

def main():
    parser = argparse.ArgumentParser(description="Create SINAMONT workbench accounts.")
    parser.add_argument("--reset-existing", action="store_true", help="Explicitly reset the password of an account entered below if it already exists.")
    args = parser.parse_args()
    if len(settings.jwt_secret) < 32:
        raise SystemExit("Configure JWT_SECRET (32+ characters) before bootstrapping.")
    Base.metadata.create_all(bind=engine)
    org_name = input("Organization [SINAMONT org]: ").strip() or "SINAMONT org"
    email = input("Administrator email: ").strip().lower()
    person = input("Administrator name: ").strip()
    password = getpass("Password (12+ characters): ")
    if not email or not person or len(password) < 12:
        raise SystemExit("Valid email, name and a 12+ character password are required.")
    with SessionLocal.begin() as db:
        org = db.scalar(select(Organization).where(func.lower(Organization.name) == org_name.lower()))
        if not org:
            org = Organization(name=org_name); db.add(org); db.flush()
        user = db.scalar(select(User).where(User.organization_id == org.id, func.lower(User.email) == email))
        if user:
            if args.reset_existing:
                user.password_hash = hash_password(password)
                user.role = "Administrator"
                user.active = True
                print(f"Reset password and enabled administrator account for {email}.")
            else:
                print(f"Account {email} already exists. Its password was not changed.")
        else:
            db.add(User(organization_id=org.id, email=email, name=person, role="Administrator", password_hash=hash_password(password)))
            print(f"Created administrator account for {email}.")
        while input("Add another account? [y/N]: ").strip().lower() in {"y", "yes"}:
            second_email = input("Email: ").strip().lower(); second_name = input("Name: ").strip()
            role = input("Role [FDE Engineer]: ").strip() or "FDE Engineer"
            secret = getpass("Password (12+ characters): ")
            if role not in ROLES or len(secret) < 12:
                raise SystemExit("Invalid role or password length.")
            existing = db.scalar(select(User).where(User.organization_id == org.id, func.lower(User.email) == second_email))
            if existing and args.reset_existing:
                existing.password_hash = hash_password(secret)
                existing.name = second_name
                existing.role = role
                existing.active = True
                print(f"Reset password and updated role for {second_email}.")
            elif existing: print(f"Account {second_email} already exists; left unchanged.")
            else: db.add(User(organization_id=org.id, email=second_email, name=second_name, role=role, password_hash=hash_password(secret)))
    print("Bootstrap complete. Existing organization and account credentials were preserved.")

if __name__ == "__main__": main()
