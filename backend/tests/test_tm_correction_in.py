import os
import sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0,str(ROOT))
os.environ.setdefault("MONGO_URL","mongodb://localhost:27017")
os.environ.setdefault("DB_NAME","test")
os.environ.setdefault("JWT_SECRET","test-secret-for-receipt-correction")
import pytest
from fastapi import HTTPException
from backend.tm_correction_in import quantity_plan, require_superadmin, router
def test_actual_case():
    p=quantity_plan(1000,1516,9005,9516)
    assert p["delta"]==516 and p["receivedAfter"]==9521 and p["excessAfter"]==5
def test_reduction_refused():
    with pytest.raises(HTTPException):
        quantity_plan(1000,999,9005,9516)
def test_routes_require_superadmin():
    assert all(any(d.call is require_superadmin for d in r.dependant.dependencies) for r in router.routes)
