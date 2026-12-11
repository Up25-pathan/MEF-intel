import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.orm import Session

from app.models import AuditEvent, Organization, User


class MigrationTests(unittest.TestCase):
    def test_baseline_adds_missing_tables_and_preserves_existing_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            database_file = Path(directory) / "upgrade.sqlite3"
            database_url = f"sqlite:///{database_file.as_posix()}"
            engine = create_engine(database_url)
            try:
                Organization.__table__.create(engine)
                User.__table__.create(engine)
                AuditEvent.__table__.create(engine)
                with Session(engine) as db, db.begin():
                    org = Organization(id="org-existing", name="Existing org")
                    db.add(org)
                    db.flush()
                    user = User(id="user-existing", organization_id=org.id, email="existing@example.com",
                                name="Existing user", password_hash="existing-hash", role="Administrator", active=True)
                    db.add(user)
                    db.flush()
                    db.add(AuditEvent(organization_id=org.id, actor_id=user.id, entity_type="user",
                                      entity_id=user.id, event="created", details={"preserved": True}))

                with patch.dict(os.environ, {"DATABASE_URL": database_url}):
                    repo = Path(__file__).resolve().parents[1]
                    config = Config(str(repo / "alembic.ini"))
                    config.set_main_option("script_location", str(repo / "alembic"))
                    command.upgrade(config, "head")
                    command.upgrade(config, "head")

                inspector = inspect(engine)
                self.assertIn("eval_runs", inspector.get_table_names())
                self.assertIn("bootstrap_events", inspector.get_table_names())
                with Session(engine) as db:
                    self.assertEqual(db.scalar(select(Organization).where(Organization.id == "org-existing")).name, "Existing org")
                    self.assertEqual(db.scalar(select(User).where(User.id == "user-existing")).password_hash, "existing-hash")
                    event = db.scalar(select(AuditEvent).where(AuditEvent.entity_id == "user-existing"))
                    self.assertTrue(event.details["preserved"])
            finally:
                engine.dispose()


if __name__ == "__main__":
    unittest.main()
