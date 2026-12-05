"""Plain-language explanation of the deterministic result.

This is the ONLY place a language model is used. It never influences the proposal or the officer's decision:
the explanation is written to the ledger as a separate, labelled, non-authoritative entry.

Modes:
  template  deterministic text, no network
  auto      Grok (xAI API) if XAI_API_KEY is set, otherwise template (degrades gracefully)
  grok      Grok only; errors if XAI_API_KEY is missing
Grok output that contains a number/date not present in the facts is rejected and replaced by the template text.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request

DEFAULT_MODEL = "grok-4.7"
DEFAULT_BASE_URL = "https://api.x.ai/v1"

INSTRUCTIONS = (
    "You write a short plain-language summary for a trade-finance documentary-credit officer of the output of a "
    "deterministic checking system. Use ONLY the facts in the JSON the user provides. Do not add facts, numbers, "
    "dates, names or legal citations that are not in the JSON. Do not make or recommend a decision: the officer "
    "decides. Mention each finding and the evidence behind it. Maximum 120 words, plain prose, no lists, no markdown."
)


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
                     timeout: float = 120.0) -> tuple[str, dict]:
    model = model or os.environ.get("XAI_MODEL", DEFAULT_MODEL)
    base = (base_url or os.environ.get("XAI_BASE_URL", DEFAULT_BASE_URL)).rstrip("/")
    body = {"model": model, "instructions": INSTRUCTIONS, "input": json.dumps(facts, indent=1),
            "temperature": 0, "max_output_tokens": 400, "store": False}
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


def explain(facts: dict, mode: str = "auto", env=None) -> dict:
    """Returns {text, source, note}. source is 'grok:<model>' or 'template'. Never raises in auto mode."""
    env = os.environ if env is None else env
    tmpl = template_explanation(facts)
    key = env.get("XAI_API_KEY", "").strip()
    if mode == "template":
        return {"text": tmpl, "source": "template", "note": "template mode"}
    if not key:
        if mode == "grok":
            raise GrokError("XAI_API_KEY is not set (mode=grok)")
        return {"text": tmpl, "source": "template", "note": "XAI_API_KEY not set; Grok step skipped"}
    try:
        text, meta = grok_explanation(facts, key)
    except GrokError as e:
        if mode == "grok":
            raise
        return {"text": tmpl, "source": "template", "note": f"Grok call failed ({e}); fell back to template"}
    ok, extra = guard_ok(text, facts)
    if not ok:
        return {"text": tmpl, "source": "template",
                "note": f"Grok output rejected by guard (numbers not in facts: {extra}); fell back to template",
                "rejected_grok_text": text}
    return {"text": text, "source": f"grok:{meta['model']}", "note": "guard passed", "response_id": meta.get("response_id")}
