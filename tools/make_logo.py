# -*- coding: utf-8 -*-
"""OpenIris 设备工具 logo：来源是透明底黑白萌猫抱扳手

流程：
  源 PNG（透明底 1254×1254）→ 裁到内容框 → 白色圆角矩形底（半径 22%，4× 超采样抗锯齿）
  → assets/OpenIrisDeviceTool.png（512 预览/备用）
  → assets/OpenIrisDeviceTool.ico（7 帧：≤128 用 BMP 帧，256 用 PNG 帧）

用法：python tools/make_logo.py
"""
from __future__ import annotations

import io
import os
import struct
import sys

from PIL import Image, ImageDraw

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# 源图：透明底 logo PNG（可用环境变量 OIDT_LOGO_SRC 指定任意路径）
SRC = os.environ.get("OIDT_LOGO_SRC") or os.path.join(ROOT, "assets", "logo_source.png")
ASSETS = os.path.join(ROOT, "assets")
NAME = "OpenIrisDeviceTool"
SIZES = [16, 24, 32, 48, 64, 128, 256]
TILE = 1024
RADIUS_RATIO = 0.22      # 圆角半径 = 边长 × 22%
PAD_RATIO = 0.08         # 内容四周留白
SS = 4                   # 圆角遮罩超采样


def make_tile() -> Image.Image:
    logo = Image.open(SRC).convert("RGBA")
    bbox = logo.getbbox()
    if bbox:
        logo = logo.crop(bbox)

    inner = int(TILE * (1 - 2 * PAD_RATIO))
    scale = min(inner / logo.width, inner / logo.height)
    nw, nh = max(1, round(logo.width * scale)), max(1, round(logo.height * scale))
    logo = logo.resize((nw, nh), Image.LANCZOS)

    big = Image.new("L", (TILE * SS, TILE * SS), 0)
    ImageDraw.Draw(big).rounded_rectangle(
        [0, 0, TILE * SS - 1, TILE * SS - 1], radius=int(TILE * SS * RADIUS_RATIO), fill=255)
    mask = big.resize((TILE, TILE), Image.LANCZOS)

    base = Image.new("RGBA", (TILE, TILE), (255, 255, 255, 255))
    base.putalpha(mask)
    base.alpha_composite(logo, ((TILE - nw) // 2, (TILE - nh) // 2))
    return base


def _bmp_frame(img: Image.Image) -> bytes:
    """ICO 内 BMP(DIB) 帧：BITMAPINFOHEADER + BGRA 自下而上 + 1bpp AND 掩码。"""
    w, h = img.size
    px = img.convert("RGBA").load()
    hdr = struct.pack("<IiiHHIIiiII", 40, w, h * 2, 1, 32, 0, 0, 0, 0, 0, 0)
    rows = []
    for y in range(h - 1, -1, -1):
        row = bytearray()
        for x in range(w):
            r, g, b, a = px[x, y]
            row += bytes((b, g, r, a))
        rows.append(bytes(row))
    stride = ((w + 31) // 32) * 4
    return hdr + b"".join(rows) + b"\x00" * (stride * h)


def _png_frame(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def write_ico(tile: Image.Image, out_ico: str, sizes=SIZES) -> int:
    frames = []
    for s in sizes:
        f = tile.resize((s, s), Image.LANCZOS)
        frames.append((s, _png_frame(f) if s >= 256 else _bmp_frame(f)))
    n = len(frames)
    out = bytearray(struct.pack("<HHH", 0, 1, n))
    offset = 6 + 16 * n
    for s, data in frames:
        w = 0 if s >= 256 else s
        out += struct.pack("<BBBBHHII", w, w, 0, 0, 1, 32, len(data), offset)
        offset += len(data)
    for _s, data in frames:
        out += data
    with io.open(out_ico, "wb") as f:
        f.write(bytes(out))
    return n


def check(ico: str) -> None:
    b = io.open(ico, "rb").read()
    n = struct.unpack_from("<H", b, 4)[0]
    print(f"  {os.path.basename(ico)}  帧数={n}  总大小={len(b)} B")
    off = 6
    for _ in range(n):
        w, _h, _c, _r, _p, _bits, size, doff = struct.unpack_from("<BBBBHHII", b, off)
        off += 16
        w = 256 if w == 0 else w
        kind = "PNG" if b[doff:doff + 8] == b"\x89PNG\r\n\x1a\n" else "BMP"
        print(f"    {w:3d}×{w:<3d} {size:6d} B  {kind}")


def main() -> int:
    if not os.path.isfile(SRC):
        print("找不到源图:", SRC)
        return 1
    os.makedirs(ASSETS, exist_ok=True)
    tile = make_tile()

    png = os.path.join(ASSETS, f"{NAME}.png")
    tile.resize((512, 512), Image.LANCZOS).save(png, "PNG")
    ico = os.path.join(ASSETS, f"{NAME}.ico")
    n = write_ico(tile, ico)
    print(f"[logo] {png}")
    print(f"[logo] {ico}  帧数={n}")
    check(ico)
    # 圆角外必须真透明
    for s, corner in ((16, 0), (32, 0), (48, 0), (256, 0)):
        im = Image.open(ico)
        im.size = (s, s)
        alpha = im.convert("RGBA").getpixel((corner, corner))[3]
        print(f"  {s}×{s} 角像素 alpha={alpha}（应 0）")
        if alpha != 0:
            print("  ✗ 圆角不是透明")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
