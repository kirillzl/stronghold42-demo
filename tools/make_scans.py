"""Generate the SYNTHETIC "scanned" trade documents used by the vision demo (web/scans/*.jpg).

Every party, vessel, address and number is fictional. Each page carries a SYNTHETIC watermark and banner.
Deterministic: fixed random seeds, so re-running reproduces the same images.
Requires Pillow + numpy (dev only). Run: python tools/make_scans.py
"""
from __future__ import annotations

import json
import math
import random
import zlib
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "web" / "scans"
FD = "/usr/share/fonts/truetype/dejavu/"
W, H = 1240, 1480  # 8.3 x 9.9 in at 150 dpi: the whole document, no empty lower third
DY = 54            # content starts below the letterhead band


def font(name, size):
    return ImageFont.truetype(FD + name, size)


SERIF, SERIF_B = "DejaVuSerif.ttf", "DejaVuSerif-Bold.ttf"
MONO, MONO_B = "DejaVuSansMono.ttf", "DejaVuSansMono-Bold.ttf"
SANS, SANS_B = "DejaVuSans.ttf", "DejaVuSans-Bold.ttf"

CONTRACTS = {
    "SC-PORT": dict(no="SYN-SC-2026-101", date="2 October 2026",
                    seller=["Sample Exporter GmbH", "Industriestrasse 1, Musterstadt (fictional)"],
                    buyer=["Example Importer Ltd", "1 Example Road, Example City (fictional)"],
                    goods="500 MT Durum Wheat Semolina, packed in 25 kg bags",
                    price="EUR 500.00 per MT", amount="EUR 250,000.00",
                    pol="ROTTERDAM, NETHERLANDS", pod="MOMBASA, KENYA",
                    latest="30 November 2026", incoterm="FOB Rotterdam", lc="LC-SYN-101"),
    "SC-CLEAN": dict(no="SYN-SC-2026-102", date="9 October 2026",
                     seller=["Synthetica Mills B.V.", "Demostraat 7, Voorbeeldstad (fictional)"],
                     buyer=["Demo Foods Trading Ltd", "22 Sample Lane, Testville (fictional)"],
                     goods="320 MT Rolled Oats, packed in 50 kg bags",
                     price="USD 550.00 per MT", amount="USD 176,000.00",
                     pol="ROTTERDAM, NETHERLANDS", pod="DURBAN, SOUTH AFRICA",
                     latest="15 December 2026", incoterm="FOB Rotterdam", lc="LC-SYN-102"),
}
BLS = {
    "BL-PORT": dict(no="SYN-BL-88412", shipper=["Sample Exporter GmbH", "Industriestrasse 1, Musterstadt"],
                    consignee=["Example Importer Ltd", "1 Example Road, Example City"],
                    notify="SAME AS CONSIGNEE", vessel="MV SYNTHETIC PIONEER", voyage="044N",
                    pol="ANTWERP, BELGIUM", pod="MOMBASA, KENYA",
                    goods=["500 MT Durum Wheat Semolina", "20,000 bags of 25 kg each", "Contract SYN-SC-2026-101"],
                    onboard="12 November 2026", issue="ANTWERP, 12 November 2026"),
    "BL-CLEAN": dict(no="SYN-BL-90217", shipper=["Synthetica Mills B.V.", "Demostraat 7, Voorbeeldstad"],
                     consignee=["Demo Foods Trading Ltd", "22 Sample Lane, Testville"],
                     notify="SAME AS CONSIGNEE", vessel="MV DEMO HORIZON", voyage="117S",
                     pol="ROTTERDAM, NETHERLANDS", pod="DURBAN, SOUTH AFRICA",
                     goods=["320 MT Rolled Oats", "6,400 bags of 50 kg each", "Contract SYN-SC-2026-102"],
                     onboard="3 December 2026", issue="ROTTERDAM, 3 December 2026"),
}


def banner(d):
    d.rectangle([0, 0, W, 44], fill=(255, 236, 236))
    d.text((W // 2, 22), "SYNTHETIC SAMPLE  \u00b7  FICTIONAL PARTIES  \u00b7  NOT A REAL DOCUMENT",
           font=font(SANS_B, 20), fill=(170, 30, 30), anchor="mm")


def letterhead(d, name, tagline):
    """Crisp fictional letterhead: a simple geometric mark, the company name, a thin rule."""
    navy = (28, 42, 96)
    d.rounded_rectangle([70, 62, 118, 110], radius=10, fill=navy)
    for i, dx in enumerate((-9, 0, 9)):          # three stylised grain ears
        d.line([(94 + dx, 100), (94 + dx, 76 + abs(dx) // 3)], fill="white", width=3)
        d.ellipse([90 + dx, 70 + abs(dx) // 3, 98 + dx, 84 + abs(dx) // 3], fill="white")
    d.text((134, 70), name.upper(), font=font(SANS_B, 25), fill=navy)
    d.text((134, 98), tagline, font=font(SANS, 17), fill=(90, 90, 100))
    d.line([70, 124, W - 70, 124], fill=navy, width=2)


def signature(d, x, y, seed):
    r = random.Random(seed)
    pts, cx = [], x
    for i in range(40):
        cx += r.randint(3, 8)
        pts.append((cx, y + int(18 * math.sin(i * 0.9 + r.random())) + r.randint(-6, 6)))
    d.line(pts, fill=(30, 40, 110), width=3, joint="curve")


def contract(c):
    base = Image.new("RGB", (W, H), "white")
    im = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(im)
    d.text((W // 2, 120), "SALES CONTRACT", font=font(SERIF_B, 46), fill="black", anchor="mm")
    d.text((W // 2, 172), f"Contract No. {c['no']}    Date: {c['date']}", font=font(SERIF, 24), fill="black", anchor="mm")
    y = 240
    f, fb = font(SERIF, 25), font(SERIF_B, 25)
    for label, lines in (("SELLER:", c["seller"]), ("BUYER:", c["buyer"])):
        d.text((110, y), label, font=fb, fill="black")
        for ln in lines:
            d.text((300, y), ln, font=f, fill="black")
            y += 36
        y += 18
    d.line([110, y, W - 110, y], fill="black", width=2)
    y += 30
    rows = [("1. Goods:", c["goods"]), ("2. Unit price:", c["price"]),
            ("3. Total contract amount:", c["amount"]), ("4. Delivery terms:", c["incoterm"] + " (Incoterms 2020)"),
            ("5. Port of Loading:", c["pol"]), ("6. Port of Discharge:", c["pod"]),
            ("7. Latest shipment date:", c["latest"]),
            ("8. Payment:", f"Irrevocable documentary credit {c['lc']}, at sight"),
            ("9. Documents:", "Full set of clean on board bills of lading,"), ("", "commercial invoice, packing list"),
            ("10. Law:", "This synthetic sample is for demonstration only")]
    for k, v in rows:
        d.text((110, y), k, font=fb, fill="black")
        d.text((520, y), v, font=f, fill="black")
        y += 52
    y += 70
    for x, who, nm in ((110, "For the Seller", c["seller"][0]), (690, "For the Buyer", c["buyer"][0])):
        signature(d, x + 10, y + 20, zlib.crc32(nm.encode()) % 1000)
        d.line([x, y + 60, x + 420, y + 60], fill="black", width=1)
        d.text((x, y + 70), who, font=font(SERIF, 21), fill="black")
        d.text((x, y + 100), nm + " (synthetic)", font=font(SERIF, 21), fill="black")
    base.paste(im, (0, DY))
    d = ImageDraw.Draw(base)
    banner(d)
    letterhead(d, c["seller"][0], "Grain & commodity trading  \u00b7  fictional company")
    return base


def box(d, xy, label, lines, fsize=24):
    x0, y0, x1, y1 = xy
    d.rectangle(xy, outline="black", width=2)
    d.text((x0 + 12, y0 + 8), label, font=font(SANS, 17), fill=(60, 60, 60))
    y = y0 + 36
    for ln in lines:
        d.text((x0 + 14, y), ln, font=font(MONO_B, fsize), fill="black")
        y += fsize + 10


def bill(b):
    base = Image.new("RGB", (W, H), "white")
    im = Image.new("RGB", (W, H), "white")
    d = ImageDraw.Draw(im)
    L, R, M = 70, W - 70, 640
    box(d, (L, 70, M, 230), "Shipper", b["shipper"])
    d.rectangle((M, 70, R, 230), outline="black", width=2)
    d.text((M + 20, 90), "BILL OF LADING", font=font(SANS_B, 40), fill="black")
    d.text((M + 20, 145), f"B/L No. {b['no']}", font=font(MONO_B, 26), fill="black")
    d.text((M + 20, 188), "Original - Port to Port Shipment", font=font(SANS, 19), fill="black")
    box(d, (L, 230, M, 390), "Consignee", b["consignee"])
    box(d, (M, 230, R, 390), "Notify Party", [b["notify"]])
    box(d, (L, 390, M, 500), "Ocean Vessel / Voyage No.", [f"{b['vessel']} / {b['voyage']}"])
    box(d, (M, 390, R, 500), "Port of Loading", [b["pol"]])
    box(d, (L, 500, M, 610), "Port of Discharge", [b["pod"]])
    box(d, (M, 500, R, 610), "Freight", ["PREPAID"])
    box(d, (L, 610, R, 900), "Description of Goods", b["goods"] + ["SHIPPED IN APPARENT GOOD ORDER AND CONDITION"], fsize=26)
    box(d, (L, 900, M, 1010), "Shipped on Board Date", [b["onboard"]])
    box(d, (M, 900, R, 1010), "Place and Date of Issue", [b["issue"]])
    box(d, (L, 1010, R, 1180), "Number of Original B/Ls", ["THREE (3)"])
    d.text((L + 14, 1210), "Signed as carrier: Synthetic Ocean Lines (fictional carrier)", font=font(SANS, 20), fill="black")
    signature(d, L + 40, 1290, zlib.crc32(b["no"].encode()) % 1000)
    d.line([L, 1330, L + 460, 1330], fill="black", width=1)
    d.text((L, 1340), "Master / Agent (synthetic)", font=font(SANS, 19), fill="black")
    base.paste(im, (0, DY + 4))
    d = ImageDraw.Draw(base)
    banner(d)
    letterhead(d, "Synthetic Ocean Lines", "Fictional carrier  \u00b7  port to port")
    return base


def scanify(im, seed, angle):
    r = np.random.default_rng(seed)
    # watermark
    wm = Image.new("RGBA", im.size, (0, 0, 0, 0))
    wd = ImageDraw.Draw(wm)
    wd.text((W // 2, H // 2), "SYNTHETIC", font=font(SANS_B, 190), fill=(220, 40, 40, 46), anchor="mm")
    wm = wm.rotate(35, resample=Image.BICUBIC, center=(W // 2, H // 2))
    im = Image.alpha_composite(im.convert("RGBA"), wm).convert("RGB")
    # paper tint, rotation, blur, noise, specks, vignette
    im = im.rotate(angle, resample=Image.BICUBIC, expand=False, fillcolor=(236, 233, 224))
    im = im.filter(ImageFilter.GaussianBlur(0.7))
    a = np.asarray(im).astype(np.float32)
    a = a * np.array([0.97, 0.955, 0.92]) + 4
    a += r.normal(0, 9, a.shape[:2])[..., None]
    yy, xx = np.mgrid[0:H, 0:W]
    v = 1 - 0.10 * (((xx - W / 2) / (W / 2)) ** 2 + ((yy - H / 2) / (H / 2)) ** 2)
    a *= v[..., None]
    for _ in range(70):
        y, x = r.integers(0, H), r.integers(0, W)
        a[max(0, y - 1):y + 2, max(0, x - 1):x + 2] *= 0.6
    return Image.fromarray(np.clip(a, 0, 255).astype(np.uint8))


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    manifest = []
    specs = [("SC-PORT", contract(CONTRACTS["SC-PORT"]), 1.1), ("BL-PORT", bill(BLS["BL-PORT"]), -0.8),
             ("SC-CLEAN", contract(CONTRACTS["SC-CLEAN"]), -1.3), ("BL-CLEAN", bill(BLS["BL-CLEAN"]), 0.7)]
    for i, (name, im, ang) in enumerate(specs):
        out = scanify(im, 42 + i, ang)
        p = OUT / f"{name}.jpg"
        out.save(p, quality=72, optimize=True)
        manifest.append({"file": p.name, "bytes": p.stat().st_size})
    print(json.dumps(manifest))


if __name__ == "__main__":
    main()
