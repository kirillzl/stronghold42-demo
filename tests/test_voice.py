import asyncio
import hashlib
import importlib.util
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from s42demo import voice as voice_mod
from s42demo.brief import grounded_ok, keyterms_for, render_brief
from s42demo.ledger import GENESIS, Ledger, chain_entry, entry_hash, verify, verify_link

ROOT = Path(__file__).resolve().parent.parent
PORT_FINDINGS = [
    {"id": "V01", "status": "DISCREPANCY", "title": "Port of loading",
     "summary": "Port of loading: the contract says ROTTERDAM, NETHERLANDS, the shipping document says ANTWERP, BELGIUM.",
     "evidence": [{"doc": "contract", "field": "port of loading", "value": "ROTTERDAM, NETHERLANDS"},
                  {"doc": "shipping document", "field": "port of loading", "value": "ANTWERP, BELGIUM"}]},
    {"id": "V02", "status": "OK", "title": "Shipment date",
     "summary": "Shipped on 12 November 2026, on or before the latest shipment date 30 November 2026.",
     "evidence": [{"doc": "contract", "field": "shipment date", "value": "30 November 2026"},
                  {"doc": "shipping document", "field": "shipment date", "value": "12 November 2026"}]},
]
CLEAN_FINDINGS = [
    {"id": "V01", "status": "OK", "title": "Port of loading",
     "summary": "Port of loading matches: ROTTERDAM, NETHERLANDS.",
     "evidence": [{"doc": "contract", "field": "port of loading", "value": "ROTTERDAM, NETHERLANDS"},
                  {"doc": "shipping document", "field": "port of loading", "value": "ROTTERDAM, NETHERLANDS"}]},
]
UPLOAD_FINDINGS = []


def load_run():
    spec = importlib.util.spec_from_file_location("s42_api_run_voice", ROOT / "api" / "run.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class BriefTextTests(unittest.TestCase):
    def test_port_brief_uses_only_grounded_values(self):
        payload = {"case_id": "SCAN-PORT", "verdict": "DISCREPANCY_PROPOSED",
                   "findings": PORT_FINDINGS, "exposure": "EUR 250,000"}
        text = render_brief(payload)
        self.assertIn("SCAN-PORT", text)
        self.assertIn("Rotterdam", text)
        self.assertIn("Antwerp", text)
        self.assertIn("EUR 250,000", text)
        self.assertIn("A person decides", text)
        self.assertTrue(grounded_ok(text, payload)[0], text)
        self.assertNotIn("987,654", text)
        self.assertNotIn("HAMBURG", text)

    def test_clean_and_upload_briefs(self):
        clean = render_brief({"case_id": "SCAN-CLEAN", "verdict": "COMPLYING_PROPOSED",
                              "findings": CLEAN_FINDINGS, "exposure": "USD 176,000"})
        self.assertIn("Every check that ran matches", clean)
        self.assertIn("USD 176,000", clean)
        self.assertNotIn("Antwerp", clean)
        upload = render_brief({"case_id": "SCAN-UPLOAD", "verdict": "COMPLYING_PROPOSED",
                               "findings": UPLOAD_FINDINGS})
        self.assertIn("SCAN-UPLOAD", upload)
        self.assertNotIn("250,000", upload)
        self.assertNotIn("176,000", upload)

    def test_invented_exposure_is_rejected(self):
        with self.assertRaises(ValueError):
            render_brief({"case_id": "SCAN-UPLOAD", "verdict": "DISCREPANCY_PROPOSED",
                          "findings": [], "exposure": "EUR 987,654"})

    def test_keyterms_respect_scribe_limits(self):
        terms = keyterms_for({"case_id": "SCAN-PORT", "findings": PORT_FINDINGS})
        self.assertTrue(terms)
        for t in terms:
            self.assertLessEqual(len(t), 50)
            self.assertLessEqual(len(t.split()), 5)
            self.assertFalse(set(t) & set("<>{}[]\\"))


class _ElevenMock(BaseHTTPRequestHandler):
    tts_calls = []
    stt_calls = []
    token_calls = []
    token_status = 200
    token_body = {"token": "webrtc-token-test"}
    mp3 = b"ID3fake-mp3-bytes-for-demo"

    def do_GET(self):
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        rec = {"path": parsed.path, "query": qs, "headers": {k.lower(): v for k, v in self.headers.items()}}
        if parsed.path.endswith("/v1/convai/conversation/token"):
            _ElevenMock.token_calls.append(rec)
            status = _ElevenMock.token_status
            body = _ElevenMock.token_body
            raw = body if isinstance(body, (bytes, bytearray)) else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(raw)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        rec = {"path": parsed.path, "query": qs, "headers": {k.lower(): v for k, v in self.headers.items()},
               "body": body}
        if "/text-to-speech/" in parsed.path:
            _ElevenMock.tts_calls.append(rec)
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.end_headers()
            self.wfile.write(self.mp3)
            return
        if parsed.path.endswith("/speech-to-text"):
            _ElevenMock.stt_calls.append(rec)
            out = json.dumps({
                "language_code": "en",
                "text": "Hold the payment for {NAME_0}.",
                "words": [
                    {"text": "Hold", "start": 0.0, "end": 0.3, "type": "word"},
                    {"text": "the", "start": 0.3, "end": 0.4, "type": "word"},
                    {"text": "payment", "start": 0.4, "end": 0.8, "type": "word"},
                    {"text": "for", "start": 0.8, "end": 0.9, "type": "word"},
                    {"text": "{NAME_0}", "start": 0.9, "end": 1.2, "type": "word"},
                    {"text": ".", "start": 1.2, "end": 1.3, "type": "word"},
                ],
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(out)
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, *a):
        pass


def _multipart_fields(body: bytes, content_type: str) -> dict[str, list[str]]:
    from email.parser import BytesParser
    from email.policy import HTTP
    msg = BytesParser(policy=HTTP).parsebytes(
        f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode() + body)
    out: dict[str, list[str]] = {}
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if part.get_filename():
            out.setdefault("_file", []).append(part.get_filename())
            continue
        out.setdefault(name, []).append((part.get_payload(decode=True) or b"").decode())
    return out


class SignoffPiiEntityTests(unittest.TestCase):
    def test_stt_fields_use_signoff_pii_entities(self):
        fields = voice_mod.stt_fields(["Rotterdam"])
        detection = [value for name, value in fields if name == "entity_detection"]
        redaction = [value for name, value in fields if name == "entity_redaction"]
        expected = list(voice_mod.SIGNOFF_PII_ENTITIES)
        self.assertEqual(detection, expected)
        self.assertEqual(redaction, expected)
        self.assertEqual(detection, redaction)
        self.assertTrue(set(redaction) <= set(detection))
        forbidden = ("pii", "location_city", "location_country", "occupation", "date", "money")
        for label in forbidden:
            self.assertNotIn(label, detection)
            self.assertNotIn(label, redaction)
        names = {name for name, _ in fields}
        self.assertNotIn("transcript_edit", names)
        self.assertNotIn("infer_speaker_names", names)

    def test_redact_words_keeps_enumerated_entity_markers(self):
        transcript = "Hold for {NAME_0}; email {EMAIL_ADDRESS_0}."
        words = [
            {"text": "Hold", "start": 0.0, "end": 0.2, "type": "word"},
            {"text": "for", "start": 0.2, "end": 0.3, "type": "word"},
            {"text": "{NAME_0}", "start": 0.3, "end": 0.6, "type": "word"},
            {"text": "email", "start": 0.6, "end": 0.8, "type": "word"},
            {"text": "{EMAIL_ADDRESS_0}", "start": 0.8, "end": 1.1, "type": "word"},
            {"text": ".", "start": 1.1, "end": 1.2, "type": "word"},
        ]
        out = voice_mod._redact_words(words, transcript)
        self.assertEqual([w["text"] for w in out],
                         ["Hold", "for", "{NAME_0}", "email", "{EMAIL_ADDRESS_0}", "."])
        leaked = voice_mod._redact_words(
            [{"text": "Jane Doe", "start": 0.3, "end": 0.6, "type": "word"}],
            transcript,
        )
        self.assertEqual(leaked[0]["text"], "{REDACTED}")


class VoiceApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = HTTPServer(("127.0.0.1", 0), _ElevenMock)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_port}"
        cls.m = voice_mod
        cls.run_app = load_run()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        _ElevenMock.tts_calls = []
        _ElevenMock.stt_calls = []
        _ElevenMock.token_calls = []
        _ElevenMock.token_status = 200
        _ElevenMock.token_body = {"token": "webrtc-token-test"}
        self.m._audio_cache.clear()
        self.m._brief_hits.clear()
        self.m._brief_all.clear()
        self.m._sign_hits.clear()
        self.m._sign_all.clear()
        self.m._token_hits.clear()
        self.m._token_all.clear()
        self.env = {
            "ELEVENLABS_API_KEY": "test-el-key",
            "ELEVENLABS_AGENT_ID": "agent-test-1",
            "ELEVENLABS_BASE_URL": self.base,
            "ELEVENLABS_VOICE_ID": "voice-test-1",
            "ELEVENLABS_ZRM": "false",
        }

    def brief_payload(self):
        return {"case_id": "SCAN-PORT", "verdict": "DISCREPANCY_PROPOSED",
                "findings": PORT_FINDINGS, "exposure": "EUR 250,000"}

    def test_brief_tts_payload_and_cache(self):
        status, audio, mime, headers = asyncio.run(self.m.handle_brief(self.brief_payload(), "t1", env=self.env))
        self.assertEqual((status, mime), (200, "audio/mpeg"))
        self.assertEqual(audio, _ElevenMock.mp3)
        self.assertEqual(headers["x-cache"], "miss")
        self.assertEqual(len(_ElevenMock.tts_calls), 1)
        call = _ElevenMock.tts_calls[0]
        self.assertEqual(call["path"], "/v1/text-to-speech/voice-test-1/stream")
        self.assertEqual(call["query"].get("output_format"), ["mp3_44100_128"])
        self.assertNotIn("enable_logging", call["query"])
        self.assertEqual(call["headers"].get("xi-api-key"), "test-el-key")
        body = json.loads(call["body"])
        self.assertEqual(body["model_id"], "eleven_v4_turbo")
        self.assertEqual(body["apply_text_normalization"], "on")
        self.assertIn("Rotterdam", body["text"])
        status2, audio2, _, headers2 = asyncio.run(self.m.handle_brief(self.brief_payload(), "t1", env=self.env))
        self.assertEqual(audio2, audio)
        self.assertEqual(headers2["x-cache"], "hit")
        self.assertEqual(len(_ElevenMock.tts_calls), 1)

    def test_zrm_true_sends_enable_logging_false(self):
        env = {**self.env, "ELEVENLABS_ZRM": "true"}
        asyncio.run(self.m.handle_brief(self.brief_payload(), "t-zrm", env=env))
        self.assertEqual(_ElevenMock.tts_calls[0]["query"].get("enable_logging"), ["false"])

    def test_pronunciation_dictionary_locator(self):
        env = {**self.env, "ELEVENLABS_PRONUNCIATION_DICT_ID": "dict123",
               "ELEVENLABS_PRONUNCIATION_DICT_VERSION_ID": "v1"}
        asyncio.run(self.m.handle_brief(self.brief_payload(), "t-dict", env=env))
        body = json.loads(_ElevenMock.tts_calls[0]["body"])
        self.assertEqual(body["pronunciation_dictionary_locators"],
                         [{"pronunciation_dictionary_id": "dict123", "version_id": "v1"}])

    def test_missing_key_is_503_and_does_not_break_core(self):
        env = {**self.env, "ELEVENLABS_API_KEY": ""}
        with self.assertRaises(self.m.VoiceError) as cm:
            asyncio.run(self.m.handle_brief(self.brief_payload(), "t-nokey", env=env))
        self.assertEqual(cm.exception.status, 503)
        self.assertIn("not configured", cm.exception.message.lower())
        self.assertEqual(_ElevenMock.tts_calls, [])

    def test_brief_rate_limit(self):
        old = self.m.BRIEF_PER_IP
        self.m.BRIEF_PER_IP = 1
        try:
            asyncio.run(self.m.handle_brief(self.brief_payload(), "rl-brief", env=self.env))
            other = {**self.brief_payload(), "exposure": "EUR 250,000", "verdict": "HOLD_FOR_SCREENING_REVIEW"}
            with self.assertRaises(self.m.VoiceError) as cm:
                asyncio.run(self.m.handle_brief(other, "rl-brief", env=self.env))
            self.assertEqual(cm.exception.status, 429)
        finally:
            self.m.BRIEF_PER_IP = old

    def _head(self):
        d = Path(tempfile.mkdtemp()) / "l.jsonl"
        led = Ledger(d)
        led.append("system", "SCANS_LOADED", {"sample": "PORT"})
        last = led.append("adjudicator", "ADJUDICATE", {"proposal": "DISCREPANCY_PROPOSED"})
        return d, last

    def test_signoff_stt_payload_and_ledger_chain(self):
        path, last = self._head()
        audio = b"RIFF fake wav bytes for officer signoff"
        meta = {"case_id": "SCAN-PORT", "prev_hash": last["hash"], "seq": last["seq"],
                "decision": "HOLD", "keyterms": ["Rotterdam", "Antwerp", "Hold"],
                "findings": PORT_FINDINGS}
        out = asyncio.run(self.m.handle_signoff(audio, "audio/wav", meta, "t-sign", env=self.env))
        self.assertTrue(out["ok"])
        self.assertTrue(out["chain_ok"])
        self.assertTrue(out["pii_redacted"])
        self.assertEqual(out["model"], "scribe_v3")
        self.assertEqual(out["transcript"], "Hold the payment for {NAME_0}.")
        self.assertEqual(len(_ElevenMock.stt_calls), 1)
        call = _ElevenMock.stt_calls[0]
        self.assertEqual(call["path"], "/v1/speech-to-text")
        self.assertNotIn("enable_logging", call["query"])
        fields = _multipart_fields(call["body"], call["headers"]["content-type"])
        self.assertEqual(fields["model_id"], ["scribe_v3"])
        self.assertEqual(fields["numbers_format"], ["digits"])
        self.assertEqual(fields["timestamps_granularity"], ["word"])
        self.assertEqual(fields["no_verbatim"], ["true"])
        self.assertEqual(fields["secondary_language_codes"], ["de"])
        expected = list(voice_mod.SIGNOFF_PII_ENTITIES)
        self.assertEqual(fields["entity_detection"], expected)
        self.assertEqual(fields["entity_redaction"], expected)
        self.assertEqual(fields["entity_detection"], fields["entity_redaction"])
        self.assertTrue(set(fields["entity_redaction"]) <= set(fields["entity_detection"]))
        forbidden = ("pii", "location_city", "location_country", "occupation", "date", "money")
        for label in forbidden:
            self.assertNotIn(label, fields["entity_detection"])
            self.assertNotIn(label, fields["entity_redaction"])
        self.assertEqual(fields["keyterms"], ["Rotterdam", "Antwerp", "Hold"])
        self.assertNotIn("transcript_edit", fields)
        self.assertNotIn("infer_speaker_names", fields)
        entry = out["entry"]
        self.assertEqual(entry["actor"], "officer")
        self.assertEqual(entry["type"], "OFFICER_SIGNOFF")
        self.assertEqual(entry["prev_hash"], last["hash"])
        self.assertEqual(entry["seq"], last["seq"] + 1)
        self.assertEqual(entry["payload"]["decision"], "HOLD")
        self.assertEqual(entry["payload"]["audio_sha256"], hashlib.sha256(audio).hexdigest())
        self.assertEqual(entry["payload"]["model"], "scribe_v3")
        self.assertTrue(entry["payload"]["pii_redacted"])
        self.assertEqual(entry["hash"], entry_hash(entry))
        ok, why = verify_link(entry, last["hash"], last["seq"] + 1)
        self.assertTrue(ok, why)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, sort_keys=True, ensure_ascii=False) + "\n")
        self.assertTrue(verify(path)[0], verify(path)[1])
        tampered = dict(entry)
        tampered["payload"] = {**entry["payload"], "decision": "PAY"}
        self.assertNotEqual(entry_hash(tampered), entry["hash"])

    def test_signoff_zrm_and_missing_key(self):
        path, last = self._head()
        meta = {"case_id": "SCAN-PORT", "prev_hash": last["hash"], "seq": last["seq"], "decision": "PAY"}
        env = {**self.env, "ELEVENLABS_ZRM": "true"}
        asyncio.run(self.m.handle_signoff(b"abc", "audio/webm", meta, "t-sign-zrm", env=env))
        self.assertEqual(_ElevenMock.stt_calls[0]["query"].get("enable_logging"), ["false"])
        env2 = {**self.env, "ELEVENLABS_API_KEY": ""}
        with self.assertRaises(self.m.VoiceError) as cm:
            asyncio.run(self.m.handle_signoff(b"abc", "audio/webm", meta, "t-sign-nokey", env=env2))
        self.assertEqual(cm.exception.status, 503)

    def test_signoff_rejects_oversize_and_bad_decision(self):
        _, last = self._head()
        meta = {"case_id": "SCAN-PORT", "prev_hash": last["hash"], "seq": last["seq"], "decision": "HOLD"}
        with self.assertRaises(self.m.VoiceError) as cm:
            asyncio.run(self.m.handle_signoff(b"x" * (self.m.MAX_AUDIO_BYTES + 1), "audio/wav", meta, "t", env=self.env))
        self.assertEqual(cm.exception.status, 413)
        with self.assertRaises(self.m.VoiceError) as cm:
            asyncio.run(self.m.handle_signoff(b"x", "audio/wav", {**meta, "decision": "MAYBE"}, "t", env=self.env))
        self.assertEqual(cm.exception.status, 400)

    def test_asgi_brief_and_missing_key(self):
        sent = []

        async def send(m):
            sent.append(m)

        def call(payload, env_key, path="/api/voice"):
            sent.clear()
            body = json.dumps(payload).encode()
            chunks = [{"type": "http.request", "body": body, "more_body": False}]

            async def receive():
                return chunks.pop(0)

            scope = {"type": "http", "method": "POST", "path": path, "query_string": b"action=brief",
                     "headers": [(b"content-type", b"application/json"),
                                 (b"content-length", str(len(body)).encode())]}
            old = {k: os.environ.get(k) for k in self.env}
            os.environ.update(self.env)
            if env_key is None:
                os.environ.pop("ELEVENLABS_API_KEY", None)
            try:
                asyncio.run(self.run_app.app(scope, receive, send))
            finally:
                for k, v in old.items():
                    os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
            return sent[0]["status"]

        self.assertEqual(call(self.brief_payload(), "k", "/api/voice"), 200)
        self.m._audio_cache.clear()
        self.assertEqual(call(self.brief_payload(), None, "/api/voice"), 503)
        self.m._audio_cache.clear()
        # After the Vercel rewrite, /api/voice lands on /api/run with the same query string.
        self.assertEqual(call(self.brief_payload(), "k", "/api/run"), 200)

    def test_voice_module_stays_outside_the_gate(self):
        self.assertFalse((ROOT / "api" / "voice.py").exists())
        src = (ROOT / "s42demo" / "voice.py").read_text(encoding="utf-8")
        self.assertNotIn("from s42demo import engine", src)
        self.assertNotIn("from .engine", src)
        self.assertNotIn("s42demo.ocr", src)
        self.assertNotIn("s42demo.vision", src)
        self.assertNotIn("onnxruntime", src)
        self.assertNotIn("import engine", src)
        run_src = (ROOT / "api" / "run.py").read_text(encoding="utf-8")
        self.assertIn("voice_mod.app", run_src)
        self.assertIn('"token"', run_src)
        engine = (ROOT / "s42demo" / "engine.py").read_text(encoding="utf-8")
        self.assertNotIn("elevenlabs", engine.lower())
        self.assertNotIn("ELEVENLABS", engine)

    def _token_call(self, method="GET", path="/api/voice", env_overrides=None, drop=()):
        sent = []

        async def send(m):
            sent.append(m)

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        scope = {"type": "http", "method": method, "path": path, "query_string": b"action=token",
                 "headers": [(b"x-real-ip", b"203.0.113.9")]}
        env = {**self.env, **(env_overrides or {})}
        keys = list(self.env) + ["ELEVENLABS_AGENT_ID"]
        old = {k: os.environ.get(k) for k in keys}
        os.environ.update(env)
        for k in drop:
            os.environ.pop(k, None)
        try:
            asyncio.run(self.run_app.app(scope, receive, send))
        finally:
            for k, v in old.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        start = sent[0]
        body = b"".join(m.get("body", b"") for m in sent[1:])
        headers = {k.decode().lower(): v.decode() for k, v in start.get("headers", [])}
        payload = json.loads(body.decode() or "{}")
        return start["status"], payload, headers

    def test_token_happy_path_through_run_py(self):
        status, payload, headers = self._token_call("GET", "/api/voice")
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"token": "webrtc-token-test", "agent_id": "agent-test-1"})
        self.assertNotIn("origin", payload)
        self.assertNotIn("livekit_url", payload)
        self.assertEqual(headers.get("cache-control"), "no-store")
        self.assertEqual(len(_ElevenMock.token_calls), 1)
        call = _ElevenMock.token_calls[0]
        self.assertEqual(call["path"], "/v1/convai/conversation/token")
        self.assertEqual(call["query"].get("agent_id"), ["agent-test-1"])
        self.assertEqual(call["headers"].get("xi-api-key"), "test-el-key")
        self.assertNotIn("test-el-key", json.dumps(payload))
        status2, payload2, _ = self._token_call("POST", "/api/run")
        self.assertEqual(status2, 200)
        self.assertEqual(payload2["token"], "webrtc-token-test")

    def test_token_missing_agent_id_is_503(self):
        status, payload, _ = self._token_call(drop=("ELEVENLABS_AGENT_ID",),
                                              env_overrides={"ELEVENLABS_AGENT_ID": ""})
        self.assertEqual(status, 503)
        self.assertEqual(payload, {"error": "Live counterparty voice agent is not configured on this demo."})
        self.assertEqual(_ElevenMock.token_calls, [])

    def test_token_missing_api_key_is_503(self):
        status, payload, _ = self._token_call(drop=("ELEVENLABS_API_KEY",),
                                              env_overrides={"ELEVENLABS_API_KEY": ""})
        self.assertEqual(status, 503)
        self.assertEqual(payload, {"error": "Live counterparty voice agent is not configured on this demo."})
        self.assertEqual(_ElevenMock.token_calls, [])

    def test_token_rate_limit_is_429(self):
        old = self.m.TOKEN_PER_IP
        self.m.TOKEN_PER_IP = 1
        try:
            status, _, _ = self._token_call()
            self.assertEqual(status, 200)
            status2, payload, _ = self._token_call()
            self.assertEqual(status2, 429)
            self.assertIn("rate limit", payload.get("error", "").lower())
        finally:
            self.m.TOKEN_PER_IP = old

    def test_token_upstream_error_is_502(self):
        _ElevenMock.token_status = 500
        _ElevenMock.token_body = {"detail": "upstream boom", "xi-api-key": "should-not-leak"}
        status, payload, _ = self._token_call()
        self.assertEqual(status, 502)
        blob = json.dumps(payload)
        self.assertNotIn("test-el-key", blob)
        self.assertNotIn("should-not-leak", blob)
        self.assertNotIn("upstream boom", blob)
        self.assertIn("error", payload)

    def test_token_eu_residency_includes_region_endpoints(self):
        self.assertIsNone(self.m.region_endpoints({**self.env, "ELEVENLABS_BASE_URL": "https://api.elevenlabs.io"}))
        self.assertIsNone(self.m.region_endpoints(self.env))  # local mock host is not a residency region
        seen = {}

        def fake_http(method, url, headers, body, timeout):
            seen["url"] = url
            seen["key"] = headers.get("xi-api-key")
            return 200, json.dumps({"token": "webrtc-token-test"}).encode(), "application/json"

        old = self.m._http
        self.m._http = fake_http
        try:
            out = self.m.mint_conversation_token({
                **self.env,
                "ELEVENLABS_BASE_URL": "https://api.eu.residency.elevenlabs.io",
            })
        finally:
            self.m._http = old
        self.assertEqual(out["token"], "webrtc-token-test")
        self.assertEqual(out["agent_id"], "agent-test-1")
        self.assertEqual(out["origin"], "https://api.eu.residency.elevenlabs.io")
        self.assertEqual(out["livekit_url"], "wss://livekit.rtc.eu.residency.elevenlabs.io")
        self.assertIn("/v1/convai/conversation/token?agent_id=agent-test-1", seen["url"])
        self.assertEqual(seen["key"], "test-el-key")
        us = self.m.mint_conversation_token(self.env)
        self.assertEqual(set(us), {"token", "agent_id"})


class VoicePageTests(unittest.TestCase):
    html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")

    def test_relative_voice_urls_and_controls(self):
        for needle in ("Hear officer brief", "Speak sign-off", "Call counterparty (Live)",
                       'api/voice?action=brief', 'api/voice?action=signoff', 'api/voice?action=token',
                       "MediaRecorder", "getUserMedia", "highlightScanField", "openCleanUploadModal",
                       "conversationToken", 'connectionType:"webrtc"',
                       "https://esm.sh/@elevenlabs/client@1.44.1"):
            self.assertIn(needle, self.html)
        self.assertNotIn('"/api/voice', self.html)
        self.assertNotIn("'/api/voice", self.html)
        self.assertNotIn("`/api/voice", self.html)
        self.assertNotIn('"/api/run?vision=upload', self.html)
        self.assertNotIn("@elevenlabs/client@0.12.2", self.html)

    def test_live_call_timeout_cancel_and_error_reset_guards(self):
        for needle in (
            "MIC_TIMEOUT_MS=10000",
            "SESSION_TIMEOUT_MS=15000",
            "Promise.race",
            "The live call could not connect (timed out). You can still decide below.",
            "Cancel call",
            "endLiveCall(true)",
            "session.endSession()",
            "resetCallAfterError",
            "livekitUrl",
            "j.origin",
        ):
            self.assertIn(needle, self.html)
        self.assertNotIn('btn.disabled=true;btn.textContent="Connecting…"', self.html)
        self.assertIn("if(callBusy||callSession)endLiveCall(true)", self.html)

    def test_vercel_single_python_function_and_voice_rewrite(self):
        cfg = json.loads((ROOT / "vercel.json").read_text())
        self.assertEqual(list(cfg["functions"]), ["api/run.py"])
        self.assertNotIn("api/voice.py", cfg["functions"])
        self.assertIn({"source": "/api/voice", "destination": "/api/run"}, cfg["rewrites"])
        headers = {h["key"]: h["value"] for block in cfg["headers"] for h in block["headers"]}
        self.assertEqual(headers["Permissions-Policy"], "microphone=(self)")


class OfficerSignoffLedgerTests(unittest.TestCase):
    def test_chain_entry_verify_roundtrip(self):
        d = Path(tempfile.mkdtemp()) / "l.jsonl"
        led = Ledger(d)
        first = led.append("system", "CASE_LOADED", {"case_id": "SCAN-PORT"})
        payload = {"case_id": "SCAN-PORT", "decision": "HOLD", "redacted_transcript": "Hold.",
                   "word_timestamps": [], "audio_sha256": "a" * 64, "transcript_sha256": "b" * 64,
                   "model": "scribe_v3", "pii_redacted": True}
        entry = chain_entry(2, "officer", "OFFICER_SIGNOFF", payload, first["hash"],
                            clock=lambda: "2026-12-22T00:00:00Z")
        self.assertEqual(entry["prev_hash"], first["hash"])
        self.assertTrue(verify_link(entry, first["hash"], 2)[0])
        with d.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, sort_keys=True) + "\n")
        self.assertTrue(verify(d)[0])
        self.assertEqual(GENESIS, "0" * 64)


if __name__ == "__main__":
    unittest.main()
