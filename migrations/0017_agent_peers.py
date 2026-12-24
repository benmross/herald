"""Keep assignment identity independent of provider sessions and report IDs."""
from herald import db

DESCRIPTION = "link worker continuations and keep internal coordination messages"


def apply(con):
    start = db.SCHEMA.index("CREATE TABLE IF NOT EXISTS agent_peers")
    for statement in db.SCHEMA[start:db.SCHEMA.index("-- Completed replies", start)].split(";"):
        if statement.strip():
            con.execute(statement)
    db.migrate_assignments(con)
    return DESCRIPTION
