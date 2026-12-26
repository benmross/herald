"""Keep the reported context capacity alongside the last prompt size."""

from herald import db

DESCRIPTION = "retain engine context windows for worker handoffs"


def apply(con):
    db._add_column_if_missing(con, "runs", "context_window", "INTEGER")
    return DESCRIPTION
