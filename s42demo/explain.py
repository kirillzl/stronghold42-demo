"""Plain-language explanation of the deterministic result.

This is the ONLY place a language model is used. It never influences the proposal or the officer's decision:
the explanation is written to the ledger as a separate, labelled, non-authoritative entry.

Modes:
  template  deterministic text, no network
  auto      Grok (xAI API) if XAI_API_KEY is set, otherwise template (degrades gracefully)
  grok      Grok only; errors if XAI_API_KEY is missing
  mock      the full Grok code path (HTTP client, parsing, guard) against a local stub server; no key, no network
Grok output that contains a number/date not present in the facts is rejected and replaced by the template text.
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request

DEFAULT_MODEL = "grok-4.7"
DEFAULT_BASE_URL = "https://api.x.ai/v1"

INSTRUCTIONS = (
    "You write a short plain-language note for a trade-finance documentary-credit officer about the output of a "
    "deterministic checking system. Use ONLY the facts in the JSON. Add no facts, numbers, dates, names or legal "
    "citations that are not in it. Do not make or recommend a decision: the officer decides. Write at most 3 "
    "sentences and 70 words: first the proposal and the discrepancy or hit that matters, with its evidence values; "
    "then any amendment or caveat the officer should check. Plain prose, no lists, no markdown."
)
INSTRUCTIONS_PLAIN = (
    "You explain the output of a deterministic document-checking system to a reader who is NOT a trade-finance "
    "specialist. Use ONLY the facts in the JSON. Add no facts, numbers, dates, names or legal citations that are not "
    "in it. Do not make or recommend a decision: a human decides. Use plain words: say 'the contract' for the letter "
    "of credit and 'the shipping document' for the bill of lading; never mention field numbers, message types, rule "
    "ids or articles. Write at most 2 short sentences and 45 words: what does not match, with both values, and that "
    "a human now decides. Plain prose, no lists, no markdown."
)
INSTRUCTIONS_EVERYDAY = (
    "You explain the result of an automatic paperwork check to someone with no banking or trade knowledge. Use ONLY "
    "the facts in the JSON. Add no facts, numbers, dates or names that are not in it. Do not make or recommend a "
    "decision. Say 'the contract' and 'the shipping document'; say 'ships from' and 'ships to' instead of port of "
    "loading and port of discharge; write place names in normal capitals (Rotterdam, not ROTTERDAM). Never mention "
    "rule ids or articles. At most 2 short sentences and 35 words: what differs, with both values (or that everything "
    "checked matches), and that a person now decides. Plain prose, no lists, no markdown."
)
DEFAULT_EFFORT = "low"  # reasoning effort; XAI_REASONING_EFFORT=none omits the field


class GrokError(RuntimeError):
    pass


def build_facts(case: dict, findings: list[dict], decision: dict) -> dict:
    return {
        "case_id": case["case_id"],
        "system_proposal": decision["proposal"],
        "findings": [{"id": f["id"], "status": f["status"], "title": f["title"], "summary": f["summary"],
                      "evidence": [f"{e['doc']} / {e['field']}: {e['value']}" for e in f["evidence"]],
                      "rule_reference": f["ref"]} for f in findings if f["status"] != "OK"],
        "checks_passed": [f["id"] for f in findings if f["status"] == "OK"],
    }


def template_explanation(facts: dict) -> str:
    plain = {"DISCREPANCY_PROPOSED": "that the presentation has one or more discrepancies",
             "HOLD_FOR_SCREENING_REVIEW": "that the case is held for mandatory screening review",
             "COMPLYING_PROPOSED": "that the presentation complies on the checks run"}[facts["system_proposal"]]
    lines = [f"Case {facts['case_id']}: the system proposes {plain}."]
    for f in facts["findings"]:
        if f["status"] in ("DISCREPANCY", "HIT", "INFO"):
            lines.append(f"{f['id']} ({f['status'].lower()}): {f['summary']} Evidence: {'; '.join(f['evidence'])}.")
    if facts["checks_passed"]:
        lines.append("Checks passed: " + ", ".join(facts["checks_passed"]) + ".")
    lines.append("This is a proposal only. The officer decides.")
    return " ".join(lines)


# ---- guard: reject model output that introduces numbers/dates absent from the facts
_NUM = re.compile(r"\d[\d,.\-/]*\d|\d")


def _canon_num(t: str) -> str:
    t = t.strip(".,-/").replace(",", "")
    try:
        return f"{float(t):.2f}"
    except ValueError:
        return t


def _num_tokens(text: str) -> set[str]:
    out = set()
    for t in _NUM.findall(text):
        t = t.strip(".,-/")
        if len(t) < 2:
            continue
        out.add(_canon_num(t))
        if re.search(r"[-/]", t):
            out.update(_canon_num(p) for p in re.split(r"[-/]", t) if len(p) >= 2)
    return out


def guard_ok(output: str, facts: dict) -> tuple[bool, list[str]]:
    extra = sorted(_num_tokens(output) - _num_tokens(json.dumps(facts)))
    return (not extra), extra


# ---- Grok (xAI Responses API)
def grok_explanation(facts: dict, api_key: str, model: str | None = None, base_url: str | None = None,
                     timeout: float = 120.0, instructions: str | None = None) -> tuple[str, dict]:
    model = model or os.environ.get("XAI_MODEL", DEFAULT_MODEL)
    base = (base_url or os.environ.get("XAI_BASE_URL", DEFAULT_BASE_URL)).rstrip("/")
    body = {"model": model, "instructions": instructions or INSTRUCTIONS, "input": json.dumps(facts, separators=(",", ":")),
            "temperature": 0, "max_output_tokens": 400, "store": False}
    effort = os.environ.get("XAI_REASONING_EFFORT", DEFAULT_EFFORT)
    if effort and effort != "none":
        body["reasoning"] = {"effort": effort}
    req = urllib.request.Request(base + "/responses", data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raise GrokError(f"xAI API HTTP {e.code}: {e.read().decode(errors='replace')[:200]}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise GrokError(f"xAI API unreachable: {e}") from None
    text = data.get("output_text") or ""
    if not text:
        for item in data.get("output", []):
            if item.get("type") == "message":
                for c in item.get("content", []):
                    if c.get("type") == "output_text":
                        text += c.get("text", "")
    text = text.strip()
    if not text:
        raise GrokError("xAI API returned no text")
    return text, {"model": data.get("model", model), "response_id": data.get("id")}


def _request_body(facts: dict, model: str, max_output_tokens: int, stream: bool, instructions: str | None = None) -> dict:
    body = {"model": model, "instructions": instructions or INSTRUCTIONS, "input": json.dumps(facts, separators=(",", ":")),
            "temperature": 0, "max_output_tokens": max_output_tokens, "store": False}
    if stream:
        body["stream"] = True
    effort = os.environ.get("XAI_REASONING_EFFORT", DEFAULT_EFFORT)
    if effort and effort != "none":
        body["reasoning"] = {"effort": effort}
    return body


def grok_stream(facts: dict, api_key: str, model: str | None = None, base_url: str | None = None,
                timeout: float = 60.0, max_output_tokens: int = 300, instructions: str | None = None):
    """Stream an explanation from the xAI Responses API (server-sent events).

    Yields ("delta", str) for each text chunk, then exactly one ("meta", {"model", "response_id"}).
    Raises GrokError on HTTP/network failure or empty output.
    """
    model = model or os.environ.get("XAI_MODEL", DEFAULT_MODEL)
    base = (base_url or os.environ.get("XAI_BASE_URL", DEFAULT_BASE_URL)).rstrip("/")
    body = _request_body(facts, model, max_output_tokens, stream=True, instructions=instructions)
    req = urllib.request.Request(base + "/responses", data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Accept": "text/event-stream",
                                          "Authorization": f"Bearer {api_key}"})
    got_text, meta = False, {"model": model, "response_id": None}
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            for raw in r:
                line = raw.decode("utf-8", errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if not data or data == "[DONE]":
                    continue
                try:
                    ev = json.loads(data)
                except ValueError:
                    continue
                t = ev.get("type", "")
                if t == "response.output_text.delta" and ev.get("delta"):
                    got_text = True
                    yield "delta", ev["delta"]
                elif t in ("response.created", "response.completed") and isinstance(ev.get("response"), dict):
                    meta["model"] = ev["response"].get("model") or meta["model"]
                    meta["response_id"] = ev["response"].get("id") or meta["response_id"]
                elif t in ("error", "response.failed"):
                    raise GrokError(f"xAI API stream error: {str(ev)[:200]}")
    except urllib.error.HTTPError as e:
        raise GrokError(f"xAI API HTTP {e.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise GrokError(f"xAI API unreachable: {type(e).__name__}") from None
    if not got_text:
        raise GrokError("xAI API returned no text")
    yield "meta", meta


_REC = re.compile(r"\b(recommend\w*|should (?:approve|accept|reject|clear|pay)|i suggest|we suggest|approve this)\b", re.I)


def quality_checks(text: str, facts: dict) -> dict:
    """Measurable checks on an explanation (used by `s42demo eval`). Not a guarantee of correctness."""
    norm = lambda t: t.lower().replace(",", "").replace("eur ", "").replace(".00", "")
    t = norm(text)
    flagged = [f for f in facts["findings"] if f["status"] in ("DISCREPANCY", "HIT")]
    covered = 0
    for f in flagged:
        vals = [norm(e.split(": ", 1)[1]) for e in f["evidence"] if ": " in e]
        if any(v and v in t for v in vals):
            covered += 1
    return {"guard_ok": guard_ok(text, facts)[0],
            "findings_flagged": len(flagged), "findings_with_evidence_in_text": covered,
            "no_recommendation_wording": not _REC.search(text), "words": len(text.split())}


def explain(facts: dict, mode: str = "auto", env=None, instructions: str | None = None) -> dict:
    """Returns {text, source, note, latency_s}. source is 'grok:<model>' or 'template'. Never raises in auto/mock mode."""
    env = os.environ if env is None else env
    tmpl = template_explanation(facts)
    key = env.get("XAI_API_KEY", "").strip()
    if mode == "template":
        return {"text": tmpl, "source": "template", "note": "template mode", "latency_s": 0.0}
    base_url, srv = None, None
    if mode == "mock":
        from . import mockserver
        srv, base_url = mockserver.start()
        key = "mock-key"
    if not key:
        if mode == "grok":
            raise GrokError("XAI_API_KEY is not set (mode=grok)")
        return {"text": tmpl, "source": "template", "note": "XAI_API_KEY not set; Grok step skipped", "latency_s": 0.0}
    t0 = time.monotonic()
    try:
        text, meta = grok_explanation(facts, key, base_url=base_url, instructions=instructions)
    except GrokError as e:
        if mode == "grok":
            raise
        return {"text": tmpl, "source": "template", "note": f"Grok call failed ({e}); fell back to template",
                "latency_s": round(time.monotonic() - t0, 1)}
    finally:
        if srv:
            srv.shutdown()
            srv.server_close()
    lat = round(time.monotonic() - t0, 1)
    ok, extra = guard_ok(text, facts)
    if not ok:
        return {"text": tmpl, "source": "template", "latency_s": lat,
                "note": f"Grok output rejected by guard (numbers not in facts: {extra}); fell back to template",
                "rejected_grok_text": text}
    prefix = "mock" if mode == "mock" else "grok"
    return {"text": text, "source": f"{prefix}:{meta['model']}", "note": "guard passed", "latency_s": lat,
            "response_id": meta.get("response_id"), "checks": quality_checks(text, facts)}
