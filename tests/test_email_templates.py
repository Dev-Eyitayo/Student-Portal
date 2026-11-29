from app.core.email_templates import (
    build_password_changed_alert_email,
    build_password_reset_email,
    build_staff_invitation_email,
    build_term_result_email,
)


def test_all_email_templates_render_uniform_olive_branding_and_escape_html():
    app_url = "https://portal.obhsoyo.com"

    subj1, html1 = build_term_result_email(
        school_name="Olivet Baptist High School",
        term_name="First Term",
        session_name="2026/2027",
        guardian_name="Mrs. Adeyemi",
        student_name="<Tunde>",
        magic_link=f"{app_url}/results/verify?token=abc",
        app_url=app_url,
    )
    assert "Tunde" in subj1
    assert "&lt;Tunde&gt;" in html1
    assert f"{app_url}/logo.png" in html1
    assert "Powered by" in html1 and "Olive" in html1
    assert "visit the school office" in html1
    assert "reply to this email" not in html1.lower()

    subj2, html2 = build_staff_invitation_email(
        first_name="Funke",
        school_name="Olivet Baptist High School",
        invite_url=f"{app_url}/invite?token=xyz",
        app_url=app_url,
    )
    assert "Olive" in subj2
    assert "Accept invitation" in html2
    assert f"{app_url}/logo.png" in html2

    subj3, html3 = build_password_reset_email(
        first_name="Tunde",
        reset_url=f"{app_url}/reset-password?token=rst",
        expire_minutes=30,
        app_url=app_url,
    )
    assert "Olive" in subj3
    assert "Reset password" in html3
    assert "30 minutes" in html3

    subj4, html4 = build_password_changed_alert_email(
        first_name="Tunde",
        app_url=app_url,
    )
    assert "Olive" in subj4
    assert "school administrator" in html4
    assert f"{app_url}/logo.png" in html4
