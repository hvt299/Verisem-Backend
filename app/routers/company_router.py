import httpx
from typing import List, Optional, Dict, Any
from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, Body, Query
from datetime import datetime, timedelta, timezone

from app.core.security import CurrentUser, get_current_user, get_current_user_optional, require_hr, encode_token, TOKEN_INVITE
from app.schemas.common_schema import CompanyStatus, UserRole, AuditAction
from app.services.audit_service import log_action
from app.services.company_members import accept_invitation, invitation_state, invite_block, release_member, tell_owners_what_is_left
from app.services.notify import notify, notify_admins
from app.services.industry_codes import ensure_valid_industries
from app.schemas.company_schema import CompanyResponse, InviteMemberPayload,  DepartmentCreate, DepartmentUpdate, DepartmentResponse, AssignMemberPayload
from app.schemas.shared_schema import LocationDetail
from app.services.email_service import email_language, send_hr_invite_email
from app.services.analytics_service import AnalyticsService
from app.repositories.user_repository import UserRepository
from app.repositories.company_repository import CompanyRepository
from app.repositories.department_repository import DepartmentRepository
from app.repositories.administrative_unit_repository import AdministrativeUnitRepository
import re
from app.middleware.subscription import require_tier
from app.middleware.rate_limit import limiter, company_key
from app.core.html_sanitizer import sanitize_rich_html
from fastapi import Request, Response
from pydantic import BaseModel, Field, ValidationError
from bson import ObjectId

router = APIRouter(prefix="/api/v1/companies", tags=["Company & HR Management"])

async def parse_address_heuristic(raw_address: str) -> dict:
    if not raw_address:
        return None
        
    address_clean = re.sub(r'[,.\-]', ' ', raw_address.lower())
    address_clean = re.sub(r'\s+', ' ', address_clean)
    address_clean = f" {address_clean} "
    
    provinces = await AdministrativeUnitRepository.find_many({"level": "province"}, limit=100)
    provinces.sort(key=lambda x: len(x['name']), reverse=True)
    
    matched_province = None
    for p in provinces:
        clean_name = re.sub(r'^(tỉnh|thành phố|tp)\s+', '', p['name'], flags=re.IGNORECASE).strip().lower()
        if f" {clean_name} " in address_clean:
            matched_province = p
            break
            
    if not matched_province:
        return None

    prov_code = matched_province["code"]
    
    new_wards = await AdministrativeUnitRepository.find_many({
        "parent_code": prov_code, 
        "level": "ward", 
        "version": "new"
    }, limit=1000)
    
    if new_wards:
        new_wards.sort(key=lambda x: len(x['name']), reverse=True)
        for w in new_wards:
            clean_w_name = re.sub(r'^(phường|xã|thị trấn)\s+', '', w['name'], flags=re.IGNORECASE).strip().lower()
            if f" {clean_w_name} " in address_clean:
                return {
                    "country": "Việt Nam",
                    "version": "new",
                    "province_code": prov_code,
                    "province_name": matched_province["name"],
                    "district_code": "",
                    "district_name": "",
                    "ward_code": w["code"],
                    "ward_name": w["name"],
                    "street_address": raw_address
                }

    old_districts = await AdministrativeUnitRepository.find_many({
        "parent_code": prov_code,
        "level": "district",
        "version": "old"
    }, limit=100)
    old_districts.sort(key=lambda x: len(x['name']), reverse=True)
    
    matched_district = None
    for d in old_districts:
        clean_d_name = re.sub(r'^(quận|huyện|thị xã|thành phố|tp)\s+', '', d['name'], flags=re.IGNORECASE).strip().lower()
        if f" {clean_d_name} " in address_clean:
            matched_district = d
            break
            
    matched_ward = None
    if matched_district:
        old_wards = await AdministrativeUnitRepository.find_many({
            "parent_code": matched_district["code"],
            "level": "ward",
            "version": "old"
        }, limit=1000)
        old_wards.sort(key=lambda x: len(x['name']), reverse=True)
        for w in old_wards:
            clean_w_name = re.sub(r'^(phường|xã|thị trấn)\s+', '', w['name'], flags=re.IGNORECASE).strip().lower()
            if f" {clean_w_name} " in address_clean:
                matched_ward = w
                break
                
    if matched_district:
        return {
            "country": "Việt Nam",
            "version": "old",
            "province_code": prov_code,
            "province_name": matched_province["name"],
            "district_code": matched_district["code"],
            "district_name": matched_district["name"],
            "ward_code": matched_ward["code"] if matched_ward else "",
            "ward_name": matched_ward["name"] if matched_ward else "",
            "street_address": raw_address
        }

    return {
        "country": "Việt Nam",
        "version": matched_province.get("version", "new"),
        "province_code": prov_code,
        "province_name": matched_province["name"],
        "district_code": "",
        "district_name": "",
        "ward_code": "",
        "ward_name": "",
        "street_address": raw_address
    }

@router.get("/lookup-tax/{tax_code}")
@limiter.limit("10/minute")
async def lookup_tax_code(request: Request, response: Response, tax_code: str):
    url = f"https://api.vietqr.io/v2/business/{tax_code}"
    
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(url)
            data = response.json()
            
            if data.get("code") == "00" and data.get("data"):
                raw_address = data["data"]["address"]
                
                structured_loc = await parse_address_heuristic(raw_address)

                return {
                    "tax_code": data["data"]["id"],
                    "company_name": data["data"]["name"],
                    "address": raw_address,
                    "structured_location": structured_loc, 
                    "status": data["data"]["status"]
                }
            elif data.get("code") == "52":
                raise HTTPException(status_code=404, detail="Mã số thuế không chính xác hoặc không tồn tại")
            else:
                error_desc = data.get("desc", "Không tìm thấy thông tin từ Mã số thuế này")
                raise HTTPException(status_code=404, detail=error_desc)
                
    except httpx.RequestError as e:
        raise HTTPException(status_code=503, detail="Lỗi kết nối đến cổng tra cứu doanh nghiệp")
    
@router.get("/members", dependencies=[Depends(require_hr)])
async def get_company_members(current_user: CurrentUser = Depends(require_hr)):
    projection = {"hashed_password": 0, "reset_password_token": 0, "reset_password_expires": 0}
    members = await UserRepository.find_many({"company_id": current_user.company_id}, projection=projection, sort=[("created_at", -1)], limit=0)
    return members

@router.get("/settings", dependencies=[Depends(require_hr)])
async def get_company_settings(current_user: CurrentUser = Depends(require_hr)):
    company = await CompanyRepository.get_by_id(current_user.company_id)
    if not company:
        raise HTTPException(status_code=404, detail="Không tìm thấy dữ liệu công ty")
        
    if "current_plan_id" in company and company["current_plan_id"] is not None:
        company["current_plan_id"] = str(company["current_plan_id"])
        
    return company

@router.patch("/settings", dependencies=[Depends(require_hr)])
async def update_company_settings(
    payload: dict = Body(...), 
    current_user: CurrentUser = Depends(require_hr)
):
    if current_user.role != UserRole.HR_OWNER.value:
        raise HTTPException(status_code=403, detail="Chỉ HR Owner mới được phép cập nhật thông tin công ty")

    current_company = await CompanyRepository.get_by_id(current_user.company_id)
    if not current_company:
        raise HTTPException(status_code=404, detail="Không tìm thấy dữ liệu công ty")
        
    if current_company.get("owner_user_id") and str(current_company.get("owner_user_id")) != str(current_user.id):
        raise HTTPException(status_code=403, detail="Từ chối truy cập: Chỉ người tạo (Owner gốc) mới được quyền sửa thông tin công ty.")

    update_data = {"updated_at": datetime.now(timezone.utc)}

    # Gỡ bỏ "industry", giữ lại các trường chuỗi khác
    allowed_string_fields = ["tax_code", "size", "website", "address", "license_file_url", "name", "logo_url", "banner_url", "description"]
    for field in allowed_string_fields:
        if field in payload and payload[field] is not None:
            update_data[field] = str(payload[field]).strip()

    if "description" in update_data:
        update_data["description"] = sanitize_rich_html(update_data["description"])

    # Xử lý đa ngành nghề (tối đa 3)
    if "industries" in payload and isinstance(payload["industries"], list):
        update_data["industries"] = payload["industries"][:3]
        ensure_valid_industries(update_data["industries"], field="industries")

    # Xử lý các trường mảng và object mới
    if "gallery_urls" in payload and isinstance(payload["gallery_urls"], list):
        update_data["gallery_urls"] = payload["gallery_urls"][:5] # Tối đa 5 ảnh
        
    if "benefits" in payload and isinstance(payload["benefits"], list):
        update_data["benefits"] = payload["benefits"]

    if "social_links" in payload and isinstance(payload["social_links"], dict):
        update_data["social_links"] = payload["social_links"]

    if "location" in payload and payload["location"] is not None:
        try:
            update_data["location"] = LocationDetail(**payload["location"]).model_dump()
        except ValidationError as e:
            raise HTTPException(status_code=422, detail=f"Dữ liệu địa điểm không hợp lệ: {e}")

    tax_code_changed = "tax_code" in update_data and update_data["tax_code"] != current_company.get("tax_code")
    license_changed = "license_file_url" in update_data and update_data["license_file_url"] != current_company.get("license_file_url")

    # BUG-25: the legal name is checked against the business registration during KYC, so a new
    # name needs a new review too. The logo is branding only and does not.
    name_changed = "name" in update_data and update_data["name"] != (current_company.get("name") or "").strip()
    if name_changed and not update_data["name"]:
        raise HTTPException(status_code=400, detail="Tên công ty không được để trống")

    if tax_code_changed or license_changed or name_changed:
        update_data["status"] = CompanyStatus.PENDING_VERIFICATION.value
        
        update_data["rejection_reason"] = None  # it was about the documents just replaced

    await CompanyRepository.update(current_user.company_id, update_data)
    if tax_code_changed or license_changed or name_changed:
        await notify_admins("Công ty chờ duyệt", f"{update_data.get('name') or current_company.get('name')} gửi lại hồ sơ pháp lý.",
                            "/admin/companies", entity={"type": "company", "id": current_user.company_id})
    return {
        "status": "success",
        "message": "Đã cập nhật thông tin công ty",
        "new_company_status": update_data.get("status", current_company.get("status"))
    }

@router.post("/invite", dependencies=[Depends(require_hr)])
@limiter.limit("30/day", key_func=company_key)
async def invite_hr_member(
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
    payload: InviteMemberPayload = Body(...), 
    current_user: CurrentUser = Depends(require_hr)
):
    if current_user.role != UserRole.HR_OWNER.value:
        raise HTTPException(status_code=403, detail="Chỉ HR Owner mới có quyền mời thành viên")
        
    company = await CompanyRepository.get_by_id(current_user.company_id)
    if not company:
        raise HTTPException(status_code=404, detail="Không tìm thấy dữ liệu công ty")

    if company.get("owner_user_id") and str(company.get("owner_user_id")) != str(current_user.id):
        raise HTTPException(status_code=403, detail="Từ chối truy cập: Chỉ người tạo (Owner gốc) mới được quyền mời thành viên.")

    if payload.department_id:
        dept = await DepartmentRepository.get_by_id(payload.department_id)
        if not dept or dept.get("company_id") != current_user.company_id:
            raise HTTPException(status_code=400, detail="Phòng ban không tồn tại hoặc không thuộc công ty này")
        
    user = await UserRepository.get_by_id(current_user.id)
    
    safe_email = str(payload.email).strip()
    existing_user = await UserRepository.find_one({"email": safe_email})
    block = invite_block(existing_user, current_user.company_id)
    if block:
        raise HTTPException(status_code=400, detail=block)
        
    invite_token = encode_token(
        TOKEN_INVITE,
        {
            "email": safe_email,
            "company_id": current_user.company_id,
            "role": UserRole.HR_MEMBER.value,
            "department_id": payload.department_id,
            "department_roles": payload.department_roles,
        },
        timedelta(days=7),
    )
    
    send_hr_invite_email(
        background_tasks, 
        to=safe_email, 
        inviter_name=user.get("full_name", "Quản lý"), 
        company_name=company.get("name", "Công ty"), 
        token=invite_token,
        lang=email_language(existing_user or user),
    )
    if existing_user:  # already on Verisem: also shown in the app; nothing changes until they accept
        await notify([existing_user["id"]], "Lời mời làm nhân sự tuyển dụng",
                     f"{company.get('name') or 'Một công ty'} mời bạn vào nhóm tuyển dụng. Lời mời hết hạn sau 7 ngày.",
                     f"/invite?token={invite_token}", to="applicant", sender_id=current_user.id, sender="hr_user",
                     entity={"type": "company", "id": current_user.company_id})
    
    return {"status": "success", "message": f"Đã gửi thư mời thành công đến {safe_email}"}


class InviteTokenBody(BaseModel):
    token: str = Field(..., max_length=4000)


@router.post("/invite/preview")
@limiter.limit("30/minute")
async def preview_invitation(request: Request, response: Response, payload: InviteTokenBody,
                             current_user: Optional[CurrentUser] = Depends(get_current_user_optional)):
    """What the /invite page shows before anything changes. POST keeps the token out of access logs."""
    return await invitation_state(payload.token, current_user)


@router.post("/invite/accept")
@limiter.limit("10/minute")
async def accept_company_invitation(request: Request, response: Response, payload: InviteTokenBody,
                                    current_user: CurrentUser = Depends(get_current_user)):
    """An existing applicant joins the company as HR Member (L2). The account changes role, so the
    web page asks first; the session is renewed because the role is inside the token."""
    from app.routers.auth_router import set_auth_cookie
    result = await accept_invitation(payload.token, current_user)
    set_auth_cookie(response, result.pop("access_token"))
    return result


@router.get("/export/candidates", dependencies=[Depends(require_tier("can_export_analytics"))])
async def export_company_candidates(current_user: CurrentUser = Depends(require_hr)):
    """Every application of the company in one Excel file: the Owner can take the data along."""
    from fastapi.concurrency import run_in_threadpool
    from app.repositories.application_repository import ApplicationRepository
    from app.repositories.interview_repository import InterviewRepository
    from app.repositories.job_repository import JobRepository
    from app.services import candidate_export
    _owner_only(current_user, "xuất dữ liệu toàn công ty")
    scope = {"company_id": current_user.company_id}
    applications = await ApplicationRepository.aggregate_applications(
        [{"$match": dict(scope)}, {"$sort": {"job_id": 1, "ai_score.total_score": -1, "_id": 1}}])
    jobs = {j["id"]: j for j in await JobRepository.find_many(dict(scope), projection={"title": 1}, limit=0, include_deleted=True)}
    rounds: dict = {}
    for r in await InterviewRepository.find_many(dict(scope), sort=[("scheduled_time", 1)], limit=0):
        rounds.setdefault(r.get("application_id"), []).append(r)
    company = await CompanyRepository.get_by_id(current_user.company_id) or {}
    content = await run_in_threadpool(candidate_export.company_xlsx, company.get("name") or "Công ty", jobs, applications, rounds)
    await log_action(actor_id=current_user.id, actor_role=current_user.role, action=AuditAction.CANDIDATES_EXPORTED,
                     target_type="company", target_id=current_user.company_id,
                     note=f"Xuất toàn bộ {len(applications)} hồ sơ ứng tuyển của công ty")
    return Response(content=content, media_type=candidate_export.XLSX_MEDIA_TYPE,
                    headers={"Content-Disposition": 'attachment; filename="verisem_tat_ca_ung_vien.xlsx"'})

@router.get("/{company_id}/analytics")
async def get_company_analytics(company_id: str, days: int = 30, current_user: CurrentUser = Depends(require_hr)):
    # Company-wide analytics are for the HR Owner, like /jobs/dashboard/metrics?scope=company.
    if current_user.role != UserRole.HR_OWNER.value or current_user.company_id != company_id:
        raise HTTPException(
            status_code=403, 
            detail="Chỉ HR Owner mới được xem phân tích toàn công ty"
        )
    
    result = await AnalyticsService.get_company_pro_analytics(company_id, days)
    
    result["status"] = "success"
    return result

# Internal fields never sent by the public list: KYC document, owner, billing, admin notes.
PUBLIC_HIDDEN_FIELDS = {f: 0 for f in (
    "license_file_url", "kyc_documents", "kyc_submitted_at", "kyc_approved_at", "owner_user_id",
    "credits_remaining", "current_plan_id", "current_period_start", "current_period_end",
    "billing_migrated_at", "rejection_reason", "verified_by_admin_id",
)}


@router.get("/public/list")
async def get_public_companies(
    page: Optional[int] = Query(None, ge=1, description="Số trang"),
    page_size: Optional[int] = Query(None, ge=1, le=100, description="Kích thước trang"),
    q: Optional[str] = Query(None, description="Từ khóa tìm kiếm (text index)")
):
    from app.database.config import db_instance, Collections
    import json
    import math

    page_int = page if isinstance(page, int) else None
    page_size_int = page_size if isinstance(page_size, int) else None
    q_str = q.strip() if isinstance(q, str) and q.strip() else None

    redis = db_instance.redis
    cache_key = f"cache:companies:public:list_v2:p{page_int}_s{page_size_int}_q{q_str}" if (page_int or q_str) else "cache:companies:public:list_v2"
    if redis:
        try:
            cached = await redis.get(cache_key)
            if cached:
                return json.loads(cached)
        except Exception:
            pass

    db = db_instance.db
    # Only verified companies are public (home-page "trusted by" strip, /companies, job filters).
    query = {"status": CompanyStatus.VERIFIED.value, "deleted_at": None}
    if q_str:
        query["$text"] = {"$search": q_str}

    if page_int is not None:
        page_val = page_int
        limit_val = page_size_int or 20
        skip_val = (page_val - 1) * limit_val
        total = await db[Collections.COMPANIES].count_documents(query)
        cursor = db[Collections.COMPANIES].find(query, PUBLIC_HIDDEN_FIELDS).sort([("avg_rating", -1), ("view_count", -1), ("created_at", -1), ("_id", 1)]).skip(skip_val).limit(limit_val)
        companies = await cursor.to_list(limit_val)
    else:
        page_val = None
        limit_val = 100
        total = None
        cursor = db[Collections.COMPANIES].find(query, PUBLIC_HIDDEN_FIELDS).sort([("avg_rating", -1), ("view_count", -1), ("created_at", -1)]).limit(100)
        companies = await cursor.to_list(100)
    # Tính số lượng việc làm đang mở (active) của các công ty
    comp_ids = [str(c.get("id") or c.get("_id")) for c in companies if c.get("id") or c.get("_id")]
    now = datetime.now(timezone.utc)

    active_jobs_cursor = db[Collections.JOBS].find(
        {
            "company_id": {"$in": comp_ids},
            "status": "open",
            "deleted_at": None,
            # deadline is a BSON date (old seeded string deadlines: scripts/migrate_job_deadlines.py).
            # The old query compared it with an ISO string, which never matches a date (P3-1d).
            "$or": [{"deadline": None}, {"deadline": {"$gte": now}}],
        },
        {"company_id": 1}
    )
    job_counts = {}
    async for j in active_jobs_cursor:
        cid = str(j.get("company_id") or "")
        if cid:
            job_counts[cid] = job_counts.get(cid, 0) + 1

    result = []
    for comp in companies:
        comp_id = comp.get("id") or str(comp.pop("_id", ""))
        comp["id"] = comp_id
        comp["active_jobs_count"] = job_counts.get(comp_id, 0)
        if "current_plan_id" in comp and comp["current_plan_id"] is not None:
            comp["current_plan_id"] = str(comp["current_plan_id"])
        if "created_at" in comp and isinstance(comp["created_at"], datetime):
            comp["created_at"] = comp["created_at"].isoformat()
        if "updated_at" in comp and isinstance(comp["updated_at"], datetime):
            comp["updated_at"] = comp["updated_at"].isoformat()
        if "verified_at" in comp and isinstance(comp["verified_at"], datetime):
            comp["verified_at"] = comp["verified_at"].isoformat()
            
        result.append(comp)

    if page_int is not None:
        response_payload = {
            "items": result,
            "total": total,
            "page": page_val,
            "page_size": limit_val,
            "total_pages": math.ceil(total / limit_val) if limit_val > 0 else 1
        }
    else:
        response_payload = result

    if redis and response_payload:
        try:
            await redis.set(cache_key, json.dumps(response_payload, default=str), ex=120)
        except Exception:
            pass
        
    return response_payload

@router.get("/public/{company_id}", response_model=CompanyResponse)
async def get_public_company_detail(company_id: str, request: Request,
                                    track: bool = Query(True, description="false: không tính lượt xem (trang job tải kèm công ty)")):
    try:
        obj_id = ObjectId(company_id)
    except Exception:
        raise HTTPException(status_code=400, detail="Định dạng ID không hợp lệ")

    company = await CompanyRepository.find_one({"_id": obj_id, "status": CompanyStatus.VERIFIED.value})
    if not company:
        raise HTTPException(status_code=404, detail="Không tìm thấy công ty hoặc công ty chưa được xác thực")
    
    # P3 3.5: once per viewer per 6 hours, not by the company's own HR, and not when the job page
    # loads the company card (track=false).
    from app.services.view_counter import should_count
    if track and should_count(request, "company", company["id"], company["id"]):
        await CompanyRepository.update_custom({"_id": obj_id}, {"$inc": {"view_count": 1, "profile_view_count": 1}})
        company["view_count"] = company.get("view_count", 0) + 1
        company["profile_view_count"] = company.get("profile_view_count", 0) + 1
    
    if "current_plan_id" in company and company["current_plan_id"] is not None:
        company["current_plan_id"] = str(company["current_plan_id"])
    from app.services.response_time import company_response
    company["company_response"] = await company_response(company["id"])
    
    return company

def _owner_only(current_user: CurrentUser, action: str):
    if current_user.role != UserRole.HR_OWNER.value:
        raise HTTPException(status_code=403, detail=f"Chỉ HR Owner mới được {action}")


async def _company_department(dept_id: str, company_id: str) -> dict:
    dept = await DepartmentRepository.get_by_id(dept_id) if ObjectId.is_valid(dept_id or "") else None
    if not dept or dept.get("company_id") != company_id:
        raise HTTPException(status_code=404, detail="Không tìm thấy phòng ban hợp lệ")
    return dept


async def _ensure_unique_department_name(company_id: str, name: str, exclude_id: Optional[str] = None):
    for d in await DepartmentRepository.get_by_company_id(company_id):
        if str(d["_id"]) != exclude_id and (d.get("name") or "").strip().lower() == name.strip().lower():
            raise HTTPException(status_code=409, detail="Công ty đã có phòng ban cùng tên")


@router.post("/departments", response_model=DepartmentResponse, dependencies=[Depends(require_hr)])
async def create_department(
    payload: DepartmentCreate,
    current_user: CurrentUser = Depends(require_hr)
):
    _owner_only(current_user, "tạo phòng ban")
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Tên phòng ban không được để trống")
    await _ensure_unique_department_name(current_user.company_id, name)

    now = datetime.now(timezone.utc)
    record = {"name": name, "description": (payload.description or "").strip() or None,
              "company_id": current_user.company_id, "created_at": now, "updated_at": now, "deleted_at": None}
    record["id"] = await DepartmentRepository.create(dict(record))
    return record

@router.get("/departments", response_model=List[DepartmentResponse], dependencies=[Depends(require_hr)])
async def get_departments(current_user: CurrentUser = Depends(require_hr)):
    """Every HR of the company may read the departments (labels shown on members and jobs)."""
    from app.repositories.job_repository import JobRepository
    depts = await DepartmentRepository.get_by_company_id(current_user.company_id)
    members = await UserRepository.find_many({"company_id": current_user.company_id, "department_id": {"$ne": None}},
                                             projection={"department_id": 1}, limit=0)
    jobs = await JobRepository.find_many({"company_id": current_user.company_id, "department_id": {"$ne": None}},
                                         projection={"department_id": 1}, limit=0)
    result = []
    for d in depts:
        did = str(d.pop("_id"))
        result.append({**d, "id": did,
                       "member_count": sum(1 for m in members if m.get("department_id") == did),
                       "job_count": sum(1 for j in jobs if j.get("department_id") == did)})
    return result

@router.patch("/departments/{dept_id}", dependencies=[Depends(require_hr)])
async def update_department(
    dept_id: str,
    payload: DepartmentUpdate,
    current_user: CurrentUser = Depends(require_hr)
):
    _owner_only(current_user, "sửa thông tin phòng ban")
    await _company_department(dept_id, current_user.company_id)

    update_data = payload.model_dump(exclude_unset=True)
    if "name" in update_data:
        update_data["name"] = (update_data["name"] or "").strip()
        if not update_data["name"]:
            raise HTTPException(status_code=422, detail="Tên phòng ban không được để trống")
        await _ensure_unique_department_name(current_user.company_id, update_data["name"], exclude_id=dept_id)
    if not update_data:
        return {"status": "success", "message": "Không có dữ liệu mới để cập nhật"}

    update_data["updated_at"] = datetime.now(timezone.utc)
    await DepartmentRepository.update(dept_id, update_data)
    return {"status": "success", "message": "Đã cập nhật thông tin phòng ban"}

@router.delete("/departments/{dept_id}", dependencies=[Depends(require_hr)])
async def delete_department(dept_id: str, current_user: CurrentUser = Depends(require_hr)):
    from app.repositories.job_repository import JobRepository
    _owner_only(current_user, "xóa phòng ban")
    await _company_department(dept_id, current_user.company_id)

    await DepartmentRepository.delete(dept_id)
    await UserRepository.update_many({"company_id": current_user.company_id, "department_id": dept_id},
                                     {"department_id": None})
    await JobRepository.update_many({"company_id": current_user.company_id, "department_id": dept_id},
                                    {"department_id": None})

    return {"status": "success", "message": "Đã xóa phòng ban; nhân sự và chiến dịch của phòng chuyển về 'Chưa xếp phòng'"}

@router.patch("/members/{user_id}/department", dependencies=[Depends(require_hr)])
async def assign_member_to_department(
    user_id: str,
    payload: AssignMemberPayload,
    current_user: CurrentUser = Depends(require_hr)
):
    _owner_only(current_user, "xếp nhân sự vào phòng ban")

    target_user = await UserRepository.get_by_id(user_id)
    if not target_user or target_user.get("company_id") != current_user.company_id:
        raise HTTPException(status_code=404, detail="Không tìm thấy nhân sự trong công ty")

    if payload.department_id:
        await _company_department(payload.department_id, current_user.company_id)

    await UserRepository.update(user_id, {
        "department_id": payload.department_id or None,
        "updated_at": datetime.now(timezone.utc)
    })

    return {"status": "success", "message": "Đã cập nhật phòng ban của nhân sự"}
from pydantic import BaseModel

class RoleUpdateRequest(BaseModel):
    role: str

@router.patch("/members/{user_id}/role")
async def update_member_role(
    user_id: str,
    payload: RoleUpdateRequest,
    current_user: CurrentUser = Depends(require_hr)
):
    if current_user.role != UserRole.HR_OWNER.value:
        raise HTTPException(status_code=403, detail="Chỉ Owner mới có quyền thay đổi vai trò thành viên")
        
    if current_user.id == user_id:
        raise HTTPException(status_code=400, detail="Không thể tự thay đổi vai trò của chính mình")
        
    target_user = await UserRepository.get_by_id(user_id)
    if not target_user or target_user.get("company_id") != current_user.company_id:
        raise HTTPException(status_code=404, detail="Không tìm thấy thành viên trong công ty")
        
    if payload.role not in [UserRole.HR_OWNER.value, UserRole.HR_MEMBER.value]:
        raise HTTPException(status_code=400, detail="Vai trò không hợp lệ")
        
    await UserRepository.update(user_id, {"role": payload.role, "updated_at": datetime.now(timezone.utc)})
    await log_action(
        actor_id=current_user.id, actor_role=current_user.role,
        action=AuditAction.USER_ROLE_UPDATED.value, target_type="user", target_id=user_id,
        note="HR Owner đổi vai trò thành viên",
        before_state={"role": target_user.get("role")}, after_state={"role": payload.role}
    )
    return {"status": "success", "message": "Đã cập nhật vai trò thành công"}

@router.delete("/members/{user_id}")
async def remove_member(
    user_id: str,
    current_user: CurrentUser = Depends(require_hr)
):
    if current_user.role != UserRole.HR_OWNER.value:
        raise HTTPException(status_code=403, detail="Chỉ Owner mới có quyền xóa thành viên")
        
    if current_user.id == user_id:
        raise HTTPException(status_code=400, detail="Không thể tự xóa chính mình khỏi công ty")
        
    target_user = await UserRepository.get_by_id(user_id)
    if not target_user or target_user.get("company_id") != current_user.company_id:
        raise HTTPException(status_code=404, detail="Không tìm thấy thành viên trong công ty")
        
    # Detach from the company; the account stays usable as a regular (applicant) account (COR-07)
    await UserRepository.update(user_id, {
        "company_id": None,
        "department_id": None,
        "department_roles": [],
        "role": UserRole.APPLICANT.value,
        # An invitation sent before this moment can no longer be used to come back.
        "company_left": {"company_id": current_user.company_id, "at": datetime.now(timezone.utc)},
        "updated_at": datetime.now(timezone.utc),
    })
    await log_action(
        actor_id=current_user.id, actor_role=current_user.role,
        action=AuditAction.HR_MEMBER_REMOVED.value, target_type="user", target_id=user_id,
        note="HR Owner xóa thành viên khỏi công ty",
        before_state={"company_id": target_user.get("company_id"), "role": target_user.get("role")},
        after_state={"company_id": None, "role": UserRole.APPLICANT.value}
    )
    left = await release_member(user_id, current_user.company_id)
    await tell_owners_what_is_left(current_user.company_id, target_user.get("full_name") or "Thành viên", left)
    return {"status": "success", "message": "Đã xóa thành viên khỏi công ty", **left}
