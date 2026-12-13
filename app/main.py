import json, re, time, uuid, base64, secrets, logging
from typing import List
from urllib.parse import urlsplit
from fastapi.concurrency import run_in_threadpool
from vercel.headers import set_headers
from fastapi import FastAPI, UploadFile, File, Form, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from . import ebay
from .config import env, num, on_vercel, level, LEVEL_NAMES, CATEGORIES
from .db import tx
from .storage import storage
from .pipeline import imaging, jobs, scoring

app = FastAPI()
STATIC = __file__.rsplit("main.py", 1)[0] + "static/index.html"
MAX_PART = 3_500_000  # under Vercel's 4.5 MB request limit


@app.middleware("http")
async def guard(request: Request, call_next):
    set_headers(request.headers)  # Blob reads Vercel's per-request OIDC token from here
    password = env("APP_PASSWORD")
    if not password and on_vercel():
        return JSONResponse({"detail": "Set APP_PASSWORD: this app can publish to eBay and spend AI credit."}, 503)
    if password:
        try:
            given = base64.b64decode(request.headers.get("authorization", "")[6:]).decode().split(":", 1)[1]
        except Exception:
            given = ""
        if not secrets.compare_digest(given.encode(), password.encode()):
            return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="lister"'})
    origin = request.headers.get("origin")  # block cross-site writes using cached basic-auth credentials
    if request.method not in ("GET", "HEAD") and origin and urlsplit(origin).netloc != request.headers.get("host"):
        return JSONResponse({"detail": "cross-origin request refused"}, 403)
    try:
        return await call_next(request)
    except Exception as e:  # show the cause in the page (owner only: the app is behind APP_PASSWORD)
        logging.exception("request failed")
        return JSONResponse({"detail": f"{type(e).__name__}: {e}"[:400]}, 500)


@app.get("/")
def index():
    return FileResponse(STATIC)


@app.get("/api/health")
def health():
    """Setup self-check. Reports which settings exist, never their values."""
    out = {name: bool(env(name)) for name in ("APP_PASSWORD", "OPENROUTER_API_KEY", "DATABASE_URL", "POSTGRES_URL",
                                              "BLOB_STORE_ID", "BLOB_READ_WRITE_TOKEN")}

    def database():
        with tx() as c:
            c.one("SELECT COUNT(*) AS n FROM items")

    def files():
        store = storage()
        store.put("health/check", b"ok", "text/plain")
        if store.get("health/check") != b"ok":
            raise RuntimeError("could not read back the test file")
        store.delete("health/check")

    for name, check in (("database_check", database), ("storage_check", files)):
        try:
            check()
            out[name] = "ok"
        except Exception as e:
            out[name] = f"{type(e).__name__}: {e}"[:400]
    return out


# ---------- uploads and jobs ----------
def _key(upload_id, n):
    if not re.fullmatch(r"[0-9a-f]{32}", upload_id or "") or not 0 <= n < 10:
        raise HTTPException(400, "bad upload id or part")
    return f"uploads/{upload_id}/{n}"


@app.put("/api/uploads/{upload_id}/{n}")
async def upload_part(upload_id: str, n: int, request: Request):
    data = await request.body()
    if len(data) > MAX_PART:
        raise HTTPException(413, "part too large")
    key = _key(upload_id, n)
    try:
        await run_in_threadpool(lambda: storage().put(key, data, "application/octet-stream"))
    except Exception as e:
        raise HTTPException(500, f"file storage failed: {type(e).__name__}: {e}"[:400])
    return {"ok": True}


def _assemble(upload_id, parts):
    store, keys = storage(), [_key(str(upload_id), n) for n in range(int(parts or 0))]
    chunks = [store.get(k) for k in keys]
    if not chunks or any(c is None for c in chunks):
        raise HTTPException(400, "upload is incomplete")
    for k in keys:
        store.delete(k)
    return b"".join(chunks)


def _create(raw, level_name, filename, force):
    if level_name not in LEVEL_NAMES:
        raise HTTPException(400, f"level must be one of {LEVEL_NAMES}")
    try:
        return jobs.create(raw, level_name, filename or "", force)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/jobs")
def create_job(body: dict):
    raw = _assemble(body.get("upload_id"), body.get("parts"))
    job_id, cached = _create(raw, body.get("level") or "standard", body.get("filename"), bool(body.get("force")))
    return {"job_id": job_id, "cached": cached}


@app.post("/api/upload")
def upload(file: UploadFile = File(...), level: str = Form("standard"), force: bool = Form(False)):
    """Original one-shot endpoint, kept for scripts. Large or slow photos should use /api/jobs."""
    job_id, cached = _create(file.file.read(), level, file.filename, force)
    if cached:
        return {"added": 0, "cached": True, "job_id": job_id}
    end = time.time() + num("SYNC_BUDGET_SECONDS", 40)
    while (s := jobs.summary(job_id))["status"] not in jobs.DONE and time.time() < end:
        jobs.step(job_id)
    if s["status"] == "failed":
        raise HTTPException(502, f"AI call failed: {s['error']}")
    return {"added": s["objects"], "cached": False, "job_id": job_id, "status": s["status"]}


def _summary(job_id):
    s = jobs.summary(job_id)
    if not s:
        raise HTTPException(404, "no such job")
    return s


@app.get("/api/jobs")
def list_jobs():
    with tx() as c:
        ids = [r["id"] for r in c.all("SELECT id FROM jobs ORDER BY created_at DESC LIMIT 20")]
    return [jobs.summary(i) for i in ids]


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str):
    return _summary(job_id)


@app.post("/api/jobs/{job_id}/step")
def step_job(job_id: str):
    _summary(job_id)
    advanced = jobs.step(job_id)
    return {**_summary(job_id), "busy": not advanced}


@app.post("/api/jobs/{job_id}/retry")
def retry_job(job_id: str):
    _summary(job_id)
    jobs.retry_job(job_id)
    return _summary(job_id)


@app.get("/api/jobs/{job_id}/original")
def original(job_id: str):
    with tx() as c:
        j = c.one("SELECT original_key, mime FROM jobs WHERE id=?", (job_id,))
    data = j and storage().get(j["original_key"])
    if not data:
        raise HTTPException(404)
    return StreamingResponse(iter([data]), media_type=j["mime"])  # streamed: may exceed 4.5 MB


@app.get("/api/stats")
def stats():
    """Cost and speed per processing level."""
    with tx() as c:
        rows = c.all("SELECT level, COUNT(*) AS photos, AVG(duration_ms) AS avg_ms FROM jobs GROUP BY level")
        for r in rows:
            r["objects"] = c.one("SELECT COUNT(*) AS n FROM items i JOIN jobs j ON j.id=i.job_id WHERE j.level=?",
                                 (r["level"],))["n"]
            r["calls"] = c.all(
                "SELECT a.kind, a.provider, a.model, COUNT(*) AS requests, SUM(1-a.ok) AS failed, "
                "SUM(a.input_tokens) AS input_tokens, SUM(a.output_tokens) AS output_tokens, "
                "SUM(a.cost_usd) AS cost_usd, SUM(a.duration_ms) AS duration_ms FROM api_calls a "
                "JOIN jobs j ON j.id=a.job_id WHERE j.level=? GROUP BY a.kind, a.provider, a.model", (r["level"],))
            cost = sum(x["cost_usd"] or 0 for x in r["calls"])
            r["cost_usd"] = cost
            r["cost_per_photo"] = cost / r["photos"]
            r["cost_per_object"] = cost / r["objects"] if r["objects"] else None
    return rows


# ---------- inventory ----------
def _public(row, photos=0, full=False):
    r = dict(row)
    r["creator"] = r.get("artist")
    r["photos"] = photos
    r["band"] = scoring.band(r.get("identification_confidence")) if r.get("object_id") else None
    r["bounding_box"] = json.loads(r["bounding_box"]) if r.get("bounding_box") else None
    evidence = json.loads(r.pop("identification_evidence") or "{}")
    r["alternatives"] = (evidence.get("model_result") or {}).get("alternatives", [])
    if full:
        r["identification_evidence"] = evidence
    return r


def _item(c, iid):
    it = c.one("SELECT * FROM items WHERE id=?", (iid,))
    if not it:
        raise HTTPException(404, "no such item")
    return it


def _images(c, iid):
    return [r["image_key"] for r in c.all("SELECT image_key FROM item_images WHERE item_id=? ORDER BY created_at, image_key", (iid,))]


@app.get("/api/items")
def items():
    with tx() as c:
        rows = c.all("SELECT * FROM items ORDER BY id DESC")
        counts = {r["item_id"]: r["n"] for r in c.all("SELECT item_id, COUNT(*) AS n FROM item_images GROUP BY item_id")}
    return [_public(r, counts.get(r["id"], 0)) for r in rows]


@app.get("/api/items/{iid}")
def item(iid: int):
    with tx() as c:
        return _public(_item(c, iid), len(_images(c, iid)), full=True)


@app.patch("/api/items/{iid}")
def patch(iid: int, body: dict):
    if "creator" in body:
        body["artist"] = body.pop("creator")
    allowed = {"artist", "title", "year", "label", "catno", "genre", "notes", "price", "condition", "category"}
    change = {k: v for k, v in body.items() if k in allowed}
    if "category" in change and change["category"] not in CATEGORIES:
        raise HTTPException(400, "unknown category")
    confirm = bool(body.get("confirm"))
    if not change and not confirm:
        return {}
    with tx() as c:
        it = _item(c, iid)
        if confirm or {"title", "artist", "category"} & change.keys():  # a human correction outranks the model
            title = change.get("title", it["title"])
            if confirm and not title:
                raise HTTPException(400, "add a title before confirming")
            evidence = json.loads(it["identification_evidence"] or "{}")
            evidence["user_corrected"] = {"at": time.time(), "was": [it["title"], it["artist"], it["category"]]}
            change |= {"identification_status": "identified" if title else "unidentified",
                       "needs_review": int(not title), "identification_evidence": json.dumps(evidence)}
        c.update("items", {**change, "updated_at": time.time()}, "id=?", (iid,))
    return {"ok": True}


@app.post("/api/items/{iid}/retry")
def retry(iid: int):
    try:
        job_id = jobs.retry_item(iid)
    except ValueError as e:
        raise HTTPException(409, str(e))
    if not job_id:
        raise HTTPException(400, "item has no source photo to retry from")
    return {"job_id": job_id}


@app.get("/api/items/{iid}/crop")
def item_crop(iid: int):
    with tx() as c:
        it = _item(c, iid)
        job = it["job_id"] and c.one("SELECT original_key FROM jobs WHERE id=?", (it["job_id"],))
    data = it["crop_reference"] and storage().get(it["crop_reference"])
    if not data and job and it["bounding_box"]:  # not cut yet: make it on demand
        raw = storage().get(job["original_key"])
        data = raw and imaging.jpeg(imaging.crop(imaging.load(raw)[0], json.loads(it["bounding_box"]), 0.02))
    if not data:
        raise HTTPException(404)
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=3600"})


@app.delete("/api/items/{iid}")
def delete(iid: int):
    with tx() as c:
        it = _item(c, iid)
        keys = _images(c, iid) + ([it["crop_reference"]] if it["crop_reference"] else [])
        c.run("DELETE FROM item_images WHERE item_id=?", (iid,))
        c.run("DELETE FROM items WHERE id=?", (iid,))
    for k in keys:
        storage().delete(k)
    return {"ok": True}


# ---------- listing photos ----------
def _add_images(iid, blobs):
    with tx() as c:
        _item(c, iid)
        n = len(_images(c, iid))
    for raw in blobs[:max(0, 12 - n)]:
        try:
            im, _ = imaging.load(raw)
        except ValueError as e:
            raise HTTPException(400, str(e))
        key = f"items/{iid}/{uuid.uuid4().hex[:12]}.jpg"
        storage().put(key, imaging.jpeg(imaging.fit(im, 1568), 85))
        with tx() as c:
            c.insert("item_images", {"image_key": key, "item_id": iid, "created_at": time.time()})
        n += 1
    return {"photos": n}


@app.post("/api/items/{iid}/images")
def add_images(iid: int, files: List[UploadFile] = File(...)):
    return _add_images(iid, [f.file.read() for f in files])


@app.post("/api/items/{iid}/images/from-upload")
def add_uploaded_image(iid: int, body: dict):
    return _add_images(iid, [_assemble(body.get("upload_id"), body.get("parts"))])


@app.delete("/api/items/{iid}/images")
def clear_images(iid: int):
    with tx() as c:
        keys = _images(c, iid)
        c.run("DELETE FROM item_images WHERE item_id=?", (iid,))
    for k in keys:
        storage().delete(k)
    return {"photos": 0}


# ---------- eBay ----------
def publish_blocker(it):
    if it["category"] != "cd":
        return "publishing currently supports CDs only"
    if it["identification_status"] != "identified":
        return "review and confirm this item first"
    if not it["artist"] or not it["title"]:
        return "artist and title are required (use 'Various Artists' for compilations)"
    return None


@app.post("/api/push")
def push(body: dict):
    publish = True
    results = []
    for iid in body.get("ids", []):
        with tx() as c:
            it = c.one("SELECT * FROM items WHERE id=? AND status!='listed'", (iid,))
            keys = _images(c, iid) if it else []
        if not it:
            continue
        offer_id, listing_id = it["offer_id"], it["listing_id"]
        try:
            if why := publish_blocker(it):
                raise RuntimeError(why)
            datas = [d for d in (storage().get(k) for k in keys) if d]
            if not datas:  # fall back to cover art
                cover = ebay.find_cover(it["artist"], it["title"])
                time.sleep(1.1)  # MusicBrainz rate limit
                if not cover:
                    raise RuntimeError("no photos attached and no cover art found")
                datas = [cover]
            urls = [ebay.upload_image(d) for d in datas]
            offer_id, listing_id = ebay.push(it, urls, publish)
            status, err = ("listed" if publish else "offer"), None
        except Exception as e:
            status, err = "error", str(e)[:500]
        with tx() as c:
            c.update("items", {"status": status, "offer_id": offer_id, "listing_id": listing_id, "error": err},
                     "id=?", (iid,))
        results.append({"id": iid, "status": status, "error": err})
    return results
