"""FastAPI interface for rescan-aware regrading and 试评校准.

Two linked workflows live here:

* 答卷补扫重评：登记试卷、按题领取框内图像与评分凭据、录分、提交补扫并只重评
  像素变化的题（原有能力，保持兼容）。
* 试评校准：组长按题号上传 8 位灰度 PNG 样题并填写标准分与允许分差；老师报工号
  领取试评单（响应只含单号与题图），提交试评分，|试评分-标准分| ≤ 允许分差才算
  通过。启用试评的题，正式领取凭据必须报工号且持有当前样题的通过资格；换样会
  原子地作废旧正式凭据、旧试评单与通过资格。
"""

from __future__ import annotations

import base64
import json
import math
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

from fastapi import Body, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field

from . import images
from .store import Store, StoreError, sha256_hex

DB_PATH = os.environ.get("AK_DB_PATH", str(Path(__file__).resolve().parent.parent / "data" / "ak.db"))
SECRET_PATH = os.environ.get("AK_SECRET_PATH")

store: Store | None = None


def get_store() -> Store:
    assert store is not None
    return store


@asynccontextmanager
async def lifespan(app: FastAPI):
    global store
    store = Store(DB_PATH, SECRET_PATH)
    app.state.store = store
    yield


app = FastAPI(
    title="阅卷服务：补扫重评 + 试评校准",
    description=(
        "本服务提供两套串联的流程：\n\n"
        "**A. 答卷补扫重评（原有）**：`POST /sheets` 登记试卷 → "
        "`POST /sheets/{sheet_id}/questions/{qid}/credential` 领凭据 → "
        "`POST .../score` 录分 → `POST /sheets/{sheet_id}/rescans` 补扫。\n\n"
        "**B. 试评校准（新增）**：组长 `POST /trial/samples`（multipart：qid、"
        "standard_score、tolerance、image）设样/换样 → 老师 `POST /trial-slips`"
        "（JSON：qid、teacher_id）报工号领试评单，返回只有单号与题图 → "
        "`POST /trial-slips/{slip_id}/grade` 提交试评分，相差不超过允许分差即通过 → "
        "通过后在 A 的正式领题接口带上 `teacher_id`（JSON body 或查询参数）才能领到凭据，"
        "录分时再次核验凭据绑定的当前资格。\n\n"
        "换样入账会在同一事务内作废该题全部未用正式凭据、旧试评单与通过资格；"
        "设样失败（坏图/非法分数）完全沿用原状态。"
    ),
    version="2.0.0",
    lifespan=lifespan,
    openapi_tags=[
        {"name": "试评-组长设样", "description": "按题号上传 8 位灰度 PNG 样题、标准分与允许分差；设样/换样"},
        {"name": "试评-老师领单与评分", "description": "报工号领试评单（只见单号与题图）、提交试评分、查单"},
        {"name": "试评-资格核验", "description": "老师当前样题通过资格查询"},
        {"name": "答卷登记与补扫", "description": "试卷登记、查卷、补扫与提交记录"},
        {"name": "正式领题与录分", "description": "取题图、领评分凭据、录分、凭据核验"},
    ],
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


class TeacherIdentityIn(BaseModel):
    teacher_id: str | None = Field(default=None, description="老师工号；启用试评的题正式领题时必填")


class TrialClaimIn(BaseModel):
    qid: str = Field(..., min_length=1, max_length=64, description="题号（与组长设样的题号一致）")
    teacher_id: str = Field(..., min_length=1, max_length=64, description="老师工号")


class TrialGradeIn(BaseModel):
    score: float = Field(..., ge=0, description="老师对样题的试评分（非负有限数值）")


TEACHER_ID_FIELDS = (
    "teacher_id", "employee_id", "emp_id", "worker_id", "staff_id", "job_number",
)
QID_FIELDS = ("qid", "question_id", "qid_no", "question")


def _clean_identity(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _identity_from_mapping(data: Any, names: tuple[str, ...]) -> str | None:
    getter = getattr(data, "get", None)
    if not callable(getter):
        return None
    for name in names:
        value = getter(name)
        if value is not None and not isinstance(value, UploadFile) and str(value).strip():
            return str(value).strip()
    return None


def _parse_nonneg_float(raw: Any, label: str) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"{label}必须是数值") from exc
    if not math.isfinite(value) or value < 0:
        raise HTTPException(status_code=422, detail=f"{label}必须是非负有限数值")
    return value


async def _teacher_id_from_request(request: Request) -> str | None:
    """Read 工号 from query string, JSON body or form body.

    Accepts the canonical ``teacher_id`` plus common alternative field names.
    """
    for name in TEACHER_ID_FIELDS:
        tid = _clean_identity(request.query_params.get(name))
        if tid:
            return tid
    ctype = request.headers.get("content-type", "").lower()
    try:
        if "application/json" in ctype:
            body = await request.json()
            return _identity_from_mapping(body, TEACHER_ID_FIELDS)
        elif "application/x-www-form-urlencoded" in ctype or "multipart/form-data" in ctype:
            form = await request.form()
            return _identity_from_mapping(form, TEACHER_ID_FIELDS)
    except Exception:
        return None
    return None


@app.get("/", summary="服务说明")
def root():
    return {
        "service": "阅卷服务：补扫重评 + 试评校准",
        "docs": "/docs",
        "workflows": {
            "trial_calibration": (
                "组长 POST /trial/samples 设样（qid + 8位灰度PNG + standard_score + tolerance）；"
                "老师 POST /trial-slips 报工号领单（仅返回单号与题图）；"
                "POST /trial-slips/{slip_id}/grade 提交试评分，|分差|≤允许值即通过；"
                "通过后正式领凭据时带 teacher_id。"
            ),
            "rescan_regrade": (
                "每卷保存当前已入账图像与逐题像素指纹；补扫只与提交前的当前图像逐题比较，"
                "变化题旧分与旧凭据失效，其余题原样保留。"
            ),
        },
        "state_model": (
            "样题按题号版本化；当前样题版本决定试评通过资格与正式领题门槛。"
            "设样/换样在单个事务内失效该题未用正式凭据、旧试评单与通过资格；"
            "已录正式成绩与其他题不受影响。"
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


@app.post(
    "/sheets/{sheet_id}/questions/{qid}/credential",
    summary="领取框内图与评分凭据（启用试评的题须报工号且通过当前样题）",
)
async def issue_credential(
    sheet_id: str,
    qid: str,
    request: Request,
    teacher_id: Annotated[
        str | None,
        Query(
            description="老师工号。该题号已启用试评时必填，且该工号须持有当前样题的通过资格；"
            "也可用 JSON body {\"teacher_id\": \"T001\"} 或表单字段提交。"
        ),
    ] = None,
):
    tid = _clean_identity(teacher_id)
    if tid is None:
        tid = await _teacher_id_from_request(request)
    (
        credential,
        fingerprint,
        score,
        graded_at,
        bound_teacher,
        sample_version,
    ) = _store_call(get_store().issue_credential, sheet_id, qid, tid)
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
        "teacher_id": bound_teacher,
        "sample_version": sample_version,
        "trial_enabled": sample_version is not None,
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


# ============================================================== 试评校准 API
TAG_LEADER = "试评-组长设样"
TAG_TEACHER = "试评-老师领单与评分"
TAG_QUAL = "试评-资格核验"


async def _set_sample_core(
    request: Request,
    qid_form: str | None,
    standard_form: float | None,
    tolerance_form: float | None,
    image_form: UploadFile | None,
) -> dict:
    """Shared 设样/换样 implementation.

    The image is fully decoded and every field validated **before** the store
    transaction, so a failed 设样 leaves the previous sample, slips,
    qualifications and credentials untouched.
    """
    form = await request.form()

    def form_field(*names: str) -> str | None:
        for name in names:
            value = form.get(name)
            if value is not None and not isinstance(value, UploadFile) and str(value).strip():
                return str(value).strip()
        return None

    qid_value = _clean_identity(qid_form) or form_field(
        "qid", "question_id", "qid_no", "question", "题号"
    )
    if not qid_value:
        raise HTTPException(status_code=422, detail="缺少题号 qid")

    if standard_form is not None:
        standard_raw: Any = standard_form
    else:
        standard_raw = form_field(
            "standard_score", "standard", "std_score", "standard_score_value", "标准分"
        )
    if standard_raw is None:
        raise HTTPException(status_code=422, detail="缺少标准分 standard_score")
    standard_score = _parse_nonneg_float(standard_raw, "标准分")

    if tolerance_form is not None:
        tolerance_raw: Any = tolerance_form
    else:
        tolerance_raw = form_field(
            "tolerance", "allowed_diff", "allowed_difference", "allowed_tolerance",
            "score_tolerance", "allowance", "允许分差",
        )
    if tolerance_raw is None:
        raise HTTPException(status_code=422, detail="缺少允许分差 tolerance")
    tolerance = _parse_nonneg_float(tolerance_raw, "允许分差")

    upload = image_form
    if upload is None:
        for key, value in form.multi_items():
            if isinstance(value, UploadFile) and key in (
                "image", "sample_image", "sample", "file", "png", "样题图", "样题"
            ):
                upload = value
                break
    if upload is None:
        for value in form.values():
            if isinstance(value, UploadFile):
                upload = value
                break
    if upload is None:
        raise HTTPException(status_code=422, detail="缺少样题图片 image（8 位灰度 PNG）")

    data = _read_upload(upload)
    image_obj = _load_sheet_image(data)  # 422 on any bad image, before DB touch
    fingerprint = images.image_fingerprint(image_obj)
    result = _store_call(
        get_store().set_sample,
        qid_value, data, image_obj.width, image_obj.height,
        fingerprint, standard_score, tolerance,
    )
    result["image_url"] = f"/trial/samples/{qid_value}/image"
    return result


@app.post(
    "/trial/samples", tags=[TAG_LEADER], status_code=200,
    summary="组长设样/换样：按题号上传 8 位灰度 PNG，填标准分与允许分差",
)
@app.post("/samples", tags=[TAG_LEADER], summary="组长设样/换样（路径别名 /samples）")
@app.post("/trial/sample", tags=[TAG_LEADER], summary="组长设样/换样（路径别名 /trial/sample）")
async def set_trial_sample(
    request: Request,
    qid: Annotated[str | None, Form(description="题号，例如 Q1；同题号再次提交即换样")] = None,
    standard_score: Annotated[
        float | None, Form(description="标准分（非负有限数值），例如 80")
    ] = None,
    tolerance: Annotated[
        float | None, Form(description="允许分差（非负）；|试评分-标准分| ≤ 此值算通过，例如 5")
    ] = None,
    image: Annotated[UploadFile | None, File(description="样题图：仅接受 8 位灰度 PNG")] = None,
):
    return await _set_sample_core(request, qid, standard_score, tolerance, image)


@app.post(
    "/questions/{qid}/sample", tags=[TAG_LEADER],
    summary="按路径题号设样/换样（别名：qid 在路径中，表单仍需 standard_score/tolerance/image）",
)
async def set_trial_sample_by_path(
    qid: str,
    request: Request,
    standard_score: Annotated[float | None, Form(description="标准分")] = None,
    tolerance: Annotated[float | None, Form(description="允许分差")] = None,
    image: Annotated[UploadFile | None, File(description="8 位灰度 PNG 样题图")] = None,
):
    return await _set_sample_core(request, qid, standard_score, tolerance, image)


@app.post(
    "/trial/samples/check", tags=[TAG_LEADER],
    summary="检查新样图：只做 8 位灰度 PNG 校验并返回指纹，不写入、不影响当前规则",
)
@app.post("/samples/check", tags=[TAG_LEADER], summary="检查新样图（别名）")
async def check_trial_sample(
    image: Annotated[UploadFile, File(description="待检查的候选样题 PNG")],
):
    data = _read_upload(image)
    image_obj = _load_sheet_image(data)
    return {
        "valid": True,
        "width": image_obj.width,
        "height": image_obj.height,
        "mode": image_obj.mode,
        "fingerprint": images.image_fingerprint(image_obj),
        "image_sha256": sha256_hex(data),
        "note": "检查未入账；当前样题、试评与录分规则不受影响",
    }


@app.get("/trial/samples", tags=[TAG_LEADER], summary="列出当前全部样题（组长视角，含标准分/允许分差）")
def list_trial_samples():
    return {"samples": _store_call(get_store().list_samples)}


@app.get("/trial/samples/{qid}", tags=[TAG_LEADER], summary="查当前样题详情与历史版本")
@app.get("/samples/{qid}", tags=[TAG_LEADER], summary="查当前样题详情（别名）")
def get_trial_sample(qid: str):
    return _store_call(get_store().get_sample, qid)


@app.get(
    "/trial/samples/{qid}/image", tags=[TAG_LEADER],
    summary="取当前样题原图（PNG，响应头 X-Fingerprint / X-Sample-Version）",
    response_class=Response, responses={200: {"content": {"image/png": {}}}},
)
@app.get(
    "/samples/{qid}/image", tags=[TAG_LEADER],
    summary="取当前样题原图（别名）", response_class=Response,
    responses={200: {"content": {"image/png": {}}}},
)
def get_trial_sample_image(qid: str):
    data, fingerprint, version = _store_call(get_store().sample_image, qid)
    return Response(
        content=data, media_type="image/png",
        headers={"X-Fingerprint": fingerprint, "X-Sample-Version": str(version)},
    )


def _claim_response(claimed: dict) -> dict:
    image_bytes = claimed["image"]
    slip_id = claimed["slip_id"]
    # 严格只回单号与题图：标准分、允许分差、样题版本等一律不出现在领单响应里。
    return {
        "slip_id": slip_id,
        "content_type": "image/png",
        "image_url": f"/trial-slips/{slip_id}/image",
        "image_png_base64": base64.b64encode(image_bytes).decode("ascii"),
    }


@app.post("/trial-slips", tags=[TAG_TEACHER], status_code=201,
          operation_id="claim_trial_slip",
          summary="老师报工号领取试评单（响应只含单号与题图，不含标准分/允许分差）")
@app.post("/trial/claims", tags=[TAG_TEACHER], status_code=201,
          operation_id="claim_trial_claims_alias",
          summary="领取试评单（别名 /trial/claims）")
@app.post("/trial/claim", tags=[TAG_TEACHER], status_code=201,
          operation_id="claim_trial_claim_alias",
          summary="领取试评单（别名 /trial/claim）")
@app.post("/trial/slips", tags=[TAG_TEACHER], status_code=201,
          operation_id="claim_trial_slash_slips_alias",
          summary="领取试评单（别名 /trial/slips）")
async def claim_trial_slip(
    request: Request,
    payload: Annotated[TrialClaimIn | None, Body(description="qid 题号 + teacher_id 工号")] = None,
    qid: Annotated[str | None, Query(description="题号（也可放在 JSON body）")] = None,
    teacher_id: Annotated[str | None, Query(description="工号（也可放在 JSON body）")] = None,
):
    qid_value = _clean_identity(payload.qid if payload is not None else qid) or _clean_identity(qid)
    tid_value = (
        _clean_identity(payload.teacher_id if payload is not None else teacher_id)
        or _clean_identity(teacher_id)
    )
    if qid_value is None or tid_value is None:
        # 兼容 query / form / 非标准字段名等调用方式。
        try:
            ctype = request.headers.get("content-type", "").lower()
            if "application/json" in ctype:
                body = await request.json()
                qid_value = qid_value or _identity_from_mapping(body, QID_FIELDS)
                tid_value = tid_value or _identity_from_mapping(body, TEACHER_ID_FIELDS)
            elif "form" in ctype:
                form = await request.form()
                qid_value = qid_value or _identity_from_mapping(form, QID_FIELDS)
                tid_value = tid_value or _identity_from_mapping(form, TEACHER_ID_FIELDS)
        except Exception:
            pass
    if not qid_value or not tid_value:
        raise HTTPException(status_code=422, detail="领取试评单需要 qid（题号）与 teacher_id（工号）")

    claimed = _store_call(get_store().claim_trial_slip, qid_value, tid_value)
    return _claim_response(claimed)


@app.post(
    "/trial/samples/{qid}/slips", tags=[TAG_TEACHER], status_code=201,
    summary="按路径题号领试评单（别名：qid 在路径，工号走 query/JSON/form 的 teacher_id）",
)
@app.post(
    "/questions/{qid}/trial-slips", tags=[TAG_TEACHER], status_code=201,
    summary="按路径题号领试评单（嵌套别名）",
)
async def claim_trial_slip_by_path(qid: str, request: Request):
    tid_value = await _teacher_id_from_request(request)
    if not tid_value:
        raise HTTPException(status_code=422, detail="领取试评单需要老师工号 teacher_id")
    claimed = _store_call(get_store().claim_trial_slip, qid, tid_value)
    return _claim_response(claimed)


@app.get("/trial-slips", tags=[TAG_TEACHER], summary="试评单列表（可按 teacher_id/qid/status 过滤）")
def list_trial_slips(
    teacher_id: Annotated[str | None, Query(description="按工号过滤")] = None,
    qid: Annotated[str | None, Query(description="按题号过滤")] = None,
    status: Annotated[str | None, Query(description="issued / submitted / voided")] = None,
):
    return {"slips": _store_call(get_store().list_trial_slips, teacher_id, qid, status)}


@app.get("/trial-slips/{slip_id}", tags=[TAG_TEACHER], summary="查试评单状态与试评结果")
def get_trial_slip(slip_id: str):
    return _store_call(get_store().trial_slip_view, slip_id)


@app.get(
    "/trial-slips/{slip_id}/image", tags=[TAG_TEACHER],
    summary="取试评单题图（领单时绑定的那一版样图，换样后仍可取）",
    response_class=Response, responses={200: {"content": {"image/png": {}}}},
)
def get_trial_slip_image(slip_id: str):
    data, fingerprint = _store_call(get_store().slip_image, slip_id)
    return Response(
        content=data, media_type="image/png",
        headers={"X-Fingerprint": fingerprint, "X-Slip-Id": slip_id},
    )


@app.post(
    "/trial-slips/{slip_id}/grade", tags=[TAG_TEACHER],
    summary="提交试评分；|试评分-标准分| ≤ 允许分差 才通过，试评分不入正式成绩",
)
@app.post(
    "/trial-slips/{slip_id}/submit", tags=[TAG_TEACHER],
    summary="提交试评分（别名 /submit）",
)
@app.post(
    "/trial-slips/{slip_id}/score", tags=[TAG_TEACHER],
    summary="提交试评分（别名 /score，与正式录分路径命名一致）",
)
def grade_trial_slip(slip_id: str, payload: TrialGradeIn):
    if not math.isfinite(payload.score):
        raise HTTPException(status_code=422, detail="试评分必须为有限数值")
    return _store_call(get_store().submit_trial_grade, slip_id, payload.score)


class TrialGradeBySlipIn(BaseModel):
    slip_id: str = Field(..., min_length=1)
    score: float = Field(..., ge=0)


@app.post("/trial/submit", tags=[TAG_TEACHER], summary="按单号提交试评分（别名：body 带 slip_id/score）")
def submit_trial_grade_by_id(payload: TrialGradeBySlipIn):
    if not math.isfinite(payload.score):
        raise HTTPException(status_code=422, detail="试评分必须为有限数值")
    return _store_call(get_store().submit_trial_grade, payload.slip_id, payload.score)


@app.get(
    "/teachers/{teacher_id}/qualifications", tags=[TAG_QUAL],
    summary="查老师在各题“当前样题版本”上的试评通过资格",
)
def teacher_qualifications(teacher_id: str):
    return {
        "teacher_id": teacher_id,
        "qualifications": _store_call(get_store().teacher_qualifications, teacher_id),
    }


@app.get(
    "/trial/qualifications", tags=[TAG_QUAL],
    summary="按工号查当前样题通过资格（别名 /trial/qualifications?teacher_id=T001）",
)
def trial_qualifications(teacher_id: Annotated[str, Query(description="老师工号")]):
    return {
        "teacher_id": teacher_id,
        "qualifications": _store_call(get_store().teacher_qualifications, teacher_id),
    }
