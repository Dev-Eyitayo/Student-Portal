# Session Lifecycle, Term Defaults & Class Promotion Automation

**Project:** Olive Academic Records Platform  
**Status:** Implemented  
**Scope:** Nigerian 3-Term Academic Calendar Defaults, Session Rollover with Class Teacher Cohort Advancement, and Bulk Class-Arm Promotion with Elective Carry-Forward.

---

## 1. Nigerian Academic Calendar Defaults

Nigerian primary and secondary schools typically operate a **9-month academic session** (~37 learning weeks) running from **mid-September to late July**, divided into **3 terms**:

| Term | `term_order` | Typical Window | Typical Break After |
| :--- | :---: | :--- | :--- |
| **First Term** | `1` | Mid-September (around Sept 7–14) → Mid-December | ~3 weeks (Christmas / New Year) |
| **Second Term** | `2` | Early January (around Jan 4–11) → Late March / Early April | ~2–3 weeks (Easter) |
| **Third Term** | `3` | Late April / Early May → Late July | ~6–8 weeks (Long Vacation) |

### Onboarding & New Session Defaults
- **Smart Session Name & Dates:** When onboarding a school or opening **Create Session**, the UI pre-fills the academic year (`YYYY/(YYYY+1)`), defaulting to `YYYY-09-14` → `(YYYY+1)-07-24`.
- **Automatic 3-Term Creation (`auto_create_terms = true`):** Creating a session automatically seeds `First Term`, `Second Term`, and `Third Term` inside the same database transaction with editable dates clamped within `[session.start_date, session.end_date]`.
- **Automatic Active Term Inference:** When the new session is marked `is_current = true`, the backend marks the term containing today's date as `is_current = true` (or falls back to the upcoming/first term if today falls during a holiday break).

---

## 2. Session Rollover with Class Teacher Cohort Advancement

Schools differ in how Form Masters / Class Teachers are assigned across sessions:

- **`SAME_LEVEL` (Default):** Each teacher stays at their current level (`JSS 1 A` → `JSS 1 A`).
- **`ADVANCE_WITH_COHORT`:** Each Class Teacher moves up to the next academic level with their class arm (`JSS 1 A` → `JSS 2 A`, `JSS 2 A` → `JSS 3 A`, `SS 1 Science O` → `SS 2 Science O`). Graduating-level arms leave their entry-level slot unassigned so the admin can assign the incoming intake's Form Master.
- **`NONE`:** Recreates class arms without copying Class Teachers.

Exposed via `class_teacher_rollover_mode` on `POST /api/v1/structure/sessions/{session_id}/rollover`.

---

## 3. Bulk Class-Arm Promotion & Elective Carry-Forward

Once a session finishes and results are computed, admins (or authorized staff with `students:enroll`) can promote an entire class arm in one action via:

`POST /api/v1/structure/class-groups/{class_group_id}/promote`

### Behavior
1. **Destination Resolution:** Automatically resolves the matching `(department_id, class_arm_id)` at the next `academic_level.level_order` in `target_session_id` (or uses an explicit `target_class_group_id` override).
2. **Repeater Overrides:** Any enrollment IDs listed in `repeating_student_enrollment_ids` are marked `REPEATING` instead of `PROMOTED` and are not moved into the next level.
3. **Next-Session Enrollment:** Creates `ENROLLED` records in `target_class_group_id` (idempotently skipping students already enrolled in `target_session_id`).
4. **Compulsory + Elective Subject Carry-Forward:**
   - Runs `auto_register_compulsory_subjects` for the destination class arm.
   - When `carry_forward_electives = true`, copies each student's active elective and trade `StudentSubjectRegistration`s (matched by `subject_id`) into the corresponding `ClassSubject`s in the destination arm so Senior Secondary students keep their chosen electives without manual re-entry.
