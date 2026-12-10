"""Slide alignment, candidate detection and LLM judging for PPTX content QA.

The comparison is split so the local model only does what it is good at:
  1. code aligns original slides to new slides by shared content (IDF-weighted, adjacent splits only)
  2. code normalises text (numbering, bullets, line breaks, case, punctuation, geometry are ignored)
     and lists original passages whose words or numbers cannot be found in the matched new slides
  3. the model judges only those candidates: reworded / design-only / changed / lost / visual check
Findings always quote original text verbatim from the extraction, so the model cannot invent them.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Literal, Optional

from openai import AsyncOpenAI
from pydantic import BaseModel, Field

from llm_structured import structured

logger = logging.getLogger(__name__)

JUDGE_CHUNK = int(os.getenv("PPTX_QA_JUDGE_CHUNK", "12"))
GROUP_SIMILAR = 3
SLIDE_TEXT_CHARS = int(os.getenv("PPTX_QA_SLIDE_TEXT_CHARS", "5000"))
WORD_COVERAGE = float(os.getenv("PPTX_QA_WORD_COVERAGE", "0.7"))
MIN_ALIGN_SCORE = 0.2
SPLIT_GAIN = 0.15
SPLIT_RADIUS = 3
LARGE_PICTURE_SHARE = 0.2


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


# ---------------------------------------------------------------- normalisation

_TRANSLATE = str.maketrans(
    {"\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-",
     "\u00a0": " ", "\u2022": " ", "\u00ad": ""}
)
_BULLET_RE = re.compile(r"^\s*(?:\(?\d{1,2}[.)]\s+|\(?[a-z][.)]\s+|[\u25cf\u25aa\u25e6\u2023\u25a0\u25a1\u27a2\u25ba*\u00b7>-]+\s*)", re.I)
_NUM_RE = re.compile(
    r"(?<![\w.])[-+]?\d+(?:[.,]\d+)*(?:\s?(%|k|m|bn|mln|million|billion|thousand)\b)?", re.I
)
_WORD_RE = re.compile(r"[^\W\d_]{3,}", re.U)
_STOP = set(
    "the and for with our are this that from will have has into your you they their its was were been "
    "also more than all can not but per via each any who what when where how which these those there "
    "here about over under out new one two use used using get got may might must should would could".split()
)
_SCALE = {"k": 1e3, "thousand": 1e3, "m": 1e6, "mln": 1e6, "million": 1e6, "bn": 1e9, "billion": 1e9}


def _clean(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "").translate(_TRANSLATE)
    return "\n".join(_BULLET_RE.sub("", line) for line in text.splitlines())


def _fmt(f: float) -> str:
    return f"{round(f, 4):g}"


def _parse_number(raw: str) -> float | None:
    s = raw.replace(" ", "")
    if re.fullmatch(r"[-+]?\d{1,3}(,\d{3})+(\.\d+)?", s):
        s = s.replace(",", "")
    elif re.fullmatch(r"[-+]?\d{1,3}(\.\d{3}){2,}", s):
        s = s.replace(".", "")
    elif re.fullmatch(r"[-+]?\d+,\d{1,2}", s):
        s = s.replace(",", ".")
    else:
        s = s.replace(",", "")
    try:
        return float(s)
    except ValueError:
        return None


def number_variants(text: str) -> list[set[str]]:
    """Each number in the text as the set of spellings that count as 'the same value'."""
    out: list[set[str]] = []
    for m in _NUM_RE.finditer(_clean(text)):
        digits = re.match(r"[-+]?\d+(?:[.,]\d+)*", m.group(0)).group(0)
        f = _parse_number(digits)
        if f is None:
            continue
        v = {_fmt(f), _fmt(abs(f))}
        suffix = (m.group(1) or "").lower()
        if suffix in _SCALE:
            v.add(_fmt(f * _SCALE[suffix]))
        out.append(v)
    return out


def chart_value_variants(value) -> set[str]:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return set()
    v = {_fmt(f), _fmt(round(f, 1)), _fmt(round(f))}
    if abs(f) <= 1:
        v |= {_fmt(f * 100), _fmt(round(f * 100, 1)), _fmt(round(f * 100))}
    return v


def words(text: str) -> set[str]:
    out = set()
    for w in _WORD_RE.findall(_clean(text).lower()):
        if w in _STOP:
            continue
        out.add(w[:-1] if len(w) > 4 and w.endswith("s") else w)
    return out


# ---------------------------------------------------------------- slide units

@dataclass
class Unit:
    text: str
    element: str
    words: set[str]
    numbers: list[set[str]]
    shape_id: Optional[int] = None
    bbox: Optional[dict] = None


@dataclass
class SlideIndex:
    index: int
    units: list[Unit]
    words: set[str]
    numbers: set[str]
    text: str
    big_picture: Optional[dict] = None


def _lines(text: str) -> list[str]:
    return [ln.strip() for ln in _clean(text).splitlines() if ln.strip()]


def _unit(text: str, element: str, shape_id=None, bbox=None, numbers=None) -> Optional[Unit]:
    w = words(text)
    nums = numbers if numbers is not None else number_variants(text)
    if len(w) < 2 and not nums:
        return None
    if not w and re.fullmatch(r"\(?\d{1,2}[.)]?", text.strip()):
        return None  # lone slide numbers / list counters
    return Unit(text.strip(), element, w, nums, shape_id, bbox)


def index_slide(slide: dict, slide_w: int = 0, slide_h: int = 0) -> SlideIndex:
    units: list[Unit] = []
    parts: list[str] = []
    title = slide.get("title") or {}
    if title.get("text"):
        parts.append(title["text"])
        u = _unit(" ".join(_lines(title["text"])), "title", title.get("shape_id"), title.get("bbox_emu"))
        if u:
            units.append(u)
    for item in slide.get("text_items") or []:
        parts.append(item.get("text", ""))
        element = "SmartArt" if item.get("element_type") == "smartart" else "text"
        for line in _lines(item.get("text", "")):
            u = _unit(line, element, item.get("shape_id"), item.get("bbox_emu"))
            if u:
                units.append(u)
    for table in slide.get("tables") or []:
        for row in table.get("rows") or []:
            row_text = " | ".join(c for c in row if c)
            parts.append(row_text)
            u = _unit(row_text, "table", table.get("shape_id"), table.get("bbox_emu"))
            if u:
                units.append(u)
    chart_numbers: set[str] = set()
    for chart in slide.get("charts") or []:
        cats = [str(c) for c in chart.get("categories") or []]
        parts.extend(cats)
        for series in chart.get("series") or []:
            vals = [v for v in series.get("values") or [] if v is not None]
            variants = [chart_value_variants(v) for v in vals]
            for v in variants:
                chart_numbers |= v
            label = f"{series.get('name') or 'Series'}: " + ", ".join(
                f"{c} {v:g}" if isinstance(v, (int, float)) else f"{c} {v}" for c, v in zip(cats, vals)
            )
            parts.append(label)
            u = _unit(label, "chart", chart.get("shape_id"), chart.get("bbox_emu"),
                      numbers=[v for v in variants if v])
            if u:
                units.append(u)
    notes = slide.get("notes") or ""
    parts.append(notes)
    for line in _lines(notes):
        u = _unit(line, "speaker notes")
        if u:
            units.append(u)

    text = "\n".join(p for p in parts if p)
    nums: set[str] = set(chart_numbers)
    for v in number_variants(text):
        nums |= v
    big = None
    area = (slide_w or 0) * (slide_h or 0)
    for img in slide.get("images") or []:
        b = img.get("bbox_emu") or {}
        if area and b.get("width") and b["width"] * b["height"] >= LARGE_PICTURE_SHARE * area:
            big = img
            break
    return SlideIndex(slide["index"], units, words(text), nums, text, big)


# ---------------------------------------------------------------- alignment

@dataclass
class Group:
    orig: SlideIndex
    new: list[int]
    confident: bool
    candidates: list[tuple[Unit, list[str]]] = field(default_factory=list)
    relocated: list[tuple[Unit, int]] = field(default_factory=list)


def _idf(slides: list[SlideIndex]) -> dict[str, float]:
    df: dict[str, int] = {}
    for s in slides:
        for t in s.words | s.numbers:
            df[t] = df.get(t, 0) + 1
    n = max(1, len(slides))
    return {t: math.log(1 + n / c) for t, c in df.items()}


def _weighted(tokens: set[str], idf: dict[str, float]) -> float:
    return sum(idf.get(t, math.log(2 + len(idf))) for t in tokens)


def align(orig: list[SlideIndex], new: list[SlideIndex]) -> list[Group]:
    idf = _idf(new)
    by_index = {s.index: s for s in new}
    groups: list[Group] = []
    expected = 1
    for o in orig:
        tokens = o.words | o.numbers
        total = _weighted(tokens, idf)
        if not total or not new:
            near = [expected] if expected in by_index else []
            groups.append(Group(o, near, False))
            expected += 1
            continue
        scored = []
        for n in new:
            score = _weighted(tokens & (n.words | n.numbers), idf) / total
            scored.append((score - 0.02 * min(abs(n.index - expected), 10), score, n.index))
        scored.sort(reverse=True)
        _, best_score, best = scored[0]
        shared = tokens & (by_index[best].words | by_index[best].numbers)
        if best_score < MIN_ALIGN_SCORE or (len(shared) < 2 and len(tokens) > 1):
            groups.append(Group(o, [s[2] for s in scored[:2]], False))
            continue
        chosen = [best]
        covered = tokens & (by_index[best].words | by_index[best].numbers)
        for idx in sorted(by_index, key=lambda i: abs(i - best)):
            if idx in chosen or abs(idx - best) > SPLIT_RADIUS or len(chosen) >= 4:
                continue
            extra = (tokens - covered) & (by_index[idx].words | by_index[idx].numbers)
            if _weighted(extra, idf) / total >= SPLIT_GAIN:
                chosen.append(idx)
                covered |= extra
        chosen.sort()
        groups.append(Group(o, chosen, True))
        expected = max(chosen) + 1
    return groups


def _missing_numbers(unit: Unit, pool: set[str]) -> list[str]:
    return [sorted(v)[0] for v in unit.numbers if v and not (v & pool)]


def find_candidates(groups: list[Group], new: list[SlideIndex]) -> None:
    by_index = {s.index: s for s in new}
    for g in groups:
        g_words = set().union(*(by_index[i].words for i in g.new)) if g.new else set()
        g_nums = set().union(*(by_index[i].numbers for i in g.new)) if g.new else set()
        for u in g.orig.units:
            missing = _missing_numbers(u, g_nums)
            cov = len(u.words & g_words) / len(u.words) if u.words else 1.0
            if cov >= WORD_COVERAGE and not missing:
                continue
            elsewhere = [
                s.index for s in new
                if s.index not in g.new
                and (len(u.words & s.words) / len(u.words) if u.words else 1.0) >= max(WORD_COVERAGE, 0.8)
                and not _missing_numbers(u, s.numbers)
            ]
            if elsewhere:
                g.relocated.append((u, elsewhere[0]))
                continue
            g.candidates.append((u, missing))


# ---------------------------------------------------------------- LLM judging

class Verdict(BaseModel):
    id: int
    verdict: Literal["present_reworded", "design_only", "changed", "lost", "needs_visual_check"]
    new_value: str = Field(description="Closest matching text in the new slides (max 15 words), or 'not found'")
    explanation: str = Field(description="One sentence, max 25 words, naming the specific fact that differs")


class Verdicts(BaseModel):
    verdicts: list[Verdict]


JUDGE_SYSTEM = (
    "You check a redesigned PowerPoint deck against the client's original. Code has already matched "
    "the slides and listed original passages whose wording was not found verbatim in the matched new "
    "slides. Decide each candidate:\n"
    "- present_reworded: the same facts, claims, numbers and names are in the new slides, even if "
    "reworded, shortened, merged, split across bullets or slides, reordered, turned into a chart or "
    "table, or moved between speaker notes and the slide.\n"
    "- design_only: the difference is purely visual or typographic: numbering or bullets added or "
    "removed, line breaks, bold/italic, capitalisation, punctuation such as a trailing colon, text box "
    "size or position, icons, colours.\n"
    "- changed: a specific number, date, name or claim is in the new slides but with a different value.\n"
    "- lost: a specific fact, number, name or claim is absent from the new slides.\n"
    "- needs_visual_check: text alone cannot settle it (for example the new slide relies on an image).\n"
    "Rules: content the new deck ADDS is never a problem. Do not judge wording quality or design. "
    "Choose present_reworded whenever the substance is clearly there. Use changed or lost only when you "
    "can name the exact fact that differs; say it in the explanation. If missing_numbers is given, check "
    "whether those values appear in any form (0.42 = 42%, 1.2M = 1,200,000) before deciding. "
    "Return one verdict per candidate id."
)


def _slide_payload(s: SlideIndex) -> dict:
    return {"slide": s.index, "text": s.text[:SLIDE_TEXT_CHARS]}


async def judge_group(
    client: AsyncOpenAI, model: str, group: Group, new_by_index: dict[int, SlideIndex], comments: list[str]
) -> list[QaIssue]:
    issues: list[QaIssue] = []
    new_slides = [new_by_index[i] for i in group.new if i in new_by_index]
    first_new = group.new[0] if group.new else 0
    for start in range(0, len(group.candidates), JUDGE_CHUNK):
        chunk = group.candidates[start : start + JUDGE_CHUNK]
        payload = {
            "original_slide": _slide_payload(group.orig),
            "matched_new_slides": [_slide_payload(s) for s in new_slides],
            "slide_match_confident": group.confident,
            "ppt_team_comments": comments[:10],
            "candidates": [
                {"id": k, "where": u.element, "text": u.text[:600], "missing_numbers": miss}
                for k, (u, miss) in enumerate(chunk)
            ],
        }
        try:
            result = await structured(
                client,
                model,
                [
                    {"role": "system", "content": JUDGE_SYSTEM},
                    {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
                ],
                Verdicts,
                max_tokens=300 + 160 * len(chunk),
                max_tokens_cap=8000,
                temperature=0.0,
            )
            verdicts = {v.id: v for v in result.verdicts}
        except Exception as e:
            logger.warning("QA judge failed for original slide %d: %s", group.orig.index, str(e)[:300])
            verdicts = {}
        for k, (u, miss) in enumerate(chunk):
            v = verdicts.get(k)
            if v is None:
                kind, desc, new_value = (
                    "Needs verification",
                    "Not found in the matched new slide(s); automatic judgment was unavailable.",
                    "not found",
                )
            elif v.verdict in ("present_reworded", "design_only"):
                continue
            elif v.verdict == "changed":
                kind, desc, new_value = "Data mismatch", v.explanation, v.new_value
            elif v.verdict == "lost":
                kind = "Data mismatch" if miss and not u.words else "Missing content"
                desc, new_value = v.explanation, v.new_value or "not found"
            else:
                kind, desc, new_value = "Needs verification", v.explanation, v.new_value
            issues.append(
                QaIssue(
                    original_slide=group.orig.index,
                    new_slide=first_new,
                    issue_type=kind,
                    element=u.element,
                    description=_brief(desc),
                    original_value=u.text[:300],
                    new_value=(
                        "not found" if (new_value or "").strip().lower() in ("", "n/a", "none", "-") else new_value
                    )[:300],
                    original_shape_id=u.shape_id,
                    original_bbox=BBox(**u.bbox) if u.bbox else None,
                )
            )
    return issues


def collapse_similar(issues: list[QaIssue]) -> list[QaIssue]:
    """Many small findings of one kind on one slide (e.g. every delta in a table) read as one line."""
    buckets: dict[tuple, list[QaIssue]] = {}
    for i in issues:
        buckets.setdefault((i.original_slide, i.new_slide, i.issue_type), []).append(i)
    out: list[QaIssue] = []
    for (o, n, kind), items in buckets.items():
        if len(items) < GROUP_SIMILAR or kind == "Relocation note":
            out.extend(items)
            continue
        first = items[0]
        values = "; ".join(i.original_value for i in items)
        out.append(
            first.model_copy(
                update={
                    "element": ", ".join(sorted({i.element for i in items})),
                    "description": f"{len(items)} passages not carried over correctly: {values[:400]}. "
                    f"Example: {first.description}",
                    "original_value": values[:500],
                    "new_value": "; ".join(i.new_value for i in items)[:500],
                }
            )
        )
    return out


def _brief(text: str, limit: int = 220) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(". "), cut.rfind("; "))
    return cut[: end + 1] if end > 60 else cut.rstrip() + "…"


def picture_checks(groups: list[Group], new_by_index: dict[int, SlideIndex]) -> list[QaIssue]:
    """Original slides built from a picture: their content is pixels the extractor cannot read."""
    out = []
    for g in groups:
        pic = g.orig.big_picture
        if not pic or len(g.orig.units) > 1 or not g.new:
            continue
        target = new_by_index.get(g.new[0])
        if not target or len(target.units) < 3:
            continue
        b = pic.get("bbox_emu")
        out.append(
            QaIssue(
                original_slide=g.orig.index,
                new_slide=target.index,
                issue_type="Needs verification",
                element="picture",
                description=(
                    f"Original slide is mostly a picture ({pic.get('name', 'image')}); the new slide "
                    "has text that cannot be checked against it. Compare the two visually."
                ),
                original_value=pic.get("name", ""),
                new_value=target.text[:200],
                original_shape_id=pic.get("shape_id"),
                original_bbox=BBox(**b) if b else None,
            )
        )
    return out
