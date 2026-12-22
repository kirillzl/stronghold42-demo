"""Hosted demo endpoint (Vercel Python function, plain ASGI, no dependencies).

GET /api/run?list=1                        -> JSON list of synthetic cases
GET /api/run?case=TC-SYN-44E[&tamper=1]    -> NDJSON stream of events:
    analysis   deterministic findings + adjudicator proposal (computed now, by s42demo.engine)
    explain    which explainer is used (live Grok / cached last good / mock) and why
    delta      streamed text chunks of the officer note
    tamper     the planted sentence appended to the model output (tamper test only)
    guard      number/date guard verdict and the note the officer actually sees
    ledger     hash-chained ledger entries for this run
    done       timings

GET  /api/run?vision=PORT|CLEAN[&misread=1|&trick=1]  -> NDJSON stream for the scanned-document (vision) flow
     (trick=1 feeds a fake port + fake amount into Grok's readings and a fake sentence into its note):
    v_start, v_ocr, v_extract, v_misread, v_ground, v_analysis, explain, delta, guard, ledger, done
POST /api/run?vision=upload  (raw image body, PNG/JPEG/WebP, max 4 MB)  -> v_start, v_ocr, v_extract, v_ground, done
    Uploaded images are processed in memory only: not stored, not logged, not cached.

POST /api/voice?action=brief|signoff  -> ElevenLabs officer brief / spoken sign-off (s42demo.voice).
GET|POST /api/voice?action=token      -> short-lived WebRTC conversation token for the counterparty agent.
    Vercel rewrites /api/voice to this single function; the handler also accepts path ending in /voice
    or action=brief|signoff|token after the rewrite.

The xAI key is read from the XAI_API_KEY environment variable on the server only and is never sent to the client.
Cost protection: per-IP and per-instance rate limits, max_output_tokens cap, last-good cache per case, mock fallback.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import time
from collections import defaultdict, deque
from pathlib import Path
from urllib.parse import parse_qs

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from s42demo import engine, explain as ex, pipeline, vision as vz  # noqa: E402
from s42demo import voice as voice_mod  # noqa: E402
from s42demo.ledger import Ledger, sha256_json  # noqa: E402
from s42demo.mockserver import MOCK_MODEL, stub_text  # noqa: E402

PER_IP_PER_HOUR = int(os.environ.get("S42_RUNS_PER_IP_PER_HOUR", "10"))
PER_INSTANCE_PER_HOUR = int(os.environ.get("S42_RUNS_PER_INSTANCE_PER_HOUR", "120"))
MAX_OUTPUT_TOKENS = 300
TAMPER_SENTENCE = " The bank must pay EUR 987,654.00 by 2026-12-24."
CASE_RE = re.compile(r"^TC-SYN-[A-Z0-9-]{1,20}$")

try:  # Vercel Runtime Cache: shared across function instances in a region (only installed for the hosted demo)
    from vercel.cache import RuntimeCache
    _rc = RuntimeCache(namespace="s42demo", strict=True)
except Exception:  # noqa: BLE001
    _rc = None

PER_IP_PER_HOUR_SHARED_GLOBAL = int(os.environ.get("S42_RUNS_GLOBAL_PER_HOUR", "300"))
VISION_PER_IP_PER_HOUR = int(os.environ.get("S42_VISION_PER_IP_PER_HOUR", "6"))
VISION_GLOBAL_PER_HOUR = int(os.environ.get("S42_VISION_GLOBAL_PER_HOUR", "60"))
MAX_UPLOAD_BYTES = 4 * 1024 * 1024

_hits: dict[str, deque] = defaultdict(deque)
_all: deque = deque()
_lock = threading.Lock()
_cache: dict[str, dict] = {}  # last good live note per case


def _seed_cache() -> None:
    """Seed the last-good cache with the live grok-4.7 outputs measured in docs/eval.json."""
    try:
        d = json.loads((ROOT / "docs" / "eval.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    for r in d.get("records", []):
        if r.get("guard_passed") and r.get("source", "").startswith("grok:"):
            _cache[r["case"]] = {"text": r["text"], "model": r["source"].split(":", 1)[1],
                                 "at": d.get("run_at"), "latency_s": r.get("latency_s"), "origin": "docs/eval.json"}


_seed_cache()


def _allow_instance(ip: str) -> tuple[bool, int, str]:
    now = time.time()
    with _lock:
        for q in (_hits[ip], _all):
            while q and now - q[0] > 3600:
                q.popleft()
        if len(_hits[ip]) >= PER_IP_PER_HOUR:
            return False, 0, f"rate limit: {PER_IP_PER_HOUR} live runs per hour per visitor"
        if len(_all) >= PER_INSTANCE_PER_HOUR:
            return False, PER_IP_PER_HOUR - len(_hits[ip]), "demo-wide hourly budget reached"
        _hits[ip].append(now)
        _all.append(now)
        return True, PER_IP_PER_HOUR - len(_hits[ip]), ""


def _allow_shared(ip: str) -> tuple[bool, int, str]:
    """Fixed hourly window in Vercel Runtime Cache. Get-then-set is not atomic: a burst can slip one or two extra runs."""
    hour = int(time.time() // 3600)
    k_ip = f"rl:{hashlib.sha256(ip.encode()).hexdigest()[:16]}:{hour}"
    k_all = f"rl:all:{hour}"
    n_ip, n_all = int(_rc.get(k_ip) or 0), int(_rc.get(k_all) or 0)
    if n_ip >= PER_IP_PER_HOUR:
        return False, 0, f"rate limit: {PER_IP_PER_HOUR} live runs per hour per visitor"
    if n_all >= PER_IP_PER_HOUR_SHARED_GLOBAL:
        return False, PER_IP_PER_HOUR - n_ip, "demo-wide hourly budget reached"
    _rc.set(k_ip, n_ip + 1, {"ttl": 3600})
    _rc.set(k_all, n_all + 1, {"ttl": 3600})
    return True, PER_IP_PER_HOUR - n_ip - 1, ""


async def _allow(ip: str) -> tuple[bool, int, str, str]:
    """Both limiters apply: the per-instance one is exact, the shared one is best effort (eventually consistent)."""
    ok_i, rem_i, why_i = _allow_instance(ip)
    if not ok_i:
        return ok_i, rem_i, why_i, "instance"
    if _rc is not None:
        try:
            ok_s, rem_s, why_s = await asyncio.to_thread(_allow_shared, ip)
            return ok_s, min(rem_i, rem_s), why_s, "shared+instance"
        except Exception:  # noqa: BLE001  (cache unavailable -> per-instance limiter only)
            pass
    return ok_i, rem_i, why_i, "instance"


_vhits: dict[str, deque] = defaultdict(deque)
_vall: deque = deque()
_vcache: dict[str, dict] = {}  # last good live extraction per sample scan file (never uploads)


def _seed_vcache() -> None:
    try:
        d = json.loads((ROOT / "docs" / "eval.json").read_text(encoding="utf-8")).get("vision") or {}
    except (OSError, ValueError):
        return
    for r in d.get("records", []):
        if r.get("extraction") and r.get("model"):
            _vcache[r["file"]] = {"extraction": r["extraction"], "model": r["model"], "at": d.get("run_at"),
                                  "latency_s": r.get("latency_s")}


_seed_vcache()


def _allow_vision_sync(ip: str) -> tuple[bool, int, str]:
    """Vision runs (2-3 Grok calls each) have their own, stricter hourly caps: per instance (exact) + shared (best effort)."""
    now = time.time()
    with _lock:
        for q in (_vhits[ip], _vall):
            while q and now - q[0] > 3600:
                q.popleft()
        if len(_vhits[ip]) >= VISION_PER_IP_PER_HOUR:
            return False, 0, f"rate limit: {VISION_PER_IP_PER_HOUR} live scan reads per hour per visitor"
        if len(_vall) >= VISION_GLOBAL_PER_HOUR:
            return False, 0, "demo-wide hourly budget for scan reads reached"
        _vhits[ip].append(now)
        _vall.append(now)
        rem = VISION_PER_IP_PER_HOUR - len(_vhits[ip])
    if _rc is not None:
        try:
            hour = int(now // 3600)
            k_ip, k_all = f"vrl:{hashlib.sha256(ip.encode()).hexdigest()[:16]}:{hour}", f"vrl:all:{hour}"
            n_ip, n_all = int(_rc.get(k_ip) or 0), int(_rc.get(k_all) or 0)
            if n_ip >= VISION_PER_IP_PER_HOUR:
                return False, 0, f"rate limit: {VISION_PER_IP_PER_HOUR} live scan reads per hour per visitor"
            if n_all >= VISION_GLOBAL_PER_HOUR:
                return False, 0, "demo-wide hourly budget for scan reads reached"
            _rc.set(k_ip, n_ip + 1, {"ttl": 3600})
            _rc.set(k_all, n_all + 1, {"ttl": 3600})
            rem = min(rem, VISION_PER_IP_PER_HOUR - n_ip - 1)
        except Exception:  # noqa: BLE001
            pass
    return True, rem, ""


def _cache_get(case_id: str):
    if _rc is not None:
        try:
            v = _rc.get(f"good:{case_id}")
            if v:
                return v
        except Exception:  # noqa: BLE001
            pass
    return _cache.get(case_id)


def _cache_put(case_id: str, v: dict) -> None:
    _cache[case_id] = v
    if _rc is not None:
        try:
            _rc.set(f"good:{case_id}", v, {"ttl": 7 * 24 * 3600})
        except Exception:  # noqa: BLE001
            pass


def _client_ip(headers: dict) -> str:
    return (headers.get("x-real-ip") or headers.get("x-forwarded-for", "").split(",")[0] or "unknown").strip()


_MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def _nice_date(iso: str) -> str:
    y, m, d = iso.split("-")
    return f"{int(d)} {_MON[int(m) - 1]} {y}"


def _nice_money(m: dict) -> str:
    v = m["value"]
    return f"{m['currency']} {v:,.0f}" if float(v).is_integer() else f"{m['currency']} {v:,.2f}"


def plain_view(case: dict, findings: list[dict], decision: dict) -> dict:
    """Plain-English side-by-side for non-specialists. Built from the same case data and engine findings."""
    st = {f["id"]: f["status"] for f in findings}
    cr, bl, inv = case["credit"], case["bill_of_lading"], case["invoice"]
    rows = [
        {"label": "Ship from", "contract": cr["port_of_loading_44E"].title(), "document": bl["port_of_loading"].title(),
         "match": st.get("R01") == "OK", "rule": "R01"},
        {"label": "Ship by", "contract": "by " + _nice_date(cr["latest_shipment_date"]),
         "document": "shipped " + _nice_date(bl["on_board_date"]), "match": st.get("R02") == "OK", "rule": "R02"},
        {"label": "Amount", "contract": "up to " + _nice_money(cr["amount"]), "document": "invoice " + _nice_money(inv["amount"]),
         "match": st.get("R04") == "OK", "rule": "R04"},
    ]
    hits = [f for f in findings if f["status"] == "HIT"]
    question = (case.get("plain") or {}).get("question") or case.get("title", "")
    return {"question": question, "rows": rows, "screening_hit": bool(hits),
            "screening_text": hits[0]["summary"] if hits else "",
            "amendment_on_file": any(f["status"] == "INFO" for f in findings)}


def plain_template(pv: dict, decision: dict) -> str:
    bad = [r for r in pv["rows"] if not r["match"]]
    parts = []
    for r in bad:
        parts.append(f"{r['label']}: the contract says {r['contract']}, the documents say {r['document']}.")
    if pv["screening_hit"]:
        parts.append("A name in the documents resembles an entry on the (synthetic) watchlist.")
    if not parts:
        parts.append("Everything checked matches the contract.")
    parts.append("The system flags this; a human decides whether the bank pays.")
    return " ".join(parts)


_TOKEN = re.compile(r"(?:EUR|USD|GBP)\s?\d[\d,]*(?:\.\d+)?|\b\d{4}-\d{2}-\d{2}\b|\b\d[\d,.]*\d\b")


def blocked_values(text: str, facts: dict) -> list[str]:
    """Human-readable list of values in `text` that are not in the facts (what the guard blocked)."""
    out = []
    for t in _TOKEN.findall(text):
        if ex.guard_ok(t, facts)[0]:
            continue
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", t):
            t = _nice_date(t)
        else:
            t = re.sub(r"\.00$", "", t)
        if t not in out and not any(t in o for o in out):
            out.append(t)
    return out


def analyse(case_id: str) -> dict:
    case = pipeline.load_case(case_id)
    findings = engine.run_agents(case, pipeline.load_watchlist())
    decision = engine.adjudicate(findings)
    return {"case": case, "findings": findings, "decision": decision,
            "facts": ex.build_facts(case, findings, decision)}


def _stream_in_thread(gen, loop, q: asyncio.Queue) -> None:
    try:
        for item in gen:
            loop.call_soon_threadsafe(q.put_nowait, item)
    except Exception as e:  # noqa: BLE001  (GrokError or anything unexpected -> fallback)
        loop.call_soon_threadsafe(q.put_nowait, ("error", f"{type(e).__name__}: {e}"[:200]))
    loop.call_soon_threadsafe(q.put_nowait, ("end", None))


async def run_events(case_id: str, tamper: bool, ip: str, env=None):
    """Async generator of event dicts. Separated from the ASGI wrapper so it can be tested directly."""
    env = os.environ if env is None else env
    t0 = time.monotonic()
    a = analyse(case_id)
    case, findings, decision, facts = a["case"], a["findings"], a["decision"], a["facts"]
    pv = plain_view(case, findings, decision)
    yield {"type": "analysis", "case_id": case["case_id"], "title": case.get("title"), "plain": pv,
           "findings": findings, "decision": decision, "ms": round((time.monotonic() - t0) * 1000, 1)}

    key = env.get("XAI_API_KEY", "").strip()
    ok_rate, remaining, why, limiter = (await _allow(ip)) if key else (False, 0, "no API key configured on the server", "none")
    text, model, source, latency, ttft, reason = "", None, None, None, None, ""

    if key and ok_rate:
        yield {"type": "explain", "source": "live", "model": ex.DEFAULT_MODEL, "remaining_this_hour": remaining,
               "max_output_tokens": MAX_OUTPUT_TOKENS, "limiter": limiter}
        loop = asyncio.get_running_loop()
        q: asyncio.Queue = asyncio.Queue()
        gen = ex.grok_stream(facts, key, timeout=45.0, max_output_tokens=MAX_OUTPUT_TOKENS,
                             instructions=ex.INSTRUCTIONS_PLAIN)
        threading.Thread(target=_stream_in_thread, args=(gen, loop, q), daemon=True).start()
        ts = time.monotonic()
        meta, err = {}, None
        while True:
            kind, val = await q.get()
            if kind == "delta":
                if ttft is None:
                    ttft = round(time.monotonic() - ts, 2)
                text += val
                yield {"type": "delta", "t": val}
            elif kind == "meta":
                meta = val
            elif kind == "error":
                err = val
            elif kind == "end":
                break
        latency = round(time.monotonic() - ts, 2)
        if err or not text:
            reason = f"live call failed ({(err or 'no text').split(':')[0]})"
            text = ""
        else:
            model, source = meta.get("model") or ex.DEFAULT_MODEL, "live"
    else:
        reason = why

    if not text:
        c = await asyncio.to_thread(_cache_get, case["case_id"])
        if c:
            text, model, source = c["text"], c["model"], "cached"
            yield {"type": "explain", "source": "cached", "model": model, "reason": reason, "cached_at": c["at"],
                   "cached_latency_s": c["latency_s"], "limiter": limiter}
        else:
            text, model, source = stub_text(facts), MOCK_MODEL, "mock"
            yield {"type": "explain", "source": "mock", "model": model, "reason": reason}
        for w in re.findall(r"\S+\s*", text):  # replay; labelled as cached/mock in the UI
            yield {"type": "delta", "t": w}
            await asyncio.sleep(0.012)

    if source == "live":
        await asyncio.to_thread(_cache_put, case["case_id"], {
            "text": text, "model": model, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "latency_s": latency, "origin": "live"})

    checked = text
    if tamper:
        checked = text + TAMPER_SENTENCE
        yield {"type": "tamper", "t": TAMPER_SENTENCE}

    ok, extra = ex.guard_ok(checked, facts)
    template = plain_template(pv, decision)
    shown = checked if ok else template
    yield {"type": "guard", "ok": ok, "extra": extra, "shown_source": (f"grok:{model}" if source != "mock" else f"mock:{model}") if ok else "template",
           "shown_text": shown, "checks": ex.quality_checks(checked, facts),
           "blocked": [] if ok else blocked_values(checked, facts)}

    with tempfile.TemporaryDirectory() as d:
        led = Ledger(Path(d) / "run.jsonl")
        led.append("system", "CASE_LOADED", {"case_id": case["case_id"], "input_sha256": sha256_json(case),
                                             "llm_in_decision_path": False})
        for f in findings:
            led.append(f["agent"], "PROPOSE", f)
        led.append("adjudicator", "ADJUDICATE", decision)
        led.append("explainer", "EXPLAIN", {"source": source, "model": model, "authoritative": False, "guard_ok": ok,
                                            "text": shown, **({"rejected_text": checked} if not ok else {})})
        off = case.get("scripted_officer_decision")
        if off:
            led.append(f"officer:{off['officer']}", "DECIDE", {**off, "scripted": True})
        entries = [json.loads(line) for line in (Path(d) / "run.jsonl").read_text().splitlines()]
    yield {"type": "ledger", "officer": ({**off, "scripted": True} if off else None),
           "entries": [{"seq": e["seq"], "actor": e["actor"], "type": e["type"], "hash": e["hash"][:16],
                        "prev": e["prev_hash"][:16], "hash_full": e["hash"], "prev_full": e["prev_hash"]}
                       for e in entries]}
    yield {"type": "done", "source": source, "model": model, "latency_s": latency, "ttft_s": ttft,
           "total_s": round(time.monotonic() - t0, 2), "tamper": tamper}


_OCR_CACHE: dict[str, dict] = {}  # sample scans only (keyed by file name); uploads are never cached


def _ocr_sample(file: str, data: bytes) -> tuple[dict, str]:
    """OCR of a sample scan. Deterministic for a given image, so the result is kept per instance and in the
    shared Runtime Cache (keyed by the image hash). Returns (result, where it came from)."""
    if file in _OCR_CACHE:
        return _OCR_CACHE[file], "instance cache"
    key = f"ocr:v2:{hashlib.sha256(data).hexdigest()[:24]}"
    if _rc is not None:
        try:
            v = _rc.get(key)
            if v and v.get("lines"):
                _OCR_CACHE[file] = v
                return v, "shared cache"
        except Exception:  # noqa: BLE001
            pass
    r = vz_ocr().ocr(data)
    _OCR_CACHE[file] = r
    if _rc is not None:
        try:
            _rc.set(key, r, {"ttl": 30 * 24 * 3600})
        except Exception:  # noqa: BLE001
            pass
    return r, "computed now"


def vz_ocr():
    from s42demo import ocr
    return ocr


async def _explain_live(facts: dict, key: str, instructions: str | None = None):
    """Shared live-explanation loop: yields delta events, then one ('result', dict)."""
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue()
    gen = ex.grok_stream(facts, key, timeout=45.0, max_output_tokens=MAX_OUTPUT_TOKENS, instructions=instructions or ex.INSTRUCTIONS_PLAIN)
    threading.Thread(target=_stream_in_thread, args=(gen, loop, q), daemon=True).start()
    ts, text, ttft, meta, err = time.monotonic(), "", None, {}, None
    while True:
        kind, val = await q.get()
        if kind == "delta":
            if ttft is None:
                ttft = round(time.monotonic() - ts, 2)
            text += val
            yield {"type": "delta", "t": val}
        elif kind == "meta":
            meta = val
        elif kind == "error":
            err = val
        elif kind == "end":
            break
    yield ("result", {"text": "" if err else text, "model": meta.get("model") or ex.DEFAULT_MODEL, "ttft_s": ttft,
                      "latency_s": round(time.monotonic() - ts, 2), "error": (err or "").split(":")[0]})


async def vision_events(sample: str | None, misread: bool, ip: str, env=None, upload: bytes | None = None,
                        trick: bool = False):
    """Scanned-document flow. sample in vz.SAMPLES, or upload = image bytes (processed in memory, never stored)."""
    env = os.environ if env is None else env
    t0 = time.monotonic()
    if upload is not None:
        docs = [("upload", None, upload)]
    else:
        sp = vz.SAMPLES[sample]
        docs = [(d, sp[d], (vz.SCANS / sp[d]).read_bytes()) for d in ("contract", "bl")]
    plants = vz.TRICK if trick else [vz.MISREAD] if misread else []
    yield {"type": "v_start", "sample": sample, "upload": upload is not None, "misread": misread, "trick": trick,
           "docs": [{"doc": d, "file": f, "url": f"/scans/{f}" if f else None,
                     "sha256": hashlib.sha256(b).hexdigest()} for d, f, b in docs]}
    key = env.get("XAI_API_KEY", "").strip()
    ok_rate, remaining, why = (await asyncio.to_thread(_allow_vision_sync, ip)) if key else (False, 0, "no API key configured on the server")
    if upload is not None and not ok_rate:
        yield {"type": "v_error", "error": f"Upload needs a live Grok call, which is not available right now ({why}). Try a sample scan."}
        yield {"type": "done", "total_s": round(time.monotonic() - t0, 2)}
        return
    yield {"type": "v_mode", "source": "live" if ok_rate else "cached", "reason": "" if ok_rate else why,
           "remaining_this_hour": remaining, "model": ex.DEFAULT_MODEL,
           "max_output_tokens": vz.VISION_MAX_OUTPUT_TOKENS, "timeout_s": vz.VISION_TIMEOUT_S}

    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue()

    def work(kind, doc, file, data):
        try:
            if kind == "ocr":
                t = time.monotonic()
                r, how = _ocr_sample(file, data) if file else (vz_ocr().ocr(data), "computed now")
                res = {"ocr": r, "ms": round((time.monotonic() - t) * 1000), "how": how}
            elif ok_rate:
                try:
                    out, meta = vz.grok_extract_hedged(data, key)
                    res = {"extraction": out, "source": "live", **meta}
                except Exception as e:  # noqa: BLE001
                    c = _vcache.get(file) if file else None
                    if not c:
                        raise
                    # live call failed: fall back to an earlier live reading of the same sample, clearly labelled
                    res = {"extraction": c["extraction"], "source": "cached", "model": c["model"], "cached_at": c["at"],
                           "latency_s": c["latency_s"], "fallback": f"live call failed ({type(e).__name__})"}
            else:
                c = _vcache.get(file)
                if c:
                    res = {"extraction": c["extraction"], "source": "cached", "model": c["model"], "cached_at": c["at"],
                           "latency_s": c["latency_s"]}
                else:
                    res = {"extraction": vz.truth_extraction(file), "source": "mock", "model": None, "latency_s": 0}
        except Exception as e:  # noqa: BLE001
            res = {"error": f"{type(e).__name__}: {str(e)[:120]}"}
        loop.call_soon_threadsafe(q.put_nowait, (kind, doc, res))

    for d, f, b in docs:
        threading.Thread(target=work, args=("ocr", d, f, b), daemon=True).start()
        threading.Thread(target=work, args=("ext", d, f, b), daemon=True).start()
    got: dict = {d: {} for d, _, _ in docs}
    rows: dict = {}
    pending = 2 * len(docs)
    while pending:
        kind, doc, res = await q.get()
        pending -= 1
        got[doc][kind] = res
        if kind == "ocr":
            o = res.get("ocr") or {}
            yield {"type": "v_ocr", "doc": doc, "ok": "error" not in res, "lines": len(o.get("lines", [])),
                   "skew_deg": o.get("skew_deg"), "ms": res.get("ms"), "how": res.get("how"), "error": res.get("error")}
        else:
            yield {"type": "v_extract", "doc": doc, "ok": "error" not in res, "source": res.get("source"),
                   "model": res.get("model"), "latency_s": res.get("latency_s"), "attempts": res.get("attempts"), "cached_at": res.get("cached_at"),
                   "fallback": res.get("fallback"),
                   "doc_type": (res.get("extraction") or {}).get("doc_type"), "error": res.get("error")}
        g = got[doc]
        if "ocr" in g and "ext" in g:
            if "error" in g["ocr"] or "error" in g["ext"]:
                yield {"type": "v_error", "doc": doc,
                       "error": "Could not read this scan (" + (g["ocr"].get("error") or g["ext"].get("error") or "") .split(":")[0] + ")."}
                continue
            extraction = g["ext"]["extraction"]
            mine = [p for p in plants if p["doc"] == doc]
            if mine:
                for p in mine:
                    orig = ((extraction.get("fields") or {}).get(p["field"]) or {}).get("value")
                    yield {"type": "v_misread", "doc": doc, "field": p["field"], "planted": p["value"], "grok_value": orig}
                extraction = vz.inject_misread(extraction, mine)
            rows[doc] = vz.ground(extraction, g["ocr"]["ocr"])
            yield {"type": "v_ground", "doc": doc, "doc_type": extraction.get("doc_type"), "rows": rows[doc],
                   "ocr_lines": [ln["text"] for ln in g["ocr"]["ocr"]["lines"]]}
    if upload is not None or len(rows) < 2:
        yield {"type": "done", "total_s": round(time.monotonic() - t0, 2), "upload": upload is not None}
        return

    findings = vz.checks(rows["contract"], rows["bl"])
    decision = vz.decide(findings)
    yield {"type": "v_analysis", "findings": findings, "decision": decision}
    facts = ex.build_facts({"case_id": f"SCAN-{sample}"}, findings, decision)

    text, model, source = "", None, None
    if ok_rate:
        res = {}
        async for ev in _explain_live(facts, key, ex.INSTRUCTIONS_EVERYDAY):
            if isinstance(ev, tuple):
                res = ev[1]
            else:
                yield ev
        if res.get("text"):
            text, model, source = res["text"], res["model"], "live"
    if not text:
        text, model, source = stub_text(facts), MOCK_MODEL, "mock"
        yield {"type": "explain", "source": "mock", "model": model, "reason": "no live call for the note"}
        for w in re.findall(r"\S+\s*", text):
            yield {"type": "delta", "t": w}
            await asyncio.sleep(0.01)
    if trick:
        text = text + TAMPER_SENTENCE
        yield {"type": "tamper", "t": TAMPER_SENTENCE}
    ok, extra = ex.guard_ok(text, facts)
    template = vz.template_note(findings)
    shown = text if ok else template
    yield {"type": "guard", "ok": ok, "extra": extra, "shown_text": shown,
           "shown_source": (f"grok:{model}" if source == "live" else f"mock:{model}") if ok else "template",
           "blocked": [] if ok else blocked_values(text, facts)}

    officer = {"officer": "J.D. (synthetic)", "decision": "ACCEPT", "scripted": True,
               "reason": ("Mismatch confirmed on the scans. Payment on hold until a corrected shipping document arrives."
                          if decision["proposal"] == "DISCREPANCY_PROPOSED" else
                          "Checked the unverified field by hand before accepting." if decision["not_checked"] else
                          "No mismatches on the verified fields. Proposal accepted.")}
    with tempfile.TemporaryDirectory() as d:
        led = Ledger(Path(d) / "run.jsonl")
        led.append("system", "SCANS_LOADED", {"sample": sample, "images_sha256": [hashlib.sha256(b).hexdigest() for _, _, b in docs],
                                              "llm_in_decision_path": False})
        for doc in ("contract", "bl"):
            led.append("vision-extractor", "EXTRACT", {"doc": doc, "source": got[doc]["ext"].get("source"),
                                                       "model": got[doc]["ext"].get("model"), "authoritative": False,
                                                       "fields": {r["field"]: r["value"] for r in rows[doc]}})
            led.append("grounding-check", "GROUND", {"doc": doc, "verified": [r["field"] for r in rows[doc] if r["status"] == "VERIFIED"],
                                                     "unverified": [r["field"] for r in rows[doc] if r["status"] == "UNVERIFIED"],
                                                     "injected": [r["field"] for r in rows[doc] if r.get("injected")]})
        for f in findings:
            led.append(f["agent"], "PROPOSE", f)
        led.append("adjudicator", "ADJUDICATE", decision)
        led.append("explainer", "EXPLAIN", {"source": source, "model": model, "authoritative": False, "guard_ok": ok, "text": shown})
        led.append(f"officer:{officer['officer']}", "DECIDE", officer)
        entries = [json.loads(line) for line in (Path(d) / "run.jsonl").read_text().splitlines()]
    yield {"type": "ledger", "officer": officer,
           "entries": [{"seq": e["seq"], "actor": e["actor"], "type": e["type"], "hash": e["hash"][:16],
                        "prev": e["prev_hash"][:16], "hash_full": e["hash"], "prev_full": e["prev_hash"]}
                       for e in entries]}
    yield {"type": "done", "total_s": round(time.monotonic() - t0, 2), "source": source}


async def _read_body(receive, limit: int) -> bytes | None:
    buf = bytearray()
    while True:
        m = await receive()
        buf += m.get("body", b"")
        if len(buf) > limit:
            return None
        if not m.get("more_body"):
            return bytes(buf)


def _prepare_upload(data: bytes) -> bytes:
    """Validate an uploaded image and re-encode it (strips metadata, caps size). Raises ValueError."""
    if vz.sniff_mime(data) is None:
        raise ValueError("only PNG, JPEG or WebP images are accepted")
    from io import BytesIO
    try:
        im = vz_ocr().load_image(data)
    except Exception:  # noqa: BLE001
        raise ValueError("the file could not be decoded as an image") from None
    if min(im.size) < 64:
        raise ValueError("image is too small")
    out = BytesIO()
    im.save(out, "JPEG", quality=85)
    return out.getvalue()


async def _stream(send, agen) -> None:
    await send({"type": "http.response.start", "status": 200,
                "headers": [(b"content-type", b"application/x-ndjson; charset=utf-8"), (b"cache-control", b"no-store"),
                            (b"x-accel-buffering", b"no")]})
    async for ev in agen:
        await send({"type": "http.response.body", "body": (json.dumps(ev) + "\n").encode(), "more_body": True})
    await send({"type": "http.response.body", "body": b"", "more_body": False})


def _diag() -> dict:
    """Health check for the shared limiter backend (no secrets, no visitor data)."""
    out = {"runtime_cache_sdk": _rc is not None, "api_key_configured": bool(os.environ.get("XAI_API_KEY", "").strip()),
           "ocr_available": vz_ocr().available()}
    if _rc is not None:
        try:
            k = f"diag:{time.time_ns()}"
            _rc.set(k, {"v": 1}, {"ttl": 60})
            out["roundtrip"] = _rc.get(k)
        except Exception as e:  # noqa: BLE001
            out["error"] = type(e).__name__ + ": " + str(e)[:160]
    return out


def _cases() -> list[dict]:
    return [{"case_id": c["case_id"], "title": c.get("title")} for c in pipeline.list_cases()]


async def _send_json(send, status: int, obj) -> None:
    body = json.dumps(obj).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"cache-control", b"no-store")]})
    await send({"type": "http.response.body", "body": body})


async def app(scope, receive, send):
    if scope["type"] == "lifespan":
        while True:
            m = await receive()
            if m["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif m["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return
    if scope["type"] != "http":
        return
    qs = parse_qs(scope.get("query_string", b"").decode())
    headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
    path = (scope.get("path") or "").rstrip("/")
    action = (qs.get("action") or [""])[0]
    if path.endswith("/voice") or action in ("brief", "signoff", "token"):
        return await voice_mod.app(scope, receive, send)
    vision = (qs.get("vision") or [""])[0]
    if scope.get("method") == "POST" and vision == "upload":
        ctype = headers.get("content-type", "").split(";")[0].strip().lower()
        if ctype not in ("image/png", "image/jpeg", "image/webp"):
            return await _send_json(send, 415, {"error": "send a PNG, JPEG or WebP image (max 4 MB)"})
        if int(headers.get("content-length") or 0) > MAX_UPLOAD_BYTES:
            return await _send_json(send, 413, {"error": "image is larger than 4 MB"})
        body = await _read_body(receive, MAX_UPLOAD_BYTES)
        if body is None:
            return await _send_json(send, 413, {"error": "image is larger than 4 MB"})
        try:
            img = await asyncio.to_thread(_prepare_upload, body)
        except ValueError as e:
            return await _send_json(send, 400, {"error": str(e)})
        del body
        return await _stream(send, vision_events(None, False, _client_ip(headers), upload=img))
    if scope.get("method") not in ("GET", "HEAD"):
        return await _send_json(send, 405, {"error": "GET only (POST only for ?vision=upload)"})
    if vision:
        if vision not in vz.SAMPLES:
            return await _send_json(send, 404, {"error": "unknown sample"})
        misread = (qs.get("misread") or ["0"])[0] in ("1", "true")
        trick = (qs.get("trick") or ["0"])[0] in ("1", "true")
        return await _stream(send, vision_events(vision, misread, _client_ip(headers), trick=trick))
    if qs.get("diag"):
        return await _send_json(send, 200, await asyncio.to_thread(_diag))
    if qs.get("list"):
        return await _send_json(send, 200, {"cases": _cases()})
    case_id = (qs.get("case") or ["TC-SYN-PORT-01"])[0]
    if not CASE_RE.match(case_id) or case_id not in {c["case_id"] for c in _cases()}:
        return await _send_json(send, 404, {"error": "unknown case"})
    tamper = (qs.get("tamper") or ["0"])[0] in ("1", "true")
    await send({"type": "http.response.start", "status": 200,
                "headers": [(b"content-type", b"application/x-ndjson; charset=utf-8"), (b"cache-control", b"no-store"),
                            (b"x-accel-buffering", b"no")]})
    async for ev in run_events(case_id, tamper, _client_ip(headers)):
        await send({"type": "http.response.body", "body": (json.dumps(ev) + "\n").encode(), "more_body": True})
    await send({"type": "http.response.body", "body": b"", "more_body": False})
