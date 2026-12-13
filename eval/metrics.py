from app.pipeline.detect import iou
from app.pipeline.validate import norm, similar


def evaluate(truth, predicted, boxes=True):
    """truth: [{box?, title, category}]; predicted: [{box?, title, status}]. boxes=False matches by title only."""
    pairs = []
    for ti, t in enumerate(truth):
        for pi, p in enumerate(predicted):
            s = iou(t["box"], p["box"]) if boxes else similar(t.get("title"), p.get("title"))
            if s >= (0.5 if boxes else 0.9):
                pairs.append((s, ti, pi))
    match, used = {}, set()
    for _, ti, pi in sorted(pairs, reverse=True):
        if ti not in match and pi not in used:
            match[ti] = pi
            used.add(pi)
    extra = [p for i, p in enumerate(predicted) if i not in used]
    ok = {ti: similar(truth[ti].get("title"), predicted[pi].get("title")) >= 0.9 for ti, pi in match.items()}
    wrong = sum(1 for ti, pi in match.items() if not ok[ti] and predicted[pi]["status"] == "identified")
    return {
        "truth": len(truth), "predicted": len(predicted), "matched": len(match),
        "missed": len(truth) - len(match), "extra": len(extra),
        "duplicate_detections": sum(1 for p in extra if boxes and any(iou(p["box"], t["box"]) > 0.3 for t in truth)),
        "correct_titles": sum(ok.values()),
        "exact_titles": sum(1 for ti, pi in match.items() if truth[ti].get("title")
                            and norm(truth[ti]["title"]) == norm(predicted[pi].get("title"))),
        "unidentified": sum(1 for p in predicted if not p.get("title")),
        "false_identifications": wrong + sum(1 for p in extra if p["status"] == "identified"),
    }


def aggregate(rows):
    t = {k: sum(r[k] for r in rows) for k in rows[0]}
    n = len(rows)
    return {**{k: t[k] for k in ("truth", "predicted", "missed", "extra", "duplicate_detections",
                                 "unidentified", "false_identifications")},
            "precision": round(t["matched"] / t["predicted"], 3) if t["predicted"] else 0,
            "recall": round(t["matched"] / t["truth"], 3) if t["truth"] else 0,
            "title_accuracy": round(t["correct_titles"] / t["truth"], 3) if t["truth"] else 0,
            "exact_title_accuracy": round(t["exact_titles"] / t["truth"], 3) if t["truth"] else 0,
            "seconds_per_photo": round(t["seconds"] / n, 1), "cost_per_photo": round(t["cost"] / n, 5),
            "cost_per_object": round(t["cost"] / t["predicted"], 6) if t["predicted"] else None}
