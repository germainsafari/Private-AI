"""PowerPoint content-parity QA — Private-AI port of the Claude `pptx-content-qa` skill.

Workflow mirrors SKILL.md:
  1. extract structured content from original + redesigned decks
  1b. font + proofing-language audit on the redesigned deck
  2. slide alignment by shared content (pptx_compare.align)
  3. code lists passages whose facts are not found; the LLM judges only those (pptx_compare)
  4. short/long markdown report; optional LibreOffice screenshots + highlights
"""

from __future__ import annotations

import asyncio
import datetime as dt
import io
import logging
import os
import re
import shutil
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator

from openai import AsyncOpenAI

from pptx_compare import (
    BBox,  # noqa: F401  (re-exported)
    QaIssue,
    align,
    collapse_similar,
    find_candidates,
    find_copies,
    instruction_notes,
    index_slide,
    judge_group,
    picture_checks,
)

logger = logging.getLogger(__name__)

SKILL_DIR = Path(__file__).resolve().parent / "skills" / "pptx_content_qa"
MAX_SLIDES = int(os.getenv("PPTX_QA_MAX_SLIDES", "80"))
JUDGE_CONCURRENCY = int(os.getenv("PPTX_QA_JUDGE_CONCURRENCY", "4"))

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
            f"{n}. **Slide {issue.original_slide} -> {issue.new_slide or '—'} -- {issue.issue_type}:** "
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
            f"| {issue.original_slide} -> {issue.new_slide or '—'} | {issue.issue_type} | "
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
                f"| {issue.original_slide} -> {issue.new_slide or '—'} | Needs verification | "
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

    yield {"type": "progress", "message": "Matching slides by content…", "pct": 32}
    ow, oh = orig.get("slide_width_emu") or 0, orig.get("slide_height_emu") or 0
    o_idx = [index_slide(s, ow, oh) for s in orig["slides"]]
    nw, nh = new.get("slide_width_emu") or 0, new.get("slide_height_emu") or 0
    n_idx = [index_slide(s, nw, nh) for s in new["slides"]]
    new_by_index = {s.index: s for s in n_idx}
    groups = align(o_idx, n_idx)
    find_candidates(groups, n_idx)

    comments = [
        f"{label} slide {s['index']}: {c.get('text', '')[:200]}"
        for label, deck in (("Original", orig), ("New", new))
        for s in deck["slides"]
        for c in s.get("ppt_team_comments") or []
    ]
    alignments = [
        f"orig {g.orig.index} -> new {', '.join(map(str, g.new)) or '(none)'}"
        + ("" if g.confident else " (low confidence)")
        for g in groups
    ]
    instruction_comments, issues = instruction_notes(groups, new_by_index)
    comments += instruction_comments
    issues += picture_checks(groups, new_by_index)
    copies = find_copies(groups, o_idx, n_idx)
    issues += copies
    for g in groups:
        if not g.confident and g.candidates:
            issues.append(
                QaIssue(
                    original_slide=g.orig.index,
                    new_slide=0,
                    issue_type="Missing content",
                    element="slide",
                    description=(
                        f"No new slide carries this slide's content; {len(g.candidates)} passage(s) "
                        "were not found anywhere in the new deck."
                    ),
                    original_value=g.candidates[0][0].text[:200],
                    new_value="not found",
                )
            )
    if scope.long_report:
        for g in groups:
            for u, where in g.relocated:
                issues.append(
                    QaIssue(
                        original_slide=g.orig.index,
                        new_slide=where,
                        issue_type="Relocation note",
                        element=u.element,
                        description=f"Moved to new slide {where}.",
                        original_value=u.text[:200],
                        new_value="present",
                    )
                )

    to_judge = [g for g in groups if g.candidates and g.confident]
    n_cand = sum(len(g.candidates) for g in to_judge)
    yield {
        "type": "progress",
        "message": f"Matched {len(groups)} slides; reviewing {n_cand} passage(s) that changed…",
        "pct": 40,
    }
    sem = asyncio.Semaphore(JUDGE_CONCURRENCY)

    async def _judge(g):
        async with sem:
            return await judge_group(client, model, g, new_by_index, comments)

    tasks = [asyncio.create_task(_judge(g)) for g in to_judge]
    copied_titles = {i.original_slide for i in copies if i.element == "title"}
    for done, fut in enumerate(asyncio.as_completed(tasks), start=1):
        found, recognised = await fut
        issues.extend(
            i for i in found if not (i.element == "title" and i.original_slide in copied_titles)
        )
        comments.extend(recognised)
        yield {
            "type": "progress",
            "message": f"Reviewed {done}/{len(tasks)} slide(s) with changes…",
            "pct": 40 + int(45 * done / max(1, len(tasks))),
        }
    issues = collapse_similar(issues)
    issues.sort(key=lambda i: (i.original_slide, i.new_slide))
    flagged = {i.original_slide for i in issues if i.issue_type != "Relocation note"}
    clean = [str(g.orig.index) for g in groups if g.orig.index not in flagged]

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
