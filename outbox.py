import hashlib
import json
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from sqlite3 import Row

import aiosqlite

from .rules import Message

MAX_AGE = 600
RETENTION = 86400
MAX_PENDING = 512
MAX_ROWS = 8192
SESSION_RETENTION = 30 * 86400
MAX_SESSIONS = 4096


@dataclass(frozen=True)
class Notice:
    platform: str
    generation: str
    appid: str
    environment: str
    event_id: str
    event: str
    group_id: str
    member: str
    timestamp: int

    @property
    def operation_id(self) -> str:
        key = json.dumps([self.appid, self.environment, self.event_id], separators=(",", ":"))
        return "hello-bye-" + hashlib.sha256(key.encode()).hexdigest()


class Outbox:
    def __init__(self, db: aiosqlite.Connection) -> None:
        self.db = db

    @classmethod
    async def open(cls, path: Path) -> "Outbox":
        db = await aiosqlite.connect(path, isolation_level=None)
        db.row_factory = Row
        try:
            await db.executescript("""
                PRAGMA max_page_count=16384;
                PRAGMA synchronous=FULL;
                CREATE TABLE IF NOT EXISTS outbox (
                    op TEXT PRIMARY KEY, platform TEXT NOT NULL, generation TEXT NOT NULL,
                    appid TEXT NOT NULL, environment TEXT NOT NULL, event TEXT NOT NULL,
                    group_id TEXT NOT NULL, member TEXT NOT NULL, timestamp INTEGER NOT NULL,
                    snapshot TEXT NOT NULL, state TEXT NOT NULL, created INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS work ON outbox(state, platform);
                CREATE TABLE IF NOT EXISTS session_groups (
                    platform TEXT NOT NULL, umo TEXT NOT NULL, group_id TEXT, updated INTEGER NOT NULL,
                    PRIMARY KEY (platform, umo)
                ) WITHOUT ROWID;
            """)
        except BaseException:
            await db.close()
            raise
        return cls(db)

    async def close(self) -> None:
        await self.db.close()

    async def observe_group(self, platform: str, umo: str, group: str) -> bool:
        now = int(time.time())
        # A live conflict stays NULL even when the next observation agrees with one of its groups.
        rows = await self.db.execute_fetchall("""
            INSERT INTO session_groups (platform, umo, group_id, updated)
            SELECT ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM session_groups WHERE platform=? AND umo=?)
                OR (SELECT count(*) FROM session_groups) < ?
            ON CONFLICT(platform, umo) DO UPDATE SET
                group_id = CASE WHEN updated < ? OR group_id = excluded.group_id THEN excluded.group_id END,
                updated = excluded.updated
            RETURNING updated
        """, (platform, umo, group, now, platform, umo, MAX_SESSIONS, now - SESSION_RETENTION))
        return bool(rows)

    async def observed_groups(self, platform: str, umos: set[str]) -> dict[str, str]:
        """Return only fresh, unambiguous observations for the selected sessions."""
        if not umos:
            return {}
        slots = ",".join("?" for _ in umos)
        rows = await self.db.execute_fetchall(f"""
            SELECT umo, group_id FROM session_groups WHERE platform=? AND updated >= ?
                AND group_id IS NOT NULL AND umo IN ({slots})
        """, (platform, int(time.time()) - SESSION_RETENTION, *umos))
        return dict(rows)

    async def enqueue(self, n: Notice, message: Message, *, confirmed: bool) -> str:
        now = int(time.time())
        state = "queued" if confirmed and now - MAX_AGE <= n.timestamp <= now + 60 else "skipped"
        # Both capacity checks and the unique key apply to the same atomic insert.
        rows = await self.db.execute_fetchall("""
            INSERT INTO outbox SELECT ?,?,?,?,?,?,?,?,?,?,?,?
            WHERE (SELECT count(*) FROM outbox) < ?
              AND (? = 'skipped' OR (SELECT count(*) FROM outbox WHERE state IN ('queued','in_flight')) < ?)
            ON CONFLICT(op) DO NOTHING RETURNING state
        """, (n.operation_id, n.platform, n.generation, n.appid, n.environment, n.event,
              n.group_id, n.member, n.timestamp, json.dumps(asdict(message), ensure_ascii=False),
              state, now, MAX_ROWS, state, MAX_PENDING))
        if rows:
            return state
        if await self.db.execute_fetchall("SELECT 1 FROM outbox WHERE op=?", (n.operation_id,)):
            return "duplicate"
        raise RuntimeError("群通知队列或去重记录已满，未接收新事件")

    async def maintain(self) -> None:
        now = int(time.time())
        await self.db.execute("DELETE FROM session_groups WHERE updated < ?", (now - SESSION_RETENTION,))
        # Unattributed rows and queued notices left behind by an old generation must not stay queued.
        await self.db.execute("""
            UPDATE outbox SET state='skipped'
            WHERE state='queued' AND (generation='' OR timestamp < ?)
        """, (now - MAX_AGE,))
        await self.db.execute("""
            DELETE FROM outbox WHERE created < ? AND state IN ('sent','rejected','not_sent','skipped')
        """, (now - RETENTION,))

    async def platforms(self) -> set[str]:
        return {r[0] for r in await self.db.execute_fetchall(
            "SELECT DISTINCT platform FROM outbox WHERE state IN ('queued','in_flight')"
        )}

    async def next_job(self, platform: str, generation: str, bot: tuple[str, str] | None) -> Row | None:
        # Only the owning generation may send a queued notice; older in-flight writes are status-checked.
        appid, env = bot or (None, None)
        rows = await self.db.execute_fetchall("""
            SELECT * FROM outbox WHERE platform=?
            AND (
                (state='queued' AND generation=? AND (? IS NULL OR (appid=? AND environment=?)))
                OR (state='in_flight' AND (generation=? OR (appid=? AND environment=?)))
            )
            ORDER BY rowid LIMIT 1
        """, (platform, generation, appid, appid, env, generation, appid, env))
        return rows[0] if rows else None

    async def transition(self, op: str, previous: str, state: str) -> bool:
        async with self.db.execute("UPDATE outbox SET state=? WHERE op=? AND state=?", (state, op, previous)) as cursor:
            return cursor.rowcount == 1
