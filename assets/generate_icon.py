#!/usr/bin/env python3
"""Gera o logo do CLI Proxy (1024px) e o AppIcon.icns do macOS."""
import shutil
import subprocess
import tempfile
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parents[1]
OUT_PNG = ROOT / "assets" / "cli-proxy-logo.png"
OUT_ICNS = ROOT / "proxy-tray" / "assets" / "AppIcon.icns"
S = 2048


def lerp(a, b, t):
    return tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3))


def make_logo():
    cx = cy = S // 2
    # sombra
    shadow = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle([160, 205, 1945, 1990], radius=440, fill=(0, 0, 0, 105))
    shadow = shadow.filter(ImageFilter.GaussianBlur(46))
    # corpo com gradiente vertical escuro
    body = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    bd = ImageDraw.Draw(body)
    top, bottom = (43, 48, 57), (16, 19, 25)
    for y in range(S):
        bd.line([(0, y), (S, y)], fill=(*lerp(top, bottom, y / S), 255))
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle([112, 112, 1936, 1936], radius=420, fill=255)
    body.putalpha(mask)
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    img.alpha_composite(shadow)
    img.alpha_composite(body)
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([118, 118, 1930, 1930], radius=414, outline=(255, 255, 255, 58), width=7)
    # nos: angulo -> (cor externa, cor do miolo)
    import math
    dist, node_r = 572, 136
    specs = [
        ((59, 130, 246), (255, 255, 255)),
        ((52, 199, 89), (255, 255, 255)),
        ((255, 159, 10), (255, 255, 255)),
        ((175, 82, 222), (255, 255, 255)),
        ((255, 100, 130), (255, 255, 255)),
        ((232, 238, 245), (38, 44, 54)),
    ]
    nodes = []
    for i in range(6):
        a = math.radians(-90 + 60 * i)
        nodes.append((cx + dist * math.cos(a), cy + dist * math.sin(a)))
    # raios + pacotinhos de dados
    for nx, ny in nodes:
        d.line([(cx, cy), (nx, ny)], fill=(226, 233, 243, 205), width=56)
        for frac in (0.42, 0.68):
            px, py = cx + (nx - cx) * frac, cy + (ny - cy) * frac
            d.ellipse([px - 21, py - 21, px + 21, py + 21], fill=(255, 255, 255, 165))
    # reflexo suave no topo
    hl = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(hl).ellipse([380, 180, 1420, 800], fill=(255, 255, 255, 13))
    hl = hl.filter(ImageFilter.GaussianBlur(70))
    hl.putalpha(ImageChops.multiply(hl.split()[3], mask))
    img.alpha_composite(hl)
    d = ImageDraw.Draw(img)
    # nos dos provedores
    for (nx, ny), (outer, inner) in zip(nodes, specs):
        d.ellipse([nx - node_r, ny - node_r, nx + node_r, ny + node_r], fill=(*outer, 255))
        d.ellipse([nx - 56, ny - 56, nx + 56, ny + 56], fill=(*inner, 255))
    # hub central (o roteador)
    d.ellipse([cx - 252, cy - 252, cx + 252, cy + 252], fill=(34, 197, 94, 255))
    d.ellipse([cx - 104, cy - 104, cx + 104, cy + 104], fill=(248, 250, 252, 255))
    d.ellipse([cx - 48, cy - 48, cx + 48, cy + 48], fill=(22, 30, 26, 255))
    return img.resize((1024, 1024), Image.LANCZOS)


def main():
    OUT_PNG.parent.mkdir(parents=True, exist_ok=True)
    OUT_ICNS.parent.mkdir(parents=True, exist_ok=True)
    logo = make_logo()
    logo.save(OUT_PNG)
    with tempfile.TemporaryDirectory() as td:
        iconset = Path(td) / "AppIcon.iconset"
        iconset.mkdir()
        sizes = [(16, "icon_16x16.png"), (32, "icon_16x16@2x.png"), (32, "icon_32x32.png"),
                 (64, "icon_32x32@2x.png"), (128, "icon_128x128.png"), (256, "icon_128x128@2x.png"),
                 (256, "icon_256x256.png"), (512, "icon_256x256@2x.png"), (512, "icon_512x512.png"),
                 (1024, "icon_512x512@2x.png")]
        for px, name in sizes:
            (logo if px == 1024 else logo.resize((px, px), Image.LANCZOS)).save(iconset / name)
        subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(OUT_ICNS)], check=True)
    print(f"logo:  {OUT_PNG}")
    print(f"icns:  {OUT_ICNS}")


if __name__ == "__main__":
    main()
