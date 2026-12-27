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
