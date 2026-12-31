import base64
import html
import os
import httpx
import logging
from fastapi import BackgroundTasks
from typing import Optional
from urllib.parse import urlparse, quote

logger = logging.getLogger(__name__)

BREVO_API_KEY = os.getenv("BREVO_API_KEY")
SENDER_EMAIL = os.getenv("SENDER_EMAIL")
FRONTEND_URL = os.getenv("FRONTEND_URL", "http://localhost:3000")

COLOR_PRIMARY_600 = "#2563eb"
COLOR_PRIMARY_700 = "#1d4ed8"
COLOR_PRIMARY_800 = "#1e40af"
COLOR_SUCCESS_500 = "#10b981"
COLOR_SUCCESS_700 = "#047857"
COLOR_WARNING_500 = "#f59e0b"
COLOR_WARNING_50 = "#fffbeb"
COLOR_TEXT = "#0f172a"
COLOR_TEXT_MUTED = "#64748b"
COLOR_TEXT_SUBTLE = "#94a3b8"
COLOR_BORDER = "#e2e8f0"
COLOR_BACKGROUND = "#f8fafc"
COLOR_SURFACE = "#ffffff"
FONT_STACK = "'Be Vietnam Pro', 'Segoe UI', Helvetica, Arial, sans-serif"

LUCIDE_ICONS = {
    "hexagon": {
        "svg": '<path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16Z"/>',
        "fallback": "⬡",
    },
    "clock": {
        "svg": '<circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/>',
        "fallback": "🕒",
    },
    "map_pin": {
        "svg": '<path d="M20 10c0 4.993-5.539 10.193-7.399 11.799a1 1 0 0 1-1.202 0C9.539 20.193 4 14.993 4 10a8 8 0 0 1 16 0"/><circle cx="12" cy="10" r="3"/>',
        "fallback": "📍",
    },
    "link": {
        "svg": '<path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/>',
        "fallback": "🔗",
    },
    "key_round": {
        "svg": '<path d="M2.586 17.414A2 2 0 0 0 2 18.828V21a1 1 0 0 0 1 1h3a1 1 0 0 0 1-1v-1a1 1 0 0 1 1-1h1a1 1 0 0 0 1-1v-1a1 1 0 0 1 1-1h.172a2 2 0 0 0 1.414-.586l.814-.814a6.5 6.5 0 1 0-4-4z"/><circle cx="16.5" cy="7.5" r=".5" fill="currentColor"/>',
        "fallback": "🔑",
    },
}

def lucide_icon(name: str, size: int = 16, color: str = COLOR_TEXT_MUTED) -> str:
    data = LUCIDE_ICONS[name]
    svg = (
        f'<!--[if !mso]><!-->'
        f'<svg width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" '
        f'stroke="{color}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" '
        f'style="color: {color}; vertical-align: middle; display: inline-block;">{data["svg"]}</svg>'
        f'<!--<![endif]-->'
    )
    fallback = (
        f'<!--[if mso]>'
        f'<span style="font-family: Arial, sans-serif; font-size: {size}px; line-height: 1; '
        f'color: {color}; vertical-align: middle;">{data["fallback"]}</span>'
        f'<![endif]-->'
    )
    return fallback + svg

def email_language(user: Optional[dict]) -> str:
    """The language a user reads (users.language, saved when they switch the web app): "vi" or "en"."""
    return "en" if (user or {}).get("language") == "en" else "vi"


# E-mails a user may turn off (users.email_prefs, on unless set to False). Results, interview
# invitations, security and billing e-mails are always sent; the same news stays in the app.
OPTIONAL_EMAILS = ("messages", "interview_reminders", "saved_jobs", "job_changes")


def wants_email(user: Optional[dict], kind: str) -> bool:
    return ((user or {}).get("email_prefs") or {}).get(kind) is not False


async def wants_email_id(user_id: Optional[str], kind: str) -> bool:
    from app.repositories.user_repository import UserRepository
    return wants_email(await UserRepository.get_by_id(user_id) if user_id else None, kind)


async def language_of(user_id: Optional[str]) -> str:
    from app.repositories.user_repository import UserRepository
    return email_language(await UserRepository.get_by_id(user_id) if user_id else None)


FOOTER = {
    "vi": ("Bản quyền đã được bảo hộ.", "Nền tảng Quản trị Tuyển dụng Ứng dụng Trí tuệ Nhân tạo"),
    "en": ("All rights reserved.", "AI-assisted Recruitment Management Platform"),
}


def get_base_html(inner_content: str, lang: str = "vi") -> str:
    rights, tagline = FOOTER.get(lang, FOOTER["vi"])
    return f"""
      <div style="background-color: {COLOR_BACKGROUND}; padding: 32px 16px; font-family: {FONT_STACK};">
        <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width: 600px; margin: 0 auto; width: 100%;">
          <tr>
            <td style="background-color: {COLOR_SURFACE}; border: 1px solid {COLOR_BORDER}; border-radius: 20px; overflow: hidden;">

              <!-- ===================== HEADER (đồng bộ PublicHeader.tsx) ===================== -->
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0">
                <tr>
                  <td style="background: linear-gradient(135deg, {COLOR_PRIMARY_600} 0%, {COLOR_PRIMARY_800} 100%); padding: 32px 30px; text-align: center;">
                    <table role="presentation" cellpadding="0" cellspacing="0" style="margin: 0 auto;">
                      <tr>
                        <td style="vertical-align: middle; padding-right: 10px;">
                          <table role="presentation" width="40" height="40" cellpadding="0" cellspacing="0" style="background-color: rgba(255,255,255,0.15); border-radius: 10px; border: 1px solid rgba(255,255,255,0.3);">
                            <tr>
                              <td align="center" valign="middle" style="width: 40px; height: 40px;">{lucide_icon("hexagon", size=20, color="#ffffff")}</td>
                            </tr>
                          </table>
                        </td>
                        <td style="vertical-align: middle;">
                          <span style="font-size: 22px; font-weight: 900; letter-spacing: -0.02em; color: #ffffff;">VERI<span style="color: #bfdbfe;">SEM</span></span>
                        </td>
                      </tr>
                    </table>
                  </td>
                </tr>
              </table>

              <!-- ===================== NỘI DUNG CHÍNH ===================== -->
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0">
                <tr>
                  <td style="padding: 40px 32px; color: {COLOR_TEXT}; line-height: 1.65; font-size: 15px;">
                    {inner_content}
                  </td>
                </tr>
              </table>

              <!-- ===================== FOOTER (đồng bộ PublicFooter.tsx) ===================== -->
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0">
                <tr>
                  <td style="padding: 24px 32px 32px; border-top: 1px solid {COLOR_BORDER};">
                    <p style="margin: 0 0 6px; font-size: 12px; color: {COLOR_TEXT_SUBTLE}; text-align: center;">
                      © 2026 Verisem. {rights}
                    </p>
                    <p style="margin: 0; font-size: 12px; color: {COLOR_TEXT_SUBTLE}; text-align: center;">
                      {tagline}
                    </p>
                  </td>
                </tr>
              </table>

            </td>
          </tr>
        </table>
      </div>
    """

I18N_MESSAGES = {
    "vi": {
        "verify": {
            "subject": "Kích hoạt tài khoản Hệ thống Verisem",
            "content": f"""
                <p style="font-size: 16px; margin: 0 0 16px;">Xin chào <strong>{{name}}</strong>,</p>
                <p style="margin: 0 0 16px; color: {COLOR_TEXT_MUTED};">Chào mừng bạn đến với Hệ thống Quản lý Tuyển dụng AI. Vui lòng bấm vào nút bên dưới để xác thực địa chỉ email và kích hoạt tài khoản của bạn:</p>
                <div style="text-align: center; margin: 32px 0;">
                  <a href="{{link}}" style="background-color: {COLOR_PRIMARY_600}; color: #ffffff; padding: 14px 32px; text-decoration: none; border-radius: 12px; font-weight: 700; font-size: 15px; display: inline-block;">KÍCH HOẠT TÀI KHOẢN</a>
                </div>
                <p style="font-size: 13px; color: {COLOR_TEXT_SUBTLE}; margin: 0;"><em>*Link xác thực này sẽ hết hạn sau 24 giờ.</em></p>
            """
        },
        "reset_password": {
            "subject": "Yêu cầu đặt lại mật khẩu",
            "content": f"""
                <h2 style="color: {COLOR_PRIMARY_700}; text-align: center; margin: 0 0 20px; font-size: 20px;">Yêu cầu đặt lại mật khẩu {lucide_icon("key_round", size=18, color=COLOR_PRIMARY_700)}</h2>
                <p style="font-size: 16px; margin: 0 0 16px;">Xin chào <strong>{{name}}</strong>,</p>
                <p style="margin: 0 0 16px; color: {COLOR_TEXT_MUTED};">Chúng tôi nhận được yêu cầu đặt lại mật khẩu cho tài khoản của bạn. Vui lòng bấm vào nút bên dưới để tiến hành tạo mật khẩu mới:</p>
                <div style="text-align: center; margin: 32px 0;">
                  <a href="{{link}}" style="background-color: {COLOR_PRIMARY_600}; color: #ffffff; padding: 14px 32px; text-decoration: none; border-radius: 12px; font-weight: 700; font-size: 15px; display: inline-block;">ĐẶT LẠI MẬT KHẨU</a>
                </div>
                <p style="font-size: 13px; color: {COLOR_TEXT_SUBTLE}; margin: 0;"><em>*Link khôi phục này sẽ hết hạn sau 15 phút.</em></p>
            """
        },
        "notification": {
            "subject": "Cập nhật hồ sơ ứng tuyển: {job_title}",
            "content": f"""
                <p style="font-size: 16px; margin: 0 0 16px;">Xin chào <strong>{{name}}</strong>,</p>
                <p style="margin: 0 0 16px; color: {COLOR_TEXT_MUTED};">Hồ sơ ứng tuyển của bạn cho vị trí <strong style="color: {COLOR_TEXT};">{{job_title}}</strong> {{at_company}} vừa được cập nhật trạng thái mới.</p>
                <div style="background-color: {COLOR_BACKGROUND}; border-left: 4px solid {COLOR_PRIMARY_600}; border-radius: 8px; padding: 16px 18px; margin: 20px 0;">
                    <h3 style="margin: 0 0 6px; color: {COLOR_PRIMARY_800}; font-size: 15px;">Trạng thái mới: {{status_label}}</h3>
                    <p style="margin: 0; color: {COLOR_TEXT_MUTED}; white-space: pre-wrap;">{{message}}</p>
                </div>
                {{button_html}}
            """
        },
        "invite_hr": {
            "subject": "Thư mời tham gia quản lý tuyển dụng tại {company_name}",
            "content": f"""
                <p style="font-size: 16px; margin: 0 0 16px;">Xin chào,</p>
                <p style="margin: 0 0 16px; color: {COLOR_TEXT_MUTED};">Bạn vừa nhận được lời mời từ <strong style="color: {COLOR_TEXT};">{{inviter_name}}</strong> để tham gia quản trị hệ thống tuyển dụng của công ty <strong style="color: {COLOR_TEXT};">{{company_name}}</strong> trên nền tảng Verisem.</p>
                <p style="margin: 0 0 16px; color: {COLOR_TEXT_MUTED};">Vui lòng bấm vào nút bên dưới để xem lời mời và tham gia không gian làm việc:</p>
                <div style="text-align: center; margin: 32px 0;">
                  <a href="{{link}}" style="background-color: {COLOR_SUCCESS_500}; color: #ffffff; padding: 14px 32px; text-decoration: none; border-radius: 12px; font-weight: 700; font-size: 15px; display: inline-block;">CHẤP NHẬN LỜI MỜI</a>
                </div>
                <p style="font-size: 13px; color: {COLOR_TEXT_SUBTLE}; margin: 0;"><em>*Lưu ý: Link mời này có thời hạn sử dụng trong 7 ngày. Không chia sẻ link này cho người khác.</em></p>
            """
        },
        "interview_invite": {
            "subject": "Thư mời phỏng vấn - Vị trí {job_title} tại {company_name}",
            "content": f"""
                <p style="font-size: 16px; margin: 0 0 16px;">Xin chào <strong>{{name}}</strong>,</p>
                <p style="margin: 0 0 16px; color: {COLOR_TEXT_MUTED};">{{intro_html}}</p>

                <div style="background-color: {COLOR_BACKGROUND}; border: 1px solid {COLOR_BORDER}; border-radius: 12px; padding: 20px; margin: 24px 0;">
                    <h3 style="margin: 0 0 12px; color: {COLOR_PRIMARY_800}; font-size: 14px; text-transform: uppercase; letter-spacing: 0.04em; border-bottom: 1px solid {COLOR_BORDER}; padding-bottom: 10px;">Thông tin lịch hẹn</h3>
                    <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="font-size: 14px; color: {COLOR_TEXT};">
                        <tr>
                            <td style="padding-bottom: 10px;">{lucide_icon("clock", size=15, color=COLOR_PRIMARY_600)} <strong>Thời gian:</strong> {{interview_time}}</td>
                        </tr>
                        <tr>
                            <td style="padding-bottom: 10px;">{lucide_icon("map_pin", size=15, color=COLOR_PRIMARY_600)} <strong>Địa điểm/Hình thức:</strong> {{location}}</td>
                        </tr>
                        {{meeting_link_html}}
                    </table>
                </div>

                {{message_html}}

                <p style="margin: 0 0 16px; color: {COLOR_TEXT_MUTED};">{{confirm_html}}</p>
                <p style="margin: 0;">Trân trọng,<br/><strong>Bộ phận Tuyển dụng - {{company_name}}</strong></p>
            """
        },
        "job_invite": {
            "subject": "{company_name} mời bạn ứng tuyển vị trí {job_title}",
            "content": f"""
                <p style="font-size: 16px; margin: 0 0 16px;">Xin chào <strong>{{name}}</strong>,</p>
                <p style="margin: 0 0 16px; color: {COLOR_TEXT_MUTED};">Nhà tuyển dụng <strong style="color: {COLOR_TEXT};">{{company_name}}</strong> đã xem hồ sơ công khai của bạn trên Verisem và mời bạn ứng tuyển vị trí <strong style="color: {COLOR_TEXT};">{{job_title}}</strong>.</p>
                {{message_html}}
                <p style="margin: 0 0 16px; color: {COLOR_TEXT_MUTED};">Thông tin liên hệ của bạn chỉ được chia sẻ với công ty khi bạn nộp hồ sơ hoặc đồng ý cho liên hệ trong mục Lời mời.</p>
                <div style="text-align: center; margin: 32px 0;">
                  <a href="{{link}}" style="background-color: {COLOR_PRIMARY_600}; color: #ffffff; padding: 14px 32px; text-decoration: none; border-radius: 12px; font-weight: 700; font-size: 15px; display: inline-block;">XEM LỜI MỜI</a>
                </div>
                <p style="font-size: 13px; color: {COLOR_TEXT_SUBTLE}; margin: 0;"><em>Không muốn nhận lời mời? Tắt "Cho nhà tuyển dụng tìm thấy tôi" trong trang Hồ sơ.</em></p>
            """
        },
        "ticket_reply": {
            "subject": "[Verisem] Phản hồi yêu cầu hỗ trợ #{ticket_id}",
            "content": f"""
                <p style="font-size: 16px; margin: 0 0 16px;">Xin chào <strong>{{name}}</strong>,</p>
                <p style="margin: 0 0 16px; color: {COLOR_TEXT_MUTED};">Cảm ơn bạn đã liên hệ với bộ phận hỗ trợ của Verisem. Chúng tôi đã xem xét yêu cầu của bạn (Mã: <strong>#{{ticket_id}}</strong>) và xin phản hồi như sau:</p>
                <div style="background-color: {COLOR_BACKGROUND}; border-left: 4px solid {COLOR_PRIMARY_600}; border-radius: 8px; padding: 16px 18px; margin: 20px 0; color: {COLOR_TEXT}; white-space: pre-wrap;">
                    {{reply_message}}
                </div>
                <p style="margin: 0 0 16px; color: {COLOR_TEXT_MUTED};">Nếu bạn có bất kỳ thắc mắc nào khác, vui lòng phản hồi lại email này.</p>
                <p style="margin: 0;">Trân trọng,<br/><strong>Đội ngũ Hỗ trợ Verisem</strong></p>
            """
        }
    },
    "en": {
        "verify": {
            "subject": "Activate your Verisem Account",
            "content": f"""
                <p style="font-size: 16px; margin: 0 0 16px;">Hello <strong>{{name}}</strong>,</p>
                <p style="margin: 0 0 16px; color: {COLOR_TEXT_MUTED};">Welcome to our AI Recruitment System. Please click the button below to verify your email and activate your account:</p>
                <div style="text-align: center; margin: 32px 0;">
                  <a href="{{link}}" style="background-color: {COLOR_PRIMARY_600}; color: #ffffff; padding: 14px 32px; text-decoration: none; border-radius: 12px; font-weight: 700; font-size: 15px; display: inline-block;">ACTIVATE ACCOUNT</a>
                </div>
                <p style="font-size: 13px; color: {COLOR_TEXT_SUBTLE}; margin: 0;"><em>*This link expires in 24 hours.</em></p>
            """
        },
        "reset_password": {
            "subject": "Password Reset Request",
            "content": f"""
                <h2 style="color: {COLOR_PRIMARY_700}; text-align: center; margin: 0 0 20px; font-size: 20px;">Password Reset Request {lucide_icon("key_round", size=18, color=COLOR_PRIMARY_700)}</h2>
                <p style="font-size: 16px; margin: 0 0 16px;">Hello <strong>{{name}}</strong>,</p>
                <p style="margin: 0 0 16px; color: {COLOR_TEXT_MUTED};">We received a request to reset your password. Click the button below to create a new password:</p>
                <div style="text-align: center; margin: 32px 0;">
                  <a href="{{link}}" style="background-color: {COLOR_PRIMARY_600}; color: #ffffff; padding: 14px 32px; text-decoration: none; border-radius: 12px; font-weight: 700; font-size: 15px; display: inline-block;">RESET PASSWORD</a>
                </div>
                <p style="font-size: 13px; color: {COLOR_TEXT_SUBTLE}; margin: 0;"><em>*This link expires in 15 minutes.</em></p>
            """
        },
        "notification": {
            "subject": "Application Update: {job_title}",
            "content": f"""
                <p style="font-size: 16px; margin: 0 0 16px;">Hello <strong>{{name}}</strong>,</p>
                <p style="margin: 0 0 16px; color: {COLOR_TEXT_MUTED};">Your application for the <strong style="color: {COLOR_TEXT};">{{job_title}}</strong> position {{at_company}} has a new status update.</p>
                <div style="background-color: {COLOR_BACKGROUND}; border-left: 4px solid {COLOR_PRIMARY_600}; border-radius: 8px; padding: 16px 18px; margin: 20px 0;">
                    <h3 style="margin: 0 0 6px; color: {COLOR_PRIMARY_800}; font-size: 15px;">New Status: {{status_label}}</h3>
                    <p style="margin: 0; color: {COLOR_TEXT_MUTED};">{{message}}</p>
                </div>
                {{button_html}}
            """
        },
        "invite_hr": {
            "subject": "Invitation to join recruitment team at {company_name}",
            "content": f"""
                <p style="font-size: 16px; margin: 0 0 16px;">Hello,</p>
                <p style="margin: 0 0 16px; color: {COLOR_TEXT_MUTED};">You have been invited by <strong style="color: {COLOR_TEXT};">{{inviter_name}}</strong> to join the recruitment team for <strong style="color: {COLOR_TEXT};">{{company_name}}</strong> on our Verisem platform.</p>
                <p style="margin: 0 0 16px; color: {COLOR_TEXT_MUTED};">Please click the button below to see the invitation and accept it:</p>
                <div style="text-align: center; margin: 32px 0;">
                  <a href="{{link}}" style="background-color: {COLOR_SUCCESS_500}; color: #ffffff; padding: 14px 32px; text-decoration: none; border-radius: 12px; font-weight: 700; font-size: 15px; display: inline-block;">ACCEPT INVITATION</a>
                </div>
                <p style="font-size: 13px; color: {COLOR_TEXT_SUBTLE}; margin: 0;"><em>*Note: This link expires in 7 days. Do not share this link with others.</em></p>
            """
        },
        "interview_invite": {
            "subject": "Interview invitation - {job_title} at {company_name}",
            "content": f"""
                <p style="font-size: 16px; margin: 0 0 16px;">Hello <strong>{{name}}</strong>,</p>
                <p style="margin: 0 0 16px; color: {COLOR_TEXT_MUTED};">{{intro_html}}</p>

                <div style="background-color: {COLOR_BACKGROUND}; border: 1px solid {COLOR_BORDER}; border-radius: 12px; padding: 20px; margin: 24px 0;">
                    <h3 style="margin: 0 0 12px; color: {COLOR_PRIMARY_800}; font-size: 14px; text-transform: uppercase; letter-spacing: 0.04em; border-bottom: 1px solid {COLOR_BORDER}; padding-bottom: 10px;">Appointment details</h3>
                    <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="font-size: 14px; color: {COLOR_TEXT};">
                        <tr>
                            <td style="padding-bottom: 10px;">{lucide_icon("clock", size=15, color=COLOR_PRIMARY_600)} <strong>Time (Vietnam):</strong> {{interview_time}}</td>
                        </tr>
                        <tr>
                            <td style="padding-bottom: 10px;">{lucide_icon("map_pin", size=15, color=COLOR_PRIMARY_600)} <strong>Place/Format:</strong> {{location}}</td>
                        </tr>
                        {{meeting_link_html}}
                    </table>
                </div>

                {{message_html}}

                <p style="margin: 0 0 16px; color: {COLOR_TEXT_MUTED};">{{confirm_html}}</p>
                <p style="margin: 0;">Best regards,<br/><strong>Recruitment team - {{company_name}}</strong></p>
            """
        },
        "job_invite": {
            "subject": "{company_name} invites you to apply for {job_title}",
            "content": f"""
                <p style="font-size: 16px; margin: 0 0 16px;">Hello <strong>{{name}}</strong>,</p>
                <p style="margin: 0 0 16px; color: {COLOR_TEXT_MUTED};">The employer <strong style="color: {COLOR_TEXT};">{{company_name}}</strong> found your public profile on Verisem and invites you to apply for <strong style="color: {COLOR_TEXT};">{{job_title}}</strong>.</p>
                {{message_html}}
                <p style="margin: 0 0 16px; color: {COLOR_TEXT_MUTED};">Your contact details are shared with the company only when you apply, or when you allow it on the Invitations page.</p>
                <div style="text-align: center; margin: 32px 0;">
                  <a href="{{link}}" style="background-color: {COLOR_PRIMARY_600}; color: #ffffff; padding: 14px 32px; text-decoration: none; border-radius: 12px; font-weight: 700; font-size: 15px; display: inline-block;">VIEW THE INVITATION</a>
                </div>
                <p style="font-size: 13px; color: {COLOR_TEXT_SUBTLE}; margin: 0;"><em>Don't want invitations? Turn off "Let employers find me" on your Profile page.</em></p>
            """
        },
        "ticket_reply": {
            "subject": "[Verisem] Support Ticket Reply #{ticket_id}",
            "content": f"""
                <p style="font-size: 16px; margin: 0 0 16px;">Hello <strong>{{name}}</strong>,</p>
                <p style="margin: 0 0 16px; color: {COLOR_TEXT_MUTED};">Thank you for contacting Verisem Support. We have reviewed your request (Ticket ID: <strong>#{{ticket_id}}</strong>) and here is our response:</p>
                <div style="background-color: {COLOR_BACKGROUND}; border-left: 4px solid {COLOR_PRIMARY_600}; border-radius: 8px; padding: 16px 18px; margin: 20px 0; color: {COLOR_TEXT}; white-space: pre-wrap;">
                    {{reply_message}}
                </div>
                <p style="margin: 0 0 16px; color: {COLOR_TEXT_MUTED};">If you have any further questions, please feel free to reply directly to this email.</p>
                <p style="margin: 0;">Best regards,<br/><strong>Verisem Support Team</strong></p>
            """
        }
    }
}

# The parts of the interview e-mail that depend on the case, already escaped by the caller.
INTERVIEW_TEXT = {
    "vi": {
        "join": "Link tham gia:", "note": "Ghi chú từ Nhân sự:",
        "position": "vị trí {job} tại {company}",
        "intro": "Cảm ơn bạn đã quan tâm và ứng tuyển vào {position}. Hồ sơ của bạn rất phù hợp và chúng tôi muốn "
                 "mời bạn tham gia một buổi phỏng vấn để trao đổi chi tiết hơn.",
        "intro_cancelled": "Buổi phỏng vấn dưới đây cho {position} đã bị hủy.",
        "subject_cancelled": "Hủy lịch phỏng vấn - Vị trí {job_title} tại {company_name}",
        "confirm_cancelled": "Bạn không cần tham dự buổi hẹn trên.",
        "confirm_online": 'Vui lòng <a href="{page}" style="color: {color};">xác nhận tham dự hoặc xin đổi lịch</a> '
                          "trong mục Đơn ứng tuyển trên Verisem.",
        "confirm_contact": "Vui lòng liên hệ bộ phận tuyển dụng để xác nhận khả năng tham dự của bạn.",
    },
    "en": {
        "join": "Meeting link:", "note": "Note from HR:",
        "position": "the {job} position at {company}",
        "intro": "Thank you for applying for {position}. Your profile is a good match and we would like to "
                 "invite you to an interview.",
        "intro_cancelled": "The interview below for {position} has been cancelled.",
        "subject_cancelled": "Interview cancelled - {job_title} at {company_name}",
        "confirm_cancelled": "You do not need to attend the appointment above.",
        "confirm_online": 'Please <a href="{page}" style="color: {color};">confirm or ask for another time</a> '
                          "in My applications on Verisem.",
        "confirm_contact": "Please contact the recruitment team to confirm whether you can attend.",
    },
}

# SEC-10: every value put into an email body goes through _e (or _url for links), so a name,
# job title, note or link typed by a user cannot inject HTML or a phishing link.
def _e(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _url(value) -> Optional[str]:
    """Escaped URL if it is http(s), else None (javascript:, data: etc. are dropped)."""
    url = ("" if value is None else str(value)).strip()
    if urlparse(url).scheme.lower() not in ("http", "https"):
        return None
    return _e(url)


async def send_email_via_brevo(to_email: str, subject: str, html_content: str, attachments: Optional[dict] = None):
    """attachments: {file name: bytes}."""
    if not BREVO_API_KEY or not SENDER_EMAIL:
        logger.warning(f"Cấu hình Email (BREVO_API_KEY hoặc SENDER_EMAIL) bị thiếu. Bỏ qua gửi email cho {to_email}")
        return

    url = "https://api.brevo.com/v3/smtp/email"
    headers = {
        "accept": "application/json",
        "api-key": BREVO_API_KEY,
        "content-type": "application/json"
    }
    payload = {
        "sender": {"name": "Verisem", "email": SENDER_EMAIL},
        "to": [{"email": to_email}],
        "subject": subject,
        "htmlContent": html_content
    }
    if attachments:
        payload["attachment"] = [{"name": name, "content": base64.b64encode(data).decode("ascii")}
                                 for name, data in attachments.items()]

    async with httpx.AsyncClient(timeout=10.0) as client:
        try:
            response = await client.post(url, headers=headers, json=payload)
            response.raise_for_status()
            logger.info(f"📧 Email sent successfully to {to_email}")
        except Exception as e:
            logger.error(f"Error sending email to {to_email}: {e}")

def send_verification_email(background_tasks: BackgroundTasks, to: str, name: str, token: str, lang: str = "vi"):
    base_url = FRONTEND_URL.rstrip('/')
    link = f"{base_url}/verify?token={quote(token, safe='')}"

    template = I18N_MESSAGES.get(lang, I18N_MESSAGES["vi"])["verify"]

    inner_html = template["content"].format(name=_e(name), link=_e(link))
    html_content = get_base_html(inner_html, lang)

    background_tasks.add_task(send_email_via_brevo, to, template["subject"], html_content)

def send_reset_password_email(background_tasks: BackgroundTasks, to: str, name: str, token: str, lang: str = "vi"):
    base_url = FRONTEND_URL.rstrip('/')
    link = f"{base_url}/reset-password?token={quote(token, safe='')}"

    template = I18N_MESSAGES.get(lang, I18N_MESSAGES["vi"])["reset_password"]

    inner_html = template["content"].format(name=_e(name), link=_e(link))
    html_content = get_base_html(inner_html, lang)

    background_tasks.add_task(send_email_via_brevo, to, template["subject"], html_content)

def send_notification_email(
    background_tasks: BackgroundTasks,
    to: str,
    name: str,
    job_title: str,
    company_name: str,
    status_label: str,
    message: str,
    has_account: bool = True,
    lang: str = "vi"
):
    """The result of an application (rejected, offered) or a message from HR. A candidate whose CV
    HR uploaded has no account, so the e-mail then has no button to the web page."""
    link = f"{FRONTEND_URL.rstrip('/')}/applicant/my-applications"
    label = "XEM ĐƠN CỦA TÔI" if lang == "vi" else "VIEW MY APPLICATIONS"
    button = (f'<div style="text-align: center; margin: 28px 0 0;"><a href="{_e(link)}" style="background-color: {COLOR_PRIMARY_600}; '
              f'color: #ffffff; padding: 12px 24px; text-decoration: none; border-radius: 12px; font-weight: 700; '
              f'font-size: 14px; display: inline-block;">{label}</a></div>') if has_account else ""
    template = I18N_MESSAGES.get(lang, I18N_MESSAGES["vi"])["notification"]
    subject = template["subject"].format(job_title=job_title)

    inner_html = template["content"].format(
        name=_e(name),
        job_title=_e(job_title),
        at_company=f"{'tại' if lang == 'vi' else 'at'} <strong>{_e(company_name)}</strong>",
        status_label=_e(status_label),
        message=_e(message),
        button_html=button
    )
    background_tasks.add_task(send_email_via_brevo, to, subject, get_base_html(inner_html, lang))

def send_plain_email(background_tasks: BackgroundTasks, to: str, name: str, subject: str, message: str,
                     path: str, label: str, lang: str = "vi"):
    """A short reminder: greeting, one paragraph, one button to a page of the web app."""
    link = f"{FRONTEND_URL.rstrip('/')}{path}"
    inner_html = (
        f'<h2 style="margin: 0 0 16px; font-size: 20px; color: {COLOR_TEXT};">{_e(subject)}</h2>'
        f'<p style="margin: 0 0 12px;">{"Xin chào" if lang == "vi" else "Hello"} <strong>{_e(name)}</strong>,</p>'
        f'<p style="margin: 0 0 24px; white-space: pre-wrap;">{_e(message)}</p>'
        f'<div style="text-align: center;"><a href="{_e(link)}" style="background-color: {COLOR_PRIMARY_600}; color: #ffffff; '
        f'padding: 12px 24px; text-decoration: none; border-radius: 12px; font-weight: 700; font-size: 14px; '
        f'display: inline-block;">{_e(label)}</a></div>')
    background_tasks.add_task(send_email_via_brevo, to, subject, get_base_html(inner_html, lang))

def send_hr_invite_email(
    background_tasks: BackgroundTasks,
    to: str,
    inviter_name: str,
    company_name: str,
    token: str,
    lang: str = "vi"
):
    base_url = FRONTEND_URL.rstrip('/')
    link = f"{base_url}/invite?token={quote(token, safe='')}"

    template = I18N_MESSAGES.get(lang, I18N_MESSAGES["vi"])["invite_hr"]
    subject = template["subject"].format(company_name=company_name)

    inner_html = template["content"].format(
        inviter_name=_e(inviter_name),
        company_name=_e(company_name),
        link=_e(link)
    )

    html_content = get_base_html(inner_html, lang)

    background_tasks.add_task(send_email_via_brevo, to, subject, html_content)

def send_interview_email(
    background_tasks: BackgroundTasks,
    to: str,
    name: str,
    job_title: str,
    company_name: str,
    interview_time: str,
    location: str,
    meeting_link: Optional[str] = None,
    custom_message: Optional[str] = None,
    has_account: bool = False,
    calendar: Optional[bytes] = None,
    cancelled: bool = False,
    lang: str = "vi"
):
    """has_account: the candidate can confirm or ask for another time on the web page.
    calendar: the .ics file of the round, attached to the e-mail."""
    template = I18N_MESSAGES.get(lang, I18N_MESSAGES["vi"])["interview_invite"]
    subject = template["subject"].format(job_title=job_title, company_name=company_name)

    safe_link = _url(meeting_link)
    if safe_link:
        link_value = f'<a href="{safe_link}" style="color: {COLOR_PRIMARY_600};">{safe_link}</a>'
    else:
        link_value = _e(meeting_link)  # not http(s): shown as text, never as a clickable link
    text = INTERVIEW_TEXT.get(lang, INTERVIEW_TEXT["vi"])
    meeting_link_html = f'<tr><td style="padding-bottom: 10px;">{lucide_icon("link", size=15, color=COLOR_PRIMARY_600)} <strong>{text["join"]}</strong> {link_value}</td></tr>' if meeting_link else ""
    message_html = f'<div style="background-color: {COLOR_WARNING_50}; padding: 16px 18px; border-left: 4px solid {COLOR_WARNING_500}; border-radius: 8px; margin: 0 0 20px;"><strong style="color: {COLOR_TEXT};">{text["note"]}</strong><br/><span style="color: {COLOR_TEXT_MUTED}; white-space: pre-wrap;">{_e(custom_message)}</span></div>' if custom_message else ""

    page = f"{FRONTEND_URL.rstrip('/')}/applicant/my-applications"
    position = text["position"].format(job=f'<strong style="color: {COLOR_TEXT};">{_e(job_title)}</strong>',
                                       company=f'<strong style="color: {COLOR_TEXT};">{_e(company_name)}</strong>')
    intro_html = text["intro_cancelled" if cancelled else "intro"].format(position=position)
    if cancelled:
        subject = text["subject_cancelled"].format(job_title=job_title, company_name=company_name)
        confirm_html = text["confirm_cancelled"]
    elif has_account:
        confirm_html = text["confirm_online"].format(page=_e(page), color=COLOR_PRIMARY_600)
    else:
        confirm_html = text["confirm_contact"]

    inner_html = template["content"].format(
        name=_e(name),
        job_title=_e(job_title),
        company_name=_e(company_name),
        interview_time=_e(interview_time),
        location=_e(location),
        meeting_link_html=meeting_link_html,
        message_html=message_html,
        confirm_html=confirm_html,
        intro_html=intro_html
    )

    html_content = get_base_html(inner_html, lang)
    attachments = {"phong-van.ics": calendar} if calendar else None
    background_tasks.add_task(send_email_via_brevo, to, subject, html_content, attachments)

def send_job_invitation_email(
    background_tasks: BackgroundTasks,
    to: str,
    name: str,
    job_title: str,
    company_name: str,
    custom_message: Optional[str] = None,
    lang: str = "vi"
):
    """Talent discovery (P3 group 3): an employer invites a searchable applicant to apply."""
    link = f"{FRONTEND_URL.rstrip('/')}/applicant/invitations"
    message_html = (f'<div style="background-color: {COLOR_BACKGROUND}; border-left: 4px solid {COLOR_PRIMARY_600}; '
                    f'padding: 16px 18px; margin: 0 0 16px; white-space: pre-wrap;">{_e(custom_message)}</div>') if custom_message else ""
    template = I18N_MESSAGES.get(lang, I18N_MESSAGES["vi"])["job_invite"]
    subject = template["subject"].format(job_title=job_title, company_name=company_name)
    inner_html = template["content"].format(
        name=_e(name), job_title=_e(job_title), company_name=_e(company_name), link=_e(link),
        message_html=message_html
    )
    background_tasks.add_task(send_email_via_brevo, to, subject, get_base_html(inner_html, lang))

def send_ticket_reply_email(
    background_tasks: BackgroundTasks,
    to: str,
    name: str,
    ticket_subject: str,
    ticket_id: str,
    reply_message: str,
    lang: str = "vi"
):
    template = I18N_MESSAGES.get(lang, I18N_MESSAGES["vi"])["ticket_reply"]
    subject = template["subject"].format(ticket_id=ticket_id)

    inner_html = template["content"].format(
        name=_e(name),
        ticket_id=_e(ticket_id),
        reply_message=_e(reply_message)
    )

    html_content = get_base_html(inner_html, lang)
    background_tasks.add_task(send_email_via_brevo, to, subject, html_content)