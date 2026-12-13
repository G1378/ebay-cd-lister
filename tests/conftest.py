import io, os, sys, json, re
import pytest
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))


@pytest.fixture
def env(tmp_path, monkeypatch):
    for k in ("DATABASE_URL", "POSTGRES_URL", "VERCEL", "APP_PASSWORD", "BLOB_READ_WRITE_TOKEN", "BLOB_STORE_ID"):
        monkeypatch.delenv(k, raising=False)
    for k, v in {"DB_PATH": str(tmp_path / "cds.db"), "OPENROUTER_API_KEY": "test", "VALIDATION_ENABLED": "false",
                 "AI_BACKOFF": "0"}.items():
        monkeypatch.setenv(k, v)
    pg = os.environ.get("TEST_DATABASE_URL")
    if pg:
        import psycopg
        with psycopg.connect(pg, autocommit=True) as c:
            c.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
        monkeypatch.setenv("DATABASE_URL", pg)
        from app import db
        db._ready.clear()
    return tmp_path


def photo(w=2400, h=1800, color="white", fmt="JPEG"):
    b = io.BytesIO()
    Image.new("RGB", (w, h), color).save(b, fmt)
    return b.getvalue()


class FakeModel:
    """Stands in for llm.chat: detection finds `boxes` on the full view; identification answers per object."""
    def __init__(self, boxes, answers):
        self.boxes, self.answers, self.log = boxes, answers, []

    def __call__(self, kind, model, parts, max_tokens):
        self.log.append(kind)
        call = [{"kind": kind, "provider": "fake", "model": model, "ok": 1, "units": 1, "duration_ms": 1,
                 "cost_usd": 0.001, "input_tokens": 10, "output_tokens": 5}]
        if kind == "detect":
            first = self.log.count("detect") == 1
            return json.dumps({"items": self.boxes if first else []}), call, False
        ids = [m.group(1) for p in parts[1:] if isinstance(p, str) for m in [re.match(r"Object (\S+?)\. ", p)] if m]
        out = []
        for oid in ids:
            a = self.answers[int(oid[-3:]) - 1]
            if a is None:
                continue
            out.append({"object_id": oid, **a})
        return json.dumps({"items": out}), call, False


def box(n):
    return {"left": 20 + n * 190, "top": 100, "right": 180 + n * 190, "bottom": 500, "category": "cd", "score": .9}


CLEAR = {"category": "cd", "title": "Blue Train", "creator": "John Coltrane", "basis": "printed_text",
         "certainty": "certain", "visibility": "clear"}
