# KNL Consumable ERP System

An enterprise resource planning platform engineered for automotive component manufacturing, providing deterministic consumable demand planning, stock projection, and purchase order recommendation for KNL plants.

---

## Quick Navigation

* **Project Structure & Architecture**: [`PROJECT_STRUCTURE.md`](PROJECT_STRUCTURE.md)
* **Authoritative Documentation**: [`docs/README.md`](docs/README.md)
* **Code & Workflow Context**: [`docs/PROJECT_CONTEXT.md`](docs/PROJECT_CONTEXT.md)
* **Approved Purchase Formulas**: [`docs/25_COMPANY_MONTHLY_PURCHASE.md`](docs/25_COMPANY_MONTHLY_PURCHASE.md)
* **Backend Service**: [`backend/README.md`](backend/README.md)
* **Frontend Web App**: [`frontend/README.md`](frontend/README.md)

---

## Core Stack

* **Backend**: Python 3.12+, FastAPI, Pydantic, SQLAlchemy 2.0, Alembic, PostgreSQL (Supabase pooler)
* **Frontend**: React 18, TypeScript, Vite, Tailwind CSS, Lucide Icons
* **Spreadsheet Processing**: openpyxl (zero pandas dependency in core formula engines)
* **Testing**: Pytest (45+ backend test suites), Vitest & Playwright (frontend)

---

## Operating Principles

1. **Deterministic Calculations Only**: No AI/ML in business calculations. All requirement and purchase planning formulas are 100% deterministic and match company contracts.
2. **Two-Tier Gating**:
   * Requirement version must be approved before purchase recommendation submission.
   * Purchase order (PO) creation strictly requires an approved `PurchaseApproval` record.
3. **Approved Purchase Formula**:
   $$\text{Net Need} = \text{Requirement} + \text{MSL} - \text{Closing Stock}$$
   $$\text{Order Qty} = \text{IF}(\text{Net Need} > 0, \max(\text{Net Need}, \text{MOQ}), 0)$$
4. **Demand Separation**: Production demand (BOM norm $\times$ production) and plant/department indents are consolidated cleanly without double-counting or unit conflation.

---

## Getting Started

### 1. Backend Service
```powershell
cd backend
.venv\Scripts\Activate.ps1
$env:PYTHONPATH='backend'
python -m uvicorn app.main:app --reload --port 8000
```

### 2. Frontend Application
```powershell
cd frontend
npm install
npm run dev
```

### 3. Running Regression Tests
```powershell
cd backend
$env:PYTHONPATH='backend'
pytest app/tests/test_purchase_formula_fixes.py app/tests/test_basic_norms.py app/tests/test_tool_life_requirements.py
```

---

## Audit & Reconciliation Artefacts

* **Step 4.1 Audit Report**: [`Step_4_1_Export_Approval_Readiness_Audit.md`](Step_4_1_Export_Approval_Readiness_Audit.md)
* **Step 4.2 Master Data Review**: [`KNL_Step4_2_Master_Data_Audit_Report.md`](KNL_Step4_2_Master_Data_Audit_Report.md)
* **Step 4.3 Correction Execution Report**: [`KNL_Step4_3_Correction_Execution_Report.md`](KNL_Step4_3_Correction_Execution_Report.md)
* **October 2026 Purchase Reconciliation**: [`October_2026_Purchase_Reconciliation_Final_Audit.xlsx`](October_2026_Purchase_Reconciliation_Final_Audit.xlsx)
