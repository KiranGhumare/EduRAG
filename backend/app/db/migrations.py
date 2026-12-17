"""Idempotent schema fixes for databases created by earlier versions.

`Base.metadata.create_all` only creates missing tables; it never alters existing ones.
The deployed Postgres database was created with narrower question columns, so these
statements bring it in line with the current models. Each one is safe to re-run.
"""
from sqlalchemy import text
from sqlalchemy.engine import Engine

POSTGRES_FIXES = [
    # Generated questions and locations can be longer than the original limits.
    "ALTER TABLE questions ALTER COLUMN question_text TYPE TEXT",
    "ALTER TABLE questions ALTER COLUMN source_location TYPE VARCHAR(255)",
    "ALTER TABLE questions ALTER COLUMN source_location DROP NOT NULL",
    "ALTER TABLE chat_messages ALTER COLUMN source_location TYPE VARCHAR(255)",
    "ALTER TABLE materials ADD COLUMN IF NOT EXISTS error TEXT",
    # Deleting a material should keep the questions generated from it.
    "ALTER TABLE questions DROP CONSTRAINT IF EXISTS questions_source_material_id_fkey",
    "ALTER TABLE questions ADD CONSTRAINT questions_source_material_id_fkey "
    "FOREIGN KEY (source_material_id) REFERENCES materials(id) ON DELETE SET NULL",
]


def upgrade(engine: Engine) -> None:
    if engine.dialect.name != "postgresql":
        return  # fresh SQLite/test databases are created from the current models
    with engine.begin() as conn:
        for statement in POSTGRES_FIXES:
            conn.execute(text(statement))
