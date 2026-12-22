"""ElevenLabs officer brief, spoken sign-off, and WebRTC conversation tokens (stdlib only).

POST /api/voice?action=brief    JSON case findings -> audio/mpeg officer brief (ElevenLabs TTS)
POST /api/voice?action=signoff  recorded audio + ledger head -> JSON OFFICER_SIGNOFF entry (ElevenLabs STT)
GET|POST /api/voice?action=token  -> short-lived WebRTC conversation token for the counterparty agent

This module sits outside the deterministic approval gate. It imports only
s42demo.brief and s42demo.ledger. The hosted demo exposes it through the single
Vercel function api/run.py. The API key stays on the server.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict, deque
from email.parser import BytesParser
from email.policy import HTTP
from urllib.parse import parse_qs, urlencode, urlparse

from .brief import keyterms_for, render_brief
from .ledger import chain_entry, verify_link

DEFAULT_BASE_URL = "https://api.elevenlabs.io"
DEFAULT_VOICE_ID = "21m00Tcm4TlvDq8ikWAM"  # stock Rachel
TTS_MODEL = "eleven_v4_turbo"
STT_MODEL = "scribe_v3"
MAX_AUDIO_BYTES = 2 * 1024 * 1024
MAX_JSON_BYTES = 64 * 1024
TTS_TIMEOUT_S = 30.0
STT_TIMEOUT_S = 45.0
TOKEN_TIMEOUT_S = 15.0
TOKEN_UNCONFIGURED = "Live counterparty voice agent is not configured on this demo."
AUDIO_TYPES = {
    "audio/webm": "webm",
    "audio/mp4": "mp4",
    "audio/ogg": "ogg",
    "audio/wav": "wav",
    "audio/wave": "wav",
    "audio/x-wav": "wav",
    "audio/mpeg": "mp3",
    "application/octet-stream": "bin",
}
DECISIONS = {"HOLD", "PAY", "ESCALATE"}
HASH_RE = re.compile(r"^[0-9a-f]{64}$")
CASE_RE = re.compile(r"^(TC-SYN-[A-Z0-9-]{1,20}|SCAN-(PORT|CLEAN|UPLOAD))$")

# Personal-identity and financial-account labels only. The broad "pii" category
# also redacts trade-finance evidence (location_city, occupation, date, money).
SIGNOFF_PII_ENTITIES = (
    "name",
    "email_address",
    "phone_number",
    "dob",
    "ssn",
    "passport_number",
    "driver_license",
    "bank_account",
    "account_number",
    "credit_card",
    "credit_card_expiration",
    "cvv",
    "password",
    "location_address",
    "ip_address",
)

BRIEF_PER_IP = int(os.environ.get("S42_VOICE_BRIEF_PER_IP_PER_HOUR", "20"))
BRIEF_PER_INSTANCE = int(os.environ.get("S42_VOICE_BRIEF_PER_INSTANCE_PER_HOUR", "120"))
BRIEF_GLOBAL = int(os.environ.get("S42_VOICE_BRIEF_GLOBAL_PER_HOUR", "200"))
SIGN_PER_IP = int(os.environ.get("S42_VOICE_SIGN_PER_IP_PER_HOUR", "10"))
SIGN_PER_INSTANCE = int(os.environ.get("S42_VOICE_SIGN_PER_INSTANCE_PER_HOUR", "60"))
SIGN_GLOBAL = int(os.environ.get("S42_VOICE_SIGN_GLOBAL_PER_HOUR", "80"))
TOKEN_PER_IP = int(os.environ.get("S42_VOICE_TOKEN_PER_IP_PER_HOUR", "10"))
TOKEN_PER_INSTANCE = int(os.environ.get("S42_VOICE_TOKEN_PER_INSTANCE_PER_HOUR", "60"))
TOKEN_GLOBAL = int(os.environ.get("S42_VOICE_TOKEN_GLOBAL_PER_HOUR", "80"))

try:  # Vercel Runtime Cache: shared across instances when the hosted extra is installed
    from vercel.cache import RuntimeCache
    _rc = RuntimeCache(namespace="s42voice", strict=True)
except Exception:  # noqa: BLE001
    _rc = None

_lock = threading.Lock()
_brief_hits: dict[str, deque] = defaultdict(deque)
_brief_all: deque = deque()
_sign_hits: dict[str, deque] = defaultdict(deque)
_sign_all: deque = deque()
_token_hits: dict[str, deque] = defaultdict(deque)
_token_all: deque = deque()
_audio_cache: dict[str, bytes] = {}


class VoiceError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _env(env=None) -> dict:
    return os.environ if env is None else env


def api_key(env=None) -> str:
    return _env(env).get("ELEVENLABS_API_KEY", "").strip()


def voice_id(env=None) -> str:
    return (_env(env).get("ELEVENLABS_VOICE_ID") or DEFAULT_VOICE_ID).strip() or DEFAULT_VOICE_ID


def agent_id(env=None) -> str:
    return _env(env).get("ELEVENLABS_AGENT_ID", "").strip()


def base_url(env=None) -> str:
    return (_env(env).get("ELEVENLABS_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")


# Official docs use https origins; the JS SDK also accepts these residency hosts.
_REGION_ENDPOINTS = {
    "api.eu.residency.elevenlabs.io": {
        "origin": "https://api.eu.residency.elevenlabs.io",
        "livekit_url": "wss://livekit.rtc.eu.residency.elevenlabs.io",
    },
    "api.in.residency.elevenlabs.io": {
        "origin": "https://api.in.residency.elevenlabs.io",
        "livekit_url": "wss://livekit.rtc.in.residency.elevenlabs.io",
    },
    "api.sg.residency.elevenlabs.io": {
        "origin": "https://api.sg.residency.elevenlabs.io",
        "livekit_url": "wss://livekit.rtc.sg.residency.elevenlabs.io",
    },
}


def region_endpoints(env=None) -> dict | None:
    """Return origin/livekit_url for isolated residency hosts; omit on default US."""
    host = (urlparse(base_url(env)).hostname or "").lower()
    region = _REGION_ENDPOINTS.get(host)
    return dict(region) if region else None


def zrm_enabled(env=None) -> bool:
    return _env(env).get("ELEVENLABS_ZRM", "false").strip().lower() in {"1", "true", "yes", "on"}


def _client_ip(headers: dict) -> str:
    return (headers.get("x-real-ip") or headers.get("x-forwarded-for", "").split(",")[0] or "unknown").strip()


def _prune(q: deque, now: float) -> None:
    while q and now - q[0] > 3600:
        q.popleft()


def _allow_instance(ip: str, hits, all_hits, per_ip: int, per_instance: int, label: str) -> tuple[bool, int, str]:
    now = time.time()
    with _lock:
        _prune(hits[ip], now)
        _prune(all_hits, now)
        if len(hits[ip]) >= per_ip:
            return False, 0, f"rate limit: {per_ip} {label} per hour per visitor"
        if len(all_hits) >= per_instance:
            return False, per_ip - len(hits[ip]), "demo-wide hourly budget reached"
        hits[ip].append(now)
        all_hits.append(now)
        return True, per_ip - len(hits[ip]), ""


def _allow_shared(ip: str, prefix: str, per_ip: int, global_cap: int, label: str) -> tuple[bool, int, str]:
    hour = int(time.time() // 3600)
    k_ip = f"{prefix}:{hashlib.sha256(ip.encode()).hexdigest()[:16]}:{hour}"
    k_all = f"{prefix}:all:{hour}"
    n_ip, n_all = int(_rc.get(k_ip) or 0), int(_rc.get(k_all) or 0)
    if n_ip >= per_ip:
        return False, 0, f"rate limit: {per_ip} {label} per hour per visitor"
    if n_all >= global_cap:
        return False, per_ip - n_ip, "demo-wide hourly budget reached"
    _rc.set(k_ip, n_ip + 1, {"ttl": 3600})
    _rc.set(k_all, n_all + 1, {"ttl": 3600})
    return True, per_ip - n_ip - 1, ""


async def _allow(ip: str, kind: str) -> tuple[bool, int, str, str]:
    if kind == "brief":
        hits, all_hits, per_ip, per_inst, glob, prefix, label = (
            _brief_hits, _brief_all, BRIEF_PER_IP, BRIEF_PER_INSTANCE, BRIEF_GLOBAL, "vbrl", "officer briefs")
    elif kind == "token":
        hits, all_hits, per_ip, per_inst, glob, prefix, label = (
            _token_hits, _token_all, TOKEN_PER_IP, TOKEN_PER_INSTANCE, TOKEN_GLOBAL, "vtrl",
            "live counterparty calls")
    else:
        hits, all_hits, per_ip, per_inst, glob, prefix, label = (
            _sign_hits, _sign_all, SIGN_PER_IP, SIGN_PER_INSTANCE, SIGN_GLOBAL, "vsrl", "voice sign-offs")
    ok_i, rem_i, why_i = _allow_instance(ip, hits, all_hits, per_ip, per_inst, label)
    if not ok_i:
        return ok_i, rem_i, why_i, "instance"
    if _rc is not None:
        try:
            ok_s, rem_s, why_s = await asyncio.to_thread(_allow_shared, ip, prefix, per_ip, glob, label)
            return ok_s, min(rem_i, rem_s), why_s, "shared+instance"
        except Exception:  # noqa: BLE001
            pass
    return ok_i, rem_i, why_i, "instance"


def _cache_key(case_id: str, text: str, vid: str) -> str:
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return f"tts:{case_id}:{digest}:{vid}"


def cache_get(key: str) -> bytes | None:
    if key in _audio_cache:
        return _audio_cache[key]
    if _rc is not None:
        try:
            v = _rc.get(key)
            if isinstance(v, str):
                raw = base64.b64decode(v)
                _audio_cache[key] = raw
                return raw
            if isinstance(v, (bytes, bytearray)):
                raw = bytes(v)
                _audio_cache[key] = raw
                return raw
        except Exception:  # noqa: BLE001
            pass
    return None


def cache_put(key: str, audio: bytes) -> None:
    _audio_cache[key] = audio
    if _rc is not None:
        try:
            _rc.set(key, base64.b64encode(audio).decode("ascii"), {"ttl": 7 * 24 * 3600})
        except Exception:  # noqa: BLE001
            pass


def tts_url(vid: str, env=None) -> str:
    q = {"output_format": "mp3_44100_128"}
    if zrm_enabled(env):
        q["enable_logging"] = "false"
    return f"{base_url(env)}/v1/text-to-speech/{vid}/stream?{urlencode(q)}"


def tts_payload(text: str, env=None) -> dict:
    body = {"text": text, "model_id": TTS_MODEL, "apply_text_normalization": "on"}
    env = _env(env)
    dict_id = (env.get("ELEVENLABS_PRONUNCIATION_DICT_ID") or "").strip()
    if dict_id:
        loc = {"pronunciation_dictionary_id": dict_id}
        ver = (env.get("ELEVENLABS_PRONUNCIATION_DICT_VERSION_ID") or "").strip()
        if ver:
            loc["version_id"] = ver
        body["pronunciation_dictionary_locators"] = [loc]
    return body


def stt_url(env=None) -> str:
    q = {}
    if zrm_enabled(env):
        q["enable_logging"] = "false"
    url = f"{base_url(env)}/v1/speech-to-text"
    return url + (("?" + urlencode(q)) if q else "")


def token_url(aid: str, env=None) -> str:
    return f"{base_url(env)}/v1/convai/conversation/token?{urlencode({'agent_id': aid})}"


def _multipart(fields: list[tuple[str, str]], file_field: str, filename: str, content_type: str, data: bytes) -> tuple[bytes, str]:
    boundary = "----s42voice" + hashlib.sha256(data[:64] + filename.encode()).hexdigest()[:16]
    chunks = []
    for name, value in fields:
        chunks.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n".encode())
    chunks.append(
        (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{file_field}\"; filename=\"{filename}\"\r\n"
         f"Content-Type: {content_type}\r\n\r\n").encode() + data + b"\r\n"
    )
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def stt_fields(keyterms: list[str] | None = None) -> list[tuple[str, str]]:
    """Scribe v3 form fields. List values are repeated, matching the 2026 multipart API."""
    fields = [
        ("model_id", STT_MODEL),
        ("language_code", "en"),
        ("secondary_language_codes", "de"),
        ("numbers_format", "digits"),
        ("timestamps_granularity", "word"),
        ("no_verbatim", "true"),
        ("tag_audio_events", "false"),
    ]
    for entity in SIGNOFF_PII_ENTITIES:
        fields.append(("entity_detection", entity))
    for entity in SIGNOFF_PII_ENTITIES:
        fields.append(("entity_redaction", entity))
    for term in keyterms or []:
        fields.append(("keyterms", term))
    return fields


def _http(method: str, url: str, headers: dict, body: bytes | None, timeout: float) -> tuple[int, bytes, str]:
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read(), r.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers.get("Content-Type", "") if e.headers else ""
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise VoiceError(502, f"ElevenLabs is unreachable ({type(e).__name__})") from None


def synthesize(text: str, env=None) -> bytes:
    key = api_key(env)
    if not key:
        raise VoiceError(503, "Voice is not configured on this demo. The rest of the page still works.")
    vid = voice_id(env)
    status, raw, _ = _http(
        "POST", tts_url(vid, env),
        {"xi-api-key": key, "Content-Type": "application/json", "Accept": "audio/mpeg"},
        json.dumps(tts_payload(text, env)).encode(), TTS_TIMEOUT_S)
    if status != 200 or not raw:
        raise VoiceError(502, "The voice service could not generate the officer brief.")
    return raw


def mint_conversation_token(env=None) -> dict:
    key = api_key(env)
    aid = agent_id(env)
    if not key or not aid:
        raise VoiceError(503, TOKEN_UNCONFIGURED)
    status, raw, _ = _http(
        "GET", token_url(aid, env),
        {"xi-api-key": key, "Accept": "application/json"},
        None, TOKEN_TIMEOUT_S)
    if status != 200 or not raw:
        raise VoiceError(502, "The live counterparty voice agent could not start.")
    try:
        data = json.loads(raw.decode())
    except ValueError:
        raise VoiceError(502, "The live counterparty voice agent returned an unreadable token.") from None
    token = str((data or {}).get("token") or "").strip() if isinstance(data, dict) else ""
    if not token:
        raise VoiceError(502, "The live counterparty voice agent returned an empty token.")
    out = {"token": token, "agent_id": aid}
    region = region_endpoints(env)
    if region:
        out.update(region)
    return out


def transcribe(audio: bytes, mime: str, keyterms: list[str], env=None) -> dict:
    key = api_key(env)
    if not key:
        raise VoiceError(503, "Voice is not configured on this demo. The rest of the page still works.")
    ext = AUDIO_TYPES.get(mime, "bin")
    body, ctype = _multipart(stt_fields(keyterms), "file", f"signoff.{ext}", mime or "application/octet-stream", audio)
    status, raw, _ = _http(
        "POST", stt_url(env),
        {"xi-api-key": key, "Content-Type": ctype, "Accept": "application/json"},
        body, STT_TIMEOUT_S)
    if status != 200:
        raise VoiceError(502, "The voice service could not transcribe the sign-off.")
    try:
        data = json.loads(raw.decode())
    except ValueError:
        raise VoiceError(502, "The voice service returned an unreadable transcript.") from None
    if not isinstance(data, dict) or not str(data.get("text") or "").strip():
        raise VoiceError(502, "The voice service returned an empty transcript.")
    return data


def _redact_words(words: list, transcript: str) -> list[dict]:
    """Keep word timestamps; drop token text that is absent from the redacted transcript."""
    out = []
    redacted = transcript or ""
    for w in words or []:
        if not isinstance(w, dict):
            continue
        token = str(w.get("text") or "")
        item = {"text": token, "start": w.get("start"), "end": w.get("end"), "type": w.get("type") or "word"}
        if token and token not in redacted and token.strip() not in redacted:
            item["text"] = "{REDACTED}"
        out.append(item)
    return out


def build_signoff_entry(case_id: str, decision: str, transcript: str, words: list, audio_sha256: str,
                        prev_hash: str, seq: int) -> dict:
    payload = {
        "case_id": case_id,
        "decision": decision,
        "redacted_transcript": transcript,
        "word_timestamps": words,
        "audio_sha256": audio_sha256,
        "transcript_sha256": hashlib.sha256(transcript.encode("utf-8")).hexdigest(),
        "model": STT_MODEL,
        "pii_redacted": True,
    }
    entry = chain_entry(seq + 1, "officer", "OFFICER_SIGNOFF", payload, prev_hash)
    ok, why = verify_link(entry, prev_hash, seq + 1)
    if not ok:
        raise VoiceError(500, "Ledger chain verification failed: " + why)
    return entry


async def handle_brief(payload: dict, ip: str, env=None) -> tuple[int, bytes, str, dict]:
    env = _env(env)
    try:
        text = render_brief(payload)
    except ValueError as e:
        raise VoiceError(400, str(e)) from None
    case_id = payload["case_id"]
    vid = voice_id(env)
    key = _cache_key(case_id, text, vid)
    cached = cache_get(key)
    headers = {"x-brief-sha256": hashlib.sha256(text.encode()).hexdigest(), "x-cache": "hit" if cached else "miss"}
    if cached:
        return 200, cached, "audio/mpeg", headers
    if not api_key(env):
        raise VoiceError(503, "Voice is not configured on this demo. The rest of the page still works.")
    ok, _rem, why, _lim = await _allow(ip, "brief")
    if not ok:
        raise VoiceError(429, why)
    audio = await asyncio.to_thread(synthesize, text, env)
    cache_put(key, audio)
    return 200, audio, "audio/mpeg", headers


async def handle_signoff(audio: bytes, mime: str, meta: dict, ip: str, env=None) -> dict:
    env = _env(env)
    if not audio:
        raise VoiceError(400, "No audio was received.")
    if len(audio) > MAX_AUDIO_BYTES:
        raise VoiceError(413, "Recording is larger than 2 MB.")
    case_id = str(meta.get("case_id") or "")
    if not CASE_RE.match(case_id):
        raise VoiceError(400, "unknown case")
    decision = str(meta.get("decision") or "").strip().upper()
    if decision not in DECISIONS:
        raise VoiceError(400, "decision must be HOLD, PAY or ESCALATE")
    prev_hash = str(meta.get("prev_hash") or "").strip().lower()
    if not HASH_RE.match(prev_hash):
        raise VoiceError(400, "prev_hash must be the current ledger head (64 hex characters)")
    try:
        seq = int(meta.get("seq"))
    except (TypeError, ValueError):
        raise VoiceError(400, "seq must be the current ledger sequence number") from None
    if seq < 1:
        raise VoiceError(400, "seq must be the current ledger sequence number")
    if not api_key(env):
        raise VoiceError(503, "Voice is not configured on this demo. The rest of the page still works.")
    ok, _rem, why, _lim = await _allow(ip, "signoff")
    if not ok:
        raise VoiceError(429, why)
    audio_sha256 = hashlib.sha256(audio).hexdigest()
    terms = meta.get("keyterms") if isinstance(meta.get("keyterms"), list) else keyterms_for(meta)
    terms = [t for t in (terms or []) if isinstance(t, str)]
    result = await asyncio.to_thread(transcribe, audio, mime, terms, env)
    transcript = str(result.get("text") or "").strip()
    words = _redact_words(result.get("words") or [], transcript)
    entry = build_signoff_entry(case_id, decision, transcript, words, audio_sha256, prev_hash, seq)
    return {
        "ok": True,
        "transcript": transcript,
        "audio_sha256": audio_sha256,
        "transcript_sha256": entry["payload"]["transcript_sha256"],
        "chain_ok": True,
        "entry": entry,
        "model": STT_MODEL,
        "pii_redacted": True,
    }


async def handle_token(ip: str, env=None) -> dict:
    env = _env(env)
    if not api_key(env) or not agent_id(env):
        raise VoiceError(503, TOKEN_UNCONFIGURED)
    ok, _rem, why, _lim = await _allow(ip, "token")
    if not ok:
        raise VoiceError(429, why)
    return await asyncio.to_thread(mint_conversation_token, env)


def _parse_multipart(content_type: str, body: bytes) -> tuple[dict, bytes, str]:
    msg = BytesParser(policy=HTTP).parsebytes(
        f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode() + body)
    meta, audio, mime = {}, b"", "application/octet-stream"
    if not msg.is_multipart():
        raise VoiceError(400, "sign-off expects multipart form data or a raw audio body")
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if filename or name in {"audio", "file"}:
            audio = payload
            mime = (part.get_content_type() or mime).split(";")[0].strip().lower()
        elif name:
            text = payload.decode("utf-8", errors="replace")
            if name == "keyterms":
                meta.setdefault("keyterms", [])
                try:
                    parsed = json.loads(text)
                    meta["keyterms"] = parsed if isinstance(parsed, list) else [text]
                except ValueError:
                    meta["keyterms"].append(text)
            else:
                meta[name] = text
    return meta, audio, mime


async def _read_body(receive, limit: int) -> bytes | None:
    buf = bytearray()
    while True:
        m = await receive()
        buf += m.get("body", b"")
        if len(buf) > limit:
            return None
        if not m.get("more_body"):
            return bytes(buf)


async def _send_json(send, status: int, obj) -> None:
    body = json.dumps(obj).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"cache-control", b"no-store")]})
    await send({"type": "http.response.body", "body": body})


async def _send_audio(send, status: int, audio: bytes, extra: dict) -> None:
    headers = [(b"content-type", b"audio/mpeg"), (b"cache-control", b"no-store"),
               (b"content-length", str(len(audio)).encode())]
    for k, v in extra.items():
        headers.append((k.encode(), str(v).encode()))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": audio})


async def app(scope, receive, send):
    if scope["type"] == "lifespan":
        while True:
            m = await receive()
            if m["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif m["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return
    if scope["type"] != "http":
        return
    if scope.get("method") == "GET" and parse_qs(scope.get("query_string", b"").decode()).get("diag"):
        return await _send_json(send, 200, {
            "runtime_cache_sdk": _rc is not None,
            "api_key_configured": bool(api_key()),
            "agent_id_configured": bool(agent_id()),
            "voice_id": voice_id(),
            "base_url": base_url(),
            "zrm": zrm_enabled(),
        })
    qs = parse_qs(scope.get("query_string", b"").decode())
    action = (qs.get("action") or [""])[0]
    method = scope.get("method")
    headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
    ip = _client_ip(headers)
    ctype = headers.get("content-type", "")
    try:
        if action == "token":
            if method not in ("GET", "HEAD", "POST"):
                raise VoiceError(405, "GET or POST api/voice?action=token")
            body = await _read_body(receive, MAX_JSON_BYTES)
            if body is None:
                raise VoiceError(413, "token request is too large")
            result = await handle_token(ip)
            return await _send_json(send, 200, result)
        if method not in ("POST",):
            return await _send_json(send, 405, {"error": "POST api/voice?action=brief or action=signoff; GET or POST action=token"})
        if action == "brief":
            body = await _read_body(receive, MAX_JSON_BYTES)
            if body is None:
                raise VoiceError(413, "brief request is too large")
            try:
                payload = json.loads(body.decode() or "{}")
            except ValueError:
                raise VoiceError(400, "brief expects JSON findings") from None
            if not isinstance(payload, dict):
                raise VoiceError(400, "brief expects JSON findings")
            status, audio, mime, extra = await handle_brief(payload, ip)
            return await _send_audio(send, status, audio, extra)
        if action == "signoff":
            limit = MAX_AUDIO_BYTES + 64 * 1024
            body = await _read_body(receive, limit)
            if body is None:
                raise VoiceError(413, "Recording is larger than 2 MB.")
            mime = ctype.split(";")[0].strip().lower()
            if mime.startswith("multipart/form-data"):
                meta, audio, mime = _parse_multipart(ctype, body)
            elif mime in AUDIO_TYPES or mime == "":
                audio, meta = body, {k: (qs.get(k) or [""])[0] for k in ("case_id", "prev_hash", "seq", "decision")}
                if qs.get("keyterms"):
                    meta["keyterms"] = qs.get("keyterms")
            else:
                raise VoiceError(415, "send audio/webm, audio/mp4, audio/ogg or audio/wav")
            if mime and mime not in AUDIO_TYPES and not mime.startswith("multipart/"):
                raise VoiceError(415, "send audio/webm, audio/mp4, audio/ogg or audio/wav")
            result = await handle_signoff(audio, mime or "application/octet-stream", meta, ip)
            return await _send_json(send, 200, result)
        raise VoiceError(404, "unknown action; use brief, signoff or token")
    except VoiceError as e:
        return await _send_json(send, e.status, {"error": e.message})
