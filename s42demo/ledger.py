"""Append-only, hash-chained JSONL ledger. Each entry commits to the previous one, so edits are detectable."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

GENESIS = "0" * 64


def _canon(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def entry_hash(entry: dict) -> str:
    body = {k: v for k, v in entry.items() if k != "hash"}
    return hashlib.sha256(_canon(body)).hexdigest()


def sha256_json(obj) -> str:
    return hashlib.sha256(_canon(obj)).hexdigest()


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def chain_entry(seq: int, actor: str, etype: str, payload: dict, prev_hash: str, clock=None) -> dict:
    """Build one hash-chained entry without writing to disk (hosted sign-off path)."""
    ts = (clock or _utc_now)()
    e = {"seq": seq, "ts": ts, "actor": actor, "type": etype, "payload": payload, "prev_hash": prev_hash}
    e["hash"] = entry_hash(e)
    return e


def verify_link(entry: dict, prev_hash: str, seq: int) -> tuple[bool, str]:
    """Check that `entry` is the next link after `prev_hash` at sequence `seq`."""
    if entry.get("seq") != seq:
        return False, f"entry {seq}: sequence broken"
    if entry.get("prev_hash") != prev_hash:
        return False, f"entry {seq}: prev_hash does not match previous entry"
    if entry_hash(entry) != entry.get("hash"):
        return False, f"entry {seq}: hash mismatch (entry was modified)"
    return True, f"chain link OK: seq {seq} head {entry['hash'][:16]}"


class Ledger:
    def __init__(self, path, clock=None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("")
        self.clock = clock or (lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        self.seq, self.prev = 0, GENESIS

    def append(self, actor: str, etype: str, payload: dict) -> dict:
        self.seq += 1
        e = {"seq": self.seq, "ts": self.clock(), "actor": actor, "type": etype, "payload": payload, "prev_hash": self.prev}
        e["hash"] = entry_hash(e)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(e, sort_keys=True, ensure_ascii=False) + "\n")
        self.prev = e["hash"]
        return e


def verify(path) -> tuple[bool, str]:
    prev, n = GENESIS, 0
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        e = json.loads(line)
        n += 1
        if e.get("seq") != n:
            return False, f"entry {n}: sequence broken"
        if e.get("prev_hash") != prev:
            return False, f"entry {n}: prev_hash does not match previous entry"
        if entry_hash(e) != e.get("hash"):
            return False, f"entry {n}: hash mismatch (entry was modified)"
        prev = e["hash"]
    return True, f"ledger OK: {n} entries, head {prev[:16]}"
