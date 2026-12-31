from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from app.middleware.rate_limit import limiter, user_key
import os
import urllib.parse
from typing import Literal, Optional

from pydantic import BaseModel, Field

from app.services.nlp_engine import GLOBAL_SYSTEM_SETTINGS

from app.core.security import get_current_user, CurrentUser
from app.schemas.common_schema import UserRole
from app.schemas.subscription_plan_schema import TargetAudience
from app.repositories.subscription_plan_repository import SubscriptionPlanRepository
from app.repositories.quota_transaction_repository import QuotaTransactionRepository
from app.services import company_closing, plan_quotes, refunds
from app.services.domain import plan_change
from app.services.domain.subscription_service import ORDER_PAID, SubscriptionService, OWNER_COMPANY, as_aware

router = APIRouter(prefix="/api/v1/subscriptions", tags=["Billing & Subscriptions"])

@router.get("/plans")
async def get_active_plans(target: TargetAudience):
    plans = await SubscriptionPlanRepository.find_many({
        "target_audience": target.value,
        "is_active": True,
        "company_id": None,  # a plan made for one company is offered to that company only
    }, sort=[("current_price", 1)])
    for plan in plans:
        plan["plan_type"] = SubscriptionService.get_plan_type(plan)
        plan["credits_granted"] = SubscriptionService.get_plan_credits(plan)
    return {"status": "success", "data": plans}

@router.get("/my-plan")
async def get_my_plan(current_user: CurrentUser = Depends(get_current_user)):
    if current_user.role == UserRole.ADMIN.value:
        return {"status": "success", "data": {
            "entity_type": "admin",
            "entity_id": current_user.id,
            "current_plan": "Quản trị viên (Unlimited)",
            "current_plan_code": "admin_vip",
            "credits_remaining": 9999999,
            "period_start": None,
            "period_end": None
        }}

    owner_type, owner_id = SubscriptionService.resolve_owner(current_user)
    return {"status": "success", "data": await SubscriptionService.get_plan_summary(owner_type, owner_id)}

@router.get("/transactions")
async def get_transactions(current_user: CurrentUser = Depends(get_current_user)):
    owner_type, owner_id = SubscriptionService.resolve_owner(current_user)
    # Dữ liệu cũ chưa có owner_type/owner_id → đọc thêm theo company_id / user_id
    legacy_query = {"company_id": owner_id} if owner_type == OWNER_COMPANY else {"user_id": owner_id, "company_id": None}
    query = {"$or": [{"owner_type": owner_type, "owner_id": owner_id}, legacy_query]}

    transactions = await QuotaTransactionRepository.find_many(query, sort=[("created_at", -1)], limit=100)
    for tx in transactions:
        tx["id"] = tx.get("id") or str(tx.pop("_id", ""))
        tx["created_at"] = as_aware(tx.get("created_at"))
    if owner_type == OWNER_COMPANY:  # who used the company's credits
        from bson import ObjectId
        from app.repositories.user_repository import UserRepository
        ids = {tx.get("actor_id") or tx.get("user_id") for tx in transactions}
        ids = [ObjectId(i) for i in ids if ObjectId.is_valid(i or "")]
        names = {u["id"]: u.get("full_name") or u.get("email") for u in await UserRepository.find_many(
            {"_id": {"$in": ids}, "company_id": owner_id}, projection={"full_name": 1, "email": 1}, limit=0,
            include_deleted=True)} if ids else {}
        for tx in transactions:
            tx["actor_name"] = names.get(tx.get("actor_id") or tx.get("user_id"))

    return {"status": "success", "data": transactions}

async def _buyable_plan(plan_code: str, current_user: CurrentUser) -> tuple:
    """(plan, owner_type, owner_id), or the reason why this person cannot buy it."""
    # Buying a plan spends the company's money: an HR Member may see the plan but not buy one.
    if current_user.role == UserRole.HR_MEMBER.value:
        raise HTTPException(status_code=403, detail="Chỉ HR Owner mới được mua gói cước cho công ty")
    plan = await SubscriptionPlanRepository.find_one({"plan_code": plan_code, "is_active": True})
    if not plan or plan.get("company_id") and plan["company_id"] != current_user.company_id:
        raise HTTPException(status_code=404, detail="Gói cước không tồn tại hoặc đã ngừng bán")
    if plan.get("current_price", 0) <= 0:
        raise HTTPException(status_code=400, detail="Gói miễn phí đã được kích hoạt mặc định")

    owner_type, owner_id = SubscriptionService.resolve_owner(current_user)
    if SubscriptionService.owner_type_for_audience(plan.get("target_audience")) != owner_type:
        detail = "Gói cước này chỉ dành cho Doanh nghiệp" if plan.get("target_audience") == "hr" else "Gói cước này chỉ dành cho Ứng viên"
        raise HTTPException(status_code=403, detail=detail)

    if owner_type == OWNER_COMPANY and await company_closing.is_closing(owner_id):
        raise HTTPException(status_code=409, detail=company_closing.CLOSING_DETAIL)
    if plan.get("company_id"):
        await plan_quotes.assert_still_offered(plan, owner_type, owner_id)
    return plan, owner_type, owner_id


@router.get("/quote/{plan_code}")
async def get_quote(plan_code: str, current_user: CurrentUser = Depends(get_current_user)):
    """What buying this plan costs today and when it runs, before any order exists."""
    plan, owner_type, owner_id = await _buyable_plan(plan_code, current_user)
    change = plan_change.present(await plan_change.quote(plan, owner_type, owner_id))
    return {"status": "success", "data": {**change, "plan_code": plan_code, "plan_name": plan.get("name")}}


@router.post("/checkout/{plan_code}")
@limiter.limit("10/hour", key_func=user_key)
async def create_checkout_session(request: Request, response: Response, plan_code: str,
                                  expected: Optional[int] = Query(None, ge=0, description="Số phải trả mà người mua đã xem"),
                                  current_user: CurrentUser = Depends(get_current_user)):
    plan, owner_type, owner_id = await _buyable_plan(plan_code, current_user)
    change = await plan_change.quote(plan, owner_type, owner_id)
    unseen = expected is None and change["kind"] in (plan_change.UPGRADE, plan_change.SCHEDULED)
    if unseen or expected is not None and expected != change["payable"]:
        raise HTTPException(status_code=409, detail={
            "code": "PLAN_QUOTE_CHANGED", "message": "Số tiền hoặc ngày bắt đầu đã thay đổi. Hãy xem lại trước khi thanh toán.",
            "quote": jsonable_encoder({**plan_change.present(change), "plan_code": plan_code, "plan_name": plan.get("name")})})
    order = await SubscriptionService.create_order(plan, owner_type, owner_id, created_by=current_user.id, change=change)
    if order["amount"] == 0:  # the unused days cover the price: there is nothing to transfer
        success, message = await SubscriptionService.mark_order_paid(order, actor_id=current_user.id)
        if not success:
            raise HTTPException(status_code=409, detail=message)
        return {"status": "success", "data": {**SubscriptionService.present_order({**order, "status": ORDER_PAID}), "paid": True}}

    payment_config = GLOBAL_SYSTEM_SETTINGS.get("payment_config", {})
    bank_id = payment_config.get("bank_id", "MB")
    account_no = payment_config.get("account_no", "0123456789")
    account_name = payment_config.get("account_name", "CONG TY ATS")
    template = payment_config.get("template", "compact2")

    # Nội dung CK = mã đơn hàng (chỉ gồm A-Z0-9 nên không bị ngân hàng cắt ký tự)
    transfer_content = order["order_code"]
    amount = order["amount"]

    encoded_content = urllib.parse.quote(transfer_content)
    encoded_name = urllib.parse.quote(account_name)
    qr_url = f"https://img.vietqr.io/image/{bank_id}-{account_no}-{template}.png?amount={amount}&addInfo={encoded_content}&accountName={encoded_name}"

    return {
        "status": "success",
        "data": {
            "order_code": order["order_code"],
            "plan_code": plan_code,
            "plan_name": plan.get("name"),
            "paid": False,
            "price": order["price"],
            "credit": order["credit"],
            "change": plan_change.present(change),
            "amount": amount,
            "transfer_content": transfer_content,
            "bank_account": account_no,
            "bank_name": bank_id,
            "account_name": account_name,
            "qr_url": qr_url,
            "expires_at": order["expires_at"]
        }
    }

@router.get("/orders")
async def list_my_orders(current_user: CurrentUser = Depends(get_current_user)):
    owner_type, owner_id = SubscriptionService.resolve_owner(current_user)
    orders = await SubscriptionService.list_owner_orders(owner_type, owner_id)
    data = []
    for o in orders:
        row, received = SubscriptionService.present_order(o), o.get("paid_amount") or o.get("extra_amount")
        row["refundable"] = await refunds.quote({**o, "_id": o["id"]}) if received else None
        data.append(row)
    return {"status": "success", "data": data}


class BankAccount(BaseModel):
    bank: str = Field(..., min_length=2, max_length=80)
    number: str = Field(..., pattern=r"^[0-9A-Za-z]{4,30}$")
    holder: str = Field(..., min_length=2, max_length=80)


class RefundRequest(BaseModel):
    scope: Literal["extra", "plan"]
    reason: str = Field(..., min_length=5, max_length=500)
    bank: BankAccount


@router.post("/orders/{order_code}/refund-request")
@limiter.limit("10/hour", key_func=user_key)
async def request_refund(request: Request, response: Response, order_code: str, payload: RefundRequest,
                         current_user: CurrentUser = Depends(get_current_user)):
    return await refunds.request(order_code, current_user, payload.scope, payload.reason.strip(), payload.bank.model_dump())


@router.get("/quote-requests")
async def list_quote_requests(current_user: CurrentUser = Depends(get_current_user)):
    """Plans asked for and offered to this company."""
    return {"status": "success", "data": await plan_quotes.of_company(current_user)}


@router.post("/quote-requests")
@limiter.limit("5/hour", key_func=user_key)
async def create_quote_request(request: Request, response: Response, payload: plan_quotes.QuoteNeeds,
                               current_user: CurrentUser = Depends(get_current_user)):
    return await plan_quotes.ask(current_user, payload)

@router.get("/orders/{order_code}")
async def get_my_order(order_code: str, current_user: CurrentUser = Depends(get_current_user)):
    owner_type, owner_id = SubscriptionService.resolve_owner(current_user)
    order = await SubscriptionService.get_owner_order(order_code, owner_type, owner_id)
    return {"status": "success", "data": SubscriptionService.present_order(order)}

@router.post("/webhook/sepay")
@limiter.exempt
async def sepay_webhook(request: Request):
    # Fail closed: chưa cấu hình token thì từ chối toàn bộ
    sepay_token = os.getenv("SEPAY_WEBHOOK_TOKEN", "")
    auth_header = request.headers.get("Authorization", "")
    if not sepay_token or auth_header not in (f"Bearer {sepay_token}", f"Apikey {sepay_token}"):
        raise HTTPException(status_code=401, detail="Xác thực Webhook thất bại. Request không hợp lệ.")

    payload = await request.json()
    return await SubscriptionService.handle_sepay_webhook(payload)

@router.post("/dev/simulate-payment/{order_code}")
async def simulate_payment(order_code: str, current_user: CurrentUser = Depends(get_current_user)):
    # Chỉ bật ở môi trường Dev/Test để kích hoạt đơn hàng mà không cần chuyển khoản thật
    if os.getenv("ENABLE_PAYMENT_SIMULATION", "false").lower() != "true":
        raise HTTPException(status_code=404, detail="Not Found")

    owner_type, owner_id = SubscriptionService.resolve_owner(current_user)
    order = await SubscriptionService.get_owner_order(order_code, owner_type, owner_id)
    success, message = await SubscriptionService.mark_order_paid(order, actor_id=current_user.id, sepay_tx_id=f"SIMULATED_{order['order_code']}")
    if not success:
        raise HTTPException(status_code=400, detail=message)

    return {"status": "success", "message": f"[Giả lập] {message}"}
