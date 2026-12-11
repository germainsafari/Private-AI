#!/usr/bin/env python3
"""
Extract slide-by-slide content from a .pptx file for QA comparison purposes.

For each slide, pulls out:
  - title: {"text", "shape_id", "bbox_emu"} for the title placeholder, or null if none
  - text_items: text from all non-table, non-chart shapes (bullets, text boxes, labels),
    in top-to-bottom, left-to-right reading order -- each item is
    {"text", "shape_id", "element_type", "bbox_emu"}
  - tables: {"rows": [[cell, ...], ...], "shape_id", "element_type", "bbox_emu"}
  - charts: {"chart_type", "categories", "series", "shape_id", "element_type", "bbox_emu"}
  - notes: speaker notes text (plain string -- notes aren't a visible slide element, so
    there's no bbox to highlight)
  - ppt_team_comments / flagged_yellow_unrecognized: same shape as text_items -- text of
    shapes that look like internal "[PPT Team:]" review boxes (detected by text prefix,
    and/or a solid yellow fill), kept SEPARATE from text_items so they never get compared
    as if they were client content
  - images: {"name", "shape_id", "element_type", "width_in", "height_in", "bbox_emu"} for
    pictures -- no extractable text, but position/size matters (see note below)

Every element carries a "shape_id" (stable within this one file, from python-pptx) and a
"bbox_emu" ({"left","top","width","height"} in EMU, the unit python-pptx uses natively).
The deck-level JSON also carries "slide_width_emu"/"slide_height_emu". Together these let
a downstream step map any flagged element onto a rendered slide screenshot: scale factor
= rendered_pixel_size / slide_emu_size, then bbox_emu * scale = a pixel rectangle to draw
a highlight box around. See render_slides.py and highlight_slide.py.

Shapes inside a grouped shape report left/top/width/height in the GROUP's child coordinate
space, not the slide's -- this script walks the group nesting and composes the offset/scale
transforms (from each group's <a:xfrm> off/ext/chOff/chExt) so every bbox_emu in the output
is already in slide-absolute EMU, ready to use as-is.

Usage:
    python3 extract_content.py <deck.pptx> [--out output.json]

If --out is omitted, JSON is printed to stdout.
"""

import argparse
import json
import re
import sys

from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE
from pptx.oxml.ns import qn

# Matches "[PPT Team:", "[PPT team]", "PPT Team -", "[ppt team comment]" etc. at/near the
# start of a text box's content. Deliberately loose: the prefix is a human convention and
# varies (colon vs dash, brackets vs none, case). We flag anything close to it.
PPT_TEAM_PATTERN = re.compile(r"^\s*\[?\s*ppt\s*team\s*[:\-\]]?", re.IGNORECASE)


# A rough "is this yellow" check for fill colors, used as a secondary signal (comment boxes
# are conventionally yellow) when the text prefix doesn't clearly match but the box might
# still be an internal note that should be reviewed rather than silently compared.
def _is_yellowish(rgb):
    if rgb is None:
        return False
    r, g, b = rgb[0], rgb[1], rgb[2]
    return r > 180 and g > 180 and b < 140


def _shape_fill_is_yellow(shape):
    try:
        fill = shape.fill
        if fill.type is not None and fill.fore_color and fill.fore_color.type is not None:
            rgb = None
            try:
                rgb = fill.fore_color.rgb
            except Exception:
                rgb = None
            if rgb is not None:
                return _is_yellowish(rgb)
    except Exception:
        pass
    return False


def _group_transform(group_shape):
    """For a group shape, read its <a:xfrm> off/ext (the group's own position on its
    parent) and chOff/chExt (the coordinate space its children are authored in), and
    return a transform tuple (off_x, off_y, ch_x, ch_y, scale_x, scale_y) that maps a
    child's raw left/top/width/height into the group's parent coordinate space:

        parent_x = off_x + (child_x - ch_x) * scale_x
        parent_y = off_y + (child_y - ch_y) * scale_y
        parent_w = child_w * scale_x
        parent_h = child_h * scale_y

    Returns None if any of the four sub-elements is missing (e.g. an ungrouped shape,
    or a malformed file) -- callers should treat that as "can't transform, best effort."
    """
    try:
        grp_pr = group_shape._element.grpSpPr
        xfrm = grp_pr.find(qn("a:xfrm"))
        if xfrm is None:
            return None
        off = xfrm.find(qn("a:off"))
        ext = xfrm.find(qn("a:ext"))
        choff = xfrm.find(qn("a:chOff"))
        chext = xfrm.find(qn("a:chExt"))
        if off is None or ext is None or choff is None or chext is None:
            return None
        off_x, off_y = int(off.get("x")), int(off.get("y"))
        ext_cx, ext_cy = int(ext.get("cx")), int(ext.get("cy"))
        ch_x, ch_y = int(choff.get("x")), int(choff.get("y"))
        ch_cx, ch_cy = int(chext.get("cx")), int(chext.get("cy"))
        scale_x = (ext_cx / ch_cx) if ch_cx else 1.0
        scale_y = (ext_cy / ch_cy) if ch_cy else 1.0
        return (off_x, off_y, ch_x, ch_y, scale_x, scale_y)
    except Exception:
        return None


def _iter_shapes(shapes, transforms=None):
    """Recursively walk shapes, descending into grouped shapes, yielding
    (shape, transforms) pairs in the order python-pptx reports them (roughly z-order /
    XML order). `transforms` is the chain of group transforms (outermost first) a leaf
    shape's raw bbox must be passed through to land in slide-absolute EMU."""
    if transforms is None:
        transforms = []
    for shape in shapes:
        if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
            t = _group_transform(shape)
            child_transforms = transforms + [t] if t is not None else transforms
            yield from _iter_shapes(shape.shapes, child_transforms)
        else:
            yield shape, transforms


def _bbox(shape, transforms):
    """Slide-absolute bounding box in EMU for a shape found at the given group-transform
    chain, or None if the shape has no position (rare, but some placeholders inherit
    position from the layout and report None here)."""
    try:
        x, y, cx, cy = shape.left, shape.top, shape.width, shape.height
        if x is None or y is None or cx is None or cy is None:
            return None
        # Apply innermost group's transform first, then walk outward, since `transforms`
        # is stored outermost-first.
        for t in reversed(transforms):
            off_x, off_y, ch_x, ch_y, scale_x, scale_y = t
            x = off_x + (x - ch_x) * scale_x
            y = off_y + (y - ch_y) * scale_y
            cx = cx * scale_x
            cy = cy * scale_y
        return {"left": int(x), "top": int(y), "width": int(cx), "height": int(cy)}
    except Exception:
        return None


def _shape_text(shape):
    if not shape.has_text_frame:
        return ""
    return "\n".join(p.text for p in shape.text_frame.paragraphs).strip()


_DGM_NS = "http://schemas.openxmlformats.org/drawingml/2006/diagram"
_A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def _smartart_text(shape):
    """SmartArt text lives in a separate diagram data part, not in the slide's shape tree.
    Without this, every SmartArt label looks 'missing' when compared against the other deck."""
    try:
        rel_ids = next(shape._element.iter(f"{{{_DGM_NS}}}relIds"), None)
        if rel_ids is None:
            return ""
        data_part = shape.part.related_part(rel_ids.get(f"{{{_R_NS}}}dm"))
        from lxml import etree

        root = etree.fromstring(data_part.blob)
        lines = []
        for pt in root.iter(f"{{{_DGM_NS}}}pt"):
            text = "".join(t.text or "" for t in pt.iter(f"{{{_A_NS}}}t")).strip()
            if text:
                lines.append(text)
        return "\n".join(lines)
    except Exception:
        return ""


def _extract_table(shape, transforms):
    table = shape.table
    rows = []
    for row in table.rows:
        rows.append([cell.text.strip() for cell in row.cells])
    return {
        "rows": rows,
        "shape_id": shape.shape_id,
        "element_type": "table",
        "bbox_emu": _bbox(shape, transforms),
    }


def _extract_chart(shape, transforms):
    chart = shape.chart
    result = {
        "chart_type": str(chart.chart_type) if chart.chart_type is not None else "unknown",
        "categories": [],
        "series": [],
        "shape_id": shape.shape_id,
        "element_type": "chart",
        "bbox_emu": _bbox(shape, transforms),
    }
    try:
        plot = chart.plots[0]
        result["categories"] = [str(c) for c in plot.categories]
    except Exception:
        pass
    try:
        for series in chart.series:
            values = list(series.values)
            result["series"].append({"name": series.name, "values": values})
    except Exception:
        pass
    return result


def _get_title(slide):
    try:
        title_shape = slide.shapes.title
        if title_shape is not None:
            text = title_shape.text.strip()
            return {
                "text": text,
                "shape_id": title_shape.shape_id,
                "bbox_emu": _bbox(title_shape, []),
            }
    except Exception:
        pass
    return None


def extract_slide(slide, slide_index):
    title = _get_title(slide)
    title_shape_id = title["shape_id"] if title else None

    text_items = []
    tables = []
    charts = []
    ppt_team_comments = []
    flagged_yellow_unrecognized = []
    images = []

    for shape, transforms in _iter_shapes(slide.shapes):
        if title_shape_id is not None and getattr(shape, "shape_id", None) == title_shape_id:
            # already captured as title; skip re-adding to text_items
            continue

        # Pictures (and picture placeholders) carry no extractable text, but their
        # presence/size/position matters: a slide whose original version leans on a
        # picture for a diagram means any matching text-labels that show up in the *new*
        # deck can't be verified against the original by text comparison alone (see the
        # "Needs a visual check" bucket in SKILL.md). Record size and position so a small
        # logo/footer image can be told apart from a large content diagram, and so a
        # screenshot highlight can be drawn around it if needed.
        if shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
            bbox = _bbox(shape, transforms)
            try:
                sha1 = shape.image.sha1
            except Exception:
                sha1 = None
            try:
                images.append({
                    "name": shape.name,
                    "shape_id": shape.shape_id,
                    "sha1": sha1,
                    "element_type": "picture",
                    "width_in": round(shape.width / 914400, 2) if shape.width else None,
                    "height_in": round(shape.height / 914400, 2) if shape.height else None,
                    "bbox_emu": bbox,
                })
            except Exception:
                images.append({
                    "name": getattr(shape, "name", ""),
                    "shape_id": getattr(shape, "shape_id", None),
                    "element_type": "picture",
                    "width_in": None,
                    "height_in": None,
                    "bbox_emu": bbox,
                })
            continue

        if shape.has_table:
            tables.append(_extract_table(shape, transforms))
            continue

        if shape.has_chart:
            charts.append(_extract_chart(shape, transforms))
            continue

        if not shape.has_text_frame:
            smart = _smartart_text(shape)
            if smart:
                text_items.append({
                    "text": smart,
                    "shape_id": shape.shape_id,
                    "element_type": "smartart",
                    "bbox_emu": _bbox(shape, transforms),
                })
            continue

        if shape.has_text_frame:
            text = _shape_text(shape)
            if not text:
                continue
            is_placeholder = shape.is_placeholder if hasattr(shape, "is_placeholder") else False
            element_type = "placeholder" if is_placeholder else "text_box"
            item = {
                "text": text,
                "shape_id": shape.shape_id,
                "element_type": element_type,
                "bbox_emu": _bbox(shape, transforms),
            }
            if PPT_TEAM_PATTERN.match(text):
                ppt_team_comments.append(item)
            elif _shape_fill_is_yellow(shape):
                # Yellow box that doesn't match the usual prefix wording -- could still be
                # a PPT Team note with unusual phrasing, could be genuine yellow-highlighted
                # client content. Surface it separately so a human/Claude can judge, rather
                # than silently folding it into either bucket.
                flagged_yellow_unrecognized.append(item)
                text_items.append(item)
            else:
                text_items.append(item)

    notes = ""
    try:
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
            notes = slide.notes_slide.notes_text_frame.text.strip()
    except Exception:
        pass

    return {
        "index": slide_index,
        "title": title,
        "text_items": text_items,
        "tables": tables,
        "charts": charts,
        "notes": notes,
        "ppt_team_comments": ppt_team_comments,
        "flagged_yellow_unrecognized": flagged_yellow_unrecognized,
        "images": images,
    }


def extract_deck(path):
    prs = Presentation(path)
    slides = []
    for i, slide in enumerate(prs.slides, start=1):
        slides.append(extract_slide(slide, i))
    return {
        "file": str(path),
        "slide_width_emu": prs.slide_width,
        "slide_height_emu": prs.slide_height,
        "slide_count": len(slides),
        "slides": slides,
    }


def extract_deck_bytes(data: bytes, filename: str = "deck.pptx"):
    """Same as extract_deck, but from in-memory PPTX bytes (gateway uploads)."""
    from io import BytesIO

    prs = Presentation(BytesIO(data))
    slides = []
    for i, slide in enumerate(prs.slides, start=1):
        slides.append(extract_slide(slide, i))
    return {
        "file": filename,
        "slide_width_emu": prs.slide_width,
        "slide_height_emu": prs.slide_height,
        "slide_count": len(slides),
        "slides": slides,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pptx_path")
    parser.add_argument("--out", default=None, help="Path to write JSON output (default: stdout)")
    args = parser.parse_args()

    data = extract_deck(args.pptx_path)
    output = json.dumps(data, indent=2, ensure_ascii=False)

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(output)
        print(f"Wrote {args.out} ({data['slide_count']} slides)", file=sys.stderr)
    else:
        print(output)


if __name__ == "__main__":
    main()
