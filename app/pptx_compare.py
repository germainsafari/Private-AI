"""Slide alignment, candidate detection and LLM judging for PPTX content QA.

The comparison is split so the local model only does what it is good at:
  1. code aligns original slides to new slides by shared content (IDF-weighted, adjacent splits only)
  2. code normalises text (numbering, bullets, line breaks, case, punctuation, geometry are ignored)
     and lists original passages whose words or numbers cannot be found in the matched new slides
  3. code also catches what a passage-by-passage check cannot: text pasted in from another slide,
     replaced or rebuilt pictures, and designer/presenter instructions left on slides
  4. the model judges only the candidates, and may dismiss one only by quoting where the same
     content sits on the new slide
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
SLIDE_TEXT_CHARS = int(os.getenv("PPTX_QA_SLIDE_TEXT_CHARS", "5000"))
WORD_COVERAGE = float(os.getenv("PPTX_QA_WORD_COVERAGE", "0.7"))
GROUP_SIMILAR = 3
MIN_ALIGN_SCORE = 0.2
SPLIT_GAIN = 0.15
SPLIT_RADIUS = 3
LARGE_PICTURE_SHARE = 0.2


class BBox(BaseModel):
    left: int
    top: int
    width: int
    height: int


IssueType = Literal[
    "Missing content",
    "Data mismatch",
    "Wrong content",
    "Unexplained structural change",
    "Needs verification",
    "Relocation note",
]


class QaIssue(BaseModel):
    original_slide: int = Field(description="1-based original slide index; 0 if formatting-only")
    new_slide: int = Field(description="1-based redesigned slide index")
    issue_type: IssueType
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
_BULLET_RE = re.compile(r"^\s*(?:\(?\d{1,2}[.)]\s+|\(?[a-z][.)]\s+|[\u25cf\u25aa\u25e6\u2023\u25a0\u25a1\u27a2\u25ba*\u00b7>\u2192-]+\s*)", re.I)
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
_INSTRUCTION_RE = re.compile(
    r"\b(don'?t|do not)\s+(work|change|edit|touch|move|translate)\b|\bjust (a )?small adjustments?\b|"
    r"\bwas done by us\b|\b(keep|leave) (it |this )?as is\b|\bnote to (self|design)|\bfor (the )?designers?\b|"
    r"\b(todo|tbd)\b|\bcheck with (the )?client\b|\bmove (this )?(in)?to (the )?(speaker )?notes\b|"
    r"\bposition this as\b|\bplaceholder\b",
    re.I,
)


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


def _cov(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a) if a else 1.0


# ---------------------------------------------------------------- slide units

@dataclass
class Unit:
    text: str
    element: str
    words: set[str]
    numbers: list[set[str]]
    shape_id: Optional[int] = None
    bbox: Optional[dict] = None
    visible: bool = True
    offcanvas: bool = False


@dataclass
class SlideIndex:
    index: int
    units: list[Unit]
    words: set[str]
    numbers: set[str]
    text: str
    title: str = ""
    visible_words: set[str] = field(default_factory=set)
    heading_words: set[str] = field(default_factory=set)
    instructions: list[Unit] = field(default_factory=list)
    pictures: list[dict] = field(default_factory=list)
    picture_sha: set[str] = field(default_factory=set)


def _lines(text: str) -> list[str]:
    """Lines of a text frame, with soft-wrapped continuations re-joined into one passage."""
    out: list[str] = []
    for ln in (x.strip() for x in _clean(text).splitlines()):
        if not ln:
            continue
        if out and not re.search(r"[.!?:;]$", out[-1]) and (ln[0].islower() or re.search(r"[-&,/]$", out[-1])):
            out[-1] = f"{out[-1]} {ln}"
        else:
            out.append(ln)
    return out


def _offcanvas(bbox: Optional[dict], w: int, h: int) -> bool:
    if not bbox or not w or not h:
        return False
    return (
        bbox["left"] >= w or bbox["top"] >= h
        or bbox["left"] + bbox["width"] <= 0 or bbox["top"] + bbox["height"] <= 0
    )


def _unit(text: str, element: str, shape_id=None, bbox=None, numbers=None, **kw) -> Optional[Unit]:
    w = words(text)
    nums = numbers if numbers is not None else number_variants(text)
    if len(w) < 2 and not nums:
        return None
    if not w and re.fullmatch(r"\(?\d{1,2}[.)]?", text.strip()):
        return None  # lone slide numbers / list counters
    return Unit(text.strip(), element, w, nums, shape_id, bbox, **kw)


def index_slide(slide: dict, slide_w: int = 0, slide_h: int = 0) -> SlideIndex:
    units: list[Unit] = []
    instructions: list[Unit] = []
    parts: list[str] = []
    visible: list[str] = []

    def add(u: Optional[Unit]) -> None:
        if not u:
            return
        if u.visible and _INSTRUCTION_RE.search(u.text):
            instructions.append(u)
        else:
            units.append(u)

    title = slide.get("title") or {}
    title_text = " ".join(_lines(title.get("text", "")))
    if title_text:
        parts.append(title_text)
        visible.append(title_text)
        add(_unit(title_text, "title", title.get("shape_id"), title.get("bbox_emu")))
    heading = [title_text]
    for k, item in enumerate(slide.get("text_items") or []):
        bbox = item.get("bbox_emu")
        off = _offcanvas(bbox, slide_w, slide_h)
        element = "SmartArt" if item.get("element_type") == "smartart" else "text"
        lines = _lines(item.get("text", ""))
        parts.extend(lines)
        if not off:
            visible.extend(lines)
            if k < 2:
                heading.extend(lines[:1])
        for line in lines:
            add(_unit(line, element, item.get("shape_id"), bbox, offcanvas=off))
    for table in slide.get("tables") or []:
        for row in table.get("rows") or []:
            row_text = " | ".join(c for c in row if c)
            parts.append(row_text)
            visible.append(row_text)
            add(_unit(row_text, "table", table.get("shape_id"), table.get("bbox_emu")))
    chart_numbers: set[str] = set()
    for chart in slide.get("charts") or []:
        cats = [str(c) for c in chart.get("categories") or []]
        parts.extend(cats)
        visible.extend(cats)
        for series in chart.get("series") or []:
            vals = [v for v in series.get("values") or [] if v is not None]
            variants = [chart_value_variants(v) for v in vals]
            for v in variants:
                chart_numbers |= v
            label = f"{series.get('name') or 'Series'}: " + ", ".join(
                f"{c} {v:g}" if isinstance(v, (int, float)) else f"{c} {v}" for c, v in zip(cats, vals)
            )
            parts.append(label)
            add(_unit(label, "chart", chart.get("shape_id"), chart.get("bbox_emu"),
                      numbers=[v for v in variants if v]))
    notes = slide.get("notes") or ""
    parts.append(notes)
    for line in _lines(notes):
        add(_unit(line, "speaker notes", visible=False))

    text = "\n".join(p for p in parts if p)
    nums: set[str] = set(chart_numbers)
    for v in number_variants(text):
        nums |= v
    pictures = []
    area = (slide_w or 0) * (slide_h or 0)
    for img in slide.get("images") or []:
        b = img.get("bbox_emu") or {}
        share = b["width"] * b["height"] / area if area and b.get("width") else 0
        # Full-bleed backgrounds are template styling, not content.
        if LARGE_PICTURE_SHARE <= share < 0.9 and not _offcanvas(b, slide_w, slide_h):
            pictures.append(img)
    return SlideIndex(
        slide["index"], units, words(text), nums, text, title_text,
        words(" ".join(visible)), words(" ".join(heading)), instructions, pictures,
        {img["sha1"] for img in slide.get("images") or [] if img.get("sha1")},
    )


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
        covered = set(shared)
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


def _passage_match(u: Unit, s: SlideIndex) -> bool:
    """Moved content must reappear as one passage (or two neighbouring ones, if re-wrapped),
    not as words scattered over a busy slide."""
    units = [v for v in s.units if v.visible or not u.visible]
    for k, v in enumerate(units):
        if _cov(u.words, v.words) >= 0.8:
            return True
        if k + 1 < len(units) and _cov(u.words, v.words | units[k + 1].words) >= 0.9:
            return True
    return False


def find_candidates(groups: list[Group], new: list[SlideIndex]) -> None:
    by_index = {s.index: s for s in new}
    for g in groups:
        slides = [by_index[i] for i in g.new]
        g_words = set().union(*(s.words for s in slides)) if slides else set()
        g_nums = set().union(*(s.numbers for s in slides)) if slides else set()
        g_heading = set().union(*(s.heading_words | s.visible_words for s in slides)) if slides else set()
        for u in g.orig.units:
            missing = _missing_numbers(u, g_nums)
            # A title must survive as visible text; finding its words in the speaker notes is not enough.
            pool = g_heading if u.element == "title" else g_words
            if _cov(u.words, pool) >= WORD_COVERAGE and not missing:
                continue
            elsewhere = [
                s.index for s in new
                if s.index not in g.new and not _missing_numbers(u, s.numbers) and _passage_match(u, s)
            ]
            if elsewhere:
                g.relocated.append((u, elsewhere[0]))
                continue
            g.candidates.append((u, missing))


def find_copies(groups: list[Group], orig: list[SlideIndex], new: list[SlideIndex]) -> list[QaIssue]:
    """Text on a new slide that belongs to a different original slide: the copy-paste slip where a
    slide keeps its layout but gets a neighbour's title or bullets."""
    origins: dict[int, list[SlideIndex]] = {}
    for g in groups:
        if g.confident:
            for i in g.new:
                origins.setdefault(i, []).append(g.orig)
    issues: list[QaIssue] = []
    for n in new:
        own = origins.get(n.index)
        if not own:
            continue
        own_words = set().union(*(o.visible_words for o in own))
        own_ids = {o.index for o in own}
        for u in n.units + n.instructions:
            if not u.visible or len(u.words) < (2 if u.element == "title" else 3):
                continue
            own_cov = _cov(u.words, own_words)
            sources = [
                o for o in orig
                if o.index not in own_ids and _cov(u.words, o.visible_words) >= max(0.9, own_cov + 0.4)
            ]
            if own_cov >= 0.6 or len(sources) != 1:
                continue
            src = sources[0]
            what = "title" if u.element == "title" else "text"
            issues.append(
                QaIssue(
                    original_slide=own[0].index,
                    new_slide=n.index,
                    issue_type="Wrong content",
                    element=u.element,
                    description=(
                        f"This {what} belongs to original slide {src.index}, not to this slide "
                        f"(original slide {own[0].index}{' title: ' + repr(own[0].title) if what == 'title' and own[0].title else ''})."
                    ),
                    original_value=own[0].title if what == "title" else "",
                    new_value=u.text[:300],
                    new_shape_id=u.shape_id,
                    new_bbox=BBox(**u.bbox) if u.bbox else None,
                )
            )
    return issues


def instruction_notes(groups: list[Group], new_by_index: dict[int, SlideIndex]) -> tuple[list[str], list[QaIssue]]:
    """Designer/presenter instructions on original slides are not client content. List them as
    comments; flag only the ones still visible on the matched new slide."""
    comments: list[str] = []
    issues: list[QaIssue] = []
    for g in groups:
        for u in g.orig.instructions:
            comments.append(f"Original slide {g.orig.index}: {u.text[:200]}")
            for i in g.new:
                s = new_by_index.get(i)
                if s and _cov(u.words, s.visible_words) >= 0.9:
                    issues.append(
                        QaIssue(
                            original_slide=g.orig.index,
                            new_slide=i,
                            issue_type="Needs verification",
                            element="instruction",
                            description="Reads like an instruction to the presenter or designer but is still visible "
                            "on the new slide; check with the client or move it to the speaker notes.",
                            original_value=u.text[:300],
                            new_value=u.text[:300],
                        )
                    )
                    break
    return comments, issues


def picture_checks(groups: list[Group], new_by_index: dict[int, SlideIndex]) -> list[QaIssue]:
    """Large pictures are pixels the extractor cannot read: a replaced or rebuilt one needs eyes."""
    all_sha = [p.get("sha1") for g in groups for p in g.orig.pictures]
    if not any(all_sha) or len(set(all_sha)) == 1 and len(all_sha) > 1:
        return []  # no fingerprints (old upload client) -> cannot tell replaced from kept
    out = []
    for g in groups:
        if not g.confident or not g.orig.pictures:
            continue
        slides = [new_by_index[i] for i in g.new if i in new_by_index]
        new_pics = [p for s in slides for p in s.pictures]
        new_sha = set().union(*(s.picture_sha for s in slides)) if slides else set()
        for pic in g.orig.pictures:
            if pic.get("sha1") in new_sha:
                continue
            target = slides[0].index if slides else 0
            b = pic.get("bbox_emu")
            orig_text = g.orig.words
            rebuilt = [
                u.text for s in slides for u in s.units
                if u.visible and u.element != "title" and _cov(u.words, orig_text) < 0.5
            ]
            if new_pics:
                desc = (f"The picture ({pic.get('name', 'image')}) was replaced by a different one "
                        f"({new_pics[0].get('name', 'image')}). Compare the two side by side.")
                new_value = new_pics[0].get("name", "")
            elif rebuilt:
                desc = (f"The picture ({pic.get('name', 'image')}) was rebuilt as native content "
                        f"({'; '.join(rebuilt[:3])[:120]}). Confirm the values against the original picture.")
                new_value = "; ".join(rebuilt)[:300]
            else:
                desc = f"The picture ({pic.get('name', 'image')}) is not on the new slide."
                new_value = "not found"
            out.append(
                QaIssue(
                    original_slide=g.orig.index,
                    new_slide=target,
                    issue_type="Needs verification",
                    element="picture",
                    description=desc,
                    original_value=pic.get("name", ""),
                    new_value=new_value,
                    original_shape_id=pic.get("shape_id"),
                    original_bbox=BBox(**b) if b else None,
                )
            )
    return out


# ---------------------------------------------------------------- LLM judging

class Verdict(BaseModel):
    id: int
    verdict: Literal["present_reworded", "design_only", "changed", "lost", "instruction_note"]
    new_value: str = Field(
        description="Verbatim quote (max 15 words) from matched_new_slides carrying the same content, or 'not found'"
    )
    explanation: str = Field(description="One sentence, max 25 words, naming the specific fact that differs")


class Verdicts(BaseModel):
    verdicts: list[Verdict]


JUDGE_SYSTEM = (
    "You check a redesigned PowerPoint deck against the client's original. Code has already matched "
    "the slides and listed original passages that were NOT found in the matched new slides. Most of "
    "them really are missing or changed; your job is to rescue only the ones that are clearly still "
    "there in other words. Decide each candidate:\n"
    "- present_reworded: the same facts, claims, numbers and names are in the new slides, reworded, "
    "shortened, split, reordered, turned into a chart or table, or moved between notes and slide. You "
    "MUST quote the new text that carries it in new_value.\n"
    "- design_only: the difference is purely visual or typographic (numbering, line breaks, bold, "
    "capitalisation, punctuation). Quote the new text in new_value.\n"
    "- changed: the slot is there but says something different: another title, other numbers, another "
    "claim, or text that belongs to a different slide. Quote what is there now.\n"
    "- lost: the fact, number, name or claim is absent from the new slides.\n"
    "- instruction_note: not client content but an instruction or comment to the designer or presenter "
    "(e.g. 'don't work on this', 'just small adjustment', 'position this as ...').\n"
    "Rules: a different title or subtitle is changed, even if the slide body survived. Content the new "
    "deck ADDS is not a problem. If missing_numbers is given, check whether those values appear in any "
    "form (0.42 = 42%, 1.2M = 1,200,000). Return one verdict per candidate id."
)


def _slide_payload(s: SlideIndex) -> dict:
    return {"slide": s.index, "title": s.title, "text": s.text[:SLIDE_TEXT_CHARS]}


def _evidence_ok(quote: str, unit: Unit, slides: list[SlideIndex]) -> bool:
    """A dismissal counts only if the quoted text is really on the matched slides and shares
    something concrete with the original passage."""
    q_words = words(quote)
    q_nums = {x for v in number_variants(quote) for x in v}
    if not q_words and not q_nums:
        return False
    pool_w = set().union(*(s.words for s in slides)) if slides else set()
    pool_n = set().union(*(s.numbers for s in slides)) if slides else set()
    if _cov(q_words, pool_w) < 0.6 or (q_nums and not q_nums <= pool_n):
        return False
    unit_nums = {x for v in unit.numbers for x in v}
    shared = len(q_words & unit.words)
    return shared >= max(1, math.ceil(0.34 * len(unit.words))) or bool(q_nums & unit_nums)


def _brief(text: str, limit: int = 220) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(". "), cut.rfind("; "))
    return cut[: end + 1] if end > 60 else cut.rstrip() + "…"


def _not_found(value: str) -> bool:
    return (value or "").strip().lower() in ("", "n/a", "none", "-", "not found")


async def judge_group(
    client: AsyncOpenAI, model: str, group: Group, new_by_index: dict[int, SlideIndex], comments: list[str]
) -> tuple[list[QaIssue], list[str]]:
    """Returns (issues, instruction texts the model recognised)."""
    issues: list[QaIssue] = []
    instructions: list[str] = []
    new_slides = [new_by_index[i] for i in group.new if i in new_by_index]
    first_new = group.new[0] if group.new else 0
    new_title = new_slides[0].title if new_slides else ""
    for start in range(0, len(group.candidates), JUDGE_CHUNK):
        chunk = group.candidates[start : start + JUDGE_CHUNK]
        payload = {
            "original_slide": _slide_payload(group.orig),
            "matched_new_slides": [_slide_payload(s) for s in new_slides],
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
            verdict = v.verdict if v else "lost"
            quote = v.new_value if v else ""
            explanation = v.explanation if v else ""
            if verdict == "instruction_note":
                instructions.append(f"Original slide {group.orig.index}: {u.text[:200]}")
                continue
            if verdict in ("present_reworded", "design_only"):
                if _evidence_ok(quote, u, new_slides):
                    continue
                verdict, quote, explanation = "lost", "not found", ""
            if u.element == "title":
                kind = "Data mismatch" if verdict == "changed" else "Missing content"
                kind = "Wrong content" if new_title and verdict == "changed" else kind
                desc = (f"Title “{u.text}” became “{new_title}”." if new_title
                        else f"Title “{u.text}” is not on the new slide.")
                quote = new_title or "not found"
            elif verdict == "changed":
                kind, desc = "Data mismatch", explanation or "Changed on the new slide."
            else:
                kind = "Data mismatch" if miss and not u.words else "Missing content"
                desc = explanation or f"“{_brief(u.text, 120)}” is not on the matched new slide(s)."
            desc = _brief(desc)
            if u.offcanvas:
                kind = "Needs verification"
                desc += " The original text box sat off the slide canvas, so it was never visible; confirm it can be dropped."
            elif not u.visible and kind == "Missing content":
                kind = "Needs verification"
                desc = f"Speaker notes: {desc}"
            issues.append(
                QaIssue(
                    original_slide=group.orig.index,
                    new_slide=first_new,
                    issue_type=kind,
                    element=u.element,
                    description=desc,
                    original_value=u.text[:300],
                    new_value="not found" if _not_found(quote) else _brief(quote, 160),
                    original_shape_id=u.shape_id,
                    original_bbox=BBox(**u.bbox) if u.bbox else None,
                )
            )
    return issues, instructions


def collapse_similar(issues: list[QaIssue]) -> list[QaIssue]:
    """Many small findings of one kind on one slide (e.g. every delta in a table) read as one line."""
    buckets: dict[tuple, list[QaIssue]] = {}
    for i in issues:
        buckets.setdefault((i.original_slide, i.new_slide, i.issue_type, i.element == "title"), []).append(i)
    out: list[QaIssue] = []
    for (_, _, kind, is_title), items in buckets.items():
        wrong = kind == "Wrong content"
        if is_title or kind == "Relocation note" or len(items) < (2 if wrong else GROUP_SIMILAR):
            out.extend(items)
            continue
        first = items[0]
        values = "; ".join(i.original_value for i in items if i.original_value)
        pasted = "; ".join(i.new_value for i in items)
        if wrong:
            sources = sorted({m for i in items for m in re.findall(r"original slide (\d+), not", i.description)})
            desc = (f"{len(items)} passages here belong to original slide(s) {', '.join(sources)}: "
                    f"{_brief(pasted, 300)}")
        else:
            desc = f"{len(items)} passages not carried over: {_brief(values, 300)}"
            if all("off the slide canvas" in i.description for i in items):
                desc += " The original text box sat off the slide canvas, so it was never visible; confirm it can be dropped."
        out.append(
            first.model_copy(
                update={
                    "element": ", ".join(sorted({i.element for i in items})),
                    "description": desc,
                    "original_value": values[:500],
                    "new_value": pasted[:500],
                }
            )
        )
    return out
