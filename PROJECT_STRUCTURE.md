# KNL Consumable ERP — Project Architecture & Codebase Structure

**Document Version**: 2.0  
**Last Updated**: November 2026  
**Governing Standard**: KNL Deterministic Consumable Procurement & Inventory Architecture  

---

## 1. High-Level System Architecture

The **KNL Consumable ERP** is a mission-critical, enterprise resource planning system engineered for automotive component manufacturing. It automates deterministic consumable planning, plant and department demand consolidation, inventory projection, and purchase order recommendation for KNL plants.

```mermaid
flowchart TD
    subgraph Inputs["1. External Inputs (Monthly Imports & Indents)"]
        A1["PRD Production Plan<br/>(Pro.Order.xlsx)"]
        A2["Direct Plant & Dept Indents<br/>(Plants I–V, Tool Room, PMD, etc.)"]
        A3["Stores Stock Statements<br/>(Previous Month Closing Stock)"]
        A4["GRN Receipts<br/>(Actual ERP Receipts)"]
    end

    subgraph Core["2. KNL ERP Core Engine (FastAPI & PostgreSQL)"]
        B1["PRD Staging & Versioning<br/>(Planning Versions R0 → R1)"]
        B2["Requirement Engine<br/>(Production Norms + Direct Requests)"]
        B3["Inventory Control Engine<br/>(MSL, Closing Stock, Lead Times)"]
        B4["Purchase Engine<br/>(Net Need = Req + MSL - Stock)<br/>(Order Qty = IF(Net Need > 0, MAX(Net Need, MOQ), 0))"]
        B5["Two-Tier Approval Gate<br/>(Requirement Sign-Off + PO Authorization)"]
    end

    subgraph Outputs["3. Operational Outputs & Downstream Workflows"]
        C1["Purchase Workspace & Excel Export"]
        C2["Authorized Purchase Orders (POs)"]
        C3["Stores Stock Adjustments & GRN Reconciliation"]
        C4["Executive Audit & Governance Reports"]
    end

    A1 --> B1
    A2 --> B2
    B1 --> B2
    B2 --> B3
    A3 --> B3
    B3 --> B4
    B4 --> B5
    B5 --> C1
    B5 --> C2
    A4 --> C3
    C2 --> C3
    B5 --> C4
```

---

## 2. Repository Directory Layout

```text
KN-erp/
├── backend/                  # FastAPI + SQLAlchemy Backend Service
│   ├── alembic/              # Database Schema Migrations
│   ├── app/                  # Application Core Codebase
│   │   ├── api/              # API Routing & Dependency Injection
│   │   ├── core/             # Configuration, Logging, Error Handlers, RBAC Matrix
│   │   ├── db/               # Engine, Session Factory, Admin Provisioning
│   │   ├── domain/           # Pure, Independently Testable Business Logic Engines
│   │   ├── models/           # SQLAlchemy Declarative Models (20+ entities)
│   │   ├── modules/          # Feature API Controllers & Routers
│   │   ├── repositories/     # Data Access Objects & Query Helpers
│   │   ├── schemas/          # Pydantic Request/Response DTOs
│   │   ├── security/         # Authentication, JWT Tokens, Password Hashing
│   │   ├── services/         # Application Services & Business Orchestration
│   │   ├── tests/            # Pytest Suite (45+ unit & integration test files)
│   │   └── main.py           # FastAPI Application Entrypoint
│   ├── pyproject.toml        # Backend Dependencies & Packaging (uv/pip)
│   └── alembic.ini           # Alembic Database Configuration
│
├── frontend/                 # React 18 + TypeScript + Vite + Tailwind CSS
│   ├── src/                  # Frontend Source Code
│   │   ├── api/              # HTTP Client & API Service Wrappers
│   │   ├── assets/           # Logos, SVGs, and Static Images
│   │   ├── components/       # Reusable UI Components (AppShell, DataTable, Modals)
│   │   ├── features/         # Domain-Specific Frontend Workspaces
│   │   │   ├── admin/        # User & RBAC Management
│   │   │   ├── auth/         # Login & Session Management
│   │   │   ├── dashboard/    # Executive Dashboard & KPIs
│   │   │   ├── inventory/    # Stock Statements & Stock Parameters
│   │   │   ├── masters/      # Consumables, Suppliers, Products, Units
│   │   │   ├── plant_workflow/# Plant & Dept Indent Review
│   │   │   ├── po_grn/       # Purchase Orders & GRN Receiving
│   │   │   ├── prd/          # Production Plan Import & Staging
│   │   │   ├── purchasing/   # Purchase Workspace & Monthly Plan Review
│   │   │   ├── reports/      # Consumption & Audit Reports
│   │   │   └── requirements/ # Requirement Calculation & Issue Review
│   │   ├── hooks/            # Custom React Hooks
│   │   ├── pages/            # Root Page Views
│   │   └── test/             # Vitest & Testing Library Test Specs
│   ├── package.json          # Frontend Dependencies & Scripts
│   ├── vite.config.ts        # Vite Bundler Configuration
│   └── tailwind.config.js    # Tailwind Design System Configuration
│
├── docs/                     # Authoritative System Documentation & Contracts
│   ├── 01_PROJECT_SCOPE.md   # Project Scope & Objectives
│   ├── 02_PROJECT_RULES.md   # Core Engineering Rules & Prohibitions
│   ├── 03_TECH_STACK.md      # Approved Technology Stack
│   ├── 04_SYSTEM_ARCHITECTURE.md # Architecture & Layering Guidelines
│   ├── 05_DOMAIN_BUSINESS_RULES.md # Business Formulas & Decision Rules
│   ├── 06_DATABASE_AND_API_RULES.md # Database Conventions & API Design
│   ├── 13_AUTH_RBAC_CONTRACT.md # RBAC Permissions Contract
│   ├── 24_CENTRAL_BASIC_PLANNING_CONTRACT.md # Basic Planning Workflow
│   ├── 25_COMPANY_MONTHLY_PURCHASE.md # Approved Purchase Formulas (MOQ, MSL)
│   ├── PROJECT_CONTEXT.md    # Verified Code Review & Workflow Context
│   └── README.md             # Documentation Index & Mandatory Read Order
│
├── scratch/                  # Engineering Audit & Migration Scripts
└── output/                   # Generated Audit Workbooks & Purchase Exports
```

---

## 3. Backend Architecture (`backend/app/`)

The backend follows a strict **Clean Layered Architecture**. Business formulas are strictly isolated in the Domain Layer and cannot be embedded in UI controllers or ORM queries.

### 3.1 Software Layers & Responsibilities

```mermaid
flowchart TD
    API["1. API Layer (backend/app/api & modules/)<br/>• HTTP routing, authentication, request serialization<br/>• Never contains business or manufacturing formulas"]
    SVC["2. Service Layer (backend/app/services/)<br/>• Transaction boundaries, workflow orchestration<br/>• Coordinates DB sessions, domain engines, audit logging"]
    DOM["3. Domain Layer (backend/app/domain/)<br/>• Pure, deterministic mathematical engines<br/>• 100% testable without database or network"]
    REP["4. Persistence Layer (backend/app/models/ & db/)<br/>• SQLAlchemy ORM models, Alembic migrations<br/>• PostgreSQL connection pooling & session lifecycle"]

    API --> SVC
    SVC --> DOM
    SVC --> REP
```

### 3.2 Domain Engines (`backend/app/domain/`)

| Engine Directory | Module Name | Core Responsibility |
| :--- | :--- | :--- |
| [`domain/purchase_engine/`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/backend/app/domain/purchase_engine) | `monthly.py` | Calculates monthly purchase recommendations. Enforces approved company formula:<br/>$$\text{Net Need} = \text{Requirement} + \text{MSL} - \text{Closing Stock}$$<br/>$$\text{Order Qty} = \text{IF}(\text{Net Need} > 0, \max(\text{Net Need}, \text{MOQ}), 0)$$ |
| [`domain/requirement_engine/`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/backend/app/domain/requirement_engine) | `engine.py` | Multi-source demand consolidation. Computes production requirement from BOM norms and consolidates direct plant/dept indents without double-counting. |
| [`domain/inventory_engine/`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/backend/app/domain/inventory_engine) | `stock.py` | Usable inventory projection, MSL breach detection, lead-time deadlines, and safety stock evaluation. |
| [`domain/rules/`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/backend/app/domain/rules) | `models.py`, `handlers/` | Pydantic rule parameter models and evaluators for `TOOL_LIFE`, `DIRECT`, `PRODUCTION_RATE`, `AREA_COVERAGE`, and `PACKING_RATIO`. |

### 3.3 Core Database Models (`backend/app/models/`)

The database is built on PostgreSQL with strict foreign key constraints, indexes, and auditability:

```mermaid
erDiagram
    PlanningVersion ||--o{ PRDOrderItem : "contains"
    Product ||--o{ PRDOrderItem : "scheduled as"
    Product ||--o{ ConsumptionNorm : "mapped to"
    Consumable ||--o{ ConsumptionNorm : "consumed by"
    Process ||--o{ ConsumptionNorm : "executed on"
    Plant ||--o{ ConsumptionNorm : "located at"
    PlanningVersion ||--o{ CalculatedRequirement : "generates"
    PlanningVersion ||--o{ RequirementCalculationError : "logs"
    PlanningVersion ||--o{ PurchaseApproval : "submitted for"
    PurchaseApproval ||--o{ PurchaseOrder : "authorizes"
    Supplier ||--o{ PurchaseOrder : "issued to"
    PurchaseOrder ||--o{ GoodsReceiptNote : "fulfilled by"
    Consumable ||--o{ StockParameter : "controlled by"
```

* **Authentication & RBAC**: [`User`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/backend/app/models/auth.py), [`Role`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/backend/app/models/auth.py), [`Permission`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/backend/app/models/auth.py), [`UserRole`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/backend/app/models/auth.py)
* **Master Records**: [`Consumable`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/backend/app/models/inventory_masters.py), [`Supplier`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/backend/app/models/inventory_masters.py), [`Unit`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/backend/app/models/inventory_masters.py), [`Product`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/backend/app/models/masters.py), [`Plant`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/backend/app/models/production.py), [`Process`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/backend/app/models/production.py)
* **Planning & Demands**: [`PlanningVersion`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/backend/app/models/prd.py), [`PRDOrderItem`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/backend/app/models/prd.py), [`ConsumptionNorm`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/backend/app/models/rules.py), [`RequirementRequest`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/backend/app/models/requirement_requests.py)
* **Calculations & Audit**: [`CalculatedRequirement`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/backend/app/models/requirements.py), [`RequirementCalculationError`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/backend/app/models/requirements.py), [`AuditLog`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/backend/app/models/audit.py)
* **Procurement & Inventory**: [`StockParameter`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/backend/app/models/inventory_masters.py), [`PurchaseApproval`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/backend/app/models/purchase_approval.py), [`PurchaseOrder`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/backend/app/models/purchase_order.py), [`GoodsReceiptNote`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/backend/app/models/grn.py)

### 3.4 Key Application Services (`backend/app/services/`)

* [`purchase_workspace.py`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/backend/app/services/purchase_workspace.py): Renders the monthly purchasing grid, computes purchase recommendations, generates formatted Excel exports, and enforces two-tier approval gates.
* [`basic_planning.py`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/backend/app/services/basic_planning.py): Executes production requirement planning against PRD schedules and engineering norms.
* [`basic_norms.py`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/backend/app/services/basic_norms.py): Validates norm candidate selection, process validity, date effectiveness, and unit compatibility.
* [`purchase_order.py`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/backend/app/services/purchase_order.py): Transaction-safe PO commitment generation strictly blocked without an approved `PurchaseApproval`.
* [`grn_service.py`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/backend/app/services/grn_service.py): Atomically processes incoming GRN shipments, increments usable stock, and updates PO line fulfillment.

---

## 4. Frontend Architecture (`frontend/src/`)

The frontend is a modular Single Page Application (SPA) built with **React 18**, **TypeScript**, **Vite**, and **Tailwind CSS**.

### 4.1 Feature Workspaces (`frontend/src/features/`)

```text
frontend/src/features/
├── admin/            # User administration, role assignment, audit trail inspection
├── auth/             # Login forms, JWT token handling, session persistence
├── dashboard/        # Operational KPIs, alert widgets, system status
├── inventory/        # Monthly stock statements, stock parameters, usable balances
├── masters/          # Consumable catalog, supplier profiles, product catalog, units
├── plant_workflow/   # Plant indent approvals, additional request submissions
├── po_grn/           # Purchase order issuance, GRN receiving, delivery inspection
├── prd/              # Production order import (Pro.Order.xlsx) & revision tracking
├── purchasing/       # Purchase recommendation grid, approval workflow, Excel export
├── reports/          # Historical consumption reports, price variance tracking
└── requirements/     # Central basic requirement calculation & error resolution
```

### 4.2 Shared Component Library (`frontend/src/components/`)

* [`AppShell.tsx`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/frontend/src/components/AppShell.tsx): Unified application frame providing navigation header, plant indicators, and user session menu.
* [`Sidebar.tsx`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/frontend/src/components/Sidebar.tsx): Role-filtered navigation sidebar dynamically showing authorized modules.
* [`DataTable.tsx`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/frontend/src/components/DataTable.tsx): High-performance tabular data grid supporting sorting, filtering, pagination, and cell editing.
* [`ExcelUploadModal.tsx`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/frontend/src/components/ExcelUploadModal.tsx): Drag-and-drop modal for uploading PRD schedules, stock statements, and supplier catalogs.
* [`PageBoundary.tsx`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/frontend/src/components/PageBoundary.tsx): React Error Boundary preventing screen-wide crashes during runtime exceptions.

---

## 5. End-to-End Operational Lifecycle

The standard monthly operating sequence follows an audited 10-step path:

```mermaid
sequenceDiagram
    autonumber
    actor Admin as Admin / Planner
    actor Indenter as Plant In-Charge / Depts
    actor Buyer as Materials Manager / Purchase Officer
    participant ERP as KNL ERP Backend
    participant PO as Purchase Order & Stores

    Admin->>ERP: 1. Import PRD Schedule (Pro.Order.xlsx) -> Creates Revision R0
    Indenter->>ERP: 2. Submit Direct Indents (Plant I–V, Tool Room, PMD)
    Admin->>ERP: 3. Trigger Central Requirement Calculation Engine
    ERP-->>Admin: 4. Logs Calculated Demands & Highlights Configuration Errors (222 issues)
    Admin->>ERP: 5. Engineering Resolves Norms & Promotes Revision R0 -> R1
    Buyer->>ERP: 6. Import Stores Closing Stock & Review Stock Parameters
    ERP-->>Buyer: 7. Generates Purchase Recommendation (Net Need & MOQ Floor applied)
    Buyer->>ERP: 8. Submit Purchase Plan for Approval (Status: PENDING_APPROVAL)
    Admin->>ERP: 9. Approve Purchase Plan (Status: APPROVED)
    Buyer->>PO: 10. Generate Official Purchase Orders (POs) dispatched to Suppliers
```

---

## 6. Development, Testing & Verification Commands

### Backend Commands (from `backend/`)
```powershell
# Activate Python Virtual Environment
.venv\Scripts\Activate.ps1

# Run Complete Pytest Suite
$env:PYTHONPATH='backend'; pytest

# Run Formula & Purchase Engine Regression Tests
$env:PYTHONPATH='backend'; pytest app/tests/test_purchase_formula_fixes.py app/tests/test_basic_norms.py app/tests/test_tool_life_requirements.py

# Start Backend Development Server (Port 8000)
.venv\Scripts\python.exe -m uvicorn app.main:app --reload --port 8000
```

### Frontend Commands (from `frontend/`)
```powershell
# Install Node Packages
npm ci

# Run Vitest Frontend Unit Tests
npm test

# Start Vite Development Server (Port 5173)
npm run dev
```

---

## 7. Deliverables & Audit Artefacts Directory

* **Step 4.1 Audit**: [`Step_4_1_Export_Approval_Readiness_Audit.md`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/Step_4_1_Export_Approval_Readiness_Audit.md), [`Step_4_1_Requirement_Issues.xlsx`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/Step_4_1_Requirement_Issues.xlsx)
* **Step 4.2 Audit**: [`KNL_Step4_2_Master_Data_Audit_Report.md`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/KNL_Step4_2_Master_Data_Audit_Report.md), [`KNL_Step4_2_Engineering_Norm_Review.xlsx`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/KNL_Step4_2_Engineering_Norm_Review.xlsx)
* **Step 4.3 Audit**: [`KNL_Step4_3_Correction_Execution_Report.md`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/KNL_Step4_3_Correction_Execution_Report.md), [`KNL_Step4_3_Master_Data_Change_Log.xlsx`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/KNL_Step4_3_Master_Data_Change_Log.xlsx), [`KNL_Step4_3_Pending_Engineering_Inputs.xlsx`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/KNL_Step4_3_Pending_Engineering_Inputs.xlsx)
* **Reconciliation Workbooks**: [`October_2026_Purchase_Reconciliation_Final_Audit.xlsx`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/October_2026_Purchase_Reconciliation_Final_Audit.xlsx), [`Purchase_Workspace_Export_Oct2026.xlsx`](file:///c:/Users/YATHISH/OneDrive/Desktop/FSD-Chapters/INTERNSHIP'/KNL/KN-ERP/KN-erp/Purchase_Workspace_Export_Oct2026.xlsx)
