# Render slides JSON to PPTX with Thai font support.
# Reads JSON {"slides": [{"title", "bullets", "notes", "image_path?"}]} from stdin.

from __future__ import annotations

import base64
import io
import json
import os
import sys
from pathlib import Path
from typing import Any

from pptx import Presentation
from pptx.util import Inches, Pt

THAI_FONT = "Loma"
WORKSPACE_ROOT = Path("/workspace").resolve()


def _safe_image_path(raw: str | None) -> Path | None:
    if not raw:
        return None
    candidate = (WORKSPACE_ROOT / raw).resolve() if not os.path.isabs(raw) else Path(raw).resolve()
    try:
        candidate.relative_to(WORKSPACE_ROOT)
    except ValueError:
        return None
    if not candidate.is_file():
        return None
    return candidate


def _style_run(run: Any, size_pt: int, bold: bool = False) -> None:
    run.font.name = THAI_FONT
    run.font.size = Pt(size_pt)
    run.font.bold = bold


def render_slides(slides: list[dict[str, Any]]) -> bytes:
    if not (1 <= len(slides) <= 40):
        raise ValueError("slides count must be between 1 and 40")

    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    blank_layout = prs.slide_layouts[5]

    for spec in slides:
        slide = prs.slides.add_slide(blank_layout)
        title_text = str(spec.get("title", ""))
        bullets = [str(b) for b in (spec.get("bullets") or [])]
        notes_text = str(spec.get("notes", ""))
        img_path = _safe_image_path(spec.get("image_path"))

        title_shape = slide.shapes.title
        if title_shape is not None and title_shape.has_text_frame:
            tf = title_shape.text_frame
            tf.clear()
            p = tf.paragraphs[0]
            _style_run(p.add_run(), 32, bold=True)
            p.runs[0].text = title_text

        body_width = Inches(7.5) if img_path else Inches(11.8)
        tx_box = slide.shapes.add_textbox(Inches(0.75), Inches(1.8), body_width, Inches(5.0))
        tf = tx_box.text_frame
        tf.word_wrap = True
        for idx, bullet in enumerate(bullets):
            p = tf.paragraphs[0] if idx == 0 else tf.add_paragraph()
            p.space_after = Pt(10)
            run = p.add_run()
            run.text = f"• {bullet}"
            _style_run(run, 20)

        if img_path is not None:
            slide.shapes.add_picture(str(img_path), Inches(8.6), Inches(1.9), width=Inches(4.0))

        if notes_text:
            notes_slide = slide.notes_slide
            notes_tf = notes_slide.notes_text_frame
            if notes_tf is not None:
                notes_tf.text = notes_text

    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


def main() -> None:
    payload = json.loads(sys.stdin.read())
    data = render_slides(list(payload.get("slides") or []))
    mime = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
    sys.stdout.write(json.dumps({"data_b64": base64.b64encode(data).decode("ascii"), "mime": mime}))


if __name__ == "__main__":
    main()
