#!/usr/bin/env python3
"""
Render every slide of a .pptx to PNG via LibreOffice → PDF → PyMuPDF.

Uses the same SOFFICE_PATH convention as Private-AI ingest (Windows-friendly).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def _soffice() -> str | None:
    env = (os.getenv("SOFFICE_PATH") or "").strip()
    if env and Path(env).is_file():
        return env
    which = shutil.which("soffice") or shutil.which("soffice.exe")
    if which:
        return which
    win = Path(r"C:\Program Files\LibreOffice\program\soffice.exe")
    return str(win) if win.is_file() else None


def render_deck(pptx_path: str, output_dir: str, dpi: int = 150) -> dict:
    soffice = _soffice()
    if not soffice:
        raise RuntimeError(
            "LibreOffice (soffice) is required for screenshots. "
            "Install it or set SOFFICE_PATH."
        )

    import fitz

    os.makedirs(output_dir, exist_ok=True)
    pptx_path = os.path.abspath(pptx_path)

    with tempfile.TemporaryDirectory() as tmp:
        result = subprocess.run(
            [
                soffice,
                "--headless",
                "--norestore",
                "--convert-to",
                "pdf",
                "--outdir",
                tmp,
                pptx_path,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=300,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"LibreOffice failed to convert {pptx_path} to PDF:\n"
                f"{result.stdout.decode(errors='replace')}\n"
                f"{result.stderr.decode(errors='replace')}"
            )

        candidates = [f for f in os.listdir(tmp) if f.lower().endswith(".pdf")]
        if not candidates:
            raise RuntimeError(f"LibreOffice did not produce a PDF for {pptx_path}")
        pdf_path = os.path.join(tmp, candidates[0])

        doc = fitz.open(pdf_path)
        zoom = dpi / 72.0
        matrix = fitz.Matrix(zoom, zoom)
        images: list[str] = []
        for i, page in enumerate(doc, start=1):
            out_path = os.path.join(output_dir, f"slide_{i:04d}.png")
            page.get_pixmap(matrix=matrix, alpha=False).save(out_path)
            images.append(out_path)
        doc.close()

    return {"count": len(images), "dpi": dpi, "images": images}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pptx_path")
    parser.add_argument("output_dir")
    parser.add_argument("--dpi", type=int, default=150)
    args = parser.parse_args()
    print(json.dumps(render_deck(args.pptx_path, args.output_dir, dpi=args.dpi), indent=2))


if __name__ == "__main__":
    main()
