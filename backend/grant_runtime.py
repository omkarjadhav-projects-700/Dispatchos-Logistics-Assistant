"""Grant the runtime database role data access without schema-change rights."""

from sqlalchemy import text

from .db import engine


def grant_runtime_access() -> None:
    with engine.begin() as connection:
        connection.execute(text("GRANT CONNECT ON DATABASE dispatchos TO dispatchos_app"))
        connection.execute(text("GRANT USAGE ON SCHEMA public TO dispatchos_app"))
        connection.execute(
            text("GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO dispatchos_app")
        )
        connection.execute(
            text("GRANT USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public TO dispatchos_app")
        )


if __name__ == "__main__":
    grant_runtime_access()
