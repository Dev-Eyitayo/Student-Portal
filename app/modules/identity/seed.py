from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.identity.models import Permission, RoleDefaultPermission

SYSTEM_PERMISSIONS = [
    # Assessment
    {
        "code": "scores:enter",
        "name": "Enter Raw Scores",
        "category": "ASSESSMENT",
        "description": "Enter continuous assessment and examination scores for assigned subjects.",
    },
    {
        "code": "scores:modify",
        "name": "Modify Scores",
        "category": "ASSESSMENT",
        "description": "Modify unsubmitted score records.",
    },
    {
        "code": "scores:submit",
        "name": "Submit Score Sheet",
        "category": "ASSESSMENT",
        "description": "Submit a completed subject score sheet for review and approval.",
    },
    {
        "code": "scores:approve",
        "name": "Approve Scores",
        "category": "ASSESSMENT",
        "description": "Approve score sheets across assigned department or academic level.",
    },
    {
        "code": "scores:unlock",
        "name": "Unlock Score Sheet",
        "category": "ASSESSMENT",
        "description": "Reopen a submitted or approved score sheet for corrections.",
    },
    # Student
    {
        "code": "students:register",
        "name": "Register Student",
        "category": "STUDENT",
        "description": "Register individual student records and demographics.",
    },
    {
        "code": "students:bulk_import",
        "name": "Bulk Import Students",
        "category": "STUDENT",
        "description": "Upload student rosters in bulk via Excel or CSV.",
    },
    {
        "code": "students:enroll",
        "name": "Enroll Students",
        "category": "STUDENT",
        "description": "Enroll students into sessions and assign them to class arms.",
    },
    {
        "code": "students:status",
        "name": "Update Student Status",
        "category": "STUDENT",
        "description": "Manage student lifecycle state transitions.",
    },
    {
        "code": "students:medical:read",
        "name": "View Student Medical Records",
        "category": "STUDENT",
        "description": "View optional student medical profiles and emergency contacts.",
    },
    {
        "code": "students:medical:manage",
        "name": "Manage Student Medical Records",
        "category": "STUDENT",
        "description": "Create and update student medical profiles and emergency contacts.",
    },
    {
        "code": "subjects:register_electives",
        "name": "Register Elective Subjects",
        "category": "STUDENT",
        "description": "Register elective and trade subjects for students.",
    },
    # Structure
    {
        "code": "structure:manage",
        "name": "Manage Academic Structure",
        "category": "STRUCTURE",
        "description": "Configure academic sessions, terms, levels, and class arms.",
    },
    {
        "code": "subjects:manage",
        "name": "Manage Subjects",
        "category": "STRUCTURE",
        "description": "Define subjects, subject offerings, and class subject links.",
    },
    {
        "code": "teachers:assign",
        "name": "Assign Teachers",
        "category": "STRUCTURE",
        "description": "Assign subject teachers and class form masters.",
    },
    # Administration
    {
        "code": "users:manage",
        "name": "Manage Users & Staff",
        "category": "ADMIN",
        "description": "Invite staff, manage profiles, and deactivate accounts.",
    },
    {
        "code": "permissions:delegate",
        "name": "Delegate Permissions",
        "category": "ADMIN",
        "description": "Grant scoped role delegations to teachers and coordinators.",
    },
    {
        "code": "configuration:manage",
        "name": "Manage School Configuration",
        "category": "ADMIN",
        "description": "Update grading scales and annual result rules for the school.",
    },
    {
        "code": "reports:publish",
        "name": "Publish Report Cards",
        "category": "ADMIN",
        "description": "Publish terminal and annual cumulative report cards.",
    },
    {
        "code": "audit:view",
        "name": "View Audit Logs",
        "category": "ADMIN",
        "description": "Review system-wide security and computation audit logs.",
    },
    {
        "code": "timetable:manage",
        "name": "Manage Timetables & Schedules",
        "category": "ADMIN",
        "description": "Configure bell schedules, rules, sync groups, and generate draft timetables.",
    },
    {
        "code": "timetable:publish",
        "name": "Publish Timetables",
        "category": "ADMIN",
        "description": "Publish and archive term timetables for teachers and classes.",
    },
    # Finance
    {
        "code": "finances:read",
        "name": "View Finances & Ledgers",
        "category": "FINANCE",
        "description": "View fee schedules, student invoices, transaction history, and debtor reports.",
    },
    {
        "code": "finances:manage",
        "name": "Manage Fee Structures & Rules",
        "category": "FINANCE",
        "description": "Configure fee items, term fee schedules, deadline/penalty rules, discounts, and settlement accounts.",
    },
    {
        "code": "finances:collect",
        "name": "Collect & Record Payments",
        "category": "FINANCE",
        "description": "Generate term invoices, record manual tuition payments, and issue receipts.",
    },
    {
        "code": "finances:void",
        "name": "Void Payments & Waive Penalties",
        "category": "FINANCE",
        "description": "Void erroneous payments, waive late-fee penalties, and reverse financial entries.",
    },
]

DEFAULT_ROLE_PERMISSIONS: dict[str, list[str]] = {
    "TEACHER": [
        "scores:enter",
        "scores:modify",
        "scores:submit",
    ],
    "BURSAR": [
        "finances:read",
        "finances:manage",
        "finances:collect",
        "finances:void",
    ],
    "ACADEMIC_OFFICER": [
        "scores:enter",
        "scores:modify",
        "scores:submit",
        "scores:approve",
        "scores:unlock",
        "reports:publish",
        "students:register",
        "students:bulk_import",
        "students:enroll",
        "students:status",
        "students:medical:read",
        "students:medical:manage",
        "subjects:register_electives",
        "structure:manage",
        "subjects:manage",
        "teachers:assign",
        "users:manage",
        "audit:view",
        "timetable:manage",
        "timetable:publish",
    ],
}


async def seed_system_permissions(db: AsyncSession) -> None:
    """Idempotently seeds all system permissions and default role permissions."""
    code_to_perm: dict[str, Permission] = {}

    for perm_data in SYSTEM_PERMISSIONS:
        stmt = select(Permission).where(Permission.code == perm_data["code"])
        result = await db.execute(stmt)
        perm = result.scalar_one_or_none()
        if not perm:
            perm = Permission(**perm_data)
            db.add(perm)
            await db.flush()
        code_to_perm[perm.code] = perm

    for role, perm_codes in DEFAULT_ROLE_PERMISSIONS.items():
        for code in perm_codes:
            perm = code_to_perm.get(code)
            if not perm:
                continue
            stmt = select(RoleDefaultPermission).where(
                RoleDefaultPermission.role == role,
                RoleDefaultPermission.permission_id == perm.id,
            )
            existing = (await db.execute(stmt)).scalar_one_or_none()
            if not existing:
                db.add(RoleDefaultPermission(role=role, permission_id=perm.id))

    await db.commit()
