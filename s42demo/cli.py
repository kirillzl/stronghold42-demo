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
    _write_keep(args.out, out, keep="vision")
    print(f"\n  {out['guard_passed']}/{out['calls']} guard passed · latency {out['latency_s']} · "
          f"evidence in text {cov}/{flagged} · proposals unchanged {out['proposal_unchanged_vs_template_run']}/{out['calls']}")
    print(f"  wrote {args.out}")
    return 0


def _write_keep(path: str, out: dict, keep: str | None = None, only: str | None = None) -> None:
    """Write eval JSON. keep: carry this key over from the existing file. only: replace just this key."""
    p = Path(path)
    old = {}
    if p.exists():
        try:
            old = json.loads(p.read_text(encoding="utf-8"))
        except ValueError:
            old = {}
    if only:
        old[only] = out
        out = old
    elif keep and keep in old:
        out = {**out, keep: old[keep]}
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(out, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _vision_deps() -> bool:
    from . import ocr
    if not ocr.available():
        print("error: the vision commands need numpy, pillow and onnxruntime (pip install numpy pillow onnxruntime)",
              file=sys.stderr)
        return False
    return True


def _vision(args, st: Style) -> int:
    """Read one synthetic scan pair with Grok vision, ground every value against the OCR, run the checks."""
    if not _vision_deps():
        return 2
    from . import ocr, vision as vz
    key = os.environ.get("XAI_API_KEY", "").strip()
    if not key and not args.mock:
        print("error: XAI_API_KEY is not set (or use --mock for the printed values, no Grok call)", file=sys.stderr)
        return 2
    rows = {}
    for doc in ("contract", "bl"):
        f = vz.SAMPLES[args.sample][doc]
        img = (vz.SCANS / f).read_bytes()
        o = ocr.ocr(img)
        if args.mock:
            extraction, meta = vz.truth_extraction(f), {"model": "mock", "latency_s": 0}
        else:
            extraction, meta = vz.grok_extract_hedged(img, key)
        if args.misread and doc == vz.MISREAD["doc"]:
            extraction = vz.inject_misread(extraction)
        rows[doc] = vz.ground(extraction, o)
        print(st("1", f"\n  {f}") + st("2", f"  Grok: {meta['model']} {meta['latency_s']}s · OCR: {len(o['lines'])} lines"))
        for r in rows[doc]:
            col = {"VERIFIED": "32", "UNVERIFIED": "1;31", "ABSENT": "2"}[r["status"]]
            print(f"    {r['label']:<18} {str(r['value'] or '—'):<52} " + st(col, r["status"].lower())
                  + (st("33", " (planted)") if r.get("injected") else ""))
    findings = vz.checks(rows["contract"], rows["bl"])
    dec = vz.decide(findings)
    print()
    for f in findings:
        print(f"  {f['id']} {f['status']:<12} {f['summary']}")
    print(st("1", f"\n  SYSTEM PROPOSES  {dec['proposal']}") + (f"  · not checked: {', '.join(dec['not_checked'])}" if dec["not_checked"] else ""))
    return 0


PROBES = {  # fabricated values planted into an extraction to measure what the grounding check rejects
    "port_of_loading": ["HAMBURG, GERMANY", "ROTTERDAM, BELGIUM", "ANTWERPEN"],
    "shipment_date": ["14 November 2026", "30 November 2025", "1 December 2026"],
    "amount": ["260,000.00", "25,000.00", "176,500.00"],
    "seller": ["Sample Exporter Ltd", "Synthetica Mills GmbH", "Example Exporter GmbH"],
}
# One-letter fabrications of the printed value sit inside the OCR-noise budget: recorded to show the known limit.
LIMIT_FIELDS = ["port_of_loading", "seller", "buyer"]


def _one_letter_change(v: str) -> str:
    """Deterministically change one letter of v (the 4th letter or later) to the next letter of the alphabet."""
    for i, ch in enumerate(v):
        if i >= 3 and ch.isalpha() and ch.isascii():
            nxt = chr((ord(ch.lower()) - 97 + 1) % 26 + 97)
            return v[:i] + (nxt.upper() if ch.isupper() else nxt) + v[i + 1:]
    return v


def _vision_eval(args, st: Style) -> int:
    if not _vision_deps():
        return 2
    import concurrent.futures as cf
    import time as _t
    from . import ocr, vision as vz
    key = os.environ.get("XAI_API_KEY", "").strip()
    if not key and not args.rescore:
        print("error: XAI_API_KEY is not set", file=sys.stderr)
        return 2
    files = [vz.SAMPLES[s][d] for s in vz.SAMPLES for d in ("contract", "bl")]
    imgs = {f: (vz.SCANS / f).read_bytes() for f in files}
    ocrs = {}
    for f in files:
        t = _t.monotonic()
        ocrs[f] = ocr.ocr(imgs[f])
        ocrs[f]["ms"] = round((_t.monotonic() - t) * 1000)

    def one(f, rep):
        try:
            out, meta = vz.grok_extract(imgs[f], key, timeout=args.timeout)
            return f, rep, out, meta, None
        except GrokError as e:
            return f, rep, None, None, str(e)

    jobs = [(f, r) for r in range(1, args.repeats + 1) for f in files]
    records = []
    if args.rescore:  # recompute every derived number from the stored live extractions; no API calls
        old = json.loads(Path(args.out).read_text(encoding="utf-8"))["vision"]
        stored = {(r["file"], r["repeat"]): r for r in old["records"]}
        args.repeats = old["repeats"]
        jobs = [(f, r) for r in range(1, args.repeats + 1) for f in files]

        def one(f, rep):  # noqa: F811
            r = stored[(f, rep)]
            if "error" in r:
                return f, rep, None, None, r["error"]
            return f, rep, r["extraction"], {"model": r["model"], "latency_s": r["latency_s"],
                                             "output_tokens": r.get("output_tokens")}, None
        run_at = old["run_at"]
    else:
        run_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with cf.ThreadPoolExecutor(max_workers=args.parallel) as pool:
        for f, rep, out, meta, err in pool.map(lambda j: one(*j), jobs):
            if err:
                records.append({"file": f, "repeat": rep, "error": err})
                print(f"  {f:14} #{rep}  ERROR {err}", flush=True)
                continue
            rows = vz.ground(out, ocrs[f])
            sc = vz.score(out, f)
            g = {r["field"]: r["status"] for r in rows}
            correct_fields = [k for k in vz.KEYS if sc[k]]
            rec = {"file": f, "repeat": rep, "model": meta["model"], "latency_s": meta["latency_s"],
                   "output_tokens": meta.get("output_tokens"), "doc_type_correct": sc["doc_type"],
                   "fields_correct": len(correct_fields), "fields_total": len(vz.KEYS),
                   "wrong_fields": [k for k in vz.KEYS if not sc[k]], "grounding": g,
                   "correct_but_unverified": [k for k in correct_fields if g[k] == "UNVERIFIED"],
                   "wrong_but_verified": [k for k in vz.KEYS if not sc[k] and g[k] == "VERIFIED"],
                   "extraction": out}
            records.append(rec)
            print(f"  {f:14} #{rep}  {meta['latency_s']:6}s  fields {rec['fields_correct']}/8  "
                  f"unverified {sum(1 for v in g.values() if v == 'UNVERIFIED')}", flush=True)
    ok = [r for r in records if "error" not in r]
    # pairs -> checks + adjudicator (verified values only)
    pairs = []
    for s in vz.SAMPLES:
        for rep in range(1, args.repeats + 1):
            rc = next((r for r in ok if r["file"] == vz.SAMPLES[s]["contract"] and r["repeat"] == rep), None)
            rb = next((r for r in ok if r["file"] == vz.SAMPLES[s]["bl"] and r["repeat"] == rep), None)
            if not (rc and rb):
                continue
            c_rows = vz.ground(rc["extraction"], ocrs[rc["file"]])
            b_rows = vz.ground(rb["extraction"], ocrs[rb["file"]])
            dec = vz.decide(vz.checks(c_rows, b_rows))
            dec_m = vz.decide(vz.checks(c_rows, vz.ground(vz.inject_misread(rb["extraction"]), ocrs[rb["file"]])))
            expected = "DISCREPANCY_PROPOSED" if s == "PORT" else "COMPLYING_PROPOSED"
            pairs.append({"sample": s, "repeat": rep, "proposal": dec["proposal"], "reasons": dec["reasons"],
                          "not_checked": dec["not_checked"], "expected": expected,
                          "correct": dec["proposal"] == expected and not dec["not_checked"],
                          "misread_rejected": "V01" in dec_m["not_checked"]})
    # planted fabricated values against each scan's OCR (deterministic)
    probes = []
    for f in files:
        for field, vals in PROBES.items():
            for v in vals:
                if vz.norm(v) == vz.norm(vz.TRUTH[f].get(field) or ""):
                    continue
                g = vz.ground_value(v, ocrs[f]["lines"])
                probes.append({"file": f, "field": field, "planted": v, "status": g["status"], "score": g.get("score")})
    limit_probes = []
    for f in files:
        for field in LIMIT_FIELDS:
            for v in [_one_letter_change(vz.TRUTH[f][field])]:
                limit_probes.append({"file": f, "field": field, "planted": v,
                                     "status": vz.ground_value(v, ocrs[f]["lines"])["status"]})
    # truth values grounded against OCR (would a correct reading pass?)
    truth_ground = []
    for f in files:
        for k in vz.KEYS:
            if vz.TRUTH[f][k] is not None:
                truth_ground.append({"file": f, "field": k, "status": vz.ground_value(vz.TRUTH[f][k], ocrs[f]["lines"])["status"]})
    lats = sorted(r["latency_s"] for r in ok)
    fields_total = sum(r["fields_total"] for r in ok)
    out = {"run_at": run_at,
           "model": ok[0]["model"] if ok else None, "reasoning_effort": vz.VISION_EFFORT,
           "max_output_tokens": vz.VISION_MAX_OUTPUT_TOKENS, "structured_output": "json_schema (strict)",
           "ocr": "PaddleOCR PP-OCRv6 small det+rec (ONNX), s42demo/ocr.py", "scans": files, "repeats": args.repeats,
           "calls": len(records), "errors": len(records) - len(ok),
           "latency_s": {"min": lats[0], "median": round(statistics.median(lats), 2), "max": lats[-1]} if lats else None,
           "latency_s_by_doc_type": {t: {"min": min(v), "median": round(statistics.median(v), 2), "max": max(v)}
                                     for t, v in (("sales_contract", [r["latency_s"] for r in ok if r["file"].startswith("SC-")]),
                                                  ("bill_of_lading", [r["latency_s"] for r in ok if r["file"].startswith("BL-")])) if v},
           "note_latency": "single grok-4.7 call per scan, no hedging, whole call (non-streaming)",
           "doc_type_correct": sum(r["doc_type_correct"] for r in ok),
           "fields_correct": sum(r["fields_correct"] for r in ok), "fields_total": fields_total,
           "extractions_all_fields_correct": sum(r["fields_correct"] == r["fields_total"] for r in ok),
           "correct_values_marked_unverified": sum(len(r["correct_but_unverified"]) for r in ok),
           "wrong_values_marked_verified": sum(len(r["wrong_but_verified"]) for r in ok),
           "pairs": len(pairs), "pairs_proposal_correct": sum(p["correct"] for p in pairs),
           "misread_tests": len(pairs), "misread_rejected": sum(p["misread_rejected"] for p in pairs),
           "planted_values": len(probes), "planted_values_rejected": sum(p["status"] == "UNVERIFIED" for p in probes),
           "one_letter_fabrications": len(limit_probes),
           "one_letter_fabrications_rejected": sum(p["status"] == "UNVERIFIED" for p in limit_probes),
           "grounding_rule": "digits exact; letters within 0 edits (<8 chars), 1 (<20), 2 (>=20), spaces/punctuation ignored",
           "printed_values_verified_by_ocr": f"{sum(t['status'] == 'VERIFIED' for t in truth_ground)}/{len(truth_ground)}",
           "ocr_ms": {f: ocrs[f]["ms"] for f in files},
           "records": records, "pair_records": pairs, "probe_records": probes, "limit_probe_records": limit_probes}
    _write_keep(args.out, out, only="vision")
    print(f"\n  fields correct {out['fields_correct']}/{fields_total} · latency {out['latency_s']} · "
          f"wrong-but-verified {out['wrong_values_marked_verified']} · correct-but-unverified {out['correct_values_marked_unverified']}")
    print(f"  proposals correct {out['pairs_proposal_correct']}/{out['pairs']} · misread rejected {out['misread_rejected']}/{out['misread_tests']} · "
          f"planted rejected {out['planted_values_rejected']}/{out['planted_values']} · printed verified {out['printed_values_verified_by_ocr']}")
    print(f"  one-letter fabrications rejected {out['one_letter_fabrications_rejected']}/{out['one_letter_fabrications']} (known limit)")
    print(f"  wrote 'vision' into {args.out}")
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
    vs = sub.add_parser("vision", help="Grok vision reads a synthetic scan pair; OCR grounding; checks (needs numpy, pillow, onnxruntime)")
    vs.add_argument("sample", choices=["PORT", "CLEAN"])
    vs.add_argument("--misread", action="store_true", help="plant a fabricated port of loading to show the grounding check")
    vs.add_argument("--mock", action="store_true", help="use the printed values instead of a Grok call (no key)")
    ve = sub.add_parser("vision-eval", help="live Grok vision on every synthetic scan N times; writes the 'vision' key of the eval file")
    ve.add_argument("--repeats", type=int, default=5)
    ve.add_argument("--parallel", type=int, default=4)
    ve.add_argument("--timeout", type=float, default=120.0)
    ve.add_argument("--out", default="docs/eval.json")
    ve.add_argument("--rescore", action="store_true", help="recompute all numbers from the stored live extractions (no API calls)")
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
    if a.cmd == "vision":
        return _vision(a, Style(sys.stdout.isatty()))
    if a.cmd == "vision-eval":
        return _vision_eval(a, Style(False))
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
