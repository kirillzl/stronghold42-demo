from __future__ import annotations

import json
from pathlib import Path

from . import engine, explain as ex
from .ledger import Ledger, sha256_json

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
DECISIONS = {"ACCEPT", "AMEND", "REJECT"}  # applied to the system's proposal; REJECT = officer override


def load_case(case_id: str) -> dict:
    p = DATA / "cases" / f"{case_id}.json"
    if not p.exists():
        raise SystemExit(f"unknown case {case_id!r}; try: python -m s42demo list")
    return json.loads(p.read_text(encoding="utf-8"))


def list_cases() -> list[dict]:
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted((DATA / "cases").glob("*.json"))]


def load_watchlist() -> dict:
    return json.loads((DATA / "synthetic_watchlist.json").read_text(encoding="utf-8"))


def run_case(case: dict, ledger_path, explain_mode="auto", officer="scripted", env=None, clock=None, ask=input, on=None, instructions=None) -> dict:
    emit = on or (lambda *_: None)
    wl = load_watchlist()
    led = Ledger(ledger_path, clock=clock)
    led.append("system", "CASE_LOADED", {"case_id": case["case_id"], "input_sha256": sha256_json(case),
                                         "watchlist_sha256": sha256_json(wl), "llm_in_decision_path": False})
    findings = engine.run_agents(case, wl)
    for f in findings:
        led.append(f["agent"], "PROPOSE", f)
    decision = engine.adjudicate(findings)
    led.append("adjudicator", "ADJUDICATE", decision)
    emit("adjudicated", {"case": case, "findings": findings, "decision": decision})

    facts = ex.build_facts(case, findings, decision)
    emit("explaining", {"mode": explain_mode})
    expl = ex.explain(facts, explain_mode, env=env, instructions=instructions)
    emit("explained", expl)
    led.append("explainer", "EXPLAIN", {"source": expl["source"], "note": expl["note"], "authoritative": False,
                                        "latency_s": expl.get("latency_s"), "checks": expl.get("checks"),
                                        "text": expl["text"], **({"rejected_grok_text": expl["rejected_grok_text"]}
                                                                 if "rejected_grok_text" in expl else {})})
    officer_rec = None
    if officer == "scripted":
        officer_rec = case.get("scripted_officer_decision")
        if officer_rec:
            officer_rec = {**officer_rec, "scripted": True}
    elif officer == "prompt":
        d = ask("Officer decision [ACCEPT/AMEND/REJECT]: ").strip().upper()
        r = ask("Reason: ").strip()
        officer_rec = {"officer": "interactive", "decision": d, "reason": r, "scripted": False}
    if officer_rec:
        if officer_rec["decision"] not in DECISIONS or not officer_rec.get("reason"):
            raise SystemExit("officer decision must be ACCEPT, AMEND or REJECT, with a reason")
        led.append(f"officer:{officer_rec['officer']}", "DECIDE", officer_rec)
        emit("decided", officer_rec)
    return {"case": case, "findings": findings, "decision": decision, "explanation": expl, "officer": officer_rec,
            "ledger": str(ledger_path)}
