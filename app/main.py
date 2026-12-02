"""FastAPI interface for rescan-aware answer-sheet regrading."""

from __future__ import annotations

import base64
import json
import math
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field

from . import images
from .store import Store, StoreError, sha256_hex

DB_PATH = os.environ.get("AK_DB_PATH", str(Path(__file__).resolve().parent.parent / "data" / "ak.db"))

store: Store | None = None


def get_store() -> Store:
    assert store is not None
    return store


@asynccontextmanager
async def lifespan(app: FastAPI):
    global store
    store = Store(DB_PATH)
    yield


app = FastAPI(
    title="答卷补扫重评服务",
    description=(
        "登记单页答卷、按题领取框内图像与评分凭据、提交补扫图并只重评图像变化的题。\n\n"
        "演示顺序：先 `POST /sheets` 登记试卷，再对某题 `POST .../credential` 领取凭据，"
        "然后 `POST .../score` 录分；补扫时调用 `POST /sheets/{sheet_id}/rescans`，"
        "随后用 `GET /sheets/{sheet_id}` 查看只有变化题回到待评状态。"
    ),
    version="1.0.0",
    lifespan=lifespan,
)


# --------------------------------------------------------------------- models
class Box(BaseModel):
    qid: str = Field(..., min_length=1, max_length=64, description="题号")
    x: int = Field(..., ge=0, description="框左上角列坐标")
    y: int = Field(..., ge=0, description="框左上角行坐标")
    w: int = Field(..., gt=0, description="框宽")
    h: int = Field(..., gt=0, description="框高")


class ScoreIn(BaseModel):
    score: float = Field(..., ge=0, description="本题得分")
    credential: str = Field(..., description="领取时返回的评分凭据")


class CredentialQuery(BaseModel):
    credential: str


@app.get("/", summary="服务说明")
def root():
    return {
        "service": "答卷补扫重评服务",
        "docs": "/docs",
        "state_model": (
            "每卷保存当前已入账图像与逐题像素指纹；补扫只与提交前的当前图像逐题比较，"
            "变化题旧分与旧凭据失效，其余题原样保留。"
        ),
    }


@app.get("/healthz", summary="健康检查")
def healthz():
    return {"status": "ok"}


def _read_upload(upload: UploadFile, *, max_bytes: int = 20 * 1024 * 1024) -> bytes:
    data = upload.file.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise HTTPException(status_code=413, detail="文件过大")
    return data


def _load_sheet_image(data: bytes):
    try:
        return images.load_gray_png(data)
    except images.ImageValidationError as exc:
        raise HTTPException(status_code=422, detail=f"坏图退回：{exc}") from exc


def _validate_box(box: Box, width: int, height: int) -> None:
    if box.x + box.w > width or box.y + box.h > height:
        raise HTTPException(
            status_code=422,
            detail=f"题目 {box.qid} 的答题框超出图像范围 ({width}x{height})",
        )


def _store_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except StoreError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


# ------------------------------------------------------------------- register
@app.post("/sheets", status_code=201, summary="登记答卷")
def register_sheet(
    sheet_id: Annotated[str, Form(description="卷号，唯一", examples=["S-2026-0001"])],
    image: Annotated[UploadFile, File(description="8 位灰度 PNG，单页答卷")],
    boxes: Annotated[
        str,
        Form(
            description="各题矩形答题框的 JSON 数组",
            examples=['[{"qid":"Q1","x":10,"y":10,"w":100,"h":60}]'],
        ),
    ],
):
    data = _read_upload(image)
    image_obj = _load_sheet_image(data)
    try:
        parsed = json.loads(boxes)
        box_list = [Box(**item) for item in parsed]
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"答题框参数无效: {exc}") from exc
    if not box_list:
        raise HTTPException(status_code=422, detail="至少需要一个答题框")
    qids = [b.qid for b in box_list]
    if len(qids) != len(set(qids)):
        raise HTTPException(status_code=422, detail="题号重复")
    for box in box_list:
        _validate_box(box, image_obj.width, image_obj.height)

    fingerprints = {
        box.qid: images.crop_fingerprint(image_obj, box.model_dump()) for box in box_list
    }
    _store_call(
        get_store().create_sheet,
        sheet_id,
        data,
        image_obj.width,
        image_obj.height,
        [b.model_dump() for b in box_list],
        fingerprints,
    )
    view = _store_call(get_store().sheet_view, sheet_id)
    return view


# ----------------------------------------------------------------------- rescan
@app.post("/sheets/{sheet_id}/rescans", summary="提交补扫图")
def submit_rescan(
    sheet_id: str,
    image: Annotated[UploadFile, File(description="已对齐、同尺寸的 8 位灰度 PNG")],
):
    data = _read_upload(image)
    # Validate fully before touching any stored state.
    try:
        image_obj = _load_sheet_image(data)
    except HTTPException as exc:
        _store_call(get_store().sheet, sheet_id)  # 404 for unknown sheet
        _store_call(get_store().record_rejected_submission, sheet_id, sha256_hex(data),
                    str(exc.detail))
        raise
    sheet = _store_call(get_store().sheet, sheet_id)
    if (image_obj.width, image_obj.height) != (sheet["width"], sheet["height"]):
        reason = (
            f"坏图退回：补扫尺寸 {image_obj.width}x{image_obj.height} 与本卷 "
            f"{sheet['width']}x{sheet['height']} 不一致"
        )
        _store_call(get_store().record_rejected_submission, sheet_id,
                    sha256_hex(data), reason)
        raise HTTPException(status_code=422, detail=reason)

    boxes = _store_call(get_store().sheet_boxes, sheet_id)
    fingerprints = {box["qid"]: images.crop_fingerprint(image_obj, box) for box in boxes}

    return _store_call(get_store().submit_rescan, sheet_id, data, fingerprints)


@app.get("/sheets/{sheet_id}/submissions", summary="补扫提交记录")
def list_submissions(sheet_id: str):
    return _store_call(get_store().submissions, sheet_id)


# ------------------------------------------------------------------- questions
@app.get("/sheets/{sheet_id}", summary="查卷")
def get_sheet(sheet_id: str):
    return _store_call(get_store().sheet_view, sheet_id)


@app.get("/sheets/{sheet_id}/questions/{qid}", summary="查单题当前状态")
def get_question(sheet_id: str, qid: str):
    row = _store_call(get_store().question, sheet_id, qid)
    graded = row["score"] is not None
    return {
        "sheet_id": sheet_id,
        "qid": row["qid"],
        "box": {"x": row["x"], "y": row["y"], "w": row["w"], "h": row["h"]},
        "fingerprint": row["fingerprint"],
        "status": "graded" if graded else "pending",
        "score": row["score"],
        "graded_at": row["graded_at"],
    }


@app.get(
    "/sheets/{sheet_id}/questions/{qid}/image",
    summary="取框内图像",
    response_class=Response,
    responses={200: {"content": {"image/png": {}}}},
)
def get_crop(sheet_id: str, qid: str):
    row = _store_call(get_store().question, sheet_id, qid)
    image_obj = images.load_gray_png(_store_call(get_store().current_image, sheet_id))
    crop = images.crop_png_bytes(image_obj, {
        "x": row["x"], "y": row["y"], "w": row["w"], "h": row["h"],
    })
    return Response(content=crop, media_type="image/png",
                    headers={"X-Fingerprint": row["fingerprint"]})


@app.post("/sheets/{sheet_id}/questions/{qid}/credential", summary="领取框内图与评分凭据")
def issue_credential(sheet_id: str, qid: str):
    credential, fingerprint, score, graded_at = _store_call(
        get_store().issue_credential, sheet_id, qid
    )
    row = _store_call(get_store().question, sheet_id, qid)
    image_obj = images.load_gray_png(_store_call(get_store().current_image, sheet_id))
    crop = images.crop_png_bytes(image_obj, {
        "x": row["x"], "y": row["y"], "w": row["w"], "h": row["h"],
    })
    return {
        "sheet_id": sheet_id,
        "qid": qid,
        "credential": credential,
        "fingerprint": fingerprint,
        "status": "graded" if score is not None else "pending",
        "current_score": score,
        "graded_at": graded_at,
        "crop_sha256": sha256_hex(crop),
        "crop_png_base64": base64.b64encode(crop).decode("ascii"),
        "usage": "把 credential 连同分数提交到 POST /sheets/{sheet_id}/questions/{qid}/score",
    }


@app.post("/sheets/{sheet_id}/questions/{qid}/score", summary="录分入账")
def record_score(sheet_id: str, qid: str, payload: ScoreIn):
    if not math.isfinite(payload.score) or math.isnan(payload.score):
        raise HTTPException(status_code=422, detail="分数必须为有限数值")
    return _store_call(
        get_store().record_score, sheet_id, qid, payload.score, payload.credential
    )


@app.post("/credentials/verify", summary="核验评分凭据")
def verify_credential(payload: CredentialQuery):
    return get_store().verify_credential(payload.credential)
