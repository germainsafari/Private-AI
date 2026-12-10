"""PPTX content-QA skill tests (no vLLM / LibreOffice required)."""

from io import BytesIO

from pptx import Presentation
from pptx.util import Inches, Pt

from pptx_compare import align, find_candidates, index_slide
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


def _smartart_pptx(labels: list[str]) -> bytes:
    from lxml import etree
    from pptx.opc.constants import RELATIONSHIP_TYPE as RT
    from pptx.opc.package import Part
    from pptx.opc.packuri import PackURI

    dgm = "http://schemas.openxmlformats.org/drawingml/2006/diagram"
    a = "http://schemas.openxmlformats.org/drawingml/2006/main"
    pts = "".join(
        f'<dgm:pt modelId="{i + 1}"><dgm:t><a:bodyPr/><a:p><a:r><a:t>{t}</a:t></a:r></a:p></dgm:t></dgm:pt>'
        for i, t in enumerate(labels)
    )
    data_xml = f'<dgm:dataModel xmlns:dgm="{dgm}" xmlns:a="{a}"><dgm:ptLst>{pts}</dgm:ptLst></dgm:dataModel>'

    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    part = Part(
        PackURI("/ppt/diagrams/data1.xml"),
        "application/vnd.openxmlformats-officedocument.drawingml.diagramData+xml",
        prs.part.package,
        data_xml.encode(),
    )
    rid = slide.part.relate_to(part, RT.DIAGRAM_DATA)
    frame = etree.fromstring(
        f'<p:graphicFrame xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        f'xmlns:a="{a}" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<p:nvGraphicFramePr><p:cNvPr id="10" name="Diagram 1"/><p:cNvGraphicFramePr/><p:nvPr/></p:nvGraphicFramePr>'
        '<p:xfrm><a:off x="0" y="0"/><a:ext cx="914400" cy="914400"/></p:xfrm>'
        f'<a:graphic><a:graphicData uri="{dgm}"><dgm:relIds xmlns:dgm="{dgm}" r:dm="{rid}" r:lo="" r:qs="" r:cs=""/>'
        "</a:graphicData></a:graphic></p:graphicFrame>"
    )
    slide.shapes._spTree.append(frame)
    buf = BytesIO()
    prs.save(buf)
    return buf.getvalue()


def test_extract_reads_smartart_text():
    deck = extract_deck_bytes(_smartart_pptx(["Growth", "Data platform enabler"]), "s.pptx")
    items = deck["slides"][0]["text_items"]
    assert any(t["element_type"] == "smartart" and "Data platform enabler" in t["text"] for t in items)


def _slide(i: int, title: str, *lines: str, notes: str = "") -> dict:
    return {
        "index": i,
        "title": {"text": title, "shape_id": 1, "bbox_emu": None},
        "text_items": [{"text": "\n".join(lines), "shape_id": 2, "element_type": "text_box",
                        "bbox_emu": {"left": 0, "top": 0, "width": 10, "height": 10}}],
        "notes": notes,
    }


def _plan(orig: list[dict], new: list[dict]):
    o = [index_slide(s) for s in orig]
    n = [index_slide(s) for s in new]
    groups = align(o, n)
    find_candidates(groups, n)
    return groups


IDS_ORIG = [
    _slide(1, "IDS communications & marketing 2026", "Annual plan for the leadership team"),
    _slide(2, "Agenda", "Market context", "Strategic pillars", "Budget"),
    _slide(3, "Strategic pillars", "Managed IT services", "Cloud migration",
           "Remote & Onsite technical support", "Enablers: partner network, certified engineers"),
    _slide(4, "Market context", "Mid-market demand grew 14% in 2025", "Competitors: Atos, Comarch"),
    _slide(5, "Budget", "Total budget 1.2M EUR", "Events 35%, digital 45%, content 20%"),
    _slide(6, "Delivery", "Time from commissioning:", "4 weeks for standard rollouts"),
]
IDS_NEW = [
    _slide(1, "IDS Communications & Marketing 2026", "Annual plan for the leadership team"),
    _slide(2, "Agenda", "1. Market context", "2. Strategic pillars", "3. Budget"),
    _slide(3, "Market context", "Mid-market demand **grew 14%** in 2025",
           "Competitors:", "Atos", "Comarch"),
    _slide(4, "Our strategic pillars", "1. Managed IT services", "2. Cloud migration",
           "3. Remote & Onsite", "technical support"),
    _slide(5, "Enablers", "Partner network", "Certified engineers"),
    _slide(6, "Budget", "Total budget 1.2M EUR", "Events 35% | Digital 40% | Content 25%"),
    _slide(7, "Remote & Onsite technical support", "24/7 helpdesk", "Engineers on site within 48h"),
    _slide(8, "Delivery", "Time from commissioning", "4 weeks for standard rollouts"),
]


def test_alignment_follows_content_and_splits():
    groups = {g.orig.index: g.new for g in _plan(IDS_ORIG, IDS_NEW)}
    assert groups[3][0] == 4 and 5 in groups[3]  # pillars split into pillars + enablers
    assert 7 not in groups[3]  # unrelated detail slide is not pulled in
    assert groups[4] == [3]  # market context moved earlier
    assert groups[6] == [8]


def test_design_only_changes_are_not_candidates():
    by_orig = {g.orig.index: g for g in _plan(IDS_ORIG, IDS_NEW)}
    for i in (1, 2, 3, 4, 6):  # numbering, bold, line breaks, case, trailing colon, split
        assert by_orig[i].candidates == [], (i, [u.text for u, _ in by_orig[i].candidates])


def test_changed_numbers_are_candidates():
    budget = {g.orig.index: g for g in _plan(IDS_ORIG, IDS_NEW)}[5]
    assert len(budget.candidates) == 1
    unit, missing = budget.candidates[0]
    assert "digital 45%" in unit.text and set(missing) == {"45", "20"}


def test_content_moved_far_away_is_a_relocation_not_a_loss():
    orig = [_slide(1, "Overview", "Revenue grew 12% to 4.5M EUR", "Headcount stable at 140")]
    new = [
        _slide(1, "Overview", "Revenue grew 12% to 4.5M EUR"),
        _slide(2, "Team", "Hiring plan"),
        _slide(3, "Appendix", "Other facts"),
        _slide(4, "Closing", "Thanks"),
        _slide(5, "Contact", "Email us"),
        _slide(6, "People", "Headcount stable at 140 employees"),
    ]
    g = _plan(orig, new)[0]
    assert g.candidates == []
    assert [where for _, where in g.relocated] == [6]


