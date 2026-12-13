"""Move an existing install (cds.db + img/) into Vercel Postgres + Blob. Keeps ids and SKUs, so live eBay
listings stay linked. The source is only read.
Usage: DATABASE_URL=... BLOB_READ_WRITE_TOKEN=... python -m scripts.import_sqlite data/cds.db
"""
import os, sys, shutil, sqlite3, tempfile
from app import db
from app.storage import storage, Local

TABLES = ("photos", "jobs", "items", "api_calls", "item_images")


def main(source):
    target = {k: os.environ.pop(k) for k in ("DATABASE_URL", "POSTGRES_URL", "BLOB_READ_WRITE_TOKEN",
                                             "BLOB_STORE_ID", "VERCEL") if k in os.environ}
    if not (target.get("DATABASE_URL") or target.get("POSTGRES_URL")):
        sys.exit("set DATABASE_URL to the destination database")
    if not os.path.isfile(source):
        sys.exit(f"{source} not found")
    with tempfile.TemporaryDirectory() as work:
        with sqlite3.connect(source) as s, sqlite3.connect(os.path.join(work, "cds.db")) as d:
            s.backup(d)
        src = os.path.dirname(source) or "."
        for folder in ("img", "files"):
            if os.path.isdir(os.path.join(src, folder)):
                shutil.copytree(os.path.join(src, folder), os.path.join(work, folder))
        os.environ["DB_PATH"] = os.path.join(work, "cds.db")
        db.migrate()  # upgrade the copy (also recovers items the old app dropped)
        local = Local()
        with db.tx() as c:
            data = {t: c.all(f"SELECT * FROM {t}") for t in TABLES}
        os.environ.update(target)
        with db.tx() as c:
            if c.one("SELECT COUNT(*) AS n FROM items")["n"]:
                sys.exit("destination already has items; refusing to merge")
        keys = [r["image_key"] for r in data["item_images"]]
        keys += [r["crop_reference"] for r in data["items"] if r["crop_reference"]]
        keys += [r[k] for r in data["jobs"] for k in ("original_key", "overview_key") if r[k]]
        if keys and not (target.get("BLOB_READ_WRITE_TOKEN") or target.get("BLOB_STORE_ID")):
            sys.exit("there are images to copy: set BLOB_READ_WRITE_TOKEN")
        store = storage()
        for key in keys:  # files first: a failure here leaves the database empty, so just rerun
            blob = local.get(key)
            if blob:
                store.put(key, blob, "image/jpeg")
        with db.tx() as c:
            for t in TABLES:
                for row in data[t]:
                    if t == "api_calls":
                        row.pop("id")
                    c.insert(t, row)
            if c.pg:
                c.run("SELECT setval(pg_get_serial_sequence('items','id'), GREATEST((SELECT MAX(id) FROM items),1))")
    print({t: len(v) for t, v in data.items()}, "files:", len(keys))


if __name__ == "__main__":
    main(sys.argv[1])
