#!/usr/bin/env python3
"""
Draw a highlight box around one element on a rendered slide screenshot (see
render_slides.py), given the element's bounding box in EMU -- exactly what
extract_content.py records as that element's "bbox_emu" -- and the slide's overall
EMU dimensions (extract_content.py's deck-level "slide_width_emu"/"slide_height_emu").

The rendered PNG's pixel size doesn't need to match the slide's EMU aspect ratio exactly,
so each axis is scaled independently: scale = image_pixels / slide_emu.

Always draws on a COPY of the input image -- never overwrite the plain render, since the
same slide screenshot is often reused for multiple issues on the same slide.

Usage:
    python3 highlight_slide.py <slide.png> <out.png> \\
        --slide-width-emu 12192000 --slide-height-emu 6858000 \\
        --left 914400 --top 457200 --width 3657600 --height 914400 \\
        [--label "Table"] [--color ff2d2d] [--padding 10]

If an element's bbox_emu came back null from extract_content.py (rare -- happens when a
placeholder inherits position from the slide layout instead of setting its own), there's
nothing to draw a precise box around; just reference the plain, un-highlighted slide PNG
in the report instead of calling this script.
"""

import argparse

from PIL import Image, ImageDraw


def draw_highlight(image_path, out_path, slide_width_emu, slide_height_emu,
                    left, top, width, height, color="ff2d2d", padding=10, line_width=6,
                    label=None):
    img = Image.open(image_path).convert("RGB")
    px_w, px_h = img.size

    sx = px_w / slide_width_emu
    sy = px_h / slide_height_emu

    x0 = max(0, left * sx - padding)
    y0 = max(0, top * sy - padding)
    x1 = min(px_w, (left + width) * sx + padding)
    y1 = min(px_h, (top + height) * sy + padding)

    draw = ImageDraw.Draw(img)
    rgb = tuple(int(color[i:i + 2], 16) for i in (0, 2, 4))
    for i in range(line_width):
        draw.rectangle([x0 - i, y0 - i, x1 + i, y1 + i], outline=rgb)

    if label:
        text_h = 22
        text_w = 12 + 8 * len(label)
        text_y = y0 - text_h - 2 if y0 - text_h - 2 >= 0 else y1 + 2
        draw.rectangle([x0, text_y, x0 + text_w, text_y + text_h], fill=rgb)
        draw.text((x0 + 6, text_y + 4), label, fill="white")

    img.save(out_path, "PNG")
    return out_path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image_path", help="Path to the plain slide PNG from render_slides.py")
    parser.add_argument("out_path", help="Path to write the highlighted copy to")
    parser.add_argument("--slide-width-emu", type=int, required=True)
    parser.add_argument("--slide-height-emu", type=int, required=True)
    parser.add_argument("--left", type=int, required=True, help="bbox_emu.left")
    parser.add_argument("--top", type=int, required=True, help="bbox_emu.top")
    parser.add_argument("--width", type=int, required=True, help="bbox_emu.width")
    parser.add_argument("--height", type=int, required=True, help="bbox_emu.height")
    parser.add_argument("--color", default="ff2d2d", help="Hex RGB, no #, default a strong red")
    parser.add_argument("--padding", type=int, default=10, help="Pixels of breathing room around the exact bbox")
    parser.add_argument("--line-width", type=int, default=6)
    parser.add_argument("--label", default=None, help="Optional short tag drawn above the box, e.g. 'Table'")
    args = parser.parse_args()

    out = draw_highlight(
        args.image_path, args.out_path, args.slide_width_emu, args.slide_height_emu,
        args.left, args.top, args.width, args.height,
        color=args.color, padding=args.padding, line_width=args.line_width, label=args.label,
    )
    print(f"Wrote {out}")


if __name__ == "__main__":
    main()
