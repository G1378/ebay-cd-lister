import json, sqlite3
import pytest
from fastapi.testclient import TestClient
from conftest import photo, FakeModel, box, CLEAR
from app.main import app, publish_blocker
from app.db import tx
from app.pipeline import llm, detect, jobs, imaging, scoring, identify


def run(client, raw, level="standard"):
    uid = "a" * 32
    parts = [raw[i:i + 3000] for i in range(0, len(raw), 3000)][:9] if len(raw) < 27000 else [raw]
    for n, p in enumerate(parts):
        assert client.put(f"/api/uploads/{uid}/{n}", content=p).status_code == 200
    j = client.post("/api/jobs", json={"upload_id": uid, "parts": len(parts), "level": level}).json()
    for _ in range(10):
        s = client.post(f"/api/jobs/{j['job_id']}/step").json()
        if s["status"] in jobs.DONE:
            return j["job_id"], s
    raise AssertionError("job did not finish")


def test_nothing_is_lost_and_duplicates_stay_separate(env, monkeypatch):
    answers = [CLEAR, CLEAR, {"title": None}, None, {**CLEAR, "creator": None}]
    monkeypatch.setattr(llm, "chat", FakeModel([box(n) for n in range(5)], answers))
    c = TestClient(app)
    job_id, s = run(c, photo())
    assert s["objects"] == 5
    assert s["counts"] == {"identified": 3, "unidentified": 1, "processing_failed": 1}
    rows = c.get("/api/items").json()
    assert len({r["object_id"] for r in rows}) == 5
    assert sum(r["title"] == "Blue Train" for r in rows) == 3
    assert s["cost_usd"] > 0
    assert c.get(f"/api/items/{rows[0]['id']}/crop").headers["content-type"] == "image/jpeg"
    assert c.get(f"/api/jobs/{job_id}/original").content == photo()  # original untouched
    assert c.get("/api/stats").json()[0]["objects"] == 5


def test_retry_one_object_and_user_correction(env, monkeypatch):
    fake = FakeModel([box(0), box(1)], [CLEAR, None])
    monkeypatch.setattr(llm, "chat", fake)
    c = TestClient(app)
    job_id, _ = run(c, photo())
    bad = [r for r in c.get("/api/items").json() if r["identification_status"] == "processing_failed"][0]
    fake.answers = [CLEAR, {**CLEAR, "title": "Giant Steps"}]
    fake.log.clear()
    assert c.post(f"/api/items/{bad['id']}/retry").json()["job_id"] == job_id
    c.post(f"/api/jobs/{job_id}/step")
    assert fake.log == ["identify"]  # no re-detection, only the one object
    assert c.get(f"/api/items/{bad['id']}").json()["title"] == "Giant Steps"
    c.patch(f"/api/items/{bad['id']}", json={"title": "My Title", "creator": "Me"})
    got = c.get(f"/api/items/{bad['id']}").json()
    assert (got["title"], got["creator"], got["needs_review"]) == ("My Title", "Me", 0)
    assert got["identification_evidence"]["user_corrected"]


def test_detection_failure_is_visible_and_retryable(env, monkeypatch):
    def down(*a):
        raise llm.LLMError("timeout", [{"kind": "detect", "provider": "x", "ok": 0}])
    monkeypatch.setattr(llm, "chat", down)
    c = TestClient(app)
    job_id, s = run(c, photo())
    assert s["status"] == "failed" and "timeout" in s["error"]
    monkeypatch.setattr(llm, "chat", FakeModel([box(0)], [CLEAR]))
    c.post(f"/api/jobs/{job_id}/retry")
    assert c.post(f"/api/jobs/{job_id}/step").json()["status"] in ("processing", "queued")
    assert c.post(f"/api/jobs/{job_id}/step").json()["objects"] == 1


def test_economy_batches_and_high_escalates_only_hard_items(env, monkeypatch):
    fake = FakeModel([box(n) for n in range(6)], [CLEAR] * 6)
    monkeypatch.setattr(llm, "chat", fake)
    run(TestClient(app), photo(), "economy")
    assert fake.log.count("identify") == 1
    fake = FakeModel([box(0), box(1)], [CLEAR, {**CLEAR, "certainty": "unsure", "basis": "artwork"}])
    monkeypatch.setattr(llm, "chat", fake)
    run(TestClient(app), photo(color="red"), "high")
    assert fake.log.count("verify") == 1


def test_same_photo_is_not_paid_for_twice(env, monkeypatch):
    monkeypatch.setattr(llm, "chat", FakeModel([box(0)], [CLEAR]))
    c = TestClient(app)
    assert c.post("/api/upload", files={"file": ("a.jpg", photo())}).json()["added"] == 1
    assert c.post("/api/upload", files={"file": ("a.jpg", photo())}).json()["cached"] is True


def test_legacy_database_is_migrated_and_dropped_items_recovered(env, monkeypatch):
    import os
    if os.environ.get("TEST_DATABASE_URL"):
        pytest.skip("legacy upgrade path is SQLite; Postgres uses scripts/import_sqlite.py")
    old = sqlite3.connect(env / "cds.db")
    old.executescript(open("app/migrations/001_legacy.sql").read().replace("{{SERIAL}}", "INTEGER PRIMARY KEY"))
    old.execute("INSERT INTO items(sku,artist,title,status) VALUES('s1','A','Kept','listed')")
    found = [{"artist": "A", "title": "Kept"}, {"artist": "", "title": "No Artist"}, {}]
    old.execute("INSERT INTO photos VALUES('h',?)", (json.dumps(found),))
    old.commit(); old.close()
    (env / "img").mkdir()
    (env / "img" / "1_abc.jpg").write_bytes(photo(200, 200))
    rows = TestClient(app).get("/api/items").json()
    assert len(rows) == 3
    kept = [r for r in rows if r["title"] == "Kept"][0]
    assert (kept["sku"], kept["status"], kept["identification_status"], kept["photos"]) == ("s1", "listed", "identified", 1)
    assert sorted(r["identification_status"] for r in rows) == ["identified", "needs_review", "unidentified"]


def test_merge_removes_double_boxes_but_keeps_neighbours_and_stacks():
    d = lambda b, s=.9, t=False: {"box": b, "score": s, "truncated": t, "category": "cd"}
    spines = [d([0, 0, 40, 400]), d([42, 0, 82, 400])]  # identical copies side by side
    on_top = d([200, 200, 260, 260])                    # disc lying on a book
    book = d([150, 150, 500, 500])
    kept, dropped = detect.merge(spines + [on_top, book, d([2, 1, 41, 398], .5), d([150, 150, 500, 300], .8, True)])
    assert len(kept) == 4 and len(dropped) == 2


def test_tiles_cover_image_and_coordinates_map_back(env, monkeypatch):
    for x0, y0, x1, y1 in detect.grid(4000, 3000, 2):
        assert 0 <= x0 < x1 <= 4000 and 0 <= y0 < y1 <= 3000
    reply = json.dumps({"items": [{"left": 0, "top": 0, "right": 100, "bottom": 100, "category": "Blu-ray"}]})
    monkeypatch.setattr(llm, "chat", lambda *a: (reply, [{"ok": 1}], False))
    im, _ = imaging.load(photo(2000, 1000))
    found, _, _ = detect.VLMDetector()._one(im, (1000, 500, 2000, 1000))
    assert found[0]["box"] == [1000, 500, 1100, 600] and found[0]["category"] == "bluray" and found[0]["truncated"]


def test_truncated_and_messy_model_json_is_salvaged():
    assert [o["a"] for o in llm.objects('```json\n{"items":[{"a":1},{"a":2},{"a":')] == [1, 2]
    assert [o["a"] for o in llm.objects('Sure! {"items":[{"a":1}]} done')] == [1]
    assert llm.objects('{"items":[]}') == [{"items": []}]


def test_scoring_is_evidence_based():
    res = identify.Result(object_id="x", title="Blue Train", basis="artwork", certainty="certain", visibility="clear")
    alone = scoring.score(res, "", {})
    with_ocr = scoring.score(res, "BLUE TRAIN coltrane", {})
    conflict = scoring.score(res, "BLUE TRAIN", {}, (identify.Result(object_id="x", title="Other"), True))
    assert alone[1] == "needs_review" and with_ocr[1] == "identified" and conflict[1] == "needs_review"
    assert scoring.score(identify.Result(object_id="x"), "", {})[1] == "unidentified"


def test_bad_uploads_rejected(env):
    c = TestClient(app)
    assert c.post("/api/upload", files={"file": ("a.jpg", b"nope")}).status_code == 400
    assert c.put("/api/uploads/../0", content=b"x").status_code in (400, 404, 405)


def test_auth_and_csrf(env, monkeypatch):
    c = TestClient(app)
    monkeypatch.setenv("VERCEL", "1")
    assert c.get("/api/items").status_code == 503  # fails closed
    monkeypatch.delenv("VERCEL")
    monkeypatch.setenv("APP_PASSWORD", "pw")
    assert c.get("/api/items").status_code == 401
    assert c.get("/api/items", auth=("u", "pw")).status_code == 200
    r = c.post("/api/push", json={"ids": []}, auth=("u", "pw"), headers={"origin": "https://evil.example"})
    assert r.status_code == 403


def test_publish_guard_and_listing_photos(env, monkeypatch):
    from app import ebay
    monkeypatch.setattr(llm, "chat", FakeModel([box(0), box(1)], [CLEAR, {**CLEAR, "category": "dvd"}]))
    monkeypatch.setattr(ebay, "upload_image", lambda d: "url")
    monkeypatch.setattr(ebay, "push", lambda it, urls, publish: ("offer1", "listing1"))
    c = TestClient(app)
    run(c, photo())
    rows = c.get("/api/items").json()
    for r in rows:
        assert c.post(f"/api/items/{r['id']}/images", files=[("files", ("p.jpg", photo(300, 300)))]).json() == {"photos": 1}
    res = c.post("/api/push", json={"ids": [r["id"] for r in rows]}).json()
    assert sorted(x["status"] for x in res) == ["error", "listed"]
    assert publish_blocker({"category": "cd", "identification_status": "needs_review", "artist": "a", "title": "b"})


def test_unusable_coordinates_are_reported_not_silent(env, monkeypatch):
    monkeypatch.setattr(llm, "chat", FakeModel([box(0), {**box(0), "left": 5000, "right": 5100}], [CLEAR]))
    _, s = run(TestClient(app), photo())
    assert s["objects"] == 1 and any("coordinates" in w for w in s["warnings"])


def test_eval_metrics_and_import_tooling(env):
    from eval.metrics import evaluate
    truth = [{"box": [0, 0, 10, 10], "title": "The Wall"}, {"box": [20, 0, 30, 10], "title": "X"}]
    preds = [{"box": [0, 0, 10, 10], "title": "Wall", "status": "identified"},
             {"box": [1, 1, 10, 10], "title": "Wall", "status": "identified"}]
    m = evaluate(truth, preds)
    assert (m["missed"], m["extra"], m["duplicate_detections"], m["correct_titles"], m["false_identifications"]) == (1, 1, 1, 1, 1)


def test_health_and_storage_errors_are_visible(env, monkeypatch):
    from app import main
    from vercel.headers import get_headers
    seen = []

    class Broken:
        def put(self, *a):
            seen.append(get_headers().get("x-vercel-oidc-token"))  # must reach the storage call
            raise RuntimeError("Missing Blob credentials")

    c = TestClient(app)
    assert c.get("/api/health").json()["storage_check"] == "ok"
    monkeypatch.setattr(main, "storage", Broken)
    token = {"x-vercel-oidc-token": "tok"}
    r = c.put(f"/api/uploads/{'b' * 32}/0", content=b"x", headers=token)
    assert r.status_code == 500 and "Missing Blob credentials" in r.json()["detail"]
    assert "Missing Blob" in c.get("/api/health", headers=token).json()["storage_check"]
    assert seen == ["tok", "tok"]


def test_supabase_connector_url_is_accepted_and_errors_are_shown(env, monkeypatch):
    from psycopg.conninfo import conninfo_to_dict
    from app import db, main
    monkeypatch.setenv("POSTGRES_URL", "postgres://u:p@h.pooler.supabase.com:6543/postgres?sslmode=require&supa=base-pooler.x")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    got = conninfo_to_dict(db.pg_url())
    assert got["sslmode"] == "require" and got["port"] == "6543" and "supa" not in got

    def boom():
        raise RuntimeError("database unreachable")
    monkeypatch.setattr(main, "tx", boom)
    r = TestClient(app).get("/api/items")
    assert r.status_code == 500 and "database unreachable" in r.json()["detail"]
