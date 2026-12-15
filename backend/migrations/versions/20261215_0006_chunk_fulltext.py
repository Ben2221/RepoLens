"""Full-text search on chunks: repolens_code_text(), code_chunks.tsv (generated),
GIN index.

``tsv`` is a STORED generated column, so every existing and future chunk gets
it without application code, and it can never drift from header/content.
Adding it rewrites ``code_chunks`` under an ACCESS EXCLUSIVE lock; acceptable
at this stage (see docs/DATABASE.md for the online alternative).

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-15
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Kept in sync with app/modules/chunking/models.py (CODE_TEXT_FUNCTION, TSV_EXPRESSION).
CODE_TEXT_FUNCTION = r"""
CREATE FUNCTION repolens_code_text(t text) RETURNS text
LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
RETURN regexp_replace(
    regexp_replace(
        regexp_replace(t, '([[:lower:][:digit:]])([[:upper:]])', '\1 \2', 'g'),
        '([[:upper:]])([[:upper:]][[:lower:]])', '\1 \2', 'g'),
    '[^[:alnum:]]+', ' ', 'g')
"""
TSV_EXPRESSION = (
    "setweight(to_tsvector('english'::regconfig, repolens_code_text("
    "regexp_replace(header, '^(File|Language|Symbol|In|Section): ', '', 'gn'))), 'A') || "
    "setweight(to_tsvector('english'::regconfig, repolens_code_text(content)), 'B')"
)


def upgrade() -> None:
    op.execute(CODE_TEXT_FUNCTION)
    op.execute(
        "ALTER TABLE code_chunks ADD COLUMN tsv tsvector "
        f"GENERATED ALWAYS AS ({TSV_EXPRESSION}) STORED NOT NULL"
    )
    op.create_index("ix_code_chunks_tsv", "code_chunks", ["tsv"], postgresql_using="gin")


def downgrade() -> None:
    op.drop_index("ix_code_chunks_tsv", table_name="code_chunks")
    op.drop_column("code_chunks", "tsv")
    op.execute("DROP FUNCTION repolens_code_text(text)")
