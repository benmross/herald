"""Preserve parent messages after the worker consumes its steering queue."""
from herald import db

DESCRIPTION = "retain worker follow-ups separately from pending delivery"


def apply(con):
    start = db.SCHEMA.index("CREATE TABLE IF NOT EXISTS agent_instructions")
    for statement in db.SCHEMA[start:db.SCHEMA.index("-- Completed replies", start)].split(";"):
        if statement.strip():
            con.execute(statement)
    return DESCRIPTION
