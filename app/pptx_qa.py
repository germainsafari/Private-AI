"""PowerPoint content-parity QA — Private-AI port of the Claude `pptx-content-qa` skill.

Workflow mirrors SKILL.md:
  1. extract structured content from original + redesigned decks
  1b. font + proofing-language audit on the redesigned deck
  2–3. LLM slide alignment + substance comparison (judgment, not string equality)
  4. short/long markdown report; optional LibreOffice screenshots + highlights
"""

from __future__ import annotations

import asyncio
import datetime as dt
import io
import json
import logging
import os
import re
import shutil
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Literal, Optional

from openai import AsyncOpenAI
from pydantic import BaseModel, Field

from llm_structured import structured

logger = logging.getLogger(__name__)

SKILL_DIR = Path(__file__).resolve().parent / "skills" / "pptx_content_qa"
BATCH_SLIDES = int(os.getenv("PPTX_QA_BATCH_SLIDES", "5"))
MAX_SLIDES = int(os.getenv("PPTX_QA_MAX_SLIDES", "80"))
OUTLINE_CHARS = int(os.getenv("PPTX_QA_OUTLINE_CHARS", "220"))

_QA_HINT = re.compile(
    r"\b(qa|content[\s-]?parity|parity\s+check|compare|double[\s-]?check|"
    r"nothing\s+got\s+lost|content\s+matches|against\s+the\s+(client|original)|"
    r"check\s+(the\s+)?(fonts?|proofing|language)|font\s+match|"
    r"redesign(ed)?\s+deck|client.?s?\s+version)\b",
    re.I,
)
_SCREENSHOTS = re.compile(
    r"\b(with\s+screenshots?|show\s+me\s+before.?after|visual\s+proof|highlight\s+the\s+issues)\b",
    re.I,
)
_LONG = re.compile(r"\b(full\s+report|long\s+version|detailed\s+report|with\s+summary)\b", re.I)
_SKIP_FMT = re.compile(
    r"\b(only\s+check\s+content|skip\s+the\s+(font|language|formatting)|just\s+make\s+sure\s+nothing\s+got\s+lost|"
    r"content\s+only)\b",
    re.I,
)
_ORIG_NAME = re.compile(r"(original|client|source|raw|before|v1|old)", re.I)
_NEW_NAME = re.compile(r"(new|redesign|template|after|v2|final|branded|admind)", re.I)


class BBox(BaseModel):
    left: int
    top: int
    width: int
    height: int


class QaIssue(BaseModel):
    original_slide: int = Field(description="1-based original slide index; 0 if formatting-only")
    new_slide: int = Field(description="1-based redesigned slide index")
    issue_type: Literal[
        "Missing content",
        "Data mismatch",
        "Unexplained structural change",
        "Needs verification",
        "Relocation note",
    ]
    element: str = Field(description="Short label: table / title / chart / bullet / picture / notes")
    description: str = Field(description="One-line description of what is wrong")
    original_value: str = Field(description="Exact text or value from the original, or empty")
    new_value: str = Field(description="What appears in the new deck, or 'not found'")
    original_shape_id: Optional[int] = None
    original_bbox: Optional[BBox] = None
    new_shape_id: Optional[int] = None
    new_bbox: Optional[BBox] = None


class QaBatchResult(BaseModel):
    alignments: list[str] = Field(description="e.g. 'orig 3 -> new 3-4 (split)'")
    issues: list[QaIssue]
    clean_pairs: list[str] = Field(description="Matched groups with no content issues")
    ppt_team_comments_seen: list[str] = Field(description="Comment text with slide number")
    notes: str = Field(description="Ambiguous alignment notes, empty if none")


@dataclass
class QaScope:
    screenshots: bool = False
    long_report: bool = False
    formatting_audit: bool = True


@dataclass
class DeckPair:
    original_name: str
    original_data: bytes
    new_name: str
    new_data: bytes


def pptx_qa_available() -> bool:
    return (SKILL_DIR / "scripts" / "extract_content.py").is_file()


def wants_pptx_qa(prompt: str, pptx_count: int) -> bool:
    if pptx_count >= 2 and _QA_HINT.search(prompt or ""):
        return True
    if pptx_count >= 2 and re.search(r"\b(qa|compare|parity)\b", prompt or "", re.I):
        return True
    return False


def parse_scope(prompt: str) -> QaScope:
    return QaScope(
        screenshots=bool(_SCREENSHOTS.search(prompt or "")),
        long_report=bool(_LONG.search(prompt or "")),
        formatting_audit=not bool(_SKIP_FMT.search(prompt or "")),
    )


def pair_decks(files: list[Any]) -> DeckPair | None:
    """Pick original vs redesigned from attached PPTX files (name heuristics, else order)."""
    pptx = [f for f in files if str(getattr(f, "name", "")).lower().endswith(".pptx")]
    if len(pptx) < 2:
        return None
    scored = []
    for f in pptx:
        name = f.name
        score = 0
        if _ORIG_NAME.search(name):
            score -= 2
        if _NEW_NAME.search(name):
            score += 2
        scored.append((score, f))
    scored.sort(key=lambda t: t[0])
    # Lowest score → original; highest → new. If tied, first upload = original.
    if scored[0][0] == scored[-1][0]:
        orig, new = pptx[0], pptx[1]
    else:
        orig, new = scored[0][1], scored[-1][1]
    return DeckPair(orig.name, orig.data, new.name, new.data)


def _slide_compact(slide: dict) -> dict:
    """Shrink a slide JSON for the LLM while keeping shape_id / bbox for highlights."""
    title = slide.get("title")
    return {
        "index": slide["index"],
        "title": title,
        "text_items": slide.get("text_items") or [],
        "tables": slide.get("tables") or [],
        "charts": slide.get("charts") or [],
        "notes": slide.get("notes") or "",
        "ppt_team_comments": slide.get("ppt_team_comments") or [],
        "flagged_yellow_unrecognized": slide.get("flagged_yellow_unrecognized") or [],
        "images": slide.get("images") or [],
    }


def _batch_payload(orig: dict, new: dict, start: int, size: int) -> str:
    o_slides = orig["slides"][start : start + size]
    # Give the model a window of new slides around the same indices (±2) for splits/merges.
    n_lo = max(0, start - 2)
    n_hi = min(len(new["slides"]), start + size + 3)
    n_slides = new["slides"][n_lo:n_hi]
    window = {s["index"] for s in n_slides}
    payload = {
        "original_window": [_slide_compact(s) for s in o_slides],
        "new_window": [_slide_compact(s) for s in n_slides],
        "rest_of_new_deck_outline": [
            {"index": s["index"], "text": _slide_text(s)[:OUTLINE_CHARS]}
            for s in new["slides"]
            if s["index"] not in window
        ],
        "hint": (
            f"Compare original slides {start + 1}–{start + len(o_slides)} against the new window. "
            "Align by substance (splits/merges allowed). Content may also have moved to slides in "
            "rest_of_new_deck_outline; check it before calling anything missing. "
            "Flag only real substance/number losses."
        ),
    }
    return json.dumps(payload, ensure_ascii=False)


def _slide_text(slide: dict) -> str:
    """All comparable text of one extracted slide, flattened."""
    parts: list[str] = []
    title = slide.get("title") or {}
    if title.get("text"):
        parts.append(title["text"])
    parts.extend(t.get("text", "") for t in slide.get("text_items") or [])
    for table in slide.get("tables") or []:
        parts.extend(" ".join(row) for row in table.get("rows") or [])
    for chart in slide.get("charts") or []:
        parts.extend(chart.get("categories") or [])
        for series in chart.get("series") or []:
            parts.append(str(series.get("name") or ""))
            parts.extend(_num_variants(v) for v in series.get("values") or [] if v is not None)
    parts.append(slide.get("notes") or "")
    parts.extend(c.get("text", "") for c in slide.get("ppt_team_comments") or [])
    return re.sub(r"\s+", " ", " ".join(p for p in parts if p)).strip()


def _num_variants(v: Any) -> str:
    """Chart values are raw floats (0.42); slides usually print them as 42% or 0.42."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    out = {f"{f:g}", f"{round(f, 1):g}", f"{round(f):g}"}
    if abs(f) <= 1:
        out |= {f"{f * 100:g}", f"{round(f * 100, 1):g}", f"{round(f * 100):g}"}
    return " ".join(out)


_TOKEN_RE = re.compile(r"\d+(?:[.,]\d+)?|[^\W\d_]{4,}", re.U)


def _tokens(text: str) -> set[str]:
    return {t.replace(",", ".") for t in _TOKEN_RE.findall((text or "").lower())}


def _coverage(value: set[str], corpus: set[str]) -> float:
    return len(value & corpus) / len(value) if value else 0.0


def _verify_issues(issues: list[QaIssue], orig: dict, new: dict) -> tuple[list[QaIssue], int]:
    """Check each model finding against the extracted text so a claim it cannot back up never
    reaches the report. Returns (kept issues, number dropped as unsupported)."""
    o_slides = {s["index"]: _tokens(_slide_text(s)) for s in orig["slides"]}
    n_slides = {s["index"]: _tokens(_slide_text(s)) for s in new["slides"]}
    o_all = set().union(*o_slides.values()) if o_slides else set()
    n_all = set().union(*n_slides.values()) if n_slides else set()
    kept: list[QaIssue] = []
    dropped = 0
    for issue in issues:
        if issue.issue_type == "Relocation note":
            kept.append(issue)
            continue
        ov = _tokens(issue.original_value)
        if len(ov) < 2:
            if issue.issue_type == "Missing content":
                issue.issue_type = "Needs verification"
                issue.description += " (the model gave no exact original text to check against)"
            kept.append(issue)
            continue
        if _coverage(ov, o_slides.get(issue.original_slide, set())) < 0.6 and _coverage(ov, o_all) < 0.6:
            dropped += 1
            logger.info("QA: dropped unsupported finding (not in original): %s", issue.description)
            continue
        if issue.issue_type in ("Missing content", "Unexplained structural change"):
            best_slide, best = 0, 0.0
            for idx, toks in n_slides.items():
                c = _coverage(ov, toks)
                if c > best:
                    best_slide, best = idx, c
            if best >= 0.9 or _coverage(ov, n_all) >= 0.95:
                issue.issue_type = "Relocation note"
                issue.description = f"{issue.description} (content found on new slide {best_slide})"
                issue.new_slide = best_slide or issue.new_slide
            elif best >= 0.5:
                issue.issue_type = "Needs verification"
                issue.description = f"{issue.description} (partly found on new slide {best_slide})"
        elif issue.issue_type == "Data mismatch":
            nums = {t for t in ov if t[0].isdigit()}
            if nums and nums <= n_slides.get(issue.new_slide, set()):
                dropped += 1
                logger.info("QA: dropped mismatch whose values are present: %s", issue.description)
                continue
        kept.append(issue)
    return kept, dropped


def _system_prompt() -> str:
    return (
        "You are running the PowerPoint Content QA skill used by presentation designers. "
        "Compare the ORIGINAL client deck window to the REDESIGNED deck window.\n\n"
        "Rules (strict):\n"
        "- Flag only dropped or altered SUBSTANCE: claims, numbers, entities, dates. "
        "Do NOT flag paraphrasing, shortening, bullet reorder, or table↔chart as long as values match.\n"
        "- Numbers/data need the tightest scrutiny (exact values must survive).\n"
        "- Speaker notes moved onto the slide (or vice versa) = Relocation note, not a loss.\n"
        "- If new text has no original text counterpart but the matched original slide has a large "
        "picture (not a tiny logo), use issue_type 'Needs verification' — content likely lived in the image.\n"
        "- PPT Team comments / yellow internal notes are NOT missing client content; record them in "
        "ppt_team_comments_seen and use them to explain intentional splits/merges.\n"
        "- Prefer matching by substance over slide number; record alignments like 'orig 3 -> new 3-4 (split)'.\n"
        "- Fill original_bbox / new_bbox from the JSON bbox_emu when the shape is known; else null.\n"
        "- Be honest when alignment is ambiguous: Needs verification, not a silent guess.\n"
        "- original_value must be copied verbatim from the original JSON; never describe content "
        "that is not in it. Only report counts (\"6 pillars\") if every item is in original_window.\n"
        "- Keep it short: description under 30 words, at most 12 issues, alignments one line each."
    )


async def _compare_batch(
    client: AsyncOpenAI, model: str, orig: dict, new: dict, start: int, size: int
) -> QaBatchResult:
    user = _batch_payload(orig, new, start, size)
    return await structured(
        client,
        model,
        [
            {"role": "system", "content": _system_prompt()},
            {"role": "user", "content": user},
        ],
        QaBatchResult,
        max_tokens=6000,
        max_tokens_cap=12000,
        temperature=0.1,
    )


def _format_short(
    orig_name: str,
    new_name: str,
    issues: list[QaIssue],
    fmt_issues: list[dict],
    formatting_on: bool,
    screenshot_lines: dict[int, str],
) -> str:
    lines = [
        f"# Content QA Report: {orig_name} -> {new_name}",
        f"Generated {dt.date.today().isoformat()}",
        "",
    ]
    n = 1
    for i, issue in enumerate(issues):
        lines.append(
            f"{n}. **Slide {issue.original_slide} -> {issue.new_slide} -- {issue.issue_type}:** "
            f"{issue.description}"
        )
        if i in screenshot_lines:
            lines.append(screenshot_lines[i])
        n += 1
    if formatting_on:
        if not fmt_issues:
            lines.append(f"{n}. No font or proofing-language issues found.")
        else:
            for fi_i, fi in enumerate(fmt_issues, start=1):
                kind = fi.get("_kind", "Font mismatch")
                slide = fi.get("slide", "?")
                if kind == "Font mismatch":
                    detail = (
                        f"explicit font “{fi.get('font')}” not in template masters "
                        f"(snippet: {fi.get('text_snippet', '')!r})"
                    )
                else:
                    detail = (
                        f"proofing language “{fi.get('language')}” (expected English (US)); "
                        f"snippet: {fi.get('text_snippet', '')!r}"
                    )
                lines.append(f"{n}. **Slide {slide} -- {kind}:** {detail}")
                key = f"fmt-{fi_i}"
                if key in screenshot_lines:
                    lines.append(screenshot_lines[key])
                n += 1
    if n == 1:
        lines.append("1. No content issues found.")
        if formatting_on:
            lines.append("2. No font or proofing-language issues found.")
    return "\n".join(lines) + "\n"


def _format_long(
    orig_name: str,
    new_name: str,
    issues: list[QaIssue],
    fmt: dict,
    formatting_on: bool,
    alignments: list[str],
    clean: list[str],
    comments: list[str],
    screenshot_lines: dict,
    slide_count_o: int,
    slide_count_n: int,
) -> str:
    content_issues = [i for i in issues if i.issue_type != "Needs verification"]
    needs = [i for i in issues if i.issue_type == "Needs verification"]
    lines = [
        f"# Content QA Report: {orig_name} -> {new_name}",
        f"Generated {dt.date.today().isoformat()}",
        "",
        "## Summary",
        (
            f"Compared original ({slide_count_o} slides) to redesigned ({slide_count_n} slides). "
            f"Found {len(content_issues)} content issue(s)"
            + (f", {len(needs)} item(s) needing a visual check" if needs else "")
            + (
                f", and {len(fmt.get('font_issues', [])) + len(fmt.get('language_issues', []))} formatting finding(s)."
                if formatting_on
                else "."
            )
        ),
        "",
        "## Issues Found",
        "",
        "| Slide | Type | Element | Original | New |",
        "|---|---|---|---|---|",
    ]
    for i, issue in enumerate(content_issues):
        lines.append(
            f"| {issue.original_slide} -> {issue.new_slide} | {issue.issue_type} | "
            f"{issue.element} | {issue.original_value or '—'} | {issue.new_value or '—'} |"
        )
        if i in screenshot_lines:
            lines.append("")
            lines.append(
                f"**Slide {issue.original_slide} (original) vs Slide {issue.new_slide} (new) -- Issue {i + 1}:**"
            )
            lines.append("")
            lines.append(screenshot_lines[i])
            lines.append("")
    if not content_issues:
        lines.append("| — | — | — | — | — |")
        lines.append("")
        lines.append("_No substance/data issues found._")

    if needs:
        lines.extend(["", "## Needs a visual check", ""])
        lines.append("| Slide | Type | Element | Original | New |")
        lines.append("|---|---|---|---|---|")
        for issue in needs:
            lines.append(
                f"| {issue.original_slide} -> {issue.new_slide} | Needs verification | "
                f"{issue.element} | {issue.original_value or '—'} | {issue.new_value or '—'} |"
            )
            lines.append("")
            lines.append(issue.description)

    if formatting_on:
        lines.extend(["", "## Formatting audit", ""])
        allowed = ", ".join(fmt.get("allowed_fonts") or []) or "(none resolved)"
        lines.append(
            f"Expected fonts from masters: **{allowed}**. Proofing language target: **English (US)**."
        )
        lines.append("")
        font_issues = fmt.get("font_issues") or []
        lang_issues = fmt.get("language_issues") or []
        if not font_issues and not lang_issues:
            lines.append(
                "No font or proofing-language issues found; every explicit font used matches the "
                "template masters and all tagged text is English (US)."
            )
        else:
            lines.append("| Slide | Type | Element | Found | Expected |")
            lines.append("|---|---|---|---|---|")
            for fi in font_issues:
                lines.append(
                    f"| {fi.get('slide')} | Font mismatch | {fi.get('element_type')} | "
                    f"{fi.get('font')} | {allowed} |"
                )
            for li in lang_issues:
                lines.append(
                    f"| {li.get('slide')} | Proofing language | {li.get('element_type')} | "
                    f"{li.get('language')} | English (US) |"
                )

    lines.extend(["", "## Slides with no issues", ""])
    lines.append(", ".join(clean) if clean else "See alignments; remaining matched groups looked clean.")
    if alignments:
        lines.extend(["", "## Alignments used", ""])
        lines.extend(f"- {a}" for a in alignments)
    lines.extend(["", "## PPT Team comments encountered", ""])
    if comments:
        lines.extend(f"- {c}" for c in comments)
    else:
        lines.append("_None._")
    return "\n".join(lines) + "\n"


def _screenshots_possible() -> bool:
    from skills.pptx_content_qa.scripts.render_slides import _soffice

    return _soffice() is not None


async def _maybe_build_assets(
    pair: DeckPair,
    orig_meta: dict,
    new_meta: dict,
    issues: list[QaIssue],
    fmt_entries: list[dict],
    work: Path,
) -> dict:
    """Render decks and highlight issue bboxes. Returns markdown image lines keyed by issue index."""
    from skills.pptx_content_qa.scripts.highlight_slide import draw_highlight
    from skills.pptx_content_qa.scripts.render_slides import render_deck

    lines: dict = {}
    orig_pptx = work / "original.pptx"
    new_pptx = work / "new.pptx"
    orig_pptx.write_bytes(pair.original_data)
    new_pptx.write_bytes(pair.new_data)
    render_o = work / "render_original"
    render_n = work / "render_new"
    assets = work / "assets"
    assets.mkdir(exist_ok=True)

    await asyncio.to_thread(render_deck, str(orig_pptx), str(render_o))
    await asyncio.to_thread(render_deck, str(new_pptx), str(render_n))

    ow, oh = int(orig_meta["slide_width_emu"]), int(orig_meta["slide_height_emu"])
    nw, nh = int(new_meta["slide_width_emu"]), int(new_meta["slide_height_emu"])

    for i, issue in enumerate(issues):
        o_png = render_o / f"slide_{issue.original_slide:04d}.png"
        n_png = render_n / f"slide_{issue.new_slide:04d}.png"
        out_o = assets / f"issue{i + 1:02d}_original.png"
        out_n = assets / f"issue{i + 1:02d}_new.png"
        if o_png.is_file() and issue.original_bbox:
            b = issue.original_bbox
            await asyncio.to_thread(
                draw_highlight,
                str(o_png),
                str(out_o),
                ow,
                oh,
                b.left,
                b.top,
                b.width,
                b.height,
                label=issue.element[:24],
            )
        elif o_png.is_file():
            shutil.copy(o_png, out_o)
        if n_png.is_file() and issue.new_bbox:
            b = issue.new_bbox
            await asyncio.to_thread(
                draw_highlight,
                str(n_png),
                str(out_n),
                nw,
                nh,
                b.left,
                b.top,
                b.width,
                b.height,
                label=issue.element[:24],
            )
        elif n_png.is_file():
            shutil.copy(n_png, out_n)
        if out_o.is_file() or out_n.is_file():
            parts = []
            if out_o.is_file():
                parts.append(f"![](assets/{out_o.name})")
            if out_n.is_file():
                parts.append(f"![](assets/{out_n.name})")
            lines[i] = "   " + " ".join(parts)

    for j, fi in enumerate(fmt_entries, start=1):
        bbox = fi.get("bbox_emu") or {}
        slide = int(fi.get("slide") or 0)
        src = render_n / f"slide_{slide:04d}.png"
        out = assets / f"fmt{j:02d}_new.png"
        if src.is_file() and bbox.get("width"):
            await asyncio.to_thread(
                draw_highlight,
                str(src),
                str(out),
                nw,
                nh,
                int(bbox["left"]),
                int(bbox["top"]),
                int(bbox["width"]),
                int(bbox["height"]),
                label=(fi.get("font") or fi.get("language") or "fmt")[:24],
            )
            lines[f"fmt-{j}"] = f"   ![](assets/{out.name})"
        elif src.is_file():
            shutil.copy(src, out)
            lines[f"fmt-{j}"] = f"   ![](assets/{out.name})"

    return lines


async def run_pptx_qa(
    client: AsyncOpenAI,
    model: str,
    pair: DeckPair,
    prompt: str,
) -> AsyncIterator[dict]:
    """Async generator of create-pipeline events ending in a file event (md or zip)."""
    from skills.pptx_content_qa.scripts.check_fonts_and_language import audit_bytes
    from skills.pptx_content_qa.scripts.extract_content import extract_deck_bytes

    scope = parse_scope(prompt)
    yield {
        "type": "progress",
        "message": (
            f"PPTX content QA: {'long' if scope.long_report else 'short'} report, "
            f"{'screenshots on' if scope.screenshots else 'no screenshots'}, "
            f"formatting audit {'on' if scope.formatting_audit else 'off'}…"
        ),
        "pct": 4,
    }

    yield {"type": "progress", "message": f"Extracting {pair.original_name}…", "pct": 10}
    orig = await asyncio.to_thread(extract_deck_bytes, pair.original_data, pair.original_name)
    yield {"type": "progress", "message": f"Extracting {pair.new_name}…", "pct": 18}
    new = await asyncio.to_thread(extract_deck_bytes, pair.new_data, pair.new_name)

    if orig["slide_count"] > MAX_SLIDES or new["slide_count"] > MAX_SLIDES:
        yield {
            "type": "error",
            "message": f"Decks are limited to {MAX_SLIDES} slides for QA in this deployment.",
        }
        return

    fmt: dict = {"font_issues": [], "language_issues": [], "allowed_fonts": []}
    if scope.formatting_audit:
        yield {"type": "progress", "message": "Auditing fonts and proofing language on the redesigned deck…", "pct": 28}
        fmt = await asyncio.to_thread(audit_bytes, pair.new_data, pair.new_name)

    issues: list[QaIssue] = []
    alignments: list[str] = []
    clean: list[str] = []
    comments: list[str] = []
    notes: list[str] = []
    skipped: list[int] = []
    n_orig = len(orig["slides"])
    n_batches = max(1, (n_orig + BATCH_SLIDES - 1) // BATCH_SLIDES)
    last_error: Exception | None = None

    for bi, start in enumerate(range(0, n_orig, BATCH_SLIDES)):
        yield {
            "type": "progress",
            "message": f"Comparing content batch {bi + 1}/{n_batches}…",
            "pct": 30 + int(50 * bi / n_batches),
        }
        results: list[QaBatchResult] = []
        try:
            results.append(await _compare_batch(client, model, orig, new, start, BATCH_SLIDES))
        except Exception as e:
            logger.warning("QA batch %d failed, retrying slide by slide: %s", bi + 1, str(e)[:300])
            yield {
                "type": "progress",
                "message": f"Batch {bi + 1} was too large for one pass; comparing its slides one by one…",
                "pct": 30 + int(50 * bi / n_batches),
            }
            for s in range(start, min(start + BATCH_SLIDES, n_orig)):
                try:
                    results.append(await _compare_batch(client, model, orig, new, s, 1))
                except Exception as e2:
                    last_error = e2
                    logger.exception("QA slide %d failed", s + 1)
                    skipped.append(s + 1)
        for batch in results:
            alignments.extend(batch.alignments)
            clean.extend(batch.clean_pairs)
            comments.extend(batch.ppt_team_comments_seen)
            issues.extend(batch.issues)
            if batch.notes.strip():
                notes.append(batch.notes.strip())

    if len(skipped) == n_orig:
        yield {
            "type": "error",
            "message": f"The content comparison failed, so no report was written: {str(last_error)[:200]}",
        }
        return
    if skipped:
        yield {
            "type": "warning",
            "message": f"Original slide(s) {', '.join(map(str, skipped))} could not be compared automatically; check them by hand.",
        }

    issues, unsupported = _verify_issues(issues, orig, new)
    if not scope.long_report:
        issues = [i for i in issues if i.issue_type != "Relocation note"]

    fmt_entries: list[dict] = []
    for fi in fmt.get("font_issues") or []:
        fmt_entries.append({**fi, "_kind": "Font mismatch"})
    for li in fmt.get("language_issues") or []:
        fmt_entries.append({**li, "_kind": "Proofing language"})

    screenshot_lines: dict = {}
    assets_dir: Path | None = None
    work_tmp: tempfile.TemporaryDirectory | None = None

    if scope.screenshots:
        if not _screenshots_possible():
            yield {
                "type": "warning",
                "message": "Screenshots were requested but LibreOffice is not available on this host; delivering a text-only report.",
            }
        else:
            yield {"type": "progress", "message": "Rendering slides and highlighting findings…", "pct": 85}
            work_tmp = tempfile.TemporaryDirectory(prefix="pptx-qa-")
            work = Path(work_tmp.name)
            try:
                screenshot_lines = await _maybe_build_assets(
                    pair, orig, new, issues, fmt_entries, work
                )
                assets_dir = work / "assets"
            except Exception as e:
                logger.exception("screenshot pass failed")
                yield {"type": "warning", "message": f"Screenshot pass failed: {e}"}

    yield {"type": "progress", "message": "Writing the QA report…", "pct": 94}
    if scope.long_report:
        report = _format_long(
            pair.original_name,
            pair.new_name,
            issues,
            fmt,
            scope.formatting_audit,
            alignments,
            clean,
            comments,
            screenshot_lines,
            orig["slide_count"],
            new["slide_count"],
        )
    else:
        report = _format_short(
            pair.original_name,
            pair.new_name,
            issues,
            fmt_entries,
            scope.formatting_audit,
            screenshot_lines,
        )

    if skipped:
        head, _, body = report.partition("\n\n")
        report = (
            f"{head}\n\n> **Not checked:** original slide(s) {', '.join(map(str, skipped))} could not be "
            "compared automatically. Review them by hand.\n\n" + body
        )
    if scope.long_report and (notes or unsupported):
        report += "\n## Reviewer notes\n\n"
        if unsupported:
            report += (
                f"- {unsupported} model finding(s) were discarded because the quoted original "
                "content could not be found in the extracted slides.\n"
            )
        report += "".join(f"- {n}\n" for n in notes)

    stem = re.sub(r"[^\w\-]+", "_", Path(pair.new_name).stem)[:40] or "deck"
    report_name = f"content-qa-{stem}.md"

    if assets_dir and assets_dir.is_dir() and any(assets_dir.iterdir()):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(report_name, report.encode("utf-8"))
            for p in assets_dir.iterdir():
                zf.write(p, arcname=f"assets/{p.name}")
        data = buf.getvalue()
        name = f"content-qa-{stem}.zip"
        mime = "application/zip"
        kind = "zip"
    else:
        data = report.encode("utf-8")
        name = report_name
        mime = "text/markdown"
        kind = "md"

    n_fmt = len(fmt_entries) if scope.formatting_audit else 0
    summary = (
        f"**Content QA:** `{pair.original_name}` → `{pair.new_name}` — "
        f"{len(issues)} content finding(s)"
        + (f", {n_fmt} formatting finding(s)" if scope.formatting_audit else "")
        + f". {'Long' if scope.long_report else 'Short'} report"
        + (", with screenshots" if screenshot_lines else "")
        + "."
    )
    if work_tmp:
        work_tmp.cleanup()

    yield {
        "type": "file",
        "name": name,
        "mime": mime,
        "kind": kind,
        "size": len(data),
        "b64": __import__("base64").b64encode(data).decode(),
        "summary": summary,
        "markdown": report,
    }
