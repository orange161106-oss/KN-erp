"""Batched, read-only company monthly purchase inputs; never rewrites approvals."""
import calendar
from datetime import date
from decimal import Decimal, ROUND_CEILING
import re

MSL_ROUNDING_POLICY = "ROUNDUP_INTEGER"  # Approved KNL standard: ROUNDUP(Req / (Working_Days / MSL_Days), 0)
CANONICAL_POLICY_YEAR = 2026
CANONICAL_POLICY_MONTH = 10
CANONICAL_DICT_POLICY_KEYS = (
    "fixed_msl_by_item",
    "msl_days_by_item",
    "demand_source_policy_by_item",
)


def load_effective_policy_summary(
    session,
    *,
    month: int,
    year: int,
    current_summary: dict | None = None,
) -> dict:
    """Return effective policy summary merging canonical 2026-10 defaults with month overrides.

    For any planning period other than 2026-10, approved policies stored in the active
    2026-10 StockParameterBatch.summary (fixed_msl_by_item, msl_days_by_item,
    demand_source_policy_by_item, msl_rounding_policy) act as defaults wherever the
    target month does not explicitly override a key or item entry.
    """
    local_summary = dict(current_summary) if isinstance(current_summary, dict) else {}
    if (year, month) == (CANONICAL_POLICY_YEAR, CANONICAL_POLICY_MONTH):
        return local_summary

    canonical_batches = list(session.scalars(select(StockParameterBatch).where(
        StockParameterBatch.month == CANONICAL_POLICY_MONTH,
        StockParameterBatch.year == CANONICAL_POLICY_YEAR,
        StockParameterBatch.status == "active",
    )))
    canonical_summary = (
        canonical_batches[0].summary
        if len(canonical_batches) == 1 and isinstance(canonical_batches[0].summary, dict)
        else {}
    )
    if not canonical_summary:
        return local_summary

    effective = dict(local_summary)
    if not effective.get("msl_rounding_policy"):
        effective["msl_rounding_policy"] = canonical_summary.get("msl_rounding_policy") or MSL_ROUNDING_POLICY
    for key in CANONICAL_DICT_POLICY_KEYS:
        base_map = canonical_summary.get(key)
        override_map = local_summary.get(key)
        merged = dict(base_map) if isinstance(base_map, dict) else {}
        if isinstance(override_map, dict):
            merged.update(override_map)
        if merged:
            effective[key] = merged

    # Auto-lock items covered by active AUXILIARY batches in this month (e.g. newly added
    # PACKING / TOOLING_CHEMICALS items when the target month has no period-specific SPB).
    from app.models.requirement_requests import RequirementRequest
    aux_item_codes = list(session.scalars(
        select(Consumable.item_id)
        .join(RequirementRequest, RequirementRequest.consumable_id == Consumable.id)
        .where(
            RequirementRequest.planning_month == month,
            RequirementRequest.planning_year == year,
            RequirementRequest.source_type == "AUXILIARY",
            RequirementRequest.status == "ACTIVE",
        )
        .distinct()
    ))
    if aux_item_codes:
        policies = dict(effective.get("demand_source_policy_by_item") or {})
        override_policies = local_summary.get("demand_source_policy_by_item") if isinstance(local_summary.get("demand_source_policy_by_item"), dict) else {}
        for code in aux_item_codes:
            if code and code not in override_policies and code not in policies:
                policies[code] = "AUXILIARY_ONLY"
        effective["demand_source_policy_by_item"] = policies
    return effective

from sqlalchemy import select

from app.domain.purchase_engine.monthly import RULE_VERSION, FORMULA_REFERENCE, calculate_monthly_purchase
from app.models.inventory_masters import Consumable, Unit
from app.models.stock_statements import StockParameter, StockParameterBatch, StockStatementBatch, StockStatementLine
from app.services.stock_management_service import normalize_item_id_key, resolve_stock_parameter_for_item
from app.services.stock_statement_service import UNIT_SYNONYMS


def _unit_matches(left, right):
    """Reuse known label synonyms, but missing/numeric units are never evidence."""
    a, b = (re.sub(r'[^A-Z0-9]', '', str(value or '').upper()) for value in (left, right))
    return bool(a and b and not a.isdigit() and not b.isdigit()
                and (a == b or any(a in labels and b in labels for labels in UNIT_SYNONYMS)))


def resolve_default_working_days(year: int, month: int) -> Decimal:
    """Count Monday–Saturday calendar working days (2026-08 = 26, 2026-10 = 27)."""
    _, num_days = calendar.monthrange(year, month)
    return Decimal(sum(1 for d in range(1, num_days + 1) if date(year, month, d).weekday() != 6))


def load_canonical_stock_parameter_batch(session) -> StockParameterBatch | None:
    """Return the latest active StockParameterBatch (preferring canonical 2026-10 if tied or active)."""
    candidates = list(session.scalars(
        select(StockParameterBatch)
        .where(StockParameterBatch.status == 'active')
        .order_by(StockParameterBatch.year.desc(), StockParameterBatch.month.desc(), StockParameterBatch.created_at.desc())
    ))
    return candidates[0] if candidates else None


class MonthlyPurchaseInputs:
    def __init__(self, session, *, month, year, material_ids, treat_missing_as_zero: bool = True):
        self.month = month
        self.year = year
        self.treat_missing_as_zero = treat_missing_as_zero
        self.stock_period = f'{year - 1 if month == 1 else year:04d}-{12 if month == 1 else month - 1:02d}'
        self.parameter_period = f'{year:04d}-{month:02d}'
        prev_year, prev_month = map(int, self.stock_period.split('-'))
        self.masters = {material.id: (material, unit) for material, unit in session.execute(
            select(Consumable, Unit).outerjoin(Unit, Unit.id == Consumable.unit_id)
            .where(Consumable.id.in_(material_ids)))} if material_ids else {}
        statements = list(session.scalars(select(StockStatementBatch).where(
            StockStatementBatch.statement_month == prev_month, StockStatementBatch.statement_year == prev_year,
            StockStatementBatch.status == 'active')))
        parameters = list(session.scalars(select(StockParameterBatch).where(
            StockParameterBatch.month == month, StockParameterBatch.year == year,
            StockParameterBatch.status == 'active')))
        self.statement = statements[0] if len(statements) == 1 else None
        self.source_issues = []
        if not self.statement:
            self.source_issues.append(f'{"No" if not statements else "Multiple active"} stock statement for {self.stock_period}.')

        self.parameter_is_fallback = False
        if len(parameters) == 1:
            self.parameters = parameters[0]
            self.resolved_parameter_period = self.parameter_period
            self.parameter_source = f'PERIOD_UPLOAD ({self.parameter_period})'
        elif len(parameters) > 1:
            self.parameters = None
            self.resolved_parameter_period = self.parameter_period
            self.parameter_source = f'CONFLICT ({self.parameter_period})'
            self.source_issues.append(f'Multiple active Stock Management upload for {self.parameter_period}.')
        else:
            fallback = load_canonical_stock_parameter_batch(session)
            if fallback is not None:
                self.parameters = fallback
                self.parameter_is_fallback = True
                self.resolved_parameter_period = f'{fallback.year:04d}-{fallback.month:02d}'
                self.parameter_source = f'CANONICAL_FALLBACK ({self.resolved_parameter_period})'
            else:
                self.parameters = None
                self.resolved_parameter_period = self.parameter_period
                self.parameter_source = f'MISSING ({self.parameter_period})'
                self.source_issues.append(f'No Stock Management upload for {self.parameter_period}.')

        self.effective_policy_summary = load_effective_policy_summary(
            session,
            month=month,
            year=year,
            current_summary=(self.parameters.summary if (self.parameters and not self.parameter_is_fallback) else None),
        )
        self.lines, self.limits = {}, {}
        if self.statement:
            for line in session.scalars(select(StockStatementLine).where(StockStatementLine.batch_id == self.statement.id)):
                self.lines.setdefault(normalize_item_id_key(line.item_id), []).append(line)
        if self.parameters:
            for param in session.scalars(select(StockParameter).where(StockParameter.batch_id == self.parameters.id)
                                         .order_by(StockParameter.source_row)):
                self.limits.setdefault(normalize_item_id_key(param.item_id), []).append(param)

    def calculate(self, *, material_id, unit_id, uom, required):
        issues = list(self.source_issues)
        master, unit = self.masters.get(material_id, (None, None))
        if not master or not master.is_active:
            issues.append('Active consumable master is required.')
        unit_match = bool(unit and (_unit_matches(unit.code, uom) or (master and _unit_matches(master.purchasing_unit, uom))))
        if not unit or not unit.is_active or not unit_match:
            issues.append('Saved requirement unit must match the active Stock Unit in Product Master.')
        code = normalize_item_id_key(master.code) if master else ''
        lines = self.lines.get(code, [])
        stock = None
        info_notes = []
        if self.statement:
            if not lines:
                if self.treat_missing_as_zero:
                    stock = Decimal('0')
                    info_notes.append('Stock: 0 (item not in stock statement)')
                else:
                    issues.append(f'Item is missing from the {self.stock_period} stock statement; missing is not zero stock.')
            else:
                stock_issues = []
                has_blank_closing = any(line.closing_qty is None for line in lines)
                if has_blank_closing:
                    if self.treat_missing_as_zero:
                        info_notes.append('Stock: 0 (blank closing quantity in stock statement)')
                    else:
                        stock_issues.append(f'Closing quantity is blank in the {self.stock_period} stock statement; enter a verified balance (including zero).')
                if any(not _unit_matches(line.unit, uom) for line in lines):
                    info_notes.append(f'Stock statement unit differs from calculation unit {uom}')
                if any(line.consumable_id and line.consumable_id != material_id for line in lines):
                    stock_issues.append(f'Stock statement item mapping needs review in the {self.stock_period} statement.')
                issues.extend(stock_issues)
                if not stock_issues:
                    # SUMIF in Plan!S4. Apply shared stock once after consolidating product demand.
                    stock = sum(((line.closing_qty if line.closing_qty is not None else Decimal('0')) for line in lines), Decimal('0'))
        param, flag = resolve_stock_parameter_for_item(self.limits.get(code, []))
        if self.parameters and flag:
            issues.append(flag)
        if not self.parameter_is_fallback and self.parameters and self.parameters.summary and 'working_days' in self.parameters.summary:
            working_days = Decimal(str(self.parameters.summary['working_days']))
        else:
            working_days = resolve_default_working_days(self.year, self.month)

        summary_dict = self.effective_policy_summary
        rounding_policy = summary_dict.get('msl_rounding_policy') or MSL_ROUNDING_POLICY
        fixed_msl_map = {
            normalize_item_id_key(k): v
            for k, v in (summary_dict.get('fixed_msl_by_item') or {}).items()
            if v is not None
        }
        item_days_map = {
            normalize_item_id_key(k): v
            for k, v in (summary_dict.get('msl_days_by_item') or {}).items()
            if v is not None
        }

        # Priority 1: Approved Fixed MSL override (exact Decimal)
        fixed_override = fixed_msl_map.get(code)
        if fixed_override is None and param and param.resolution_applied == 'FIXED_MSL_OVERRIDE' and param.min_stock_level is not None:
            fixed_override = param.min_stock_level

        if fixed_override is not None:
            msl = Decimal(str(fixed_override)).quantize(Decimal('0.0001'))
            msl_days = None
            msl_policy_mode = 'FIXED_MSL_OVERRIDE'
        else:
            # Priority 2: Explicit item-level MSL days override takes precedence over family defaults
            if code in item_days_map:
                msl_days = Decimal(str(item_days_map[code]))
            else:
                msl_days = Decimal(str(summary_dict['msl_days'])) if 'msl_days' in summary_dict else Decimal('10')
                mat_type = (master.type_of_material or '').strip().casefold() if master else ''
                if mat_type in {'welding wires', 'welding torch consumables'} or code in {'BBG000145QC', 'NBQ000066QC'}:
                    msl_days = Decimal('15')
                elif mat_type in {'paints & thinners', 'pt chemical'} or code in {'GAQ000121QC', 'GAQ000123QC'}:
                    msl_days = Decimal('20')

            # Approved KNL standard (MSL_ROUNDING_POLICY = ROUNDUP_INTEGER):
            # =ROUNDUP(Req / (Working_Days / MSL_Days), 0)
            # Integer ceiling applies deterministically to ALL consumables via exact Decimal ROUND_CEILING.
            raw_msl = (required / (working_days / msl_days)) if required > Decimal('0') else Decimal('0')
            msl = raw_msl.to_integral_value(rounding=ROUND_CEILING)
            msl_policy_mode = f'{rounding_policy} ({msl_days}d)'
        if param and param.min_order_qty is not None:
            moq = param.min_order_qty
        else:
            moq = Decimal('0')
        rate = master.rate if master and master.rate is not None and master.rate >= 0 else None
        result = {'raw_quantity': None, 'recommended_quantity': None, 'purchase_value': None}
        if not issues:
            try:
                result = calculate_monthly_purchase(required=required, closing_stock=stock, msl=msl, moq=moq, rate=rate)
            except ValueError as error:
                issues.append(str(error))
        movement = lines[0] if len(lines) == 1 else None
        return dict(**result, stock_qty=stock, minimum_stock_level=msl, minimum_order_qty=moq,
                    category=master.category if master else None,
                    type_of_material=master.type_of_material if master else None,
                    output_unit=master.output_unit if master else None,
                    max_stock_level=param.max_stock_level if param else None,
                    lead_time_days=param.lead_time_days if param else None,
                    opening_qty=movement.opening_qty if movement else None,
                    opening_value=movement.opening_value if movement else None,
                    receipt_qty=movement.receipt_qty if movement else None,
                    receipt_value=movement.receipt_value if movement else None,
                    issue_qty=movement.issue_qty if movement else None,
                    closing_value=movement.closing_value if movement else None,
                    unit_rate=rate, calculation_basis=RULE_VERSION, stock_period=self.stock_period,
                    input_issues=issues, calculation_details=(
                        f'{FORMULA_REFERENCE}. MSL + requirement − {self.stock_period} closing stock; '
                        'positive gap is raised to MOQ; otherwise zero. Pending POs are not deducted. '
                        'No pack rounding or maximum cap. MSL/MOQ: '
                        f'{self.parameter_source if self.parameter_is_fallback else f"uploaded Stock Management {self.parameter_period}"} '
                        f'({self.parameters.source_filename if self.parameters else "not uploaded"}); '
                        f'working days: {working_days}; '
                        f'stock file: {self.statement.source_filename if self.statement else "not uploaded"}. ' +
                        ('; '.join(info_notes) + '. ' if info_notes else '') +
                        (' '.join(issues) if issues else
                        f'{msl} + {required} − {stock} = {result["raw_quantity"]}; order {result["recommended_quantity"]}.') +
                        (' Rate is missing in Product Master; purchase value is unavailable.' if rate is None else '')),
                    calculation_sources={
                        'formula_reference': FORMULA_REFERENCE,
                        'stock_batch_id': str(self.statement.id) if self.statement else None,
                        'stock_filename': self.statement.source_filename if self.statement else None,
                        'stock_file_hash': self.statement.file_hash if self.statement else None,
                        'stock_line_ids': [str(line.id) for line in lines],
                        'parameter_batch_id': str(self.parameters.id) if self.parameters else None,
                        'parameter_filename': self.parameters.source_filename if self.parameters else None,
                        'parameter_file_hash': self.parameters.file_hash if self.parameters else None,
                        'parameter_id': str(param.id) if param else None,
                        'parameter_period': self.resolved_parameter_period,
                        'target_parameter_period': self.parameter_period,
                        'stock_parameter_source': self.parameter_source,
                        'working_days': str(working_days),
                        'msl_policy': msl_policy_mode,
                        'msl_days': str(msl_days) if msl_days is not None else None,
                        'rate_source': 'Product Master',
                    })
