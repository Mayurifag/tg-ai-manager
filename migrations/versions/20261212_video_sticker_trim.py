import sqlalchemy as sa
from alembic import op

revision = "017_video_sticker_trim"
down_revision = "016_video_sticker_targets"


def upgrade():
    op.add_column("video_sticker_targets", sa.Column("start", sa.Float))
    op.add_column("video_sticker_targets", sa.Column("duration", sa.Float))


def downgrade():
    op.drop_column("video_sticker_targets", "duration")
    op.drop_column("video_sticker_targets", "start")
