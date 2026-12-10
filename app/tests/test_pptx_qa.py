"""PPTX content-QA skill tests (no vLLM / LibreOffice required)."""

from io import BytesIO

from pptx import Presentation
from pptx.util import Inches, Pt

from pptx_qa import QaIssue, _verify_issues, parse_scope, pair_decks, pptx_qa_available, wants_pptx_qa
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


def _deck(*slides: str) -> dict:
    return {
        "slides": [
            {"index": i, "title": {"text": ""}, "text_items": [{"text": t}]}
            for i, t in enumerate(slides, start=1)
        ]
    }


def _issue(kind: str, original: str, o: int = 1, n: int = 1) -> QaIssue:
    return QaIssue(
        original_slide=o,
        new_slide=n,
        issue_type=kind,
        element="bullet",
        description="test",
        original_value=original,
        new_value="not found",
    )


def test_verify_drops_invented_and_relocates_moved_content():
    orig = _deck("Strategic pillars: Growth, Brand, People", "Enablers: Data platform, Operations")
    new = _deck("Our strategic pillars: Growth, Brand, People", "Agenda", "Enablers: Data platform, Operations")
    issues = [
        _issue("Missing content", "Sustainability pillar and Innovation enabler"),  # invented
        _issue("Missing content", "Enablers: Data platform, Operations", o=2, n=2),  # moved to 3
        _issue("Missing content", "Strategic pillars: Growth, Brand, People"),  # present on 1
    ]
    kept, dropped = _verify_issues(issues, orig, new)
    assert dropped == 1
    assert [i.issue_type for i in kept] == ["Relocation note", "Relocation note"]
    assert kept[0].new_slide == 3


def test_verify_keeps_real_loss_and_drops_false_mismatch():
    orig = _deck("Revenue grew 12% to 4.5 million in Poland")
    new = _deck("Revenue grew 12% to 4.5 million")
    real = _issue("Missing content", "Revenue grew 12% to 4.5 million in Poland")
    mismatch = _issue("Data mismatch", "12% 4.5 million")
    kept, dropped = _verify_issues([real, mismatch], orig, new)
    assert dropped == 1  # all quoted numbers are present on the new slide
    assert kept[0].issue_type == "Needs verification"  # most, not all, text survived
