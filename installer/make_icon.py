"""生成 ifastdrop/app.ico。

图案：一部手机轮廓，一支箭头从上方插进去 —— 文件往 iPhone 里送。
用 cairo 抗锯齿矢量绘制再降采样成各档尺寸，16×16 下也不会糊成一团。

    python installer/make_icon.py
"""

from __future__ import annotations

import io
import math
from pathlib import Path

import cairocffi as cairo
from PIL import Image

SIZE = 1024  # 先画大图，再降采样到各档
ICO_SIZES = [256, 128, 64, 48, 32, 24, 16]

BG_TOP = (0.18, 0.47, 0.93)
BG_BOTTOM = (0.11, 0.31, 0.72)
WHITE = (1.0, 1.0, 1.0)


def rounded_rect(ctx, x: float, y: float, w: float, h: float, r: float) -> None:
    ctx.new_sub_path()
    ctx.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    ctx.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    ctx.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    ctx.arc(x + r, y + r, r, math.pi, 1.5 * math.pi)
    ctx.close_path()


def draw(size: int) -> bytes:
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, size, size)
    ctx = cairo.Context(surface)
    s = size / 1024.0

    # 底色：圆角方块 + 竖直渐变
    gradient = cairo.LinearGradient(0, 0, 0, size)
    gradient.add_color_stop_rgb(0, *BG_TOP)
    gradient.add_color_stop_rgb(1, *BG_BOTTOM)
    rounded_rect(ctx, 0, 0, size, size, 224 * s)
    ctx.set_source(gradient)
    ctx.fill()

    # 手机外框
    phone_w, phone_h = 380 * s, 620 * s
    phone_x = (size - phone_w) / 2
    phone_y = 300 * s
    ctx.set_source_rgba(*WHITE, 0.95)
    ctx.set_line_width(34 * s)
    ctx.set_line_join(cairo.LINE_JOIN_ROUND)
    rounded_rect(ctx, phone_x, phone_y, phone_w, phone_h, 72 * s)
    ctx.stroke()

    # 听筒槽
    notch_w = 120 * s
    ctx.set_source_rgba(*WHITE, 0.95)
    rounded_rect(ctx, (size - notch_w) / 2, phone_y + 44 * s, notch_w, 20 * s, 10 * s)
    ctx.fill()

    # 箭头：从上方插进手机，表示"往里送"
    cx = size / 2
    shaft_top = 110 * s
    shaft_bottom = 470 * s
    ctx.set_source_rgb(*WHITE)
    ctx.set_line_width(76 * s)
    ctx.set_line_cap(cairo.LINE_CAP_ROUND)
    ctx.move_to(cx, shaft_top)
    ctx.line_to(cx, shaft_bottom - 70 * s)
    ctx.stroke()

    head_half = 150 * s
    ctx.move_to(cx - head_half, shaft_bottom - 150 * s)
    ctx.line_to(cx, shaft_bottom + 10 * s)
    ctx.line_to(cx + head_half, shaft_bottom - 150 * s)
    ctx.close_path()
    ctx.fill()

    buffer = io.BytesIO()
    surface.write_to_png(buffer)
    return buffer.getvalue()


def main() -> None:
    master = Image.open(io.BytesIO(draw(SIZE))).convert("RGBA")
    out = Path(__file__).resolve().parents[1] / "ifastdrop" / "app.ico"
    # 每档单独用高质量降采样，而不是让 ICO 编码器自己缩 —— 小尺寸清楚得多
    layers = [master.resize((n, n), Image.LANCZOS) for n in ICO_SIZES]
    layers[0].save(out, format="ICO", sizes=[(n, n) for n in ICO_SIZES])
    print(f"已生成 {out} （{', '.join(f'{n}×{n}' for n in ICO_SIZES)}）")

    preview = Path(__file__).with_name("icon_preview.png")
    master.resize((256, 256), Image.LANCZOS).save(preview)
    print(f"预览图 {preview}")


if __name__ == "__main__":
    main()
