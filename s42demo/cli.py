from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import pipeline
from .explain import GrokError
from .ledger import verify


def _print(res: dict) -> None:
    c, d = res["case"], res["decision"]
    print(f"\n=== {c['case_id']}: {c['title']}")
    print("    SYNTHETIC CASE. Not a customer case. No real parties, vessels or transactions.\n")
    for f in res["findings"]:
        mark = {"OK": "  ok ", "DISCREPANCY": " DISC", "HIT": " HIT ", "INFO": " info", "NO_MATCH": "clear"}[f["status"]]
        print(f"  [{mark}] {f['id']:8} {f['agent']:16} {f['summary']}")
        if f["status"] != "OK":
            for e in f["evidence"]:
                print(f"           evidence: {e['doc']} / {e['field']} = {e['value']}")
    print(f"\n  System proposal : {d['proposal']}  (reasons: {', '.join(d['reasons']) or '-'})")
    ex = res["explanation"]
    print(f"  Explanation [{ex['source']}] ({ex['note']}):\n    {ex['text']}")
    o = res["officer"]
    if o:
        tag = "scripted for the demo" if o.get("scripted") else "interactive"
        print(f"\n  Officer decision: {o['decision']} ({tag}) by {o['officer']}\n    Reason: {o['reason']}")
    else:
        print("\n  Officer decision: none recorded (the system does not decide).")
    print(f"  Ledger: {res['ledger']}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="s42demo", description="Stronghold42 synthetic documentary-credit demo")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="list synthetic cases")
    r = sub.add_parser("run", help="run one case (or 'all')")
    r.add_argument("case_id")
    r.add_argument("--explain", choices=["auto", "template", "grok"], default="auto",
                   help="auto: Grok if XAI_API_KEY is set, else template (default)")
    r.add_argument("--officer", choices=["scripted", "prompt", "none"], default="scripted")
    r.add_argument("--runs-dir", default="runs")
    v = sub.add_parser("verify", help="verify a ledger's hash chain")
    v.add_argument("ledger")
    a = ap.parse_args(argv)

    if a.cmd == "list":
        for c in pipeline.list_cases():
            print(f"{c['case_id']:16} {c['title']}")
        return 0
    if a.cmd == "verify":
        ok, msg = verify(a.ledger)
        print(msg)
        return 0 if ok else 1
    ids = [c["case_id"] for c in pipeline.list_cases()] if a.case_id == "all" else [a.case_id]
    for cid in ids:
        path = Path(a.runs_dir) / f"{cid}.ledger.jsonl"
        try:
            res = pipeline.run_case(pipeline.load_case(cid), path, a.explain, a.officer)
        except GrokError as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        _print(res)
        ok, msg = verify(path)
        print(f"  {msg}")
    return 0
