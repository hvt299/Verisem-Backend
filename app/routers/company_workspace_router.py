"""Tools shared by the HR of one company: invitations still waiting (H7), message templates (H6) and
the approval rules (H5). The "do not contact" label (H8) is on /cv/pool."""
from typing import Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, field_validator

from app.core.security import CurrentUser, require_hr
from app.middleware.rate_limit import company_key, limiter
from app.repositories.company_repository import CompanyRepository
from app.schemas.common_schema import AuditAction, UserRole
from app.services import company_closing, company_workspace as workspace, plan_limits
from app.services.audit_service import log_action

router = APIRouter(prefix="/api/v1/companies/workspace", tags=["Company & HR Management"])

TemplateKind = Literal["message", "rejected", "offered", "interview", "invite"]


def _owner(user: CurrentUser, action: str) -> None:
    if user.role != UserRole.HR_OWNER.value:
        raise HTTPException(status_code=403, detail=f"Chỉ HR Owner mới được {action}")


class TemplateBody(BaseModel):
    name: str = Field(..., max_length=80)
    kind: TemplateKind = "message"
    body: str = Field(..., max_length=2000)

    @field_validator("name", "body")
    def not_blank(cls, v):
        if not v.strip():
            raise ValueError("Không được để trống")
        return v.strip()


class ApprovalBody(BaseModel):
    enabled: bool


@router.get("")
async def get_workspace(current_user: CurrentUser = Depends(require_hr)):
    data = await workspace.load(current_user.company_id)
    company = await CompanyRepository.get_by_id(current_user.company_id) or {}
    templates = sorted(data.get("message_templates") or [], key=lambda t: t["name"].lower())
    return {"status": "success", "data": {
        "company_name": company.get("name") or "",
        "offer_approval": bool(data.get("offer_approval")), "job_approval": bool(data.get("job_approval")),
        "message_templates": [{**{k: t.get(k) for k in ("id", "name", "kind", "body", "updated_at")},
                               "can_change": workspace.may_change(t, current_user)} for t in templates]}}


@router.put("/offer-approval")
async def set_offer_approval(payload: ApprovalBody, current_user: CurrentUser = Depends(require_hr)):
    _owner(current_user, "đổi quy định duyệt đề nghị")
    await workspace.set_offer_approval(current_user.company_id, payload.enabled)
    await log_action(actor_id=current_user.id, actor_role=current_user.role, action=AuditAction.COMPANY_UPDATED,
                     target_type="company", target_id=current_user.company_id,
                     note="Bật duyệt đề nghị nhận việc" if payload.enabled else "Tắt duyệt đề nghị nhận việc")
    return {"status": "success", "message": "Thành viên cần bạn duyệt trước khi gửi đề nghị" if payload.enabled
            else "Thành viên được gửi đề nghị mà không cần duyệt"}


@router.put("/job-approval")
async def set_job_approval(payload: ApprovalBody, current_user: CurrentUser = Depends(require_hr)):
    _owner(current_user, "đổi quy định duyệt tin")
    await workspace.set_job_approval(current_user.company_id, payload.enabled)
    await log_action(actor_id=current_user.id, actor_role=current_user.role, action=AuditAction.COMPANY_UPDATED,
                     target_type="company", target_id=current_user.company_id,
                     note="Bật duyệt tin tuyển dụng mới" if payload.enabled else "Tắt duyệt tin tuyển dụng mới")
    return {"status": "success", "message": "Tin mới của thành viên cần bạn duyệt trước khi đăng" if payload.enabled
            else "Thành viên được đăng tin mà không cần duyệt"}


@router.post("/closure")
async def close_company(current_user: CurrentUser = Depends(require_hr)):
    """Stop using Verisem: jobs close now, accounts in 30 days, data deleted after 90."""
    _owner(current_user, "ngừng dùng Verisem cho công ty")
    return await company_closing.request(current_user)


@router.delete("/closure")
async def keep_company(current_user: CurrentUser = Depends(require_hr)):
    _owner(current_user, "hủy yêu cầu ngừng dùng")
    return await company_closing.cancel(current_user)


class KeptJobs(BaseModel):
    job_ids: list[str] = Field(..., max_length=200)


@router.put("/kept-jobs")
async def choose_kept_jobs(payload: KeptJobs, current_user: CurrentUser = Depends(require_hr)):
    """B3: which open jobs stay when the plan has ended and its limit is lower."""
    _owner(current_user, "chọn tin giữ lại")
    return await plan_limits.choose(current_user.company_id, payload.job_ids)


@router.post("/templates")
async def create_template(payload: TemplateBody, current_user: CurrentUser = Depends(require_hr)):
    saved = await workspace.save_template(current_user.company_id, current_user, payload.name, payload.kind, payload.body)
    return {"status": "success", "message": "Đã lưu mẫu tin nhắn", "id": saved["id"]}


@router.put("/templates/{template_id}")
async def update_template(template_id: str, payload: TemplateBody, current_user: CurrentUser = Depends(require_hr)):
    await workspace.save_template(current_user.company_id, current_user, payload.name, payload.kind, payload.body, template_id)
    return {"status": "success", "message": "Đã lưu mẫu tin nhắn"}


@router.delete("/templates/{template_id}")
async def delete_template(template_id: str, current_user: CurrentUser = Depends(require_hr)):
    await workspace.delete_template(current_user.company_id, current_user, template_id)
    return {"status": "success", "message": "Đã xóa mẫu tin nhắn"}


@router.get("/invitations")
async def waiting_invitations(current_user: CurrentUser = Depends(require_hr)):
    _owner(current_user, "xem lời mời đang chờ")
    return {"status": "success", "data": await workspace.invitations(current_user.company_id)}


@router.post("/invitations/{invitation_id}/resend")
@limiter.limit("30/day", key_func=company_key)
async def resend_invitation(request: Request, response: Response, invitation_id: str, background_tasks: BackgroundTasks,
                            current_user: CurrentUser = Depends(require_hr)):
    from app.services.company_members import require_founder, send_invitation
    _owner(current_user, "gửi lại lời mời")
    require_founder(await CompanyRepository.get_by_id(current_user.company_id) or {}, current_user)
    waiting = await _waiting(current_user.company_id, invitation_id)
    await send_invitation(background_tasks, current_user, waiting["email"], waiting.get("department_id"), waiting.get("department_roles"))
    return {"status": "success", "message": f"Đã gửi lại lời mời đến {waiting['email']}"}


@router.delete("/invitations/{invitation_id}")
async def revoke_invitation(invitation_id: str, current_user: CurrentUser = Depends(require_hr)):
    _owner(current_user, "thu hồi lời mời")
    waiting = await _waiting(current_user.company_id, invitation_id)
    await workspace.close_invitation(current_user.company_id, invitation_id)
    await log_action(actor_id=current_user.id, actor_role=current_user.role, action=AuditAction.HR_MEMBER_INVITED,
                     target_type="company", target_id=current_user.company_id, note=f"Thu hồi lời mời gửi {waiting['email']}")
    return {"status": "success", "message": "Đã thu hồi lời mời. Link đã gửi không dùng được nữa."}


async def _waiting(company_id: str, invitation_id: str) -> dict:
    found: Optional[dict] = await workspace.invitation(company_id, invitation_id)
    if not found:
        raise HTTPException(status_code=404, detail="Lời mời này không còn: người nhận đã vào công ty hoặc lời mời đã bị thu hồi")
    return found
