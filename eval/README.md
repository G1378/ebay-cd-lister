# Evaluation

No labelled dataset exists yet, so **no accuracy, latency or cost improvement has been measured**.

1. Put photos in `eval/dataset/` (git-ignored). Aim for 30+ covering: separated, overlapping, partly hidden,
   mixed media, similar covers, poor light, several resolutions, duplicate copies.
2. Write `eval/dataset/manifest.json`; boxes are `[left, top, right, bottom]` in pixels of the upright photo:
   ```json
   {"photos":[{"file":"shelf1.jpg","objects":[
     {"box":[120,80,410,520],"category":"cd","title":"Blue Train","creator":"John Coltrane"}]}]}
   ```
   Label every physical object, including unreadable ones (`"title": null`). Label duplicates separately.
3. `OPENROUTER_API_KEY=... python -m eval.run eval/dataset/manifest.json`  (paid calls)

Notes: A has no boxes, so it is matched by title and its precision/recall are not comparable with B-D for
unreadable items. B uses your labelled boxes, so B vs C isolates detection error. Tune `CONF_*`, `NMS_IOU`,
`DETECTOR_MODEL`, `AI_MODEL` and `LEVELS_JSON`, one at a time; hold some photos back for the final check.
`calibration` in the output shows observed accuracy per score bucket.
