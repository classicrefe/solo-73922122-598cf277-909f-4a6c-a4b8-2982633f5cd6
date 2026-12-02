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
                    score       REAL
                );

                CREATE INDEX IF NOT EXISTS idx_credentials_question
                    ON credentials(sheet_id, qid, status);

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
    def issue_credential(self, sheet_id: str, qid: str) -> tuple[str, str, float | None, str | None]:
        """Issue a credential bound to the current crop of one question."""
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
                payload = self._credential_payload(sheet_id, qid, row["fingerprint"])
                credential = f"{payload}|{self._sign(payload)}"
                conn.execute(
                    "INSERT INTO credentials(credential, sheet_id, qid, fingerprint, status, issued_at) "
                    "VALUES (?,?,?,?,'active',?)",
                    (credential, sheet_id, qid, row["fingerprint"], now_iso()),
                )
                return credential, row["fingerprint"], row["score"], row["graded_at"]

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
            usable = (
                signature_valid
                and cred["status"] == "active"
                and fingerprint_matches
            )
            if cred["status"] == "revoked":
                reason = "图像变更，凭据已失效"
            elif cred["status"] == "used":
                reason = "凭据已用于录分"
            elif not signature_valid:
                reason = "凭据签名无效"
            elif not fingerprint_matches:
                reason = "凭据对应的图像已变化"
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
