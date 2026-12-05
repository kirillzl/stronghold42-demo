#!/usr/bin/env bash
# The 40-second tour that tools/record_demo.py records. Needs XAI_API_KEY in the environment for the Grok steps.
set -e
cd "$(dirname "$0")/.."
rm -rf runs && mkdir -p runs
run() { printf '\033[1;32m$\033[0m %s\n' "$*"; "$@"; }
run python3 -m s42demo run TC-SYN-44E --explain grok
run python3 -m s42demo run TC-SYN-SCR-07 --explain grok
echo
echo "# the ledger is hash-chained: verify, then edit one entry and verify again"
run python3 -m s42demo verify runs/TC-SYN-44E.ledger.jsonl
cp runs/TC-SYN-44E.ledger.jsonl runs/edited.ledger.jsonl
printf '\033[1;32m$\033[0m %s\n' "sed -i 's/ANTWERP/ROTTERDAM/' runs/edited.ledger.jsonl"
sed -i 's/ANTWERP/ROTTERDAM/' runs/edited.ledger.jsonl
python3 -m s42demo verify runs/edited.ledger.jsonl || echo "(exit 1: edit detected)"
