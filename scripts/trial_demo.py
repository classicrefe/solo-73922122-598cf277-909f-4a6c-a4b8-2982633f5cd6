#!/usr/bin/env python3
"""Live end-to-end demo for the 试评校准 (trial calibration) workflow.

Against a running service (default http://127.0.0.1:8000):

    python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000   # repo root
    python3 scripts/trial_demo.py [base_url]

The script drives /docs-equivalent HTTP calls and explicitly exercises the two
delivery self-test scenarios:
  1. 换样后迟交试评 —— old slip submitted after replacement is rejected (409);
  2. 使用旧凭据 —— old unused official credential verifies as unusable and its
     score submission is rejected (403), while recorded scores survive.
"""

from __future__ import annotations

import io
import sys
import time

import httpx
from PIL import Image

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"

BOXES = {
    "Q1": (10, 10, 80, 60),
    "Q2": (110, 10, 80, 60),
    "Q3": (10, 90, 80, 60),
}
SIZE = (200, 160)

failures: list[str] = []


def check(label: str, condition: bool, detail: str = "") -> None:
    mark = "PASS" if condition else "FAIL"
    print(f"  [{mark}] {label}" + (f" -- {detail}" if detail and not condition else ""))
    if not condition:
        failures.append(label)


def gray_png(size: tuple[int, int] = (120, 80), value: int = 0) -> bytes:
    image = Image.new("L", size, 255)
    for yy in range(12, size[1] - 12):
        for xx in range(12, size[0] - 12):
            image.putpixel((xx, yy), value)
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def sheet_png(marks: dict[str, int] | None = None) -> bytes:
    image = Image.new("L", SIZE, 255)
    for qid, (x, y, w, h) in BOXES.items():
        value = (marks or {}).get(qid)
        if value is None:
            continue
        for yy in range(y + 2, y + h - 2):
            for xx in range(x + 2, x + w - 2):
                image.putpixel((xx, yy), value)
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def main() -> int:
    client = httpx.Client(base_url=BASE, timeout=30)
    health = client.get("/healthz")
    check("GET /healthz = 200", health.status_code == 200, health.text)

    stamp = int(time.time())
    sheet_id = f"TRIAL-DEMO-{stamp}"
    qid = "Q1"

    # ------------------------------------------------------------ 0. 登记答卷
    r = client.post(
        "/sheets",
        data={"sheet_id": sheet_id, "boxes": json_dumps_boxes()},
        files={"image": ("sheet.png", sheet_png(marks={"Q1": 0}), "image/png")},
    )
    check("登记答卷 201", r.status_code == 201, f"{r.status_code} {r.text}")
    r.raise_for_status()

    # --------------------------------------------- 1. 组长首次设样 v1 (80±5)
    v1_png = gray_png(value=0)
    r = client.post(
        "/trial/samples",
        data={"qid": qid, "standard_score": "80", "tolerance": "5"},
        files={"image": ("q1-sample-v1.png", v1_png, "image/png")},
    )
    check("组长首次设样 200", r.status_code == 200, f"{r.status_code} {r.text}")
    r.raise_for_status()
    v1 = r.json()
    check("首次设样 action=created version=1",
          v1["action"] == "created" and v1["version"] == 1, str(v1))
    version_old = v1["version"]

    # ----------------------------- 2. 老师报工号领试评单：只见单号与题图
    r = client.post("/trial-slips", json={"qid": qid, "teacher_id": "T1001"})
    check("T1001 领试评单 201", r.status_code == 201, f"{r.status_code} {r.text}")
    slip_1001 = r.json()["slip_id"]
    check("领单响应不含标准分/允许分差",
          "standard_score" not in r.text and "tolerance" not in r.text and "80" not in r.text,
          r.text[:200])
    img_resp = client.get(f"/trial-slips/{slip_1001}/image")
    check("试评单题图可取且与上传一致", img_resp.status_code == 200 and img_resp.content == v1_png,
          f"{img_resp.status_code}")

    r = client.post("/trial-slips", json={"qid": qid, "teacher_id": "T1002"})
    slip_1002 = r.json()["slip_id"]

    # --------------------------------------------- 3. 提交试评分与通过判定
    g = client.post(f"/trial-slips/{slip_1001}/grade", json={"score": 82}).json()
    check("T1001 试评 82：|82-80|=2≤5 通过", g["passed"] is True, str(g))
    g2 = client.post(f"/trial-slips/{slip_1002}/grade", json={"score": 70}).json()
    check("T1002 试评 70：|70-80|=10>5 不通过", g2["passed"] is False, str(g2))

    quals = client.get("/teachers/T1001/qualifications").json()["qualifications"]
    q1_qual = next(q for q in quals if q["qid"] == qid)
    check("T1001 当前样题资格 qualified=true", q1_qual["qualified"] is True, str(q1_qual))
    quals2 = client.get("/teachers/T1002/qualifications").json()["qualifications"]
    q1_qual2 = next(q for q in quals2 if q["qid"] == qid)
    check("T1002 无通过资格", q1_qual2["qualified"] is False, str(q1_qual2))

    view = client.get(f"/sheets/{sheet_id}").json()
    q1_row = next(q for q in view["questions"] if q["qid"] == qid)
    check("试评分未记入正式成绩（Q1 仍 pending）",
          q1_row["status"] == "pending" and q1_row["score"] is None, str(q1_row))

    # ----------------------------- 4. 启用试评的题：正式领题必须报工号+通过
    r = client.post(f"/sheets/{sheet_id}/questions/{qid}/credential")
    check("不报工号领正式凭据 -> 403", r.status_code == 403, f"{r.status_code} {r.text}")
    r = client.post(f"/sheets/{sheet_id}/questions/{qid}/credential",
                    json={"teacher_id": "T1002"})
    check("未通过当前样题的 T1002 领凭据 -> 403", r.status_code == 403,
          f"{r.status_code} {r.text}")
    r = client.post(f"/sheets/{sheet_id}/questions/{qid}/credential",
                    json={"teacher_id": "T1001"})
    check("通过的 T1001 领正式凭据 -> 200", r.status_code == 200, f"{r.status_code} {r.text}")
    cred_q1 = r.json()["credential"]
    check("凭据绑定工号与样题版本",
          r.json()["teacher_id"] == "T1001" and r.json()["sample_version"] == version_old,
          str({k: r.json().get(k) for k in ("teacher_id", "sample_version")}))
    r = client.post(f"/sheets/{sheet_id}/questions/{qid}/score",
                    json={"score": 88, "credential": cred_q1})
    check("T1001 凭绑定资格录 Q1=88 -> 200", r.status_code == 200, f"{r.status_code} {r.text}")

    # Q2 未启用试评：原有不报名流程照常。
    r = client.post(f"/sheets/{sheet_id}/questions/Q2/credential")
    check("Q2 无样题：不报名领凭据 -> 200", r.status_code == 200, f"{r.status_code} {r.text}")
    cred_q2 = r.json()["credential"]
    r = client.post(f"/sheets/{sheet_id}/questions/Q2/score",
                    json={"score": 90, "credential": cred_q2})
    check("Q2 录分 90 -> 200", r.status_code == 200, f"{r.status_code} {r.text}")

    # ================================================== 5. 交付自测场景 A
    # T1001 再领一张试评单但压着不交；同时领一张未使用的正式凭据。
    late_slip = client.post("/trial-slips",
                            json={"qid": qid, "teacher_id": "T1001"}).json()["slip_id"]
    old_cred = client.post(f"/sheets/{sheet_id}/questions/{qid}/credential",
                           json={"teacher_id": "T1001"}).json()["credential"]

    # 组长换样 v2：标准分 95、允许差 3、新题图。
    v2_png = gray_png(size=(120, 80), value=128)
    r = client.post(
        "/trial/samples",
        data={"qid": qid, "standard_score": "95", "tolerance": "3"},
        files={"image": ("q1-sample-v2.png", v2_png, "image/png")},
    )
    check("组长换样 v2 -> 200", r.status_code == 200, f"{r.status_code} {r.text}")
    rep = r.json()
    check("换样 version 递增且作废计数正确",
          rep["action"] == "replaced" and rep["version"] == version_old + 1
          and rep["revoked_active_credentials"] >= 1
          and rep["voided_trial_slips"] >= 1
          and rep["revoked_qualifications"] >= 1, str(rep))
    version_new = rep["version"]

    # 5a. 换样后迟交旧试评：分数按旧标准完全正确也必须拒。
    r = client.post(f"/trial-slips/{late_slip}/grade", json={"score": 80})
    check("换样后迟交旧试评 -> 409", r.status_code == 409,
          f"{r.status_code} {r.text[:160]}")
    slip_view = client.get(f"/trial-slips/{late_slip}").json()
    check("旧单状态=voided 且无试评结果",
          slip_view["status"] == "voided" and slip_view["trial_score"] is None,
          str(slip_view))

    # 5b. 旧正式凭据核验显示不可录分，录分被拒。
    v = client.post("/credentials/verify", json={"credential": old_cred}).json()
    check("旧凭据核验 usable_for_grading=false",
          v["usable_for_grading"] is False and v["status"] == "revoked", str(v))
    check("核验原因明示样题失效/不可录分",
          "样题" in v["reason"] and "不可录分" in v["reason"], v.get("reason", ""))
    r = client.post(f"/sheets/{sheet_id}/questions/{qid}/score",
                    json={"score": 99, "credential": old_cred})
    check("使用旧凭据录分 -> 403", r.status_code == 403, f"{r.status_code} {r.text}")

    # 5c. 换样前已录的 Q1=88 与 Q2=90 原样保留。
    view = client.get(f"/sheets/{sheet_id}").json()
    scores = {q["qid"]: q["score"] for q in view["questions"]}
    check("已录正式成绩保留 Q1=88 Q2=90", scores["Q1"] == 88 and scores["Q2"] == 90,
          str(scores))

    # 旧资格在新版本下失效。
    q1_qual = client.get("/teachers/T1001/qualifications").json()["qualifications"][0]
    check("T1001 旧资格对 v2 不再合格",
          q1_qual["qualified"] is False and q1_qual["current_sample_version"] == version_new
          and q1_qual["status"] == "revoked", str(q1_qual))
    r = client.post(f"/sheets/{sheet_id}/questions/{qid}/credential",
                    json={"teacher_id": "T1001"})
    check("未通过新样题前领凭据 -> 403", r.status_code == 403, f"{r.status_code} {r.text}")

    # --------------------------------------------- 6. 按新样题重新试评并录分
    new_slip = client.post("/trial-slips",
                            json={"qid": qid, "teacher_id": "T1001"}).json()["slip_id"]
    new_img = client.get(f"/trial-slips/{new_slip}/image")
    check("新单绑定 v2 题图", new_img.content == v2_png, f"{len(new_img.content)} bytes")
    g = client.post(f"/trial-slips/{new_slip}/grade", json={"score": 96}).json()
    check("新样 v2：96 与标准 95 差 1≤3 通过", g["passed"] is True and g["sample_version"] == version_new,
          str(g))
    r = client.post(f"/sheets/{sheet_id}/questions/{qid}/credential",
                    json={"teacher_id": "T1001"})
    check("重新通过后领凭据 -> 200", r.status_code == 200, f"{r.status_code} {r.text}")
    cred_q1_new = r.json()["credential"]
    r = client.post(f"/sheets/{sheet_id}/questions/{qid}/score",
                    json={"score": 92, "credential": cred_q1_new})
    check("新凭据录 Q1=92 -> 200", r.status_code == 200, f"{r.status_code} {r.text}")

    # Q3 照常录分，总分齐。
    cred_q3 = client.post(f"/sheets/{sheet_id}/questions/Q3/credential").json()["credential"]
    client.post(f"/sheets/{sheet_id}/questions/Q3/score", json={"score": 70, "credential": cred_q3})
    view = client.get(f"/sheets/{sheet_id}").json()
    check("三题齐录总分 = 92+90+70 = 252",
          view["submitted_state_complete"] is True and view["total_score"] == 252,
          f"complete={view['submitted_state_complete']} total={view['total_score']}")

    # --------------------------------------------- 7. 设样失败沿用原状态 + 检查口
    rgb = io.BytesIO()
    Image.new("RGB", (60, 40), (10, 20, 30)).save(rgb, format="PNG")
    r = client.post(
        "/trial/samples",
        data={"qid": qid, "standard_score": "100", "tolerance": "5"},
        files={"image": ("rgb.png", rgb.getvalue(), "image/png")},
    )
    check("RGB 坏图设样 -> 422", r.status_code == 422, f"{r.status_code}")
    cur = client.get(f"/trial/samples/{qid}").json()
    check("设样失败后当前版本仍是 v2", cur["current_version"] == version_new, str(cur.get("current_version")))
    check("v2 题图未被坏图替换", client.get(f"/trial/samples/{qid}/image").content == v2_png)

    candidate = gray_png(size=(130, 85), value=55)
    r = client.post("/trial/samples/check",
                    files={"image": ("candidate.png", candidate, "image/png")})
    check("检查新样图接口 valid=true 且不落库",
          r.status_code == 200 and r.json()["valid"] is True
          and client.get(f"/trial/samples/{qid}").json()["current_version"] == version_new,
          r.text[:200])

    # --------------------------------------------- 8. 列表/别名冒烟
    slips = client.get("/trial-slips", params={"qid": qid}).json()["slips"]
    check("试评单列表可查（含 voided/submitted）",
          any(s["slip_id"] == late_slip and s["status"] == "voided" for s in slips)
          and any(s["slip_id"] == new_slip and s["status"] == "submitted" for s in slips),
          f"{len(slips)} slips")
    r = client.post("/trial/claims", json={"qid": qid, "teacher_id": "T1003"})
    check("别名 POST /trial/claims 可用", r.status_code == 201, f"{r.status_code}")

    print("\n" + ("=" * 64))
    if failures:
        print(f"DEMO 完成，但有 {len(failures)} 项检查失败: {failures}")
        return 1
    print(f"DEMO 全部检查通过（服务 {BASE}，答卷 {sheet_id}）")
    return 0


def json_dumps_boxes() -> str:
    import json
    return json.dumps([
        {"qid": q, "x": x, "y": y, "w": w, "h": h}
        for q, (x, y, w, h) in BOXES.items()
    ])


if __name__ == "__main__":
    raise SystemExit(main())
