# 阅卷服务：答卷补扫重评 + 试评校准

FastAPI + SQLite 的单页答卷登记 / 补扫重评 / 试评校准服务。

- **补扫重评（原有能力）**：补扫图与入账前那张图逐题比较**框内像素**，只有像素
  变化的题会丢失旧分和旧凭据、回到待评状态；其余题的分数和凭据原样保留。
  换回原图同样算一次变化。
- **试评校准（本次新增）**：组长按**题号**上传一张 8 位灰度 PNG 样题，填标准分
  和允许分差；老师报工号领取试评单，**响应只有单号和题图**；试评分与标准分相差
  不超过允许值才通过，**试评分不记入正式成绩**。启用试评的题，正式领题也要报
  工号，且只有通过**当前样题版本**的老师才能领凭据；录分时再次核验凭据绑定的
  资格。首次设样或换样一经入账，该题未用的正式凭据、旧试评单和通过资格一并
  作废；设样失败完全沿用原状态。

## 启动

```bash
docker compose up --build
```

打开 <http://127.0.0.1:8000/docs>（Swagger 可直接办理试评与录分，所有接口都带
中文 summary 和参数说明）。健康检查：<http://127.0.0.1:8000/healthz>。

SQLite 数据库和凭据签名密钥放在 compose 卷 `ak-data` 里（容器内
`AK_DB_PATH=/data/ak.db`、`AK_SECRET_PATH=/data/credential_secret`），容器重启后
旧凭据仍可核验。

本地开发（不使用容器）：

```bash
python3 -m pip install -r requirements-dev.txt
python3 -m pytest -q                      # 24 个端到端用例
python3 -m uvicorn app.main:app --reload  # http://127.0.0.1:8000/docs
python3 scripts/trial_demo.py             # 对运行中的服务跑试评全流程（含两个自测场景）
python3 scripts/demo.py                   # 补扫重评完整演示（无样题的库）
```

> 注意：试评样题按全局题号维护。若同一数据库里某题号已设样，旧的
> `scripts/demo.py` 对该题号的“不报名领凭据”会按新规则返回 403（这是预期行为）；
> 补扫演示请在没有样题的新库上运行，或直接参考 `scripts/trial_demo.py`。

## /docs 上的试评操作顺序

1. **组长设样**：`POST /trial/samples`，multipart 表单填 `qid=Q1`、
   `standard_score=80`、`tolerance=5`，文件字段 `image` 选一张 8 位灰度 PNG。
   同 `qid` 再次提交即**换样**（版本号 +1）。
   只想先检查候选新图而不入账：`POST /trial/samples/check`（只校验并返回指纹）。
2. **老师领试评单**：`POST /trial-slips`，JSON `{"qid":"Q1","teacher_id":"T1001"}`。
   响应只有 `slip_id` 与 `image_png_base64`（另有 `image_url` 可取 PNG），
   **不含标准分/允许分差**。
3. **提交试评分**：`POST /trial-slips/{slip_id}/grade`，JSON `{"score":82}`。
   返回 `passed`、`diff`、标准分与允许分差；`|82-80|=2 ≤ 5` 通过并写入该老师
   对当前样题版本的通过资格。
4. **登记/查卷**（若尚未登记）：`POST /sheets` 登记含 `Q1` 答题框的答卷。
5. **正式领题（报工号）**：`POST /sheets/{sheet_id}/questions/Q1/credential`，
   用工号的三种提交方式任选：JSON body `{"teacher_id":"T1001"}`、查询参数
   `?teacher_id=T1001`、或表单字段 `teacher_id`。未报工号 / 未通过当前样题均
   返回 403。响应里的 `credential` 即正式评分凭据（同时绑定工号与样题版本）。
6. **录分**：`POST /sheets/{sheet_id}/questions/Q1/score`，
   `{"score":88,"credential":"..."}`。服务端除原有签名/登记/状态/图像指纹校验外，
   还会核验凭据绑定的工号对**当前样题版本**的资格仍有效。
7. **换样演练**：重复第 1 步上传 v2（如标准分 95、允许差 3）。同一事务内：
   该 `qid` 跨所有卷的 `active` 正式凭据置 `revoked`（`revoke_reason` 为
   `sample_set`/`sample_replaced`）、未交的旧试评单置 `voided`、该题有效通过
   资格置 `revoked`。此后：旧单迟交试评 → 409；旧凭据 `/credentials/verify`
   显示 `usable_for_grading=false` 且录分 → 403；已录正式成绩与其他题号不受影响；
   老师需对新样题重新试评通过后才能再领凭据。

## 核心规则与实现对照

| 规则 | 实现 |
| --- | --- |
| 只接受 8 位灰度 PNG | 检查 PNG 签名、IHDR 位深 8、颜色类型 0；Pillow 以 `L` 模式解码。RGB/RGBA/16 位/截断/损坏均 422（`app/images.py`） |
| 组长按题号设样，填标准分与允许分差 | `POST /trial/samples`（multipart：`qid`、`standard_score`、`tolerance`、`image`）；标准分/允许分差为非负有限数；样题按 `(qid, version)` 版本化，`samples` 指向当前版本 |
| 领试评单只见单号和题图 | `POST /trial-slips` 返回体严格只有 `slip_id`、`content_type`、`image_url`、`image_png_base64`；题图取领单时绑定的那一版（换样后旧单仍能取到旧图） |
| 相差不超过允许值才通过 | `abs(score-standard) <= tolerance`（边界包含，带浮点误差容限）；结果落 `trial_slips`，通过则 upsert `qualifications(teacher,qid,version,valid)` |
| 试评分不记入正式成绩 | 试评只写 `trial_slips`/`qualifications`；`question_state` 与正式总分完全不被试评接口触碰（有测试断言） |
| 启用试评的题正式领题也要报工号 | 领凭据接口接受 `teacher_id`（JSON/query/form 及 `employee_id` 等别名）；该 `qid` 存在当前样题时强制工号 + 当前版本有效资格，否则 403 |
| 未启用试评的题保持原流程 | `samples` 无该 `qid` 行时，领凭据不需要工号，旧 11 个用例全部不改仍通过 |
| 录分时核验凭据绑定的资格 | `record_score` 在签名/登记/状态/卷题/指纹校验后，再校验凭据 `teacher_id`+`sample_version` 对应资格对当前样题版本有效 |
| 首次设样/换样入账即失效未用正式凭据 | `set_sample` 单事务内把该 `qid` 所有 `status='active'` 凭据置 `revoked`（跨卷），记 `revoke_reason`；`used` 凭据与已录分数不动 |
| 凭据核验显示不可录分 | `POST /credentials/verify` 增加 `teacher_id/sample_version/current_sample_version/qualification_status/trial_qualified/revoke_reason`；样题作废场景 `usable_for_grading=false`，原因含“样题已设置或更换……不可录分” |
| 换样作废旧试评单与通过资格 | 同事务把旧版本 `issued` 单置 `voided`（含原因），把该 `qid` 所有 `valid` 资格置 `revoked`；迟交旧单返回 409 且不产生新资格 |
| 检查新样图时当前规则照常 | `POST /trial/samples/check` 只校验不写库；设样也是“先完整校验解码，再开事务”，校验/分数失败直接 422，原版本、旧单、资格、凭据、成绩全部沿用（有专门测试） |
| 设样失败沿用原状态，其他题照常 | 坏图/非法分数/缺字段均在事务前拒绝；测试验证版本仍为 v1、旧凭据仍可核验录分、另一题号设样成功且互不影响 |
| 补扫只重评变化的题（原有） | 逐题解码像素 SHA-256 与当前状态比较；变化题清分并作废其凭据；未变化题保留 |
| 坏补扫整张退回不改原卷（原有） | 先完整校验尺寸/图像，再写 `submissions(rejected)` |
| 重启后凭据与资格可核验 | 数据与 HMAC 密钥均落盘；测试模拟新建 `Store` 后旧凭据、样题、资格、试评单均仍一致 |

## 接口一览

### 试评校准（新增）

| 方法与路径 | 说明 |
| --- | --- |
| `POST /trial/samples` | 组长设样/换样（multipart：`qid`、`standard_score`、`tolerance`、`image`）；返回版本与本次作废计数 |
| `POST /trial/samples/check` | 候选新样图预检（只校验，不落库） |
| `GET /trial/samples` | 列出全部当前样题（组长视角，含标准分/允许分差/计数） |
| `GET /trial/samples/{qid}` | 某题当前样题详情与历史版本号 |
| `GET /trial/samples/{qid}/image` | 当前样题 PNG（头 `X-Fingerprint`、`X-Sample-Version`） |
| `POST /trial-slips` | 老师报工号领试评单（JSON `qid`+`teacher_id`）；只回单号与题图 |
| `GET /trial-slips` | 试评单列表（可按 `teacher_id`/`qid`/`status` 过滤） |
| `GET /trial-slips/{slip_id}` | 查单状态与试评结果（含是否绑定当前版本） |
| `GET /trial-slips/{slip_id}/image` | 取该单绑定版本的题图 PNG |
| `POST /trial-slips/{slip_id}/grade` | 提交试评分 `{"score": ...}`，返回通过判定 |
| `GET /teachers/{teacher_id}/qualifications` | 该老师在各题**当前样题版本**上的资格 |
| `GET /trial/qualifications?teacher_id=...` | 同上（别名） |

为兼容不同调用习惯，同一能力还提供别名路由：`POST /samples`、
`POST /samples/check`、`GET /samples[/{qid}[/image]]`、`POST /trial/sample`、
`POST /questions/{qid}/sample`（路径题号）、`POST /trial/claims|/trial/claim|/trial/slips`、
`POST /trial/samples/{qid}/slips`、`POST /questions/{qid}/trial-slips`、
`POST /trial-slips/{id}/submit|/score`、`POST /trial/submit`（body 带
`slip_id`+`score`）。工号字段除 `teacher_id` 外也接受 `employee_id`、`worker_id`、
`staff_id`、`emp_id`、`job_number`；允许分差字段还接受 `allowed_diff`、
`allowed_tolerance`、`score_tolerance` 等。**主契约以本表第一列为准。**

### 答卷与正式录分（原有，已扩展）

| 方法与路径 | 说明 |
| --- | --- |
| `POST /sheets` | 登记答卷（multipart：`sheet_id`、`image`、`boxes` JSON 数组） |
| `GET /sheets/{sheet_id}` | 查卷：逐题状态、待评题、是否提交齐、总分 |
| `GET /sheets/{sheet_id}/questions/{qid}` | 查单题状态 |
| `GET /sheets/{sheet_id}/questions/{qid}/image` | 取当前入账图像该题框内 PNG（头 `X-Fingerprint`） |
| `POST /sheets/{sheet_id}/questions/{qid}/credential` | 领框内图与评分凭据；**启用试评的题需带 `teacher_id` 且已通过当前样题**，响应新增 `teacher_id/sample_version/trial_enabled` |
| `POST /sheets/{sheet_id}/questions/{qid}/score` | 录分入账 `{"score","credential"}`；录分时核验凭据绑定资格 |
| `POST /sheets/{sheet_id}/rescans` | 提交补扫图（multipart `image`） |
| `GET /sheets/{sheet_id}/submissions` | 补扫受理/退回记录 |
| `POST /credentials/verify` | 核验凭据签名/登记/状态/指纹/**试评资格**，返回 `usable_for_grading` 与原因 |
| `GET /healthz` | 健康检查 |

## 状态语义

- 样题版本：`sample_versions(qid, version)` 只追加；`samples.qid` 指向当前版本。
  **`samples` 无该行 = 该题未启用试评**，正式领题沿用旧规则。
- 试评单 `trial_slips.status`：`issued`（已领未交）→ `submitted`（已评，含
  `passed`）；换样时旧版本未交单 → `voided`。每张单只能提交一次。
- 通过资格 `qualifications(teacher_id, qid, sample_version)`：`valid` / `revoked`；
  “当前合格”要求行状态为 `valid` 且 `sample_version = samples.current_version`。
  换样把该题所有 `valid` 行置 `revoked`，老师需在新版本重新通过。
- 正式凭据 `credentials.status`：`active` / `used` / `revoked`；新增
  `teacher_id`、`sample_version`（试评题签发时绑定）与 `revoke_reason`
  （`image_changed` 补扫作废 / `sample_set` 首次设样 / `sample_replaced` 换样）。
- 答卷题状态：`pending`（无当前有效分数）/ `graded`（有当前分数）。
- 分数齐了才给总分：任一题 pending 时 `total_score=null`、
  `submitted_state_complete=false`。

## 数据表

- `sheets`：原始图与当前入账图（8 位灰度 PNG BLOB）、宽高、SHA-256。
- `questions`：题号与矩形框（按卷）。
- `question_state`：当前逐题像素指纹、分数、使用的凭据。
- `credentials`：凭据台账（签名串、绑定卷/题/指纹、状态、时间、分数，
  **新增工号/样题版本/作废原因**）。
- `submissions`：补扫受理/退回记录。
- `sample_versions`（新）：每题每次设样/换样的标准分、允许差、样图 BLOB、像素指纹。
- `samples`（新）：每题当前样题版本（试评开关）。
- `trial_slips`（新）：试评单（工号、题号、绑定版本/指纹、状态、试评分、
  差值、通过标记、作废原因/时间）。
- `qualifications`（新）：老师×题号×样题版本的通过资格（valid/revoked）。

旧库启动时自动 `ALTER TABLE` 补列，无需手工迁移。

## 测试与实测

`python3 -m pytest -q`：**24 passed**（`tests/test_service.py` 11 个原有端到端
用例全部保持通过；`tests/test_trial.py` 13 个新增用例）。新增覆盖：

- **首次设样作废历史旧凭据**：无样题时按旧流程领取的未用 Q1 凭据在首次设样后
  被 `sample_set` 作废、核验不可录分、录分 403；此前已录分的凭据与 70 分保留；
  无样题的 Q2 旧流程不受影响；设样后 Q1 立即进入工号+通过门槛；
- 设样版本化；领单响应严格只有单号+题图（base64 解码与上传字节一致）；
- 通过边界 85/75（80±5）通过、74/86 不通过；试评后答卷 Q1 仍 pending 无分；
  重复交单 409、未知单 404；
- 启用题裸领/未通过老师领 → 403；通过老师 JSON/query/form 三种工号提交均 200；
  未启用的 Q2 旧流程不变；`employee_id` 别名可用；
- 首次/换样事务作废计数（未用凭据=1、未交旧单=1、旧资格=1）；旧凭据核验
  `usable_for_grading=false` 且录分 403；已录 77/90 与 Q3 70、总分 240 保留；
- **交付自测场景一（换样后迟交试评）**：v1 旧单在 v2 入账后交 80 分（按旧标准
  完全正确）仍 409，单置 `voided` 且无结果；旧资格对 v2 为 `revoked`；新单绑定
  v2 图，96 分（95±3）通过后才能领凭据录 92；
- **交付自测场景二（使用旧凭据）**：换样后旧凭据核验签名有效但
  `status=revoked、usable_for_grading=false、revoke_reason=sample_replaced`，
  原因含“不可录分”，录分 403 且无分数入账；
- 设样失败（RGB / 16 位 / 截断 / 非 PNG / 非数值标准分 / 负允许差 / 缺图）均 422，
  版本仍 v1、旧凭据核验可用并可录分、Q2 设样互不影响；
- `/trial/samples/check` 不写库，检查后 v1 试评/领凭据/录分照常；
- 补扫与样题两道闸门组合：补扫只作废绑定旧像素的凭据（原因“图像变更”），
  样题资格不受影响，重新领凭据可录分；
- 别名路由与替代字段名；模拟进程重启（新建 `Store` 指向同一 DB/密钥）后样题、
  资格、未交单、旧凭据全部仍有效。

**实跑记录（本机 Python 3.11 + 固定依赖 venv，按 Dockerfile 相同命令
`python -m uvicorn app.main:app --host 127.0.0.1 --port 8012` 启动，
`scripts/trial_demo.py` 对真实 HTTP 服务跑全流程）**：40 项检查全部 PASS、
脚本退出码 0。关键观测与设计一致：

```
[T1001 试评 82：|82-80|=2≤5 通过] / [T1002 试评 70：|70-80|=10>5 不通过]
[领单响应不含标准分/允许分差] PASS
[不报工号领正式凭据 -> 403] / [未通过当前样题的 T1002 -> 403] / [T1001 -> 200]
[组长换样 v2] 作废计数 revoked_active_credentials>=1 / voided_trial_slips>=1 / revoked_qualifications>=1
[换样后迟交旧试评 -> 409] （detail 含“作废/更换”）
[旧凭据核验 usable_for_grading=false] 原因：样题已设置或更换，该题未用正式凭据已失效，不可录分
[使用旧凭据录分 -> 403]；[已录正式成绩保留 Q1=88 Q2=90]
[新样 v2：96 与标准 95 差 1≤3 通过] -> [重新通过后领凭据 200] -> [Q1=92]
[三题齐录总分 = 92+90+70 = 252]
[RGB 坏图设样 -> 422] 且当前版本仍是 v2、v2 题图未被替换
[检查新样图接口 valid=true 且不落库]
DEMO 全部检查通过（40/40，退出码 0）
```

同一最终代码下原有 `scripts/demo.py` 在无样题的新库上完整跑通：登记 3 题 →
录 80/90/70（总分 240）→ 只改 Q2 补扫 → 待评 `['Q2']`、总分 `null`、Q1/Q3
保留 → Q2 重录 60 → 总分 210 → 换回原图 Q2 再次待评 → 211×160 坏图 422 且
原卷状态不变。`GET /docs` 返回 200（Swagger UI），`/openapi.json` 合法且包含
全部试评路径。

## 交付核对与余项

已核对：

- 任务书每条规则均有对应实现与自动化测试（24 用例全绿），并由真实 HTTP 演示
  覆盖两个指定自测场景（换样后迟交试评、使用旧凭据），结果如上。
- 改动集中在 `app/store.py`（新表/版本化事务/资格与闸门）、`app/main.py`
  （试评路由与工号入参）、`app/images.py`（整图指纹），新增
  `tests/test_trial.py`、`scripts/trial_demo.py`、`conftest.py`；
  未改依赖清单，Dockerfile / docker-compose.yml 无需改动即可构建。
- 静态检查 `pyflakes app/ scripts/trial_demo.py tests/test_trial.py conftest.py`
  无未定义名/告警；`compileall` 通过。

余项 / 已知限制：

- **本交付环境没有 Docker/Compose 运行时**（无 `docker` 二进制、无
  `/var/run/docker.sock`），因此未能实际执行 `docker compose up --build`；
  已用与 `Dockerfile` 一致的 Python 3.11 和 `requirements.txt` 固定版本
  （fastapi 0.165.0、uvicorn 0.55.0、pillow 13.0.0、python-multipart 0.0.34）
  建 venv，按容器相同的 uvicorn 命令实跑并通过全部演示；`docker-compose.yml`
  已通过 YAML 解析校验。建议在有 Docker 的机器上首次运行后确认
  `GET /healthz` 与 `/docs`。
- 未做多用户鉴权：组长设样与老师领单均假设在内网阅卷环境；“工号”是老师自报
  标识，服务不校验其身份真实性。如需防冒领，应在前置网关/会话层加认证并把
  工号改为可信会话属性。
- 分数与标准分只校验为非负有限数值，具体满分、步长、是否允许小数等需按考试
  规则另加。
- 样题按全局题号关联；样题图本身不设答题框（整图即题图），也不做几何配准。
- 单进程 uvicorn + SQLite（写操作经进程内锁串行化）适合单机阅卷点；多实例
  横向扩展需要把 SQLite 换成 C/S 数据库并共享密钥。
- 为兼容不同调用习惯提供了若干别名路由与字段名；对外集成建议以本文“接口一览”
  主路径为准。
