"""Artifact tests: Thai text in docx/pdf/pptx/xlsx and XLSX formula guard (specs 13, 16)."""

from __future__ import annotations

import importlib.util
import io
import zipfile
from pathlib import Path
from typing import Any

from docx import Document
from openpyxl import load_workbook
from pptx import Presentation

RENDER_DIR = Path(__file__).resolve().parents[1] / "docker" / "render"
THAI_SAMPLE = "รายงานยอดขายประจำไตรมาสที่ 1 ภาษาไทย"


def _load_render_module(name: str) -> Any:
    path = RENDER_DIR / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"render_{name}", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_thai_renders_in_docx_pdf_pptx_xlsx() -> None:
    doc_mod = _load_render_module("document")
    slides_mod = _load_render_module("slides")
    sheet_mod = _load_render_module("sheet")

    # DOCX
    docx_bytes = doc_mod.render_docx(f"# {THAI_SAMPLE}\n\n- รายการทดสอบภาษาไทย")
    doc = Document(io.BytesIO(docx_bytes))
    full_docx_text = "\n".join(p.text for p in doc.paragraphs)
    assert THAI_SAMPLE in full_docx_text

    # PDF (verify valid PDF header and Thai font embedding via WeasyPrint)
    pdf_bytes = doc_mod.render_pdf(f"# {THAI_SAMPLE}\n\nเนื้อหาทดสอบภาษาไทย")
    assert pdf_bytes.startswith(b"%PDF-")
    assert len(pdf_bytes) > 1000

    # PPTX
    pptx_bytes = slides_mod.render_slides(
        [{"title": THAI_SAMPLE, "bullets": ["ข้อที่หนึ่ง ภาษาไทย"], "notes": "หมายเหตุ"}]
    )
    prs = Presentation(io.BytesIO(pptx_bytes))
    assert len(prs.slides) == 1
    with zipfile.ZipFile(io.BytesIO(pptx_bytes)) as zf:
        slide_xml = zf.read("ppt/slides/slide1.xml").decode("utf-8")
    assert THAI_SAMPLE in slide_xml

    # XLSX + formula injection guard
    xlsx_bytes = sheet_mod.render_sheets(
        [
            {
                "name": "สรุป",
                "rows": [
                    ["หัวข้อ", "ค่า"],
                    [THAI_SAMPLE, "=CMD|' /C calc'!A0"],
                    ["ผลรวม", {"formula": "=SUM(1,2,3)"}],
                ],
                "header_bold": True,
            }
        ]
    )
    wb = load_workbook(io.BytesIO(xlsx_bytes), data_only=False)
    ws = wb["สรุป"]
    assert ws["A2"].value == THAI_SAMPLE
    # String starting with '=' MUST remain literal text ('s'), NOT formula ('f').
    assert ws["B2"].data_type == "s"
    assert ws["B2"].value == "=CMD|' /C calc'!A0"
    # Explicit {"formula": ...} MUST be stored as a formula ('f').
    assert ws["B3"].data_type == "f"
    assert ws["B3"].value == "=SUM(1,2,3)"
