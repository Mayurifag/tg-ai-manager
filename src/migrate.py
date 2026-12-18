from pathlib import Path

from src.infrastructure.logging import configure_logging, get_logger

logger = get_logger(__name__)
PROJECT_ROOT = str(Path(__file__).resolve().parents[1])


def run_migrations(root_path: str) -> None:
    from alembic import command
    from alembic.config import Config

    try:
        logger.info("running_migrations")
        root = Path(root_path)
        config = Config(str(root / "alembic.ini"))
        config.attributes["configure_logging"] = False
        config.set_main_option("script_location", str(root / "migrations"))
        command.upgrade(config, "head")
        logger.info("migrations_completed")
    except Exception as error:
        logger.error("migrations_failed", category=type(error).__name__)
        raise SystemExit(1) from None


if __name__ == "__main__":
    configure_logging()
    run_migrations(PROJECT_ROOT)
