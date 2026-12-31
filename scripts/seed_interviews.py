"""
Sample interview rounds and scorecards for the demo (requested 31/12/2026).

The demo DB has 20 applications at "interview", "offered" or "hired" in 5 companies but no interview
round, so the HR schedule is always empty. This script adds, per company:
  - hired and offered: 2 finished rounds each, every interviewer sent a scorecard;
  - first candidate at "interview" (the one who already wrote a company review): round 1 finished
    before that review, the next round ahead and confirmed by the candidate;
  - second candidate at "interview": a cancelled round with its reason, and one ahead that the
    candidate has not answered or asked to move.
FPT also gets a planned second round, two rounds ahead at the same time with the same interviewer (the overlap warning), a
candidate who did not come, and a finished round with 1 scorecard of 2.

Dates. Old rounds are counted from the day the application was sent. The others are counted in working
days (Monday to Saturday, not 01/01) from the ANCHOR, the day the demo is prepared for (default:
today): rounds before it are finished, rounds after it are ahead. Run it again with a later anchor and
the same rounds move; nothing is duplicated (fixed ids). Rounds and scorecards made in the app are kept,
except scorecards added by hand to a sample round, which are replaced.

No e-mail is sent: the script writes to the database, not through the API, and sets `reminded_for` on
every round ahead so that the hourly reminder skips it. The sample candidates have @gmail.com addresses
that may belong to real people: moving or cancelling a sample round in the app with the e-mail box
ticked DOES write to them. Meeting links use example.com, which never leads to a real meeting.

Only `interviews` and `interview_feedbacks` are written, and nothing without --apply.

Usage (from Verisem-Backend/):
  venv\\Scripts\\python.exe -B scripts\\seed_interviews.py                          # dry run
  venv\\Scripts\\python.exe -B scripts\\seed_interviews.py --anchor 2027-01-08      # dry run for that day
  venv\\Scripts\\python.exe -B scripts\\seed_interviews.py --anchor 2027-01-08 --apply
Take a backup (scripts/backup_collections.py) before --apply, and a new one after.
"""
import argparse
import asyncio
import hashlib
import os
import sys
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone

from bson import ObjectId

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # Verisem-Backend/
VN_TZ = timezone(timedelta(hours=7))
HOLIDAYS = {(1, 1)}  # (month, day)

# Interviewers: O = Owner, A / B / C = the three members, in the order of their e-mails.
# A scorecard: (interviewer, rating, recommendation, strengths, concerns).
# "past": days after the application. "work": working days from the anchor (negative: before it).
STAFF = ("O", "A", "B", "C")


def done(name, when, at, panel, cards, online=False, minutes=60, moved_from=None):
    return {"name": name, "when": when, "at": at, "panel": panel, "cards": cards, "online": online, "minutes": minutes,
            "moved_from": moved_from, "status": "completed"}


def ahead(name, day, at, panel, answer=None, note=None, online=True, minutes=60, message=None, clash=False):
    return {"name": name, "when": ("work", day), "at": at, "panel": panel, "online": online, "minutes": minutes, "message": message,
            "answer": answer, "note": note, "clash": clash, "status": "scheduled"}


def cancelled(name, day, at, panel, reason):
    return {"name": name, "when": ("work", day), "at": at, "panel": panel, "online": True, "minutes": 60, "reason": reason, "status": "cancelled"}


def past(days):
    return "past", days


def work(days):
    return "work", days


# application id -> (status it must still have, rounds)
PLAN = {
    # ---------------------------------------------------------------- FPT Software, Senior Fullstack
    "6b03bb7260a15dec13e0f23d": ("hired", [  # Nguyễn Hoàng Long
        done("Vòng 1: Kỹ thuật ReactJS và Node.js", past(3), "09:00", "AB", [
            ("A", 5, "strong_hire", "Nắm chắc React, Redux Toolkit và NestJS. Giải thích rõ cách chia cache Redis cho hệ thống đơn hàng.",
             "Chưa có kinh nghiệm thực tế với AWS ngoài S3."),
            ("B", 4, "hire", "Bài thiết kế API có xử lý lỗi và phân trang đầy đủ. Trình bày mạch lạc.", "Cần thêm thời gian làm quen quy trình viết test của dự án.")], minutes=90),
        done("Vòng 2: Tiếng Anh với khách hàng", past(7), "14:00", "OA", [
            ("O", 5, "strong_hire", "Trao đổi tiếng Anh tự nhiên, trả lời đúng trọng tâm câu hỏi về tiến độ và rủi ro.", None),
            ("A", 4, "hire", "Đặt câu hỏi ngược lại cho khách hàng rất tốt.", "Đôi lúc nói hơi nhanh khi giải thích kiến trúc.")], online=True)]),
    "6b03bb5d60a15dec13e0f23b": ("offered", [  # Trần Minh Quang
        done("Vòng 1: Kỹ thuật ReactJS và Node.js", past(2), "09:30", "AC", [
            ("A", 4, "hire", "Hiểu sâu Next.js và cách tách microservices. Có ví dụ CI/CD đã tự dựng.", "Chưa dùng AWS trong dự án thật."),
            ("C", 4, "hire", "Thái độ hợp tác, nêu rõ phần việc của mình trong nhóm.", "Muốn làm từ xa 3 ngày một tuần, cần trao đổi thêm.")], minutes=90),
        done("Vòng 2: Trao đổi với quản lý dự án", past(4), "15:00", "OC", [
            ("O", 5, "strong_hire", "Từng dẫn nhóm 3 người, biết cách chia việc và ước lượng thời gian.", None),
            ("C", 4, "hire", "Mức lương mong muốn nằm trong khung.", "Cần 30 ngày bàn giao ở công ty cũ.")])]),
    "6b03bb4d60a15dec13e0f239": ("interview", [  # Lê Tuấn Kiệt
        done("Vòng 1: Kỹ thuật ReactJS và Node.js", past(3), "14:00", "AB", [
            ("A", 4, "hire", "Viết TypeScript cẩn thận, giải thích được vì sao chọn PostgreSQL và Redis.", "Chưa làm Next.js, cần một thời gian ngắn để làm quen."),
            ("B", 4, "hire", "Phần Docker và Express tốt, đọc được lỗi trong đoạn mã có sẵn.", "Chưa có kinh nghiệm AWS.")], minutes=90),
        done("Vòng 2: Thiết kế hệ thống", work(-2), "10:00", "AO", [
            ("A", 4, "hire", "Đưa ra được hai phương án mở rộng và so sánh chi phí.", "Phần giám sát hệ thống còn sơ sài.")], online=True),
        ahead("Vòng 3: Trao đổi với giám đốc nhân sự", 1, "14:00", "OA", "confirmed", clash=True,
              message="Buổi trao đổi về kế hoạch phát triển và chế độ, không có phần kỹ thuật.")]),
    "6b03bb3d60a15dec13e0f237": ("interview", [  # Phạm Quỳnh Anh
        cancelled("Vòng 1: Kỹ thuật ReactJS và Node.js", -4, "09:00", "AB", "Người phỏng vấn bị ốm. HR hẹn lại ngày khác."),
        {"name": "Vòng 1: Kỹ thuật ReactJS và Node.js", "when": work(-3), "at": "15:30", "panel": "AB", "online": True, "minutes": 60, "status": "no_show"},
        ahead("Vòng 1: Kỹ thuật ReactJS và Node.js (hẹn lại)", 1, "14:30", "AB", clash=True, minutes=90,
              message="Bạn vào phòng họp trước 5 phút để kiểm tra micro và chia sẻ màn hình."),
        ahead("Vòng 2: Thiết kế hệ thống", 4, "09:30", "AO", message="Lịch dự kiến, chỉ diễn ra khi vòng 1 đạt yêu cầu.")]),

    # ---------------------------------------------------------------- VNG, Backend Python / AI
    "6b03ba6e60a15dec13e0f233": ("hired", [  # Đặng Quốc Huy
        done("Vòng 1: Kỹ thuật Python và FastAPI", past(3), "09:30", "AC", [
            ("A", 5, "strong_hire", "Hiểu rõ bất đồng bộ trong FastAPI, từng triển khai mô hình PyTorch trên Kubernetes.", None),
            ("C", 4, "hire", "Trả lời ngắn gọn, có số đo F1 cho từng mô hình đã làm.", "Chưa dùng Milvus, mới tìm hiểu qua tài liệu.")], minutes=90),
        done("Vòng 2: Thiết kế hệ thống tìm kiếm", past(7), "10:00", "OA", [
            ("O", 5, "strong_hire", "Thiết kế luồng xử lý vector hợp lý, tính đến chi phí vận hành.", None),
            ("A", 5, "strong_hire", "Phản biện tốt khi được hỏi về độ trễ và cập nhật chỉ mục.", "Cần tìm hiểu thêm LangChain.")])]),
    "6b03ba4e60a15dec13e0f231": ("offered", [  # Ngô Tuấn Anh
        done("Vòng 1: Kỹ thuật Python và FastAPI", past(2), "14:00", "AB", [
            ("A", 4, "hire", "Từng làm hệ thống gợi ý, nắm chắc cache với Redis và MongoDB.", "Chưa triển khai trên Kubernetes."),
            ("B", 4, "hire", "Mã nguồn gọn, đặt tên rõ, có xử lý trường hợp biên.", None)], minutes=90),
        done("Vòng 2: Trao đổi với trưởng nhóm", past(4), "09:00", "OB", [
            ("O", 4, "hire", "Hiểu sản phẩm, đặt câu hỏi cụ thể về dữ liệu và người dùng.", "Mong muốn thăng tiến nhanh, cần nói rõ lộ trình."),
            ("B", 5, "strong_hire", "Phối hợp tốt trong bài tập làm chung.", None)])]),
    "6b03ba3d60a15dec13e0f22f": ("interview", [  # Võ Hoài Nam
        done("Vòng 1: Kỹ thuật Python và FastAPI", past(4), "10:00", "AC", [
            ("A", 4, "hire", "Vững FastAPI và Redis, có thói quen viết test tự động.", "Phần xử lý dữ liệu vector mới ở mức cơ bản."),
            ("C", 3, "maybe", "Tinh thần học hỏi tốt, trả lời thẳng thắn phần chưa biết.", "Cần kiểm tra thêm khả năng thiết kế hệ thống.")],
            minutes=90, moved_from=(past(3), "10:00")),
        ahead("Vòng 2: Thiết kế hệ thống tìm kiếm", 1, "09:00", "OA", "confirmed", message="Bạn chuẩn bị một sơ đồ hệ thống đã từng làm để trình bày trong 10 phút.")]),
    "6b03ba1c60a15dec13e0f22d": ("interview", [  # Phan Thùy Trang
        cancelled("Vòng 1: Kỹ thuật Python và FastAPI", -1, "14:00", "AB", "Trùng lịch họp của hội đồng. HR hẹn lại ngày khác."),
        ahead("Vòng 1: Kỹ thuật Python và FastAPI", 3, "14:00", "AB", "reschedule_requested",
              "Buổi chiều hôm đó tôi có lịch ở công ty. Tôi có thể tham gia buổi sáng cùng ngày hoặc sau 17:30.", minutes=90)]),

    # ---------------------------------------------------------------- Viettel Solutions, DevOps
    "6b03b92760a15dec13e0f227": ("hired", [  # Tạ Đình Phong
        done("Vòng 1: Kỹ thuật hạ tầng và CI/CD", past(3), "08:30", "AB", [
            ("A", 5, "strong_hire", "Vận hành Kubernetes nhiều năm, dựng giám sát bằng Prometheus và Grafana từ đầu.", "Chưa làm nhiều với AWS."),
            ("B", 4, "hire", "Xử lý tình huống sự cố bình tĩnh, có thứ tự ưu tiên.", None)], minutes=90),
        done("Vòng 2: Thiết kế hạ tầng", past(7), "09:00", "OAB", [
            ("O", 5, "strong_hire", "Phương án dự phòng rõ ràng, tính được chi phí theo từng mức tải.", None),
            ("A", 4, "hire", "Biết lập kế hoạch chuyển hệ thống cũ sang Terraform từng phần.", "Nên học thêm Ansible để hỗ trợ nhóm hiện tại."),
            ("B", 4, "hire", "Giải thích dễ hiểu cho người không chuyên.", None)], minutes=90)]),
    "6b03b90b60a15dec13e0f225": ("offered", [  # Bùi Đức Anh
        done("Vòng 1: Kỹ thuật hạ tầng và CI/CD", past(2), "13:30", "AC", [
            ("A", 4, "hire", "Thành thạo Jenkins, GitLab CI và Ansible, có ví dụ rút ngắn thời gian triển khai.", "Phần giám sát mới dừng ở cảnh báo cơ bản."),
            ("C", 4, "hire", "Trung thực về phần chưa làm, có kế hoạch học AWS.", None)], minutes=90),
        done("Vòng 2: Trao đổi với quản lý", past(4), "10:00", "OC", [
            ("O", 4, "hire", "Phù hợp với đội vận hành, sẵn sàng trực theo ca.", "Mức lương đề nghị sát trần của khung."),
            ("C", 4, "hire", "Nói rõ mong muốn về chế độ và thời gian bắt đầu.", None)])]),
    "6b03b8f260a15dec13e0f223": ("interview", [  # Nguyễn Trọng Đại
        done("Vòng 1: Kỹ thuật hạ tầng và CI/CD", past(4), "14:00", "AB", [
            ("A", 3, "maybe", "Nắm được Kubernetes và GitLab CI ở mức vận hành hằng ngày.", "Chưa tự thiết kế cụm máy, chưa có kinh nghiệm giám sát."),
            ("B", 4, "hire", "Viết Terraform gọn, hiểu cách chia module.", "Cần hỏi kỹ hơn về bảo mật.")], minutes=90),
        ahead("Vòng 2: Thiết kế hạ tầng", 1, "09:30", "OB", "confirmed", online=False, minutes=90,
              message="Mang theo giấy tờ tùy thân để làm thẻ vào tòa nhà.")]),
    "6b03b8d160a15dec13e0f221": ("interview", [  # Lê Hồng Sơn
        cancelled("Vòng 1: Kỹ thuật hạ tầng và CI/CD", -2, "09:30", "AC", "Ứng viên báo bận việc gia đình, xin hẹn ngày khác."),
        ahead("Vòng 1: Kỹ thuật hạ tầng và CI/CD", 4, "09:30", "AC", "reschedule_requested",
              "Tôi xin chuyển sang buổi chiều cùng ngày, từ 14:00 trở đi.", minutes=90)]),

    # ---------------------------------------------------------------- VNPAY, Flutter
    "6b03b83860a15dec13e0f21d": ("hired", [  # Lê Hoàng Long
        done("Vòng 1: Kỹ thuật Flutter", past(3), "10:00", "AB", [
            ("A", 5, "strong_hire", "Áp dụng Clean Architecture đúng chỗ, phần live coding hoàn thành trước giờ.", None),
            ("B", 4, "hire", "Hiểu mã hóa RSA trong thanh toán và WebSocket.", "Chưa làm React Native, không bắt buộc cho vị trí này.")], minutes=90),
        done("Vòng 2: Trao đổi với trưởng nhóm sản phẩm", past(7), "15:00", "OA", [
            ("O", 5, "strong_hire", "Quan tâm tới người dùng cuối, nêu được lỗi thường gặp khi thanh toán trên điện thoại.", None),
            ("A", 4, "hire", "Có thể hướng dẫn thành viên mới.", None)])]),
    "6b03b81b60a15dec13e0f21b": ("offered", [  # Nguyễn Thị Thu Hà
        done("Vòng 1: Kỹ thuật Flutter", past(3), "14:00", "AC", [
            ("A", 4, "hire", "Làm tốt phần lưu dữ liệu ngoại tuyến bằng SQLite và đồng bộ lại.", "Chưa thiết lập CI/CD cho ứng dụng di động."),
            ("C", 4, "hire", "Giao tiếp rõ ràng, trả lời có dẫn chứng từ dự án.", None)], minutes=90, moved_from=(past(2), "09:00")),
        done("Vòng 2: Lộ trình phát triển", past(7), "10:30", "OC", [
            ("O", 4, "hire", "Định hướng rõ, muốn gắn bó lâu dài với mảng thanh toán.", "Cần kèm thêm về quản lý trạng thái cho màn hình phức tạp."),
            ("C", 5, "strong_hire", "Phù hợp văn hóa nhóm.", None)], online=True)]),
    "6b03b73260a15dec13e0f217": ("interview", [  # Trần Đình Trọng
        done("Vòng 1: Kỹ thuật Flutter", past(2), "15:30", "AB", [
            ("A", 3, "maybe", "Biết dùng Firebase và REST API, hoàn thành phần chính của bài live coding.", "Lúng túng khi tách lớp nghiệp vụ khỏi giao diện."),
            ("B", 4, "hire", "Ham học, sửa bài ngay khi được góp ý.", "Cần hỏi thêm về quản lý trạng thái.")], minutes=90),
        ahead("Vòng 2: Bài tập kiến trúc ứng dụng", 1, "10:00", "OB", "confirmed", message="Bạn sẽ trình bày cách chia lớp cho màn hình thanh toán, 45 phút.")]),
    "6b03b71c60a15dec13e0f215": ("interview", [  # Phạm Tuấn Khang
        cancelled("Vòng 1: Kỹ thuật Flutter", -1, "10:00", "AC", "Người phỏng vấn đi công tác đột xuất."),
        ahead("Vòng 1: Kỹ thuật Flutter", 2, "15:00", "AC", online=False, minutes=90, message="Bạn gửi xe ở tầng hầm và lên quầy lễ tân tầng 8.")]),

    # ---------------------------------------------------------------- Techcombank, Data Analyst
    "6b03b68660a15dec13e0f211": ("hired", [  # Nguyễn Thùy Dương
        done("Vòng 1: Chuyên môn SQL và Power BI", past(3), "09:00", "AB", [
            ("A", 5, "strong_hire", "Viết SQL tối ưu, hiểu kho dữ liệu và ETL. Bài phân khúc khách hàng có kết luận rõ.", None),
            ("B", 4, "hire", "Dashboard dễ đọc, chọn đúng loại biểu đồ.", "DAX mới ở mức trung bình.")], minutes=90),
        done("Vòng 2: Phỏng vấn với trưởng nhóm", past(7), "14:00", "OA", [
            ("O", 5, "strong_hire", "Biến số liệu thành đề xuất cho kinh doanh, trả lời tốt câu hỏi về rủi ro dữ liệu.", None),
            ("A", 5, "strong_hire", "Có thể nhận việc độc lập ngay.", None)])]),
    "6b03b66460a15dec13e0f20f": ("offered", [  # Trần Văn Khang
        done("Vòng 1: Chuyên môn SQL và Power BI", past(2), "10:00", "AC", [
            ("A", 4, "hire", "Nắm chắc mô hình dữ liệu và Power BI, có kinh nghiệm báo cáo định kỳ.", "Chưa làm ETL và kho dữ liệu."),
            ("C", 4, "hire", "Trình bày dự án cũ có đầu có cuối.", None)], minutes=90),
        done("Vòng 2: Phỏng vấn với trưởng nhóm", past(4), "15:30", "OC", [
            ("O", 4, "hire", "Cách xây dashboard hướng tới người dùng nghiệp vụ.", "Cần kèm phần kho dữ liệu trong 2 tháng đầu."),
            ("C", 4, "hire", "Hiểu quy định bảo mật dữ liệu ngân hàng.", None)])]),
    "6b03b64360a15dec13e0f20d": ("interview", [  # Lê Minh Tú
        done("Vòng 1: Chuyên môn SQL và Power BI", past(3), "14:00", "AB", [
            ("A", 4, "hire", "SQL trên Oracle tốt, dùng Python làm sạch dữ liệu hợp lý.", "Chưa có kinh nghiệm DAX."),
            ("B", 3, "maybe", "Cẩn thận, kiểm tra lại số liệu trước khi kết luận.", "Phần trình bày còn dài, chưa nêu ngay kết luận.")], minutes=90),
        ahead("Vòng 2: Phỏng vấn với trưởng nhóm", 1, "09:00", "OB", "confirmed", message="Bạn chuẩn bị một báo cáo đã làm (đã ẩn dữ liệu nội bộ) để trình bày.")]),
    "6b03b62260a15dec13e0f20b": ("interview", [  # Phạm Phương Thảo
        cancelled("Vòng 1: Chuyên môn SQL và Power BI", -1, "15:00", "AC", "Đổi sang phỏng vấn tại văn phòng để làm bài trên máy của ngân hàng."),
        ahead("Vòng 1: Chuyên môn SQL và Power BI", 3, "09:30", "AC", online=False, minutes=90, message="Bài làm trên máy tính khoảng 40 phút, sau đó trao đổi trực tiếp.")]),
}


# ---------------------------------------------------------------- dates

def is_working(day: date) -> bool:
    return day.weekday() != 6 and (day.month, day.day) not in HOLIDAYS


def working_day(anchor: date, count: int) -> date:
    """The day `count` working days after (or before) the anchor."""
    step, day = (1 if count > 0 else -1), anchor
    for _ in range(abs(count)):
        day += timedelta(days=step)
        while not is_working(day):
            day += timedelta(days=step)
    return day


def _at(day: date, clock: str) -> datetime:
    return datetime.combine(day, time.fromisoformat(clock), VN_TZ).astimezone(timezone.utc)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def fixed_id(*parts) -> ObjectId:
    return ObjectId(hashlib.md5(":".join(("seed_interviews", *map(str, parts))).encode()).hexdigest()[:24])


# ---------------------------------------------------------------- documents

async def build(db, anchor: date) -> dict:
    """{"rounds", "cards", "skipped", "clash_ids"}: every document for this anchor. Reads only."""
    rounds, cards, skipped, clash_ids, reviews = [], [], [], set(), {}
    for app_id, (status, plan) in PLAN.items():
        app = await db.applications.find_one({"_id": ObjectId(app_id), "deleted_at": None}, {
            "status": 1, "job_id": 1, "company_id": 1, "applied_at": 1, "applicant_user_id": 1, "cv_snapshot.candidate_info.full_name": 1})
        if not app or app["status"] != status:
            skipped.append((app_id, f"expected {status}, found {app['status'] if app else 'no application'}"))
            continue
        company_id, applied = app["company_id"], _aware(app["applied_at"])
        hr = await db.users.find({"company_id": company_id, "role": {"$in": ["hr_owner", "hr_member"]}, "is_active": True, "deleted_at": None},
                                 {"role": 1, "email": 1}).to_list(None)
        owner = [str(u["_id"]) for u in hr if u["role"] == "hr_owner"]
        members = [str(u["_id"]) for u in sorted(hr, key=lambda u: u["email"]) if u["role"] == "hr_member"]
        if not owner or len(members) < 3:
            skipped.append((app_id, "the company needs an Owner and 3 members"))
            continue
        staff = dict(zip(STAFF, [owner[0], *members[:3]]))
        job = await db.jobs.find_one({"_id": ObjectId(app["job_id"])}, {"location": 1}) or {}
        address = (job.get("location") or {}).get("address_detail")
        review = await db.company_reviews.find_one({"company_id": company_id, "applicant_user_id": app.get("applicant_user_id")}, {"created_at": 1})
        reviews[app_id] = _aware(review["created_at"]) if review else None

        def day_of(when):
            kind, n = when
            return applied.astimezone(VN_TZ).date() + timedelta(days=n) if kind == "past" else working_day(anchor, n)

        for i, r in enumerate(plan):
            _id, start = fixed_id(app_id, i), _at(day_of(r["when"]), r["at"])
            end, state = start + timedelta(minutes=r["minutes"]), r["status"]
            # Booked three days before, but never before the application was there.
            booked = max(start - timedelta(days=3), applied + timedelta(hours=2))
            doc = {"_id": _id, "application_id": app_id, "job_id": app["job_id"], "company_id": company_id, "round_name": r["name"],
                   "scheduled_time": start, "duration_minutes": r["minutes"], "location": None if r["online"] else address,
                   "meeting_url": f"https://meet.example.com/verisem-{str(_id)[:8]}" if r["online"] else None, "message": r.get("message"),
                   "interviewers": [staff[p] for p in r["panel"]], "status": state, "created_by_user_id": staff["O"],
                   "created_at": booked, "updated_at": booked, "deleted_at": None}
            if state == "cancelled":
                doc.update(cancel_reason=r["reason"], updated_at=start - timedelta(hours=20), updated_by_user_id=staff["O"])
            elif state != "scheduled":
                doc.update(updated_at=end, updated_by_user_id=staff[r["panel"][0]])
            else:
                doc["reminded_for"] = start  # no reminder e-mail
                if r["answer"]:
                    doc["candidate_response"] = {"status": r["answer"], "note": r["note"], "at": booked + timedelta(hours=5)}
                if r["clash"]:
                    clash_ids.add(_id)
            if r.get("moved_from"):
                doc["reschedule_history"] = [{"from": _at(day_of(r["moved_from"][0]), r["moved_from"][1]), "to": start,
                                              "by_user_id": staff["O"], "at": booked + timedelta(hours=3)}]
            rounds.append(doc)
            for n, (who, rating, verdict, strengths, concerns) in enumerate(r.get("cards") or []):
                cards.append({"_id": fixed_id(app_id, i, who), "interview_id": str(_id), "application_id": app_id, "interviewer_user_id": staff[who],
                              "overall_rating": rating, "recommendation": verdict, "strengths": strengths, "concerns": concerns,
                              "created_at": end + timedelta(minutes=20 + 45 * n), "deleted_at": None})
    data = {"rounds": rounds, "cards": cards, "skipped": skipped, "clash_ids": clash_ids, "reviews": reviews}
    data["problems"] = check(data, anchor)
    return data


def check(data: dict, anchor: date) -> list:
    """The rules of the app that the data must respect. Returns what is wrong."""
    problems, by_id = [], {str(r["_id"]): r for r in data["rounds"]}
    today, tomorrow = _at(anchor, "00:00"), _at(anchor + timedelta(days=1), "00:00")
    for r in data["rounds"]:
        start = r["scheduled_time"]
        end, name = start + timedelta(minutes=r["duration_minutes"]), f"{r['round_name']} ({r['application_id']})"
        status = PLAN[r["application_id"]][0]
        if r["status"] == "scheduled" and start < tomorrow:
            problems.append(f"{name}: ahead, but not after the anchor")
        if r["status"] != "scheduled" and end > today:
            problems.append(f"{name}: finished, but not before the anchor")
        if r["status"] == "scheduled" and status != "interview":
            problems.append(f"{name}: a round ahead of an application already {status}")
        if r["status"] == "scheduled" and r.get("reminded_for") != start:
            problems.append(f"{name}: a reminder e-mail could be sent")
        if start <= r["created_at"]:
            problems.append(f"{name}: booked after it took place")
        local = start.astimezone(VN_TZ)
        if not is_working(local.date()) or not 8 <= local.hour < 18:
            problems.append(f"{name}: outside working hours")
        review = data["reviews"].get(r["application_id"])
        if r["status"] == "completed" and review and status != "interview" and end > review:
            problems.append(f"{name}: after the review of the company")
    for app_id, review in data["reviews"].items():
        if review and not any(r["status"] == "completed" and r["application_id"] == app_id and r["scheduled_time"] < review for r in data["rounds"]):
            problems.append(f"{app_id}: reviewed the company before any interview")
    for c in data["cards"]:
        r = by_id[c["interview_id"]]
        if r["status"] != "completed" or c["interviewer_user_id"] not in r["interviewers"]:
            problems.append(f"scorecard {c['_id']}: not from the panel of a finished round")
    # Nobody is in two rounds at once, cancelled ones aside. The FPT pair overlaps on purpose.
    live = sorted((r for r in data["rounds"] if r["status"] != "cancelled"), key=lambda r: r["scheduled_time"])
    for i, a in enumerate(live):
        for b in live[i + 1:]:
            same = a["application_id"] == b["application_id"] or set(a["interviewers"]) & set(b["interviewers"])
            if same and b["scheduled_time"] < a["scheduled_time"] + timedelta(minutes=a["duration_minutes"]) \
                    and not {a["_id"], b["_id"]} <= data["clash_ids"]:
                problems.append(f"{a['round_name']} and {b['round_name']} overlap ({a['application_id']}, {b['application_id']})")
    return problems


async def seed(db, anchor: date, apply: bool = False) -> dict:
    data = await build(db, anchor)
    ids = [r["_id"] for r in data["rounds"]]
    data["replaced"] = await db.interviews.count_documents({"_id": {"$in": ids}})
    data["others"] = await db.interviews.count_documents({"_id": {"$nin": ids}})
    if apply and data["problems"]:
        raise SystemExit("Not written, the data breaks the rules:\n  " + "\n  ".join(data["problems"]))
    if apply:
        for doc in data["rounds"]:
            await db.interviews.replace_one({"_id": doc["_id"]}, doc, upsert=True)
        await db.interview_feedbacks.delete_many({"interview_id": {"$in": [str(i) for i in ids]}, "_id": {"$nin": [c["_id"] for c in data["cards"]]}})
        for card in data["cards"]:
            await db.interview_feedbacks.replace_one({"_id": card["_id"]}, card, upsert=True)
    return data


async def show(db, data: dict) -> None:
    names = {str(a["_id"]): a["cv_snapshot"]["candidate_info"].get("full_name") for a in await db.applications.find(
        {"_id": {"$in": [ObjectId(i) for i in PLAN]}}, {"cv_snapshot.candidate_info.full_name": 1}).to_list(None)}
    companies = {str(c["_id"]): c["name"] for c in await db.companies.find({}, {"name": 1}).to_list(None)}
    cards = Counter(c["interview_id"] for c in data["cards"])
    for company_id in dict.fromkeys(r["company_id"] for r in data["rounds"]):
        rows = sorted((r for r in data["rounds"] if r["company_id"] == company_id), key=lambda r: r["scheduled_time"])
        print(f"\n{companies.get(company_id)}: {len(rows)} rounds")
        for r in rows:
            start = r["scheduled_time"].astimezone(VN_TZ)
            extra = {"completed": f"{cards[str(r['_id'])]}/{len(r['interviewers'])} scorecards", "cancelled": r.get("cancel_reason"),
                     "scheduled": (r.get("candidate_response") or {}).get("status") or "no answer yet"}.get(r["status"], "")
            overlap = "  [overlap on purpose]" if r["_id"] in data["clash_ids"] else ""
            print(f"  {start:%a %d/%m/%Y %H:%M}  {r['status']:<9}  {names.get(r['application_id'])}: {r['round_name']} | {extra}{overlap}")


async def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    parser.add_argument("--apply", action="store_true", help="write (default: dry run)")
    parser.add_argument("--anchor", type=date.fromisoformat, default=datetime.now(VN_TZ).date(), help="YYYY-MM-DD, default: today")
    args = parser.parse_args()

    from dotenv import load_dotenv
    from motor.motor_asyncio import AsyncIOMotorClient

    load_dotenv(os.path.join(BASE_DIR, ".env"))
    mongo = AsyncIOMotorClient(os.getenv("MONGO_URL"), tz_aware=True)
    try:
        db = mongo.get_default_database(os.getenv("MONGO_DB_NAME", "verisem"))
        data = await seed(db, args.anchor, apply=args.apply)
        print(f"Database: {db.name}  ({'APPLY' if args.apply else 'dry run, nothing written'}), anchor {args.anchor:%d/%m/%Y}")
        await show(db, data)
    finally:
        mongo.close()
    status = Counter(r["status"] for r in data["rounds"])
    print(f"\nRounds: {len(data['rounds'])} ({', '.join(f'{k} {v}' for k, v in sorted(status.items()))}); scorecards: {len(data['cards'])}")
    print(f"Already in the database: {data['replaced']} of these rounds (replaced), {data['others']} other rounds (not touched)")
    print(f"Skipped applications: {data['skipped'] or 'none'}")
    print(f"Rule problems: {data['problems'] or 'none'}")
    if args.anchor > datetime.now(VN_TZ).date():
        print("The anchor is in the future: until that day some finished rounds have a date that has not come yet.")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # Vietnamese names on a Windows console
    asyncio.run(main())
