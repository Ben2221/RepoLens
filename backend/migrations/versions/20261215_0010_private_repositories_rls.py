"""Private repositories and row-level security.

* ``github_accounts``; ``repositories.private`` and ``access_lost_at``.
* Role ``repolens_app``: the API switches to it for every transaction of a signed-in user
  (app/infra/db.py). It cannot log in, and it sees only the rows the policies allow.
  Workers and migrations keep using the owner of the tables, whom policies do not affect.

Roles belong to the whole server, not to one database. So the role is created only if it is
missing, and the downgrade leaves it behind, without any rights in this database.

A new table needs its own GRANT here or in its own migration, and a policy if its rows
belong to a user. tests/integration/test_row_level_security.py fails if one is forgotten.

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-15
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ROLE = "repolens_app"

# What the API does with each table. Not listed: users and refresh_tokens, which are only
# used before the switch. FOR UPDATE and FOR SHARE need the UPDATE right.
GRANTS = {
    "github_accounts": "SELECT, INSERT, UPDATE, DELETE",
    "repositories": "SELECT, INSERT, UPDATE, DELETE",
    "ingestion_jobs": "SELECT, INSERT, UPDATE",
    "conversations": "SELECT, INSERT, UPDATE, DELETE",
    "messages": "SELECT, INSERT, UPDATE",
    "message_citations": "SELECT, INSERT",
    "llm_usage": "SELECT, INSERT",
    "repository_versions": "SELECT",
    "version_files": "SELECT",
    "resolved_edges": "SELECT",
    "files": "SELECT",
    "code_symbols": "SELECT",
    "symbol_references": "SELECT",
    "code_chunks": "SELECT",
    "chunk_embeddings": "SELECT",
    "embedding_models": "SELECT",
}

# In a subquery the setting is read once per query instead of once per row. It is empty
# outside a bound session, which then matches no row.
ME = "(SELECT nullif(current_setting('app.user_id', true), '')::uuid)"
# Each subquery is filtered by the policy of its own table in turn.
POLICIES = {
    "github_accounts": f"user_id = {ME}",
    "repositories": f"owner_id = {ME}",
    "conversations": f"user_id = {ME}",
    "llm_usage": f"user_id = {ME}",
    "ingestion_jobs": "repository_id IN (SELECT id FROM repositories)",
    "repository_versions": "repository_id IN (SELECT id FROM repositories)",
    "version_files": "version_id IN (SELECT id FROM repository_versions)",
    "resolved_edges": "version_id IN (SELECT id FROM repository_versions)",
    "messages": "conversation_id IN (SELECT id FROM conversations)",
    "message_citations": "message_id IN (SELECT id FROM messages)",
}


def upgrade() -> None:
    op.create_table(
        "github_accounts",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("github_user_id", sa.BigInteger(), nullable=False),
        sa.Column("login", sa.String(100), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_github_accounts_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_github_accounts")),
    )
    op.add_column(
        "repositories",
        sa.Column("private", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.add_column("repositories", sa.Column("access_lost_at", sa.DateTime(timezone=True)))

    op.execute(
        f"""
        DO $$ BEGIN
          IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{ROLE}') THEN
            CREATE ROLE {ROLE} NOLOGIN;
          END IF;
          -- Since Postgres 16, creating a role is not enough to be allowed to switch to it.
          IF NOT pg_has_role(current_user, '{ROLE}', 'SET') THEN
            EXECUTE 'GRANT {ROLE} TO ' || quote_ident(current_user);
          END IF;
        END $$
        """
    )
    op.execute(f"GRANT USAGE ON SCHEMA public TO {ROLE}")
    for table, rights in GRANTS.items():
        op.execute(f"GRANT {rights} ON {table} TO {ROLE}")
    for table, condition in POLICIES.items():
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY tenant ON {table} TO {ROLE} USING ({condition})")


def downgrade() -> None:
    for table in reversed(POLICIES):
        op.execute(f"DROP POLICY tenant ON {table}")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
    for table in GRANTS:
        op.execute(f"REVOKE ALL ON {table} FROM {ROLE}")
    op.execute(f"REVOKE USAGE ON SCHEMA public FROM {ROLE}")
    op.drop_column("repositories", "access_lost_at")
    # Without this column nothing would tell that the code is private.
    op.execute("DELETE FROM repositories WHERE private")
    op.drop_column("repositories", "private")
    op.drop_table("github_accounts")
