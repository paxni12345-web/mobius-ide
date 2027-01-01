# Render markdown to DOCX or PDF with Thai font support.
# Reads JSON {"markdown": str, "format": "docx"|"pdf"} from stdin.
# Writes JSON {"data_b64": str, "mime": str} to stdout.

from __future__ import annotations

import base64
import io
import json
import sys
from typing import Any

import markdown as md_lib
import weasyprint
from docx import Document
from docx.oxml.ns import qn
from docx.shared import Pt

THAI_FONT = "Loma"


def _set_run_font(run: Any, font_name: str = THAI_FONT, size_pt: int | None = None) -> None:
    run.font.name = font_name
    rpr = run._element.get_or_add_rPr()
    rfonts = rpr.get_or_add_rFonts()
    rfonts.set(qn("w:ascii"), font_name)
    rfonts.set(qn("w:hAnsi"), font_name)
    rfonts.set(qn("w:cs"), font_name)
    rfonts.set(qn("w:eastAsia"), font_name)
    if size_pt is not None:
        run.font.size = Pt(size_pt)


def render_docx(markdown_text: str) -> bytes:
    doc = Document()
    style = doc.styles["Normal"]
    style.font.name = THAI_FONT
    style.font.size = Pt(11)

    in_code = False
    code_lines: list[str] = []
    for raw_line in markdown_text.splitlines():
        line = raw_line.rstrip()
        if line.startswith("```"):
            if in_code:
                p = doc.add_paragraph()
                run = p.add_run("\n".join(code_lines))
                _set_run_font(run, "DejaVu Sans Mono", 9)
                code_lines = []
                in_code = False
            else:
                in_code = True
            continue
        if in_code:
            code_lines.append(line)
            continue
        if not line.strip():
            continue
        if line.startswith("### "):
            p = doc.add_heading(level=3)
            _set_run_font(p.add_run(line[4:].strip()), size_pt=13)
        elif line.startswith("## "):
            p = doc.add_heading(level=2)
            _set_run_font(p.add_run(line[3:].strip()), size_pt=15)
        elif line.startswith("# "):
            p = doc.add_heading(level=1)
            _set_run_font(p.add_run(line[2:].strip()), size_pt=18)
        elif line.lstrip().startswith(("- ", "* ")):
            p = doc.add_paragraph(style="List Bullet")
            _set_run_font(p.add_run(line.lstrip()[2:].strip()), size_pt=11)
        else:
            p = doc.add_paragraph()
            _set_run_font(p.add_run(line), size_pt=11)

    if code_lines:
        p = doc.add_paragraph()
        _set_run_font(p.add_run("\n".join(code_lines)), "DejaVu Sans Mono", 9)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def render_pdf(markdown_text: str) -> bytes:
    html_body = md_lib.markdown(
        markdown_text,
        extensions=["tables", "fenced_code"],
    )
    html = f"""<!doctype html>
<html lang="th">
<head>
<meta charset="utf-8">
<style>
  @page {{ size: A4; margin: 20mm; }}
  body {{
    font-family: 'Loma', 'Garuda', 'Waree', 'Norasi', 'Tlwg Typo', 'FreeSerif', sans-serif;
    font-size: 11pt;
    line-height: 1.5;
    color: #111827;
  }}
  h1, h2, h3 {{ color: #0f172a; margin-top: 1.1em; margin-bottom: 0.4em; }}
  table {{ border-collapse: collapse; width: 100%; margin: 1em 0; }}
  th, td {{ border: 1px solid #cbd5e1; padding: 6px 8px; text-align: left; }}
  th {{ background: #f1f5f9; }}
  pre, code {{ font-family: 'DejaVu Sans Mono', monospace; background: #f8fafc; }}
  pre {{ padding: 10px; border: 1px solid #e2e8f0; white-space: pre-wrap; }}
</style>
</head>
<body>
{html_body}
</body>
</html>"""
    result: bytes = weasyprint.HTML(string=html).write_pdf()
    return result


def main() -> None:
    payload = json.loads(sys.stdin.read())
    md = str(payload.get("markdown", ""))
    fmt = str(payload.get("format", "pdf")).lower()
    if fmt == "docx":
        data = render_docx(md)
        mime = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    elif fmt == "pdf":
        data = render_pdf(md)
        mime = "application/pdf"
    else:
        raise ValueError(f"Unsupported format: {fmt}")
    sys.stdout.write(json.dumps({"data_b64": base64.b64encode(data).decode("ascii"), "mime": mime}))


if __name__ == "__main__":
    main()
