from typing import Optional
from datetime import datetime, timezone
import re
import math
import unidecode
from bson import ObjectId
from fastapi import HTTPException, BackgroundTasks

from app.schemas.common_schema import (
    CompanyStatus, AuditAction, UserRole, NotificationType, NotificationActorType, 
    NotificationActionType, NotificationReadStatus, ReportStatus, 
    JobStatus, TicketStatus
)
from app.repositories.user_repository import UserRepository
from app.repositories.company_repository import CompanyRepository
from app.repositories.job_repository import JobRepository
from app.repositories.audit_repository import AuditRepository
from app.repositories.notification_repository import NotificationRepository
from app.services.notify import job_hr_ids, notify
from app.repositories.subscription_plan_repository import SubscriptionPlanRepository
from app.repositories.system_settings_repository import SystemSettingsRepository
from app.repositories.skill_repository import SkillRepository
from app.repositories.administrative_unit_repository import AdministrativeUnitRepository
from app.repositories.report_repository import ReportRepository
from app.repositories.support_ticket_repository import SupportTicketRepository
from app.repositories.blog_repository import BlogRepository

from app.services.audit_service import log_action
from app.core.html_sanitizer import sanitize_rich_html
from app.services.storage_service import upload_file_to_cloudinary
from app.services.domain.subscription_service import SubscriptionService, OWNER_COMPANY, OWNER_APPLICANT
from app.services.nlp_engine import refresh_system_settings, initialize_skill_map
from app.services import config_sync
from app.services.email_service import language_of, send_ticket_reply_email
from app.database.config import db_instance


class AdminService:
    
    # ==========================================
    # USER MANAGEMENT
    # ==========================================
    @staticmethod
    async def list_users(role: Optional[str] = None, search: Optional[str] = None):
        projection = {
            "hashed_password": 0, 
            "reset_password_token": 0, 
            "reset_password_expires": 0
        }
        query = {}
        if role and role != "All":
            query["role"] = role
        if search and search.strip():
            escaped_search = re.escape(search.strip())
            query["$or"] = [
                {"email": {"$regex": escaped_search, "$options": "i"}},
                {"full_name": {"$regex": escaped_search, "$options": "i"}}
            ]
        users = await UserRepository.find_many(query, projection=projection, sort=[("created_at", -1)], limit=0)
        return users

    @staticmethod
    async def update_user_role(user_id: str, payload, current_admin):
        user = await UserRepository.get_by_id(user_id)
        if not user:
            raise HTTPException(status_code=404, detail="Không tìm thấy người dùng")
            
        before_role = user.get("role")
        await UserRepository.update(user_id, {"role": payload.role.value})
        
        await log_action(
            actor_id=current_admin.id,
            actor_role=current_admin.role,
            action=AuditAction.USER_ROLE_UPDATED,
            target_type="user",
            target_id=user_id,
            note=f"Admin thay đổi quyền từ {before_role} sang {payload.role.value}",
            before_state={"role": before_role},
            after_state={"role": payload.role.value}
        )
        return {"status": "success", "message": f"Đã cập nhật role thành '{payload.role.value}'"}

    @staticmethod
    async def update_user_status(user_id: str, payload, current_admin):
        user = await UserRepository.get_by_id(user_id)
        if not user:
            raise HTTPException(status_code=404, detail="Không tìm thấy người dùng")
            
        before_status = user.get("is_active", True)
        await UserRepository.update(user_id, {"is_active": payload.is_active})
        
        action_msg = "Mở khóa" if payload.is_active else "Khóa đình chỉ"
        await log_action(
            actor_id=current_admin.id,
            actor_role=current_admin.role,
            action=AuditAction.USER_STATUS_UPDATED,
            target_type="user",
            target_id=user_id,
            note=f"Admin thao tác: {action_msg} tài khoản",
            before_state={"is_active": before_status},
            after_state={"is_active": payload.is_active}
        )
        return {"status": "success", "message": f"Đã {action_msg} tài khoản thành công"}

    # ==========================================
    # COMPANY MANAGEMENT & KYC
    # ==========================================
    @staticmethod
    async def list_companies(status: str = None):
        query = {}
        if status:
            query["status"] = status
            
        companies = await CompanyRepository.find_many(query, limit=500)
        return companies

    @staticmethod
    async def verify_company(company_id: str, action, current_admin):
        existing_company = await CompanyRepository.get_by_id(company_id)
        if not existing_company:
            raise HTTPException(status_code=404, detail="Không tìm thấy công ty")

        new_status = CompanyStatus.VERIFIED.value if action.approve else CompanyStatus.REJECTED.value

        update_data = {
            "status": new_status,
            "verified_by_admin_id": current_admin.id,
            "verified_at": datetime.now(timezone.utc)
        }

        if action.approve:
            update_data["kyc_approved_at"] = datetime.now(timezone.utc)
        else:
            update_data["rejection_reason"] = action.rejection_reason

        await CompanyRepository.update(company_id, update_data)

        before_state = {k: v for k, v in existing_company.items() if k != "_id"}
        after_state = {**before_state, **update_data}

        audit_action = AuditAction.COMPANY_VERIFIED if action.approve else AuditAction.COMPANY_REJECTED
        note = f"Duyệt thành công" if action.approve else f"Từ chối: {action.rejection_reason}"

        await log_action(
            actor_id=current_admin.id,
            actor_role=current_admin.role,
            action=audit_action,
            target_type="company",
            target_id=company_id,
            note=note,
            before_state=before_state,
            after_state=after_state
        )

        owner_id = existing_company.get("owner_user_id")
        if owner_id:        
            notif_action = NotificationActionType.KYC_APPROVED.value if action.approve else NotificationActionType.KYC_REJECTED.value
            notif_type = NotificationType.SUCCESS.value if action.approve else NotificationType.ERROR.value
            notif_title = "Xác thực doanh nghiệp thành công" if action.approve else "Xác thực doanh nghiệp thất bại"
            notif_msg = f"Công ty {existing_company.get('name')} đã được duyệt." if action.approve else f"Từ chối duyệt: {action.rejection_reason}"
            
            await NotificationRepository.create({
                "recipient_user_id": str(owner_id),
                "recipient_type": NotificationActorType.HR_USER.value,
                "sender_id": current_admin.id,
                "sender_type": NotificationActorType.ADMIN.value,
                "action_type": notif_action,
                "title": notif_title,
                "message": notif_msg,
                "type": notif_type,
                "entity_ref": {"type": "company", "id": company_id},
                "payload": {"status": new_status, "reason": action.rejection_reason},
                "status": NotificationReadStatus.UNREAD.value,
                "created_at": datetime.now(timezone.utc)
            })

        return {"status": "success", "message": "Đã xử lý trạng thái công ty"}

    @staticmethod
    async def admin_update_company(company_id: str, update_data: dict, current_admin):
        allowed_fields = ["name", "tax_code", "industry", "size", "website", "address", "license_file_url", "status"]
        clean_data = {k: v for k, v in update_data.items() if k in allowed_fields}

        if not clean_data:
            return {"status": "success"}

        existing_company = await CompanyRepository.get_by_id(company_id)
        if not existing_company:
            raise HTTPException(status_code=404, detail="Không tìm thấy công ty")

        await CompanyRepository.update(company_id, clean_data)

        before_state = {k: v for k, v in existing_company.items() if k != "_id"}
        after_state = {**before_state, **clean_data}

        await log_action(
            actor_id=current_admin.id,
            actor_role=current_admin.role,
            action=AuditAction.COMPANY_UPDATED if hasattr(AuditAction, 'COMPANY_UPDATED') else "company_updated",
            target_type="company",
            target_id=company_id,
            note="Admin cập nhật thông tin công ty",
            before_state=before_state,
            after_state=after_state
        )

        return {"status": "success", "message": "Cập nhật thành công"}

    # ==========================================
    # AUDIT LOGS
    # ==========================================
    @staticmethod
    async def get_audit_logs(page: int, page_size: int, action: str = None, actor_id: str = None, start_date=None, end_date=None):
        query = {}
        if action:
            query["action"] = action
        if actor_id:
            query["actor_id"] = actor_id
            
        if start_date or end_date:
            date_query = {}
            if start_date:
                date_query["$gte"] = start_date
            if end_date:
                date_query["$lte"] = end_date
            query["created_at"] = date_query
            
        logs, total_items = await AuditRepository.get_paginated_logs(query, page, page_size)
        
        result = []
        for lg in logs:
            lg["id"] = lg.get("id") or str(lg.pop("_id", ""))
            result.append(lg)
            
        total_pages = math.ceil(total_items / page_size) if total_items > 0 else 1
            
        return {
            "status": "success",
            "data": {
                "items": result,
                "pagination": {
                    "total_items": total_items,
                    "total_pages": total_pages,
                    "current_page": page,
                    "page_size": page_size
                }
            }
        }

    # ==========================================
    # SUBSCRIPTION PLANS
    # ==========================================
    @staticmethod
    async def create_subscription_plan(payload, current_admin):
        existing_plan = await SubscriptionPlanRepository.find_one({"plan_code": payload.plan_code})
        if existing_plan:
            raise HTTPException(status_code=400, detail=f"Mã định danh '{payload.plan_code}' đã tồn tại.")
            
        record = payload.model_dump()
        record["created_at"] = datetime.now(timezone.utc)
        record["updated_at"] = datetime.now(timezone.utc)
        
        _id = await SubscriptionPlanRepository.create(record)
        
        await log_action(
            actor_id=current_admin.id,
            actor_role=current_admin.role,
            action=AuditAction.PLAN_CREATED,
            target_type="subscription_plan",
            target_id=str(_id),
            note=f"Admin tạo gói cước mới: {payload.name}"
        )
        return {"status": "success", "message": "Tạo gói cước thành công", "id": str(_id)}

    @staticmethod
    async def update_subscription_plan(plan_id: str, payload, current_admin):
        plan = await SubscriptionPlanRepository.get_by_id(plan_id)
        if not plan:
            raise HTTPException(status_code=404, detail="Không tìm thấy gói cước")
            
        update_data = payload.model_dump(exclude_unset=True)
        if not update_data:
            return {"status": "success", "message": "Không có dữ liệu mới để cập nhật"}
            
        update_data["updated_at"] = datetime.now(timezone.utc)
        await SubscriptionPlanRepository.update(plan_id, update_data)
        
        before_state = {k: v for k, v in plan.items() if k != "_id"}
        after_state = {**before_state, **update_data}
        
        await log_action(
            actor_id=current_admin.id,
            actor_role=current_admin.role,
            action=AuditAction.PLAN_UPDATED,
            target_type="subscription_plan",
            target_id=plan_id,
            note=f"Admin cập nhật thông tin gói cước",
            before_state=before_state,
            after_state=after_state
        )
        return {"status": "success", "message": "Cập nhật gói cước thành công"}

    @staticmethod
    async def toggle_subscription_plan_status(plan_id: str, payload, current_admin):
        plan = await SubscriptionPlanRepository.get_by_id(plan_id)
        if not plan:
            raise HTTPException(status_code=404, detail="Không tìm thấy gói cước")
            
        before_status = plan.get("is_active", True)
        if before_status == payload.is_active:
            return {"status": "success", "message": "Trạng thái không thay đổi"}
            
        await SubscriptionPlanRepository.update(plan_id, {"is_active": payload.is_active, "updated_at": datetime.now(timezone.utc)})
        
        action_msg = "Mở bán (Hiện)" if payload.is_active else "Ngừng bán (Ẩn)"
        
        await log_action(
            actor_id=current_admin.id,
            actor_role=current_admin.role,
            action=AuditAction.PLAN_STATUS_TOGGLED,
            target_type="subscription_plan",
            target_id=plan_id,
            note=f"Admin {action_msg} gói cước",
            before_state={"is_active": before_status},
            after_state={"is_active": payload.is_active}
        )
        return {"status": "success", "message": f"Đã {action_msg} gói cước thành công"}

    @staticmethod
    async def grant_subscription_plan(payload, current_admin):
        plan = await SubscriptionPlanRepository.find_one({"plan_code": payload.plan_code})
        if not plan:
            raise HTTPException(status_code=404, detail="Không tìm thấy gói cước")

        user = await UserRepository.get_by_email(payload.email)
        if not user:
            raise HTTPException(status_code=404, detail="Không tìm thấy tài khoản với email này")

        role = user.get("role")
        target_audience = plan.get("target_audience")
        if target_audience == "hr":
            if role not in [UserRole.HR_OWNER.value, UserRole.HR_MEMBER.value] or not user.get("company_id"):
                raise HTTPException(status_code=400, detail="Gói Doanh nghiệp chỉ cấp được cho tài khoản HR có công ty")
            owner_type, target_id, target_type = OWNER_COMPANY, user.get("company_id"), "company"
        else:
            if role != UserRole.APPLICANT.value:
                raise HTTPException(status_code=400, detail="Gói Ứng viên chỉ cấp được cho tài khoản Ứng viên")
            owner_type, target_id, target_type = OWNER_APPLICANT, user.get("id"), "user"

        await SubscriptionService.admin_grant_plan(plan, owner_type, target_id, actor_id=current_admin.id,
                                                   cycle_days_override=payload.days)

        await log_action(
            actor_id=current_admin.id,
            actor_role=current_admin.role,
            action=AuditAction.PLAN_GRANTED,
            target_type=target_type,
            target_id=target_id,
            note=payload.note or f"Admin cấp gói {payload.plan_code} cho {payload.email}",
            after_state={"plan_code": payload.plan_code, "days": payload.days}
        )
        return {"status": "success", "message": f"Đã cấp gói {plan.get('name')} cho {payload.email}"}

    # ==========================================
    # SYSTEM SETTINGS & MASTER DATA
    # ==========================================
    @staticmethod
    async def list_orders(status: Optional[str], page: int, page_size: int):
        from app.database.config import Collections, get_db
        from app.services.application_workflow import VN_TZ
        from app.services.refunds import quote
        from app.services.domain.subscription_service import (ORDER_EXPIRED, ORDER_PAID, ORDER_PENDING, ORDER_REFUNDED, OWNER_COMPANY,
                                                              SubscriptionService)
        orders, now = get_db()[Collections.ORDERS], datetime.now(timezone.utc)
        query: dict = {}
        if status == ORDER_EXPIRED:  # a pending order past its time; it is stored as pending
            query = {"$or": [{"status": ORDER_EXPIRED}, {"status": ORDER_PENDING, "expires_at": {"$lte": now}}]}
        elif status == ORDER_PENDING:
            query = {"status": ORDER_PENDING, "expires_at": {"$gt": now}}
        elif status == "refund_requested":
            query = {"refund_request.status": "pending"}
        elif status:
            query = {"status": status}
        total = await orders.count_documents(query)
        rows = await orders.find(query).sort("created_at", -1).skip((page - 1) * page_size).limit(page_size).to_list(page_size)

        def ids(kind):
            return [ObjectId(o["owner_id"]) for o in rows
                    if (o.get("owner_type") == OWNER_COMPANY) == (kind == "company") and ObjectId.is_valid(o.get("owner_id") or "")]
        companies = {c["id"]: c.get("name") for c in await CompanyRepository.find_many(
            {"_id": {"$in": ids("company")}}, projection={"name": 1}, limit=0, include_deleted=True)} if ids("company") else {}
        users = {u["id"]: u.get("full_name") or u.get("email") for u in await UserRepository.find_many(
            {"_id": {"$in": ids("user")}}, projection={"full_name": 1, "email": 1}, limit=0, include_deleted=True)} if ids("user") else {}

        month = now.astimezone(VN_TZ).replace(day=1, hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)

        async def received(extra):
            sums = await orders.aggregate([
                {"$match": {"status": {"$in": [ORDER_PAID, ORDER_REFUNDED]}, **extra}},
                {"$project": {"received": {"$subtract": [
                    {"$add": [{"$ifNull": ["$paid_amount", "$amount"]}, {"$ifNull": ["$extra_amount", 0]}]}, {"$ifNull": ["$refunded_amount", 0]}]},
                    "paid": {"$cond": [{"$eq": ["$status", ORDER_PAID]}, 1, 0]}}},
                {"$group": {"_id": None, "amount": {"$sum": "$received"}, "count": {"$sum": "$paid"}}},
            ]).to_list(1)
            return {"amount": sums[0]["amount"], "count": sums[0]["count"]} if sums else {"amount": 0, "count": 0}
        return {"status": "success", "total": total, "page": page, "page_size": page_size,
                "summary": {"all_time": await received({}), "this_month": await received({"paid_at": {"$gte": month}}),
                            "needs_check": await orders.count_documents({"$or": [{"payment_issue": {"$nin": [None, ""]}},
                                                                                 {"refund_request.status": "pending"}]})},
                "data": [{**SubscriptionService.present_order(o), "refundable": await quote(o) if o.get("paid_amount") else None,
                          "owner_type": o.get("owner_type"),
                          "owner_name": companies.get(o.get("owner_id")) or users.get(o.get("owner_id"))} for o in rows]}

    @staticmethod
    async def get_system_settings():
        doc = await SystemSettingsRepository.find_one({"setting_type": "global_config"})
        if doc:
            doc["id"] = str(doc.get("id"))
            return {"status": "success", "data": doc}
        return {"status": "success", "data": {}}

    @staticmethod
    async def update_system_settings(payload, current_admin):
        update_data = payload.model_dump(exclude_unset=True)
        if not update_data:
            return {"status": "success", "message": "Không có dữ liệu cập nhật"}
            
        await SystemSettingsRepository.update_custom(
            {"setting_type": "global_config"},
            {"$set": update_data},
            upsert=True
        )
        
        if db_instance.redis:
            await db_instance.redis.delete("system_settings")
            
        await refresh_system_settings()
        await config_sync.bump(config_sync.SETTINGS)  # other workers reload too
        
        await log_action(
            actor_id=current_admin.id,
            actor_role=current_admin.role,
            action=AuditAction.SYSTEM_SETTINGS_UPDATED,
            target_type="system_settings",
            target_id="global_config",
            note="Admin cập nhật cấu hình động (Trọng số / Giá Credit)"
        )
        return {"status": "success", "message": "Cập nhật cấu hình hệ thống thành công. Cache đã làm mới."}

    @staticmethod
    async def create_skill(payload, current_admin):
        record = payload.model_dump()
        _id = await SkillRepository.create(record)
        await initialize_skill_map()
        await config_sync.bump(config_sync.SKILLS)
        
        await log_action(
            actor_id=current_admin.id,
            actor_role=current_admin.role,
            action=AuditAction.SKILL_CREATED,
            target_type="skill",
            target_id=str(_id),
            note=f"Admin thêm Kỹ năng mới: {payload.canonical_name}"
        )
        return {"status": "success", "message": "Tạo kỹ năng thành công", "id": str(_id)}

    @staticmethod
    async def update_skill(skill_id: str, payload, current_admin):
        existing = await SkillRepository.get_by_id(skill_id)
        if not existing:
            raise HTTPException(status_code=404, detail="Không tìm thấy kỹ năng")
            
        update_data = payload.model_dump(exclude_unset=True)
        if not update_data:
            return {"status": "success", "message": "Không có dữ liệu cập nhật"}
            
        await SkillRepository.update(skill_id, update_data)
        await initialize_skill_map()
        await config_sync.bump(config_sync.SKILLS)
        
        await log_action(
            actor_id=current_admin.id,
            actor_role=current_admin.role,
            action=AuditAction.SKILL_UPDATED,
            target_type="skill",
            target_id=skill_id,
            note=f"Admin cập nhật Kỹ năng"
        )
        return {"status": "success", "message": "Cập nhật kỹ năng thành công"}

    @staticmethod
    async def delete_skill(skill_id: str, current_admin):
        deleted = await SkillRepository.delete(skill_id, hard_delete=True)
        if deleted == 0:
            raise HTTPException(status_code=404, detail="Không tìm thấy kỹ năng")
            
        await initialize_skill_map()
        await config_sync.bump(config_sync.SKILLS)
        
        await log_action(
            actor_id=current_admin.id,
            actor_role=current_admin.role,
            action=AuditAction.SKILL_DELETED,
            target_type="skill",
            target_id=skill_id,
            note=f"Admin xóa cứng Kỹ năng"
        )
        return {"status": "success", "message": "Đã xóa kỹ năng"}

    @staticmethod
    async def create_location(payload, current_admin):
        record = payload.model_dump()
        _id = await AdministrativeUnitRepository.create(record)
        
        await log_action(
            actor_id=current_admin.id,
            actor_role=current_admin.role,
            action=AuditAction.LOCATION_CREATED,
            target_type="administrative_unit",
            target_id=str(_id),
            note=f"Admin thêm Địa điểm mới: {payload.name}"
        )
        return {"status": "success", "message": "Thêm địa điểm thành công", "id": str(_id)}

    @staticmethod
    async def update_location(location_id: str, payload, current_admin):
        existing = await AdministrativeUnitRepository.get_by_id(location_id)
        if not existing:
            raise HTTPException(status_code=404, detail="Không tìm thấy địa điểm")
            
        update_data = payload.model_dump(exclude_unset=True)
        if not update_data:
            return {"status": "success", "message": "Không có dữ liệu cập nhật"}
            
        await AdministrativeUnitRepository.update(location_id, update_data)
        
        await log_action(
            actor_id=current_admin.id,
            actor_role=current_admin.role,
            action=AuditAction.LOCATION_UPDATED,
            target_type="administrative_unit",
            target_id=location_id,
            note=f"Admin cập nhật Địa điểm"
        )
        return {"status": "success", "message": "Cập nhật địa điểm thành công"}

    @staticmethod
    async def delete_location(location_id: str, current_admin):
        deleted = await AdministrativeUnitRepository.delete(location_id, hard_delete=True)
        if deleted == 0:
            raise HTTPException(status_code=404, detail="Không tìm thấy địa điểm")
            
        await log_action(
            actor_id=current_admin.id,
            actor_role=current_admin.role,
            action=AuditAction.LOCATION_DELETED,
            target_type="administrative_unit",
            target_id=location_id,
            note=f"Admin xóa cứng Địa điểm"
        )
        return {"status": "success", "message": "Đã xóa địa điểm"}

    # ==========================================
    # MODERATION & REPORTS
    # ==========================================
    @staticmethod
    async def get_reports(status: str = None, target_type: str = None):
        query = {}
        if status:
            query["status"] = status
        if target_type:
            query["target_type"] = target_type
            
        reports = await ReportRepository.find_many(query, sort=[("created_at", -1)], limit=200)
        # P3: the title of what was reported, for the Admin screen.
        def ids(kind):
            return [ObjectId(r["target_id"]) for r in reports
                    if r.get("target_type") == kind and ObjectId.is_valid(r.get("target_id") or "")]
        jobs = {j["id"]: j for j in await JobRepository.find_many(
            {"_id": {"$in": ids("job")}}, projection={"title": 1, "status": 1, "is_suspended": 1, "company_id": 1},
            limit=0, include_deleted=True)} if ids("job") else {}
        companies = {c["id"]: c for c in await CompanyRepository.find_many(
            {"_id": {"$in": ids("company")}}, projection={"name": 1, "status": 1}, limit=0, include_deleted=True)} if ids("company") else {}
        reviews = {}
        if ids("review"):
            from app.repositories.user_interactions_repository import CompanyReviewRepository
            reviews = {v["id"]: v for v in await CompanyReviewRepository.find_many(
                {"_id": {"$in": ids("review")}}, projection={"company_id": 1, "rating": 1, "comment": 1, "deleted_at": 1},
                limit=0, include_deleted=True)}
            review_companies = {c["id"]: c.get("name") for c in await CompanyRepository.find_many(
                {"_id": {"$in": [ObjectId(v["company_id"]) for v in reviews.values() if ObjectId.is_valid(v.get("company_id") or "")]}},
                projection={"name": 1}, limit=0, include_deleted=True)}
        for r in reports:
            if r.get("target_type") == "review":
                review = reviews.get(r.get("target_id")) or {}
                r["target_title"] = f"Đánh giá {review.get('rating')}★ về {review_companies.get(review.get('company_id'), '?')}" if review else None
                r["target_company_id"] = review.get("company_id")
                r["target_comment"] = review.get("comment")
                r["target_suspended"] = bool(review.get("deleted_at"))
                continue
            target = (jobs if r.get("target_type") == "job" else companies).get(r.get("target_id")) or {}
            r["target_title"] = target.get("title") or target.get("name")
            r["target_status"] = target.get("status")
            r["target_suspended"] = bool(target.get("is_suspended"))
        return {"status": "success", "data": reports}

    @staticmethod
    async def resolve_report(report_id: str, payload, action: str, current_admin):
        report = await ReportRepository.get_by_id(report_id)
        if not report:
            raise HTTPException(status_code=404, detail="Không tìm thấy báo cáo")
        if action not in ("resolve", "reject"):
            raise HTTPException(status_code=400, detail="Hành động không hợp lệ")
        if report.get("status") != ReportStatus.PENDING.value:
            raise HTTPException(status_code=409, detail="Báo cáo này đã được xử lý")
            
        new_status = ReportStatus.RESOLVED.value if action == "resolve" else ReportStatus.REJECTED.value
        audit_action = AuditAction.REPORT_RESOLVED if action == "resolve" else AuditAction.REPORT_REJECTED
        
        update_data = {
            "status": new_status,
            "admin_notes": payload.admin_notes,
            "action_taken": payload.action_taken,
            "resolved_by_admin_id": current_admin.id,
            "resolved_at": datetime.now(timezone.utc)
        }
        
        await ReportRepository.update(report_id, update_data)
        await notify([report.get("reporter_user_id")], "Báo cáo của bạn đã được xử lý",
                     "Chúng tôi đã xem xét và có biện pháp với nội dung bạn báo cáo." if action == "resolve"
                     else "Chúng tôi đã xem xét và chưa thấy vi phạm trong nội dung bạn báo cáo.", "/support#my-requests",
                     sender=NotificationActorType.ADMIN.value, entity={"type": "report", "id": report_id})
        
        await log_action(
            actor_id=current_admin.id,
            actor_role=current_admin.role,
            action=audit_action,
            target_type="report",
            target_id=report_id,
            note=f"Admin xử lý báo cáo ({new_status}): {payload.action_taken or payload.admin_notes}"
        )
        return {"status": "success", "message": f"Đã xử lý báo cáo thành {new_status}"}

    @staticmethod
    async def suspend_job(job_id: str, reason: str, current_admin):
        job = await JobRepository.get_by_id(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Không tìm thấy việc làm")
            
        await JobRepository.update(job_id, {"status": JobStatus.DRAFT.value if job.get("status") == JobStatus.DRAFT.value else JobStatus.CLOSED.value,
                                            "is_suspended": True, "suspend_reason": reason,
                                            "closed_at": datetime.now(timezone.utc)})
        await notify(await job_hr_ids(job), "Tin tuyển dụng bị khóa",
                     f"Tin '{job.get('title')}' bị quản trị viên khóa. Lý do: {reason}", f"/hr/jobs/{job_id}", kind="error",
                     sender=NotificationActorType.ADMIN.value, entity={"type": "job", "id": job_id})
        
        await log_action(
            actor_id=current_admin.id,
            actor_role=current_admin.role,
            action=AuditAction.JOB_SUSPENDED,
            target_type="job",
            target_id=job_id,
            note=f"Admin KHÓA việc làm vi phạm. Lý do: {reason}"
        )
        return {"status": "success", "message": "Đã khóa chiến dịch tuyển dụng vi phạm"}

    @staticmethod
    async def unlock_job(job_id: str, current_admin):
        job = await JobRepository.get_by_id(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Không tìm thấy việc làm")
            
        await JobRepository.update(job_id, {"is_suspended": False, "suspend_reason": None})
        await notify(await job_hr_ids(job), "Tin tuyển dụng đã được mở khóa",
                     f"Tin '{job.get('title')}' đã được mở khóa. Bạn có thể bấm Mở lại tin.", f"/hr/jobs/{job_id}", kind="success",
                     sender=NotificationActorType.ADMIN.value, entity={"type": "job", "id": job_id})
        
        await log_action(
            actor_id=current_admin.id,
            actor_role=current_admin.role,
            action=AuditAction.JOB_SUSPENDED,
            target_type="job",
            target_id=job_id,
            note="Admin MỞ KHÓA chiến dịch tuyển dụng."
        )
        return {"status": "success", "message": "Đã mở khóa chiến dịch tuyển dụng"}

    # ==========================================
    # SUPPORT TICKETS
    # ==========================================
    @staticmethod
    async def get_support_tickets(status: str = None, category: str = None):
        query = {}
        if status:
            query["status"] = status
        if category:
            query["category"] = category
            
        tickets = await SupportTicketRepository.find_many(query, sort=[("created_at", -1)], limit=200)
        return {"status": "success", "data": tickets}

    @staticmethod
    async def resolve_support_ticket(ticket_id: str, payload, background_tasks: BackgroundTasks, current_admin):
        ticket = await SupportTicketRepository.get_by_id(ticket_id)
        if not ticket:
            raise HTTPException(status_code=404, detail="Không tìm thấy Ticket")
            
        update_data = {
            "status": payload.status.value,
            "admin_notes": payload.admin_notes,
            "updated_at": datetime.now(timezone.utc)
        }
        
        if payload.status in [TicketStatus.RESOLVED, TicketStatus.CLOSED]:
            update_data["resolved_by_admin_id"] = current_admin.id
            update_data["resolved_at"] = datetime.now(timezone.utc)
            
        if payload.reply_message:
            update_data["reply_message"] = payload.reply_message
            update_data["last_replied_at"] = datetime.now(timezone.utc)
            
        await SupportTicketRepository.update(ticket_id, update_data)
        if ticket.get("user_id") and (payload.reply_message or payload.status.value != ticket.get("status")):
            await notify([ticket["user_id"]],
                         "Yêu cầu hỗ trợ có phản hồi" if payload.reply_message else "Yêu cầu hỗ trợ đã cập nhật",
                         f"{ticket.get('ticket_number') or ''} {ticket.get('subject') or ''}".strip(), "/support#my-requests",
                         sender=NotificationActorType.ADMIN.value, entity={"type": "support_ticket", "id": ticket_id})
        
        if payload.reply_message and ticket.get("email"):
            ticket_num = ticket.get("ticket_number", ticket_id)
            send_ticket_reply_email(
                background_tasks=background_tasks,
                to=ticket.get("email"),
                name=ticket.get("full_name", "Khách hàng"),
                ticket_subject=ticket.get("subject", "Không có tiêu đề"),
                ticket_id=ticket_num,
                reply_message=payload.reply_message,
                lang=await language_of(ticket.get("user_id"))
            )
        
        await log_action(
            actor_id=current_admin.id,
            actor_role=current_admin.role,
            action=AuditAction.TICKET_STATUS_UPDATED,
            target_type="support_ticket",
            target_id=ticket_id,
            note=f"Admin cập nhật trạng thái Ticket thành {payload.status.value}"
        )
        
        if payload.reply_message:
            await log_action(
                actor_id=current_admin.id,
                actor_role=current_admin.role,
                action=AuditAction.TICKET_REPLY_SENT,
                target_type="support_ticket",
                target_id=ticket_id,
                note=f"Admin đã gửi email phản hồi cho người dùng"
            )

        return {"status": "success", "message": f"Đã cập nhật Ticket thành {payload.status.value}"}

    # ==========================================
    # BLOG & CONTENT
    # ==========================================
    @staticmethod
    def _generate_slug(text: str) -> str:
        unaccented = unidecode.unidecode(text).lower()
        slug = re.sub(r'[^a-z0-9\s-]', '', unaccented)
        slug = re.sub(r'[\s-]+', '-', slug).strip('-')
        return slug

    @staticmethod
    def _calculate_reading_time(html_content: str) -> int:
        clean_text = re.sub(r'<[^>]+>', ' ', html_content)
        words = len(clean_text.split())
        minutes = math.ceil(words / 200)
        return max(1, minutes)

    BLOG_IMAGE_TYPES = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}
    BLOG_IMAGE_MAX_SIZE = 5 * 1024 * 1024

    @staticmethod
    async def upload_blog_image(file):
        # Không nhận SVG vì có thể chứa script
        if file.content_type not in AdminService.BLOG_IMAGE_TYPES:
            raise HTTPException(status_code=400, detail="Chỉ chấp nhận ảnh JPG, PNG, WEBP hoặc GIF")

        content = await file.read()
        if len(content) > AdminService.BLOG_IMAGE_MAX_SIZE:
            raise HTTPException(status_code=400, detail="Ảnh vượt quá giới hạn 5MB")

        try:
            file_url = await upload_file_to_cloudinary(content, file.filename or "blog_image", target_folder="blog_images")
        except Exception:
            raise HTTPException(status_code=500, detail="Không thể tải ảnh lên lúc này")
        return {"status": "success", "url": file_url}

    @staticmethod
    async def list_blog_posts():
        # Trả cả bài nháp, bỏ nội dung HTML để danh sách nhẹ
        blogs = await BlogRepository.find_many({}, projection={"content_html": 0}, sort=[("created_at", -1)], limit=500)
        return {"status": "success", "data": blogs}

    @staticmethod
    async def get_blog_post(blog_id: str):
        blog = await BlogRepository.get_by_id(blog_id)
        if not blog:
            raise HTTPException(status_code=404, detail="Không tìm thấy bài viết")
        return {"status": "success", "data": blog}

    @staticmethod
    async def create_blog_post(payload, current_admin):
        base_slug = AdminService._generate_slug(payload.title)
        slug = base_slug
        counter = 1
        
        while await BlogRepository.find_one({"slug": slug}):
            slug = f"{base_slug}-{counter}"
            counter += 1
            
        record = payload.model_dump()
        record["content_html"] = sanitize_rich_html(record["content_html"])
        reading_time = AdminService._calculate_reading_time(record["content_html"])

        record.update({
            "slug": slug,
            "reading_time_minutes": reading_time,
            "view_count": 0,
            "created_by_admin_id": current_admin.id,
            "created_at": datetime.now(timezone.utc),
            "updated_at": datetime.now(timezone.utc)
        })
        
        _id = await BlogRepository.create(record)
        
        await log_action(
            actor_id=current_admin.id,
            actor_role=current_admin.role,
            action=AuditAction.BLOG_CREATED,
            target_type="blog_post",
            target_id=str(_id),
            note=f"Admin đăng bài viết: {payload.title}"
        )
        return {"status": "success", "message": "Đăng bài viết thành công", "id": str(_id)}

    @staticmethod
    async def update_blog_post(blog_id: str, payload, current_admin):
        existing = await BlogRepository.get_by_id(blog_id)
        if not existing:
            raise HTTPException(status_code=404, detail="Không tìm thấy bài viết")
            
        update_data = payload.model_dump(exclude_unset=True)
        if not update_data:
            return {"status": "success", "message": "Không có dữ liệu cập nhật"}
            
        # Giữ nguyên slug khi đổi tiêu đề để không làm hỏng các link đã chia sẻ
        if "content_html" in update_data:
            update_data["content_html"] = sanitize_rich_html(update_data["content_html"])
            update_data["reading_time_minutes"] = AdminService._calculate_reading_time(update_data["content_html"])
            
        update_data["updated_at"] = datetime.now(timezone.utc)
        await BlogRepository.update(blog_id, update_data)
        
        await log_action(
            actor_id=current_admin.id,
            actor_role=current_admin.role,
            action=AuditAction.BLOG_UPDATED,
            target_type="blog_post",
            target_id=blog_id,
            note="Admin cập nhật bài viết"
        )
        return {"status": "success", "message": "Cập nhật bài viết thành công"}

    @staticmethod
    async def delete_blog_post(blog_id: str, current_admin):
        deleted = await BlogRepository.delete(blog_id, hard_delete=True)
        if deleted == 0:
            raise HTTPException(status_code=404, detail="Không tìm thấy bài viết")
            
        await log_action(
            actor_id=current_admin.id,
            actor_role=current_admin.role,
            action=AuditAction.BLOG_DELETED,
            target_type="blog_post",
            target_id=blog_id,
            note="Admin xóa bài viết"
        )
        return {"status": "success", "message": "Đã xóa bài viết"}