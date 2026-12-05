# Stronghold42 synthetic demo

> **All data in this repository is synthetic.** Every case, party, vessel, amount and "watchlist" entry is fictional.
> Nothing here is a customer case, nothing here uses bank data, and the watchlist is **not** a sanctions list.
> This is a small demonstration, not a compliance product and not legal advice.

**Stronghold42** is multi-agent decision support for trade-finance compliance: agents *propose* findings with their
evidence, a human officer *decides*, and everything is recorded in an auditable ledger. The system does not decide.
Product site: <https://stronghold42.com> (status stated there: TRL 4, validated on synthetic documentary-credit cases).

This repo is a runnable, dependency-free (Python 3.10+ standard library) slice of that idea:

- **Deterministic agents** check a synthetic documentary-credit presentation (port of loading vs credit field 44E,
  latest shipment date, presentation period, invoice amount, screening against a fictional watchlist).
- A **deterministic adjudicator** turns findings into a *proposal* with a fixed precedence (HOLD > DISCREPANCY > COMPLYING).
- A **hash-chained ledger** records every proposal, the explanation, and the officer's decision.
- **Grok (xAI API)** writes the plain-language explanation of the result for the officer. It is *not* in the decision path.

## Architecture

```mermaid
flowchart LR
    C[Synthetic case<br/>credit + B/L + invoice + amendments] --> D[doc-check agent<br/>R01-R04, deterministic]
    C --> S[screening agent<br/>fuzzy match vs synthetic list]
    D --> A[amendment agent<br/>surfaces amendments, never applies them]
    A --> J
    D --> J[Adjudicator<br/>fixed precedence, no model]
    S --> J
    J -->|proposal + findings + evidence| X[Explainer<br/>Grok via xAI API, or template]
    J --> L[(Hash-chained ledger)]
    X -->|labelled, non-authoritative| L
    X --> O[Officer<br/>ACCEPT / AMEND / REJECT + reason]
    J --> O
    O -->|decision + reason| L
```

## Where Grok is used (and where it is not)

| Step | Uses Grok? |
| --- | --- |
| Rules R01-R04, screening, adjudication, proposal | **No.** Deterministic Python; same input gives the same output. |
| Explanation of the result for the officer (`s42demo/explain.py`) | **Yes**, via the xAI Responses API (`POST /v1/responses`). |
| Officer decision | **No.** Human (scripted in the demo cases, clearly marked, or interactive with `--officer prompt`). |

What the Grok layer does and the safeguards around it:

- It receives only the structured findings and evidence, with instructions to add no facts and make or recommend no decision.
- Output is stored in the ledger as a separate `EXPLAIN` entry with `"authoritative": false`, tagged with the model that wrote it.
- **Guard:** if Grok's text contains a number or date that is not in the facts it was given, the text is rejected and the
  deterministic template explanation is used instead (the rejected text is kept in the ledger entry for inspection).
- Without `XAI_API_KEY` (or if the call fails) the demo **degrades gracefully** to the template explanation and says so in the output.
  `--explain grok` makes a missing key an error instead.
- Request uses `store: false` and `temperature: 0`. Default model is `grok-4.7` (override with `XAI_MODEL`).

**Honest status of the Grok integration:** the request/response handling is unit-tested against a local mock server that
mimics the Responses API shape (`tests/test_demo.py`). A live run against the xAI Responses API was completed on
5 December 2026 (Europe/Berlin) for case `TC-SYN-44E` with `--explain grok`: the API returned model `grok-4.7`, and the
number/date guard passed. The HTTP client timeout is 120 seconds (a 30-second timeout was too short for one live call).
No Grok output is shipped in this repo; live ledgers stay in git-ignored `runs/`.

## Run it

```bash
python3 -m s42demo list
python3 -m s42demo run TC-SYN-44E            # the walkthrough case
python3 -m s42demo run all --explain template  # fully offline
python3 -m s42demo verify runs/TC-SYN-44E.ledger.jsonl
python3 -m unittest discover -s tests -v

# with Grok
export XAI_API_KEY=...      # never commit this
python3 -m s42demo run TC-SYN-44E --explain grok
```

Output is written to `runs/` (git-ignored). A captured sample (template mode) is in `examples/TC-SYN-44E.sample-output.txt`.

## The TC-SYN-44E walkthrough

Credit LC-SYN-042 gives **ROTTERDAM** in field 44E. The bill of lading says **ANTWERP**.

1. `doc-check-agent` proposes a discrepancy (R01) with both values as evidence.
2. `amendment-agent` notices an MT707 dated 2026-11-04 on file that adds Antwerp as a port of loading. It **surfaces** this; it does not clear the discrepancy.
3. The adjudicator proposes `DISCREPANCY_PROPOSED`. The explainer (Grok or template) summarises it for the officer.
4. The synthetic officer overrides (`REJECT` of the proposal) and records the reason. Every step is in the ledger.

This mirrors the worked example on <https://stronghold42.com>. The other cases cover a clean presentation, a late shipment
with an over-amount invoice, and a screening hold (a consignee name similar to a fictional watchlist entry).

## Ledger

`runs/<case>.ledger.jsonl`: one JSON object per line (`seq, ts, actor, type, payload, prev_hash, hash`). Each hash covers the
whole entry including the previous hash, so changing any entry breaks `python3 -m s42demo verify`. Entry types:
`CASE_LOADED`, `PROPOSE`, `ADJUDICATE`, `EXPLAIN`, `DECIDE`. `CASE_LOADED` records `"llm_in_decision_path": false`.

## Limits (read before judging this)

- A simplified subset of rules for demonstration. Rule references (UCP 600 Art. 14(c), 14(d), 20(a)(ii), 30(b), 10) are
  pointers to check against the ICC text, not a faithful implementation.
- Synthetic, hand-written cases; no OCR or document ingestion, no real SWIFT parsing.
- The screening agent uses a simple string-similarity threshold (0.85) against a fictional list. It is a demonstration of
  the *hold-for-human* pattern, not a screening tool.
- Hash-chaining makes edits detectable; it is not a trusted-timestamp or access-control system.
- No customer, bank or partner data has been used.

Released under the MIT License (see `LICENSE`).

## Layout

```
s42demo/engine.py     agents + adjudicator (deterministic)
s42demo/explain.py    Grok explanation layer, template fallback, number guard
s42demo/ledger.py     hash-chained ledger + verifier
s42demo/pipeline.py   wiring, officer step
s42demo/cli.py        command line
data/cases/           synthetic cases   data/synthetic_watchlist.json   fictional list
tests/test_demo.py    unit tests (incl. mock xAI server)
```
