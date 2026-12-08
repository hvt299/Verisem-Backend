"""SEC-06 (P3 Group 2): scripts/privatize_existing_files.py moves the files uploaded before the
change to private storage and rewrites every reference. Cloudinary is replaced by a fake mover."""
from tests.conftest import run

OLD_CV = "https://res.cloudinary.com/demo/image/upload/v1700000000/ats_cv_library/CV_An_ab12cd34.pdf"
NEW_CV = "https://res.cloudinary.com/demo/image/authenticated/v1800000000/ats_cv_library/CV_An_ab12cd34.pdf"
OLD_CL = "https://res.cloudinary.com/demo/raw/upload/v1700000000/ats_cv_library/CL_An_cd34ef56.pdf"
LOGO = "https://res.cloudinary.com/demo/image/upload/v1700000000/logos/acme.png"
BROKEN = "https://res.cloudinary.com/demo/image/upload/v1700000000/ats_cv_library/gone_0000.pdf"


def _seed(db):
    run(db.cvs.insert_many([{"file_url": OLD_CV}, {"file_url": BROKEN}]))
    run(db.applications.insert_many([
        {"cv_snapshot": {"file_url": OLD_CV}},
        {"cv_snapshot": {"file_url": OLD_CV}, "offer_detail": {"offer_file_url": OLD_CL}},
    ]))
    run(db.cover_letters.insert_one({"file_url": OLD_CL}))
    run(db.companies.insert_one({"logo_url": LOGO, "license_file_url": NEW_CV}))  # already private


def fake_mover(moved):
    def mover(url):
        moved.append(url)
        if url == BROKEN:
            raise RuntimeError("Resource not found")
        return url.replace("/upload/v1700000000/", "/authenticated/v1800000000/")
    return mover


def test_dry_run_reports_and_writes_nothing(db):
    from scripts import privatize_existing_files as script

    _seed(db)
    moved = []

    report = run(script.privatize(db, apply=False, mover=fake_mover(moved)))

    assert report["files"] == 3  # OLD_CV, OLD_CL, BROKEN; logos and private files are not touched
    assert report["references_by_field"] == {"cvs.file_url": 2, "applications.cv_snapshot.file_url": 1,
                                             "applications.offer_detail.offer_file_url": 1,
                                             "cover_letters.file_url": 1}
    assert moved == [] and run(db.cvs.count_documents({"file_url": OLD_CV})) == 1


def test_apply_moves_each_file_once_and_updates_every_reference(db):
    from scripts import privatize_existing_files as script

    _seed(db)
    moved = []

    report = run(script.privatize(db, apply=True, mover=fake_mover(moved)))

    assert sorted(moved) == sorted([OLD_CV, OLD_CL, BROKEN])
    assert report["moved"] == 2 and len(report["failed"]) == 1
    assert run(db.cvs.count_documents({"file_url": NEW_CV})) == 1
    assert run(db.cvs.count_documents({"file_url": BROKEN})) == 1  # left as it was
    assert run(db.applications.count_documents({"cv_snapshot.file_url": NEW_CV})) == 2
    assert run(db.applications.find_one({"offer_detail": {"$exists": True}}))["offer_detail"]["offer_file_url"].count("/authenticated/") == 1
    assert run(db.companies.find_one({}))["logo_url"] == LOGO

    again = run(script.privatize(db, apply=True, mover=fake_mover(moved := [])))
    assert again["files"] == 1 and moved == [BROKEN]  # only what is still public
