from typing import List, Dict, Any, Optional
from datetime import datetime, timezone
import logging

from app.database.config import get_db, db_instance, Collections
from app.repositories.base_repository import BaseRepository

PUBLIC_LIST_CACHE_PREFIX = "cache:companies:public:list_v2"


async def invalidate_public_company_cache():
    """Drop the cached public company lists (GET /companies/public/list, 120 s TTL) so a company
    that is no longer verified disappears at once from the home page and /companies."""
    redis = db_instance.redis
    if not redis:
        return
    try:
        keys = [k async for k in redis.scan_iter(match=f"{PUBLIC_LIST_CACHE_PREFIX}*")]
        if keys:
            await redis.delete(*keys)
    except Exception as e:
        logging.getLogger(__name__).warning(f"Không xoá được cache danh sách công ty: {e}")


class CompanyRepository(BaseRepository):
    collection_name = Collections.COMPANIES

    @classmethod
    def _format_doc(cls, doc: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Without `hr_workspace`: company documents are sent to applicants, administrators and HR
        members as they are. app/services/company_workspace.py is the only reader."""
        doc = super()._format_doc(doc)
        if doc:
            doc.pop("hr_workspace", None)
        return doc

    # Every write may change what the public list shows (status, name, logo...).
    @classmethod
    async def update(cls, *args, **kwargs) -> int:
        n = await super().update(*args, **kwargs)
        await invalidate_public_company_cache()
        return n

    @classmethod
    async def update_custom(cls, *args, **kwargs) -> int:
        n = await super().update_custom(*args, **kwargs)
        await invalidate_public_company_cache()
        return n

    @classmethod
    async def update_many(cls, *args, **kwargs) -> int:
        n = await super().update_many(*args, **kwargs)
        await invalidate_public_company_cache()
        return n

    @classmethod
    async def delete_many(cls, query: dict) -> int:
        n = await super().delete_many(query)
        await invalidate_public_company_cache()
        return n

    @classmethod
    async def find_all_sorted(cls, query: dict = {}, limit: int = 500, include_deleted: bool = False) -> List[Dict[str, Any]]:
        db = get_db()
        query = cls._apply_soft_delete(query, include_deleted)
        cursor = db[cls.collection_name].find(query).sort("created_at", -1)
        if limit:
            cursor = cursor.limit(limit)
        return await cursor.to_list(length=limit)

    @classmethod
    async def aggregate_companies(cls, pipeline: list) -> List[Dict[str, Any]]:
        db = get_db()
        safe_pipeline = list(pipeline)

        if not safe_pipeline or "$match" not in safe_pipeline[0]:
            safe_pipeline.insert(0, {"$match": {"deleted_at": None}})
        elif "deleted_at" not in safe_pipeline[0]["$match"]:
            safe_pipeline[0]["$match"]["deleted_at"] = None

        return await db[cls.collection_name].aggregate(safe_pipeline).to_list(length=100)

    @classmethod
    async def delete(cls, doc_id: str, extra_query: Optional[dict] = None, hard_delete: bool = False) -> int:
        deleted_count = await super().delete(doc_id, extra_query, hard_delete)
        await invalidate_public_company_cache()
        
        if deleted_count > 0:
            db = get_db()
            job_query = {"company_id": doc_id}
            app_query = {"company_id": doc_id}
            
            if hard_delete:
                await db[Collections.JOBS].delete_many(job_query)
                await db[Collections.APPLICATIONS].delete_many(app_query)
            else:
                now = datetime.now(timezone.utc)
                await db[Collections.JOBS].update_many(job_query, {"$set": {"deleted_at": now}})
                await db[Collections.APPLICATIONS].update_many(app_query, {"$set": {"deleted_at": now}})
                
        return deleted_count
