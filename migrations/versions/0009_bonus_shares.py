"""acciones liberadas (dividendo cobrado en acciones) como tipo de operación

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-29 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _set_kinds(kinds: str) -> None:
    name = op.f("ck_transactions_kind")
    bind = op.get_bind()
    if bind.dialect.name != "sqlite":
        op.drop_constraint(name, "transactions", type_="check")
        op.create_check_constraint(name, "transactions", f"kind IN ({kinds})")
        return
    # SQLite recrea la tabla. Según la versión de SQLAlchemy, los CHECK se reflejan o no: se
    # quitan los que haya y se ponen todos, para no perder ninguno ni conservar el antiguo.
    table = sa.Table("transactions", sa.MetaData(), autoload_with=bind)
    for constraint in list(table.constraints):
        if isinstance(constraint, sa.CheckConstraint):
            table.constraints.remove(constraint)
    table.append_constraint(sa.CheckConstraint(f"kind IN ({kinds})", name=name))
    table.append_constraint(
        sa.CheckConstraint("quantity > 0", name=op.f("ck_transactions_quantity_positive"))
    )
    with op.batch_alter_table("transactions", copy_from=table, recreate="always"):
        pass


def upgrade() -> None:
    _set_kinds("'buy', 'sell', 'bonus'")


def downgrade() -> None:
    op.execute("DELETE FROM transactions WHERE kind = 'bonus'")
    op.execute("DELETE FROM dividend_payments WHERE source = 'scrip'")
    _set_kinds("'buy', 'sell'")
