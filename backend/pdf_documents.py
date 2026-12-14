import io
from datetime import datetime
from pathlib import Path
from xml.sax.saxutils import escape

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.lib.utils import ImageReader
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from backend.stack_public_view import enabled as stack_view_enabled, make_url as stack_view_url, require_main_access, destination_for
from reportlab.platypus import Image as RLImage, LongTable, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from backend.server import JAKARTA_TZ, db, get_current_user, operational_now
from backend.consignment import DESTINATIONS, consignment_stock, _ensure_destination_access, normalize_consignment_stack_code, _layout_primary_qty

router = APIRouter(prefix="/api")
LOGO = Path(__file__).resolve().parents[1] / "backend" / "assets" / "logo-bulog-gst.png"
THERMAL_LOGO = Path(__file__).resolve().parents[1] / "backend" / "assets" / "logo-bulog-gst-thermal.png"
SOFT_HEADER = colors.HexColor("#527D96")


def _stack_qr_block(code: str, base_style):
    if not stack_view_enabled():
        return ""
    url = stack_view_url(code)
    qr = QrCodeWidget(url, barLevel="M", barBorder=4)
    x0, y0, x1, y1 = qr.getBounds()
    size = 32 * mm
    scale = size / max(x1 - x0, y1 - y0)
    drawing = Drawing(size, size, transform=[scale, 0, 0, scale, -x0 * scale, -y0 * scale])
    drawing.add(qr)
    label = ParagraphStyle("stack-qr-label", parent=base_style, alignment=TA_CENTER, fontSize=7, leading=9)
    block = Table([[drawing], [Paragraph("Scan QR · Lihat tumpukan<br/>Tanpa login", label)]], colWidths=[44 * mm])
    block.hAlign = "LEFT"
    block.setStyle(TableStyle([("ALIGN", (0, 0), (-1, -1), "CENTER"),
                               ("TOPPADDING", (0, 0), (-1, -1), 1),
                               ("BOTTOMPADDING", (0, 0), (-1, -1), 1)]))
    return block


def _pdf_response(buffer: io.BytesIO, filename: str) -> StreamingResponse:
    buffer.seek(0)
    return StreamingResponse(
        buffer,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


async def _warehouse_head_signature_data() -> bytes:
    asset = await db.document_assets.find_one({"_id": "warehouse_head_signature"}, {"data": 1})
    if not asset or not asset.get("data"):
        return b""
    return bytes(asset["data"])


def _signature_flowable(data: bytes, max_width: float = 36 * mm, max_height: float = 18 * mm):
    if not data:
        return Spacer(1, max_height)
    try:
        reader = ImageReader(io.BytesIO(data))
        image_width, image_height = reader.getSize()
        if not image_width or not image_height:
            return Spacer(1, max_height)
        scale = min(max_width / image_width, max_height / image_height)
        return RLImage(io.BytesIO(data), width=image_width * scale, height=image_height * scale)
    except Exception:
        return Spacer(1, max_height)


def _warehouse_signature_block(
    warehouse_head: str,
    signature_data: bytes,
    base_style,
    style_name: str,
    role_text: str = "Kepala Gudang Sunter Timur I & II",
    date_text: str | None = None,
    width: float = 65 * mm,
):
    date_value = date_text or f"Jakarta, {_date(operational_now().isoformat())}"
    style = ParagraphStyle(style_name, parent=base_style, alignment=TA_CENTER, fontSize=8, leading=10)
    block = Table([
        [Paragraph(escape(str(date_value)), style)],
        [Paragraph(escape(str(role_text)).replace("\n", "<br/>"), style)],
        [_signature_flowable(signature_data)],
        [Paragraph(f"<b>{escape(str(warehouse_head))}</b>", style)],
    ], colWidths=[width])
    block.setStyle(TableStyle([
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 1),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
    ]))
    return block


def _draw_signature_image(
    canvas_obj: canvas.Canvas,
    signature_data: bytes,
    center_x: float,
    bottom_y: float,
    max_width: float = 30 * mm,
    max_height: float = 14 * mm,
) -> None:
    if not signature_data:
        return
    try:
        reader = ImageReader(io.BytesIO(signature_data))
        image_width, image_height = reader.getSize()
        if not image_width or not image_height:
            return
        scale = min(max_width / image_width, max_height / image_height)
        width = image_width * scale
        height = image_height * scale
        canvas_obj.drawImage(
            reader,
            center_x - width / 2,
            bottom_y,
            width=width,
            height=height,
            preserveAspectRatio=True,
            mask="auto",
        )
    except Exception:
        return


def _num(value) -> str:
    number = float(value or 0)
    if abs(number - round(number)) < 1e-9:
        return f"{int(round(number)):,}".replace(",", ".")
    return f"{number:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")


def _measure_unit(item: dict) -> str:
    unit = str(item.get("measureUnit") or "kg").strip().lower()
    return unit if unit in {"kg", "liter", "pcs"} else "kg"


def _date(value, with_time=False) -> str:
    if not value:
        return "-"
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        parsed = parsed.replace(tzinfo=JAKARTA_TZ) if parsed.tzinfo is None else parsed.astimezone(JAKARTA_TZ)
        return parsed.strftime("%d/%m/%Y, %H:%M" if with_time else "%d/%m/%Y")
    except ValueError:
        return str(value)


def _arrangement(item: dict) -> str:
    if item.get("arrangementAdjusted"):
        return "Perlu dihitung ulang setelah pengeluaran"
    blocks = item.get("arrangements") or [{"hamparan": item.get("length", 0), "kaki": item.get("width", 0), "height": item.get("height", 0)}]
    parts = [f"{x.get('hamparan', 0)} X {x.get('kaki', 0)} X {x.get('height', 0)} = {_num(float(x.get('hamparan', 0) or 0) * float(x.get('kaki', 0) or 0) * float(x.get('height', 0) or 0))}" for x in blocks]
    if item.get("extraSecondary"):
        parts.append(f"+ {_num(item['extraSecondary'])} tambahan")
    if item.get("extraPrimary"):
        parts.append(f"+ {_num(item['extraPrimary'])} {item.get('unit', '')} lepas")
    return " ; ".join(parts)


def _consignment_arrangement(layout: dict, item: dict) -> str:
    blocks = layout.get("arrangements", []) if layout else []
    parts = [f"{x.get('hamparan', 0)} X {x.get('kaki', 0)} X {x.get('height', 0)} = {_num(float(x.get('hamparan', 0)) * float(x.get('kaki', 0)) * float(x.get('height', 0)))}" for x in blocks]
    if layout and layout.get("extraSecondary"):
        parts.append(f"+ {_num(layout['extraSecondary'])} {item.get('secondary', '')} tambahan")
    if layout and layout.get("extraPrimary"):
        parts.append(f"+ {_num(layout['extraPrimary'])} {item.get('unit', '')} lepas")
    return " ; ".join(parts) if parts else "Belum dicatat"



@router.get("/export/purchase-order/{po_id}/receiving-recap.pdf")
async def export_purchase_order_receiving_recap_pdf(po_id: str, user: dict = Depends(get_current_user)):
    """Rekap penerimaan per PO/TM: satu baris per mobil, subtotal per hari."""
    po = await db.purchase_orders.find_one({"id": po_id}, {"_id": 0})
    if not po:
        raise HTTPException(status_code=404, detail="PO/TM tidak ditemukan")

    plotting = None
    if str(po.get("sourceType") or "").upper() == "MOVE_IN" or po.get("moveInPlottingId"):
        plotting = await db.move_in_plottings.find_one(
            {"$or": [{"poId": po_id}, {"id": str(po.get("moveInPlottingId") or "")}]},
            {"_id": 0},
        )

    # Rekap hanya menampilkan penerimaan aktif yang benar-benar berlaku.
    # Kendaraan yang sudah direversal tetap disimpan sebagai status Selesai
    # untuk audit, tetapi harus dikeluarkan dari rekap operasional/PDF.
    loads = await db.inbound_loads.find(
        {
            "poId": po_id,
            "status": "Selesai",
            "$or": [
                {"reversedAt": {"$exists": False}},
                {"reversedAt": {"$in": ["", None]}},
            ],
        },
        {"_id": 0},
    ).sort("completedAt", 1).to_list(5000)
    if not loads:
        raise HTTPException(status_code=404, detail="Belum ada kendaraan penerimaan yang selesai untuk PO/TM ini")

    settings = await db.settings.find_one({"_id": "app"}, {"_id": 0}) or {}
    warehouse = settings.get("warehouse") or "Gudang Sunter Timur I & II"
    warehouse_head = settings.get("warehouseHead") or "Irsa Maulian Nugraha"
    signature_data = await _warehouse_head_signature_data()

    po_items = {str(item.get("productId") or ""): item for item in (po.get("items") or [])}
    product_names = []
    for item in po.get("items") or []:
        name = str(item.get("name") or "").strip()
        if name and name not in product_names:
            product_names.append(name)

    def local_dt(value):
        try:
            parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
            return parsed.replace(tzinfo=JAKARTA_TZ) if parsed.tzinfo is None else parsed.astimezone(JAKARTA_TZ)
        except (ValueError, TypeError):
            return operational_now()

    def vehicle_values(load: dict) -> dict:
        actual_items = list(load.get("actualItems") or [])
        sj_koli = 0.0
        sj_netto = 0.0
        received_koli = 0.0
        bad_koli = 0.0
        bad_netto = 0.0
        shortage_netto = 0.0
        good_koli = 0.0
        good_netto = 0.0
        stacks = []
        for item in actual_items:
            product_id = str(item.get("productId") or "")
            po_item = po_items.get(product_id, {})
            weight = float(po_item.get("weight", 0) or 0)
            planned_qty = float(item.get("plannedQty", 0) or 0)
            if planned_qty <= 0:
                planned_qty = float(next(
                    (x.get("qty", 0) for x in (load.get("items") or []) if str(x.get("productId") or "") == product_id),
                    0,
                ) or 0)
            actual_qty = float(item.get("documentActualQty", item.get("actualQty", planned_qty)) or 0)
            damaged_qty = float(item.get("damagedQty", 0) or 0)
            physical_good_qty = float(item.get("goodQty", 0) or 0)
            shortage_kg = float(item.get("shortageClaimWeightKg", 0) or 0)

            sj_koli += planned_qty
            sj_netto += planned_qty * weight
            received_koli += actual_qty
            bad_koli += damaged_qty
            bad_netto += damaged_qty * weight
            shortage_netto += shortage_kg
            good_koli += physical_good_qty
            good_netto += physical_good_qty * weight

            stack = str(item.get("stackCode") or "").strip().upper()
            if stack and stack not in stacks:
                stacks.append(stack)

        completed = local_dt(load.get("completedAt") or load.get("createdAt"))
        planned_koli = sum(float(item.get("qty", 0) or 0) for item in (load.get("items") or []))
        actual_koli = sum(float(item.get("documentActualQty", item.get("actualQty", 0)) or 0) for item in actual_items)
        variance_koli = actual_koli - planned_koli
        expiries = []
        discrepancy_reasons = []
        for item in actual_items:
            exp = str(item.get("exp") or "").strip()
            if exp and exp not in expiries:
                expiries.append(exp)
            reason = str(item.get("discrepancyReason") or "").strip()
            if reason and reason not in discrepancy_reasons:
                discrepancy_reasons.append(reason)

        note_parts = []
        if load.get("driver"):
            note_parts.append(f"Sopir: {load.get('driver')}")
        if load.get("keterangan"):
            note_parts.append(str(load.get("keterangan")))
        if plotting:
            if abs(variance_koli) <= 1e-9:
                note_parts.append(f"Rencana/Aktual {_num(actual_koli)} · Sesuai")
            elif variance_koli < 0:
                note_parts.append(f"Rencana {_num(planned_koli)} · Aktual {_num(actual_koli)} · Kurang {_num(abs(variance_koli))}")
            else:
                note_parts.append(f"Rencana {_num(planned_koli)} · Aktual {_num(actual_koli)} · Lebih {_num(variance_koli)}")
            if discrepancy_reasons:
                note_parts.append("Alasan: " + "; ".join(discrepancy_reasons))
            if expiries:
                note_parts.append("EXP: " + ", ".join(expiries))
            chargeable = float((load.get("unloadingCost") or {}).get("chargeable", 0) or 0)
            note_parts.append(f"Biaya bongkar Rp {_num(chargeable)}")
        variance_shortage_koli = abs(variance_koli) if variance_koli < -1e-9 else 0.0
        variance_excess_koli = variance_koli if variance_koli > 1e-9 else 0.0
        if variance_shortage_koli > 0:
            variance_label = f"Kurang {_num(variance_shortage_koli)}"
        elif variance_excess_koli > 0:
            variance_label = f"Lebih {_num(variance_excess_koli)}"
        else:
            variance_label = "Sesuai"

        return {
            "date_key": completed.strftime("%Y-%m-%d"),
            "date_label": completed.strftime("%d-%m-%Y"),
            "polisi": str(load.get("polisi") or "-").upper(),
            "sj_koli": sj_koli,
            "sj_netto": sj_netto,
            "received_koli": received_koli,
            "variance_shortage_koli": variance_shortage_koli,
            "variance_excess_koli": variance_excess_koli,
            "variance_label": variance_label,
            "bad_koli": bad_koli,
            "bad_netto": bad_netto,
            "shortage_netto": shortage_netto,
            "good_koli": good_koli,
            "good_netto": good_netto,
            "stacks": ", ".join(stacks) if stacks else "-",
            "weighing": float(load.get("grossWeight", 0) or 0) if load.get("weighingForm") else 0.0,
            "note": " · ".join(note_parts) or "-",
        }

    rows = [vehicle_values(load) for load in loads]
    grouped = {}
    for row in rows:
        grouped.setdefault(row["date_key"], []).append(row)

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        leftMargin=7 * mm,
        rightMargin=7 * mm,
        topMargin=9 * mm,
        bottomMargin=10 * mm,
        title=f"Rekap Penerimaan {po.get('no', '')}",
    )
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "po-recap-title", parent=styles["Title"], fontName="Helvetica-Bold",
        fontSize=14, leading=16, alignment=TA_CENTER, spaceAfter=5,
    )
    meta_label = ParagraphStyle(
        "po-recap-meta-label", parent=styles["BodyText"], fontName="Helvetica-Bold",
        fontSize=7, leading=9,
    )
    meta_value = ParagraphStyle(
        "po-recap-meta-value", parent=styles["BodyText"], fontName="Helvetica",
        fontSize=7, leading=9,
    )
    tiny = ParagraphStyle(
        "po-recap-tiny", parent=styles["BodyText"], fontName="Helvetica",
        fontSize=5.2, leading=6.2, alignment=TA_CENTER,
    )
    tiny_left = ParagraphStyle(
        "po-recap-tiny-left", parent=tiny, alignment=TA_LEFT,
    )
    tiny_bold = ParagraphStyle(
        "po-recap-tiny-bold", parent=tiny, fontName="Helvetica-Bold",
    )

    first_date = rows[0]["date_label"]
    last_date = rows[-1]["date_label"]
    period = first_date if first_date == last_date else f"{first_date} s.d. {last_date}"

    story = [
        Paragraph("REKAPITULASI PENERIMAAN BARANG", title_style),
        Spacer(1, 2 * mm),
    ]
    if plotting:
        allocations = list(plotting.get("documentAllocations") or [])
        def document_text(doc_type: str, unit_suffix: str = "") -> str:
            docs = []
            for item in allocations:
                if str(item.get("documentType") or "").upper() != doc_type:
                    continue
                text = str(item.get("documentNo") or "-")
                if item.get("documentDate"):
                    text += f" · {item.get('documentDate')}"
                qty_text = _num(float(item.get("qty", 0) or 0))
                text += f" · {qty_text}{(' ' + unit_suffix) if unit_suffix else ''}"
                docs.append(text)
            return "<br/>".join(escape(x) for x in docs) if docs else "Pending"

        meta_rows = [
            [Paragraph("Nomor Plotting", meta_label), Paragraph(str(po.get("no") or "-"), meta_value),
             Paragraph("Pengirim", meta_label), Paragraph(str(po.get("supplier") or "-"), meta_value)],
            [Paragraph("TM", meta_label), Paragraph(document_text("TM", "kg"), meta_value),
             Paragraph("MO", meta_label), Paragraph(document_text("MO") if plotting.get("scope") in ("REBAGGING", "REPROSES") else "Tidak berlaku", meta_value)],
            [Paragraph("Jenis Barang", meta_label), Paragraph("<br/>".join(escape(x) for x in product_names) or "-", meta_value),
             Paragraph("Gudang", meta_label), Paragraph(str(warehouse), meta_value)],
            [Paragraph("Periode Penerimaan", meta_label), Paragraph(period, meta_value),
             Paragraph("Jumlah Kendaraan", meta_label), Paragraph(_num(len(rows)), meta_value)],
        ]
    else:
        meta_rows = [
            [Paragraph("Nomor PO/TM", meta_label), Paragraph(str(po.get("no") or "-"), meta_value),
             Paragraph("Supplier", meta_label), Paragraph(str(po.get("supplier") or "-"), meta_value)],
            [Paragraph("Jenis Barang", meta_label), Paragraph("<br/>".join(escape(x) for x in product_names) or "-", meta_value),
             Paragraph("Gudang", meta_label), Paragraph(str(warehouse), meta_value)],
            [Paragraph("Periode Penerimaan", meta_label), Paragraph(period, meta_value),
             Paragraph("Jumlah Kendaraan", meta_label), Paragraph(_num(len(rows)), meta_value)],
        ]
    meta = Table(meta_rows, colWidths=[28 * mm, 94 * mm, 31 * mm, 116 * mm])
    meta.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 1.5 * mm),
        ("RIGHTPADDING", (0, 0), (-1, -1), 1.5 * mm),
        ("TOPPADDING", (0, 0), (-1, -1), 0.8 * mm),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0.8 * mm),
    ]))
    story.extend([meta, Spacer(1, 4 * mm)])

    header1 = [
        "NO", "TGL", "NOPOL", "SURAT JALAN / RENCANA", "", "PENERIMAAN", "", "", "", "",
        "TERIMA BAIK", "", "TUMPUKAN", "UJI TIMBANG", "KETERANGAN MITRA",
    ]
    header2 = [
        "", "", "", "KOLI", "NETTO / KG", "TERIMA KOLI", "SELISIH KIRIM", "BS KOLI", "BS NETTO / KG",
        "KURANG NETTO / KG", "KOLI", "TOTAL / KG", "", "", "",
    ]
    table_data = [
        [Paragraph(x, tiny_bold) if x else "" for x in header1],
        [Paragraph(x, tiny_bold) if x else "" for x in header2],
    ]
    subtotal_rows = []
    row_number = 1

    grand = {
        "sj_koli": 0.0, "sj_netto": 0.0, "received_koli": 0.0,
        "variance_shortage_koli": 0.0, "variance_excess_koli": 0.0,
        "bad_koli": 0.0, "bad_netto": 0.0, "shortage_netto": 0.0,
        "good_koli": 0.0, "good_netto": 0.0,
    }

    def variance_total_label(values: dict) -> str:
        parts = []
        if float(values.get("variance_shortage_koli", 0) or 0) > 1e-9:
            parts.append(f"Kurang {_num(values['variance_shortage_koli'])}")
        if float(values.get("variance_excess_koli", 0) or 0) > 1e-9:
            parts.append(f"Lebih {_num(values['variance_excess_koli'])}")
        return " / ".join(parts) if parts else "Sesuai"
    grand_weighing = []

    for date_key in sorted(grouped):
        day_rows = grouped[date_key]
        day = {key: 0.0 for key in grand}
        day_weighing = []
        for row in day_rows:
            for key in day:
                day[key] += float(row[key] or 0)
                grand[key] += float(row[key] or 0)
            if row["weighing"] > 0:
                day_weighing.append(row["weighing"])
                grand_weighing.append(row["weighing"])
            table_data.append([
                Paragraph(str(row_number), tiny),
                Paragraph(row["date_label"], tiny),
                Paragraph(escape(row["polisi"]), tiny),
                Paragraph(_num(row["sj_koli"]), tiny),
                Paragraph(_num(row["sj_netto"]), tiny),
                Paragraph(_num(row["received_koli"]), tiny),
                Paragraph(escape(row["variance_label"]), tiny_bold),
                Paragraph(_num(row["bad_koli"]) if row["bad_koli"] else "-", tiny),
                Paragraph(_num(row["bad_netto"]) if row["bad_netto"] else "-", tiny),
                Paragraph(_num(row["shortage_netto"]) if row["shortage_netto"] else "-", tiny),
                Paragraph(_num(row["good_koli"]), tiny),
                Paragraph(_num(row["good_netto"]), tiny),
                Paragraph(escape(row["stacks"]), tiny),
                Paragraph(_num(row["weighing"]) if row["weighing"] else "-", tiny),
                "",  # Keterangan Mitra sengaja dikosongkan; selisih dicatat di ledger Selisih Mitra.
            ])
            row_number += 1

        subtotal_index = len(table_data)
        subtotal_rows.append(subtotal_index)
        day_label = day_rows[0]["date_label"]
        day_avg = sum(day_weighing) / len(day_weighing) if day_weighing else 0
        table_data.append([
            Paragraph(f"TOTAL TANGGAL {day_label}", tiny_bold), "", "",
            Paragraph(_num(day["sj_koli"]), tiny_bold),
            Paragraph(_num(day["sj_netto"]), tiny_bold),
            Paragraph(_num(day["received_koli"]), tiny_bold),
            Paragraph(escape(variance_total_label(day)), tiny_bold),
            Paragraph(_num(day["bad_koli"]) if day["bad_koli"] else "-", tiny_bold),
            Paragraph(_num(day["bad_netto"]) if day["bad_netto"] else "-", tiny_bold),
            Paragraph(_num(day["shortage_netto"]) if day["shortage_netto"] else "-", tiny_bold),
            Paragraph(_num(day["good_koli"]), tiny_bold),
            Paragraph(_num(day["good_netto"]), tiny_bold),
            "",
            Paragraph(_num(day_avg) if day_avg else "-", tiny_bold),
            "",
        ])

    grand_index = len(table_data)
    grand_avg = sum(grand_weighing) / len(grand_weighing) if grand_weighing else 0
    table_data.append([
        Paragraph("TOTAL KESELURUHAN", tiny_bold), "", "",
        Paragraph(_num(grand["sj_koli"]), tiny_bold),
        Paragraph(_num(grand["sj_netto"]), tiny_bold),
        Paragraph(_num(grand["received_koli"]), tiny_bold),
        Paragraph(escape(variance_total_label(grand)), tiny_bold),
        Paragraph(_num(grand["bad_koli"]) if grand["bad_koli"] else "-", tiny_bold),
        Paragraph(_num(grand["bad_netto"]) if grand["bad_netto"] else "-", tiny_bold),
        Paragraph(_num(grand["shortage_netto"]) if grand["shortage_netto"] else "-", tiny_bold),
        Paragraph(_num(grand["good_koli"]), tiny_bold),
        Paragraph(_num(grand["good_netto"]), tiny_bold),
        "",
        Paragraph(_num(grand_avg) if grand_avg else "-", tiny_bold),
        "",
    ])

    col_widths = [
        8 * mm, 18 * mm, 22 * mm, 14 * mm, 18 * mm, 16 * mm, 20 * mm, 13 * mm,
        17 * mm, 18 * mm, 14 * mm, 19 * mm, 22 * mm, 16 * mm, 26 * mm,
    ]
    table = LongTable(table_data, colWidths=col_widths, repeatRows=2, hAlign="CENTER")
    style = [
        ("GRID", (0, 0), (-1, -1), 0.45, colors.black),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("BACKGROUND", (0, 0), (-1, 1), colors.HexColor("#E7EFF3")),
        ("TEXTCOLOR", (0, 0), (-1, 1), colors.black),
        ("SPAN", (0, 0), (0, 1)), ("SPAN", (1, 0), (1, 1)), ("SPAN", (2, 0), (2, 1)),
        ("SPAN", (3, 0), (4, 0)), ("SPAN", (5, 0), (9, 0)), ("SPAN", (10, 0), (11, 0)),
        ("SPAN", (12, 0), (12, 1)), ("SPAN", (13, 0), (13, 1)), ("SPAN", (14, 0), (14, 1)),
        ("LEFTPADDING", (0, 0), (-1, -1), 0.8 * mm),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0.8 * mm),
        ("TOPPADDING", (0, 0), (-1, -1), 1.0 * mm),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 1.0 * mm),
    ]
    for index in subtotal_rows:
        style.extend([
            ("SPAN", (0, index), (2, index)),
            ("BACKGROUND", (0, index), (-1, index), colors.HexColor("#D9EAF7")),
            ("LINEABOVE", (0, index), (-1, index), 0.8, colors.black),
        ])
    style.extend([
        ("SPAN", (0, grand_index), (2, grand_index)),
        ("BACKGROUND", (0, grand_index), (-1, grand_index), colors.HexColor("#C6E0B4")),
        ("LINEABOVE", (0, grand_index), (-1, grand_index), 1.0, colors.black),
        ("LINEBELOW", (0, grand_index), (-1, grand_index), 1.0, colors.black),
    ])
    table.setStyle(TableStyle(style))
    story.append(table)

    story.extend([
        Spacer(1, 10 * mm),
        Table([[
            "",
            _warehouse_signature_block(
                warehouse_head,
                signature_data,
                meta_value,
                "po-recap-sign",
                role_text="Kepala Gudang\nGudang Sunter Timur I & II",
                date_text=f"Jakarta, {operational_now().strftime('%d %B %Y')}",
                width=100 * mm,
            ),
        ]], colWidths=[145 * mm, 100 * mm]),
    ])

    def footer(canvas_obj, doc_obj):
        canvas_obj.saveState()
        canvas_obj.setFont("Helvetica", 6)
        canvas_obj.setFillColor(colors.HexColor("#666666"))
        canvas_obj.drawString(8 * mm, 5.5 * mm, f"PEPEG · {po.get('no', '')}")
        canvas_obj.drawRightString(landscape(A4)[0] - 8 * mm, 5.5 * mm, f"Halaman {doc_obj.page}")
        canvas_obj.restoreState()

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    safe_no = str(po.get("no") or "PO-TM").replace("/", "-").replace("\\", "-").replace(" ", "_")
    return _pdf_response(buffer, f"rekap_penerimaan_{safe_no}.pdf")


@router.get("/export/consignment-stock-card.pdf")
async def export_consignment_stock_card_pdf(destination: str, user: dict = Depends(get_current_user)):
    location = destination.strip()
    if location not in DESTINATIONS:
        raise HTTPException(status_code=400, detail="Pilih Gudang Bazar atau Gudang E-commerce")
    _ensure_destination_access(user, location, write=False)
    items = await consignment_stock(location)
    if not items:
        raise HTTPException(status_code=404, detail="Belum ada stok konsinyasi aktif pada lokasi ini")
    layouts = await db.consignment_layouts.find({"destination": location}, {"_id": 0}).sort([("stackCode", 1), ("productName", 1)]).to_list(5000)
    by_product = {}
    for layout in layouts:
        by_product.setdefault(layout.get("productId"), []).append(layout)
    settings = await db.settings.find_one({"_id": "app"}, {"_id": 0}) or {}
    warehouse_head = settings.get("warehouseHead") or "Irsa Maulian Nugraha"
    signature_data = await _warehouse_head_signature_data()
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), leftMargin=12 * mm, rightMargin=12 * mm, topMargin=24 * mm, bottomMargin=11 * mm)
    styles = getSampleStyleSheet()
    title = ParagraphStyle("cons-title", parent=styles["Title"], alignment=TA_CENTER, fontName="Helvetica-Bold", fontSize=15, leading=18, spaceAfter=2)
    small = ParagraphStyle("cons-small", parent=styles["BodyText"], fontName="Helvetica", fontSize=6.5, leading=8)
    center = ParagraphStyle("cons-center", parent=small, alignment=TA_CENTER)
    short_location = "BAZAR" if location == "Gudang Bazar" else "E-COMMERCE"
    story = [Paragraph("K A R T U &nbsp; S T O K &nbsp; K O N S I N Y A S I", title), Paragraph(f"{short_location} - GBB Sunter Timur I &amp; II", ParagraphStyle("cons-sub", parent=title, fontSize=9, leading=12, spaceAfter=12)), Spacer(1, 5 * mm)]
    headers = ["NO", "SKU", "NAMA KOMODITI", "PERKALIAN", "KEMASAN SEKUNDER", "KUANTUM PACK/PCS", "KUANTUM FISIK", "DOKUMEN TERKAIT", "KETERANGAN"]
    data = [[Paragraph(header, center) for header in headers]]
    for index, item in enumerate(items, 1):
        product_layouts = by_product.get(item.get("productId"), [])
        calculated = sum(_layout_primary_qty(layout) for layout in product_layouts)
        unmatched = max(float(item.get("qty", 0)) - calculated, 0)
        arrangement_parts = []
        for layout in product_layouts:
            arrangement_text = "Perlu dihitung ulang" if layout.get("arrangementAdjusted") else _consignment_arrangement(layout, item)
            arrangement_parts.append(f"{layout.get('stackCode', '-')}: {arrangement_text}")
        arrangement = "<br/>".join(arrangement_parts) if arrangement_parts else "Belum dicatat"
        if unmatched > 0:
            arrangement += f"<br/><font color='#9a6700'>Belum terhitung: {_num(unmatched)} {item.get('unit', '')}</font>"
        row = [index, item.get("sku", ""), item.get("name", ""), arrangement, item.get("secondary", "-") or "-", f"{_num(item.get('qty', 0))} {item.get('unit', '')}", f"{_num(item.get('totalWeight', 0))} {_measure_unit(item)}" if item.get("weight") else "-", ", ".join(item.get("documents", [])) or "-", "ND atau Memo"]
        data.append([Paragraph(str(value), center if col in {0, 1, 4, 5, 6} else small) for col, value in enumerate(row)])
    widths = [8, 22, 48, 64, 28, 32, 30, 42, 42]
    table = LongTable(data, colWidths=[width * mm for width in widths], repeatRows=1)
    table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), SOFT_HEADER), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white), ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("GRID", (0, 0), (-1, -1), .35, colors.HexColor("#777777")), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]))
    history = await db.consignment_layout_history.find({"destination": location}, {"_id": 0}).sort("time", -1).to_list(5000)
    story += [table, Spacer(1, 8 * mm), Paragraph("RIWAYAT PERUBAHAN PERKALIAN", title)]
    history_data = [["WAKTU", "KOMODITI", "PERKALIAN TERBARU", "CATATAN", "PETUGAS"]]
    for entry in history:
        after = entry.get("after", {})
        product = next((item for item in items if item.get("productId") == entry.get("productId")), {})
        history_data.append([_date(entry.get("time"), True), product.get("name", entry.get("productId", "")), _consignment_arrangement(after, product), entry.get("note", ""), entry.get("operator", "")])
    story += [LongTable(history_data, colWidths=[34 * mm, 66 * mm, 86 * mm, 45 * mm, 38 * mm], repeatRows=1, style=[("BACKGROUND", (0, 0), (-1, 0), SOFT_HEADER), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white), ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("FONTSIZE", (0, 0), (-1, -1), 7), ("GRID", (0, 0), (-1, -1), .35, colors.grey), ("VALIGN", (0, 0), (-1, -1), "TOP"), ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]), Spacer(1, 10 * mm), Table([["", _warehouse_signature_block(warehouse_head, signature_data, small, "cons-sign")]], colWidths=[190 * mm, 65 * mm])]
    doc.build(story, onFirstPage=_stack_page, onLaterPages=_stack_page)
    return _pdf_response(buffer, f"kartu_stok_konsinyasi_{short_location.lower()}.pdf")


@router.get("/export/consignment-stack-card.pdf")
async def export_consignment_stack_card_pdf(stackCode: str, user: dict = Depends(get_current_user)):
    raw = str(stackCode or "").strip().upper()
    destination = destination_for(raw)
    if not destination:
        if raw.startswith("BZR/"):
            destination = "Gudang Bazar"
        elif raw.startswith("ECOM/"):
            destination = "Gudang E-commerce"
        else:
            raise HTTPException(status_code=400, detail="Kode tumpukan konsinyasi tidak valid")
    code = normalize_consignment_stack_code(destination, raw)
    _ensure_destination_access(user, destination, write=False)

    layouts = await db.consignment_layouts.find(
        {"destination": destination, "stackCode": code},
        {"_id": 0},
    ).sort("productName", 1).to_list(1000)
    if not layouts:
        raise HTTPException(status_code=404, detail="Tumpukan belum memiliki perkalian komoditi")

    history = await db.consignment_layout_history.find(
        {"destination": destination, "stackCode": code},
        {"_id": 0},
    ).sort("time", -1).to_list(5000)
    settings = await db.settings.find_one({"_id": "app"}, {"_id": 0}) or {}
    warehouse_head = settings.get("warehouseHead") or "Irsa Maulian Nugraha"
    signature_data = await _warehouse_head_signature_data()

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(A4),
        leftMargin=12 * mm,
        rightMargin=12 * mm,
        topMargin=24 * mm,
        bottomMargin=11 * mm,
    )
    styles = getSampleStyleSheet()
    title = ParagraphStyle("cons-stack-title", parent=styles["Title"], alignment=TA_CENTER, fontName="Helvetica-Bold", fontSize=15, leading=18, spaceAfter=2)
    small = ParagraphStyle("cons-stack-small", parent=styles["BodyText"], fontName="Helvetica", fontSize=6.5, leading=8)
    center = ParagraphStyle("cons-stack-center", parent=small, alignment=TA_CENTER)
    location_label = "BAZAR" if destination == "Gudang Bazar" else "E-COMMERCE"

    story = [
        Paragraph("K A R T U &nbsp; T U M P U K A N", title),
        Paragraph(f"{location_label} - GBB Sunter Timur I &amp; II", ParagraphStyle("cons-stack-sub", parent=title, fontSize=9, leading=12, spaceAfter=12)),
        Spacer(1, 5 * mm),
    ]
    headers = ["NO", "TANGGAL", "GUDANG", "LOKASI", "SKU", "NAMA PRODUK", "KUANTUM", "KOLLY", "SPRAYING", "FUMIGASI", "KETERANGAN", "PERHITUNGAN TUMPUKAN"]
    data = [[Paragraph(value, center) for value in headers]]
    for index, layout in enumerate(layouts, 1):
        arrangement = "Perlu dihitung ulang setelah pengeluaran" if layout.get("arrangementAdjusted") else _arrangement(layout)
        quantum = float(layout.get("primaryQty", 0) or 0) * float(layout.get("weight", 0) or 0)
        row = [
            index,
            _date(layout.get("createdAt")),
            location_label,
            code,
            layout.get("sku", ""),
            layout.get("productName", ""),
            f"{_num(quantum)} {layout.get('measureUnit', 'kg')}",
            _num(layout.get("secondaryCount", 0)),
            "-",
            "-",
            layout.get("note", ""),
            arrangement,
        ]
        data.append([Paragraph(str(value), center if col in {0, 1, 2, 3, 4, 6, 7, 8, 9} else small) for col, value in enumerate(row)])
    widths = [8, 18, 15, 20, 22, 50, 18, 16, 22, 22, 31, 52]
    table = LongTable(data, colWidths=[value * mm for value in widths], repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), SOFT_HEADER),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("GRID", (0, 0), (-1, -1), .35, colors.HexColor("#777777")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    story += [
        table,
        Spacer(1, 10 * mm),
        Table([[_stack_qr_block(code, small), _warehouse_signature_block(warehouse_head, signature_data, small, "cons-stack-sign")]], colWidths=[190 * mm, 65 * mm], style=[("VALIGN", (0, 0), (-1, -1), "TOP")]),
        PageBreak(),
        Paragraph("RIWAYAT PERUBAHAN SUSUNAN", title),
    ]
    hdata = [["WAKTU", "AKSI", "PRODUK", "PERHITUNGAN", "JUMLAH PRIMER", "PETUGAS"]]
    for entry in history:
        snap = entry.get("after") or entry.get("before") or {}
        calculation = "Perlu dihitung ulang" if snap.get("arrangementAdjusted") else _arrangement(snap)
        hdata.append([
            _date(entry.get("time"), True),
            entry.get("action", ""),
            snap.get("productName", ""),
            calculation,
            _num(snap.get("primaryQty", 0)),
            entry.get("operator", ""),
        ])
    story.append(LongTable(
        hdata,
        colWidths=[32 * mm, 34 * mm, 70 * mm, 73 * mm, 30 * mm, 35 * mm],
        repeatRows=1,
        style=[
            ("BACKGROUND", (0, 0), (-1, 0), SOFT_HEADER),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 7),
            ("GRID", (0, 0), (-1, -1), .35, colors.grey),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ],
    ))
    doc.build(story, onFirstPage=_stack_page, onLaterPages=_stack_page)
    return _pdf_response(buffer, f"kartu_tumpukan_{code.replace('/', '-')}.pdf")


@router.get("/export/products.pdf")
async def export_products_pdf(user: dict = Depends(get_current_user)):
    products = await db.products.find({}, {"_id": 0}).sort([("name", 1), ("sku", 1)]).to_list(10000)
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), leftMargin=10*mm, rightMargin=10*mm, topMargin=23*mm, bottomMargin=11*mm)
    styles = getSampleStyleSheet()
    title = ParagraphStyle("products-title", parent=styles["Title"], alignment=TA_CENTER, fontName="Helvetica-Bold", fontSize=14, leading=17, spaceAfter=3)
    small = ParagraphStyle("products-small", parent=styles["BodyText"], fontName="Helvetica", fontSize=6.5, leading=8)
    center = ParagraphStyle("products-center", parent=small, alignment=TA_CENTER)
    story = [Paragraph("DAFTAR INVENTORI PRODUK", title), Paragraph("GBB Sunter Timur I &amp; II", ParagraphStyle("products-sub", parent=title, fontSize=8.5, leading=11, spaceAfter=9))]
    headers = ["NO", "SKU", "NAMA KOMODITI", "KATEGORI", "SALURAN", "STOK BAIK", "RUSAK", "SATUAN", "KUANTUM / UNIT", "LOKASI"]
    data = [[Paragraph(header, center) for header in headers]]
    for index, item in enumerate(products, 1):
        row = [index, item.get("sku", ""), item.get("name", ""), item.get("category", "-") or "-", item.get("channel", "KOM") or "KOM", _num(item.get("stock", 0)), _num(item.get("damaged", 0)), item.get("unit", ""), f"{_num(item.get('weight', 0))} {_measure_unit(item)}" if item.get("weight") else "-", item.get("location", "-") or "-"]
        data.append([Paragraph(str(value), center if col in {0,1,4,5,6,7,8} else small) for col, value in enumerate(row)])
    table = LongTable(data, colWidths=[8*mm,26*mm,65*mm,38*mm,19*mm,25*mm,20*mm,22*mm,27*mm,37*mm], repeatRows=1)
    table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),SOFT_HEADER),("TEXTCOLOR",(0,0),(-1,0),colors.white),("FONTNAME",(0,0),(-1,0),"Helvetica-Bold"),("GRID",(0,0),(-1,-1),.35,colors.HexColor("#777777")),("VALIGN",(0,0),(-1,-1),"MIDDLE"),("TOPPADDING",(0,0),(-1,-1),4),("BOTTOMPADDING",(0,0),(-1,-1),4)]))
    story.append(table)
    consignment_rows = []
    for destination in DESTINATIONS:
        consignment_rows.extend(await consignment_stock(destination))
    if consignment_rows:
        story += [PageBreak(), Paragraph("STOK KONSINYASI E-COMMERCE DAN BAZAR", title), Paragraph("Stok aktif berdasarkan pengeluaran Memo / Nota Dinas yang belum memiliki SO.", ParagraphStyle("products-cons-sub", parent=title, fontSize=8, leading=11, spaceAfter=9))]
        cons_headers = ["NO", "SKU", "NAMA KOMODITI", "SALURAN", "LOKASI", "KUANTUM PACK/PCS", "KUANTUM FISIK", "DOKUMEN ND/MEMO"]
        cons_data = [[Paragraph(header, center) for header in cons_headers]]
        for index, item in enumerate(consignment_rows, 1):
            row = [index, item.get("sku", ""), item.get("name", ""), item.get("channel", "KOM"), item.get("destination", ""), f"{_num(item.get('qty', 0))} {item.get('unit', '')}", f"{_num(item.get('totalWeight', 0))} {_measure_unit(item)}" if item.get("weight") else "-", ", ".join(item.get("documents", [])) or "-"]
            cons_data.append([Paragraph(str(value), center if col in {0,1,3,4,5,6} else small) for col, value in enumerate(row)])
        cons_table = LongTable(cons_data, colWidths=[8*mm,28*mm,68*mm,20*mm,33*mm,35*mm,32*mm,48*mm], repeatRows=1)
        cons_table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),SOFT_HEADER),("TEXTCOLOR",(0,0),(-1,0),colors.white),("FONTNAME",(0,0),(-1,0),"Helvetica-Bold"),("GRID",(0,0),(-1,-1),.35,colors.HexColor("#777777")),("VALIGN",(0,0),(-1,-1),"MIDDLE"),("TOPPADDING",(0,0),(-1,-1),4),("BOTTOMPADDING",(0,0),(-1,-1),4)]))
        story.append(cons_table)
    doc.build(story, onFirstPage=_stack_page, onLaterPages=_stack_page)
    return _pdf_response(buffer, "daftar_inventori_produk.pdf")


@router.get("/export/warehouse-stack-cards.pdf")
async def export_warehouse_stack_cards_pdf(warehouse: str, user: dict = Depends(get_current_user)):
    require_main_access(user)
    warehouse_code = warehouse.strip().upper()
    allocations = await db.stack_allocations.find({"stackCode": {"$regex": f"^{warehouse_code}/"}}, {"_id": 0}).sort([("stackCode",1),("productName",1)]).to_list(5000)
    by_stack = {}
    for item in allocations:
        by_stack.setdefault(item.get("stackCode", ""), []).append(item)
    if not by_stack:
        raise HTTPException(status_code=404, detail="Belum ada komoditas pada tumpukan gudang ini")
    settings = await db.settings.find_one({"_id":"app"},{"_id":0}) or {}
    warehouse_head = settings.get("warehouseHead") or "Irsa Maulian Nugraha"
    signature_data = await _warehouse_head_signature_data()
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), leftMargin=12*mm, rightMargin=12*mm, topMargin=24*mm, bottomMargin=11*mm)
    styles = getSampleStyleSheet()
    title = ParagraphStyle("warehouse-card-title", parent=styles["Title"], alignment=TA_CENTER, fontName="Helvetica-Bold", fontSize=15, leading=18, spaceAfter=2)
    small = ParagraphStyle("warehouse-card-small", parent=styles["BodyText"], fontName="Helvetica", fontSize=6.5, leading=8)
    center = ParagraphStyle("warehouse-card-center", parent=small, alignment=TA_CENTER)
    story = []
    cards = list(by_stack.items())
    for card_index, (stack_code, items) in enumerate(cards):
        treatments = await db.stack_treatments.find({"$or":[{"stackCode":stack_code},{"type":"SPRAYING","warehouse":warehouse_code}]},{"_id":0}).sort("startDate",-1).to_list(500)
        spraying = next((x for x in treatments if x.get("type") == "SPRAYING"), None)
        fumigasi = next((x for x in treatments if x.get("type") != "SPRAYING"), None)
        story += [Paragraph("K A R T U &nbsp; T U M P U K A N", title), Paragraph(f"GBB Sunter Timur I &amp; II · {warehouse_code} · {stack_code}", ParagraphStyle("warehouse-card-sub", parent=title, fontSize=9, leading=12, spaceAfter=12)), Spacer(1,5*mm)]
        headers=["NO","TANGGAL","SKU","NAMA PRODUK","KUANTUM","KOLLY","SPRAYING","FUMIGASI","KETERANGAN","PERHITUNGAN TUMPUKAN"]
        data=[[Paragraph(x,center) for x in headers]]
        for index,item in enumerate(items,1):
            row=[index,_date(item.get("createdAt")),item.get("sku",""),item.get("productName",""),f"{_num(float(item.get("primaryQty",0) or 0)*float(item.get("weight",0) or 0))} {_measure_unit(item)}",_num(item.get("secondaryCount",0)),_date(spraying.get("startDate")) if spraying else "-",_date(fumigasi.get("startDate")) if fumigasi else "-",item.get("note",""),_arrangement(item)]
            data.append([Paragraph(str(value),center if col in {0,1,2,4,5,6,7} else small) for col,value in enumerate(row)])
        table=LongTable(data,colWidths=[8*mm,20*mm,25*mm,58*mm,20*mm,18*mm,24*mm,24*mm,42*mm,57*mm],repeatRows=1)
        table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),SOFT_HEADER),("TEXTCOLOR",(0,0),(-1,0),colors.white),("FONTNAME",(0,0),(-1,0),"Helvetica-Bold"),("GRID",(0,0),(-1,-1),.35,colors.HexColor("#777777")),("VALIGN",(0,0),(-1,-1),"MIDDLE"),("TOPPADDING",(0,0),(-1,-1),5),("BOTTOMPADDING",(0,0),(-1,-1),5)]))
        story += [table, Spacer(1,10*mm), Table([[_stack_qr_block(stack_code, small), _warehouse_signature_block(warehouse_head, signature_data, small, "warehouse-card-sign")]], colWidths=[190 * mm, 65 * mm], style=[("VALIGN", (0, 0), (-1, -1), "TOP")])]
        if card_index < len(cards)-1: story.append(PageBreak())
    doc.build(story,onFirstPage=_stack_page,onLaterPages=_stack_page)
    return _pdf_response(buffer,f"kartu_tumpukan_{warehouse_code}.pdf")


@router.get("/export/stack-card.pdf")
async def export_stack_card_pdf(stackCode: str, user: dict = Depends(get_current_user)):
    require_main_access(user)
    code = stackCode.strip().upper()
    items = await db.stack_allocations.find({"stackCode": code}, {"_id": 0}).sort("productName", 1).to_list(1000)
    if not items:
        raise HTTPException(status_code=404, detail="Tumpukan belum memiliki komoditas")
    warehouse = code.split("/", 1)[0]
    treatments = await db.stack_treatments.find({"$or": [{"stackCode": code}, {"type": "SPRAYING", "warehouse": warehouse}]}, {"_id": 0}).sort("startDate", -1).to_list(5000)
    history = await db.stack_history.find({"stackCode": code}, {"_id": 0}).sort("time", -1).to_list(5000)
    spraying = next((x for x in treatments if x.get("type") == "SPRAYING"), None)
    fumigasi = next((x for x in treatments if x.get("type") != "SPRAYING"), None)
    settings = await db.settings.find_one({"_id": "app"}, {"_id": 0}) or {}
    warehouse_head = settings.get("warehouseHead") or "Irsa Maulian Nugraha"
    signature_data = await _warehouse_head_signature_data()

    buffer = io.BytesIO()
    # Sisakan area header pada setiap halaman agar logo tidak tertutup tabel riwayat.
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), leftMargin=12 * mm, rightMargin=12 * mm, topMargin=24 * mm, bottomMargin=11 * mm)
    styles = getSampleStyleSheet()
    title = ParagraphStyle("title", parent=styles["Title"], alignment=TA_CENTER, fontName="Helvetica-Bold", fontSize=15, leading=18, spaceAfter=2)
    small = ParagraphStyle("small", parent=styles["BodyText"], fontName="Helvetica", fontSize=6.5, leading=8)
    center = ParagraphStyle("center", parent=small, alignment=TA_CENTER)
    story = [Paragraph("K A R T U &nbsp; T U M P U K A N", title), Paragraph("GBB Sunter Timur I &amp; II", ParagraphStyle("sub", parent=title, fontSize=9, leading=12, spaceAfter=12)), Spacer(1, 5 * mm)]
    headers = ["NO", "TANGGAL", "GUDANG", "LOKASI", "SKU", "NAMA PRODUK", "KUANTUM", "KOLLY", "SPRAYING", "FUMIGASI", "KETERANGAN", "PERHITUNGAN TUMPUKAN"]
    data = [[Paragraph(x, center) for x in headers]]
    for index, item in enumerate(items, 1):
        row = [index, _date(item.get("createdAt")), warehouse, code, item.get("sku", ""), item.get("productName", ""), f"{_num(float(item.get('primaryQty', 0) or 0) * float(item.get('weight', 0) or 0))} {item.get('measureUnit', 'kg')}", _num(item.get("secondaryCount", 0)), _date(spraying.get("startDate")) if spraying else "-", _date(fumigasi.get("startDate")) if fumigasi else "-", item.get("note", ""), _arrangement(item)]
        data.append([Paragraph(str(x), center if i in {0, 1, 2, 3, 4, 6, 7, 8, 9} else small) for i, x in enumerate(row)])
    widths = [8, 18, 15, 20, 22, 50, 18, 16, 22, 22, 31, 52]
    table = LongTable(data, colWidths=[x * mm for x in widths], repeatRows=1)
    table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), SOFT_HEADER), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white), ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("GRID", (0, 0), (-1, -1), .35, colors.HexColor("#777777")), ("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("TOPPADDING", (0, 0), (-1, -1), 5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5)]))
    story += [table, Spacer(1, 10 * mm), Table([[_stack_qr_block(code, small), _warehouse_signature_block(warehouse_head, signature_data, small, "sign")]], colWidths=[190 * mm, 65 * mm], style=[("VALIGN", (0, 0), (-1, -1), "TOP")])]
    story += [PageBreak(), Paragraph("RIWAYAT PERUBAHAN SUSUNAN", title)]
    hdata = [[Paragraph(escape(x), center) for x in ["WAKTU", "AKSI", "PRODUK", "PERHITUNGAN", "JUMLAH PRIMER", "PETUGAS"]]]
    for entry in history:
        snap = entry.get("allocation", {})
        values = [_date(entry.get("time"), True), entry.get("action", ""), snap.get("productName", ""), _arrangement(snap), _num(snap.get("primaryQty", 0)), entry.get("operator", "")]
        hdata.append([Paragraph(escape(str(value or "")), small) for value in values])
    story.append(LongTable(hdata, colWidths=[32 * mm, 34 * mm, 70 * mm, 73 * mm, 30 * mm, 35 * mm], repeatRows=1, style=[("BACKGROUND", (0, 0), (-1, 0), SOFT_HEADER), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white), ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("FONTSIZE", (0, 0), (-1, -1), 7), ("GRID", (0, 0), (-1, -1), .35, colors.grey), ("VALIGN", (0, 0), (-1, -1), "TOP"), ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]))
    story += [Spacer(1, 7 * mm), Paragraph("RIWAYAT SPRAYING DAN FUMIGASI", title)]
    tdata = [[Paragraph(escape(x), center) for x in ["JENIS", "LOKASI", "MULAI", "SELESAI / BUKA SUNGKUP", "KOMODITAS BERAS", "CATATAN", "PETUGAS"]]]
    for entry in treatments:
        values = [entry.get("type", ""), entry.get("stackCode") or f"{entry.get('warehouse')} - Semua Tumpukan", _date(entry.get("startDate")), _date(entry.get("endDate")), ", ".join(x.get("name", "") for x in entry.get("products", [])), entry.get("note", ""), entry.get("operator", "")]
        tdata.append([Paragraph(escape(str(value or "")), small) for value in values])
    story.append(LongTable(tdata, colWidths=[30 * mm, 38 * mm, 26 * mm, 40 * mm, 57 * mm, 50 * mm, 33 * mm], repeatRows=1, style=[("BACKGROUND", (0, 0), (-1, 0), SOFT_HEADER), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white), ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"), ("FONTSIZE", (0, 0), (-1, -1), 7), ("GRID", (0, 0), (-1, -1), .35, colors.grey), ("VALIGN", (0, 0), (-1, -1), "TOP"), ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4)]))
    doc.build(story, onFirstPage=_stack_page, onLaterPages=_stack_page)
    return _pdf_response(buffer, f"kartu_tumpukan_{code.replace('/', '-')}.pdf")


def _stack_page(c: canvas.Canvas, doc):
    c.saveState()
    if LOGO.exists(): c.drawImage(str(LOGO), 14 * mm, 188 * mm, width=32 * mm, height=14 * mm, preserveAspectRatio=True, mask="auto")
    c.setFont("Helvetica", 6); c.setFillColor(colors.grey)
    c.drawString(12 * mm, 6 * mm, f"Dicetak: {_date(operational_now().isoformat())}")
    c.drawRightString(285 * mm, 6 * mm, f"Halaman {doc.page}")
    c.restoreState()


def _draw_sj_copy(c: canvas.Canvas, sj: dict, x: float, y: float, width: float, warehouse_head: str, signature_data: bytes = b""):
    pad = 4 * mm; left = x + pad; right = x + width - pad
    if LOGO.exists(): c.drawImage(str(LOGO), left, y - 17 * mm, width=28 * mm, height=13 * mm, preserveAspectRatio=True, mask="auto")
    c.setFillColor(colors.HexColor("#244B63")); c.setFont("Helvetica-Bold", 7); c.drawString(left + 31 * mm, y - 20 * mm, "09001 - KANWIL DKI JAKARTA BANTEN")
    c.setStrokeColor(colors.HexColor("#527D96")); c.setLineWidth(1.2); c.line(left, y - 22 * mm, right, y - 22 * mm); c.setFillColor(colors.HexColor("#244B63")); c.setFont("Helvetica-Bold", 15); c.drawCentredString(x + width / 2, y - 28 * mm, "SURAT JALAN")
    c.setFillColor(colors.HexColor("#E7EFF3")); c.roundRect(left, y - 35 * mm, right-left, 5 * mm, 1.2 * mm, fill=1, stroke=0); c.setFillColor(colors.black)
    c.setFont("Helvetica", 9); c.drawCentredString(x + width / 2, y - 41 * mm, sj.get("ref") or sj.get("no", ""))
    cy = y - 47 * mm
    def box(label, value, height=13 * mm, label_width=27 * mm):
        nonlocal cy
        c.rect(left, cy-height, right-left, height); c.setFont("Helvetica", 7); c.drawString(left+2*mm, cy-4*mm, label); c.setFont("Helvetica-Bold", 6.5); c.drawString(left+label_width, cy-4*mm, str(value)[:80]); cy -= height + 2*mm
    box("Penerima", sj.get("penerima", "-"))
    location = " / ".join(dict.fromkeys(str(i.get("location", "")) for i in sj.get("items", []) if i.get("location"))) or sj.get("unit_loading", "-")
    box("Gudang Asal", f"KOMPLEKS GUDANG SUNTER TIMUR I & II | Unit: {location}")
    box("Dokumen Sumber", ", ".join(sj.get("documents") or [sj.get("ref", "-")]))
    row_h = 14 * mm
    c.setFillColor(colors.HexColor("#E7EFF3")); c.rect(left, cy-6*mm, right-left, 6*mm, fill=1, stroke=1); c.setFillColor(colors.black); c.setFont("Helvetica-Bold", 7); c.drawString(left+2*mm, cy-4*mm, "Produk"); c.drawRightString(right-2*mm, cy-4*mm, "Kuantitas / Kuantum"); cy -= 6*mm
    current_doc = ""
    for item in sj.get("items", [])[:7]:
        item_doc = item.get("documentNo", "")
        if item_doc and item_doc != current_doc:
            c.setFillColor(colors.HexColor("#F3F7F9")); c.rect(left, cy-5*mm, right-left, 5*mm, fill=1, stroke=1); c.setFillColor(colors.HexColor("#244B63")); c.setFont("Helvetica-Bold", 6.5); c.drawString(left+2*mm, cy-3.3*mm, f"Dokumen: {item_doc}"); c.setFillColor(colors.black); cy -= 5*mm; current_doc = item_doc
        c.rect(left, cy-row_h, right-left, row_h); c.setFont("Helvetica-Bold", 6.5); c.drawString(left+2*mm, cy-4*mm, str(item.get("name", ""))[:54]); c.setFont("Helvetica", 5.8); c.drawString(left+2*mm, cy-8*mm, f"SKU {item.get('sku','')} | Lokasi {item.get('location','-')}"); c.setFont("Helvetica-Bold", 7); c.drawRightString(right-2*mm, cy-5*mm, f"{_num(item.get('qty'))} {item.get('unit','')} | {_num(item.get('berat'))} {item.get('measureUnit','kg')}"); c.drawRightString(right-2*mm, cy-10*mm, item.get("sec", "")); cy -= row_h
    box("Nopol / Nama Sopir", f"{sj.get('polisi', '-')} / {sj.get('pengambil', '-')}", 10*mm, 35*mm)
    c.setFont("Helvetica", 7); c.drawCentredString(left+45*mm, cy-3*mm, "Pengangkut"); c.drawCentredString(right-45*mm, cy-3*mm, "Yang Menyerahkan,"); c.setFont("Helvetica-Bold", 6.5); c.drawCentredString(left+45*mm, cy-8*mm, sj.get("pengambil", "") or "-"); c.drawCentredString(right-45*mm, cy-8*mm, "KOMPLEKS GUDANG SUNTER TIMUR I & II"); _draw_signature_image(c, signature_data, right-45*mm, cy-25*mm, 28*mm, 13*mm); c.line(left+25*mm, cy-28*mm, left+65*mm, cy-28*mm); c.drawCentredString(right-45*mm, cy-28*mm, warehouse_head)
    footer_y = 18 * mm; c.setStrokeColor(colors.HexColor("#527D96")); c.line(left, footer_y + 11*mm, right, footer_y + 11*mm); c.setFillColor(colors.HexColor("#244B63")); c.setFont("Helvetica-Bold", 8); c.drawString(left, footer_y + 5*mm, "Delivery Tracking"); c.setFillColor(colors.black); c.setFont("Helvetica", 5.8); c.drawString(left, footer_y, "Dicetak oleh: KOMPLEKS GUDANG SUNTER TIMUR I & II"); c.drawRightString(right, footer_y, f"Tanggal cetak: {_date(operational_now().isoformat(), True)}")


@router.get("/export/surat-jalan-legacy/{sj_id}.pdf", include_in_schema=False)
async def export_surat_jalan_pdf(sj_id: str, user: dict = Depends(get_current_user)):
    sj = await db.surat_jalan.find_one({"id": sj_id}, {"_id": 0})
    if not sj: raise HTTPException(status_code=404, detail="Surat Jalan tidak ditemukan")
    settings = await db.settings.find_one({"_id": "app"}, {"_id": 0}) or {}
    warehouse_head = settings.get("warehouseHead") or "Irsa Maulian Nugraha"
    signature_data = await _warehouse_head_signature_data()
    buffer = io.BytesIO(); c = canvas.Canvas(buffer, pagesize=landscape(A4)); w, h = landscape(A4)
    c.setDash(2, 2); c.line(w/2, 8*mm, w/2, h-8*mm); c.setDash()
    _draw_sj_copy(c, sj, 0, h, w/2, warehouse_head, signature_data); _draw_sj_copy(c, sj, w/2, h, w/2, warehouse_head, signature_data); c.save()
    return _pdf_response(buffer, f"surat_jalan_{(sj.get('ref') or sj.get('no','')).replace('/', '-')}.pdf")


@router.get("/export/bon-muat-table-legacy/{load_id}.pdf", include_in_schema=False)
async def export_bon_muat_pdf(load_id: str, user: dict = Depends(get_current_user)):
    load = await db.outbound_loads.find_one({"id": load_id}, {"_id": 0})
    if not load:
        raise HTTPException(status_code=404, detail="Bon Muat tidak ditemukan")

    # Gabungkan hanya baris dengan produk, dokumen, dan tumpukan asal yang sama.
    # Multi-SO / multi-produk tetap terlihat sebagai blok terpisah agar petugas
    # dapat mencocokkan dokumen, produk, dan sumber tumpukan saat pemuatan.
    grouped: dict[str, dict] = {}
    for item in load.get("items", []):
        key = f"{item.get('productId') or item.get('sku', '')}|{item.get('documentNo', '')}|{item.get('stackCode', '')}|{item.get('channel', '')}"
        entry = grouped.setdefault(key, {**item, "qty": 0.0, "berat": 0.0})
        entry["qty"] += float(item.get("qty", 0) or 0)
        entry["berat"] += float(item.get("berat", 0) or 0)

    buffer = io.BytesIO()
    width = 72 * mm
    # Area cetak 72 mm dengan margin kiri-kanan 4 mm.
    printable_width = width - (8 * mm)

    def _wrap_thermal(text: str, font_name: str, font_size: float, max_width: float) -> list[str]:
        words = str(text or "").split()
        if not words:
            return [""]
        lines: list[str] = []
        current = words[0]
        for word in words[1:]:
            candidate = f"{current} {word}"
            if stringWidth(candidate, font_name, font_size) <= max_width:
                current = candidate
            else:
                lines.append(current)
                current = word
        lines.append(current)
        return lines

    # Hitung ruang tambahan untuk nama komoditi yang membungkus ke bawah.
    product_extra_mm = 0.0
    for item in grouped.values():
        product_name = str(item.get("name", ""))
        words = product_name.split()
        if not words:
            line_count = 1
        else:
            line_count = 1
            current = words[0]
            for word in words[1:]:
                candidate = f"{current} {word}"
                if stringWidth(candidate, "Helvetica-Bold", 12.5) <= printable_width:
                    current = candidate
                else:
                    line_count += 1
                    current = word
        product_extra_mm += max(0, line_count - 1) * 5.5

    # Font besar dipertahankan. Jika item/SO/nama produk bertambah, kertas thermal
    # yang memanjang, bukan ukuran font yang dikecilkan.
    height = max(210 * mm, (158 + (len(grouped) * 52) + product_extra_mm) * mm)
    c = canvas.Canvas(buffer, pagesize=(width, height))
    mid = width / 2

    if THERMAL_LOGO.exists():
        c.drawImage(
            str(THERMAL_LOGO),
            (width - 34 * mm) / 2,
            height - 20 * mm,
            width=34 * mm,
            height=15 * mm,
            preserveAspectRatio=True,
            mask="auto",
        )

    y = height - 26 * mm
    c.setFont("Helvetica-Bold", 13)
    c.drawCentredString(mid, y, "BON PEMUATAN")
    y -= 5.5 * mm
    c.setFont("Helvetica-Bold", 9)
    c.drawCentredString(mid, y, "GBB SUNTER TIMUR I & II")

    y -= 7 * mm
    c.setDash(2, 2)
    c.line(4 * mm, y, width - 4 * mm, y)
    c.setDash()
    y -= 6 * mm

    c.setFont("Helvetica-Bold", 9.5)
    c.drawCentredString(mid, y, "NOMOR BON MUAT")
    y -= 5.5 * mm
    c.setFont("Helvetica-Bold", 12.5)
    c.drawCentredString(mid, y, load.get("bon_no", "-"))

    y -= 7 * mm
    c.setFont("Helvetica-Bold", 9.5)
    c.drawCentredString(mid, y, "NOMOR ANTRIAN")
    y -= 12 * mm
    c.setFont("Helvetica-Bold", 30)
    c.drawCentredString(mid, y, load.get("antrian", "-"))

    y -= 8 * mm
    c.setDash(2, 2)
    c.line(4 * mm, y, width - 4 * mm, y)
    c.setDash()
    y -= 6 * mm

    docs = ", ".join(load.get("documents") or [load.get("ref", "-")])
    fields = [
        ("Tanggal", _date(load.get("started_at") or load.get("created_at"), True)),
        ("Dokumen", f"{load.get('document_type', 'SO')} - {docs}"),
        ("Tujuan", load.get("party", "-")),
        ("No. Polisi", load.get("polisi", "-")),
        ("Nama Sopir", load.get("pengambil", "-")),
        ("Lokasi muat", load.get("unit_loading", "-")),
    ]
    for label, value in fields:
        c.setFont("Helvetica-Bold", 8.8)
        c.drawString(4 * mm, y, label)
        value_text = str(value)
        value_font = 8.8
        value_max_width = width - (27 * mm)
        while value_font > 7.0 and c.stringWidth(value_text, "Helvetica-Bold", value_font) > value_max_width:
            value_font -= 0.4
        c.setFont("Helvetica-Bold", value_font)
        c.drawString(23 * mm, y, value_text)
        y -= 6.2 * mm

    y -= 2 * mm
    c.setDash(2, 2)
    c.line(4 * mm, y, width - 4 * mm, y)
    c.setDash()
    y -= 6 * mm

    c.setFont("Helvetica-Bold", 10)
    c.drawString(5 * mm, y, "BARANG YANG DIMUAT")
    y -= 6.5 * mm

    # Tabel kuantum mengikuti format Bon Muat lama dari template Excel:
    # Colly (2 baris: kemasan sekunder + sisa pack/pcs), Tonase, dan Pemuatan.
    table_left = 4 * mm
    table_right = width - 4 * mm
    table_width = table_right - table_left
    label_w = 20 * mm
    number_w = 24 * mm
    unit_w = table_width - label_w - number_w

    for item in grouped.values():
        qty = float(item.get("qty", 0) or 0)
        secondary_qty = float(item.get("secondaryQty", 0) or 0)
        secondary_name = str(item.get("secondary") or "").strip()
        unit = str(item.get("unit") or "pcs").strip()
        measure_unit = str(item.get("measureUnit") or "kg").strip()
        stack_code = str(item.get("stackCode") or item.get("location") or "").strip()

        full_secondary = int(qty // secondary_qty) if secondary_qty else 0
        remaining_primary = qty - (full_secondary * secondary_qty) if secondary_qty else qty
        secondary_number = _num(full_secondary) if secondary_qty else "-"
        secondary_unit = secondary_name if secondary_qty and secondary_name else "-"
        primary_number = _num(remaining_primary)
        primary_unit = unit

        if "/" in stack_code:
            loading_location = f"Unit {stack_code.split('/', 1)[0]}"
        else:
            loading_location = str(load.get("unit_loading") or stack_code or "-")

        product_name = str(item.get("name", ""))
        product_font = 12.5
        product_lines = _wrap_thermal(product_name, "Helvetica-Bold", product_font, table_width)
        # Jika ada satu kata/merk yang sangat panjang, turunkan sedikit hanya untuk
        # kata tersebut; nama normal tetap 12,5 pt dan dibungkus ke baris berikutnya.
        for line in product_lines:
            line_font = product_font
            while line_font > 10.5 and c.stringWidth(line, "Helvetica-Bold", line_font) > table_width:
                line_font -= 0.5
            c.setFont("Helvetica-Bold", line_font)
            c.drawCentredString(mid, y, line)
            y -= 5.5 * mm
        y -= 0.7 * mm

        c.setFont("Helvetica-Bold", 9.5)
        source_line = f"{item.get('documentNo') or load.get('ref', '-')} | Tumpukan: {stack_code or '-'}"
        source_font = 9.5
        while source_font > 8 and c.stringWidth(source_line, "Helvetica-Bold", source_font) > table_width:
            source_font -= 0.5
        c.setFont("Helvetica-Bold", source_font)
        c.drawCentredString(mid, y, source_line)
        y -= 6.5 * mm

        colly_row_h = 10 * mm
        tonase_row_h = 11 * mm
        loading_row_h = 14 * mm
        table_h = (2 * colly_row_h) + tonase_row_h + loading_row_h
        table_top = y
        table_bottom = table_top - table_h

        x_label = table_left + label_w
        x_number = x_label + number_w

        c.setLineWidth(1.0)
        c.rect(table_left, table_bottom, table_width, table_h, fill=0, stroke=1)

        # Garis vertikal: label | angka | satuan. Pada baris Pemuatan,
        # kolom angka+satuan digabung seperti template Excel.
        c.line(x_label, table_bottom, x_label, table_top)
        c.line(x_number, table_bottom + loading_row_h, x_number, table_top)

        # Garis horizontal antar kelompok.
        y_loading_top = table_bottom + loading_row_h
        y_tonase_top = y_loading_top + tonase_row_h
        y_colly_second_top = y_tonase_top + colly_row_h
        c.line(table_left, y_loading_top, table_right, y_loading_top)
        c.line(table_left, y_tonase_top, table_right, y_tonase_top)
        # Pembagi dua baris Colly hanya dari kolom angka ke kanan,
        # sehingga tulisan "Colly:" membentang dua baris.
        c.line(x_label, y_colly_second_top, table_right, y_colly_second_top)

        # Label kiri diperkecil 2 pt dari versi sebelumnya (13,5 -> 11,5 pt).
        c.setFont("Helvetica-Bold", 11.5)
        c.drawString(table_left + 1.5 * mm, y_tonase_top + colly_row_h - 3.5 * mm, "Colly:")
        c.drawString(table_left + 1.5 * mm, y_loading_top + 3.4 * mm, "Tonase:")
        c.drawString(table_left + 1.5 * mm, table_bottom + 5.0 * mm, "Pemuatan:")

        # Angka Colly / sisa Pack-PCS.
        number_center = x_label + number_w / 2
        unit_center = x_number + unit_w / 2

        for number_value, number_y in [
            (secondary_number, table_top - 6.8 * mm),
            (primary_number, y_colly_second_top - 6.8 * mm),
        ]:
            number_font = 18
            while number_font > 13 and c.stringWidth(str(number_value), "Helvetica-Bold", number_font) > (number_w - 2.5 * mm):
                number_font -= 0.5
            c.setFont("Helvetica-Bold", number_font)
            c.drawCentredString(number_center, number_y, str(number_value))

        for unit_value, unit_y in [
            (secondary_unit, table_top - 6.5 * mm),
            (primary_unit, y_colly_second_top - 6.5 * mm),
        ]:
            unit_font = 13.5
            while unit_font > 10.5 and c.stringWidth(str(unit_value), "Helvetica-Bold", unit_font) > (unit_w - 2 * mm):
                unit_font -= 0.5
            c.setFont("Helvetica-Bold", unit_font)
            c.drawCentredString(unit_center, unit_y, str(unit_value))

        # Tonase/kuantum fisik.
        physical_value = _num(item.get("berat", 0))
        physical_font = 18
        while physical_font > 13 and c.stringWidth(physical_value, "Helvetica-Bold", physical_font) > (number_w - 3 * mm):
            physical_font -= 0.5
        c.setFont("Helvetica-Bold", physical_font)
        c.drawCentredString(number_center, y_tonase_top - 7.4 * mm, physical_value)
        measure_font = 13.5
        while measure_font > 10.5 and c.stringWidth(str(measure_unit), "Helvetica-Bold", measure_font) > (unit_w - 2 * mm):
            measure_font -= 0.5
        c.setFont("Helvetica-Bold", measure_font)
        c.drawCentredString(unit_center, y_tonase_top - 7.0 * mm, measure_unit)

        # Lokasi pemuatan dibuat besar pada sel gabungan.
        loading_center = x_label + (number_w + unit_w) / 2
        loading_font = 16
        while loading_font > 11 and c.stringWidth(loading_location, "Helvetica-Bold", loading_font) > ((number_w + unit_w) - 4 * mm):
            loading_font -= 0.5
        c.setFont("Helvetica-Bold", loading_font)
        c.drawCentredString(loading_center, table_bottom + 4.7 * mm, loading_location)

        y = table_bottom - 7 * mm

    c.setFont("Helvetica-Bold", 9.5)
    c.drawCentredString(mid, y, "Serahkan bon ini kepada petugas pemuatan")
    y -= 5.5 * mm
    c.setFont("Helvetica-Bold", 8.5)
    c.drawCentredString(mid, y, "Terima kasih - GBB Sunter Timur I & II")

    c.save()
    return _pdf_response(buffer, f"bon_pemuatan_{load.get('bon_no', '')}.pdf")


def _wrap_pdf_text(text: str, font_name: str, font_size: float, max_width: float) -> list[str]:
    """Wrap canvas text by rendered width; safe for A4 forms."""
    words = str(text or "").split()
    if not words:
        return [""]
    lines: list[str] = []
    current = words[0]
    for word in words[1:]:
        candidate = f"{current} {word}"
        if stringWidth(candidate, font_name, font_size) <= max_width:
            current = candidate
        else:
            lines.append(current)
            current = word
    lines.append(current)
    return lines


def _weighing_form_pdf(title: str, document_no: str, party: str, polisi: str, created_at: str, entries: list[dict]) -> io.BytesIO:
    buffer = io.BytesIO()
    c = canvas.Canvas(buffer, pagesize=A4)
    width, height = A4
    left, right = 16 * mm, width - 16 * mm
    if LOGO.exists():
        c.drawImage(str(LOGO), left, height - 31 * mm, width=38 * mm, height=18 * mm, preserveAspectRatio=True, mask="auto")
    c.setFont("Helvetica-Bold", 15); c.drawCentredString(width / 2, height - 18 * mm, "FORM TIMBANGAN")
    c.setFont("Helvetica", 8); c.drawCentredString(width / 2, height - 24 * mm, title)
    y = height - 42 * mm
    c.setFillColor(colors.HexColor("#E7EFF3")); c.rect(left, y - 15 * mm, right - left, 15 * mm, fill=1, stroke=0); c.setFillColor(colors.black)
    c.setFont("Helvetica-Bold", 7); c.drawString(left + 3 * mm, y - 5 * mm, "DOKUMEN"); c.drawString(left + 92 * mm, y - 5 * mm, "TANGGAL")
    c.setFont("Helvetica", 8); c.drawString(left + 3 * mm, y - 10 * mm, document_no or "-"); c.drawString(left + 92 * mm, y - 10 * mm, _date(created_at, True))
    y -= 23 * mm
    c.setFont("Helvetica-Bold", 7); c.drawString(left, y, "PENERIMA / PENGIRIM"); c.drawString(left + 92 * mm, y, "NO. POLISI")
    party_lines = _wrap_pdf_text(str(party or "-"), "Helvetica", 8, 86 * mm)[:3]
    c.setFont("Helvetica", 8)
    party_y = y - 5 * mm
    for line in party_lines:
        c.drawString(left, party_y, line)
        party_y -= 4 * mm
    c.drawString(left + 92 * mm, y - 5 * mm, polisi or "-")
    y -= (15 + max(0, len(party_lines) - 1) * 4) * mm
    row_h = 8 * mm
    gap = 8 * mm
    half = (right - left - gap) / 2
    groups = [(left, entries[:10], 1), (left + half + gap, entries[10:20], 11)]
    for start_x, group_entries, first_no in groups:
        number_col = start_x + 18 * mm
        end_x = start_x + half
        c.setFillColor(SOFT_HEADER); c.rect(start_x, y - row_h, half, row_h, fill=1, stroke=1); c.setFillColor(colors.white); c.setFont("Helvetica-Bold", 8)
        c.drawCentredString((start_x + number_col) / 2, y - 5.2 * mm, "NO")
        c.drawCentredString((number_col + end_x) / 2, y - 5.2 * mm, "BRUTO (KG)")
        for index in range(10):
            entry = group_entries[index] if index < len(group_entries) else {"no": first_no + index, "gross": 0}
            row_y = y - row_h * (index + 2)
            c.setFillColor(colors.black); c.rect(start_x, row_y, half, row_h, fill=0, stroke=1); c.line(number_col, row_y + row_h, number_col, row_y)
            c.setFont("Helvetica", 8); c.drawCentredString((start_x + number_col) / 2, row_y + 2.8 * mm, str(entry.get("no", first_no + index)))
            c.drawCentredString((number_col + end_x) / 2, row_y + 2.8 * mm, _num(entry.get("gross", 0)))
    y -= row_h * 11

    # Ringkasan 20 hasil timbang. Gunakan angka yang benar-benar ditampilkan
    # pada tabel agar total / 20 selalu dapat diverifikasi langsung dari PDF.
    displayed_values = []
    for index in range(20):
        entry = entries[index] if index < len(entries) else {"gross": 0}
        displayed_values.append(float(entry.get("gross", 0) or 0))
    weighing_total = round(sum(displayed_values), 2)
    weighing_average = round(weighing_total / 20, 2)

    summary_top = y - 4 * mm
    summary_h = 17 * mm
    summary_mid = left + (right - left) / 2
    c.setFillColor(colors.HexColor("#F4F7F9"))
    c.rect(left, summary_top - summary_h, right - left, summary_h, fill=1, stroke=1)
    c.setFillColor(colors.black)
    c.line(summary_mid, summary_top, summary_mid, summary_top - summary_h)

    c.setFont("Helvetica-Bold", 7.5)
    c.drawString(left + 3 * mm, summary_top - 5 * mm, "TOTAL 20 TIMBANGAN")
    c.drawString(summary_mid + 3 * mm, summary_top - 5 * mm, "RATA-RATA")
    c.setFont("Helvetica-Bold", 10)
    c.drawString(left + 3 * mm, summary_top - 11.5 * mm, f"{_num(weighing_total)} KG")
    c.drawString(
        summary_mid + 3 * mm,
        summary_top - 11.5 * mm,
        f"{_num(weighing_total)} / 20 = {_num(weighing_average)} KG",
    )

    sign_y = 39 * mm
    c.setFont("Helvetica", 8); c.drawCentredString(left + 42 * mm, sign_y + 20 * mm, "Pengangkut / Pengambil")
    c.drawCentredString(right - 42 * mm, sign_y + 20 * mm, "Petugas Gudang")
    c.line(left + 17 * mm, sign_y, left + 67 * mm, sign_y)
    c.line(right - 67 * mm, sign_y, right - 17 * mm, sign_y)
    c.drawRightString(right, 18 * mm, f"Dicetak: {_date(operational_now().isoformat(), True)}")
    c.save()
    return buffer


@router.get("/export/weighing-form/outbound/{load_id}.pdf")
async def export_outbound_weighing_form_pdf(load_id: str, user: dict = Depends(get_current_user)):
    load = await db.outbound_loads.find_one({"id": load_id}, {"_id": 0})
    if not load or not load.get("weighing_form"):
        raise HTTPException(status_code=404, detail="Form timbangan pengeluaran tidak tersedia")
    buffer = _weighing_form_pdf("PENGELUARAN BARANG", ", ".join(load.get("documents") or [load.get("ref", "-")]), load.get("party", ""), load.get("polisi", ""), load.get("created_at", ""), load.get("weighing_entries", []))
    return _pdf_response(buffer, f"form_timbangan_keluar_{load.get('antrian', load_id)}.pdf")


@router.get("/export/weighing-form/inbound/{operation_id}.pdf")
async def export_inbound_weighing_form_pdf(operation_id: str, user: dict = Depends(get_current_user)):
    transactions = await db.transactions.find({"operation_id": operation_id, "type": "MASUK"}, {"_id": 0}).to_list(100)
    if not transactions or not transactions[0].get("weighing_form"):
        raise HTTPException(status_code=404, detail="Form timbangan pemasukan tidak tersedia")
    first = transactions[0]
    buffer = _weighing_form_pdf("PEMASUKAN BARANG", first.get("ref", "-"), first.get("penerima", ""), first.get("polisi", ""), first.get("time", ""), first.get("weighing_entries", []))
    return _pdf_response(buffer, f"form_timbangan_masuk_{operation_id}.pdf")
