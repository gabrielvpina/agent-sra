"""Single-file SQLite store for HTTP cache (with TTL) and cross-process rate limiting."""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from agent_sra.core.models import Annotation, AnnotationScope, Verdict


@dataclass(frozen=True)
class CacheEntry:
    body: bytes
    fetched_at: str
    cache: bool = True


@dataclass(frozen=True)
class CacheStats:
    path: str
    exists: bool
    entries: int
    expired: int
    size_bytes: int


class CacheDB:
    """Thin SQLite wrapper for cached NCBI responses and cross-process rate slots."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), timeout=10.0, isolation_level=None)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._init_schema()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS http_cache (
                cache_key TEXT PRIMARY KEY,
                endpoint TEXT NOT NULL,
                body BLOB NOT NULL,
                fetched_at REAL NOT NULL,
                ttl_s INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS rate_limit (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                next_allowed_ts REAL NOT NULL
            );
            INSERT OR IGNORE INTO rate_limit (id, next_allowed_ts) VALUES (1, 0.0);
            CREATE TABLE IF NOT EXISTS annotations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                accession TEXT NOT NULL,
                query_id TEXT,
                verdict TEXT NOT NULL,
                scope TEXT NOT NULL,
                reason TEXT NOT NULL,
                quote TEXT NOT NULL,
                agent TEXT,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_annotations_acc ON annotations(accession);
            """
        )

    def get(self, cache_key: str, *, now: float | None = None) -> CacheEntry | None:
        ts = time.time() if now is None else now
        row = self._conn.execute(
            "SELECT body, fetched_at, ttl_s FROM http_cache WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
        if row is None:
            return None
        body, fetched_at, ttl_s = row
        if fetched_at + ttl_s < ts:
            return None
        iso = datetime.fromtimestamp(fetched_at, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        return CacheEntry(body=bytes(body), fetched_at=iso, cache=True)

    def put(
        self,
        cache_key: str,
        endpoint: str,
        body: bytes,
        ttl_s: int,
        *,
        now: float | None = None,
    ) -> str:
        ts = time.time() if now is None else now
        self._conn.execute(
            """
            INSERT OR REPLACE INTO http_cache (cache_key, endpoint, body, fetched_at, ttl_s)
            VALUES (?, ?, ?, ?, ?)
            """,
            (cache_key, endpoint, body, ts, ttl_s),
        )
        return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def acquire_rate_slot(self, min_interval_s: float) -> float:
        """Reserve the next allowed request timestamp across processes; return sleep seconds."""
        if min_interval_s <= 0:
            return 0.0
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            row = self._conn.execute(
                "SELECT next_allowed_ts FROM rate_limit WHERE id = 1"
            ).fetchone()
            now = time.time()
            next_ts = float(row[0]) if row else 0.0
            scheduled = max(now, next_ts)
            self._conn.execute(
                "UPDATE rate_limit SET next_allowed_ts = ? WHERE id = 1",
                (scheduled + min_interval_s,),
            )
            self._conn.execute("COMMIT")
        except Exception:
            self._conn.execute("ROLLBACK")
            raise
        wait = max(0.0, scheduled - now)
        if wait > 0:
            time.sleep(wait)
        return wait

    def stats(self, *, now: float | None = None) -> CacheStats:
        ts = time.time() if now is None else now
        total = int(self._conn.execute("SELECT COUNT(*) FROM http_cache").fetchone()[0])
        expired = int(
            self._conn.execute(
                "SELECT COUNT(*) FROM http_cache WHERE fetched_at + ttl_s < ?", (ts,)
            ).fetchone()[0]
        )
        size = self.path.stat().st_size if self.path.exists() else 0
        return CacheStats(
            path=str(self.path),
            exists=self.path.exists(),
            entries=total,
            expired=expired,
            size_bytes=size,
        )

    def clear(self) -> int:
        # Never wipe saved agent annotations when clearing HTTP cache.
        cur = self._conn.execute("DELETE FROM http_cache")
        self._conn.execute("VACUUM")
        return cur.rowcount

    def add_annotation(
        self,
        *,
        accession: str,
        verdict: Verdict,
        scope: AnnotationScope,
        reason: str,
        quote: str,
        query_id: str | None = None,
        agent: str | None = None,
    ) -> Annotation:
        created_at = datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        cur = self._conn.execute(
            """
            INSERT INTO annotations (accession, query_id, verdict, scope, reason, quote, agent, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (accession, query_id, verdict, scope, reason, quote, agent, created_at),
        )
        return Annotation(
            id=cur.lastrowid,
            accession=accession,
            query_id=query_id,
            verdict=verdict,
            scope=scope,
            reason=reason,
            quote=quote,
            agent=agent,
            created_at=created_at,
        )

    def list_annotations(
        self,
        *,
        accession: str | None = None,
        query_id: str | None = None,
        verdict: str | None = None,
    ) -> list[Annotation]:
        clauses: list[str] = []
        params: list[str] = []
        if accession:
            clauses.append("accession = ?")
            params.append(accession.strip().upper())
        if query_id:
            clauses.append("query_id = ?")
            params.append(query_id.strip())
        if verdict:
            clauses.append("verdict = ?")
            params.append(verdict.strip().lower())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._conn.execute(
            f"""
            SELECT id, accession, query_id, verdict, scope, reason, quote, agent, created_at
            FROM annotations {where}
            ORDER BY id DESC
            """,
            params,
        ).fetchall()
        return [
            Annotation(
                id=int(r[0]),
                accession=str(r[1]),
                query_id=r[2],
                verdict=r[3],
                scope=r[4],
                reason=str(r[5]),
                quote=str(r[6]),
                agent=r[7],
                created_at=str(r[8]),
            )
            for r in rows
        ]

    def prior_verdicts_for(self, accessions: list[str]) -> dict[str, list[Annotation]]:
        unique = sorted({a.strip().upper() for a in accessions if a.strip()})
        if not unique:
            return {}
        placeholders = ",".join("?" for _ in unique)
        rows = self._conn.execute(
            f"""
            SELECT id, accession, query_id, verdict, scope, reason, quote, agent, created_at
            FROM annotations
            WHERE accession IN ({placeholders})
            ORDER BY id DESC
            """,
            unique,
        ).fetchall()
        grouped: dict[str, list[Annotation]] = {}
        for r in rows:
            ann = Annotation(
                id=int(r[0]),
                accession=str(r[1]),
                query_id=r[2],
                verdict=r[3],
                scope=r[4],
                reason=str(r[5]),
                quote=str(r[6]),
                agent=r[7],
                created_at=str(r[8]),
            )
            grouped.setdefault(ann.accession, []).append(ann)
        return grouped

    def close(self) -> None:
        self._conn.close()
