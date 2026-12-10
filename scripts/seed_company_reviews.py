"""
Sample company reviews written by real demo candidates (P3, requested 06/12).

The demo DB had made-up ratings on every company (avg_rating 4.x, review_count N) and no review.
This script:
  1. adds 15 reviews to the 5 companies whose job received applications from applicant accounts,
     3 per company, each by a candidate whose application there really reached the interview or
     a result (checked with the same rule as the API: app/services/company_review_service.py).
     One eligible candidate per company is left without a review, to try the review form;
  2. recomputes avg_rating / review_count of EVERY company from the visible reviews, so the
     other companies show "not rated yet" (0 / 0).
It is idempotent (one review per candidate and company; an existing one is left as it is) and
writes nothing unless --apply is given. Only companies.avg_rating / review_count and the
company_reviews collection are touched (saves, followers, views: scripts/recount_public_counters.py).

Usage (from Verisem-Backend/):
  venv\\Scripts\\python.exe -B scripts\\seed_company_reviews.py            # dry run
  venv\\Scripts\\python.exe -B scripts\\seed_company_reviews.py --apply
Take a backup (scripts/backup_collections.py) before --apply.
"""
import argparse
import asyncio
import os
import sys
from datetime import datetime, timezone

from bson import ObjectId

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # Verisem-Backend/
sys.path.insert(0, BASE_DIR)

# (applicant_user_id, rating, comment, created_at); the job / company come from the application.
REVIEWS = [
    # Techcombank - Senior Data Analyst & BI Specialist
    ("6ad888569c14d537c74aa9bb", 5, "Quy trình 3 vòng rõ ràng: sàng lọc, bài test SQL/Power BI, phỏng vấn với trưởng nhóm. "
     "Mỗi vòng đều có email hẹn lịch và kết quả trong khoảng 2-3 ngày. Thư mời nhận việc ghi đủ lương, thưởng và phúc lợi.",
     datetime(2026, 12, 3, 9, 15, tzinfo=timezone.utc)),
    ("6ad888569c14d537c74aa9bc", 4, "Bài test thực tế, sát với công việc. Người phỏng vấn hỏi kỹ về dự án cũ và cách xây dashboard. "
     "Chỉ tiếc là phải chờ gần một tuần mới nhận được đề nghị.",
     datetime(2026, 12, 1, 14, 40, tzinfo=timezone.utc)),
    ("6ad888569c14d537c74aa9bd", 4, "HR liên hệ nhanh, lịch phỏng vấn được xác nhận qua email kèm link họp. "
     "Buổi phỏng vấn chuyên môn khá căng nhưng công bằng. Đang chờ kết quả vòng tiếp theo.",
     datetime(2026, 11, 28, 3, 20, tzinfo=timezone.utc)),
    # VNPAY - Mobile Application Engineer (Flutter)
    ("6ad888569c14d537c74aa9b1", 5, "Phỏng vấn tập trung vào Flutter, state management và clean architecture, có phần live coding ngắn. "
     "Người phỏng vấn thân thiện, giải thích rõ về sản phẩm và đội ngũ. Nhận kết quả đúng hẹn.",
     datetime(2026, 12, 4, 8, 0, tzinfo=timezone.utc)),
    ("6ad888569c14d537c74aa9b2", 4, "Quy trình chuyên nghiệp, có buổi trao đổi riêng về lộ trình phát triển. "
     "Lịch phỏng vấn bị dời một lần nhưng HR báo trước và xin lỗi.",
     datetime(2026, 12, 2, 10, 30, tzinfo=timezone.utc)),
    ("6ad888569c14d537c74aa9b3", 3, "Câu hỏi kỹ thuật hay, nhưng khá lâu mới có phản hồi sau vòng đầu, phải chủ động hỏi lại HR.",
     datetime(2026, 11, 29, 7, 45, tzinfo=timezone.utc)),
    # Viettel Solutions - Senior DevOps & Cloud Infrastructure Engineer
    ("6ad888569c14d537c74aa9a7", 4, "Các vòng phỏng vấn đi sâu vào AWS, Kubernetes và CI/CD, hội đồng có cả kỹ sư và quản lý. "
     "Thủ tục giấy tờ sau khi nhận việc hơi nhiều nhưng được hướng dẫn đầy đủ.",
     datetime(2026, 12, 3, 2, 10, tzinfo=timezone.utc)),
    ("6ad888569c14d537c74aa9a8", 4, "Trao đổi cởi mở về mức lương và chế độ. Bài tập thiết kế hạ tầng sát thực tế.",
     datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)),
    ("6ad888569c14d537c74aa9a9", 3, "Phỏng vấn ổn, nhưng thông tin về vị trí trong buổi đầu còn chung chung, "
     "chưa rõ dự án cụ thể sẽ tham gia.",
     datetime(2026, 11, 30, 4, 25, tzinfo=timezone.utc)),
    # VNG - Backend Python / AI Engineer
    ("6ad888569c14d537c74aa99d", 5, "Trải nghiệm tốt nhất trong các công ty mình ứng tuyển: lịch hẹn rõ ràng, "
     "câu hỏi về FastAPI, hệ thống và mô hình AI đều có trao đổi hai chiều, kết quả báo trong 2 ngày.",
     datetime(2026, 12, 4, 13, 5, tzinfo=timezone.utc)),
    ("6ad888569c14d537c74aa99e", 5, "Người phỏng vấn tôn trọng thời gian ứng viên, buổi nào cũng đúng giờ. "
     "Đề nghị có ghi rõ thời hạn phản hồi.",
     datetime(2026, 12, 2, 6, 50, tzinfo=timezone.utc)),
    ("6ad888569c14d537c74aa99f", 4, "Bài test về xử lý dữ liệu vector khá khó nhưng thú vị. HR hỗ trợ đổi giờ khi mình bận.",
     datetime(2026, 11, 29, 11, 35, tzinfo=timezone.utc)),
    # FPT Software - Senior Fullstack Engineer
    ("6ad888569c14d537c74aa993", 4, "Quy trình chuẩn: test online, phỏng vấn kỹ thuật ReactJS/NodeJS, phỏng vấn tiếng Anh với khách hàng. "
     "Mất khoảng 3 tuần từ lúc nộp đến khi nhận việc.",
     datetime(2026, 12, 3, 4, 0, tzinfo=timezone.utc)),
    ("6ad888569c14d537c74aa994", 3, "Nhiều vòng nên hơi dài, có vòng lặp lại câu hỏi của vòng trước. "
     "Bù lại thông tin về dự án và chế độ được giải thích rõ.",
     datetime(2026, 12, 1, 15, 20, tzinfo=timezone.utc)),
    ("6ad888569c14d537c74aa995", 4, "HR nhiệt tình, gửi trước tài liệu giới thiệu team. Buổi phỏng vấn kỹ thuật thực tế, không đánh đố.",
     datetime(2026, 11, 30, 8, 10, tzinfo=timezone.utc)),
]


async def seed(db, apply: bool = False) -> dict:
    from app.services.company_review_service import _qualifies

    report = {"to_add": 0, "already": 0, "not_eligible": [], "companies": 0, "companies_changed": 0, "rated": {}}
    for uid, rating, comment, created_at in REVIEWS:
        apps = await db.applications.find({"applicant_user_id": uid, "deleted_at": None},
                                          {"company_id": 1, "status": 1, "status_history.to_status": 1}).to_list(None)
        eligible = [a for a in apps if _qualifies(a)]
        if not eligible:
            report["not_eligible"].append(uid)
            continue
        company_id = eligible[0]["company_id"]
        if await db.company_reviews.find_one({"company_id": company_id, "applicant_user_id": uid}):
            report["already"] += 1
            continue
        report["to_add"] += 1
        if apply:
            await db.company_reviews.insert_one({
                "company_id": company_id, "applicant_user_id": uid, "rating": rating, "comment": comment,
                "reply": None, "created_at": created_at, "updated_at": created_at, "deleted_at": None})

    ratings: dict = {}
    for r in await db.company_reviews.find({"deleted_at": None}, {"company_id": 1, "rating": 1}).to_list(None):
        ratings.setdefault(r["company_id"], []).append(r["rating"])
    if not apply:  # count the reviews that would be added
        for uid, rating, *_ in REVIEWS:
            if uid in report["not_eligible"]:
                continue
            app = await db.applications.find_one({"applicant_user_id": uid, "deleted_at": None}, {"company_id": 1})
            if not await db.company_reviews.find_one({"company_id": app["company_id"], "applicant_user_id": uid}):
                ratings.setdefault(app["company_id"], []).append(rating)

    for comp in await db.companies.find({}, {"name": 1, "avg_rating": 1, "review_count": 1}).to_list(None):
        cid = str(comp["_id"])
        rs = ratings.get(cid, [])
        target = {"avg_rating": round(sum(rs) / len(rs), 1) if rs else 0.0, "review_count": len(rs)}
        report["companies"] += 1
        if rs:
            report["rated"][comp.get("name")] = target
        if comp.get("avg_rating") != target["avg_rating"] or comp.get("review_count") != target["review_count"]:
            report["companies_changed"] += 1
            if apply:
                await db.companies.update_one({"_id": comp["_id"]}, {"$set": target})
    return report


async def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    parser.add_argument("--apply", action="store_true", help="write (default: dry run)")
    args = parser.parse_args()

    from dotenv import load_dotenv
    from motor.motor_asyncio import AsyncIOMotorClient

    load_dotenv(os.path.join(BASE_DIR, ".env"))
    mongo = AsyncIOMotorClient(os.getenv("MONGO_URL"), tz_aware=True)
    try:
        db = mongo.get_default_database(os.getenv("MONGO_DB_NAME", "verisem"))
        report = await seed(db, apply=args.apply)
    finally:
        mongo.close()
    mode = "APPLY" if args.apply else "dry run, nothing written"
    print(f"Database: {db.name}  ({mode})")
    print(f"Reviews: {report['to_add']} {'added' if args.apply else 'to add'}, {report['already']} already there, "
          f"not eligible: {report['not_eligible'] or 'none'}")
    print(f"Companies: {report['companies_changed']} of {report['companies']} {'updated' if args.apply else 'would change'}")
    for name, value in report["rated"].items():
        print(f"  {name}: {value['avg_rating']} ({value['review_count']})")


if __name__ == "__main__":
    asyncio.run(main())
