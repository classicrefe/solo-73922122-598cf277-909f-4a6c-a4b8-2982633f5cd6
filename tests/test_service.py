"""End-to-end tests for the rescan regrading service."""

from __future__ import annotations

import io
import json
import os
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

os.environ.setdefault("AK_DB_PATH", tempfile.mkdtemp(prefix="ak-test-") + "/ak.db")

import app.main as main_module  # noqa: E402


def make_sheet_png(path: Path, boxes: dict[str, tuple[int, int, int, int]],
                   size: tuple[int, int] = (200, 160),
                   marks: dict[str, int] | None = None,
                   base: int = 255) -> bytes:
    """Create an 8-bit grayscale sheet; each box optionally contains a mark."""
    image = Image.new("L", size, base)
    marks = marks or {}
    for qid, (x, y, w, h) in boxes.items():
        value = marks.get(qid)
        if value is None:
            continue
        for yy in range(y + 2, y + h - 2):
            for xx in range(x + 2, x + w - 2):
                image.putpixel((xx, yy), value)
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


BOXES = {
    "Q1": (10, 10, 80, 60),
    "Q2": (110, 10, 80, 60),
    "Q3": (10, 90, 80, 60),
}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db = tmp_path / "ak.db"
    monkeypatch.setattr(main_module, "DB_PATH", str(db))
    main_module.store = None
    with TestClient(main_module.app) as c:
        yield c


def register(client, sheet_id="S1", marks=None, boxes=BOXES, size=(200, 160)):
    png = make_sheet_png(Path("/tmp"), boxes, size=size, marks=marks)
    resp = client.post(
        "/sheets",
        data={"sheet_id": sheet_id, "boxes": json.dumps([
            {"qid": q, "x": v[0], "y": v[1], "w": v[2], "h": v[3]} for q, v in boxes.items()
        ])},
        files={"image": ("sheet.png", png, "image/png")},
    )
    assert resp.status_code == 201, resp.text
    return png


def score_all(client, sheet_id, scores):
    creds = {}
    for qid, value in scores.items():
        resp = client.post(f"/sheets/{sheet_id}/questions/{qid}/credential")
        assert resp.status_code == 200, resp.text
        cred = resp.json()["credential"]
        creds[qid] = cred
        resp = client.post(
            f"/sheets/{sheet_id}/questions/{qid}/score",
            json={"score": value, "credential": cred},
        )
        assert resp.status_code == 200, resp.text
    return creds


def test_register_and_eligibility(client):
    register(client)
    view = client.get("/sheets/S1").json()
    assert view["total_questions"] == 3
    assert view["pending_questions"] == ["Q1", "Q2", "Q3"]
    assert view["total_score"] is None

    cred = client.post("/sheets/S1/questions/Q1/credential").json()
    assert cred["status"] == "pending"
    crop = client.get("/sheets/S1/questions/Q1/image")
    assert crop.status_code == 200
    assert crop.headers["content-type"] == "image/png"
    assert crop.headers["x-fingerprint"] == cred["fingerprint"]

    bad = client.post("/sheets/S1/questions/Q1/score", json={"score": 1, "credential": "forged"})
    assert bad.status_code == 403

    ok = client.post("/sheets/S1/questions/Q1/score",
                     json={"score": 8, "credential": cred["credential"]})
    assert ok.status_code == 200


def test_unaffected_question_credential_still_usable(client):
    """A credential issued before a rescan keeps working for an unchanged,
    still-ungraded question."""
    register(client, marks={"Q1": 0, "Q2": 0, "Q3": 0})
    score_all(client, "S1", {"Q1": 80, "Q2": 90})
    pending_q3 = client.post("/sheets/S1/questions/Q3/credential").json()
    assert pending_q3["status"] == "pending"

    changed = make_sheet_png(Path("/tmp"), BOXES, marks={"Q1": 0, "Q2": 30, "Q3": 0})
    resp = client.post("/sheets/S1/rescans",
                       files={"image": ("rescan.png", changed, "image/png")})
    assert resp.json()["changed_questions"] == ["Q2"]

    usable = client.post("/credentials/verify",
                         json={"credential": pending_q3["credential"]}).json()
    assert usable["usable_for_grading"] is True
    assert usable["fingerprint_matches_current"] is True

    resp = client.post("/sheets/S1/questions/Q3/score",
                       json={"score": 70, "credential": pending_q3["credential"]})
    assert resp.status_code == 200
    view = client.get("/sheets/S1").json()
    assert view["pending_questions"] == ["Q2"]


def test_revoked_credential_cannot_grade_after_revert(client):
    original = register(client, marks={"Q1": 0, "Q2": 0, "Q3": 0})
    score_all(client, "S1", {"Q1": 80, "Q2": 90, "Q3": 70})
    changed = make_sheet_png(Path("/tmp"), BOXES, marks={"Q1": 0, "Q2": 30, "Q3": 0})
    client.post("/sheets/S1/rescans",
                files={"image": ("rescan.png", changed, "image/png")})
    fresh = client.post("/sheets/S1/questions/Q2/credential").json()
    assert client.post("/sheets/S1/questions/Q2/score",
                       json={"score": 60, "credential": fresh["credential"]}).status_code == 200

    client.post("/sheets/S1/rescans",
                files={"image": ("revert.png", original, "image/png")})
    resp = client.post("/sheets/S1/questions/Q2/score",
                       json={"score": 90, "credential": fresh["credential"]})
    assert resp.status_code == 403
    view = client.get("/sheets/S1").json()
    assert view["questions"][1]["score"] is None


def test_total_only_when_complete(client):
    register(client)
    score_all(client, "S1", {"Q1": 80, "Q2": 90})
    view = client.get("/sheets/S1").json()
    assert view["pending_questions"] == ["Q3"]
    assert view["total_score"] is None
    assert view["submitted_state_complete"] is False

    score_all(client, "S1", {"Q3": 70})
    view = client.get("/sheets/S1").json()
    assert view["pending_questions"] == []
    assert view["total_score"] == 240
    assert view["submitted_state_complete"] is True


def test_rescan_only_changed_question_regrades(client):
    original = register(client, marks={"Q1": 0, "Q2": 0, "Q3": 0})
    creds = score_all(client, "S1", {"Q1": 80, "Q2": 90, "Q3": 70})

    # Change only Q2's answered pixels.
    changed = make_sheet_png(Path("/tmp"), BOXES, marks={"Q1": 0, "Q2": 30, "Q3": 0})
    resp = client.post("/sheets/S1/rescans",
                       files={"image": ("rescan.png", changed, "image/png")})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["changed_questions"] == ["Q2"]

    view = client.get("/sheets/S1").json()
    statuses = {q["qid"]: q["status"] for q in view["questions"]}
    scores = {q["qid"]: q["score"] for q in view["questions"]}
    assert statuses == {"Q1": "graded", "Q2": "pending", "Q3": "graded"}
    assert scores == {"Q1": 80, "Q2": None, "Q3": 70}
    assert view["pending_questions"] == ["Q2"]
    assert view["total_score"] is None

    # Old Q2 credential is dead; Q1/Q3 credentials remain usable.
    old_q2 = client.post("/credentials/verify", json={"credential": creds["Q2"]}).json()
    assert old_q2["usable_for_grading"] is False
    assert old_q2["status"] == "revoked"
    old_q1 = client.post("/credentials/verify", json={"credential": creds["Q1"]}).json()
    # Q1's credential was consumed by record_score; signature remains valid.
    assert old_q1["signature_valid"] is True
    assert old_q1["fingerprint_matches_current"] is True
    assert old_q1["usable_for_grading"] is False
    assert old_q1["reason"] == "凭据已用于录分"

    # The unchanged Q1/Q3 crops are still exactly the ones graded.
    q1_fp = client.get("/sheets/S1/questions/Q1/image").headers["x-fingerprint"]
    old_q1_row = client.get("/sheets/S1/questions/Q1").json()
    assert q1_fp == old_q1_row["fingerprint"] == creds["Q1"].split("|")[2]

    # Fresh Q2 credential reflects the new crop and can be graded.
    fresh = client.post("/sheets/S1/questions/Q2/credential").json()
    assert fresh["status"] == "pending"
    resp = client.post("/sheets/S1/questions/Q2/score",
                       json={"score": 60, "credential": fresh["credential"]})
    assert resp.status_code == 200
    view = client.get("/sheets/S1").json()
    assert view["total_score"] == 210  # 80 + 60 + 70

    # Reverting the rescan to the original image invalidates Q2 again.
    resp = client.post("/sheets/S1/rescans",
                       files={"image": ("revert.png", original, "image/png")})
    assert resp.status_code == 200
    assert resp.json()["changed_questions"] == ["Q2"]
    view = client.get("/sheets/S1").json()
    assert view["pending_questions"] == ["Q2"]
    assert view["total_score"] is None
    dead = client.post("/credentials/verify", json={"credential": fresh["credential"]}).json()
    assert dead["usable_for_grading"] is False


def test_bad_rescan_keeps_original(client):
    register(client, marks={"Q1": 0, "Q2": 0, "Q3": 0})
    score_all(client, "S1", {"Q1": 80, "Q2": 90, "Q3": 70})

    wrong_size = make_sheet_png(Path("/tmp"), BOXES, size=(210, 170), marks={"Q2": 30})
    resp = client.post("/sheets/S1/rescans",
                       files={"image": ("bad.png", wrong_size, "image/png")})
    assert resp.status_code == 422
    not_png = client.post("/sheets/S1/rescans",
                          files={"image": ("bad.txt", b"not a png", "image/png")})
    assert not_png.status_code == 422

    rgb = io.BytesIO()
    Image.new("RGB", (200, 160), (255, 255, 255)).save(rgb, format="PNG")
    colour = client.post("/sheets/S1/rescans",
                         files={"image": ("rgb.png", rgb.getvalue(), "image/png")})
    assert colour.status_code == 422

    view = client.get("/sheets/S1").json()
    assert view["pending_questions"] == []
    assert view["total_score"] == 240
    assert view["submitted_sha256"] == view["registered_sha256"]
    subs = client.get("/sheets/S1/submissions").json()
    assert [s["status"] for s in subs] == ["rejected", "rejected", "rejected"]
    assert all(s["changed_questions"] == [] for s in subs)


def test_register_rejects_bad_images(client):
    png16 = io.BytesIO()
    Image.new("I;16", (50, 40), 100).save(png16, format="PNG")
    resp = client.post("/sheets",
                       data={"sheet_id": "X", "boxes": json.dumps([{"qid": "Q1", "x": 0, "y": 0, "w": 10, "h": 10}])},
                       files={"image": ("x.png", png16.getvalue(), "image/png")})
    assert resp.status_code == 422

    resp = client.post("/sheets",
                       data={"sheet_id": "Y", "boxes": json.dumps([{"qid": "Q1", "x": 0, "y": 0, "w": 210, "h": 10}])},
                       files={"image": ("y.png", make_sheet_png(Path("/tmp"), BOXES), "image/png")})
    assert resp.status_code == 422  # box outside image

    dub = client.post("/sheets",
                      data={"sheet_id": "S2", "boxes": json.dumps([
                          {"qid": "Q1", "x": 0, "y": 0, "w": 10, "h": 10},
                          {"qid": "Q1", "x": 20, "y": 0, "w": 10, "h": 10}])},
                      files={"image": ("s.png", make_sheet_png(Path("/tmp"), BOXES), "image/png")})
    assert dub.status_code == 422


def test_credentials_survive_restart(client, tmp_path):
    register(client)
    cred = client.post("/sheets/S1/questions/Q1/credential").json()["credential"]
    before = client.post("/credentials/verify", json={"credential": cred}).json()
    assert before["usable_for_grading"] is True

    # Simulate a process restart: fresh Store instance, same DB and secret.
    main_module.store = None
    main_module.store = main_module.Store(main_module.DB_PATH)
    after = client.post("/credentials/verify", json={"credential": cred}).json()
    assert after["signature_valid"] is True
    assert after["known"] is True
    assert after["usable_for_grading"] is True

    # The credential still works for grading after the restart.
    resp = client.post("/sheets/S1/questions/Q1/score",
                       json={"score": 88, "credential": cred})
    assert resp.status_code == 200


def test_duplicate_sheet_conflict(client):
    register(client)
    with pytest.raises(Exception):
        register(client, sheet_id="S1")


def test_unknown_sheet_and_question(client):
    assert client.get("/sheets/NOPE").status_code == 404
    assert client.get("/sheets/S1/questions/Q9").status_code == 404
    register(client)
    assert client.get("/sheets/S1/questions/Q9/image").status_code == 404


def test_rescan_during_review_keeps_endpoints_live(client):
    """While a bad rescan is being rejected, taking questions/scoring/querying work."""
    register(client, marks={"Q1": 0, "Q2": 0, "Q3": 0})
    score_all(client, "S1", {"Q1": 80})
    client.post("/sheets/S1/rescans",
                files={"image": ("bad.png", b"garbage", "image/png")})
    assert client.get("/sheets/S1").status_code == 200
    cred = client.post("/sheets/S1/questions/Q2/credential").json()
    assert client.post("/sheets/S1/questions/Q2/score",
                       json={"score": 90, "credential": cred["credential"]}).status_code == 200
