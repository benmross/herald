"""Existing assignments retain their original access and quota behavior."""
from herald import db

DESCRIPTION = "keep resource claims, worker permissions and verified reset waits across turns"


def apply(con):
    db.migrate_admission(con)
    return DESCRIPTION
