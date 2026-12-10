"""Keep existing approvals while adding expiry and originating-session delivery."""
from herald import db

DESCRIPTION = 'add durable red-action expiry and answer delivery without changing existing approvals'


def apply(con) -> str:
    start = db.SCHEMA.index('CREATE TABLE IF NOT EXISTS approval_waits')
    con.execute(db.SCHEMA[start:db.SCHEMA.index(';', start) + 1])
    return 'Approval delivery metadata ready; existing approvals and receipts preserved'
