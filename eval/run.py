"""Benchmark pipelines on a labelled set. Makes real, paid API calls.
  python -m eval.run eval/dataset/manifest.json --configs A,B,C,D
A legacy single-image prompt | B labelled boxes + OCR + crops | C standard | D high accuracy
"""
import argparse, base64, json, os, tempfile, time

LEGACY = ("List every CD visible in this photo (covers, spines or cases). Return ONLY a JSON array, "
          'each item: {"artist":"","title":"","year":null,"label":"","catno":"","genre":"","confidence":0.0}. '
          "Only include text you can actually read or confidently recognise. No guessing, no commentary.")


def legacy(raw):
    import io
    from app.config import model
    from app.pipeline import imaging, llm
    im, _ = imaging.load(raw)
    try:
        text, calls, _ = llm.chat("identify", model(), [imaging.jpeg(imaging.fit(im, 1568), 80), LEGACY], 4000)
        found = json.loads(text[text.index("["):text.rindex("]") + 1])  # as strict as the old code
    except llm.LLMError as e:
        found, calls = [], e.calls
    except ValueError:
        found = []
    kept = [d for d in found if d.get("artist") and d.get("title")]  # old drop rule
    return [{"title": d["title"], "status": "identified"} for d in kept], sum(c.get("cost_usd") or 0 for c in calls)


def pipeline(raw, config, truth):
    from app.db import tx
    from app.pipeline import detect, jobs
    original = detect.detector
    if config == "B":
        class Oracle:
            def detect(self, im, tiles):
                return [{"box": t["box"], "score": 1.0, "category": "unknown", "truncated": False} for t in truth], [], []
        detect.detector = Oracle
    try:
        job_id, _ = jobs.create(raw, "high" if config == "D" else "standard", force=True)
        while jobs.summary(job_id)["status"] not in jobs.DONE:
            jobs.step(job_id)
    finally:
        detect.detector = original
    with tx() as c:
        rows = c.all("SELECT * FROM items WHERE job_id=?", (job_id,))
    preds = [{"box": json.loads(r["bounding_box"]), "title": r["title"], "status": r["identification_status"],
              "confidence": r["identification_confidence"]} for r in rows]
    return preds, jobs.summary(job_id)["cost_usd"] or 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("manifest")
    ap.add_argument("--configs", default="A,B,C,D")
    ap.add_argument("--out", default="eval/results.json")
    args = ap.parse_args()
    from eval.metrics import evaluate, aggregate
    from app.pipeline.validate import similar
    from app.pipeline.detect import iou
    with open(args.manifest) as f:
        photos = json.load(f)["photos"]
    for k in ("DATABASE_URL", "POSTGRES_URL", "BLOB_READ_WRITE_TOKEN", "BLOB_STORE_ID", "VERCEL"):
        os.environ.pop(k, None)  # never benchmark against production data
    report = {}
    with tempfile.TemporaryDirectory() as work:
        os.environ["DB_PATH"] = os.path.join(work, "eval.db")
        for config in args.configs.split(","):
            rows, buckets = [], {}
            for p in photos:
                with open(os.path.join(os.path.dirname(args.manifest), p["file"]), "rb") as f:
                    raw = f.read()
                start = time.time()
                preds, cost = legacy(raw) if config == "A" else pipeline(raw, config, p["objects"])
                rows.append({**evaluate(p["objects"], preds, boxes=config != "A"),
                             "seconds": time.time() - start, "cost": cost})
                for pr in preds:  # calibration: observed accuracy per score bucket
                    if pr.get("confidence") is None or not pr.get("title"):
                        continue
                    hit = any(iou(pr["box"], t["box"]) >= .5 and similar(pr["title"], t.get("title")) >= .9
                              for t in p["objects"])
                    b = buckets.setdefault(f"{int(pr['confidence'] * 10) / 10:.1f}", [0, 0])
                    b[0] += hit
                    b[1] += 1
            report[config] = {**aggregate(rows), "calibration": {k: {"correct": v[0], "n": v[1]}
                                                                for k, v in sorted(buckets.items())}}
            print(config, json.dumps(report[config]))
    with open(args.out, "w") as f:
        json.dump(report, f, indent=1)


if __name__ == "__main__":
    main()
