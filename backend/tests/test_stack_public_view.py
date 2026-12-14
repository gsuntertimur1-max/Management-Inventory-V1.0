import os
import sys
from pathlib import Path
import asyncio
import json

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ.setdefault("MONGO_URL", "mongodb://127.0.0.1:27017")
os.environ.setdefault("DB_NAME", "management_inventory_test")
os.environ.setdefault("JWT_SECRET", "test-only-jwt-secret")

from backend import stack_public_view as view
from backend.pdf_documents import _stack_qr_block
from app import app
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import SimpleDocTemplate
from io import BytesIO


def test_token_scoped_tamper_and_disabled(monkeypatch):
    monkeypatch.setenv("STACK_VIEW_SECRET", "test-qr-key")
    monkeypatch.setenv("STACK_VIEW_ENABLED", "true")
    token = view.make_token("19/A01")
    assert view.read_token(token) == "19/A01"
    assert token != view.make_token("19/A02")
    for bad in ("", "19/A01", view.make_token("19/A02").rsplit(".", 1)[0] + "." + token.rsplit(".", 1)[1], token + "x"):
        with pytest.raises(HTTPException):
            view.read_token(bad)
    monkeypatch.setenv("STACK_VIEW_ENABLED", "false")
    with pytest.raises(HTTPException):
        view.read_token(token)


def test_qr_is_https_fragment_and_pdf_renders(monkeypatch):
    monkeypatch.setenv("STACK_VIEW_ENABLED", "true")
    monkeypatch.setenv("STACK_VIEW_BASE_URL", "https://pepeg-gst12.up.railway.app")
    url = view.make_url("19/A01")
    assert url.startswith("https://pepeg-gst12.up.railway.app/lihat-tumpukan#v1.")
    assert view.read_token(url.split("#")[1]) == "19/A01"
    buffer = BytesIO()
    SimpleDocTemplate(buffer).build([_stack_qr_block("19/A01", getSampleStyleSheet()["BodyText"])])
    assert buffer.getvalue().startswith(b"%PDF")


def test_snapshot_allowlist_and_stale_arrangements():
    record = {"productName": "BERAS", "sku": "X", "primaryQty": 60, "weight": 5,
              "arrangements": [{"hamparan": 2, "kaki": 3, "height": 2, "secret": "x"}],
              "cost": 123, "supplier": "private", "operator": "private", "note": "private"}
    snap = view.snapshot(record)
    assert snap["quantum"] == 300
    assert snap["arrangements"] == [{"hamparan": 2, "kaki": 3, "height": 2}]
    assert not ({"cost", "supplier", "operator", "note"} & set(snap))
    stale = view.snapshot({**record, "arrangementAdjusted": True, "extraSecondary": 10})
    assert stale["arrangements"] == [] and stale["extraSecondary"] == 0
    assert stale["primaryQty"] == 60


def test_history_and_treatment_do_not_expose_identity_or_other_stack():
    history = view.history_row({"time": "2026-12-15", "action": "DIUBAH", "operator": "private",
                                "allocation": {"productName": "BERAS", "primaryQty": 50}})
    assert "operator" not in history and history["before"] is None and history["snapshot"]["primaryQty"] == 50
    cons = view.history_row({"before": {"primaryQty": 12}, "after": {"primaryQty": 6}}, True)
    assert cons["before"]["primaryQty"] == 12 and cons["after"]["primaryQty"] == 6
    assert view.treatment_filter("19/A01") == {"$or": [
        {"stackCode": "19/A01"}, {"type": "SPRAYING", "warehouse": "19", "stackCode": {"$in": ["", None]}}
    ]}
    assert view.destination_for("18/A01-BAZAR") == "Gudang Bazar"
    assert view.destination_for("18/B01(1/2)-ECOM") == "Gudang E-commerce"
    assert "operator" not in view.treatment_row({"type": "SPRAYING", "operator": "private"})


def test_issue_permissions_and_public_route_only_get(monkeypatch):
    async def codes():
        return {"19/A01"}
    monkeypatch.setattr(view, "valid_stack_codes", codes)
    asyncio.run(view.authorize_issue({"role": "Pemantau"}, "19/A01"))
    with pytest.raises(HTTPException):
        asyncio.run(view.authorize_issue({"role": "Operator"}, "19/A01"))
    with pytest.raises(HTTPException):
        asyncio.run(view.authorize_issue({"role": "Operator"}, "18/B01(1/2)-ECOM"))
    assert asyncio.run(view.authorize_issue({"role": "Operator"}, "18/A01-BAZAR")) == "Gudang Bazar"
    route = next(route for route in app.routes if route.path == "/api/public/stack-view")
    assert route.methods == {"GET"}


def test_public_query_uses_signed_stack_not_caller_input(monkeypatch):
    monkeypatch.setenv("STACK_VIEW_ENABLED", "true")
    class Cursor:
        def sort(self, *args):
            return self
        async def to_list(self, n):
            return [{"productName": "BERAS", "primaryQty": 20, "note": "private", "cost": 50}]
    class Collection:
        def find(self, query, projection):
            assert query == {"stackCode": "19/A01"}
            assert "note" not in projection and "cost" not in projection
            return Cursor()
    class DB:
        stack_allocations = Collection()
    monkeypatch.setattr(view, "db", DB())
    response = asyncio.run(view.public_stack_view(section="overview", page=1, token=view.make_token("19/A01")))
    body = json.loads(response.body)
    assert body["stackCode"] == "19/A01" and body["items"][0]["primaryQty"] == 20
    assert "note" not in body["items"][0] and "cost" not in body["items"][0]
    assert "no-store" in response.headers["cache-control"]


def test_qr_png_integer_modules_and_attachment(monkeypatch):
    from PIL import Image
    monkeypatch.setenv("STACK_VIEW_ENABLED", "true")
    async def codes():
        return {"19/A01"}
    monkeypatch.setattr(view, "valid_stack_codes", codes)
    response = asyncio.run(view.export_stack_qr(stackCode="19/A01", user={"role": "Administrator"}))
    image = Image.open(BytesIO(response.body))
    assert image.format == "PNG" and image.width == image.height
    assert image.width % 12 == 0
    assert image.getpixel((0, 0)) == (255, 255, 255)
    assert image.getpixel((48, 48)) == (0, 0, 0)
    assert image.info["dpi"][0] == pytest.approx(300, abs=1)
    assert response.headers["content-disposition"] == 'attachment; filename="QR_19-A01.png"'
    with pytest.raises(HTTPException):
        asyncio.run(view.export_stack_qr(stackCode="19/A02", user={"role": "Administrator"}))
    with pytest.raises(HTTPException):
        asyncio.run(view.export_stack_qr(stackCode="19/A01", user={"role": "Operator"}))


def test_qr_labels_include_empty_configured_stacks_and_scope(monkeypatch):
    monkeypatch.setenv("STACK_VIEW_ENABLED", "true")
    async def codes():
        return {f"19/{zone}{i:02d}" for zone in "ABC" for i in range(1, 5)} | {"20/A01"} | {f"MP1/{zone}{i:02d}" for zone in "AB" for i in range(1, 9)}
    monkeypatch.setattr(view, "valid_stack_codes", codes)
    selected, label = asyncio.run(view.label_codes({"role": "Administrator"}, "19"))
    assert len(selected) == 12 and selected[0] == "19/A01" and selected[-1] == "19/C04"
    assert label == "GBB 19"
    response = asyncio.run(view.export_qr_labels(group="MP1", user={"role": "Administrator"}))
    assert response.body.startswith(b"%PDF")
    assert b"/Count 2" in response.body
    assert response.headers["content-disposition"] == 'attachment; filename="Stiker_QR_MP1.pdf"'
    bazar, _ = asyncio.run(view.label_codes({"role": "Operator"}, "BAZAR"))
    assert len(bazar) == 4 and all(code.endswith("-BAZAR") for code in bazar)
    with pytest.raises(HTTPException):
        asyncio.run(view.label_codes({"role": "Operator"}, "ECOM"))
    with pytest.raises(HTTPException):
        asyncio.run(view.label_codes({"role": "Operator"}, "19"))
    with pytest.raises(HTTPException):
        asyncio.run(view.label_codes({"role": "Administrator"}, "99"))
    monkeypatch.setenv("STACK_VIEW_ENABLED", "false")
    with pytest.raises(HTTPException):
        asyncio.run(view.export_qr_labels(group="MP1", user={"role": "Administrator"}))


def test_qr_download_routes_registered():
    for path in ("/api/export/stack-qr.png", "/api/export/stack-qr-labels.pdf"):
        assert any(route.path == path and route.methods == {"GET"} for route in app.routes)
