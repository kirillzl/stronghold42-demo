# Notes for the xAI team from building Stronghold42 on grok-4.7

I'm Kyrill (Kyrylo Zlobenko). These are builder notes from putting `grok-4.7` behind a live, auditable document-reading demo. Every figure below is from logged runs in [`docs/eval.json`](eval.json).

## What I built

The demo has `grok-4.7` read a synthetic sales contract and bill of lading. An independent OCR pass must find every value on the page before any check uses it, plain rules compare the papers, a guard rejects numbers or dates in Grok's note that are not in the evidence, and a human decides Pay or Hold. Live demo: https://stronghold42.com/grok-demo/

## What worked well

Strict structured output via the Responses API (`text.format: json_schema`, `strict: true`) was reliable. In 20 live vision calls on 6 December 2026 (four synthetic scans × five repeats, `reasoning.effort: low`) every call parsed, document type was correct 20/20, and 160/160 fields matched the printed values. Planted misreads (Hamburg) were rejected 10/10, and 48/48 other planted values were rejected.

The hosted page streams the note on the same API. In 12 logged live runs on 5 December 2026, Grok's first words arrived in 3.7–6.4 s (median 4.6 s). A 15-call text-note eval the same day (`--plain`, non-streaming) passed the number/date guard 15/15, with whole-call latency 5.1 / 8.4 / 14.8 s (min / median / max).

Setting `reasoning.effort` to `low` and shortening prompts helped a lot. Early live text calls on `TC-SYN-44E` at default effort, with a longer prompt, took 15–54 s; the 15-call eval above took 5–15 s. On vision, cutting the instructions from a rule list to one paragraph on 6 December 2026 kept the same accuracy and shortened the tail from 3.7 / 5.5 / 26.0 s (contracts median 16.6 s) to 2.8 / 4.6 / 7.4 s (contracts median 5.2 s; bills of lading median 3.6 s).

## Friction and findings

**Grok's own bounding boxes were not usable for highlighting.** We asked for them at first. They were imprecise, and asking for them made calls slower, so the box on the page is now the OCR match for that value. A tight, field-localized box (or a crop) from the model would make a grounded UI much easier.

**Latency still has a long tail.** `s42demo/vision.py` comments on this directly: if a scan has no answer after 10 s, the hosted page sends one identical backup request, with a 50 s deadline. The vision eval numbers above are single calls, without that hedge. More predictable p95 latency, or a documented "fast" vision setting, would help interactive demos.

**Wording in the note is sticky.** In the 15 `--plain` notes, 6 said "port of loading" and 5 wrote place names in all caps (`ANTWERP`, `ROTTERDAM`). (One of the 15 used title case.) The current front-page vision flow uses tighter everyday instructions that ask for "ships from" / "ships to" and "Rotterdam, not ROTTERDAM". I have not re-run the 15-call eval on that prompt, so I don't claim it is fixed. Stronger following of style instructions would reduce that prompt work.

**The grounding check proves a value is printed somewhere on the page, not that it came from the right box.** A port copied from the wrong field would still verify. That is a known limit of the current design, not a model scoring miss.

## The open problem: one-letter swaps

I planted one-letter name changes (for example `ROTUERDAM` for `ROTTERDAM`) against each scan's OCR. The check rejected 0 of 12. The letter budget that absorbs OCR noise (0 edits under 8 characters, 1 under 20, 2 from 20 up) also absorbs a typo-sized fabrication.

Two directions I'd try next, and I'd value your view:

1. Exact letter match for proper nouns (ports, party names), keeping the noise budget only for long descriptive fields.
2. Label-aware grounding: the value has to sit in the OCR region for the expected label, which would also close the "wrong box" gap.

A one-character adversarial test in official vision evals would make this limit visible to more builders.

## How to reproduce

Live calls need `XAI_API_KEY`. Raw outputs, including every generated note and extraction, are in [`docs/eval.json`](eval.json).

```bash
# Vision eval (20 live grok-4.7 calls) and the planted one-letter probes
python3 -m s42demo vision-eval --repeats 5

# Single mismatch case, with a planted Hamburg misread
python3 -m s42demo vision PORT --misread

# Text-note eval (15 live calls, number/date guard)
python3 -m s42demo eval --explain grok --plain --repeats 3
```
