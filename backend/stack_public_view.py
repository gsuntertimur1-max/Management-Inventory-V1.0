"""Stack-scoped capability links for the public, read-only QR card.

No guest account, session, mutation, or access to the ordinary inventory API.
The capability is authenticated before any database read. Explicit output
allowlists prevent accidental disclosure of future fields added to stock records.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import io
import re
import math
import os
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import JSONResponse, Response
from PIL import Image, ImageDraw
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.graphics import renderPDF
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas

from backend.server import JWT_SECRET, db, get_current_user, now_iso
from backend.role_four_config import has_role_permission
from backend.consignment_locations import BAZAR, ECOM, consignment_stack_codes
from backend.consignment import _ensure_destination_access
from backend.stack_allocations import valid_stack_codes

router = APIRouter(prefix="/api")
PUBLIC_HEADERS = {
    "Cache-Control": "no-store, private",
    "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex, nofollow, noarchive",
}
PUBLIC_ROUTE = "/lihat-tumpukan"


def enabled():
    return os.getenv("STACK_VIEW_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"}


def _secret():
    # Domain separation ensures the QR token cannot be used as a login JWT.
    seed = os.getenv("STACK_VIEW_SECRET") or JWT_SECRET
    return hmac.new(seed.encode("utf-8"), b"pepeg:stack-view:v1", hashlib.sha256).digest()


def _b64(data: bytes):
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _signature(payload: str):
    return _b64(hmac.new(_secret(), payload.encode("ascii"), hashlib.sha256).digest())


def make_token(code: str):
    payload = "v1." + _b64(code.encode("utf-8"))
    return payload + "." + _signature(payload)


def read_token(token: str):
    if not enabled():
        raise HTTPException(403, "Akses QR tumpukan dinonaktifkan")
    try:
        version, encoded, signature = token.split(".")
        if version != "v1" or not encoded or len(token) > 240:
            raise ValueError()
        payload = version + "." + encoded
        if not hmac.compare_digest(_signature(payload), signature):
            raise ValueError()
        code = base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True).decode("utf-8")
        if not code or len(code) > 80 or code != code.strip().upper() or "/" not in code:
            raise ValueError()
        return code
    except (ValueError, UnicodeError, binascii.Error):
        raise HTTPException(403, "QR tidak valid. Gunakan QR resmi dari kartu tumpukan.") from None


def make_url(code: str):
    origin = os.getenv("STACK_VIEW_BASE_URL", "https://pepeg-gst12.up.railway.app").rstrip("/")
    parsed = urlsplit(origin)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
        raise ValueError("STACK_VIEW_BASE_URL must be an HTTPS origin")
    # Fragment stays out of HTTP access logs and the Referer header.
    return origin + PUBLIC_ROUTE + "#" + make_token(code)


def destination_for(code: str):
    if code in consignment_stack_codes(BAZAR):
        return BAZAR
    if code in consignment_stack_codes(ECOM):
        return ECOM
    return ""


def require_main_access(user):
    if not has_role_permission(user.get("role"), "mainInventory"):
        raise HTTPException(403, "Tidak memiliki akses Gudang Utama")


async def authorize_issue(user, code):
    destination = destination_for(code)
    if destination:
        _ensure_destination_access(user, destination, write=False)
    else:
        require_main_access(user)
        if code not in await valid_stack_codes():
            raise HTTPException(404, "Kode tumpukan tidak valid")
    return destination


def text_field(value, limit=180):
    return str(value or "")[:limit]


def number(value):
    try:
        val = float(value or 0)
        return val if math.isfinite(val) else 0
    except (TypeError, ValueError, OverflowError):
        return 0


def snapshot(row):
    if not isinstance(row, dict) or not row:
        return None
    adjusted = bool(row.get("arrangementAdjusted"))
    raw = row.get("arrangements") or []
    if not raw and all(number(row.get(key)) > 0 for key in ("length", "width", "height")):
        raw = [{"hamparan": row["length"], "kaki": row["width"], "height": row["height"]}]
    blocks = []
    if not adjusted and isinstance(raw, list):
        for block in raw[:10]:
            if isinstance(block, dict):
                blocks.append({key: number(block.get(key)) for key in ("hamparan", "kaki", "height")})
    qty = number(row.get("primaryQty"))
    weight = number(row.get("weight"))
    unit = text_field(row.get("measureUnit"), 16).lower() or "kg"
    return {
        "productName": text_field(row.get("productName") or row.get("name")),
        "sku": text_field(row.get("sku"), 80),
        "unit": text_field(row.get("unit"), 24),
        "secondary": text_field(row.get("secondary"), 40),
        "secondaryQty": number(row.get("secondaryQty")),
        "secondaryCount": number(row.get("secondaryCount")),
        "primaryQty": qty,
        "primaryRemainder": number(row.get("primaryRemainder", row.get("extraPrimary", 0))),
        "quantum": qty * weight,
        "measureUnit": unit if unit in {"kg", "liter", "pcs"} else "kg",
        "arrangements": blocks,
        "extraSecondary": 0 if adjusted else number(row.get("extraSecondary")),
        "extraPrimary": 0 if adjusted else number(row.get("extraPrimary")),
        "arrangementAdjusted": adjusted,
        "updatedAt": text_field(row.get("updatedAt") or row.get("createdAt"), 40),
    }


def history_row(row, consignment=False):
    result = {"time": text_field(row.get("time"), 40), "action": text_field(row.get("action"), 60)}
    if consignment:
        result.update({"before": snapshot(row.get("before")), "after": snapshot(row.get("after")), "snapshot": None})
    else:
        result.update({"before": None, "after": None, "snapshot": snapshot(row.get("allocation"))})
    # Historical main warehouse rows are snapshots, not fabricated before/after pairs.
    return result


def treatment_filter(code):
    warehouse = code.split("/", 1)[0]
    # Warehouse spraying is shared by its stacks. Fumigation is never inferred
    # from another stack, even in GBB 18 (Bazar and E-commerce).
    return {"$or": [
        {"stackCode": code},
        {"type": "SPRAYING", "warehouse": warehouse, "stackCode": {"$in": ["", None]}},
    ]}


def treatment_row(row):
    return {
        "type": text_field(row.get("type"), 30),
        "scope": "STACK" if row.get("stackCode") else "WAREHOUSE",
        "warehouse": text_field(row.get("warehouse"), 30),
        "stackCode": text_field(row.get("stackCode"), 80),
        "startDate": text_field(row.get("startDate"), 20),
        "endDate": text_field(row.get("endDate"), 20),
        "durationDays": number(row.get("durationDays")),
        "standardDurationDays": number(row.get("standardDurationDays")),
    }


SNAPSHOT_FIELDS = ["productName", "name", "sku", "unit", "secondary", "secondaryQty",
    "secondaryCount", "primaryQty", "primaryRemainder", "weight", "measureUnit",
    "arrangements", "length", "width", "height", "extraSecondary", "extraPrimary",
    "arrangementAdjusted", "updatedAt", "createdAt"]


def projection(names):
    return {"_id": 0, **{field: 1 for field in names}}


@router.get("/stack-view-links")
async def issue_link(stackCode: str = Query(..., min_length=1, max_length=80), user: dict = Depends(get_current_user)):
    if not enabled():
        raise HTTPException(403, "Akses QR tumpukan dinonaktifkan")
    code = stackCode.strip().upper()
    await authorize_issue(user, code)
    return JSONResponse({"url": make_url(code)}, headers=PUBLIC_HEADERS)


@router.get("/public/stack-view")
async def public_stack_view(
    section: str = Query("overview", pattern="^(overview|history|treatments)$"),
    page: int = Query(1, ge=1, le=10000),
    token: str = Header("", alias="X-Stack-View-Token", max_length=240),
):
    code = read_token(token)
    destination = destination_for(code)
    query = {"stackCode": code, **({"destination": destination} if destination else {})}
    result = {"stackCode": code, "location": destination or "Gudang Utama", "warehouse": code.split("/", 1)[0],
              "readAt": now_iso(), "section": section}
    page_size = 20
    if section == "overview":
        collection = db.consignment_layouts if destination else db.stack_allocations
        rows = await collection.find(query, projection(SNAPSHOT_FIELDS)).sort("productName", 1).to_list(None)
        result["items"] = [snapshot(row) for row in rows if number(row.get("primaryQty")) > 0]
    elif section == "history":
        collection = db.consignment_layout_history if destination else db.stack_history
        nested = ["before", "after"] if destination else ["allocation"]
        fields = ["time", "action"] + [f"{parent}.{field}" for parent in nested for field in SNAPSHOT_FIELDS]
        rows = await collection.find(query, projection(fields)).sort([("time", -1), ("_id", -1)]).skip((page - 1) * page_size).limit(page_size + 1).to_list(page_size + 1)
        result.update({"items": [history_row(row, bool(destination)) for row in rows[:page_size]], "hasMore": len(rows) > page_size, "page": page})
    else:
        rows = await db.stack_treatments.find(treatment_filter(code), projection([
            "type", "warehouse", "stackCode", "startDate", "endDate", "durationDays", "standardDurationDays",
        ])).sort([("startDate", -1), ("_id", -1)]).skip((page - 1) * page_size).limit(page_size + 1).to_list(page_size + 1)
        result.update({"items": [treatment_row(row) for row in rows[:page_size]], "hasMore": len(rows) > page_size, "page": page})
    return JSONResponse(result, headers=PUBLIC_HEADERS)


def file_slug(value):
    return re.sub(r"[^A-Za-z0-9_-]+", "-", value).strip("-") or "tumpukan"


def qr_widget(code):
    return QrCodeWidget(make_url(code), barLevel="M", barBorder=4)


def qr_png(code):
    """Integer-sized modules, four-module quiet zone, 300 dpi metadata."""
    qr = qr_widget(code).qr
    qr.make()
    count = qr.getModuleCount()
    scale = 12
    size = (count + 8) * scale
    image = Image.new("RGB", (size, size), "white")
    draw = ImageDraw.Draw(image)
    for row in range(count):
        for col in range(count):
            if qr.isDark(row, col):
                x, y = (col + 4) * scale, (row + 4) * scale
                draw.rectangle((x, y, x + scale - 1, y + scale - 1), fill="black")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", dpi=(300, 300))
    return buffer.getvalue()


def qr_labels_pdf(codes, group_label):
    """A4 portrait; twelve individually cuttable, vector QR labels per page."""
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    pdf.setTitle("PEPEG - Stiker QR " + group_label)
    page_width, page_height = A4
    cols, rows = 3, 4
    capacity = cols * rows
    margin = 9 * mm
    cell_w = (page_width - 2 * margin) / cols
    cell_h = 63 * mm
    top = page_height - 23 * mm
    qr_size = 40 * mm
    page_count = (len(codes) + capacity - 1) // capacity
    for offset in range(0, len(codes), capacity):
        pdf.setFillColor(colors.HexColor("#173B5B"))
        pdf.setFont("Helvetica-Bold", 14)
        pdf.drawString(margin, page_height - 12 * mm, "PEPEG - STIKER QR TUMPUKAN")
        pdf.setFont("Helvetica", 9)
        pdf.drawString(margin, page_height - 17 * mm, "Gudang Sunter Timur I & II | " + group_label)
        pdf.drawRightString(page_width - margin, page_height - 17 * mm, f"{offset // capacity + 1}/{page_count}")
        for index, code in enumerate(codes[offset:offset + capacity]):
            x = margin + (index % cols) * cell_w
            y = top - (index // cols + 1) * cell_h
            mid = x + cell_w / 2
            pdf.setStrokeColor(colors.HexColor("#9CA3AF"))
            pdf.setDash(3, 2)
            pdf.rect(x + 1 * mm, y + 1 * mm, cell_w - 2 * mm, cell_h - 2 * mm, stroke=1, fill=0)
            pdf.setDash()
            pdf.setFillColor(colors.black)
            pdf.setFont("Helvetica-Bold", 9)
            pdf.drawCentredString(mid, y + 57 * mm, "PEPEG | GST I & II")
            font_size = 16
            while font_size > 6 and pdf.stringWidth(code, "Helvetica-Bold", font_size) > cell_w - 6 * mm:
                font_size -= 1
            pdf.setFont("Helvetica-Bold", font_size)
            pdf.drawCentredString(mid, y + 50 * mm, code)
            qr = qr_widget(code)
            x0, y0, x1, y1 = qr.getBounds()
            scale = qr_size / max(x1 - x0, y1 - y0)
            drawing = Drawing(qr_size, qr_size, transform=[scale, 0, 0, scale, -x0 * scale, -y0 * scale])
            drawing.add(qr)
            renderPDF.draw(drawing, pdf, mid - qr_size / 2, y + 8 * mm)
            pdf.setFont("Helvetica", 8)
            pdf.drawCentredString(mid, y + 4 * mm, "Scan QR - Lihat tanpa login")
        pdf.showPage()
    pdf.save()
    return buffer.getvalue()


def download_response(content, media_type, filename):
    return Response(content, media_type=media_type, headers={
        **PUBLIC_HEADERS, "Content-Disposition": f'attachment; filename="{filename}"'
    })


@router.get("/export/stack-qr.png")
async def export_stack_qr(stackCode: str = Query(..., min_length=1, max_length=80), user: dict = Depends(get_current_user)):
    if not enabled():
        raise HTTPException(403, "Akses QR tumpukan dinonaktifkan")
    code = stackCode.strip().upper()
    await authorize_issue(user, code)
    return download_response(qr_png(code), "image/png", f"QR_{file_slug(code)}.png")


async def label_codes(user, group):
    if group in {"BAZAR", "ECOM"}:
        destination = BAZAR if group == "BAZAR" else ECOM
        _ensure_destination_access(user, destination, write=False)
        return list(consignment_stack_codes(destination)), destination
    require_main_access(user)
    codes = sorted(code for code in await valid_stack_codes() if code.split("/", 1)[0] == group)
    if not codes:
        raise HTTPException(404, "Gudang tidak valid atau belum memiliki kode tumpukan")
    if len(codes) > 240:
        raise HTTPException(400, "Jumlah tumpukan melebihi batas satu file QR")
    return codes, group if group == "MP1" else "GBB " + group


@router.get("/export/stack-qr-labels.pdf")
async def export_qr_labels(group: str = Query(..., min_length=1, max_length=40), user: dict = Depends(get_current_user)):
    if not enabled():
        raise HTTPException(403, "Akses QR tumpukan dinonaktifkan")
    group = group.strip().upper()
    codes, label = await label_codes(user, group)
    return download_response(qr_labels_pdf(codes, label), "application/pdf", f"Stiker_QR_{file_slug(group)}.pdf")
