"""生成「通知高清封面」插件图标：深色圆角底 + 亮星芒 + 高清图片卡片。"""

import math
import struct
import zlib
from pathlib import Path

W = H = 512
SS = 2

CARD_TOP = (34, 208, 236)
CARD_BOT = (12, 126, 208)
SPARK = (255, 255, 255)
BG_IN = (30, 54, 88)
BG_OUT = (13, 24, 44)


def rrect(px, py, x0, y0, x1, y1, r):
    """判断点是否落在圆角矩形内。"""
    if px < x0 or px > x1 or py < y0 or py > y1:
        return False
    cx = min(max(px, x0 + r), x1 - r)
    cy = min(max(py, y0 + r), y1 - r)
    return (px - cx) ** 2 + (py - cy) ** 2 <= r * r


def background(px, py):
    """绘制圆角方形底与中心径向渐变。"""
    s = SS
    if not rrect(px, py, 10 * s, 10 * s, 502 * s, 502 * s, 112 * s):
        return None
    d = min(1.0, ((px - 256 * s) ** 2 + (py - 256 * s) ** 2) ** 0.5 / (300 * s))
    return tuple(round(BG_IN[i] + (BG_OUT[i] - BG_IN[i]) * d) for i in range(3)) + (255,)


def in_spark(px, py, cx, cy, hw, reach, shrink):
    """判断点是否落在四角星芒内。"""
    dx, dy = abs(px - cx), abs(py - cy)
    return (dx <= hw and dy <= reach - dx * shrink) or (dy <= hw and dx <= reach - dy * shrink)


def foreground(px, py):
    """绘制星芒与高清图片卡片。"""
    s = SS
    if in_spark(px, py, 214 * s, 250 * s, 27 * s, 140 * s, 0.55):
        return SPARK
    if in_spark(px, py, 352 * s, 138 * s, 9 * s, 46 * s, 0.6):
        return SPARK

    rad = math.radians(-16)
    ca, sa = math.cos(rad), math.sin(rad)
    ox, oy = px - 330 * s, py - 300 * s
    rx, ry = ox * ca - oy * sa, ox * sa + oy * ca
    hx, hy = 108 * s, 80 * s
    if abs(rx) <= hx and abs(ry) <= hy:
        t = min(1.0, max(0.0, (ry + hy) / (2 * hy)))
        base = tuple(round(CARD_TOP[i] + (CARD_BOT[i] - CARD_TOP[i]) * t) for i in range(3))
        ridge = ry - 16 * s
        if ridge > 26 * s - abs(rx + 50 * s) * 0.5 or ridge > 26 * s - abs(rx - 44 * s) * 0.5:
            return tuple(min(255, c + 78) for c in base) + (255,)
        if (rx - 62 * s) ** 2 + (ry + 40 * s) ** 2 <= (17 * s) ** 2:
            return tuple(min(255, c + 120) for c in base) + (255,)
        return base + (255,)
    return None


def chunk(tag, data):
    """按 PNG 规范拼装数据块。"""
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)


def main():
    """生成图标并写入插件目录。"""
    layers = (background, foreground)
    rows = []
    for y in range(H):
        row = bytearray([0])
        for x in range(W):
            ar = ag = ab = aa = 0
            for sy in range(SS):
                for sx in range(SS):
                    color = None
                    for func in layers:
                        color = func(x * SS + sx + 0.5, y * SS + sy + 0.5)
                        if color:
                            break
                    if color:
                        ar += color[0]
                        ag += color[1]
                        ab += color[2]
                        aa += color[3]
            if aa:
                count = aa // 255
                row += bytes((ar // count, ag // count, ab // count, aa // (SS * SS)))
            else:
                row += b"\x00\x00\x00\x00"
        rows.append(bytes(row))

    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", W, H, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"".join(rows), 9))
        + chunk(b"IEND", b"")
    )
    target = Path(__file__).resolve().parent / "notifyhdimage.png"
    target.write_bytes(png)
    print("written", target, len(png), "bytes")


if __name__ == "__main__":
    main()
