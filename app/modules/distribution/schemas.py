from datetime import date, datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.modules.common.schemas import PageMeta


class ReportSchoolInfo(BaseModel):
    name: str
    school_type: str
    address: str
    city: str
    state: str
    logo_url: str | None = None
    stamp_url: str | None = None
    principal_signature_url: str | None = None
    report_card_template_id: str


class ReportStudentInfo(BaseModel):
    admission_number: str
    full_name: str
    academic_level: str
    department: str | None = None
    class_group: str
    academic_session: str
    term: str


class ReportAttendanceSummary(BaseModel):
    times_school_opened: int
    times_present: int
    times_absent: int


class ReportSummaryInfo(BaseModel):
    total_subjects: int
    total_obtainable: Decimal
    total_obtained: Decimal
    percentage: Decimal
    class_position: int | None = None
    total_students_in_arm: int
    level_position: int | None = None
    total_students_in_level: int | None = None
    class_teacher_comment: str | None = None
    class_teacher_signature_url: str | None = None
    principal_comment: str | None = None
    annual_cumulative_score: Decimal | None = None
    promotion_decision: str | None = None


class ReportSubjectItem(BaseModel):
    subject_code: str
    subject_name: str
    test_score: Decimal
    exam_score: Decimal
    total_score: Decimal
    grade: str
    remark: str
    subject_position: int | None = None
    class_average: Decimal
    first_term_score: Decimal | None = None
    second_term_score: Decimal | None = None
    third_term_score: Decimal | None = None
    cumulative_annual_score: Decimal | None = None
    cumulative_annual_grade: str | None = None


class ReportVerificationInfo(BaseModel):
    qr_payload: str
    issued_at: datetime
    is_authentic: bool


class VerifiedReportCardResponse(BaseModel):
    school: ReportSchoolInfo
    student: ReportStudentInfo
    attendance: ReportAttendanceSummary
    summary: ReportSummaryInfo
    subject_breakdown: list[ReportSubjectItem]
    verification: ReportVerificationInfo


class QrVerifyResponse(BaseModel):
    is_authentic: bool
    admission_number: str
    term_code: str
    total_obtained: str


class ReportCardRemarksUpdateRequest(BaseModel):
    teacher_comment: str | None = Field(None, max_length=1000)
    principal_comment: str | None = Field(None, max_length=1000)


class ReportCardRemarksResponse(BaseModel):
    id: UUID
    student_enrollment_id: UUID
    academic_term_id: UUID
    teacher_comment: str | None
    principal_comment: str | None


class BulkReportCardRemarksRequest(BaseModel):
    report_card_ids: list[UUID] = Field(..., min_length=1, max_length=500)
    teacher_comment: str | None = Field(None, max_length=1000)
    principal_comment: str | None = Field(None, max_length=1000)


class BulkReportCardRemarksResponse(BaseModel):
    updated_count: int
    message: str


class NotifyResultLinkItem(BaseModel):
    student_enrollment_id: UUID
    token: str = Field(..., min_length=1)


class NotifyTermResultsRequest(BaseModel):
    academic_term_id: UUID
    result_links: list[NotifyResultLinkItem] = Field(..., min_length=1)


class NotifyTermResultsResponse(BaseModel):
    academic_term_id: UUID
    notifications_queued: int
    skipped_withheld: int = 0
    message: str


class BulkReportCardHoldRequest(BaseModel):
    report_card_ids: list[UUID] = Field(default_factory=list, max_length=500)
    is_withheld: bool
    withheld_reason: str | None = Field(None, max_length=255)
    apply_to_filter: bool = False
    academic_term_id: UUID | None = None
    class_group_id: UUID | None = None
    academic_level_id: UUID | None = None
    department_id: UUID | None = None
    promotion_decision: str | None = Field(None, max_length=32)
    hold_status: Literal["cleared", "withheld"] | None = None
    remark_status: Literal["missing_teacher", "missing_principal", "complete"] | None = None
    score_band: Literal["distinction", "credit", "pass", "fail"] | None = None
    filter_withheld_reason: str | None = Field(None, max_length=255)
    search: str | None = Field(None, max_length=120)


class BulkReportCardHoldResponse(BaseModel):
    updated_count: int
    is_withheld: bool
    message: str


class ReportCardListItem(BaseModel):
    id: UUID
    student_enrollment_id: UUID
    student_id: UUID
    admission_number: str
    student_name: str
    class_group_name: str | None = None
    overall_percentage: str | None = None
    cumulative_average_percentage: str | None = None
    class_position: int | None = None
    total_students_in_arm: int | None = None
    level_position: int | None = None
    total_students_in_level: int | None = None
    promotion_decision: str | None = None
    teacher_comment: str | None = None
    principal_comment: str | None = None
    publication_status: str
    is_withheld: bool = False
    withheld_reason: str | None = None
    withheld_at: datetime | None = None


class ReportCardListSummary(BaseModel):
    students_computed: int
    class_average: str | None = None
    pass_rate: float | None = None
    term_status: str
    withheld_count: int = 0
    teacher_remarks_missing: int = 0
    principal_remarks_missing: int = 0
    hold_reasons: list[str] = Field(default_factory=list)


class ReportCardListResponse(BaseModel):
    items: list[ReportCardListItem]
    summary: ReportCardListSummary
    meta: PageMeta | None = None


class TranscriptStudentInfo(BaseModel):
    id: UUID
    admission_number: str
    full_name: str
    gender: str
    status: str
    current_class_name: str | None = None


class TranscriptTermItem(BaseModel):
    report_card_id: UUID
    academic_session_id: UUID
    session_name: str
    academic_term_id: UUID
    term_name: str
    term_order: int
    class_group_name: str
    academic_level_name: str
    department_name: str | None = None
    publication_status: str
    report_card: VerifiedReportCardResponse


class StudentTranscriptResponse(BaseModel):
    school: ReportSchoolInfo
    student: TranscriptStudentInfo
    terms: list[TranscriptTermItem]
    cumulative_average: Decimal | None = None


class CommentPresetCategoryOut(BaseModel):
    key: str
    label: str
    comments: list[str]


class CommentPresetsResponse(BaseModel):
    tutor_categories: list[CommentPresetCategoryOut]
    principal_term_presets: list[str]
    principal_promotion_presets: list[str]


class BehavioralRatingItemIn(BaseModel):
    student_enrollment_id: UUID
    punctuality: int | None = Field(None, ge=1, le=5)
    neatness: int | None = Field(None, ge=1, le=5)
    attentiveness: int | None = Field(None, ge=1, le=5)
    relationship_with_others: int | None = Field(None, ge=1, le=5)
    politeness: int | None = Field(None, ge=1, le=5)
    responsiveness: int | None = Field(None, ge=1, le=5)
    commitment: int | None = Field(None, ge=1, le=5)
    consistency: int | None = Field(None, ge=1, le=5)
    crafts_drawing_painting: int | None = Field(None, ge=1, le=5)
    technical_skills: int | None = Field(None, ge=1, le=5)
    ict_skills: int | None = Field(None, ge=1, le=5)
    gardening_farming_skills: int | None = Field(None, ge=1, le=5)
    games_sports: int | None = Field(None, ge=1, le=5)
    creativity_initiative: int | None = Field(None, ge=1, le=5)
    verbal_fluency: int | None = Field(None, ge=1, le=5)
    teacher_comment: str | None = Field(None, max_length=1000)
    principal_comment: str | None = Field(None, max_length=1000)


class PortalStudentProfile(BaseModel):
    student_id: UUID
    student_name: str
    admission_number: str
    gender: str | None = None
    date_of_birth: date
    class_group_name: str | None = None
    guardian_name: str | None = None
    guardian_email: str | None = None
    guardian_phone: str | None = None
    school_slug: str
    school_code: str
    school_name: str
    school_logo_url: str | None = None


class PortalResultSummary(BaseModel):
    report_card_id: UUID
    academic_term_id: UUID
    term_name: str
    session_name: str
    class_group_name: str
    average_percentage: Decimal | None = None
    position_in_class: int | None = None
    class_size: int | None = None
    promotion_decision: str | None = None
    is_withheld: bool
    withheld_reason: str | None = None
    published_at: datetime | None = None


class StudentPortalOverviewResponse(BaseModel):
    student: PortalStudentProfile
    total_outstanding: Decimal
    prior_arrears_balance: Decimal
    current_term_invoice_id: UUID | None = None
    current_term_invoice_number: str | None = None
    published_results: list[PortalResultSummary]


class BehavioralRatingsBulkRequest(BaseModel):
    class_group_id: UUID | None = None
    academic_term_id: UUID
    items: list[BehavioralRatingItemIn] = Field(default_factory=list, max_length=500)
    apply_to_filter: bool = False
    filter_mode: Literal["all", "missing_tutor", "missing_principal", "unrated", "high", "low"] = (
        "all"
    )
    search: str | None = Field(None, max_length=120)
    teacher_comment: str | None = Field(None, max_length=1000)
    principal_comment: str | None = Field(None, max_length=1000)

    @model_validator(mode="after")
    def _validate_bulk_payload(self) -> "BehavioralRatingsBulkRequest":
        if self.apply_to_filter:
            if (
                "teacher_comment" not in self.model_fields_set
                and "principal_comment" not in self.model_fields_set
            ):
                raise ValueError(
                    "Please provide a teacher_comment or principal_comment when apply_to_filter is true."
                )
        elif not self.items:
            raise ValueError("Please provide at least one student rating item.")
        return self


class BehavioralRatingsBulkResponse(BaseModel):
    updated_count: int
    message: str


class BehavioralRatingStudentRow(BaseModel):
    student_enrollment_id: UUID
    student_id: UUID
    class_group_id: UUID
    class_group_name: str
    admission_number: str
    full_name: str
    avg_percentage: Decimal | None = None
    has_passed: bool | None = None
    punctuality: int | None = None
    neatness: int | None = None
    attentiveness: int | None = None
    relationship_with_others: int | None = None
    politeness: int | None = None
    responsiveness: int | None = None
    commitment: int | None = None
    consistency: int | None = None
    crafts_drawing_painting: int | None = None
    technical_skills: int | None = None
    ict_skills: int | None = None
    gardening_farming_skills: int | None = None
    games_sports: int | None = None
    creativity_initiative: int | None = None
    verbal_fluency: int | None = None
    teacher_comment: str | None = None
    principal_comment: str | None = None
    is_published: bool = False


class BehavioralRatingsListResponse(BaseModel):
    class_group_id: UUID | None = None
    class_group_name: str
    academic_term_id: UUID
    academic_term_name: str
    term_order: int
    is_locked: bool
    can_edit_principal_comment: bool
    total_students: int = 0
    meta: PageMeta | None = None
    students: list[BehavioralRatingStudentRow]


class AutoFillCommentsRequest(BaseModel):
    class_group_id: UUID | None = None
    academic_term_id: UUID
    target: Literal["teacher", "principal", "both"] = "teacher"
    mode: Literal["missing_only", "overwrite"] = "missing_only"


class AutoFillCommentsResponse(BaseModel):
    updated_count: int
    message: str
    students: list[BehavioralRatingStudentRow]


class ResultEmailAudienceBreakdown(BaseModel):
    total_published: int = 0
    cleared_with_email: int = 0
    unsent_cleared_with_email: int = 0
    failed_or_bounced_with_email: int = 0
    already_sent_or_delivered: int = 0
    withheld_count: int = 0
    missing_email_count: int = 0


class ResultEmailScheduleItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    academic_term_id: UUID
    scheduled_for: datetime
    send_mode: str
    target_mode: str
    status: str
    total_eligible: int
    sent_count: int
    failed_count: int
    skipped_withheld_count: int
    skipped_no_email_count: int
    skipped_already_sent_count: int
    processing_started_at: datetime | None = None
    completed_at: datetime | None = None
    cancelled_at: datetime | None = None
    error_summary: str | None = None
    created_at: datetime


class ResultEmailScheduleOverviewResponse(BaseModel):
    academic_term_id: UUID
    school_timezone: str
    is_term_published: bool
    email_dispatch_enabled: bool = False
    audience: ResultEmailAudienceBreakdown
    active_schedule: ResultEmailScheduleItem | None = None
    latest_schedule: ResultEmailScheduleItem | None = None


class ResultEmailScheduleCreateRequest(BaseModel):
    academic_term_id: UUID
    send_mode: Literal["immediate", "scheduled"] = "immediate"
    target_mode: Literal["unsent_cleared", "retry_failed", "resend_all"] = "unsent_cleared"
    scheduled_for: datetime | None = None


class ResultEmailScheduleRescheduleRequest(BaseModel):
    scheduled_for: datetime


class ResultEmailWebhookResponse(BaseModel):
    received: bool = True
    updated: bool = False
    event: str = ""
