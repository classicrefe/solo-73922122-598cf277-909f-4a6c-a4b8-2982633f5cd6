"""End-to-end tests for the 试评校准 (trial calibration) subsystem.

Covers the task rules:

* leader sets a per-qid 8-bit grayscale PNG sample with standard score and
  allowed difference (bad images / bad numbers fail before any state change);
* teachers claim trial slips with their employee id and see ONLY slip id and
  the sample image (no standard score / tolerance);
* pass iff |trial_score - standard| <= tolerance (inclusive boundary);
  trial scores never touch official question_state scores;
* enabled questions require employee id + a current-sample pass to claim an
  official credential; questions without a sample keep the old open behaviour;
* score recording re-checks the qualification bound to the credential;
* first set / replacement atomically revokes the qid's unused official
  credentials, voids old issued slips and revokes pass qualifications;
* late trial submission after replacement is rejected; old credentials verify
  as unusable and cannot score; recorded official scores and other questions
  keep working;
* the image pre-check endpoint never mutates state and current flows continue;
* aliases, filtering, restart persistence and rescan/sample composition.
"""

from __future__ import annotations

import base64
import io
import json

import pytest
from fastapi.testclient import TestClient
from PIL import Image

import app.main as main_module
from app import images


# --------------------------------------------------------------------- helpers
BOXES = {
    "Q1": (10, 10, 80, 60),
    "Q2": (110, 10, 80, 60),
    "Q3": (10, 90, 80, 60),
}


def sheet_png(marks: dict[str, int] | None = None,
              boxes: dict[str, tuple[int, int, int, int]] = BOXES,
              size: tuple[int, int] = (200, 160)) -> bytes:
    image = Image.new("L", size, 255)
    for qid, (x, y, w, h) in boxes.items():
        value = (marks or {}).get(qid)
        if value is None:
            continue
        for yy in range(y + 2, y + h - 2):
            for xx in range(x + 2, x + w - 2):
                image.putpixel((xx, yy), value)
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def sample_png(size: tuple[int, int] = (120, 80), value: int = 0) -> bytes:
    """A standalone 8-bit grayscale sample image with a dark central block."""
    image = Image.new("L", size, 255)
    for yy in range(12, size[1] - 12):
        for xx in range(12, size[0] - 12):
            image.putpixel((xx, yy), value)
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def rgb_png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (60, 40), (10, 20, 30)).save(buf, format="PNG")
    return buf.getvalue()


def gray16_png() -> bytes:
    buf = io.BytesIO()
    Image.new("I;16", (60, 40), 100).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db = tmp_path / "ak.db"
    monkeypatch.setattr(main_module, "DB_PATH", str(db))
    main_module.store = None
    with TestClient(main_module.app) as c:
        yield c


def register_sheet(client, sheet_id="S1", marks=None):
    png = sheet_png(marks=marks)
    resp = client.post(
        "/sheets",
        data={"sheet_id": sheet_id, "boxes": json.dumps([
            {"qid": q, "x": v[0], "y": v[1], "w": v[2], "h": v[3]}
            for q, v in BOXES.items()
        ])},
        files={"image": ("sheet.png", png, "image/png")},
    )
    assert resp.status_code == 201, resp.text
    return png


def set_sample(client, qid="Q1", std=80, tol=5, png=None, path="/trial/samples",
               data_overrides=None, filename="sample.png"):
    png = png if png is not None else sample_png()
    data = {"qid": qid, "standard_score": str(std), "tolerance": str(tol)}
    if data_overrides:
        data.update(data_overrides)
    return client.post(path, data=data, files={"image": (filename, png, "image/png")})


def claim_slip(client, qid="Q1", teacher="T001", path="/trial-slips", **kwargs):
    return client.post(path, json={"qid": qid, "teacher_id": teacher}, **kwargs)


def grade_slip(client, slip_id, score, path_tmpl="/trial-slips/{sid}/grade"):
    return client.post(path_tmpl.format(sid=slip_id), json={"score": score})


def pass_teacher(client, teacher="T001", qid="Q1", score=80, std=80, tol=5,
                 png=None):
    """Set up a sample (if caller wants) then claim + pass at `score`."""
    r = claim_slip(client, qid, teacher)
    assert r.status_code == 201, r.text
    sid = r.json()["slip_id"]
    g = grade_slip(client, sid, score)
    assert g.status_code == 200, g.text
    assert g.json()["passed"] is True, g.text
    return sid, g.json()


def official_credential(client, sheet_id, qid, teacher=None, via="json"):
    url = f"/sheets/{sheet_id}/questions/{qid}/credential"
    if teacher is None:
        return client.post(url)
    if via == "json":
        return client.post(url, json={"teacher_id": teacher})
    if via == "query":
        return client.post(url, params={"teacher_id": teacher})
    if via == "form":
        return client.post(url, data={"teacher_id": teacher})
    raise ValueError(via)


# --------------------------------------------------------------------- tests
def test_set_sample_stores_version_and_claim_only_returns_slip_and_image(client):
    png = sample_png(value=0)
    r = set_sample(client, std=80, tol=5, png=png)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["action"] == "created"
    assert body["qid"] == "Q1"
    assert body["version"] == 1
    assert body["standard_score"] == 80
    assert body["tolerance"] == 5
    assert body["width"] == 120 and body["height"] == 80
    assert len(body["fingerprint"]) == 64
    assert body["revoked_active_credentials"] == 0

    claim = claim_slip(client, teacher="T001")
    assert claim.status_code == 201, claim.text
    payload = claim.json()
    # 老师只看到单号和题图：响应里不得出现标准分/允许分差/版本等答案信息。
    assert set(payload.keys()) == {
        "slip_id", "content_type", "image_url", "image_png_base64"
    }
    assert "standard_score" not in claim.text
    assert "tolerance" not in claim.text
    assert payload["content_type"] == "image/png"

    raw = base64.b64decode(payload["image_png_base64"])
    assert raw == png  # 领单题图就是组长上传的那一版文件字节
    decoded = images.load_gray_png(raw)
    assert images.image_fingerprint(decoded) == body["fingerprint"]

    img = client.get(payload["image_url"])
    assert img.status_code == 200
    assert img.headers["content-type"] == "image/png"
    assert img.content == png
    assert img.headers["x-fingerprint"] == body["fingerprint"]
    assert img.headers["x-slip-id"] == payload["slip_id"]

    detail = client.get("/trial/samples/Q1").json()
    assert detail["current_version"] == 1
    assert detail["standard_score"] == 80 and detail["tolerance"] == 5
    assert detail["versions"] == [1]
    listing = client.get("/trial/samples").json()["samples"]
    assert [s["qid"] for s in listing] == ["Q1"]
    assert listing[0]["slip_count"] == 1


def test_trial_pass_boundary_fail_and_never_records_official_score(client):
    set_sample(client, std=80, tol=5)

    a = claim_slip(client, teacher="T_A").json()["slip_id"]
    ok = grade_slip(client, a, 85)  # 上边界：恰好 +5
    assert ok.status_code == 200
    evaluation = ok.json()
    assert evaluation["passed"] is True
    assert abs(evaluation["diff"] - 5) < 1e-9
    assert evaluation["standard_score"] == 80 and evaluation["tolerance"] == 5
    assert evaluation["qualification"]["status"] == "valid"

    b = claim_slip(client, teacher="T_B").json()["slip_id"]
    assert grade_slip(client, b, 75).json()["passed"] is True  # 下边界 -5

    c = claim_slip(client, teacher="T_C").json()["slip_id"]
    fail = grade_slip(client, c, 74)  # 相差 6 > 5
    assert fail.status_code == 200
    assert fail.json()["passed"] is False
    assert fail.json()["qualification"] is None

    d = claim_slip(client, teacher="T_D").json()["slip_id"]
    assert grade_slip(client, d, 86).json()["passed"] is False

    qual_a = client.get("/teachers/T_A/qualifications").json()["qualifications"]
    assert qual_a[0]["qid"] == "Q1" and qual_a[0]["qualified"] is True
    assert qual_a[0]["current_sample_version"] == 1
    qual_c = client.get("/trial/qualifications", params={"teacher_id": "T_C"}).json()
    assert qual_c["qualifications"][0]["qualified"] is False
    assert qual_c["qualifications"][0]["status"] is None

    # 试评分不记入正式成绩：登记含 Q1 的答卷后，Q1 仍为 pending、无分数。
    register_sheet(client, "S1")
    view = client.get("/sheets/S1").json()
    q1 = next(q for q in view["questions"] if q["qid"] == "Q1")
    assert q1["status"] == "pending" and q1["score"] is None
    assert view["pending_questions"] == ["Q1", "Q2", "Q3"]

    # 同一张单不能重复提交；未知单 404。
    assert grade_slip(client, a, 80).status_code == 409
    assert grade_slip(client, "TS-nope", 80).status_code == 404
    assert client.get("/trial-slips/TS-nope").status_code == 404
    assert client.get("/trial-slips/TS-nope/image").status_code == 404


def test_enabled_question_requires_current_pass_for_official_claim(client):
    set_sample(client, qid="Q1", std=80, tol=5)
    pass_teacher(client, teacher="T1", qid="Q1", score=82)
    register_sheet(client, "S1")

    # 启用试评的题，不报工号 -> 403。
    denied = official_credential(client, "S1", "Q1")
    assert denied.status_code == 403
    assert "工号" in denied.json()["detail"]

    # 报了工号但没通过当前样题 -> 403。
    denied2 = official_credential(client, "S1", "Q1", teacher="T2", via="json")
    assert denied2.status_code == 403
    assert "T2" in denied2.json()["detail"]

    # 通过当前样题的老师，JSON body / query / form 三种方式都能领。
    ok_json = official_credential(client, "S1", "Q1", teacher="T1", via="json")
    assert ok_json.status_code == 200, ok_json.text
    body = ok_json.json()
    assert body["teacher_id"] == "T1"
    assert body["sample_version"] == 1 and body["trial_enabled"] is True
    cred = body["credential"]
    scored = client.post(
        "/sheets/S1/questions/Q1/score", json={"score": 88, "credential": cred}
    )
    assert scored.status_code == 200, scored.text
    q1 = client.get("/sheets/S1/questions/Q1").json()
    assert q1["status"] == "graded" and q1["score"] == 88

    register_sheet(client, "S2")
    ok_query = official_credential(client, "S2", "Q1", teacher="T1", via="query")
    assert ok_query.status_code == 200, ok_query.text
    register_sheet(client, "S3")
    ok_form = official_credential(client, "S3", "Q1", teacher="T1", via="form")
    assert ok_form.status_code == 200, ok_form.text

    # 未启用试评的 Q2 保持原有“不报名也能领凭据、录分”的行为。
    q2cred = official_credential(client, "S1", "Q2")
    assert q2cred.status_code == 200, q2cred.text
    assert q2cred.json()["trial_enabled"] is False
    assert q2cred.json()["teacher_id"] is None
    q2score = client.post(
        "/sheets/S1/questions/Q2/score",
        json={"score": 90, "credential": q2cred.json()["credential"]},
    )
    assert q2score.status_code == 200


def test_first_sample_set_revokes_unused_credentials_and_keeps_grades(client):
    set_sample(client, qid="Q1", std=80, tol=5, png=sample_png(value=0))
    pass_teacher(client, teacher="T1", qid="Q1", score=80)
    register_sheet(client, "S1", marks={"Q1": 0, "Q2": 0, "Q3": 0})

    active = official_credential(client, "S1", "Q1", teacher="T1", via="json").json()
    active_cred = active["credential"]

    used = official_credential(client, "S1", "Q1", teacher="T1", via="json").json()
    used_cred = used["credential"]
    assert client.post(
        "/sheets/S1/questions/Q1/score", json={"score": 77, "credential": used_cred}
    ).status_code == 200

    q2 = official_credential(client, "S1", "Q2").json()["credential"]
    assert client.post(
        "/sheets/S1/questions/Q2/score", json={"score": 90, "credential": q2}
    ).status_code == 200

    # 首次设样其实在最前；这里验证的是“已启用状态下再次换样”的失效语义。
    # 先补一个未交的旧试评单，换样时应被作废。
    old_slip = claim_slip(client, "Q1", "T1").json()["slip_id"]

    v2_png = sample_png(value=64)
    replaced = set_sample(client, qid="Q1", std=90, tol=2, png=v2_png)
    assert replaced.status_code == 200, replaced.text
    rep = replaced.json()
    assert rep["action"] == "replaced" and rep["version"] == 2
    assert rep["revoked_active_credentials"] == 1  # 仅那张未用的 Q1 凭据
    assert rep["voided_trial_slips"] == 1          # 那张未交旧单
    assert rep["revoked_qualifications"] == 1      # T1 的 v1 通过资格

    verify_active = client.post("/credentials/verify",
                                json={"credential": active_cred}).json()
    assert verify_active["usable_for_grading"] is False
    assert verify_active["status"] == "revoked"
    assert verify_active["revoke_reason"] == "sample_replaced"
    assert "样题" in verify_active["reason"] and "不可录分" in verify_active["reason"]
    assert verify_active["current_sample_version"] == 2
    assert verify_active["sample_version"] == 1
    assert verify_active["trial_qualified"] is False

    # 使用旧凭据录分被拒。
    stale_score = client.post(
        "/sheets/S1/questions/Q1/score", json={"score": 99, "credential": active_cred}
    )
    assert stale_score.status_code == 403

    # 已用凭据与已录正式成绩原样保留。
    verify_used = client.post("/credentials/verify",
                              json={"credential": used_cred}).json()
    assert verify_used["status"] == "used"
    assert verify_used["usable_for_grading"] is False
    assert verify_used["reason"] == "凭据已用于录分"
    assert verify_used["signature_valid"] is True
    view = client.get("/sheets/S1").json()
    q1 = next(q for q in view["questions"] if q["qid"] == "Q1")
    q2 = next(q for q in view["questions"] if q["qid"] == "Q2")
    assert q1["score"] == 77 and q1["status"] == "graded"
    assert q2["score"] == 90 and q2["status"] == "graded"

    # Q3 与其他题照常领凭据、录分。
    q3 = official_credential(client, "S1", "Q3").json()["credential"]
    assert client.post(
        "/sheets/S1/questions/Q3/score", json={"score": 70, "credential": q3}
    ).status_code == 200
    assert client.get("/sheets/S1").json()["total_score"] == 77 + 90 + 70

    # T1 的旧资格已作废：不能再用旧通过资格领正式凭据。
    assert official_credential(client, "S1", "Q1", teacher="T1").status_code == 403
    old_slip_view = client.get(f"/trial-slips/{old_slip}").json()
    assert old_slip_view["status"] == "voided"
    assert old_slip_view["sample_version_current"] is False


def test_late_trial_submission_after_replacement_is_rejected_and_new_pass_needed(client):
    """交付自测场景一：换样后迟交试评必须被拒，且不能产生新样题资格。"""
    v1 = sample_png(value=0)
    set_sample(client, qid="Q1", std=80, tol=5, png=v1)

    # 一张已通过 v1 的单（产生旧资格），一张领了但迟迟未交的单。
    pass_slip, _ = pass_teacher(client, teacher="T1", qid="Q1", score=80)
    late_slip = claim_slip(client, "Q1", "T1").json()["slip_id"]

    v2 = sample_png(size=(100, 70), value=128)
    rep = set_sample(client, qid="Q1", std=95, tol=3, png=v2).json()
    assert rep["version"] == 2 and rep["voided_trial_slips"] == 1

    # 旧单上的迟交分数即使按旧标准完全正确，也必须拒绝（409）。
    late = grade_slip(client, late_slip, 80)
    assert late.status_code == 409, late.text
    assert "作废" in late.json()["detail"] or "更换" in late.json()["detail"]

    view = client.get(f"/trial-slips/{late_slip}").json()
    assert view["status"] == "voided"
    assert view["trial_score"] is None and view["passed"] is None

    # 旧通过资格在当前 v2 下不算数。
    quals = client.get("/teachers/T1/qualifications").json()["qualifications"]
    q1 = next(q for q in quals if q["qid"] == "Q1")
    assert q1["qualified"] is False
    assert q1["current_sample_version"] == 2
    assert q1["status"] == "revoked" and q1["sample_version"] == 1

    # 旧单取到的仍是 v1 题图；新单绑定 v2 题图。
    old_img = client.get(f"/trial-slips/{late_slip}/image")
    assert old_img.content == v1
    new_claim = claim_slip(client, "Q1", "T1")
    assert new_claim.status_code == 201
    new_sid = new_claim.json()["slip_id"]
    new_img = client.get(f"/trial-slips/{new_sid}/image")
    assert new_img.content == v2
    assert new_img.headers["x-fingerprint"] == images.image_fingerprint(
        images.load_gray_png(v2)
    )

    # 按新规则试评：96 与标准 95 相差 1 ≤ 3 -> 通过。
    g = grade_slip(client, new_sid, 96)
    assert g.status_code == 200, g.text
    assert g.json()["passed"] is True
    assert g.json()["sample_version"] == 2

    q1_now = client.get("/teachers/T1/qualifications").json()["qualifications"][0]
    assert q1_now["qualified"] is True and q1_now["sample_version"] == 2

    # 通过当前样题后才能领正式凭据并录分。
    register_sheet(client, "S1")
    cred = official_credential(client, "S1", "Q1", teacher="T1").json()["credential"]
    assert client.post(
        "/sheets/S1/questions/Q1/score", json={"score": 92, "credential": cred}
    ).status_code == 200

    voided = client.get("/trial-slips", params={"qid": "Q1", "status": "voided"}).json()["slips"]
    assert [s["slip_id"] for s in voided] == [late_slip]
    submitted = client.get("/trial-slips", params={"teacher_id": "T1", "status": "submitted"}).json()["slips"]
    assert {s["slip_id"] for s in submitted} == {pass_slip, new_sid}


def test_old_official_credential_after_replacement_cannot_score(client):
    """交付自测场景二：换样后使用旧凭据，核验显示不可录分且录分被拒。"""
    set_sample(client, qid="Q1", std=100, tol=2, png=sample_png(value=0))
    pass_teacher(client, teacher="T9", qid="Q1", score=100)
    register_sheet(client, "S9")
    old_cred = official_credential(client, "S9", "Q1", teacher="T9").json()["credential"]

    before = client.post("/credentials/verify", json={"credential": old_cred}).json()
    assert before["usable_for_grading"] is True

    set_sample(client, qid="Q1", std=60, tol=10, png=sample_png(value=200))

    after = client.post("/credentials/verify", json={"credential": old_cred}).json()
    assert after["signature_valid"] is True
    assert after["known"] is True
    assert after["status"] == "revoked"
    assert after["usable_for_grading"] is False
    assert after["revoke_reason"] == "sample_replaced"
    assert after["current_sample_version"] == 2
    assert "不可录分" in after["reason"]

    resp = client.post(
        "/sheets/S9/questions/Q1/score", json={"score": 55, "credential": old_cred}
    )
    assert resp.status_code == 403
    # 没有任何分数入账。
    assert client.get("/sheets/S9/questions/Q1").json()["score"] is None


def test_failed_sample_set_keeps_original_state_and_other_questions(client):
    v1 = sample_png(value=0)
    set_sample(client, qid="Q1", std=80, tol=5, png=v1)
    pass_teacher(client, teacher="T1", qid="Q1", score=80)
    register_sheet(client, "S1", marks={"Q1": 0})
    kept_cred = official_credential(client, "S1", "Q1", teacher="T1").json()["credential"]
    used_cred = official_credential(client, "S1", "Q1", teacher="T1").json()["credential"]
    client.post("/sheets/S1/questions/Q1/score", json={"score": 88, "credential": used_cred})

    bad_attempts = [
        {"png": rgb_png(), "label": "rgb"},
        {"png": gray16_png(), "label": "16bit"},
        {"png": v1[: len(v1) // 2], "label": "truncated"},
        {"png": b"not a png at all", "label": "notpng"},
    ]
    for attempt in bad_attempts:
        r = set_sample(client, qid="Q1", std=80, tol=5, png=attempt["png"])
        assert r.status_code == 422, attempt["label"]

    # 非法数值 / 缺字段同样 422 且不落库。
    assert set_sample(client, qid="Q1", std="abc", tol=5).status_code == 422
    assert set_sample(client, qid="Q1", std=80, tol=-1).status_code == 422
    r = client.post("/trial/samples", data={"qid": "Q1", "standard_score": "80", "tolerance": "5"})
    assert r.status_code == 422  # 缺图片

    sample = client.get("/trial/samples/Q1").json()
    assert sample["current_version"] == 1
    assert sample["standard_score"] == 80 and sample["tolerance"] == 5
    assert client.get("/trial/samples/Q1/image").content == v1

    # 旧凭据仍可核验、仍可录分（设样失败没有触发任何作废）。
    verify = client.post("/credentials/verify", json={"credential": kept_cred}).json()
    assert verify["usable_for_grading"] is True
    score = client.post(
        "/sheets/S1/questions/Q1/score", json={"score": 91, "credential": kept_cred}
    )
    assert score.status_code == 200, score.text
    assert client.get("/sheets/S1/questions/Q1").json()["score"] == 91

    # 已录正式成绩仍在（used_cred 入的 88 被新分覆盖为 91，这里再确认状态）。
    # 其他题/其他题号设样不受 Q1 失败影响。
    q2_sample = set_sample(client, qid="Q2", std=70, tol=3, png=sample_png(value=90))
    assert q2_sample.status_code == 200
    assert q2_sample.json()["action"] == "created" and q2_sample.json()["version"] == 1
    assert client.get("/trial/samples/Q1").json()["current_version"] == 1


def test_check_new_sample_image_does_not_mutate_and_current_flow_continues(client):
    v1 = sample_png(value=0)
    set_sample(client, qid="Q1", std=80, tol=5, png=v1)
    pass_teacher(client, teacher="T1", qid="Q1", score=80)

    candidate = sample_png(size=(140, 90), value=77)
    check = client.post(
        "/trial/samples/check", files={"image": ("new.png", candidate, "image/png")}
    )
    assert check.status_code == 200, check.text
    chk = check.json()
    assert chk["valid"] is True and chk["width"] == 140 and chk["height"] == 90
    assert chk["fingerprint"] == images.image_fingerprint(images.load_gray_png(candidate))

    bad_check = client.post(
        "/samples/check", files={"image": ("bad.png", rgb_png(), "image/png")}
    )
    assert bad_check.status_code == 422

    # 检查之后当前样题仍是 v1。
    assert client.get("/trial/samples/Q1").json()["current_version"] == 1
    assert client.get("/trial/samples/Q1/image").content == v1

    # 仍按当前规则试评、领正式凭据、录分。
    slip = claim_slip(client, "Q1", "T1").json()["slip_id"]
    assert grade_slip(client, slip, 84).json()["passed"] is True
    register_sheet(client, "S1")
    cred = official_credential(client, "S1", "Q1", teacher="T1").json()["credential"]
    assert client.post(
        "/sheets/S1/questions/Q1/score", json={"score": 85, "credential": cred}
    ).status_code == 200


def test_sample_and_rescan_gates_compose(client):
    """A rescan changes sheet crops; the sample qualification is independent
    and stays valid, while the old crop credential dies by image change."""
    set_sample(client, qid="Q1", std=80, tol=5, png=sample_png(value=0))
    pass_teacher(client, teacher="T1", qid="Q1", score=80)
    original = register_sheet(client, "S1", marks={"Q1": 0, "Q2": 0, "Q3": 0})
    cred = official_credential(client, "S1", "Q1", teacher="T1").json()["credential"]

    changed = sheet_png(marks={"Q1": 30, "Q2": 0, "Q3": 0})
    rescan = client.post("/sheets/S1/rescans",
                        files={"image": ("r.png", changed, "image/png")})
    assert rescan.status_code == 200
    assert rescan.json()["changed_questions"] == ["Q1"]

    verify = client.post("/credentials/verify", json={"credential": cred}).json()
    assert verify["usable_for_grading"] is False
    assert verify["status"] == "revoked"
    assert verify["revoke_reason"] is None  # 补扫作废，不是换样作废
    assert verify["reason"] == "图像变更，凭据已失效"
    # 样题资格仍然有效（换样才会作废资格）。
    assert verify["trial_qualified"] is True and verify["current_sample_version"] == 1

    # 用新 crop 重新领凭据（工号+当前通过资格仍满足）并录分。
    fresh = official_credential(client, "S1", "Q1", teacher="T1")
    assert fresh.status_code == 200, fresh.text
    assert client.post(
        "/sheets/S1/questions/Q1/score",
        json={"score": 66, "credential": fresh.json()["credential"]},
    ).status_code == 200

    # 换回原图补扫同样只影响 Q1 crop。
    revert = client.post("/sheets/S1/rescans",
                         files={"image": ("back.png", original, "image/png")})
    assert revert.json()["changed_questions"] == ["Q1"]


def test_alias_routes_and_alternative_field_names(client):
    # 主路径 + 标准字段。
    r = set_sample(client, qid="QA", std=80, tol=5, path="/samples", png=sample_png(value=1))
    assert r.status_code == 200 and r.json()["qid"] == "QA"

    # /trial/sample 别名 + 非标准字段名 standard / allowed_diff。
    png = sample_png(value=2)
    r = client.post(
        "/trial/sample",
        data={"qid": "QB", "standard": "70", "allowed_diff": "3"},
        files={"image": ("b.png", png, "image/png")},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["qid"] == "QB" and body["standard_score"] == 70 and body["tolerance"] == 3

    # 路径题号别名。
    r = client.post(
        "/questions/QC/sample",
        data={"standard_score": "90", "tolerance": "1"},
        files={"image": ("c.png", sample_png(value=3), "image/png")},
    )
    assert r.status_code == 200, r.text and r.json()["qid"] == "QC"

    assert client.get("/samples/QA").status_code == 200
    assert client.get("/samples/QA/image").status_code == 200
    assert client.get("/trial/samples/QB/image").status_code == 200

    # 领单别名 + 提交别名 + body 式提交别名。
    claim = claim_slip(client, qid="QB", teacher="T7", path="/trial/claims")
    assert claim.status_code == 201
    sid = claim.json()["slip_id"]
    g1 = client.post(f"/trial-slips/{sid}/submit", json={"score": 72})
    assert g1.status_code == 200 and g1.json()["passed"] is True

    claim2 = claim_slip(client, qid="QC", teacher="T8", path="/trial/claim")
    sid2 = claim2.json()["slip_id"]
    g2 = client.post("/trial/submit", json={"slip_id": sid2, "score": 91})
    assert g2.status_code == 200 and g2.json()["passed"] is True

    # 嵌套路径领单 + /score 提交别名 + employee_id/worker_id 工号字段别名。
    r = client.post("/trial/samples/QB/slips", json={"employee_id": "T77"})
    assert r.status_code == 201, r.text
    sid3 = r.json()["slip_id"]
    g3 = client.post(f"/trial-slips/{sid3}/score", json={"score": 73})  # QB 70±3 边界
    assert g3.status_code == 200 and g3.json()["passed"] is True, g3.text

    r = client.post("/questions/QC/trial-slips", params={"worker_id": "T88"})
    assert r.status_code == 201, r.text
    sid4 = r.json()["slip_id"]
    g4 = client.post(f"/trial-slips/{sid4}/score", json={"score": 90})  # QC 90±1
    assert g4.status_code == 200 and g4.json()["passed"] is True, g4.text

    # 正式领题接口同样接受 employee_id 别名（QC 已被 T88 通过 v1）。
    qc_sheet_png = sheet_png(boxes={"QC": (10, 10, 80, 60)})
    reg = client.post(
        "/sheets",
        data={"sheet_id": "S-ALIAS", "boxes": json.dumps(
            [{"qid": "QC", "x": 10, "y": 10, "w": 80, "h": 60}]
        )},
        files={"image": ("s.png", qc_sheet_png, "image/png")},
    )
    assert reg.status_code == 201, reg.text
    cred = official_credential(client, "S-ALIAS", "QC")  # QC 有样题 -> 裸领 403
    assert cred.status_code == 403
    cred = client.post(
        "/sheets/S-ALIAS/questions/QC/credential", json={"employee_id": "T88"}
    )
    assert cred.status_code == 200, cred.text
    assert cred.json()["teacher_id"] == "T88"


def test_trial_state_survives_restart(client, tmp_path, monkeypatch):
    set_sample(client, qid="Q1", std=80, tol=5, png=sample_png(value=0))
    pass_teacher(client, teacher="T1", qid="Q1", score=80)
    register_sheet(client, "S1")
    cred = official_credential(client, "S1", "Q1", teacher="T1").json()["credential"]
    outstanding = claim_slip(client, "Q1", "T1").json()["slip_id"]

    # 模拟进程重启：同一 DB 与密钥路径，新建 Store。
    main_module.store = main_module.Store(str(tmp_path / "ak.db"))

    assert client.get("/trial/samples/Q1").json()["current_version"] == 1
    quals = client.get("/teachers/T1/qualifications").json()["qualifications"]
    assert quals[0]["qualified"] is True
    slip = client.get(f"/trial-slips/{outstanding}").json()
    assert slip["status"] == "issued"
    assert client.get(f"/trial-slips/{outstanding}/image").status_code == 200

    # 重启后旧凭据签名与绑定资格仍可核验、可录分。
    verify = client.post("/credentials/verify", json={"credential": cred}).json()
    assert verify["signature_valid"] is True and verify["usable_for_grading"] is True
    score = client.post(
        "/sheets/S1/questions/Q1/score", json={"score": 83, "credential": cred}
    )
    assert score.status_code == 200, score.text

    # 重启后迟交那张未交单仍按 v1 规则受理（换样才作废）。
    g = grade_slip(client, outstanding, 79)
    assert g.status_code == 200 and g.json()["passed"] is True


def test_first_sample_set_invalidates_preexisting_legacy_credentials(client):
    """首次设样也要作废该题在“试评未启用”时期领到的未用正式凭据；
    已录分的旧凭据与成绩保留。"""
    register_sheet(client, "S1", marks={"Q1": 0, "Q2": 0})

    # 设样前的旧流程：不报名即可领凭据。
    legacy = official_credential(client, "S1", "Q1")
    assert legacy.status_code == 200
    assert legacy.json()["trial_enabled"] is False
    legacy_cred = legacy.json()["credential"]

    used = official_credential(client, "S1", "Q1")
    used_cred = used.json()["credential"]
    assert client.post(
        "/sheets/S1/questions/Q1/score", json={"score": 70, "credential": used_cred}
    ).status_code == 200
    # Q2 始终没有样题，旧流程不受 Q1 设样影响。
    q2_cred = official_credential(client, "S1", "Q2").json()["credential"]

    r = set_sample(client, qid="Q1", std=80, tol=5, png=sample_png(value=0))
    assert r.status_code == 200, r.text
    rep = r.json()
    assert rep["action"] == "created" and rep["version"] == 1
    assert rep["revoked_active_credentials"] == 1  # 仅那张未用的旧凭据
    assert rep["voided_trial_slips"] == 0 and rep["revoked_qualifications"] == 0

    verify = client.post("/credentials/verify", json={"credential": legacy_cred}).json()
    assert verify["usable_for_grading"] is False
    assert verify["status"] == "revoked"
    assert verify["revoke_reason"] == "sample_set"
    assert "样题已设置或更换" in verify["reason"] and "不可录分" in verify["reason"]
    assert client.post(
        "/sheets/S1/questions/Q1/score", json={"score": 1, "credential": legacy_cred}
    ).status_code == 403

    # 已用旧凭据与 70 分原样保留。
    verify_used = client.post("/credentials/verify", json={"credential": used_cred}).json()
    assert verify_used["status"] == "used"
    assert verify_used["usable_for_grading"] is False
    assert client.get("/sheets/S1/questions/Q1").json()["score"] == 70

    # Q2 无样题，领凭据/录分照旧。
    assert client.post(
        "/sheets/S1/questions/Q2/score", json={"score": 90, "credential": q2_cred}
    ).status_code == 200

    # Q1 此后进入试评门槛：裸领 403，工号+通过当前样题才可领。
    assert official_credential(client, "S1", "Q1").status_code == 403
    assert official_credential(client, "S1", "Q1", teacher="T1").status_code == 403
    pass_teacher(client, teacher="T1", qid="Q1", score=80)
    ok = official_credential(client, "S1", "Q1", teacher="T1")
    assert ok.status_code == 200, ok.text
    assert ok.json()["sample_version"] == 1


def test_claim_requires_identity_fields(client):
    set_sample(client)
    assert client.post("/trial-slips", json={}).status_code == 422
    assert client.post("/trial-slips", json={"qid": "Q1"}).status_code == 422
    assert client.post("/trial-slips", json={"teacher_id": "T1"}).status_code == 422
    assert claim_slip(client, qid="Q9", teacher="T1").status_code == 404
    quals = client.get("/teachers/UNKNOWN/qualifications").json()["qualifications"]
    assert len(quals) == 1
    assert quals[0]["qid"] == "Q1" and quals[0]["qualified"] is False
