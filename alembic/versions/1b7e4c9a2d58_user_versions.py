"""user versions: a version runnable by its creator alone (docs/plan-environment-versions.md, "User versions")

An environment builder (compose_api/authorization.py) may register an image its environment's repository's CI built
(compose_api/environments/provenance.py) as a version of a prebuilt environment that declares `user_builds`. Until an
administrator makes it the default, only its creator and environment administrators run and see it
(compose_api/environments/versions.py `may_see`): `environment_version.restricted_to` holds that subject. Every version made before was an administrator's, everyone's, so they keep NULL.

Revision ID: 1b7e4c9a2d58
Revises: 83ef5772d093
Create Date: 2026-12-02
"""

from collections.abc import Sequence

from alembic import op

revision: str = "1b7e4c9a2d58"
down_revision: str | Sequence[str] | None = "83ef5772d093"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("ALTER TABLE environment_version ADD COLUMN IF NOT EXISTS restricted_to VARCHAR")


def downgrade() -> None:
    op.execute("ALTER TABLE environment_version DROP COLUMN IF EXISTS restricted_to")
