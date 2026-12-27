"""Unit and integration tests for the Powder Coating Area auxiliary demand pipeline."""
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
from app.services.powder_coating_auxiliary import (
    ALL_POWDER_COATING_ITEMS,
    calculate_powder_coating_requirements,
    parse_powder_coating_area_workbook,
    sync_powder_coating_auxiliary_requests,
)
from app.services.purchase_workspace import list_purchase_workspace

# Exact verified October 2026 inputs from Plan for Oct - KNL.xlsx / "Powder coating area" sheet
OCT_TOTAL_AREA = Decimal("581177.3650")
OCT_AREA_BY_ITEM = {
    "GAA000061QC": Decimal("240178.2000"),
    "AFE000001QC": Decimal("173502.8000"),
    "AFE000002QC": Decimal("69692.9150"),
    "AFE000053QC": Decimal("75060.0000"),
    "GAA000013QC": Decimal("136.0000"),
    "GAA000015QC": Decimal("136.0000"),
    "GAA000309QC": Decimal("22471.4500"),
}

# (code, name, type_of_material, opu, unit, rate, stock, moq, raw_p3_req)
ITEM_SPECS = [
    ("ABA100009QC", "Liquefied Petroleum Gas(LPG)", "LPG", "40", "kgs.", "98.00", "7609.49", "950", "8550"),
    ("AFA000003QC", "Bonderite C AK 5055", "PT chemical", "1500", "kgs.", "134.00", "25", "25", "350"),
    ("AFA000005QC", "Bonderite M-AD Tonner 131", "PT chemical", "2000", "kgs.", "79.00", "480", "40", "180"),
    ("AFA000006QC", "Bonderite M-AC 50", "PT chemical", "30000", "kgs.", "770.00", "101", "25", "12"),
    ("AFC000053QC", "Bonderite M Zn 2030E", "PT chemical", "500", "kgs.", "226.00", "420", "30", "900"),
    ("AFC000054QC", "Bonderite M Zn 2030A", "PT chemical", "15000", "kgs.", "220.00", "240", "30", "300"),
    ("AFC000055QC", "Bonderite MAD 316", "PT chemical", "100000", "kgs.", "160.00", None, "40", "30"),
    ("AFC000056QC", "Bonderite MAD 565", "PT chemical", "100000", "kgs.", "113.00", None, "35", None),
    ("AFD000002QC", "Bondirite 54 NC", "PT chemical", "120000", "kgs.", "134.00", "100", "30", "8"),
    ("GAA000061QC", "Powder -Glossy Black Apcoshield", "Powders", "100", "kgs.", "194.00", "580", "20", "3900"),
    ("AFE000001QC", "Powder -Glossy Black PP jet", "Powders", "100", "kgs.", "192.40", "300", "20", None),
    ("AFE000002QC", "Powder -EP satin Black", "Powders", "100", "kgs.", "155.00", "259.5", "10", None),
    ("AFE000053QC", "Powder-golden Yellow", "Powders", "95", "kgs.", "311.00", "340", "10", "700"),
    ("GAA000013QC", "Paint -Semi glossy 2C PU", "Paints & Thinners", "30", "Ltrs.", "315.98", "20", "10", "10"),
    ("GAA000015QC", "Paint - epoxy prime", "Paints & Thinners", "35", "Ltrs.", "290.03", "19", "20", "20"),
    ("GAA000309QC", "Paint-QD SC Reddish Brown", "Paints & Thinners", "35", "Ltrs.", "213.64", "608", "20", "1880"),
    ("GAA000016QC", "Thinner - epoxy prime", "Paints & Thinners", "140", "Ltrs.", "178.88", "21", "20", None),
    ("GAQ000121QC", "Thinner -QD SC Reddish Brown", "Paints & Thinners", "120", "Ltrs.", "141.76", "340", "20", "700"),
    ("GAQ000123QC", "Thinner-Semi glossy 2C PU", "Paints & Thinners", "120", "KLR", "151.04", "20", "20", "20"),
    ("GAQ000019QC", "Spray -Glossy black", "PC Touch-up Sprays", "250", "Nos", "168.72", "932", "12", "2000"),
]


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


def _seed_oct_2026(session, u_pcs, user):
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
        summary={
            "working_days": 27,
            "msl_days": 10,
            "fixed_msl_by_item": {"ABA100009QC": "950.0000"},
            "msl_days_by_item": {"GAA000061QC": 10},
        },
        uploaded_by=user.id,
    )
    p3_batch = RequirementRequestBatch(
        id=uuid4(),
        planning_month=10,
        planning_year=2026,
        source_type="PLANT",
        source_code="P3",
        source_filename="oct_plan.xlsx",
        file_hash="p3_hash",
        status="ACTIVE",
        uploaded_by=user.id,
    )
    session.add_all([ib, st_batch, p_batch, p3_batch])
    session.flush()

    for code, name, mat_type, opu, p_unit, rate, stock, moq, raw_p3 in ITEM_SPECS:
        c = Consumable(
            id=uuid4(),
            item_id=code,
            name=name,
            category="Powder coating Consumables",
            type_of_material=mat_type,
            rule_type="AREA_COVERAGE" if mat_type == "Powders" else "DIRECT",
            output_per_unit=Decimal(opu),
            output_unit="PCS",
            purchasing_unit=p_unit,
            unit_id=u_pcs.id,
            rate=Decimal(rate),
            is_active=True,
        )
        session.add(c)
        session.flush()
        session.add(StockParameter(
            id=uuid4(),
            batch_id=p_batch.id,
            item_id=code,
            consumable_id=c.id,
            min_stock_level=Decimal("950") if code == "ABA100009QC" else None,
            min_order_qty=Decimal(moq),
            resolution_applied="FIXED_MSL_OVERRIDE" if code == "ABA100009QC" else "NONE",
        ))
        if stock is not None:
            session.add(StockStatementLine(
                id=uuid4(),
                batch_id=st_batch.id,
                item_id=code,
                consumable_id=c.id,
                closing_qty=Decimal(stock),
                unit=p_unit.rstrip(".").upper(),
            ))
        if raw_p3 is not None:
            session.add(RequirementRequest(
                id=uuid4(),
                planning_month=10,
                planning_year=2026,
                source_type="PLANT",
                source_code="P3",
                consumable_id=c.id,
                quantity=Decimal(raw_p3),
                unit=p_unit.rstrip(".").upper(),
                import_batch_id=p3_batch.id,
                status="ACTIVE",
            ))
    session.commit()
    return p_batch


def test_calculate_powder_coating_all_20_items_exact_decimal():
    opu_by_item = {spec[0]: Decimal(spec[3]) for spec in ITEM_SPECS}
    res = calculate_powder_coating_requirements(
        total_area=OCT_TOTAL_AREA,
        area_by_item=OCT_AREA_BY_ITEM,
        output_per_unit_by_item=opu_by_item,
    )
    assert set(res.keys()) == set(ALL_POWDER_COATING_ITEMS)

    expected = {
        "ABA100009QC": Decimal("14530.0000"),
        "AFA000003QC": Decimal("388.0000"),
        "AFA000005QC": Decimal("291.0000"),
        "AFA000006QC": Decimal("20.0000"),
        "AFC000053QC": Decimal("1163.0000"),
        "AFC000054QC": Decimal("39.0000"),
        "AFC000055QC": Decimal("6.0000"),
        "AFC000056QC": Decimal("6.0000"),
        "AFD000002QC": Decimal("5.0000"),
        "GAA000061QC": Decimal("2402.0000"),
        "AFE000001QC": Decimal("1735.0000"),
        "AFE000002QC": Decimal("697.0000"),
        "AFE000053QC": Decimal("790.0000"),
        "GAA000013QC": Decimal("5.0000"),
        "GAA000015QC": Decimal("4.0000"),
        "GAA000309QC": Decimal("642.0000"),
        "GAA000016QC": Decimal("1.0000"),
        "GAQ000121QC": Decimal("161.0000"),
        "GAQ000123QC": Decimal("1.2500"),
        "GAQ000019QC": Decimal("1934.0000"),
    }
    for code, exp in expected.items():
        assert res[code].required_qty == exp, f"{code}: got {res[code].required_qty}, expected {exp}"


def test_parse_powder_coating_area_workbook_ignores_summary_rows():
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Powder coating area"
    ws.append(["KNL", "Powder coating consumption Calculation"])
    ws.append(["S.No", "Customer", "Type", "Gas Item ID", "Cons. Item ID", "", "", "", "", "", "", "", "Total Sq.ft R0"])
    ws.append(["", "", "", "", "", "", "", "", "", "", "", "", "Sq. ft."])
    ws.append([1, "TVS", "Jobwork", "ABA100009QC", "GAA000061QC", "", "", "", "", "", "", "", 100.25])
    ws.append([2, "TVS", "Jobwork", "ABA100009QC", "AFE000001QC", "", "", "", "", "", "", "", 50.75])
    # Summary row with empty Col D & E MUST be excluded from sums
    ws.append(["", "", "", None, None, "", "", "", "", "", "", "", 151.00])

    buf = io.BytesIO()
    wb.save(buf)

    parsed = parse_powder_coating_area_workbook(buf.getvalue())
    assert parsed["row_count"] == 2
    assert parsed["total_area"] == Decimal("151.0000")
    assert parsed["area_by_item"] == {
        "GAA000061QC": Decimal("100.2500"),
        "AFE000001QC": Decimal("50.7500"),
    }


def test_sync_idempotent_auxiliary_only_suppression_and_purchase_workspace(db):
    session, u_pcs, user = db
    _seed_oct_2026(session, u_pcs, user)

    first = sync_powder_coating_auxiliary_requests(
        session,
        month=10,
        year=2026,
        total_area=OCT_TOTAL_AREA,
        area_by_item=OCT_AREA_BY_ITEM,
        source_filename="oct.xlsx",
        file_hash="hash_v1",
        uploaded_by=user.id,
    )
    second = sync_powder_coating_auxiliary_requests(
        session,
        month=10,
        year=2026,
        total_area=OCT_TOTAL_AREA,
        area_by_item=OCT_AREA_BY_ITEM,
        source_filename="oct.xlsx",
        file_hash="hash_v2",
        uploaded_by=user.id,
    )
    session.commit()

    assert first["superseded_batches"] == 0
    assert second["superseded_batches"] == 1
    active_aux_rows = session.scalars(
        select(RequirementRequest).where(
            RequirementRequest.source_type == "AUXILIARY",
            RequirementRequest.source_code == "POWDER_COATING",
            RequirementRequest.status == "ACTIVE",
        )
    ).all()
    assert len(active_aux_rows) == 20

    resp = list_purchase_workspace(session, month=10, year=2026, show_all=True)
    by_code = {r.consumable_code: r for r in resp.records}

    # LPG: Fixed MSL 950 -> Order Qty 7,870.51, Value 771,309.98, P3 request 8550 suppressed
    lpg = by_code["ABA100009QC"]
    assert lpg.required_qty == Decimal("14530.0000")
    assert lpg.minimum_stock_level == Decimal("950.0000")
    assert lpg.system_recommended_qty == Decimal("7870.5100")
    assert lpg.purchase_value == Decimal("771309.9800")
    assert lpg.demand_source_policy == "AUXILIARY_ONLY"
    assert lpg.demand_source_type == "AUXILIARY"
    assert lpg.calculation_sources["demand_provenance"]["suppressed_requests_qty"] == "8550.0000"
    assert lpg.calculation_sources["auxiliary_provenance"]["formula"] == "ROUNDUP(Total_Area / 40.0000, 0)"

    # PT Chemical false positive eliminated: AFC000054QC (300 raw request suppressed -> 39 aux -> order 0)
    pt54 = by_code["AFC000054QC"]
    assert pt54.required_qty == Decimal("39.0000")
    assert pt54.system_recommended_qty == Decimal("0.0000")
    assert pt54.calculation_sources["demand_provenance"]["suppressed_requests_qty"] == "300.0000"

    # Thinner 1/4 derivations (exact & ROUNDUP)
    assert by_code["GAA000016QC"].required_qty == Decimal("1.0000")
    assert by_code["GAQ000121QC"].required_qty == Decimal("161.0000")
    assert by_code["GAQ000121QC"].system_recommended_qty == Decimal("0.0000")
    assert by_code["GAQ000121QC"].calculation_sources["demand_provenance"]["suppressed_requests_qty"] == "700.0000"
    assert by_code["GAQ000123QC"].required_qty == Decimal("1.2500")

    # Previously unrequested items now populated via Powder Coating Area
    assert by_code["AFE000001QC"].required_qty == Decimal("1735.0000")
    assert by_code["AFE000001QC"].system_recommended_qty == Decimal("2078.0000")
    assert by_code["AFE000002QC"].required_qty == Decimal("697.0000")
    assert by_code["AFE000002QC"].system_recommended_qty == Decimal("696.5000")
    assert by_code["AFC000056QC"].required_qty == Decimal("6.0000")
    assert by_code["AFC000056QC"].system_recommended_qty == Decimal("35.0000")

    # Powder & Paint raw requests suppressed
    assert by_code["GAA000061QC"].required_qty == Decimal("2402.0000")
    assert by_code["GAA000061QC"].calculation_sources["demand_provenance"]["suppressed_requests_qty"] == "3900.0000"
    assert by_code["GAA000309QC"].required_qty == Decimal("642.0000")
    assert by_code["GAA000309QC"].calculation_sources["demand_provenance"]["suppressed_requests_qty"] == "1880.0000"

    # Touch-up spray: (240178.2 + 173502.8 + 69692.915) / 250 = 1933.49566 -> 1934 -> Order 1719
    spray = by_code["GAQ000019QC"]
    assert spray.required_qty == Decimal("1934.0000")
    assert spray.minimum_stock_level == Decimal("717")
    assert spray.system_recommended_qty == Decimal("1719.0000")
    assert spray.purchase_value == Decimal("290029.6800")

    # Exact total across all 20 items
    total_val = sum((by_code[code].purchase_value or Decimal("0") for code in ALL_POWDER_COATING_ITEMS), Decimal("0"))
    assert total_val.quantize(Decimal("0.01")) == Decimal("2898740.76")


def test_auxiliary_only_zero_area_does_not_fallback_to_requests(db):
    session, u_pcs, user = db
    p_batch = _seed_oct_2026(session, u_pcs, user)
    p_batch.summary = {**p_batch.summary, "demand_source_policy_by_item": {"GAQ000121QC": "AUXILIARY_ONLY"}}
    session.commit()

    resp = list_purchase_workspace(session, month=10, year=2026, show_all=True)
    rec = next(r for r in resp.records if r.consumable_code == "GAQ000121QC")
    assert rec.required_qty == Decimal("0.0000")
    assert rec.system_recommended_qty == Decimal("0.0000")
    assert rec.ambiguous_demand is True
    assert "not falling back silently" in (rec.ambiguous_demand_details or "")
    assert rec.calculation_sources["demand_provenance"]["suppressed_requests_qty"] == "700.0000"
