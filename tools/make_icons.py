#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成应用图标（纯标准库，4x 超采样抗锯齿）。

产物：
  ICON.PNG / ICON_256.PNG              包图标（64 / 256）
  app/ui/images/icon_64.png 等          桌面入口图标（{0} 由系统替换尺寸）
"""

import os
import struct
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

BG_TOP = (34, 197, 94)      # #22C55E
BG_BOTTOM = (13, 148, 118)  # #0D9476
FG = (255, 255, 255)
SS = 4                      # 超采样倍数

MARGIN = 0.035
RADIUS = 0.225


def lerp(a, b, t):
    return a + (b - a) * t


def rounded_rect_alpha(x, y):
    """归一化坐标 → 圆角矩形覆盖度（0/1，靠超采样平滑边界）。"""
    if x < MARGIN or x > 1 - MARGIN or y < MARGIN or y > 1 - MARGIN:
        return 0.0
    r = RADIUS
    left, right = MARGIN + r, 1 - MARGIN - r
    top, bottom = MARGIN + r, 1 - MARGIN - r
    cx = min(max(x, left), right)
    cy = min(max(y, top), bottom)
    d = ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5
    return 1.0 if d <= r else 0.0


def seg_dist(px, py, ax, ay, bx, by):
    vx, vy = bx - ax, by - ay
    wx, wy = px - ax, py - ay
    denom = vx * vx + vy * vy
    t = 0.0 if denom == 0 else max(0.0, min(1.0, (wx * vx + wy * vy) / denom))
    qx, qy = ax + t * vx, ay + t * vy
    return ((px - qx) ** 2 + (py - qy) ** 2) ** 0.5


def glyph_mask(x, y):
    """安卓机器人头部轮廓：半圆 + 平底 + 两只眼睛 + 两根天线。返回 (前景覆盖, 眼睛覆盖)。"""
    cx, cy = 0.5, 0.575
    r = 0.185
    bottom = cy + r * 0.52

    head = False
    if y <= cy:
        head = ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5 <= r
    elif y <= bottom:
        head = abs(x - cx) <= r * 0.97

    eye = False
    if head:
        for sx in (-1, 1):
            ex, ey = cx + sx * r * 0.42, cy - r * 0.16
            if ((x - ex) ** 2 + (y - ey) ** 2) ** 0.5 <= r * 0.135:
                eye = True

    antenna = False
    for sx in (-1, 1):
        ax, ay = cx + sx * r * 0.44, cy - r * 0.74
        bx, by = cx + sx * r * 0.80, cy - r * 1.04
        if seg_dist(x, y, ax, ay, bx, by) <= r * 0.055:
            antenna = True

    fg = 1.0 if (head and not eye) or antenna else 0.0
    return fg, 1.0 if (head and eye) else 0.0


def render(size):
    """返回 RGBA 字节流（自上而下），超采样后降采样。"""
    big = size * SS
    acc = [[[0.0, 0.0, 0.0, 0.0] for _ in range(size)] for _ in range(size)]

    for by in range(big):
        y = (by + 0.5) / big
        for bx in range(big):
            x = (bx + 0.5) / big
            a = rounded_rect_alpha(x, y)
            if a <= 0:
                continue
            t = max(0.0, min(1.0, (x * 0.45 + y * 0.55)))
            r = lerp(BG_TOP[0], BG_BOTTOM[0], t)
            g = lerp(BG_TOP[1], BG_BOTTOM[1], t)
            b = lerp(BG_TOP[2], BG_BOTTOM[2], t)
            fg, eye = glyph_mask(x, y)
            if fg > 0:
                r, g, b = FG
            elif eye > 0:
                r, g, b = BG_BOTTOM[0] * 0.55, BG_BOTTOM[1] * 0.55, BG_BOTTOM[2] * 0.55
            cell = acc[by // SS][bx // SS]
            cell[0] += r
            cell[1] += g
            cell[2] += b
            cell[3] += a

    n = SS * SS
    raw = bytearray()
    for row in range(size):
        raw.append(0)  # filter: none
        for col in range(size):
            c = acc[row][col]
            a = c[3] / n
            if a <= 0:
                raw.extend((0, 0, 0, 0))
                continue
            # 颜色按覆盖度归一，避免边缘发黑
            cover = c[3]
            raw.extend((
                max(0, min(255, int(c[0] / cover + 0.5))),
                max(0, min(255, int(c[1] / cover + 0.5))),
                max(0, min(255, int(c[2] / cover + 0.5))),
                max(0, min(255, int(a * 255 + 0.5))),
            ))
    return bytes(raw)


def write_png(path, size, raw):
    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", ihdr)
           + chunk(b"IDAT", zlib.compress(raw, 9))
           + chunk(b"IEND", b""))
    with open(path, "wb") as fh:
        fh.write(png)


def main():
    targets = [
        (64, [os.path.join(ROOT, "ICON.PNG"),
              os.path.join(ROOT, "app", "ui", "images", "icon_64.png")]),
        (256, [os.path.join(ROOT, "ICON_256.PNG"),
               os.path.join(ROOT, "app", "ui", "images", "icon_256.png")]),
    ]
    cache = {}
    for size, paths in targets:
        if size not in cache:
            cache[size] = render(size)
        for p in paths:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            write_png(p, size, cache[size])
            print(f"{p}  ({size}x{size}, {os.path.getsize(p)} bytes)")


if __name__ == "__main__":
    main()
