"""OpenRouter (OpenAI-compatible) vision calls with retries, cost records and tolerant JSON parsing."""
import base64, io, json, time, os
import httpx
from PIL import Image
from ..config import env, num

RETRY = {408, 409, 429, 500, 502, 503, 504, 529}


def record(kind, provider, model=None, started=None, **kw):
    return {"kind": kind, "provider": provider, "model": model, "ok": 1, "units": 1,
            "duration_ms": int((time.time() - started) * 1000) if started else 0, **kw}


class LLMError(RuntimeError):
    def __init__(self, message, calls):
        super().__init__(message)
        self.calls = calls


def chat(kind, model, parts, max_tokens):
    """parts: list of str or JPEG bytes. Returns (text, calls, truncated)."""
    content = [{"type": "text", "text": p} if isinstance(p, str) else
               {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(p).decode()}}
               for p in parts]
    dims = ",".join("%dx%d" % Image.open(io.BytesIO(p)).size for p in parts if not isinstance(p, str))
    calls, last = [], ""
    for attempt in range(num("AI_RETRIES", 2) + 1):
        t = time.time()
        retry = True
        try:
            r = httpx.post(env("AI_BASE_URL", "https://openrouter.ai/api/v1") + "/chat/completions",
                           timeout=num("AI_TIMEOUT", 60),
                           headers={"Authorization": "Bearer " + os.environ["OPENROUTER_API_KEY"]},
                           json={"model": model, "max_tokens": max_tokens, "temperature": 0,
                                 "messages": [{"role": "user", "content": content}]})
            retry = r.status_code in RETRY
            r.raise_for_status()
            j = r.json()
            if not j.get("choices"):
                raise RuntimeError(f"provider error: {str(j)[:300]}")
            usage, ch = j.get("usage") or {}, j["choices"][0]
            txt = ch["message"].get("content") or ""
            if isinstance(txt, list):
                txt = "".join(p.get("text", "") for p in txt)
            calls.append(record(kind, "openrouter", j.get("model") or model, t,
                                input_tokens=usage.get("prompt_tokens"), output_tokens=usage.get("completion_tokens"),
                                cost_usd=usage.get("cost"), image_dims=dims))
            return txt, calls, ch.get("finish_reason") == "length"
        except KeyError as e:
            raise LLMError(f"missing configuration: {e}", calls)
        except Exception as e:
            last = f"{type(e).__name__}: {e}"[:300]
            calls.append(record(kind, "openrouter", model, t, ok=0, error=last, image_dims=dims))
            if not retry:
                break
            time.sleep(min(2 ** attempt, 8) * num("AI_BACKOFF", 1.0))
    raise LLMError(last, calls)


def objects(text):
    """Every JSON object with content in the reply, in order. Survives fences, prose and truncation."""
    dec, out, i = json.JSONDecoder(), [], 0
    while (i := text.find("{", i)) >= 0:
        try:
            obj, end = dec.raw_decode(text, i)
        except ValueError:
            i += 1
            continue
        # unwrap {"items":[...]} style envelopes
        lists = [v for v in obj.values() if isinstance(v, list) and v and all(isinstance(x, dict) for x in v)]
        out.extend(lists[0] if len(obj) <= 2 and lists else [obj])
        i = end
    return out
