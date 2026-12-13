"""Create the durable delegation queue without changing existing turns."""
from herald import db

DESCRIPTION = "keep managed assignments and reports across conversation turns"


def apply(con):
    start = db.SCHEMA.index("CREATE TABLE IF NOT EXISTS agent_jobs")
    for statement in db.SCHEMA[start:db.SCHEMA.index("-- Completed replies", start)].split(";"):
        if statement.strip():
            con.execute(statement)
    for name, kind in (("device", "TEXT"), ("alerted", "REAL")):
        db._add_column_if_missing(con, "agent_jobs", name, kind)
    return DESCRIPTION
