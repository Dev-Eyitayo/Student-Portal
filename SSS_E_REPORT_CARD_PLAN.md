# Senior Secondary School e-Report Card (`.xlsm`) & Fast Behavioral/Remarks Plan

**Status:** Review-Hardened Plan (Consolidated from Security, Backend/XML, Workbook Parity, and Frontend UX Reviews)  
**Target Scope:** `PUBLIC` Secondary & Combined Schools (`school_sector == "PUBLIC"`, `school_type IN ("SECONDARY", "COMBINED")`), Senior Secondary levels (`SS1`–`SS3`)  
**Source Template:** `Senior Secondary School e-Report Card Excel Solution.xlsm`  
**Core Principle:** Keep Olivet’s existing internal grading, published-record immutability, Mark Book `.xlsx` export, and Private/Primary School workflows **completely untouched**. Apply the `A / C / P / F` scale and workbook rules **only** inside this Admin/Academic Officer `.xlsm` export.

---

## 1. Goals & Non-Negotiables

1. **Exact `.xlsm` Fidelity:** Deliver the exact `.xlsm` workbook (`1ST TERM`, `2ND TERM`, `3RD TERM` Report Card + `Db` + `Tutor's Comment` + `Instructions`) with `vbaProject.bin`, drawings/shapes, Data Validation dropdowns, styles, and `VLOOKUP` / `RANK` / `FLOOR` / `IF` formulas intact.
2. **Strict Role, Sector & Level Gating:**
   - **`.xlsm` Export:** Restricted to **School Admin / Academic Officer** holding scoped `reports:publish` (or `scores:approve`, resolved against `ClassGroup` via `user_has_permission(..., department_id=cg.department_id, academic_level_id=cg.academic_level_id, class_group_id=cg.id)`). Regular `TEACHER`s (even Form Masters) **cannot** download it; they continue using Mark Book `.xlsx`.
   - **Behavioral Ratings & Fast Comments Screen (`/class-remarks`):** Gated to `PUBLIC` secondary/combined schools for **Form Teachers** (their assigned `ClassGroup`), **Academic Officers**, and **School Admins**.
3. **Zero One-by-One Bottleneck (Fast Bulk Workflow):**
   - **Smart Band Auto-Comments** with preview modal & undo, **Multi-Select Bulk Apply**, **1-Click Preset Bank Picker**, **Keyboard `1–5` / `0` Matrix** with `Prev / Next Student` drawer navigation, and **Bulk Behavioral Defaults**.
4. **No Dependency on `calculate-term` Ordering:**
   - Form Teachers and Principals can save ratings and comments **before or after** `calculate-term` runs, as long as the term/report card is not `PUBLISHED` or `is_locked_for_scoring`.

---

## 2. Workbook Template & XML-Patching Architecture

### 2.1 Safe XML-Level Patching (`lxml.etree`, Not `openpyxl.save()`)
Testing `openpyxl(..., keep_vba=True)` confirmed that `openpyxl` strips `xl/drawings/*`, `xl/media/image1.jpeg`, and cross-sheet Data Validation extensions. Standard `xml.etree.ElementTree` also mangles OOXML prefixes (`mc:AlternateContent`, `x14:dataValidations`).

Therefore, `app/modules/computation/e_report_card_xlsm.py` will:
1. Load the bundled template (`app/modules/computation/templates/sss_e_report_card.xlsm`) strictly in memory (`ZipFile(BytesIO(...))` -> `ZipFile(BytesIO(), "w")`; zero disk extraction).
2. Resolve target worksheet XML paths dynamically via `xl/workbook.xml` -> `xl/_rels/workbook.xml.rels` (handling exact names including trailing spaces like `'2ND TERM Db '`).
3. Parse and mutate **one worksheet DOM at a time** using `lxml.etree` (preserving `nsmap`/prefixes and mutating **only** `<sheetData>` and `<dimension>`), then release the DOM before the next sheet; run the CPU-bound ZIP/XML build in `await asyncio.to_thread(...)`.
4. Use `t="inlineStr"` (`<is><t xml:space="preserve">...</t></is>`) for all written strings and remove `t="s"`/`<v>` so `xl/sharedStrings.xml` never needs rewriting.
5. Preserve `s="..."` style indices (cloning from template row 4 when populating rows `5..503`), maintain strictly ascending `<row r="...">` and `<c r="...">` order, and never overwrite `<f>` formula cells.
6. Set `fullCalcOnLoad="1"` on `<calcPr>` in `xl/workbook.xml` and strip cached `<v>` values from formula cells in modified rows **plus** drop stale `xl/calcChain.xml` (and its `[Content_Types].xml` / `workbook.xml.rels` entries) so Excel recalculates cleanly without `"Repaired Records"` warnings.
7. Copy `xl/vbaProject.bin`, `xl/drawings/*`, `xl/media/*`, `Tutor's Comment` sheets, `Instructions`, `styles.xml`, and Data Validations byte-for-byte.

### 2.2 Exact Sheet, Column & Template-Bug Parity
- **Terms Populated:** Supports `1st`, `2nd`, or `3rd` term export, populating all session terms up to `target_term.term_order` (`1ST TERM Db`, `2ND TERM Db `, `3RD TERM Db`).
- **500-Student & 18-Subject Caps:** Raise `ValidationException` if class arm size `> 500`. If active `ClassSubject` count `> 18`, cap/prioritize or raise `ValidationException` (templates are structurally fixed at 18 subject slots).
- **1ST TERM Db Required Cross-Term Cells (`CI` & `CL4`):**
  - **All 3 Report Cards** look up `Age` from `'1ST TERM Db'!A4:CI503,87,0` (`CI`, col `87`, e.g., `'14 yrs'`) and `Class Category` from `'1ST TERM Db'!CL4` (`Arts` / `Commercial` / `Science`).
  - Always populate `1ST TERM Db` cols `A..E`, `CI`, and `CL4` for the union of students across terms (including mid-year transfers) even when exporting 2nd or 3rd term.
- **Exact Column Layout:**
  - `1ST TERM Db` (94 cols) & `2ND TERM Db ` (93 cols): Cols `A..I` (`S/N 1..500`, `Name`, `Admission Number`, `Gender` [`MALE`/`FEMALE`], `Class`, `No of Students`, `Times Opened`, `Times Present`, `I` formula `=G-H`), `J..BK` (18 subjects × 3 cols: `CA 30%`, `Exam 70%`, `Total` formula), `BL..BM` (`Total Score`, `Position` `RANK`), `BN..BU` (8 Affective), `BV..BW` (`Session`, `Term` [`FIRST`/`SECOND`]), `BX..CD` (7 Psychomotor), `CE..CH` (`Tutor Comment`, `Principal Comment`, `Tutor Name`, `Next Term Begins`), plus `1ST TERM Db` `CI` (`Age`) and `CL4` (`Class Category`).
  - `3RD TERM Db` (148 cols): Cols `A..I`, `J..DM` (18 subjects × 6 cols: `3rd CA`, `3rd Exam`, `3rd Total`, `2nd Total`, `1st Total`, `Average Score` with non-zero term averaging + `FLOOR(..., 0.1)`), `DN..DO` (`Total`, `Position`), `DP..DW` (8 Affective), `DX..DY` (`Session`, `THIRD`), `DZ..EF` (7 Psychomotor), `EG..EJ` (`Tutor Comment`, `Principal Comment`, `Tutor Name`, `Next Term Begins`).
- **Known `0`-Score vs Unenrolled Edge Case:** Template formulas treat `total == 0` across terms as unenrolled (`--` / `NA`). Documented as a template invariant.
- **3 Template Formula Bugs to Fix in Bundled `.xlsm`:**
  1. `1ST TERM Report Card` `B40` (`Crafts`): add missing `=VLOOKUP(B8,'1ST TERM Db'!A4:BX503,76,0)`.
  2. `3RD TERM Report Card` `D9`, `F9`, `J32`: extend `14:30` -> `14:31` so Subject 18 is counted alongside `D32`.
  3. `3RD TERM Db` `DN4`: fix `DG4:DM4` -> `DG4,DM4` so row 4 doesn't double-count Subject 18's sub-columns.
- **Security Sanitization:**
  - Strip invalid XML 1.0 control chars (`[\x00-\x08\x0b\x0c\x0e-\x1f]`).
  - Prefix any dynamic string cell whose `lstrip()` starts with `=`, `+`, `-`, `@`, `\t`, `\r`, `\n` with `'` to prevent Excel formula injection.
  - Sanitize `Content-Disposition` filename segments with `re.sub(r"[^A-Za-z0-9._-]+", "_", val).strip("_")`.

---

## 3. Database Schema & Backend API

### 3.1 New Model: `StudentTermBehavioralRating` (`app/modules/distribution/models.py`)
- `id: UUID` (UUIDv7 PK)
- `school_id: UUID NOT NULL REFERENCES schools(id)` (`TenantMixin`)
- `academic_term_id: UUID NOT NULL REFERENCES academic_terms(id) ON DELETE RESTRICT`
- `student_enrollment_id: UUID NOT NULL REFERENCES student_enrollments(id) ON DELETE RESTRICT`
- **8 Affective traits** (`SmallInteger NULL`, `CHECK (val BETWEEN 1 AND 5)`): `punctuality`, `neatness`, `attentiveness`, `relationship_with_others`, `politeness`, `responsiveness`, `commitment`, `consistency`
- **7 Psychomotor traits** (`SmallInteger NULL`, `CHECK (val BETWEEN 1 AND 5)`, `NULL` = `OPTIONAL`): `crafts_drawing_painting`, `technical_skills`, `ict_skills`, `gardening_farming_skills`, `games_sports`, `creativity_initiative`, `verbal_fluency`
- **Draft / Pre-computation Remarks:** `teacher_comment: Text NULL`, `principal_comment: Text NULL`
- `updated_by_id: UUID NULL REFERENCES users(id) ON DELETE SET NULL`
- `TimestampMixin` (`created_at`, `updated_at`, `deleted_at`)
- **Indexes & RLS (Alembic + `ARCHITECTURE.md` update):**
  - Partial unique index `uq_behavioral_rating_term_enrollment` on `(school_id, academic_term_id, student_enrollment_id)` `WHERE deleted_at IS NULL`.
  - `ENABLE ROW LEVEL SECURITY`, `FORCE ROW LEVEL SECURITY`, and `FOR ALL USING (...) WITH CHECK (...)` matching `app.current_school_id`.

### 3.2 Bidirectional Sync, Immutability & Attendance Source
- **Bidirectional Comment Sync:**
  - Saving via behavioral ratings updates `StudentTermBehavioralRating` **and** mirrors onto non-`PUBLISHED` `TermReportCard`.
  - Existing `update_report_card_remarks` & `bulk_update_report_card_remarks` in `app/modules/distribution/services.py` must also upsert `StudentTermBehavioralRating` so comments never drift.
  - `calculate_term` in `app/modules/computation/services.py` bulk-loads `StudentTermBehavioralRating` once to seed blank `teacher_comment` / `principal_comment` on `TermReportCard`.
- **Locking & Concurrency:** Reject edits with `409 Conflict` if `term.is_locked_for_scoring` is `True` OR any `TermReportCard` for that `(academic_term_id, class_group_id)` / student is `PUBLISHED` (using `SELECT ... FOR UPDATE` to prevent races with `publish-term`).
- **Partial-Update Guard:** Check `model_fields_set` on `principal_comment` so Form Teachers without `reports:publish` cannot modify or clear `principal_comment`.
- **Attendance & Score Queries in `.xlsm` Export:**
  - Read attendance from `AttendanceSummary` (falling back to `TermReportCard` only if missing or `PUBLISHED`).
  - Use a single session-wide bulk loader + column-projected Core `select(...)` for `AssessmentScore` across all target terms (avoiding 63k ORM object hydrations). Exclude `WITHDRAWN`/`TRANSFERRED`/`deleted_at` from active rosters.

### 3.3 Categorized Preset Comment Bank (`app/modules/distribution/comment_presets.py`)
- **Tutor Comment Categories (exact 21 presets from workbook `A3:A23`):**
  1. `Academic Performance` (5 presets)
  2. `Behavior and Discipline` (5 presets)
  3. `Class Participation` (5 presets)
  4. `Personal Development` (6 presets)
- **Principal Comment Presets:**
  - **1st / 2nd Term:** Performance presets across score bands (`>=75%`, `60–74%`, `45–59%`, `<45%`).
  - **3rd Term:** Promotion/trial/repeat presets matching `3RD TERM Db` (`Promoted to SSC2/SSC3`, `Promoted on trial to SSC2/SSC3`, `To repeat SSC1/SSC2`).

### 3.4 Canonical Endpoints (`AGENTS.md` §5.2 & `ARCHITECTURE.md` §6.2)
All endpoints inject `db: AsyncSession = Depends(get_tenant_db)` and `school_id = require_school_id(current_user)`, verify `ClassGroup` & `AcademicTerm` belong to `school_id`, and enforce `school_sector == "PUBLIC"` + `school_type IN ("SECONDARY", "COMBINED")`:

1. `GET /api/v1/publication/comment-presets`
   - Returns categorized Tutor presets + Principal presets (1st/2nd vs 3rd term).
2. `GET /api/v1/publication/behavioral-ratings` (`class_group_id`, `academic_term_id`)
   - **Auth:** `class_group.class_teacher_id == current_user.id` OR scoped `reports:publish`.
   - Returns active enrolled students, provisional/computed `avg_percentage` & `has_passed`, ratings, `teacher_comment`, `principal_comment`, and `is_locked` flag.
3. `POST /api/v1/publication/behavioral-ratings/bulk`
   - **Auth:** Form Teacher of `class_group_id` (ratings + `teacher_comment`) OR scoped `reports:publish` (also `principal_comment`). Validates every `student_enrollment_id` belongs to `(school_id, class_group_id, term.academic_session_id)`.
4. `POST /api/v1/publication/behavioral-ratings/auto-fill-comments`
   - **Body:** `class_group_id`, `academic_term_id`, `target` (`"teacher"` | `"principal"` | `"both"`), `mode` (`"missing_only"` | `"overwrite"`).
   - **Auth:** Requires Form Teacher OR scoped `reports:publish`; if `target in ("principal", "both")`, **strictly requires scoped `reports:publish`**.
5. `GET /api/v1/computation/e-report-cards/export` (`class_group_id`, `academic_term_id`, `next_term_begins?`)
   - **Auth:** Scoped `reports:publish` or `scores:approve` **only** (Admin / Academic Officer; no `allow_form_master`). Also enforces Senior Secondary level category.
   - Streams `E_REPORT_CARD_<CLASS_ARM>_<TERM>_<SESSION>.xlsm` (`application/vnd.ms-excel.sheet.macroEnabled.12`).

---

## 4. Frontend UX (`student-portal-frontend`)

### 4.1 Auth Context & Navigation Gating
- Expose `schoolSector` (`"PUBLIC" | "PRIVATE" | null`) alongside `schoolType` in `AuthContextValue` (`app/lib/auth/context.tsx`, already returned by `/identity/me`).
- Add `visibleWhen?: (ctx: AuthContextValue) => boolean` to `NavItem` in `app/components/layout/sidebar.tsx`, adding **"Behavioral & Remarks"** (`/class-remarks`) under `"Term Operations"` when `schoolSector === "PUBLIC" && schoolType !== "PRIMARY"` and (`isClassTeacher || hasAnyPermission(["reports:publish", "scores:approve"])`).
- Regenerate `app/types/api.generated.ts` via OpenAPI after backend routes are added, and add `downloadEReportCardFile` in `app/lib/api/assessments.ts` (or `computation.ts`).

### 4.2 Fast-Entry Workspace (`/class-remarks`)
Designed for **under-2-minute completion** of a 40–500 student class:
- **Toolbar & Filters:** `Academic Term` + `Class Arm` (`<Select>`), filter pills (`All`, `Missing Tutor Comment`, `Missing Principal Comment`, `Unrated Behavior`, `>=70%`, `<40%`), and sticky unsaved-changes bar (`"X unsaved changes · Undo · Discard · Save all (Ctrl+S)"`).
- **Auto-Fill Comments Modal:** Clicking `"Auto-Fill Comments by Score Band"` opens a `ConfirmDialog`/`Dialog` previewing student counts per band (`>=75%`, `60–74%`, `45–59%`, `<45%`), sample comments, `Target` (`Tutor` / `Principal` if permitted / `Both`), and `Missing Only` vs `Overwrite`, with in-memory **Undo** before save.
- **Bulk Multi-Select Bar:** Checkboxes + `"Select All Filtered"` -> pick from the 4 categorized comment tabs -> `"Apply to Selected"`.
- **Compact Table + `FormDrawer` Split:**
  - Table rows stay clean (`tabular-nums`): Student (Name + Adm No), `Avg %`, `Affective (x/40)` pill, `Psychomotor (x/35)` pill, `Tutor Comment` (inline input + 1-click preset popover), and `Principal Comment` (visible when `hasPermission("reports:publish")`).
  - Clicking an Affective/Psychomotor pill opens `FormDrawer` with `Prev / Next Student` navigation, **keyboard `1`–`5` (and `0`/`O` for `Optional`) auto-advance**, `"Fill remaining with 4 (Good)"`, and `"Copy from previous student"`.

### 4.3 Admin / Academic Officer `.xlsm` Export Button
- Place **"Download e-Report Card (.xlsm)"** on **`Results & Broadsheets`** (`ClassBroadsheetTab` / page header where `Academic Term` is selected) and **`ClassArmDetailView.tsx`**, visible **only** when `schoolSector === "PUBLIC" && schoolType !== "PRIMARY"` and user has `reports:publish` or `scores:approve`.
- Existing **Mark Book (`.xlsx`)** download remains untouched.

---

## 5. Verification Plan
- **Backend:**
  - `.xlsm` XML-patcher integrity test (`vbaProject.bin`, `drawings/*`, `media/*`, Data Validations, `Tutor's Comment`, `fullCalcOnLoad="1"`, and all `VLOOKUP`/`RANK`/`FLOOR` formulas intact; no `Repaired Records` XML issues).
  - Formula-injection & XML control-char sanitization test + `Content-Disposition` filename sanitization test.
  - Cross-tenant isolation (`school_id` RLS + `404`), cross-class enrollment rejection, `PRIVATE`/`PRIMARY` sector denial, `TEACHER` denial on `.xlsm` export and `principal_comment`, `PUBLISHED`/`is_locked_for_scoring` `409` lock test, and bidirectional `TermReportCard` sync test.
- **Frontend:**
  - `pnpm typecheck` + Vitest tests for `PUBLIC` vs `PRIVATE` gating, auto-comment preview & undo, keyboard `1–5`/`0` drawer flow, and `.xlsm` download trigger.
