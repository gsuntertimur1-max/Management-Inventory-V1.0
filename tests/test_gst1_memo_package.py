"""Run with python -m unittest discover -s tests -p test_gst1_memo_package.py."""
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from pydantic import ValidationError

from backend import outbound_flow as flow


class MemoPackageTest(IsolatedAsyncioTestCase):
    def setUp(self):
        self.data = dict(
            party="Test", documentType="MEMO", dispatchPurpose="PAKET_GST1",
            packageName="Pangan", packageCount=100,
            items=[dict(productId="rice", qty=100, stackCode="17/A01"),
                   dict(productId="oil", qty=200, stackCode="20/C04")],
        )
        balance = flow._balance_from_master(
            {"items": [dict(productId="rice", orderedQty=125), dict(productId="oil", orderedQty=200)]},
            {"rice": {"completedQty": 15, "reservedQty": 10}},
        )
        mock_balance = patch.object(flow, "_so_balance", AsyncMock(return_value=balance))
        mock_balance.start()
        self.addCleanup(mock_balance.stop)

    async def test_package(self):
        result = await flow._gst_package(flow.OutboundCreateInput(**self.data), ["MEMO/1"])
        self.assertEqual(result["gst_package"]["perPackage"], {"rice": 1, "oil": 2})

    async def test_reject_invalid(self):
        for override in (dict(packageCount=0), dict(packageCount=101), dict(documentType="SO"),
                         dict(consignmentDestination="Gudang Bazar"), dict(kondisi="RUSAK"),
                         dict(packageName=" "), dict(consignmentZone="18/A01")):
            with self.subTest(override=override), self.assertRaises((ValidationError, HTTPException)):
                await flow._gst_package(flow.OutboundCreateInput(**{**self.data, **override}), ["MEMO/1"])
        for change in (dict(qty=200), dict(productId="other"), dict(stackCode="21/B01"),
                       dict(stackCode="MP1/A01"), dict(stackCode="18/A01-BAZAR")):
            row = {**self.data["items"][0], **change}
            with self.subTest(change=change), self.assertRaises(HTTPException):
                await flow._gst_package(flow.OutboundCreateInput(**{**self.data, "items": [row]}), ["MEMO/1"])

    async def test_regular_bazar(self):
        body = flow.OutboundCreateInput(party="Test", documentType="MEMO", dispatchPurpose="BAZAR",
                                        consignmentDestination="Gudang Bazar", items=self.data["items"])
        self.assertEqual(await flow._gst_package(body, ["MEMO/1"]), {})

    async def test_new_memo_partial_load(self):
        ref = "MEMO/TEST/1"
        data = {**self.data, "items": [dict(productId="rice", qty=100, stackCode="17/A01", documentQty=6000)]}
        body = flow.OutboundCreateInput(**data)
        database = AsyncMock()
        database.outbound_documents.find_one.return_value = None
        database.outbound_loads.find_one.return_value = None
        flow._so_balance.return_value = {"exists": False, "items": []}
        with patch.object(flow, "db", database), patch.object(flow, "_so_usage", AsyncMock(return_value={})), \
                patch.object(flow, "ensure_document_not_retired", AsyncMock()):
            package = await flow._gst_package(body, [ref])
            self.assertEqual(package["gst_package"]["perPackage"], {"rice": 1})
            args = dict(refs=[ref], body_items=body.items, products={"rice": {"unit": "pack"}}, party="Test")
            docs, progress = await flow._prepare_so_documents(**args)
            self.assertEqual(progress[ref][0]["remainingAfter"], 5900)
            await flow._persist_so_documents(docs, "Test")
            saved = database.outbound_documents.replace_one.await_args.args[1]
            self.assertEqual((saved["documentType"], saved["documentNo"], saved["party"]), ("MEMO", ref, "Test"))
            self.assertEqual(saved["items"][0]["orderedQty"], 6000)
            for invalid_total in (0, 99):
                body.items[0].documentQty = invalid_total
                with self.assertRaises(HTTPException):
                    await flow._prepare_so_documents(**args)
            body.items[0].documentQty = 6000
            flow._so_usage.return_value = {"rice": {"completedQty": 5801, "reservedQty": 100}}
            with self.assertRaises(HTTPException):
                await flow._prepare_so_documents(**args)
