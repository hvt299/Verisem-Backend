"""Names of areas by code: old and new administrative units share codes, so they must not be mixed up."""
from tests.conftest import run


def _units(db):
    run(db.administrative_units.insert_many([
        {"code": "490", "name": "Quận Liên Chiểu", "level": "district", "parent_code": "48", "version": "old", "deleted_at": None},
        {"code": "20194", "name": "Phường Hòa Hiệp Bắc", "level": "ward", "parent_code": "490", "version": "old", "deleted_at": None},
        {"code": "20194", "name": "Phường Hải Vân", "level": "ward", "parent_code": "48", "version": "new", "deleted_at": None},
    ]))


def test_names_come_from_the_right_version(client, db):
    _units(db)
    body = client.get("/api/v1/system/locations/names?districts=490&wards=20194,99999").json()
    assert [d["name"] for d in body["districts"]] == ["Quận Liên Chiểu"]
    assert [(w["name"], w["parent_code"]) for w in body["wards"]] == [("Phường Hải Vân", "48")]


def test_no_codes_gives_empty_lists(client, db):
    assert client.get("/api/v1/system/locations/names").json() == {"districts": [], "wards": []}
