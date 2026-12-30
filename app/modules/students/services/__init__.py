"""Modular domain services for Students & Enrollments."""

from app.modules.students.services.directory import (
    StudentBulkProvisionResult,
    create_student,
    get_student,
    get_students_summary,
    list_students,
    provision_student_batch,
    update_student,
    update_student_status,
)
from app.modules.students.services.enrollments import (
    create_enrollment,
    get_enrollment,
    get_enrollment_subjects,
    list_student_enrollments,
    update_enrollment,
    update_enrollment_electives,
)
from app.modules.students.services.guardians_medical import (
    get_guardian,
    get_student_medical_profile,
    list_guardians,
    update_guardian,
    upsert_student_medical_profile,
)

__all__ = [
    "StudentBulkProvisionResult",
    "create_enrollment",
    "create_student",
    "get_enrollment",
    "get_enrollment_subjects",
    "get_guardian",
    "get_student",
    "get_student_medical_profile",
    "get_students_summary",
    "list_guardians",
    "list_student_enrollments",
    "list_students",
    "provision_student_batch",
    "update_enrollment",
    "update_enrollment_electives",
    "update_guardian",
    "update_student",
    "update_student_status",
    "upsert_student_medical_profile",
]
