import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.environ.setdefault("MONGO_URL", "mongodb://127.0.0.1:27017")
os.environ.setdefault("DB_NAME", "management_inventory_test")
os.environ.setdefault("JWT_SECRET", "test-only-jwt-secret")

from backend.correction_quantity import check_delta

def test_simple_reduction():
    assert check_delta(100, 80, 150, 120, 100, 100, 100, channel_stock=150) == []

def test_consumed_lot_cannot_be_rewritten():
    errors = check_delta(32490, 3249, 210884, 183927, 14000, 32490, 18638, channel_stock=210884)
    assert any("Lot telah terpakai" in x for x in errors)
    assert any("tumpukan asal tidak cukup" in x for x in errors)

def test_reservation_protected():
    assert check_delta(100, 50, 100, 100, 100, 100, 100, reserved=75, stack_reserved=75)

def test_same_qty_rejected():
    assert check_delta(100, 100, 100, 100, 100, 100, 100)


def test_routes_require_superadmin():
    from backend.correction_quantity import router
    from backend.server import require_admin
    routes = [r for r in router.routes if "/quantity" in r.path]
    assert len(routes) == 2
    assert all(any(d.call is require_admin for d in r.dependant.dependencies) for r in routes)

def test_historical_auto_preserves_mapped_stock():
    from backend.correction_quantity import plan_reductions
    locations = [{"location":"UNMAPPED","qty":26957,"available":26957},{"location":"22/B04","qty":14000,"available":14000}]
    selected, errors = plan_reductions(29241, "auto", "22/B04", locations, [])
    assert selected == {"UNMAPPED":26957}
    assert errors and "2284" in errors[-1]

def test_historical_explicit_combination():
    from backend.correction_quantity import plan_reductions
    locations = [{"location":"UNMAPPED","qty":26957,"available":26957},{"location":"22/B04","qty":14000,"available":14000}]
    selected, errors = plan_reductions(29241, "manual", "22/B04", locations, [("UNMAPPED",26957),("22/B04",2284)])
    assert not errors
    assert selected == {"UNMAPPED":26957,"22/B04":2284}

def test_historical_reservation_and_unknown_location():
    from backend.correction_quantity import plan_reductions
    locations = [{"location":"UNMAPPED","qty":100,"available":50},{"location":"22/B04","qty":10,"available":5}]
    _, errors = plan_reductions(100, "manual", "22/B04", locations, [("UNMAPPED",70),("22/B04",20),("UNKNOWN",10)])
    assert len(errors) == 3
