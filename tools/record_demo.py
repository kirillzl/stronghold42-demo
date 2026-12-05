#!/usr/bin/env python3
"""Capture a real terminal session of a command in a pty and render it to GIF + MP4 (no asciinema needed).

  python3 tools/record_demo.py --out docs/demo -- python3 -m s42demo run TC-SYN-44E --explain grok --color always

What is real: the command is actually executed and its output and timings are captured.
What is cosmetic: the typed-command animation, lines of one burst revealed 45 ms apart, and waits longer than
--max-wait seconds shortened to that length. The real latency is printed by the tool itself in the output.
Safety: the recording aborts if the value of XAI_API_KEY (if set) appears anywhere in the captured output.
Requires Pillow and ffmpeg.
"""
from __future__ import annotations

import argparse
import fcntl
import os
import pty
import re
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import time
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

BG, FG, DIM = (13, 17, 23), (201, 209, 217), (125, 133, 144)
PAL = {31: (255, 123, 114), 32: (126, 231, 135), 33: (227, 179, 65), 34: (121, 192, 255), 35: (210, 168, 255),
       36: (121, 192, 255), 37: FG}
FONT_R = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"
FONT_B = "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf"


def capture(cmd, cols, env):
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 50, cols, 0, 0))
    p = subprocess.Popen(cmd, stdin=slave, stdout=slave, stderr=slave, env=env, close_fds=True)
    os.close(slave)
    t0, chunks = time.monotonic(), []
    while True:
        r, _, _ = select.select([master], [], [], 0.05)
        if r:
            try:
                data = os.read(master, 65536)
            except OSError:
                break
            if not data:
                break
            chunks.append((time.monotonic() - t0, data.decode("utf-8", "replace").replace("\r", "")))
        elif p.poll() is not None:
            break
    p.wait()
    return chunks, p.returncode


SGR = re.compile(r"\x1b\[([0-9;]*)m")


def parse(text, state):
    """-> list of lines (each a list of (char, fg, bold)) appended to; state is mutable [fg, bold, dim]."""
    out, i = [], 0
    for m in SGR.finditer(text):
        out.append(("t", text[i:m.start()], tuple(state)))
        for code in (m.group(1) or "0").split(";"):
            c = int(code or 0)
            if c == 0: state[:] = [None, False, False]
            elif c == 1: state[1] = True
            elif c == 2: state[2] = True
            elif c == 22: state[1] = state[2] = False
            elif 30 <= c <= 37: state[0] = c
            elif c == 39: state[0] = None
        i = m.end()
    out.append(("t", text[i:], tuple(state)))
    return out


def render(lines, rows, cols, fonts, dims, title):
    (cw, lh), (W, H), pad, bar = dims
    im = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(im)
    d.rectangle([0, 0, W, bar], fill=(22, 27, 34))
    for k, col in enumerate([(255, 95, 86), (255, 189, 46), (39, 201, 63)]):
        d.ellipse([pad + k * 22, 10, pad + k * 22 + 12, 22], fill=col)
    d.text((W // 2, 16), title, fill=DIM, font=fonts[0], anchor="mm")
    y = bar + pad
    for line in lines[-rows:]:
        x = pad
        for ch, fg, bold, dim in line:
            color = DIM if dim and fg is None else (PAL.get(fg, FG))
            if dim and fg is not None:
                color = tuple(int(v * 0.75) for v in color)
            d.text((x, y), ch, fill=color, font=fonts[1 if bold else 0])
            x += cw
        y += lh
    return im


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="output path without extension")
    ap.add_argument("--cols", type=int, default=100)
    ap.add_argument("--max-wait", type=float, default=2.2)
    ap.add_argument("--rows", type=int, default=0, help="viewport rows (default: fit the whole session, max 52)")
    ap.add_argument("--title", default="stronghold42-demo")
    ap.add_argument("--shown-command", help="command text to display (default: the real one)")
    ap.add_argument("cmd", nargs=argparse.REMAINDER)
    a = ap.parse_args()
    cmd = a.cmd[1:] if a.cmd and a.cmd[0] == "--" else a.cmd
    env = dict(os.environ, COLUMNS=str(a.cols), FORCE_COLOR="1")
    chunks, rc = capture(cmd, a.cols, env)
    key = os.environ.get("XAI_API_KEY", "").strip()
    raw = "".join(c for _, c in chunks)
    if key and key in raw:
        sys.exit("ABORT: API key value found in captured output; nothing written")
    if rc != 0:
        sys.exit(f"command exited {rc}; nothing written")

    # build timeline of (time, lines-snapshot)
    shown = a.shown_command or " ".join(cmd)
    lines: list[list] = [[]]
    events = []  # (time_offset, snapshot)
    def snap():
        return [list(l) for l in lines]
    def put(text, style):
        for ch in text:
            if ch == "\n":
                lines.append([])
            else:
                lines[-1].append((ch, style[0], style[1], style[2]))
    t = 0.0
    prompt_style = (36, True, False)
    put("$ ", (32, True, False)); events.append((t, snap()))
    for ch in shown:
        put(ch, (None, False, False)); t += 0.035; events.append((t, snap()))
    t += 0.5; put("\n", (None, False, False)); events.append((t, snap()))
    state = [None, False, False]
    prev = None
    for ts, text in chunks:
        gap = 0 if prev is None else ts - prev
        prev = ts
        t += min(gap, a.max_wait) if gap > 0.3 else gap
        pieces = text.split("\n")
        for n, piece in enumerate(pieces):
            for kind, seg, st in parse(piece, state):
                put(seg, (st[0], st[1], st[2]))
            if n < len(pieces) - 1:
                put("\n", (None, False, False))
                t += 0.045
                events.append((t, snap()))
        events.append((t, snap()))
    t += 4.0
    events.append((t, snap()))

    rows = a.rows or min(max(len(e[1]) for e in events) + 1, 52)
    fonts = (ImageFont.truetype(FONT_R, 15), ImageFont.truetype(FONT_B, 15))
    cw = int(fonts[0].getlength("M")) + 0
    lh, pad, bar = 21, 18, 34
    W, H = cw * a.cols + 2 * pad, lh * rows + 2 * pad + bar
    W += W % 2; H += H % 2
    dims = ((cw, lh), (W, H), pad, bar)

    tmp = Path(tempfile.mkdtemp())
    concat, last = [], None
    for i, (ts, snapshot) in enumerate(events):
        nxt = events[i + 1][0] if i + 1 < len(events) else ts + 0.1
        dur = max(nxt - ts, 0.02)
        if dur < 0.03 and i + 1 < len(events):   # skip zero-length intermediates
            continue
        f = tmp / f"f{i:05d}.png"
        render(snapshot, rows, a.cols, fonts, dims, a.title).save(f)
        concat += [f"file '{f}'", f"duration {dur:.3f}"]
    concat.append(f"file '{f}'")
    (tmp / "list.txt").write_text("\n".join(concat) + "\n")
    out = Path(a.out); out.parent.mkdir(parents=True, exist_ok=True)
    vf = "fps=15,scale=1100:-2:flags=lanczos"
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(tmp / "list.txt"),
                    "-vf", f"{vf},split[a][b];[a]palettegen=max_colors=64[p];[b][p]paletteuse=dither=none", str(out.with_suffix(".gif"))], check=True)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(tmp / "list.txt"),
                    "-vf", "fps=30,scale=1100:-2:flags=lanczos,format=yuv420p", "-c:v", "libx264", "-crf", "20", "-movflags", "+faststart",
                    str(out.with_suffix(".mp4"))], check=True)
    last_png = tmp / f"f{len(events)-1:05d}.png"
    pngs = sorted(tmp.glob("f*.png"))
    shutil.copy(pngs[-1], out.with_suffix(".png"))
    print(f"wrote {out.with_suffix('.gif')} ({out.with_suffix('.gif').stat().st_size//1024} KB), "
          f"{out.with_suffix('.mp4').name} ({out.with_suffix('.mp4').stat().st_size//1024} KB), {out.with_suffix('.png').name}; "
          f"real duration of the command: {chunks[-1][0]:.1f}s")
    shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
