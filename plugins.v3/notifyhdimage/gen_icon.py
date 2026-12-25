"""生成「通知高清封面」插件图标：深蓝渐变底 + 白色星芒 + 青色高清图片卡片。"""

import shutil
import struct
import zlib
from pathlib import Path

SIZE = 512
CARD_TOP = (58, 214, 242)
CARD_BOT = (10, 112, 200)
CARD_INK = (12, 44, 78)
SPARK = (255, 255, 255)


def lerp(a, b, t):
    """按比例在两个颜色之间插值。"""
    t = max(0.0, min(1.0, t))
    return tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3))


def in_round_rect(x, y, x0, y0, x1, y1, r):
    """判断点是否落在圆角矩形内。"""
    if x < x0 or x > x1 or y < y0 or y > y1:
        return False
    cx = min(max(x, x0 + r), x1 - r)
    cy = min(max(y, y0 + r), y1 - r)
    return (x - cx) ** 2 + (y - cy) ** 2 <= r * r


def in_spark(x, y, cx, cy, half, reach, shrink):
    """判断点是否落在四角星内。"""
    dx, dy = abs(x - cx), abs(y - cy)
    return (dx <= half and dy <= reach - dx * shrink) or (dy <= half and dx <= reach - dy * shrink)


def paint(x, y):
    """返回该像素颜色；超出画布圆角范围时返回透明。"""
    if not in_round_rect(x, y, 12, 12, 500, 500, 110):
        return (0, 0, 0, 0)

    # 背景：从左上到右下的蓝紫渐变
    t = (x + y) / (2 * SIZE)
    bg = lerp((49, 74, 128), (135, 116, 196), t)
    color = bg

    # 右侧大卡片的阴影
    if in_round_rect(x, y, 296, 306, 492, 486, 34):
        color = lerp(bg, (8, 18, 34), 0.45)

    # 主卡片：青蓝渐变，带内嵌小图
    if in_round_rect(x, y, 276, 286, 472, 466, 34):
        color = lerp(CARD_TOP, CARD_BOT, (y - 286) / 180)
        # 内嵌照片区
        if in_round_rect(x, y, 296, 306, 452, 426, 20):
            color = lerp((20, 48, 82), (12, 32, 58), (y - 306) / 120)
            # 太阳
            if (x - 418) ** 2 + (y - 342) ** 2 <= 16 ** 2:
                color = (250, 208, 96)
            # 两层山
            ridge1 = 402 - abs(x - 336) * 0.9
            ridge2 = 408 - abs(x - 412) * 0.75
            if y > ridge1 or y > ridge2:
                color = lerp((46, 150, 190), (26, 96, 150), (y - 380) / 46)
        # 底部两条"文字"占位
        if in_round_rect(x, y, 296, 436, 400, 448, 6):
            color = lerp(color, (255, 255, 255), 0.85)
        if in_round_rect(x, y, 296, 452, 360, 462, 5):
            color = lerp(color, (255, 255, 255), 0.55)

    # 左下角放大的星芒
    if in_spark(x, y, 176, 196, 30, 132, 0.42):
        color = SPARK
    if in_spark(x, y, 300, 132, 13, 48, 0.5):
        color = SPARK
    if (x - 128) ** 2 + (y - 300) ** 2 <= 12 ** 2:
        color = SPARK

    return (color[0], color[1], color[2], 255)


def chunk(tag, data):
    """按 PNG 规范拼装数据块。"""
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)


def main():
    """生成图标并写入本目录，同时同步到运行目录与前端的图标目录。"""
    rows = []
    for y in range(SIZE):
        row = bytearray([0])
        for x in range(SIZE):
            row += bytes(paint(x + 0.5, y + 0.5))
        rows.append(bytes(row))
    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", SIZE, SIZE, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"".join(rows), 9))
        + chunk(b"IEND", b"")
    )
    here = Path(__file__).resolve().parent
    target = here / "notifyhdimage.png"
    target.write_bytes(png)
    print("written", target, len(png), "bytes")
    for extra in (Path("/app/app/plugins/notifyhdimage/notifyhdimage.png"),
                  Path("/public/plugin_icon/notifyhdimage.png")):
        if extra.parent.is_dir():
            shutil.copyfile(target, extra)
            print("synced", extra)


if __name__ == "__main__":
    main()
