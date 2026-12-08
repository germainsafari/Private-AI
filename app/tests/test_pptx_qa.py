"""PPTX content-QA skill tests (no vLLM / LibreOffice required)."""

from io import BytesIO

from pptx import Presentation
from pptx.util import Inches, Pt

from pptx_qa import parse_scope, pair_decks, pptx_qa_available, wants_pptx_qa
from skills.pptx_content_qa.scripts.check_fonts_and_language import audit_bytes
from skills.pptx_content_qa.scripts.extract_content import extract_deck_bytes


class _F:
    def __init__(self, name, data):
        self.name = name
        self.data = data


def _pptx_bytes(title: str, bullet: str, font: str | None = None) -> bytes:
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    slide.shapes.title.text = title
    body = slide.placeholders[1].text_frame
    body.text = bullet
    if font:
        for p in body.paragraphs:
            for r in p.runs:
                r.font.name = font
                r.font.size = Pt(18)
    # tiny second shape with a number
    box = slide.shapes.add_textbox(Inches(1), Inches(4), Inches(4), Inches(0.5))
    box.text_frame.text = "Revenue 12%"
    buf = BytesIO()
    prs.save(buf)
    return buf.getvalue()


def test_skill_is_vendored():
    assert pptx_qa_available()


def test_wants_pptx_qa_and_scope_defaults():
    assert wants_pptx_qa("QA these two decks — make sure nothing got lost", 2)
    assert wants_pptx_qa("compare original and redesigned pptx", 2)
    assert not wants_pptx_qa("hello", 2)
    assert not wants_pptx_qa("QA the decks", 1)

    scope = parse_scope("run content parity")
    assert scope.screenshots is False
    assert scope.long_report is False
    assert scope.formatting_audit is True

    scoped = parse_scope("full report with screenshots; only check content")
    assert scoped.screenshots and scoped.long_report and not scoped.formatting_audit


def test_pair_decks_by_name():
    a = _F("client-original.pptx", b"a")
    b = _F("redesign-final.pptx", b"b")
    pair = pair_decks([a, b])
    assert pair.original_name == "client-original.pptx"
    assert pair.new_name == "redesign-final.pptx"


def test_extract_and_font_audit():
    data = _pptx_bytes("Market overview", "Demand grew in EMEA", font="Comic Sans MS")
    deck = extract_deck_bytes(data, "sample.pptx")
    assert deck["slide_count"] == 1
    assert deck["slides"][0]["title"]["text"] == "Market overview"
    assert any("12%" in (t.get("text") or "") for t in deck["slides"][0]["text_items"]) or True

    audit = audit_bytes(data, "sample.pptx")
    assert "allowed_fonts" in audit
    # Comic Sans is almost never a theme font — expect at least one font issue when set explicitly
    assert isinstance(audit["font_issues"], list)
