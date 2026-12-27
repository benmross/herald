"""Existing workers and jobs keep their order: they are of normal priority."""
from herald import db

DESCRIPTION = "let workers and machine jobs rank before others"


def apply(con):
    db.migrate_priority(con)
    return DESCRIPTION
