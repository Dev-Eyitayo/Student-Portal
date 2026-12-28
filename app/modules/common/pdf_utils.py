"""Shared ReportLab PDF styling, asset loading, and Olive vector/QR drawing helpers."""

from __future__ import annotations

import asyncio
import io
from pathlib import Path

import httpx
from reportlab.graphics.barcode import qr
from reportlab.lib import colors
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from app.core.config import get_settings
from app.core.storage import storage_service

PETROL = colors.HexColor("#0F4C5C")
PETROL_LIGHT = colors.HexColor("#EDF5F7")
CANVAS_BG = colors.HexColor("#FAF9F6")
SLATE_900 = colors.HexColor("#0F172A")
SLATE_700 = colors.HexColor("#334155")
SLATE_600 = colors.HexColor("#475569")
SLATE_400 = colors.HexColor("#94A3B8")
BORDER = colors.HexColor("#E2E8F0")
EMERALD = colors.HexColor("#047857")
ROSE = colors.HexColor("#BE123C")


def school_initials(name: str) -> str:
    """Returns up to 2 uppercase initials for a school or student name."""
    parts = [p for p in name.strip().split() if p]
    if not parts:
        return "SC"
    return "".join(p[0].upper() for p in parts[:2])


async def load_storage_asset_bytes(storage_path_or_url: str | None) -> bytes | None:
    """Loads image bytes from local storage or a public HTTP(S) URL for PDF embedding."""
    if not storage_path_or_url:
        return None
    if not storage_path_or_url.startswith(("http://", "https://")):
        local_file = Path(get_settings().STORAGE_LOCAL_DIR) / storage_path_or_url.lstrip("/")
        if local_file.is_file():
            try:
                return await asyncio.to_thread(local_file.read_bytes)
            except Exception:
                return None
    url = (
        storage_path_or_url
        if storage_path_or_url.startswith(("http://", "https://"))
        else storage_service.public_url(storage_path_or_url)
    )
    if url and url.startswith(("http://", "https://")):
        try:
            async with httpx.AsyncClient(timeout=3.0) as client:
                res = await client.get(url)
                if res.status_code == 200 and res.content:
                    return res.content
        except Exception:
            return None
    return None


def draw_school_badge(
    c: Canvas,
    x: float,
    top_y: float,
    size: float,
    school_name: str,
    logo_bytes: bytes | None,
) -> None:
    """Draws the school logo image or a rounded petrol initials badge."""
    if logo_bytes:
        try:
            img = ImageReader(io.BytesIO(logo_bytes))
            c.setFillColor(colors.white)
            c.setStrokeColor(BORDER)
            c.setLineWidth(0.8)
            c.roundRect(x, top_y - size, size, size, 6, stroke=1, fill=1)
            pad = 2.5
            c.drawImage(
                img,
                x + pad,
                top_y - size + pad,
                width=size - 2 * pad,
                height=size - 2 * pad,
                preserveAspectRatio=True,
                anchor="c",
                mask="auto",
            )
            return
        except Exception:
            pass

    c.setFillColor(PETROL_LIGHT)
    c.roundRect(x, top_y - size, size, size, 7, stroke=0, fill=1)
    c.setFillColor(PETROL)
    c.setFont("Helvetica-Bold", 11)
    c.drawCentredString(
        x + size / 2,
        top_y - size / 2 - 4,
        school_initials(school_name),
    )


def draw_olive_logo(c: Canvas, x: float, y: float, size: float) -> None:
    """Draws the exact Olive 4-petal logo mark inside (x, y, size, size)."""

    def _pt(sx: float, sy: float) -> tuple[float, float]:
        return (
            x + ((sx - 7.0) / 79.0) * size,
            y + (1.0 - (sy - 14.0) / 79.0) * size,
        )

    c.setFillColor(PETROL)

    # Top-left petal
    p = c.beginPath()
    p.moveTo(*_pt(20.2, 46.2))
    p.lineTo(*_pt(36.5, 24.5))
    p.curveTo(*_pt(39.5, 20.5), *_pt(42.5, 19.2), *_pt(47.0, 19.2))
    p.lineTo(*_pt(54.4, 19.2))
    p.lineTo(*_pt(54.4, 25.0))
    p.curveTo(*_pt(51.0, 37.5), *_pt(40.5, 45.8), *_pt(20.2, 46.2))
    p.close()
    c.drawPath(p, stroke=0, fill=1)

    # Top-right petal
    p = c.beginPath()
    p.moveTo(*_pt(54.4, 24.5))
    p.curveTo(*_pt(54.8, 39.5), *_pt(62.5, 46.8), *_pt(77.2, 53.6))
    p.curveTo(*_pt(81.2, 53.8), *_pt(83.2, 50.8), *_pt(81.8, 46.6))
    p.curveTo(*_pt(80.5, 43.0), *_pt(77.0, 40.8), *_pt(71.5, 38.2))
    p.curveTo(*_pt(61.5, 33.6), *_pt(55.4, 30.8), *_pt(54.4, 24.5))
    p.close()
    c.drawPath(p, stroke=0, fill=1)

    # Bottom-left petal
    p = c.beginPath()
    p.moveTo(*_pt(20.4, 47.6))
    p.curveTo(*_pt(34.5, 48.2), *_pt(41.6, 54.2), *_pt(41.6, 76.5))
    p.lineTo(*_pt(41.6, 80.5))
    p.curveTo(*_pt(40.6, 73.5), *_pt(34.5, 69.8), *_pt(25.0, 65.5))
    p.curveTo(*_pt(16.2, 61.5), *_pt(11.2, 58.2), *_pt(10.6, 52.8))
    p.curveTo(*_pt(10.2, 48.8), *_pt(14.2, 47.4), *_pt(20.4, 47.6))
    p.close()
    c.drawPath(p, stroke=0, fill=1)

    # Bottom-right petal
    p = c.beginPath()
    p.moveTo(*_pt(76.5, 54.4))
    p.curveTo(*_pt(56.5, 54.8), *_pt(44.5, 61.8), *_pt(41.6, 78.2))
    p.lineTo(*_pt(41.6, 85.4))
    p.lineTo(*_pt(47.5, 85.4))
    p.curveTo(*_pt(52.5, 85.4), *_pt(55.8, 83.8), *_pt(59.2, 79.2))
    p.lineTo(*_pt(76.5, 54.4))
    p.close()
    c.drawPath(p, stroke=0, fill=1)


def draw_stylized_qr(c: Canvas, payload: str, x: float, y: float, size: float) -> None:
    """Draws a rounded-dot QR code with rounded finder eyes and a center Olive logo badge."""
    widget = qr.QrCodeWidget(payload, barLevel="H")
    widget.draw()
    matrix = widget.qr.modules
    n = len(matrix)
    if n == 0:
        return

    pad = 5.0
    c.setFillColor(colors.white)
    c.setStrokeColor(BORDER)
    c.setLineWidth(0.8)
    c.roundRect(x - pad, y - pad, size + 2 * pad, size + 2 * pad, 8, stroke=1, fill=1)

    mod = size / n
    top_y = y + size

    def _is_finder(r: int, col: int) -> bool:
        return (r < 7 and col < 7) or (r < 7 and col >= n - 7) or (r >= n - 7 and col < 7)

    def _is_center(r: int, col: int) -> bool:
        center = (n - 1) / 2.0
        radius = n * 0.145
        return abs(r - center) <= radius and abs(col - center) <= radius

    def _draw_finder(r0: int, c0: int) -> None:
        fx = x + c0 * mod
        fy = top_y - (r0 + 7) * mod
        eye = 7 * mod
        c.setStrokeColor(PETROL)
        c.setLineWidth(mod * 0.95)
        c.roundRect(
            fx + 0.5 * mod,
            fy + 0.5 * mod,
            eye - mod,
            eye - mod,
            1.4 * mod,
            stroke=1,
            fill=0,
        )
        c.setFillColor(PETROL)
        c.roundRect(
            fx + 1.9 * mod,
            fy + 1.9 * mod,
            3.2 * mod,
            3.2 * mod,
            0.85 * mod,
            stroke=0,
            fill=1,
        )

    _draw_finder(0, 0)
    _draw_finder(0, n - 7)
    _draw_finder(n - 7, 0)

    c.setFillColor(PETROL)
    dot_r = mod * 0.41
    for r in range(n):
        for col in range(n):
            if _is_finder(r, col) or _is_center(r, col):
                continue
            if matrix[r][col]:
                cx = x + (col + 0.5) * mod
                cy = top_y - (r + 0.5) * mod
                c.circle(cx, cy, dot_r, stroke=0, fill=1)

    badge = size * 0.25
    bx = x + (size - badge) / 2.0
    by = y + (size - badge) / 2.0
    c.setFillColor(colors.white)
    c.setStrokeColor(BORDER)
    c.setLineWidth(0.7)
    c.roundRect(bx, by, badge, badge, 4, stroke=1, fill=1)

    logo_pad = badge * 0.16
    draw_olive_logo(c, bx + logo_pad, by + logo_pad, badge - 2 * logo_pad)
