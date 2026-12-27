"""Unit and integration tests for the Packing Items auxiliary demand pipeline."""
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
from app.services.packing_auxiliary import (
    ALL_PACKING_ITEMS,
    calculate_packing_requirements,
    parse_packing_workbook,
    sync_packing_auxiliary_requests,
)
from app.services.purchase_workspace import list_purchase_workspace

# Verified October 2026 parsed workbook inputs
OCT_PARSED = {
    "file_hash": "oct_pack_sha",
    "prd_by_part": {
        "G4300280": Decimal("16680"),
        "G4300270": Decimal("0"),
        "G4124100": Decimal("52680"),
        "N5227100": Decimal("26460"),
        "N6220190": Decimal("10656"),
        "N6221610": Decimal("30744"),
        "2816A02301": Decimal("0"),
    },
    "po_direct": {
        "E55": Decimal("2850"),
        "E85": Decimal("1000"),
        "E86": Decimal("1000"),
        "E225": Decimal("171219"),
    },
    "sheet_cells": {
        "packing": {
            "U23": Decimal("28"),
            "U29": Decimal("55"),
            "U60": Decimal("308"),
            "U73": Decimal("29"),
            "U77": Decimal("0"),
            "U80": Decimal("0"),
            "U112": Decimal("63"),
            "U127": Decimal("110"),
            "T193": Decimal("33248"),
        },
        "Packing list for Al parts": {
            "G26": Decimal("28"),
            "G28": Decimal("0"),
            "G65": Decimal("505"),
            "G80": Decimal("881"),
            "G83": Decimal("1180"),
            "G84": Decimal("2566"),
        },
        "packing list for tafe ": {
            "K121": Decimal("4"),
            "L122": Decimal("11764"),
        },
        "Label & ribbon printing list": {
            "F79": Decimal("4640.333333333333"),
        },
    },
    "plan_fixed": {
        "GAQ000079QC": Decimal("450"),
        "ABB100052QC": Decimal("30"),
    },
}

# (code, name, opu, p_unit, rate, stock, moq, raw_req_source, raw_req_qty, exp_req, exp_msl, exp_ord)
PACKING_SPECS = [
    ("CBB716118MH", "Bubble Cover 58x8", "1", "Nos", "13.25", "2015", "2000", None, None, "16680", "6178", "20843"),
    ("ADQ000149QC", "Paper Board 11.5x10", "0.5", "Nos", "1.35", "1000", "5000", None, None, "33360", "12356", "44716"),
    ("NBQ000066QC", "HM Pouch 16x57", "1", "Nos", "3.90", "12378", "10000", None, None, "16680", "9267", "13569"),
    ("AFL000070QC", "Corrugated Box 200x380x120", "2", "Nos", "19.50", "7272", "4000", None, None, "26340", "9756", "28824"),
    ("CBB716119MH", "Bubble Cover 18x9", "1", "Nos", "6.55", "7000", "2000", None, None, "52680", "19512", "65192"),
    ("NBQ000065QC", "HM HDPE Plain Bag 17x25", "28", "kgs.", "187.00", "319.2", "400", "SALES", "200", "2424", "898", "3002.8"),
    ("NBQ000096QC", "Corrugated Box 96", "1", "Nos", "85.00", "0", "100", None, None, "0", "0", "0"),
    ("NBQ000097QC", "Corrugated Box 97", "1", "Nos", "75.00", "0", "100", None, None, "0", "0", "0"),
    ("PBQ000001QC", "Packing Tape 2 Brown", "50", "Roll", "35.00", "4072", "72", "SALES", "900", "659", "245", "0"),
    ("PEQ000179QC", "Leyparts Sticker", "1", "Nos", "0.20", "2930", "0", "QAD", "11000", "4850", "1797", "3717"),
    ("PEQ000103QC", "Ok Sticker", "1", "Nos", "0.12", "48000", "5000", "QAD", "90000", "171219", "63415", "186634"),
    ("NBQ000046QC", "HM HDPE Plain Bag 8x10", "162", "kgs.", "187.00", "34.3", "30", "SALES", "200", "1", "1", "0"),
    ("NBQ000147QC", "HM HDPE Plain Bag 10x10", "123", "kgs.", "187.00", "9.1", "30", "SALES", "250", "1", "1", "0"),
    ("NBQ000043QC", "HM HDPE Plain Bag 8x20", "79", "kgs.", "187.00", "34", "30", "SALES", "200", "2", "1", "0"),
    ("NBQ000038QC", "HM HDPE Plain Bag 10x25", "48", "kgs.", "187.00", None, "30", "SALES", "200", "2", "1", "30"),
    ("NBQ000040QC", "HM HDPE Plain Bag 15x15", "49", "kgs.", "187.00", "24.1", "30", "SALES", "250", "7", "3", "0"),
    ("NBQ000042QC", "HM HDPE Plain Bag 17x20", "33", "kgs.", "187.00", None, "30", "SALES", "200", "1", "1", "30"),
    ("NBQ000039QC", "HM HDPE Plain Bag 25x25", "20", "kgs.", "187.00", None, "30", "SALES", "50", "0", "0", "0"),
    ("NBQ000041QC", "HM HDPE Plain Bag 25x35", "20", "kgs.", "187.00", "27.4", "30", "SALES", "120", "0", "0", "0"),
    ("NBQ000003QC", "Bubble Sheet", "1", "Mtr.", "22.00", None, "100", "SALES", "30", "1180", "438", "1618"),
    ("NBQ000014QC", "Corrugated Box 260x260x200", "1", "Nos", "35.50", "450", "0", "SALES", "500", "505", "188", "243"),
    ("NBQ000011QC", "Corrugated Box 550x350x220", "1", "Nos", "78.75", "442", "0", "SALES", "1000", "881", "327", "766"),
    ("NBQ000020QC", "Corrugated Box 545x375x410", "1", "Nos", "117.00", "100", "0", "SALES", "500", "28", "11", "0"),
    ("AFL000053QC", "Divider 550x350", "1", "Nos", "6.50", None, "0", "SALES", "1000", "0", "0", "0"),
    ("GAQ000078QC", "Pvc Strapping", "1", "Nos", "247.00", "16", "0", "SALES", "40", "4", "2", "0"),
    ("GAQ000159QC", "12mm PP Strapping", "600", "ROLLS", "797.00", "15", "0", "SALES", "30", "40", "15", "40"),
    ("PEQ000101QC", "Barcode Label 75x50", "1000", "Roll", "235.00", None, "3", "SALES", "20", "5", "2", "7"),
    ("PEQ000177QC", "Wax Resin Ribbon", "3000", "Roll", "423.00", "6", "1", "SALES", "10", "2", "1", "0"),
    ("GAQ000079QC", "Packing Clip 1/2", "30", "kgs.", "118.50", "3", "0", "SALES", "10", "15", "6", "18"),
    ("ABB100052QC", "Nylon Rope", "1", "kgs.", "75.00", None, "0", "SALES", "30", "90", "34", "124"),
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
        summary={"working_days": 27, "msl_days": 10},
        uploaded_by=user.id,
    )
    sales_batch = RequirementRequestBatch(
        id=uuid4(),
        planning_month=10,
        planning_year=2026,
        source_type="DEPARTMENT",
        source_code="SALES",
        source_filename="oct.xlsx",
        file_hash="sales_hash",
        status="ACTIVE",
        uploaded_by=user.id,
    )
    qad_batch = RequirementRequestBatch(
        id=uuid4(),
        planning_month=10,
        planning_year=2026,
        source_type="DEPARTMENT",
        source_code="QAD",
        source_filename="oct.xlsx",
        file_hash="qad_hash",
        status="ACTIVE",
        uploaded_by=user.id,
    )
    session.add_all([ib, st_batch, p_batch, sales_batch, qad_batch])
    session.flush()

    batches = {"SALES": sales_batch, "QAD": qad_batch}
    for code, name, opu, p_unit, rate, stock, moq, req_src, req_qty, *_ in PACKING_SPECS:
        c = Consumable(
            id=uuid4(),
            item_id=code,
            name=name,
            category="Production consumables",
            type_of_material="Packing Items",
            rule_type="DIRECT",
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
            min_order_qty=Decimal(moq),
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
        if req_src is not None and req_qty is not None:
            session.add(RequirementRequest(
                id=uuid4(),
                planning_month=10,
                planning_year=2026,
                source_type="DEPARTMENT",
                source_code=req_src,
                consumable_id=c.id,
                quantity=Decimal(req_qty),
                unit=p_unit.rstrip(".").upper(),
                import_batch_id=batches[req_src].id,
                status="ACTIVE",
            ))
    session.commit()


def test_calculate_packing_all_28_items_exact_decimal():
    opu_map = {spec[0]: Decimal(spec[2]) for spec in PACKING_SPECS}
    results = calculate_packing_requirements(
        prd_by_part=OCT_PARSED["prd_by_part"],
        po_direct=OCT_PARSED["po_direct"],
        sheet_cells=OCT_PARSED["sheet_cells"],
        plan_fixed=OCT_PARSED["plan_fixed"],
        output_per_unit_by_item=opu_map,
    )
    assert set(results.keys()) == set(ALL_PACKING_ITEMS)
    for spec in PACKING_SPECS:
        code, exp_req = spec[0], Decimal(spec[9])
        assert results[code].required_qty == exp_req, f"{code}: {results[code].required_qty} != {exp_req}"


def test_parse_packing_workbook_all_sheets():
    wb = openpyxl.Workbook()
    ws_po = wb.active
    ws_po.title = "Prd. Order"
    ws_po.cell(row=1, column=1, value="KNL")
    ws_po.cell(row=55, column=5, value=2850)
    ws_po.cell(row=85, column=5, value=1000)
    ws_po.cell(row=86, column=5, value=1000)
    ws_po.cell(row=225, column=5, value=171219)
    ws_po.cell(row=524, column=2, value="G4300270")
    ws_po.cell(row=524, column=5, value=0)
    ws_po.cell(row=525, column=2, value="G4124100")
    ws_po.cell(row=525, column=5, value=52680)
    ws_po.cell(row=526, column=2, value="G4300280")
    ws_po.cell(row=526, column=5, value=16680)

    ws_pack = wb.create_sheet("packing")
    ws_pack.cell(row=112, column=21, value=63)
    ws_pack.cell(row=193, column=20, value=33248)

    ws_al = wb.create_sheet("Packing list for Al parts")
    ws_al.cell(row=83, column=7, value=1180)
    ws_al.cell(row=84, column=7, value=2566)

    ws_tafe = wb.create_sheet("packing list for tafe ")
    ws_tafe.cell(row=121, column=11, value=4)
    ws_tafe.cell(row=122, column=12, value=11764)

    ws_lbl = wb.create_sheet("Label & ribbon printing list")
    ws_lbl.cell(row=79, column=6, value=4640.3333)

    ws_plan = wb.create_sheet("Plan")
    ws_plan.cell(row=649, column=27, value=450)
    ws_plan.cell(row=739, column=27, value=30)

    buf = io.BytesIO()
    wb.save(buf)

    parsed = parse_packing_workbook(buf.getvalue())
    assert parsed["prd_by_part"]["G4300280"] == Decimal("16680.0000")
    assert parsed["prd_by_part"]["G4124100"] == Decimal("52680.0000")
    assert parsed["po_direct"]["E225"] == Decimal("171219.0000")
    assert parsed["sheet_cells"]["packing"]["U112"] == Decimal("63.0000")
    assert parsed["sheet_cells"]["packing"]["T193"] == Decimal("33248.0000")
    assert parsed["sheet_cells"]["Packing list for Al parts"]["G83"] == Decimal("1180.0000")
    assert parsed["sheet_cells"]["packing list for tafe "]["L122"] == Decimal("11764.0000")
    assert parsed["sheet_cells"]["Label & ribbon printing list"]["F79"] == Decimal("4640.3333")
    assert parsed["plan_fixed"]["GAQ000079QC"] == Decimal("450.0000")
    assert parsed["plan_fixed"]["ABB100052QC"] == Decimal("30.0000")


def test_sync_idempotent_auxiliary_only_and_purchase_workspace(db):
    session, u_pcs, user = db
    _seed_oct_2026(session, u_pcs, user)

    first = sync_packing_auxiliary_requests(
        session, month=10, year=2026, parsed_data=OCT_PARSED, source_filename="oct.xlsx", uploaded_by=user.id
    )
    second = sync_packing_auxiliary_requests(
        session, month=10, year=2026, parsed_data=OCT_PARSED, source_filename="oct.xlsx", uploaded_by=user.id
    )
    session.commit()

    assert first["superseded_batches"] == 0
    assert second["superseded_batches"] == 1
    active_rows = session.scalars(
        select(RequirementRequest).where(
            RequirementRequest.source_type == "AUXILIARY",
            RequirementRequest.source_code == "PACKING",
            RequirementRequest.status == "ACTIVE",
        )
    ).all()
    assert len(active_rows) == 30

    resp = list_purchase_workspace(session, month=10, year=2026, show_all=True)
    by_code = {r.consumable_code: r for r in resp.records}

    for code, _n, _opu, _u, _r, _s, _m, req_src, req_qty, exp_req, exp_msl, exp_ord in PACKING_SPECS:
        rec = by_code[code]
        assert rec.required_qty == Decimal(exp_req), f"{code} req: {rec.required_qty} != {exp_req}"
        assert rec.minimum_stock_level == Decimal(exp_msl), f"{code} msl: {rec.minimum_stock_level} != {exp_msl}"
        assert rec.system_recommended_qty == Decimal(exp_ord), f"{code} ord: {rec.system_recommended_qty} != {exp_ord}"
        assert rec.demand_source_policy == "AUXILIARY_ONLY"
        assert "auxiliary_provenance" in (rec.calculation_sources or {})
        if req_src is not None and req_qty is not None:
            assert rec.calculation_sources["demand_provenance"]["suppressed_requests_qty"] == str(Decimal(req_qty).quantize(Decimal("0.0001")))

    # NBQ000066QC specifically uses 15 MSL days
    assert by_code["NBQ000066QC"].minimum_stock_level == Decimal("9267")

    # Zero-requirement items MUST stay 0 and NOT fall back to Sales requests
    for zero_code in ("NBQ000039QC", "NBQ000041QC", "AFL000053QC"):
        rec = by_code[zero_code]
        assert rec.required_qty == Decimal("0.0000")
        assert rec.system_recommended_qty == Decimal("0.0000")
        assert rec.ambiguous_demand is True
        assert "not falling back silently" in (rec.ambiguous_demand_details or "")
