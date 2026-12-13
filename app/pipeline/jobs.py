"""Resumable job processing. Each step() does a bounded amount of work and saves progressively, so it fits
serverless time limits; a killed step is simply run again. Network work may use threads; DB/storage do not."""
import json, time, uuid, hashlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from . import imaging, detect, ocr, barcode, identify, validate, scoring, llm
from ..config import num, level, verify_model
from ..db import tx
from ..storage import storage

MAX_ATTEMPTS = 3
DONE = ("complete", "failed")


def log_calls(c, job_id, object_id, calls):
    for call in calls:
        c.insert("api_calls", {"job_id": job_id, "object_id": object_id, "created_at": time.time(), **call})


def create(raw, level_name, filename="", force=False):
    """Store the untouched original and register a job. Returns (job_id, cached)."""
    sha = hashlib.sha256(raw).hexdigest()
    if not force:
        with tx() as c:
            old = c.one("SELECT id FROM jobs WHERE sha256=? ORDER BY created_at DESC", (sha,))
        if old:
            return old["id"], True
    im, meta = imaging.load(raw)
    if not force and _seen_by_old_app(raw):
        return None, True
    job_id, now = uuid.uuid4().hex, time.time()
    original, overview = f"jobs/{job_id}/original", f"jobs/{job_id}/overview.jpg"
    store = storage()
    store.put(original, raw, meta["mime"])
    store.put(overview, imaging.jpeg(imaging.fit(im, 1600), 85))
    with tx() as c:
        c.insert("jobs", {"id": job_id, "level": level_name, "status": "queued", "filename": filename[:200],
                          "sha256": sha, "width": meta["width"], "height": meta["height"], "bytes": len(raw),
                          "mime": meta["mime"], "original_key": original, "overview_key": overview,
                          "meta": json.dumps({"image": meta, "warnings": []}), "created_at": now, "updated_at": now})
    return job_id, False


def _seen_by_old_app(raw):
    import io
    from PIL import Image, ImageOps
    im = ImageOps.exif_transpose(Image.open(io.BytesIO(raw))).convert("RGB")
    im.thumbnail((1568, 1568))
    out = io.BytesIO()
    im.save(out, "JPEG", quality=80)
    with tx() as c:
        return bool(c.one("SELECT hash FROM photos WHERE hash=?", (hashlib.sha256(out.getvalue()).hexdigest(),)))


def step(job_id):
    """Advance a job. Returns False if another request currently holds it."""
    token, now = uuid.uuid4().hex, time.time()
    with tx() as c:
        got = c.update("jobs", {"lease_token": token, "lease_until": now + 310},
                       "id=? AND lease_until<? AND status NOT IN ('complete','failed')", (job_id, now))
        job = c.one("SELECT * FROM jobs WHERE id=?", (job_id,))
    if not got:
        return bool(job and job["status"] in DONE)
    try:
        raw = storage().get(job["original_key"])
        if raw is None:
            raise RuntimeError("original image is missing from storage")
        im, _ = imaging.load(raw)
        if job["status"] == "queued":
            meta = json.loads(job["meta"])  # a killed step never reaches the except below, so count up front
            meta["detect_attempts"] = meta.get("detect_attempts", 0) + 1
            if meta["detect_attempts"] > MAX_ATTEMPTS:
                raise RuntimeError("detection was repeatedly interrupted (time limit?); use a lower level")
            job["meta"] = json.dumps(meta)
            with tx() as c:
                c.update("jobs", {"meta": job["meta"]}, "id=?", (job_id,))
            _detect(job, im)
        else:
            _identify(job, im, now)
    except Exception as e:
        with tx() as c:
            if isinstance(e, llm.LLMError):
                log_calls(c, job_id, None, e.calls)
            c.update("jobs", {"status": "failed", "error": str(e)[:500]}, "id=?", (job_id,))
    finally:
        with tx() as c:
            c.run("UPDATE jobs SET lease_until=0, duration_ms=duration_ms+?, updated_at=? WHERE id=? AND lease_token=?",
                  (int((time.time() - now) * 1000), time.time(), job_id, token))
    return True


def _detect(job, im):
    dets, calls, warnings = detect.detector().detect(im, level(job["level"])["tiles"])
    kept, dropped = detect.merge(dets)
    meta = json.loads(job["meta"])
    meta["warnings"] = warnings
    meta["suppressed_boxes"] = [d["box"] for d in dropped]
    if not kept:
        meta["warnings"] = warnings + ["no objects were detected; check the photo and retry"]
    now = time.time()
    with tx() as c:  # records and stage change commit together: nothing detected can be half-saved
        for n, d in enumerate(kept, 1):
            c.insert("items", {
                "sku": uuid.uuid4().hex[:12], "job_id": job["id"], "object_id": f"{job['id'][:12]}-{n:03d}",
                "category": d["category"], "detection_confidence": d["score"], "bounding_box": json.dumps(d["box"]),
                "identification_status": "pending", "needs_review": 1,
                "identification_evidence": json.dumps({"detected_category": d["category"],
                                                       "overlaps_another": d["overlaps"]}),
                "created_at": now, "updated_at": now})
        log_calls(c, job["id"], None, calls)
        c.update("jobs", {"status": "processing" if kept else "failed", "meta": json.dumps(meta),
                          "error": None if kept else "no objects detected"}, "id=?", (job["id"],))


def _identify(job, im, started):
    cfg = level(job["level"])
    workers = num("CONCURRENCY", 4)
    while True:
        with tx() as c:
            c.run("UPDATE items SET identification_status='processing_failed', needs_review=1, identification_error="
                  "COALESCE(identification_error,'processing was repeatedly interrupted') WHERE job_id=? AND "
                  "identification_status='pending' AND attempts>=?", (job["id"], MAX_ATTEMPTS))
            rows = c.all("SELECT * FROM items WHERE job_id=? AND identification_status='pending' ORDER BY id LIMIT ?",
                         (job["id"], workers * cfg["batch"]))
            for r in rows:
                c.run("UPDATE items SET attempts=attempts+1 WHERE id=?", (r["id"],))
            if not rows:
                c.update("jobs", {"status": "complete", "error": None}, "id=?", (job["id"],))
                return
        prepared = [_prepare(r, im, cfg) for r in rows]
        groups = [prepared[i:i + cfg["batch"]] for i in range(0, len(prepared), cfg["batch"])]
        with ThreadPoolExecutor(workers) as pool:
            futures = {pool.submit(_work, g, cfg): g for g in groups}
            for f in as_completed(futures):
                try:
                    outcomes = f.result()
                except Exception as e:  # isolate: one bad group must not fail the photo
                    outcomes = [(o, {"error": f"{type(e).__name__}: {e}"}, []) for o in futures[f]]
                for obj, out, calls in outcomes:
                    _save(job["id"], obj, out, calls)
        if time.time() - started > num("STEP_BUDGET_SECONDS", 40):
            return


def _prepare(row, im, cfg):
    box = json.loads(row["bounding_box"])
    tight = imaging.crop(im, box, 0.02)
    images = [imaging.jpeg(imaging.fit(tight, cfg["crop_px"]))]
    if cfg["context"]:
        images.append(imaging.jpeg(imaging.fit(imaging.crop(im, box, 0.25), cfg["crop_px"] * 3 // 4), 85))
    key = f"jobs/{row['job_id']}/{row['object_id']}.jpg"
    try:
        storage().put(key, imaging.jpeg(tight, 92))
    except Exception:
        key = None
    return {"row": row, "object_id": row["object_id"], "category": row["category"], "images": images,
            "tight": tight, "crop_reference": key}


def _work(group, cfg):
    """Thread-safe: OCR, barcode, model, database, scoring for one batch."""
    calls = {o["object_id"]: [] for o in group}
    for o in group:
        o["ocr"], o["ocr_conf"], c = ocr.read(o["tight"])
        calls[o["object_id"]] += c
        o["barcodes"] = barcode.read(o["tight"])
    results, model_calls, errors = identify.identify(group, cfg["model"])
    calls[group[0]["object_id"]] += model_calls  # a batch is one request: attribute it once
    out = []
    for o in group:
        oid, res = o["object_id"], results.get(o["object_id"])
        if res is None:
            out.append((o, {"error": errors.get(oid, "no result")}, calls[oid]))
            continue
        db = validate.check(res.category, res.title, res.creator, o["barcodes"]) if cfg["validate"] else {}
        conf, status, signals = scoring.score(res, o["ocr"], db, detected_category=o["category"])
        second = None
        if cfg["escalate"] and status != "identified":  # only difficult objects cost extra
            better = imaging.jpeg(imaging.fit(imaging.enhance(o["tight"]), 1568))
            alt, c, _ = identify.identify([{**o, "images": [better, *o["images"][1:]]}], verify_model(), "verify")
            calls[oid] += c
            if oid in alt:
                independent = verify_model() != cfg["model"]
                second = alt[oid].model_dump()
                if res.title:
                    conf, status, signals = scoring.score(res, o["ocr"], db, (alt[oid], independent), o["category"])
                elif alt[oid].title:  # first pass failed: take the second, still for review
                    res = alt[oid]
                    db = validate.check(res.category, res.title, res.creator, o["barcodes"])
                    conf, status, signals = scoring.score(res, o["ocr"], db, detected_category=o["category"])
                    status = "needs_review"
        out.append((o, {"res": res, "db": db, "conf": conf, "status": status, "signals": signals,
                        "second": second}, calls[oid]))
    return out


def _save(job_id, obj, out, calls):
    row, now = obj["row"], time.time()
    evidence = json.loads(row["identification_evidence"] or "{}")
    change = {"crop_reference": obj["crop_reference"], "extracted_text": obj.get("ocr") or None,
              "ocr_confidence": obj.get("ocr_conf"), "barcode": ",".join(obj.get("barcodes", [])) or None,
              "updated_at": now}
    if "error" in out:
        final = row["attempts"] + 1 >= MAX_ATTEMPTS  # row was read before this attempt was counted
        change |= {"identification_status": "processing_failed" if final else "pending", "needs_review": 1,
                   "identification_error": out["error"][:500]}
    else:
        res = out["res"]
        category = res.category if res.category != "unknown" else row["category"]
        evidence |= {"model_result": res.model_dump(), "second_pass": out["second"], "database": out["db"],
                     "score_signals": out["signals"]}
        change |= {"category": category, "title": res.title, "artist": res.creator,
                   "identification_confidence": out["conf"], "confidence": out["conf"],
                   "identification_status": out["status"], "needs_review": int(out["status"] != "identified"),
                   "identification_evidence": json.dumps(evidence), "identification_error": None}
    with tx() as c:
        # WHERE pending: never overwrite a correction the user made while we were working
        c.update("items", change, "id=? AND identification_status='pending'", (row["id"],))
        log_calls(c, job_id, row["object_id"], calls)


def retry_item(item_id):
    with tx() as c:
        it = c.one("SELECT * FROM items WHERE id=?", (item_id,))
        if not it or not it["job_id"] or not it["bounding_box"]:
            return None
        if it["status"] == "listed":
            raise ValueError("item is already listed")
        c.update("items", {"identification_status": "pending", "attempts": 0, "needs_review": 1,
                           "identification_error": None}, "id=?", (item_id,))
        c.update("jobs", {"status": "processing", "error": None}, "id=?", (it["job_id"],))
    return it["job_id"]


def retry_job(job_id):
    """Re-run a failed detection, or re-queue only the failed objects."""
    with tx() as c:
        has_items = c.one("SELECT id FROM items WHERE job_id=?", (job_id,))
        meta = json.loads(c.one("SELECT meta FROM jobs WHERE id=?", (job_id,))["meta"])
        meta.pop("detect_attempts", None)
        c.update("jobs", {"meta": json.dumps(meta)}, "id=?", (job_id,))
        c.run("UPDATE items SET identification_status='pending', attempts=0 WHERE job_id=? AND "
              "identification_status='processing_failed'", (job_id,))
        c.update("jobs", {"status": "processing" if has_items else "queued", "error": None, "lease_until": 0},
                 "id=?", (job_id,))


def summary(job_id):
    with tx() as c:
        job = c.one("SELECT * FROM jobs WHERE id=?", (job_id,))
        if not job:
            return None
        counts = {r["identification_status"]: r["n"] for r in c.all(
            "SELECT identification_status, COUNT(*) AS n FROM items WHERE job_id=? GROUP BY identification_status",
            (job_id,))}
        cost = c.one("SELECT COUNT(*) AS requests, SUM(cost_usd) AS cost_usd, SUM(input_tokens) AS input_tokens, "
                     "SUM(output_tokens) AS output_tokens, COUNT(cost_usd) AS priced FROM api_calls WHERE job_id=?",
                     (job_id,))
    return {"id": job_id, "level": job["level"], "status": job["status"], "error": job["error"],
            "warnings": json.loads(job["meta"]).get("warnings", []), "objects": sum(counts.values()),
            "counts": counts, "duration_ms": job["duration_ms"], **cost}
