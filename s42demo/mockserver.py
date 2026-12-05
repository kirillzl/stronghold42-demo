"""Local stand-in for the xAI Responses API, so the whole Grok code path (HTTP client, parsing, guard) can run offline.

It is NOT a language model: it composes a short note deterministically from the facts it receives.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

MOCK_MODEL = "mock-local-stub"


def stub_text(facts: dict) -> str:
    plain = {"DISCREPANCY_PROPOSED": "a discrepancy", "HOLD_FOR_SCREENING_REVIEW": "a hold for screening review",
             "COMPLYING_PROPOSED": "that the presentation complies on the checks run"}[facts["system_proposal"]]
    lead = [f for f in facts["findings"] if f["status"] in ("DISCREPANCY", "HIT")]
    note = [f for f in facts["findings"] if f["status"] == "INFO"]
    parts = [f"The system proposes {plain}."]
    for f in lead:
        parts.append(f["summary"])
    for f in note:
        parts.append(f["summary"])
    parts.append("The officer decides.")
    return " ".join(parts)


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        facts = json.loads(body["input"])
        out = json.dumps({"id": "resp_mock", "model": MOCK_MODEL,
                          "output": [{"type": "message", "content": [{"type": "output_text", "text": stub_text(facts)}]}]})
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(out.encode())

    def log_message(self, *a):
        pass


def start() -> tuple[HTTPServer, str]:
    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}/v1"
