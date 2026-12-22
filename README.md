# Stronghold42 × Grok

[![tests](https://github.com/kirillzl/stronghold42-demo/actions/workflows/ci.yml/badge.svg)](https://github.com/kirillzl/stronghold42-demo/actions/workflows/ci.yml)
[![license: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)
![CLI dependencies: 0](https://img.shields.io/badge/CLI%20dependencies-0-brightgreen)
![data: synthetic](https://img.shields.io/badge/data-100%25%20synthetic-lightgrey)

[![Rotterdam vs Antwerp: Grok catches the mismatch in a 55-second walkthrough](docs/walkthrough.jpg)](https://stronghold42.com/grok-demo/stronghold42-demo.mp4)

[Watch the 55-second walkthrough](https://stronghold42.com/grok-demo/stronghold42-demo.mp4)

**A bank is about to pay EUR 250,000 for a shipment. The papers disagree. Watch AI catch it.**

### ▶ [Try it live: stronghold42.com/grok-demo](https://stronghold42.com/grok-demo/)

Builder notes for the xAI team from this work: [docs/notes-for-xai.md](docs/notes-for-xai.md).

Press **Watch Grok read the documents**. Grok 4.7 reads two scanned papers (a contract and a shipping document, both made up), the places where it found each fact light up, and the difference pops out: the contract says the goods ship from **Rotterdam**, the shipping document says **Antwerp**. Grok writes a short note, and then **you decide: Pay or Hold** (if nobody decides, the money stays on hold).

Then press **Try to trick the AI**: the demo feeds Grok's reading a fake port (Hamburg) and a fake price (EUR 987,654), and slips a fake payment line into its note. All three are blocked, because none of them is on the documents.

![Grok reads two synthetic scans, the Rotterdam/Antwerp difference lights up red, and a person decides](docs/vision.gif)

<sub>Desktop and mobile views of the live page (6 Dec 2026): [`docs/screen-desktop.png`](docs/screen-desktop.png), [`docs/screen-mobile.png`](docs/screen-mobile.png). Lighthouse on the hosted page: performance, accessibility, best practices and SEO all 100 on mobile and desktop.</sub>

How it is safe, in one line each:

1. **Grok reads the scans** (live `grok-4.7` vision, strict JSON output), copying each value and the line it came from.
2. **A second reader that is not AI** (on-device OCR) reads the same scans; a value Grok reports counts only if the OCR also finds it on the page.
3. **Plain rules compare the papers** (same input, same answer). Grok is never in the decision path.
4. **A guard checks Grok's note**: any number or date that is not in the facts gets the note replaced.
5. **A person decides**, and every step goes into a tamper-evident log.

No install, no key. All the technical detail is behind "How it works (for engineers)" on the page. The earlier text-only flow (letter-of-credit field 44E, MT707 amendments, "Try to make Grok lie") and image upload are on the [classic view](https://stronghold42.com/grok-demo/classic.html).

### Why this matters (sourced)

The live page has a "Why this matters" panel. Every figure links to its source, and measured results are kept apart from pilot targets.

| Figure | Source |
| --- | --- |
| 65-80% of documents refused on first presentation under documentary credits (ICC estimate, 2022) | [ICC Technical Advisory Briefing No. 3](https://library.iccwbo.org/content/tfb/BRIEFINGS/20220627_TA_Briefing_No3_reducing_discrepancy_rates.pdf) |
| Banks have a maximum of five banking days to examine a presentation | [UCP 600, Art. 14(b)](https://library.iccwbo.org/content/tfb/RULES/tfb-ucp600-rules.htm) |
| Discrepancy fee US$80 (DBS) to US$100 (UBA UK, Aug 2025) per discrepant presentation | [DBS](https://www.dbs.com.sg/corporate/forms-and-guides/trade-finance-service-fees), [UBA UK](https://www.ubauk.com/wp-content/uploads/sites/29/2025/08/Schedule-of-Fees-and-Charges-August-2025.pdf) |
| Global trade finance gap of $2.5 trillion in 2022 | [ADB Brief 256](https://www.adb.org/sites/default/files/publication/906596/adb-brief-256-2023-trade-finance-gaps-growth-jobs-survey.pdf) |

*Measured here:* rules flag the mismatch in under 1 s and Grok's first words arrived in 3.7-6.4 s, median 4.6 s (12 logged live runs of the hosted page, 5 Dec 2026, synthetic case); the guard passed 15 of 15 live notes in the eval below. *Pilot targets, not measured:* first-pass checking from days to hours, fewer bounced presentations, fewer discrepancy fees and payment delays.

![Live run of case TC-SYN-44E with grok-4.7](docs/demo.gif)

<sub>Terminal recording of the technical case (the same engine as the live page, with banking terms). Real recording of `python3 -m s42demo run TC-SYN-44E --explain grok` against the xAI Responses API (`grok-4.7`). Typing and line reveal are animated and long waits are capped at 2.2 s; the Grok call in this take took 5.5 s. Longer take with a second case and a ledger tamper check: [`docs/tour.mp4`](docs/tour.mp4). Re-create with `tools/record_demo.py`.</sub>

> **All data in this repository is synthetic.** Every case, party, vessel, amount and "watchlist" entry is fictional.
> Nothing here is a customer case, nothing here uses bank data, and the watchlist is **not** a sanctions list.
> This is a small demonstration, not a compliance product and not legal advice.

## Grok vision: reading scanned documents, grounded by OCR

Reading a scanned contract and a bill of lading is the slow, error-prone part of document checking, and it is where a
model is genuinely useful. It is also where a model can quietly make things up. So Grok's reading is never trusted on its own:

1. **Grok extracts** (`s42demo/vision.py`): `grok-4.7` via the Responses API with an image input and a strict JSON
   schema (`text.format: json_schema`). For each field it returns the value copied verbatim and the printed line it came
   from (snippet). Fields: port of loading, port of discharge, shipment date, amount, currency, goods, seller/shipper,
   buyer/consignee.
2. **Independent OCR** (`s42demo/ocr.py`): PaddleOCR PP-OCRv6 small detection + recognition models (Apache-2.0, ONNX),
   run with onnxruntime and written in numpy + Pillow so it runs inside the Vercel Python function (no OpenCV, no
   external OCR service). It detects the slight scan rotation and reads every text line with its position.
3. **Grounding** (deterministic): a value is **verified** only if it appears in the OCR text of the same image. Digits must
   match exactly; letters may differ by a small OCR-noise budget (0 edits under 8 characters, 1 under 20, 2 from 20 up;
   spaces and punctuation ignored). Anything else is **unverified**: it is shown, but excluded from every check, and the
   check that needed it is listed as "not checked, a human must check it". The highlighted box on the page is where the
   OCR found the value (page 1). We asked Grok for its own boxes at first; they were imprecise and made calls slower, so
   the region comes from the OCR match.
4. **The same pipeline as before**: deterministic cross-document checks on verified values only (ports, shipment date,
   seller = shipper, buyer = consignee), the existing adjudicator, Grok's plain-language note behind the existing
   number/date guard, the human decision, and the hash-chained ledger (which records image hashes, never images).

Scans: [`web/scans/`](web/scans), generated by [`tools/make_scans.py`](tools/make_scans.py): a contract and bill of lading
for the Rotterdam vs Antwerp case, and a clean matching pair. Slightly rotated, noisy, watermarked SYNTHETIC; all parties fictional.
Visitors can also upload one image (PNG/JPEG/WebP, max 4 MB): it is validated, re-encoded in memory, sent to Grok and
the OCR, and never stored, cached or logged; with one image there are no cross-document checks.

**Measured** (`python3 -m s42demo vision-eval --repeats 5`, 6 December 2026, raw output in the `vision` key of
[`docs/eval.json`](docs/eval.json)): 4 synthetic scans x 5 repeats = 20 live `grok-4.7` vision calls, reasoning effort low.

| Check | Result |
| --- | --- |
| Calls that failed | 0 / 20 |
| Document type correct | 20 / 20 |
| Fields exactly as printed (8 per scan) | **160 / 160** |
| Correct values the OCR check wrongly marked unverified | 0 / 160 |
| Scan pairs where the checks gave the expected proposal (mismatch for Rotterdam/Antwerp, complying for the clean pair) | 10 / 10 |
| "Make Grok misread" (planted Hamburg) rejected by the OCR check | **10 / 10** |
| Other fabricated values planted against each scan's OCR (wrong ports, dates one or two days or a year off, amounts, legal-form or one-word name changes) rejected | **48 / 48** |
| Printed values verified by the OCR | 28 / 28 |
| One-letter fabrications (e.g. "ROTUERDAM") rejected | **0 / 12**, a known limit (inside the OCR-noise budget) |
| Grok latency per scan, min / median / max | 2.8 s / 4.6 s / 7.4 s (contracts: median 5.2 s; bills of lading: median 3.6 s), re-run on the letterhead scans of 6 Dec 2026 |
| OCR time per scan (warm, on a dev machine; slower on a cold hosted function) | 0.6 to 1.0 s |

The instructions to Grok were shortened on 6 Dec 2026 (one paragraph instead of a rule list). Same accuracy, much
shorter tail: the previous eval with the long instructions measured 3.7 / 5.5 / 26.0 s (contracts median 16.6 s).

**Honest limits of the grounding.** It proves a value is *printed somewhere on the page*, not that it is printed *in the
right field*: a port copied from the wrong box would still verify. A one-letter fabrication passes (see the table). Grok
made no reading errors in these 20 calls, so this run does not show the check catching a real misread; the planted
tests are what show the rejection. Four clean, typed, synthetic scans are not real-world scans (handwriting, stamps,
fax noise, multi-page documents). The OCR can misread too; then a correct value is marked unverified and goes to the
human, which is the safe direction. On the hosted page a slow scan gets one identical backup request after 10 s and a
50 s deadline; the eval latencies above are single calls without that.

CLI (needs `pip install numpy pillow onnxruntime`): `python3 -m s42demo vision PORT --misread` (`--mock` uses the printed
values instead of a Grok call), `python3 -m s42demo vision-eval --repeats 5`.

## Quickstart (3 commands, Python 3.10+, no dependencies)

```bash
git clone https://github.com/kirillzl/stronghold42-demo && cd stronghold42-demo
python3 -m s42demo run TC-SYN-44E --explain mock                       # no key needed
XAI_API_KEY=... python3 -m s42demo run TC-SYN-44E --explain grok       # live Grok
```

`--explain mock` runs the **real** HTTP client and guard against a tiny local stub of the Responses API, so anyone can exercise
the full Grok code path without a key. The stub is not a model and its text is canned; the output labels it `mock-local-stub`.
Other modes: `template` (fully offline), `auto` (Grok if a key is set, otherwise template, and it says so).
More: `python3 -m s42demo list`, `run all`, `verify <ledger>`, `eval`, `python3 -m unittest discover -s tests -v`.

## What it is

[Stronghold42](https://stronghold42.com) is multi-agent decision support for trade-finance compliance (documentary credits).
Status as stated on the site: TRL 4, validated on synthetic cases. This repo is a runnable slice of the idea:

- **Deterministic agents** check a synthetic presentation: port of loading vs credit field 44E, latest shipment date,
  presentation period, invoice amount, and fuzzy screening against a fictional watchlist. An amendment agent *surfaces*
  an amendment on file and never applies it.
- A **deterministic adjudicator** turns findings into a *proposal* with fixed precedence (HOLD > DISCREPANCY > COMPLYING).
- A **hash-chained ledger** records every proposal, the explanation and the officer's decision. Edit one byte and `verify` fails.
- **Grok** writes the officer-facing explanation. It is **not** in the decision path.
- **ElevenLabs** (optional, hosted page) narrates a deterministic officer brief, can place a live counterparty call, and records a spoken sign-off. It is **not** in the decision path either: `s42demo/engine.py` stays free of any model or voice SDK.

## Architecture

```mermaid
flowchart LR
    C[Synthetic case<br/>credit + B/L + invoice + amendments] --> D[doc-check agent<br/>R01-R04, deterministic]
    C --> S[screening agent<br/>fuzzy match vs synthetic list]
    D --> A[amendment agent<br/>surfaces, never applies]
    A --> J
    D --> J[Adjudicator<br/>fixed precedence, no model]
    S --> J
    J -->|proposal + findings + evidence| X[Explainer: Grok 4.7<br/>xAI Responses API]
    X --> G{Number / date guard}
    G -->|pass| L
    G -->|"invented value: reject,<br/>use template"| L[(Hash-chained ledger)]
    J --> O[Officer<br/>ACCEPT / AMEND / REJECT + reason]
    X -.->|non-authoritative note| O
    O -->|decision + reason| L
```

## Where Grok is used, and why

| Step | Grok? |
| --- | --- |
| Rules R01-R04, screening, adjudication, proposal | **No.** Deterministic Python; same input, same output. |
| Plain-language explanation for the officer (`s42demo/explain.py`) | **Yes:** `grok-4.7` via `POST /v1/responses`. |
| Reading scanned documents (`s42demo/vision.py`, hosted page and `vision` CLI) | **Yes:** `grok-4.7` vision, strict JSON schema. Every value must be found by an independent OCR pass or it is excluded. |
| Grounding check of extracted values | **No.** Deterministic, against PaddleOCR output (`s42demo/ocr.py`). |
| Officer decision | **No.** A human (scripted and marked as such in the demo; `--officer prompt` for interactive). |
| Officer brief, live counterparty call, and spoken sign-off (`s42demo/voice.py`, routed by `api/run.py`) | **No LLM in the approval gate.** ElevenLabs TTS/STT and a Conversational AI agent sit outside the decision path. Brief text is a strict template of the deterministic findings. |

**Why Grok here:** an officer needs a short, readable note saying what the system proposes and which evidence matters, including
that an amendment on file may explain the discrepancy. Templates read stiffly and break on new finding types; a model reads the
structured findings and writes it. A compliance tool must not let that model *decide* or *invent facts*, so the model sits
behind the adjudicator and in front of a guard.

**Safeguards**

- Grok receives only structured findings and evidence, with instructions to add no facts and make or recommend no decision.
- **Guard:** if the text contains a number or date that is not in the facts it was given, it is rejected, the deterministic
  template is used instead, and the rejected text is kept in the ledger entry for inspection.
- The note is stored as an `EXPLAIN` ledger entry with `"authoritative": false`, tagged with the model and measured latency.
- No key, or a failed call: graceful fallback to the template, stated in the output (`--explain grok` makes it an error instead).
- `store: false`, `temperature: 0`, `reasoning.effort: low` (default; override with `XAI_REASONING_EFFORT`, `none` omits it), model `grok-4.7` (override with `XAI_MODEL`).
  Early live calls on `TC-SYN-44E` (default effort, longer prompt) took 15 to 54 s; with `low` and a tighter prompt the 15 calls below took 5 to 15 s.

## Measured results (live, `grok-4.7`)

`python3 -m s42demo eval --explain grok --plain --repeats 3` on 5 December 2026: 5 synthetic cases x 3 repeats = 15 live calls,
using the same plain-English instructions as the hosted page (`--plain`). Raw output, including every generated text, is in
[`docs/eval.json`](docs/eval.json).

| Check | Result |
| --- | --- |
| Number/date guard passed (no invented values) | **15 / 15** |
| Fell back to the template | 0 / 15 |
| Flagged findings whose evidence value appears in the note | 15 / 15 |
| Notes with no decision-recommending wording | 15 / 15 |
| Deterministic proposal identical to the template-only run | 15 / 15 |
| Latency of the whole non-streaming call, min / median / max | 5.1 s / 8.4 s / 14.8 s |
| Mean length | 23 words |

Latency here is the complete call. On the hosted page the answer streams, and Grok's first words arrived after 3.7 to 6.4 s (median 4.6 s) in 12 logged live runs.

An earlier run with the longer officer-facing instructions on the first four cases (4 x 3 = 12 calls) also passed the guard 12 / 12
(latency 6.0 / 9.3 / 17.0 s, mean 59.8 words); its raw output is kept in [`docs/eval-specialist-4cases.json`](docs/eval-specialist-4cases.json).

**Read these numbers for what they are.** n = 15, one run, five hand-written cases. The guard only checks digit tokens, so a
number written as a word ("six names") is not caught. "Evidence in the note" means the value string appears, not that the sentence is
well judged. "No decision wording" is a keyword check. Texts are sometimes slightly clumsy; read them in `docs/eval.json`.
This shows the integration behaves on these cases. It is not a benchmark and not evidence of accuracy in production.

A captured template-mode sample is in `examples/TC-SYN-44E.sample-output.txt`.

## The TC-SYN-44E walkthrough

Credit LC-SYN-042 gives **ROTTERDAM** in field 44E. The bill of lading says **ANTWERP**.

1. `doc-check-agent` proposes a discrepancy (R01) with both values as evidence.
2. `amendment-agent` notices an MT707 dated 2026-11-04 on file that adds Antwerp as a port of loading. It **surfaces** this; it does not clear the discrepancy.
3. The adjudicator proposes `DISCREPANCY_PROPOSED`. The explainer (Grok or template) summarises it for the officer.
4. The synthetic officer overrides (`REJECT` of the proposal) and records the reason. Every step is in the ledger.

This mirrors the worked example on <https://stronghold42.com>. The other cases cover a clean presentation, a late shipment
with an over-amount invoice, and a screening hold (a consignee name similar to a fictional watchlist entry).

`TC-SYN-PORT-01` is the simple default case on the hosted page: the same Rotterdam/Antwerp mismatch without an amendment on file, so the answer is easy to follow.

## Ledger

`runs/<case>.ledger.jsonl`: one JSON object per line (`seq, ts, actor, type, payload, prev_hash, hash`). Each hash covers the
whole entry including the previous hash, so changing any entry breaks `python3 -m s42demo verify`. Entry types:
`CASE_LOADED`, `PROPOSE`, `ADJUDICATE`, `EXPLAIN`, `DECIDE`. `CASE_LOADED` records `"llm_in_decision_path": false`.
The hosted voice sign-off appends `OFFICER_SIGNOFF` (`actor: officer`) with the PII-redacted transcript, word timestamps,
and SHA-256 of the in-memory audio; the audio itself is never written to disk.

## Limits (read before judging this)

- A simplified subset of rules for demonstration. Rule references (UCP 600 Art. 14(c), 14(d), 20(a)(ii), 30(b), 10) are
  pointers to check against the ICC text, not a faithful implementation.
- Synthetic, hand-written cases; no real SWIFT parsing. Scan reading is shown on four generated synthetic scans (see the
  vision section for what its grounding does and does not prove).
- The screening agent uses a simple string-similarity threshold (0.85) against a fictional list. It is a demonstration of
  the *hold-for-human* pattern, not a screening tool.
- Hash-chaining makes edits detectable; it is not a trusted-timestamp or access-control system.
- No customer, bank or partner data has been used.

Released under the MIT License (see `LICENSE`).

## Hosted demo (`web/`, `api/run.py`)

The page at <https://stronghold42.com/grok-demo/> (also served from its own Vercel project at <https://stronghold42-demo.vercel.app>; the stronghold42 project proxies `/grok-demo/*` to it with a routing rule, and every URL in the page is relative so both addresses work) is `web/index.html` (plain-language front page; `web/classic.html` is the technical view) plus one Vercel Python function, `api/run.py`
(plain ASGI, no web framework). It reuses the same `s42demo` engine and guard and streams NDJSON events: deterministic
findings and proposal, the Grok note token by token (`stream: true` on the Responses API), the guard verdict, and a
hash-chained ledger for the run. The xAI key is a Vercel sensitive environment variable, used server-side only.

Cost protection: `max_output_tokens: 300`, a 45 s upstream timeout, and rate limits of 10 live runs per visitor per hour
and 120 per function instance per hour, enforced exactly per instance and additionally through Vercel Runtime Cache
across instances (300 live runs per hour demo-wide). Runtime Cache is eventually consistent, so across instances the
per-visitor limit is best effort; on Vercel the function installs `vercel-cache` (the `hosted` dependency group), and
without it the per-instance limiter still applies. `GET /api/run?diag=1` reports which backend is active. When the limit is hit, the key is absent, or the
call fails, the page replays the last good live Grok note for that case (seeded from `docs/eval.json`, labelled as cached),
or the local mock if there is none. The tamper test appends a planted sentence with a fake date and amount to the model's
output before the guard runs, so the rejection you see is the real guard code.

The scan-reading step (`GET /api/run?vision=PORT|CLEAN[&misread=1|&trick=1]`, `POST /api/run?vision=upload`) has its own caps:
6 live scan reads per visitor per hour and 60 demo-wide (per instance exactly, across instances best effort),
`max_output_tokens: 6000` per scan (reasoning included), a 50 s deadline per scan with at most one backup request,
uploads limited to PNG/JPEG/WebP up to 4 MB (checked by header and magic bytes, decoded with a pixel limit, re-encoded,
never stored or logged). When no live read is possible, the sample scans use the last good live reading from
`docs/eval.json` (shown on the page as a labelled "Replay", never as live), still grounded by the live OCR; the same
labelled replay is used for one scan if its live call fails. Uploads need a live read and are refused politely.
`trick=1` replaces Grok's reading of the shipping document's port with HAMBURG, GERMANY and of the contract amount with
987,654.00, and appends a fake payment sentence to Grok's note; the OCR check and the guard are unchanged.

### Voice (optional)

After a verdict, the plain-language page can **Hear officer brief** (`POST api/voice?action=brief`), **Call counterparty (Live)**
(`GET api/voice?action=token`, WebRTC via `@elevenlabs/client`), and **Speak sign-off**
(`POST api/voice?action=signoff`). Brief text is rendered from the structured findings by `s42demo/brief.py` (no model).
Generated MP3s are cached by `(case_id, text_sha256, voice_id)`. The live call mints a short-lived conversation token
server-side; the browser never sees the ElevenLabs API key. The agent can highlight a scan field or open the clean-upload
flow through client tools. Sign-off audio is hashed in memory and transcribed with Scribe; the redacted transcript is
chained onto the run ledger. If `ELEVENLABS_API_KEY` is unset, brief and sign-off return HTTP 503. If the key or
`ELEVENLABS_AGENT_ID` is unset, the token endpoint returns HTTP 503 and the rest of the demo is unchanged.

| Variable | Purpose |
| --- | --- |
| `ELEVENLABS_API_KEY` | Server-side key. Unset → voice degrades with a 503; core demo still works. |
| `ELEVENLABS_AGENT_ID` | Counterparty Conversational AI agent. Required with the API key to mint a WebRTC token. |
| `ELEVENLABS_VOICE_ID` | TTS voice. Default: stock Rachel `21m00Tcm4TlvDq8ikWAM`. |
| `ELEVENLABS_BASE_URL` | Default `https://api.elevenlabs.io`. EU residency: `https://api.eu.residency.elevenlabs.io`. |
| `ELEVENLABS_ZRM` | Default `false`. Set `true` only with an Enterprise key to send `enable_logging=false`. |

See [`.env.example`](.env.example). Voice stays in `s42demo/voice.py`. `vercel.json` rewrites `/api/voice` to the single
Python function `api/run.py`, which dispatches `action=brief`, `action=signoff` and `action=token`.

## Layout

```
s42demo/engine.py     agents + adjudicator (deterministic)
s42demo/explain.py    Grok explanation layer, template fallback, number guard
s42demo/ledger.py     hash-chained ledger + verifier
s42demo/pipeline.py   wiring, officer step
s42demo/vision.py     Grok vision extraction (JSON schema), OCR grounding, cross-document checks
s42demo/ocr.py        independent OCR: PaddleOCR PP-OCRv6 small ONNX models (s42demo/models/, Apache-2.0)
s42demo/cli.py        command line (run, verify, list, eval, vision, vision-eval)
s42demo/mockserver.py local stub of the Responses API for --explain mock
data/cases/           synthetic cases   data/synthetic_watchlist.json   fictional list
s42demo/brief.py      deterministic officer-brief template (no model)
s42demo/voice.py      ElevenLabs TTS brief, STT sign-off, WebRTC token mint (stdlib only; outside the approval gate)
api/run.py            hosted demo endpoint (Vercel Python function, streaming; also serves /api/voice)
web/index.html        hosted demo page (plain-language)   web/classic.html  technical view, text flow, upload
web/scans/            synthetic scans (tools/make_scans.py)
tests/test_demo.py    unit tests (incl. mock xAI server, hosted endpoint)
tests/test_voice.py   voice brief, mocked ElevenLabs handlers, OFFICER_SIGNOFF ledger chain
tools/record_demo.py  terminal recorder (pty -> GIF/MP4); tools/tour.sh is the longer take
docs/                 demo.gif, vision.gif, demo.mp4, tour.mp4, eval.json (5 cases + "vision"), eval-specialist-4cases.json (earlier run)
```
