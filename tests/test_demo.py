import json
import tempfile
import threading
import re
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
        html = (Path(__file__).resolve().parent.parent / "web" / "classic.html").read_text()
        for needle in ("id=\"why\"", "library.iccwbo.org/content/tfb/BRIEFINGS/20220627_TA_Briefing_No3",
                       "library.iccwbo.org/content/tfb/RULES/tfb-ucp600-rules.htm", "adb-brief-256",
                       "Measured on this demo", "Pilot targets, not yet measured"):
            self.assertIn(needle, html)


class PageA11yTests(unittest.TestCase):
    def test_page_basics(self):
        html = (Path(__file__).resolve().parent.parent / "web" / "classic.html").read_text()
        for needle in ('lang="en-GB"', 'aria-live="polite"', "<caption", 'id="sum"', ":focus-visible", "prefers-reduced-motion",
                       'class="skip"', "Run it live", "Try to make Grok lie"):
            self.assertIn(needle, html)
        self.assertNotIn("max_output_tokens <b>", html)


# ---------------------------------------------------------------- vision: grounding (pure Python, no extra deps)
from s42demo import ocr as ocr_mod, vision as vz  # noqa: E402

HAS_OCR = ocr_mod.available()


def _lines(*texts):
    return [{"text": t, "poly": [[0, 0], [1, 0], [1, 1], [0, 1]]} for t in texts]


class GroundingTests(unittest.TestCase):
    OCR = _lines("5. Port of Loading:", "ROTTERDAM, NETHERLANDS", "7. Latest shipment date:", "30 November 2026",
                 "USD 176,000.00", "Synthetica Millș B.V.", "500.MT Durum Wheat Semolina")

    def test_printed_values_verify_with_small_ocr_noise(self):
        for v in ("ROTTERDAM, NETHERLANDS", "30 November 2026", "176,000.00", "USD", "Synthetica Mills B.V.",
                  "500 MT Durum Wheat Semolina"):
            self.assertEqual(vz.ground_value(v, self.OCR)["status"], "VERIFIED", v)

    def test_fabricated_values_are_unverified(self):
        for v in ("HAMBURG, GERMANY", "14 November 2026", "30 November 2025", "176,500.00", "EUR", "Synthetica Mills GmbH",
                  "Synthetica Malls B.X."):
            self.assertEqual(vz.ground_value(v, self.OCR)["status"], "UNVERIFIED", v)

    def test_edit_budget(self):
        self.assertEqual([vz.allowed_edits(n) for n in (5, 8, 19, 20)], [0, 1, 1, 2])
        lines = _lines("Sample Exporter GmbH")
        self.assertEqual(vz.ground_value("Example Exporter GmbH", lines)["status"], "UNVERIFIED")
        self.assertEqual(vz.ground_value("Sample Exp0rter GmbH", lines)["status"], "UNVERIFIED")  # digit introduced
        self.assertEqual(vz.ground_value("Sanple Exporter GmbH", lines)["status"], "VERIFIED")    # known limit: 1 letter

    def test_absent_and_dates(self):
        self.assertEqual(vz.ground_value(None, self.OCR)["status"], "ABSENT")
        self.assertEqual(str(vz.parse_date("12 November 2026")), "2026-11-12")
        self.assertIsNone(vz.parse_date("31 February 2026"))

    def test_checks_use_verified_values_only(self):
        def rows(file, misread=False):
            ex = vz.truth_extraction(file)
            if misread:
                ex = vz.inject_misread(ex)
            lines = _lines(*[str(v) for k, v in vz.TRUTH[file].items() if k != "doc_type" and v])
            return vz.ground(ex, {"width": 1, "height": 1, "lines": lines})
        d = vz.decide(vz.checks(rows("SC-PORT.jpg"), rows("BL-PORT.jpg")))
        self.assertEqual((d["proposal"], d["reasons"], d["not_checked"]), ("DISCREPANCY_PROPOSED", ["V01"], []))
        d = vz.decide(vz.checks(rows("SC-CLEAN.jpg"), rows("BL-CLEAN.jpg")))
        self.assertEqual((d["proposal"], d["not_checked"]), ("COMPLYING_PROPOSED", []))
        f = vz.checks(rows("SC-CLEAN.jpg"), rows("BL-CLEAN.jpg", misread=True))
        v01 = next(x for x in f if x["id"] == "V01")
        self.assertEqual(v01["status"], "UNVERIFIED")      # planted Hamburg never reaches the comparison
        self.assertNotIn("HAMBURG", json.dumps(f))

    def test_schema_is_strict_and_has_no_boxes(self):
        props = vz.SCHEMA["properties"]["fields"]["properties"]
        self.assertEqual(set(props), set(vz.KEYS))
        self.assertEqual(props["port_of_loading"]["required"], ["value", "snippet"])

    def test_sniff_mime(self):
        self.assertEqual(vz.sniff_mime(b"\x89PNG\r\n\x1a\n...."), "image/png")
        self.assertEqual(vz.sniff_mime(b"\xff\xd8\xff\xe0"), "image/jpeg")
        self.assertIsNone(vz.sniff_mime(b"<svg></svg>"))


@unittest.skipUnless(HAS_OCR, "numpy, pillow and onnxruntime not installed")
class OcrTests(unittest.TestCase):
    """The independent OCR pass on the real synthetic scans."""

    @classmethod
    def setUpClass(cls):
        cls.o = {f: ocr_mod.ocr((vz.SCANS / f).read_bytes()) for f in vz.TRUTH}

    def test_every_printed_value_is_verified(self):
        for f, t in vz.TRUTH.items():
            for k in vz.KEYS:
                if t[k] is not None:
                    self.assertEqual(vz.ground_value(t[k], self.o[f]["lines"])["status"], "VERIFIED", f"{f} {k}")

    def test_hamburg_is_not_on_any_scan(self):
        for f in vz.TRUTH:
            self.assertEqual(vz.ground_value("HAMBURG, GERMANY", self.o[f]["lines"])["status"], "UNVERIFIED")

    def test_skew_detected(self):
        self.assertGreater(abs(self.o["SC-PORT.jpg"]["skew_deg"]), 0.3)


@unittest.skipUnless(HAS_OCR, "numpy, pillow and onnxruntime not installed")
class HostedVisionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import importlib.util
        spec = importlib.util.spec_from_file_location("s42_api_run_v", Path(__file__).resolve().parent.parent / "api" / "run.py")
        cls.m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.m)

    def _events(self, sample, misread, trick=False):
        import asyncio

        async def go():
            return [e async for e in self.m.vision_events(sample, misread, "test", env={}, trick=trick)]
        return asyncio.run(go())

    def test_trick_fakes_are_all_rejected(self):
        ev = self._events("PORT", False, trick=True)
        self.assertEqual(len([e for e in ev if e["type"] == "v_misread"]), 2)
        rows = {e["doc"]: {r["field"]: r for r in e["rows"]} for e in ev if e["type"] == "v_ground"}
        self.assertEqual((rows["bl"]["port_of_loading"]["status"], rows["bl"]["port_of_loading"]["injected"]), ("UNVERIFIED", True))
        self.assertEqual((rows["contract"]["amount"]["value"], rows["contract"]["amount"]["status"]), ("987,654.00", "UNVERIFIED"))
        self.assertEqual(rows["contract"]["port_of_loading"]["status"], "VERIFIED")
        self.assertIn("V01", next(e for e in ev if e["type"] == "v_analysis")["decision"]["not_checked"])
        self.assertTrue(any(e["type"] == "tamper" for e in ev))
        g = next(e for e in ev if e["type"] == "guard")
        self.assertFalse(g["ok"])
        self.assertNotIn("987,654", g["shown_text"])

    def test_no_key_uses_cached_reading_still_grounded(self):
        ev = self._events("PORT", False)
        self.assertEqual(next(e for e in ev if e["type"] == "v_mode")["source"], "cached")
        a = next(e for e in ev if e["type"] == "v_analysis")
        self.assertEqual(a["decision"]["proposal"], "DISCREPANCY_PROPOSED")
        self.assertTrue(next(e for e in ev if e["type"] == "guard")["ok"])
        self.assertEqual(ev[-1]["type"], "done")

    def test_misread_is_rejected(self):
        ev = self._events("CLEAN", True)
        bl = next(e for e in ev if e["type"] == "v_ground" and e["doc"] == "bl")
        pol = next(r for r in bl["rows"] if r["field"] == "port_of_loading")
        self.assertEqual((pol["value"], pol["status"], pol["injected"]), ("HAMBURG, GERMANY", "UNVERIFIED", True))
        self.assertIn("V01", next(e for e in ev if e["type"] == "v_analysis")["decision"]["not_checked"])

    def test_upload_validation(self):
        with self.assertRaises(ValueError):
            self.m._prepare_upload(b"<svg onload=alert(1)></svg>")
        with self.assertRaises(ValueError):
            self.m._prepare_upload(b"\x89PNG\r\n\x1a\nnot really a png")
        out = self.m._prepare_upload((vz.SCANS / "BL-PORT.jpg").read_bytes())
        self.assertTrue(out.startswith(b"\xff\xd8"))

    def test_upload_without_key_is_refused_politely(self):
        import asyncio

        async def go():
            return [e async for e in self.m.vision_events(None, False, "test", env={}, upload=b"x")]
        ev = asyncio.run(go())
        self.assertEqual([e["type"] for e in ev], ["v_start", "v_error", "done"])

    def test_upload_size_and_type_limits(self):
        import asyncio
        sent = []

        async def send(m):
            sent.append(m)

        def call(ctype, size):
            sent.clear()
            body = b"\xff\xd8\xff" + b"0" * size

            async def receive():
                return {"type": "http.request", "body": body, "more_body": False}
            scope = {"type": "http", "method": "POST", "query_string": b"vision=upload",
                     "headers": [(b"content-type", ctype.encode()), (b"content-length", str(len(body)).encode())]}
            asyncio.run(self.m.app(scope, receive, send))
            return sent[0]["status"]
        self.assertEqual(call("image/svg+xml", 10), 415)
        self.assertEqual(call("image/jpeg", 4 * 1024 * 1024 + 10), 413)
        self.assertEqual(call("image/jpeg", 10), 400)   # not decodable


class SimplePageTests(unittest.TestCase):
    """The front page is for non-specialists: one story, one main button, technical detail behind one expander."""
    html = (Path(__file__).resolve().parent.parent / "web" / "index.html").read_text(encoding="utf-8")

    def test_works_under_a_base_path(self):
        """The page is served at / and at https://stronghold42.com/grok-demo/, so no root-absolute URLs."""
        import re
        for name in ("index.html", "classic.html"):
            h = (Path(__file__).resolve().parent.parent / "web" / name).read_text(encoding="utf-8")
            h = re.sub(r"data:[a-z/+-]+;base64,[A-Za-z0-9+/=]+", "data:", h)
            self.assertFalse(re.findall(r"""(?:src|href|action)=["']/(?!/)""", h), name)
            self.assertFalse(re.findall(r"""(?:fetch\(|url\()\s*[`"']?/(?!/)""", h), name)
            self.assertFalse(re.findall(r"""["'`]/(?:api|scans)/""", h), name)
        self.assertIn('<link rel="canonical" href="https://stronghold42.com/grok-demo/">', self.html)
        self.assertIn('content="https://stronghold42.com/grok-demo/og.png"', self.html)
        self.assertIn('href="https://stronghold42.com/"', self.html)  # link back to the main site

    def test_story_and_buttons(self):
        for needle in ("EUR 250,000", "Watch Grok read the documents", "Try to trick the AI", "You decide",
                       "If nobody decides, the payment stays on hold", "How it works (for engineers)", 'href="classic.html"',
                       "&trick=1", 'aria-live="polite"', "prefers-reduced-motion", 'lang="en-GB"'):
            self.assertIn(needle, self.html)

    def test_three_sourced_numbers(self):
        for needle in ("65–80%", "US$80–100", "$2.5 trillion", "20220627_TA_Briefing_No3", "trade-finance-service-fees",
                       "adb-brief-256"):
            self.assertIn(needle, self.html)

    def test_jargon_only_inside_engineers_section(self):
        head, eng = self.html.split('<details class="eng"', 1)
        visible = re.sub(r"<script.*?</script>|<style.*?</style>|<[^>]+>", " ", head + eng.split("</details>", 1)[1], flags=re.S)
        for word in ("OCR", "ledger", "hash", "letter of credit", "discrepanc", "port of loading", "consignee", "LLM",
                     "UCP", "JSON", "guard", "TRL", "latency", "adjudicat"):
            self.assertNotIn(word.lower(), visible.lower(), word)


class VisionPageTests(unittest.TestCase):
    def test_vision_section(self):
        html = (Path(__file__).resolve().parent.parent / "web" / "classic.html").read_text(encoding="utf-8")
        for needle in ('id="vision"', 'id="vrun"', 'id="vmis"', 'accept="image/png,image/jpeg,image/webp"',
                       "never stored or logged", "scans/SC-PORT.jpg"):
            self.assertIn(needle, html)
        for f in vz.TRUTH:
            self.assertTrue((vz.SCANS / f).exists())
