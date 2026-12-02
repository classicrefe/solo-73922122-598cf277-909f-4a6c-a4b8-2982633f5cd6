"""SQLite persistence and credential logic.

Key invariants:

* ``question_state.fingerprint`` is the SHA-256 of the decoded pixels of the
  current on-record crop for that question.  It changes only when a rescan
  is accepted and that question's pixels differ from the on-record crop.
* Every credential is signed (HMAC-SHA256) with a secret stored next to the
  database, and recorded in the ``credentials`` table.  Restarting the
  process therefore does not invalidate credentials.
* A credential only authorises grading for the fingerprint it was issued
  for.  When pixels change, the credential is marked ``revoked`` and the
  question's score is cleared; credentials for other questions are untouched.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import secrets
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "ak.db"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class StoreError(Exception):
    """Base class for expected store-level errors."""

    status_code = 400


class NotFound(StoreError):
    status_code = 404


class Conflict(StoreError):
    status_code = 409


class InvalidCredential(StoreError):
    status_code = 403


class TrialGateError(StoreError):
    """A teacher lacks a passing trial qualification for the current sample."""

    status_code = 403


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Store:
    def __init__(self, db_path: str | os.PathLike = DEFAULT_DB_PATH,
                 secret_path: str | os.PathLike | None = None):
        self.db_path = Path(db_path)
        self.secret_path = Path(secret_path) if secret_path else self.db_path.parent / "credential_secret"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_db()
        self._secret = self._load_or_create_secret()

    # ------------------------------------------------------------------ setup
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sheets (
                    sheet_id      TEXT PRIMARY KEY,
                    width         INTEGER NOT NULL,
                    height        INTEGER NOT NULL,
                    original_sha  TEXT NOT NULL,
                    original_image BLOB NOT NULL,
                    current_sha   TEXT NOT NULL,
                    current_image BLOB NOT NULL,
                    created_at    TEXT NOT NULL,
                    updated_at    TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS questions (
                    sheet_id TEXT NOT NULL REFERENCES sheets(sheet_id),
                    qid      TEXT NOT NULL,
                    x        INTEGER NOT NULL,
                    y        INTEGER NOT NULL,
                    w        INTEGER NOT NULL,
                    h        INTEGER NOT NULL,
                    PRIMARY KEY (sheet_id, qid)
                );

                CREATE TABLE IF NOT EXISTS question_state (
                    sheet_id    TEXT NOT NULL,
                    qid         TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    score       REAL,
                    credential  TEXT,
                    graded_at   TEXT,
                    PRIMARY KEY (sheet_id, qid),
                    FOREIGN KEY (sheet_id, qid) REFERENCES questions(sheet_id, qid)
                );

                CREATE TABLE IF NOT EXISTS credentials (
                    credential  TEXT PRIMARY KEY,
                    sheet_id    TEXT NOT NULL,
                    qid         TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    status      TEXT NOT NULL CHECK (status IN ('active', 'used', 'revoked')),
                    issued_at   TEXT NOT NULL,
                    used_at     TEXT,
                    revoked_at  TEXT,
                    score       REAL,
                    teacher_id      TEXT,
                    sample_version  INTEGER,
                    revoke_reason   TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_credentials_question
                    ON credentials(sheet_id, qid, status);

                CREATE INDEX IF NOT EXISTS idx_credentials_qid_status
                    ON credentials(qid, status);

                -- 组长按题号维护的样题版本：每次首次设样 / 换样追加一行。
                CREATE TABLE IF NOT EXISTS sample_versions (
                    qid            TEXT NOT NULL,
                    version        INTEGER NOT NULL,
                    standard_score REAL NOT NULL,
                    tolerance      REAL NOT NULL,
                    image_sha      TEXT NOT NULL,
                    fingerprint    TEXT NOT NULL,
                    image          BLOB NOT NULL,
                    leader_id      TEXT,
                    created_at     TEXT NOT NULL,
                    PRIMARY KEY (qid, version)
                );

                -- 每题当前生效的样题版本（试评启用开关：无行即未启用试评）。
                CREATE TABLE IF NOT EXISTS samples (
                    qid             TEXT PRIMARY KEY,
                    current_version INTEGER NOT NULL,
                    updated_at      TEXT NOT NULL,
                    FOREIGN KEY (qid, current_version)
                        REFERENCES sample_versions(qid, version)
                );

                -- 老师领取的试评单；绑定领取时的样题版本与题图，换样后旧单作废。
                CREATE TABLE IF NOT EXISTS trial_slips (
                    slip_id        TEXT PRIMARY KEY,
                    teacher_id     TEXT NOT NULL,
                    qid            TEXT NOT NULL,
                    sample_version INTEGER NOT NULL,
                    fingerprint    TEXT NOT NULL,
                    status         TEXT NOT NULL
                        CHECK (status IN ('issued', 'submitted', 'voided')),
                    trial_score    REAL,
                    diff           REAL,
                    passed         INTEGER,
                    created_at     TEXT NOT NULL,
                    submitted_at   TEXT,
                    voided_at      TEXT,
                    void_reason    TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_trial_slips_teacher_q
                    ON trial_slips(teacher_id, qid);

                CREATE INDEX IF NOT EXISTS idx_trial_slips_q_version
                    ON trial_slips(qid, sample_version, status);

                -- 老师在某个样题版本上的通过资格；换样时该题有效资格全部 revoke。
                CREATE TABLE IF NOT EXISTS qualifications (
                    teacher_id     TEXT NOT NULL,
                    qid            TEXT NOT NULL,
                    sample_version INTEGER NOT NULL,
                    slip_id        TEXT NOT NULL,
                    status         TEXT NOT NULL CHECK (status IN ('valid', 'revoked')),
                    passed_at      TEXT NOT NULL,
                    revoked_at     TEXT,
                    PRIMARY KEY (teacher_id, qid, sample_version)
                );

                CREATE INDEX IF NOT EXISTS idx_qualifications_q_status
                    ON qualifications(qid, status);

                CREATE TABLE IF NOT EXISTS submissions (
                    submission_id TEXT PRIMARY KEY,
                    sheet_id      TEXT NOT NULL REFERENCES sheets(sheet_id),
                    image_sha     TEXT NOT NULL,
                    status        TEXT NOT NULL CHECK (status IN ('accepted', 'rejected')),
                    reason        TEXT,
                    changed_qids  TEXT NOT NULL DEFAULT '[]',
                    created_at    TEXT NOT NULL
                );
                """
            )
            self._migrate()

    def _migrate(self) -> None:
        """Add columns introduced after the initial archive schema."""
        with self._connect() as conn:
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(credentials)")}
            additions = {
                "teacher_id": "ALTER TABLE credentials ADD COLUMN teacher_id TEXT",
                "sample_version": "ALTER TABLE credentials ADD COLUMN sample_version INTEGER",
                "revoke_reason": "ALTER TABLE credentials ADD COLUMN revoke_reason TEXT",
            }
            for name, ddl in additions.items():
                if name not in cols:
                    conn.execute(ddl)

    def _load_or_create_secret(self) -> bytes:
        if self.secret_path.exists():
            secret = self.secret_path.read_bytes()
            if len(secret) < 32:
                raise RuntimeError("credential secret file is corrupt")
            return secret
        secret = secrets.token_bytes(32)
        self.secret_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(self.secret_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            # Another worker created it first; use the persisted key so
            # credentials stay verifiable across workers and restarts.
            return self._load_or_create_secret()
        try:
            os.write(fd, secret)
        finally:
            os.close(fd)
        return secret

    # -------------------------------------------------------------- signature
    def _sign(self, payload: str) -> str:
        return hmac.new(self._secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()

    def verify_signature(self, credential: str) -> bool:
        parts = credential.rsplit("|", 1)
        if len(parts) != 2:
            return False
        payload, mac = parts
        try:
            sheet_id, qid, fingerprint, nonce = payload.split("|")
        except ValueError:
            return False
        if not sheet_id or not qid or len(fingerprint) != 64:
            return False
        return hmac.compare_digest(mac, self._sign(payload))

    def _credential_payload(self, sheet_id: str, qid: str, fingerprint: str) -> str:
        return f"{sheet_id}|{qid}|{fingerprint}|{secrets.token_hex(16)}"

    # ------------------------------------------------------------------ sheets
    def create_sheet(self, sheet_id: str, image_bytes: bytes, width: int, height: int,
                     boxes: list[dict], fingerprints: dict[str, str]) -> None:
        if not sheet_id or len(sheet_id) > 128:
            raise StoreError("卷号必须为 1-128 个字符")
        with self._lock:
            with self._connect() as conn:
                if conn.execute("SELECT 1 FROM sheets WHERE sheet_id=?", (sheet_id,)).fetchone():
                    raise Conflict("卷号已登记")
                ts = now_iso()
                digest = sha256_hex(image_bytes)
                conn.execute(
                    "INSERT INTO sheets(sheet_id, width, height, original_sha, original_image, "
                    "current_sha, current_image, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                    (sheet_id, width, height, digest, image_bytes, digest, image_bytes, ts, ts),
                )
                for box in boxes:
                    conn.execute(
                        "INSERT INTO questions(sheet_id, qid, x, y, w, h) VALUES (?,?,?,?,?,?)",
                        (sheet_id, box["qid"], box["x"], box["y"], box["w"], box["h"]),
                    )
                    conn.execute(
                        "INSERT INTO question_state(sheet_id, qid, fingerprint) VALUES (?,?,?)",
                        (sheet_id, box["qid"], fingerprints[box["qid"]]),
                    )

    def sheet(self, sheet_id: str) -> sqlite3.Row:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM sheets WHERE sheet_id=?", (sheet_id,)).fetchone()
        if row is None:
            raise NotFound("卷号不存在")
        return row

    def question(self, sheet_id: str, qid: str) -> sqlite3.Row:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT q.qid, q.x, q.y, q.w, q.h, s.fingerprint, s.score, s.credential, s.graded_at "
                "FROM questions q JOIN question_state s USING (sheet_id, qid) "
                "WHERE q.sheet_id=? AND q.qid=?",
                (sheet_id, qid),
            ).fetchone()
        if row is None:
            raise NotFound("题号不存在")
        return row

    def sheet_view(self, sheet_id: str) -> dict:
        # A single read transaction guarantees the pending list and the scores
        # come from one committed submission state, never a half-applied rescan.
        conn = self._connect()
        try:
            conn.execute("BEGIN")
            sheet = conn.execute(
                "SELECT * FROM sheets WHERE sheet_id=?", (sheet_id,)
            ).fetchone()
            if sheet is None:
                raise NotFound("卷号不存在")
            rows = conn.execute(
                "SELECT q.qid, q.x, q.y, q.w, q.h, s.fingerprint, s.score, s.graded_at "
                "FROM questions q JOIN question_state s USING (sheet_id, qid) "
                "WHERE q.sheet_id=? ORDER BY q.qid",
                (sheet_id,),
            ).fetchall()
            conn.commit()
        finally:
            conn.close()
        questions = []
        pending = []
        total = 0.0
        for row in rows:
            graded = row["score"] is not None
            if not graded:
                pending.append(row["qid"])
            else:
                total += row["score"]
            questions.append({
                "qid": row["qid"],
                "box": {"x": row["x"], "y": row["y"], "w": row["w"], "h": row["h"]},
                "fingerprint": row["fingerprint"],
                "status": "graded" if graded else "pending",
                "score": row["score"],
                "graded_at": row["graded_at"],
            })
        complete = not pending
        return {
            "sheet_id": sheet["sheet_id"],
            "width": sheet["width"],
            "height": sheet["height"],
            "registered_sha256": sheet["original_sha"],
            "submitted_sha256": sheet["current_sha"],
            "created_at": sheet["created_at"],
            "updated_at": sheet["updated_at"],
            "questions": questions,
            "pending_questions": pending,
            "graded_count": len(questions) - len(pending),
            "total_questions": len(questions),
            "submitted_state_complete": complete,
            "total_score": total if complete else None,
        }

    # ---------------------------------------------------------------- grading
    def _current_sample_version(self, conn: sqlite3.Connection, qid: str) -> int | None:
        row = conn.execute("SELECT current_version FROM samples WHERE qid=?", (qid,)).fetchone()
        return row["current_version"] if row is not None else None

    def _valid_qualification(
        self, conn: sqlite3.Connection, teacher_id: str, qid: str, sample_version: int
    ) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM qualifications "
            "WHERE teacher_id=? AND qid=? AND sample_version=? AND status='valid'",
            (teacher_id, qid, sample_version),
        ).fetchone()

    def issue_credential(
        self, sheet_id: str, qid: str, teacher_id: str | None = None
    ) -> tuple[str, str, float | None, str | None, str | None, int | None]:
        """Issue a credential bound to the current crop of one question.

        When a current trial sample exists for ``qid`` (试评已启用), the caller
        must supply the teacher's employee id and that teacher must hold a valid
        pass for the *current* sample version.  Questions without a sample keep
        the original open claim behaviour.
        """
        teacher_id = teacher_id.strip() if isinstance(teacher_id, str) else None
        if teacher_id:
            if len(teacher_id) > 64:
                raise StoreError("工号长度不能超过 64 个字符")
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT s.fingerprint, s.score, s.graded_at FROM question_state s "
                    "JOIN questions q USING (sheet_id, qid) "
                    "WHERE s.sheet_id=? AND s.qid=?",
                    (sheet_id, qid),
                ).fetchone()
                if row is None:
                    raise NotFound("题号不存在")

                sample_version = self._current_sample_version(conn, qid)
                bound_teacher: str | None = None
                if sample_version is not None:
                    if not teacher_id:
                        raise TrialGateError(
                            f"题 {qid} 已启用试评，领取正式凭据必须报工号；"
                            "请先通过当前样题的试评"
                        )
                    qual = self._valid_qualification(conn, teacher_id, qid, sample_version)
                    if qual is None:
                        raise TrialGateError(
                            f"工号 {teacher_id} 尚未通过题 {qid} 当前样题（v{sample_version}）"
                            "的试评，不能领取本题正式凭据"
                        )
                    bound_teacher = teacher_id

                payload = self._credential_payload(sheet_id, qid, row["fingerprint"])
                credential = f"{payload}|{self._sign(payload)}"
                conn.execute(
                    "INSERT INTO credentials(credential, sheet_id, qid, fingerprint, status, "
                    "issued_at, teacher_id, sample_version) "
                    "VALUES (?,?,?,?,'active',?,?,?)",
                    (credential, sheet_id, qid, row["fingerprint"], now_iso(),
                     bound_teacher, sample_version),
                )
                return (
                    credential, row["fingerprint"], row["score"], row["graded_at"],
                    bound_teacher, sample_version,
                )

    def record_score(self, sheet_id: str, qid: str, score: float, credential: str) -> dict:
        if not self.verify_signature(credential):
            raise InvalidCredential("凭据签名无效")
        with self._lock:
            with self._connect() as conn:
                cred = conn.execute(
                    "SELECT * FROM credentials WHERE credential=?", (credential,)
                ).fetchone()
                if cred is None:
                    raise InvalidCredential("凭据不存在")
                if cred["sheet_id"] != sheet_id or cred["qid"] != qid:
                    raise InvalidCredential("凭据与本卷本题不符")
                if cred["status"] != "active":
                    raise InvalidCredential("凭据已失效")
                state = conn.execute(
                    "SELECT fingerprint FROM question_state WHERE sheet_id=? AND qid=?",
                    (sheet_id, qid),
                ).fetchone()
                if state is None:
                    raise NotFound("题号不存在")
                if state["fingerprint"] != cred["fingerprint"]:
                    raise InvalidCredential("凭据对应的图像已变化，请重新领取")
                # 录分时仍要核验凭据绑定的试评资格：样题更换后旧资格/旧凭据
                # 已在设样事务中作废，这里再做一次纵深校验。
                sample_version = self._current_sample_version(conn, qid)
                if sample_version is not None:
                    if not cred["teacher_id"] or cred["sample_version"] is None:
                        raise InvalidCredential("该题已启用试评，此凭据未绑定老师工号与通过资格")
                    if cred["sample_version"] != sample_version:
                        raise InvalidCredential("凭据绑定的样题版本已更换，请通过新样题后重新领取凭据")
                    qual = self._valid_qualification(
                        conn, cred["teacher_id"], qid, sample_version
                    )
                    if qual is None:
                        raise InvalidCredential("凭据绑定的试评资格已失效，请重新通过当前样题")
                ts = now_iso()
                conn.execute(
                    "UPDATE credentials SET status='used', used_at=?, score=? WHERE credential=?",
                    (ts, score, credential),
                )
                conn.execute(
                    "UPDATE question_state SET score=?, credential=?, graded_at=? "
                    "WHERE sheet_id=? AND qid=?",
                    (score, credential, ts, sheet_id, qid),
                )
                return {
                    "sheet_id": sheet_id,
                    "qid": qid,
                    "score": score,
                    "credential": credential,
                    "graded_at": ts,
                }

    def verify_credential(self, credential: str) -> dict:
        signature_valid = self.verify_signature(credential)
        with self._connect() as conn:
            cred = conn.execute(
                "SELECT * FROM credentials WHERE credential=?", (credential,)
            ).fetchone()
            if cred is None:
                return {
                    "signature_valid": signature_valid,
                    "known": False,
                    "status": None,
                    "usable_for_grading": False,
                    "reason": "凭据未在本服务登记",
                }
            state = conn.execute(
                "SELECT fingerprint, score FROM question_state WHERE sheet_id=? AND qid=?",
                (cred["sheet_id"], cred["qid"]),
            ).fetchone()
            fingerprint_matches = bool(state and state["fingerprint"] == cred["fingerprint"])

            # 试评资格绑定核验：题有当前样题时，凭据必须绑定工号且对应版本的
            # 通过资格仍然有效（换样会同时作废旧凭据与旧资格）。
            current_version = self._current_sample_version(conn, cred["qid"])
            keys = cred.keys()
            teacher_id = cred["teacher_id"] if "teacher_id" in keys else None
            bound_version = cred["sample_version"] if "sample_version" in keys else None
            revoke_reason = cred["revoke_reason"] if "revoke_reason" in keys else None
            qualification_status: str | None = None
            qualification_valid = False
            if teacher_id and bound_version is not None:
                qrow = conn.execute(
                    "SELECT status FROM qualifications "
                    "WHERE teacher_id=? AND qid=? AND sample_version=?",
                    (teacher_id, cred["qid"], bound_version),
                ).fetchone()
                if qrow is not None:
                    qualification_status = qrow["status"]
                    qualification_valid = (
                        qrow["status"] == "valid" and current_version == bound_version
                    )

            trial_gate_ok = True
            trial_gate_reason: str | None = None
            if current_version is not None:
                if not teacher_id or bound_version is None:
                    trial_gate_ok = False
                    trial_gate_reason = "该题已启用试评，凭据未绑定老师工号与通过资格"
                elif not qualification_valid:
                    trial_gate_ok = False
                    trial_gate_reason = "凭据绑定的试评资格已失效（样题已更换或资格被作废）"

            usable = (
                signature_valid
                and cred["status"] == "active"
                and fingerprint_matches
                and trial_gate_ok
            )
            if cred["status"] == "used":
                reason = "凭据已用于录分"
            elif cred["status"] == "revoked":
                if revoke_reason in ("sample_set", "sample_replaced"):
                    reason = "样题已设置或更换，该题未用正式凭据已失效，不可录分"
                else:
                    reason = "图像变更，凭据已失效"
            elif not signature_valid:
                reason = "凭据签名无效"
            elif not fingerprint_matches:
                reason = "凭据对应的图像已变化"
            elif not trial_gate_ok:
                reason = trial_gate_reason or "试评资格核验未通过"
            else:
                reason = "凭据有效"
            return {
                "signature_valid": signature_valid,
                "known": True,
                "sheet_id": cred["sheet_id"],
                "qid": cred["qid"],
                "status": cred["status"],
                "fingerprint_matches_current": fingerprint_matches,
                "usable_for_grading": usable,
                "recorded_score": cred["score"],
                "issued_at": cred["issued_at"],
                "reason": reason,
                "teacher_id": teacher_id,
                "sample_version": bound_version,
                "current_sample_version": current_version,
                "qualification_status": qualification_status,
                "trial_qualified": qualification_valid,
                "revoke_reason": revoke_reason,
            }

    # ------------------------------------------------------------------ rescans
    def record_rejected_submission(self, sheet_id: str, image_sha: str, reason: str) -> str:
        submission_id = secrets.token_hex(12)
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO submissions(submission_id, sheet_id, image_sha, status, reason, "
                    "changed_qids, created_at) VALUES (?,?,?,'rejected',?,'[]',?)",
                    (submission_id, sheet_id, image_sha, reason, now_iso()),
                )
        return submission_id

    def submit_rescan(self, sheet_id: str, image_bytes: bytes,
                      new_fingerprints: dict[str, str]) -> dict:
        """Compare per-question crop pixels against the on-record sheet.

        ``new_fingerprints`` must contain one crop hash per registered question.
        Questions whose hash changed lose their score and credentials; all
        other questions keep theirs.  Reverting a question to an older image
        also counts as a change, because the hash is compared with what is
        currently on record.
        """
        with self._lock:
            with self._connect() as conn:
                sheet = conn.execute(
                    "SELECT 1 FROM sheets WHERE sheet_id=?", (sheet_id,)
                ).fetchone()
                if sheet is None:
                    raise NotFound("卷号不存在")
                rows = conn.execute(
                    "SELECT qid, fingerprint FROM question_state "
                    "WHERE sheet_id=? ORDER BY qid",
                    (sheet_id,),
                ).fetchall()
                known_qids = {row["qid"] for row in rows}
                missing = known_qids - set(new_fingerprints)
                if missing:
                    raise StoreError(f"补扫图缺少题目: {', '.join(sorted(missing))}")

                changed = [
                    row["qid"] for row in rows
                    if new_fingerprints[row["qid"]] != row["fingerprint"]
                ]

                ts = now_iso()
                for row in rows:
                    qid = row["qid"]
                    fingerprint = new_fingerprints[qid]
                    if qid in changed:
                        conn.execute(
                            "UPDATE credentials SET status='revoked', revoked_at=? "
                            "WHERE sheet_id=? AND qid=? AND status IN ('active','used')",
                            (ts, sheet_id, qid),
                        )
                        conn.execute(
                            "UPDATE question_state SET fingerprint=?, score=NULL, credential=NULL, graded_at=NULL "
                            "WHERE sheet_id=? AND qid=?",
                            (fingerprint, sheet_id, qid),
                        )
                    else:
                        conn.execute(
                            "UPDATE question_state SET fingerprint=? WHERE sheet_id=? AND qid=?",
                            (fingerprint, sheet_id, qid),
                        )

                digest = sha256_hex(image_bytes)
                conn.execute(
                    "UPDATE sheets SET current_sha=?, current_image=?, updated_at=? WHERE sheet_id=?",
                    (digest, image_bytes, ts, sheet_id),
                )
                submission_id = secrets.token_hex(12)
                conn.execute(
                    "INSERT INTO submissions(submission_id, sheet_id, image_sha, status, reason, "
                    "changed_qids, created_at) VALUES (?,?,?,'accepted',NULL,?,?)",
                    (submission_id, sheet_id, digest, json.dumps(changed), ts),
                )
                return {
                    "submission_id": submission_id,
                    "sheet_id": sheet_id,
                    "status": "accepted",
                    "image_sha256": digest,
                    "changed_questions": changed,
                    "unchanged_questions": sorted(known_qids - set(changed)),
                    "invalidated_questions": changed,
                    "created_at": ts,
                }

    def submissions(self, sheet_id: str) -> list[dict]:
        self.sheet(sheet_id)  # 404 if unknown
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM submissions WHERE sheet_id=? ORDER BY created_at",
                (sheet_id,),
            ).fetchall()
        result = []
        for row in rows:
            result.append({
                "submission_id": row["submission_id"],
                "sheet_id": row["sheet_id"],
                "image_sha256": row["image_sha"],
                "status": row["status"],
                "reason": row["reason"],
                "changed_questions": json.loads(row["changed_qids"]),
                "created_at": row["created_at"],
            })
        return result

    def current_image(self, sheet_id: str) -> bytes:
        return self.sheet(sheet_id)["current_image"]

    def sheet_boxes(self, sheet_id: str) -> list[dict]:
        self.sheet(sheet_id)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT qid, x, y, w, h FROM questions WHERE sheet_id=? ORDER BY qid",
                (sheet_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    # ============================================================ trial samples
    @staticmethod
    def _require_qid(qid: str) -> str:
        qid = (qid or "").strip()
        if not qid or len(qid) > 64:
            raise StoreError("题号必须为 1-64 个字符")
        return qid

    @staticmethod
    def _require_teacher_id(teacher_id: str) -> str:
        teacher_id = (teacher_id or "").strip()
        if not teacher_id or len(teacher_id) > 64:
            raise StoreError("工号必须为 1-64 个字符")
        return teacher_id

    def set_sample(
        self,
        qid: str,
        image_bytes: bytes,
        width: int,
        height: int,
        fingerprint: str,
        standard_score: float,
        tolerance: float,
        leader_id: str | None = None,
    ) -> dict:
        """Create the first sample for a qid or replace its current sample.

        The whole state transition is one transaction under the store lock:

        * append a new ``sample_versions`` row and point ``samples`` at it;
        * revoke every **unused** (``active``) official credential for the qid
          across all sheets (used credentials and recorded scores are untouched);
        * on replacement, void outstanding old trial slips and revoke the qid's
          valid pass qualifications.

        Image validation and score parsing happen in the API layer before this
        call, so a failed 设样 never reaches this transaction and the previous
        state is preserved.
        """
        qid = self._require_qid(qid)
        if not (math.isfinite(standard_score) and standard_score >= 0):
            raise StoreError("标准分必须是非负有限数值")
        if not (math.isfinite(tolerance) and tolerance >= 0):
            raise StoreError("允许分差必须是非负有限数值")
        leader_id = leader_id.strip() if isinstance(leader_id, str) and leader_id.strip() else None
        ts = now_iso()
        with self._lock:
            with self._connect() as conn:
                existing = conn.execute(
                    "SELECT current_version FROM samples WHERE qid=?", (qid,)
                ).fetchone()
                action = "replaced" if existing is not None else "created"
                version = (existing["current_version"] + 1) if existing is not None else 1
                conn.execute(
                    "INSERT INTO sample_versions(qid, version, standard_score, tolerance, "
                    "image_sha, fingerprint, image, leader_id, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (qid, version, standard_score, tolerance, sha256_hex(image_bytes),
                     fingerprint, image_bytes, leader_id, ts),
                )
                conn.execute(
                    "INSERT INTO samples(qid, current_version, updated_at) VALUES (?,?,?) "
                    "ON CONFLICT(qid) DO UPDATE SET current_version=excluded.current_version, "
                    "updated_at=excluded.updated_at",
                    (qid, version, ts),
                )

                cred_cur = conn.execute(
                    "UPDATE credentials SET status='revoked', revoked_at=?, revoke_reason=? "
                    "WHERE qid=? AND status='active'",
                    (ts, "sample_set" if action == "created" else "sample_replaced", qid),
                )
                revoked_credentials = cred_cur.rowcount

                slip_cur = conn.execute(
                    "UPDATE trial_slips SET status='voided', voided_at=?, void_reason=? "
                    "WHERE qid=? AND sample_version<? AND status='issued'",
                    (ts, f"样题已更换为 v{version}，旧试评单作废", qid, version),
                )
                voided_slips = slip_cur.rowcount

                qual_cur = conn.execute(
                    "UPDATE qualifications SET status='revoked', revoked_at=? "
                    "WHERE qid=? AND status='valid'",
                    (ts, qid),
                )
                revoked_qualifications = qual_cur.rowcount

                return {
                    "action": action,
                    "qid": qid,
                    "version": version,
                    "standard_score": standard_score,
                    "tolerance": tolerance,
                    "width": width,
                    "height": height,
                    "fingerprint": fingerprint,
                    "image_sha256": sha256_hex(image_bytes),
                    "leader_id": leader_id,
                    "created_at": ts,
                    "revoked_active_credentials": revoked_credentials,
                    "voided_trial_slips": voided_slips,
                    "revoked_qualifications": revoked_qualifications,
                }

    def list_samples(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT s.qid, s.current_version, s.updated_at, v.standard_score, v.tolerance, "
                "v.fingerprint, v.image_sha, v.created_at AS version_created_at, v.leader_id, "
                "length(v.image) AS image_bytes "
                "FROM samples s JOIN sample_versions v "
                "ON v.qid=s.qid AND v.version=s.current_version ORDER BY s.qid"
            ).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                item["trial_enabled"] = True
                item["pass_count"] = conn.execute(
                    "SELECT COUNT(*) AS n FROM qualifications WHERE qid=? AND status='valid'",
                    (row["qid"],),
                ).fetchone()["n"]
                item["slip_count"] = conn.execute(
                    "SELECT COUNT(*) AS n FROM trial_slips WHERE qid=?", (row["qid"],)
                ).fetchone()["n"]
                result.append(item)
            return result

    def get_sample(self, qid: str) -> dict:
        qid = self._require_qid(qid)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT s.qid, s.current_version, s.updated_at, v.standard_score, v.tolerance, "
                "v.fingerprint, v.image_sha, v.created_at AS version_created_at, v.leader_id, "
                "length(v.image) AS image_bytes "
                "FROM samples s JOIN sample_versions v "
                "ON v.qid=s.qid AND v.version=s.current_version WHERE s.qid=?",
                (qid,),
            ).fetchone()
            if row is None:
                raise NotFound(f"题号 {qid} 尚未设置样题")
            item = dict(row)
            item["trial_enabled"] = True
            item["versions"] = [
                r["version"] for r in conn.execute(
                    "SELECT version FROM sample_versions WHERE qid=? ORDER BY version", (qid,)
                ).fetchall()
            ]
            return item

    def sample_image(self, qid: str) -> tuple[bytes, str, int]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT v.image, v.fingerprint, v.version "
                "FROM samples s JOIN sample_versions v "
                "ON v.qid=s.qid AND v.version=s.current_version WHERE s.qid=?",
                (qid,),
            ).fetchone()
        if row is None:
            raise NotFound(f"题号 {qid} 尚未设置样题")
        return row["image"], row["fingerprint"], row["version"]

    # ============================================================== trial slips
    def claim_trial_slip(self, qid: str, teacher_id: str) -> dict:
        qid = self._require_qid(qid)
        teacher_id = self._require_teacher_id(teacher_id)
        with self._lock:
            with self._connect() as conn:
                sample = conn.execute(
                    "SELECT v.version, v.fingerprint, v.image "
                    "FROM samples s JOIN sample_versions v "
                    "ON v.qid=s.qid AND v.version=s.current_version WHERE s.qid=?",
                    (qid,),
                ).fetchone()
                if sample is None:
                    raise NotFound(f"题号 {qid} 尚未设置样题，不能领取试评单")
                slip_id = "TS-" + secrets.token_hex(12)
                ts = now_iso()
                conn.execute(
                    "INSERT INTO trial_slips(slip_id, teacher_id, qid, sample_version, "
                    "fingerprint, status, created_at) VALUES (?,?,?,?,?,'issued',?)",
                    (slip_id, teacher_id, qid, sample["version"], sample["fingerprint"], ts),
                )
                return {
                    "slip_id": slip_id,
                    "teacher_id": teacher_id,
                    "qid": qid,
                    "sample_version": sample["version"],
                    "fingerprint": sample["fingerprint"],
                    "status": "issued",
                    "created_at": ts,
                    "image": sample["image"],
                }

    def get_trial_slip_row(self, slip_id: str) -> sqlite3.Row:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM trial_slips WHERE slip_id=?", (slip_id,)).fetchone()
        if row is None:
            raise NotFound("试评单不存在")
        return row

    def trial_slip_view(self, slip_id: str) -> dict:
        row = self.get_trial_slip_row(slip_id)
        view = {k: row[k] for k in row.keys() if k != "image"}
        with self._connect() as conn:
            version = conn.execute(
                "SELECT standard_score, tolerance FROM sample_versions "
                "WHERE qid=? AND version=?",
                (row["qid"], row["sample_version"]),
            ).fetchone()
            current = self._current_sample_version(conn, row["qid"])
        view["standard_score"] = version["standard_score"] if version else None
        view["tolerance"] = version["tolerance"] if version else None
        view["current_sample_version"] = current
        view["sample_version_current"] = current == row["sample_version"]
        return view

    def slip_image(self, slip_id: str) -> tuple[bytes, str]:
        row = self.get_trial_slip_row(slip_id)
        with self._connect() as conn:
            version = conn.execute(
                "SELECT image FROM sample_versions WHERE qid=? AND version=?",
                (row["qid"], row["sample_version"]),
            ).fetchone()
        if version is None:
            raise NotFound("试评单绑定的样题图不存在")
        return version["image"], row["fingerprint"]

    def list_trial_slips(
        self, teacher_id: str | None = None, qid: str | None = None,
        status: str | None = None,
    ) -> list[dict]:
        sql = "SELECT * FROM trial_slips WHERE 1=1"
        params: list = []
        if teacher_id:
            sql += " AND teacher_id=?"
            params.append(teacher_id.strip())
        if qid:
            sql += " AND qid=?"
            params.append(qid.strip())
        if status:
            if status not in ("issued", "submitted", "voided"):
                raise StoreError("试评单状态非法")
            sql += " AND status=?"
            params.append(status)
        sql += " ORDER BY created_at"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [{k: r[k] for k in r.keys()} for r in rows]

    def submit_trial_grade(self, slip_id: str, score: float) -> dict:
        if not (math.isfinite(score) and score >= 0):
            raise StoreError("试评分必须是非负有限数值")
        with self._lock:
            with self._connect() as conn:
                slip = conn.execute(
                    "SELECT * FROM trial_slips WHERE slip_id=?", (slip_id,)
                ).fetchone()
                if slip is None:
                    raise NotFound("试评单不存在")
                if slip["status"] == "submitted":
                    raise Conflict("该试评单已提交试评分，不能重复提交")
                if slip["status"] == "voided":
                    raise Conflict(
                        f"试评单已作废（{slip['void_reason'] or '样题已更换'}），"
                        "换样后的迟交试评无效"
                    )
                version = conn.execute(
                    "SELECT standard_score, tolerance FROM sample_versions "
                    "WHERE qid=? AND version=?",
                    (slip["qid"], slip["sample_version"]),
                ).fetchone()
                if version is None:
                    raise Conflict("试评单绑定的样题版本已不存在")
                current_version = self._current_sample_version(conn, slip["qid"])
                if current_version != slip["sample_version"]:
                    conn.execute(
                        "UPDATE trial_slips SET status='voided', voided_at=?, "
                        "void_reason='样题已更换，迟交试评作废' WHERE slip_id=?",
                        (now_iso(), slip_id),
                    )
                    raise Conflict("样题已更换，该试评单已失效，迟交试评不予受理")

                standard = version["standard_score"]
                tolerance = version["tolerance"]
                diff = abs(score - standard)
                # 容忍 JSON 浮点误差；边界“相差恰好等于允许值”算通过。
                passed = diff <= tolerance + 1e-9 * max(
                    1.0, abs(standard), abs(tolerance), abs(score)
                )
                ts = now_iso()
                conn.execute(
                    "UPDATE trial_slips SET status='submitted', trial_score=?, diff=?, "
                    "passed=?, submitted_at=? WHERE slip_id=?",
                    (score, diff, 1 if passed else 0, ts, slip_id),
                )
                qualification = None
                if passed:
                    conn.execute(
                        "INSERT INTO qualifications(teacher_id, qid, sample_version, slip_id, "
                        "status, passed_at) VALUES (?,?,?,?,'valid',?) "
                        "ON CONFLICT(teacher_id, qid, sample_version) DO UPDATE SET "
                        "slip_id=excluded.slip_id, status='valid', passed_at=excluded.passed_at, "
                        "revoked_at=NULL",
                        (slip["teacher_id"], slip["qid"], slip["sample_version"], slip_id, ts),
                    )
                    qualification = {
                        "teacher_id": slip["teacher_id"],
                        "qid": slip["qid"],
                        "sample_version": slip["sample_version"],
                        "status": "valid",
                        "passed_at": ts,
                    }
                return {
                    "slip_id": slip_id,
                    "teacher_id": slip["teacher_id"],
                    "qid": slip["qid"],
                    "sample_version": slip["sample_version"],
                    "trial_score": score,
                    "standard_score": standard,
                    "tolerance": tolerance,
                    "diff": diff,
                    "passed": bool(passed),
                    "submitted_at": ts,
                    "qualification": qualification,
                    "message": (
                        "试评通过，已获得本题当前样题的正式领题资格"
                        if passed
                        else "试评分与标准分相差超过允许分差，未通过；可重新领单试评"
                    ),
                }

    def teacher_qualifications(self, teacher_id: str) -> list[dict]:
        teacher_id = self._require_teacher_id(teacher_id)
        with self._connect() as conn:
            samples = conn.execute("SELECT qid, current_version FROM samples ORDER BY qid").fetchall()
            result = []
            for sample in samples:
                qid = sample["qid"]
                current_version = sample["current_version"]
                qual = conn.execute(
                    "SELECT * FROM qualifications WHERE teacher_id=? AND qid=? "
                    "ORDER BY sample_version DESC LIMIT 1",
                    (teacher_id, qid),
                ).fetchone()
                result.append({
                    "teacher_id": teacher_id,
                    "qid": qid,
                    "current_sample_version": current_version,
                    "qualified": bool(
                        qual is not None
                        and qual["status"] == "valid"
                        and qual["sample_version"] == current_version
                    ),
                    "sample_version": qual["sample_version"] if qual else None,
                    "status": qual["status"] if qual else None,
                    "passed_at": qual["passed_at"] if qual else None,
                    "slip_id": qual["slip_id"] if qual else None,
                })
            return result

