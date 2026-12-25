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
