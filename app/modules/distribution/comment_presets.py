"""Preset comment banks and deterministic band-based auto-comment helpers
for public Senior Secondary e-Report Cards.
"""

from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class CommentPresetCategory:
    key: str
    label: str
    comments: tuple[str, ...]


# Exact 21 presets from the Senior Secondary e-Report Card workbook's
# `Tutor's Comment` sheets (cells A3:A23), grouped by category.
TUTOR_COMMENT_CATEGORIES: tuple[CommentPresetCategory, ...] = (
    CommentPresetCategory(
        key="academic_performance",
        label="Academic Performance",
        comments=(
            "Shows consistent effort and improvement in classwork.",
            "Excels in most subjects and demonstrates strong understanding.",
            "Needs to focus more during lessons to achieve better results.",
            "Completes assignments on time and with care.",
            "Requires additional support in understanding key concepts.",
        ),
    ),
    CommentPresetCategory(
        key="behavior_and_discipline",
        label="Behavior and Discipline",
        comments=(
            "Demonstrates a positive attitude and respect towards peers and teachers.",
            "Consistently well-behaved and sets a good example for others.",
            "Needs reminders to stay on task and avoid distractions.",
            "Generally polite and courteous to staff and classmates.",
            "Should work on controlling impulsive behavior in class.",
        ),
    ),
    CommentPresetCategory(
        key="class_participation",
        label="Class Participation",
        comments=(
            "Actively participates in class discussions and group work.",
            "Often contributes thoughtful questions and answers.",
            "Is a quiet student but attentive and engaged during lessons.",
            "Needs encouragement to speak up and participate more.",
            "Prefers working independently but collaborates well when needed.",
        ),
    ),
    CommentPresetCategory(
        key="personal_development",
        label="Personal Development",
        comments=(
            "Shows leadership qualities and a willingness to help others.",
            "Demonstrates responsibility and independence in learning.",
            "He is developing greater self-confidence and maturity.",
            "She is developing greater self-confidence and maturity.",
            "Sometimes struggles with self-motivation but responds well to feedback.",
            "Has made noticeable progress in social and emotional growth.",
        ),
    ),
)

# Principal comment presets for 1st/2nd Term (performance-based) and 3rd Term (promotion-based)
PRINCIPAL_TERM_COMMENT_PRESETS: tuple[str, ...] = (
    "An excellent performance. Keep it up.",
    "A very good result. Strive for even greater heights.",
    "Good effort. With more focus, you can achieve distinction.",
    "Fair performance. Greater dedication is needed next term.",
    "Below expectation. Must work much harder next term.",
)

PRINCIPAL_PROMOTION_COMMENT_PRESETS: tuple[str, ...] = (
    "Promoted to SSC2",
    "Promoted to SSC3",
    "Promoted on trial to SSC2",
    "Promoted on trial to SSC3",
    "To repeat SSC1",
    "To repeat SSC2",
)

# Banded pools for fast auto-comment generation
_TUTOR_BAND_HIGH: tuple[str, ...] = (
    "Excels in most subjects and demonstrates strong understanding.",
    "Shows consistent effort and improvement in classwork.",
    "Completes assignments on time and with care.",
    "Demonstrates responsibility and independence in learning.",
)

_TUTOR_BAND_GOOD: tuple[str, ...] = (
    "Shows consistent effort and improvement in classwork.",
    "Actively participates in class discussions and group work.",
    "Completes assignments on time and with care.",
    "Is a quiet student but attentive and engaged during lessons.",
)

_TUTOR_BAND_PASS: tuple[str, ...] = (
    "Needs to focus more during lessons to achieve better results.",
    "Needs encouragement to speak up and participate more.",
    "Sometimes struggles with self-motivation but responds well to feedback.",
    "Needs reminders to stay on task and avoid distractions.",
)

_TUTOR_BAND_LOW: tuple[str, ...] = (
    "Requires additional support in understanding key concepts.",
    "Needs to focus more during lessons to achieve better results.",
    "Sometimes struggles with self-motivation but responds well to feedback.",
)


def pick_tutor_comment_for_band(avg_pct: Decimal | None, index: int) -> str:
    """Deterministically pick a varied preset tutor comment for the given score band."""
    if avg_pct is None:
        pool = _TUTOR_BAND_GOOD
    elif avg_pct >= Decimal("70"):
        pool = _TUTOR_BAND_HIGH
    elif avg_pct >= Decimal("50"):
        pool = _TUTOR_BAND_GOOD
    elif avg_pct >= Decimal("40"):
        pool = _TUTOR_BAND_PASS
    else:
        pool = _TUTOR_BAND_LOW
    return pool[index % len(pool)]


def pick_principal_comment_for_band(
    avg_pct: Decimal | None,
    *,
    term_order: int,
    level_code: str | None = None,
) -> str:
    """Pick an appropriate principal comment for 1st/2nd term or 3rd-term promotion."""
    if term_order >= 3:
        code = (level_code or "").upper().replace(" ", "")
        if "JSS1" in code or "JS1" in code:
            curr_level, next_level = "JSS1", "JSS2"
        elif "JSS2" in code or "JS2" in code:
            curr_level, next_level = "JSS2", "JSS3"
        elif "JSS3" in code or "JS3" in code:
            curr_level, next_level = "JSS3", "SS1"
        elif "SS2" in code or "SSS2" in code:
            curr_level, next_level = "SSC2", "SSC3"
        else:
            curr_level, next_level = "SSC1", "SSC2"

        if "SS3" in code or "SSS3" in code:
            if avg_pct is not None and avg_pct >= Decimal("50"):
                return "An excellent performance. Keep it up."
            if avg_pct is not None and avg_pct >= Decimal("40"):
                return "Fair performance. Greater dedication is needed."
            return "Below expectation. Must work much harder."
        if avg_pct is not None and avg_pct >= Decimal("50"):
            return f"Promoted to {next_level}"
        if avg_pct is not None and avg_pct >= Decimal("40"):
            return f"Promoted on trial to {next_level}"
        return f"To repeat {curr_level}"

    if avg_pct is None:
        return PRINCIPAL_TERM_COMMENT_PRESETS[2]
    if avg_pct >= Decimal("75"):
        return PRINCIPAL_TERM_COMMENT_PRESETS[0]
    if avg_pct >= Decimal("60"):
        return PRINCIPAL_TERM_COMMENT_PRESETS[1]
    if avg_pct >= Decimal("50"):
        return PRINCIPAL_TERM_COMMENT_PRESETS[2]
    if avg_pct >= Decimal("40"):
        return PRINCIPAL_TERM_COMMENT_PRESETS[3]
    return PRINCIPAL_TERM_COMMENT_PRESETS[4]
