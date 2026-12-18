import sqlalchemy as sa
from alembic import op

revision = "018_ad_checks"
down_revision = "017_video_sticker_trim"


def upgrade():
    op.create_table(
        "ad_checks",
        sa.Column(
            "user_id",
            sa.Integer,
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("chat_id", sa.BigInteger, primary_key=True),
        sa.Column("message_id", sa.Integer, primary_key=True),
        sa.Column("edit_date", sa.Text),
        sa.Column("provider", sa.Text, primary_key=True),
        sa.Column("outcome", sa.Text, nullable=False),
        sa.Column("probability", sa.Float),
    )


def downgrade():
    op.drop_table("ad_checks")
