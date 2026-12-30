from datetime import datetime, timedelta, timezone
from bson import ObjectId
from typing import Dict, Any
from app.repositories.job_repository import JobRepository
from app.repositories.application_repository import ApplicationRepository
from app.repositories.company_repository import CompanyRepository
from app.repositories.user_repository import UserRepository
from app.schemas.common_schema import JobStatus, ApplicationStatus, UserRole, CompanyStatus

class AnalyticsService:
    
    @staticmethod
    def _calculate_trend(current: int, previous: int) -> Dict[str, Any]:
        if previous == 0:
            trend = 100 if current > 0 else 0
        else:
            trend = round(((current - previous) / previous) * 100)
            



        return {
            "value": current,
            "trend": abs(trend),
            "is_up": trend >= 0
        }

    @classmethod
    async def get_owner_dashboard_metrics(cls, company_id: str) -> Dict[str, Any]:
        now = datetime.now(timezone.utc)
        thirty_days_ago = now - timedelta(days=30)
        sixty_days_ago = now - timedelta(days=60)

        current_active_jobs = await JobRepository.count_documents({"company_id": company_id, "status": JobStatus.OPEN.value})
        prev_jobs_created = await JobRepository.count_documents({"company_id": company_id, "created_at": {"$gte": sixty_days_ago, "$lt": thirty_days_ago}})

        jobs = await JobRepository.find_many({"company_id": company_id}, projection={"_id": 1, "title": 1})
        job_ids = [str(j.get("id")) for j in jobs]
        job_dict = {str(j.get("id")): j.get("title", "Chiến dịch") for j in jobs}
        
        cur_cvs = await ApplicationRepository.count_documents({"job_id": {"$in": job_ids}})
        prev_cvs = await ApplicationRepository.count_documents({"job_id": {"$in": job_ids}, "created_at": {"$lt": thirty_days_ago}})

        cur_hq = await ApplicationRepository.count_documents({"job_id": {"$in": job_ids}, "ai_score.total_score": {"$gte": 80}})
        prev_hq = await ApplicationRepository.count_documents({"job_id": {"$in": job_ids}, "ai_score.total_score": {"$gte": 80}, "created_at": {"$lt": thirty_days_ago}})

        cur_hr = await UserRepository.count_documents({
            "company_id": company_id, 
            "role": {"$in": [UserRole.HR_OWNER.value, UserRole.HR_MEMBER.value]}
        })

        active_pipelines = await JobRepository.get_active_pipelines({"company_id": company_id})

        recent_pipeline = [
            {"$match": {"job_id": {"$in": job_ids}, "deleted_at": None, "applied_at": {"$gte": thirty_days_ago}}},
            {"$sort": {"applied_at": -1}},
            {"$limit": 5},
            {"$project": {
                "_id": 0,
                "id": {"$toString": "$_id"},
                "candidate_name": {"$ifNull": ["$cv_snapshot.candidate_info.full_name", "$cv_snapshot.filename"]},
                "job_id": 1,
                "status": 1,
                "ai_score": "$ai_score.total_score",
                "applied_at": 1
            }}
        ]
        recent_apps_raw = await ApplicationRepository.aggregate_applications(recent_pipeline)
        recent_apps = []
        for app in recent_apps_raw:
            app["job_title"] = job_dict.get(app["job_id"], "Vị trí tuyển dụng")
            recent_apps.append(app)

        # 1. Top Jobs (Bar Chart)
        top_jobs_pipeline = [
            {"$match": {"job_id": {"$in": job_ids}, "deleted_at": None, "applied_at": {"$gte": thirty_days_ago}}},
            {"$group": {"_id": "$job_id", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}},
            {"$limit": 5}
        ]
        raw_top_jobs = await ApplicationRepository.aggregate_applications(top_jobs_pipeline)
        top_jobs_chart = []
        colors = ["var(--color-slate-400)", "var(--color-primary-500)", "var(--color-info-500)", "var(--color-warning-500)", "var(--color-success-500)"]
        for idx, item in enumerate(raw_top_jobs):
            top_jobs_chart.append({
                "name": job_dict.get(item.get("_id"), "Chiến dịch"),
                "cv_count": item["count"],
                "color": colors[idx % len(colors)]
            })
            
        
        # 2. Team Workload (Real Data)
        hr_users = await UserRepository.find_many({
            "company_id": company_id,
            "role": {"$in": [UserRole.HR_OWNER.value, UserRole.HR_MEMBER.value]},
            "deleted_at": None
        }, projection={"_id": 1, "full_name": 1, "id": 1})
        
        team_workload_chart = []
        colors = ["var(--color-primary-500)", "var(--color-info-500)", "var(--color-success-500)", "var(--color-warning-500)"]
        for idx, u in enumerate(hr_users):
            uid = str(u.get("id") or u.get("_id"))
            # Tìm các job mà HR này được assign
            assigned_jobs_cursor = await JobRepository.find_many({"assigned_hr_ids": uid, "deleted_at": None}, projection={"id": 1, "_id": 1})
            assigned_job_ids = [str(j.get("id") or j.get("_id")) for j in assigned_jobs_cursor]
            
            # Nếu có job được assign, tính tổng số CV của các job đó
            count = 0
            if assigned_job_ids:
                count = await ApplicationRepository.count_documents({"job_id": {"$in": assigned_job_ids}, "deleted_at": None})
            
            team_workload_chart.append({
                "name": u.get("full_name") or "Ẩn danh",
                "cv_count": count,
                "color": colors[idx % len(colors)]
            })

        
        # 4. Pipeline Health (Real Pipeline)
        pipeline_health_pipeline = [
            {"$match": {"job_id": {"$in": job_ids}, "deleted_at": None, "applied_at": {"$gte": thirty_days_ago}}},
            {"$group": {"_id": "$status", "count": {"$sum": 1}}}
        ]
        raw_pipeline = await ApplicationRepository.aggregate_applications(pipeline_health_pipeline)
        ph_dict = {item.get("_id"): item["count"] for item in raw_pipeline}
        
        pipeline_health_chart = [
            {"status": ApplicationStatus.NEW.value, "name": "Mới", "value": ph_dict.get(ApplicationStatus.NEW.value, 0), "fill": "#94a3b8"},
            {"status": ApplicationStatus.REVIEWING.value, "name": "Đang xem xét", "value": ph_dict.get(ApplicationStatus.REVIEWING.value, 0), "fill": "var(--color-info-500)"},
            {"status": ApplicationStatus.INTERVIEW.value, "name": "Phỏng vấn", "value": ph_dict.get(ApplicationStatus.INTERVIEW.value, 0), "fill": "var(--color-warning-500)"},
            {"status": ApplicationStatus.OFFERED.value, "name": "Đề nghị (Offer)", "value": ph_dict.get(ApplicationStatus.OFFERED.value, 0), "fill": "var(--color-primary-500)"},
            {"status": ApplicationStatus.HIRED.value, "name": "Đã tuyển", "value": ph_dict.get(ApplicationStatus.HIRED.value, 0), "fill": "var(--color-success-500)"},
            {"status": ApplicationStatus.REJECTED.value, "name": "Từ chối", "value": ph_dict.get(ApplicationStatus.REJECTED.value, 0), "fill": "var(--color-error-500)"},
            {"status": ApplicationStatus.WITHDRAWN.value, "name": "Đã rút hồ sơ", "value": ph_dict.get(ApplicationStatus.WITHDRAWN.value, 0), "fill": "var(--color-slate-500)"},
            {"status": ApplicationStatus.EXPIRED.value, "name": "Hết hạn", "value": ph_dict.get(ApplicationStatus.EXPIRED.value, 0), "fill": "var(--color-slate-300)"}
        ]

        

        # 3. Hiring Goal (Real Calculation based on Job headcount)
        jobs_cursor = await JobRepository.find_many({"company_id": company_id, "deleted_at": None, "status": JobStatus.OPEN.value}, projection={"headcount": 1})
        total_headcount = sum(j.get("headcount", 1) for j in jobs_cursor)
        
        hiring_goal = {
            "target": total_headcount,
            "actual": ph_dict.get(ApplicationStatus.HIRED.value, 0) if 'ph_dict' in locals() else 0
        }

        return {
            "scope": "company",
            "overview_stats": {
                "active_jobs": cls._calculate_trend(current_active_jobs, prev_jobs_created),
                "total_cvs": cls._calculate_trend(cur_cvs, prev_cvs),
                "high_quality_cvs": cls._calculate_trend(cur_hq, prev_hq),
                "total_hr": {"value": cur_hr, "trend": 0, "is_up": True} 
            },
            "active_pipelines": active_pipelines,
            "recent_applicants": recent_apps,
            "charts": {
                
                "top_jobs": top_jobs_chart,
                "team_workload": team_workload_chart,
                "hiring_goal": hiring_goal,
                "team_workload": team_workload_chart,
                "hiring_goal": hiring_goal,
                "pipeline_health": pipeline_health_chart
            }
        }

    @staticmethod
    def _aware(value: datetime) -> datetime:
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)

    @classmethod
    async def get_member_workspace_metrics(cls, user_id: str) -> Dict[str, Any]:
        now = datetime.now(timezone.utc)
        thirty_days_ago = now - timedelta(days=30)
        # Member works on assigned jobs
        assigned_jobs = await JobRepository.get_active_pipelines({"assigned_hr_ids": user_id})
        
        new_cvs_to_review = sum(job.get("new_cvs", 0) for job in assigned_jobs)
        total_cvs_managed = sum(job.get("total_cvs", 0) for job in assigned_jobs)
        job_ids = [job["job_id"] for job in assigned_jobs]
        job_dict = {job["job_id"]: job.get("title", "Chiến dịch") for job in assigned_jobs}
        
        # P3 group 3: real interview rounds (collection `interviews`) of the member's jobs or panels,
        # instead of fixed time slots over the applications at status "interview".
        from app.services.application_workflow import VN_TZ, ROUND_SCHEDULED
        from app.repositories.interview_repository import InterviewRepository
        local_now = now.astimezone(VN_TZ)
        day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        week_start = day_start - timedelta(days=day_start.weekday())
        member_scope = {"status": ROUND_SCHEDULED, "$or": [{"job_id": {"$in": job_ids}}, {"interviewers": user_id}]}
        interviews = await InterviewRepository.find_many(
            {**member_scope, "scheduled_time": {"$gte": week_start.astimezone(timezone.utc),
                                                "$lt": (week_start + timedelta(days=7)).astimezone(timezone.utc)}},
            sort=[("scheduled_time", 1)], limit=0)
        today_rounds = [r for r in interviews
                        if day_start <= cls._aware(r["scheduled_time"]).astimezone(VN_TZ) < day_start + timedelta(days=1)]
        names = {}
        if today_rounds:
            apps = await ApplicationRepository.find_many(
                {"_id": {"$in": [ObjectId(r["application_id"]) for r in today_rounds if ObjectId.is_valid(r.get("application_id") or "")]}},
                projection={"cv_snapshot.display_name": 1, "cv_snapshot.filename": 1, "cv_snapshot.candidate_info.full_name": 1},
                limit=0, include_deleted=True)
            from app.services.application_workflow import candidate_name
            names = {a["id"]: candidate_name(a) for a in apps}
        today_schedule = []
        for inv in today_rounds:
            job_title = job_dict.get(inv.get("job_id"), "Vị trí tuyển dụng")
            today_schedule.append({
                "time": f"{cls._aware(inv['scheduled_time']).astimezone(VN_TZ):%H:%M}",
                "title": f"{inv.get('round_name') or 'Phỏng vấn'} - {job_title}",
                "subtitle": f"Ứng viên: {names.get(inv.get('application_id')) or 'Ẩn danh'}",
                "type": "interview"
            })

        if new_cvs_to_review > 0:
            today_schedule.append({
                "time": "17:00",
                "title": "Review CV mới",
                "subtitle": f"Cần lọc {new_cvs_to_review} hồ sơ mới nộp",
                "type": "task"
            })

        recent_apps = []
        if job_ids:
            recent_pipeline = [
                {"$match": {"job_id": {"$in": job_ids}, "deleted_at": None, "applied_at": {"$gte": thirty_days_ago}}},
                {"$sort": {"applied_at": -1}},
                {"$limit": 5},
                {"$project": {
                    "_id": 0,
                    "id": {"$toString": "$_id"},
                    "candidate_name": {"$ifNull": ["$cv_snapshot.candidate_info.full_name", "$cv_snapshot.filename"]},
                    "job_id": 1,
                    "status": 1,
                    "ai_score": "$ai_score.total_score",
                    "applied_at": 1
                }}
            ]
            recent_apps_raw = await ApplicationRepository.aggregate_applications(recent_pipeline)
            for app in recent_apps_raw:
                app["job_title"] = job_dict.get(app["job_id"], "Vị trí tuyển dụng")
                recent_apps.append(app)

        # 1. Processing velocity (area chart, "Tốc độ xử lý hồ sơ"): status changes made by this
        # member per day over 14 days (Vietnam dates). P3: it used to count new applications.
        from app.services.application_workflow import VN_TZ as _VN, STATUS_LABELS
        apps_mine = await ApplicationRepository.find_many(
            {"job_id": {"$in": job_ids}}, projection={"status": 1, "status_history": 1, "applied_at": 1},
            limit=0) if job_ids else []
        today_vn = now.astimezone(_VN).date()
        days = [today_vn - timedelta(days=i) for i in range(13, -1, -1)]
        per_day = {d: 0 for d in days}
        for app in apps_mine:
            for h in app.get("status_history") or []:
                at = h.get("changed_at")
                if h.get("changed_by_user_id") == user_id and isinstance(at, datetime):
                    d = cls._aware(at).astimezone(_VN).date()
                    if d in per_day:
                        per_day[d] += 1
        velocity_chart = [{"date": f"{d:%d/%m}", "count": per_day[d]} for d in days]

        # 2. AI Score Histogram for Assigned Jobs
        ai_score_histogram = []
        if job_ids:
            raw_ai = await ApplicationRepository.get_ai_score_distribution(job_ids)
            for bucket in raw_ai:
                bound = bucket.get("_id")
                count = bucket["count"]
                if bound == 0: ai_score_histogram.append({"name": "<50", "value": count, "color": "var(--color-error-500)"})
                elif bound == 50: ai_score_histogram.append({"name": "50-80", "value": count, "color": "var(--color-warning-500)"})
                elif bound == 80: ai_score_histogram.append({"name": ">80", "value": count, "color": "var(--color-success-500)"})



        # 3. Status Distribution
        status_distribution = []
        if job_ids:
            raw_status = await ApplicationRepository.aggregate_applications([
                {"$match": {"job_id": {"$in": job_ids}, "deleted_at": None, "applied_at": {"$gte": thirty_days_ago}}},
                {"$group": {"_id": "$status", "count": {"$sum": 1}}}
            ])
            for item in raw_status:
                status = item.get("_id")
                status_distribution.append({
                    "status": status,
                    "name": STATUS_LABELS.get(status, status),
                    "value": item["count"]
                })
        

        
        # Average days from applying to the first status change ("Số ngày ngâm CV"), by month of
        # application over the last 6 months. P3: it used updated_at - applied_at of hired
        # applications, which gave negative values.
        waits: dict = {}
        six_months_ago = now - timedelta(days=183)
        for app in apps_mine:
            applied = cls._aware(app["applied_at"]) if isinstance(app.get("applied_at"), datetime) else None
            changes = sorted(cls._aware(h["changed_at"]) for h in app.get("status_history") or []
                             if isinstance(h.get("changed_at"), datetime))
            if not applied or applied < six_months_ago or not changes or changes[0] < applied:
                continue
            month = applied.astimezone(_VN).strftime("%Y-%m")
            waits.setdefault(month, []).append((changes[0] - applied).total_seconds() / 86400)
        time_in_stage = [{"date": f"Tháng {m[5:]}/{m[:4]}", "days": round(sum(v) / len(v), 1)}
                         for m, v in sorted(waits.items())]

        personal_funnel = []
        if job_ids:
            raw_funnel = await ApplicationRepository.get_funnel_stats(job_ids)
            f_dict = {item.get("_id"): item["count"] for item in raw_funnel}
            
            personal_funnel = [
                {"name": "Mới nộp", "value": f_dict.get(ApplicationStatus.NEW.value, 0), "fill": "#94a3b8", "color": "#94a3b8"},
                {"name": "Đang xem xét", "value": f_dict.get(ApplicationStatus.REVIEWING.value, 0), "fill": "var(--color-info-500)", "color": "var(--color-info-500)"},
                {"name": "Phỏng vấn", "value": f_dict.get(ApplicationStatus.INTERVIEW.value, 0), "fill": "var(--color-warning-500)", "color": "var(--color-warning-500)"},
                {"name": "Đề nghị (Offer)", "value": f_dict.get(ApplicationStatus.OFFERED.value, 0), "fill": "var(--color-primary-500)", "color": "var(--color-primary-500)"},
                {"name": "Trúng tuyển", "value": f_dict.get(ApplicationStatus.HIRED.value, 0), "fill": "var(--color-success-500)", "color": "var(--color-success-500)"},
                {"name": "Từ chối", "value": f_dict.get(ApplicationStatus.REJECTED.value, 0), "fill": "var(--color-error-500)", "color": "var(--color-error-500)"},
                {"name": "Đã rút hồ sơ", "value": f_dict.get(ApplicationStatus.WITHDRAWN.value, 0), "fill": "var(--color-slate-500)", "color": "var(--color-slate-500)"},
                {"name": "Hết hạn", "value": f_dict.get(ApplicationStatus.EXPIRED.value, 0), "fill": "var(--color-slate-300)", "color": "var(--color-slate-300)"}
            ]

        return {
            "scope": "me",
            "todo_stats": {
                "new_cvs_to_review": new_cvs_to_review,
                "total_cvs_managed": total_cvs_managed,
                "interviews_this_week": len(interviews), 
                "total_assigned_jobs": len(assigned_jobs)
            },
            "assigned_jobs": assigned_jobs,
            "today_schedule": sorted(today_schedule, key=lambda x: x.get("time", "")),
            "recent_applicants": recent_apps,
            "charts": {
                "daily_assigned_cvs": velocity_chart,
                "ai_score_histogram": ai_score_histogram,
                "status_distribution": status_distribution,
                "time_in_stage": time_in_stage,
                "personal_funnel": personal_funnel
            }
        }
    
    @classmethod
    async def get_company_pro_analytics(cls, company_id: str, days: int = 30) -> Dict[str, Any]:
        company = await CompanyRepository.get_by_id(company_id)
        if not company:
            return {"is_pro_active": False, "data": None, "message": "Công ty không tồn tại"}

        # Require PRO
        from app.services.domain.subscription_service import SubscriptionService, OWNER_COMPANY
        _, active_sub = await SubscriptionService.get_current_plan(OWNER_COMPANY, company_id)
        is_pro = active_sub is not None

        if not is_pro:
            return {
                "is_pro_active": False, 
                "data": None, 
                "message": "Vui lòng nâng cấp gói PRO để mở khóa báo cáo phân tích AI."
            }


        now = datetime.now(timezone.utc)
        if days >= 3650:
            days = 3650
        thirty_days_ago = now - timedelta(days=days)
        jobs = await JobRepository.find_many({"company_id": company_id}, projection={"_id": 1})

        job_ids = [str(j.get("id")) for j in jobs]

        raw_funnel = await ApplicationRepository.get_funnel_stats(job_ids)
        funnel_dict = {item.get("_id"): item["count"] for item in raw_funnel}
        
        funnel_chart = [
            {"name": "Mới nộp", "value": funnel_dict.get(ApplicationStatus.NEW.value, 0), "fill": "#94a3b8", "color": "#94a3b8"},
            {"name": "Đang xem xét", "value": funnel_dict.get(ApplicationStatus.REVIEWING.value, 0), "fill": "var(--color-info-500)", "color": "var(--color-info-500)"},
            {"name": "Phỏng vấn", "value": funnel_dict.get(ApplicationStatus.INTERVIEW.value, 0), "fill": "var(--color-warning-500)", "color": "var(--color-warning-500)"},
            {"name": "Đề nghị (Offer)", "value": funnel_dict.get(ApplicationStatus.OFFERED.value, 0), "fill": "var(--color-primary-500)", "color": "var(--color-primary-500)"},
            {"name": "Trúng tuyển", "value": funnel_dict.get(ApplicationStatus.HIRED.value, 0), "fill": "var(--color-success-500)", "color": "var(--color-success-500)"},
            {"name": "Từ chối", "value": funnel_dict.get(ApplicationStatus.REJECTED.value, 0), "fill": "var(--color-error-500)", "color": "var(--color-error-500)"},
            {"name": "Đã rút hồ sơ", "value": funnel_dict.get(ApplicationStatus.WITHDRAWN.value, 0), "fill": "var(--color-slate-500)", "color": "var(--color-slate-500)"},
            {"name": "Hết hạn", "value": funnel_dict.get(ApplicationStatus.EXPIRED.value, 0), "fill": "var(--color-slate-300)", "color": "var(--color-slate-300)"}
        ]


        raw_ai = await ApplicationRepository.get_ai_score_distribution(job_ids)
        score_chart = []
        for bucket in raw_ai:
            bound = bucket.get("_id")
            count = bucket["count"]
            if bound == 0: score_chart.append({"name": "Chưa đạt (<50đ)", "value": count, "color": "var(--color-error-500)"})
            elif bound == 50: score_chart.append({"name": "Khá (50-80đ)", "value": count, "color": "var(--color-warning-500)"})
            elif bound == 80: score_chart.append({"name": "Xuất sắc (>80đ)", "value": count, "color": "var(--color-success-500)"})

        existing_names = [x["name"] for x in score_chart]
        if "Chưa đạt (<50đ)" not in existing_names: score_chart.append({"name": "Chưa đạt (<50đ)", "value": 0, "color": "var(--color-error-500)"})
        if "Khá (50-80đ)" not in existing_names: score_chart.append({"name": "Khá (50-80đ)", "value": 0, "color": "var(--color-warning-500)"})
        if "Xuất sắc (>80đ)" not in existing_names: score_chart.append({"name": "Xuất sắc (>80đ)", "value": 0, "color": "var(--color-success-500)"})

        trend_chart = []
        for i in range(min(days, 30) - 1, -1, -1):
            date_str = (now - timedelta(days=i)).strftime("%d/%m")
            trend_chart.append({"date": date_str, "cv_count": 0})
            
        raw_trend = await ApplicationRepository.aggregate_applications([
            {"$match": {"job_id": {"$in": job_ids}, "deleted_at": None, "applied_at": {"$gte": now - timedelta(days=min(days, 30))}}},
            {"$group": {"_id": {"$dateToString": {"format": "%d/%m", "date": "$applied_at"}}, "count": {"$sum": 1}}}
        ])
        trend_dict = {item.get("_id"): item["count"] for item in raw_trend}
        for day in trend_chart:
            day["cv_count"] = trend_dict.get(day["date"], 0)

        # 4. Word Cloud (Real Data using skills from cv_snapshot & ai_score)
        from collections import Counter
        skills_counter = Counter()

        apps_for_skills = await ApplicationRepository.find_many(
            {"$or": [{"job_id": {"$in": job_ids}}, {"company_id": company_id}]},
            projection={"cv_snapshot.extracted_skills": 1, "ai_score.skill_details": 1},
            limit=500
        )

        for app in apps_for_skills:
            snap = app.get("cv_snapshot") or {}
            extracted = snap.get("extracted_skills") or []
            has_extracted = False
            for s in extracted:
                name = None
                if isinstance(s, dict):
                    name = s.get("name") or s.get("skill")
                elif isinstance(s, str):
                    name = s
                if name and isinstance(name, str) and name.strip():
                    clean_name = name.strip().lower()
                    skills_counter[clean_name] += 1
                    has_extracted = True

            # If no extracted_skills, try ai_score.skill_details
            if not has_extracted:
                ai = app.get("ai_score") or {}
                skill_details = ai.get("skill_details") or []
                for s in skill_details:
                    name = None
                    if isinstance(s, dict):
                        name = s.get("skill")
                    elif isinstance(s, str):
                        name = s
                    if name and isinstance(name, str) and name.strip():
                        clean_name = name.strip().lower()
                        skills_counter[clean_name] += 1

        # Fallback to job requirements if no candidate skills found yet
        if not skills_counter and jobs:
            full_jobs = await JobRepository.find_many({"company_id": company_id}, projection={"required_skills": 1, "preferred_skills": 1}, limit=50)
            for j in full_jobs:
                for req in (j.get("required_skills") or []):
                    if isinstance(req, str) and req.strip():
                        skills_counter[req.strip().lower()] += 1
                for pref in (j.get("preferred_skills") or []):
                    if isinstance(pref, str) and pref.strip():
                        skills_counter[pref.strip().lower()] += 1

        skill_formatting_map = {
            "react": "React",
            "reactjs": "ReactJS",
            "node.js": "Node.js",
            "nodejs": "Node.js",
            "typescript": "TypeScript",
            "javascript": "JavaScript",
            "python": "Python",
            "docker": "Docker",
            "kubernetes": "Kubernetes",
            "aws": "AWS",
            "azure": "Azure",
            "gcp": "GCP",
            "sql": "SQL",
            "postgresql": "PostgreSQL",
            "mongodb": "MongoDB",
            "redis": "Redis",
            "restful api": "RESTful API",
            "rest api": "REST API",
            "graphql": "GraphQL",
            "next.js": "Next.js",
            "nextjs": "Next.js",
            "vue.js": "Vue.js",
            "vuejs": "Vue.js",
            "angular": "Angular",
            "html": "HTML",
            "css": "CSS",
            "tailwind css": "Tailwind CSS",
            "tailwind": "Tailwind CSS",
            "git": "Git",
            "ci/cd": "CI/CD",
            "devops": "DevOps",
            "microservices": "Microservices",
            "agile": "Agile/Scrum",
            "scrum": "Scrum",
            "figma": "Figma",
            "ui/ux": "UI/UX",
        }

        skills_word_cloud = []
        for raw_k, count in skills_counter.most_common(16):
            formatted_name = skill_formatting_map.get(raw_k, raw_k.title())
            skills_word_cloud.append({
                "text": formatted_name,
                "value": count
            })
        
        # 5. Education Levels (Real Data)
        edu_pipeline = [
            {"$match": {"job_id": {"$in": job_ids}, "deleted_at": None, "applied_at": {"$gte": thirty_days_ago}}},
            {"$group": {"_id": "$cv_snapshot.education_level", "count": {"$sum": 1}}}
        ]
        raw_edu = await ApplicationRepository.aggregate_applications(edu_pipeline)
        education_reasons_chart = []
        edu_colors = ["var(--color-info-500)", "var(--color-success-500)", "var(--color-warning-500)", "var(--color-primary-500)"]
        for idx, item in enumerate(raw_edu):
            lvl = item.get("_id") or "Không rõ"
            education_reasons_chart.append({"name": lvl, "value": item["count"], "color": edu_colors[idx % len(edu_colors)]})
        
        # 6. Apply Time Heatmap (Real Data using $hour and $dayOfWeek)
        apply_time_heatmap = []
        days = ["CN", "T2", "T3", "T4", "T5", "T6", "T7"]
        shifts = ["Đêm (0-6h)", "Sáng (6-12h)", "Chiều (12-18h)", "Tối (18-24h)"]
        
        for d in days:
            for s in shifts:
                apply_time_heatmap.append({"day": d, "shift": s, "value": 0})
                
        heatmap_pipeline = [
            {"$match": {"job_id": {"$in": job_ids}, "deleted_at": None, "applied_at": {"$gte": thirty_days_ago}}},
            {"$project": {
                "dayOfWeek": {"$dayOfWeek": "$applied_at"},
                "hour": {"$hour": "$applied_at"}
            }},
            {"$group": {
                "_id": {"day": "$dayOfWeek", "hour": "$hour"},
                "count": {"$sum": 1}
            }}
        ]
        raw_heatmap = await ApplicationRepository.aggregate_applications(heatmap_pipeline)
        
        for item in raw_heatmap:
            _id = item.get("_id")
            count = item.get("count", 0)
            if not _id: continue
            
            day_idx = _id.get("day", 1) - 1 # 1 is Sunday
            hour = _id.get("hour", 0)
            
            day_label = days[day_idx]
            shift_label = "Đêm (0-6h)"
            if 6 <= hour < 12: shift_label = "Sáng (6-12h)"
            elif 12 <= hour < 18: shift_label = "Chiều (12-18h)"
            elif 18 <= hour <= 23: shift_label = "Tối (18-24h)"
            
            for cell in apply_time_heatmap:
                if cell["day"] == day_label and cell["shift"] == shift_label:
                    cell["value"] += count

        
        # Experience Distribution (Moved from Dashboard)
        exp_pipeline = [
            {"$match": {"job_id": {"$in": job_ids}, "deleted_at": None, "applied_at": {"$gte": thirty_days_ago}}},
            {"$group": {"_id": "$cv_snapshot.years_of_experience", "count": {"$sum": 1}}},
            {"$sort": {"_id": 1}}
        ]
        raw_exp = await ApplicationRepository.aggregate_applications(exp_pipeline)
        exp_chart = []
        colors = ["var(--color-slate-400)", "var(--color-primary-500)", "var(--color-info-500)", "var(--color-warning-500)", "var(--color-success-500)"]
        for idx, item in enumerate(raw_exp):
            val = item.get("_id") or 0
            label = "Mới tốt nghiệp" if val == 0 else f"{val} năm kinh nghiệm"
            exp_chart.append({"name": label, "value": item["count"], "color": colors[idx % len(colors)]})

        # 7. Real Source ROI
        source_pipeline = [
            {"$match": {"job_id": {"$in": job_ids}, "deleted_at": None}},
            {"$group": {
                "_id": "$source", 
                "value": {"$sum": 1}, 
                "hired": {"$sum": {"$cond": [{"$eq": ["$status", ApplicationStatus.HIRED.value]}, 1, 0]}}
            }},
            {"$sort": {"value": -1}}
        ]
        raw_source = await ApplicationRepository.aggregate_applications(source_pipeline)
        source_roi = []
        source_colors = ["var(--color-primary-500)", "var(--color-info-500)", "var(--color-success-500)", "var(--color-warning-500)", "var(--color-slate-400)"]
        for idx, item in enumerate(raw_source):
            src_val = item.get("_id") or "Khác"
            source_roi.append({
                "name": src_val.capitalize() if isinstance(src_val, str) else src_val,
                "value": item["value"],
                "hired": item["hired"],
                "color": source_colors[idx % len(source_colors)]
            })

        # 8. Real Time to Hire (days)
        time_pipeline = [
            {"$match": {"job_id": {"$in": job_ids}, "deleted_at": None, "status": ApplicationStatus.HIRED.value}},
            {"$project": {
                "month": {"$dateToString": {"format": "%m", "date": "$applied_at"}},
                "diff_ms": {"$subtract": ["$updated_at", "$applied_at"]}
            }},
            {"$group": {
                "_id": "$month",
                "avg_ms": {"$avg": "$diff_ms"}
            }},
            {"$sort": {"_id": 1}}
        ]
        raw_time = await ApplicationRepository.aggregate_applications(time_pipeline)
        time_to_hire = []
        for item in raw_time:
            days = item["avg_ms"] / (1000 * 60 * 60 * 24) if item["avg_ms"] else 0
            month_str = item.get("_id")
            if month_str:
                time_to_hire.append({"date": f"Tháng {month_str}", "days": round(days, 1)})

        # 9. Real Knockout Analysis
        knockout_pipeline = [
            {"$match": {"company_id": company_id, "status": ApplicationStatus.REJECTED.value, "deleted_at": None}},
            {"$unwind": {"path": "$ai_score.skill_details", "preserveNullAndEmptyArrays": False}},
            {"$match": {"ai_score.skill_details.matched": False}},
            {"$group": {"_id": "$ai_score.skill_details.skill", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}},
            {"$limit": 5}
        ]
        knockout_results = await ApplicationRepository.aggregate_applications(knockout_pipeline)
        knockout_analysis = []
        colors = ["var(--color-rose-500)", "var(--color-orange-500)", "var(--color-warning-500)", "var(--color-amber-500)", "var(--color-yellow-500)"]
        for i, k in enumerate(knockout_results):
            if k["_id"]:
                knockout_analysis.append({
                    "name": k["_id"],
                    "value": k["count"],
                    "color": colors[i % len(colors)]
                })

        
        # Experience Distribution (Moved from Dashboard)
        exp_pipeline = [
            {"$match": {"job_id": {"$in": job_ids}, "deleted_at": None, "applied_at": {"$gte": thirty_days_ago}}},
            {"$group": {"_id": "$cv_snapshot.years_of_experience", "count": {"$sum": 1}}},
            {"$sort": {"_id": 1}}
        ]
        raw_exp = await ApplicationRepository.aggregate_applications(exp_pipeline)
        exp_chart = []
        colors = ["var(--color-slate-400)", "var(--color-primary-500)", "var(--color-info-500)", "var(--color-warning-500)", "var(--color-success-500)"]
        for idx, item in enumerate(raw_exp):
            val = item.get("_id") or 0
            label = "Mới tốt nghiệp" if val == 0 else f"{val} năm kinh nghiệm"
            exp_chart.append({"name": label, "value": item["count"], "color": colors[idx % len(colors)]})

        # 7. Real Source ROI
        source_pipeline = [
            {"$match": {"job_id": {"$in": job_ids}, "deleted_at": None}},
            {"$group": {
                "_id": "$source", 
                "value": {"$sum": 1}, 
                "hired": {"$sum": {"$cond": [{"$eq": ["$status", ApplicationStatus.HIRED.value]}, 1, 0]}}
            }},
            {"$sort": {"value": -1}}
        ]
        raw_source = await ApplicationRepository.aggregate_applications(source_pipeline)
        source_roi = []
        source_colors = ["var(--color-primary-500)", "var(--color-info-500)", "var(--color-success-500)", "var(--color-warning-500)", "var(--color-slate-400)"]
        for idx, item in enumerate(raw_source):
            src_val = item.get("_id") or "Khác"
            source_roi.append({
                "name": src_val.capitalize() if isinstance(src_val, str) else src_val,
                "value": item["value"],
                "hired": item["hired"],
                "color": source_colors[idx % len(source_colors)]
            })

        # 8. Real Time to Hire (days)
        time_pipeline = [
            {"$match": {"job_id": {"$in": job_ids}, "deleted_at": None, "status": ApplicationStatus.HIRED.value}},
            {"$project": {
                "month": {"$dateToString": {"format": "%m", "date": "$applied_at"}},
                "diff_ms": {"$subtract": ["$updated_at", "$applied_at"]}
            }},
            {"$group": {
                "_id": "$month",
                "avg_ms": {"$avg": "$diff_ms"}
            }},
            {"$sort": {"_id": 1}}
        ]
        raw_time = await ApplicationRepository.aggregate_applications(time_pipeline)
        time_to_hire = []
        for item in raw_time:
            days = item["avg_ms"] / (1000 * 60 * 60 * 24) if item["avg_ms"] else 0
            month_str = item.get("_id")
            if month_str:
                time_to_hire.append({"date": f"Tháng {month_str}", "days": round(days, 1)})

        # 9. Real Knockout Analysis
        knockout_pipeline = [
            {"$match": {"company_id": company_id, "status": ApplicationStatus.REJECTED.value, "deleted_at": None}},
            {"$unwind": {"path": "$ai_score.skill_details", "preserveNullAndEmptyArrays": False}},
            {"$match": {"ai_score.skill_details.matched": False}},
            {"$group": {"_id": "$ai_score.skill_details.skill", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}},
            {"$limit": 5}
        ]
        knockout_results = await ApplicationRepository.aggregate_applications(knockout_pipeline)
        knockout_analysis = []
        colors = ["var(--color-rose-500)", "var(--color-orange-500)", "var(--color-warning-500)", "var(--color-amber-500)", "var(--color-yellow-500)"]
        for i, k in enumerate(knockout_results):
            if k["_id"]:
                knockout_analysis.append({
                    "name": k["_id"],
                    "value": k["count"],
                    "color": colors[i % len(colors)]
                })

        return {
            "is_pro_active": True,
            "data": {
                "funnel_chart": funnel_chart,
                "ai_score_distribution": score_chart,
                "applications_trend": trend_chart,
                "skills_word_cloud": skills_word_cloud,
                "education_reasons_chart": education_reasons_chart,
                "apply_time_heatmap": apply_time_heatmap,
                "experience_distribution": exp_chart,
                "source_roi": source_roi,
                "time_to_hire": time_to_hire,
                "knockout_analysis": knockout_analysis,
                
                "source_roi": source_roi,
                "time_to_hire": time_to_hire,
                "knockout_analysis": knockout_analysis
            }
        }

    @classmethod
    async def get_admin_dashboard_metrics(cls, days: int = 30) -> Dict[str, Any]:
        now = datetime.now(timezone.utc)
        
        if days >= 3650:
            days = 3650
            
        time_ago = now - timedelta(days=days)
        
        total_users = await UserRepository.count_documents({"deleted_at": None})
        new_users = await UserRepository.count_documents({"deleted_at": None, "created_at": {"$gte": time_ago}})
        
        total_companies = await CompanyRepository.count_documents({"deleted_at": None})
        verified_companies = await CompanyRepository.count_documents({"deleted_at": None, "status": CompanyStatus.VERIFIED.value})
        pending_companies = await CompanyRepository.count_documents({"deleted_at": None, "status": CompanyStatus.PENDING_VERIFICATION.value})
        
        total_jobs = await JobRepository.count_documents({"deleted_at": None, "status": JobStatus.OPEN.value})
        new_jobs = await JobRepository.count_documents({"deleted_at": None, "created_at": {"$gte": time_ago}})

        from app.repositories.application_repository import ApplicationRepository
        total_cvs = await ApplicationRepository.count_documents({"deleted_at": None})
        new_cvs = await ApplicationRepository.count_documents({"deleted_at": None, "applied_at": {"$gte": time_ago}})

        pending_companies_list = await CompanyRepository.find_many(
            {"deleted_at": None, "status": CompanyStatus.PENDING_VERIFICATION.value},
            limit=10,
            sort=[("created_at", -1)]
        )
        recent_pending_companies = []
        for c in pending_companies_list:
            created_at_val = c.get("created_at")
            created_at_str = created_at_val.isoformat() if isinstance(created_at_val, datetime) else (str(created_at_val) if created_at_val else None)
            comp_id_val = str(c.get("id") or c.get("_id") or "")
            recent_pending_companies.append({
                "id": comp_id_val,
                "_id": comp_id_val,
                "name": c.get("name", "Chưa cập nhật"),
                "logo_url": c.get("logo_url"),
                "tax_code": c.get("tax_code", ""),
                "created_at": created_at_str
            })

        return {
            "overview_stats": {
                "total_users": {"value": total_users, "trend": new_users},
                "total_companies": {"value": total_companies, "trend": verified_companies},
                "pending_kyc": {"value": pending_companies, "trend": 0},
                "active_jobs": {"value": total_jobs, "trend": new_jobs},
                "total_cvs": {"value": total_cvs, "trend": new_cvs},
                "system_health": {"value": "100%", "trend": "OK"}
            },
            "recent_pending_companies": recent_pending_companies
        }


    @classmethod
    async def get_applicant_dashboard_metrics(cls, user_id: str) -> Dict[str, Any]:
        apps = await ApplicationRepository.find_many({"applicant_user_id": user_id, "deleted_at": None})
        
        # 1. Funnel Chart
        funnel_dict = {}
        for app in apps:
            status = app.get("status", ApplicationStatus.NEW.value)
            funnel_dict[status] = funnel_dict.get(status, 0) + 1
            
        funnel_chart = [
            {"name": "Mới nộp", "value": funnel_dict.get(ApplicationStatus.NEW.value, 0), "fill": "var(--color-info-500)"},
            {"name": "Đang xem xét", "value": funnel_dict.get(ApplicationStatus.REVIEWING.value, 0), "fill": "var(--color-warning-500)"},
            {"name": "Phỏng vấn", "value": funnel_dict.get(ApplicationStatus.INTERVIEW.value, 0), "fill": "var(--color-primary-500)"},
            {"name": "Offer", "value": funnel_dict.get(ApplicationStatus.OFFERED.value, 0), "fill": "var(--color-rose-500)"},
            {"name": "Trúng tuyển", "value": funnel_dict.get(ApplicationStatus.HIRED.value, 0), "fill": "var(--color-success-500)"},
            {"name": "Từ chối", "value": funnel_dict.get(ApplicationStatus.REJECTED.value, 0), "fill": "var(--color-error-500)"},
            {"name": "Rút lui", "value": funnel_dict.get(ApplicationStatus.WITHDRAWN.value, 0), "fill": "var(--color-slate-500)"},
            {"name": "Hết hạn", "value": funnel_dict.get(ApplicationStatus.EXPIRED.value, 0), "fill": "var(--color-slate-600)"}
        ]
        
        # Remove empty stages if total apps is > 0
        if apps:
            funnel_chart = [f for f in funnel_chart if f["value"] > 0]


        # 2. AI Score History Radar
        ai_scores = []
        for app in apps[-5:]:
            score = app.get("ai_score", {})
            ai_scores.append(score.get("total_score", 0))
            
        skill_gap_radar = [
            {"subject": "Kỹ năng (Skills)", "A": 0, "fullMark": 100},
            {"subject": "Kinh nghiệm (Exp)", "A": 0, "fullMark": 100},
            {"subject": "Học vấn (Edu)", "A": 0, "fullMark": 100},
            {"subject": "Ngữ nghĩa (NLP)", "A": 0, "fullMark": 100},
        ]
        
        if apps:
            total_skills, total_exp, total_edu, total_nlp = 0, 0, 0, 0
            for app in apps:
                s = app.get("ai_score", {})
                sb = s.get("score_breakdown", {})
                # It might be stored flat or nested
                total_skills += sb.get("skills_score", 0)
                total_exp += sb.get("experience_score", 0)
                total_edu += sb.get("education_score", 0)
                total_nlp += sb.get("nlp_score", 0)
            skill_gap_radar[0]["A"] = round(total_skills / len(apps), 1)
            skill_gap_radar[1]["A"] = round(total_exp / len(apps), 1)
            skill_gap_radar[2]["A"] = round(total_edu / len(apps), 1)
            skill_gap_radar[3]["A"] = round(total_nlp / len(apps), 1)

        # 3. Application Activity Trend
        now = datetime.now(timezone.utc)
        activity_chart = []
        for i in range(13, -1, -1):
            date_str = (now - timedelta(days=i)).strftime("%d/%m")
            activity_chart.append({"date": date_str, "applied": 0})

        raw_apps = await ApplicationRepository.aggregate_applications([
            {"$match": {"applicant_user_id": user_id, "deleted_at": None, "applied_at": {"$gte": now - timedelta(days=14)}}},
            {"$group": {"_id": {"$dateToString": {"format": "%d/%m", "date": "$applied_at"}}, "count": {"$sum": 1}}}
        ])
        app_dict = {item.get("_id"): item["count"] for item in raw_apps}
        for day in activity_chart:
            day["applied"] = app_dict.get(day["date"], 0)


        raw_job_status = await JobRepository.aggregate_jobs([
            {"$match": {"deleted_at": None}},
            {"$group": {"_id": "$status", "count": {"$sum": 1}}}
        ])
        job_status_chart = []
        for item in raw_job_status:
            status = item.get("_id")
            count = item["count"]
            if status == "open":
                job_status_chart.append({"name": "Đang mở", "value": count, "color": "var(--color-success-500)"})
            elif status == "closed":
                job_status_chart.append({"name": "Đã đóng", "value": count, "color": "var(--color-error-500)"})
            elif status == "draft":
                job_status_chart.append({"name": "Bản nháp", "value": count, "color": "var(--color-warning-500)"})
            else:
                job_status_chart.append({"name": "Khác", "value": count, "color": "#94a3b8"})

        return {
            "charts": {
                "funnel": funnel_chart,
                "ai_radar": skill_gap_radar,
                "activity_trend": activity_chart
            }
        }

    @classmethod
    async def get_admin_system_analytics(cls, days: int = 14) -> Dict[str, Any]:
        now = datetime.now(timezone.utc)
        
        if days >= 3650:
            oldest_user = await UserRepository.find_many({"deleted_at": None}, sort=[("created_at", 1)], limit=1)
            oldest_company = await CompanyRepository.find_many({"deleted_at": None}, sort=[("created_at", 1)], limit=1)
            
            oldest_dates = []
            if oldest_user and "created_at" in oldest_user[0]:
                oldest_dates.append(oldest_user[0]["created_at"])
            if oldest_company and "created_at" in oldest_company[0]:
                oldest_dates.append(oldest_company[0]["created_at"])
                
            if oldest_dates:
                oldest_date = min(oldest_dates)
                if oldest_date.tzinfo is None:
                    oldest_date = oldest_date.replace(tzinfo=timezone.utc)
                diff = (now - oldest_date).days + 1
                days = min(diff, 9999)
            else:
                days = 30
        
        # Helper for dates
        date_labels = []
        for i in range(days - 1, -1, -1):
            day_obj = now - timedelta(days=i)
            mongo_date = day_obj.strftime("%Y-%m-%d")
            display_date = day_obj.strftime("%d/%m/%Y" if days > 90 else "%d/%m")
            date_labels.append({"mongo_date": mongo_date, "date": display_date})

        # 1. Company Status
        raw_company_status = await CompanyRepository.aggregate_companies([
            {"$match": {"deleted_at": None}},
            {"$group": {"_id": "$status", "count": {"$sum": 1}}}
        ])
        status_chart = []
        for item in raw_company_status:
            status = item.get("_id")
            count = item["count"]
            if status == CompanyStatus.VERIFIED.value:
                status_chart.append({"name": "Đã duyệt", "value": count, "color": "var(--color-success-500)"})
            elif status == CompanyStatus.PENDING_VERIFICATION.value:
                status_chart.append({"name": "Chờ duyệt", "value": count, "color": "var(--color-warning-500)"})
            elif status == CompanyStatus.REJECTED.value:
                status_chart.append({"name": "Từ chối", "value": count, "color": "var(--color-error-500)"})
            elif status == CompanyStatus.SUSPENDED.value:
                status_chart.append({"name": "Tạm khóa", "value": count, "color": "#64748b"})

        # 2. Growth Chart (Users & Companies)
        raw_users = await UserRepository.aggregate_users([
            {"$match": {"deleted_at": None, "created_at": {"$gte": now - timedelta(days=days)}}},
            {"$group": {"_id": {"$dateToString": {"format": "%Y-%m-%d", "date": "$created_at"}}, "count": {"$sum": 1}}}
        ])
        user_dict = {item.get("_id"): item["count"] for item in raw_users}

        raw_companies = await CompanyRepository.aggregate_companies([
            {"$match": {"deleted_at": None, "created_at": {"$gte": now - timedelta(days=days)}}},
            {"$group": {"_id": {"$dateToString": {"format": "%Y-%m-%d", "date": "$created_at"}}, "count": {"$sum": 1}}}
        ])
        comp_dict = {item.get("_id"): item["count"] for item in raw_companies}

        growth_chart = []
        for day in date_labels:
            m_date = day["mongo_date"]
            growth_chart.append({
                "date": day["date"],
                "users": user_dict.get(m_date, 0),
                "companies": comp_dict.get(m_date, 0)
            })

        # 3. Roles Distribution
        raw_roles = await UserRepository.aggregate_users([
            {"$match": {"deleted_at": None}},
            {"$group": {"_id": "$role", "count": {"$sum": 1}}}
        ])
        role_chart = []
        role_map = {"applicant": "Ứng viên", "hr_owner": "HR Admin", "hr_member": "HR Member", "admin": "System Admin"}
        role_colors = ["var(--color-primary-500)", "var(--color-info-500)", "var(--color-success-500)", "var(--color-warning-500)"]
        for idx, item in enumerate(raw_roles):
            role_id = item.get("_id") or "applicant"
            role_chart.append({
                "name": role_map.get(role_id, role_id),
                "value": item["count"],
                "color": role_colors[idx % len(role_colors)]
            })

        # 4. Jobs Over Time & Jobs By Industry
        from app.repositories.job_repository import JobRepository
        raw_jobs_time = await JobRepository.aggregate_jobs([
            {"$match": {"deleted_at": None, "created_at": {"$gte": now - timedelta(days=days)}}},
            {"$group": {"_id": {"$dateToString": {"format": "%Y-%m-%d", "date": "$created_at"}}, "count": {"$sum": 1}}}
        ])
        job_time_dict = {item.get("_id"): item["count"] for item in raw_jobs_time}
        
        job_trend_chart = []
        for day in date_labels:
            job_trend_chart.append({
                "date": day["date"],
                "jobs": job_time_dict.get(day["mongo_date"], 0)
            })

        raw_industries = await JobRepository.aggregate_jobs([
            {"$match": {"deleted_at": None}},
            {"$group": {"_id": "$industry", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}},
            {"$limit": 7}
        ])
        jobs_by_industry_chart = []
        ind_colors = ["var(--color-primary-500)", "var(--color-info-500)", "var(--color-success-500)", "var(--color-warning-500)", "var(--color-error-500)", "#8b5cf6", "#ec4899"]
        for idx, item in enumerate(raw_industries):
            ind = item.get("_id") or "Khác"
            if isinstance(ind, list): ind = ind[0] if len(ind) > 0 else "Khác"
            jobs_by_industry_chart.append({"name": ind, "value": item["count"], "color": ind_colors[idx % len(ind_colors)]})

        # 5. Top 10 Skills
        raw_skills = await JobRepository.aggregate_jobs([
            {"$match": {"deleted_at": None}},
            {"$unwind": "$required_skills"},
            {"$group": {"_id": "$required_skills.name", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}},
            {"$limit": 10}
        ])
        skills_chart = []
        for idx, item in enumerate(raw_skills):
            skills_chart.append({
                "name": item.get("_id", "Unknown"),
                "value": item["count"],
                "color": "var(--color-info-500)"
            })

        # 6. Applications Load & Funnel
        from app.repositories.application_repository import ApplicationRepository
        raw_apps_time = await ApplicationRepository.aggregate_applications([
            {"$match": {"deleted_at": None, "applied_at": {"$gte": now - timedelta(days=days)}}},
            {"$group": {"_id": {"$dateToString": {"format": "%Y-%m-%d", "date": "$applied_at"}}, "count": {"$sum": 1}}}
        ])
        app_time_dict = {item.get("_id"): item["count"] for item in raw_apps_time}
        
        system_load_chart = []
        for day in date_labels:
            system_load_chart.append({
                "date": day["date"],
                "cv_received": app_time_dict.get(day["mongo_date"], 0)
            })
            
        raw_app_status = await ApplicationRepository.aggregate_applications([
            {"$match": {"deleted_at": None, "applied_at": {"$gte": now - timedelta(days=days)}}},
            {"$group": {"_id": "$status", "count": {"$sum": 1}}}
        ])
        app_status_dict = {item.get("_id"): item["count"] for item in raw_app_status}
        
        app_funnel_chart = [
            {"name": "Mới nộp", "value": app_status_dict.get(ApplicationStatus.NEW.value, 0), "color": "#0ea5e9"},
            {"name": "Đang xem xét", "value": app_status_dict.get(ApplicationStatus.REVIEWING.value, 0), "color": "#f59e0b"},
            {"name": "Phỏng vấn", "value": app_status_dict.get(ApplicationStatus.INTERVIEW.value, 0), "color": "#2563eb"},
            {"name": "Offer", "value": app_status_dict.get(ApplicationStatus.OFFERED.value, 0), "color": "#f43f5e"},
            {"name": "Trúng tuyển", "value": app_status_dict.get(ApplicationStatus.HIRED.value, 0), "color": "#10b981"},
            {"name": "Từ chối", "value": app_status_dict.get(ApplicationStatus.REJECTED.value, 0), "color": "#ef4444"},
            {"name": "Rút lui", "value": app_status_dict.get(ApplicationStatus.WITHDRAWN.value, 0), "color": "#64748b"},
            {"name": "Hết hạn", "value": app_status_dict.get(ApplicationStatus.EXPIRED.value, 0), "color": "#475569"}
        ]


        # 7. Subscriptions
        from app.repositories.subscription_plan_repository import SubscriptionPlanRepository
        from app.database.config import get_db, Collections
        plans = await SubscriptionPlanRepository.find_many()
        plan_dict = {str(p["id"]): p["name"] for p in plans}
        db = get_db()
        # Đếm theo subscription đang active; còn lại là gói Miễn phí
        raw_active_tiers = await db[Collections.SUBSCRIPTIONS].aggregate([
            {"$match": {"status": "active", "$or": [{"period_end": None}, {"period_end": {"$gt": now}}]}},
            {"$group": {"_id": "$plan_id", "count": {"$sum": 1}}}
        ]).to_list(length=100)
        total_owners = await db[Collections.COMPANIES].count_documents({"deleted_at": None}) \
            + await db[Collections.APPLICANT_PROFILES].count_documents({"deleted_at": None})
        tier_counts = {item["_id"]: item["count"] for item in raw_active_tiers}
        tier_counts[None] = max(total_owners - sum(tier_counts.values()), 0)
        subscription_tier_chart = []
        pie_colors = ["#94a3b8", "#3b82f6", "#8b5cf6", "#ec4899", "#f59e0b", "#10b981", "#ef4444", "#06b6d4"]
        for plan_id, count in tier_counts.items():
            label = "Gói Miễn Phí" if not plan_id else plan_dict.get(str(plan_id), "Gói Trả Phí")
            found = False
            for tier in subscription_tier_chart:
                if tier["name"] == label:
                    tier["value"] += count
                    found = True
                    break
            if not found:
                color = pie_colors[0] if label == "Gói Miễn Phí" else pie_colors[(len(subscription_tier_chart) % (len(pie_colors) - 1)) + 1]
                subscription_tier_chart.append({"name": label, "value": count, "color": color})

        # 8. Support Tickets
        from app.repositories.support_ticket_repository import SupportTicketRepository
        raw_tickets_time = await SupportTicketRepository.aggregate_tickets([
            {"$match": {"deleted_at": None, "created_at": {"$gte": now - timedelta(days=days)}}},
            {"$group": {"_id": {"$dateToString": {"format": "%Y-%m-%d", "date": "$created_at"}}, "count": {"$sum": 1}}}
        ])
        ticket_time_dict = {item.get("_id"): item["count"] for item in raw_tickets_time}
        
        ticket_trend_chart = []
        for day in date_labels:
            ticket_trend_chart.append({
                "date": day["date"],
                "tickets": ticket_time_dict.get(day["mongo_date"], 0)
            })

        raw_ticket_status = await SupportTicketRepository.aggregate_tickets([
            {"$match": {"deleted_at": None, "created_at": {"$gte": now - timedelta(days=days)}}},
            {"$group": {"_id": "$status", "count": {"$sum": 1}}}
        ])
        
        status_config = {
            "open": {"name": "Mở", "color": "var(--color-error-500)"},
            "in_progress": {"name": "Đang xử lý", "color": "var(--color-warning-500)"},
            "waiting_for_user": {"name": "Chờ phản hồi", "color": "var(--color-info-500)"},
            "resolved": {"name": "Đã giải quyết", "color": "var(--color-success-500)"},
            "closed": {"name": "Đã đóng", "color": "#94a3b8"}
        }

        status_grouped = {}
        for item in raw_ticket_status:
            s_raw = item.get("_id")
            count = item["count"]
            cfg = status_config.get(s_raw, {"name": "Khác", "color": "#cbd5e1"})
            lbl = cfg["name"]
            if lbl not in status_grouped:
                status_grouped[lbl] = {"value": 0, "color": cfg["color"]}
            status_grouped[lbl]["value"] += count

        ticket_status_chart = [
            {"name": name, "value": data["value"], "color": data["color"]}
            for name, data in status_grouped.items()
        ]


        raw_job_status = await JobRepository.aggregate_jobs([
            {"$match": {"deleted_at": None}},
            {"$group": {"_id": "$status", "count": {"$sum": 1}}}
        ])
        job_status_chart = []
        for item in raw_job_status:
            status = item.get("_id")
            count = item["count"]
            if status == "open":
                job_status_chart.append({"name": "Đang mở", "value": count, "color": "var(--color-success-500)"})
            elif status == "closed":
                job_status_chart.append({"name": "Đã đóng", "value": count, "color": "var(--color-error-500)"})
            elif status == "draft":
                job_status_chart.append({"name": "Bản nháp", "value": count, "color": "var(--color-warning-500)"})
            else:
                job_status_chart.append({"name": "Khác", "value": count, "color": "#94a3b8"})

        return {
            "charts": {
                "growth_trend": growth_chart,
                "role_distribution": role_chart,
                "company_status": status_chart,
                "job_trend": job_trend_chart,
                "jobs_by_industry": jobs_by_industry_chart,
                "top_skills": skills_chart,
                "system_load": system_load_chart,
                "app_funnel": app_funnel_chart,
                "subscription_tier": subscription_tier_chart,
                "ticket_trend": ticket_trend_chart,
                "ticket_status": ticket_status_chart,
                "job_status": job_status_chart
            }
        }


