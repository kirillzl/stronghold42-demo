from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import tempfile
import textwrap
from datetime import datetime, timezone
from pathlib import Path

from . import pipeline
from .explain import GrokError, DEFAULT_MODEL, DEFAULT_EFFORT
from . import explain as ex_mod
from .ledger import verify

W = 96  # output width


class Style:
    def __init__(self, on: bool):
        self.on = on

    def __call__(self, code: str, text: str) -> str:
        return f"\x1b[{code}m{text}\x1b[0m" if self.on else text


def _wrap(text: str, indent: str) -> str:
    return textwrap.fill(text, width=W, initial_indent=indent, subsequent_indent=indent)


def _on_factory(st: Style):
    def on(stage, d):
        if stage == "adjudicated":
            c, f_all, dec = d["case"], d["findings"], d["decision"]
            print()
            print(st("1;36", f"STRONGHOLD42  {c['case_id']}") + st("2", f"  {c['title']}"))
            print(st("2", "synthetic case · not a customer case · agents propose, the officer decides"))
            print()
            ok = [f for f in f_all if f["status"] == "OK"]
            for f in f_all:
                if f["status"] == "OK":
                    continue
                badge = {"DISCREPANCY": st("1;31", "DISCREPANCY"), "HIT": st("1;31", "SCREEN HIT "),
                         "INFO": st("1;33", "ON FILE    "), "NO_MATCH": st("32", "NO MATCH   ")}[f["status"]]
                print(f"  {badge} {st('1', format(f['id'], '<8'))} {st('2', f['agent'])}")
                print(_wrap(f["summary"], "      "))
                if f["status"] in ("DISCREPANCY", "HIT", "INFO"):
                    for e in f["evidence"]:
                        print(st("2", f"      ↳ {e['doc']} / {e['field']}: ") + st("36", e["value"]))
            if ok:
                _t = "  ".join(f"{f['id']} {f['title'].lower()}" for f in ok)
                _lines = textwrap.wrap(_t, width=W - 14) or [""]
                print(f"  {st('32', 'OK         ')} " + st("2", _lines[0]))
                for _l in _lines[1:]:
                    print(" " * 14 + st("2", _l))
            print()
            col = {"DISCREPANCY_PROPOSED": "1;33", "HOLD_FOR_SCREENING_REVIEW": "1;31", "COMPLYING_PROPOSED": "1;32"}[dec["proposal"]]
            print("  " + st("1", "SYSTEM PROPOSES  ") + st(col, dec["proposal"]) + st("2", "  (deterministic · no model in this step)"))
            print(flush=True)
        elif stage == "explaining":
            if d["mode"] in ("grok", "auto", "mock"):
                print("  " + st("1", "EXPLANATION  ") + st("2", "asking the explainer to write the officer note …"), flush=True)
        elif stage == "explained":
            src = d["source"]
            tag = st("1;35", src) if src != "template" else st("33", src)
            lat = f" · {d['latency_s']}s" if d.get("latency_s") else ""
            print("    " + tag + st("2", f"{lat} · {d['note']} · non-authoritative"))
            print(_wrap(d["text"], "    "))
            print(flush=True)
        elif stage == "decided":
            tag = "scripted for the demo" if d.get("scripted") else "interactive"
            print("  " + st("1", "OFFICER DECIDES  ") + st("1", d["decision"]) + st("2", f"  ({tag}, {d['officer']})"))
            print(_wrap(d["reason"], "    "), flush=True)
    return on


def _eval(args, st: Style) -> int:
    key = os.environ.get("XAI_API_KEY", "").strip()
    if args.explain == "grok" and not key:
        print("error: XAI_API_KEY is not set", file=sys.stderr)
        return 2
    ids = [c["case_id"] for c in pipeline.list_cases()]
    tmp = Path(tempfile.mkdtemp())
    records = []
    for rep in range(1, args.repeats + 1):
        for cid in ids:
            base = pipeline.run_case(pipeline.load_case(cid), tmp / "b.jsonl", "template", "none")
            res = pipeline.run_case(pipeline.load_case(cid), tmp / "e.jsonl", args.explain, "none",
                                    instructions=ex_mod.INSTRUCTIONS_PLAIN if args.plain else None)
            ex = res["explanation"]
            rec = {"case": cid, "repeat": rep, "source": ex["source"], "latency_s": ex.get("latency_s"),
                   "guard_passed": ex["source"] != "template" and "rejected_grok_text" not in ex,
                   "fell_back_to_template": ex["source"] == "template", "note": ex["note"],
                   "proposal_same_as_template_run": res["decision"] == base["decision"],
                   "checks": ex.get("checks"), "text": ex["text"]}
            records.append(rec)
            print(f"  {cid:16} #{rep}  {rec['source']:18} {rec['latency_s']}s  guard={'pass' if rec['guard_passed'] else 'FAIL'}", flush=True)
    live = [r for r in records if r["checks"]]
    lats = sorted(r["latency_s"] for r in records if r["latency_s"])
    flagged = sum(r["checks"]["findings_flagged"] for r in live)
    cov = sum(r["checks"]["findings_with_evidence_in_text"] for r in live)
    out = {"run_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "mode": args.explain,
           "model": os.environ.get("XAI_MODEL", DEFAULT_MODEL), "reasoning_effort": os.environ.get("XAI_REASONING_EFFORT", DEFAULT_EFFORT),
           "instructions": "plain" if args.plain else "specialist", "cases": ids, "repeats": args.repeats, "calls": len(records),
           "guard_passed": sum(r["guard_passed"] for r in records), "fell_back_to_template": sum(r["fell_back_to_template"] for r in records),
           "latency_s": {"min": lats[0], "median": statistics.median(lats), "max": lats[-1]} if lats else None,
           "findings_flagged": flagged, "findings_with_evidence_in_text": cov,
           "no_recommendation_wording": sum(r["checks"]["no_recommendation_wording"] for r in live),
           "proposal_unchanged_vs_template_run": sum(r["proposal_same_as_template_run"] for r in records),
           "mean_words": round(statistics.mean(r["checks"]["words"] for r in live), 1) if live else None,
           "records": records}
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(out, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"\n  {out['guard_passed']}/{out['calls']} guard passed · latency {out['latency_s']} · "
          f"evidence in text {cov}/{flagged} · proposals unchanged {out['proposal_unchanged_vs_template_run']}/{out['calls']}")
    print(f"  wrote {args.out}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="s42demo", description="Stronghold42 synthetic documentary-credit demo")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="list synthetic cases")
    r = sub.add_parser("run", help="run one case (or 'all')")
    r.add_argument("case_id")
    r.add_argument("--explain", choices=["auto", "template", "grok", "mock"], default="auto",
                   help="auto: Grok if XAI_API_KEY is set, else template. mock: Grok code path vs a local stub (no key)")
    r.add_argument("--officer", choices=["scripted", "prompt", "none"], default="scripted")
    r.add_argument("--runs-dir", default="runs")
    r.add_argument("--color", choices=["auto", "always", "never"], default="auto")
    e = sub.add_parser("eval", help="run every case N times and write measured metrics")
    e.add_argument("--explain", choices=["grok", "mock"], default="grok")
    e.add_argument("--repeats", type=int, default=3)
    e.add_argument("--plain", action="store_true", help="use the plain-English instructions the hosted page uses")
    e.add_argument("--out", default="docs/eval.json")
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
    if a.cmd == "eval":
        return _eval(a, Style(False))
    st = Style(a.color == "always" or (a.color == "auto" and not os.environ.get("NO_COLOR")
                                       and (bool(os.environ.get("FORCE_COLOR")) or sys.stdout.isatty())))
    ids = [c["case_id"] for c in pipeline.list_cases()] if a.case_id == "all" else [a.case_id]
    for cid in ids:
        path = Path(a.runs_dir) / f"{cid}.ledger.jsonl"
        try:
            res = pipeline.run_case(pipeline.load_case(cid), path, a.explain, a.officer, on=_on_factory(st))
        except GrokError as ex:
            print(f"error: {ex}", file=sys.stderr)
            return 2
        if not res["officer"]:
            print("  " + st("2", "No officer decision recorded (the system does not decide)."))
        ok, msg = verify(path)
        print("\n  " + st("32" if ok else "1;31", "✓ " if ok else "✗ ") + st("2", f"{msg}  ·  {path}"))
    return 0
