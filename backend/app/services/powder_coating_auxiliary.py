"""Deterministic Powder Coating Area auxiliary demand pipeline.

Implements the verified formulas from KNL's "Plan" and "Powder coating area" sheets
using exact Decimal arithmetic and full source provenance.
"""
from copy import deepcopy
from dataclasses import asdict, dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
import hashlib
import io
from pathlib import Path
from typing import Any, Optional, Union
from uuid import UUID, uuid4

import openpyxl
from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.models.audit import AuditLog
from app.models.inventory_masters import Consumable
from app.models.requirement_requests import RequirementRequest, RequirementRequestBatch
from app.models.stock_statements import StockParameterBatch
from app.services.requirement_requests import normalize_unit
from app.services.stock_management_service import normalize_item_id_key

SOURCE_TYPE = "AUXILIARY"
SOURCE_CODE = "POWDER_COATING"
DEFAULT_SHEET_NAME = "Powder coating area"

LPG_ITEM_CODE = "ABA100009QC"

PT_CHEMICAL_ITEMS: tuple[str, ...] = (
    "AFA000003QC",
    "AFA000005QC",
    "AFA000006QC",
    "AFC000053QC",
    "AFC000054QC",
    "AFC000055QC",
    "AFC000056QC",
    "AFD000002QC",
)

TOTAL_AREA_ROUNDUP_ITEMS: tuple[str, ...] = (LPG_ITEM_CODE,) + PT_CHEMICAL_ITEMS

POWDER_ITEMS: tuple[str, ...] = (
    "GAA000061QC",
    "AFE000001QC",
    "AFE000002QC",
    "AFE000053QC",
)

PAINT_ITEMS: tuple[str, ...] = (
    "GAA000013QC",
    "GAA000015QC",
    "GAA000309QC",
)

ITEM_AREA_ROUND_ITEMS: tuple[str, ...] = POWDER_ITEMS + PAINT_ITEMS

# Thinner code -> (paired paint code, roundup_integer)
THINNER_PAIRINGS: dict[str, tuple[str, bool]] = {
    "GAA000016QC": ("GAA000015QC", False),  # Exact paint_req / 4 (1.0000)
    "GAQ000121QC": ("GAA000309QC", True),   # ROUNDUP(paint_req / 4, 0) (161)
    "GAQ000123QC": ("GAA000013QC", False),  # Exact paint_req / 4 (1.2500)
}

TOUCH_UP_SPRAY_ITEM = "GAQ000019QC"
TOUCH_UP_SPRAY_POWDER_CODES: tuple[str, ...] = (
    "GAA000061QC",
    "AFE000001QC",
    "AFE000002QC",
)

ALL_POWDER_COATING_ITEMS: tuple[str, ...] = (
    TOTAL_AREA_ROUNDUP_ITEMS
    + ITEM_AREA_ROUND_ITEMS
    + tuple(THINNER_PAIRINGS.keys())
    + (TOUCH_UP_SPRAY_ITEM,)
)

Q4 = Decimal("0.0001")


def _q4(value: Decimal) -> Decimal:
    return value.quantize(Q4, rounding=ROUND_HALF_UP)


def _round_half_up_int(value: Decimal) -> Decimal:
    return value.quantize(Decimal("1"), rounding=ROUND_HALF_UP).quantize(Q4)


def _roundup_int(value: Decimal) -> Decimal:
    return value.to_integral_value(rounding=ROUND_CEILING).quantize(Q4)


@dataclass(frozen=True)
class PowderCoatingCalcResult:
    item_code: str
    group: str
    formula: str
    rounding_policy: str
    source_area: str
    divisor: Optional[str]
    paired_item_code: Optional[str]
    raw_value: str
    required_qty: Decimal

    def to_provenance_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["required_qty"] = str(self.required_qty)
        return data


def parse_powder_coating_area_workbook(
    source: Union[bytes, Path, str],
    *,
    sheet_name: str = DEFAULT_SHEET_NAME,
) -> dict[str, Any]:
    """Read 'Powder coating area' sheet dynamically using exact Decimal sums.

    Reads rows starting at row 4:
      - Col D (index 3): Gas / Total Coated Area item ID (e.g. ABA100009QC)
      - Col E (index 4): Powder / Paint consumable item ID
      - Col M (index 12): Total Sq.ft R0
    Stops aggregating summary rows that have empty Col D and Col E.
    """
    if isinstance(source, (bytes, bytearray)):
        file_bytes = bytes(source)
        wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True, read_only=True)
        file_hash = hashlib.sha256(file_bytes).hexdigest()
    else:
        path = Path(source)
        file_bytes = path.read_bytes()
        wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True, read_only=True)
        file_hash = hashlib.sha256(file_bytes).hexdigest()

    try:
        matched_sheet = next(
            (name for name in wb.sheetnames if name.strip().lower() == sheet_name.strip().lower()),
            None,
        )
        if not matched_sheet:
            raise ValueError(f"Sheet '{sheet_name}' not found in workbook.")

        ws = wb[matched_sheet]
        total_by_gas_item: dict[str, Decimal] = {}
        area_by_item: dict[str, Decimal] = {}
        row_count = 0

        for row in ws.iter_rows(min_row=4, max_col=13, values_only=True):
            if len(row) <= 12:
                continue
            d_raw = row[3]
            e_raw = row[4]
            m_raw = row[12]

            d_code = normalize_item_id_key(str(d_raw)) if d_raw is not None and str(d_raw).strip() else ""
            e_code = normalize_item_id_key(str(e_raw)) if e_raw is not None and str(e_raw).strip() else ""

            if not d_code and not e_code:
                continue
            if m_raw is None or isinstance(m_raw, bool) or not isinstance(m_raw, (int, float, Decimal)):
                continue

            area_val = Decimal(str(m_raw))
            row_count += 1
            if d_code:
                total_by_gas_item[d_code] = total_by_gas_item.get(d_code, Decimal("0")) + area_val
            if e_code:
                area_by_item[e_code] = area_by_item.get(e_code, Decimal("0")) + area_val

        total_area = total_by_gas_item.get(LPG_ITEM_CODE, Decimal("0"))
        return {
            "sheet_name": matched_sheet,
            "file_hash": file_hash,
            "row_count": row_count,
            "total_area": _q4(total_area),
            "area_by_item": {k: _q4(v) for k, v in area_by_item.items()},
        }
    finally:
        wb.close()


def calculate_powder_coating_requirements(
    *,
    total_area: Decimal,
    area_by_item: dict[str, Decimal],
    output_per_unit_by_item: dict[str, Decimal],
) -> dict[str, PowderCoatingCalcResult]:
    """Compute exact deterministic requirements for all 20 Powder Coating items."""
    norm_area_by_item = {normalize_item_id_key(k): Decimal(str(v)) for k, v in area_by_item.items()}
    norm_opu_by_item = {normalize_item_id_key(k): Decimal(str(v)) for k, v in output_per_unit_by_item.items() if v is not None}
    total_area_dec = Decimal(str(total_area))

    def _require_opu(code: str) -> Decimal:
        opu = norm_opu_by_item.get(code)
        if opu is None or opu <= Decimal("0"):
            raise ValueError(f"Missing or non-positive output_per_unit for {code}")
        return opu

    results: dict[str, PowderCoatingCalcResult] = {}

    # 1. LPG + 8 PT Chemicals: ROUNDUP(Total_Area / output_per_unit, 0)
    for code in TOTAL_AREA_ROUNDUP_ITEMS:
        opu = _require_opu(code)
        raw = total_area_dec / opu
        req = _roundup_int(raw)
        results[code] = PowderCoatingCalcResult(
            item_code=code,
            group="LPG" if code == LPG_ITEM_CODE else "PT_CHEMICAL",
            formula=f"ROUNDUP(Total_Area / {opu}, 0)",
            rounding_policy="ROUNDUP_INTEGER",
            source_area=str(_q4(total_area_dec)),
            divisor=str(_q4(opu)),
            paired_item_code=None,
            raw_value=str(_q4(raw)),
            required_qty=req,
        )

    # 2. 4 Powders + 3 Paints: ROUND(Area_By_Item / output_per_unit, 0)
    for code in ITEM_AREA_ROUND_ITEMS:
        opu = _require_opu(code)
        item_area = norm_area_by_item.get(code, Decimal("0"))
        raw = item_area / opu
        req = _round_half_up_int(raw)
        results[code] = PowderCoatingCalcResult(
            item_code=code,
            group="POWDER" if code in POWDER_ITEMS else "PAINT",
            formula=f"ROUND(Area({code}) / {opu}, 0)",
            rounding_policy="ROUND_HALF_UP_INTEGER",
            source_area=str(_q4(item_area)),
            divisor=str(_q4(opu)),
            paired_item_code=None,
            raw_value=str(_q4(raw)),
            required_qty=req,
        )

    # 3. 3 Thinners: 25% (1/4) of paired paint requirement
    for code, (paint_code, roundup) in THINNER_PAIRINGS.items():
        paint_req = results[paint_code].required_qty
        raw = paint_req / Decimal("4")
        if roundup:
            req = _roundup_int(raw)
            formula = f"ROUNDUP(Req({paint_code}) / 4, 0)"
            rounding_policy = "ROUNDUP_INTEGER"
        else:
            req = _q4(raw)
            formula = f"Req({paint_code}) / 4"
            rounding_policy = "EXACT_DECIMAL_4"
        results[code] = PowderCoatingCalcResult(
            item_code=code,
            group="THINNER",
            formula=formula,
            rounding_policy=rounding_policy,
            source_area=str(paint_req),
            divisor="4.0000",
            paired_item_code=paint_code,
            raw_value=str(_q4(raw)),
            required_qty=req,
        )

    # 4. PC Touch-up Spray: ROUNDUP((Area(GAA000061QC) + Area(AFE000001QC) + Area(AFE000002QC)) / output_per_unit, 0)
    spray_opu = _require_opu(TOUCH_UP_SPRAY_ITEM)
    spray_area = sum((norm_area_by_item.get(c, Decimal("0")) for c in TOUCH_UP_SPRAY_POWDER_CODES), Decimal("0"))
    spray_raw = spray_area / spray_opu
    spray_req = _roundup_int(spray_raw)
    results[TOUCH_UP_SPRAY_ITEM] = PowderCoatingCalcResult(
        item_code=TOUCH_UP_SPRAY_ITEM,
        group="PC_TOUCH_UP_SPRAY",
        formula=f"ROUNDUP(({' + '.join(TOUCH_UP_SPRAY_POWDER_CODES)}) / {spray_opu}, 0)",
        rounding_policy="ROUNDUP_INTEGER",
        source_area=str(_q4(spray_area)),
        divisor=str(_q4(spray_opu)),
        paired_item_code="+".join(TOUCH_UP_SPRAY_POWDER_CODES),
        raw_value=str(_q4(spray_raw)),
        required_qty=spray_req,
    )

    return results


def sync_powder_coating_auxiliary_requests(
    session: Session,
    *,
    month: int,
    year: int,
    total_area: Decimal,
    area_by_item: dict[str, Decimal],
    source_filename: str,
    file_hash: str,
    uploaded_by: Optional[UUID] = None,
    sheet_name: str = DEFAULT_SHEET_NAME,
    source_row_count: int = 0,
    reason: str = "P1-A Powder Coating Area auxiliary integration vs Plan for Oct - KNL.xlsx",
) -> dict[str, Any]:
    """Persist Powder Coating Area auxiliary requirements idempotently inside caller's transaction.

    - Supersedes any existing ACTIVE batch for (month, year, AUXILIARY, POWDER_COATING).
    - Inserts 20 deterministic RequirementRequest rows (no doubling).
    - Locks demand_source_policy_by_item[code] = 'AUXILIARY_ONLY' in the active StockParameterBatch.summary.
    - Stores complete formula/area provenance in batch.validation_summary and StockParameterBatch.summary.
    - Writes AuditLog entries (caller commits transaction).
    """
    consumables_by_code = {
        normalize_item_id_key(c.code): c
        for c in session.scalars(select(Consumable).where(Consumable.is_active == True)).all()
    }
    missing_codes = [c for c in ALL_POWDER_COATING_ITEMS if normalize_item_id_key(c) not in consumables_by_code]
    if missing_codes:
        raise ValueError(f"Missing active consumable masters for Powder Coating items: {', '.join(missing_codes)}")

    opu_by_item = {
        code: consumables_by_code[normalize_item_id_key(code)].output_per_unit
        for code in ALL_POWDER_COATING_ITEMS
    }
    calc_results = calculate_powder_coating_requirements(
        total_area=total_area,
        area_by_item=area_by_item,
        output_per_unit_by_item=opu_by_item,
    )

    # Supersede existing active POWDER_COATING batch for this period (never double!)
    existing_batches = list(session.scalars(
        select(RequirementRequestBatch).where(
            RequirementRequestBatch.planning_month == month,
            RequirementRequestBatch.planning_year == year,
            RequirementRequestBatch.source_type == SOURCE_TYPE,
            RequirementRequestBatch.source_code == SOURCE_CODE,
            RequirementRequestBatch.status == "ACTIVE",
        )
    ).all())
    for old_batch in existing_batches:
        old_batch.status = "SUPERSEDED"
        for old_req in old_batch.requests:
            old_req.status = "SUPERSEDED"
        session.add(AuditLog(
            user_id=uploaded_by,
            action="UPDATE",
            entity_type="requirement_request_batch",
            entity_id=old_batch.id,
            old_values={"status": "ACTIVE"},
            new_values={"status": "SUPERSEDED"},
            reason=reason,
        ))

    provenance = {
        "source_filename": source_filename,
        "sheet_name": sheet_name,
        "file_hash": file_hash,
        "source_row_count": source_row_count,
        "total_area": str(_q4(Decimal(str(total_area)))),
        "area_by_item": {normalize_item_id_key(k): str(_q4(Decimal(str(v)))) for k, v in area_by_item.items()},
        "items": {code: res.to_provenance_dict() for code, res in calc_results.items()},
    }

    batch = RequirementRequestBatch(
        id=uuid4(),
        planning_month=month,
        planning_year=year,
        source_type=SOURCE_TYPE,
        source_code=SOURCE_CODE,
        source_filename=source_filename,
        sheet_name=sheet_name,
        file_hash=file_hash,
        status="ACTIVE",
        row_count=len(calc_results),
        valid_row_count=len(calc_results),
        error_row_count=0,
        validation_summary=provenance,
        uploaded_by=uploaded_by,
    )
    session.add(batch)
    session.flush()

    for code, res in calc_results.items():
        consumable = consumables_by_code[normalize_item_id_key(code)]
        unit_label = normalize_unit(consumable.purchasing_unit) or "NOS"
        session.add(RequirementRequest(
            id=uuid4(),
            planning_month=month,
            planning_year=year,
            source_type=SOURCE_TYPE,
            source_code=SOURCE_CODE,
            consumable_id=consumable.id,
            quantity=res.required_qty,
            unit=unit_label,
            import_batch_id=batch.id,
            status="ACTIVE",
            created_by=uploaded_by,
        ))

    session.add(AuditLog(
        user_id=uploaded_by,
        action="CREATE",
        entity_type="requirement_request_batch",
        entity_id=batch.id,
        old_values=None,
        new_values={
            "planning_month": month,
            "planning_year": year,
            "source_type": SOURCE_TYPE,
            "source_code": SOURCE_CODE,
            "item_count": len(calc_results),
            "total_area": provenance["total_area"],
            "file_hash": file_hash,
        },
        reason=reason,
    ))

    # Lock demand_source_policy = AUXILIARY_ONLY on active StockParameterBatch.summary
    param_batches = list(session.scalars(
        select(StockParameterBatch).where(
            StockParameterBatch.month == month,
            StockParameterBatch.year == year,
            StockParameterBatch.status == "active",
        )
    ).all())
    if len(param_batches) == 1:
        p_batch = param_batches[0]
        old_policies = deepcopy((p_batch.summary or {}).get("demand_source_policy_by_item"))
        old_has_prov = "powder_coating_area_provenance" in (p_batch.summary or {})
        new_summary = deepcopy(p_batch.summary or {})
        policies = dict(new_summary.get("demand_source_policy_by_item") or {})
        for code in ALL_POWDER_COATING_ITEMS:
            policies[code] = "AUXILIARY_ONLY"
        new_summary["demand_source_policy_by_item"] = policies
        new_summary["powder_coating_area_provenance"] = provenance
        p_batch.summary = new_summary
        flag_modified(p_batch, "summary")
        session.add(AuditLog(
            user_id=uploaded_by,
            action="UPDATE",
            entity_type="stock_parameter_batch",
            entity_id=p_batch.id,
            old_values={
                "demand_source_policy_by_item": old_policies,
                "had_powder_coating_area_provenance": old_has_prov,
            },
            new_values={
                "demand_source_policy_by_item": policies,
                "powder_coating_area_total_area": provenance["total_area"],
                "powder_coating_area_item_count": len(calc_results),
            },
            reason=reason,
        ))

    session.flush()
    return {
        "batch_id": str(batch.id),
        "superseded_batches": len(existing_batches),
        "items": {code: str(res.required_qty) for code, res in calc_results.items()},
        "provenance": provenance,
    }
