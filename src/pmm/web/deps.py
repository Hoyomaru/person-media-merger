"""What a route asks FastAPI for: `conn: Conn` is the request's database connection, opened before the route runs
and closed as soon as it returns (scope="function": before the response is sent, so a slow client never holds it).

The dependency and the route run on different worker threads, so the app's conn_factory makes connections usable
from any thread (open_db(path, any_thread=True)); each is still used by one request at a time."""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends, Request


def db(request: Request) -> Iterator[sqlite3.Connection]:
    conn = request.app.state.conn_factory()
    try:
        yield conn
    finally:
        conn.close()


Conn = Annotated[sqlite3.Connection, Depends(db, scope="function")]
