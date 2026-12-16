"""Audited positive correction of an already-completed clean MOVE_IN vehicle.
Never creates another vehicle or changes TM commitment; stock delta goes to a confirmed current stack.
"""
import re
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from backend.server import db, get_current_user, canonical_role, ROLE_SUPERADMIN, new_id, now_iso, normalize_channel
from backend.inventory_flow import _validate_pack_qty, _po_status
from backend.stack_allocations import valid_stack_codes
from backend.operational_guards import operation_guard, lock_keys, product_lock_keys
from backend.correction_receipts import normal_receipt_query

router = APIRouter(prefix="/api")
EPS = 1e-7

async def require_superadmin(user: dict = Depends(get_current_user)):
    if canonical_role(user.get("role")) != ROLE_SUPERADMIN:
        raise HTTPException(403, "Khusus Superadmin.")
    return user

class CorrectionIn(BaseModel):
    expectedQty: float = Field(gt=0, allow_inf_nan=False)
    newQty: float = Field(gt=0, allow_inf_nan=False)
    stackCode: str = Field(min_length=3, max_length=30)
    reason: str = Field(default="", max_length=500)
    expectedStock: float | None = Field(default=None, allow_inf_nan=False)
    expectedReceived: float | None = Field(default=None, allow_inf_nan=False)
    expectedStackQty: float | None = Field(default=None, allow_inf_nan=False)
    acknowledge: bool = False

def n(v):
    return float(v or 0)

def same(a,b):
    return abs(n(a)-n(b)) <= EPS

def quantity_plan(old, new, received, ordered):
    delta = new-old
    if delta <= EPS:
        raise HTTPException(400, "Fitur ini khusus penambahan akibat salah input; kuantitas baru harus lebih besar.")
    after = received+delta
    return {"oldQty":old,"newQty":new,"delta":delta,"orderedQty":ordered,"receivedBefore":received,
            "receivedAfter":after,"excessBefore":max(0,received-ordered),"excessAfter":max(0,after-ordered)}

def eligible_query():
    return {"status":"Selesai","sourceType":"MOVE_IN","reversedAt":{"$in":[None,""]},"tm_correction_in_id":{"$exists":False}}

@router.get("/tm-correction-in/vehicles")
async def list_vehicles(q: str = Query("", max_length=100), user: dict = Depends(require_superadmin)):
    q=q.strip()
    if len(q)<3:
        return []
    pattern={"$regex":re.escape(q),"$options":"i"}
    plots=await db.move_in_plottings.find({"documentAllocations.documentNo":pattern},{"_id":0,"id":1}).limit(100).to_list(100)
    match={**eligible_query(),"$or":[{"polisi":pattern},{"loadNo":pattern},{"poNo":pattern},{"party":pattern},{"moveInPlottingId":{"$in":[x["id"] for x in plots]}}]}
    loads=await db.inbound_loads.find(match,{"_id":0,"id":1,"loadNo":1,"poNo":1,"party":1,"polisi":1,"driver":1,"completedAt":1,"actualItems":1,"moveInPlottingId":1}).sort("completedAt",-1).limit(40).to_list(40)
    return loads

async def plan(load_id, body, session=None):
    opts={"session":session} if session is not None else {}
    load=await db.inbound_loads.find_one({"id":load_id},{"_id":0},**opts)
    if not load:
        raise HTTPException(404,"Kendaraan tidak ditemukan.")
    if load.get("status")!="Selesai" or load.get("sourceType")!="MOVE_IN" or load.get("reversedAt") or load.get("tm_correction_in_id"):
        raise HTTPException(409,"Kendaraan bukan penerimaan reproses aktif yang selesai, atau sudah dikoreksi.")
    if len(load.get("items") or [])!=1 or len(load.get("actualItems") or [])!=1 or load.get("shortageClaims") or load.get("weighingForm"):
        raise HTTPException(400,"Koreksi ini khusus satu SKU baik tanpa klaim atau penimbangan.")
    actual=dict(load["actualItems"][0]); planned=dict(load["items"][0])
    pid=actual.get("productId")
    old=n(actual.get("goodQty"))
    if not same(old,body.expectedQty):
        raise HTTPException(409,"Kuantitas kendaraan berubah; cari ulang kendaraan.")
    if not pid or planned.get("productId")!=pid or not all(same(actual.get(k),old) for k in ("plannedQty","goodQty","intactGoodQty","actualQty","documentActualQty","physicalActualQty","normalQty")) or not same(planned.get("qty"),old):
        raise HTTPException(400,"Koreksi ini khusus kendaraan yang semula tercatat sesuai, bukan koreksi selisih aktual/kemasan.")
    if any(n(actual.get(k))>EPS for k in ("damagedQty","damagedPackageCount","shortBagCount","shortageClaimWeightKg","overtimeQty")) or abs(n(actual.get("varianceQty")))>EPS:
        raise HTTPException(400,"Kendaraan memiliki rusak, klaim, lembur atau variance; perlu koreksi khusus.")
    if any(abs(n((load.get("unloadingCost") or {}).get(k)))>EPS for k in ("labor","daily","warehouse","total","chargeable")):
        raise HTTPException(400,"Kendaraan memiliki biaya bongkar; perlu koreksi biaya khusus.")
    po=await db.purchase_orders.find_one({"id":load.get("poId")},{"_id":0},**opts)
    plot=await db.move_in_plottings.find_one({"id":load.get("moveInPlottingId"),"poId":load.get("poId")},{"_id":0},**opts)
    if not po or not plot or po.get("sourceType")!="MOVE_IN" or len(po.get("items") or [])!=1 or len(plot.get("items") or [])!=1:
        raise HTTPException(400,"Plotting/PO sumber tidak didukung.")
    pi=dict(po["items"][0])
    if pi.get("productId")!=pid or plot["items"][0].get("productId")!=pid or n(pi.get("cancelledQty"))>EPS or "Dibatalkan" in po.get("status",""):
        raise HTTPException(400,"Dokumen sumber dibatalkan atau SKU berbeda.")
    tm=[x for x in plot.get("documentAllocations",[]) if x.get("documentType")=="TM" and x.get("productId")==pid]
    if len(tm)!=1 or not same(tm[0].get("qty"),plot["items"][0].get("qty")):
        raise HTTPException(400,"Harus ada satu TM induk dengan kuantitas terverifikasi pada plotting.")
    # PO qty can previously have been raised by real overdelivery. Never rewrite the TM allocation.
    ordered=n(tm[0]["qty"])
    if n(pi.get("qty"))+EPS<ordered:
        raise HTTPException(400,"Kuantitas PO lebih kecil dari TM.")
    if await db.inbound_loads.find_one({"poId":po["id"],"status":{"$in":["Menunggu Bongkar","Sedang Bongkar"]}},{"_id":1},**opts):
        raise HTTPException(409,"Masih ada kendaraan aktif pada plotting ini.")
    rows=await db.transactions.find({**normal_receipt_query(load.get("operationId")),"product_id":pid},{"_id":0},**opts).to_list(2) if load.get("operationId") else []
    if len(rows)!=1:
        raise HTTPException(400,"Transaksi penerimaan asli tidak unik.")
    row=rows[0]
    if row.get("voided") or row.get("tm_correction_in_id") or row.get("tm_correction_out_id") or row.get("quantity_correction_history") or row.get("po_id")!=po["id"] or not all(same(row.get(k),old) for k in ("change","good_change","po_received_qty")) or n(row.get("damaged_change"))>EPS:
        raise HTTPException(409,"Transaksi asli berubah atau sudah memiliki koreksi.")
    if await db.supplier_returns.find_one({"source_damage_operation_id":load["operationId"]},{"_id":1},**opts):
        raise HTTPException(400,"Penerimaan telah memiliki retur pemasok.")
    product=await db.products.find_one({"id":pid},{"_id":0},**opts)
    if not product:
        raise HTTPException(404,"Master produk tidak ditemukan.")
    _validate_pack_qty(product,body.newQty)
    channel=normalize_channel(row.get("channel"),normalize_channel(product.get("channel")))
    channel_stock=(product.get("channelStock") or {}).get(channel)
    if not channel_stock or channel_stock.get("stock") is None:
        raise HTTPException(400,"Saldo saluran tidak tersedia.")
    if not same(sum(n(x.get("stock")) for x in (product.get("channelStock") or {}).values()),product.get("stock")):
        raise HTTPException(409,"Saldo saluran tidak konsisten.")
    stack=body.stackCode.strip().upper()
    if stack not in await valid_stack_codes():
        raise HTTPException(400,"Pilih tumpukan fisik tujuan yang valid.")
    allocations=await db.stack_allocations.find({"productId":pid},{"_id":0},**opts).to_list(10001)
    if len(allocations)>=10001 or sum(n(x.get("primaryQty")) for x in allocations)>n(product["stock"])+EPS:
        raise HTTPException(409,"Alokasi stok melebihi saldo atau tidak dapat diverifikasi.")
    targets=[x for x in allocations if x.get("stackCode")==stack]
    if len(targets)>1:
        raise HTTPException(409,"Alokasi tumpukan ganda.")
    target=targets[0] if targets else None
    per=n(product.get("secondaryQty"))
    if per<=0 or not product.get("secondary") or (target and not same(target.get("secondaryQty"),per)):
        raise HTTPException(400,"Kemasan sekunder tidak konsisten.")
    result=quantity_plan(old,body.newQty,n(pi["receivedQty"]),ordered)
    # Verify the whole plotting's existing completed quantity before modifying it.
    completed=await db.inbound_loads.find({"poId":po["id"],"status":"Selesai","reversedAt":{"$in":[None,""]}},{"_id":0,"actualItems":1},**opts).to_list(10001)
    qty_sum=sum(n(i.get("documentActualQty",i.get("actualQty"))) for l in completed for i in l.get("actualItems",[]) if i.get("productId")==pid)
    if len(completed)>=10001 or not same(qty_sum,pi["receivedQty"]):
        raise HTTPException(409,"Realisasi kendaraan tidak sama dengan PO; rekonsiliasi dahulu.")
    # The corrected vehicle was under-recorded, not a new overdelivery. Keep existing
    # vehicle-specific variances unchanged, and require the new excess to be explained by them.
    positive=sum(max(0,n(i.get("varianceQty"))) for l in completed for i in l.get("actualItems",[]) if i.get("productId")==pid)
    if result["excessAfter"]>positive+EPS:
        raise HTTPException(400,"Kuantitas koreksi akan menimbulkan kelebihan baru yang belum didukung rincian kendaraan.")
    if await db.tm_correction_in.find_one({"_id":load_id},{"_id":1},**opts):
        raise HTTPException(409,"Kendaraan sudah memiliki TM Koreksi Masuk.")
    result.update({"loadId":load_id,"loadNo":load.get("loadNo"),"poNo":po["no"],"sourceRef":tm[0]["documentNo"],"plate":load.get("polisi"),
        "party":load.get("party"),"sku":product.get("sku"),"product":product.get("name"),"unit":product.get("unit"),"weight":n(product.get("weight")),
        "stockBefore":n(product["stock"]),"stockAfter":n(product["stock"])+result["delta"],"stackCode":stack,
        "stackBefore":n((target or {}).get("primaryQty")),"stackAfter":n((target or {}).get("primaryQty"))+result["delta"],
        "sourceStack":row.get("stackCode"),"actualDate":row.get("time"),"channel":channel,"vehicleCount":len(completed),
        "existingVehicleExcess":positive,"lotReconciliationPending":True,"allowed":True})
    return result,load,actual,planned,po,pi,plot,row,product,target

@router.post("/tm-correction-in/{load_id}/preview")
async def preview(load_id: str, body: CorrectionIn, user: dict = Depends(require_superadmin)):
    return (await plan(load_id,body))[0]

@router.post("/tm-correction-in/{load_id}")
async def apply(load_id: str, body: CorrectionIn, user: dict = Depends(require_superadmin)):
    if len(body.reason.strip())<3 or not body.acknowledge or any(v is None for v in (body.expectedStock,body.expectedReceived,body.expectedStackQty)):
        raise HTTPException(400,"Isi alasan, simulasi dan konfirmasi penempatan serta lot.")
    preliminary=await db.inbound_loads.find_one({"id":load_id},{"_id":0})
    if not preliminary:
        raise HTTPException(404,"Kendaraan tidak ditemukan.")
    keys=lock_keys([f"inbound-load:{load_id}",f"po:{preliminary.get('poId','')}",f"receipt-correction:{preliminary.get('operationId','')}"],product_lock_keys([i.get("productId") for i in preliminary.get("items",[])]))
    async with operation_guard(keys):
        async with await db.client.start_session() as session:
            async with session.start_transaction():
                result,load,actual,planned,po,pi,plot,row,product,target=await plan(load_id,body,session)
                if not all(same(a,b) for a,b in [(result["stockBefore"],body.expectedStock),(result["receivedBefore"],body.expectedReceived),(result["stackBefore"],body.expectedStackQty)]):
                    raise HTTPException(409,"Saldo berubah; ulangi simulasi.")
                opts={"session":session}; now=now_iso(); cid=new_id(); txid=new_id(); actor=user.get("name","")
                delta=result["delta"]; new=result["newQty"]; pid=product["id"]; stack=result["stackCode"]; channel=result["channel"]
                number=f"TM-KOREKSI-IN/{result['sourceRef'].removeprefix('TM/')}/{load['loadNo']}"
                event={"id":cid,"documentNo":number,"time":now,"by":actor,"reason":body.reason.strip(),"beforeQty":result["oldQty"],"afterQty":new,"delta":delta,"stackCode":stack}
                await db.products.update_one({"id":pid},{"$inc":{"stock":delta,f"channelStock.{channel}.stock":delta}},**opts)
                per=n(product["secondaryQty"]); after=result["stackAfter"]
                patch={"primaryQty":after,"secondaryCount":int(after//per),"primaryRemainder":after%per,"length":0,"width":0,"height":0,
                       "arrangements":[],"extraSecondary":0,"extraPrimary":0,"arrangementAdjusted":True,"updatedAt":now}
                if target:
                    await db.stack_allocations.update_one({"id":target["id"]},{"$set":patch},**opts)
                    allocation={**target,**patch}
                else:
                    allocation={"id":new_id(),"productId":pid,"sku":product["sku"],"productName":product["name"],"unit":product["unit"],"weight":result["weight"],
                        "measureUnit":product.get("measureUnit","kg"),"secondary":product["secondary"],"secondaryQty":per,"stackCode":stack,
                        "warehouse":stack.split("/")[0],"zone":re.sub(r"\d","",stack.split("/")[1]),"createdAt":now,"note":body.reason.strip(),**patch}
                    await db.stack_allocations.insert_one(dict(allocation),**opts)
                await db.stack_history.insert_one({"id":new_id(),"time":now,"action":"TM_KOREKSI_IN","operator":actor,"stackCode":stack,"allocation":allocation,"correction":event},**opts)
                # Original receipt remains 100% unchanged except for a correction link.
                # A separate delta entry keeps its physical source and current allocation distinguishable.
                await db.transactions.update_one({"id":row["id"]},{"$set":{"tm_correction_in_id":cid,"tm_correction_in_no":number}},**opts)
                await db.transactions.insert_one({"id":txid,"operation_id":cid,"parent_operation_id":load["operationId"],"correction_for_operation":load["operationId"],
                    "time":row["time"],"recorded_at":now,"operational_date":row.get("operational_date",row["time"][:10]),"ref":number,
                    "parent_document":result["sourceRef"],"source_document":result["sourceRef"],"po_id":po["id"],"po_no":po["no"],"load_id":load_id,
                    "type":"MASUK","document_type":"TM_KOREKSI_IN","kondisi":"BAIK","product_id":pid,"product":product["name"],"sku":product["sku"],
                    "change":delta,"good_change":delta,"damaged_change":0,"po_received_qty":delta,"unit":product["unit"],"weight":result["weight"],
                    "total_weight":delta*result["weight"],"secondary":product["secondary"],"secondaryQty":per,"channel":channel,
                    "penerima":load.get("party"),"polisi":load.get("polisi"),"pengambil":load.get("driver"),"operator":actor,"keterangan":body.reason.strip(),
                    "stackCode":stack,"receipt_location":stack,"location_type":"STACK","historical_correction":True,"lot_reconciliation_pending":True,
                    "unloading_cost":{"labor":0,"daily":0,"warehouse":0,"total":0,"chargeable":0,"mode":"TIDAK_ADA"}},**opts)
                # No speculative batch/expiry attribution. The new balance remains untracked until verified.
                planned["qty"]=new
                for k in ("plannedQty","goodQty","intactGoodQty","physicalActualQty","documentActualQty","actualQty","normalQty"):
                    actual[k]=new
                actual["varianceQty"]=0; actual["varianceStatus"]="SESUAI"
                actual["historicalCorrectionQty"]=delta; actual["historicalCorrectionStack"]=stack
                await db.inbound_loads.update_one({"id":load_id},{"$set":{"items":[planned],"actualItems":[actual],"tm_correction_in_id":cid,"tm_correction_in_no":number},
                    "$push":{"history":{"time":now,"status":"Koreksi Kuantitas","by":actor,"note":body.reason.strip(),"correction":event}}},**opts)
                # Keep original TM and plotting ordered quantities; PO actual may exceed TM by existing legitimate excess.
                pi["receivedQty"]=result["receivedAfter"]
                pi["historicalCorrectionExcessQty"]=result["excessAfter"]
                await db.purchase_orders.update_one({"id":po["id"]},{"$set":{"items":[pi],"status":_po_status([pi]),"last_correction_at":now,"last_correction_by":actor},
                    "$push":{"receipt_quantity_correction_history":event}},**opts)
                await db.move_in_plottings.update_one({"id":plot["id"]},{"$set":{"updatedAt":now},"$push":{"receiptQuantityCorrections":event}},**opts)
                doc={"_id":load_id,"id":cid,"documentNo":number,"transactionId":txid,**result,"createdAt":now,"createdBy":actor,
                    "reason":body.reason.strip(),"before":{"load":load,"po":po,"transaction":row,"product":product,"allocation":target}}
                await db.tm_correction_in.insert_one(doc,**opts)
    return {k:v for k,v in doc.items() if k not in ("_id","before")}
