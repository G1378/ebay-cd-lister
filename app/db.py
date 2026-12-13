"""SQLite (local) or Postgres (DATABASE_URL), with versioned migrations. SQL uses '?' placeholders."""
import os, time, json, sqlite3, glob, uuid, hashlib, threading
from contextlib import contextmanager
from .config import env, on_vercel
from .storage import storage, data_dir

_ready = set()
_lock = threading.Lock()


def pg_url():
    return _clean(env("DATABASE_URL") or env("POSTGRES_URL"))


def _clean(url):
    """Drop provider-only query parameters (Vercel's Supabase connector adds supa=...), which libpq rejects."""
    if not url.startswith(("postgres://", "postgresql://")) or "?" not in url:
        return url
    from psycopg import pq
    known = {o.keyword.decode() for o in pq.Conninfo.get_defaults()} | {"ssl"}
    base, query = url.rsplit("?", 1)
    kept = "&".join(p for p in query.split("&") if p.split("=")[0] in known)
    return f"{base}?{kept}" if kept else base


class Conn:
    def __init__(self, raw, pg):
        self.raw, self.pg = raw, pg

    def run(self, sql, params=()):
        return self.raw.execute(sql.replace("?", "%s") if self.pg else sql, tuple(params) or None if self.pg else tuple(params))

    def all(self, sql, params=()):
        return [dict(r) for r in self.run(sql, params).fetchall()]

    def one(self, sql, params=()):
        r = self.run(sql, params).fetchone()
        return dict(r) if r else None

    def insert(self, table, row):
        cols = ",".join(row)
        self.run(f"INSERT INTO {table}({cols}) VALUES({','.join('?' * len(row))})", row.values())

    def update(self, table, row, where, params=()):
        sets = ",".join(f"{k}=?" for k in row)
        return self.run(f"UPDATE {table} SET {sets} WHERE {where}", (*row.values(), *params)).rowcount


def _open():
    if pg_url():
        import psycopg
        from psycopg.rows import dict_row
        # prepare_threshold=None: safe behind pooled (pgbouncer) connection strings
        return Conn(psycopg.connect(pg_url(), row_factory=dict_row, prepare_threshold=None), True)
    if on_vercel():
        raise RuntimeError("Vercel deployment needs DATABASE_URL (Postgres); SQLite would lose data")
    raw = sqlite3.connect(env("DB_PATH", "cds.db"), timeout=30)
    raw.row_factory = sqlite3.Row
    return Conn(raw, False)


@contextmanager
def tx():
    """One transaction: commits on success, rolls back on error."""
    migrate()
    c = _open()
    try:
        yield c
        c.raw.commit()
    except BaseException:
        c.raw.rollback()
        raise
    finally:
        c.raw.close()


def migrate():
    key = pg_url() or os.path.abspath(env("DB_PATH", "cds.db"))
    if key in _ready:
        return
    with _lock:
        if key in _ready:
            return
        c = _open()
        try:
            c.run("SELECT pg_advisory_xact_lock(727001)" if c.pg else "BEGIN IMMEDIATE")
            c.run("CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY)")
            done = {r["version"] for r in c.all("SELECT version FROM schema_migrations")}
            here = os.path.join(os.path.dirname(__file__), "migrations")
            for path in sorted(glob.glob(os.path.join(here, "*.sql"))):
                v = int(os.path.basename(path).split("_")[0])
                if v in done:
                    continue
                with open(path) as f:
                    sql = f.read().replace("{{SERIAL}}", "SERIAL PRIMARY KEY" if c.pg else "INTEGER PRIMARY KEY AUTOINCREMENT")
                for stmt in sql.split(";"):
                    if stmt.strip():
                        c.run(stmt)
                if v == 2:
                    _recover_dropped(c)
                    if not c.pg:
                        _adopt_photos(c)
                c.run("INSERT INTO schema_migrations(version) VALUES(?)", (v,))
            c.raw.commit()
        except BaseException:
            c.raw.rollback()
            raise
        finally:
            c.raw.close()
        _ready.add(key)


def _recover_dropped(c):
    """The old app stored each raw AI reply but skipped entries lacking artist or title. Restore those."""
    now = time.time()
    for p in c.all("SELECT hash, result FROM photos"):
        try:
            found = json.loads(p["result"])
        except (TypeError, ValueError):
            continue
        for n, d in enumerate(found if isinstance(found, list) else []):
            if not isinstance(d, dict) or (d.get("artist") and d.get("title")):
                continue
            title, artist = d.get("title") or None, d.get("artist") or None
            c.insert("items", {
                "sku": uuid.uuid4().hex[:12], "object_id": f"legacy-{p['hash'][:12]}-{n}", "category": "cd",
                "artist": str(artist) if artist else None, "title": str(title) if title else None,
                "identification_status": "needs_review" if (title or artist) else "unidentified", "needs_review": 1,
                "identification_evidence": json.dumps({"recovered_from_legacy_upload": d}),
                "created_at": now, "updated_at": now})


def _adopt_photos(c):
    """Register item photos the old app saved as img/{id}_*.jpg next to the database."""
    store = storage()
    for path in sorted(glob.glob(os.path.join(data_dir(), "img", "*_*.jpg"))):
        iid = os.path.basename(path).split("_")[0]
        if iid.isdigit():
            key = f"items/{iid}/{hashlib.sha1(path.encode()).hexdigest()[:12]}.jpg"
            with open(path, "rb") as f:
                store.put(key, f.read())
            c.insert("item_images", {"image_key": key, "item_id": int(iid), "created_at": time.time()})
