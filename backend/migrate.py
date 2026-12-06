"""Apply database migrations as an explicit deployment step."""

from pathlib import Path

from alembic import command
from alembic.config import Config


def upgrade() -> None:
    backend_dir = Path(__file__).resolve().parent
    config = Config(str(backend_dir / "alembic.ini"))
    config.set_main_option("script_location", str(backend_dir / "migrations"))
    command.upgrade(config, "head")


if __name__ == "__main__":
    upgrade()
