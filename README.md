# 答卷补扫重评服务

FastAPI + SQLite 的单页答卷登记 / 补扫重评服务。补扫图与入账前那张图逐题比较
**框内像素**，只有像素变化的题会丢失旧分和旧凭据、回到待评状态；其余题的分数和
凭据原样保留。换回原图同样算一次变化，相关题也要重评。

## 启动

```bash
docker compose up --build
```

打开 <http://127.0.0.1:8000/docs>（Swagger 可直接演示补扫与录分）。
SQLite 数据库和凭据签名密钥放在 compose 卷 `ak-data` 里（`AK_DB_PATH` /
`AK_SECRET_PATH`），容器重启后旧凭据仍可核验。

本地开发（不使用容器）：

```bash
python3 -m pip install -r requirements-dev.txt
python3 -m uvicorn app.main:app --reload
python3 -m pytest -q
python3 scripts/demo.py            # 对运行中的服务跑完整演示
```

## 核心规则

| 规则 | 实现 |
| --- | --- |
| 只接受 8 位灰度 PNG | 检查 PNG 签名、IHDR 位深 8、颜色类型 0；Pillow 以 `L` 模式解码。RGB/RGBA/16 位/损坏文件均 422 |
| 补扫必须同尺寸 | 与本卷登记的宽高比较，不一致整张退回 |
| 只重评变化的题 | 逐题用**解码后的像素**（不是文件字节）计算 SHA-256，与当前入账状态比较 |
| 旧分旧凭据一并失效 | 变化题把 `question_state` 分数清空，并把该题所有 `active/used` 凭据标为 `revoked` |
| 换回原图也要重评 | 指纹与“当前”状态比较，而不是与最初原图比较 |
| 其他题照用 | 未变化的题不改分数、不动凭据；补扫前领到且尚未录分的凭据仍可用于录分 |
| 录分核验凭据 | HMAC-SHA256 签名 + 数据库登记 + 凭据绑定题号与当前指纹，三项都过才入账 |
| 查卷按已提交状态列待评 | `GET /sheets/{id}` 在单个读事务里读取，保证待评列表和分数来自同一提交状态 |
| 分数齐了才给总分 | 任一题 pending 时 `total_score` 为 `null`，`submitted_state_complete=false` |
| 坏图退回不改原卷 | 先完整校验，再触碰数据库；退回记录写入 `submissions`（`status=rejected`） |
| 重启后旧凭据可核验 | 凭据与状态都在 SQLite，签名密钥落盘；进程重启后签名和状态仍一致 |
| 核对补扫期间仍可操作 | 退回/校验失败不锁库；取题图、领凭据、录分、查卷都不受影响 |

## 接口

| 方法与路径 | 说明 |
| --- | --- |
| `POST /sheets` | 登记答卷（multipart：`sheet_id`、`image`、`boxes` JSON 数组） |
| `GET /sheets/{sheet_id}` | 查卷：逐题状态、待评题、是否提交齐、总分 |
| `GET /sheets/{sheet_id}/questions/{qid}` | 查单题状态 |
| `GET /sheets/{sheet_id}/questions/{qid}/image` | 取当前入账图像在该题框内的 PNG（响应头 `X-Fingerprint`） |
| `POST /sheets/{sheet_id}/questions/{qid}/credential` | 领取框内图（base64）与评分凭据 |
| `POST /sheets/{sheet_id}/questions/{qid}/score` | 录分入账，body 为 `{"score": ..., "credential": "..."}` |
| `POST /sheets/{sheet_id}/rescans` | 提交补扫图（multipart `image`） |
| `GET /sheets/{sheet_id}/submissions` | 补扫提交记录（accepted / rejected） |
| `POST /credentials/verify` | 核验凭据是否仍有效、签名是否有效、是否可继续录分 |
| `GET /healthz` | 健康检查 |

`boxes` 示例：

```json
[{"qid": "Q1", "x": 10, "y": 10, "w": 90, "h": 60},
 {"qid": "Q2", "x": 110, "y": 10, "w": 90, "h": 60}]
```

## 状态语义

- `pending`：本题无当前有效分数，需要（重新）评。
- `graded`：本题有当前分数，且该分数使用的凭据绑定的指纹等于当前指纹。
- 凭据状态：`active`（已签发未录分）、`used`（已录分）、`revoked`（因图像变化作废）。

## 数据表

- `sheets`：原始图与当前入账图（均为 8 位灰度 PNG BLOB）、宽高、SHA-256。
- `questions`：题号与矩形框。
- `question_state`：当前逐题像素指纹、分数、使用的凭据。
- `credentials`：凭据台账（签名串、绑定指纹、状态、时间）。
- `submissions`：补扫受理/退回记录。

## 测试与实测

`python3 -m pytest -q` 共 11 个端到端用例，覆盖：

- 登记、取图、领取凭据、凭据伪造/串卷拒绝；
- 分数不齐时无总分，齐了才出总分；
- 只改一题 → 仅该题回待评，另两题分数保留；
- 换回原图 → 该题再次失效；
- 补扫前领取的未录分凭据在未变化题上继续可用；
- 坏图（尺寸不符、非 PNG、RGB、截断）退回且原卷分数不变；
- 模拟重启后旧凭据仍可核验并继续录分。

实测（本地 uvicorn，非容器）：登记 3 题 → 录分 80/90/70（总分 240）→
只改 Q2 补扫 → 待评 `['Q2']`、总分 `null`、Q1/Q3 仍为 80/70 → 重领 Q2
凭据录 60 → 总分 210 → 换回原图 → Q2 再次待评、总分 `null`；尺寸 211×160
的坏图返回 422 且原卷状态不变。进程重启后用重启前签发的凭据核验为
`usable_for_grading=true`，并成功录分。

## 交付核对与余项

已核对：上述规则均由测试与实跑覆盖；未在容器中实测 `docker compose up`
（本机没有 Docker/Compose 运行时），Compose/Dockerfile 已按标准写法提供，
容器内使用 `/data` 卷持久化数据库与密钥。

余项 / 已知限制：

- 本环境无 Docker，未能实际执行 `docker compose up --build`；建议在有 Docker
  的机器上首次运行后确认 `GET /healthz` 与 `/docs`。
- 未做多用户鉴权；接口假设在内网阅卷环境中使用。
- 分数只校验为非负有限数值，具体满分/步长需按考试规则另加。
- 补扫对齐由调用方保证（要求同尺寸、已对齐）；服务不自动做几何配准。
- 服务端按题裁剪使用 Pillow；单进程 uvicorn + SQLite 适合单机阅卷点，未做多实例
  横向扩展。
