"""Deterministic Packing Items auxiliary demand pipeline.

Implements the verified formulas from KNL's "Plan" sheet and referenced
source sheets ("Prd. Order", "packing", "Packing list for Al parts",
"packing list for tafe ", "Label & ribbon printing list") using exact
Decimal arithmetic (ROUND_CEILING) and full cell-level provenance.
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
SOURCE_CODE = "PACKING"

Q4 = Decimal("0.0001")

PRD_ORDER_DRIVEN_ITEMS: tuple[str, ...] = (
    "CBB716118MH",
    "ADQ000149QC",
    "NBQ000066QC",
    "AFL000070QC",
    "CBB716119MH",
    "NBQ000065QC",
    "NBQ000096QC",
    "NBQ000097QC",
    "PBQ000001QC",
    "PEQ000179QC",
    "PEQ000103QC",
)

PACKING_SHEET_BAG_ITEMS: tuple[str, ...] = (
    "NBQ000046QC",
    "NBQ000147QC",
    "NBQ000043QC",
    "NBQ000038QC",
    "NBQ000040QC",
    "NBQ000042QC",
    "NBQ000039QC",
    "NBQ000041QC",
)

AL_PARTS_ITEMS: tuple[str, ...] = (
    "NBQ000003QC",
    "NBQ000014QC",
    "NBQ000011QC",
    "NBQ000020QC",
    "AFL000053QC",
)

TAFE_ITEMS: tuple[str, ...] = (
    "GAQ000078QC",
    "GAQ000159QC",
)

LABEL_RIBBON_ITEMS: tuple[str, ...] = (
    "PEQ000101QC",
    "PEQ000177QC",
)

FIXED_SCHEDULE_ITEMS: tuple[str, ...] = (
    "GAQ000079QC",
    "ABB100052QC",
)

ALL_PACKING_ITEMS: tuple[str, ...] = (
    PRD_ORDER_DRIVEN_ITEMS
    + PACKING_SHEET_BAG_ITEMS
    + AL_PARTS_ITEMS
    + TAFE_ITEMS
    + LABEL_RIBBON_ITEMS
    + FIXED_SCHEDULE_ITEMS
)

# Referenced part numbers summed from 'Prd. Order' Col B -> Col E
PRD_ORDER_PARTS: tuple[str, ...] = (
    "G4300280",
    "G4300270",
    "G4124100",
    "N5227100",
    "N6220190",
    "N6221610",
    "2816A02301",
    "1823A18101",
    "2316A40501",
)

# Direct cell references per sheet (row is 1-indexed, col is Excel letter)
PRD_ORDER_DIRECT_CELLS: dict[str, tuple[str, int]] = {
    "E55": ("E", 55),
    "E85": ("E", 85),
    "E86": ("E", 86),
    "E225": ("E", 225),
}

SHEET_CELL_SPECS: dict[str, dict[str, tuple[str, int]]] = {
    "packing": {
        "U23": ("U", 23),
        "U29": ("U", 29),
        "U60": ("U", 60),
        "U73": ("U", 73),
        "U77": ("U", 77),
        "U80": ("U", 80),
        "U112": ("U", 112),
        "U127": ("U", 127),
        "T193": ("T", 193),
    },
    "Packing list for Al parts": {
        "G26": ("G", 26),
        "G28": ("G", 28),
        "G65": ("G", 65),
        "G80": ("G", 80),
        "G83": ("G", 83),
        "G84": ("G", 84),
    },
    "packing list for tafe ": {
        "K121": ("K", 121),
        "L122": ("L", 122),
    },
    "Label & ribbon printing list": {
        "F79": ("F", 79),
    },
}

PLAN_FIXED_SCHEDULE_CELLS: dict[str, tuple[str, int]] = {
    "GAQ000079QC": ("AA", 649),
    "ABB100052QC": ("AA", 739),
}

# Verified (source_sheet, source_ref, multiplier_M, divisor_N) metadata for simple cell-driven items
SIMPLE_CELL_RULES: dict[str, tuple[str, str, str, Decimal, Decimal]] = {
    # (group, sheet_name, cell_ref, M, default_N)
    "NBQ000046QC": ("PACKING_BAGS", "packing", "U112", Decimal("1"), Decimal("162")),
    "NBQ000147QC": ("PACKING_BAGS", "packing", "U23", Decimal("1"), Decimal("123")),
    "NBQ000043QC": ("PACKING_BAGS", "packing", "U127", Decimal("1"), Decimal("79")),
    "NBQ000038QC": ("PACKING_BAGS", "packing", "U29", Decimal("1"), Decimal("48")),
    "NBQ000040QC": ("PACKING_BAGS", "packing", "U60", Decimal("1"), Decimal("49")),
    "NBQ000042QC": ("PACKING_BAGS", "packing", "U73", Decimal("1"), Decimal("33")),
    "NBQ000039QC": ("PACKING_BAGS", "packing", "U77", Decimal("1"), Decimal("20")),
    "NBQ000041QC": ("PACKING_BAGS", "packing", "U80", Decimal("1"), Decimal("20")),
    "NBQ000003QC": ("AL_PARTS", "Packing list for Al parts", "G83", Decimal("1"), Decimal("1")),
    "NBQ000014QC": ("AL_PARTS", "Packing list for Al parts", "G65", Decimal("1"), Decimal("1")),
    "NBQ000011QC": ("AL_PARTS", "Packing list for Al parts", "G80", Decimal("1"), Decimal("1")),
    "NBQ000020QC": ("AL_PARTS", "Packing list for Al parts", "G26", Decimal("1"), Decimal("1")),
    "AFL000053QC": ("AL_PARTS", "Packing list for Al parts", "G28", Decimal("1"), Decimal("1")),
    "GAQ000078QC": ("TAFE", "packing list for tafe ", "K121", Decimal("1"), Decimal("1")),
    "GAQ000159QC": ("TAFE", "packing list for tafe ", "L122", Decimal("2"), Decimal("600")),
    "PEQ000101QC": ("LABELS_RIBBONS", "Label & ribbon printing list", "F79", Decimal("1"), Decimal("1000")),
    "PEQ000177QC": ("LABELS_RIBBONS", "Label & ribbon printing list", "F79", Decimal("1"), Decimal("3000")),
    "GAQ000079QC": ("FIXED_SCHEDULE", "Plan", "AA649", Decimal("1"), Decimal("30")),
    "ABB100052QC": ("FIXED_SCHEDULE", "Plan", "AA739", Decimal("3"), Decimal("1")),
}


def _q4(value: Decimal) -> Decimal:
    return value.quantize(Q4, rounding=ROUND_HALF_UP)


def _roundup_int(value: Decimal) -> Decimal:
    if value <= Decimal("0"):
        return Decimal("0.0000")
    return value.to_integral_value(rounding=ROUND_CEILING).quantize(Q4)


def _to_decimal(val: Any) -> Decimal:
    if val is None or isinstance(val, bool):
        return Decimal("0")
    if isinstance(val, Decimal):
        return val
    return Decimal(str(val))


@dataclass(frozen=True)
class PackingCalcResult:
    item_code: str
    group: str
    source_sheet: str
    source_ref: str
    formula: str
    rounding_policy: str
    source_qty: str
    multiplier: str
    divisor: str
    raw_value: str
    required_qty: Decimal

    def to_provenance_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["required_qty"] = str(self.required_qty)
        return data


def _read_cell_map(ws: Any, cell_specs: dict[str, tuple[str, int]]) -> dict[str, Decimal]:
    max_row = max(r for _, r in cell_specs.values())
    max_col = max(openpyxl.utils.column_index_from_string(c) for c, _ in cell_specs.values())
    grid = list(ws.iter_rows(min_row=1, max_row=max_row, max_col=max_col, values_only=True))
    out: dict[str, Decimal] = {}
    for ref, (col_let, row_num) in cell_specs.items():
        ci = openpyxl.utils.column_index_from_string(col_let) - 1
        val = grid[row_num - 1][ci] if row_num - 1 < len(grid) and ci < len(grid[row_num - 1]) else None
        out[ref] = _to_decimal(val)
    return out


import re

_PRD_ORDER_CELL_REF_RE = re.compile(r"'Prd\.\s*Order'!\$?([A-Z]+)\$?(\d+)", re.IGNORECASE)


def _norm_plan_hdr(val: Any) -> str:
    if val is None:
        return ""
    return re.sub(r"[^a-z0-9]", "", str(val).lower())


def _detect_plan_assy_cols(ws_plan_v: Any) -> tuple[int, int]:
    """Return 0-based (item_id_col, sch_assy_r1_col) from Plan header rows."""
    item_id_col, sch_assy_col = 2, 26  # Oct defaults: Col C, Col AA
    for row in ws_plan_v.iter_rows(min_row=1, max_row=5, max_col=40, values_only=True):
        norm = [_norm_plan_hdr(c) for c in row]
        if any("schqtyasperassy" in c for c in norm):
            for i, c in enumerate(norm):
                if c == "itemid":
                    item_id_col = i
                elif "schqtyasperassy" in c and (c.endswith("r1") or "r2" not in c):
                    sch_assy_col = i
            break
    return item_id_col, sch_assy_col


def parse_packing_workbook(source: Union[bytes, Path, str]) -> dict[str, Any]:
    """Parse all 6 packing source groups dynamically from the KNL workbook."""
    if isinstance(source, (bytes, bytearray)):
        file_bytes = bytes(source)
    else:
        file_bytes = Path(source).read_bytes()
    file_hash = hashlib.sha256(file_bytes).hexdigest()

    wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True, read_only=True)
    wb_f = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=False, read_only=True)
    try:
        # 1. Inspect Plan sheet dynamically for fixed-schedule values & direct Prd. Order formulas
        plan_fixed: dict[str, Decimal] = {}
        po_direct_refs: dict[str, list[str]] = {}
        extra_po_cells: dict[str, tuple[str, int]] = dict(PRD_ORDER_DIRECT_CELLS)
        plan_assy_col_letter = "AA"

        if "Plan" in wb.sheetnames:
            item_id_col, sch_assy_col = _detect_plan_assy_cols(wb["Plan"])
            plan_assy_col_letter = openpyxl.utils.get_column_letter(sch_assy_col + 1)
            fixed_set = {normalize_item_id_key(c): c for c in PLAN_FIXED_SCHEDULE_CELLS}
            direct_set = {normalize_item_id_key("PEQ000179QC"): "PEQ000179QC", normalize_item_id_key("PEQ000103QC"): "PEQ000103QC"}
            max_col = max(item_id_col, sch_assy_col) + 1
            for rv, rf in zip(
                wb["Plan"].iter_rows(min_row=4, max_col=max_col, values_only=True),
                wb_f["Plan"].iter_rows(min_row=4, max_col=max_col, values_only=True),
            ):
                if len(rv) <= item_id_col or rv[item_id_col] is None:
                    continue
                ck = normalize_item_id_key(str(rv[item_id_col]))
                if ck in fixed_set and len(rv) > sch_assy_col:
                    plan_fixed[fixed_set[ck]] = _to_decimal(rv[sch_assy_col])
                if ck in direct_set and len(rf) > sch_assy_col:
                    frm = str(rf[sch_assy_col] or "")
                    refs = [f"{col.upper()}{row_n}" for col, row_n in _PRD_ORDER_CELL_REF_RE.findall(frm)]
                    if refs:
                        code = direct_set[ck]
                        po_direct_refs[code] = refs
                        for ref in refs:
                            m = re.fullmatch(r"([A-Z]+)(\d+)", ref)
                            if m:
                                extra_po_cells[ref] = (m.group(1), int(m.group(2)))
            # Backward-compatible fallback for synthetic fixtures without Item ID labels
            if not plan_fixed:
                plan_fixed = _read_cell_map(wb["Plan"], PLAN_FIXED_SCHEDULE_CELLS)

        # 2. Prd. Order SUMIF by part + direct cell references (including dynamically discovered refs)
        ws_po = wb["Prd. Order"]
        parts_set = set(PRD_ORDER_PARTS)
        prd_by_part: dict[str, Decimal] = {p: Decimal("0") for p in PRD_ORDER_PARTS}
        po_direct: dict[str, Decimal] = {}
        wanted_po_rows = {r for _, r in extra_po_cells.values()}
        max_po_col = max([5] + [openpyxl.utils.column_index_from_string(c) for c, _ in extra_po_cells.values()])

        for r_idx, row in enumerate(ws_po.iter_rows(min_row=1, max_col=max_po_col, values_only=True), start=1):
            if r_idx in wanted_po_rows:
                for ref, (col_let, rr) in extra_po_cells.items():
                    if rr == r_idx:
                        ci = openpyxl.utils.column_index_from_string(col_let) - 1
                        po_direct[ref] = _to_decimal(row[ci] if len(row) > ci else None)
            if r_idx >= 2 and len(row) > 4 and row[1] is not None:
                part_key = str(row[1]).strip().upper()
                if part_key in parts_set:
                    prd_by_part[part_key] = prd_by_part.get(part_key, Decimal("0")) + _to_decimal(row[4])

        # 3. Auxiliary sheets
        sheet_cells: dict[str, dict[str, Decimal]] = {}
        for sheet_name, specs in SHEET_CELL_SPECS.items():
            sheet_cells[sheet_name] = _read_cell_map(wb[sheet_name], specs)

        return {
            "file_hash": file_hash,
            "plan_assy_col": plan_assy_col_letter,
            "prd_by_part": {k: _q4(v) for k, v in prd_by_part.items()},
            "po_direct": {k: _q4(v) for k, v in po_direct.items()},
            "po_direct_refs": po_direct_refs,
            "sheet_cells": {
                sn: {ref: _q4(val) for ref, val in cells.items()}
                for sn, cells in sheet_cells.items()
            },
            "plan_fixed": {k: _q4(v) for k, v in plan_fixed.items()},
        }
    finally:
        wb.close()
        wb_f.close()


def calculate_packing_requirements(
    *,
    prd_by_part: dict[str, Decimal],
    po_direct: dict[str, Decimal],
    sheet_cells: dict[str, dict[str, Decimal]],
    plan_fixed: dict[str, Decimal],
    output_per_unit_by_item: Optional[dict[str, Decimal]] = None,
    po_direct_refs: Optional[dict[str, list[str]]] = None,
) -> dict[str, PackingCalcResult]:
    """Compute exact deterministic ROUNDUP requirements for all 28 packing items."""
    opu_map = {
        normalize_item_id_key(k): Decimal(str(v))
        for k, v in (output_per_unit_by_item or {}).items()
        if v is not None and Decimal(str(v)) > Decimal("0")
    }

    def _dec(d: dict[str, Decimal], key: str) -> Decimal:
        return Decimal(str(d.get(key, Decimal("0"))))

    def _make_prd(
        code: str,
        src_ref: str,
        src_qty: Decimal,
        multiplier: Decimal,
        default_n: Decimal,
        *,
        sheet: str = "Prd. Order",
    ) -> PackingCalcResult:
        divisor = opu_map.get(code, default_n)
        scaled = src_qty * multiplier
        raw = scaled / divisor
        req = _roundup_int(raw)
        return PackingCalcResult(
            item_code=code,
            group="PRD_ORDER_PACKING",
            source_sheet=sheet,
            source_ref=src_ref,
            formula=f"ROUNDUP(({src_qty} * {multiplier}) / {divisor}, 0)",
            rounding_policy="ROUNDUP_INTEGER",
            source_qty=str(_q4(src_qty)),
            multiplier=str(_q4(multiplier)),
            divisor=str(_q4(divisor)),
            raw_value=str(_q4(raw)),
            required_qty=req,
        )

    results: dict[str, PackingCalcResult] = {}

    # Group (a): 9 Prd. Order Driven Packing Items
    g4300280 = _dec(prd_by_part, "G4300280")
    g4300270 = _dec(prd_by_part, "G4300270")
    g4124100 = _dec(prd_by_part, "G4124100")
    pair_270_100 = g4300270 + g4124100
    n5227100 = _dec(prd_by_part, "N5227100")
    n6220190 = _dec(prd_by_part, "N6220190")
    n6221610 = _dec(prd_by_part, "N6221610")
    triple_n = n5227100 + n6220190 + n6221610
    p2816 = _dec(prd_by_part, "2816A02301")

    results["CBB716118MH"] = _make_prd("CBB716118MH", "G4300280", g4300280, Decimal("1"), Decimal("1"))
    results["ADQ000149QC"] = _make_prd("ADQ000149QC", "G4300280", g4300280, Decimal("1"), Decimal("0.5"))
    results["NBQ000066QC"] = _make_prd("NBQ000066QC", "G4300280", g4300280, Decimal("1"), Decimal("1"))
    results["AFL000070QC"] = _make_prd("AFL000070QC", "G4300270+G4124100", pair_270_100, Decimal("1"), Decimal("2"))
    results["CBB716119MH"] = _make_prd("CBB716119MH", "G4300270+G4124100", pair_270_100, Decimal("1"), Decimal("1"))
    results["NBQ000065QC"] = _make_prd("NBQ000065QC", "N5227100+N6220190+N6221610", triple_n, Decimal("1"), Decimal("28"))

    p1823 = _dec(prd_by_part, "1823A18101")
    p2316 = _dec(prd_by_part, "2316A40501")
    pair_nbq96_97 = p2816 + p1823 + p2316
    results["NBQ000096QC"] = _make_prd("NBQ000096QC", "2816A02301+1823A18101+2316A40501", pair_nbq96_97, Decimal("0.5"), Decimal("1"))
    results["NBQ000097QC"] = _make_prd("NBQ000097QC", "2816A02301+1823A18101+2316A40501", pair_nbq96_97, Decimal("0.5"), Decimal("1"))

    # PBQ000001QC: weighted sum across Plan rows 465..469
    packing_t193 = _dec(sheet_cells.get("packing", {}), "T193")
    al_g84 = _dec(sheet_cells.get("Packing list for Al parts", {}), "G84")
    pbq_ac = (
        g4300280 * Decimal("0.9")
        + g4300270 * Decimal("1")
        + p2816 * Decimal("1")
        + packing_t193 * Decimal("0.5")
        + al_g84 * Decimal("0.5")
    )
    pbq_div = opu_map.get("PBQ000001QC", Decimal("50"))
    pbq_raw = pbq_ac / pbq_div
    results["PBQ000001QC"] = PackingCalcResult(
        item_code="PBQ000001QC",
        group="PRD_ORDER_PACKING",
        source_sheet="Prd. Order+packing+Packing list for Al parts",
        source_ref="R465:R469 (G4300280*0.9 + G4300270 + 2816A02301 + packing!T193*0.5 + Al!G84*0.5)",
        formula=f"ROUNDUP({pbq_ac} / {pbq_div}, 0)",
        rounding_policy="ROUNDUP_INTEGER",
        source_qty=str(_q4(pbq_ac)),
        multiplier="1.0000",
        divisor=str(_q4(pbq_div)),
        raw_value=str(_q4(pbq_raw)),
        required_qty=_roundup_int(pbq_raw),
    )

    refs_179 = (po_direct_refs or {}).get("PEQ000179QC") or ["E85", "E86", "E55"]
    peq179_qty = sum((_dec(po_direct, r) for r in refs_179), Decimal("0"))
    results["PEQ000179QC"] = _make_prd("PEQ000179QC", "+".join(refs_179), peq179_qty, Decimal("1"), Decimal("1"))
    refs_103 = (po_direct_refs or {}).get("PEQ000103QC") or ["E225"]
    peq103_qty = sum((_dec(po_direct, r) for r in refs_103), Decimal("0"))
    results["PEQ000103QC"] = _make_prd("PEQ000103QC", "+".join(refs_103), peq103_qty, Decimal("1"), Decimal("1"))

    # Groups (b)-(f): cell-driven packing items
    for code, (group, sheet_name, cell_ref, mult, default_n) in SIMPLE_CELL_RULES.items():
        if sheet_name == "Plan":
            src_qty = _dec(plan_fixed, code)
        else:
            src_qty = _dec(sheet_cells.get(sheet_name, {}), cell_ref)
        divisor = opu_map.get(code, default_n)
        scaled = src_qty * mult
        raw = scaled / divisor
        req = _roundup_int(raw)
        results[code] = PackingCalcResult(
            item_code=code,
            group=group,
            source_sheet=sheet_name,
            source_ref=cell_ref,
            formula=f"ROUNDUP(({src_qty} * {mult}) / {divisor}, 0)",
            rounding_policy="ROUNDUP_INTEGER",
            source_qty=str(_q4(src_qty)),
            multiplier=str(_q4(mult)),
            divisor=str(_q4(divisor)),
            raw_value=str(_q4(raw)),
            required_qty=req,
        )

    return results


def sync_packing_auxiliary_requests(
    session: Session,
    *,
    month: int,
    year: int,
    parsed_data: dict[str, Any],
    source_filename: str,
    uploaded_by: Optional[UUID] = None,
    reason: str = "P1-B Packing auxiliary integration vs Plan for Oct - KNL.xlsx",
) -> dict[str, Any]:
    """Persist Packing auxiliary requirements idempotently inside caller's transaction."""
    consumables_by_code = {
        normalize_item_id_key(c.code): c
        for c in session.scalars(select(Consumable).where(Consumable.is_active == True)).all()
    }
    missing_codes = [c for c in ALL_PACKING_ITEMS if normalize_item_id_key(c) not in consumables_by_code]
    if missing_codes:
        raise ValueError(f"Missing active consumable masters for Packing items: {', '.join(missing_codes)}")

    opu_by_item = {
        code: consumables_by_code[normalize_item_id_key(code)].output_per_unit
        for code in ALL_PACKING_ITEMS
    }
    calc_results = calculate_packing_requirements(
        prd_by_part=parsed_data["prd_by_part"],
        po_direct=parsed_data["po_direct"],
        sheet_cells=parsed_data["sheet_cells"],
        plan_fixed=parsed_data["plan_fixed"],
        output_per_unit_by_item=opu_by_item,
        po_direct_refs=parsed_data.get("po_direct_refs"),
    )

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
        "file_hash": parsed_data["file_hash"],
        "item_count": len(calc_results),
        "items": {code: res.to_provenance_dict() for code, res in calc_results.items()},
    }

    batch = RequirementRequestBatch(
        id=uuid4(),
        planning_month=month,
        planning_year=year,
        source_type=SOURCE_TYPE,
        source_code=SOURCE_CODE,
        source_filename=source_filename,
        sheet_name="Plan+Packing+Al+TAFE+Label",
        file_hash=parsed_data["file_hash"],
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
            "file_hash": parsed_data["file_hash"],
        },
        reason=reason,
    ))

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
        old_has_prov = "packing_auxiliary_provenance" in (p_batch.summary or {})
        new_summary = deepcopy(p_batch.summary or {})
        policies = dict(new_summary.get("demand_source_policy_by_item") or {})
        for code in ALL_PACKING_ITEMS:
            policies[code] = "AUXILIARY_ONLY"
        new_summary["demand_source_policy_by_item"] = policies
        new_summary["packing_auxiliary_provenance"] = provenance
        p_batch.summary = new_summary
        flag_modified(p_batch, "summary")
        session.add(AuditLog(
            user_id=uploaded_by,
            action="UPDATE",
            entity_type="stock_parameter_batch",
            entity_id=p_batch.id,
            old_values={
                "demand_source_policy_by_item": old_policies,
                "had_packing_auxiliary_provenance": old_has_prov,
            },
            new_values={
                "demand_source_policy_by_item": policies,
                "packing_auxiliary_item_count": len(calc_results),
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
