"""Unit and integration tests for the Cutting Tools & Prd. Chemicals auxiliary pipeline."""
from datetime import date
from decimal import Decimal
import io
from uuid import uuid4

import openpyxl
import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.base import Base
from app.models.auth import User
from app.models.inventory_masters import Consumable, Unit
from app.models.prd import ImportBatch, PlanningVersion
from app.models.requirement_requests import RequirementRequest, RequirementRequestBatch
from app.models.stock_statements import (
    StockParameter,
    StockParameterBatch,
    StockStatementBatch,
    StockStatementLine,
)
from app.services.purchase_workspace import list_purchase_workspace
from app.services.tooling_chemicals_auxiliary import (
    calculate_tooling_chemicals_requirements,
    parse_tooling_chemicals_workbook,
    sync_tooling_chemicals_auxiliary_requests,
)


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def configure(connection, _):
        connection.create_function("btrim", 1, lambda v: v.strip() if v else "")
        connection.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    session = Session()

    u_pcs = Unit(id=uuid4(), code="PCS", name="Pieces")
    user = User(id=uuid4(), username="admin", password_hash="pw", is_super_admin=True)
    session.add_all([u_pcs, user])
    session.flush()

    yield session, u_pcs, user

    session.close()
    engine.dispose()


def _build_mini_workbook_bytes() -> bytes:
    wb = openpyxl.Workbook()
    ws_po = wb.active
    ws_po.title = "Prd. Order"
    ws_po.append(["KNL", "Part", "Desc", "Cust", "Oct Qty"])
    ws_po.append([1, "FR406513", "P1", "AL", 3080])
    ws_po.append([2, "FR406613", "P2", "AL", 3080])
    ws_po.append([3, "F5H08814", "P3", "AL", 3700])
    ws_po.append([4, "G4300280", "P4", "TVS", 16680])
    ws_po.append([5, "1539A07001", "D1", "TAFE", 144])
    ws_po.append([6, "1539A07101", "D2", "TAFE", 144])
    ws_po.append([7, "1539A08601", "D3", "TAFE", 200])
    ws_po.append([8, "1539A08901", "D4", "TAFE", 200])
    # Non-numeric text row to verify safe decimal parsing
    ws_po.append([None, "TOTAL", None, None, "N/A"])

    ws = wb.create_sheet("Plan")
    # Row 72: AAC100005QC (nested parent formula bug =SUM(AC73:AC76))
    ws.cell(row=72, column=3, value="AAC100005QC")
    ws.cell(row=72, column=14, value=4000)
    ws.cell(row=72, column=29, value="=SUM(AC73:AC76)")
    # Row 73: AAV000093QC (=SUM(AC74:AC77))
    ws.cell(row=73, column=3, value="AAV000093QC")
    ws.cell(row=73, column=14, value=4000)
    ws.cell(row=73, column=29, value="=SUM(AC74:AC77)")
    for r, part, mult in [(74, "FR406513", 6), (75, "FR406613", 6), (76, "F5H08814", 1), (77, "G4300280", 2)]:
        ws.cell(row=r, column=8, value=part)
        ws.cell(row=r, column=13, value=mult)

    # Row 97: AAC100026QC (zero production demand)
    ws.cell(row=97, column=3, value="AAC100026QC")
    ws.cell(row=97, column=14, value=4500)
    ws.cell(row=97, column=29, value="=SUM(AC98:AC98)")
    ws.cell(row=98, column=8, value="ZERO_PART")
    ws.cell(row=98, column=13, value=1)

    # Row 759: GAA000019QC (Prd. Chemical: =SUM(AA760:AA763))
    ws.cell(row=759, column=3, value="GAA000019QC")
    ws.cell(row=759, column=14, value=6)
    ws.cell(row=759, column=27, value="=SUM(AA760:AA763)")
    for r, part in [(760, "1539A07001"), (761, "1539A07101"), (762, "1539A08601"), (763, "1539A08901")]:
        ws.cell(row=r, column=8, value=part)
        ws.cell(row=r, column=13, value=1)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_parse_and_calculate_nested_parent_excel_bug_aac100005qc():
    parsed = parse_tooling_chemicals_workbook(_build_mini_workbook_bytes())
    res = calculate_tooling_chemicals_requirements(
        prd_by_part=parsed["prd_by_part"],
        items_spec=parsed["items_spec"],
    )

    r_tap = res["AAC100005QC"]
    assert r_tap.total_ops == "74020.0000"
    assert r_tap.required_qty == Decimal("19.0000")
    assert r_tap.excel_bug_detected is True
    assert "R73 (AAV000093QC)" in (r_tap.excel_bug_note or "")

    r_gauge = res["AAV000093QC"]
    assert r_gauge.total_ops == "74020.0000"
    assert r_gauge.required_qty == Decimal("19.0000")
    assert r_gauge.excel_bug_detected is False

    r_zero = res["AAC100026QC"]
    assert r_zero.required_qty == Decimal("0.0000")

    r_chem = res["GAA000019QC"]
    assert r_chem.total_ops == "688.0000"
    assert r_chem.required_qty == Decimal("115.0000")


def test_sync_idempotent_auxiliary_only_unmapped_and_zero_req_non_fallback(db):
    session, u_pcs, user = db
    version = PlanningVersion(
        id=uuid4(),
        planning_period="2026-10",
        version_number=1,
        revision_label="R0",
        status="CALCULATED_WITH_ERRORS",
        source_filename="prd.xlsx",
        created_by=user.id,
    )
    session.add(version)
    session.flush()
    ib = ImportBatch(
        id=uuid4(),
        planning_version_id=version.id,
        filename="prd.xlsx",
        file_size_bytes=1024,
        validation_summary={"workflow": "BASIC_CENTRAL_V1"},
        uploaded_by=user.id,
        status="PROMOTED",
    )
    st_batch = StockStatementBatch(
        id=uuid4(),
        statement_month=9,
        statement_year=2026,
        statement_date=date(2026, 9, 30),
        source_filename="stmt.xlsx",
        file_hash="stmt_hash",
        status="active",
        uploaded_by=user.id,
    )
    p_batch = StockParameterBatch(
        id=uuid4(),
        month=10,
        year=2026,
        effective_date=date(2026, 10, 1),
        source_filename="params.xlsx",
        file_hash="params_hash",
        status="active",
        summary={"working_days": 27, "msl_days": 10, "msl_days_by_item": {"GAA000019QC": 10}},
        uploaded_by=user.id,
    )
    p5_batch = RequirementRequestBatch(
        id=uuid4(),
        planning_month=10,
        planning_year=2026,
        source_type="PLANT",
        source_code="P5",
        source_filename="oct.xlsx",
        file_hash="p5_hash",
        status="ACTIVE",
        uploaded_by=user.id,
    )
    session.add_all([ib, st_batch, p_batch, p5_batch])
    session.flush()

    specs = [
        ("AAC100005QC", "Plug tap M8", "Cutting Tools", "4000", "286.00", "25", "10", "20"),
        ("AAV000093QC", "Gauge M8", "Cutting Tools", "4000", "286.00", None, "10", None),
        ("AAC100026QC", "Zero Tap", "Cutting Tools", "4500", "687.70", "2", "1", "4"),
        ("GAA000019QC", "Teroson 8590", "Prd. Chemicals", "6", "352.00", "50", "12", "72"),
    ]
    for code, name, mat_type, opu, rate, stock, moq, req_qty in specs:
        c = Consumable(
            id=uuid4(),
            item_id=code,
            name=name,
            category="Production consumables",
            type_of_material=mat_type,
            rule_type="TOOL_LIFE",
            output_per_unit=Decimal(opu),
            output_unit="PCS",
            purchasing_unit="Nos",
            unit_id=u_pcs.id,
            rate=Decimal(rate),
            is_active=True,
        )
        session.add(c)
        session.flush()
        session.add(StockParameter(id=uuid4(), batch_id=p_batch.id, item_id=code, consumable_id=c.id, min_order_qty=Decimal(moq)))
        if stock is not None:
            session.add(StockStatementLine(id=uuid4(), batch_id=st_batch.id, item_id=code, consumable_id=c.id, closing_qty=Decimal(stock), unit="NOS"))
        if req_qty is not None:
            session.add(RequirementRequest(id=uuid4(), planning_month=10, planning_year=2026, source_type="PLANT", source_code="P5", consumable_id=c.id, quantity=Decimal(req_qty), unit="NOS", import_batch_id=p5_batch.id, status="ACTIVE"))
    session.commit()

    parsed = parse_tooling_chemicals_workbook(_build_mini_workbook_bytes())
    # Inject one unmapped item to confirm it is reported, not auto-created
    parsed["items_spec"]["UNMAPPED_TOOL"] = {
        "item_code": "UNMAPPED_TOOL",
        "group": "CUTTING_TOOL",
        "plan_row": 999,
        "formula_ref": "=SUM(AC1000:AC1000)",
        "divisor": "100.0000",
        "excel_cached_ac": "0.0000",
        "excel_cached_ae": "0.0000",
        "nested_parents": [],
        "children": [],
    }

    first = sync_tooling_chemicals_auxiliary_requests(session, month=10, year=2026, parsed_data=parsed, source_filename="oct.xlsx", uploaded_by=user.id)
    second = sync_tooling_chemicals_auxiliary_requests(session, month=10, year=2026, parsed_data=parsed, source_filename="oct.xlsx", uploaded_by=user.id)
    session.commit()

    assert first["superseded_batches"] == 0
    assert second["superseded_batches"] == 1
    assert second["unmapped_codes"] == ["UNMAPPED_TOOL"]
    assert session.scalars(select(Consumable).where(Consumable.item_id == "UNMAPPED_TOOL")).first() is None

    resp = list_purchase_workspace(session, month=10, year=2026, show_all=True)
    by_code = {r.consumable_code: r for r in resp.records}

    tap = by_code["AAC100005QC"]
    assert tap.required_qty == Decimal("19.0000")
    assert tap.minimum_stock_level == Decimal("8")
    assert tap.system_recommended_qty == Decimal("10.0000")  # need=2 < MOQ=10 -> 10
    assert tap.purchase_value == Decimal("2860.0000")
    assert tap.calculation_sources["demand_provenance"]["suppressed_requests_qty"] == "20.0000"
    assert tap.calculation_sources["auxiliary_provenance"]["excel_bug_detected"] is True

    gauge = by_code["AAV000093QC"]
    assert gauge.required_qty == Decimal("19.0000")
    assert gauge.system_recommended_qty == Decimal("27.0000")
    assert gauge.purchase_value == Decimal("7722.0000")

    zero = by_code["AAC100026QC"]
    assert zero.required_qty == Decimal("0.0000")
    assert zero.system_recommended_qty == Decimal("0.0000")
    assert zero.ambiguous_demand is True
    assert "not falling back silently" in (zero.ambiguous_demand_details or "")

    chem = by_code["GAA000019QC"]
    assert chem.required_qty == Decimal("115.0000")
    assert chem.minimum_stock_level == Decimal("43")
    assert chem.system_recommended_qty == Decimal("108.0000")
    assert chem.purchase_value == Decimal("38016.0000")
    assert chem.calculation_sources["demand_provenance"]["suppressed_requests_qty"] == "72.0000"
