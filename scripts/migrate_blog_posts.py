"""
Move the articles written before 31/12/2026 to the new fields (status, published_at, cover, author).

What it does to each post without `status`:
  - status from is_published, published_at from created_at (the only date there is);
  - cover from banner_url or thumbnail_url, author from author_name;
  - author_role and author_bio are kept only when they are not the texts the seed made up;
  - at most one post stays featured: the newest published one.
It only adds fields. The old ones stay, because the version on `main` reads the same database.
With --reset-views the posts of the seed (no created_by_admin_id) start again from 0 views: their
numbers were made up. Running it twice changes nothing the second time.

Usage (from Verisem-Backend/):
  venv\\Scripts\\python.exe -B scripts\\migrate_blog_posts.py                          # dry run
  venv\\Scripts\\python.exe -B scripts\\migrate_blog_posts.py --apply [--reset-views]  # write
Take a backup (scripts/backup_collections.py) before --apply.
"""
import argparse
import asyncio
import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # Verisem-Backend/
sys.path.insert(0, BASE_DIR)

SEED_BIO = "Đội ngũ"  # every bio of the seed starts with it
SEED_ROLES = ("chuyên gia", "cố vấn", "kỹ sư", "nhà phân tích", "ban biên tập")


async def migrate_blog_posts(db, apply: bool = False, reset_views: bool = False) -> dict:
    from app.services.blog import missing, present
    posts = await db.blog_posts.find({}).sort("created_at", -1).to_list(None)
    old = [p for p in posts if not p.get("status")]
    featured = next((p["_id"] for p in posts if p.get("is_featured") and (p.get("status") or p.get("is_published")) not in (False, None, "draft", "archived")), None)
    report = {"posts": len(posts), "to_move": len(old), "written": 0, "unfeatured": [], "views_reset": [], "roles_dropped": 0, "lacking": {}}
    for post in old:
        view = present(post)
        role, bio = (post.get("author_role") or "").strip(), (post.get("author_bio") or "").strip()
        if role.lower().startswith(SEED_ROLES):
            role, report["roles_dropped"] = "", report["roles_dropped"] + 1
        changes = {"status": "published" if post.get("is_published") else "draft", "published_at": view["published_at"], "cover": view["cover"],
                   "author": {**view["author"], "role": role, "bio": "" if bio.startswith(SEED_BIO) else bio}}
        if post.get("is_featured") and post["_id"] != featured:
            changes["is_featured"] = False
            report["unfeatured"].append(post["slug"])
        if not post.get("created_by_admin_id") and post.get("view_count"):
            report["views_reset"].append((post["slug"], post["view_count"]))
            if reset_views:
                changes["view_count"] = 0
        report["lacking"][post["slug"]] = missing({**post, **changes})
        if apply:
            result = await db.blog_posts.update_one({"_id": post["_id"], "status": None}, {"$set": changes})
            report["written"] += result.modified_count
    return report


async def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    parser.add_argument("--apply", action="store_true", help="write (default: dry run)")
    parser.add_argument("--reset-views", action="store_true", help="posts of the seed start again from 0 views")
    args = parser.parse_args()
    from dotenv import load_dotenv
    from motor.motor_asyncio import AsyncIOMotorClient
    sys.stdout.reconfigure(encoding="utf-8")
    load_dotenv(os.path.join(BASE_DIR, ".env"))
    client = AsyncIOMotorClient(os.getenv("MONGO_URL"), tz_aware=True)
    r = await migrate_blog_posts(client.get_default_database(os.getenv("MONGO_DB_NAME", "verisem")), args.apply, args.reset_views)
    print(f"{r['posts']} posts, {r['to_move']} still have the old fields" + (f", {r['written']} written" if args.apply else " (dry run, nothing written)"))
    print(f"Made-up author titles not carried over: {r['roles_dropped']}")
    print(f"No longer featured: {r['unfeatured'] or 'none'}")
    print(f"Views of the seed {'set to 0' if args.reset_views else 'kept (use --reset-views to set them to 0)'}: " + ", ".join(f"{n}" for _, n in r["views_reset"]))
    print("Published posts lack these parts (they stay online, the page hides what is missing):")
    for slug, lacks in r["lacking"].items():
        if lacks:
            print(f"  {slug}: {', '.join(lacks)}")
    client.close()


if __name__ == "__main__":
    asyncio.run(main())
