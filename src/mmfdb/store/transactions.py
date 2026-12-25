from __future__ import annotations

import logging
import uuid
from contextlib import contextmanager
from typing import Any

logger = logging.getLogger(__name__)


def _control_statement(conn: Any, sql: str) -> None:
    """Execute transaction-control SQL without retaining a server cursor."""
    cursor = conn.execute(sql)
    if getattr(conn, "dialect", "sqlite") != "sqlite":
        cursor.close()


def _begin_statement(conn: Any) -> str:
    """``BEGIN IMMEDIATE`` on a writable SQLite connection, else ``BEGIN``."""
    if getattr(conn, "dialect", "sqlite") != "sqlite":
        return "BEGIN"
    if conn.execute("PRAGMA query_only").fetchone()[0]:
        return "BEGIN"  # a reader cannot take the write lock, and needs none
    return "BEGIN IMMEDIATE"


@contextmanager
def transaction(conn: Any):
    """Context manager ensuring transaction safety and atomicity using SAVEPOINTs.

    If any error occurs within the block, the transaction is rolled back to the savepoint.
    Otherwise, the savepoint is released (committed).

    On SQLite the outer transaction takes the write lock at its start (``BEGIN IMMEDIATE``): a
    second writer then waits for it, up to the connection's busy timeout. A deferred transaction
    that reads before it writes is refused at once with "database is locked" when another process
    wrote in between; the busy timeout does not apply to it.

    Parameters
    ----------
    conn : database connection
        SQLite or MMFDB server connection implementing the repository protocol.
    """
    if conn.in_transaction:
        sp_name = f"sp_{uuid.uuid4().hex}"
        _control_statement(conn, f"SAVEPOINT {sp_name}")
        try:
            yield conn
            _control_statement(conn, f"RELEASE SAVEPOINT {sp_name}")
        except Exception as exc:
            _control_statement(conn, f"ROLLBACK TO SAVEPOINT {sp_name}")
            _control_statement(conn, f"RELEASE SAVEPOINT {sp_name}")
            logger.error("Database transaction failed and was rolled back: %s", exc)
            raise
    else:
        _control_statement(conn, _begin_statement(conn))
        try:
            yield conn
            conn.commit()
        except Exception as exc:
            conn.rollback()
            logger.error("Database transaction failed and was rolled back: %s", exc)
            raise
