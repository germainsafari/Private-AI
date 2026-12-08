#!/usr/bin/env python3
"""
Audit a .pptx file for two formatting-consistency issues that content QA (which only reads
text) can't catch:

  1. Font drift -- a run somewhere in the deck has an explicit font that isn't one of the
     fonts the template's slide masters actually define (the theme's Heading/Body fonts,
     plus any font a master or layout explicitly sets on a placeholder). This is the classic
     "pasted from Word/Excel and kept its original font" bug, or a leftover font from before
     a table/chart was restyled.
  2. Proofing language -- a run's language tag (what PowerPoint calls "Set Proofing
     Language") isn't English (US). A stray French/Polish/etc. tag on a few runs is usually
     an artifact of copy-pasting from another document, and it makes PowerPoint spell-check
     that text against the wrong dictionary.

Neither check requires a second file to compare against -- both run against a single .pptx.

## How "the fonts set in the master slides" is determined

PowerPoint's Slide Master view has a "Fonts" setting, which is the theme's font scheme
(Heading font = majorFont, Body font = minorFont). Normal placeholder text on a slide doesn't
carry an explicit font at all -- it inherits the theme font through the placeholder ->
layout -> master chain, and that's invisible to python-pptx's `run.font.name` (it correctly
returns None for "inherited", which is what we want: an inherited run can never be a font
mismatch, only an explicit one can). So "allowed" fonts are:
  - the theme's majorFont/minorFont latin typefaces (one theme per slide master -- a deck can
    have more than one master, e.g. for a section-divider layout with its own theme)
  - any typeface a master or layout sets *explicitly* on a placeholder's default run
    properties, since some templates intentionally deviate from the theme font for a specific
    placeholder (e.g. a title placeholder pinned to a display font that isn't the theme's
    Heading font)

Anything else found explicitly set on a run in the actual slide content is a mismatch worth a
human look. This deliberately does NOT try to fully resolve PowerPoint's text-property
inheritance cascade (run -> paragraph -> placeholder -> layout -> master -> theme) level by
level, which is intricate and rarely necessary here: if a run doesn't explicitly set a font,
it's inheriting one of the allowed fonts by construction, so there's nothing to check.

## How proofing language is checked

Every run and every paragraph's end-of-paragraph mark can carry an `lang` attribute (this is
literally what "Set Proofing Language" writes). This script collects every lang value it finds
across all slide content and flags anything that isn't English (US) -- `en-US`. Runs with no
lang attribute at all are not flagged (there's no reliable way to know what language a blank
attribute "means" from the XML alone -- that's a PowerPoint UI-level default) but they're
counted separately in the summary so a deck where *nothing* has a language tag doesn't read as
a clean pass.

Usage:
    python3 check_fonts_and_language.py <deck.pptx> [--out output.json]

Output JSON shape:
{
  "file": ...,
  "masters": [{"master_name", "major_font", "minor_font"}, ...],
  "allowed_fonts": ["Calibri", "Calibri Light", ...],
  "font_issues": [
    {"slide": 3, "element_type": "text_box", "shape_id": 7, "text_snippet": "...",
     "font": "Comic Sans MS", "bbox_emu": {...}}
  ],
  "language_summary": {"en-US": 142, "fr-FR": 3, "(no lang set)": 40},
  "language_issues": [
    {"slide": 3, "element_type": "table", "shape_id": 9, "text_snippet": "...",
     "language": "fr-FR", "bbox_emu": {...}}
  ]
}

font_issues / language_issues are the actionable output; language_summary and allowed_fonts
are context that explains *why* something was or wasn't flagged.
"""

import argparse
import json
import sys
from pathlib import Path

from lxml import etree
from pptx import Presentation
from pptx.oxml.ns import qn

# Reuse the same shape-walking / bbox-transform logic as extract_content.py so a shape_id and
# bbox_emu reported here lines up with the ones content QA already produces (and so both
# scripts stay in sync if the group-transform math ever needs a fix).
try:
    from .extract_content import _bbox, _iter_shapes  # noqa: E402
except ImportError:
    sys.path.insert(0, str(Path(__file__).parent))
    from extract_content import _bbox, _iter_shapes  # noqa: E402

THEME_RT = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/theme"
TARGET_LANG = "en-us"
TARGET_LANG_LABEL = "English (US)"

# Theme-reference placeholder values (not real font names) that show up in lstStyle defaults
# on masters/layouts -- these mean "use the theme's font", so they never count as an explicit
# override and should never end up in allowed_fonts as a literal name.
THEME_REF_VALUES = {"+mj-lt", "+mn-lt", "+mj-ea", "+mn-ea", "+mj-cs", "+mn-cs"}


def _theme_fonts(master_part):
    """Return (major_latin, minor_latin) typeface names from the theme related to this
    slide master part, or (None, None) if the theme/fontScheme can't be found."""
    try:
        theme_part = master_part.part_related_by(THEME_RT)
    except Exception:
        return None, None
    try:
        # Theme parts are plain (non-XML) Parts in python-pptx -- parse the blob ourselves
        # rather than relying on a python-pptx-provided lxml element.
        theme_xml = etree.fromstring(theme_part.blob)
    except Exception:
        return None, None
    major = minor = None
    try:
        major_el = theme_xml.find(qn("a:themeElements") + "/" + qn("a:fontScheme") + "/" + qn("a:majorFont") + "/" + qn("a:latin"))
        if major_el is not None:
            major = major_el.get("typeface") or None
    except Exception:
        pass
    try:
        minor_el = theme_xml.find(qn("a:themeElements") + "/" + qn("a:fontScheme") + "/" + qn("a:minorFont") + "/" + qn("a:latin"))
        if minor_el is not None:
            minor = minor_el.get("typeface") or None
    except Exception:
        pass
    return major, minor


def _explicit_fonts_in(element):
    """Walk an lxml element (a slide master or layout's XML tree) and collect every literal
    typeface name set on an <a:latin> tag, skipping theme-reference placeholders like
    '+mn-lt'. Used to catch templates that intentionally pin a placeholder to a font other
    than the theme's Heading/Body font."""
    found = set()
    for latin in element.iter(qn("a:latin")):
        tf = latin.get("typeface")
        if tf and tf not in THEME_REF_VALUES:
            found.add(tf)
    return found


def _runs_with_lang(element):
    """Yield every lang attribute value found on <a:rPr>/<a:endParaRPr> within an element,
    lowercased, alongside the raw element (for callers that also want typeface info from the
    same run)."""
    for tag in (qn("a:rPr"), qn("a:endParaRPr")):
        for rpr in element.iter(tag):
            lang = rpr.get("lang")
            yield rpr, lang.lower() if lang else None


def _shape_snippet(shape):
    try:
        if shape.has_text_frame:
            text = shape.text_frame.text.strip().replace("\n", " ")
            return text[:80]
    except Exception:
        pass
    return ""


def _element_type_for(shape):
    if shape.has_table:
        return "table"
    is_placeholder = shape.is_placeholder if hasattr(shape, "is_placeholder") else False
    return "placeholder" if is_placeholder else "text_box"


def _check_shape_runs(shape, transforms, slide_index, allowed_fonts_lower, allowed_fonts_display,
                       font_issues, lang_counts, language_issues):
    bbox = _bbox(shape, transforms)
    element_type = _element_type_for(shape)
    snippet = _shape_snippet(shape)

    def _record_run(latin_typeface, lang, context_text):
        if latin_typeface and latin_typeface not in THEME_REF_VALUES:
            if latin_typeface.strip().lower() not in allowed_fonts_lower:
                font_issues.append({
                    "slide": slide_index,
                    "element_type": element_type,
                    "shape_id": getattr(shape, "shape_id", None),
                    "text_snippet": (context_text or snippet)[:80],
                    "font": latin_typeface,
                    "bbox_emu": bbox,
                })
        if lang:
            lang_counts[lang] = lang_counts.get(lang, 0) + 1
            if lang != TARGET_LANG:
                language_issues.append({
                    "slide": slide_index,
                    "element_type": element_type,
                    "shape_id": getattr(shape, "shape_id", None),
                    "text_snippet": (context_text or snippet)[:80],
                    "language": lang,
                    "bbox_emu": bbox,
                })
        else:
            lang_counts["(no lang set)"] = lang_counts.get("(no lang set)", 0) + 1

    if shape.has_table:
        for row in shape.table.rows:
            for cell in row.cells:
                cell_text = cell.text.strip().replace("\n", " ")
                for para in cell.text_frame.paragraphs:
                    for run in para.runs:
                        rpr = run._r.find(qn("a:rPr"))
                        latin = rpr.find(qn("a:latin")) if rpr is not None else None
                        typeface = latin.get("typeface") if latin is not None else None
                        lang = rpr.get("lang").lower() if (rpr is not None and rpr.get("lang")) else None
                        _record_run(typeface, lang, cell_text)
        return

    if shape.has_text_frame:
        for para in shape.text_frame.paragraphs:
            for run in para.runs:
                rpr = run._r.find(qn("a:rPr"))
                latin = rpr.find(qn("a:latin")) if rpr is not None else None
                typeface = latin.get("typeface") if latin is not None else None
                lang = rpr.get("lang").lower() if (rpr is not None and rpr.get("lang")) else None
                _record_run(typeface, lang, run.text)


def audit_presentation(prs, file_label: str):
    """Core audit against an already-open Presentation."""

    masters_info = []
    allowed_fonts_display = set()
    for master in prs.slide_masters:
        major, minor = _theme_fonts(master.part)
        if major:
            allowed_fonts_display.add(major)
        if minor:
            allowed_fonts_display.add(minor)
        # Also honor any font a master or one of its layouts explicitly pins on a
        # placeholder, on top of the theme fonts.
        allowed_fonts_display |= _explicit_fonts_in(master.element)
        for layout in master.slide_layouts:
            allowed_fonts_display |= _explicit_fonts_in(layout.element)
        masters_info.append({
            "master_name": master.name or "(unnamed master)",
            "major_font": major,
            "minor_font": minor,
        })

    allowed_fonts_lower = {f.strip().lower() for f in allowed_fonts_display}

    font_issues = []
    lang_counts = {}
    language_issues = []

    for slide_index, slide in enumerate(prs.slides, start=1):
        for shape, transforms in _iter_shapes(slide.shapes):
            if shape.has_table or shape.has_text_frame:
                _check_shape_runs(
                    shape, transforms, slide_index, allowed_fonts_lower, allowed_fonts_display,
                    font_issues, lang_counts, language_issues,
                )

    return {
        "file": file_label,
        "masters": masters_info,
        "allowed_fonts": sorted(allowed_fonts_display),
        "font_issues": font_issues,
        "language_summary": lang_counts,
        "language_target": TARGET_LANG_LABEL,
        "language_issues": language_issues,
    }


def audit(path):
    return audit_presentation(Presentation(path), str(path))


def audit_bytes(data: bytes, filename: str = "deck.pptx"):
    from io import BytesIO

    return audit_presentation(Presentation(BytesIO(data)), filename)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("pptx_path")
    parser.add_argument("--out", default=None, help="Path to write JSON output (default: stdout)")
    args = parser.parse_args()

    data = audit(args.pptx_path)
    output = json.dumps(data, indent=2, ensure_ascii=False)

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(output)
        print(
            f"Wrote {args.out} ({len(data['font_issues'])} font issue(s), "
            f"{len(data['language_issues'])} language issue(s))",
            file=sys.stderr,
        )
    else:
        print(output)


if __name__ == "__main__":
    main()
