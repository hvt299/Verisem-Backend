"""P3 item fixed with P2-3: merging "ghost" profiles (COR-10 flow) when a candidate verifies
their e-mail. Three defects made it a silent no-op (errors were swallowed by an except):
CVRepository.find_all returns raw documents (no "id", so the CV id became "None");
ApplicationRepository has no find_all; and HR-sourced applications reference the CV through
cv_snapshot.cv_document_id, not cv_id."""
from bson import ObjectId

from tests.conftest import run


def test_ghost_cv_and_its_hr_sourced_applications_move_to_the_new_user(db):
    from app.services.domain.auth_service import AuthService

    email, owner, new_user = "candidate@example.com", str(ObjectId()), str(ObjectId())
    cv_id, app_id, other_app = ObjectId(), ObjectId(), ObjectId()
    run(db.cvs.insert_one({"_id": cv_id, "owner_user_id": owner, "candidate_info": {"email": email}, "deleted_at": None}))
    # as created by cv_router (HR upload / talent pool): the CV is referenced in cv_snapshot only
    run(db.applications.insert_one({"_id": app_id, "cv_snapshot": {"cv_document_id": str(cv_id)}, "source": "hr_sourced",
                                    "applicant_user_id": None, "deleted_at": None}))
    run(db.applications.insert_one({"_id": other_app, "cv_id": str(cv_id), "source": "applied",
                                    "applicant_user_id": "someone", "deleted_at": None}))

    run(AuthService.merge_ghost_profiles(new_user, email))

    assert run(db.cvs.find_one({"_id": cv_id}))["owner_user_id"] == new_user
    assert run(db.applications.find_one({"_id": app_id}))["applicant_user_id"] == new_user
    assert run(db.applications.find_one({"_id": other_app}))["applicant_user_id"] == "someone"
