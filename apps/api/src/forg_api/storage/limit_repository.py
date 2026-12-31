"""Limits shared by every API worker, because they are kept in the database."""

import math
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from threading import Lock
from uuid import uuid4

from forg_api.storage.database import Database, connection_scope

HOUR = 3_600
DAY = 24 * HOUR


@dataclass(frozen=True)
class Limit:
    name: str
    maximum: int
    window_seconds: int


class LimitExceededError(RuntimeError):
    def __init__(self, name: str, retry_after: float, message: str) -> None:
        super().__init__(message)
        self.name = name
        self.retry_after = max(1, math.ceil(retry_after))


class LimitRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def hit(self, limit: Limit, subject: str) -> None:
        """Count one use, or raise ``LimitExceededError`` without counting it."""
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            self.count(connection, limit, subject)

    def hit_all(self, limits: list[tuple[Limit, str]]) -> None:
        """Count one use against several limits, or against none if one is reached."""
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            for limit, subject in limits:
                self.count(connection, limit, subject)

    @staticmethod
    def count(connection: sqlite3.Connection, limit: Limit, subject: str) -> None:
        """Do the same inside the caller's write transaction."""
        now = time.time()
        used, oldest = connection.execute(
            "SELECT COUNT(*), MIN(at) FROM rate_limit_hits "
            "WHERE bucket = ? AND subject = ? AND at > ?",
            (limit.name, subject, now - limit.window_seconds),
        ).fetchone()
        if used >= limit.maximum:
            wait = (oldest or now) + limit.window_seconds - now
            raise LimitExceededError(
                limit.name, wait, "You have reached a FORG usage limit. Try again later."
            )
        # No window is longer than a day.
        connection.execute("DELETE FROM rate_limit_hits WHERE at <= ?", (now - DAY,))
        connection.execute(
            "INSERT INTO rate_limit_hits (bucket, subject, at) VALUES (?, ?, ?)",
            (limit.name, subject, now),
        )

    @contextmanager
    def slot(
        self, kind: str, subject: str, *, per_subject: int, total: int, seconds: float
    ) -> Iterator[str]:
        """Hold one of a limited number of places while the block runs. Yields its ID.

        A place left behind by a crash is freed after ``seconds``, which must be longer
        than the work can take, or than the time until the next ``renew``.
        """
        slot_id, now = uuid4().hex, time.time()
        with connection_scope(self.database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("DELETE FROM operation_slots WHERE expires_at <= ?", (now,))
            mine, everyone = connection.execute(
                "SELECT COUNT(*) FILTER (WHERE subject = ?), COUNT(*) "
                "FROM operation_slots WHERE kind = ?",
                (subject, kind),
            ).fetchone()
            if mine >= per_subject or everyone >= total:
                raise LimitExceededError(
                    kind,
                    15,
                    "You already have this kind of work running. Wait for it to finish."
                    if mine >= per_subject
                    else "FORG is busy. Try again shortly.",
                )
            connection.execute(
                "INSERT INTO operation_slots (id, kind, subject, expires_at) "
                "VALUES (?, ?, ?, ?)",
                (slot_id, kind, subject, now + seconds),
            )
        try:
            yield slot_id
        finally:
            with connection_scope(self.database) as connection:
                connection.execute("DELETE FROM operation_slots WHERE id = ?", (slot_id,))

    def renew(self, slot_id: str, seconds: float) -> bool:
        """Keep a place for longer. False if it was already given up."""
        with connection_scope(self.database) as connection:
            return (
                connection.execute(
                    "UPDATE operation_slots SET expires_at = ? WHERE id = ? AND expires_at > ?",
                    (time.time() + seconds, slot_id, time.time()),
                ).rowcount
                == 1
            )


class RequestRate:
    """Counts requests of each account in this process alone, without the database."""

    MAX_SUBJECTS = 10_000

    def __init__(self) -> None:
        self._lock = Lock()
        self._window = 0
        self._counts: dict[str, int] = {}

    def hit(self, subject: str, maximum: int) -> None:
        now = time.time()
        with self._lock:
            window = int(now // 60)
            if window != self._window or len(self._counts) > self.MAX_SUBJECTS:
                self._window, self._counts = window, {}
            used = self._counts.get(subject, 0) + 1
            self._counts[subject] = used
        if used > maximum:
            raise LimitExceededError(
                "requests", 60 - now % 60, "Too many requests. Try again in a minute."
            )
