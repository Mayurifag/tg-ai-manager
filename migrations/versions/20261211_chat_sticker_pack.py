import sqlalchemy as sa
from alembic import op

revision = "014_chat_sticker_pack"
down_revision = "013_rule_labels"


def upgrade():
    op.create_table(
        "chat_sticker_packs",
        sa.Column(
            "user_id",
            sa.Integer,
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("chat_id", sa.BigInteger, primary_key=True),
        sa.Column("pack_id", sa.BigInteger, nullable=False),
    )


def downgrade():
    op.drop_table("chat_sticker_packs")
