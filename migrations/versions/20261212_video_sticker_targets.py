import sqlalchemy as sa
from alembic import op

revision = "016_video_sticker_targets"
down_revision = "015_auto_install_video_packs"


def upgrade():
    op.create_table(
        "video_sticker_targets",
        sa.Column(
            "user_id",
            sa.Integer,
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("chat_id", sa.BigInteger, primary_key=True),
        sa.Column("message_id", sa.Integer, primary_key=True),
        sa.Column("document_id", sa.BigInteger, primary_key=True),
        sa.Column("pack_id", sa.BigInteger, nullable=False),
        sa.Column("sticker_id", sa.BigInteger, nullable=False),
    )


def downgrade():
    op.drop_table("video_sticker_targets")
