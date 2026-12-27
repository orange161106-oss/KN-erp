"""Deterministic Cutting Tools & Production Chemicals auxiliary demand pipeline.

Parses parent/child part mappings (Part No Col H, Ops/Part Col M, Output/Unit Col N)
directly from KNL's "Plan" and "Prd. Order" sheets using exact Decimal ROUND_CEILING.
Safely handles nested parent rows such as AAC100005QC Row 72 -> AAV000093QC Row 73
without double-counting child subtotals.
"""
from copy import deepcopy
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_HALF_UP
import hashlib
import io
from pathlib import Path
import re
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
SOURCE_CODE = "TOOLING_CHEMICALS"

Q4 = Decimal("0.0001")

CUTTING_TOOL_ITEMS: tuple[str, ...] = (
    "AAC100001QC", "AAC100002QC", "AAC100003QC", "AAC100005QC", "AAV000093QC",
    "AAC100007QC", "AAC100026QC", "AAC100024QC", "AAC100025QC", "AAC100159QC",
    "AAS100025QC", "AAU100030QC", "AAF100070QC", "Resharpenning", "BAA110083QC",
    "BAA110116QC", "BAA110005QC", "BAA110006QC", "BAA110059QC", "BAA110011QC",
    "BAA110037QC", "BAA110013QC", "BAA110017QC", "BAA110019QC", "BAA110067QC",
    "BAA110022QC", "BAA110024QC", "BAA110025QC", "BAA110027QC", "BAA110043QC",
    "BAA110041QC", "BAA110057QC", "BAA110031QC", "BAA110187QC", "BAA110133QC",
    "BAA110190QC", "BAA110134QC", "BAA110175QC", "BAC000020QC", "BAC000002QC",
)

PRD_CHEMICAL_ITEMS: tuple[str, ...] = (
    "GAA000019QC", "GAA000020QC", "GAQ000097QC", "GAQ000104QC",
)

ALL_TOOLING_CHEMICAL_ITEMS: tuple[str, ...] = CUTTING_TOOL_ITEMS + PRD_CHEMICAL_ITEMS

_SUM_RANGE_RE = re.compile(r"SUM\((?:AC|AA)(\d+):(?:AC|AA)(\d+)\)", re.IGNORECASE)
_CELL_REF_RE = re.compile(r"(?:AC|AA)(\d+)", re.IGNORECASE)


def _q4(value: Decimal) -> Decimal:
    return value.quantize(Q4, rounding=ROUND_HALF_UP)


def _roundup_int(value: Decimal) -> Decimal:
    if value <= Decimal("0"):
        return Decimal("0.0000")
    return value.to_integral_value(rounding=ROUND_CEILING).quantize(Q4)


def _to_decimal(val: Any, default: str = "0") -> Decimal:
    if val is None or isinstance(val, bool):
        return Decimal(default)
    if isinstance(val, str) and not val.strip():
        return Decimal(default)
    try:
        return Decimal(str(val).strip())
    except InvalidOperation:
        return Decimal(default)


@dataclass(frozen=True)
class ToolingChemicalCalcResult:
    item_code: str
    group: str
    plan_row: int
    child_rows_desc: str
    formula: str
    rounding_policy: str
    total_ops: str
    divisor: str
    raw_value: str
    required_qty: Decimal
    excel_bug_detected: bool = False
    excel_bug_note: Optional[str] = None
    excel_cached_ae: Optional[str] = None

    def to_provenance_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["required_qty"] = str(self.required_qty)
        return data


def _extract_row_numbers_from_formula(formula: str) -> list[int]:
    m = _SUM_RANGE_RE.search(formula or "")
    if m:
        lo, hi = int(m.group(1)), int(m.group(2))
        return list(range(lo, hi + 1))
    return [int(r) for r in _CELL_REF_RE.findall(formula or "")]


def _collect_leaf_child_rows(
    row_nums: list[int],
    rows_f: list[tuple[Any, ...]],
    rows_v: list[tuple[Any, ...]],
    *,
    is_prd_chemical: bool,
    visited: Optional[set[int]] = None,
) -> tuple[list[int], list[tuple[int, str]]]:
    """Expand any nested parent row reference into unique non-nested leaf child rows."""
    seen_parents = visited if visited is not None else set()
    leaf_rows: list[int] = []
    seen_leaves: set[int] = set()
    nested_parents: list[tuple[int, str]] = []

    for rnum in row_nums:
        if rnum - 1 >= len(rows_v):
            continue
        c_val = rows_v[rnum - 1][2]
        if c_val is not None and str(c_val).strip():
            nested_code = str(c_val).strip()
            nested_parents.append((rnum, nested_code))
            if rnum in seen_parents:
                continue
            seen_parents.add(rnum)
            sub_frm = str((rows_f[rnum - 1][26] if is_prd_chemical else rows_f[rnum - 1][28]) or "")
            sub_refs = _extract_row_numbers_from_formula(sub_frm)
            sub_leaves, sub_nested = _collect_leaf_child_rows(
                sub_refs, rows_f, rows_v, is_prd_chemical=is_prd_chemical, visited=seen_parents
            )
            nested_parents.extend(sub_nested)
            for lr in sub_leaves:
                if lr not in seen_leaves:
                    seen_leaves.add(lr)
                    leaf_rows.append(lr)
        else:
            if rnum not in seen_leaves:
                seen_leaves.add(rnum)
                leaf_rows.append(rnum)

    return leaf_rows, nested_parents


def parse_tooling_chemicals_workbook(source: Union[bytes, Path, str]) -> dict[str, Any]:
    """Parse all 44 Cutting Tools & Prd. Chemicals mappings from KNL workbook."""
    if isinstance(source, (bytes, bytearray)):
        file_bytes = bytes(source)
    else:
        file_bytes = Path(source).read_bytes()
    file_hash = hashlib.sha256(file_bytes).hexdigest()

    wb_f = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=False, read_only=True)
    wb_v = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True, read_only=True)
    try:
        # 1. Prd. Order SUMIF map (Col B -> Col E)
        prd_by_part: dict[str, Decimal] = {}
        ws_po = wb_v["Prd. Order"]
        for row in ws_po.iter_rows(min_row=2, max_col=5, values_only=True):
            if len(row) > 4 and row[1] is not None:
                part_key = str(row[1]).strip().upper()
                if part_key:
                    prd_by_part[part_key] = prd_by_part.get(part_key, Decimal("0")) + _to_decimal(row[4])

        # 2. Plan sheet parent + child mappings
        rows_f = list(wb_f["Plan"].iter_rows(min_row=1, max_row=800, max_col=35, values_only=True))
        rows_v = list(wb_v["Plan"].iter_rows(min_row=1, max_row=800, max_col=35, values_only=True))

        target_canonical = {normalize_item_id_key(code): code for code in ALL_TOOLING_CHEMICAL_ITEMS}
        prd_chem_set = {normalize_item_id_key(code) for code in PRD_CHEMICAL_ITEMS}

        items_spec: dict[str, dict[str, Any]] = {}
        for r_idx in range(3, len(rows_v)):
            c_val = rows_v[r_idx][2]
            if c_val is None:
                continue
            ck = normalize_item_id_key(str(c_val))
            if ck not in target_canonical:
                continue

            canonical = target_canonical[ck]
            rnum = r_idx + 1
            is_chem = ck in prd_chem_set
            rf = rows_f[r_idx]
            rv = rows_v[r_idx]

            parent_n = _to_decimal(rv[13], default="1")
            if parent_n <= Decimal("0"):
                parent_n = Decimal("1")
            excel_cached_ae = _to_decimal(rv[30])
            excel_cached_ac = _to_decimal(rv[28])
            src_frm = str((rf[26] if is_chem else rf[28]) or "")
            raw_ref_rows = _extract_row_numbers_from_formula(src_frm)
            leaf_rows, nested_parents = _collect_leaf_child_rows(
                raw_ref_rows, rows_f, rows_v, is_prd_chemical=is_chem
            )

            children = []
            for lr in leaf_rows:
                lrv = rows_v[lr - 1]
                part_no = str(lrv[7]).strip().upper() if len(lrv) > 7 and lrv[7] is not None else ""
                mult = Decimal("1") if is_chem else _to_decimal(lrv[12], default="1")
                children.append({"row": lr, "part_no": part_no, "multiplier": str(_q4(mult))})

            items_spec[canonical] = {
                "item_code": canonical,
                "group": "PRD_CHEMICAL" if is_chem else "CUTTING_TOOL",
                "plan_row": rnum,
                "formula_ref": src_frm,
                "divisor": str(_q4(parent_n)),
                "excel_cached_ac": str(_q4(excel_cached_ac)),
                "excel_cached_ae": str(_q4(excel_cached_ae)),
                "nested_parents": [{"row": nr, "code": nc} for nr, nc in nested_parents],
                "children": children,
            }

        return {
            "file_hash": file_hash,
            "prd_by_part": {k: _q4(v) for k, v in prd_by_part.items()},
            "items_spec": items_spec,
        }
    finally:
        wb_f.close()
        wb_v.close()


def calculate_tooling_chemicals_requirements(
    *,
    prd_by_part: dict[str, Decimal],
    items_spec: dict[str, dict[str, Any]],
) -> dict[str, ToolingChemicalCalcResult]:
    """Compute exact deterministic ROUND_CEILING requirements for all mapped items."""
    norm_prd = {k.strip().upper(): Decimal(str(v)) for k, v in prd_by_part.items()}
    results: dict[str, ToolingChemicalCalcResult] = {}

    for code, spec in items_spec.items():
        divisor = Decimal(str(spec["divisor"]))
        total_ops = Decimal("0")
        leaf_row_nums = []
        for child in spec["children"]:
            part_no = str(child["part_no"]).strip().upper()
            mult = Decimal(str(child["multiplier"]))
            total_ops += norm_prd.get(part_no, Decimal("0")) * mult
            leaf_row_nums.append(child["row"])

        raw = (total_ops / divisor) if total_ops > Decimal("0") else Decimal("0")
        req = _roundup_int(raw)

        nested_parents = spec.get("nested_parents") or []
        excel_bug = bool(nested_parents)
        bug_note = None
        if excel_bug:
            nested_desc = ", ".join(f"R{np['row']} ({np['code']})" for np in nested_parents)
            bug_note = (
                f"Excel formula {spec['formula_ref']} at R{spec['plan_row']} included nested parent row(s) "
                f"{nested_desc} (cached AC={spec['excel_cached_ac']}, AE={spec['excel_cached_ae']}). "
                f"Resolved to unique leaf child rows {leaf_row_nums} -> total_ops={_q4(total_ops)}, clean_req={req}."
            )

        desc = (
            f"R{min(leaf_row_nums)}:R{max(leaf_row_nums)} ({len(leaf_row_nums)} parts)"
            if leaf_row_nums
            else "no child rows"
        )
        results[code] = ToolingChemicalCalcResult(
            item_code=code,
            group=spec["group"],
            plan_row=spec["plan_row"],
            child_rows_desc=desc,
            formula=f"ROUNDUP({_q4(total_ops)} / {divisor}, 0)",
            rounding_policy="ROUNDUP_INTEGER",
            total_ops=str(_q4(total_ops)),
            divisor=str(_q4(divisor)),
            raw_value=str(_q4(raw)),
            required_qty=req,
            excel_bug_detected=excel_bug,
            excel_bug_note=bug_note,
            excel_cached_ae=spec.get("excel_cached_ae"),
        )

    return results


def sync_tooling_chemicals_auxiliary_requests(
    session: Session,
    *,
    month: int,
    year: int,
    parsed_data: dict[str, Any],
    source_filename: str,
    uploaded_by: Optional[UUID] = None,
    reason: str = "P1-C Cutting Tools & Prd Chemicals integration vs Plan for Oct - KNL.xlsx",
) -> dict[str, Any]:
    """Persist Cutting Tools & Prd. Chemicals requirements idempotently inside caller's transaction."""
    consumables_by_code = {
        normalize_item_id_key(c.code): c
        for c in session.scalars(select(Consumable).where(Consumable.is_active == True)).all()
    }
    calc_results = calculate_tooling_chemicals_requirements(
        prd_by_part=parsed_data["prd_by_part"],
        items_spec=parsed_data["items_spec"],
    )

    mapped_results: dict[str, ToolingChemicalCalcResult] = {}
    unmapped_codes: list[str] = []
    for code, res in calc_results.items():
        if normalize_item_id_key(code) in consumables_by_code:
            mapped_results[code] = res
        else:
            unmapped_codes.append(code)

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

    excel_bugs = {
        code: res.excel_bug_note
        for code, res in mapped_results.items()
        if res.excel_bug_detected and res.excel_bug_note
    }
    provenance = {
        "source_filename": source_filename,
        "file_hash": parsed_data["file_hash"],
        "item_count": len(mapped_results),
        "unmapped_codes": unmapped_codes,
        "excel_bugs_detected": excel_bugs,
        "items": {code: res.to_provenance_dict() for code, res in mapped_results.items()},
    }

    batch = RequirementRequestBatch(
        id=uuid4(),
        planning_month=month,
        planning_year=year,
        source_type=SOURCE_TYPE,
        source_code=SOURCE_CODE,
        source_filename=source_filename,
        sheet_name="Plan+Prd.Order (Tools+Chem)",
        file_hash=parsed_data["file_hash"],
        status="ACTIVE",
        row_count=len(calc_results),
        valid_row_count=len(mapped_results),
        error_row_count=len(unmapped_codes),
        validation_summary=provenance,
        uploaded_by=uploaded_by,
    )
    session.add(batch)
    session.flush()

    for code, res in mapped_results.items():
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
            "mapped_count": len(mapped_results),
            "unmapped_codes": unmapped_codes,
            "excel_bugs_detected": list(excel_bugs.keys()),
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
        old_has_prov = "tooling_chemicals_auxiliary_provenance" in (p_batch.summary or {})
        new_summary = deepcopy(p_batch.summary or {})
        policies = dict(new_summary.get("demand_source_policy_by_item") or {})
        for code in mapped_results:
            policies[code] = "AUXILIARY_ONLY"
        new_summary["demand_source_policy_by_item"] = policies
        new_summary["tooling_chemicals_auxiliary_provenance"] = provenance
        p_batch.summary = new_summary
        flag_modified(p_batch, "summary")
        session.add(AuditLog(
            user_id=uploaded_by,
            action="UPDATE",
            entity_type="stock_parameter_batch",
            entity_id=p_batch.id,
            old_values={
                "demand_source_policy_by_item": old_policies,
                "had_tooling_chemicals_auxiliary_provenance": old_has_prov,
            },
            new_values={
                "demand_source_policy_by_item": policies,
                "tooling_chemicals_item_count": len(mapped_results),
                "excel_bugs_detected": list(excel_bugs.keys()),
            },
            reason=reason,
        ))

    session.flush()
    return {
        "batch_id": str(batch.id),
        "superseded_batches": len(existing_batches),
        "mapped_count": len(mapped_results),
        "unmapped_codes": unmapped_codes,
        "excel_bugs_detected": excel_bugs,
        "items": {code: str(res.required_qty) for code, res in mapped_results.items()},
        "provenance": provenance,
    }
