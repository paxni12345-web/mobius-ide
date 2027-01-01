# Render sheets JSON to XLSX with formula-injection protection (spec 13).
# String values starting with '=' are ALWAYS stored as literal text ('s')
# unless explicitly wrapped as {"formula": "=..."}.

from __future__ import annotations

import base64
import io
import json
import sys
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Font

THAI_FONT = "Loma"


def render_sheets(sheets: list[dict[str, Any]]) -> bytes:
    if not sheets:
        raise ValueError("sheets list must not be empty")

    wb = Workbook()
    default_ws = wb.active
    if default_ws is not None:
        wb.remove(default_ws)

    for sheet_idx, spec in enumerate(sheets):
        raw_name = str(spec.get("name") or f"Sheet{sheet_idx + 1}")[:31]
        ws = wb.create_sheet(title=raw_name)
        header_bold = bool(spec.get("header_bold", True))
        rows = list(spec.get("rows") or [])

        for r_idx, row in enumerate(rows, start=1):
            for c_idx, raw_cell in enumerate(row, start=1):
                cell = ws.cell(row=r_idx, column=c_idx)
                if isinstance(raw_cell, dict) and "formula" in raw_cell:
                    formula_str = str(raw_cell["formula"])
                    if not formula_str.startswith("="):
                        formula_str = "=" + formula_str
                    cell.value = formula_str
                elif isinstance(raw_cell, str) and raw_cell.startswith("="):
                    # Store as literal string text, NEVER as an executable formula.
                    cell.value = raw_cell
                    cell.data_type = "s"
                    cell.number_format = "@"
                else:
                    cell.value = raw_cell

                if r_idx == 1 and header_bold:
                    cell.font = Font(name=THAI_FONT, bold=True)
                else:
                    cell.font = Font(name=THAI_FONT)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def main() -> None:
    payload = json.loads(sys.stdin.read())
    data = render_sheets(list(payload.get("sheets") or []))
    mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    sys.stdout.write(json.dumps({"data_b64": base64.b64encode(data).decode("ascii"), "mime": mime}))


if __name__ == "__main__":
    main()
