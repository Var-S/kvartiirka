"""Operational and usage statistics for the local dashboard."""

import hashlib
import time
from urllib.parse import urlsplit

MOSCOW_OFFSET = 3 * 3600


def setup(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS source_runs (
      id INTEGER PRIMARY KEY, source TEXT NOT NULL, host TEXT NOT NULL,
      started INTEGER NOT NULL, duration_ms INTEGER NOT NULL, error TEXT,
      read_count INTEGER NOT NULL, new_count INTEGER NOT NULL, match_count INTEGER NOT NULL
    );
    CREATE INDEX IF NOT EXISTS source_runs_time ON source_runs(started);
    CREATE TABLE IF NOT EXISTS usage_daily (
      day INTEGER NOT NULL, action TEXT NOT NULL, count INTEGER NOT NULL,
      PRIMARY KEY(day,action)
    );
    CREATE TABLE IF NOT EXISTS operation_log (
      id INTEGER PRIMARY KEY, at INTEGER NOT NULL, action TEXT NOT NULL, detail TEXT
    );
    CREATE INDEX IF NOT EXISTS operation_log_time ON operation_log(at);
    """)
    if "status" not in {row[1] for row in db.execute("PRAGMA table_info(source_runs)")}:
        db.execute("ALTER TABLE source_runs ADD COLUMN status TEXT")


def usage(db, action):
    day = (int(time.time()) + MOSCOW_OFFSET) // 86400
    db.execute("""INSERT INTO usage_daily VALUES (?,?,1)
                  ON CONFLICT(day,action) DO UPDATE SET count=count+1""", (day, action))


def event(db, action, detail=None):
    db.execute("INSERT INTO operation_log(at,action,detail) VALUES (?,?,?)",
               (int(time.time()), action, detail))


def record(db, source, started, elapsed, error=None, counts=(0, 0, 0), *, status=None):
    source_id = hashlib.sha256(source.encode()).hexdigest()
    db.execute("""INSERT INTO source_runs(source,host,started,duration_ms,error,read_count,new_count,match_count,status)
                  VALUES (?,?,?,?,?,?,?,?,?)""",
               (source_id, urlsplit(source).hostname, started, round(elapsed * 1000), error, *counts, status))


def prune(db):
    now = int(time.time())
    db.execute("DELETE FROM source_runs WHERE started < ?", (now - 90 * 86400,))
    db.execute("DELETE FROM operation_log WHERE at < ?", (now - 90 * 86400,))
    db.execute("DELETE FROM usage_daily WHERE day < ?", (now // 86400 - 365,))


def snapshot(db, days=7):
    first_day = (int(time.time()) + MOSCOW_OFFSET) // 86400 - days + 1
    since = first_day * 86400 - MOSCOW_OFFSET
    source_rows = db.execute("""
        SELECT r.*, last.error AS latest_error, last.started AS latest_check, last.status AS latest_status
        FROM (
            SELECT source, host, count(*) AS checks, sum(error IS NULL) AS successes,
                   round(avg(duration_ms)) AS avg_ms, max(duration_ms) AS max_ms,
                   sum(read_count) AS listings, sum(new_count) AS new_listings,
                   sum(match_count) AS matches, max(id) AS last_id
            FROM source_runs WHERE started >= ? GROUP BY source, host
        ) AS r JOIN source_runs AS last ON last.id=r.last_id ORDER BY r.host
        """, (since,))
    sources = [dict(row) for row in source_rows]
    historical_success = dict(db.execute(
        "SELECT source,max(started) FROM source_runs WHERE error IS NULL GROUP BY source"))
    feed_state = {hashlib.sha256(url.encode()).hexdigest(): (checked, next_at)
                  for url, checked, next_at in db.execute("SELECT url,checked,next_at FROM feeds")}
    for source in sources:
        key = source["source"]
        checked, next_at = feed_state.get(key, (None, None))
        source["last_success"] = checked or historical_success.get(key)
        source["next_check"] = next_at or None
    timeline = [dict(row) for row in db.execute("""
        SELECT (started + ?) / 86400 AS day, source, count(*) AS checks,
               sum(error IS NULL) AS successes FROM source_runs WHERE started >= ?
        GROUP BY day, source ORDER BY day
        """, (MOSCOW_OFFSET, since))]
    recent_checks = [dict(row) for row in db.execute("""
        SELECT host,started,duration_ms,error,read_count,new_count,match_count,status
        FROM source_runs WHERE started >= ? ORDER BY id DESC LIMIT 100
        """, (since,))]
    daily = [dict(row) for row in db.execute(
        "SELECT day,action,count FROM usage_daily WHERE day>=? ORDER BY day,action", (first_day,))]
    logs = [dict(row) for row in db.execute(
        "SELECT at,action,detail FROM operation_log WHERE at>=? ORDER BY id DESC LIMIT 100", (since,))]
    subscriber = db.execute("""SELECT count(*) AS total,
        coalesce(sum(json_extract(settings,'$.enabled') = 1),0) AS active FROM subscriptions""").fetchone()
    queue = db.execute("""SELECT count(*) AS pending FROM bot_queue
        WHERE fingerprint IS NOT NULL AND delivered IS NULL""").fetchone()
    return dict(days=days, sources=sources, timeline=timeline, checks=recent_checks,
                usage=daily, logs=logs, subscribers=dict(subscriber), queue=dict(queue))
