#!/usr/bin/env python3
"""Live demo against a running service (default http://127.0.0.1:8000).

Run:  python3 scripts/demo.py [base_url]
Requires: httpx, pillow (see requirements-dev.txt)
"""

from __future__ import annotations

import io
import json
import sys

import httpx
from PIL import Image

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
BOXES = {"Q1": (10, 10, 90, 60), "Q2": (110, 10, 90, 60), "Q3": (10, 90, 90, 60)}
SIZE = (210, 160)
ORIGINAL_MARKS = {"Q1": 0, "Q3": 0}  # Q2 原卷空白；补扫后 Q2 才有笔画


def sheet_png(marks: dict[str, int], size: tuple[int, int] = SIZE) -> bytes:
    image = Image.new("L", size, 255)
    for qid, (x, y, w, h) in BOXES.items():
        if qid in marks:
            for yy in range(y + 2, y + h - 2):
                for xx in range(x + 2, x + w - 2):
                    image.putpixel((xx, yy), marks[qid])
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def show(client: httpx.Client, sheet: str) -> None:
    view = client.get(f"/sheets/{sheet}").json()
    rows = [
        f"  {q['qid']}: {q['status']:>7} score={q['score']} fp={q['fingerprint'][:8]}"
        for q in view["questions"]
    ]
    print("  待评:", view["pending_questions"], "| 总分:", view["total_score"])
    print("\n".join(rows))


def register(client: httpx.Client, sheet: str) -> None:
    boxes = [{"qid": q, "x": b[0], "y": b[1], "w": b[2], "h": b[3]} for q, b in BOXES.items()]
    resp = client.post(
        "/sheets",
        data={"sheet_id": sheet, "boxes": json.dumps(boxes)},
        files={"image": ("sheet.png", sheet_png(ORIGINAL_MARKS), "image/png")},
    )
    resp.raise_for_status()
    print(f"[登记] {sheet}: {resp.json()['total_questions']} 题，全部待评")


def grade(client: httpx.Client, sheet: str, qid: str, score: float) -> str:
    cred = client.post(f"/sheets/{sheet}/questions/{qid}/credential").json()
    resp = client.post(
        f"/sheets/{sheet}/questions/{qid}/score",
        json={"score": score, "credential": cred["credential"]},
    )
    resp.raise_for_status()
    print(f"[录分] {qid}={score} 凭据={cred['credential'][:28]}…")
    return cred["credential"]


def main() -> None:
    client = httpx.Client(base_url=BASE, timeout=30)
    import time

    sheet = f"DEMO-{int(time.time())}"

    print("== 1. 登记答卷，填三题答题框 ==")
    register(client, sheet)
    print("\n== 2. 逐题领取凭据并录分 ==")
    for qid, value in (("Q1", 80), ("Q2", 90), ("Q3", 70)):
        grade(client, sheet, qid, value)
    print("[查卷] 三题已评，总分 =", client.get(f"/sheets/{sheet}").json()["total_score"])

    print("\n== 3. 补扫：只改 Q2 的作答像素 ==")
    resp = client.post(
        f"/sheets/{sheet}/rescans",
        files={"image": ("rescan.png", sheet_png({"Q1": 0, "Q2": 30, "Q3": 0}), "image/png")},
    )
    resp.raise_for_status()
    print("[补扫] 变化题:", resp.json()["changed_questions"])
    show(client, sheet)

    print("\n== 4. 重新领取 Q2 凭据并录分 ==")
    grade(client, sheet, "Q2", 60)
    print("[查卷] 总分 =", client.get(f"/sheets/{sheet}").json()["total_score"])

    print("\n== 5. 换回原图补扫：Q2 再次失效，Q1/Q3 照用 ==")
    resp = client.post(
        f"/sheets/{sheet}/rescans",
        files={"image": ("revert.png", sheet_png(ORIGINAL_MARKS), "image/png")},
    )
    resp.raise_for_status()
    print("[补扫] 变化题:", resp.json()["changed_questions"])
    show(client, sheet)

    print("\n== 6. 坏图退回：尺寸不符的补扫不改动原卷 ==")
    bad = client.post(
        f"/sheets/{sheet}/rescans",
        files={"image": ("bad.png", sheet_png(ORIGINAL_MARKS, size=(SIZE[0] + 1, SIZE[1])), "image/png")},
    )
    print("[坏图] HTTP", bad.status_code, bad.json()["detail"])
    print("[查卷] 待评与分数保持:", client.get(f"/sheets/{sheet}").json()["pending_questions"])


if __name__ == "__main__":
    main()
