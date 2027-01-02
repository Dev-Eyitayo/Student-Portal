# Olive Platform — Super Admin Management System Specification

**Status:** Approved Scope & MVP Roadmap (Pre-Implementation)  
**Frontend:** Separate Admin Web App repository  
**Backend:** Shared `Olivet` FastAPI codebase (`/api/v1/platform-admin/...`)  
**Design Principle:** Build an intentional **business intelligence & operating system**—every metric, chart, and table must drive **Growth/GTM**, **Revenue/VC readiness**, or **Infrastructure reliability**, with strict boundaries between business intelligence, infrastructure ops, and governance.

---

## 1. Dedicated `platform_admins` Identity & Security Domain

Instead of overloading tenant `users` (`school_id IS NULL`), platform staff live in a dedicated **`platform_admins`** table.

- **Why separate:** Zero risk of tenant auth/RLS queries touching platform staff; starts with one role (`FOUNDER`) and expands cleanly (`FINANCE_OPS`, `GROWTH_OPS`, `SUPPORT`, `INFRA_ADMIN`) without polluting school `UserRole` enums.
- **Security rules:**
  - Separate JWT audience/signing context (`aud="olive-platform-admin"`), shorter TTLs (15m access / 4h refresh), `HttpOnly` refresh cookie scoped to `/api/v1/platform-admin`.
  - **Mandatory TOTP MFA** (`is_mfa_enabled=True`) on first login before any admin endpoint is accessible.
  - Separate `PLATFORM_ADMIN_CORS_ORIGINS` and block requests arriving on school custom domains.
  - **RLS discipline:** Cross-tenant aggregations run via `get_platform_admin_db` (`is_super_admin=True`); single-school drilldowns enforce `set_tenant_scope(target_school_id, is_super_admin=False)` so PostgreSQL RLS remains active as defense-in-depth.
  - Lock down `app/modules/identity/services/helpers.py` so `SCHOOL_ADMIN` can never manage or assign `SUPER_ADMIN`.
  - No silent impersonation; log every mutating admin action and sensitive school drilldown to `audit_logs` (with `app.is_super_admin = 'true'` when `school_id IS NULL`).

---

## 2. Six Separated Domains

| Domain | Audience | Core Question |
| :--- | :--- | :--- |
| **01. Executive Overview** (`/`) | Founders, VCs | *Is Olive becoming a healthy, sustainable SaaS business?* |
| **02. Growth & GTM** (`/growth`) | Founders, Marketing | *Which Nigerian states & school segments convert and retain best?* |
| **03. Revenue & Finance** (`/revenue`) | Founders, Finance, VCs | *How much tuition flows daily, what is our take rate, and what drives revenue?* |
| **04. School Portfolio** (`/schools`) | Onboarding, Account Ops | *How is each school faring across academics, finance, and domains?* |
| **05. Infrastructure & Reliability** (`/infra`) | Engineering / DevOps | *Are gateways, webhooks, Celery queues, and custom domains healthy?* |
| **06. Governance & Security** (`/governance`) | Founders, Security | *Who has admin access, is MFA 100%, and what privileged actions occurred?* |

---

## 3. MVP Scope: Build Now vs. Explicitly Deferred

### Build Now (High-Signal, Lean)
1. **Metric Integrity & Honest Vocabulary:**
   - Separate **Recorded Tuition Collections** (all `SUCCEEDED` `FeePayment`s including `CASH` / `BANK_TRANSFER` / `POS`) from **Processed Online GMV** (online gateway payments generating `platform_fee_amount`).
   - Display explicit **`Insufficient historical data`** states for ARR, CAC, or Term-over-Term Retention until real snapshots exist—never manufacture estimates.
2. **Executive Overview (`/`):**
   - KPI strip: Active Operational Schools, ARR (Termly SaaS Run-Rate), Processed Online GMV & Recorded Tuition Collections, Recognized Platform Revenue, Active Enrolled Students, Term-over-Term School Retention %, Net Take Rate %, Top-5 Revenue Concentration %.
   - Charts: Revenue vs. GMV trajectory, New vs. Retained Schools by term, Revenue Composition (Subscriptions vs. Online Platform Fees).
   - Table: Commercial performance by school (default sort: Platform Revenue desc).
3. **Growth & GTM (`/growth`):**
   - Ranked **State / LGA** and **Segment** (`PRIVATE` vs `PUBLIC`, `PRIMARY` / `SECONDARY` / `COMBINED`) conversion & retention tables.
   - Activation Funnel (`Signed Up → Wizard Completed → Students Enrolled → First Result Published → First Fee Collected`).
   - Term-over-term cohort retention table.
4. **Revenue, Transactions & Monetization (`/revenue`):**
   - **Daily Transactions Ledger:** Cross-tenant `FeePayment` stream (`Africa/Lagos`), channel/gateway filters, and daily volume/revenue chart.
   - **Hybrid Monetization Model:**
     - *Layer 1 (Core):* **Termly Per-Active-Student SaaS** (`PlatformPlan`, `SchoolSubscription`, `PlatformInvoice`, `PlatformPayment`) to monetize manual-heavy schools.
     - *Layer 2 (Transaction):* **Online Convenience / Platform Fee Split** via `SchoolSettlementAccount` + **Paystack** (and Flutterwave) adapters.
     - *Layer 3 (Add-ons):* Pro tier gating for custom domains (`SchoolDomain`).
5. **School Portfolio (`/schools` & `/schools/:schoolId`):**
   - Paginated directory + 6-tab drilldown (`Overview`, `Finance`, `Academics`, `Users & Engagement`, `Domains & Configuration`, `Activity & Audit`).
   - Lifecycle actions: Activate / Suspend school (invalidate domain cache + force sign-out), configure plan/quotas/feature flags (`SchoolConfiguration`).
6. **Infrastructure & Reliability (`/infra`) — Strictly Separated:**
   - Gateway conversion & latency (`payment_attempts`), `WebhookEventLog` failures/replay, Celery queues (`default`, `bulk_imports`, `notifications`), stuck `ResultEmailSchedule` / `ClassGroup` promotion recovery, and `SchoolDomain` DNS/TLS errors.
7. **Governance & Security (`/governance`):**
   - `platform_admins` directory (role, 100% MFA coverage, active/disabled) + cross-tenant `AuditLog` explorer.

### Explicitly Deferred (Post-PMF / Scale)
- **Full Internal CRM** (`school_leads`, sales owners, demo/loss tracking, CAC spend) — manage early pipeline in Notion/HubSpot/spreadsheets.
- **Transactional Outbox + 8 Pre-Aggregated `analytics_*_daily/hourly` Tables** — use indexed `GROUP BY` queries + Redis caching (5–15m TTL) and a lightweight term-close snapshot until scale (>100+ schools) requires outbox read models.
- **Cash vs. Accrual Accounting Toggle & Full Contra-Revenue Ledger** — start with immutable `PlatformInvoice` + `PlatformPayment` records.
- **SMS / WhatsApp Credit Wallets** — build only when launching paid SMS/WhatsApp notifications.
- **Custom In-App APM (p50/p95/p99) & Nigerian State Choropleth Map** — use structured logs/Sentry for APM and a ranked State table for geography.

---

## 4. Minimal Analytics Foundation to Capture Early

Add these **3 lightweight tables** + `WebhookEventLog` early so historical VC/retention data is never lost:
1. **`school_lifecycle_events`** (`school_id`, `event_type`, `occurred_at`, `actor_type`, `actor_id`, `metadata`) — captures `school_registered`, `configuration_completed`, `school_activated`, `first_student_added`, `first_report_published`, `first_online_payment`, `school_suspended`, `school_reactivated`.
2. **`school_term_snapshots`** (`school_id`, `academic_session_id`, `academic_term_id`, `snapshot_date`, `active_student_count`, `active_staff_count`, `score_sheet_completion_rate`, `report_publication_rate`, `online_gmv`, `manual_gmv`, `subscription_status`) — captures clean term-over-term retention & product usage history.
3. **`payment_attempts`** (`school_id`, `student_id`, `invoice_id`, `payment_reference`, `gateway_provider`, `amount`, `status`, `failure_code`, `initiated_at`, `completed_at`, `abandoned_at`) — measures true online checkout conversion (`SUCCEEDED / attempts`).

---

## 5. Performance & Indexing Guardrails

- Paginate `schools` first, then run batched `GROUP BY school_id` queries on a single `AsyncSession` (`DB_POOL_SIZE = 10` — avoid `asyncio.gather` DB fan-out).
- Add composite indexes:
  - `StudentEnrollment(school_id, academic_session_id, enrollment_status)`
  - `ScoreSheetStatus(school_id, academic_term_id, status)`
  - `FeePayment(status, paid_at DESC)` and `FeePayment(channel, status, created_at)`
  - `AuditLog(timestamp DESC)` and `AuditLog(school_id, timestamp DESC)`

---

## 6. Phased Implementation Roadmap

1. **Step 1 — Security & Admin Auth Foundation:** `platform_admins` model & migration, mandatory TOTP MFA auth (`/api/v1/platform-admin/auth/...`), separate JWT `aud`, CORS isolation, `helpers.py` guard fix, `Governance` endpoints, and new Admin Frontend shell.
2. **Step 2 — Event Capture & Live Gateway:** `school_lifecycle_events`, `school_term_snapshots`, `payment_attempts`, `WebhookEventLog`, composite indexes, and Paystack adapter.
3. **Step 3 — Core Business & School Views:** Executive Overview, Growth (State/Segment/Funnel), School Portfolio + 6-tab drilldown, and Daily Transactions Ledger.
4. **Step 4 — Monetization & Infrastructure Ops:** `PlatformPlan` / `SchoolSubscription` / `PlatformInvoice` billing + Infrastructure page (Celery queues, email schedules, webhooks, domains/TLS).
