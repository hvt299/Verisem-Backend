"""Career handbook: states, scheduling, slugs, what the public pages receive, and the move of the old posts."""
from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId

from tests.conftest import run

ADMIN, PUBLIC = "/api/v1/admin/blogs", "/api/v1/system/blogs"
IMG = "https://res.cloudinary.com/demo/image/upload/a.jpg"
FULL = {"title": "Viết CV kỹ sư", "category": "cv_writing", "summary": "Tóm tắt", "content_html": "<h2>Mở đầu</h2><p>Nội dung</p>", "tags": ["CV", "cv", "Kỹ sư"],
        "cover": {"url": IMG, "alt": "Bàn làm việc", "credit": "Unsplash"}}


def _now(**delta):
    return datetime.now(timezone.utc) + timedelta(**delta)


@pytest.fixture
def blog(client, make_user):
    from app.services import view_counter
    view_counter.reset()
    _, h = make_user("admin")

    class Blog:
        headers = h

        def new(self, **fields):
            r = client.post(ADMIN, headers=h, json={**FULL, **fields})
            assert r.status_code == 200, r.text
            return r.json()["data"]

        def act(self, action, *ids, **extra):
            r = client.post(f"{ADMIN}/actions", headers=h, json={"ids": list(ids), "action": action, **extra})
            assert r.status_code == 200, r.text
            return r.json()

        def live(self, **fields):
            post = self.new(**fields)
            self.act("publish", post["id"])
            return post

        def public(self, **params):
            return client.get(PUBLIC, params=params).json()

        def slugs(self, **params):
            return [p["slug"] for p in self.public(**params)["data"]]

        def patch(self, post, **fields):
            return client.patch(f"{ADMIN}/{post['id']}", headers=h, json=fields)
    return Blog()


def test_only_admins(client, make_user):
    _, h = make_user("hr_owner", str(ObjectId()))
    assert client.get(ADMIN, headers=h).status_code == 403
    assert client.post(ADMIN, headers=h, json=FULL).status_code == 403


def test_draft_then_publish(client, db, blog):
    draft = blog.new(summary="", cover=None)
    assert draft["state"] == "draft" and draft["missing"] == ["summary", "cover"] and draft["tags"] == ["CV", "Kỹ sư"] and draft["published_at"] is None
    assert blog.slugs() == [] and client.get(f"{PUBLIC}/{draft['slug']}").status_code == 404
    assert blog.act("publish", draft["id"])["skipped"][0]["missing"] == ["summary", "cover"]
    assert blog.patch(draft, summary="Tóm tắt", cover={"url": IMG}).json()["data"]["missing"] == ["cover_alt"]
    blog.patch(draft, cover=FULL["cover"])
    assert blog.act("publish", draft["id"])["done"] == [draft["id"]]
    row = blog.public()["data"][0]
    assert "content_html" not in row and row["cover"]["credit"] == "Unsplash" and row["published_at"]
    # A published post cannot lose a part readers rely on.
    r = blog.patch(draft, summary=" ")
    assert r.status_code == 422 and r.json()["detail"]["missing"] == ["summary"]
    # The earlier version of the app still finds it.
    doc = run(db.blog_posts.find_one({}))
    assert doc["is_published"] is True and doc["thumbnail_url"] == IMG


def test_scheduled_post_appears_by_itself(db, blog):
    post = blog.new()
    blog.act("publish", post["id"], at=_now(hours=2).isoformat())
    assert blog.slugs() == []
    assert run(db.blog_posts.find_one({}))["is_published"] is False
    run(db.blog_posts.update_one({}, {"$set": {"published_at": _now(minutes=-1)}}))
    assert blog.slugs() == [post["slug"]]


def test_schedule_can_be_cancelled(client, blog):
    post = blog.new()
    blog.act("publish", post["id"], at=_now(hours=2).isoformat())
    blog.act("draft", post["id"])
    now = client.get(f"{ADMIN}/{post['id']}", headers=blog.headers).json()["data"]
    assert now["state"] == "draft" and now["published_at"] is None and not now["slug_locked"]


def test_slug_is_unique_and_locked_after_publishing(db, blog):
    a, b = blog.new(), blog.new()
    assert (a["slug"], b["slug"]) == ("viet-cv-ky-su", "viet-cv-ky-su-2")
    assert blog.patch(b, slug="Đường dẫn riêng").json()["data"]["slug"] == "duong-dan-rieng"
    assert blog.patch(b, title="Tên khác").json()["data"]["slug"] == "duong-dan-rieng"
    blog.act("publish", b["id"])
    assert blog.patch(b, slug="khac").status_code == 400
    blog.act("draft", b["id"])
    assert blog.patch(b, slug="khac").status_code == 400  # the address was public once
    first = run(db.blog_posts.find_one({"slug": "duong-dan-rieng"}))["published_at"]
    blog.act("publish", b["id"])
    assert run(db.blog_posts.find_one({"slug": "duong-dan-rieng"}))["published_at"] == first  # not news again


def test_one_featured_post_shown_apart(blog):
    a, b, c = blog.live(title="A", is_featured=True), blog.live(title="B", is_featured=True), blog.live(title="C")
    page = blog.public()
    assert page["featured"]["slug"] == "b" and [p["slug"] for p in page["data"]] == ["c", "a"] and page["total"] == 2
    assert blog.public(page=2, limit=1)["featured"] is None and blog.slugs(page=2, limit=1) == ["a"]
    assert blog.public(q="B")["featured"] is None and blog.slugs(q="b") == ["b"]


def test_public_filters(blog):
    blog.live(title="Phỏng vấn STAR", category="interview", target_audience="applicant", tags=["STAR"])
    blog.live(title="Giữ chân nhân tài", category="hr_corner", target_audience="hr", tags=[])
    blog.live(title="Lương và phúc lợi", category="market_insights", tags=[])
    assert blog.slugs(q="phong van") == ["phong-van-star"] and blog.slugs(tag="STAR") == ["phong-van-star"] and blog.slugs(category="hr_corner") == ["giu-chan-nhan-tai"]
    hr = blog.public(audience="hr")
    assert [p["slug"] for p in hr["data"]] == ["luong-va-phuc-loi", "giu-chan-nhan-tai"] and hr["categories"] == {"hr_corner": 1, "market_insights": 1}


def test_a_view_is_counted_once_per_reader(client, blog):
    slug = blog.live()["slug"]
    views = [client.get(f"{PUBLIC}/{slug}").json()["data"]["view_count"] for _ in range(3)]
    assert views == [1, 1, 1] and client.get(f"{PUBLIC}/{slug}?track=false").json()["data"]["view_count"] == 1
    other = blog.live(title="Khác", category="interview", tags=[])["slug"]
    client.get(f"{PUBLIC}/{other}")
    assert blog.slugs(sort="popular")


def test_related_posts_share_tags_or_category(client, blog):
    slug = blog.live(title="Gốc")["slug"]
    blog.live(title="Cùng thẻ", category="interview", tags=["CV"]), blog.live(title="Cùng danh mục", tags=[]), blog.live(title="Lạ", category="interview", tags=[])
    assert [p["slug"] for p in client.get(f"{PUBLIC}/{slug}").json()["data"]["related"]] == ["cung-the", "cung-danh-muc"]


def test_delete_restore_and_counts(client, db, blog):
    a, b = blog.live(title="A"), blog.new(title="B")
    assert blog.act("delete", a["id"], b["id"])["done"] == [a["id"], b["id"]]
    assert blog.slugs() == [] and run(db.blog_posts.count_documents({})) == 2
    listing = client.get(f"{ADMIN}?state=deleted", headers=blog.headers).json()
    assert listing["counts"] == {"draft": 0, "scheduled": 0, "published": 0, "archived": 0, "deleted": 2} and listing["total"] == 2
    assert blog.patch(a, title="X").status_code == 409
    assert blog.act("publish", a["id"])["skipped"] and blog.act("restore", a["id"])["done"]
    assert blog.slugs() == []  # it comes back as a draft
    blog.act("publish", a["id"]), blog.act("archive", a["id"])
    listing = client.get(ADMIN, headers=blog.headers).json()
    assert listing["counts"]["archived"] == 1 and [p["state"] for p in listing["data"]] == ["archived"]


def test_only_our_pictures_are_kept(blog):
    html = f'<figure class="image evil"><img src="{IMG}" alt="Ảnh" onerror="x()"><figcaption>Chú thích</figcaption></figure><img src="https://evil.test/p.gif"><script>1</script><p>Chữ</p>'
    from app.core.html_sanitizer import sanitize_article_html, sanitize_rich_html
    clean = sanitize_article_html(html)
    assert f'src="{IMG}"' in clean and "Chú thích" in clean and 'class="image"' in clean
    assert "evil" not in clean and "onerror" not in clean and "script" not in clean and clean.count("<img") == 1
    assert "<img" not in sanitize_rich_html(html)  # jobs and companies: still no pictures


OLD = {"content_html": "<h2>1. A</h2><p>Chữ</p>", "summary": "Tóm tắt", "category": "interview", "tags": ["STAR"], "deleted_at": None, "banner_url": None, "view_count": 2060,
       "likes_count": 90, "author_name": "Ban Biên Tập", "author_role": "Chuyên gia Phỏng vấn", "author_bio": "Đội ngũ cố vấn", "author_avatar": "https://ui-avatars.com/x"}


@pytest.fixture
def old_posts(db):
    run(db.blog_posts.insert_many([
        {**OLD, "title": "Cũ một", "slug": "cu-mot", "is_published": True, "is_featured": True, "thumbnail_url": IMG, "created_at": _now(days=-30), "updated_at": _now(days=-30)},
        {**OLD, "title": "Cũ hai", "slug": "cu-hai", "is_published": True, "is_featured": True, "thumbnail_url": "", "created_at": _now(days=-20), "updated_at": _now(days=-20)},
        {**OLD, "title": "Cũ nháp", "slug": "cu-nhap", "is_published": False, "is_featured": False, "thumbnail_url": "", "created_at": _now(days=-10), "updated_at": _now(days=-10)}]))


def test_old_posts_work_before_they_are_moved(client, db, blog, old_posts):
    page = blog.public()
    assert page["featured"]["slug"] == "cu-hai" and [p["slug"] for p in page["data"]] == ["cu-mot"]
    assert page["featured"]["cover"] is None and page["featured"]["author"]["role"] == ""  # nothing made up
    assert page["data"][0]["cover"]["url"] == IMG and page["data"][0]["published_at"]
    counts = client.get(ADMIN, headers=blog.headers).json()["counts"]
    assert (counts["published"], counts["draft"]) == (2, 1)
    # A typo can be fixed although the post never had a cover; it moves to the new fields on the way.
    old = {"id": str(run(db.blog_posts.find_one({"slug": "cu-hai"}))["_id"])}
    r = blog.patch(old, title="Cũ hai, đã sửa")
    assert r.status_code == 200 and r.json()["data"]["slug"] == "cu-hai"
    doc = run(db.blog_posts.find_one({"slug": "cu-hai"}))
    assert doc["status"] == "published" and doc["is_published"] is True and doc["published_at"] == doc["created_at"]


def test_moving_the_old_posts(db, blog, old_posts):
    from scripts.migrate_blog_posts import migrate_blog_posts
    before = run(db.blog_posts.find({}).to_list(None))
    report = run(migrate_blog_posts(db))
    assert report["to_move"] == 3 and report["written"] == 0 and run(db.blog_posts.find({}).to_list(None)) == before
    assert report["roles_dropped"] == 3 and report["unfeatured"] == ["cu-mot"] and report["lacking"]["cu-hai"] == ["cover"]
    seen = blog.slugs()
    run(migrate_blog_posts(db, apply=True, reset_views=True))
    docs = {d["slug"]: d for d in run(db.blog_posts.find({}).to_list(None))}
    assert docs["cu-mot"]["published_at"] == docs["cu-mot"]["created_at"] and docs["cu-nhap"]["status"] == "draft" and docs["cu-nhap"]["published_at"] is None
    assert docs["cu-mot"]["view_count"] == 0 and docs["cu-mot"]["likes_count"] == 90 and docs["cu-mot"]["is_published"] is True  # old fields stay
    assert docs["cu-mot"]["author"] == {"name": "Ban Biên Tập", "role": "", "bio": ""} and blog.slugs() == seen
    assert run(migrate_blog_posts(db, apply=True))["to_move"] == 0
