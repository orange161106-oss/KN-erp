import math
from datetime import date
from decimal import Decimal
import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from uuid import uuid4

from app.db.base import Base
from app.domain.purchase_engine.monthly import calculate_monthly_purchase
from app.models.auth import User
from app.models.inventory_masters import Consumable, Unit
from app.models.masters import Product
from app.models.production import Process
from app.models.prd import PlanningVersion, ImportBatch, PRDOrderHeader, PRDOrderItem
from app.models.rules import ConsumptionNorm
from app.models.requirements import CalculatedRequirement
from app.models.stock_statements import (
    StockParameter,
    StockParameterBatch,
    StockStatementBatch,
    StockStatementLine,
)
from app.models.requirement_requests import RequirementRequestBatch, RequirementRequest
from app.services.monthly_purchase import MonthlyPurchaseInputs
from app.services.purchase_workspace import list_purchase_workspace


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

    u_nos = Unit(id=uuid4(), code="NOS", name="Numbers")
    u_kgs = Unit(id=uuid4(), code="KGS", name="Kilograms")
    session.add_all([u_nos, u_kgs])
    session.flush()

    user = User(id=uuid4(), username="admin", password_hash="pw", is_super_admin=True)
    session.add(user)
    session.flush()

    yield session

    session.close()
    engine.dispose()


def _setup_month(db, month=10, year=2026):
    user = db.query(User).first()
    version = PlanningVersion(
        id=uuid4(),
        planning_period=f"{year:04d}-{month:02d}",
        version_number=1,
        revision_label="R0",
        status="APPROVED",
        source_filename="Plan_Oct.xlsx",
        created_by=user.id,
    )
    db.add(version)
    db.flush()

    ib = ImportBatch(
        id=uuid4(),
        planning_version_id=version.id,
        filename="Plan_Oct.xlsx",
        file_size_bytes=1024,
        validation_summary={"workflow": "BASIC_CENTRAL_V1"},
        uploaded_by=user.id,
        status="PROMOTED",
    )
    db.add(ib)
    db.flush()

    # Prev month stock statement
    prev_month = 12 if month == 1 else month - 1
    prev_year = year - 1 if month == 1 else year
    st_batch = StockStatementBatch(
        id=uuid4(),
        statement_month=prev_month,
        statement_year=prev_year,
        statement_date=date(prev_year, prev_month, 30),
        source_filename="Opening_Stock.xlsx",
        file_hash="dummy_hash_st",
        status="active",
        uploaded_by=user.id,
    )
    db.add(st_batch)
    db.flush()

    # Parameter batch
    p_batch = StockParameterBatch(
        id=uuid4(),
        month=month,
        year=year,
        effective_date=date(year, month, 1),
        source_filename="Stockmgmt.xlsx",
        file_hash="dummy_hash_param",
        status="active",
        summary={"working_days": 27, "msl_days": 10},
        uploaded_by=user.id,
    )
    db.add(p_batch)
    db.flush()

    req_batch = RequirementRequestBatch(
        id=uuid4(),
        planning_month=month,
        planning_year=year,
        source_type="PLANT",
        source_code="P1",
        source_filename="Requests_Oct.xlsx",
        file_hash="dummy_hash_req",
        status="ACTIVE",
        uploaded_by=user.id,
    )
    db.add(req_batch)
    db.flush()

    return version, ib, st_batch, p_batch, req_batch


def _add_production_demand(db, version, ib, consumable, operations_qty, unit, tool_life=1):
    prod = Product(id=uuid4(), code=f"PROD_{consumable.item_id}", name="Test Product", uom="PCS")
    proc = Process(id=uuid4(), name=f"PROC_{consumable.item_id}")
    db.add_all([prod, proc])
    db.flush()

    header = PRDOrderHeader(
        id=uuid4(),
        planning_version_id=version.id,
        import_batch_id=ib.id,
        planning_period=version.planning_period,
    )
    db.add(header)
    db.flush()

    item = PRDOrderItem(
        id=uuid4(),
        planning_version_id=version.id,
        header_id=header.id,
        source_row_number=1,
        product_code=prod.code,
        product_id=prod.id,
        plant_code="P1",
        planned_quantity=Decimal("100"),
        uom="PCS",
        target_period=version.planning_period,
    )
    db.add(item)
    db.flush()

    norm = ConsumptionNorm(
        id=uuid4(),
        consumable_id=consumable.id,
        rule_type="TOOL_LIFE" if tool_life and tool_life > 1 else "PRODUCTION_RATE",
        parameters={"tool_life": tool_life} if tool_life else {},
        unit_id=unit.id,
    )
    db.add(norm)
    db.flush()

    calc = CalculatedRequirement(
        id=uuid4(),
        planning_version_id=version.id,
        prd_order_item_id=item.id,
        product_id=prod.id,
        process_id=proc.id,
        consumable_id=consumable.id,
        rule_id=norm.id,
        rule_type="TOOL_LIFE" if tool_life and tool_life > 1 else "PRODUCTION_RATE",
        rule_version=1,
        parameters={"tool_life": tool_life} if tool_life else {},
        source_production_qty=Decimal("100"),
        raw_requirement=operations_qty,
        rounding_policy="CEIL",
        rounding_precision=0,
        calculated_qty=operations_qty,
        calculation_steps=[],
        explanation_payload={},
        unit_id=unit.id,
        uom=unit.code,
    )
    db.add(calc)
    db.flush()


# 1. TOOL_LIFE item: AAC100001QC
def test_1_tool_life_item_aac100001qc(db):
    version, ib, st_batch, p_batch, req_batch = _setup_month(db)
    u_nos = db.query(Unit).filter_by(code="NOS").first()

    c = Consumable(
        id=uuid4(),
        item_id="AAC100001QC",
        name="Plug tap-IS II M2 M5X0.8mm 6G",
        category="Production consumables",
        type_of_material="Cutting Tools",
        rule_type="TOOL_LIFE",
        output_per_unit=Decimal("2000.0000"),
        purchasing_unit="NOS",
        unit_id=u_nos.id,
        rate=Decimal("246.00"),
    )
    db.add(c)
    db.flush()

    param = StockParameter(
        id=uuid4(),
        batch_id=p_batch.id,
        item_id="AAC100001QC",
        min_order_qty=Decimal("10.0000"),
    )
    line = StockStatementLine(
        id=uuid4(),
        batch_id=st_batch.id,
        item_id="AAC100001QC",
        closing_qty=Decimal("17.0000"),
        unit="NOS",
    )
    db.add_all([param, line])
    db.flush()

    _add_production_demand(db, version, ib, c, Decimal("5550.0000"), u_nos, tool_life=2000)
    db.commit()

    resp = list_purchase_workspace(db, month=10, year=2026, show_all=True)
    rec = next(r for r in resp.records if r.consumable_code == "AAC100001QC")

    assert rec.required_qty == Decimal("3.0000")
    # MSL = CEILING(3 / (27/10)) = CEILING(1.1111) = 2
    assert rec.minimum_stock_level == Decimal("2.0000")
    assert rec.stock_qty == Decimal("17.0000")
    # Shortage = 2 + 3 - 17 = -12 <= 0 -> order 0
    assert rec.system_recommended_qty == Decimal("0.0000")


# 2. Direct plant request item: ABB100011QC (Welding wire)
def test_2_direct_plant_request_item_abb100011qc(db):
    version, ib, st_batch, p_batch, req_batch = _setup_month(db)
    u_kgs = db.query(Unit).filter_by(code="KGS").first()

    c = Consumable(
        id=uuid4(),
        item_id="ABB100011QC",
        name="Welding Wires Pail Pack",
        category="Production consumables",
        type_of_material="Welding Wires",
        rule_type="DIRECT",
        output_per_unit=Decimal("15.0000"),  # Informational pack size
        purchasing_unit="KGS",
        unit_id=u_kgs.id,
        rate=Decimal("120.00"),
    )
    db.add(c)
    db.flush()

    param = StockParameter(
        id=uuid4(),
        batch_id=p_batch.id,
        item_id="ABB100011QC",
        min_order_qty=Decimal("250.0000"),
    )
    line = StockStatementLine(
        id=uuid4(),
        batch_id=st_batch.id,
        item_id="ABB100011QC",
        closing_qty=Decimal("3595.0000"),
        unit="KGS",
    )
    # Direct plant request: Plant 5 requests 4100 kgs
    req = RequirementRequest(
        id=uuid4(),
        import_batch_id=req_batch.id,
        consumable_id=c.id,
        planning_month=10,
        planning_year=2026,
        source_type="PLANT",
        source_code="P5",
        quantity=Decimal("4100.0000"),
        unit="KGS",
        status="ACTIVE",
    )
    db.add_all([param, line, req])
    db.commit()

    resp = list_purchase_workspace(db, month=10, year=2026, show_all=True)
    rec = next(r for r in resp.records if r.consumable_code == "ABB100011QC")

    # Direct request MUST NOT be divided by 15!
    assert rec.required_qty == Decimal("4100.0000")
    # MSL: 15-day policy for ABB... -> CEILING(4100 / (27/15)) = 2278
    assert rec.minimum_stock_level == Decimal("2278.0000")
    assert rec.stock_qty == Decimal("3595.0000")
    # Shortage = 2278 + 4100 - 3595 = 2783
    assert rec.system_recommended_qty == Decimal("2783.0000")


# 3. Stationery item previously zeroed: PEQ000075QC
def test_3_stationery_item_peq000075qc(db):
    version, ib, st_batch, p_batch, req_batch = _setup_month(db)
    u_nos = db.query(Unit).filter_by(code="NOS").first()

    c = Consumable(
        id=uuid4(),
        item_id="PEQ000075QC",
        name="Under Process Tag",
        category="Stationary",
        type_of_material="Printed Items",
        rule_type="DIRECT",
        output_per_unit=None,  # Missing output per unit
        purchasing_unit="NOS",
        unit_id=u_nos.id,
        rate=Decimal("1.50"),
    )
    db.add(c)
    db.flush()

    param = StockParameter(
        id=uuid4(),
        batch_id=p_batch.id,
        item_id="PEQ000075QC",
        min_order_qty=Decimal("500.0000"),
    )
    line = StockStatementLine(
        id=uuid4(),
        batch_id=st_batch.id,
        item_id="PEQ000075QC",
        closing_qty=Decimal("1800.0000"),
        unit="NOS",
    )
    req = RequirementRequest(
        id=uuid4(),
        import_batch_id=req_batch.id,
        consumable_id=c.id,
        planning_month=10,
        planning_year=2026,
        source_type="DEPARTMENT",
        source_code="TOOL_ROOM",
        quantity=Decimal("1900.0000"),
        unit="NOS",
        status="ACTIVE",
    )
    db.add_all([param, line, req])
    db.commit()

    resp = list_purchase_workspace(db, month=10, year=2026, show_all=True)
    rec = next(r for r in resp.records if r.consumable_code == "PEQ000075QC")

    # MUST NOT be zeroed out!
    assert rec.status != "OUTPUT_PER_UNIT_MISSING"
    assert rec.required_qty == Decimal("1900.0000")
    # MSL = CEILING(1900 / (27/10)) = 704
    assert rec.minimum_stock_level == Decimal("704.0000")
    assert rec.stock_qty == Decimal("1800.0000")
    # Order = 704 + 1900 - 1800 = 804
    assert rec.system_recommended_qty == Decimal("804.0000")


# 4. Chemical / area coverage item: AFE000001QC
def test_4_chemical_item_afe000001qc(db):
    version, ib, st_batch, p_batch, req_batch = _setup_month(db)
    u_kgs = db.query(Unit).filter_by(code="KGS").first()

    c = Consumable(
        id=uuid4(),
        item_id="AFE000001QC",
        name="Powder -Glossy Black PP jet",
        category="Powder coating Consumables",
        type_of_material="Powders",
        rule_type="AREA_COVERAGE",
        output_per_unit=Decimal("100.0000"),
        purchasing_unit="KGS",
        unit_id=u_kgs.id,
        rate=Decimal("250.00"),
    )
    db.add(c)
    db.flush()

    param = StockParameter(
        id=uuid4(),
        batch_id=p_batch.id,
        item_id="AFE000001QC",
        min_order_qty=Decimal("20.0000"),
    )
    line = StockStatementLine(
        id=uuid4(),
        batch_id=st_batch.id,
        item_id="AFE000001QC",
        closing_qty=Decimal("300.0000"),
        unit="KGS",
    )
    req = RequirementRequest(
        id=uuid4(),
        import_batch_id=req_batch.id,
        consumable_id=c.id,
        planning_month=10,
        planning_year=2026,
        source_type="PLANT",
        source_code="P4",
        quantity=Decimal("1735.0000"),
        unit="KGS",
        status="ACTIVE",
    )
    db.add_all([param, line, req])
    db.commit()

    resp = list_purchase_workspace(db, month=10, year=2026, show_all=True)
    rec = next(r for r in resp.records if r.consumable_code == "AFE000001QC")

    assert rec.required_qty == Decimal("1735.0000")
    # MSL: CEILING(1735 / (27/10)) = 643
    assert rec.minimum_stock_level == Decimal("643.0000")
    assert rec.stock_qty == Decimal("300.0000")
    # Order = 643 + 1735 - 300 = 2078
    assert rec.system_recommended_qty == Decimal("2078.0000")


# 5. Packaging item: NBQ000032QC
def test_5_packaging_item_nbq000032qc(db):
    version, ib, st_batch, p_batch, req_batch = _setup_month(db)
    u_nos = db.query(Unit).filter_by(code="NOS").first()

    c = Consumable(
        id=uuid4(),
        item_id="NBQ000032QC",
        name="Plastic Cap Dia 30mm",
        category="Production consumables",
        type_of_material="Packing Items",
        rule_type="PRODUCTION_RATE",
        output_per_unit=Decimal("1.0000"),
        purchasing_unit="NOS",
        unit_id=u_nos.id,
        rate=Decimal("2.00"),
    )
    db.add(c)
    db.flush()

    param = StockParameter(
        id=uuid4(),
        batch_id=p_batch.id,
        item_id="NBQ000032QC",
        min_order_qty=Decimal("1000.0000"),
    )
    line = StockStatementLine(
        id=uuid4(),
        batch_id=st_batch.id,
        item_id="NBQ000032QC",
        closing_qty=Decimal("7000.0000"),
        unit="NOS",
    )
    req = RequirementRequest(
        id=uuid4(),
        import_batch_id=req_batch.id,
        consumable_id=c.id,
        planning_month=10,
        planning_year=2026,
        source_type="PLANT",
        source_code="P2",
        quantity=Decimal("4782.0000"),
        unit="NOS",
        status="ACTIVE",
    )
    db.add_all([param, line, req])
    db.commit()

    resp = list_purchase_workspace(db, month=10, year=2026, show_all=True)
    rec = next(r for r in resp.records if r.consumable_code == "NBQ000032QC")

    assert rec.required_qty == Decimal("4782.0000")
    # MSL = CEILING(4782 / (27/10)) = 1772
    assert rec.minimum_stock_level == Decimal("1772.0000")
    assert rec.stock_qty == Decimal("7000.0000")
    # Gap = 1772 + 4782 - 7000 = -446 <= 0 -> Order 0
    assert rec.system_recommended_qty == Decimal("0.0000")


# 6. Spray item: GAQ000078QC
def test_6_spray_item_gaq000078qc(db):
    version, ib, st_batch, p_batch, req_batch = _setup_month(db)
    u_nos = db.query(Unit).filter_by(code="NOS").first()

    c = Consumable(
        id=uuid4(),
        item_id="GAQ000078QC",
        name="Pvc Strapping",
        category="Production consumables",
        type_of_material="Packing Items",
        rule_type="DIRECT",
        output_per_unit=Decimal("1.0000"),
        purchasing_unit="NOS",
        unit_id=u_nos.id,
        rate=Decimal("350.00"),
    )
    db.add(c)
    db.flush()

    line = StockStatementLine(
        id=uuid4(),
        batch_id=st_batch.id,
        item_id="GAQ000078QC",
        closing_qty=Decimal("16.0000"),
        unit="NOS",
    )
    req = RequirementRequest(
        id=uuid4(),
        import_batch_id=req_batch.id,
        consumable_id=c.id,
        planning_month=10,
        planning_year=2026,
        source_type="PLANT",
        source_code="P1",
        quantity=Decimal("4.0000"),
        unit="NOS",
        status="ACTIVE",
    )
    param = StockParameter(
        id=uuid4(),
        batch_id=p_batch.id,
        item_id="GAQ000078QC",
        min_order_qty=Decimal("0.0000"),
    )
    db.add_all([param, line, req])
    db.commit()

    resp = list_purchase_workspace(db, month=10, year=2026, show_all=True)
    rec = next(r for r in resp.records if r.consumable_code == "GAQ000078QC")

    assert rec.required_qty == Decimal("4.0000")
    # MSL = CEILING(4 / (27/10)) = 2
    assert rec.minimum_stock_level == Decimal("2.0000")
    # Gap = 2 + 4 - 16 = -10 <= 0 -> Order 0
    assert rec.system_recommended_qty == Decimal("0.0000")


# 7. Machine tool: BAA110116QC
def test_7_machine_tool_baa110116qc(db):
    version, ib, st_batch, p_batch, req_batch = _setup_month(db)
    u_nos = db.query(Unit).filter_by(code="NOS").first()

    c = Consumable(
        id=uuid4(),
        item_id="BAA110116QC",
        name="HSS Drill bit Dia:4.2mm",
        category="Production consumables",
        type_of_material="Cutting Tools",
        rule_type="TOOL_LIFE",
        output_per_unit=Decimal("840.0000"),
        purchasing_unit="NOS",
        unit_id=u_nos.id,
        rate=Decimal("95.00"),
    )
    db.add(c)
    db.flush()

    param = StockParameter(
        id=uuid4(),
        batch_id=p_batch.id,
        item_id="BAA110116QC",
        min_order_qty=Decimal("5.0000"),
    )
    line = StockStatementLine(
        id=uuid4(),
        batch_id=st_batch.id,
        item_id="BAA110116QC",
        closing_qty=Decimal("34.0000"),
        unit="NOS",
    )
    db.add_all([param, line])
    db.flush()

    # Production operations = 38160 -> 38160 / 840 = 45.4285 -> CEILING = 46
    _add_production_demand(db, version, ib, c, Decimal("38160.0000"), u_nos, tool_life=840)
    db.commit()

    resp = list_purchase_workspace(db, month=10, year=2026, show_all=True)
    rec = next(r for r in resp.records if r.consumable_code == "BAA110116QC")

    assert rec.required_qty == Decimal("46.0000")
    # MSL = CEILING(46 / (27/10)) = 18
    assert rec.minimum_stock_level == Decimal("18.0000")
    assert rec.stock_qty == Decimal("34.0000")
    # Order = 18 + 46 - 34 = 30
    assert rec.system_recommended_qty == Decimal("30.0000")


# 8. Integer ceiling MSL and Order quantity: AAC100017QC
def test_8_tool_aac100017qc(db):
    version, ib, st_batch, p_batch, req_batch = _setup_month(db)
    u_nos = db.query(Unit).filter_by(code="NOS").first()

    c = Consumable(
        id=uuid4(),
        item_id="AAC100017QC",
        name="Tap Set-M5 x 0.8mm",
        category="TFJ",
        type_of_material="TFJ Maint items",
        rule_type="TOOL_LIFE",
        output_per_unit=Decimal("1.0000"),
        purchasing_unit="NOS",
        unit_id=u_nos.id,
        rate=Decimal("150.00"),
    )
    db.add(c)
    db.flush()

    line = StockStatementLine(
        id=uuid4(),
        batch_id=st_batch.id,
        item_id="AAC100017QC",
        closing_qty=Decimal("0.0000"),
        unit="NOS",
    )
    req1 = RequirementRequest(
        id=uuid4(),
        import_batch_id=req_batch.id,
        consumable_id=c.id,
        planning_month=10,
        planning_year=2026,
        source_type="PLANT",
        source_code="P2",
        quantity=Decimal("10.0000"),
        unit="NOS",
        status="ACTIVE",
    )
    req2 = RequirementRequest(
        id=uuid4(),
        import_batch_id=req_batch.id,
        consumable_id=c.id,
        planning_month=10,
        planning_year=2026,
        source_type="DEPARTMENT",
        source_code="TOOL_ROOM",
        quantity=Decimal("1.0000"),
        unit="NOS",
        status="ACTIVE",
    )
    param = StockParameter(
        id=uuid4(),
        batch_id=p_batch.id,
        item_id="AAC100017QC",
        min_order_qty=Decimal("1.0000"),
    )
    db.add_all([param, line, req1, req2])
    db.commit()

    resp = list_purchase_workspace(db, month=10, year=2026, show_all=True)
    rec = next(r for r in resp.records if r.consumable_code == "AAC100017QC")

    assert rec.required_qty == Decimal("11.0000")
    # MSL = CEILING(11 / (27/10)) = CEILING(4.0741) = 5 (NOT 4.0741!)
    assert rec.minimum_stock_level == Decimal("5.0000")
    assert rec.stock_qty == Decimal("0.0000")
    # Order = 5 + 11 - 0 = 16
    assert rec.system_recommended_qty == Decimal("16.0000")


# 9. Zero-stock vs missing-stock behavior
def test_9_zero_stock_vs_missing_stock_behavior(db):
    version, ib, st_batch, p_batch, req_batch = _setup_month(db)
    u_nos = db.query(Unit).filter_by(code="NOS").first()

    c = Consumable(
        id=uuid4(),
        item_id="ITEM_TEST_STOCK",
        name="Test Stock Item",
        category="General",
        type_of_material="General",
        rule_type="DIRECT",
        output_per_unit=None,
        purchasing_unit="NOS",
        unit_id=u_nos.id,
        rate=Decimal("10.00"),
    )
    param = StockParameter(
        id=uuid4(),
        batch_id=p_batch.id,
        item_id="ITEM_TEST_STOCK",
        min_order_qty=Decimal("10.0000"),
    )
    db.add_all([c, param])
    db.commit()

    # Case A: treat_missing_as_zero=False -> Item missing from stock statement raises issue
    inputs_strict = MonthlyPurchaseInputs(db, month=10, year=2026, material_ids={c.id}, treat_missing_as_zero=False)
    calc_strict = inputs_strict.calculate(material_id=c.id, unit_id=u_nos.id, uom="NOS", required=Decimal("100.0000"))
    assert calc_strict["recommended_quantity"] is None
    assert any("missing from the" in issue for issue in calc_strict["input_issues"])

    # Case B: treat_missing_as_zero=True -> Missing item is treated as zero stock
    inputs_zero = MonthlyPurchaseInputs(db, month=10, year=2026, material_ids={c.id}, treat_missing_as_zero=True)
    calc_zero = inputs_zero.calculate(material_id=c.id, unit_id=u_nos.id, uom="NOS", required=Decimal("100.0000"))
    assert calc_zero["stock_qty"] == Decimal("0")
    assert calc_zero["recommended_quantity"] is not None


# 10. Integer ceiling vs fractional MSL
def test_10_integer_ceiling_vs_fractional_msl(db):
    version, ib, st_batch, p_batch, req_batch = _setup_month(db)
    u_nos = db.query(Unit).filter_by(code="NOS").first()

    c = Consumable(
        id=uuid4(),
        item_id="ITEM_MSL_ROUND",
        name="Test MSL Rounding",
        category="General",
        type_of_material="General",
        rule_type="DIRECT",
        purchasing_unit="NOS",
        unit_id=u_nos.id,
    )
    db.add(c)
    db.commit()

    inputs = MonthlyPurchaseInputs(db, month=10, year=2026, material_ids={c.id}, treat_missing_as_zero=True)
    # Required = 1900. 1900 / (27/10) = 703.703703...
    res = inputs.calculate(material_id=c.id, unit_id=u_nos.id, uom="NOS", required=Decimal("1900.0000"))
    assert res["minimum_stock_level"] == Decimal("704.0000")


# 11. MOQ enforcement: Order Qty = IF(Net Need > 0, MAX(Net Need, MOQ), 0)
def test_11_moq_enforcement():
    # User Case 1: Net Need = 30, MOQ = 50 -> Order Qty = 50
    # MSL=10, Req=30, Stock=10 -> Net Need = 10 + 30 - 10 = 30
    res1 = calculate_monthly_purchase(
        required=Decimal("30.0000"),
        closing_stock=Decimal("10.0000"),
        msl=Decimal("10.0000"),
        moq=Decimal("50.0000"),
        rate=Decimal("10.00"),
    )
    assert res1["raw_quantity"] == Decimal("30.0000")
    assert res1["recommended_quantity"] == Decimal("50.0000")
    assert res1["purchase_value"] == Decimal("500.00")

    # User Case 2: Net Need = 120, MOQ = 50 -> Order Qty = 120 (NOT CEILING(120/50)*50 = 150)
    # MSL=20, Req=120, Stock=20 -> Net Need = 20 + 120 - 20 = 120
    res2 = calculate_monthly_purchase(
        required=Decimal("120.0000"),
        closing_stock=Decimal("20.0000"),
        msl=Decimal("20.0000"),
        moq=Decimal("50.0000"),
        rate=Decimal("10.00"),
    )
    assert res2["raw_quantity"] == Decimal("120.0000")
    assert res2["recommended_quantity"] == Decimal("120.0000")
    assert res2["recommended_quantity"] != Decimal("150.0000")
    assert res2["purchase_value"] == Decimal("1200.00")

    # User Case 3: Net Need = 200, MOQ = 50 -> Order Qty = 200
    # MSL=50, Req=200, Stock=50 -> Net Need = 50 + 200 - 50 = 200
    res3 = calculate_monthly_purchase(
        required=Decimal("200.0000"),
        closing_stock=Decimal("50.0000"),
        msl=Decimal("50.0000"),
        moq=Decimal("50.0000"),
        rate=Decimal("10.00"),
    )
    assert res3["raw_quantity"] == Decimal("200.0000")
    assert res3["recommended_quantity"] == Decimal("200.0000")
    assert res3["purchase_value"] == Decimal("2000.00")

    # User Case 4: Net Need = 0, MOQ = 50 -> Order Qty = 0 (MOQ does NOT trigger an order)
    # MSL=10, Req=20, Stock=30 -> Net Need = 10 + 20 - 30 = 0
    res4 = calculate_monthly_purchase(
        required=Decimal("20.0000"),
        closing_stock=Decimal("30.0000"),
        msl=Decimal("10.0000"),
        moq=Decimal("50.0000"),
        rate=Decimal("10.00"),
    )
    assert res4["raw_quantity"] == Decimal("0.0000")
    assert res4["recommended_quantity"] == Decimal("0.0000")
    assert res4["purchase_value"] is None or res4["purchase_value"] == Decimal("0.00")

    # Edge Case: Net Need < 0 (Over-stocked), MOQ = 50 -> Order Qty = 0
    res5 = calculate_monthly_purchase(
        required=Decimal("10.0000"),
        closing_stock=Decimal("50.0000"),
        msl=Decimal("5.0000"),
        moq=Decimal("50.0000"),
        rate=Decimal("10.00"),
    )
    assert res5["raw_quantity"] == Decimal("-35.0000")
    assert res5["recommended_quantity"] == Decimal("0.0000")


# 12. Multi-source demand consolidation
def test_12_multisource_demand_consolidation(db):
    version, ib, st_batch, p_batch, req_batch = _setup_month(db)
    u_nos = db.query(Unit).filter_by(code="NOS").first()

    c = Consumable(
        id=uuid4(),
        item_id="MULTI_SOURCE_ITEM",
        name="Multi Source Consumable",
        category="Production consumables",
        type_of_material="Cutting Tools",
        rule_type="TOOL_LIFE",
        output_per_unit=Decimal("100.0000"),
        purchasing_unit="NOS",
        unit_id=u_nos.id,
        rate=Decimal("50.00"),
    )
    db.add(c)
    db.flush()

    line = StockStatementLine(
        id=uuid4(),
        batch_id=st_batch.id,
        item_id="MULTI_SOURCE_ITEM",
        closing_qty=Decimal("10.0000"),
        unit="NOS",
    )
    db.add(line)
    db.flush()

    # Source A: Production ops = 1000 -> 1000 / 100 = 10 units
    _add_production_demand(db, version, ib, c, Decimal("1000.0000"), u_nos, tool_life=100)

    # Source B: Plant requests = 20 units
    req_plant = RequirementRequest(
        id=uuid4(),
        import_batch_id=req_batch.id,
        consumable_id=c.id,
        planning_month=10,
        planning_year=2026,
        source_type="PLANT",
        source_code="P1",
        quantity=Decimal("20.0000"),
        unit="NOS",
        status="ACTIVE",
    )
    # Source C: Dept requests = 5 units
    req_dept = RequirementRequest(
        id=uuid4(),
        import_batch_id=req_batch.id,
        consumable_id=c.id,
        planning_month=10,
        planning_year=2026,
        source_type="DEPARTMENT",
        source_code="PMD",
        quantity=Decimal("5.0000"),
        unit="NOS",
        status="ACTIVE",
    )
    # Source D: Auxiliary demand = 15 units
    req_aux = RequirementRequest(
        id=uuid4(),
        import_batch_id=req_batch.id,
        consumable_id=c.id,
        planning_month=10,
        planning_year=2026,
        source_type="AUXILIARY",
        source_code="POWDER_COATING",
        quantity=Decimal("15.0000"),
        unit="NOS",
        status="ACTIVE",
    )
    db.add_all([req_plant, req_dept, req_aux])
    db.commit()

    resp = list_purchase_workspace(db, month=10, year=2026, show_all=True)
    rec = next(r for r in resp.records if r.consumable_code == "MULTI_SOURCE_ITEM")

    # Production (10) + Plant (20) + Dept (5) + Aux (15) = 50
    assert rec.required_qty == Decimal("50.0000")
    assert rec.demand_source_type == "PRODUCTION_AND_REQUEST"


# 13. P3 Part 2: 10d/15d/20d material family MSL days & Fixed MSL overrides (no blind prefix misclassification)
def test_13_msl_days_and_fixed_msl_overrides(db):
    version, ib, st_batch, p_batch, req_batch = _setup_month(db)
    u_nos = db.query(Unit).filter_by(code="NOS").first()
    u_kgs = db.query(Unit).filter_by(code="KGS").first()

    # Configure fixed MSL overrides on batch summary
    p_batch.summary = {
        "working_days": 27,
        "msl_days": 10,
        "fixed_msl_by_item": {
            "ABB100012QC": "750.0000",
            "ABA100009QC": "950.0000",
        },
        "msl_days_by_item": {
            "ABB100014QC": 10,
            "GAA000061QC": 10,
        },
    }
    db.flush()

    items_spec = [
        # Misclassified prefixes that MUST use 10d (NOT 15d or 20d)
        ("ABB100014QC", "Laser cutting consumables", u_nos, Decimal("7.0000"), Decimal("0.0000"), Decimal("1.0000"), Decimal("670.00")),
        ("ABE100026QC", "Plasma cutting Consumables", u_nos, Decimal("30.0000"), Decimal("16.0000"), Decimal("1.0000"), Decimal("2241.00")),
        ("ABM100025QC", "Safety Items", u_nos, Decimal("110.0000"), Decimal("15.0000"), Decimal("10.0000"), Decimal("75.00")),
        ("GAA000061QC", "Powders", u_kgs, Decimal("3900.0000"), Decimal("580.0000"), Decimal("20.0000"), Decimal("194.00")),
        # True 15d Welding Wire & 20d Paint
        ("ABB100002QC", "Welding Wires", u_kgs, Decimal("2150.0000"), Decimal("100.0000"), Decimal("10.0000"), Decimal("90.00")),
        ("GAA000309QC", "Paints & Thinners", u_kgs, Decimal("1880.0000"), Decimal("100.0000"), Decimal("10.0000"), Decimal("200.00")),
        # Fixed MSL overrides
        ("ABB100012QC", "Welding Wires", u_kgs, Decimal("5750.0000"), Decimal("4639.0000"), Decimal("250.0000"), Decimal("100.00")),
        ("ABA100009QC", "LPG", u_kgs, Decimal("8550.0000"), Decimal("7609.4900"), Decimal("950.0000"), Decimal("98.00")),
    ]

    for code, mat_type, unit_obj, req_qty, stock_qty, moq, rate in items_spec:
        c = Consumable(
            id=uuid4(),
            item_id=code,
            name=f"Test {code}",
            category="Production consumables",
            type_of_material=mat_type,
            rule_type="DIRECT",
            purchasing_unit=unit_obj.code,
            unit_id=unit_obj.id,
            rate=rate,
        )
        db.add(c)
        db.flush()
        db.add(StockParameter(id=uuid4(), batch_id=p_batch.id, item_id=code, consumable_id=c.id, min_order_qty=moq))
        db.add(StockStatementLine(id=uuid4(), batch_id=st_batch.id, item_id=code, consumable_id=c.id, closing_qty=stock_qty, unit=unit_obj.code))
        db.add(RequirementRequest(
            id=uuid4(),
            import_batch_id=req_batch.id,
            consumable_id=c.id,
            planning_month=10,
            planning_year=2026,
            source_type="PLANT",
            source_code="P1",
            quantity=req_qty,
            unit=unit_obj.code,
            status="ACTIVE",
        ))
    db.commit()

    resp = list_purchase_workspace(db, month=10, year=2026, show_all=True)
    by_code = {r.consumable_code: r for r in resp.records}

    # 10d items (CEILING(req / 2.7))
    assert by_code["ABB100014QC"].minimum_stock_level == Decimal("3.0000")   # CEIL(7/2.7)=3 (was 4 at 15d)
    assert by_code["ABE100026QC"].minimum_stock_level == Decimal("12.0000")  # CEIL(30/2.7)=12 (was 17 at 15d)
    assert by_code["ABM100025QC"].minimum_stock_level == Decimal("41.0000")  # CEIL(110/2.7)=41 (was 62 at 15d)
    assert by_code["GAA000061QC"].minimum_stock_level == Decimal("1445.0000")  # CEIL(3900/2.7)=1445 (was 2889 at 20d)

    # True 15d Welding Wire & 20d Paint preserved
    assert by_code["ABB100002QC"].minimum_stock_level == Decimal("1195.0000")  # CEIL(2150/1.8)=1195
    assert by_code["GAA000309QC"].minimum_stock_level == Decimal("1393.0000")  # CEIL(1880/1.35)=1393

    # Fixed MSL overrides applied instead of dynamic 3195 / 3167
    assert by_code["ABB100012QC"].minimum_stock_level == Decimal("750.0000")
    assert by_code["ABB100012QC"].system_recommended_qty == Decimal("1861.0000")  # 750 + 5750 - 4639
    assert by_code["ABA100009QC"].minimum_stock_level == Decimal("950.0000")
    assert by_code["ABA100009QC"].system_recommended_qty == Decimal("1890.5100")  # 950 + 8550 - 7609.49


# 14. Item-level msl_days_by_item must take precedence over material-family 15d/20d defaults
def test_14_msl_days_by_item_precedence_over_family(db):
    version, ib, st_batch, p_batch, req_batch = _setup_month(db)
    u_kgs = db.query(Unit).filter_by(code="KGS").first()

    # Explicitly force a Paint item to 10 days via msl_days_by_item
    p_batch.summary = {
        "working_days": 27,
        "msl_days": 10,
        "msl_days_by_item": {"GAA000015QC": 10},
    }
    db.flush()

    c = Consumable(
        id=uuid4(),
        item_id="GAA000015QC",
        name="Paint override test",
        category="Powder coating Consumables",
        type_of_material="Paints & Thinners",
        rule_type="DIRECT",
        purchasing_unit="KGS",
        unit_id=u_kgs.id,
        rate=Decimal("100.00"),
    )
    db.add(c)
    db.flush()
    db.add(StockParameter(id=uuid4(), batch_id=p_batch.id, item_id="GAA000015QC", consumable_id=c.id, min_order_qty=Decimal("1")))
    db.add(StockStatementLine(id=uuid4(), batch_id=st_batch.id, item_id="GAA000015QC", consumable_id=c.id, closing_qty=Decimal("0"), unit="KGS"))
    db.add(RequirementRequest(
        id=uuid4(),
        import_batch_id=req_batch.id,
        consumable_id=c.id,
        planning_month=10,
        planning_year=2026,
        source_type="PLANT",
        source_code="P1",
        quantity=Decimal("27.0000"),
        unit="KGS",
        status="ACTIVE",
    ))
    db.commit()

    resp = list_purchase_workspace(db, month=10, year=2026, show_all=True)
    rec = next(r for r in resp.records if r.consumable_code == "GAA000015QC")
    # 10d override -> 27 / (27/10) = 10 (instead of 20d family = 20)
    assert rec.minimum_stock_level == Decimal("10.0000")


# 15. Duplicate (product_id, process_id, consumable_id) CalculatedRequirement prevention in _central_workspace
def test_15_duplicate_production_part_process_prevention(db):
    version, ib, st_batch, p_batch, req_batch = _setup_month(db)
    u_nos = db.query(Unit).filter_by(code="NOS").first()

    c = Consumable(
        id=uuid4(),
        item_id="NBQ_DUP_TEST",
        name="Polybag Duplicate Part Guard",
        category="Packing",
        type_of_material="Packing",
        rule_type="PRODUCTION_RATE",
        purchasing_unit="NOS",
        unit_id=u_nos.id,
        rate=Decimal("2.00"),
    )
    prod1 = Product(id=uuid4(), code="1311A01702", name="Pivot Assy - Brake", uom="PCS")
    prod2 = Product(id=uuid4(), code="1346A01702", name="Pivot Assy - Clutch", uom="PCS")
    proc_pack = Process(id=uuid4(), name="Packing")
    header = PRDOrderHeader(id=uuid4(), planning_version_id=version.id, import_batch_id=ib.id, planning_period=version.planning_period)
    db.add_all([c, prod1, prod2, proc_pack, header])
    db.flush()

    item1 = PRDOrderItem(id=uuid4(), planning_version_id=version.id, header_id=header.id, source_row_number=1, product_code=prod1.code, product_id=prod1.id, plant_code="P1", planned_quantity=Decimal("2400"), uom="PCS", target_period=version.planning_period)
    item1_dup = PRDOrderItem(id=uuid4(), planning_version_id=version.id, header_id=header.id, source_row_number=2, product_code=prod1.code, product_id=prod1.id, plant_code="P2", planned_quantity=Decimal("2400"), uom="PCS", target_period=version.planning_period)
    item2 = PRDOrderItem(id=uuid4(), planning_version_id=version.id, header_id=header.id, source_row_number=3, product_code=prod2.code, product_id=prod2.id, plant_code="P1", planned_quantity=Decimal("2382"), uom="PCS", target_period=version.planning_period)
    norm = ConsumptionNorm(id=uuid4(), consumable_id=c.id, rule_type="PRODUCTION_RATE", parameters={}, unit_id=u_nos.id)
    db.add_all([item1, item1_dup, item2, norm])
    db.flush()

    # Exact duplicate (consumable, prod1, proc_pack) across two PRDOrderItems + distinct (consumable, prod2, proc_pack)
    cr1 = CalculatedRequirement(id=uuid4(), planning_version_id=version.id, prd_order_item_id=item1.id, product_id=prod1.id, process_id=proc_pack.id, consumable_id=c.id, rule_id=norm.id, rule_type="PRODUCTION_RATE", rule_version=1, parameters={}, source_production_qty=Decimal("2400"), raw_requirement=Decimal("2400.0000"), rounding_policy="CEIL", rounding_precision=0, calculated_qty=Decimal("2400.0000"), calculation_steps=[], explanation_payload={}, unit_id=u_nos.id, uom="NOS")
    cr1_dup = CalculatedRequirement(id=uuid4(), planning_version_id=version.id, prd_order_item_id=item1_dup.id, product_id=prod1.id, process_id=proc_pack.id, consumable_id=c.id, rule_id=norm.id, rule_type="PRODUCTION_RATE", rule_version=1, parameters={}, source_production_qty=Decimal("2400"), raw_requirement=Decimal("2400.0000"), rounding_policy="CEIL", rounding_precision=0, calculated_qty=Decimal("2400.0000"), calculation_steps=[], explanation_payload={}, unit_id=u_nos.id, uom="NOS")
    cr2 = CalculatedRequirement(id=uuid4(), planning_version_id=version.id, prd_order_item_id=item2.id, product_id=prod2.id, process_id=proc_pack.id, consumable_id=c.id, rule_id=norm.id, rule_type="PRODUCTION_RATE", rule_version=1, parameters={}, source_production_qty=Decimal("2382"), raw_requirement=Decimal("2382.0000"), rounding_policy="CEIL", rounding_precision=0, calculated_qty=Decimal("2382.0000"), calculation_steps=[], explanation_payload={}, unit_id=u_nos.id, uom="NOS")
    db.add_all([cr1, cr1_dup, cr2, StockParameter(id=uuid4(), batch_id=p_batch.id, item_id="NBQ_DUP_TEST", consumable_id=c.id, min_order_qty=Decimal("100")), StockStatementLine(id=uuid4(), batch_id=st_batch.id, item_id="NBQ_DUP_TEST", consumable_id=c.id, closing_qty=Decimal("0"), unit="NOS")])
    db.commit()

    resp = list_purchase_workspace(db, month=10, year=2026, show_all=True)
    rec = next(r for r in resp.records if r.consumable_code == "NBQ_DUP_TEST")
    assert rec.production_qty == Decimal("4782.0000")
    assert rec.required_qty == Decimal("4782.0000")
    assert rec.ambiguous_demand is True
    assert rec.calculation_sources["demand_provenance"]["duplicate_production_rows_skipped"] == 1


# 16. PRODUCTION_ONLY demand source policy suppresses unapproved plant/dept requests (NBQ000031QC & NBQ000032QC)
def test_16_production_only_suppresses_unapproved_requests(db):
    version, ib, st_batch, p_batch, req_batch = _setup_month(db)
    u_nos = db.query(Unit).filter_by(code="NOS").first()

    p_batch.summary = {
        "working_days": 27,
        "msl_days": 10,
        "demand_source_policy_by_item": {
            "NBQ000031QC": "PRODUCTION_ONLY",
            "NBQ000032QC": "PRODUCTION_ONLY",
        },
        "approved_additional_requests_by_item": {},
    }
    db.flush()

    c31 = Consumable(id=uuid4(), item_id="NBQ000031QC", name="Polybag 31", category="Packing", type_of_material="Packing", rule_type="PRODUCTION_RATE", purchasing_unit="NOS", unit_id=u_nos.id, rate=Decimal("1.75"))
    c32 = Consumable(id=uuid4(), item_id="NBQ000032QC", name="Polybag 32", category="Packing", type_of_material="Packing", rule_type="PRODUCTION_RATE", purchasing_unit="NOS", unit_id=u_nos.id, rate=Decimal("2.00"))
    db.add_all([c31, c32])
    db.flush()

    db.add_all([
        StockParameter(id=uuid4(), batch_id=p_batch.id, item_id="NBQ000031QC", consumable_id=c31.id, min_order_qty=Decimal("1000.0000")),
        StockParameter(id=uuid4(), batch_id=p_batch.id, item_id="NBQ000032QC", consumable_id=c32.id, min_order_qty=Decimal("1000.0000")),
        StockStatementLine(id=uuid4(), batch_id=st_batch.id, item_id="NBQ000031QC", consumable_id=c31.id, closing_qty=Decimal("1300.0000"), unit="NOS"),
        StockStatementLine(id=uuid4(), batch_id=st_batch.id, item_id="NBQ000032QC", consumable_id=c32.id, closing_qty=Decimal("7000.0000"), unit="NOS"),
    ])
    _add_production_demand(db, version, ib, c31, Decimal("4788.0000"), u_nos, tool_life=1)
    _add_production_demand(db, version, ib, c32, Decimal("4782.0000"), u_nos, tool_life=1)
    db.add_all([
        RequirementRequest(id=uuid4(), import_batch_id=req_batch.id, consumable_id=c31.id, planning_month=10, planning_year=2026, source_type="PLANT", source_code="P5", quantity=Decimal("3500.0000"), unit="NOS", status="ACTIVE"),
        RequirementRequest(id=uuid4(), import_batch_id=req_batch.id, consumable_id=c32.id, planning_month=10, planning_year=2026, source_type="PLANT", source_code="P5", quantity=Decimal("3500.0000"), unit="NOS", status="ACTIVE"),
    ])
    db.commit()

    resp = list_purchase_workspace(db, month=10, year=2026, show_all=True)
    by_code = {r.consumable_code: r for r in resp.records}

    r31 = by_code["NBQ000031QC"]
    assert r31.plant_5_qty == Decimal("3500.0000")
    assert r31.required_qty == Decimal("4788.0000")
    assert r31.minimum_stock_level == Decimal("1774")
    assert r31.system_recommended_qty == Decimal("5262.0000")
    assert r31.purchase_value == Decimal("9208.5000")
    assert r31.demand_source_type == "PRODUCTION"
    assert r31.demand_source_policy == "PRODUCTION_ONLY"
    assert r31.ambiguous_demand is False
    assert r31.calculation_sources["demand_provenance"]["suppressed_requests_qty"] == "3500.0000"

    r32 = by_code["NBQ000032QC"]
    assert r32.plant_5_qty == Decimal("3500.0000")
    assert r32.required_qty == Decimal("4782.0000")
    assert r32.minimum_stock_level == Decimal("1772")
    assert r32.system_recommended_qty == Decimal("0.0000")
    assert r32.purchase_value == Decimal("0.0000")
    assert r32.demand_source_type == "PRODUCTION"
    assert r32.demand_source_policy == "PRODUCTION_ONLY"
    assert r32.ambiguous_demand is False
    assert r32.calculation_sources["demand_provenance"]["suppressed_requests_qty"] == "3500.0000"


# 17. Explicit approved_additional_requests_by_item override & COMBINED_APPROVED policy
def test_17_approved_additional_request_override_and_combined_policy(db):
    version, ib, st_batch, p_batch, req_batch = _setup_month(db)
    u_nos = db.query(Unit).filter_by(code="NOS").first()

    p_batch.summary = {
        "working_days": 27,
        "msl_days": 10,
        "demand_source_policy_by_item": {
            "OVR_ITEM": "PRODUCTION_ONLY",
            "COMB_ITEM": "COMBINED_APPROVED",
        },
        "approved_additional_requests_by_item": {
            "OVR_ITEM": {"approved": True, "qty": "200.0000"},
        },
    }
    db.flush()

    c_ovr = Consumable(id=uuid4(), item_id="OVR_ITEM", name="Approved Override Item", category="Packing", type_of_material="Packing", rule_type="PRODUCTION_RATE", purchasing_unit="NOS", unit_id=u_nos.id, rate=Decimal("10.00"))
    c_comb = Consumable(id=uuid4(), item_id="COMB_ITEM", name="Combined Approved Item", category="Packing", type_of_material="Packing", rule_type="PRODUCTION_RATE", purchasing_unit="NOS", unit_id=u_nos.id, rate=Decimal("10.00"))
    db.add_all([c_ovr, c_comb])
    db.flush()

    db.add_all([
        StockParameter(id=uuid4(), batch_id=p_batch.id, item_id="OVR_ITEM", consumable_id=c_ovr.id, min_order_qty=Decimal("1")),
        StockParameter(id=uuid4(), batch_id=p_batch.id, item_id="COMB_ITEM", consumable_id=c_comb.id, min_order_qty=Decimal("1")),
        StockStatementLine(id=uuid4(), batch_id=st_batch.id, item_id="OVR_ITEM", consumable_id=c_ovr.id, closing_qty=Decimal("0"), unit="NOS"),
        StockStatementLine(id=uuid4(), batch_id=st_batch.id, item_id="COMB_ITEM", consumable_id=c_comb.id, closing_qty=Decimal("0"), unit="NOS"),
    ])
    _add_production_demand(db, version, ib, c_ovr, Decimal("1000.0000"), u_nos, tool_life=1)
    _add_production_demand(db, version, ib, c_comb, Decimal("500.0000"), u_nos, tool_life=1)
    db.add_all([
        RequirementRequest(id=uuid4(), import_batch_id=req_batch.id, consumable_id=c_ovr.id, planning_month=10, planning_year=2026, source_type="PLANT", source_code="P5", quantity=Decimal("350.0000"), unit="NOS", status="ACTIVE"),
        RequirementRequest(id=uuid4(), import_batch_id=req_batch.id, consumable_id=c_comb.id, planning_month=10, planning_year=2026, source_type="DEPARTMENT", source_code="PMD", quantity=Decimal("100.0000"), unit="NOS", status="ACTIVE"),
    ])
    db.commit()

    resp = list_purchase_workspace(db, month=10, year=2026, show_all=True)
    by_code = {r.consumable_code: r for r in resp.records}

    assert by_code["OVR_ITEM"].required_qty == Decimal("1200.0000")
    assert by_code["OVR_ITEM"].calculation_sources["demand_provenance"]["suppressed_requests_qty"] == "150.0000"
    assert by_code["OVR_ITEM"].ambiguous_demand is False

    assert by_code["COMB_ITEM"].required_qty == Decimal("600.0000")
    assert by_code["COMB_ITEM"].demand_source_type == "PRODUCTION_AND_REQUEST"
    assert by_code["COMB_ITEM"].ambiguous_demand is False


# 18. Ambiguous demand flagged (no silent fallback) when PRODUCTION_ONLY has zero production and unapproved request
def test_18_ambiguous_demand_flag_no_silent_fallback(db):
    version, ib, st_batch, p_batch, req_batch = _setup_month(db)
    u_nos = db.query(Unit).filter_by(code="NOS").first()

    p_batch.summary = {
        "working_days": 27,
        "msl_days": 10,
        "demand_source_policy_by_item": {"AMBIG_ITEM": "PRODUCTION_ONLY"},
    }
    db.flush()

    c = Consumable(id=uuid4(), item_id="AMBIG_ITEM", name="Ambiguous Formula Item", category="Packing", type_of_material="Packing", rule_type="PRODUCTION_RATE", purchasing_unit="NOS", unit_id=u_nos.id, rate=Decimal("10.00"))
    db.add(c)
    db.flush()
    db.add(StockParameter(id=uuid4(), batch_id=p_batch.id, item_id="AMBIG_ITEM", consumable_id=c.id, min_order_qty=Decimal("1")))
    db.add(StockStatementLine(id=uuid4(), batch_id=st_batch.id, item_id="AMBIG_ITEM", consumable_id=c.id, closing_qty=Decimal("0"), unit="NOS"))
    db.add(RequirementRequest(id=uuid4(), import_batch_id=req_batch.id, consumable_id=c.id, planning_month=10, planning_year=2026, source_type="PLANT", source_code="P1", quantity=Decimal("50.0000"), unit="NOS", status="ACTIVE"))
    db.commit()

    resp = list_purchase_workspace(db, month=10, year=2026, show_all=True)
    rec = next(r for r in resp.records if r.consumable_code == "AMBIG_ITEM")
    assert rec.required_qty == Decimal("0.0000")
    assert rec.system_recommended_qty == Decimal("0.0000")
    assert rec.ambiguous_demand is True
    assert "not falling back silently" in (rec.ambiguous_demand_details or "")
    assert rec.calculation_sources["demand_provenance"]["suppressed_requests_qty"] == "50.0000"


# 19. Non-October planning month (2026-08) automatically inherits canonical 2026-10 policies
def test_19_global_policy_inheritance_for_non_october_month(db):
    _oct_ver, _oct_ib, _oct_st, oct_p_batch, _oct_req = _setup_month(db, month=10, year=2026)
    oct_p_batch.summary = {
        "working_days": 27,
        "msl_days": 10,
        "msl_rounding_policy": "ROUNDUP_INTEGER",
        "fixed_msl_by_item": {
            "ABB100012QC": "750.0000",
            "ABA100009QC": "950.0000",
        },
        "msl_days_by_item": {
            "GAA000061QC": 10,
        },
        "demand_source_policy_by_item": {
            "NBQ000031QC": "PRODUCTION_ONLY",
        },
    }
    db.flush()

    aug_ver, aug_ib, aug_st, aug_p_batch, aug_req = _setup_month(db, month=8, year=2026)
    # August batch does NOT duplicate October's policies; only overrides working_days=26
    # and explicitly overrides ABA100009QC fixed MSL -> 1000.0000
    aug_p_batch.summary = {
        "working_days": 26,
        "msl_days": 10,
        "fixed_msl_by_item": {
            "ABA100009QC": "1000.0000",
        },
    }
    db.flush()

    u_kgs = db.query(Unit).filter_by(code="KGS").first()
    u_nos = db.query(Unit).filter_by(code="NOS").first()

    c_wire = Consumable(id=uuid4(), item_id="ABB100012QC", name="Welding Wire", category="Production consumables", type_of_material="Welding Wires", rule_type="DIRECT", purchasing_unit="KGS", unit_id=u_kgs.id, rate=Decimal("100.00"))
    c_lpg = Consumable(id=uuid4(), item_id="ABA100009QC", name="LPG", category="Powder coating Consumables", type_of_material="LPG", rule_type="DIRECT", purchasing_unit="KGS", unit_id=u_kgs.id, rate=Decimal("98.00"))
    c_powder = Consumable(id=uuid4(), item_id="GAA000061QC", name="Powder Black", category="Powder coating Consumables", type_of_material="Powders", rule_type="DIRECT", purchasing_unit="KGS", unit_id=u_kgs.id, rate=Decimal("194.00"))
    c_bag = Consumable(id=uuid4(), item_id="NBQ000031QC", name="Polybag 31", category="Packing", type_of_material="Packing", rule_type="PRODUCTION_RATE", purchasing_unit="NOS", unit_id=u_nos.id, rate=Decimal("1.75"))
    db.add_all([c_wire, c_lpg, c_powder, c_bag])
    db.flush()

    for c, stock, moq, req_qty in [
        (c_wire, Decimal("3750.0000"), Decimal("250.0000"), Decimal("5000.0000")),
        (c_lpg, Decimal("5000.0000"), Decimal("950.0000"), Decimal("10000.0000")),
        (c_powder, Decimal("0.0000"), Decimal("20.0000"), Decimal("260.0000")),
        (c_bag, Decimal("1000.0000"), Decimal("1000.0000"), Decimal("3000.0000")),
    ]:
        db.add(StockParameter(id=uuid4(), batch_id=aug_p_batch.id, item_id=c.item_id, consumable_id=c.id, min_order_qty=moq))
        db.add(StockStatementLine(id=uuid4(), batch_id=aug_st.id, item_id=c.item_id, consumable_id=c.id, closing_qty=stock, unit=c.purchasing_unit))
        db.add(RequirementRequest(id=uuid4(), import_batch_id=aug_req.id, consumable_id=c.id, planning_month=8, planning_year=2026, source_type="PLANT", source_code="P1", quantity=req_qty, unit=c.purchasing_unit, status="ACTIVE"))

    _add_production_demand(db, aug_ver, aug_ib, c_bag, Decimal("4000.0000"), u_nos, tool_life=1)
    db.commit()

    resp = list_purchase_workspace(db, month=8, year=2026, show_all=True)
    by_code = {r.consumable_code: r for r in resp.records}

    # Inherited fixed MSL from 2026-10 (ABB100012QC=750)
    assert by_code["ABB100012QC"].minimum_stock_level == Decimal("750.0000")
    assert by_code["ABB100012QC"].system_recommended_qty == Decimal("2000.0000")  # 750 + 5000 - 3750

    # Local 2026-08 override takes precedence (ABA100009QC=1000 instead of 950)
    assert by_code["ABA100009QC"].minimum_stock_level == Decimal("1000.0000")

    # Inherited 10d MSL days override with August's working_days=26 -> 260 / (26/10) = 100
    assert by_code["GAA000061QC"].minimum_stock_level == Decimal("100.0000")

    # Inherited PRODUCTION_ONLY demand source policy suppresses August P1 request (3000)
    assert by_code["NBQ000031QC"].demand_source_policy == "PRODUCTION_ONLY"
    assert by_code["NBQ000031QC"].required_qty == Decimal("4000.0000")
    assert by_code["NBQ000031QC"].calculation_sources["demand_provenance"]["suppressed_requests_qty"] == "3000.0000"


# 20. Canonical StockParameter fallback + per-month Mon-Sat working_days when target month has no SPB
def test_20_canonical_stock_parameter_fallback_and_month_working_days(db):
    from app.services.monthly_purchase import resolve_default_working_days

    assert resolve_default_working_days(2026, 8) == Decimal("26")
    assert resolve_default_working_days(2026, 10) == Decimal("27")

    _oct_ver, _oct_ib, _oct_st, oct_p_batch, _oct_req = _setup_month(db, month=10, year=2026)
    oct_p_batch.summary = {
        "working_days": 27,
        "msl_days": 10,
        "msl_rounding_policy": "ROUNDUP_INTEGER",
    }
    db.flush()

    # Create 2026-08 month WITHOUT a StockParameterBatch
    aug_ver, aug_ib, aug_st, aug_p_batch, aug_req = _setup_month(db, month=8, year=2026)
    db.delete(aug_p_batch)
    db.flush()

    u_nos = db.query(Unit).filter_by(code="NOS").first()
    c_a = Consumable(
        id=uuid4(), item_id="FB_TEST_A", name="Fallback Item A",
        category="General", type_of_material="General", rule_type="DIRECT",
        purchasing_unit="NOS", unit_id=u_nos.id, rate=Decimal("10.00"),
    )
    c_b = Consumable(
        id=uuid4(), item_id="FB_TEST_B", name="Fallback Item B",
        category="General", type_of_material="General", rule_type="DIRECT",
        purchasing_unit="NOS", unit_id=u_nos.id, rate=Decimal("20.00"),
    )
    db.add_all([c_a, c_b])
    db.flush()

    # Canonical 2026-10 StockParameter rows (NOT cloned into 2026-08!)
    db.add_all([
        StockParameter(id=uuid4(), batch_id=oct_p_batch.id, item_id="FB_TEST_A", consumable_id=c_a.id, min_order_qty=Decimal("500.0000")),
        StockParameter(id=uuid4(), batch_id=oct_p_batch.id, item_id="FB_TEST_B", consumable_id=c_b.id, min_order_qty=Decimal("10.0000")),
        StockStatementLine(id=uuid4(), batch_id=aug_st.id, item_id="FB_TEST_A", consumable_id=c_a.id, closing_qty=Decimal("29.0000"), unit="NOS"),
        StockStatementLine(id=uuid4(), batch_id=aug_st.id, item_id="FB_TEST_B", consumable_id=c_b.id, closing_qty=Decimal("0.0000"), unit="NOS"),
        RequirementRequest(id=uuid4(), import_batch_id=aug_req.id, consumable_id=c_a.id, planning_month=8, planning_year=2026, source_type="PLANT", source_code="P1", quantity=Decimal("26.0000"), unit="NOS", status="ACTIVE"),
        RequirementRequest(id=uuid4(), import_batch_id=aug_req.id, consumable_id=c_b.id, planning_month=8, planning_year=2026, source_type="PLANT", source_code="P1", quantity=Decimal("260.0000"), unit="NOS", status="ACTIVE"),
    ])
    db.commit()

    # Confirm DB has only 1 StockParameterBatch and 2 StockParameter rows (zero cloning!)
    assert db.query(StockParameterBatch).count() == 1
    assert db.query(StockParameter).count() == 2

    resp = list_purchase_workspace(db, month=8, year=2026, show_all=True)
    by_code = {r.consumable_code: r for r in resp.records}

    rec_a = by_code["FB_TEST_A"]
    assert rec_a.input_issues == []
    assert rec_a.calculation_sources["stock_parameter_source"] == "CANONICAL_FALLBACK (2026-10)"
    assert rec_a.calculation_sources["working_days"] == "26"
    # MSL = CEILING(26 / (26/10)) = 10; need = 10 + 26 - 29 = 7 -> MOQ floor 500
    assert rec_a.minimum_stock_level == Decimal("10.0000")
    assert rec_a.minimum_order_qty == Decimal("500.0000")
    assert rec_a.system_recommended_qty == Decimal("500.0000")
    assert rec_a.purchase_value == Decimal("5000.00000000")

    rec_b = by_code["FB_TEST_B"]
    assert rec_b.calculation_sources["working_days"] == "26"
    # With wd=26: CEILING(260 / (26/10)) = 100 (with wd=27 it would have been 97!)
    assert rec_b.minimum_stock_level == Decimal("100.0000")
    assert rec_b.system_recommended_qty == Decimal("360.0000")


# 21. Requirement workspace API & Excel export parity with Purchase workspace
def test_21_requirement_workspace_and_export_parity_with_purchase(db):
    import io
    import openpyxl
    from app.services.requirements_workspace import calculate_workspace_requirements, export_requirements_excel

    ver, ib, st_batch, p_batch, req_batch = _setup_month(db, month=10, year=2026)
    aux_batch = RequirementRequestBatch(
        id=uuid4(),
        planning_month=10,
        planning_year=2026,
        source_type="AUXILIARY",
        source_code="POWDER_COATING",
        source_filename="oct.xlsx",
        file_hash="aux_hash_21",
        status="ACTIVE",
    )
    db.add(aux_batch)
    p_batch.summary = {
        "working_days": 27,
        "msl_days": 10,
        "msl_rounding_policy": "ROUNDUP_INTEGER",
        "demand_source_policy_by_item": {
            "ABA100009QC": "AUXILIARY_ONLY",
            "NBQ000032QC": "PRODUCTION_ONLY",
        },
    }
    db.flush()

    u_kgs = db.query(Unit).filter_by(code="KGS").first()
    u_nos = db.query(Unit).filter_by(code="NOS").first()

    # Request item with output_per_unit > 1 -> must NOT be divided by 15
    c_wire = Consumable(
        id=uuid4(), item_id="ABB100002QC", name="Welding Wire 1.2mm",
        category="Production consumables", type_of_material="Welding Wires",
        rule_type="DIRECT", output_per_unit=Decimal("15.0000"),
        purchasing_unit="KGS", unit_id=u_kgs.id, rate=Decimal("100.50"),
    )
    # AUXILIARY_ONLY item with output_per_unit > 1 + competing raw plant request
    c_lpg = Consumable(
        id=uuid4(), item_id="ABA100009QC", name="LPG",
        category="Powder coating Consumables", type_of_material="LPG",
        rule_type="DIRECT", output_per_unit=Decimal("40.0000"),
        purchasing_unit="KGS", unit_id=u_kgs.id, rate=Decimal("98.00"),
    )
    # PRODUCTION_ONLY multi-part item + competing raw plant request + partial stock
    c_bag = Consumable(
        id=uuid4(), item_id="NBQ000032QC", name="Polybag 32",
        category="Packing", type_of_material="Packing",
        rule_type="PRODUCTION_RATE", output_per_unit=Decimal("1.0000"),
        purchasing_unit="NOS", unit_id=u_nos.id, rate=Decimal("1.75"),
    )
    db.add_all([c_wire, c_lpg, c_bag])
    db.flush()

    db.add_all([
        StockStatementLine(id=uuid4(), batch_id=st_batch.id, item_id="ABB100002QC", closing_qty=Decimal("500.0000"), unit="KGS"),
        StockStatementLine(id=uuid4(), batch_id=st_batch.id, item_id="ABA100009QC", closing_qty=Decimal("7609.4900"), unit="KGS"),
        StockStatementLine(id=uuid4(), batch_id=st_batch.id, item_id="NBQ000032QC", closing_qty=Decimal("3000.0000"), unit="NOS"),
        RequirementRequest(id=uuid4(), import_batch_id=req_batch.id, consumable_id=c_wire.id, planning_month=10, planning_year=2026, source_type="PLANT", source_code="P2", quantity=Decimal("2150.0000"), unit="KGS", status="ACTIVE"),
        RequirementRequest(id=uuid4(), import_batch_id=req_batch.id, consumable_id=c_lpg.id, planning_month=10, planning_year=2026, source_type="PLANT", source_code="P5", quantity=Decimal("8550.0000"), unit="KGS", status="ACTIVE"),
        RequirementRequest(id=uuid4(), import_batch_id=aux_batch.id, consumable_id=c_lpg.id, planning_month=10, planning_year=2026, source_type="AUXILIARY", source_code="POWDER_COATING", quantity=Decimal("14530.0000"), unit="KGS", status="ACTIVE"),
        RequirementRequest(id=uuid4(), import_batch_id=req_batch.id, consumable_id=c_bag.id, planning_month=10, planning_year=2026, source_type="PLANT", source_code="P3", quantity=Decimal("3500.0000"), unit="NOS", status="ACTIVE"),
    ])
    _add_production_demand(db, ver, ib, c_bag, Decimal("2382.0000"), u_nos, tool_life=1)
    first_calc = db.query(CalculatedRequirement).filter_by(consumable_id=c_bag.id).one()
    first_item = db.get(PRDOrderItem, first_calc.prd_order_item_id)
    prod_2 = Product(id=uuid4(), code="P_NBQ32_2", name="Part 2", uom="PCS")
    db.add(prod_2)
    db.flush()
    item_2 = PRDOrderItem(
        id=uuid4(), planning_version_id=ver.id, header_id=first_item.header_id, source_row_number=2,
        product_code=prod_2.code, product_id=prod_2.id, plant_code="P1",
        planned_quantity=Decimal("100"), uom="PCS", target_period=ver.planning_period,
    )
    db.add(item_2)
    db.flush()
    db.add(CalculatedRequirement(
        id=uuid4(), planning_version_id=ver.id, prd_order_item_id=item_2.id,
        product_id=prod_2.id, process_id=first_calc.process_id, consumable_id=c_bag.id,
        rule_id=first_calc.rule_id, rule_type="PRODUCTION_RATE", rule_version=1, parameters={},
        source_production_qty=Decimal("100"), raw_requirement=Decimal("2400.0000"),
        rounding_policy="CEIL", rounding_precision=0, calculated_qty=Decimal("2400.0000"),
        calculation_steps=[], explanation_payload={}, unit_id=u_nos.id, uom=u_nos.code,
    ))
    db.commit()

    req_rows = calculate_workspace_requirements(db, month=10, year=2026, show_all=True)
    pw_resp = list_purchase_workspace(db, month=10, year=2026, show_all=True)
    pw_by_code = {r.consumable_code: r for r in pw_resp.records}

    # 1. ABB100002QC: request NOT divided by output_per_unit=15; stock & shortage exact
    wire_row = next(r for r in req_rows if r.consumable_code == "ABB100002QC")
    assert Decimal(wire_row.required_qty) == Decimal("2150.0000") == pw_by_code["ABB100002QC"].required_qty
    assert Decimal(wire_row.stock_qty) == Decimal("500.0000") == pw_by_code["ABB100002QC"].stock_qty
    assert Decimal(wire_row.shortage_qty) == Decimal("1650.0000")

    # 2. ABA100009QC: AUXILIARY_ONLY -> Demand Type AUXILIARY, Req=14530 (not 23080, not divided by 40), raw P5=8550 kept
    lpg_row = next(r for r in req_rows if r.consumable_code == "ABA100009QC")
    assert lpg_row.demand_source_type == "AUXILIARY"
    assert Decimal(lpg_row.required_qty) == Decimal("14530.0000") == pw_by_code["ABA100009QC"].required_qty
    assert Decimal(lpg_row.total_requirement_qty) == Decimal("14530.0000")
    assert Decimal(lpg_row.plant_5_qty) == Decimal("8550.0000")
    assert Decimal(lpg_row.stock_qty) == Decimal("7609.4900")
    assert Decimal(lpg_row.shortage_qty) == Decimal("6920.5100")

    # 3. NBQ000032QC: PRODUCTION_ONLY across 2 part rows -> Req sum=4782 (not 8282/11782), Shortage sum=1782 (no double-subtract)
    bag_rows = [r for r in req_rows if r.consumable_code == "NBQ000032QC"]
    assert len(bag_rows) == 2
    assert all(r.demand_source_type == "PRODUCTION" for r in bag_rows)
    assert all(Decimal(r.plant_3_qty) == Decimal("3500.0000") for r in bag_rows)
    assert sum((Decimal(r.required_qty) for r in bag_rows), Decimal("0")) == Decimal("4782.0000") == pw_by_code["NBQ000032QC"].required_qty
    assert sum((Decimal(r.shortage_qty) for r in bag_rows), Decimal("0")) == Decimal("1782.0000")

    # 4. Excel export matches Requirement API & Purchase workspace verbatim
    wb = openpyxl.load_workbook(io.BytesIO(export_requirements_excel(db, month=10, year=2026, show_all=True)), data_only=True)
    ws = wb["Consumable Requirements"]
    hdrs = [ws.cell(row=5, column=c).value for c in range(1, ws.max_column + 1)]
    ci_code = hdrs.index("Consumable Item ID") + 1
    ci_req = hdrs.index("Required Qty") + 1
    ci_stk = hdrs.index("Stock Qty") + 1
    ci_short = hdrs.index("Shortage Qty") + 1
    ci_type = hdrs.index("Demand Type") + 1
    xls_rows = {}
    for rr in range(6, ws.max_row + 1):
        code = ws.cell(row=rr, column=ci_code).value
        if code:
            xls_rows.setdefault(code, []).append((
                ws.cell(row=rr, column=ci_type).value,
                Decimal(str(ws.cell(row=rr, column=ci_req).value)),
                Decimal(str(ws.cell(row=rr, column=ci_stk).value)),
                Decimal(str(ws.cell(row=rr, column=ci_short).value)),
            ))
    wb.close()
    assert xls_rows["ABB100002QC"][0][1:] == (Decimal("2150"), Decimal("500"), Decimal("1650"))
    assert xls_rows["ABA100009QC"][0][0] == "AUXILIARY"
    assert xls_rows["ABA100009QC"][0][1:] == (Decimal("14530"), Decimal("7609.49"), Decimal("6920.51"))
    assert sum((x[1] for x in xls_rows["NBQ000032QC"]), Decimal("0")) == Decimal("4782")
    assert sum((x[3] for x in xls_rows["NBQ000032QC"]), Decimal("0")) == Decimal("1782")
