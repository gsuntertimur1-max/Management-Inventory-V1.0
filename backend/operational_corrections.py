from fastapi import APIRouter

from backend.correction_receipts import router as receipt_correction_router
from backend.correction_reversal import router as receipt_reversal_router
from backend.correction_outbound import router as outbound_correction_router

from backend.correction_quantity import router as quantity_correction_router

from backend.tm_correction_out import router as tm_correction_out_router

router = APIRouter()
router.include_router(receipt_correction_router)
router.include_router(receipt_reversal_router)
router.include_router(outbound_correction_router)

router.include_router(quantity_correction_router)

router.include_router(tm_correction_out_router)

from backend.tm_correction_in import router as tm_correction_in_router
router.include_router(tm_correction_in_router)
