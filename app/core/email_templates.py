from __future__ import annotations

from html import escape


def render_olive_email(
    *,
    title: str,
    preheader: str,
    header_title: str,
    header_subtitle: str,
    logo_url: str,
    greeting: str,
    paragraphs: list[str],
    cta_label: str | None = None,
    cta_url: str | None = None,
    meta_rows: list[tuple[str, str]] | None = None,
    sign_off_name: str,
    sign_off_org: str | None = None,
    footer_note: str,
) -> str:
    safe_title = escape(title)
    safe_preheader = escape(preheader)
    safe_header_title = escape(header_title)
    safe_header_subtitle = escape(header_subtitle)
    safe_logo_url = escape(logo_url)
    safe_greeting = escape(greeting)
    safe_sign_off_name = escape(sign_off_name)
    safe_sign_off_org = escape(sign_off_org) if sign_off_org else None
    safe_footer_note = escape(footer_note)

    paragraphs_html = "\n".join(
        f'<p style="margin: 0 0 16px 0; font-size: 15px; line-height: 1.65; color: #334155;">'
        f"{escape(p)}</p>"
        for p in paragraphs
    )

    cta_html = ""
    fallback_html = ""
    if cta_label and cta_url:
        safe_cta_label = escape(cta_label)
        safe_cta_url = escape(cta_url)
        cta_html = f"""
        <table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin: 24px 0;">
          <tr>
            <td align="center" style="background-color: #0F4C5C; border-radius: 8px;">
              <a
                href="{safe_cta_url}"
                target="_blank"
                style="
                  display: inline-block;
                  padding: 12px 22px;
                  font-size: 14px;
                  font-weight: 600;
                  color: #FFFFFF;
                  text-decoration: none;
                  letter-spacing: -0.01em;
                "
              >{safe_cta_label}</a>
            </td>
          </tr>
        </table>
        """
        fallback_html = f"""
        <p style="margin: 0 0 24px 0; font-size: 12px; line-height: 1.6; color: #64748B;">
          If the button above doesn't open, copy and paste this address into your browser:<br />
          <a href="{safe_cta_url}" style="color: #0F4C5C; word-break: break-all;">{safe_cta_url}</a>
        </p>
        """

    meta_html = ""
    if meta_rows:
        lines = "<br />".join(
            f'<strong style="color: #0F172A; font-weight: 600;">{escape(label)}:</strong> {escape(value)}'
            for label, value in meta_rows
        )
        meta_html = f"""
        <table
          role="presentation"
          width="100%"
          cellpadding="0"
          cellspacing="0"
          border="0"
          style="
            background-color: #FAF9F6;
            border: 1px solid #E2E8F0;
            border-radius: 8px;
            margin: 0 0 24px 0;
          "
        >
          <tr>
            <td style="padding: 14px 16px; font-size: 13px; line-height: 1.65; color: #475569;">
              {lines}
            </td>
          </tr>
        </table>
        """

    org_line = (
        f'<br /><span style="color: #64748B; font-size: 13px;">{safe_sign_off_org}</span>'
        if safe_sign_off_org
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="en">
  <head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1.0" />
    <title>{safe_title}</title>
  </head>
  <body
    style="
      margin: 0;
      padding: 0;
      background-color: #FAF9F6;
      color: #0F172A;
      font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif;
      -webkit-font-smoothing: antialiased;
    "
  >
    <div
      style="
        display: none;
        font-size: 1px;
        line-height: 1px;
        max-height: 0;
        max-width: 0;
        opacity: 0;
        overflow: hidden;
        mso-hide: all;
      "
    >
      {safe_preheader}
    </div>
    <div
      style="
        display: none;
        font-size: 1px;
        line-height: 1px;
        max-height: 0;
        max-width: 0;
        opacity: 0;
        overflow: hidden;
        mso-hide: all;
      "
    >
      {("&nbsp;&zwnj;" * 40)}
    </div>

    <table
      role="presentation"
      width="100%"
      cellpadding="0"
      cellspacing="0"
      border="0"
      style="background-color: #FAF9F6; padding: 40px 16px;"
    >
      <tr>
        <td align="center">
          <table
            role="presentation"
            width="100%"
            cellpadding="0"
            cellspacing="0"
            border="0"
            style="
              max-width: 560px;
              background-color: #FFFFFF;
              border: 1px solid #E2E8F0;
              border-radius: 12px;
            "
          >
            <tr>
              <td style="padding: 26px 36px 20px 36px; border-bottom: 1px solid #F1F5F9;">
                <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0">
                  <tr>
                    <td valign="middle" width="38">
                      <img
                        src="{safe_logo_url}"
                        width="32"
                        height="32"
                        alt="Olive"
                        style="display: block; border: 0; outline: none; text-decoration: none;"
                      />
                    </td>
                    <td valign="middle" style="padding-left: 10px;">
                      <span style="font-size: 14px; font-weight: 600; color: #0F172A; letter-spacing: -0.01em;">
                        {safe_header_title}
                      </span>
                      <span style="display: block; font-size: 11px; color: #64748B; margin-top: 1px;">
                        {safe_header_subtitle}
                      </span>
                    </td>
                  </tr>
                </table>
              </td>
            </tr>

            <tr>
              <td style="padding: 32px 36px 28px 36px;">
                <p style="margin: 0 0 18px 0; font-size: 15px; line-height: 1.65; color: #0F172A;">
                  {safe_greeting}
                </p>
                {paragraphs_html}
                {cta_html}
                {meta_html}
                {fallback_html}
                <p style="margin: 0; font-size: 14px; line-height: 1.65; color: #334155;">
                  Warm regards,<br />
                  <strong style="color: #0F172A; font-weight: 600;">{safe_sign_off_name}</strong>{org_line}
                </p>
              </td>
            </tr>
          </table>

          <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="max-width: 560px;">
            <tr>
              <td style="padding: 18px 8px 12px 8px; font-size: 12px; line-height: 1.6; color: #64748B;">
                {safe_footer_note}
              </td>
            </tr>
            <tr>
              <td style="padding: 4px 8px 0 8px;">
                <span style="font-size: 11px; color: #94A3B8; letter-spacing: 0.01em;">
                  Powered by <strong style="color: #64748B; font-weight: 600;">Olive</strong>
                </span>
              </td>
            </tr>
          </table>
        </td>
      </tr>
    </table>
  </body>
</html>
"""


def build_term_result_email(
    *,
    school_name: str,
    term_name: str,
    session_name: str,
    guardian_name: str,
    student_name: str,
    magic_link: str,
    app_url: str,
) -> tuple[str, str]:
    subject = f"{term_name} results for {student_name} are ready"
    html = render_olive_email(
        title=subject,
        preheader=f"{student_name}'s {term_name} ({session_name}) report card from {school_name} is ready to view.",
        header_title=school_name,
        header_subtitle="Academic Records",
        logo_url=f"{app_url.rstrip('/')}/logo.png",
        greeting=f"Hello {guardian_name or 'Parent/Guardian'},",
        paragraphs=[
            f"{student_name}'s {term_name} report card for the {session_name} session is ready.",
            "You can open it directly using the button below. To protect your child's privacy, you'll be asked to confirm their date of birth or admission number before viewing.",
        ],
        cta_label="Open report card",
        cta_url=magic_link,
        meta_rows=[
            ("Student", student_name),
            ("School", school_name),
            ("Term", f"{term_name} · {session_name}"),
        ],
        sign_off_name="The Academic Office",
        sign_off_org=school_name,
        footer_note=f"You received this because you're listed as a guardian for {student_name}. If a score or detail looks off, please visit the school office so we can sort it out.",
    )
    return subject, html


def build_staff_invitation_email(
    *,
    first_name: str,
    school_name: str,
    invite_url: str,
    app_url: str,
) -> tuple[str, str]:
    subject = f"You've been invited to {school_name} on Olive"
    html = render_olive_email(
        title=subject,
        preheader=f"{school_name} has set up a staff account for you on Olive.",
        header_title=school_name,
        header_subtitle="Staff Invitation",
        logo_url=f"{app_url.rstrip('/')}/logo.png",
        greeting=f"Hello {first_name},",
        paragraphs=[
            f"{school_name} has set up a staff account for you on Olive.",
            "Use the button below to choose your password and finish activating your account. Once you're in, you'll be able to see your classes, enter scores, and manage your records.",
        ],
        cta_label="Accept invitation",
        cta_url=invite_url,
        meta_rows=[
            ("School", school_name),
            ("Link validity", "72 hours"),
        ],
        sign_off_name="The Academic Office",
        sign_off_org=school_name,
        footer_note="If you weren't expecting this invitation, you can safely ignore this email or check with your school office.",
    )
    return subject, html


def build_password_reset_email(
    *,
    first_name: str,
    reset_url: str,
    expire_minutes: int,
    app_url: str,
) -> tuple[str, str]:
    subject = "Reset your Olive password"
    html = render_olive_email(
        title=subject,
        preheader="We received a request to reset your Olive password.",
        header_title="Olive",
        header_subtitle="Account Security",
        logo_url=f"{app_url.rstrip('/')}/logo.png",
        greeting=f"Hello {first_name},",
        paragraphs=[
            "We got a request to reset the password on your Olive account.",
            f"If that was you, use the button below to pick a new password. The link stays active for {expire_minutes} minutes.",
        ],
        cta_label="Reset password",
        cta_url=reset_url,
        sign_off_name="Olive Account Support",
        footer_note="Didn't ask for a password reset? You can safely ignore this email — your password hasn't changed.",
    )
    return subject, html


def build_password_changed_alert_email(
    *,
    first_name: str,
    app_url: str,
) -> tuple[str, str]:
    subject = "Your Olive password was changed"
    html = render_olive_email(
        title=subject,
        preheader="A quick security notice that your Olive password was updated.",
        header_title="Olive",
        header_subtitle="Account Security",
        logo_url=f"{app_url.rstrip('/')}/logo.png",
        greeting=f"Hello {first_name},",
        paragraphs=[
            "Just a quick note to let you know that the password for your Olive account was recently changed.",
            "If you made this change, you don't need to do anything else. If this wasn't you, please speak with your school administrator right away so they can secure your account.",
        ],
        sign_off_name="Olive Account Support",
        footer_note="This is an automated security notice sent whenever your account password is updated.",
    )
    return subject, html


def build_email_verification_email(
    *,
    first_name: str,
    school_name: str,
    verify_url: str,
    expire_hours: int,
    app_url: str,
) -> tuple[str, str]:
    subject = f"Verify your email for {school_name} on Olive"
    html = render_olive_email(
        title=subject,
        preheader=f"Confirm your email address to activate {school_name} on Olive.",
        header_title=school_name,
        header_subtitle="Email Verification",
        logo_url=f"{app_url.rstrip('/')}/logo.png",
        greeting=f"Hello {first_name},",
        paragraphs=[
            f"Welcome to Olive! Your school account for {school_name} has been created.",
            f"Please confirm your email address using the link below before signing in. This link expires in {expire_hours} hours.",
        ],
        cta_label="Verify email address",
        cta_url=verify_url,
        meta_rows=[
            ("School", school_name),
            ("Link validity", f"{expire_hours} hours"),
        ],
        sign_off_name="Olive Onboarding Team",
        footer_note="If you did not register a school on Olive, you can safely ignore this email.",
    )
    return subject, html


def build_school_archive_ready_email(
    *,
    first_name: str,
    school_name: str,
    download_url: str,
    expire_days: int,
    summary_counts: dict[str, int],
    app_url: str,
) -> tuple[str, str]:
    subject = f"Your {school_name} data archive is ready on Olive"
    html = render_olive_email(
        title=subject,
        preheader=f"Download the requested school data export for {school_name}.",
        header_title=school_name,
        header_subtitle="School Data Archive Export",
        logo_url=f"{app_url.rstrip('/')}/logo.png",
        greeting=f"Hello {first_name},",
        paragraphs=[
            f"Your requested data archive for {school_name} has finished generating.",
            f"Use the secure link below to download the .zip archive. For security, this link expires in {expire_days} days.",
        ],
        cta_label="Download school archive (.zip)",
        cta_url=download_url,
        meta_rows=[
            ("School", school_name),
            ("Students exported", str(summary_counts.get("students", 0))),
            ("Staff exported", str(summary_counts.get("staff", 0))),
            ("Scores exported", str(summary_counts.get("scores", 0))),
            ("Report cards exported", str(summary_counts.get("report_cards", 0))),
            ("Link validity", f"{expire_days} days"),
        ],
        sign_off_name="Olive Security & Privacy Desk",
        footer_note="Only authorized school administrators can request this archive. If you did not request it, please review your school audit logs immediately.",
    )
    return subject, html
