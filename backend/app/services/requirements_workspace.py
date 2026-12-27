import calendar
import csv
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import io
import re
from typing import Any, Optional
from uuid import UUID, uuid4

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from sqlalchemy import select, and_, or_, func
from sqlalchemy.orm import aliased, joinedload

from app.core.errors import ApplicationError
from app.domain.rules import (
    RoundingPolicy,
    RuleCalculationInput,
    RuleDomainError,
    RuleType,
    evaluate_rule,
)
from app.models.audit import AuditLog
from app.models.auth import User
from app.models.inventory_masters import Consumable, Unit
from app.models.masters import Product
from app.models.prd import ImportBatch, PlanningVersion
from app.models.production import Plant, Process
from app.models.requirements import (
    CalculatedRequirement,
    MonthlyRequirementRecord,
    RequirementCalculationError,
)
from app.models.rules import ConsumptionNorm
from app.schemas.requirements_workspace import (
    MonthlyPlanMetadata,
    RequirementBatchUpdateRequest,
    RequirementBatchUpdateResponse,
    RequirementExcelInspectResponse,
    RequirementImportRequest,
    RequirementRecalculateResponse,
    RequirementRowError,
    RequirementWorkspaceRecord,
)


def get_monthly_plan_metadata(
    session, month: int, year: int
) -> MonthlyPlanMetadata:
    planning_period = f"{year:04d}-{month:02d}"
    creator, updater = aliased(User), aliased(User)
    batch_metadata = select(ImportBatch.validation_summary).where(
        ImportBatch.planning_version_id == PlanningVersion.id).limit(1).scalar_subquery()
    row = session.execute(
        select(PlanningVersion, batch_metadata, creator.full_name, creator.username,
            updater.full_name, updater.username)
        .outerjoin(creator, creator.id == PlanningVersion.created_by)
        .outerjoin(updater, updater.id == PlanningVersion.updated_by)
        .where(PlanningVersion.planning_period == planning_period)
        .order_by(PlanningVersion.version_number.desc())
        .limit(1)
    ).first()

    if not row:
        rec_stats = session.execute(
            select(
                func.count(MonthlyRequirementRecord.id),
                func.count(MonthlyRequirementRecord.id).filter(
                    or_(
                        MonthlyRequirementRecord.grn_received_qty > 0,
                        MonthlyRequirementRecord.last_synced_at.is_not(None),
                        MonthlyRequirementRecord.grn_source_file.is_not(None),
                    )
                ),
                func.max(MonthlyRequirementRecord.last_synced_at),
            ).where(
                MonthlyRequirementRecord.planning_period == planning_period,
                MonthlyRequirementRecord.is_deleted == False,  # noqa: E712
            )
        ).one()
        rec_count = rec_stats[0] or 0
        reconciled_count = rec_stats[1] or 0
        last_synced = rec_stats[2]
        return MonthlyPlanMetadata(
            has_plan=rec_count > 0,
            planning_month=month,
            planning_year=year,
            planning_period=planning_period,
            record_count=rec_count,
            issue_count=0,
            source_workflow=None,
            grn_reconciled=bool(reconciled_count > 0),
            last_grn_synced_at=last_synced,
        )

    version, metadata, creator_name, creator_username, updater_name, updater_username = row
    from app.services import basic_planning
    central = (metadata or {}).get('workflow') == basic_planning.WORKFLOW
    # A production-based monthly view reads the same saved rows as Central.
    issues_cnt = 0
    reconciled_count = 0
    last_synced = None

    grn_cnt_sq = select(func.count(MonthlyRequirementRecord.id)).where(
        MonthlyRequirementRecord.planning_period == planning_period,
        MonthlyRequirementRecord.is_deleted == False,
        or_(
            MonthlyRequirementRecord.grn_received_qty > 0,
            MonthlyRequirementRecord.last_synced_at.is_not(None),
            MonthlyRequirementRecord.grn_source_file.is_not(None),
        ),
    ).scalar_subquery()

    grn_max_sq = select(func.max(MonthlyRequirementRecord.last_synced_at)).where(
        MonthlyRequirementRecord.planning_period == planning_period,
        MonthlyRequirementRecord.is_deleted == False,
        or_(
            MonthlyRequirementRecord.grn_received_qty > 0,
            MonthlyRequirementRecord.last_synced_at.is_not(None),
            MonthlyRequirementRecord.grn_source_file.is_not(None),
        ),
    ).scalar_subquery()

    if central:
        counts = [select(func.count(model.id)).where(model.planning_version_id == version.id).scalar_subquery()
            for model in (CalculatedRequirement, RequirementCalculationError)]
        extra_grn_sq = select(func.count(MonthlyRequirementRecord.id)).where(
            MonthlyRequirementRecord.planning_period == planning_period,
            MonthlyRequirementRecord.is_deleted == False,
            or_(
                MonthlyRequirementRecord.grn_source_file.is_not(None),
                MonthlyRequirementRecord.process_name == "Store Receipt",
            ),
        ).scalar_subquery()

        calc_cnt, issues_cnt, extra_grn_cnt, reconciled_count, last_synced = session.execute(
            select(counts[0], counts[1], extra_grn_sq, grn_cnt_sq, grn_max_sq)
        ).one()
        rec_count = calc_cnt or 0

    else:
        mrr_cnt_sq = select(func.count(MonthlyRequirementRecord.id)).where(
            MonthlyRequirementRecord.planning_version_id == version.id,
            MonthlyRequirementRecord.is_deleted == False,
        ).scalar_subquery()

        rec_count, reconciled_count, last_synced = session.execute(
            select(mrr_cnt_sq, grn_cnt_sq, grn_max_sq)
        ).one()
        rec_count = rec_count or 0

    reconciled_count = reconciled_count or 0

    return MonthlyPlanMetadata(
        has_plan=True,
        plan_id=str(version.id),
        planning_month=month,
        planning_year=year,
        planning_period=planning_period,
        status=version.status,
        revision_label=version.revision_label,
        source_filename=version.source_filename,
        created_at=version.created_at,
        created_by=str(version.created_by) if version.created_by else None,
        created_by_name=creator_name or creator_username,
        updated_at=version.updated_at,
        updated_by=str(version.updated_by) if version.updated_by else None,
        updated_by_name=updater_name or updater_username,
        record_count=rec_count,
        issue_count=issues_cnt,
        source_workflow=basic_planning.WORKFLOW if central else None,
        grn_reconciled=bool(reconciled_count > 0),
        last_grn_synced_at=last_synced,
    )


def calculate_workspace_requirements(
    session,
    month: Optional[int] = None,
    year: Optional[int] = None,
    planning_period: Optional[str] = None,
    plant_filter: Optional[str] = None,
    consumable_filter: Optional[str] = None,
    status_filter: Optional[str] = None,
    search: Optional[str] = None,
    show_all: bool = False,
) -> list[RequirementWorkspaceRecord]:
    """Retrieve requirements for the given planning month and year.

    Production-based periods share Central's saved calculated_requirements.
    Other periods retain the manual spreadsheet plan and its existing fallback.
    """
    target_period = planning_period
    if month and year:
        target_period = f"{year:04d}-{month:02d}"

    # 1. Query dedicated monthly planning records
    query = select(MonthlyRequirementRecord).options(joinedload(MonthlyRequirementRecord.planning_version)).where(MonthlyRequirementRecord.is_deleted == False)  # noqa: E712
    if target_period:
        query = query.where(MonthlyRequirementRecord.planning_period == target_period)

    from app.services import basic_planning
    batch_metadata = select(ImportBatch.validation_summary).where(
        ImportBatch.planning_version_id == PlanningVersion.id).limit(1).scalar_subquery()
    mrr_count_subquery = select(func.count(MonthlyRequirementRecord.id)).where(
        MonthlyRequirementRecord.planning_period == target_period,
        MonthlyRequirementRecord.is_deleted == False,
    ).limit(1).scalar_subquery() if target_period else None

    period_row = session.execute(
        select(PlanningVersion, batch_metadata, mrr_count_subquery)
        .where(PlanningVersion.planning_period == target_period)
        .order_by(PlanningVersion.version_number.desc()).limit(1)
    ).first() if target_period else None
    period_version = period_row[0] if period_row else None
    central = bool(period_row and (period_row[1] or {}).get('workflow') == basic_planning.WORKFLOW)
    has_mrr = bool(period_row and (period_row[2] or 0) > 0)
    monthly_rows = [] if central else session.scalars(query.order_by(MonthlyRequirementRecord.row_index, MonthlyRequirementRecord.created_at)).all()

    m_val = month or (int(target_period.split('-')[1]) if target_period and '-' in target_period else 10)
    y_val = year or (int(target_period.split('-')[0]) if target_period and '-' in target_period else 2026)
    from app.services.requirement_requests import get_active_requirement_requests_map
    from app.services.monthly_purchase import load_effective_policy_summary
    from app.services.stock_management_service import normalize_item_id_key
    from app.models.stock_statements import StockParameterBatch, StockStatementBatch, StockStatementLine

    req_map = get_active_requirement_requests_map(session, m_val, y_val) if (m_val and y_val) else {}

    # Load effective demand_source_policy_by_item & approved_additional_requests_by_item
    # (same canonical helper used by list_purchase_workspace -> single source of truth).
    local_param_batches = list(session.scalars(
        select(StockParameterBatch).where(
            StockParameterBatch.month == m_val,
            StockParameterBatch.year == y_val,
            StockParameterBatch.status == "active",
        )
    ).all()) if (m_val and y_val) else []
    local_param_summary = local_param_batches[0].summary if len(local_param_batches) == 1 else None
    effective_policy_summary = load_effective_policy_summary(
        session, month=m_val, year=y_val, current_summary=local_param_summary
    ) if (m_val and y_val) else {}
    policy_by_item = {
        normalize_item_id_key(k): str(v).strip().upper()
        for k, v in (effective_policy_summary.get("demand_source_policy_by_item") or {}).items()
        if k and v
    }
    override_by_item = {
        normalize_item_id_key(k): v
        for k, v in (effective_policy_summary.get("approved_additional_requests_by_item") or {}).items()
        if k
    }

    # Load previous-month active StockStatementBatch closing stock (2026-09 for 2026-10, 2026-07 for 2026-08).
    prev_year, prev_month = (y_val - 1, 12) if m_val == 1 else (y_val, m_val - 1)
    stock_batches = list(session.scalars(
        select(StockStatementBatch).where(
            StockStatementBatch.statement_month == prev_month,
            StockStatementBatch.statement_year == prev_year,
            StockStatementBatch.status == "active",
        )
    ).all()) if (m_val and y_val) else []
    stock_by_code: dict[str, Decimal] = {}
    has_stock_statement = len(stock_batches) == 1
    if has_stock_statement:
        for sline in session.scalars(
            select(StockStatementLine).where(StockStatementLine.batch_id == stock_batches[0].id)
        ).all():
            skey = normalize_item_id_key(sline.item_id)
            if skey:
                stock_by_code[skey] = stock_by_code.get(skey, Decimal("0")) + (
                    sline.closing_qty if sline.closing_qty is not None else Decimal("0")
                )
    remaining_stock_by_code: dict[str, Decimal] = dict(stock_by_code)

    def _split_request_streams(r_info: dict[str, Any]) -> tuple[Decimal, Decimal]:
        direct = (
            r_info.get("P1", Decimal("0")) + r_info.get("P2", Decimal("0"))
            + r_info.get("P3", Decimal("0")) + r_info.get("P4", Decimal("0"))
            + r_info.get("P5", Decimal("0")) + r_info.get("TOOL_ROOM", Decimal("0"))
            + r_info.get("PMD", Decimal("0")) + r_info.get("SALES", Decimal("0"))
            + r_info.get("NPD", Decimal("0")) + r_info.get("HRD", Decimal("0"))
            + r_info.get("QAD", Decimal("0"))
        )
        aux = r_info.get("AUXILIARY", Decimal("0"))
        return direct, aux

    def _approved_add_qty(norm_code: str, direct_requests: Decimal) -> Optional[Decimal]:
        entry = override_by_item.get(norm_code)
        if isinstance(entry, dict):
            if entry.get("approved", True) is not False:
                if entry.get("qty") is not None:
                    return Decimal(str(entry["qty"]))
                if entry.get("approved") is True:
                    return direct_requests
        elif entry is not None:
            return Decimal(str(entry))
        return None

    def _allocate_stock_shortage(norm_code: str, row_req: Decimal) -> tuple[Decimal, Decimal]:
        cons_stock = stock_by_code.get(norm_code, Decimal("0"))
        rem_stock = remaining_stock_by_code.get(norm_code, cons_stock)
        pos_req = max(Decimal("0"), row_req)
        applied = min(rem_stock, pos_req)
        shortage = max(Decimal("0"), pos_req - applied)
        remaining_stock_by_code[norm_code] = max(Decimal("0"), rem_stock - applied)
        return cons_stock, shortage

    results: list[RequirementWorkspaceRecord] = []

    if monthly_rows:
        for r in monthly_rows:
            results.append(
                RequirementWorkspaceRecord(
                    id=str(r.id),
                    plan_id=str(r.planning_version_id) if r.planning_version_id else None,
                    planning_period=r.planning_period,
                    planning_month=r.planning_month,
                    planning_year=r.planning_year,
                    revision=r.planning_version.revision_label if r.planning_version else "R0",
                    # Group 1: Component
                    part_name=r.part_name,
                    part_number=r.part_number,
                    # Group 2: Consumables
                    consumable_code=r.consumable_code,
                    consumable_name=r.consumable_name,
                    process_name=r.process_name,
                    part_thickness=format(r.part_thickness, ".4f"),
                    process_count=r.process_count,
                    production_order_qty=format(r.production_order_qty, ".4f"),
                    scheduled_consumable_qty=format(r.scheduled_consumable_qty, ".4f"),
                    # Group 3: Operational fields
                    plant=r.plant,
                    process=r.process_name,
                    description=r.consumable_name,
                    unit=r.unit,
                    required_qty=format(r.scheduled_consumable_qty, ".4f"),
                    stock_qty=format(r.stock_qty, ".4f"),
                    shortage_qty=format(r.shortage_qty, ".4f"),
                    po_pending_qty=format(r.po_pending_qty, ".4f"),
                    msl=format(r.msl, ".4f"),
                    status=r.status,
                    remarks=r.remarks,
                    # Month-End Overwrite & MRP Balance Tracking
                    opening_stock=format(getattr(r, "opening_stock", Decimal("0.0")), ".4f"),
                    grn_received_qty=format(getattr(r, "grn_received_qty", Decimal("0.0")), ".4f"),
                    consumed_qty=format(getattr(r, "consumed_qty", Decimal("0.0")), ".4f"),
                    closing_stock=format(getattr(r, "closing_stock", Decimal("0.0")), ".4f"),
                    gross_requirement=format(getattr(r, "gross_requirement", Decimal("0.0")), ".4f"),
                    net_order_requirement=format(getattr(r, "net_order_requirement", Decimal("0.0")), ".4f"),
                    last_synced_at=r.last_synced_at,
                    grn_source_file=r.grn_source_file,
                    invoice_no=r.invoice_no,
                    grn_date=r.grn_date,
                    created_at=r.created_at,
                    updated_at=r.updated_at,
                )
            )

    else:
        # Fallback to existing CalculatedRequirement records
        versions_query = select(PlanningVersion).order_by(PlanningVersion.planning_period, PlanningVersion.version_number.desc())
        if target_period:
            versions_query = versions_query.where(PlanningVersion.planning_period == target_period)
        versions = [period_version] if central else session.scalars(versions_query).all()
        latest: dict[str, PlanningVersion] = {}
        for version in versions:
            latest.setdefault(version.planning_period, version)

        # Build index of MonthlyRequirementRecord for this period
        mrr_records = session.scalars(
            select(MonthlyRequirementRecord).where(
                MonthlyRequirementRecord.planning_period == target_period,
                MonthlyRequirementRecord.is_deleted == False,
            )
        ).all() if (target_period and has_mrr) else []
        mrr_by_code: dict[str, list[MonthlyRequirementRecord]] = {}
        for m in mrr_records:
            mrr_by_code.setdefault(m.consumable_code.strip().upper(), []).append(m)

        for version in latest.values():
            requirements = session.scalars(
                select(CalculatedRequirement).options(joinedload(CalculatedRequirement.consumable),
                    joinedload(CalculatedRequirement.plant), joinedload(CalculatedRequirement.process),
                    joinedload(CalculatedRequirement.product))
                .where(CalculatedRequirement.planning_version_id == version.id)
            ).all()
            errors = session.scalars(
                select(RequirementCalculationError).options(joinedload(RequirementCalculationError.plant),
                    joinedload(RequirementCalculationError.product), joinedload(RequirementCalculationError.consumable),
                    joinedload(RequirementCalculationError.prd_order_item))
                .where(RequirementCalculationError.planning_version_id == version.id)
            ).all()

            from app.services.rules import norm_reference_data
            references = norm_reference_data(session, list({row.rule_id for row in requirements}))
            emitted_prod_cons_ids: set[UUID] = set()
            attached_req_cons_ids: set[UUID] = set()
            for row in requirements:
                material, plant, process, product = row.consumable, row.plant, row.process, row.product
                norm_mat_code = normalize_item_id_key(material.code) if (material and material.code) else ""
                item_policy = policy_by_item.get(norm_mat_code, "AUTO") if norm_mat_code else "AUTO"
                # AUXILIARY_ONLY / REQUEST_ONLY items are emitted once in the standalone loop
                # using their authoritative effective quantity (avoids duplicate/suppressed prod rows).
                if item_policy in ("AUXILIARY_ONLY", "REQUEST_ONLY") and material and material.id in req_map:
                    continue
                if material and material.id:
                    emitted_prod_cons_ids.add(material.id)

                p_thick = "0.0000"
                p_count = 1
                if isinstance(row.parameters, dict):
                    reference = references.get(row.rule_id) or {}
                    p_thick = str(reference.get("thickness") or row.parameters.get("thickness", "0.0000"))
                    p_count = int(Decimal(str(reference.get("process_count") or row.parameters.get("process_count", row.parameters.get("processes", 1)))))

                tool_life = material.output_per_unit if material else None
                out_per_unit_str = str(int(tool_life) if tool_life == int(tool_life) else tool_life) if tool_life is not None else None
                row_unit = material.purchasing_unit if (material and material.purchasing_unit) else row.uom

                import math
                is_machining_tool = bool(
                    material and (
                        material.type_of_material == "Cutting Tools"
                        or (material.code and material.code.startswith(("AAC", "AAG", "AAH", "BAC", "BAA", "BAB", "BAD", "BAE", "BAF", "BAG", "BAH", "BAI", "BAJ", "BAK")))
                    )
                )
                if material and material.rule_type:
                    rule_type = material.rule_type
                elif is_machining_tool and tool_life and tool_life > 1:
                    rule_type = "TOOL_LIFE"
                else:
                    rule_type = "DIRECT"

                if rule_type in ("TOOL_LIFE", "PACKING_RATIO") and tool_life and tool_life > 0:
                    eff_prod_qty = Decimal(str(math.ceil(row.calculated_qty / tool_life)))
                elif rule_type == "AREA_COVERAGE" and tool_life and tool_life > 0:
                    eff_prod_qty = Decimal(str(round(row.calculated_qty / tool_life)))
                else:
                    eff_prod_qty = row.calculated_qty

                r_info = req_map.get(material.id, {}) if material else {}
                direct_req_qty, aux_qty = _split_request_streams(r_info) if r_info else (Decimal("0"), Decimal("0"))
                approved_add = _approved_add_qty(norm_mat_code, direct_req_qty) if norm_mat_code else None

                attach_extra = Decimal("0")
                if material and material.id and material.id not in attached_req_cons_ids:
                    if item_policy == "PRODUCTION_ONLY":
                        attach_extra = approved_add if approved_add is not None else Decimal("0")
                    elif item_policy in ("AUXILIARY_ONLY", "REQUEST_ONLY"):
                        attach_extra = Decimal("0")
                    else:
                        inc_req = approved_add if approved_add is not None else direct_req_qty
                        attach_extra = inc_req + aux_qty
                    attached_req_cons_ids.add(material.id)

                eff_total_qty = eff_prod_qty + attach_extra
                if item_policy == "PRODUCTION_ONLY":
                    row_demand_type = "PRODUCTION_AND_REQUEST" if attach_extra > Decimal("0") else "PRODUCTION"
                elif attach_extra > Decimal("0") and eff_prod_qty > Decimal("0"):
                    row_demand_type = "PRODUCTION_AND_REQUEST"
                elif attach_extra > Decimal("0"):
                    row_demand_type = "AUXILIARY" if (aux_qty > Decimal("0") and direct_req_qty == Decimal("0")) else "REQUEST"
                else:
                    row_demand_type = "PRODUCTION"

                if has_stock_statement and norm_mat_code:
                    cons_stock, row_shortage = _allocate_stock_shortage(norm_mat_code, eff_total_qty)
                    stock_str = format(cons_stock, ".4f")
                    shortage_str = format(row_shortage, ".4f")
                else:
                    stock_str = "Unavailable"
                    shortage_str = "Unavailable"

                mat_code = material.code.strip().upper() if material and material.code else ""
                matching_mrrs = mrr_by_code.get(mat_code, [])
                grn_rec_qty = Decimal("0.0")
                cls_stk = Decimal("0.0")
                mrr_file = None
                mrr_inv = None
                mrr_dt = None
                mrr_sync = None
                if matching_mrrs:
                    plant_k = _normalize_plant_identifier(plant.name if plant else None)
                    matched_mrr = next((m for m in matching_mrrs if _normalize_plant_identifier(m.plant_id or m.plant) == plant_k), matching_mrrs[0])
                    grn_rec_qty = matched_mrr.grn_received_qty or Decimal("0.0")
                    cls_stk = matched_mrr.closing_stock if matched_mrr.closing_stock is not None else grn_rec_qty
                    mrr_file = matched_mrr.grn_source_file
                    mrr_inv = matched_mrr.invoice_no
                    mrr_dt = matched_mrr.grn_date
                    mrr_sync = matched_mrr.last_synced_at

                results.append(
                    RequirementWorkspaceRecord(
                        id=str(row.id),
                        plan_id=str(version.id),
                        planning_period=version.planning_period,
                        revision=version.revision_label,
                        part_name=product.name if product else "Component",
                        part_number=(product.part_number or product.code) if product else "PROD-ITEM",
                        consumable_code=material.code if material else "",
                        consumable_name=material.name if material else "",
                        process_name=process.name if process else "",
                        part_thickness=p_thick,
                        process_count=p_count,
                        production_order_qty=format(row.source_production_qty, ".4f"),
                        scheduled_consumable_qty=format(row.calculated_qty, ".4f"),
                        output_per_unit=out_per_unit_str,
                        plant=plant.name if plant else "Central / unassigned",
                        process=process.name if process else "",
                        description=material.name if material else "",
                        unit=row_unit,
                        required_qty=format(eff_total_qty, ".4f"),
                        stock_qty=stock_str,
                        shortage_qty=shortage_str,
                        po_pending_qty="Unavailable",
                        msl="Unavailable",
                        status="Calculated",
                        remarks=row.rounding_policy,
                        grn_received_qty=format(grn_rec_qty, ".4f"),
                        closing_stock=format(cls_stk if cls_stk > Decimal("0") else grn_rec_qty, ".4f"),
                        last_synced_at=mrr_sync,
                        grn_source_file=mrr_file,
                        invoice_no=mrr_inv,
                        grn_date=mrr_dt,
                        created_at=row.created_at,
                        updated_at=row.updated_at,
                        production_qty=format(eff_prod_qty, ".4f"),
                        plant_1_qty=format(r_info.get('P1', Decimal('0')), ".4f") if material else "0.0000",
                        plant_2_qty=format(r_info.get('P2', Decimal('0')), ".4f") if material else "0.0000",
                        plant_3_qty=format(r_info.get('P3', Decimal('0')), ".4f") if material else "0.0000",
                        plant_4_qty=format(r_info.get('P4', Decimal('0')), ".4f") if material else "0.0000",
                        plant_5_qty=format(r_info.get('P5', Decimal('0')), ".4f") if material else "0.0000",
                        tool_room_qty=format(r_info.get('TOOL_ROOM', Decimal('0')), ".4f") if material else "0.0000",
                        pmd_qty=format(r_info.get('PMD', Decimal('0')), ".4f") if material else "0.0000",
                        sales_qty=format(r_info.get('SALES', Decimal('0')), ".4f") if material else "0.0000",
                        npd_qty=format(r_info.get('NPD', Decimal('0')), ".4f") if material else "0.0000",
                        hrd_qty=format(r_info.get('HRD', Decimal('0')), ".4f") if material else "0.0000",
                        qad_qty=format(r_info.get('QAD', Decimal('0')), ".4f") if material else "0.0000",
                        total_request_qty=format(direct_req_qty, ".4f") if material else "0.0000",
                        total_requirement_qty=format(eff_total_qty, ".4f"),
                        demand_source_type=row_demand_type,
                        unit_conflict=r_info.get('has_unit_conflict', False) if material else False,
                        unit_conflict_details=r_info.get('unit_conflict_details') if material else None,
                    )
                )

            for error in errors:
                plant, product, material = error.plant, error.product, error.consumable
                mat_code = material.code.strip().upper() if material and material.code else ""
                matching_mrrs = mrr_by_code.get(mat_code, [])
                grn_rec_qty = Decimal("0.0")
                cls_stk = Decimal("0.0")
                mrr_file = None
                mrr_inv = None
                mrr_dt = None
                mrr_sync = None
                if matching_mrrs:
                    plant_k = _normalize_plant_identifier(plant.name if plant else None)
                    matched_mrr = next((m for m in matching_mrrs if _normalize_plant_identifier(m.plant_id or m.plant) == plant_k), matching_mrrs[0])
                    grn_rec_qty = matched_mrr.grn_received_qty or Decimal("0.0")
                    cls_stk = matched_mrr.closing_stock if matched_mrr.closing_stock is not None else grn_rec_qty
                    mrr_file = matched_mrr.grn_source_file
                    mrr_inv = matched_mrr.invoice_no
                    mrr_dt = matched_mrr.grn_date
                    mrr_sync = matched_mrr.last_synced_at

                results.append(
                    RequirementWorkspaceRecord(
                        id=str(error.id),
                        plan_id=str(version.id),
                        planning_period=version.planning_period,
                        revision=version.revision_label,
                        part_name=product.name if product else "Unresolved",
                        part_number=(product.part_number or product.code) if product else "Unresolved",
                        consumable_code=material.code if material else "",
                        consumable_name=material.name if material else error.error_message,
                        process_name="Unresolved",
                        part_thickness="0.0000",
                        process_count=1,
                        production_order_qty=format(error.prd_order_item.planned_quantity, '.4f') if error.prd_order_item else "Unavailable",
                        scheduled_consumable_qty="Unavailable",
                        plant=plant.name if plant else "Unresolved",
                        process="Unresolved",
                        description=error.error_message,
                        unit="",
                        required_qty="Unavailable",
                        stock_qty="Unavailable",
                        shortage_qty="Unavailable",
                        po_pending_qty="Unavailable",
                        msl="Unavailable",
                        status="Configuration required",
                        remarks=error.error_code,
                        grn_received_qty=format(grn_rec_qty, ".4f"),
                        closing_stock=format(cls_stk if cls_stk > Decimal("0") else grn_rec_qty, ".4f"),
                        last_synced_at=mrr_sync,
                        grn_source_file=mrr_file,
                        invoice_no=mrr_inv,
                        grn_date=mrr_dt,
                        created_at=error.created_at,
                    )
                )

            # Include standalone REQUEST / AUXILIARY items (including AUXILIARY_ONLY items
            # whose CalculatedRequirement rows were suppressed above).
            req_cons_list = session.scalars(select(Consumable).where(Consumable.id.in_(list(req_map.keys())))).all() if req_map else []
            req_cons_by_id = {c.id: c for c in req_cons_list}
            for cons_id, r_info in req_map.items():
                if cons_id in emitted_prod_cons_ids:
                    continue
                mat = req_cons_by_id.get(cons_id)
                if not mat:
                    continue
                norm_mat_code = normalize_item_id_key(mat.code)
                item_policy = policy_by_item.get(norm_mat_code, "AUTO")
                direct_req_qty, aux_qty = _split_request_streams(r_info)
                approved_add = _approved_add_qty(norm_mat_code, direct_req_qty)

                # Separate AUXILIARY vs direct PLANT/DEPARTMENT demand under effective policy.
                # NEVER divide REQUEST or AUXILIARY quantities by output_per_unit.
                if item_policy == "AUXILIARY_ONLY":
                    inc_req = approved_add if approved_add is not None else Decimal("0")
                    inc_aux = aux_qty
                    eff = inc_aux + inc_req
                    demand_type = "AUXILIARY"
                    row_part_name = "Auxiliary Pipeline Consumables"
                    row_part_num = "AUXILIARY"
                    row_proc = "Auxiliary Calculation"
                    row_remarks = "Effective auxiliary demand (raw plant/dept requests suppressed by AUXILIARY_ONLY)"
                elif item_policy == "REQUEST_ONLY":
                    inc_req = direct_req_qty
                    inc_aux = Decimal("0")
                    eff = inc_req
                    demand_type = "REQUEST"
                    row_part_name = "Plant / Department Consumables"
                    row_part_num = "REQUEST"
                    row_proc = "Department Request"
                    row_remarks = "Submitted plant/department requests (REQUEST_ONLY)"
                elif item_policy == "PRODUCTION_ONLY":
                    inc_req = approved_add if approved_add is not None else Decimal("0")
                    inc_aux = Decimal("0")
                    eff = inc_req
                    demand_type = "PRODUCTION"
                    row_part_name = "Plant / Department Consumables"
                    row_part_num = "PRODUCTION_ONLY"
                    row_proc = "Production Norm"
                    row_remarks = "Unapproved plant/dept requests suppressed by PRODUCTION_ONLY"
                else:
                    inc_req = approved_add if approved_add is not None else direct_req_qty
                    inc_aux = aux_qty
                    eff = inc_aux + inc_req
                    if inc_aux > Decimal("0") and inc_req == Decimal("0"):
                        demand_type = "AUXILIARY"
                        row_part_name = "Auxiliary Pipeline Consumables"
                        row_part_num = "AUXILIARY"
                        row_proc = "Auxiliary Calculation"
                        row_remarks = "Auxiliary calculated demand"
                    else:
                        demand_type = "REQUEST"
                        row_part_name = "Plant / Department Consumables"
                        row_part_num = "REQUEST"
                        row_proc = "Department Request"
                        row_remarks = "Submitted plant/department requests"

                if eff <= Decimal("0") and not show_all:
                    continue

                if has_stock_statement and norm_mat_code:
                    cons_stock, row_shortage = _allocate_stock_shortage(norm_mat_code, eff)
                    stock_str = format(cons_stock, ".4f")
                    shortage_str = format(row_shortage, ".4f")
                else:
                    stock_str = "0.0000"
                    shortage_str = format(max(Decimal("0"), eff), ".4f")

                tl = mat.output_per_unit
                results.append(
                    RequirementWorkspaceRecord(
                        id=f"REQ:{version.id}:{cons_id}",
                        plan_id=str(version.id),
                        planning_period=version.planning_period,
                        planning_month=m_val,
                        planning_year=y_val,
                        revision=version.revision_label,
                        part_name=row_part_name,
                        part_number=row_part_num,
                        consumable_code=mat.code,
                        consumable_name=mat.name,
                        process_name=row_proc,
                        part_thickness="0.0000",
                        process_count=1,
                        production_order_qty="0.0000",
                        scheduled_consumable_qty=format(eff, ".4f"),
                        output_per_unit=str(int(tl) if tl == int(tl) else tl) if tl is not None else None,
                        plant="Central / All Plants",
                        process=row_proc,
                        description=mat.name,
                        unit=mat.purchasing_unit or "NOS",
                        required_qty=format(eff, ".4f"),
                        stock_qty=stock_str,
                        shortage_qty=shortage_str,
                        po_pending_qty="0.0000",
                        msl="0.0000",
                        status="Calculated",
                        remarks=row_remarks,
                        production_qty="0.0000",
                        plant_1_qty=format(r_info.get('P1', Decimal('0')), ".4f"),
                        plant_2_qty=format(r_info.get('P2', Decimal('0')), ".4f"),
                        plant_3_qty=format(r_info.get('P3', Decimal('0')), ".4f"),
                        plant_4_qty=format(r_info.get('P4', Decimal('0')), ".4f"),
                        plant_5_qty=format(r_info.get('P5', Decimal('0')), ".4f"),
                        tool_room_qty=format(r_info.get('TOOL_ROOM', Decimal('0')), ".4f"),
                        pmd_qty=format(r_info.get('PMD', Decimal('0')), ".4f"),
                        sales_qty=format(r_info.get('SALES', Decimal('0')), ".4f"),
                        npd_qty=format(r_info.get('NPD', Decimal('0')), ".4f"),
                        hrd_qty=format(r_info.get('HRD', Decimal('0')), ".4f"),
                        qad_qty=format(r_info.get('QAD', Decimal('0')), ".4f"),
                        total_request_qty=format(direct_req_qty, ".4f"),
                        total_requirement_qty=format(eff, ".4f"),
                        demand_source_type=demand_type,
                        unit_conflict=r_info.get('has_unit_conflict', False),
                        unit_conflict_details=r_info.get('unit_conflict_details'),
                        created_at=datetime.now(timezone.utc),
                    )
                )

            # Include store receipts and standalone GRN intake items from MonthlyRequirementRecord
            added_codes = {r.consumable_code.strip().upper() for r in results if r.consumable_code}
            for m in mrr_records:
                is_store_receipt = (
                    m.process_name == "Store Receipt"
                    or bool(m.grn_source_file)
                    or (m.grn_received_qty and m.grn_received_qty > Decimal("0"))
                )
                if is_store_receipt and m.consumable_code.strip().upper() not in added_codes:
                    results.append(
                        RequirementWorkspaceRecord(
                            id=str(m.id),
                            plan_id=str(m.planning_version_id) if m.planning_version_id else str(version.id),
                            planning_period=m.planning_period,
                            planning_month=m.planning_month,
                            planning_year=m.planning_year,
                            revision=m.planning_version.revision_label if m.planning_version else version.revision_label,
                            part_name=m.part_name,
                            part_number=m.part_number,
                            consumable_code=m.consumable_code,
                            consumable_name=m.consumable_name,
                            process_name=m.process_name,
                            part_thickness=format(m.part_thickness, ".4f"),
                            process_count=m.process_count,
                            production_order_qty=format(m.production_order_qty, ".4f"),
                            scheduled_consumable_qty=format(m.scheduled_consumable_qty, ".4f"),
                            plant=m.plant,
                            process=m.process_name,
                            description=m.consumable_name,
                            unit=m.unit,
                            required_qty=format(m.scheduled_consumable_qty, ".4f"),
                            stock_qty=format(m.stock_qty, ".4f"),
                            shortage_qty=format(m.shortage_qty, ".4f"),
                            po_pending_qty=format(m.po_pending_qty, ".4f"),
                            msl=format(m.msl, ".4f"),
                            status=m.status,
                            remarks=m.remarks,
                            opening_stock=format(getattr(m, "opening_stock", Decimal("0.0")), ".4f"),
                            grn_received_qty=format(getattr(m, "grn_received_qty", Decimal("0.0")), ".4f"),
                            consumed_qty=format(getattr(m, "consumed_qty", Decimal("0.0")), ".4f"),
                            closing_stock=format(getattr(m, "closing_stock", Decimal("0.0")), ".4f"),
                            gross_requirement=format(getattr(m, "gross_requirement", Decimal("0.0")), ".4f"),
                            net_order_requirement=format(getattr(m, "net_order_requirement", Decimal("0.0")), ".4f"),
                            last_synced_at=m.last_synced_at,
                            grn_source_file=m.grn_source_file,
                            invoice_no=m.invoice_no,
                            grn_date=m.grn_date,
                            created_at=m.created_at,
                            updated_at=m.updated_at,
                        )
                    )
                    added_codes.add(m.consumable_code.strip().upper())

    # Filter predicate
    def matches(record: RequirementWorkspaceRecord) -> bool:
        if not show_all:
            try:
                tot_req = Decimal(str(record.total_requirement_qty or record.required_qty or '0'))
            except Exception:
                tot_req = Decimal('0')
            has_stock_problem = False
            try:
                if record.stock_qty not in ('Unavailable', None):
                    stk = Decimal(str(record.stock_qty))
                    msl = Decimal(str(record.msl)) if record.msl not in ('Unavailable', None) else Decimal('0')
                    if stk < 0 or stk < msl:
                        has_stock_problem = True
            except Exception:
                has_stock_problem = True
            if tot_req <= Decimal('0') and not has_stock_problem:
                return False
        if plant_filter and plant_filter.upper() != "ALL" and plant_filter.lower() not in record.plant.lower():
            return False
        if consumable_filter and consumable_filter.upper() != "ALL":
            if (
                consumable_filter.lower() not in record.consumable_code.lower()
                and consumable_filter.lower() not in record.consumable_name.lower()
            ):
                return False
        if status_filter and status_filter.upper() != "ALL" and status_filter.lower() not in record.status.lower():
            return False
        if search:
            q = search.lower()
            fields = [
                record.part_name,
                record.part_number,
                record.consumable_code,
                record.consumable_name,
                record.process_name,
                record.plant,
                record.status,
                record.remarks or "",
            ]
            if not any(q in f.lower() for f in fields):
                return False
        return True

    return [r for r in results if matches(r)]


def load_workspace_view(session, month, year, *, plant=None, consumable=None, status=None, search=None, show_all: bool = False):
    """Use one authenticated request/connection for a period's metadata and rows."""
    meta = get_monthly_plan_metadata(session, month, year)
    records = calculate_workspace_requirements(session, month=month, year=year,
        plant_filter=plant, consumable_filter=consumable, status_filter=status, search=search, show_all=show_all)
    all_cons_count = session.scalar(select(func.count(Consumable.id)).where(Consumable.is_active == True)) or 0
    meta.total_items_count = all_cons_count
    meta.listed_items_count = len(records)
    return {'plan_metadata': meta, 'records': records}


def _normalize_header(hdr: Any) -> str:
    if hdr is None:
        return ""
    text = str(hdr).strip().lower()
    import re
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def inspect_excel_file(
    file_bytes: bytes, filename: str, month: int, year: int, session
) -> RequirementExcelInspectResponse:
    planning_period = f"{year:04d}-{month:02d}"

    try:
        wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
    except Exception as e:
        raise ApplicationError("INVALID_EXCEL_FILE", f"Could not read Excel file: {str(e)}", 400)

    # Pick the best worksheet (skip chartsheets or empty sheets)
    ws = None
    for sheet in wb.worksheets:
        if getattr(sheet, "sheet_type", "worksheet") == "chartsheet":
            continue
        if sheet.max_row and sheet.max_row > 1:
            ws = sheet
            break
    if ws is None:
        ws = wb.active

    if not ws:
        raise ApplicationError("EMPTY_WORKBOOK", "The Excel workbook has no usable worksheets.", 400)

    # Column mapping aliases (matched against normalized lowercase strings)
    ALIAS_MAP = {
        "part_name": [
            "used for part name",
            "used for part",
            "used for",
            "part name",
            "component name",
            "product name",
        ],
        "part_number": [
            "used part no production order",
            "used part no",
            "used part number",
            "part no",
            "part number",
            "production order",
            "product code",
        ],
        "consumable_code": [
            "consumable item id",
            "consumable item code",
            "consumable code",
            "item id",
            "item code",
            "consumable id",
        ],
        "consumable_name": [
            "consumable name",
            "description",
            "item description",
            "material name",
            "consumable description",
        ],
        "process_name": [
            "process name",
            "process",
            "operation",
            "operation name",
        ],
        "part_thickness": [
            "part thickness mm",
            "part thickness",
            "thickness mm",
            "thickness",
            "thk",
        ],
        "process_count": [
            "number of processes",
            "number of process",
            "no of processes",
            "process count",
            "processes",
        ],
        "production_order_qty": [
            "production order for selected month",
            "production order qty",
            "production order quantity",
            "production order",
            "monthly production order",
            "planned quantity",
            "planned qty",
            "production qty",
        ],
        "scheduled_consumable_qty": [
            "scheduled consumable quantity for selected month",
            "scheduled consumable qty",
            "scheduled quantity",
            "scheduled qty",
            "required qty",
            "calculated qty",
        ],
    }

    # Locate the header row (search rows 1 to 5)
    header_row_idx = None
    col_mapping: dict[str, int] = {}  # field_name -> 0-indexed column

    for r_idx in range(1, min(6, ws.max_row + 1)):
        row_vals = [_normalize_header(cell.value) for cell in ws[r_idx]]
        # Pass 1: exact matches
        matches: dict[str, int] = {}
        for c_idx, val in enumerate(row_vals):
            if not val:
                continue
            for field, aliases in ALIAS_MAP.items():
                if field in matches:
                    continue
                if any(alias == val for alias in aliases):
                    matches[field] = c_idx

        # Pass 2: substring matches for remaining fields
        for c_idx, val in enumerate(row_vals):
            if not val:
                continue
            for field, aliases in ALIAS_MAP.items():
                if field in matches:
                    continue
                if any(alias in val for alias in aliases if len(alias) >= 10):
                    matches[field] = c_idx

        # If we matched at least 2 distinct primary columns, consider this the header row
        if len(matches) >= 3 or ("part_name" in matches and "consumable_code" in matches):
            header_row_idx = r_idx
            col_mapping = matches
            break

    errors: list[RequirementRowError] = []
    if not header_row_idx:
        # Check row 1 directly as fallback with exact then substring
        row_vals = [_normalize_header(cell.value) for cell in ws[1]]
        for c_idx, val in enumerate(row_vals):
            for field, aliases in ALIAS_MAP.items():
                if field not in col_mapping and any(alias == val for alias in aliases):
                    col_mapping[field] = c_idx
        for c_idx, val in enumerate(row_vals):
            for field, aliases in ALIAS_MAP.items():
                if field not in col_mapping and any(alias in val for alias in aliases if len(alias) >= 10):
                    col_mapping[field] = c_idx
        header_row_idx = 1

    # Validate essential headers
    if "part_name" not in col_mapping and "part_number" not in col_mapping:
        errors.append(
            RequirementRowError(
                row_number=header_row_idx,
                column_name="Used For – Part Name / Part Number",
                error_description="Missing component header ('Used For – Part Name' or 'Used Part No.')",
            )
        )
    if "consumable_code" not in col_mapping and "consumable_name" not in col_mapping:
        errors.append(
            RequirementRowError(
                row_number=header_row_idx,
                column_name="Consumable Item ID / Name",
                error_description="Missing consumable header ('Consumable Item ID' or 'Consumable Name')",
            )
        )
    if "production_order_qty" not in col_mapping:
        errors.append(
            RequirementRowError(
                row_number=header_row_idx,
                column_name="Production Order for Selected Month",
                error_description="Missing production order quantity header ('Production Order for Selected Month')",
            )
        )

    # Read and validate rows
    preview_rows: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    total_data_rows = 0
    valid_data_rows = 0

    for r_idx in range(header_row_idx + 1, ws.max_row + 1):
        raw_row = [cell.value for cell in ws[r_idx]]
        if not any(v is not None and str(v).strip() != "" for v in raw_row):
            continue  # skip completely blank rows

        total_data_rows += 1
        row_errors: list[str] = []

        def get_val(field: str, default: Any = "") -> Any:
            c = col_mapping.get(field)
            if c is not None and c < len(raw_row):
                val = raw_row[c]
                return val if val is not None else default
            return default

        p_name = str(get_val("part_name", "")).strip()
        p_num = str(get_val("part_number", "")).strip()
        c_code = str(get_val("consumable_code", "")).strip()
        c_name = str(get_val("consumable_name", "")).strip()
        proc_name = str(get_val("process_name", "")).strip() or "Standard Process"
        raw_thick = get_val("part_thickness", 0)
        raw_proc_count = get_val("process_count", 1)
        raw_prod_qty = get_val("production_order_qty", 0)
        raw_sched_qty = get_val("scheduled_consumable_qty", 0)

        # 1. Component validation
        if not p_name and not p_num:
            row_errors.append("Both Part Name and Part Number are empty.")
            errors.append(
                RequirementRowError(
                    row_number=r_idx,
                    column_name="Used For – Part Name",
                    error_description="Part Name or Part Number is required.",
                )
            )
        if not p_name:
            p_name = p_num
        if not p_num:
            p_num = p_name

        # 2. Consumable validation
        if not c_code and not c_name:
            row_errors.append("Both Consumable ID and Consumable Name are empty.")
            errors.append(
                RequirementRowError(
                    row_number=r_idx,
                    column_name="Consumable Item ID",
                    error_description="Consumable Item ID or Consumable Name is required.",
                )
            )
        if not c_code:
            c_code = c_name
        if not c_name:
            c_name = c_code

        # 3. Production Order Qty validation
        try:
            prod_qty_dec = Decimal(str(raw_prod_qty).replace(",", "").strip() or "0")
            if prod_qty_dec <= Decimal("0"):
                row_errors.append("Production Order quantity must be greater than zero.")
                errors.append(
                    RequirementRowError(
                        row_number=r_idx,
                        column_name="Production Order for Selected Month",
                        error_description=f"Quantity must be positive (got '{raw_prod_qty}').",
                    )
                )
        except (InvalidOperation, ValueError):
            prod_qty_dec = Decimal("0")
            row_errors.append(f"Invalid numeric value '{raw_prod_qty}' for Production Order quantity.")
            errors.append(
                RequirementRowError(
                    row_number=r_idx,
                    column_name="Production Order for Selected Month",
                    error_description=f"Cannot parse '{raw_prod_qty}' as a number.",
                )
            )

        # 4. Thickness validation
        try:
            thick_dec = Decimal(str(raw_thick).replace(",", "").strip() or "0")
            if thick_dec < Decimal("0"):
                row_errors.append("Part thickness cannot be negative.")
                errors.append(
                    RequirementRowError(
                        row_number=r_idx,
                        column_name="Part Thickness (mm)",
                        error_description="Thickness cannot be negative.",
                    )
                )
        except (InvalidOperation, ValueError):
            thick_dec = Decimal("0")
            errors.append(
                RequirementRowError(
                    row_number=r_idx,
                    column_name="Part Thickness (mm)",
                    error_description=f"Cannot parse thickness '{raw_thick}' as a number.",
                )
            )

        # 5. Process count validation
        try:
            p_count_int = int(Decimal(str(raw_proc_count).replace(",", "").strip() or "1"))
            if p_count_int < 1:
                row_errors.append("Process count must be at least 1.")
                errors.append(
                    RequirementRowError(
                        row_number=r_idx,
                        column_name="Number of Processes",
                        error_description="Number of Processes must be 1 or more.",
                    )
                )
        except (InvalidOperation, ValueError):
            p_count_int = 1
            errors.append(
                RequirementRowError(
                    row_number=r_idx,
                    column_name="Number of Processes",
                    error_description=f"Cannot parse '{raw_proc_count}' as an integer.",
                )
            )

        # 6. Scheduled quantity validation (optional)
        try:
            sched_qty_dec = Decimal(str(raw_sched_qty).replace(",", "").strip() or "0")
        except (InvalidOperation, ValueError):
            sched_qty_dec = Decimal("0")

        # 7. Duplicate row check
        dup_key = f"{p_num.upper()}:{c_code.upper()}:{proc_name.upper()}"
        if dup_key in seen_keys:
            errors.append(
                RequirementRowError(
                    row_number=r_idx,
                    column_name="Row Duplicate",
                    error_description=f"Duplicate entry for Part '{p_num}', Consumable '{c_code}', and Process '{proc_name}'.",
                )
            )
        else:
            seen_keys.add(dup_key)

        is_valid = len(row_errors) == 0
        if is_valid:
            valid_data_rows += 1

        preview_rows.append(
            {
                "row_index": r_idx,
                "part_name": p_name,
                "part_number": p_num,
                "consumable_code": c_code,
                "consumable_name": c_name,
                "process_name": proc_name,
                "part_thickness": format(thick_dec, ".4f"),
                "process_count": p_count_int,
                "production_order_qty": format(prod_qty_dec, ".4f"),
                "scheduled_consumable_qty": format(sched_qty_dec, ".4f"),
                "is_valid": is_valid,
                "errors": row_errors,
            }
        )

    # Check if plan already exists for this period
    existing_plan = session.scalar(
        select(PlanningVersion)
        .where(PlanningVersion.planning_period == planning_period)
        .limit(1)
    ) if session else None

    return RequirementExcelInspectResponse(
        filename=filename,
        total_rows=total_data_rows,
        valid_rows=valid_data_rows,
        error_count=len(errors),
        planning_month=month,
        planning_year=year,
        planning_period=planning_period,
        plan_already_exists=existing_plan is not None,
        errors=errors,
        preview_rows=preview_rows,
    )


def import_monthly_requirements(
    session, current_user_id: UUID, req: RequirementImportRequest
) -> tuple[int, MonthlyPlanMetadata]:
    """Saves inspected monthly requirement records in a single transactional unit."""
    planning_period = f"{req.planning_year:04d}-{req.planning_month:02d}"

    # Check existing version
    existing_version = session.scalar(
        select(PlanningVersion)
        .where(PlanningVersion.planning_period == planning_period)
        .order_by(PlanningVersion.version_number.desc())
        .with_for_update()
    )

    from app.services import basic_planning
    if existing_version and basic_planning.is_central_version(session, existing_version.id):
        raise ApplicationError('CENTRAL_PRODUCTION_PLAN',
            'This month uses production-based requirements. Update Production for sale or Consumption Norms, then recalculate; do not replace it with a separate requirement upload.', 409)

    if existing_version and not req.overwrite:
        raise ApplicationError(
            "PLAN_ALREADY_EXISTS",
            f"A monthly requirement plan already exists for {planning_period}. Please confirm to replace/update.",
            status_code=409,
        )

    # If overwrite/update
    if existing_version and req.overwrite:
        new_version_num = existing_version.version_number + 1
        new_revision_label = f"R{new_version_num}"
        # Archive previous records
        session.query(MonthlyRequirementRecord).filter(
            MonthlyRequirementRecord.planning_version_id == existing_version.id
        ).update({"is_deleted": True}, synchronize_session=False)

        version = PlanningVersion(
            planning_period=planning_period,
            version_number=new_version_num,
            revision_label=new_revision_label,
            source_filename=req.source_filename,
            status="DRAFT",
            created_by=existing_version.created_by,
            created_at=existing_version.created_at,
            updated_at=datetime.now(timezone.utc),
            updated_by=current_user_id,
            planning_month=req.planning_month,
            planning_year=req.planning_year,
        )
        session.add(version)
        session.flush()
    else:
        version = PlanningVersion(
            planning_period=planning_period,
            version_number=0,
            revision_label="R0",
            source_filename=req.source_filename,
            status="DRAFT",
            created_by=current_user_id,
            created_at=datetime.now(timezone.utc),
            updated_at=None,
            updated_by=None,
            planning_month=req.planning_month,
            planning_year=req.planning_year,
        )
        session.add(version)
        session.flush()

    inserted_count = 0
    for idx, item in enumerate(req.records, start=1):
        p_name = str(item.get("part_name", "")).strip()
        p_num = str(item.get("part_number", "")).strip() or p_name
        c_code = str(item.get("consumable_code", "")).strip()
        c_name = str(item.get("consumable_name", "")).strip() or c_code
        proc_name = str(item.get("process_name", "Standard Process")).strip()

        try:
            prod_qty = Decimal(str(item.get("production_order_qty", "0")).replace(",", ""))
        except Exception:
            prod_qty = Decimal("0")

        try:
            sched_qty = Decimal(str(item.get("scheduled_consumable_qty", "0")).replace(",", ""))
        except Exception:
            sched_qty = Decimal("0")

        try:
            thk = Decimal(str(item.get("part_thickness", "0")).replace(",", ""))
        except Exception:
            thk = Decimal("0")

        try:
            p_cnt = int(str(item.get("process_count", "1")))
        except Exception:
            p_cnt = 1

        rec = MonthlyRequirementRecord(
            planning_version_id=version.id,
            planning_period=planning_period,
            planning_month=req.planning_month,
            planning_year=req.planning_year,
            row_index=idx,
            part_name=p_name,
            part_number=p_num,
            consumable_code=c_code,
            consumable_name=c_name,
            process_name=proc_name,
            part_thickness=thk,
            process_count=p_cnt,
            production_order_qty=prod_qty,
            scheduled_consumable_qty=sched_qty,
            unit=str(item.get("unit", "NOS")),
            plant=str(item.get("plant", "Plant 1")),
            status="DRAFT",
            remarks=item.get("remarks"),
            created_by=current_user_id,
        )
        session.add(rec)
        inserted_count += 1

    # Record Audit Log
    session.add(
        AuditLog(
            actor_id=current_user_id,
            action="IMPORT",
            entity_type="planning_versions",
            entity_id=version.id,
            old_values=None,
            new_values={
                "planning_period": planning_period,
                "filename": req.source_filename,
                "inserted_count": inserted_count,
                "revision": version.revision_label,
            },
            reason="Imported monthly consumable requirement records from Excel",
        )
    )

    session.commit()
    meta = get_monthly_plan_metadata(session, req.planning_month, req.planning_year)
    return inserted_count, meta


def batch_update_requirements(
    session, current_user_id: UUID, req: RequirementBatchUpdateRequest
) -> RequirementBatchUpdateResponse:
    """Updates permitted spreadsheet fields in a single database transaction."""
    if not req.records:
        raise ApplicationError("EMPTY_UPDATE", "No records provided for update.", 400)

    updated_count = 0
    affected_version_ids = set()
    sample_version = None

    for item in req.records:
        rec = session.get(MonthlyRequirementRecord, UUID(item.id))
        if not rec or rec.is_deleted:
            continue

        if item.production_order_qty is not None:
            try:
                rec.production_order_qty = Decimal(item.production_order_qty.replace(",", ""))
            except Exception:
                pass

        if item.part_thickness is not None:
            try:
                rec.part_thickness = Decimal(item.part_thickness.replace(",", ""))
            except Exception:
                pass

        if item.process_count is not None:
            rec.process_count = int(item.process_count)

        if item.remarks is not None:
            rec.remarks = item.remarks

        rec.updated_at = datetime.now(timezone.utc)
        if rec.planning_version_id:
            affected_version_ids.add(rec.planning_version_id)
        updated_count += 1

    now = datetime.now(timezone.utc)
    for v_id in affected_version_ids:
        v = session.get(PlanningVersion, v_id)
        if v:
            v.updated_at = now
            v.updated_by = current_user_id
            sample_version = v

    if sample_version:
        session.add(
            AuditLog(
                actor_id=current_user_id,
                action="UPDATE",
                entity_type="planning_versions",
                entity_id=sample_version.id,
                old_values=None,
                new_values={"updated_count": updated_count},
                reason="Batch updated spreadsheet fields in monthly requirements",
            )
        )

    session.commit()

    # Retrieve fresh metadata and records
    month = sample_version.planning_month if sample_version and sample_version.planning_month else None
    year = sample_version.planning_year if sample_version and sample_version.planning_year else None
    period = sample_version.planning_period if sample_version else None

    refreshed_records = calculate_workspace_requirements(session, month=month, year=year, planning_period=period)
    meta = get_monthly_plan_metadata(session, month or 1, year or 2026) if month and year else MonthlyPlanMetadata()

    return RequirementBatchUpdateResponse(
        message=f"Successfully updated {updated_count} record(s).",
        updated_count=updated_count,
        records=refreshed_records,
        plan_metadata=meta,
    )


def delete_requirement_record(
    session, record_id: UUID, current_user_id: UUID, reason: Optional[str] = None
) -> None:
    rec = session.get(MonthlyRequirementRecord, record_id)
    if not rec or rec.is_deleted:
        raise ApplicationError("RECORD_NOT_FOUND", "Requirement record not found.", 404)

    rec.is_deleted = True
    now = datetime.now(timezone.utc)
    rec.updated_at = now

    if rec.planning_version_id:
        v = session.get(PlanningVersion, rec.planning_version_id)
        if v:
            v.updated_at = now
            v.updated_by = current_user_id

    session.add(
        AuditLog(
            actor_id=current_user_id,
            action="DELETE",
            entity_type="monthly_requirement_records",
            entity_id=record_id,
            old_values={"part_number": rec.part_number, "consumable_code": rec.consumable_code},
            new_values={"is_deleted": True},
            reason=reason or "Deleted single requirement record",
        )
    )
    session.commit()


def bulk_delete_requirement_records(
    session, record_ids: list[UUID], current_user_id: UUID, reason: Optional[str] = None
) -> tuple[int, Optional[MonthlyPlanMetadata]]:
    if not record_ids:
        return 0, None

    deleted_count = 0
    affected_version_ids = set()
    sample_version = None
    now = datetime.now(timezone.utc)

    for r_id in record_ids:
        rec = session.get(MonthlyRequirementRecord, r_id)
        if not rec or rec.is_deleted:
            continue
        rec.is_deleted = True
        rec.updated_at = now
        if rec.planning_version_id:
            affected_version_ids.add(rec.planning_version_id)
        deleted_count += 1

    for v_id in affected_version_ids:
        v = session.get(PlanningVersion, v_id)
        if v:
            v.updated_at = now
            v.updated_by = current_user_id
            sample_version = v

    if sample_version:
        session.add(
            AuditLog(
                actor_id=current_user_id,
                action="BULK_DELETE",
                entity_type="planning_versions",
                entity_id=sample_version.id,
                old_values=None,
                new_values={"deleted_count": deleted_count},
                reason=reason or f"Bulk deleted {deleted_count} requirement records",
            )
        )

    session.commit()

    meta = None
    if sample_version and sample_version.planning_month and sample_version.planning_year:
        meta = get_monthly_plan_metadata(session, sample_version.planning_month, sample_version.planning_year)

    return deleted_count, meta


def recalculate_monthly_requirements(
    session, current_user_id: UUID, month: int, year: int, as_of_date: date | None = None
) -> RequirementRecalculateResponse:
    """Deterministically recalculates consumable requirements using approved formulas."""
    planning_period = f"{year:04d}-{month:02d}"

    version = session.scalar(
        select(PlanningVersion)
        .where(PlanningVersion.planning_period == planning_period)
        .order_by(PlanningVersion.version_number.desc())
        .with_for_update()
    )

    if not version:
        raise ApplicationError(
            "PLAN_NOT_FOUND",
            f"No monthly requirement plan exists for {planning_period}. Please upload an Excel sheet first.",
            404,
        )

    from app.services import basic_planning
    if basic_planning.is_central_version(session, version.id):
        from app.schemas.requirements import CalculationRunRequest
        if as_of_date is None:
            raise ApplicationError('CALCULATION_DATE_REQUIRED', 'Select a calculation date before recalculating the central plan.', 422)
        result = basic_planning.calculate(session, CalculationRunRequest(planning_version_id=version.id, as_of_date=as_of_date), current_user_id)
        records = calculate_workspace_requirements(session, month=month, year=year)
        return RequirementRecalculateResponse(
            message=f"Production-based requirements updated: {result.successful_requirements_count} lines; {result.error_count} configuration issues.",
            record_count=len(records), critical_shortages=0, low_stock=0, records=records,
            plan_metadata=get_monthly_plan_metadata(session, month, year))

    records = session.scalars(
        select(MonthlyRequirementRecord).where(
            MonthlyRequirementRecord.planning_version_id == version.id,
            MonthlyRequirementRecord.is_deleted == False,  # noqa: E712
        )
    ).all()

    if not records:
        raise ApplicationError(
            "NO_RECORDS_TO_CALCULATE",
            f"No records found in plan for {planning_period}.",
            400,
        )

    # Deterministic calculation using approved rules
    critical_count = 0
    low_count = 0

    for rec in records:
        # Find approved consumption norm by consumable_code
        norm = session.scalar(
            select(ConsumptionNorm)
            .join(Consumable, ConsumptionNorm.consumable_id == Consumable.id)
            .where(
                func.upper(Consumable.code) == rec.consumable_code.strip().upper(),
                ConsumptionNorm.is_active == True,  # noqa: E712
            )
            .limit(1)
        )

        if norm:
            rule_type = RuleType(norm.rule_type)
            params = dict(norm.parameters)

            if rule_type == RuleType.PRODUCTION_RATE:
                if "rate" not in params and "usage_rate" in params:
                    params["rate"] = params["usage_rate"]
                elif "rate" not in params and "consumption_rate" in params:
                    params["rate"] = params["consumption_rate"]
            elif rule_type == RuleType.AREA_COVERAGE:
                if "coverage" not in params and "coverage_sqft_per_unit" in params:
                    params["coverage"] = params["coverage_sqft_per_unit"]
                if "area_per_unit" not in params and "area_per_unit_sqft" in params:
                    params["area_per_unit"] = params["area_per_unit_sqft"]
            elif rule_type == RuleType.TOOL_LIFE:
                if "tool_life" not in params and "tool_life_strokes" in params:
                    params["tool_life"] = params["tool_life_strokes"]
                params.setdefault("number_of_operations", Decimal(str(rec.process_count or 1)))

            # Injected variables for formulas requiring thickness or process count
            if rec.part_thickness and rec.part_thickness > Decimal("0"):
                params.setdefault("thickness", float(rec.part_thickness))
            if rec.process_count and rec.process_count > 1:
                params.setdefault("processes", rec.process_count)

            rule_input = RuleCalculationInput(
                rule_type=rule_type,
                rule_version=norm.version,
                production_quantity=rec.production_order_qty,
                parameters=params,
                rounding_policy=RoundingPolicy.parse(norm.rounding_policy),
                rounding_precision=norm.rounding_precision,
                unit=rec.unit,
            )

            try:
                calc_res = evaluate_rule(rule_input)
                rec.scheduled_consumable_qty = calc_res.final_calculated_requirement
                rec.status = "Calculated"
                rec.remarks = f"Calculated: {rule_type.value}"
            except (RuleDomainError, Exception) as e:
                rec.status = "Configuration required"
                rec.remarks = f"Calculation error: {str(e)}"
        else:
            # Fallback: if no explicit norm configured in consumption_norms, flag for review
            rec.status = "Configuration required"
            rec.remarks = f"No active Consumption Norm configured for '{rec.consumable_code}'"

        # Calculate shortage
        shortage = max(Decimal("0"), rec.scheduled_consumable_qty - (rec.stock_qty + rec.po_pending_qty))
        rec.shortage_qty = shortage
        if shortage > Decimal("0"):
            if rec.stock_qty <= Decimal("0"):
                rec.status = "Critical shortage"
                critical_count += 1
            else:
                rec.status = "Low"
                low_count += 1

        rec.updated_at = datetime.now(timezone.utc)

    # Touch version status & modified timestamps
    now = datetime.now(timezone.utc)
    version.calculated_at = now
    version.status = "CALCULATED"
    version.updated_at = now
    version.updated_by = current_user_id

    # Record Audit Log
    session.add(
        AuditLog(
            actor_id=current_user_id,
            action="CALCULATE",
            entity_type="planning_versions",
            entity_id=version.id,
            old_values=None,
            new_values={
                "planning_period": planning_period,
                "recalculated_count": len(records),
                "critical_shortages": critical_count,
            },
            reason="Recalculated monthly requirements with deterministic rules",
        )
    )

    session.commit()

    refreshed = calculate_workspace_requirements(session, month=month, year=year)
    meta = get_monthly_plan_metadata(session, month, year)

    return RequirementRecalculateResponse(
        message=f"Recalculation complete for {planning_period}. Processed {len(records)} records.",
        record_count=len(records),
        critical_shortages=critical_count,
        low_stock=low_count,
        records=refreshed,
        plan_metadata=meta,
    )


def export_requirements_excel(
    session,
    month: Optional[int] = None,
    year: Optional[int] = None,
    planning_period: Optional[str] = None,
    plant_filter: Optional[str] = None,
    consumable_filter: Optional[str] = None,
    status_filter: Optional[str] = None,
    search: Optional[str] = None,
    record_ids: Optional[list[str]] = None,
    show_all: bool = False,
) -> bytes:
    records = calculate_workspace_requirements(
        session,
        month=month,
        year=year,
        planning_period=planning_period,
        plant_filter=plant_filter,
        consumable_filter=consumable_filter,
        status_filter=status_filter,
        search=search,
        show_all=show_all,
    )
    if record_ids:
        records = [r for r in records if r.id in record_ids]

    period_str = planning_period or (f"{year:04d}-{month:02d}" if month and year else "All Periods")
    month_name = calendar.month_name[month] if month and 1 <= month <= 12 else ""
    period_label = f"{month_name} {year}" if month_name and year else period_str

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Consumable Requirements"

    # Color palette
    navy_fill = PatternFill(start_color="1B3A5C", end_color="1B3A5C", fill_type="solid")
    steel_fill = PatternFill(start_color="2E5B88", end_color="2E5B88", fill_type="solid")
    gray_fill = PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")

    title_font = Font(name="Calibri", size=14, bold=True, color="1B3A5C")
    meta_font = Font(name="Calibri", size=10, italic=True, color="475569")
    group_header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    col_header_font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
    data_font = Font(name="Calibri", size=10)

    thin_border = Border(
        left=Side(style="thin", color="CBD5E1"),
        right=Side(style="thin", color="CBD5E1"),
        top=Side(style="thin", color="CBD5E1"),
        bottom=Side(style="thin", color="CBD5E1"),
    )

    # Row 1: Title
    ws.cell(row=1, column=1, value="KNL CONSUMABLE REQUIREMENTS PLANNING").font = title_font
    # Row 2: Planning Period Metadata
    ws.cell(
        row=2,
        column=1,
        value=f"Planning Period: {period_label}  |  Exported: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}  |  Records: {len(records)}",
    ).font = meta_font

    ws.row_dimensions[1].height = 24
    ws.row_dimensions[2].height = 18

    # Row 4: Group Headers
    # Col 1: #
    # Col 2-3: FOR COMPONENT (Used For - Part Name, Used Part No.)
    # Col 4-10: FOR CONSUMABLES (Consumable Item ID, Consumable Name, Process Name, Part Thickness, Number of Processes, Production Order Qty, Scheduled Consumable Qty)
    # Col 11-15: INVENTORY & STATUS (Unit, Stock Qty, Shortage Qty, Status, Remarks)

    group_row = 4
    col_row = 5

    ws.row_dimensions[group_row].height = 22
    ws.row_dimensions[col_row].height = 24

    ws.cell(row=group_row, column=1, value="")
    ws.merge_cells(start_row=group_row, start_column=2, end_row=group_row, end_column=3)
    ws.cell(row=group_row, column=2, value="FOR COMPONENT").fill = navy_fill
    ws.cell(row=group_row, column=2).font = group_header_font
    ws.cell(row=group_row, column=2).alignment = Alignment(horizontal="center", vertical="center")

    ws.merge_cells(start_row=group_row, start_column=4, end_row=group_row, end_column=12)
    ws.cell(row=group_row, column=4, value="FOR CONSUMABLES").fill = steel_fill
    ws.cell(row=group_row, column=4).font = group_header_font
    ws.cell(row=group_row, column=4).alignment = Alignment(horizontal="center", vertical="center")

    ws.merge_cells(start_row=group_row, start_column=13, end_row=group_row, end_column=17)
    ws.cell(row=group_row, column=13, value="INVENTORY & STATUS").fill = navy_fill
    ws.cell(row=group_row, column=13).font = group_header_font
    ws.cell(row=group_row, column=13).alignment = Alignment(horizontal="center", vertical="center")

    headers = [
        "#",
        "Used For – Part Name",
        "Used Part No. (Production Order)",
        "Consumable Item ID",
        "Consumable Name",
        "Process Name",
        "Part Thickness (mm)",
        "Number of Processes",
        "Production Order for Selected Month",
        "Scheduled Consumable Quantity for Selected Month",
        "Production Qty",
        "Plant 1", "Plant 2", "Plant 3", "Plant 4", "Plant 5",
        "Tool Room", "PMD", "Sales", "NPD", "HRD", "QAD",
        "Total Request Qty",
        "Total Requirement",
        "Demand Type",
        "Unit Conflict",
        "Output per Unit",
        "Required Qty",
        "Unit",
        "Stock Qty",
        "Shortage Qty",
        "Status",
        "Remarks",
    ]

    for col_num, h_text in enumerate(headers, start=1):
        cell = ws.cell(row=col_row, column=col_num, value=h_text)
        cell.fill = navy_fill if col_num in (1, 2, 3, 13, 14, 15, 16, 17) else steel_fill
        cell.font = col_header_font
        cell.border = thin_border
        cell.alignment = Alignment(
            horizontal="center" if col_num in (1, 8, 13, 16) else "right" if col_num in (7, 9, 10, 11, 12, 14, 15) else "left",
            vertical="center",
            wrap_text=True,
        )

    # Data Rows
    for r_idx, row in enumerate(records, start=1):
        current_row = col_row + r_idx
        ws.row_dimensions[current_row].height = 20

        # Numeric conversions for Excel
        def to_num(val: Any) -> float:
            try:
                return float(str(val).replace(",", "").strip())
            except Exception:
                return 0.0

        tool_life_num = None
        if row.output_per_unit:
            try:
                f = float(str(row.output_per_unit).replace(",", "").strip())
                tool_life_num = int(f) if f.is_integer() else f
            except Exception:
                tool_life_num = None

        row_data = [
            r_idx,
            row.part_name,
            row.part_number,
            row.consumable_code,
            row.consumable_name,
            row.process_name,
            to_num(row.part_thickness),
            row.process_count,
            to_num(row.production_order_qty),
            to_num(row.scheduled_consumable_qty),
            to_num(row.production_qty),
            to_num(row.plant_1_qty), to_num(row.plant_2_qty), to_num(row.plant_3_qty),
            to_num(row.plant_4_qty), to_num(row.plant_5_qty),
            to_num(row.tool_room_qty), to_num(row.pmd_qty), to_num(row.sales_qty),
            to_num(row.npd_qty), to_num(row.hrd_qty), to_num(row.qad_qty),
            to_num(row.total_request_qty),
            to_num(row.total_requirement_qty),
            row.demand_source_type,
            ("YES (" + (row.unit_conflict_details or "") + ")") if row.unit_conflict else "NO",
            tool_life_num,
            to_num(row.required_qty),
            row.unit,
            to_num(row.stock_qty),
            to_num(row.shortage_qty),
            row.status,
            row.remarks or "",
        ]

        for col_num, val in enumerate(row_data, start=1):
            cell = ws.cell(row=current_row, column=col_num, value=val)
            cell.font = data_font
            cell.border = thin_border

            if col_num == 1:
                cell.alignment = Alignment(horizontal="center", vertical="center")
            elif col_num in (7, 9, 10, 12, 14, 15):
                cell.alignment = Alignment(horizontal="right", vertical="center")
                cell.number_format = "#,##0.0000"
            elif col_num == 11:
                cell.alignment = Alignment(horizontal="right", vertical="center")
                if isinstance(val, (int, float)):
                    cell.number_format = "#,##0" if float(val).is_integer() else "#,##0.0000"
            elif col_num in (8, 13, 16):
                cell.alignment = Alignment(horizontal="center", vertical="center")
            else:
                cell.alignment = Alignment(horizontal="left", vertical="center")

    # Column widths
    for col in ws.columns:
        max_len = max(len(str(cell.value or "")) for cell in col if cell.row >= col_row)
        col_letter = get_column_letter(col[0].column)
        ws.column_dimensions[col_letter].width = max(max_len + 3, 12)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _normalize_header_key(col_name: Any) -> str:
    if col_name is None:
        return ""
    return str(col_name).strip().lower().replace(" ", "_").replace("-", "_").replace(".", "_")


def _normalize_header_slug(val: Any) -> str:
    if val is None:
        return ""
    return re.sub(r"[^a-z0-9]", "", str(val).lower())


ITEM_CODE_SLUGS = {
    "itemid", "itemcode", "partno", "partnumber", "consumableid",
    "consumablecode", "materialcode", "itemno", "item", "consumable", "material"
}

QTY_SLUGS = {
    "grnqty", "receivedqty", "acceptedqty", "billedqty", "qty",
    "receiptqty", "grnquantity", "receivedquantity", "quantity", "received", "accepted"
}

RATE_SLUGS = {
    "rate", "unitprice", "basicrate", "landedcostrate", "unitrate",
    "grnrate", "price", "cost", "unitcost", "itemrate"
}

GRN_NO_SLUGS = {
    "grnno", "grnnumber", "grnid", "docno", "documentno",
    "receiptno", "receiptnumber", "invoiceno", "invoicenum", "invoicenumber",
    "billno", "dcno", "challanno", "doc"
}

DATE_SLUGS = {
    "grndate", "date", "receiptdate", "docdate", "postingdate",
    "billdate", "invoicedate", "entrydate"
}

VENDOR_SLUGS = {
    "suppliername", "vendorname", "supplier", "vendor",
    "partyname", "party", "supplierid", "vendorid"
}

PLANT_SLUGS = {
    "plant", "plantid", "plantname", "location", "facility",
    "unitlocation", "works", "plantunit", "worklocation"
}

UOM_SLUGS = {
    "unit", "uom", "unitofmeasure", "outputunit"
}

CANCELLED_SLUGS = {
    "cancelled", "canceled", "iscancelled", "iscanceled"
}

DESC_SLUGS = {
    "description", "itemdescription", "itemname", "name", "materialname",
    "materialdescription", "partname", "partdescription", "itemdesc", "desc", "productdescription"
}


def _score_qty_slug(slug: str) -> int:
    if slug in ("grnqty", "receivedqty", "grnquantity", "receivedquantity", "receiptqty"):
        return 3
    if slug in ("acceptedqty", "accepted"):
        return 2
    return 1


def _score_rate_slug(slug: str) -> int:
    if slug in ("rate", "unitrate", "unitprice", "basicrate", "grnrate", "price"):
        return 3
    if slug in ("landedcostrate", "cost", "unitcost", "itemrate"):
        return 2
    return 1


def _normalize_plant_identifier(val: Optional[str]) -> str:
    if not val:
        return ""
    cleaned = str(val).strip().upper().replace(" ", "_").replace("-", "_")
    roman_map = {
        "PLANT_I": "PLANT_1",
        "PLANT_II": "PLANT_2",
        "PLANT_III": "PLANT_3",
        "PLANT_IV": "PLANT_4",
        "PLANT_V": "PLANT_5",
        "PLANT_1": "PLANT_1",
        "PLANT_2": "PLANT_2",
        "PLANT_3": "PLANT_3",
        "PLANT_4": "PLANT_4",
        "PLANT_5": "PLANT_5",
    }
    return roman_map.get(cleaned, cleaned)


def _parse_safe_date(val: Any) -> Optional[datetime]:
    if not val:
        return None
    if isinstance(val, datetime):
        return val if val.tzinfo else val.replace(tzinfo=timezone.utc)
    if hasattr(val, "year") and hasattr(val, "month") and hasattr(val, "day"):
        return datetime(val.year, val.month, val.day, tzinfo=timezone.utc)
    val_str = str(val).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d", "%m/%d/%Y", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(val_str, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return None


def ingest_mrp_grn(
    session,
    file_bytes: bytes,
    filename: str,
    plant_id: Optional[str] = None,
    planning_month: int = 1,
    planning_year: int = 2026,
    current_user_id: Optional[UUID] = None,
) -> dict[str, Any]:
    """Ingests store GRN file and performs month-end overwrite upsert for MRP consumable records."""
    if not file_bytes:
        raise ApplicationError("EMPTY_FILE", "The uploaded GRN file is empty.", 400)

    planning_period = f"{planning_year:04d}-{planning_month:02d}"
    now = datetime.now(timezone.utc)

    # 1. Parse raw rows from CSV or Excel into list of lists
    raw_rows: list[list[Any]] = []
    is_csv = filename.lower().endswith(".csv")

    if is_csv:
        text_content = ""
        for encoding in ("utf-8-sig", "utf-8", "latin-1"):
            try:
                text_content = file_bytes.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        if not text_content:
            text_content = file_bytes.decode("utf-8", errors="replace")

        reader = csv.reader(io.StringIO(text_content))
        for row in reader:
            if any(str(c).strip() for c in row if c is not None):
                raw_rows.append(list(row))
    else:
        try:
            wb = openpyxl.load_workbook(io.BytesIO(file_bytes), data_only=True)
            ws = wb.active
            if ws is None:
                ws = wb.worksheets[0]
            for row in ws.iter_rows(values_only=True):
                if any(row is not None and str(c).strip() for c in row if c is not None):
                    raw_rows.append(list(row))
        except Exception as exc:
            raise ApplicationError("INVALID_EXCEL_FORMAT", f"Unable to parse Excel file: {str(exc)}", 400)

    if not raw_rows:
        raise ApplicationError("EMPTY_DATA", "No data rows found in uploaded GRN file.", 400)

    # 2. Dynamic header detection in first 10 rows
    header_row_idx = -1
    col_map: dict[str, int] = {}

    for r_idx, row in enumerate(raw_rows[:10]):
        slugs = [_normalize_header_slug(c) for c in row]
        has_item = any(s in ITEM_CODE_SLUGS for s in slugs if s)
        has_qty = any(s in QTY_SLUGS for s in slugs if s)
        if has_item and has_qty:
            header_row_idx = r_idx
            for c_idx, s in enumerate(slugs):
                if not s:
                    continue
                if s in ITEM_CODE_SLUGS and "item_code" not in col_map:
                    col_map["item_code"] = c_idx
                elif s in QTY_SLUGS:
                    if "qty" not in col_map or _score_qty_slug(s) > _score_qty_slug(slugs[col_map["qty"]]):
                        col_map["qty"] = c_idx
                elif s in RATE_SLUGS:
                    if "rate" not in col_map or _score_rate_slug(s) > _score_rate_slug(slugs[col_map["rate"]]):
                        col_map["rate"] = c_idx
                elif s in GRN_NO_SLUGS and "grn_no" not in col_map:
                    col_map["grn_no"] = c_idx
                elif s in DATE_SLUGS and "date" not in col_map:
                    col_map["date"] = c_idx
                elif s in VENDOR_SLUGS and "vendor" not in col_map:
                    col_map["vendor"] = c_idx
                elif s in PLANT_SLUGS and "plant" not in col_map:
                    col_map["plant"] = c_idx
                elif s in UOM_SLUGS and "uom" not in col_map:
                    col_map["uom"] = c_idx
                elif s in CANCELLED_SLUGS and "cancelled" not in col_map:
                    col_map["cancelled"] = c_idx
                elif s in DESC_SLUGS and "desc" not in col_map:
                    col_map["desc"] = c_idx
            break

    if header_row_idx == -1 or "item_code" not in col_map or "qty" not in col_map:
        raise ApplicationError(
            "NO_VALID_GRN_ITEMS",
            "Could not detect valid items or received quantities in uploaded GRN file. Ensure headers include 'item_id' / 'item_code' and 'grn_qty' / 'received_qty'.",
            400,
        )

    # 3. Aggregate incoming quantities per consumable and plant within this file
    aggregated_incoming: dict[tuple[str, Optional[str]], dict[str, Any]] = {}

    for row_idx, r in enumerate(raw_rows[header_row_idx + 1:], start=header_row_idx + 2):
        # Skip summary rows where grn_no starts with total
        grn_no_val = ""
        if "grn_no" in col_map and col_map["grn_no"] < len(r) and r[col_map["grn_no"]] is not None:
            grn_no_val = str(r[col_map["grn_no"]]).strip()
        if grn_no_val.lower().startswith("total"):
            continue

        # Skip rows where item_code is empty or starts with total
        item_raw = r[col_map["item_code"]] if "item_code" in col_map and col_map["item_code"] < len(r) else None
        item_val = str(item_raw).strip() if item_raw is not None else ""
        if not item_val or item_val.lower() == "total" or item_val.lower().startswith("total"):
            continue

        # Skip cancelled rows
        if "cancelled" in col_map and col_map["cancelled"] < len(r):
            canc_raw = r[col_map["cancelled"]]
            canc_val = str(canc_raw).strip().lower() if canc_raw is not None else ""
            if canc_val in ("yes", "y", "true", "1"):
                continue

        # Quantity
        qty_raw = r[col_map["qty"]] if "qty" in col_map and col_map["qty"] < len(r) else None
        if qty_raw is None or str(qty_raw).strip() == "":
            continue
        try:
            qty_clean = Decimal(str(qty_raw).replace(",", "").strip())
        except (InvalidOperation, ValueError):
            continue

        # Rate
        rate_val = None
        if "rate" in col_map and col_map["rate"] < len(r) and r[col_map["rate"]] is not None:
            rate_str = str(r[col_map["rate"]]).replace(",", "").strip()
            if rate_str:
                try:
                    rate_val = Decimal(rate_str)
                except (InvalidOperation, ValueError):
                    pass

        # Date
        date_val = None
        if "date" in col_map and col_map["date"] < len(r) and r[col_map["date"]] is not None:
            date_val = _parse_safe_date(r[col_map["date"]])

        # Plant
        plant_val = None
        if "plant" in col_map and col_map["plant"] < len(r) and r[col_map["plant"]] is not None:
            pv = str(r[col_map["plant"]]).strip()
            if pv:
                plant_val = pv
        if not plant_val and plant_id and str(plant_id).strip():
            plant_val = str(plant_id).strip()

        row_plant_key = _normalize_plant_identifier(plant_val) if plant_val else None

        # UOM & Description
        uom_val = None
        if "uom" in col_map and col_map["uom"] < len(r) and r[col_map["uom"]] is not None:
            uv = str(r[col_map["uom"]]).strip()
            if uv:
                uom_val = uv

        desc_val = None
        if "desc" in col_map and col_map["desc"] < len(r) and r[col_map["desc"]] is not None:
            dv = str(r[col_map["desc"]]).strip()
            if dv:
                desc_val = dv

        inv_val = grn_no_val or None

        item_key = item_val.strip().upper()
        agg_key = (item_key, row_plant_key)
        if agg_key not in aggregated_incoming:
            aggregated_incoming[agg_key] = {
                "raw_item": item_val.strip(),
                "qty": qty_clean,
                "invoice_no": inv_val,
                "grn_date": date_val,
                "rate": rate_val,
                "row_plant_key": row_plant_key,
                "raw_plant": plant_val,
                "uom": uom_val,
                "description": desc_val,
            }
        else:
            aggregated_incoming[agg_key]["qty"] += qty_clean
            if inv_val:
                aggregated_incoming[agg_key]["invoice_no"] = inv_val
            if date_val:
                aggregated_incoming[agg_key]["grn_date"] = date_val
            if rate_val is not None:
                aggregated_incoming[agg_key]["rate"] = rate_val
            if uom_val and not aggregated_incoming[agg_key].get("uom"):
                aggregated_incoming[agg_key]["uom"] = uom_val
            if desc_val and not aggregated_incoming[agg_key].get("description"):
                aggregated_incoming[agg_key]["description"] = desc_val

    # 4. Existing record index across month and year
    existing_records = session.scalars(
        select(MonthlyRequirementRecord).where(
            MonthlyRequirementRecord.planning_month == planning_month,
            MonthlyRequirementRecord.planning_year == planning_year,
            MonthlyRequirementRecord.is_deleted == False,  # noqa: E712
        )
    ).all()

    # Index by (consumable_code, plant_key) and globally by consumable_code
    existing_by_plant_and_code: dict[tuple[str, str], list[MonthlyRequirementRecord]] = {}
    existing_by_code: dict[str, list[MonthlyRequirementRecord]] = {}
    for rec in existing_records:
        rec_code = rec.consumable_code.strip().upper()
        rec_plant_k = _normalize_plant_identifier(rec.plant_id or rec.plant)
        if rec_plant_k:
            existing_by_plant_and_code.setdefault((rec_code, rec_plant_k), []).append(rec)
        existing_by_code.setdefault(rec_code, []).append(rec)

    # Find active PlanningVersion if any
    version = session.scalar(
        select(PlanningVersion)
        .where(PlanningVersion.planning_period == planning_period)
        .order_by(PlanningVersion.version_number.desc())
        .limit(1)
    )

    consumables_updated_count = 0
    updated_count = 0
    inserted_count = 0

    # 5. Perform month-end overwrite upsert
    for entry in aggregated_incoming.values():
        raw_item = entry["raw_item"]
        incoming_qty = entry["qty"]
        inv_no = entry["invoice_no"]
        grn_dt = entry["grn_date"]
        rate = entry["rate"]
        row_plant_key = entry["row_plant_key"]
        raw_plant = entry["raw_plant"]
        row_uom = entry.get("uom")
        row_desc = entry.get("description")

        # Resolve consumable master
        consumable = None
        try:
            c_uuid = UUID(raw_item)
            consumable = session.get(Consumable, c_uuid)
        except (ValueError, TypeError):
            pass
        if not consumable:
            consumable = session.scalar(
                select(Consumable).where(func.upper(func.btrim(Consumable.item_id)) == raw_item.upper()).limit(1)
            )

        if consumable:
            consumable_code = consumable.code
            consumable_name = getattr(consumable, "name", None) or row_desc or consumable.code
            consumable_uom = getattr(consumable, "output_unit", None) or getattr(consumable, "unit_of_measure", None) or row_uom or "NOS"
            if rate is not None and hasattr(consumable, "latest_grn_rate"):
                consumable.latest_grn_rate = rate
                consumables_updated_count += 1
        else:
            consumable_code = raw_item
            consumable_name = row_desc or raw_item
            consumable_uom = row_uom or "NOS"
            # Auto-create consumable in master so latest_grn_rate is recorded
            new_consumable = Consumable(
                item_id=raw_item.strip().upper(),
                name=consumable_name,
                output_unit=consumable_uom,
                latest_grn_rate=rate if (rate is not None and rate > Decimal("0")) else Decimal("0.0"),
            )
            session.add(new_consumable)
            consumables_updated_count += 1

        code_upper = consumable_code.strip().upper()
        raw_upper = raw_item.strip().upper()

        matched_recs: list[MonthlyRequirementRecord] = []
        if row_plant_key:
            # Row has specific plant
            matched_recs = existing_by_plant_and_code.get((code_upper, row_plant_key), [])
            if not matched_recs and raw_upper != code_upper:
                matched_recs = existing_by_plant_and_code.get((raw_upper, row_plant_key), [])
        else:
            # Global store intake: match across all plants
            matched_recs = existing_by_code.get(code_upper, [])
            if not matched_recs and raw_upper != code_upper:
                matched_recs = existing_by_code.get(raw_upper, [])

        if matched_recs:
            # Overwrite existing record's grn_received_qty (month-end overwrite, not additive summing)
            for rec in matched_recs:
                rec.grn_received_qty = incoming_qty
                opening = rec.opening_stock if rec.opening_stock is not None else Decimal("0.0")
                consumed = rec.consumed_qty if rec.consumed_qty is not None else Decimal("0.0")
                closing = (opening + rec.grn_received_qty) - consumed
                rec.closing_stock = closing

                gross = rec.gross_requirement if rec.gross_requirement and rec.gross_requirement > Decimal("0") else (rec.scheduled_consumable_qty or Decimal("0.0"))
                rec.gross_requirement = gross
                net_req = max(Decimal("0.0"), gross - closing)
                rec.net_order_requirement = net_req

                # Sync spreadsheet display columns
                rec.stock_qty = closing
                rec.shortage_qty = net_req
                rec.last_synced_at = now
                rec.grn_source_file = filename
                if inv_no:
                    rec.invoice_no = inv_no
                if grn_dt:
                    rec.grn_date = grn_dt

                if rec.shortage_qty > Decimal("0"):
                    rec.status = "Critical shortage" if rec.closing_stock <= Decimal("0") else "Low"
                else:
                    rec.status = "Normal"

                rec.updated_at = now
                updated_count += 1
        else:
            # Insert a new record initialized with the uploaded GRN quantity
            closing = incoming_qty
            assigned_plant = raw_plant or plant_id or "Plant 1"
            assigned_plant_id = raw_plant or plant_id or "PLANT_1"
            new_rec = MonthlyRequirementRecord(
                planning_period=planning_period,
                planning_month=planning_month,
                planning_year=planning_year,
                planning_version_id=version.id if version else None,
                part_name=row_desc or "General",
                part_number=raw_item.strip().upper(),
                consumable_code=consumable_code,
                consumable_name=consumable_name,
                process_name="Store Receipt",
                part_thickness=Decimal("0.0000"),
                process_count=1,
                production_order_qty=Decimal("0.0000"),
                scheduled_consumable_qty=Decimal("0.0000"),
                unit=consumable_uom,
                plant=assigned_plant,
                plant_id=assigned_plant_id,
                opening_stock=Decimal("0.0000"),
                grn_received_qty=incoming_qty,
                consumed_qty=Decimal("0.0000"),
                closing_stock=closing,
                gross_requirement=Decimal("0.0000"),
                net_order_requirement=Decimal("0.0000"),
                stock_qty=closing,
                shortage_qty=Decimal("0.0000"),
                po_pending_qty=Decimal("0.0000"),
                msl=Decimal("0.0000"),
                status="Normal",
                last_synced_at=now,
                grn_source_file=filename,
                invoice_no=inv_no,
                grn_date=grn_dt,
                created_by=current_user_id,
                created_at=now,
                updated_at=now,
            )
            session.add(new_rec)
            rec_p_k = _normalize_plant_identifier(assigned_plant_id)
            if rec_p_k:
                existing_by_plant_and_code.setdefault((code_upper, rec_p_k), []).append(new_rec)
            existing_by_code.setdefault(code_upper, []).append(new_rec)
            inserted_count += 1

    # Update version timestamp if available
    if version:
        version.updated_at = now
        if current_user_id:
            version.updated_by = current_user_id

    # Audit log
    session.add(
        AuditLog(
            actor_id=current_user_id,
            action="GRN_OVERWRITE_INGEST",
            entity_type="monthly_requirement_records",
            entity_id=version.id if version else uuid4(),
            new_values={
                "period": planning_period,
                "plant_id": plant_id or "ALL",
                "filename": filename,
                "updated_count": updated_count,
                "inserted_count": inserted_count,
                "consumables_updated_count": consumables_updated_count,
            },
            reason=f"Ingested GRN month-end overwrite file {filename} for {plant_id or 'all plants'} ({planning_period})",
        )
    )

    session.commit()

    return {
        "status": "success",
        "updated_count": updated_count,
        "inserted_count": inserted_count,
        "period": planning_period,
        "consumables_updated_count": consumables_updated_count,
    }


def get_period_calculation_issues(session, *, month: int, year: int) -> list[dict[str, Any]]:
    planning_period = f"{year:04d}-{month:02d}"
    version = session.scalar(
        select(PlanningVersion)
        .where(PlanningVersion.planning_period == planning_period)
        .order_by(PlanningVersion.version_number.desc())
        .limit(1)
    )
    if not version:
        return []
    errors = session.scalars(
        select(RequirementCalculationError)
        .options(
            joinedload(RequirementCalculationError.product),
            joinedload(RequirementCalculationError.prd_order_item),
            joinedload(RequirementCalculationError.consumable),
        )
        .where(RequirementCalculationError.planning_version_id == version.id)
        .order_by(RequirementCalculationError.id)
    ).all()
    results = []
    for err in errors:
        prod = getattr(err, "product", None)
        prd_item = getattr(err, "prd_order_item", None)
        consumable = getattr(err, "consumable", None)
        ctx = getattr(err, "context_data", None) or {}

        product_ref = (
            getattr(err, "product_code", None)
            or (prod.code if prod else None)
            or (prd_item.product_code if prd_item else None)
            or ctx.get("product_code")
            or str(getattr(err, "product_id", "") or "")
        )
        part_number = (
            (prod.part_number if prod else None)
            or (prd_item.part_number if prd_item else None)
            or ctx.get("part_number")
            or getattr(err, "product_code", None)
            or product_ref
            or ""
        )
        item_id = (
            (prod.item_id if prod else None)
            or (prd_item.item_id if prd_item else None)
            or ctx.get("item_id")
            or ""
        )
        product_name = (
            (prod.name if prod else None)
            or (prd_item.product_name if prd_item else None)
            or ctx.get("product_name")
            or ""
        )
        consumable_code = (
            (consumable.code if consumable else None)
            or (consumable.item_id if consumable else None)
            or ctx.get("consumable_code")
            or ""
        )
        error_code = getattr(err, "error_code", "") or ""
        error_message = (
            getattr(err, "error_message", None)
            or getattr(err, "reason", None)
            or ""
        )

        results.append({
            "id": str(getattr(err, "id", "")),
            "product_code": product_ref,
            "part_number": part_number,
            "item_id": item_id,
            "product_name": product_name,
            "consumable_code": consumable_code,
            "error_code": error_code,
            "error_message": error_message,
        })
    return results


def export_period_calculation_issues_csv(session, *, month: int, year: int) -> bytes:
    issues = get_period_calculation_issues(session, month=month, year=year)
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Part No.", "Item ID", "Product Code", "Description", "Consumable Item ID", "Issue Code", "Issue Description"])
    for row in issues:
        values = [
            row["part_number"],
            row["item_id"],
            row["product_code"],
            row["product_name"],
            row["consumable_code"],
            row["error_code"],
            row["error_message"],
        ]
        writer.writerow(["'" + value if isinstance(value, str) and value.startswith(('=', '+', '-', '@')) else value for value in values])
    return out.getvalue().encode("utf-8-sig")
