from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import INET
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.modules.common.models import Base, TenantMixin, TimestampMixin, generate_uuid7

if TYPE_CHECKING:
    from app.modules.academic_structure.models import AcademicTerm
    from app.modules.computation.models import TermReportCard
    from app.modules.identity.models import User
    from app.modules.students.models import StudentEnrollment


class ResultAccessToken(Base, TenantMixin):
    __tablename__ = "result_access_tokens"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=generate_uuid7)
    term_report_card_id: Mapped[UUID] = mapped_column(
        ForeignKey("term_report_cards.id", ondelete="CASCADE"), nullable=False
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    access_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_access_limit: Mapped[int] = mapped_column(Integer, default=20, nullable=False)
    last_accessed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_accessed_ip: Mapped[str | None] = mapped_column(INET, nullable=True)
    is_revoked: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("clock_timestamp()"), nullable=False
    )

    __table_args__ = (Index("idx_result_tokens_lookup", "token_hash", "is_revoked", "expires_at"),)

    term_report_card: Mapped["TermReportCard"] = relationship("TermReportCard")


class StudentTermBehavioralRating(Base, TenantMixin, TimestampMixin):
    __tablename__ = "student_term_behavioral_ratings"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=generate_uuid7)
    academic_term_id: Mapped[UUID] = mapped_column(
        ForeignKey("academic_terms.id", ondelete="RESTRICT"), nullable=False
    )
    student_enrollment_id: Mapped[UUID] = mapped_column(
        ForeignKey("student_enrollments.id", ondelete="RESTRICT"), nullable=False
    )

    # Affective Domain (8 traits, 1-5)
    punctuality: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    neatness: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    attentiveness: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    relationship_with_others: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    politeness: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    responsiveness: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    commitment: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    consistency: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)

    # Psychomotor Domain (7 traits, 1-5; NULL = OPTIONAL)
    crafts_drawing_painting: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    technical_skills: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    ict_skills: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    gardening_farming_skills: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    games_sports: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    creativity_initiative: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    verbal_fluency: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)

    # Draft / Pre-computation Remarks (mirrored to TermReportCard)
    teacher_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    principal_comment: Mapped[str | None] = mapped_column(Text, nullable=True)

    updated_by_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    __table_args__ = (
        Index(
            "uq_behavioral_rating_term_enrollment",
            "school_id",
            "academic_term_id",
            "student_enrollment_id",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index(
            "idx_behavioral_ratings_term_lookup",
            "school_id",
            "academic_term_id",
        ),
        CheckConstraint(
            "punctuality IS NULL OR (punctuality BETWEEN 1 AND 5)", name="chk_beh_punctuality"
        ),
        CheckConstraint("neatness IS NULL OR (neatness BETWEEN 1 AND 5)", name="chk_beh_neatness"),
        CheckConstraint(
            "attentiveness IS NULL OR (attentiveness BETWEEN 1 AND 5)", name="chk_beh_attentiveness"
        ),
        CheckConstraint(
            "relationship_with_others IS NULL OR (relationship_with_others BETWEEN 1 AND 5)",
            name="chk_beh_relationship",
        ),
        CheckConstraint(
            "politeness IS NULL OR (politeness BETWEEN 1 AND 5)", name="chk_beh_politeness"
        ),
        CheckConstraint(
            "responsiveness IS NULL OR (responsiveness BETWEEN 1 AND 5)",
            name="chk_beh_responsiveness",
        ),
        CheckConstraint(
            "commitment IS NULL OR (commitment BETWEEN 1 AND 5)", name="chk_beh_commitment"
        ),
        CheckConstraint(
            "consistency IS NULL OR (consistency BETWEEN 1 AND 5)", name="chk_beh_consistency"
        ),
        CheckConstraint(
            "crafts_drawing_painting IS NULL OR (crafts_drawing_painting BETWEEN 1 AND 5)",
            name="chk_beh_crafts",
        ),
        CheckConstraint(
            "technical_skills IS NULL OR (technical_skills BETWEEN 1 AND 5)",
            name="chk_beh_technical",
        ),
        CheckConstraint("ict_skills IS NULL OR (ict_skills BETWEEN 1 AND 5)", name="chk_beh_ict"),
        CheckConstraint(
            "gardening_farming_skills IS NULL OR (gardening_farming_skills BETWEEN 1 AND 5)",
            name="chk_beh_gardening",
        ),
        CheckConstraint(
            "games_sports IS NULL OR (games_sports BETWEEN 1 AND 5)", name="chk_beh_games"
        ),
        CheckConstraint(
            "creativity_initiative IS NULL OR (creativity_initiative BETWEEN 1 AND 5)",
            name="chk_beh_creativity",
        ),
        CheckConstraint(
            "verbal_fluency IS NULL OR (verbal_fluency BETWEEN 1 AND 5)", name="chk_beh_verbal"
        ),
    )

    academic_term: Mapped["AcademicTerm"] = relationship("AcademicTerm")
    student_enrollment: Mapped["StudentEnrollment"] = relationship("StudentEnrollment")
    updated_by: Mapped["User | None"] = relationship("User")


class ResultEmailSchedule(Base, TenantMixin, TimestampMixin):
    __tablename__ = "result_email_schedules"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=generate_uuid7)
    academic_term_id: Mapped[UUID] = mapped_column(
        ForeignKey("academic_terms.id", ondelete="RESTRICT"), nullable=False
    )
    created_by_user_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    scheduled_for: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    send_mode: Mapped[str] = mapped_column(String(16), default="scheduled", nullable=False)
    target_mode: Mapped[str] = mapped_column(String(24), default="unsent_cleared", nullable=False)
    status: Mapped[str] = mapped_column(String(24), default="SCHEDULED", nullable=False)

    total_eligible: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    sent_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    failed_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    skipped_withheld_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    skipped_no_email_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    skipped_already_sent_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    processing_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_summary: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        Index(
            "uq_result_email_schedules_active_term",
            "school_id",
            "academic_term_id",
            unique=True,
            postgresql_where=text("status IN ('SCHEDULED', 'PROCESSING') AND deleted_at IS NULL"),
        ),
        Index(
            "idx_result_email_schedules_due",
            "status",
            "scheduled_for",
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index(
            "idx_result_email_schedules_term_history",
            "school_id",
            "academic_term_id",
            "created_at",
        ),
    )

    academic_term: Mapped["AcademicTerm"] = relationship("AcademicTerm")
    created_by: Mapped["User | None"] = relationship("User")


class ResultEmailDelivery(Base, TenantMixin, TimestampMixin):
    __tablename__ = "result_email_deliveries"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=generate_uuid7)
    academic_term_id: Mapped[UUID] = mapped_column(
        ForeignKey("academic_terms.id", ondelete="RESTRICT"), nullable=False
    )
    student_enrollment_id: Mapped[UUID] = mapped_column(
        ForeignKey("student_enrollments.id", ondelete="RESTRICT"), nullable=False
    )
    term_report_card_id: Mapped[UUID] = mapped_column(
        ForeignKey("term_report_cards.id", ondelete="CASCADE"), nullable=False
    )
    last_schedule_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("result_email_schedules.id", ondelete="SET NULL"), nullable=True
    )
    recipient_email: Mapped[str] = mapped_column(String(255), nullable=False)
    recipient_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(String(24), default="PENDING", nullable=False)
    provider_message_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_attempted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        Index(
            "uq_result_email_deliveries_term_enrollment",
            "school_id",
            "academic_term_id",
            "student_enrollment_id",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        Index(
            "idx_result_email_deliveries_term_status",
            "school_id",
            "academic_term_id",
            "status",
        ),
    )

    academic_term: Mapped["AcademicTerm"] = relationship("AcademicTerm")
    student_enrollment: Mapped["StudentEnrollment"] = relationship("StudentEnrollment")
    term_report_card: Mapped["TermReportCard"] = relationship("TermReportCard")
    last_schedule: Mapped["ResultEmailSchedule | None"] = relationship("ResultEmailSchedule")
