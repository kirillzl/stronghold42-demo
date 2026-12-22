"""Deterministic officer brief text. No model, no network: same findings, same words.

The hosted voice function narrates this string. Numbers and dates may appear only if they
are already present in the structured findings, verdict or exposure from the deterministic
pipeline (or the known synthetic-sample exposure for that case).
"""
from __future__ import annotations

import json
import re

_NUM = re.compile(r"\d[\d,.\-/]*\d|\d")
_FLAGGED = {"DISCREPANCY", "HIT", "UNVERIFIED", "INFO"}
_CASE_RE = re.compile(r"^(TC-SYN-[A-Z0-9-]{1,20}|SCAN-(PORT|CLEAN|UPLOAD))$")
# Demo exposures printed on the synthetic papers / page. Used only when the client
# does not send findings that already carry the amount.
SAMPLE_EXPOSURE = {
    "SCAN-PORT": "EUR 250,000",
    "SCAN-CLEAN": "USD 176,000",
    "SCAN-UPLOAD": "",
    "TC-SYN-PORT-01": "EUR 250,000",
    "TC-SYN-44E": "EUR 250,000",
    "TC-SYN-CLEAN-01": "EUR 250,000",
    "TC-SYN-AMT-12": "EUR 250,000",
    "TC-SYN-SCR-07": "EUR 250,000",
}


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


def grounded_ok(text: str, source: dict) -> tuple[bool, list[str]]:
    """Reject brief text that introduces a number or date absent from the source facts."""
    extra = sorted(_num_tokens(text) - _num_tokens(json.dumps(source, ensure_ascii=False)))
    return (not extra), extra


def _clean(s) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()


def _place(value: str) -> str:
    return _clean(value).split(",")[0].title()


def _verdict_line(verdict: str) -> str:
    v = _clean(verdict).upper()
    if v in {"HOLD", "HOLD_FOR_SCREENING_REVIEW"}:
        return "The system holds this case for a person to review."
    if v in {"DISCREPANCY", "DISCREPANCY_PROPOSED"}:
        return "The papers disagree."
    if v in {"COMPLYING", "COMPLYING_PROPOSED", "CLEAN", "PAY"}:
        return "Every check that ran matches."
    if v:
        return "A person needs to review this case."
    return "A person needs to review this case."


def _finding_line(f: dict) -> str | None:
    status = _clean(f.get("status")).upper()
    if status not in _FLAGGED:
        return None
    summary = _clean(f.get("summary"))
    evidence = f.get("evidence") or []
    vals = []
    for e in evidence:
        if isinstance(e, dict) and e.get("value") not in (None, ""):
            vals.append(_clean(e["value"]))
        elif isinstance(e, str) and e.strip():
            vals.append(_clean(e))
    title = _clean(f.get("title"))
    fid = _clean(f.get("id"))
    if fid in {"V01", "R01"} and len(vals) >= 2:
        return f"The contract says ships from {_place(vals[0])}. The shipping document says ships from {_place(vals[1])}."
    if fid in {"V03"} and len(vals) >= 2 and status == "DISCREPANCY":
        return f"The contract says ships to {_place(vals[0])}. The shipping document says ships to {_place(vals[1])}."
    if summary:
        # Keep the deterministic summary; it already carries the evidence values.
        return summary if summary.endswith(".") else summary + "."
    if title:
        return title if title.endswith(".") else title + "."
    return None


def render_brief(payload: dict) -> str:
    """Strict template for a ~10-second officer brief. Never paraphrases with a model."""
    case_id = _clean(payload.get("case_id"))
    if not _CASE_RE.match(case_id):
        raise ValueError("unknown case")
    findings = payload.get("findings") or []
    if not isinstance(findings, list):
        raise ValueError("findings must be a list")
    verdict = payload.get("verdict") or (payload.get("decision") or {}).get("proposal") or ""
    allowed = SAMPLE_EXPOSURE.get(case_id, "")
    exposure = _clean(payload.get("exposure")) or allowed
    if exposure:
        extra_exp = sorted(_num_tokens(exposure) - _num_tokens(json.dumps(findings, ensure_ascii=False))
                           - _num_tokens(allowed))
        if extra_exp:
            raise ValueError("exposure contains values that are not in the case findings: " + ", ".join(extra_exp))
    source = {"case_id": case_id, "verdict": verdict, "findings": findings, "exposure": exposure or allowed}

    parts = [f"Officer brief for case {case_id}.", _verdict_line(str(verdict))]
    seen = set()
    for f in findings:
        if not isinstance(f, dict):
            continue
        line = _finding_line(f)
        if line and line not in seen:
            parts.append(line)
            seen.add(line)
    if exposure:
        parts.append(f"Exposure {exposure}.")
    parts.append("A person decides. If nobody decides, the payment stays on hold.")
    text = " ".join(parts)
    ok, extra = grounded_ok(text, source)
    if not ok:
        raise ValueError("brief text contained values that are not in the case findings: " + ", ".join(extra))
    return text


def keyterms_for(payload: dict) -> list[str]:
    """Case-scoped Scribe keyterms: ≤50 characters and ≤5 words each."""
    raw = [payload.get("case_id"), "Hold", "Pay", "Escalate", "Rotterdam", "Antwerp"]
    for f in payload.get("findings") or []:
        if not isinstance(f, dict):
            continue
        for e in f.get("evidence") or []:
            val = e.get("value") if isinstance(e, dict) else e
            if val:
                raw.append(str(val).split(",")[0])
    out, seen = [], set()
    for term in raw:
        t = re.sub(r"[<>{}\[\]\\]", "", _clean(term))
        if not t:
            continue
        words = t.split()
        if len(t) > 50 or len(words) > 5:
            t = " ".join(words[:5])[:50].strip()
        key = t.lower()
        if t and key not in seen:
            seen.add(key)
            out.append(t)
        if len(out) >= 40:
            break
    return out
