import sqlalchemy as sa
from alembic import op

revision = "015_auto_install_video_packs"
down_revision = "014_chat_sticker_pack"


def upgrade():
    op.add_column(
        "users",
        sa.Column(
            "auto_install_video_packs",
            sa.Boolean(),
            nullable=False,
            server_default=sa.true(),
        ),
    )


def downgrade():
    op.drop_column("users", "auto_install_video_packs")
