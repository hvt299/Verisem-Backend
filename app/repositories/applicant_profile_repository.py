from app.database.config import Collections, get_db
from app.repositories.base_repository import BaseRepository
from typing import Optional, Dict, Any, List

class ApplicantProfileRepository(BaseRepository):
    collection_name = Collections.APPLICANT_PROFILES

    @classmethod
    async def get_by_user_id(cls, user_id: str, include_deleted: bool = False) -> Optional[Dict[str, Any]]:
        query = {"user_id": user_id}
        query = cls._apply_soft_delete(query, include_deleted)
        return await cls.find_one(query)

    @classmethod
    async def find_candidates_for_job(cls, job_data: dict, limit: int = 500) -> List[Dict[str, Any]]:
        match_query = {
            "deleted_at": None,
            "is_searchable": True,
            "hidden_from_company_ids": {"$ne": job_data.get("company_id")},
        }

        job_salary = job_data.get("salary")
        if job_salary and job_salary.get("max_salary"):
            max_salary_hr_can_pay = job_salary.get("max_salary")
            match_query["$or"] = [
                {"expected_salary_min": {"$exists": False}},
                {"expected_salary_min": None},
                {"expected_salary_min": {"$lte": max_salary_hr_can_pay}}
            ]

        job_work_mode = job_data.get("work_mode")
        job_employment_type = job_data.get("employment_type")
        
        if job_work_mode != "Remote" and job_employment_type != "Freelance":
            job_location = job_data.get("location")
            if job_location and job_location.get("province_id"):
                job_province = job_location.get("province_id")
                
                match_query["$and"] = match_query.get("$and", []) + [{
                    "$or": [
                        {"current_location.province_id": job_province},
                        {"preferred_locations.province_id": job_province},
                        {"willing_to_relocate": True}
                    ]
                }]

        # Plain queries instead of $lookup/let (same result, testable on mongomock). The CV used is
        # the profile's primary_cv_document_id, else the CV marked primary in the library, else the
        # newest one: the app never writes primary_cv_document_id (only the demo seed did), so a real
        # applicant who turned on "let employers find me" was never found.
        from bson import ObjectId
        db = get_db()
        profiles = await db[cls.collection_name].find(match_query).limit(limit).to_list(length=limit)
        user_ids = [p.get("user_id") for p in profiles if p.get("user_id")]
        if not user_ids:
            return []
        cv_fields = {"raw_text": 1, "cv_vector_ref": 1, "candidate_info": 1, "extracted_skills": 1,
                     "display_name": 1, "file_url": 1, "owner_user_id": 1, "is_primary": 1, "created_at": 1}
        cvs = await db[Collections.CVS].find(
            {"owner_user_id": {"$in": user_ids}, "deleted_at": None}, cv_fields
        ).to_list(length=None)
        by_id = {str(c["_id"]): c for c in cvs}
        by_owner: dict = {}
        for c in cvs:
            by_owner.setdefault(c.get("owner_user_id"), []).append(c)

        def pick(profile):
            chosen = by_id.get(str(profile.get("primary_cv_document_id") or ""))
            if chosen and chosen.get("owner_user_id") == profile.get("user_id"):
                return chosen
            own = by_owner.get(profile.get("user_id")) or []
            primary = [c for c in own if c.get("is_primary")]
            pool = primary or own
            return max(pool, key=lambda c: (c.get("created_at") is not None, c.get("created_at") or 0, str(c["_id"])), default=None)

        result = []
        for profile in profiles:
            cv = pick(profile)
            if cv:
                result.append({**profile, "cv_data": {**cv, "id": str(cv["_id"])}})
        return result
