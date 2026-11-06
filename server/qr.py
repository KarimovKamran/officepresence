"""
QR codes without any extra install: the encoder (segno, BSD licence) is bundled in server/vendor/segno.

qr_svg(text) -> an inline <svg> string (black modules on a white square with a quiet zone), crisp at any size and in print.
"""
from __future__ import annotations

from server.vendor import segno


def qr_svg(text: str, *, border: int = 2, error: str = "m", encoding: str | None = None) -> str:
    qr = segno.make(text, error=error, micro=False, encoding=encoding)
    size = len(list(qr.matrix))
    full = size + 2 * border
    cells = []
    for y, row in enumerate(qr.matrix):
        x = 0
        while x < size:
            if row[x]:                                   # a run of dark modules in one rectangle
                start = x
                while x < size and row[x]:
                    x += 1
                cells.append(f"M{start + border} {y + border}h{x - start}v1h-{x - start}z")
            else:
                x += 1
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {full} {full}" shape-rendering="crispEdges" '
            f'role="img" aria-hidden="true" focusable="false">'
            f'<rect width="{full}" height="{full}" fill="#fff"/>'
            f'<path d="{"".join(cells)}" fill="#000"/></svg>')
