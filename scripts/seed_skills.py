import os
import csv
import asyncio
from app.database.config import db_instance, connect_to_mongo, close_mongo_connection
from app.repositories.skill_repository import SkillRepository
from app.database.config import Collections


def load_skill_rows(skills_folder: str) -> list:
    """Read data/skills/<industry>/*.csv. The industry code is the FOLDER name
    (e.g. "customer_service"), the same code used by jobs and by the industry weight
    profiles; the first CSV column ("CustomerService") is only a display label."""
    rows = []
    for industry_folder in sorted(os.listdir(skills_folder)):
        industry_path = os.path.join(skills_folder, industry_folder)
        if not os.path.isdir(industry_path): continue

        for filename in sorted(os.listdir(industry_path)):
            if not filename.endswith(".csv"): continue

            with open(os.path.join(industry_path, filename), encoding="utf-8") as f:
                reader = csv.reader(f)
                next(reader, None)

                for row in reader:
                    if len(row) < 3: continue
                    rows.append({
                        "industry": industry_folder.lower(),
                        "category": row[1].strip(),
                        "canonical_name": row[2].strip(),
                        "aliases": [v.strip().lower() for v in row[3:] if v.strip()],
                        "deleted_at": None
                    })
    return rows


async def seed_skills():
    await connect_to_mongo()
    
    BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    SKILLS_FOLDER = os.path.join(BASE_DIR, "data", "skills")
    
    await SkillRepository.delete_many({})
    
    inserted_count = 0
    for doc in load_skill_rows(SKILLS_FOLDER):
        await SkillRepository.create(doc)
        inserted_count += 1
                    
    print(f"Đã import thành công {inserted_count} kỹ năng vào MongoDB.")
    await close_mongo_connection()

if __name__ == "__main__":
    asyncio.run(seed_skills())
