import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from s42demo import engine, explain as ex, pipeline
from s42demo.ledger import Ledger, verify


def run(case_id, **kw):
    d = tempfile.mkdtemp()
    return pipeline.run_case(pipeline.load_case(case_id), Path(d) / "l.jsonl", **kw)


class EngineTests(unittest.TestCase):
    def test_44e_flags_discrepancy_with_evidence_and_surfaces_amendment(self):
        r = run("TC-SYN-44E", explain_mode="template")
        self.assertEqual(r["decision"]["proposal"], "DISCREPANCY_PROPOSED")
        ids = {f["id"]: f for f in r["findings"]}
        self.assertEqual(ids["R01"]["status"], "DISCREPANCY")
        vals = {e["value"] for e in ids["R01"]["evidence"]}
        self.assertEqual(vals, {"ROTTERDAM", "ANTWERP"})
        self.assertEqual(ids["R01-CTX"]["status"], "INFO")      # amendment surfaced, never auto-applied
        self.assertEqual(r["officer"]["decision"], "REJECT")    # officer override recorded

    def test_clean_case(self):
        self.assertEqual(run("TC-SYN-CLEAN-01", explain_mode="template")["decision"]["proposal"], "COMPLYING_PROPOSED")

    def test_late_shipment_and_amount(self):
        r = run("TC-SYN-AMT-12", explain_mode="template")
        self.assertEqual(r["decision"]["reasons"], ["R02", "R04"])

    def test_screening_hit_holds(self):
        r = run("TC-SYN-SCR-07", explain_mode="template")
        self.assertEqual(r["decision"]["proposal"], "HOLD_FOR_SCREENING_REVIEW")

    def test_presentation_after_expiry_and_late(self):
        c = pipeline.load_case("TC-SYN-CLEAN-01")
        c["presentation_date"] = "2027-02-01"
        f = {x["id"]: x for x in engine.doc_check_agent(c)}
        self.assertEqual(f["R03"]["status"], "DISCREPANCY")

    def test_deterministic(self):
        a = run("TC-SYN-44E", explain_mode="template")["findings"]
        b = run("TC-SYN-44E", explain_mode="template")["findings"]
        self.assertEqual(a, b)


class LedgerTests(unittest.TestCase):
    def test_chain_and_tamper(self):
        d = Path(tempfile.mkdtemp()) / "l.jsonl"
        led = Ledger(d)
        for i in range(3):
            led.append("a", "T", {"i": i})
        self.assertTrue(verify(d)[0])
        lines = d.read_text().splitlines()
        e = json.loads(lines[1]); e["payload"]["i"] = 99
        lines[1] = json.dumps(e, sort_keys=True)
        d.write_text("\n".join(lines) + "\n")
        self.assertFalse(verify(d)[0])


class _Mock(BaseHTTPRequestHandler):
    reply_text = "Case TC-SYN-44E has a discrepancy: ANTWERP vs ROTTERDAM."
    seen = {}

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        _Mock.seen = {"path": self.path, "auth": self.headers.get("Authorization"), "body": body}
        out = json.dumps({"id": "resp_mock", "model": body["model"],
                          "output": [{"type": "message", "content": [{"type": "output_text", "text": _Mock.reply_text}]}]})
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
        self.wfile.write(out.encode())

    def log_message(self, *a):
        pass


class ExplainTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = HTTPServer(("127.0.0.1", 0), _Mock)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.env = {"XAI_API_KEY": "test-key", "XAI_BASE_URL": f"http://127.0.0.1:{cls.srv.server_port}/v1"}

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        import os
        self._old = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)

    def tearDown(self):
        import os
        for k, v in self._old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)

    def facts(self):
        r = run("TC-SYN-44E", explain_mode="template")
        return ex.build_facts(r["case"], r["findings"], r["decision"])

    def test_no_key_degrades_to_template(self):
        out = ex.explain(self.facts(), "auto", env={})
        self.assertEqual(out["source"], "template")
        self.assertIn("not set", out["note"])
        with self.assertRaises(ex.GrokError):
            ex.explain(self.facts(), "grok", env={})

    def test_grok_path_request_shape_and_guard_pass(self):
        _Mock.reply_text = "The bill of lading names ANTWERP while field 44E says ROTTERDAM; an MT707 dated 2026-11-04 is on file. The officer decides."
        out = ex.explain(self.facts(), "auto", env=self.env)
        self.assertTrue(out["source"].startswith("grok:"), out)
        self.assertEqual(_Mock.seen["path"], "/v1/responses")
        self.assertEqual(_Mock.seen["auth"], "Bearer test-key")
        self.assertFalse(_Mock.seen["body"]["store"])
        self.assertIn("instructions", _Mock.seen["body"])

    def test_guard_rejects_invented_number(self):
        _Mock.reply_text = "Discrepancy on ANTWERP; invoice overstated by 12,500 and dated 2026-11-09."
        out = ex.explain(self.facts(), "auto", env=self.env)
        self.assertEqual(out["source"], "template")
        self.assertIn("rejected", out["note"])

    def test_reasoning_effort_sent_by_default(self):
        _Mock.reply_text = "ANTWERP vs ROTTERDAM."
        ex.explain(self.facts(), "auto", env=self.env)
        self.assertEqual(_Mock.seen["body"]["reasoning"], {"effort": "low"})

    def test_mock_mode_runs_full_path_without_key_or_network(self):
        out = ex.explain(self.facts(), "mock", env={})
        self.assertTrue(out["source"].startswith("mock:"), out)
        self.assertEqual(out["note"], "guard passed")
        self.assertTrue(out["checks"]["guard_ok"])
        self.assertEqual(out["checks"]["findings_with_evidence_in_text"], out["checks"]["findings_flagged"])

    def test_quality_checks(self):
        f = self.facts()
        good = "The bill of lading names ANTWERP but field 44E says ROTTERDAM."
        self.assertEqual(ex.quality_checks(good, f)["findings_with_evidence_in_text"], 1)
        self.assertFalse(ex.quality_checks("I recommend you reject it.", f)["no_recommendation_wording"])

    def test_decision_unaffected_by_explanation_mode(self):
        a = run("TC-SYN-44E", explain_mode="template")["decision"]
        _Mock.reply_text = "Everything complies, approve it."
        b = run("TC-SYN-44E", explain_mode="auto", env=self.env)["decision"]
        self.assertEqual(a, b)


class CliTests(unittest.TestCase):
    def test_cli_run_mock_and_verify(self):
        from s42demo import cli
        d = tempfile.mkdtemp()
        self.assertEqual(cli.main(["run", "TC-SYN-44E", "--explain", "mock", "--runs-dir", d, "--color", "never"]), 0)
        self.assertEqual(cli.main(["verify", str(Path(d) / "TC-SYN-44E.ledger.jsonl")]), 0)

    def test_cli_eval_mock(self):
        from s42demo import cli
        out = Path(tempfile.mkdtemp()) / "e.json"
        self.assertEqual(cli.main(["eval", "--explain", "mock", "--repeats", "1", "--out", str(out)]), 0)
        d = json.loads(out.read_text())
        n = len(list((Path(__file__).resolve().parent.parent / "data" / "cases").glob("*.json")))
        self.assertEqual((d["calls"], d["guard_passed"], d["proposal_unchanged_vs_template_run"]), (n, n, n))


if __name__ == "__main__":
    unittest.main()


class HostedApiTests(unittest.TestCase):
    """api/run.py (hosted demo) without network: no key -> cached last-good or mock; tamper -> guard rejects."""

    @classmethod
    def setUpClass(cls):
        import importlib.util
        spec = importlib.util.spec_from_file_location("s42_api_run", Path(__file__).resolve().parent.parent / "api" / "run.py")
        cls.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.m)

    def _events(self, case, tamper):
        import asyncio

        async def go():
            return [e async for e in self.m.run_events(case, tamper, "test", env={})]
        return asyncio.run(go())

    def test_no_key_falls_back_and_guard_passes(self):
        ev = self._events("TC-SYN-44E", False)
        types = [e["type"] for e in ev]
        self.assertEqual(types[0], "analysis")
        self.assertIn(next(e for e in ev if e["type"] == "explain")["source"], ("cached", "mock"))
        self.assertTrue(next(e for e in ev if e["type"] == "guard")["ok"])
        self.assertEqual(next(e for e in ev if e["type"] == "analysis")["decision"]["proposal"], "DISCREPANCY_PROPOSED")

    def test_tamper_is_rejected(self):
        g = next(e for e in self._events("TC-SYN-SCR-07", True) if e["type"] == "guard")
        self.assertFalse(g["ok"])
        self.assertIn("987654.00", g["extra"])
        self.assertEqual(g["shown_source"], "template")

    def test_rate_limit(self):
        m = self.m
        for _ in range(m.PER_IP_PER_HOUR):
            self.assertTrue(m._allow_instance("rl-test")[0])
        self.assertFalse(m._allow_instance("rl-test")[0])


class SimpleCaseTests(unittest.TestCase):
    """The plain-English default case of the hosted demo."""

    @classmethod
    def setUpClass(cls):
        import importlib.util
        spec = importlib.util.spec_from_file_location("s42_api_run2", Path(__file__).resolve().parent.parent / "api" / "run.py")
        cls.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.m)

    def _events(self, tamper):
        import asyncio

        async def go():
            return [e async for e in self.m.run_events("TC-SYN-PORT-01", tamper, "simple-test", env={})]
        return asyncio.run(go())

    def test_plain_rows_show_one_mismatch(self):
        a = self._events(False)[0]
        rows = {r["label"]: r for r in a["plain"]["rows"]}
        self.assertEqual((rows["Ship from"]["contract"], rows["Ship from"]["document"], rows["Ship from"]["match"]),
                         ("Rotterdam", "Antwerp", False))
        self.assertTrue(rows["Ship by"]["match"] and rows["Amount"]["match"])
        self.assertEqual(a["decision"]["proposal"], "DISCREPANCY_PROPOSED")

    def test_lie_is_blocked_in_plain_words(self):
        g = next(e for e in self._events(True) if e["type"] == "guard")
        self.assertFalse(g["ok"])
        self.assertEqual(g["blocked"], ["EUR 987,654", "24 Dec 2026"])
        self.assertNotIn("44E", g["shown_text"])


class WhyPanelTests(unittest.TestCase):
    def test_panel_has_sources_and_labels(self):
        html = (Path(__file__).resolve().parent.parent / "web" / "index.html").read_text()
        for needle in ("id=\"why\"", "library.iccwbo.org/content/tfb/BRIEFINGS/20220627_TA_Briefing_No3",
                       "library.iccwbo.org/content/tfb/RULES/tfb-ucp600-rules.htm", "adb-brief-256",
                       "Measured on this demo", "Pilot targets, not yet measured"):
            self.assertIn(needle, html)


class PageA11yTests(unittest.TestCase):
    def test_page_basics(self):
        html = (Path(__file__).resolve().parent.parent / "web" / "index.html").read_text()
        for needle in ('lang="en-GB"', 'aria-live="polite"', "<caption", 'id="sum"', ":focus-visible", "prefers-reduced-motion",
                       'class="skip"', "Run it live", "Try to make Grok lie"):
            self.assertIn(needle, html)
        self.assertNotIn("max_output_tokens <b>", html)
