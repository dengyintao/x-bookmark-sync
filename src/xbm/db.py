"""sqlite 存储：去重集合 / watermark / 运行日志 / 下载队列。

表：
- tweets(tweet_id PK, author, screen_name, text, created_at, synced_at, has_article, url)
- media_files(id PK, tweet_id, kind, remote_url, local_path, bytes,
              status, retries, error, next_retry_at, created_at,
              UNIQUE(tweet_id, remote_url))
- sync_runs(id PK, started_at, finished_at, new_count, status, error)

watermark = tweets 表中 rowid 最新的一条（无需另建表）。
"""
from __future__ import annotations

import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any


_SCHEMA = """
CREATE TABLE IF NOT EXISTS tweets(
    tweet_id    TEXT PRIMARY KEY,
    author      TEXT,
    screen_name TEXT,
    text        TEXT,
    created_at  TEXT,
    synced_at   REAL,
    has_article INTEGER DEFAULT 0,
    url         TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS media_files(
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    tweet_id     TEXT,
    kind         TEXT,
    remote_url   TEXT,
    local_path   TEXT DEFAULT '',
    bytes        INTEGER DEFAULT 0,
    status       TEXT DEFAULT 'pending',
    retries      INTEGER DEFAULT 0,
    error        TEXT DEFAULT '',
    next_retry_at REAL DEFAULT 0,
    created_at   REAL,
    UNIQUE(tweet_id, remote_url)
);
CREATE INDEX IF NOT EXISTS idx_media_status
    ON media_files(status, next_retry_at);
CREATE TABLE IF NOT EXISTS sync_runs(
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at REAL,
    finished_at REAL,
    new_count  INTEGER DEFAULT 0,
    status     TEXT,
    error      TEXT
);
"""

# 老库迁移：media_files 缺列时补上（M1 的库只有 6 列）
_MIGRATE_MEDIA = [
    ("local_path", "TEXT DEFAULT ''"),
    ("bytes", "INTEGER DEFAULT 0"),
    ("status", "TEXT DEFAULT 'pending'"),
    ("retries", "INTEGER DEFAULT 0"),
    ("error", "TEXT DEFAULT ''"),
    ("next_retry_at", "REAL DEFAULT 0"),
    ("created_at", "REAL"),
    ("total_bytes", "INTEGER DEFAULT 0"),
    ("speed", "REAL DEFAULT 0"),
    ("updated_at", "REAL DEFAULT 0"),
]


_URL_HANDLE = re.compile(r'https?://(?:www\.)?x\.com/([A-Za-z0-9_]{1,15})/status/\d+/?$')
_MISSING_HANDLES = {'', 'i'}  # /i/status/… URLs were saved when X omitted the author.


def _handle_from_url(url: str) -> str:
    """Recover the original author handle stored in a canonical tweet URL."""
    match = _URL_HANDLE.fullmatch(str(url or '').strip())
    handle = match.group(1) if match else ''
    return '' if handle in _MISSING_HANDLES else handle


def _upsert_article(conn: sqlite3.Connection, tweet_id: str, title: str,
                    markdown: str, source: str, saved_at: float) -> None:
    conn.execute(
        """INSERT INTO articles(tweet_id, title, markdown, source, saved_at)
           VALUES(?,?,?,?,?)
           ON CONFLICT(tweet_id) DO UPDATE SET
             title=excluded.title, markdown=excluded.markdown,
             source=excluded.source, saved_at=excluded.saved_at""",
        (tweet_id, str(title or "")[:500], markdown, str(source or "")[:50], saved_at),
    )


class Store:
    def __init__(self, db_path: Path):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        # ThreadingHTTPServer 多线程共用连接：关掉线程检查 + 全局锁串行化
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(_SCHEMA.replace('CREATE INDEX IF NOT EXISTS idx_media_status\n    ON media_files(status, next_retry_at);', ''))
            self._migrate_media()
            self._conn.execute('CREATE INDEX IF NOT EXISTS idx_media_status ON media_files(status, next_retry_at)')
            # tweets.url 列也是 M2 新增的
            cols = {r["name"] for r in
                    self._conn.execute("PRAGMA table_info(tweets)").fetchall()}
            if "deleted_at" not in cols:
                self._conn.execute("ALTER TABLE tweets ADD COLUMN deleted_at REAL DEFAULT 0")
            if "url" not in cols:
                self._conn.execute("ALTER TABLE tweets ADD COLUMN url TEXT DEFAULT ''")
            cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(sync_runs)")}
            for name, ddl in [("source", "TEXT DEFAULT 'legacy'"), ("received_count", "INTEGER"),
                              ("dup_count", "INTEGER"), ("media_queued", "INTEGER"),
                              ("captured_at", "TEXT DEFAULT ''")]:
                if name not in cols:
                    self._conn.execute(f"ALTER TABLE sync_runs ADD COLUMN {name} {ddl}")
            if "purged_at" not in {r["name"] for r in self._conn.execute("PRAGMA table_info(tweets)")}:
                self._conn.execute("ALTER TABLE tweets ADD COLUMN purged_at REAL DEFAULT 0")
            self._conn.execute("CREATE TABLE IF NOT EXISTS purge_files(path TEXT PRIMARY KEY, error TEXT DEFAULT '')")
            self._conn.execute("""CREATE TABLE IF NOT EXISTS articles(
                tweet_id TEXT PRIMARY KEY,
                title TEXT DEFAULT '',
                markdown TEXT NOT NULL,
                source TEXT DEFAULT '',
                saved_at REAL)""")
            self._conn.execute("CREATE TABLE IF NOT EXISTS download_policy(id INTEGER PRIMARY KEY CHECK(id=1), mode TEXT NOT NULL DEFAULT 'all', budget INTEGER NOT NULL DEFAULT 0, paused INTEGER NOT NULL DEFAULT 0)")
            self._conn.execute("INSERT OR IGNORE INTO download_policy(id) VALUES(1)")
            self._conn.commit()
        self._backfill_authors()

    def _backfill_authors(self) -> None:
        """Recover handles of bookmarks saved before the author fix."""
        with self._lock, self._conn:
            rows = self._conn.execute(
                "SELECT tweet_id, url FROM tweets WHERE screen_name IS NULL OR screen_name IN ('','i')"
            ).fetchall()
            for row in rows:
                handle = _handle_from_url(row["url"])
                if handle:
                    self._conn.execute(
                        """UPDATE tweets SET screen_name=?
                           WHERE tweet_id=? AND (screen_name IS NULL OR screen_name IN ('','i'))""",
                        (handle, row["tweet_id"]),
                    )

    def _migrate_media(self) -> None:
        cols = {r["name"] for r in
                self._conn.execute("PRAGMA table_info(media_files)").fetchall()}
        for name, ddl in _MIGRATE_MEDIA:
            if name not in cols:
                self._conn.execute(f"ALTER TABLE media_files ADD COLUMN {name} {ddl}")
        # 补唯一约束：老库可能已有重复行，先清重再建唯一索引
        self._conn.execute(
            """DELETE FROM media_files WHERE id NOT IN
               (SELECT MIN(id) FROM media_files GROUP BY tweet_id, remote_url)"""
        )
        self._conn.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS idx_media_unique
               ON media_files(tweet_id, remote_url)"""
        )

    def ingest_batch(self, tweets: list[dict[str, Any]], source: str = "extension", captured_at: str = "") -> dict[str, Any]:
        """Commit tweet metadata, media jobs and receipt as one transaction."""
        new_count = media_count = 0
        now = time.time()
        with self._lock, self._conn:
            for tweet in tweets:
                tid = tweet["tweet_id"]
                url = str(tweet.get("url") or "")
                author = str(tweet.get("author") or "")
                handle = str(tweet.get("screen_name") or "")
                if handle in _MISSING_HANDLES:
                    handle = _handle_from_url(url)
                article_flag = int(tweet.get("has_article") or 0)
                cur = self._conn.execute(
                    """INSERT OR IGNORE INTO tweets
                       (tweet_id, author, screen_name, text, created_at, synced_at, has_article, url)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (tid, author, handle, tweet["text"], tweet["created_at"], now, article_flag, url),
                )
                new_count += cur.rowcount
                if not cur.rowcount and (author or handle or url or article_flag):
                    # A repeated capture can fill metadata missing from an older
                    # record without overwriting fields we already know.
                    self._conn.execute(
                        """UPDATE tweets SET
                             author=CASE WHEN author IS NULL OR author='' THEN ? ELSE author END,
                             screen_name=CASE WHEN screen_name IS NULL OR screen_name IN ('','i') THEN ? ELSE screen_name END,
                             url=CASE WHEN url IS NULL OR url='' THEN ? ELSE url END,
                             has_article=CASE WHEN has_article=0 AND ?=1 THEN 1 ELSE has_article END
                           WHERE tweet_id=?""",
                        (author, handle, url, article_flag, tid),
                    )
                if self._conn.execute('SELECT purged_at FROM tweets WHERE tweet_id=?', (tid,)).fetchone()[0]:
                    continue
                if tweet.get("article_markdown"):
                    _upsert_article(self._conn, tid, tweet.get("article_title", ""),
                                    tweet["article_markdown"], tweet.get("article_source", "extension"), now)
                for kind, media_url in tweet["jobs"]:
                    cur = self._conn.execute(
                        """INSERT OR IGNORE INTO media_files
                           (tweet_id, kind, remote_url, created_at) VALUES (?,?,?,?)""",
                        (tid, kind, media_url, now),
                    )
                    media_count += cur.rowcount
            self._conn.execute(
                """INSERT INTO sync_runs(started_at, finished_at, new_count, status,
                   source, received_count, dup_count, media_queued, captured_at)
                   VALUES (?,?,?,'ok',?,?,?,?,?)""",
                (now, now, new_count, source, len(tweets), len(tweets) - new_count, media_count, captured_at),
            )
            total = self._conn.execute('SELECT COUNT(*) FROM tweets').fetchone()[0]
        return {"ok": True, "new_count": new_count,
                "dup_count": len(tweets) - new_count, "media_queued": media_count, "total": total}

    def seen(self, tweet_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM tweets WHERE tweet_id=?", (tweet_id,)
            ).fetchone()
        return row is not None

    def record_tweet(self, info: dict[str, Any]) -> None:
        tid = info["tweet_id"]
        url = str(info.get("url") or "")
        author = str(info.get("author") or "")
        handle = str(info.get("screen_name") or "")
        if handle in _MISSING_HANDLES:
            handle = _handle_from_url(url)
        with self._lock:
            cur = self._conn.execute(
                """INSERT OR IGNORE INTO tweets
                   (tweet_id, author, screen_name, text, created_at, synced_at,
                    has_article, url)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (tid, author, handle, info.get("text", ""), info.get("created_at", ""),
                 time.time(), 1 if info.get("has_article") else 0, url),
            )
            if not cur.rowcount and (author or handle or url):
                self._conn.execute(
                    """UPDATE tweets SET
                         author=CASE WHEN author IS NULL OR author='' THEN ? ELSE author END,
                         screen_name=CASE WHEN screen_name IS NULL OR screen_name IN ('','i') THEN ? ELSE screen_name END,
                         url=CASE WHEN url IS NULL OR url='' THEN ? ELSE url END
                       WHERE tweet_id=?""",
                    (author, handle, url, tid),
                )
            self._conn.commit()

    def get_tweet(self, tweet_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tweets WHERE tweet_id=?", (tweet_id,)
            ).fetchone()
        return dict(row) if row else None

    # ---- 长文章 ----

    def save_article(self, tweet_id: str, title: str, markdown: str,
                     source: str = "extension") -> None:
        if not isinstance(tweet_id, str) or not tweet_id.isascii() or not tweet_id.isdigit():
            raise ValueError("invalid tweet id")
        if not isinstance(markdown, str) or not markdown.strip():
            raise ValueError("article markdown is empty")
        with self._lock, self._conn:
            _upsert_article(self._conn, tweet_id, title, markdown, source, time.time())

    def article_candidates(self, limit: int = 100) -> list[dict[str, Any]]:
        """Bookmarks marked as articles whose full body is not archived yet."""
        with self._lock:
            rows = self._conn.execute(
                """SELECT t.tweet_id,t.url,t.created_at FROM tweets t
                   WHERE t.has_article=1 AND t.deleted_at=0 AND t.purged_at=0
                     AND NOT EXISTS (SELECT 1 FROM articles a WHERE a.tweet_id=t.tweet_id)
                   ORDER BY t.synced_at DESC LIMIT ?""", (max(1, min(limit, 500)),)).fetchall()
        return [dict(row) for row in rows]

    def get_article(self, tweet_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """SELECT tweet_id,title,markdown,source,saved_at
                   FROM articles WHERE tweet_id=?""", (tweet_id,)
            ).fetchone()
        return dict(row) if row else None

    # ---- 下载队列 ----

    def add_media(self, tweet_id: str, kind: str, remote_url: str) -> None:
        """幂等：同一 tweet 的同一 URL 只入队一次。"""
        if not remote_url:
            return
        with self._lock:
            purged = self._conn.execute('SELECT purged_at FROM tweets WHERE tweet_id=?', (tweet_id,)).fetchone()
            if purged and purged[0]:
                return
            self._conn.execute(
                """INSERT OR IGNORE INTO media_files
                   (tweet_id, kind, remote_url, created_at)
                   VALUES (?,?,?,?)""",
                (tweet_id, kind, remote_url, time.time()),
            )
            self._conn.commit()

    def recover_interrupted_media(self) -> None:
        """Called once by the service, never by read/export clients."""
        with self._lock, self._conn:
            self._conn.execute("UPDATE media_files SET status='pending' WHERE status='downloading'")

    def claim_media(self, max_retries: int) -> dict[str, Any] | None:
        """原子领取一个待下载任务（pending，或可重试的 failed）。"""
        now = time.time()
        with self._lock:
            policy = self._conn.execute('SELECT * FROM download_policy WHERE id=1').fetchone()
            used = self._conn.execute('SELECT COALESCE(SUM(bytes),0) FROM media_files').fetchone()[0]
            if policy['paused'] or policy['mode']=='text' or policy['budget'] and used >= policy['budget']:
                return None
            kinds = {'all':('photo','video','gif','hls'), 'photos':('photo',), 'videos':('video','gif','hls')}[policy['mode']]
            placeholders = ','.join('?' for _ in kinds)
            row = self._conn.execute(
                f"""SELECT * FROM media_files
                   WHERE status IN ('pending', 'failed') AND retries<? AND next_retry_at<=? AND kind IN ({placeholders})
                   AND NOT EXISTS (SELECT 1 FROM tweets t WHERE t.tweet_id=media_files.tweet_id AND t.deleted_at>0)
                   ORDER BY created_at ASC LIMIT 1""",
                (max_retries, now, *kinds),
            ).fetchone()
            if not row:
                return None
            self._conn.execute(
                "UPDATE media_files SET status='downloading', error='', speed=0 WHERE id=?",
                (row["id"],),
            )
            self._conn.commit()
            return dict(row)

    def mark_done(self, media_id: int, local_path: str, size: int) -> None:
        with self._lock:
            self._conn.execute(
                """UPDATE media_files
                   SET status='done', local_path=?, bytes=?, total_bytes=?, speed=0, error=''
                   WHERE id=?""",
                (local_path, size, size, media_id),
            )
            self._conn.commit()

    def mark_failed(self, media_id: int, error: str, max_retries: int) -> None:
        with self._lock:
            row = self._conn.execute(
                "SELECT retries FROM media_files WHERE id=?", (media_id,)
            ).fetchone()
            retries = (row["retries"] if row else 0) + 1
            # 指数退避：1m, 2m, 4m … 上限 1h；超上限则永久 failed
            if retries >= max_retries:
                status, next_at = "failed", 0
            else:
                status = "pending"
                next_at = time.time() + min(3600, 60 * (2 ** (retries - 1)))
            self._conn.execute(
                """UPDATE media_files
                   SET status=?, retries=?, error=?, next_retry_at=?, speed=0
                   WHERE id=?""",
                (status, retries, error[:500], next_at, media_id),
            )
            self._conn.commit()

    def stale_signature_media(self) -> list[dict[str, Any]]:
        """Failed tasks whose signed CDN link expired and needs a fresh sync."""
        with self._lock:
            rows = self._conn.execute(
                """SELECT id,tweet_id,kind FROM media_files
                   WHERE status='failed' AND error LIKE '%媒体链接已过期%' ORDER BY id"""
            ).fetchall()
        return [dict(row) for row in rows]

    def mark_for_refresh(self, ids: list[int]) -> int:
        """Retire stale tasks so a later sync can enqueue the fresh URL."""
        if not isinstance(ids, list) or not 1 <= len(ids) <= 500 or any(
                not isinstance(value, int) or value <= 0 for value in ids):
            raise ValueError('请选择有效的过期任务')
        marks = ','.join('?' for _ in ids)
        with self._lock, self._conn:
            cur = self._conn.execute(
                f"UPDATE media_files SET status='removed', error='等待重新同步获取新链接' WHERE id IN ({marks}) AND status='failed'", ids)
            return cur.rowcount

    def exportable_media(self, kind: str = "") -> list[dict[str, Any]]:
        """Downloaded, visible media rows eligible for a type-based export."""
        where = ["m.status='done'", "m.local_path!=''",
                 "NOT EXISTS (SELECT 1 FROM tweets hidden WHERE hidden.tweet_id=m.tweet_id AND hidden.deleted_at>0)"]
        args: list[Any] = []
        if kind:
            where.append("m.kind=?")
            args.append(kind)
        with self._lock:
            rows = self._conn.execute(
                "SELECT m.id,m.kind,m.local_path FROM media_files m WHERE " +
                " AND ".join(where) + " ORDER BY m.id", args).fetchall()
        return [dict(r) for r in rows]

    def media_for_tweet(self, tweet_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM media_files WHERE tweet_id=? AND status!='removed' ORDER BY id",
                (tweet_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def tweet_media_done(self, tweet_id: str) -> bool:
        """该推文所有媒体都已 done（且至少有一个）。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT status FROM media_files WHERE tweet_id=? AND status!='removed'", (tweet_id,)
            ).fetchall()
        return bool(rows) and all(r["status"] == "done" for r in rows)

    def media_stats(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status, COUNT(*) AS n FROM media_files WHERE status!='removed' AND NOT EXISTS (SELECT 1 FROM tweets hidden WHERE hidden.tweet_id=media_files.tweet_id AND hidden.deleted_at>0) GROUP BY status"
            ).fetchall()
        stats = {"pending": 0, "downloading": 0, "done": 0, "failed": 0}
        for r in rows:
            stats[r["status"]] = r["n"]
        return stats

    def latest_tweet_id(self) -> str | None:
        """watermark：最新入库的一条 tweet_id。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT tweet_id FROM tweets ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
        return row["tweet_id"] if row else None

    def count_tweets(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS n FROM tweets WHERE deleted_at=0").fetchone()
        return row["n"]

    def start_run(self) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO sync_runs(started_at, status) VALUES (?, 'running')",
                (time.time(),),
            )
            self._conn.commit()
        return cur.lastrowid

    def finish_run(self, run_id: int, new_count: int,
                   status: str = "ok", error: str = "") -> None:
        with self._lock:
            self._conn.execute(
                """UPDATE sync_runs
                   SET finished_at=?, new_count=?, status=?, error=?
                   WHERE id=?""",
                (time.time(), new_count, status, error, run_id),
            )
            self._conn.commit()

    def consecutive_failures(self) -> int:
        with self._lock:
            rows = self._conn.execute(
                "SELECT status FROM sync_runs ORDER BY id DESC LIMIT 20"
            ).fetchall()
        n = 0
        for r in rows:
            if r["status"] == "failed":
                n += 1
            else:
                break
        return n

    def update_progress(self, media_id: int, received: int, total: int, speed: float) -> None:
        with self._lock, self._conn:
            self._conn.execute("""UPDATE media_files SET bytes=?, total_bytes=?, speed=?, updated_at=?
                                  WHERE id=? AND status='downloading'""",
                               (received, total, speed, time.time(), media_id))

    def list_bookmarks(self, query: str = "", kind: str = "", limit: int = 24, offset: int = 0, status: str = "", trash: bool = False, article: str = "", since: float | None = None, until: float | None = None) -> dict:
        where, args = ["t.deleted_at>0 AND t.purged_at=0" if trash else "t.deleted_at=0 AND t.purged_at=0"], []
        if article == 'saved':
            where.append("EXISTS (SELECT 1 FROM articles a WHERE a.tweet_id=t.tweet_id)")
        elif article == 'missing':
            where.append("t.has_article=1 AND NOT EXISTS (SELECT 1 FROM articles a WHERE a.tweet_id=t.tweet_id)")
        elif article == 'plain':
            where.append("t.has_article=0")
        if since is not None:
            where.append("t.synced_at>=?")
            args.append(since)
        if until is not None:
            where.append("t.synced_at<=?")
            args.append(until)
        if status == 'done':
            where.append("EXISTS (SELECT 1 FROM media_files m WHERE m.tweet_id=t.tweet_id AND m.status!='removed') AND NOT EXISTS (SELECT 1 FROM media_files m WHERE m.tweet_id=t.tweet_id AND m.status!='removed' AND m.status!='done')")
        elif status == 'incomplete':
            where.append("EXISTS (SELECT 1 FROM media_files m WHERE m.tweet_id=t.tweet_id AND m.status!='removed' AND m.status!='done')")
        elif status:
            where.append("EXISTS (SELECT 1 FROM media_files m WHERE m.tweet_id=t.tweet_id AND m.status=?)")
            args.append(status)
        if query:
            where.append("(t.text LIKE ? ESCAPE '\\' OR t.author LIKE ? ESCAPE '\\' OR t.screen_name LIKE ? ESCAPE '\\')")
            escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            args += ["%" + escaped + "%"] * 3
        if kind == "text":
            where.append("NOT EXISTS (SELECT 1 FROM media_files m WHERE m.tweet_id=t.tweet_id AND m.status!='removed')")
        elif kind:
            where.append("EXISTS (SELECT 1 FROM media_files m WHERE m.tweet_id=t.tweet_id AND m.status!='removed' AND m.kind=?)")
            args.append(kind)
        clause = " WHERE " + " AND ".join(where) if where else ""
        with self._lock:
            total = self._conn.execute("SELECT COUNT(*) FROM tweets t" + clause, args).fetchone()[0]
            rows = self._conn.execute("SELECT t.* FROM tweets t" + clause +
                                      " ORDER BY t.synced_at DESC, t.rowid DESC LIMIT ? OFFSET ?",
                                      args + [limit, offset]).fetchall()
            items = []
            for row in rows:
                item = dict(row)
                item["media"] = [dict(m) for m in self._conn.execute(
                    "SELECT id,kind,status,bytes,total_bytes,error FROM media_files WHERE tweet_id=? AND status!='removed' ORDER BY id",
                    (row["tweet_id"],)).fetchall()]
                article = self._conn.execute(
                    "SELECT title FROM articles WHERE tweet_id=?", (row["tweet_id"],)
                ).fetchone()
                item["article_saved"] = article is not None
                item["article_title"] = article["title"] if article else ""
                items.append(item)
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def set_deleted(self, ids: list[str], restore: bool = False) -> int:
        if not isinstance(ids, list) or not 1 <= len(ids) <= 100 or any(
                not isinstance(tid, str) or not tid.isascii() or not tid.isdigit() for tid in ids):
            raise ValueError('请选择 1–100 条有效书签')
        marks = ','.join('?' for _ in ids)
        with self._lock, self._conn:
            if not restore and self._conn.execute(
                    f"SELECT 1 FROM media_files WHERE tweet_id IN ({marks}) AND status='downloading'", ids).fetchone():
                raise ValueError('选中书签仍有媒体正在下载，请下载结束后再删除')
            cur = self._conn.execute(f"UPDATE tweets SET deleted_at=? WHERE tweet_id IN ({marks}) AND purged_at=0",
                                     [0 if restore else time.time(), *ids])
            return cur.rowcount

    def list_runs(self, limit: int = 24, offset: int = 0) -> dict:
        with self._lock:
            total = self._conn.execute("SELECT COUNT(*) FROM sync_runs").fetchone()[0]
            items = [dict(r) for r in self._conn.execute(
                "SELECT * FROM sync_runs ORDER BY id DESC LIMIT ? OFFSET ?", (limit, offset))]
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def list_downloads(self, status: str = "", limit: int = 24, offset: int = 0) -> dict:
        clause = " WHERE m.status!='removed' AND NOT EXISTS (SELECT 1 FROM tweets hidden WHERE hidden.tweet_id=m.tweet_id AND hidden.deleted_at>0)" + (" AND m.status=?" if status else "")
        args = [status] if status else []
        with self._lock:
            total = self._conn.execute("SELECT COUNT(*) FROM media_files m" + clause, args).fetchone()[0]
            items = [dict(r) for r in self._conn.execute(
                """SELECT m.id,m.tweet_id,m.kind,m.status,m.bytes,m.total_bytes,m.speed,m.updated_at,
                          m.retries,m.error,m.next_retry_at,m.created_at,t.author,t.screen_name
                   FROM media_files m LEFT JOIN tweets t ON t.tweet_id=m.tweet_id""" + clause +
                " ORDER BY CASE m.status WHEN 'downloading' THEN 0 WHEN 'failed' THEN 1 WHEN 'pending' THEN 2 ELSE 3 END, m.id DESC LIMIT ? OFFSET ?",
                args + [limit, offset])]
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def retry_media(self, media_id: int) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute("""UPDATE media_files SET status='pending', retries=0,
                error='',next_retry_at=0,speed=0 WHERE id=? AND NOT EXISTS (SELECT 1 FROM tweets hidden WHERE hidden.tweet_id=media_files.tweet_id AND hidden.deleted_at>0) AND status IN ('pending','failed')""", (media_id,))
        return cur.rowcount > 0

    def remove_media(self, media_id: int) -> bool:
        """Remove a failed job from the queue.

        A tombstone row is kept so the unique (tweet_id, remote_url) constraint
        prevents a later re-sync from silently re-queuing a job the user removed.
        """
        if not isinstance(media_id, int) or media_id <= 0:
            raise ValueError('invalid media id')
        with self._lock, self._conn:
            cur = self._conn.execute(
                """UPDATE media_files SET status='removed', error='', local_path='',
                   bytes=0, total_bytes=0, speed=0, next_retry_at=0
                   WHERE id=? AND status='failed'""",
                (media_id,),
            )
        return cur.rowcount > 0

    def get_media(self, media_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM media_files WHERE id=?", (media_id,)).fetchone()
        return dict(row) if row else None

    def download_policy(self):
        with self._lock:
            row = dict(self._conn.execute('SELECT mode,budget,paused FROM download_policy WHERE id=1').fetchone())
            used = self._conn.execute('SELECT COALESCE(SUM(bytes),0) FROM media_files').fetchone()[0]
        row['budget_reached'] = bool(row['budget'] and used >= row['budget'])
        return row

    def set_download_policy(self, mode, budget, paused):
        if mode not in {'all','photos','videos','text'} or type(budget) is not int or not 0 <= budget <= 1024**5 or type(paused) is not bool:
            raise ValueError('下载范围或媒体预算无效')
        with self._lock, self._conn:
            self._conn.execute('UPDATE download_policy SET mode=?,budget=?,paused=? WHERE id=1',(mode,budget,int(paused)))

    def close(self) -> None:
        with self._lock:
            self._conn.close()
