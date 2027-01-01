"""SQLite 版本库与单调序号发号器（RFC 9124 合规：回滚不降序号）。

设计要点：
* 每次操作独立开连接（``isolation_level=None`` 手动事务）——进程内多线程、跨进程都安全；
* :meth:`VersionRegistry.allocate_seq` 用 ``BEGIN IMMEDIATE`` 读改写 ``counters``，
  进程重启/并发线程绝不重复发号，严格单调递增不回绕；
* :meth:`VersionRegistry.build_rollback_package` 回滚时**重新封装签名包**并分配**严格更大**的新序号，
  ``parent_seq`` 指向被回滚到的目标版本 —— 这就是"回滚功能但不降低序号"的实现。

大 BLOB（body/package）默认只在单条详情里返回，列表接口只给长度/摘要，避免前端被几十 MB 卡住。
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

from cloud.env_utils import redact

SCHEMA = """
CREATE TABLE IF NOT EXISTS counters (
    name  TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS versions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    node           INTEGER NOT NULL,
    monotonic_seq  INTEGER NOT NULL UNIQUE,
    parent_seq     INTEGER NOT NULL DEFAULT 0,
    semver         TEXT,
    level          TEXT,
    provider       TEXT,
    model          TEXT,
    instruction    TEXT,
    slir_text      TEXT,
    params_json    TEXT,
    body           BLOB,
    package        BLOB,
    sha256         TEXT,
    size_bytes     INTEGER,
    caps_read      INTEGER DEFAULT 0,
    caps_write     INTEGER DEFAULT 0,
    period_ms      INTEGER,
    template_id    INTEGER DEFAULT 0,
    status         TEXT DEFAULT 'draft',
    metrics_json   TEXT,
    created_at     REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_versions_node_seq ON versions(node, monotonic_seq DESC);
CREATE INDEX IF NOT EXISTS idx_versions_status   ON versions(status);
CREATE TABLE IF NOT EXISTS deployments (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    version_id INTEGER,
    node       INTEGER,
    stage      TEXT,
    started_at REAL,
    updated_at REAL,
    detail_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_deployments_node ON deployments(node, id DESC);
CREATE TABLE IF NOT EXISTS golden_apps (
    node       INTEGER PRIMARY KEY,
    file_path  TEXT,
    sha256     TEXT,
    updated_at REAL
);
"""

# 版本状态取值（前端徽章与状态机共用，避免散落的魔法字符串）
STATUS_DRAFT = "draft"
STATUS_STAGED = "staged"
STATUS_UPLOADING = "uploading"
STATUS_TRIAL = "trial"            # 试运行中，未确认
STATUS_CONFIRMED = "confirmed"    # 已确认
STATUS_ROLLED_BACK = "rolled_back"
STATUS_ROLLBACK_REISSUE = "rollback_reissue"  # 为回滚重新封装发号的新版本
STATUS_REJECTED = "rejected"
STATUS_FAILED = "failed"

ALL_STATUSES = (
    STATUS_DRAFT, STATUS_STAGED, STATUS_UPLOADING, STATUS_TRIAL, STATUS_CONFIRMED,
    STATUS_ROLLED_BACK, STATUS_ROLLBACK_REISSUE, STATUS_REJECTED, STATUS_FAILED,
)

SEQ_COUNTER_NAME = "monotonic_seq"
SEQ_INITIAL = 100


def _now() -> float:
    return time.time()


def _dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)


def _loads(text: str | None, default: Any = None) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except (TypeError, json.JSONDecodeError):
        return default


class VersionRegistry:
    """版本库。``db_path`` 可传临时文件路径（单测用 ``tempfile.mkdtemp()/reg.db``）。"""

    def __init__(self, db_path: str | os.PathLike, *, busy_timeout_ms: int = 15000):
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.busy_timeout_ms = int(busy_timeout_ms)
        self._init_db()

    # ------------------------------------------------------------------ 连接
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=self.busy_timeout_ms / 1000.0,
                               isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
        if self.db_path != ":memory:":
            conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(SCHEMA)
            conn.execute(
                "INSERT OR IGNORE INTO counters(name, value) VALUES (?, ?)",
                (SEQ_COUNTER_NAME, SEQ_INITIAL),
            )
        finally:
            conn.close()

    def close(self) -> None:
        """兼容接口：每次操作独立连接，这里无需清理。"""

    def __enter__(self) -> "VersionRegistry":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ------------------------------------------------------------ 序号发号器
    def allocate_seq(self, name: str = SEQ_COUNTER_NAME, *, initial: int = SEQ_INITIAL) -> int:
        """``BEGIN IMMEDIATE`` 事务发号：读 counters → +1 → 写回 → COMMIT。

        多线程/多进程并发调用返回的序号集合严格递增且零重复；进程重启后接着上次的值继续。
        """
        conn = self._connect()
        try:
            conn.execute("INSERT OR IGNORE INTO counters(name, value) VALUES (?, ?)", (name, initial))
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute("SELECT value FROM counters WHERE name = ?", (name,)).fetchone()
                current = int(row["value"]) if row else int(initial)
                new_value = current + 1
                conn.execute("UPDATE counters SET value = ? WHERE name = ?", (new_value, name))
                conn.execute("COMMIT")
                return new_value
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    def ensure_seq_floor(self, floor: int, name: str = SEQ_COUNTER_NAME) -> None:
        """Atomically lift sequence counter so the next allocate_seq() exceeds `floor`."""
        conn = self._connect()
        try:
            conn.execute("INSERT OR IGNORE INTO counters(name, value) VALUES (?, ?)", (name, SEQ_INITIAL))
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute("UPDATE counters SET value = MAX(value, ?) WHERE name = ?",
                             (int(floor), name))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    def peek_seq(self, name: str = SEQ_COUNTER_NAME) -> int:
        conn = self._connect()
        try:
            row = conn.execute("SELECT value FROM counters WHERE name = ?", (name,)).fetchone()
            return int(row["value"]) if row else SEQ_INITIAL
        finally:
            conn.close()

    def max_seq(self, node: int | None = None) -> int:
        conn = self._connect()
        try:
            if node is None:
                row = conn.execute("SELECT MAX(monotonic_seq) AS m FROM versions").fetchone()
            else:
                row = conn.execute("SELECT MAX(monotonic_seq) AS m FROM versions WHERE node = ?", (node,)).fetchone()
            return int(row["m"] or 0) if row else 0
        finally:
            conn.close()

    # ---------------------------------------------------------------- 版本写
    def add_version(
        self,
        *,
        node: int,
        monotonic_seq: int,
        level: str,
        body: bytes | None = None,
        package: bytes | None = None,
        parent_seq: int = 0,
        semver: str | None = None,
        provider: str = "",
        model: str = "",
        instruction: str = "",
        slir_text: str = "",
        params: dict | None = None,
        caps_read: int = 0,
        caps_write: int = 0,
        period_ms: int | None = None,
        template_id: int = 0,
        status: str = STATUS_DRAFT,
        metrics: dict | None = None,
    ) -> int:
        """插入一条版本记录，返回 ``id``。``sha256`` 对 package（缺则 body）做摘要。"""
        digest_src = package if package is not None else (body or b"")
        sha256 = hashlib.sha256(digest_src).hexdigest() if digest_src else ""
        size_bytes = len(package) if package is not None else len(body or b"")
        semver = semver or f"v1.0.{int(monotonic_seq)}"
        metrics_json = _dumps(redact(metrics or {}))
        conn = self._connect()
        try:
            cur = conn.execute(
                """INSERT INTO versions
                   (node, monotonic_seq, parent_seq, semver, level, provider, model, instruction,
                    slir_text, params_json, body, package, sha256, size_bytes, caps_read, caps_write,
                    period_ms, template_id, status, metrics_json, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    int(node), int(monotonic_seq), int(parent_seq), semver, level, provider, model,
                    redact(instruction or "")[:8000], slir_text[:20000],
                    _dumps(params) if params is not None else None,
                    sqlite3.Binary(body) if body is not None else None,
                    sqlite3.Binary(package) if package is not None else None,
                    sha256, size_bytes, int(caps_read), int(caps_write),
                    int(period_ms) if period_ms is not None else None, int(template_id or 0),
                    status, metrics_json, _now(),
                ),
            )
            return int(cur.lastrowid)
        finally:
            conn.close()

    def update_version_status(self, vid: int, status: str, metrics_dict: dict | None = None) -> bool:
        if status not in ALL_STATUSES:
            raise ValueError(f"非法版本状态：{status}")
        conn = self._connect()
        try:
            if metrics_dict is None:
                cur = conn.execute("UPDATE versions SET status = ? WHERE id = ?", (status, int(vid)))
            else:
                merged = metrics_dict
                row = conn.execute("SELECT metrics_json FROM versions WHERE id = ?", (int(vid),)).fetchone()
                existing = _loads(row["metrics_json"], {}) if row else {}
                if isinstance(existing, dict):
                    existing.update(metrics_dict)
                    merged = existing
                cur = conn.execute(
                    "UPDATE versions SET status = ?, metrics_json = ? WHERE id = ?",
                    (status, _dumps(redact(merged)), int(vid)),
                )
            return cur.rowcount > 0
        finally:
            conn.close()

    # ---------------------------------------------------------------- 版本读
    @staticmethod
    def _row_to_summary(row: sqlite3.Row) -> dict:
        metrics = _loads(row["metrics_json"], {}) or {}
        return {
            "id": row["id"],
            "node": row["node"],
            "monotonic_seq": row["monotonic_seq"],
            "parent_seq": row["parent_seq"],
            "semver": row["semver"],
            "level": row["level"],
            "provider": row["provider"],
            "model": row["model"],
            "instruction": row["instruction"],
            "instruction_summary": (row["instruction"] or "")[:40],
            "sha256": row["sha256"],
            "size_bytes": row["size_bytes"],
            "caps_read": row["caps_read"],
            "caps_write": row["caps_write"],
            "period_ms": row["period_ms"],
            "template_id": row["template_id"],
            "status": row["status"],
            "created_at": row["created_at"],
            "has_body": bool(row["body"]),
            "has_package": bool(row["package"]),
            "metrics": metrics,
        }

    def _row_to_detail(self, row: sqlite3.Row) -> dict:
        detail = self._row_to_summary(row)
        detail.update({
            "slir_text": row["slir_text"],
            "params": _loads(row["params_json"], {}),
            "body": bytes(row["body"]) if row["body"] else b"",
            "package": bytes(row["package"]) if row["package"] else b"",
        })
        return detail

    def get_version(self, vid: int) -> dict | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM versions WHERE id = ?", (int(vid),)).fetchone()
            return self._row_to_detail(row) if row else None
        finally:
            conn.close()

    def get_version_summary(self, vid: int) -> dict | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM versions WHERE id = ?", (int(vid),)).fetchone()
            return self._row_to_summary(row) if row else None
        finally:
            conn.close()

    def get_version_by_seq(self, node: int, seq: int) -> dict | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM versions WHERE node = ? AND monotonic_seq = ?", (int(node), int(seq))
            ).fetchone()
            return self._row_to_detail(row) if row else None
        finally:
            conn.close()

    def list_versions(self, node: int | None = None, limit: int = 50) -> list[dict]:
        """按 ``monotonic_seq`` 降序返回摘要列表（不含大 BLOB）。"""
        limit = max(1, min(int(limit), 500))
        conn = self._connect()
        try:
            if node is None:
                rows = conn.execute(
                    "SELECT * FROM versions ORDER BY monotonic_seq DESC LIMIT ?", (limit,)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM versions WHERE node = ? ORDER BY monotonic_seq DESC LIMIT ?",
                    (int(node), limit),
                ).fetchall()
            return [self._row_to_summary(r) for r in rows]
        finally:
            conn.close()

    def latest_confirmed(self, node: int) -> dict | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM versions WHERE node = ? AND status = ? "
                "ORDER BY monotonic_seq DESC LIMIT 1",
                (int(node), STATUS_CONFIRMED),
            ).fetchone()
            return self._row_to_detail(row) if row else None
        finally:
            conn.close()

    def latest_any(self, node: int) -> dict | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT * FROM versions WHERE node = ? ORDER BY monotonic_seq DESC LIMIT 1", (int(node),)
            ).fetchone()
            return self._row_to_summary(row) if row else None
        finally:
            conn.close()

    def find_previous_confirmed(self, node: int, before_seq: int | None = None) -> dict | None:
        """找比 ``before_seq`` 更早（不含）的最近一个已确认版本 —— 试运行失败时的回滚目标。"""
        conn = self._connect()
        try:
            if before_seq is None:
                row = conn.execute(
                    "SELECT * FROM versions WHERE node = ? AND status = ? "
                    "ORDER BY monotonic_seq DESC LIMIT 1", (int(node), STATUS_CONFIRMED)
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM versions WHERE node = ? AND status = ? AND monotonic_seq < ? "
                    "ORDER BY monotonic_seq DESC LIMIT 1",
                    (int(node), STATUS_CONFIRMED, int(before_seq)),
                ).fetchone()
            return self._row_to_detail(row) if row else None
        finally:
            conn.close()

    # ------------------------------------------------------- 回滚重封装（核心）
    def build_rollback_package(self, node: int, target_version_id: int,
                               key: bytes | None = None) -> tuple[int, bytes]:
        """从历史版本重建一个**新序号**的签名包，把旧逻辑重新发出去。

        返回 ``(new_version_id, pkg_bytes)``；新包 ``monotonic_seq = allocate_seq()``
        （严格大于库内历史最大序号），``parent_seq = 目标版本的 monotonic_seq``，
        状态记为 ``rollback_reissue``，``body`` 与目标版本完全一致。
        """
        target = self.get_version(int(target_version_id))
        if not target:
            raise ValueError(f"版本不存在：id={target_version_id}")
        if int(target["node"]) != int(node):
            raise ValueError(f"版本 {target_version_id} 属于节点 {target['node']}，不能回滚到节点 {node}")
        body: bytes = target.get("body") or b""
        if not body:
            raise ValueError(f"版本 {target_version_id} 没有 body，无法重建签名包")

        from wire.package import build_and_sign_package, unpack_pkg_header, verify_package  # 局部导入避免硬依赖

        header: dict = {}
        pkg = target.get("package") or b""
        if pkg:
            try:
                ok, info = verify_package(pkg, key=key)
                if ok and isinstance(info, dict):
                    header = info
            except Exception:
                header = {}
            if not header:
                try:
                    header = unpack_pkg_header(pkg[:64])
                except Exception:
                    header = {}

        target_seq = int(target["monotonic_seq"])
        new_seq = self.allocate_seq()
        # 防呆：新序号必须严格大于目标版本与库内历史最大序号
        while new_seq <= max(target_seq, self.max_seq()):
            new_seq = self.allocate_seq()

        period_code = int(header.get("period_code", 1) or 1)
        max_steps = int(header.get("max_steps_per_tick", 200) or 200)
        template_id = int(target.get("template_id") or header.get("template_id", 0) or 0)
        caps_read = int(target.get("caps_read") or header.get("caps_read", 0) or 0)
        caps_write = int(target.get("caps_write") or header.get("caps_write", 0) or 0)
        flags = int(header.get("flags", 0) or 0)

        new_pkg, new_header = build_and_sign_package(
            body,
            monotonic_seq=new_seq,
            parent_seq=target_seq,
            caps_read=caps_read,
            caps_write=caps_write,
            max_steps_per_tick=max_steps,
            target_node=int(node),
            period_code=period_code,
            template_id=template_id,
            flags=flags,
            key=key,
        )
        new_id = self.add_version(
            node=int(node),
            monotonic_seq=new_seq,
            parent_seq=target_seq,
            level=str(target.get("level") or "L3"),
            provider=str(target.get("provider") or ""),
            model=str(target.get("model") or ""),
            instruction=str(target.get("instruction") or ""),
            slir_text=str(target.get("slir_text") or ""),
            params=target.get("params") or None,
            body=body,
            package=new_pkg,
            caps_read=caps_read,
            caps_write=caps_write,
            period_ms=target.get("period_ms"),
            template_id=template_id,
            status=STATUS_ROLLBACK_REISSUE,
            metrics={"rollback_of_version_id": int(target_version_id),
                     "rollback_of_seq": target_seq,
                     "reissued_seq": new_seq,
                     "period_code": period_code,
                     "max_steps_per_tick": max_steps},
        )
        return new_id, new_pkg

    # ---------------------------------------------------------------- 部署记录
    def add_deployment(self, version_id: int | None, node: int, stage: str,
                       detail: dict | None = None) -> int:
        now = _now()
        conn = self._connect()
        try:
            cur = conn.execute(
                "INSERT INTO deployments(version_id, node, stage, started_at, updated_at, detail_json)"
                " VALUES (?,?,?,?,?,?)",
                (int(version_id) if version_id is not None else None, int(node), stage,
                 now, now, _dumps(redact(detail or {}))),
            )
            return int(cur.lastrowid)
        finally:
            conn.close()

    def update_deployment(self, deployment_id: int, stage: str, detail: dict | None = None) -> None:
        conn = self._connect()
        try:
            if detail is None:
                conn.execute("UPDATE deployments SET stage = ?, updated_at = ? WHERE id = ?",
                             (stage, _now(), int(deployment_id)))
            else:
                conn.execute(
                    "UPDATE deployments SET stage = ?, updated_at = ?, detail_json = ? WHERE id = ?",
                    (stage, _now(), _dumps(redact(detail)), int(deployment_id)),
                )
        finally:
            conn.close()

    def list_deployments(self, node: int | None = None, limit: int = 50) -> list[dict]:
        conn = self._connect()
        try:
            if node is None:
                rows = conn.execute("SELECT * FROM deployments ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM deployments WHERE node = ? ORDER BY id DESC LIMIT ?",
                    (int(node), int(limit)),
                ).fetchall()
            return [{
                "id": r["id"], "version_id": r["version_id"], "node": r["node"], "stage": r["stage"],
                "started_at": r["started_at"], "updated_at": r["updated_at"],
                "detail": _loads(r["detail_json"], {}),
            } for r in rows]
        finally:
            conn.close()

    # ---------------------------------------------------------------- golden
    def set_golden_app(self, node: int, file_path: str, sha256: str | None = None) -> None:
        if sha256 is None and Path(file_path).is_file():
            sha256 = hashlib.sha256(Path(file_path).read_bytes()).hexdigest()
        conn = self._connect()
        try:
            conn.execute(
                "INSERT INTO golden_apps(node, file_path, sha256, updated_at) VALUES (?,?,?,?)"
                " ON CONFLICT(node) DO UPDATE SET file_path=excluded.file_path,"
                " sha256=excluded.sha256, updated_at=excluded.updated_at",
                (int(node), str(file_path), sha256 or "", _now()),
            )
        finally:
            conn.close()

    def get_golden_app(self, node: int) -> dict | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM golden_apps WHERE node = ?", (int(node),)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()

    # ---------------------------------------------------------------- 统计
    def stats(self) -> dict:
        conn = self._connect()
        try:
            total = conn.execute("SELECT COUNT(*) AS c FROM versions").fetchone()["c"]
            by_status = {r["status"]: r["c"] for r in conn.execute(
                "SELECT status, COUNT(*) AS c FROM versions GROUP BY status").fetchall()}
            per_node = {str(r["node"]): r["c"] for r in conn.execute(
                "SELECT node, COUNT(*) AS c FROM versions GROUP BY node").fetchall()}
            return {
                "db_path": self.db_path,
                "total_versions": int(total),
                "by_status": by_status,
                "per_node": per_node,
                "current_seq_counter": self.peek_seq(),
                "max_seq": self.max_seq(),
            }
        finally:
            conn.close()
