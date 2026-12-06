"""Insert the fake demo rows as a one-off setup task."""

from .db import initialize_database


if __name__ == "__main__":
    initialize_database()
