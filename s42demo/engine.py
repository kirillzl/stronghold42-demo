"""Deterministic checking agents and adjudicator.

No LLM is used here. Every finding carries the evidence it is based on and a rule reference.
The rules are a small, simplified subset for demonstration (not a full UCP 600 implementation,
not legal advice). Verify rule references against the ICC text before relying on them.
"""
from __future__ import annotations

import re
from datetime import date, timedelta
from difflib import SequenceMatcher

FUZZY_THRESHOLD = 0.85  # screening: similarity at/above which a name is treated as a possible match

_LEGAL_FORMS = {"ltd", "limited", "gmbh", "llc", "inc", "sa", "bv", "nv", "co", "corp", "plc", "ag"}


def _d(s: str) -> date:
    return date.fromisoformat(s)


def money(m: dict) -> str:
    return f"{m['currency']} {m['value']:,.2f}"


def norm_name(s: str) -> str:
    s = re.sub(r"[^a-z0-9 ]+", " ", s.lower())
    return " ".join(w for w in s.split() if w not in _LEGAL_FORMS)


def similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, norm_name(a), norm_name(b)).ratio()


def _f(fid, agent, status, title, summary, evidence, ref=None):
    return {"id": fid, "agent": agent, "status": status, "title": title,
            "summary": summary, "evidence": evidence, "ref": ref}


def _ev(doc, field, value):
    return {"doc": doc, "field": field, "value": str(value)}


# ---------------------------------------------------------------- document-check agent
def doc_check_agent(case: dict) -> list[dict]:
    a = "doc-check-agent"
    cr, bl, inv = case["credit"], case["bill_of_lading"], case["invoice"]
    out = []

    # R01 port of loading, credit field 44E vs bill of lading
    p_cr, p_bl = cr["port_of_loading_44E"], bl["port_of_loading"]
    ev = [_ev("credit", "44E port of loading", p_cr), _ev("bill_of_lading", "port of loading", p_bl)]
    if p_cr.strip().upper() != p_bl.strip().upper():
        out.append(_f("R01", a, "DISCREPANCY", "Port of loading",
                      f"Port of loading on the bill of lading ({p_bl}) differs from credit field 44E ({p_cr}).",
                      ev, "UCP 600 Art. 14(d)"))
    else:
        out.append(_f("R01", a, "OK", "Port of loading", "Port of loading matches credit field 44E.", ev, "UCP 600 Art. 14(d)"))

    # R02 on-board date vs latest shipment date
    ob, ls = bl["on_board_date"], cr["latest_shipment_date"]
    ev = [_ev("bill_of_lading", "on-board date", ob), _ev("credit", "44C latest shipment date", ls)]
    if _d(ob) > _d(ls):
        out.append(_f("R02", a, "DISCREPANCY", "Latest shipment date",
                      f"On-board date {ob} is after the latest shipment date {ls}.", ev, "UCP 600 Art. 20(a)(ii)"))
    else:
        out.append(_f("R02", a, "OK", "Latest shipment date", "Shipment is within the latest shipment date.", ev, "UCP 600 Art. 20(a)(ii)"))

    # R03 presentation period (days after shipment) and credit expiry
    pres, exp, days = case["presentation_date"], cr["expiry_date"], cr.get("presentation_period_days", 21)
    deadline = _d(ob) + timedelta(days=days)
    ev = [_ev("presentation", "presentation date", pres), _ev("bill_of_lading", "on-board date", ob),
          _ev("credit", "presentation period (days)", days), _ev("credit", "31D expiry date", exp)]
    late = _d(pres) > deadline
    expired = _d(pres) > _d(exp)
    if late or expired:
        why = []
        if late:
            why.append(f"presentation {pres} is later than {days} days after shipment ({deadline.isoformat()})")
        if expired:
            why.append(f"presentation {pres} is after credit expiry {exp}")
        out.append(_f("R03", a, "DISCREPANCY", "Presentation period", "; ".join(why).capitalize() + ".", ev, "UCP 600 Art. 14(c)"))
    else:
        out.append(_f("R03", a, "OK", "Presentation period", "Presented within the presentation period and before expiry.", ev, "UCP 600 Art. 14(c)"))

    # R04 invoice amount vs credit amount
    ca, ia = cr["amount"], inv["amount"]
    ev = [_ev("credit", "32B amount", money(ca)), _ev("invoice", "invoice amount", money(ia))]
    if ia["currency"] != ca["currency"] or ia["value"] > ca["value"]:
        out.append(_f("R04", a, "DISCREPANCY", "Invoice amount",
                      f"Invoice amount {money(ia)} exceeds, or is in a different currency from, the credit amount {money(ca)}.",
                      ev, "UCP 600 Art. 30(b)"))
    else:
        out.append(_f("R04", a, "OK", "Invoice amount", "Invoice amount does not exceed the credit amount.", ev, "UCP 600 Art. 30(b)"))
    return out


# ---------------------------------------------------------------- amendment / ledger-context agent
def amendment_agent(case: dict, findings: list[dict]) -> list[dict]:
    """Surfaces amendments on file that bear on an open discrepancy. It never clears one: the officer decides."""
    a = "amendment-agent"
    out = []
    r01 = next((f for f in findings if f["id"] == "R01"), None)
    if r01 and r01["status"] == "DISCREPANCY":
        bl_port = case["bill_of_lading"]["port_of_loading"].strip().upper()
        for am in case.get("amendments", []):
            if am.get("adds_port_of_loading", "").strip().upper() == bl_port:
                out.append(_f("R01-CTX", a, "INFO", "Amendment on file",
                              f"{am['type']} dated {am['date']} on file adds {am['adds_port_of_loading']} as a port of loading; "
                              f"the extracted 44E value may not reflect it. Not applied automatically: officer to confirm.",
                              [_ev("amendment", f"{am['type']} {am['date']}", am["text"])], "UCP 600 Art. 10"))
    return out


# ---------------------------------------------------------------- screening agent (synthetic watchlist only)
def screening_agent(case: dict, watchlist: dict) -> list[dict]:
    a = "screening-agent"
    bl, cr = case["bill_of_lading"], case["credit"]
    names = [("party", "applicant", cr["applicant"]), ("party", "beneficiary", cr["beneficiary"]),
             ("party", "shipper", bl["shipper"]), ("party", "consignee", bl["consignee"]),
             ("party", "notify party", bl["notify"]), ("vessel", "vessel", bl["vessel"])]
    hits, clear = [], []
    for kind, role, name in names:
        best, best_s = None, 0.0
        for e in watchlist["entries"]:
            if e["type"] != kind:
                continue
            s = similarity(name, e["name"])
            if s > best_s:
                best, best_s = e, s
        if best and best_s >= FUZZY_THRESHOLD:
            hits.append((role, name, best, best_s))
        else:
            clear.append(f"{role}: {name}")
    out = []
    for i, (role, name, e, s) in enumerate(hits, 1):
        out.append(_f(f"S01-{i}", a, "HIT", "Possible watchlist match",
                      f"{role.capitalize()} '{name}' is a possible match to synthetic watchlist entry {e['id']} "
                      f"'{e['name']}' (similarity {s:.2f}, threshold {FUZZY_THRESHOLD:.2f}). Mandatory human review.",
                      [_ev("screening", role, name), _ev("synthetic_watchlist", e["id"], e["name"])],
                      "synthetic list (demo)"))
    if clear:
        out.append(_f("S01", a, "NO_MATCH", "Screening",
                      f"No match against the synthetic watchlist for {len(clear)} screened name(s).",
                      [_ev("screening", "names screened", "; ".join(clear))], "synthetic list (demo)"))
    return out


# ---------------------------------------------------------------- adjudicator
PROPOSALS = {
    "HOLD": "HOLD_FOR_SCREENING_REVIEW",
    "DISCREPANCY": "DISCREPANCY_PROPOSED",
    "CLEAR": "COMPLYING_PROPOSED",
}


def adjudicate(findings: list[dict]) -> dict:
    """Fixed precedence, no voting, no model: HOLD > DISCREPANCY > COMPLYING. This is a proposal only."""
    hits = [f["id"] for f in findings if f["status"] == "HIT"]
    discs = [f["id"] for f in findings if f["status"] == "DISCREPANCY"]
    if hits:
        return {"proposal": PROPOSALS["HOLD"], "reasons": hits + discs}
    if discs:
        return {"proposal": PROPOSALS["DISCREPANCY"], "reasons": discs}
    return {"proposal": PROPOSALS["CLEAR"], "reasons": []}


def run_agents(case: dict, watchlist: dict) -> list[dict]:
    findings = doc_check_agent(case)
    findings += amendment_agent(case, findings)
    findings += screening_agent(case, watchlist)
    return findings
