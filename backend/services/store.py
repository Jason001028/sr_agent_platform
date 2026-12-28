"""SQLite session store — the checkpoints+writes pattern (agent-orchestration-research.md §6.3).

Three tables behind one Store:

  sessions  — one row per agent conversation (thread); status + metadata.
  messages  — append-only wire-format message log (the checkpoint). Each append
              is an autocommit transaction, so a message is durable before the
              next step runs — "checkpoint before side effect" (deepseek-harness
              checkpoint-policy). A resumed loop reconstructs the exact OpenAI
              conversation from this log (agent/loop.py).
  sr_tasks  — idempotency table for external Slurm side effects (§5.3): run_sr
              records its intent here before sbatch and its job_id after, so a
              crashed-loop replay looks the job up in squeue/sacct instead of
              submitting a duplicate. 一行 = 一个**指纹**（不是一次运行），所以行上
              有两组时间戳，别混：created_at/updated_at 属于**行**（队列排序、每次
              写回），started_at/finished_at 属于**本次运行**（首次看到 RUNNING →
              终态；队列页「耗时」的唯一来源，2026-09-18 增）。
              preview_state/preview_note 是**产物预览急生成**的进度（2026-09-20 增）：
              NULL → running → done/skipped/failed，同样属于「本次运行」，重交即归零。

Shape borrowed from langgraph checkpoint-sqlite (state snapshot + pending
writes); stored payloads are the OpenAI wire-format messages themselves, not
framework state. No framework deps. The SQLite connection is opened lazily —
constructing a Store touches no disk.

DB path: SR_AGENT_DB env var, default "sr_agent.db" in the working directory.
"""

from __future__ import annotations
from typing import Optional

import json
import os
import sqlite3
import time
import uuid
import threading
from contextlib import contextmanager, nullcontext
from functools import wraps
from pathlib import Path
from weakref import WeakSet

from backend.services.goal_lease import current_lease, LeaseLost


class _ThreadConnection:
    """Own a connection for the lifetime of its thread-local state."""
    def __init__(self, connection):
        self.connection = connection

    def close(self):
        connection, self.connection = self.connection, None
        if connection is not None:
            connection.close()

    def __del__(self):
        self.close()


class _Transaction:
    """Legacy Store methods may commit; the outer fenced write owns commit."""
    def __init__(self, connection):
        self.connection = connection

    def execute(self, sql, *args):
        if sql.strip().upper().startswith("BEGIN"):
            return self.connection.execute("SELECT 1")
        return self.connection.execute(sql, *args)

    def commit(self):
        pass

    def rollback(self):
        pass

    def __getattr__(self, name):
        return getattr(self.connection, name)


def _fenced_write(method):
    @wraps(method)
    def write(self, *args, **kwargs):
        lease = current_lease.get()
        if lease is None:
            return method(self, *args, **kwargs)
        with lease.lock, self.worker_transaction():
            return method(self, *args, **kwargs)
    return write

DEFAULT_DB = "sr_agent.db"
_SESSION_DATA_TABLES = ("messages", "llm_usage", "agent_runs", "trajectory_events",
                        "trajectory_feedback", "tool_result_refs")

#: Distinguishes "leave the column alone" from an explicit NULL/False.
_UNSET = object()


class ClarificationConflict(ValueError):
    """A stale or competing answer must not schedule execution."""


class BatchConflict(ValueError):
    """A batch idempotency key was reused with different frozen content."""


class BatchControlConflict(RuntimeError):
    """A Batch control request lost its optimistic-concurrency check.

    ``reason`` is a stable code (``stale_revision``/``invalid_state``/
    ``missing_revision``); ``goal`` is the latest row when one exists.
    """

    def __init__(self, message: str, *, reason: str = "conflict",
                 goal: Optional[dict] = None):
        super().__init__(message)
        self.reason = reason
        self.goal = goal


class RepairPlanConflict(ValueError):
    """A repair plan cannot be confirmed/started in its current state.

    Subclasses ``ValueError`` so the tool/application boundary treats it as a
    client-visible conflict rather than an internal failure.
    """

    def __init__(self, message: str, *, reason: str = "conflict"):
        super().__init__(message)
        self.reason = reason


BATCH_WORKFLOW = "batch_pan_repair_v1"


def _canonical_json_hash(value) -> str:
    """Stable digest used only to bind a confirmation to its target set."""
    import hashlib
    body = json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _repair_plan_content_key(plan: dict) -> str:
    """Content identity for deciding whether re-preparing is a new revision."""
    mask = plan.get("mask") or {}
    return _canonical_json_hash({
        "manifest_ref": plan.get("manifest_ref"),
        "manifest_sha256": plan.get("manifest_sha256"),
        "targets": plan.get("targets") or {},
        "exclusions": plan.get("exclusions") or [],
        "mode": plan.get("mode"),
        "title": plan.get("title"),
        "strategy_policy": plan.get("strategy_policy"),
        "detection_method": plan.get("detection_method"),
        "mask_policy": plan.get("mask_policy"),
        "mask_revision": mask.get("revision"),
        "mask_path": mask.get("path"),
    })

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tool_result_refs (
    ref_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    execution_key TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    raw_bytes INTEGER NOT NULL,
    body BLOB,
    intent_id TEXT,
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS tool_result_refs_session ON tool_result_refs(session_id);

CREATE TABLE IF NOT EXISTS scene_library (
    source_path TEXT PRIMARY KEY,
    tags TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS scene_hidden (
    scene_dir  TEXT PRIMARY KEY,
    name       TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);

-- 平台级设置（服务端持久化，所有客户端机器共用一份）。
-- 值用 JSON 存：以后加开关/数字/字符串都不用再改表。
CREATE TABLE IF NOT EXISTS platform_settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id         TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    status     TEXT NOT NULL DEFAULT 'active',
    metadata   TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS messages (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role       TEXT NOT NULL,
    payload    TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_session
    ON messages(session_id, seq);
CREATE TABLE IF NOT EXISTS sr_tasks (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    fingerprint  TEXT NOT NULL,
    session_id   TEXT,
    job_id       INTEGER,
    status       TEXT NOT NULL,
    params       TEXT NOT NULL,
    config_xml   TEXT,
    batch_script TEXT,
    log_dir      TEXT,
    created_at   REAL NOT NULL,
    updated_at   REAL NOT NULL,
    started_at   REAL,
    finished_at  REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_sr_tasks_fingerprint
    ON sr_tasks(fingerprint);
CREATE TABLE IF NOT EXISTS sr_preparation_claims (
    fingerprint TEXT PRIMARY KEY,
    token TEXT NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS machines (
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'offline',
    metadata   TEXT NOT NULL DEFAULT '{}',
    last_seen  REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS plugins (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    version     TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    entrypoint  TEXT NOT NULL DEFAULT '',
    metadata    TEXT NOT NULL DEFAULT '{}',
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS machine_plugins (
    machine_id    TEXT NOT NULL,
    plugin_id     TEXT NOT NULL,
    desired_state TEXT NOT NULL DEFAULT 'disabled',
    actual_state  TEXT NOT NULL DEFAULT 'unknown',
    version       TEXT,
    last_error    TEXT,
    updated_at    REAL NOT NULL,
    PRIMARY KEY (machine_id, plugin_id)
);
CREATE TABLE IF NOT EXISTS plugin_operations (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    machine_id    TEXT NOT NULL,
    plugin_id     TEXT NOT NULL,
    action        TEXT NOT NULL,
    target_state  TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'PENDING',
    version       TEXT,
    request_id    TEXT,
    result        TEXT NOT NULL DEFAULT '{}',
    error         TEXT,
    created_at    REAL NOT NULL,
    updated_at    REAL NOT NULL,
    finished_at   REAL
);
CREATE INDEX IF NOT EXISTS idx_plugin_ops_machine_status
    ON plugin_operations(machine_id, status, created_at);
CREATE TABLE IF NOT EXISTS llm_usage (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id        TEXT NOT NULL,
    turn              INTEGER NOT NULL,
    call_index        INTEGER NOT NULL,
    prompt_tokens     INTEGER NOT NULL,
    completion_tokens INTEGER NOT NULL,
    total_tokens      INTEGER NOT NULL,
    source            TEXT NOT NULL DEFAULT 'provider',
    created_at        REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_llm_usage_session
    ON llm_usage(session_id, created_at, id);
CREATE TABLE IF NOT EXISTS agent_runs (
    run_id              TEXT PRIMARY KEY,
    session_id          TEXT NOT NULL,
    machine_id          TEXT,
    status              TEXT NOT NULL DEFAULT 'running',
    model               TEXT,
    prompt              TEXT,
    system_prompt_hash  TEXT,
    tool_manifest_hash  TEXT,
    answer              TEXT,
    error               TEXT,
    started_at          REAL NOT NULL,
    finished_at         REAL,
    metadata            TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_agent_runs_session
    ON agent_runs(session_id, started_at, run_id);
CREATE TABLE IF NOT EXISTS trajectory_events (
    seq               INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id          TEXT NOT NULL UNIQUE,
    run_id            TEXT NOT NULL,
    session_id        TEXT NOT NULL,
    turn              INTEGER,
    event_type        TEXT NOT NULL,
    parent_event_id   TEXT,
    tool_call_id      TEXT,
    tool_name         TEXT,
    status            TEXT,
    started_at        REAL,
    finished_at       REAL,
    duration_ms       INTEGER,
    payload           TEXT,
    created_at        REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trajectory_events_run
    ON trajectory_events(run_id, seq);
CREATE INDEX IF NOT EXISTS idx_trajectory_events_session
    ON trajectory_events(session_id, seq);
CREATE TABLE IF NOT EXISTS trajectory_feedback (
    feedback_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id    TEXT NOT NULL,
    run_id        TEXT NOT NULL,
    rating        TEXT NOT NULL CHECK (rating IN ('positive', 'negative')),
    reason        TEXT,
    created_at    REAL NOT NULL,
    UNIQUE(session_id, run_id)
);
CREATE INDEX IF NOT EXISTS idx_trajectory_feedback_session
    ON trajectory_feedback(session_id, created_at, feedback_id);
CREATE TABLE IF NOT EXISTS agent_goals (
    goal_id TEXT PRIMARY KEY,
    session_id TEXT,
    request_key TEXT UNIQUE,
    title TEXT NOT NULL,
    status TEXT NOT NULL,
    phase TEXT NOT NULL DEFAULT 'queued',
    checkpoint TEXT NOT NULL DEFAULT '{}',
    version INTEGER NOT NULL DEFAULT 0,
    lease_owner TEXT,
    lease_until REAL,
    next_wake_at REAL,
    max_rounds INTEGER NOT NULL DEFAULT 20,
    rounds_used INTEGER NOT NULL DEFAULT 0,
    max_model_calls INTEGER NOT NULL DEFAULT 100,
    model_calls_used INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    finished_at REAL,
    kind TEXT NOT NULL DEFAULT 'chat',
    monitor_done INTEGER NOT NULL DEFAULT 0,
    monitor_state TEXT,
    execution_owner TEXT NOT NULL DEFAULT 'worker'
);
CREATE INDEX IF NOT EXISTS idx_agent_goals_schedule
    ON agent_goals(status, next_wake_at, updated_at);
CREATE TABLE IF NOT EXISTS agent_goal_clarifications (
    clarification_id TEXT PRIMARY KEY,
    goal_id TEXT NOT NULL REFERENCES agent_goals(goal_id),
    run_id TEXT,
    request_key TEXT NOT NULL,
    question TEXT NOT NULL,
    options_json TEXT NOT NULL,
    allow_free_text INTEGER NOT NULL,
    recommended_option TEXT,
    status TEXT NOT NULL CHECK(status IN ('PENDING','ANSWERED','CANCELLED')),
    answer_json TEXT,
    answer_key TEXT,
    message_seq INTEGER,
    version INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    answered_at REAL,
    UNIQUE(goal_id, request_key)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_goal_pending_clarification
    ON agent_goal_clarifications(goal_id) WHERE status='PENDING';
CREATE TABLE IF NOT EXISTS agent_goal_steps (
    step_id TEXT PRIMARY KEY,
    goal_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING',
    tool_name TEXT,
    external_job_id INTEGER,
    verification TEXT NOT NULL DEFAULT '{}',
    error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    kind TEXT NOT NULL DEFAULT 'tool',
    item_id TEXT,
    checkpoint TEXT NOT NULL DEFAULT '{}',
    version INTEGER NOT NULL DEFAULT 0,
    resource_key TEXT,
    next_wake_at REAL,
    UNIQUE(goal_id, ordinal)
);
CREATE TABLE IF NOT EXISTS agent_tool_intents (
    intent_id TEXT PRIMARY KEY,
    goal_id TEXT NOT NULL,
    step_id TEXT,
    tool_name TEXT NOT NULL,
    args TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    side_effect_class TEXT NOT NULL,
    replay_policy TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'INTENDED',
    external_job_id INTEGER,
    result TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(goal_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS idx_agent_intents_reconcile
    ON agent_tool_intents(status, goal_id);
CREATE TABLE IF NOT EXISTS agent_goal_events (
    goal_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    run_id TEXT,
    step_id TEXT,
    payload TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    PRIMARY KEY(goal_id, seq)
);
CREATE TABLE IF NOT EXISTS batch_quality_reviews (
    review_id TEXT PRIMARY KEY, goal_id TEXT NOT NULL, item_id TEXT NOT NULL,
    job_id TEXT NOT NULL, binding TEXT NOT NULL, regions TEXT NOT NULL,
    scene_decision TEXT NOT NULL DEFAULT 'pending', version INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL, updated_at REAL NOT NULL,
    UNIQUE(goal_id,item_id,job_id,review_id)
);
CREATE INDEX IF NOT EXISTS idx_quality_goal ON batch_quality_reviews(goal_id,item_id);
CREATE TABLE IF NOT EXISTS batch_quality_events (
    review_id TEXT NOT NULL, request_key TEXT NOT NULL, payload TEXT NOT NULL,
    created_at REAL NOT NULL, PRIMARY KEY(review_id,request_key)
);

-- Repair plan / confirmation only.  Execution truth stays in agent_goals +
-- agent_goal_steps + sr_tasks; this table never carries task progress.
CREATE TABLE IF NOT EXISTS repair_plans (
    plan_id TEXT PRIMARY KEY,
    version INTEGER NOT NULL DEFAULT 1,
    session_id TEXT,
    scope TEXT NOT NULL,
    mode TEXT NOT NULL,
    strategy TEXT NOT NULL,
    detection_method TEXT NOT NULL,
    mask_policy TEXT NOT NULL,
    manifest_ref TEXT NOT NULL,
    manifest_sha256 TEXT NOT NULL,
    targets_json TEXT NOT NULL,
    plan_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'READY',
    created_by TEXT NOT NULL DEFAULT 'agent',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    confirmed_at REAL,
    confirmed_by TEXT,
    confirmation_json TEXT,
    confirmation_expires_at REAL,
    goal_id TEXT,
    workspace_version INTEGER,
    request_key TEXT NOT NULL UNIQUE,
    stale_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_repair_plans_session
    ON repair_plans(session_id, updated_at);

-- Cross-Goal / cross-entry execution lease for one physical PAN.  The primary
-- key makes the claim atomic: two plans can never both own the same source
-- image.  Released when the owning Item settles.
CREATE TABLE IF NOT EXISTS batch_resource_locks (
    resource_key TEXT PRIMARY KEY,
    goal_id      TEXT NOT NULL,
    item_id      TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'ACTIVE',
    created_at   REAL NOT NULL,
    updated_at   REAL NOT NULL,
    settled_at   REAL
);
"""

#: sr_tasks 里发布后新增的列。`CREATE TABLE IF NOT EXISTS` 对**已存在**的表一个字
#: 都不改，所以升级前建的库（生产上就有）只能靠 ALTER TABLE 补 —— 见 _ensure_columns。
#:
#: preview_state / preview_note（2026-09-20）：产物预览的服务端急生成状态。见
#: `list_preview_candidates` 那一段。补出来的列在老行里是 NULL，**这正是想要的**
#: —— NULL 的含义是「没生成过」，急生成循环只认这个值，所以升级当天的历史 COMPLETED
#: 行会被认领；挡它的是**年龄窗口**（`finished_at` 超出窗口就不生成），不是回填。
_SR_TASK_ADDED_COLUMNS = (("started_at", "REAL"), ("finished_at", "REAL"), ("failure_reason", "TEXT"),
                          ("preview_state", "TEXT"), ("preview_note", "TEXT"),
                          ("preview_lease_token", "TEXT"), ("preview_lease_until", "REAL"))

#: sessions 里发布后新增的列。pinned（2026-10-19）：会话侧栏置顶。
#: 老行补出来是 0（未置顶），列表顺序与升级前一致。
_SESSION_ADDED_COLUMNS = (("pinned", "INTEGER NOT NULL DEFAULT 0"),)

#: agent_goal_steps 的 Batch 增量。kind 的默认值让既有工具 Step 原样兼容；
#: 其余列在旧行里是 NULL/空对象，读取时按「不是批任务项」处理。
_STEP_ADDED_COLUMNS = (
    ("kind", "TEXT NOT NULL DEFAULT 'tool'"),
    ("item_id", "TEXT"),
    ("checkpoint", "TEXT NOT NULL DEFAULT '{}'"),
    ("version", "INTEGER NOT NULL DEFAULT 0"),
    ("resource_key", "TEXT"),
    ("next_wake_at", "REAL"),
    # 已预留（或占用）一个外部 SR 容量位。SUBMITTING / WAITING_SR 由状态本身
    # 计数；崩溃后无法确认的 BLOCKED 项必须继续占位，否则重启会把容量放大。
    ("capacity_reserved", "INTEGER NOT NULL DEFAULT 0"),
)


def _add_missing_columns(db: sqlite3.Connection, table: str, columns) -> bool:
    have = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
    added = False
    for name, decl in columns:
        if name not in have:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
            added = True
    return added


def _backfill_batch_goal_kinds(db: sqlite3.Connection) -> None:
    """Repair Goal kind for Batch rows written before the column existed.

    The first migration added every old row as ``chat``. Newly created rows are
    already correct, so only parse candidates whose checkpoint contains the
    frozen workflow string, then confirm the trusted ``checkpoint.workflow``
    value before promoting them. Running this on every open also repairs a DB
    that already went through the earlier chat-only migration.
    """
    rows = db.execute(
        "SELECT goal_id, checkpoint FROM agent_goals "
        "WHERE kind='chat' AND instr(checkpoint, ?) > 0",
        (BATCH_WORKFLOW,),
    ).fetchall()
    batch_ids = []
    for goal_id, raw in rows:
        try:
            checkpoint = json.loads(raw or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(checkpoint, dict) and checkpoint.get(
                "workflow") == BATCH_WORKFLOW:
            batch_ids.append((goal_id,))
    if batch_ids:
        db.executemany(
            "UPDATE agent_goals SET kind='batch' "
            "WHERE goal_id=? AND kind='chat'",
            batch_ids,
        )


def _ensure_columns(db: sqlite3.Connection) -> None:
    """Add post-release columns to an existing DB.

    幂等：先问 PRAGMA 有什么，缺哪列补哪列。补出来的列在老行里是 NULL，**不回填**
    —— 那些行的 created_at 语义已被「复用行」污染（同一行被重交过，created_at 还是
    第一次提交的时刻），回填等于把一个错数固化进历史。老行的耗时显示「—」。
    sessions.pinned 是新列，DEFAULT 0 让老会话保持未置顶。
    """
    db.execute("BEGIN IMMEDIATE")
    try:
        _add_missing_columns(db, "sr_tasks", _SR_TASK_ADDED_COLUMNS)
        db.execute("CREATE INDEX IF NOT EXISTS idx_sr_legacy_failure_reason ON sr_tasks(id) "
                   "WHERE UPPER(status) = 'FAILED' AND failure_reason IS NULL")
        _add_missing_columns(db, "sessions", _SESSION_ADDED_COLUMNS)
        _add_missing_columns(db, "agent_goals", (
            ("lease_token", "TEXT"),
            ("kind", "TEXT NOT NULL DEFAULT 'chat'"),
            # Monitor-only control state, kept out of the checkpoint so the
            # paused/cancelled query can filter before LIMIT (see
            # list_batch_monitor_goals). Old rows default to "not converged".
            ("monitor_done", "INTEGER NOT NULL DEFAULT 0"),
            ("monitor_state", "TEXT"),
            ("execution_owner", "TEXT NOT NULL DEFAULT 'worker'"),
        ))
        _backfill_batch_goal_kinds(db)
        _add_missing_columns(db, "agent_goal_steps", _STEP_ADDED_COLUMNS)
        # The resource-lock table was introduced in PR 3.5; an environment that
        # ran that build has the table without settled_at.
        _add_missing_columns(db, "batch_resource_locks",
                             (("settled_at", "REAL"),))
        # Created here, not in _SCHEMA: on an old DB executescript() would hit
        # the index before _ensure_columns() had added item_id.
        db.execute("CREATE INDEX IF NOT EXISTS idx_agent_goal_steps_item "
                   "ON agent_goal_steps(goal_id, item_id)")
        # Older workers retained execution locks throughout human review.
        db.execute("""
            UPDATE batch_resource_locks AS l SET status='SETTLED',
                settled_at=(SELECT s.updated_at FROM agent_goal_steps s
                            WHERE s.goal_id=l.goal_id AND s.item_id=l.item_id)
            WHERE l.status='ACTIVE' AND EXISTS (
                SELECT 1 FROM agent_goal_steps s
                WHERE s.goal_id=l.goal_id AND s.item_id=l.item_id
                  AND s.status='AWAITING_REVIEW' AND s.capacity_reserved=0
                  AND COALESCE(json_extract(s.checkpoint,'$.quality_closure.state'),'') != 'restore_blocked')
        """)
        # A previous producer may have parked a conflict alongside review-only
        # items. Wake live batches once for lease-fenced reconciliation.
        db.execute("""
            UPDATE agent_goals SET next_wake_at=?
            WHERE kind='batch' AND status='WAITING_EXTERNAL' AND next_wake_at IS NULL
              AND phase IN ('waiting_review','waiting_quality_review')
              AND EXISTS (SELECT 1 FROM agent_goal_steps s WHERE s.goal_id=agent_goals.goal_id
                AND s.kind='batch_item' AND s.status='BLOCKED' AND s.capacity_reserved=0
                AND json_extract(s.checkpoint,'$.blocker_code')='pan_resource_claim')
        """, (time.time(),))
        # Apply the parent check to existing databases without rebuilding their tables.
        for table in _SESSION_DATA_TABLES:
            db.execute(f"CREATE TRIGGER IF NOT EXISTS {table}_requires_session "
                       f"BEFORE INSERT ON {table} FOR EACH ROW "
                       "WHEN NOT EXISTS (SELECT 1 FROM sessions WHERE id=NEW.session_id) "
                       "BEGIN SELECT RAISE(ABORT, 'Session does not exist'); END")
        db.commit()
    except Exception:
        db.rollback()
        raise


def default_db_path() -> str:
    """DB path from SR_AGENT_DB, else sr_agent.db in the working directory."""
    return os.environ.get("SR_AGENT_DB", DEFAULT_DB)


def default_store() -> "Store":
    """A Store at the configured path. Cheap to call: the connection is lazy,
    so building one in a tool wrapper never touches disk until a write happens.
    """
    return Store()


class Store:
    """SQLite session / message / task store (lazy connection)."""

    SQLITE_BUSY_TIMEOUT_SEC = 10

    def __init__(self, path=None):
        self.path = str(path or default_db_path())
        self._local = threading.local()
        # Teardown can close live connections without keeping retired threads' handles alive.
        self._connections = WeakSet()
        self._connections_lock = threading.RLock()
        self._schema_ready = False
        self._generation = 0

    @property
    def _conn(self):
        if getattr(self._local, "generation", None) != self._generation:
            return None
        handle = getattr(self._local, "handle", None)
        return handle.connection if handle else None

    def _db(self, *, opening_timeout=None) -> sqlite3.Connection:
        if getattr(self._local, "transaction", None) is not None:
            return self._local.transaction
        if self._conn is None:
            with self._connections_lock:
                parent = os.path.dirname(os.path.abspath(self.path))
                os.makedirs(parent, exist_ok=True)
                # Keep transactions thread-local. Schema setup belongs to the
                # Store, not to each reader's first request. An in-memory DB
                # still needs its own schema for each independent connection.
                timeout = self.SQLITE_BUSY_TIMEOUT_SEC if opening_timeout is None else opening_timeout
                connection = sqlite3.connect(self.path, timeout=timeout,
                                             check_same_thread=False)
                try:
                    if not self._schema_ready or self.path == ":memory:":
                        connection.executescript(_SCHEMA)
                        _ensure_columns(connection)
                        from backend.services.model_resources import SCHEMA as model_schema
                        connection.executescript(model_schema)
                        from backend.services.evidence_store import SCHEMA as evidence_schema
                        from backend.services.evidence_store import migrate as migrate_evidence
                        connection.executescript(evidence_schema)
                        migrate_evidence(connection)
                        self._schema_ready = True
                    if opening_timeout is not None:
                        connection.execute(f"PRAGMA busy_timeout={self.SQLITE_BUSY_TIMEOUT_SEC * 1000}")
                except BaseException:
                    connection.close()
                    raise
                handle = _ThreadConnection(connection)
                self._local.handle = handle
                self._local.generation = self._generation
                self._connections.add(handle)
        return self._conn

    @contextmanager
    def read_snapshot(self):
        db = self._db()
        if db.in_transaction:
            yield db
            return
        db.execute("BEGIN")
        with db:
            yield db

    @contextmanager
    def worker_transaction(self):
        """Fence the complete write, including nested legacy commit calls."""
        if getattr(self._local, "transaction", None) is not None:
            yield self._db()
            return
        lease = current_lease.get()
        with lease.lock if lease else nullcontext():
            db = self._db()
            db.execute("BEGIN IMMEDIATE")
            self._local.transaction = _Transaction(db)
            original_version = lease.version if lease else None
            try:
                deadline = None
                if lease is not None:
                    deadline = lease.check(self)["lease_until"]
                yield self._local.transaction
                # A long transaction can outlive the lease even while SQLite
                # prevents takeover. Releasing our token inside this transaction
                # is intentional, so check its admitted deadline at commit.
                if lease is not None and (lease.stopped.is_set() or time.time() >= deadline):
                    raise LeaseLost("goal lease expired before transaction commit")
                db.commit()
            except BaseException:
                db.rollback()
                if lease is not None:
                    lease.version = original_version
                raise
            finally:
                self._local.transaction = None

    def close_thread(self) -> None:
        """Release only this thread; a Goal round must not close HTTP handles."""
        with self._connections_lock:
            handle = getattr(self._local, "handle", None)
            if handle is not None:
                handle.close()
                self._connections.discard(handle)
                del self._local.handle

    def close(self) -> None:
        """Application/test teardown closes all per-thread connections."""
        with self._connections_lock:
            self._generation += 1
            self._schema_ready = False
            for handle in list(self._connections):
                handle.close()
            self._connections.clear()
        self.close_thread()

    # ---- sessions ---------------------------------------------------------

    def archive_tool_result(self, session_id, execution_key, tool_name, result, budget):
        """Bounded archive; durable results reference the existing intent receipt."""
        import hashlib
        import zlib
        from backend.services.tool_result_formatter import encode
        raw = encode(result).encode("utf-8")
        digest = hashlib.sha256(raw).hexdigest()
        ref_id = hashlib.sha256((session_id + execution_key + digest).encode()).hexdigest()[:32]
        with self.worker_transaction() as db:
            db.execute("DELETE FROM tool_result_refs WHERE expires_at < ? AND session_id NOT IN "
                       "(SELECT session_id FROM agent_goals WHERE session_id IS NOT NULL "
                       "AND status NOT IN ('COMPLETED','FAILED','CANCELLED','BLOCKED'))", (time.time(),))
            if db.execute("SELECT 1 FROM tool_result_refs WHERE ref_id=? AND session_id=?", (ref_id,session_id)).fetchone():
                return {"available": True, "id": ref_id}
            receipt = db.execute("SELECT i.intent_id, i.result FROM agent_tool_intents i "
                                 "JOIN agent_goals g ON g.goal_id=i.goal_id "
                                 "WHERE g.session_id=? AND i.idempotency_key=? AND i.external_job_id IS NULL "
                                 "AND i.status IN ('SUCCEEDED','FAILED')", (session_id, execution_key)).fetchone()
            intent_id = receipt[0] if receipt and receipt[1] and json.loads(receipt[1]) == result else None
            if not intent_id:
                used = db.execute("SELECT COALESCE(SUM(raw_bytes),0) FROM tool_result_refs WHERE body IS NOT NULL").fetchone()[0]
                if len(raw) > budget.archive_bytes or used + len(raw) > budget.archive_total_bytes:
                    return {"available": False, "reason": "archive_size_limit"}
            db.execute("INSERT INTO tool_result_refs VALUES (?,?,?,?,?,?,?,?,?)",
                       (ref_id, session_id, execution_key, tool_name, digest, len(raw),
                        None if intent_id else zlib.compress(raw), intent_id,
                        time.time() + budget.retention_days * 86400))
        return {"available": True, "id": ref_id}

    def read_tool_result(self, session_id, ref_id):
        import hashlib
        import zlib
        from backend.services.tool_result_formatter import encode
        db = self._db()
        row = db.execute("SELECT body,intent_id,sha256,expires_at FROM tool_result_refs "
                         "WHERE ref_id=? AND session_id=?", (ref_id,session_id)).fetchone()
        if not row:
            return None
        pinned = db.execute("SELECT 1 FROM agent_goals WHERE session_id=? "
                            "AND status NOT IN ('COMPLETED','FAILED','CANCELLED','BLOCKED')", (session_id,)).fetchone()
        if row[3] < time.time() and not pinned:
            return None
        if row[1]:
            receipt = db.execute("SELECT result FROM agent_tool_intents WHERE intent_id=?", (row[1],)).fetchone()
            if not receipt or not receipt[0]:
                return None
            value = json.loads(receipt[0])
            raw = encode(value).encode("utf-8")
        else:
            raw = zlib.decompress(row[0])
            value = json.loads(raw)
        return value if hashlib.sha256(raw).hexdigest() == row[2] else None

    def add_library_entries(self, entries: list[dict]) -> None:
        """Atomically merge batch tags; canonical source paths prevent duplicates."""
        with self.worker_transaction() as db:
            for entry in entries:
                old = db.execute("SELECT tags FROM scene_library WHERE source_path = ?",
                                 (entry["source_path"],)).fetchone()
                tags = json.loads(old[0]) if old else {}
                for category, values in entry["tags"].items():
                    tags[category] = list(dict.fromkeys(tags.get(category, []) + values))
                db.execute("INSERT INTO scene_library VALUES (?, ?, ?) "
                           "ON CONFLICT(source_path) DO UPDATE SET tags=excluded.tags, updated_at=excluded.updated_at",
                           (entry["source_path"], json.dumps(tags, ensure_ascii=False), time.time()))

    def list_library_entries(self) -> list[dict]:
        return [{"source_path": r[0], "tags": json.loads(r[1])} for r in
                self._db().execute("SELECT source_path, tags FROM scene_library ORDER BY updated_at DESC").fetchall()]

    # ---- 场景隐藏（服务端持久化；场景库「清除/隐藏」与 Agent 检索共用） ----
    # 键是**场景目录**（scene_search.dir_key 规范后的 POSIX 串），不是文件 id：
    # 同一景的 `<目录名>.tif` 与 `PAN.tif` 是两行，隐藏必须一次生效。这里不认路径、
    # 不碰盘 —— 调用方负责先用 paths.scene_id_to_abs 过白名单。

    def hide_scenes(self, entries: list[dict]) -> int:
        """把一批场景目录标记为隐藏（已存在则刷新时间与名字）。返回去重后的目录数。"""
        now = time.time()
        keys = {(e["scene_dir"], e.get("name") or "") for e in entries if e.get("scene_dir")}
        if not keys:
            return 0
        with self.worker_transaction() as db:
            for scene_dir, name in keys:
                db.execute(
                    "INSERT INTO scene_hidden VALUES (?, ?, ?) "
                    "ON CONFLICT(scene_dir) DO UPDATE SET name=excluded.name, "
                    "created_at=excluded.created_at",
                    (scene_dir, name, now))
        return len(keys)

    def list_hidden_scenes(self) -> list[dict]:
        return [{"scene_dir": r[0], "name": r[1], "created_at": r[2]} for r in
                self._db().execute(
                    "SELECT scene_dir, name, created_at FROM scene_hidden "
                    "ORDER BY created_at DESC").fetchall()]

    def restore_hidden_scenes(self, scene_dirs=None) -> int:
        """恢复隐藏；`scene_dirs` 为空/None = 全部恢复。返回删掉的键数。"""
        with self.worker_transaction() as db:
            if scene_dirs:
                keys = [d for d in dict.fromkeys(scene_dirs) if d]
                if not keys:
                    return 0
                marks = ",".join("?" * len(keys))
                cur = db.execute(
                    f"DELETE FROM scene_hidden WHERE scene_dir IN ({marks})", keys)
            else:
                cur = db.execute("DELETE FROM scene_hidden")
            return cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0

    # ---- 平台级设置 ----
    # 与「本机偏好」相对：这些值由服务端 SQLite 存一份，所有连到同一后端的
    # 客户端机器读到同一个值（设置面板里的真分辨率长边上限就是第一项）。
    def list_platform_settings(self) -> dict:
        out = {}
        for key, value in self._db().execute(
                "SELECT key, value FROM platform_settings").fetchall():
            try:
                out[key] = json.loads(value)
            except (TypeError, ValueError):
                continue  # 手工改坏的行按「没设过」处理，回落到默认值
        return out

    def save_platform_settings(self, values: dict) -> dict:
        """写入若干键（只更新传入的键，不删除其它键），返回全部设置。"""
        now = time.time()
        with self.worker_transaction() as db:
            for key, value in values.items():
                db.execute(
                    "INSERT INTO platform_settings(key, value, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                    "updated_at=excluded.updated_at",
                    (key, json.dumps(value, ensure_ascii=False), now))
        return self.list_platform_settings()

    def create_session(self, metadata: Optional[dict] = None) -> str:
        """Insert a session row and return its id."""
        sid = uuid.uuid4().hex
        now = time.time()
        db = self._db()
        db.execute(
            "INSERT INTO sessions (id, created_at, updated_at, status, metadata) "
            "VALUES (?, ?, ?, 'active', ?)",
            (sid, now, now, json.dumps(metadata or {}, ensure_ascii=False)))
        db.commit()
        return sid

    def ensure_session(self, session_id: str) -> None:
        """Create a caller-owned session ID for standalone Agent runs."""
        now = time.time()
        with self.worker_transaction() as db:
            db.execute("INSERT INTO sessions(id,created_at,updated_at,status,metadata) "
                       "VALUES (?,?,?,'active','{}') ON CONFLICT(id) DO NOTHING",
                       (session_id, now, now))

    def get_session(self, session_id: str) -> Optional[dict]:
        row = self._db().execute(
            "SELECT id, created_at, updated_at, status, metadata, pinned "
            "FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if row is None:
            return None
        return {"session_id": row[0], "created_at": row[1],
                "updated_at": row[2], "status": row[3],
                "metadata": json.loads(row[4] or "{}"),
                "pinned": bool(row[5])}

    def list_sessions(self, limit: int = 100) -> list[dict]:
        """会话列表：置顶在前，其余按最近活动倒序。"""
        rows = self._db().execute(
            "SELECT id, created_at, updated_at, status, pinned, metadata FROM sessions "
            "ORDER BY pinned DESC, updated_at DESC LIMIT ?", (limit,)).fetchall()
        return [{"session_id": r[0], "created_at": r[1],
                 "updated_at": r[2], "status": r[3],
                 "pinned": bool(r[4]), "metadata": json.loads(r[5] or "{}")} for r in rows]

    def set_session_status(self, session_id: str, status: str) -> None:
        db = self._db()
        db.execute(
            "UPDATE sessions SET status = ?, updated_at = ? WHERE id = ?",
            (status, time.time(), session_id))
        db.commit()

    def set_session_pinned(self, session_id: str, pinned: bool) -> Optional[dict]:
        """置顶/取消置顶；会话不存在返回 None。不动 updated_at（活动时间）。"""
        db = self._db()
        cur = db.execute("UPDATE sessions SET pinned = ? WHERE id = ?",
                         (1 if pinned else 0, session_id))
        db.commit()
        return self.get_session(session_id) if cur.rowcount else None

    def delete_session(self, session_id: str) -> bool:
        """删除会话及其对话/轨迹数据；返回是否确实删到一行。

        队列任务（sr_tasks）是外部副作用的操作记录，不随会话删除；它们的
        session_id 只作溯源线索，指向已删会话时保持原值。
        """
        with self.worker_transaction() as db:
            cur = db.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
            if cur.rowcount == 0:
                return False
            for table in _SESSION_DATA_TABLES:
                db.execute(f"DELETE FROM {table} WHERE session_id = ?", (session_id,))
        return True

    def rename_session(self, sid, title):
        db = self._db()
        cur = db.execute("""UPDATE sessions SET metadata=json_remove(json_set(metadata,
            '$.title', ?, '$.title_source', 'manual', '$.title_status', 'ready'),
            '$.title_claim', '$.title_claim_until') WHERE id=?""", (title, sid))
        db.commit()
        return self.get_session(sid) if cur.rowcount else None

    def claim_session_title(self, sid, ttl=60):
        token = uuid.uuid4().hex
        db = self._db()
        cur = db.execute("""UPDATE sessions SET metadata=json_set(metadata,
            '$.title_status','processing','$.title_claim',?,'$.title_claim_until',?)
            WHERE id=? AND json_extract(metadata,'$.title_source')='fallback'
            AND (json_extract(metadata,'$.title_status')='pending' OR
              (json_extract(metadata,'$.title_status')='processing' AND
               coalesce(json_extract(metadata,'$.title_claim_until'),0)<?))""",
            (token, time.time()+ttl, sid, time.time()))
        db.commit()
        return token if cur.rowcount else None

    def finish_session_title(self, sid, token, title, failed=False):
        db = self._db()
        cur = db.execute("""UPDATE sessions SET metadata=json_remove(json_set(metadata,
            '$.title',?,'$.title_source',?,'$.title_status',?),
            '$.title_claim','$.title_claim_until') WHERE id=?
            AND json_extract(metadata,'$.title_source')='fallback'
            AND json_extract(metadata,'$.title_status')='processing'
            AND json_extract(metadata,'$.title_claim')=?
            AND json_extract(metadata,'$.title_claim_until')>?""",
            (title, 'fallback' if failed else 'auto', 'failed' if failed else 'ready',
             sid, token, time.time()))
        db.commit()
        return bool(cur.rowcount)

    def pending_session_titles(self, limit=20):
        rows = self._db().execute("""SELECT id FROM sessions
            WHERE json_extract(metadata,'$.title_status')='pending' OR
            (json_extract(metadata,'$.title_status')='processing' AND
             coalesce(json_extract(metadata,'$.title_claim_until'),0)<?)
            ORDER BY created_at LIMIT ?""", (time.time(), limit)).fetchall()
        return [r[0] for r in rows]

    def first_user_content(self, sid):
        row = self._db().execute("SELECT payload FROM messages WHERE session_id=? AND role='user' ORDER BY seq LIMIT 1", (sid,)).fetchone()
        return json.loads(row[0]).get('content') if row else None

    # ---- messages (append-only wire-format log) --------------------------

    def append_message(self, session_id: str, message: dict) -> int:
        """Persist one wire-format message; durable on return."""
        now = time.time()
        role = message.get("role", "")
        payload = json.dumps(message, ensure_ascii=False)
        if role == "user":
            from backend.services.session_titles import fallback_title
            title = fallback_title(message.get("content"))
        with self.worker_transaction() as db:
            cur = db.execute(
                "INSERT INTO messages (session_id, role, payload, created_at) "
                "VALUES (?, ?, ?, ?)", (session_id, role, payload, now))
            db.execute("UPDATE sessions SET updated_at = ? WHERE id = ?", (now, session_id))
            if role == "user":
                db.execute("""UPDATE sessions SET metadata=json_set(metadata,
                    '$.title', ?, '$.title_source', 'fallback', '$.title_status', 'pending')
                    WHERE id=? AND json_extract(metadata,'$.title') IS NULL
                    AND (SELECT count(*) FROM messages WHERE session_id=? AND role='user')=1""",
                    (title, session_id, session_id))
        return cur.lastrowid

    def get_messages(self, session_id: str) -> list[dict]:
        """All wire-format messages for a session, in append order."""
        rows = self._db().execute(
            "SELECT payload FROM messages WHERE session_id = ? ORDER BY seq",
            (session_id,)).fetchall()
        return [json.loads(r[0]) for r in rows]

    # ---- LLM token usage -------------------------------------------------

    def append_llm_usage(self, session_id: str, *, turn: int,
                         call_index: int, prompt_tokens: int,
                         completion_tokens: int, total_tokens: int,
                         source: str = "provider") -> dict:
        now = time.time()
        with self.worker_transaction() as db:
            cur = db.execute(
                "INSERT INTO llm_usage (session_id, turn, call_index, prompt_tokens, "
                "completion_tokens, total_tokens, source, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (session_id, int(turn), int(call_index), int(prompt_tokens),
                 int(completion_tokens), int(total_tokens), str(source), now),
            )
        return {"usage_id": int(cur.lastrowid), "session_id": session_id,
                "turn": int(turn), "call_index": int(call_index),
                "prompt_tokens": int(prompt_tokens),
                "completion_tokens": int(completion_tokens),
                "total_tokens": int(total_tokens), "source": str(source),
                "created_at": now}

    def list_llm_usage(self, session_id: str) -> list[dict]:
        rows = self._db().execute(
            "SELECT id, session_id, turn, call_index, prompt_tokens, "
            "completion_tokens, total_tokens, source, created_at "
            "FROM llm_usage WHERE session_id = ? ORDER BY created_at, id",
            (session_id,)).fetchall()
        return [{"usage_id": r[0], "session_id": r[1], "turn": r[2],
                 "call_index": r[3], "prompt_tokens": r[4],
                 "completion_tokens": r[5], "total_tokens": r[6],
                 "source": r[7], "created_at": r[8]} for r in rows]

    def summarize_llm_usage(self, session_id: str) -> dict:
        events = self.list_llm_usage(session_id)
        prompt = sum(e["prompt_tokens"] for e in events)
        completion = sum(e["completion_tokens"] for e in events)
        total = sum(e["total_tokens"] for e in events)
        # Unknown observations already live in the durable trajectory; aggregate
        # them without a second ledger or a paginated event-list limit.
        unknown = 0
        rows = self._db().execute(
            "SELECT payload FROM trajectory_events WHERE session_id = ? "
            "AND event_type = 'usage' AND status = 'unknown'", (session_id,))
        for row in rows:
            payload = json.loads(row[0] or "{}")
            value = payload.get("value", payload)
            unknown += int(value.get("unknown_calls", 1))
        return {"prompt_tokens": prompt, "completion_tokens": completion,
                "total_tokens": total, "calls": len(events),
                "unknown_calls": unknown, "usage_complete": unknown == 0,
                "source": (events[-1]["source"] if events else "unavailable"),
                "events": events}

    # ---- Agent trajectory -----------------------------------------------

    def create_agent_run(self, session_id: str, *, machine_id: Optional[str] = None,
                         model: Optional[str] = None, prompt: Optional[str] = None,
                         system_prompt_hash: Optional[str] = None,
                         tool_manifest_hash: Optional[str] = None,
                         metadata: Optional[dict] = None, run_id: Optional[str] = None) -> str:
        run_id = run_id or uuid.uuid4().hex
        now = time.time()
        with self.worker_transaction() as db:
            db.execute(
                "INSERT INTO agent_runs (run_id, session_id, machine_id, status, model, "
                "prompt, system_prompt_hash, tool_manifest_hash, started_at, metadata) "
                "VALUES (?, ?, ?, 'running', ?, ?, ?, ?, ?, ?)",
                (run_id, session_id, machine_id, model, prompt,
                 system_prompt_hash, tool_manifest_hash, now,
                 json.dumps(metadata or {}, ensure_ascii=False)),
            )
        return run_id

    def interrupt_open_agent_runs(self, session_id: str) -> list[str]:
        """Close runs left RUNNING by a crashed process as interrupted."""
        db = self._db()
        rows = db.execute(
            "SELECT run_id FROM agent_runs WHERE session_id = ? AND status = 'running'",
            (session_id,),
        ).fetchall()
        if not rows:
            return []
        now = time.time()
        message = "run interrupted before completion; outcome may be incomplete"
        ids = [row[0] for row in rows]
        db.executemany(
            "UPDATE agent_runs SET status = 'interrupted', error = ?, finished_at = ? "
            "WHERE run_id = ?",
            [(message, now, run_id) for run_id in ids],
        )
        db.commit()
        for run_id in ids:
            self.append_trajectory_event(
                run_id=run_id, session_id=session_id,
                event_id=uuid.uuid4().hex, event_type="run_end",
                status="interrupted", payload={"error": message},
                finished_at=now,
            )
        return ids

    def finish_agent_run(self, run_id: str, *, status: str,
                         answer: Optional[str] = None, error: Optional[str] = None,
                         finished_at: Optional[float] = None) -> Optional[dict]:
        finished = float(finished_at or time.time())
        db = self._db()
        db.execute(
            "UPDATE agent_runs SET status = ?, answer = ?, error = ?, finished_at = ? "
            "WHERE run_id = ?",
            (str(status), answer, error, finished, run_id),
        )
        db.commit()
        return self.get_agent_run(run_id)

    def get_agent_run(self, run_id: str) -> Optional[dict]:
        row = self._db().execute(
            "SELECT run_id, session_id, machine_id, status, model, prompt, "
            "system_prompt_hash, tool_manifest_hash, answer, error, started_at, "
            "finished_at, metadata FROM agent_runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        if row is None:
            return None
        return {"run_id": row[0], "session_id": row[1], "machine_id": row[2],
                "status": row[3], "model": row[4], "prompt": row[5],
                "system_prompt_hash": row[6], "tool_manifest_hash": row[7],
                "answer": row[8], "error": row[9], "started_at": row[10],
                "finished_at": row[11], "metadata": json.loads(row[12] or "{}")}

    def list_agent_runs(self, session_id: str, *, limit: int = 50,
                        offset: int = 0) -> list[dict]:
        rows = self._db().execute(
            "SELECT run_id FROM agent_runs WHERE session_id = ? "
            "ORDER BY started_at, run_id LIMIT ? OFFSET ?",
            (session_id, int(limit), int(offset)),
        ).fetchall()
        return [self.get_agent_run(row[0]) for row in rows]

    def append_trajectory_event(self, *, run_id: str, session_id: str,
                                event_id: str, event_type: str,
                                turn: Optional[int] = None,
                                parent_event_id: Optional[str] = None,
                                tool_call_id: Optional[str] = None,
                                tool_name: Optional[str] = None,
                                status: Optional[str] = None,
                                payload: Optional[dict] = None,
                                started_at: Optional[float] = None,
                                finished_at: Optional[float] = None,
                                duration_ms: Optional[int] = None) -> dict:
        now = time.time()
        payload_json = json.dumps(payload, ensure_ascii=False) if payload is not None else None
        with self.worker_transaction() as db:
            cur = db.execute(
                "INSERT INTO trajectory_events (event_id, run_id, session_id, turn, "
                "event_type, parent_event_id, tool_call_id, tool_name, status, "
                "started_at, finished_at, duration_ms, payload, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (event_id, run_id, session_id, turn, event_type, parent_event_id,
                 tool_call_id, tool_name, status, started_at, finished_at, duration_ms, payload_json, now),
            )
        return {"seq": int(cur.lastrowid), "event_id": event_id, "run_id": run_id,
                "session_id": session_id, "turn": turn, "event_type": event_type,
                "parent_event_id": parent_event_id, "tool_call_id": tool_call_id,
                "tool_name": tool_name, "status": status,
                "started_at": started_at, "finished_at": finished_at,
                "duration_ms": duration_ms, "payload": payload, "created_at": now}

    def tool_durations(self, session_id: str) -> dict:
        rows = self._db().execute(
            "SELECT tool_call_id, tool_name, duration_ms FROM trajectory_events "
            "WHERE session_id = ? AND event_type = 'tool_execution_end' "
            "AND tool_call_id IS NOT NULL ORDER BY seq", (session_id,))
        durations = {}
        for call_id, name, ms in rows:
            durations.setdefault((call_id, name), []).append(ms)
        return durations

    def list_trajectory_events(self, session_id: str, *, run_id: Optional[str] = None,
                               limit: int = 500, offset: int = 0) -> list[dict]:
        where = "session_id = ?"
        params: list = [session_id]
        if run_id is not None:
            where += " AND run_id = ?"
            params.append(run_id)
        params.extend([int(limit), int(offset)])
        rows = self._db().execute(
            "SELECT seq, event_id, run_id, session_id, turn, event_type, "
            "parent_event_id, tool_call_id, tool_name, status, started_at, "
            "finished_at, duration_ms, payload, created_at "
            f"FROM trajectory_events WHERE {where} ORDER BY seq LIMIT ? OFFSET ?",
            tuple(params),
        ).fetchall()
        out = []
        for row in rows:
            out.append({"seq": row[0], "event_id": row[1], "run_id": row[2],
                        "session_id": row[3], "turn": row[4], "event_type": row[5],
                        "parent_event_id": row[6], "tool_call_id": row[7],
                        "tool_name": row[8], "status": row[9],
                        "started_at": row[10], "finished_at": row[11],
                        "duration_ms": row[12],
                        "payload": json.loads(row[13]) if row[13] else None,
                        "created_at": row[14]})
        return out

    def add_trajectory_feedback(self, session_id: str, run_id: str, *,
                                rating: str, reason: Optional[str] = None) -> dict:
        if rating not in {"positive", "negative"}:
            raise ValueError("rating must be positive or negative")
        now = time.time()
        try:
            with self.worker_transaction() as db:
                run = self.get_agent_run(run_id)
                if run is None:
                    raise ValueError("run not found")
                if run["session_id"] != session_id:
                    raise ValueError("run does not belong to session")
                cur = db.execute(
                    "INSERT INTO trajectory_feedback "
                    "(session_id, run_id, rating, reason, created_at) VALUES (?, ?, ?, ?, ?)",
                    (session_id, run_id, rating, reason, now),
                )
        except sqlite3.IntegrityError as exc:
            raise ValueError("feedback already submitted for this run") from exc
        return {"feedback_id": int(cur.lastrowid), "session_id": session_id,
                "run_id": run_id, "rating": rating, "reason": reason,
                "created_at": now}

    def list_trajectory_feedback(self, session_id: str) -> list[dict]:
        rows = self._db().execute(
            "SELECT feedback_id, session_id, run_id, rating, reason, created_at "
            "FROM trajectory_feedback WHERE session_id = ? "
            "ORDER BY created_at, feedback_id", (session_id,)
        ).fetchall()
        return [{"feedback_id": r[0], "session_id": r[1], "run_id": r[2],
                 "rating": r[3], "reason": r[4], "created_at": r[5]}
                for r in rows]

    # ---- machines / plugins ---------------------------------------------

    def upsert_machine(self, machine_id: str, *, name: Optional[str] = None,
                       status: str = "online", metadata: Optional[dict] = None,
                       touch: bool = True) -> dict:
        """Create or update a machine registration."""
        machine_id = str(machine_id).strip()
        if not machine_id:
            raise ValueError("machine_id is required")
        now = time.time()
        db = self._db()
        old = db.execute("SELECT name, metadata FROM machines WHERE id = ?",
                         (machine_id,)).fetchone()
        machine_name = str(name or (old[0] if old else machine_id))
        meta = metadata if metadata is not None else (
            json.loads(old[1]) if old else {})
        last_seen = now if touch else None
        db.execute(
            "INSERT INTO machines (id, name, status, metadata, last_seen, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET name=excluded.name, status=excluded.status, "
            "metadata=excluded.metadata, last_seen=COALESCE(excluded.last_seen, machines.last_seen), "
            "updated_at=excluded.updated_at",
            (machine_id, machine_name, status, json.dumps(meta, ensure_ascii=False),
             last_seen, now, now),
        )
        db.commit()
        return self.get_machine(machine_id)  # type: ignore[return-value]

    def get_machine(self, machine_id: str) -> Optional[dict]:
        row = self._db().execute(
            "SELECT id, name, status, metadata, last_seen, created_at, updated_at "
            "FROM machines WHERE id = ?", (machine_id,)).fetchone()
        if row is None:
            return None
        return {"machine_id": row[0], "name": row[1], "status": row[2],
                "metadata": json.loads(row[3] or "{}"), "last_seen": row[4],
                "created_at": row[5], "updated_at": row[6]}

    def list_machines(self) -> list[dict]:
        rows = self._db().execute(
            "SELECT id, name, status, metadata, last_seen, created_at, updated_at "
            "FROM machines ORDER BY name, id").fetchall()
        return [{"machine_id": r[0], "name": r[1], "status": r[2],
                 "metadata": json.loads(r[3] or "{}"), "last_seen": r[4],
                 "created_at": r[5], "updated_at": r[6]} for r in rows]

    def upsert_plugin(self, plugin_id: str, *, name: str, version: str,
                      description: str = "", entrypoint: str = "",
                      metadata: Optional[dict] = None) -> dict:
        now = time.time()
        db = self._db()
        db.execute(
            "INSERT INTO plugins (id, name, version, description, entrypoint, metadata, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET name=excluded.name, version=excluded.version, "
            "description=excluded.description, entrypoint=excluded.entrypoint, "
            "metadata=excluded.metadata, updated_at=excluded.updated_at",
            (plugin_id, name, version, description, entrypoint,
             json.dumps(metadata or {}, ensure_ascii=False), now, now),
        )
        db.commit()
        return self.get_plugin(plugin_id)  # type: ignore[return-value]

    def get_plugin(self, plugin_id: str) -> Optional[dict]:
        row = self._db().execute(
            "SELECT id, name, version, description, entrypoint, metadata, created_at, updated_at "
            "FROM plugins WHERE id = ?", (plugin_id,)).fetchone()
        if row is None:
            return None
        return {"plugin_id": row[0], "name": row[1], "version": row[2],
                "description": row[3], "entrypoint": row[4],
                "metadata": json.loads(row[5] or "{}"),
                "created_at": row[6], "updated_at": row[7]}

    def list_plugins(self) -> list[dict]:
        rows = self._db().execute(
            "SELECT id, name, version, description, entrypoint, metadata, created_at, updated_at "
            "FROM plugins ORDER BY name, id").fetchall()
        return [{"plugin_id": r[0], "name": r[1], "version": r[2],
                 "description": r[3], "entrypoint": r[4],
                 "metadata": json.loads(r[5] or "{}"),
                 "created_at": r[6], "updated_at": r[7]} for r in rows]

    def set_machine_plugin(self, machine_id: str, plugin_id: str, *,
                           desired_state: str, actual_state: Optional[str] = None,
                           version: Optional[str] = None,
                           last_error: Optional[str] = None) -> dict:
        if desired_state not in {"enabled", "disabled", "uninstalled"}:
            raise ValueError("invalid desired plugin state")
        now = time.time()
        db = self._db()
        if actual_state is None:
            db.execute(
                "INSERT INTO machine_plugins (machine_id, plugin_id, desired_state, actual_state, version, last_error, updated_at) "
                "VALUES (?, ?, ?, 'unknown', ?, ?, ?) "
                "ON CONFLICT(machine_id, plugin_id) DO UPDATE SET desired_state=excluded.desired_state, "
                "version=COALESCE(excluded.version, machine_plugins.version), "
                "last_error=excluded.last_error, updated_at=excluded.updated_at",
                (machine_id, plugin_id, desired_state, version, last_error, now),
            )
            db.commit()
            return self.get_machine_plugin(machine_id, plugin_id)  # type: ignore[return-value]
        db.execute(
            "INSERT INTO machine_plugins (machine_id, plugin_id, desired_state, actual_state, version, last_error, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(machine_id, plugin_id) DO UPDATE SET desired_state=excluded.desired_state, "
            "actual_state=excluded.actual_state, "
            "version=COALESCE(excluded.version, machine_plugins.version), "
            "last_error=excluded.last_error, updated_at=excluded.updated_at",
            (machine_id, plugin_id, desired_state, actual_state,
             version, last_error, now),
        )
        db.commit()
        return self.get_machine_plugin(machine_id, plugin_id)  # type: ignore[return-value]

    def get_machine_plugin(self, machine_id: str, plugin_id: str) -> Optional[dict]:
        row = self._db().execute(
            "SELECT machine_id, plugin_id, desired_state, actual_state, version, last_error, updated_at "
            "FROM machine_plugins WHERE machine_id = ? AND plugin_id = ?",
            (machine_id, plugin_id)).fetchone()
        if row is None:
            return None
        return {"machine_id": row[0], "plugin_id": row[1],
                "desired_state": row[2], "actual_state": row[3],
                "version": row[4], "last_error": row[5], "updated_at": row[6]}

    def list_machine_plugins(self, machine_id: Optional[str] = None) -> list[dict]:
        where = " WHERE machine_id = ?" if machine_id else ""
        args = (machine_id,) if machine_id else ()
        rows = self._db().execute(
            "SELECT machine_id, plugin_id, desired_state, actual_state, version, last_error, updated_at "
            f"FROM machine_plugins{where} ORDER BY machine_id, plugin_id", args).fetchall()
        return [{"machine_id": r[0], "plugin_id": r[1],
                 "desired_state": r[2], "actual_state": r[3],
                 "version": r[4], "last_error": r[5], "updated_at": r[6]}
                for r in rows]

    def create_plugin_operation(self, machine_id: str, plugin_id: str, *,
                                action: str, target_state: str,
                                version: Optional[str] = None,
                                request_id: Optional[str] = None) -> dict:
        now = time.time()
        cur = self._db().execute(
            "INSERT INTO plugin_operations (machine_id, plugin_id, action, target_state, status, version, request_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'PENDING', ?, ?, ?, ?)",
            (machine_id, plugin_id, action, target_state, version, request_id, now, now))
        self._db().commit()
        return self.get_plugin_operation(int(cur.lastrowid))  # type: ignore[return-value]

    def get_plugin_operation(self, operation_id: int) -> Optional[dict]:
        row = self._db().execute(
            "SELECT id, machine_id, plugin_id, action, target_state, status, version, request_id, result, error, created_at, updated_at, finished_at "
            "FROM plugin_operations WHERE id = ?", (operation_id,)).fetchone()
        if row is None:
            return None
        return {"operation_id": row[0], "machine_id": row[1], "plugin_id": row[2],
                "action": row[3], "target_state": row[4], "status": row[5],
                "version": row[6], "request_id": row[7],
                "result": json.loads(row[8] or "{}"), "error": row[9],
                "created_at": row[10], "updated_at": row[11],
                "finished_at": row[12]}

    def list_plugin_operations(self, *, machine_id: Optional[str] = None,
                               status: Optional[str] = None,
                               limit: int = 100) -> list[dict]:
        clauses, args = [], []
        if machine_id:
            clauses.append("machine_id = ?"); args.append(machine_id)
        if status:
            clauses.append("status = ?"); args.append(status)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        args.append(int(limit))
        rows = self._db().execute(
            "SELECT id FROM plugin_operations" + where +
            " ORDER BY created_at DESC LIMIT ?", tuple(args)).fetchall()
        return [self.get_plugin_operation(int(r[0])) for r in rows]

    def claim_plugin_operations(self, machine_id: str, *,
                                limit: int = 20) -> list[dict]:
        """Atomically claim pending work for a machine Agent."""
        db = self._db()
        db.execute("BEGIN IMMEDIATE")
        try:
            rows = db.execute(
                "SELECT id FROM plugin_operations WHERE machine_id = ? AND status = 'PENDING' "
                "ORDER BY created_at LIMIT ?", (machine_id, int(limit))).fetchall()
            ids = [int(row[0]) for row in rows]
            now = time.time()
            for operation_id in ids:
                db.execute(
                    "UPDATE plugin_operations SET status='RUNNING', updated_at=? "
                    "WHERE id=? AND status='PENDING'", (now, operation_id))
            db.commit()
        except Exception:
            db.rollback()
            raise
        return [self.get_plugin_operation(operation_id) for operation_id in ids]

    def finish_plugin_operation(self, operation_id: int, *, status: str,
                                actual_state: str, result: Optional[dict] = None,
                                error: Optional[str] = None) -> Optional[dict]:
        if status not in {"COMPLETED", "FAILED"}:
            raise ValueError("invalid plugin operation status")
        result_json = json.dumps(result or {}, ensure_ascii=False)
        now = time.time()
        with self.worker_transaction() as db:
            op = self.get_plugin_operation(operation_id)
            if op is None:
                return None
            db.execute(
                "UPDATE plugin_operations SET status=?, result=?, error=?, updated_at=?, finished_at=? WHERE id=?",
                (status, result_json, error, now, now, operation_id))
            db.execute(
                "UPDATE machine_plugins SET actual_state=?, last_error=?, updated_at=? WHERE machine_id=? AND plugin_id=?",
                (actual_state, error, now, op["machine_id"], op["plugin_id"]))
            return self.get_plugin_operation(operation_id)

    # ---- sr_tasks (idempotency for external Slurm jobs) ------------------

    _SR_TASK_COLS = ("id, fingerprint, session_id, job_id, status, params, "
                     "config_xml, batch_script, log_dir, created_at, updated_at, "
                     "started_at, finished_at, preview_state, preview_note, failure_reason, "
                     "preview_lease_token, preview_lease_until")

    @staticmethod
    def _sr_task_row(row) -> dict:
        return {"task_id": row[0], "fingerprint": row[1], "session_id": row[2],
                "job_id": row[3], "status": row[4], "params": json.loads(row[5]),
                "config_xml": row[6], "batch_script": row[7], "log_dir": row[8],
                "created_at": row[9], "updated_at": row[10],
                "started_at": row[11], "finished_at": row[12],
                "preview_state": row[13], "preview_note": row[14], "failure_reason": row[15],
                "preview_lease_token": row[16], "preview_lease_until": row[17]}

    def claim_sr_preparation(self, fingerprint, token):
        with self.worker_transaction() as db:
            now = time.time()
            return bool(db.execute(
                "INSERT INTO sr_preparation_claims VALUES (?,?,?) "
                "ON CONFLICT(fingerprint) DO UPDATE SET token=excluded.token,expires_at=excluded.expires_at "
                "WHERE expires_at<=?", (fingerprint, token, now + 300, now)).rowcount)

    def release_sr_preparation(self, fingerprint, token):
        with self.worker_transaction() as db:
            return bool(db.execute("DELETE FROM sr_preparation_claims WHERE fingerprint=? AND token=?",
                                   (fingerprint, token)).rowcount)

    def get_sr_task(self, fingerprint: str) -> Optional[dict]:
        row = self._db().execute(
            f"SELECT {self._SR_TASK_COLS} "
            "FROM sr_tasks WHERE fingerprint = ?", (fingerprint,)).fetchone()
        return self._sr_task_row(row) if row is not None else None

    def get_sr_task_by_id(self, task_id: int) -> Optional[dict]:
        """Look up a task by its primary key (queue REST endpoints)."""
        row = self._db().execute(
            f"SELECT {self._SR_TASK_COLS} "
            "FROM sr_tasks WHERE id = ?", (task_id,)).fetchone()
        return self._sr_task_row(row) if row is not None else None

    def list_sr_tasks(self, limit: int = 200) -> list[dict]:
        """All SR tasks (the shared queue), newest first."""
        rows = self._db().execute(
            f"SELECT {self._SR_TASK_COLS} "
            "FROM sr_tasks ORDER BY created_at DESC LIMIT ?",
            (limit,)).fetchall()
        return [self._sr_task_row(r) for r in rows]

    def list_completed_sr_tasks_for_scene(self, scene: Path) -> list[dict]:
        """Find the scene's receipts without depending on the global queue cutoff."""
        return self.list_sr_tasks_for_scene(scene, completed_only=True)

    def list_sr_tasks_for_scene(self, scene: Path, *, completed_only=False) -> list[dict]:
        completed = "AND status='COMPLETED' AND config_xml IS NOT NULL " if completed_only else ""
        rows = self._db().execute(
            f"SELECT {self._SR_TASK_COLS} FROM sr_tasks "
            "WHERE (CASE WHEN json_valid(params) THEN rtrim(json_extract(params, '$.lq_path'), '/\\') END) IN (?, ?) "
            f"{completed}"
            "ORDER BY updated_at DESC, id DESC",
            (scene.as_posix(), str(scene)),
        ).fetchall()
        return [self._sr_task_row(row) for row in rows]

    def batch_resource_state(self, image_key):
        row = self._db().execute("""
            SELECT l.goal_id,l.item_id,l.status,l.settled_at,g.status,s.status,
                   s.capacity_reserved,json_extract(s.checkpoint,'$.quality_closure.state')
            FROM batch_resource_locks l
            LEFT JOIN agent_goals g ON g.goal_id=l.goal_id
            LEFT JOIN agent_goal_steps s ON s.goal_id=l.goal_id AND s.item_id=l.item_id
            WHERE l.resource_key=?""", (image_key,)).fetchone()
        return dict(zip(("goal_id","item_id","lock","settled_at","goal_status",
                         "item_status","reserved","closure"), row)) if row else None

    def pending_repair_reviews(self, session_id, limit=100, offset=0):
        """Project only live, currently bound reviews, across plans in this session."""
        rows = self._db().execute("""
            SELECT g.goal_id,json_extract(g.checkpoint,'$.repair_plan_id'),s.item_id,
                   s.name,s.version,s.updated_at,s.status,r.review_id,r.version
            FROM agent_goals g JOIN agent_goal_steps s ON s.goal_id=g.goal_id
            LEFT JOIN batch_quality_reviews r ON r.goal_id=g.goal_id AND r.item_id=s.item_id
              AND r.review_id=json_extract(s.checkpoint,'$.quality_review_id')
            WHERE g.session_id=? AND g.kind='batch' AND s.kind='batch_item'
              AND g.status NOT IN ('CANCELLED','COMPLETED','BLOCKED','FAILED')
              AND ((s.status='AWAITING_REVIEW' AND r.scene_decision='pending')
                OR (s.status='MASK_READY' AND json_extract(s.checkpoint,'$.review_required')=1
                    AND NOT (COALESCE(json_extract(s.checkpoint,'$.review.decision'),'')='approve'
                      AND COALESCE(json_extract(s.checkpoint,'$.review.mask_sha256'),'')=
                          COALESCE(json_extract(s.checkpoint,'$.mask.sha256'),'missing'))))
            ORDER BY s.updated_at,s.step_id LIMIT ? OFFSET ?""",
            (session_id, max(1,min(limit,500)), max(0,offset)))
        keys = ("goal_id","plan_id","item_id","name","item_version","updated_at",
                "status","review_id","review_version")
        return [{**dict(zip(keys,row)), "kind":"mask" if row[6]=="MASK_READY" else "quality"}
                for row in rows]

    def batch_resource_active(self, image_key: str) -> bool:
        return self._db().execute(
            "SELECT 1 FROM batch_resource_locks WHERE resource_key=? AND status='ACTIVE'",
            (image_key,),
        ).fetchone() is not None

    def batch_resource_owner(self, image_key: str):
        row = self._db().execute(
            "SELECT g.goal_id,g.session_id,g.title,g.status,json_extract(g.checkpoint,'$.repair_plan_id') "
            "FROM batch_resource_locks l JOIN agent_goals g ON g.goal_id=l.goal_id "
            "WHERE l.resource_key=? AND l.status='ACTIVE'", (image_key,)).fetchone()
        return (dict(zip(('goal_id', 'session_id', 'title', 'status', 'plan_id'), row))
                if row else None)

    def active_sr_job_ids(self) -> frozenset[int]:
        rows = self._db().execute(
            "SELECT DISTINCT job_id FROM sr_tasks WHERE job_id IS NOT NULL "
            "AND UPPER(COALESCE(status, '')) NOT IN ('COMPLETED', 'FAILED', 'CANCELLED')"
        )
        return frozenset(row[0] for row in rows)

    def list_sr_tasks_to_poll(self, *, after_id=0, limit=64):
        rows = self._db().execute(
            f"SELECT {self._SR_TASK_COLS} FROM sr_tasks WHERE id > ? AND job_id IS NOT NULL "
            "AND UPPER(COALESCE(status, '')) NOT IN ('COMPLETED', 'FAILED', 'CANCELLED') "
            "ORDER BY id LIMIT ?", (after_id, limit)).fetchall()
        return [self._sr_task_row(row) for row in rows]

    def list_sr_tasks_missing_failure_reason(self, limit=8):
        rows = self._db().execute(
            f"SELECT {self._SR_TASK_COLS} FROM sr_tasks WHERE UPPER(status) = 'FAILED' "
            "AND failure_reason IS NULL ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [self._sr_task_row(row) for row in rows]

    def save_legacy_sr_failure_reason(self, task_id, job_id, reason):
        db = self._db()
        with db:
            db.execute("UPDATE sr_tasks SET failure_reason = ? WHERE id = ? AND job_id IS ? "
                       "AND UPPER(status) = 'FAILED' AND failure_reason IS NULL",
                       (reason or "", task_id, job_id))

    def set_sr_task_state(self, task_id: int, state: str, *,
                          mark_started: bool = False,
                          mark_finished: bool = False, failure_reason=None, expected=None) -> Optional[dict]:
        """Write back a queue display state (阶段5 校准器) + bump updated_at.

        The idempotency layer (submit_run_sr) never reads `status`, so this
        semantic upgrade is regression-free — see api-contract.md §3.3.

        `mark_started` / `mark_finished` 另外钉住**本次运行的时间窗**（队列页的
        「耗时」就是它两的差）：首次落库 RUNNING = 排队结束、真开始跑；落库
        COMPLETED/FAILED = 跑完。都是观测到的时刻，不是猜的 —— 没观测到就没有值。

        Returns the row **as read back after the write**, which is what callers must
        hand to clients: a caller that only forwards the new `state` leaves the
        client holding its own older snapshot of the row, and the elapsed column
        renders that snapshot's numbers (2026-09-17 的「0 秒」与 2026-09-18 的
        「几十小时」是同一个坑的两面：值要么缺席，要么是上一个快照的)。
        """
        db = self._db()
        now = time.time()
        sets = ["status = ?", "updated_at = ?", "failure_reason = ?"]
        vals: list = [state, now, (failure_reason or "") if state.upper() == "FAILED" else None]
        if mark_started:
            sets.append("started_at = ?")
            vals.append(now)
        if mark_finished:
            sets.append("finished_at = ?")
            vals.append(now)
        vals.append(task_id)
        predicate = "id = ?"
        if expected is not None:
            predicate += " AND job_id IS ? AND status IS ?"
            vals.extend(expected)
        try:
            updated = db.execute(f"UPDATE sr_tasks SET {', '.join(sets)} WHERE {predicate}", vals).rowcount
            db.commit()
        except Exception:
            db.rollback()
            raise
        if expected is not None and not updated:
            return None
        row = self.get_sr_task_by_id(task_id)
        if row is None:      # 行在写回与读回之间消失（无删除 API，纯防御）
            return {"task_id": task_id, "status": state, "updated_at": now,
                    "started_at": now if mark_started else None,
                    "finished_at": now if mark_finished else None}
        return row

    # ---- 产物预览急生成（api/app.py::_eager_bake_tick 的队列） ---------------
    #
    # 为什么队列是**从库派生**的，而不是在状态转换点上入队：写终态的
    # `platform._task_state` 有**两个**调用者 —— 后台 `_poll_once` 与请求路径
    # `_task_view`（GET /api/queue）。谁先观测到 RUNNING→COMPLETED 谁把「变了」
    # 这个信号拿走，另一个看到的是「没变化」，挂在转换点上的入队钩子必然偶发漏生成。
    # 派生 + `claim_preview_bake` 的原子 CAS 之后，这个竞态在结构上不存在：
    # 急生成循环不关心「谁先看到」，它只关心「这行还没被认领」。
    #
    # preview_state 取值：NULL（没生成）→ running → done | skipped | failed | cleared。
    # 粒度是**行**（= 一个 task_fingerprint），所以同一 suffix 重跑必须重新武装，
    # 由 put_sr_task 的 UPDATE 分支负责（见那里的注释）。
    # `cleared` 是**人工**结局、不由预览生成流程写：场景库的「清除缓存」把文件删掉后
    # 标上它，让这行不再是候选（否则下一轮急生成会把文件重新生成回来，用户以为白清了）。
    # 写它的入口只有一个 —— `mark_preview_cleared`（CAS，见那里的注释）。

    #: 每轮最多看一眼多少行 COMPLETED 候选（不是每轮生成多少 —— 那恒为 1）。
    _PREVIEW_SCAN_LIMIT = 20
    PREVIEW_BAKE_LEASE_SEC = 600
    _PREVIEW_AVAILABLE = ("(preview_state IS NULL OR "
                          "(preview_state='running' AND COALESCE(preview_lease_until, 0)<=?))")
    _PREVIEW_OWNER = ("id=? AND job_id IS ? AND status='COMPLETED' AND preview_state='running' "
                      "AND preview_lease_token=? AND preview_lease_until>?")

    def list_preview_candidates(self, *, max_age_sec: float,
                                limit: Optional[int] = None) -> list[dict]:
        """等着做产物预览的 COMPLETED 行，最新跑完的在前。

        三条判据都是必须的：
          * `status='COMPLETED'` —— **FAILED 绝不生成**。`writeTiff` 先 rename 再写，
            失败的运行会在产物路径上留下半截文件，生成出来是坏图。
          * 还未认领，或上一次认领已过期。
          * `finished_at >= ?` —— 年龄窗口。`finished_at IS NULL` 的行（加这两列之前
            建的、或整段运行期间 sr-api 不在场没观测到开始的）**一律排除**：那个值是
            NOT NULL 比较，NULL 天然不在窗口内，所以不用额外写条件，但这条判据是
            升级当天不把历史 COMPLETED 行全生成一遍的**唯一**屏障。
        """
        now = time.time()
        cutoff = now - float(max_age_sec)
        rows = self._db().execute(
            f"SELECT {self._SR_TASK_COLS} FROM sr_tasks "
            f"WHERE status = 'COMPLETED' AND {self._PREVIEW_AVAILABLE} "
            "AND finished_at IS NOT NULL AND finished_at >= ? "
            "ORDER BY finished_at DESC LIMIT ?",
            (now, cutoff, int(limit or self._PREVIEW_SCAN_LIMIT))).fetchall()
        return [self._sr_task_row(r) for r in rows]

    def claim_preview_bake(self, task_id: int, *, expected_job_id=_UNSET) -> Optional[dict]:
        """认领一行的产物预览预览生成。抢到返回该行，被人抢在前面则 None。

        这是并发与重复认领的**唯一裁决点**：CAS 写 `preview_state='running'`，
        只有 `rowcount == 1` 才算抢到。`status='COMPLETED'` 一并写进 WHERE，是为了
        挡住「认领与重跑赛跑」—— 用户在这一行刚跑完、急生成还没动手时又交了同一个
        suffix，`put_sr_task` 会把 status 打回 submitted 并清 preview_state，
        此时这份认领必须失效（否则会去生成一个正在被重写的产物）。
        """
        with self.worker_transaction() as db:
            now = time.time()
            predicate = f"id=? AND status='COMPLETED' AND {self._PREVIEW_AVAILABLE}"
            args = (uuid.uuid4().hex, now + self.PREVIEW_BAKE_LEASE_SEC, task_id, now)
            if expected_job_id is not _UNSET:
                predicate += " AND job_id IS ?"
                args += (expected_job_id,)
            cur = db.execute(
                "UPDATE sr_tasks SET preview_state='running',preview_note=NULL,"
                "preview_lease_token=?,preview_lease_until=? WHERE " + predicate, args)
            return self.get_sr_task_by_id(task_id) if cur.rowcount else None

    def owns_preview_bake(self, task):
        return bool(self._db().execute("SELECT 1 FROM sr_tasks WHERE " + self._PREVIEW_OWNER,
                                      (task["task_id"], task["job_id"], task["preview_lease_token"],
                                       time.time())).fetchone())

    def finish_preview_bake(self, task, state, note):
        with self.worker_transaction() as db:
            cur = db.execute(
                "UPDATE sr_tasks SET preview_state=?,preview_note=?,preview_lease_token=NULL,"
                "preview_lease_until=NULL WHERE " + self._PREVIEW_OWNER,
                (state, note, task["task_id"], task["job_id"], task["preview_lease_token"], time.time()))
            return self.get_sr_task_by_id(task["task_id"]) if cur.rowcount else None

    def set_preview_state(self, task_id: int, state: str,
                          note: Optional[str] = None) -> Optional[dict]:
        """写回急生成结局（done / skipped / failed）+ 人话说明。

        **不碰 updated_at**：那个列是「这行最近一次写回」的时刻，队列按它排序、
        界面上也有对应读数。预览生成没生成成与作业本身无关，抬它会让人以为作业动了。
        """
        with self.worker_transaction() as db:
            db.execute("UPDATE sr_tasks SET preview_state=?,preview_note=?,preview_lease_token=NULL,"
                       "preview_lease_until=NULL WHERE id=?", (state, note, task_id))
            return self.get_sr_task_by_id(task_id)

    def mark_preview_cleared(self, task_id: int, note: Optional[str] = None) -> bool:
        """Stop automatic previews for a completed job with no live bake lease."""
        with self.worker_transaction() as db:
            cur = db.execute(
                "UPDATE sr_tasks SET preview_state='cleared',preview_note=?,preview_lease_token=NULL,"
                "preview_lease_until=NULL WHERE id=? AND status='COMPLETED' "
                "AND NOT (COALESCE(preview_state,'')='running' AND COALESCE(preview_lease_until,0)>?)",
                (note, task_id, time.time()))
            return bool(cur.rowcount)

    def put_sr_task(self, fingerprint: str, params: dict, *,
                    session_id: Optional[str] = None, status: str = "submitted",
                    job_id: Optional[int] = None, config_xml: Optional[str] = None,
                    batch_script: Optional[str] = None,
                    log_dir: Optional[str] = None) -> dict:
        """Insert a task row, or update the existing row for this fingerprint.

        Used by run_sr to record the submit *intent* (job_id=None) before the
        sbatch side effect, then to record the resulting job_id. Returns the
        task row as read back.

        **UPDATE 分支恰好等于「又是一次真提交」**：run_sr 的幂等复用（RESUMED_ACTIVE /
        RESUMED_COMPLETED）在走到这里之前就返回了（submit_run_sr），所以能把本次运行
        的时间窗在这里清零 —— started_at / finished_at 归 NULL，等校准器首次看到
        RUNNING / 终态再钉。created_at 不动：它是这一行**第一次**提交的时刻，队列排序
        与「创建时间」列都靠它，而耗时已不再派生自它。

        `preview_state / preview_note` 一并归 NULL：**同一 suffix 重跑必须重新武装
        急生成**，否则第二次跑完永远停在旧的 `done` 上、盘上那份预览还是上一次的产物。
        这个重置依赖「提交发生在轮询观测到终态之前」—— 顺序天然成立（提交是同步的
        请求路径，终态要等调度器回话），但它是**隐含依赖**，所以写在这里。
        """
        now = time.time()
        db = self._db()
        existing = db.execute(
            "SELECT id FROM sr_tasks WHERE fingerprint = ?",
            (fingerprint,)).fetchone()
        if existing is None:
            db.execute(
                "INSERT INTO sr_tasks (fingerprint, session_id, job_id, status, "
                "params, config_xml, batch_script, log_dir, created_at, updated_at, "
                "started_at, finished_at, preview_state, preview_note) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL)",
                (fingerprint, session_id, job_id, status,
                 json.dumps(params, ensure_ascii=False), config_xml,
                 batch_script, log_dir, now, now))
        else:
            db.execute(
                "UPDATE sr_tasks SET session_id = ?, job_id = ?, status = ?, "
                "params = ?, config_xml = ?, batch_script = ?, log_dir = ?, "
                "updated_at = ?, started_at = NULL, finished_at = NULL, "
                "preview_state=NULL,preview_note=NULL,preview_lease_token=NULL,preview_lease_until=NULL "
                "WHERE id = ?",
                (session_id, job_id, status,
                 json.dumps(params, ensure_ascii=False), config_xml,
                 batch_script, log_dir, now, existing[0]))
        db.commit()
        return self.get_sr_task(fingerprint) or {"task_id": existing[0] if existing else None}

    def update_sr_task_job(self, fingerprint: str, *, job_id: int,
                           status: str, config_xml: Optional[str] = None,
                           batch_script: Optional[str] = None,
                           log_dir: Optional[str] = None) -> None:
        """Record the result of a submit: the job_id the scheduler returned."""
        db = self._db()
        db.execute(
            "UPDATE sr_tasks SET job_id = ?, status = ?, config_xml = ?, "
            "batch_script = ?, log_dir = ?, updated_at = ? WHERE fingerprint = ?",
            (job_id, status, config_xml, batch_script, log_dir, time.time(),
             fingerprint))
        db.commit()

    # ---- durable goals ---------------------------------------------------
    def _goal_row(self, row):
        if row is None: return None
        return {"goal_id": row[0], "session_id": row[1], "request_key": row[2],
                "title": row[3], "status": row[4], "phase": row[5],
                "checkpoint": json.loads(row[6] or "{}"), "version": row[7],
                "lease_owner": row[8], "lease_until": row[9], "next_wake_at": row[10],
                "max_rounds": row[11], "rounds_used": row[12],
                "max_model_calls": row[13], "model_calls_used": row[14],
                "error": row[15], "created_at": row[16], "updated_at": row[17],
                "finished_at": row[18], "lease_token": row[19], "kind": row[20],
                "monitor_done": bool(row[21]), "monitor_state": row[22],
                "execution_owner": row[23]}

    _GOAL_COLS = ("goal_id, session_id, request_key, title, status, phase, checkpoint, "
                  "version, lease_owner, lease_until, next_wake_at, max_rounds, "
                  "rounds_used, max_model_calls, model_calls_used, error, created_at, "
                  "updated_at, finished_at, lease_token, kind, monitor_done, monitor_state, execution_owner")

    def get_goal(self, goal_id: str):
        return self._goal_row(self._db().execute(
            f"SELECT {self._GOAL_COLS} FROM agent_goals WHERE goal_id=?", (goal_id,)).fetchone())

    def get_goal_by_request_key(self, key: str):
        return self._goal_row(self._db().execute(
            f"SELECT {self._GOAL_COLS} FROM agent_goals WHERE request_key=?", (key,)).fetchone())

    def set_goal_session(self, goal_id: str, session_id: str) -> None:
        self._db().execute("UPDATE agent_goals SET session_id=?,updated_at=? WHERE goal_id=?", (session_id,time.time(),goal_id)); self._db().commit()

    def create_goal(self, *, title: str, session_id: Optional[str] = None,
                    request_key: Optional[str] = None, checkpoint: Optional[dict] = None,
                    max_rounds: int = 20, max_model_calls: int = 100,
                    status: str = "QUEUED", phase: str = "queued") -> dict:
        if status == "WAITING_USER":
            raise ValueError("WAITING_USER requires a durable clarification request")
        now = time.time(); gid = uuid.uuid4().hex
        db = self._db(); db.execute("BEGIN IMMEDIATE")
        try:
            if request_key:
                old = self.get_goal_by_request_key(request_key)
                if old: db.rollback(); return old
            safe_cp = {k: v for k, v in (checkpoint or {}).items() if k == "acceptance"}
            db.execute(f"INSERT INTO agent_goals ({self._GOAL_COLS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (gid, session_id, request_key, title, status, phase,
                        json.dumps(safe_cp, ensure_ascii=False), 0, None, None, now,
                        max(1,int(max_rounds)), 0, max(1,int(max_model_calls)), 0, None, now, now, None, None, "chat",
                        0, None, "worker"))
            self._append_goal_event_tx(db, gid, "goal_created", {"status": status})
            db.commit()
        except Exception:
            db.rollback(); raise
        return self.get_goal(gid)

    def list_goals(self, *, limit: int = 100, statuses=None, session_id=None,
                   kinds=None, exclude_kinds=None, execution_owner=None, runnable_at=None):
        """List Goals, filtering by kind *before* LIMIT.

        The worker excludes Batch Goals here rather than skipping them in
        Python after the query: a parked Batch backlog must not fill the
        candidate window and starve ordinary Goals.
        """
        q = f"SELECT {self._GOAL_COLS} FROM agent_goals"
        where=[]; args=[]
        if statuses:
            vals=list(statuses)
            where.append("status IN (" + ",".join("?" for _ in vals) + ")")
            args.extend(vals)
        if session_id is not None:
            where.append("session_id=?"); args.append(session_id)
        if kinds:
            vals=list(kinds)
            where.append("kind IN (" + ",".join("?" for _ in vals) + ")")
            args.extend(vals)
        if execution_owner is not None:
            where.append("execution_owner=?"); args.append(execution_owner)
        if exclude_kinds:
            vals=list(exclude_kinds)
            where.append("kind NOT IN (" + ",".join("?" for _ in vals) + ")")
            args.extend(vals)
        if runnable_at is not None:
            # Review decisions explicitly wake parked batches. Filter before LIMIT.
            where.append("NOT (kind='batch' AND status='WAITING_EXTERNAL' AND "
                         "phase IN ('waiting_review','waiting_quality_review') AND next_wake_at IS NULL)")
            where.extend(("(next_wake_at IS NULL OR next_wake_at<=?)",
                          "(lease_until IS NULL OR lease_until<=?)"))
            args.extend((runnable_at, runnable_at))
        if where:
            q += " WHERE " + " AND ".join(where)
        q += (" ORDER BY COALESCE(next_wake_at, updated_at), updated_at, goal_id"
              if runnable_at is not None else " ORDER BY updated_at DESC")
        q += " LIMIT ?"; args.append(int(limit))
        return [self._goal_row(r) for r in self._db().execute(q, args).fetchall()]

    def _append_goal_event_tx(self, db, goal_id, event_type, payload=None, *, step_id=None, run_id=None):
        row = db.execute("SELECT COALESCE(MAX(seq),0)+1 FROM agent_goal_events WHERE goal_id=?", (goal_id,)).fetchone()
        seq = int(row[0]); now=time.time()
        db.execute("INSERT INTO agent_goal_events(goal_id,seq,event_type,run_id,step_id,payload,created_at) VALUES(?,?,?,?,?,?,?)",
                   (goal_id, seq, event_type, run_id, step_id, json.dumps(payload or {}, ensure_ascii=False), now))
        return seq

    def append_goal_event(self, goal_id, event_type, payload=None, *, step_id=None, run_id=None):
        db=self._db(); db.execute("BEGIN IMMEDIATE")
        try: seq=self._append_goal_event_tx(db, goal_id, event_type, payload, step_id=step_id, run_id=run_id); db.commit(); return seq
        except Exception: db.rollback(); raise

    def list_goal_events(self, goal_id, *, after: int = 0, limit: int = 500):
        rows=self._db().execute("SELECT seq,event_type,run_id,step_id,payload,created_at FROM agent_goal_events WHERE goal_id=? AND seq>? ORDER BY seq LIMIT ?", (goal_id,int(after),int(limit))).fetchall()
        return [{"goal_id":goal_id,"seq":r[0],"event_type":r[1],"run_id":r[2],"step_id":r[3],"payload":json.loads(r[4] or "{}"),"created_at":r[5]} for r in rows]

    def list_goal_events_page(self, goal_id, *, after=None, before=None,
                              limit: int = 200) -> dict:
        """One page of Goal events with an explicit direction.

        ``after`` walks forward (SSE/catch-up), ``before`` walks backward
        (recent-first history).  Both are exclusive cursors.  The response
        carries enough cursor state for the client to continue without ever
        guessing from event counts.
        """
        if after is not None and before is not None:
            raise ValueError("after and before are mutually exclusive")
        limit = max(1, min(int(limit), 1000))
        db = self._db()
        if before is None:
            cursor = int(after or 0)
            rows = db.execute(
                "SELECT e.seq,e.event_type,e.run_id,e.step_id,e.payload,"
                "e.created_at,s.ordinal,s.name "
                "FROM agent_goal_events e "
                "LEFT JOIN agent_goal_steps s "
                "  ON s.goal_id=e.goal_id AND s.step_id=e.step_id "
                "WHERE e.goal_id=? AND e.seq>? ORDER BY e.seq ASC LIMIT ?",
                (goal_id, cursor, limit + 1)).fetchall()
            has_more = len(rows) > limit
            rows = rows[:limit]
            direction = "forward"
        else:
            cursor = int(before)
            rows = db.execute(
                "SELECT e.seq,e.event_type,e.run_id,e.step_id,e.payload,"
                "e.created_at,s.ordinal,s.name "
                "FROM agent_goal_events e "
                "LEFT JOIN agent_goal_steps s "
                "  ON s.goal_id=e.goal_id AND s.step_id=e.step_id "
                "WHERE e.goal_id=? AND e.seq<? ORDER BY e.seq DESC LIMIT ?",
                (goal_id, cursor, limit + 1)).fetchall()
            has_more = len(rows) > limit
            rows = list(reversed(rows[:limit]))
            direction = "backward"
        events = [{
            "goal_id": goal_id, "seq": row[0], "event_type": row[1],
            "run_id": row[2], "step_id": row[3],
            "payload": json.loads(row[4] or "{}"), "created_at": row[5],
            "step_ordinal": row[6], "step_name": row[7],
        } for row in rows]
        last_seq = int(db.execute(
            "SELECT COALESCE(MAX(seq),0) FROM agent_goal_events WHERE goal_id=?",
            (goal_id,)).fetchone()[0])
        if direction == "forward":
            next_after = events[-1]["seq"] if events else cursor
            return {
                "goal_id": goal_id, "events": events, "last_seq": last_seq,
                "next_after": next_after, "has_more": has_more,
                "next_before": None, "has_earlier": False,
            }
        next_before = events[0]["seq"] if events else cursor
        return {
            "goal_id": goal_id, "events": events, "last_seq": last_seq,
            "next_after": None, "has_more": False,
            "next_before": next_before, "has_earlier": has_more,
        }

    # ---- batch snapshot / user control (PR F) ---------------------------

    def _snapshot_tasks(self, db, items) -> dict:
        from backend.services import batch_snapshot
        fingerprints = sorted({
            str((item.get("checkpoint") or {}).get("sr_fingerprint"))
            for item in items
            if (item.get("checkpoint") or {}).get("sr_fingerprint")
            and (item.get("status") in batch_snapshot.ACTIVE_JOB_STATUSES
                 or item.get("status") in batch_snapshot.ATTENTION_JOB_STATUSES)
        })
        result: dict[str, dict] = {}
        for start in range(0, len(fingerprints), 400):
            chunk = fingerprints[start:start + 400]
            rows = db.execute(
                "SELECT fingerprint,job_id,status,created_at,started_at,"
                "finished_at FROM sr_tasks WHERE fingerprint IN ("
                + ",".join("?" for _ in chunk) + ")",
                chunk).fetchall()
            for row in rows:
                result[row[0]] = {
                    "fingerprint": row[0], "job_id": row[1],
                    "status": row[2], "created_at": row[3],
                    "started_at": row[4], "finished_at": row[5],
                }
        return result

    def _batch_snapshot_in(self, db, goal_id: str):
        from backend.services import batch_snapshot
        goal = self.get_goal(goal_id)
        if not goal or goal.get("kind") != "batch":
            return None
        rows = db.execute(
            f"SELECT {self._STEP_COLS} FROM agent_goal_steps "
            "WHERE goal_id=? AND kind='batch_item' ORDER BY ordinal",
            (goal_id,)).fetchall()
        items = [self._step_row(row) for row in rows]
        last_seq = int(db.execute(
            "SELECT COALESCE(MAX(seq),0) FROM agent_goal_events WHERE goal_id=?",
            (goal_id,)).fetchone()[0])
        tasks = self._snapshot_tasks(db, items)
        return batch_snapshot.build_snapshot(
            goal, items, tasks, last_seq=last_seq)

    def batch_snapshot(self, goal_id: str):
        """Read Goal, all batch Items, relevant SR tasks and MAX(seq) in one
        SQLite read transaction.  The returned counts and ``last_seq``
        therefore describe exactly the same committed state.
        """
        with self.read_snapshot() as db:
            return self._batch_snapshot_in(db, goal_id)

    @staticmethod
    def _current_review_filter(review_ids):
        # ``None`` means "no selection" (legacy whole-Goal count); an explicit
        # empty list means no Item currently binds a review, so nothing counts.
        if review_ids is None:
            return "", []
        ids = [str(value) for value in review_ids if value]
        if not ids:
            return " AND 0", []
        return (" AND review_id IN (" + ",".join("?" for _ in ids) + ")", ids)

    def batch_quality_review_counts(self, goal_id: str,
                                    review_ids=None) -> dict:
        """Whole-scene human quality decisions for one Batch Goal.

        ``review_ids`` limits the count to the reviews currently bound to the
        Goal's Items.  A re-run creates a new review; the superseded row must
        not keep contributing to the visible acceptance counts.
        """
        clause, args = self._current_review_filter(review_ids)
        rows = self._db().execute(
            "SELECT scene_decision,COUNT(*) FROM batch_quality_reviews "
            "WHERE goal_id=?" + clause + " GROUP BY scene_decision",
            (goal_id, *args)).fetchall()
        counts = {"approved": 0, "rejected": 0, "pending": 0}
        for decision, count in rows:
            counts[str(decision)] = int(count)
        return counts

    def batch_quality_product_counts(self, goal_id: str,
                                     review_ids=None) -> dict:
        """Scene decisions for reviews that actually produced an SR artifact.

        LTD / Smart-Compare runs can enqueue a whole-scene ``no-candidate``
        review with no Job and no output.  It is a real human acceptance task,
        but it must not be counted as a "repair product" in summaries.
        """
        clause, args = self._current_review_filter(review_ids)
        rows = self._db().execute(
            "SELECT scene_decision,COUNT(*) FROM batch_quality_reviews "
            "WHERE goal_id=?" + clause
            + " AND COALESCE(json_extract(binding,'$.kind'),'repair')"
              " != 'no-candidate' GROUP BY scene_decision",
            (goal_id, *args)).fetchall()
        counts = {"approved": 0, "rejected": 0, "pending": 0}
        for decision, count in rows:
            counts[str(decision)] = int(count)
        return counts

    def batch_quality_region_counts(self, goal_id: str,
                                    review_ids=None) -> dict:
        """Region-level decisions for the reviews currently bound to Items."""
        clause, args = self._current_review_filter(review_ids)
        rows = self._db().execute(
            "SELECT regions FROM batch_quality_reviews WHERE goal_id=?"
            + clause, (goal_id, *args)).fetchall()
        counts = {"approved": 0, "rejected": 0, "pending": 0, "total": 0}
        for (raw,) in rows:
            try:
                regions = json.loads(raw or "[]")
            except (TypeError, ValueError):
                continue
            if not isinstance(regions, list):
                continue
            for region in regions:
                decision = (region or {}).get("decision")
                key = decision if decision in ("approved", "rejected") else "pending"
                counts[key] += 1
                counts["total"] += 1
        return counts

    def review_batch_item(self, goal_id, item_id, expected_version, decision, *, region_id=None):
        """Approve the exact detected mask, never a running or historical item."""
        def read_reviewable():
            goal = self.get_goal(goal_id)
            item = self.get_goal_item(goal_id, item_id)
            if not goal or goal.get("kind") != "batch" or not item:
                raise KeyError("batch item not found")
            if goal["status"] in {"COMPLETED", "CANCELLED", "FAILED", "BLOCKED"}:
                raise ValueError("batch is terminal")
            cp = dict(item["checkpoint"])
            if (item["version"] != expected_version or item["status"] != "MASK_READY"
                    or not cp.get("review_required") or cp.get("review") or item.get("capacity_reserved")):
                raise ValueError("item changed or is not awaiting review; reload")
            return goal, item, cp

        goal, _, cp = read_reviewable()
        if decision not in {"approve", "exclude"}:
            raise ValueError("invalid review decision")
        mask_sha = (cp.get("mask") or {}).get("sha256")
        if not mask_sha:
            raise ValueError("mask identity is missing")
        status = "MASK_READY"
        if region_id is not None:
            candidates = (cp.get("detection") or {}).get("candidates") or []
            ids = {c["candidate_id"] for c in candidates}
            if not isinstance(region_id, str) or region_id not in ids:
                raise ValueError("unknown review region")
            decisions = {**cp.get("region_reviews", {}), region_id: decision}
            cp["region_reviews"] = decisions
            if ids <= decisions.keys():
                accepted = [c for c in candidates if decisions[c["candidate_id"]] == "approve"]
                decision = "approve" if accepted else "exclude"
                if accepted and len(accepted) != len(candidates):
                    from backend.services import batch_mask
                    import hashlib
                    from pathlib import Path
                    original = Path(cp["mask"]["path"])
                    digest = hashlib.sha256(json.dumps(decisions, sort_keys=True).encode()).hexdigest()[:16]
                    detection = {**cp["detection"], "candidates": accepted}
                    accounting = detection.get("candidate_accounting")
                    if accounting:
                        cp["review_candidate_accounting"] = accounting
                        detection["candidate_accounting"] = {**accounting, "total": len(accepted),
                            "processed": len(accepted), "unprocessed": 0, "excluded_by_review": len(candidates)-len(accepted)}
                    revised = batch_mask.build_mask_result(detection, {**cp["target_image"], "item_id": item_id}, {
                        "path": str(original.parent.with_name(original.parent.name + "-review-" + digest) / original.name),
                        "execution_mode": (goal.get("checkpoint") or {}).get("mode", "demo")})
                    if cp.get("land_constraint"):
                        from backend.services import mss_water, repair_land

                        try:
                            evidence, mask = repair_land.restrict_review(cp, revised, detection)
                        except (OSError, mss_water.WaterUnavailable) as exc:
                            raise ValueError(f"复核可信陆地约束失败：{exc}") from exc
                        cp["review_original_land_constraint"] = cp["land_constraint"]
                        cp["land_constraint"] = evidence
                        cp["candidate_mask"] = revised
                        cp["mask"] = mask
                        if mask is None:
                            cp["exclusion_reason"] = "可信陆地约束排除了复核保留的候选"
                            accepted = []
                            decision = "exclude"
                    else:
                        cp["mask"] = revised
                    mask_sha = (cp["mask"] or {}).get("sha256")
                    cp["review_candidates"] = candidates
                    cp["detection"] = detection
                cp["review"] = {"decision": decision, "mask_sha256": mask_sha, "reviewed_at": time.time()}
                status = "MASK_READY" if accepted else "SKIPPED"
        else:
            if cp.get("region_reviews"):
                raise ValueError("逐区域复核已开始，请处理剩余区域")
            cp["review"] = {"decision": decision, "mask_sha256": mask_sha, "reviewed_at": time.time()}
            status = "MASK_READY" if decision == "approve" else "SKIPPED"
        cp["phase"] = status
        with self.worker_transaction() as db:
            # Artifact generation may take minutes. Recheck the review fence
            # under the writer lock before attaching the completed bundle.
            _, item, _ = read_reviewable()
            db.execute("UPDATE agent_goal_steps SET checkpoint=?, status=?, version=version+1, "
                       "updated_at=? WHERE goal_id=? AND item_id=? AND kind='batch_item'",
                       (json.dumps(cp, ensure_ascii=False), status, time.time(), goal_id, item_id))
            if cp.get("review"):
                db.execute("UPDATE agent_goals SET next_wake_at=? WHERE goal_id=? "
                           "AND phase IN ('waiting_review','waiting_quality_review')", (time.time(), goal_id))
            self._append_goal_event_tx(db, goal_id, "batch_item_reviewed",
                {"item_id": item_id, "region_id": region_id, "decision": decision,
                 "region_reviews": cp.get("region_reviews", {}), **(cp.get("review") or {})}, step_id=item["step_id"])
        return self.get_goal_item(goal_id, item_id)

    def batch_control(self, goal_id: str, action: str,
                      expected_revision) -> Optional[dict]:
        """Apply one user control action with optimistic concurrency.

        ``expected_revision`` is the independent ``checkpoint.control_revision``
        exposed by the snapshot.  It changes only here, never on a scheduler
        claim or a Monitor ``monitoring_done`` update, so an active batch's
        one-second lease churn cannot make Pause/Cancel permanently stale.
        """
        from backend.services import batch_snapshot
        if action not in {"pause", "resume", "cancel"}:
            raise ValueError(f"unknown batch control action: {action}")
        if type(expected_revision) is not int or expected_revision < 0:
            raise BatchControlConflict(
                "expected_version must be a non-negative integer",
                reason="missing_revision")

        pausable = {"QUEUED", "RUNNING", "WAITING_EXTERNAL", "VERIFYING",
                    "RETRY_WAIT"}
        runnable = {"QUEUED", "RUNNING", "WAITING_EXTERNAL", "VERIFYING",
                    "RETRY_WAIT"}
        terminal = {"COMPLETED", "FAILED", "CANCELLED", "BLOCKED"}
        db = self._db()
        db.execute("BEGIN IMMEDIATE")
        try:
            goal = self.get_goal(goal_id)
            if not goal or goal.get("kind") != "batch":
                db.rollback()
                return None
            current = batch_snapshot.control_revision(goal)
            if current != expected_revision:
                raise BatchControlConflict(
                    "control revision changed; reload the snapshot",
                    reason="stale_revision", goal=goal)
            status = goal["status"]
            target = None
            phase = None
            if action == "pause":
                if status == "PAUSED":
                    db.rollback()
                    return {"goal": goal, "changed": False}
                if status not in pausable:
                    raise BatchControlConflict(
                        f"cannot pause a {status} batch",
                        reason="invalid_state", goal=goal)
                target, phase = "PAUSED", "paused"
            elif action == "resume":
                if status in runnable:
                    db.rollback()
                    return {"goal": goal, "changed": False}
                if status != "PAUSED":
                    raise BatchControlConflict(
                        f"cannot resume a {status} batch",
                        reason="invalid_state", goal=goal)
                target, phase = "QUEUED", "queued"
            else:  # cancel
                if status == "CANCELLED":
                    db.rollback()
                    return {"goal": goal, "changed": False}
                if status in terminal:
                    raise BatchControlConflict(
                        f"cannot cancel a {status} batch",
                        reason="invalid_state", goal=goal)
                target, phase = "CANCELLED", "cancelled"

            now = time.time()
            revision = current + 1
            cp = dict(goal.get("checkpoint") or {})
            cp["control_revision"] = revision
            control = dict(cp.get("batch_control") or {})
            control["last_action"] = action
            control["last_action_at"] = now
            if action == "pause":
                control["pause_requested"] = True
                control["pause_requested_at"] = now
            elif action == "resume":
                control["pause_requested"] = False
                control["pause_requested_at"] = None
            else:
                control["cancel_requested"] = True
                control["cancel_requested_at"] = now
            cp["batch_control"] = control
            finished = now if target in terminal else goal.get("finished_at")
            db.execute(
                "UPDATE agent_goals SET status=?,phase=?,checkpoint=?,"
                "version=version+1,updated_at=?,finished_at=?,"
                "lease_owner=NULL,lease_token=NULL,lease_until=NULL "
                "WHERE goal_id=?",
                (target, phase, json.dumps(cp, ensure_ascii=False), now,
                 finished, goal_id))
            self._append_goal_event_tx(
                db, goal_id, "batch_user_control", {
                    "action": action, "from": status, "status": target,
                    "phase": phase, "control_revision": revision,
                    "monitoring_done": bool(cp.get("monitoring_done")),
                })
            db.commit()
        except Exception:
            db.rollback()
            raise
        return {"goal": self.get_goal(goal_id), "changed": True}

    # ---- repair plans / confirmation ------------------------------------

    _REPAIR_PLAN_COLS = (
        "plan_id, version, session_id, scope, mode, strategy, "
        "detection_method, mask_policy, manifest_ref, manifest_sha256, "
        "targets_json, plan_json, status, created_by, created_at, updated_at, "
        "expires_at, confirmed_at, confirmed_by, confirmation_json, "
        "confirmation_expires_at, goal_id, workspace_version, request_key, "
        "stale_reason")

    def _repair_plan_row(self, row):
        if row is None:
            return None
        plan = json.loads(row[11] or "{}")
        plan.update({
            "plan_id": row[0], "version": row[1], "session_id": row[2],
            "scope": row[3], "mode": row[4],
            "manifest_ref": row[8], "manifest_sha256": row[9],
            "status": row[12], "created_by": row[13],
            "created_at": row[14], "updated_at": row[15],
            "expires_at": row[16], "confirmed_at": row[17],
            "confirmed_by": row[18],
            "confirmation": json.loads(row[19]) if row[19] else None,
            "confirmation_expires_at": row[20], "goal_id": row[21],
            "workspace_version": row[22], "request_key": row[23],
            "stale_reason": row[24],
        })
        # The columns are the small queryable projection; plan_json keeps the
        # richer contract (strategy object etc.).  Do not let the string column
        # overwrite the dict the Agent/UI reads.
        plan.setdefault("strategy", row[5])
        plan.setdefault("detection_method", row[6])
        plan.setdefault("mask_policy", row[7])
        plan["strategy_policy"] = row[5]
        try:
            plan["targets"] = json.loads(row[10] or "{}")
        except (TypeError, ValueError):
            pass
        return plan

    def get_repair_plan(self, plan_id: str):
        return self._repair_plan_row(self._db().execute(
            f"SELECT {self._REPAIR_PLAN_COLS} FROM repair_plans WHERE plan_id=?",
            (plan_id,)).fetchone())

    def list_repair_plans(self, *, session_id: Optional[str] = None,
                          limit: int = 20) -> list[dict]:
        q = f"SELECT {self._REPAIR_PLAN_COLS} FROM repair_plans"
        args = []
        if session_id is not None:
            q += " WHERE session_id=?"
            args.append(session_id)
        q += " ORDER BY updated_at DESC LIMIT ?"
        args.append(max(1, min(int(limit), 100)))
        return [self._repair_plan_row(row) for row in
                self._db().execute(q, args).fetchall()]

    def list_scene_repair_plans(self, scene: Path, *, session_id: str) -> list[dict]:
        rows = self._db().execute(
            f"SELECT {self._REPAIR_PLAN_COLS} FROM repair_plans "
            "WHERE session_id=? AND mode='production' AND EXISTS ("
            "SELECT 1 FROM json_each(targets_json, '$.items') AS target "
            "WHERE json_extract(target.value, '$.scene_ref') IN (?, ?) "
            "AND json_extract(target.value, '$.status') != 'SKIPPED') ORDER BY updated_at DESC",
            (session_id, scene.as_posix(), str(scene)),
        ).fetchall()
        return [self._repair_plan_row(row) for row in rows]

    def repair_goal_allows_retry(self, goal_id: str) -> bool:
        """Only finished attempts or review-only results can yield to a new plan."""
        return self._db().execute("""
            SELECT 1 FROM agent_goals g WHERE g.goal_id=? AND g.kind='batch'
              AND (g.status IN ('FAILED','BLOCKED','CANCELLED') OR
                   (g.status='WAITING_EXTERNAL' AND g.phase IN ('waiting_quality_review','waiting_review')))
              AND NOT EXISTS (
                SELECT 1 FROM agent_goal_steps s WHERE s.goal_id=g.goal_id AND s.kind='batch_item'
                  AND (s.capacity_reserved=1 OR s.status IN ('SUBMITTING','WAITING_SR','VERIFYING')
                       OR json_extract(s.checkpoint,'$.quality_closure.state')='restore_blocked'
                       OR (g.status='WAITING_EXTERNAL' AND s.status='MASK_READY' AND
                           (COALESCE(json_extract(s.checkpoint,'$.review_required'),0)!=1 OR
                            COALESCE(json_extract(s.checkpoint,'$.review.decision'),'')='approve'))
                       OR (g.status='WAITING_EXTERNAL' AND s.status NOT IN
                           ('MASK_READY','AWAITING_REVIEW','SUCCEEDED','NO_ISSUE','FAILED','BLOCKED','SKIPPED','REVIEW_REJECTED')))
              )
        """, (goal_id,)).fetchone() is not None

    def upsert_repair_plan(self, plan: dict) -> dict:
        """Persist a prepared plan; re-preparing the same binding is idempotent.

        An already confirmed, unexpired plan is returned unchanged: a second
        ``prepare`` must not silently drop the user's confirmation.  A started
        plan is never rewritten.
        """
        plan_id = str(plan.get("plan_id") or "")
        if not plan_id:
            raise ValueError("plan_id is required")
        now = time.time()
        with self.worker_transaction() as db:
            old = self.get_repair_plan(plan_id)
            if old is not None:
                if old["status"] == "STARTED":
                    return old
                if (old["status"] == "CONFIRMED"
                        and old.get("confirmation_expires_at")
                        and float(old["confirmation_expires_at"]) > now):
                    return old
                prepared_status = plan.get("status") or "READY"
                if (old["status"] in {"READY", "BLOCKED", "SKIPPED"}
                        and old["status"] == prepared_status
                        and float(old.get("expires_at") or 0) > now
                        and _repair_plan_content_key(old)
                        == _repair_plan_content_key(plan)):
                    # Repeating the same prepare is not a new revision; this
                    # keeps a plan card and the Agent tool result stable.  A
                    # changed verdict (e.g. BLOCKED after an admin fixes the
                    # execution gate) is a new revision, not an idempotent
                    # repeat, or the card could never leave the blocked state.
                    return old
            # Re-preparing the same plan binding is a new plan revision: the
            # old confirmation must not survive a refresh.  Content changes
            # normally produce a new plan_id; a matching id therefore only
            # reaches here after expiry/staleness or an explicit re-prepare.
            version = (int(old["version"] or 1) + 1 if old is not None
                       else int(plan.get("version") or 1))
            plan = {**plan, "version": version}
            prepared_status = plan.get('status') or 'READY'
            if prepared_status not in {'READY','BLOCKED','SKIPPED'}:
                raise ValueError('prepared plan status must be READY, BLOCKED or SKIPPED')
            session = plan.get("session_id")
            scope = plan.get("scope") or "batch"
            mode = plan.get("mode") or "demo"
            strategy_value = plan.get("strategy_policy")
            if not isinstance(strategy_value, str):
                raw_strategy = plan.get("strategy")
                strategy_value = (raw_strategy if isinstance(raw_strategy, str)
                                  else "automatic")
            strategy = strategy_value
            detection = plan.get("detection_method") or "absdiff"
            mask_policy = plan.get("mask_policy") or "auto"
            manifest_ref = plan.get("manifest_ref") or ""
            manifest_sha = plan.get("manifest_sha256") or ""
            targets_json = json.dumps(plan.get("targets") or {},
                                      ensure_ascii=False)
            plan_json = json.dumps(plan, ensure_ascii=False, default=str)
            created_by = plan.get("created_by") or "agent"
            expires = float(plan.get("expires_at") or (now + 3600))
            workspace_version = (plan.get("workspace") or {}).get("version")
            request_key = plan.get("request_key") or ("repair:" + plan_id)
            if old is None:
                columns = (
                    "version", "session_id", "scope", "mode", "strategy",
                    "detection_method", "mask_policy", "manifest_ref",
                    "manifest_sha256", "targets_json", "plan_json", "status",
                    "created_by", "created_at", "updated_at", "expires_at",
                    "confirmed_at", "confirmed_by", "confirmation_json",
                    "confirmation_expires_at", "goal_id", "workspace_version",
                    "request_key", "stale_reason", "plan_id")
                db.execute(
                    "INSERT INTO repair_plans ("
                    + ", ".join(columns) + ") VALUES ("
                    + ", ".join("?" for _ in columns) + ")",
                    (version, session, scope, mode, strategy, detection,
                     mask_policy, manifest_ref, manifest_sha, targets_json,
                     plan_json, prepared_status, created_by, now, now, expires,
                     None, None, None, None, None, workspace_version,
                     request_key, None, plan_id))
            else:
                db.execute(
                    "UPDATE repair_plans SET version=?, session_id=?, scope=?, "
                    "mode=?, strategy=?, detection_method=?, mask_policy=?, "
                    "manifest_ref=?, manifest_sha256=?, targets_json=?, "
                    "plan_json=?, status=?, created_by=?, updated_at=?, "
                    "expires_at=?, confirmed_at=NULL, confirmed_by=NULL, "
                    "confirmation_json=NULL, confirmation_expires_at=NULL, "
                    "goal_id=NULL, workspace_version=?, stale_reason=NULL "
                    "WHERE plan_id=?",
                    (version, session, scope, mode, strategy, detection,
                     mask_policy, manifest_ref, manifest_sha, targets_json,
                     plan_json, prepared_status, created_by, now, expires,
                     workspace_version, plan_id))
        return self.get_repair_plan(plan_id)

    def confirm_repair_plan(self, plan_id: str, *, session_id: Optional[str],
                            confirmed_by: Optional[str] = None,
                            confirm_ttl_sec: float = 900.0) -> dict:
        """Record a real user confirmation bound to this plan/session."""
        now = time.time()
        with self.worker_transaction() as db:
            plan = self.get_repair_plan(plan_id)
            if plan is None:
                raise KeyError("repair plan not found")
            if plan["status"] == "STARTED":
                return plan
            if plan["status"] == "SUPERSEDED":
                raise RepairPlanConflict(
                    "旧计划已失效，请重新准备", reason="stale_plan")
            if plan["status"] == "BLOCKED":
                raise RepairPlanConflict(
                    "计划存在阻断项，不能确认", reason="plan_blocked")
            if float(plan.get("expires_at") or 0) <= now:
                db.execute("UPDATE repair_plans SET status='EXPIRED',"
                           "updated_at=?,stale_reason=? WHERE plan_id=?",
                           (now, "expired", plan_id))
                raise RepairPlanConflict(
                    "计划已过期，请重新准备", reason="expired")
            if (plan.get("session_id") is not None
                    and plan["session_id"] != session_id):
                raise RepairPlanConflict(
                    "计划属于另一个会话，不能在这里确认",
                    reason="session_mismatch")
            confirmation = {
                "plan_id": plan_id,
                "plan_version": int(plan.get("version") or 1),
                "session_id": session_id,
                "targets_hash": _canonical_json_hash(plan.get("targets") or {}),
                "manifest_ref": plan.get("manifest_ref"),
                "manifest_sha256": plan.get("manifest_sha256"),
                "exclusions": plan.get("exclusions") or [],
                "mode": plan.get("mode"),
                "strategy": plan.get("strategy"),
                "mask_policy": plan.get("mask_policy"),
                "confirmed_at": now,
            }
            confirmation_expires = min(
                float(plan.get("expires_at") or (now + confirm_ttl_sec)),
                now + max(60.0, float(confirm_ttl_sec)))
            db.execute(
                "UPDATE repair_plans SET status='CONFIRMED', confirmed_at=?, "
                "confirmed_by=?, confirmation_json=?, "
                "confirmation_expires_at=?, updated_at=? WHERE plan_id=?",
                (now,
                 confirmed_by or (f"user:{session_id}" if session_id else "user"),
                 json.dumps(confirmation, ensure_ascii=False),
                 confirmation_expires, now, plan_id))
        return self.get_repair_plan(plan_id)

    def bind_repair_plan_goal(self, plan_id: str, goal_id: str) -> dict:
        """Attach the created/reused Goal.  A second Goal is never recorded."""
        now = time.time()
        with self.worker_transaction() as db:
            plan = self.get_repair_plan(plan_id)
            if plan is None:
                raise KeyError("repair plan not found")
            if plan.get("goal_id") and plan["goal_id"] != goal_id:
                raise RepairPlanConflict(
                    "计划已经关联另一个任务", reason="goal_conflict")
            db.execute(
                "UPDATE repair_plans SET status='STARTED', goal_id=?, "
                "updated_at=?, stale_reason=NULL WHERE plan_id=?",
                (goal_id, now, plan_id))
        return self.get_repair_plan(plan_id)

    def update_repair_plan_status(self, plan_id: str, status: str,
                                  reason: Optional[str] = None) -> Optional[dict]:
        with self.worker_transaction() as db:
            db.execute(
                "UPDATE repair_plans SET status=?, stale_reason=?, updated_at=? "
                "WHERE plan_id=? AND status<>'STARTED'",
                (status, reason, time.time(), plan_id))
        return self.get_repair_plan(plan_id)

    # ---- cross-plan physical resource leases ----------------------------

    def claim_batch_resource(self, goal_id: str, item_id: str,
                             resource_key: Optional[str]) -> bool:
        """Atomically claim one PAN for this Goal Item.

        States:
        * ``ACTIVE``   another executing plan owns the PAN -> refuse;
        * ``SETTLED``  the owner finished successfully.  A *newer* confirmed
          plan may take over (legitimate re-repair), but a concurrent plan
          created before settlement may not;
        * ``RELEASED`` the owner never left a successful external effect ->
          anyone may take over.

        The owner Goal/Item rows are read in the same transaction, so a crashed
        owner (missing rows) and a cancelled/blocked pre-submit owner are
        handled without a second lock manager.
        """
        if not resource_key:
            return False
        now = time.time()
        with self.worker_transaction() as db:
            row = db.execute(
                "SELECT goal_id,item_id,status,settled_at "
                "FROM batch_resource_locks WHERE resource_key=?",
                (resource_key,)).fetchone()
            new_goal = self.get_goal(goal_id)
            new_created = float((new_goal or {}).get("created_at") or now)
            if row is None:
                db.execute(
                    "INSERT INTO batch_resource_locks"
                    "(resource_key,goal_id,item_id,status,created_at,"
                    "updated_at,settled_at) VALUES (?,?,?,'ACTIVE',?,?,NULL)",
                    (resource_key, goal_id, item_id, now, now))
                return True

            owner_goal_id, owner_item_id, status, settled_at = row
            status = "ACTIVE" if status in ("ACTIVE", "RESERVED") else status

            def takeover():
                db.execute(
                    "UPDATE batch_resource_locks SET goal_id=?,item_id=?,"
                    "status='ACTIVE',settled_at=NULL,updated_at=? "
                    "WHERE resource_key=?",
                    (goal_id, item_id, now, resource_key))
                return True

            if owner_goal_id == goal_id and owner_item_id == item_id:
                if status == "SETTLED":
                    return False
                db.execute(
                    "UPDATE batch_resource_locks SET status='ACTIVE',"
                    "settled_at=NULL,updated_at=? WHERE resource_key=?",
                    (now, resource_key))
                return True

            owner_goal = self.get_goal(owner_goal_id)
            owner_item = (self.get_goal_item(owner_goal_id, owner_item_id)
                          if owner_goal is not None else None)
            if owner_goal is None or owner_item is None:
                return takeover()
            if ((owner_item.get("checkpoint") or {}).get("quality_closure") or {}).get("state") == "restore_blocked":
                return False
            if status == "RELEASED":
                return takeover()

            item_status = owner_item.get("status")
            if status == "ACTIVE":
                if owner_goal.get("status") not in {
                        "COMPLETED", "FAILED", "CANCELLED", "BLOCKED"}:
                    return False
                if item_status in {"SUCCEEDED", "NO_ISSUE"}:
                    # Use the Item's successful transition time, not "now":
                    # a plan created after the repair finished is legitimate,
                    # while the concurrent plan created earlier is not.
                    settled_at = (settled_at
                                  or float(owner_item.get("updated_at") or now))
                    db.execute(
                        "UPDATE batch_resource_locks SET status='SETTLED',"
                        "settled_at=COALESCE(settled_at,?),updated_at=? "
                        "WHERE resource_key=?", (settled_at, now, resource_key))
                    status = "SETTLED"
                elif (item_status in {"FAILED", "SKIPPED", "MASK_READY",
                                      "PENDING", "RETRY_WAIT"}
                      or (item_status == "BLOCKED"
                          and not owner_item.get("capacity_reserved"))):
                    db.execute(
                        "UPDATE batch_resource_locks SET status='RELEASED',"
                        "settled_at=NULL,updated_at=? WHERE resource_key=?",
                        (now, resource_key))
                    return takeover()
                else:
                    # SUBMITTING / WAITING_SR / VERIFYING / BLOCKED-with-slot:
                    # the external outcome is not safely known.
                    return False
            if status == "SETTLED":
                if item_status not in {"SUCCEEDED", "NO_ISSUE", "AWAITING_REVIEW", "REVIEW_REJECTED"}:
                    return False
                if settled_at is None:
                    settled_at = now
                    db.execute(
                        "UPDATE batch_resource_locks SET settled_at=? "
                        "WHERE resource_key=?", (now, resource_key))
                # A plan created before the previous repair settled was already
                # in flight alongside it; it must not sneak in afterwards.
                if new_created <= float(settled_at):
                    return False
                return takeover()
            return False

    def release_batch_resource(self, goal_id: str, item_id: str,
                               resource_key: Optional[str]) -> None:
        if not resource_key:
            return
        with self.worker_transaction() as db:
            db.execute(
                "UPDATE batch_resource_locks SET status='RELEASED',"
                "settled_at=NULL,updated_at=? WHERE resource_key=? "
                "AND goal_id=? AND item_id=?",
                (time.time(), resource_key, goal_id, item_id))

    def transition_goal(self, goal_id: str, status: str, *, phase: Optional[str]=None,
                        checkpoint: Optional[dict]=None, error: Optional[str]=None,
                        next_wake_at: Optional[float]=None, expected_version: Optional[int]=None,
                        event_type: Optional[str]=None, event_payload: Optional[dict]=None,
                        extra_events=None,
                        lease_token=None, release=False, rounds_inc=0, model_calls_inc=0,
                        _verification=False, _clarification=False, _answer=False) -> Optional[dict]:
        valid = {"QUEUED","RUNNING","WAITING_EXTERNAL","WAITING_USER","VERIFYING","RETRY_WAIT","PAUSED","BLOCKED","COMPLETED","FAILED","CANCELLED"}
        if status not in valid: raise ValueError(f"invalid goal status: {status}")
        if status == "WAITING_USER" and not _clarification:
            raise ValueError("WAITING_USER requires a durable clarification request")
        if status == "COMPLETED" and not _verification:
            raise ValueError("COMPLETED requires the backend Goal verifier")
        db=self._db(); db.execute("BEGIN IMMEDIATE")
        try:
            old=self.get_goal(goal_id)
            if not old: db.rollback(); return None
            if old["status"] == "WAITING_USER" and status != "CANCELLED" and not _answer:
                raise ClarificationConflict("answer the pending clarification before resuming")
            if expected_version is not None and old["version"] != expected_version: db.rollback(); return None
            if lease_token is not None and (old["lease_token"] != lease_token or not old["lease_until"] or old["lease_until"] <= time.time()):
                raise LeaseLost("goal lease expired or replaced")
            now=time.time(); finished=now if status in {"COMPLETED","FAILED","CANCELLED","BLOCKED"} else None
            sets=["status=?","version=version+1","updated_at=?"]; vals=[status,now]
            sets += ["rounds_used=rounds_used+?", "model_calls_used=model_calls_used+?"]
            vals += [rounds_inc, model_calls_inc]
            if release or status in {"PAUSED", "CANCELLED", "BLOCKED", "COMPLETED", "FAILED"}:
                sets += ["lease_owner=NULL", "lease_token=NULL", "lease_until=NULL"]
            for col,val in (("phase",phase),("checkpoint",json.dumps(checkpoint,ensure_ascii=False) if checkpoint is not None else None),("error",error), ("next_wake_at",next_wake_at)):
                if val is not None: sets.append(col+"=?"); vals.append(val)
            if finished is not None: sets.append("finished_at=?"); vals.append(finished)
            vals.append(goal_id); db.execute("UPDATE agent_goals SET "+", ".join(sets)+" WHERE goal_id=?", vals)
            if status in {"CANCELLED", "FAILED", "BLOCKED", "COMPLETED"}:
                db.execute("UPDATE agent_goal_clarifications SET status='CANCELLED',version=version+1 WHERE goal_id=? AND status='PENDING'", (goal_id,))
            self._append_goal_event_tx(db, goal_id, event_type or "goal_status", {"status":status, **(event_payload or {})})
            for extra_type, extra_payload in (extra_events or ()):
                self._append_goal_event_tx(
                    db, goal_id, extra_type, extra_payload)
            db.commit()
        except Exception: db.rollback(); raise
        result = self.get_goal(goal_id)
        lease = current_lease.get()
        if lease is not None and lease.goal_id == goal_id:
            lease.version = result["version"]
        return result

    def list_goal_clarifications(self, goal_id):
        rows = self._db().execute(
            "SELECT clarification_id,goal_id,run_id,request_key,question,options_json,allow_free_text,"
            "recommended_option,status,answer_json,answer_key,message_seq,version,created_at,answered_at "
            "FROM agent_goal_clarifications WHERE goal_id=? ORDER BY created_at,clarification_id", (goal_id,)).fetchall()
        keys = ("clarification_id", "goal_id", "run_id", "request_key", "question", "options", "allow_free_text",
                "recommended_option", "status", "answer", "answer_key", "message_seq", "version", "created_at", "answered_at")
        result = []
        for row in rows:
            item = dict(zip(keys, row))
            item["options"] = json.loads(item["options"])
            item["answer"] = json.loads(item["answer"]) if item["answer"] else None
            item["allow_free_text"] = bool(item["allow_free_text"])
            result.append(item)
        return result

    def request_goal_clarification(self, goal_id, *, run_id, request_key, clarification,
                                   checkpoint=None, expected_version=None, lease_token=None):
        """Request, state and event share one fenced commit; retries reuse identity."""
        from backend.tools.clarification import control_tool
        from backend.tools.contract import ToolRegistry
        checked = ToolRegistry([control_tool()]).invoke("request_clarification", clarification)
        if not checked["ok"]:
            raise ValueError(checked["error"])
        data = checked["data"]
        with self.worker_transaction() as db:
            goal = self.get_goal(goal_id)
            if not goal:
                raise KeyError("goal not found")
            old = next((c for c in self.list_goal_clarifications(goal_id) if c["request_key"] == request_key), None)
            if old:
                return goal
            if goal["status"] != "RUNNING" or (expected_version is not None and goal["version"] != expected_version):
                raise ClarificationConflict("goal changed before clarification request")
            if not goal["session_id"]:
                raise ValueError("clarification requires a Goal session")
            cid = uuid.uuid4().hex
            db.execute("INSERT INTO agent_goal_clarifications "
                       "(clarification_id,goal_id,run_id,request_key,question,options_json,allow_free_text,recommended_option,status,created_at) "
                       "VALUES (?,?,?,?,?,?,?,?, 'PENDING',?)",
                       (cid, goal_id, run_id, request_key, data["question"], json.dumps(data["options"], ensure_ascii=False),
                        int(data["allow_free_text"]), data["recommended_option"], time.time()))
            cp = dict(checkpoint if checkpoint is not None else goal["checkpoint"])
            cp["clarification_id"] = cid
            updated = self.transition_goal(goal_id, "WAITING_USER", checkpoint=cp, phase="waiting_user",
                                          expected_version=expected_version, lease_token=lease_token, release=True,
                                          event_type="clarification_requested",
                                          event_payload={"clarification_id": cid, "run_id": run_id, **data}, _clarification=True)
            if updated is None:
                raise ClarificationConflict("goal changed before clarification commit")
            # Event run_id is also queryable without decoding its payload.
            db.execute("UPDATE agent_goal_events SET run_id=? WHERE goal_id=? AND seq=(SELECT MAX(seq) FROM agent_goal_events WHERE goal_id=?)",
                       (run_id, goal_id, goal_id))
            return updated

    def respond_goal_clarification(self, goal_id, clarification_id, *, idempotency_key,
                                   selected_option_id=None, answer_text=None):
        """Admit exactly one real user input and queue the same Goal atomically."""
        if not isinstance(idempotency_key, str) or not idempotency_key.strip() or len(idempotency_key) > 200:
            raise ValueError("idempotency_key is required (max 200 characters)")
        if selected_option_id is not None and not isinstance(selected_option_id, str):
            raise ValueError("selected_option_id must be a string")
        if answer_text is not None and (not isinstance(answer_text, str) or len(answer_text) > 8000):
            raise ValueError("answer_text must be a string (max 8000 characters)")
        answer = {"selected_option_id": selected_option_id, "answer_text": (answer_text or "").strip()}
        with self.worker_transaction() as db:
            goal = self.get_goal(goal_id)
            if not goal:
                raise KeyError("goal not found")
            item = next((c for c in self.list_goal_clarifications(goal_id) if c["clarification_id"] == clarification_id), None)
            if not item:
                raise KeyError("clarification not found")
            if item["status"] == "ANSWERED" and item["answer_key"] == idempotency_key and item["answer"] == answer:
                return {"goal": goal, "clarification": item}
            if item["status"] != "PENDING" or goal["status"] != "WAITING_USER":
                raise ClarificationConflict("clarification is no longer pending or Goal is not waiting")
            selected = next((o for o in item["options"] if o["id"] == selected_option_id), None)
            if selected_option_id is not None and selected is None:
                raise ValueError("selected_option_id does not exist")
            if answer["answer_text"] and not item["allow_free_text"]:
                raise ValueError("free text is not allowed")
            if not selected and not answer["answer_text"]:
                raise ValueError("answer must not be empty")
            content = "针对澄清问题「" + item["question"] + "」的回答：\n"
            content += ((selected["label"] + "\n") if selected else "") + answer["answer_text"]
            # Bind the answer to the question's observation, even if ordinary
            # chat has added newer messages while this Goal was waiting.
            history = self.get_messages(goal["session_id"])
            ordinal = 0
            question_history = []
            for index, message in enumerate(history):
                if message["role"] != "assistant":
                    continue
                ordinal += 1
                if any(f"{goal['session_id']}:{ordinal}:{tc['id']}" == item["request_key"]
                       for tc in message.get("tool_calls") or []):
                    question_history = history[:index]
                    break
            previous = next((m for m in reversed(question_history) if m["role"] == "user"), {})
            seq = self.append_message(goal["session_id"], {"role": "user", "content": content,
                "goal_id": goal_id, "clarification_id": clarification_id,
                "viewer_snapshot": previous.get("viewer_snapshot")})
            db.execute("UPDATE agent_goal_clarifications SET status='ANSWERED',answer_json=?,answer_key=?,message_seq=?,"
                       "answered_at=?,version=version+1 WHERE clarification_id=? AND status='PENDING'",
                       (json.dumps(answer, ensure_ascii=False), idempotency_key, seq, time.time(), clarification_id))
            updated = self.transition_goal(goal_id, "QUEUED", phase="clarification_answered", release=True,
                expected_version=goal["version"], checkpoint=goal["checkpoint"], next_wake_at=time.time(), _answer=True,
                event_type="clarification_answered", event_payload={"clarification_id": clarification_id, "answer": answer, "message_seq": seq})
            if updated is None:
                raise ClarificationConflict("goal changed before answer commit")
            item = next(c for c in self.list_goal_clarifications(goal_id) if c["clarification_id"] == clarification_id)
            return {"goal": updated, "clarification": item}

    def claim_goal(self, goal_id: str, owner: str, *, lease_sec: float=60,
                   execution_owner: str = "worker") -> Optional[dict]:
        with self.worker_transaction() as db:
            now=time.time()
            cur=db.execute("UPDATE agent_goals SET lease_owner=?,lease_token=?,lease_until=?,version=version+1,updated_at=? WHERE goal_id=? AND execution_owner=? AND status IN ('QUEUED','RUNNING','RETRY_WAIT','WAITING_EXTERNAL','VERIFYING') AND (next_wake_at IS NULL OR next_wake_at<=?) AND (lease_until IS NULL OR lease_until<=?)", (owner,uuid.uuid4().hex,now+lease_sec,now,goal_id,execution_owner,now,now))
            if not cur.rowcount: return None
            self._append_goal_event_tx(db, goal_id, "goal_claimed", {"owner":owner})
            return self.get_goal(goal_id)

    def renew_goal(self, goal_id, token, expected_version, *, lease_sec=60):
        with self.worker_transaction() as db:
            now=time.time()
            cur=db.execute("UPDATE agent_goals SET lease_until=? WHERE goal_id=? AND lease_token=? AND version=? AND lease_until>?", (now+lease_sec,goal_id,token,expected_version,now))
            return bool(cur.rowcount)

    def release_goal(self, goal_id, token, expected_version):
        with self.worker_transaction() as db:
            cur=db.execute("UPDATE agent_goals SET lease_owner=NULL,lease_token=NULL,lease_until=NULL WHERE goal_id=? AND lease_token=? AND version=? AND lease_until>?", (goal_id,token,expected_version,time.time()))
            return bool(cur.rowcount)

    def arm_goal(self, goal_id, *, lease_token, expected_version, next_wake_at,
                 status=None, phase=None, checkpoint=None, event_type=None,
                 event_payload=None) -> bool:
        """Set the next wake time (and optional status/phase) without a version
        bump. Used by the batch Monitor for ordinary poll re-arming: bumping the
        version every wake would fence out nothing and would flood the event log
        that PR F consumes. Status/phase changes still emit an event when asked.
        """
        with self.worker_transaction() as db:
            now = time.time()
            sets = ["next_wake_at=?", "updated_at=?"]
            vals = [next_wake_at, now]
            if status is not None:
                sets.append("status=?"); vals.append(status)
            if phase is not None:
                sets.append("phase=?"); vals.append(phase)
            if checkpoint is not None:
                sets.append("checkpoint=?")
                vals.append(json.dumps(checkpoint, ensure_ascii=False))
            vals += [goal_id, lease_token, expected_version, now]
            cur = db.execute(
                "UPDATE agent_goals SET " + ", ".join(sets) +
                " WHERE goal_id=? AND lease_token=? AND version=? AND lease_until>?",
                vals)
            if not cur.rowcount:
                return False
            if event_type:
                self._append_goal_event_tx(
                    db, goal_id, event_type, event_payload or {})
            return True

    def get_sr_task_by_job(self, job_id):
        row=self._db().execute("SELECT fingerprint FROM sr_tasks WHERE job_id=?", (job_id,)).fetchone()
        return self.get_sr_task(row[0]) if row else None

    def session_owns_sr_job(self, session_id, job_id):
        """Authorize a known Job through persisted ownership, never UI paths.

        Older Batch task receipts have no session_id; their Item/Intent links
        remain authoritative. This does not query or refresh executor state.
        """
        if not session_id:
            return False
        row = self._db().execute(
            "SELECT 1 FROM sr_tasks WHERE job_id=? AND session_id=? "
            "UNION ALL SELECT 1 FROM agent_goal_steps s JOIN agent_goals g "
            "ON g.goal_id=s.goal_id WHERE s.external_job_id=? AND g.session_id=? "
            "UNION ALL SELECT 1 FROM agent_tool_intents i JOIN agent_goals g "
            "ON g.goal_id=i.goal_id WHERE i.external_job_id=? AND g.session_id=? LIMIT 1",
            (job_id,session_id,job_id,session_id,job_id,session_id)).fetchone()
        return row is not None

    def list_tool_intents(self, goal_id):
        keys=self._db().execute("SELECT idempotency_key FROM agent_tool_intents WHERE goal_id=? ORDER BY created_at,intent_id", (goal_id,)).fetchall()
        return [self.get_tool_intent(goal_id, r[0]) for r in keys]

    def complete_verified_goal(self, goal_id, verification, **kwargs):
        if verification.get("ok") is not True:
            raise ValueError("verification did not pass")
        goal=self.get_goal(goal_id)
        cp = (goal or {}).get("checkpoint", {})
        if goal and goal.get("kind") == "batch" and cp.get("mode") == "production" and cp.get("pipeline") != "inspection":
            from backend.services import batch_quality
            human=batch_quality.verify_goal(self,goal)
            if not human["ok"]:
                raise ValueError("human quality review did not pass: "+"; ".join(human["reasons"]))
        return self.transition_goal(goal_id, "COMPLETED", _verification=True,
                                    event_type="goal_verified", event_payload=verification, **kwargs)

    def create_tool_intent(self, *, goal_id, tool_name, args, idempotency_key, side_effect_class="READ_ONLY", replay_policy="REPLAY_READ", step_id=None):
        iid=uuid.uuid4().hex; now=time.time(); db=self._db()
        db.execute("INSERT OR IGNORE INTO agent_tool_intents(intent_id,goal_id,step_id,tool_name,args,idempotency_key,side_effect_class,replay_policy,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)", (iid,goal_id,step_id,tool_name,json.dumps(args,sort_keys=True,ensure_ascii=False),idempotency_key,side_effect_class,replay_policy,now,now)); db.commit()
        return self.get_tool_intent(goal_id,idempotency_key)

    def get_tool_intent(self, goal_id, key):
        r=self._db().execute("SELECT intent_id,goal_id,step_id,tool_name,args,idempotency_key,side_effect_class,replay_policy,status,external_job_id,result,attempts,created_at,updated_at FROM agent_tool_intents WHERE goal_id=? AND idempotency_key=?",(goal_id,key)).fetchone()
        if not r:return None
        return {"intent_id":r[0],"goal_id":r[1],"step_id":r[2],"tool_name":r[3],"args":json.loads(r[4]),"idempotency_key":r[5],"side_effect_class":r[6],"replay_policy":r[7],"status":r[8],"external_job_id":r[9],"result":json.loads(r[10]) if r[10] else None,"attempts":r[11],"created_at":r[12],"updated_at":r[13]}

    def update_tool_intent(self, intent_id, *, status=None, external_job_id=None, result=None, attempts_inc=False):
        sets=[]; vals=[]
        if status is not None: sets.append("status=?"); vals.append(status)
        if external_job_id is not None: sets.append("external_job_id=?"); vals.append(external_job_id)
        if result is not None: sets.append("result=?"); vals.append(json.dumps(result,ensure_ascii=False))
        if attempts_inc: sets.append("attempts=attempts+1")
        sets.append("updated_at=?"); vals.append(time.time()); vals.append(intent_id)
        db = self._db()
        db.execute("UPDATE agent_tool_intents SET "+", ".join(sets)+" WHERE intent_id=?",vals)
        if external_job_id is not None:
            db.execute("UPDATE agent_goal_steps SET external_job_id=?,updated_at=? WHERE step_id=(SELECT step_id FROM agent_tool_intents WHERE intent_id=?)", (external_job_id,time.time(),intent_id))
        db.commit()

    _STEP_COLS = ("step_id,goal_id,ordinal,name,status,tool_name,external_job_id,"
                  "verification,error,created_at,updated_at,kind,item_id,"
                  "checkpoint,version,resource_key,next_wake_at,capacity_reserved")

    def _step_row(self, r):
        return {"step_id":r[0],"goal_id":r[1],"ordinal":r[2],"name":r[3],
                "status":r[4],"tool_name":r[5],"external_job_id":r[6],
                "verification":json.loads(r[7] or "{}"),"error":r[8],
                "created_at":r[9],"updated_at":r[10],
                "kind":r[11] or "tool","item_id":r[12],
                "checkpoint":json.loads(r[13] or "{}"),"version":r[14],
                "resource_key":r[15],"next_wake_at":r[16],
                "capacity_reserved":bool(r[17])}

    def list_goal_steps(self, goal_id):
        rows=self._db().execute(
            f"SELECT {self._STEP_COLS} FROM agent_goal_steps WHERE goal_id=? ORDER BY ordinal",
            (goal_id,)).fetchall()
        return [self._step_row(r) for r in rows]

    def list_goal_items(self, goal_id, *, statuses=None, after_ordinal=0, limit=500):
        """Batch items only. Tool steps introduced by the generic agent keep kind='tool'."""
        q = (f"SELECT {self._STEP_COLS} FROM agent_goal_steps "
             "WHERE goal_id=? AND kind='batch_item' AND ordinal>?")
        args = [goal_id, int(after_ordinal)]
        if statuses:
            vals = list(statuses)
            q += " AND status IN (" + ",".join("?" for _ in vals) + ")"
            args.extend(vals)
        q += " ORDER BY ordinal LIMIT ?"
        args.append(max(1, min(int(limit), 1000)))
        return [self._step_row(r) for r in self._db().execute(q, args).fetchall()]

    def get_goal_item(self, goal_id, item_id):
        row = self._db().execute(
            f"SELECT {self._STEP_COLS} FROM agent_goal_steps "
            "WHERE goal_id=? AND kind='batch_item' AND item_id=?",
            (goal_id, item_id)).fetchone()
        return self._step_row(row) if row else None

    def list_scene_repair_items(self, scene: Path, *, session_id: str) -> list[dict]:
        rows = self._db().execute(
            f"SELECT {self._STEP_COLS}, (SELECT g.status FROM agent_goals g "
            "WHERE g.goal_id=agent_goal_steps.goal_id) FROM agent_goal_steps "
            "WHERE kind='batch_item' AND goal_id IN ("
            "SELECT goal_id FROM agent_goals WHERE session_id=? "
            "AND COALESCE(json_extract(checkpoint, '$.pipeline'), '') != 'inspection' "
            "AND COALESCE(json_extract(checkpoint, '$.mode'), 'production')='production') "
            "AND json_extract(checkpoint, '$.scene_ref') IN (?, ?) ORDER BY updated_at DESC",
            (session_id, scene.as_posix(), str(scene)),
        ).fetchall()
        return [{**self._step_row(row), 'goal_status': row[-1]} for row in rows]

    def list_due_goal_items(self, goal_id, *, statuses, due_before=None,
                            after_ordinal=0, limit=100):
        """Items in the given states whose wake time has arrived.

        ``next_wake_at IS NULL`` counts as due: recovery rows written before a
        wake time existed must not become invisible. Used by the Monitor; the
        row order is wake time then ordinal so one stuck item cannot starve the
        rest of the batch.
        """
        vals = list(statuses)
        if not vals:
            return []
        q = (f"SELECT {self._STEP_COLS} FROM agent_goal_steps "
             "WHERE goal_id=? AND kind='batch_item' AND ordinal>? "
             "AND status IN (" + ",".join("?" for _ in vals) + ") "
             "AND (next_wake_at IS NULL OR next_wake_at<=?) "
             "ORDER BY COALESCE(next_wake_at, 0), ordinal LIMIT ?")
        cutoff = time.time() if due_before is None else float(due_before)
        args = [goal_id, int(after_ordinal), *vals, cutoff,
                max(1, min(int(limit), 1000))]
        return [self._step_row(r)
                for r in self._db().execute(q, args).fetchall()]

    def goal_item_status_counts(self, goal_id) -> dict:
        rows = self._db().execute(
            "SELECT status,COUNT(*) FROM agent_goal_steps "
            "WHERE goal_id=? AND kind='batch_item' GROUP BY status",
            (goal_id,)).fetchall()
        return {str(status): int(count) for status, count in rows}

    def count_reserved_slots(self, goal_id) -> int:
        """Capacity actually held by this Goal.

        A crash can leave an item BLOCKED with ``capacity_reserved=1`` when the
        external side effect could not be confirmed. Counting the column (not
        only SUBMITTING/WAITING_SR) keeps that slot reserved across restarts
        instead of silently admitting an extra concurrent SR job.
        """
        row = self._db().execute(
            "SELECT COUNT(*) FROM agent_goal_steps "
            "WHERE goal_id=? AND kind='batch_item' "
            "AND (status IN ('SUBMITTING','WAITING_SR') OR capacity_reserved=1)",
            (goal_id,)).fetchone()
        return int(row[0]) if row else 0

    def claim_goal_monitor(self, goal_id: str, owner: str, *,
                           lease_sec: float = 60,
                           execution_owner: str = "worker") -> Optional[dict]:
        """Lease a PAUSED/CANCELLED batch Goal **without** changing its status.

        PR C keeps the Monitor alive after the user stops the Producer: items
        already accepted by the external scheduler must still converge, and the
        Goal must not be re-claimed by the ordinary worker. The version bump
        only fences monitors; the status stays PAUSED/CANCELLED so no producer
        path can treat it as runnable again.
        """
        with self.worker_transaction() as db:
            now = time.time()
            cur = db.execute(
                "UPDATE agent_goals SET lease_owner=?,lease_token=?,lease_until=?,"
                "version=version+1,updated_at=?,monitor_done=0 "
                "WHERE goal_id=? AND execution_owner=? AND kind='batch' AND status IN ('PAUSED','CANCELLED') "
                "AND (lease_until IS NULL OR lease_until<=?)",
                (owner, uuid.uuid4().hex, now + lease_sec, now,
                 goal_id, execution_owner, now))
            if not cur.rowcount:
                return None
            self._append_goal_event_tx(
                db, goal_id, "goal_claimed", {"owner": owner, "monitor": True})
            return self.get_goal(goal_id)

    def patch_goal_checkpoint(self, goal_id, checkpoint, *, lease_token,
                              expected_version, monitor_done=None,
                              monitor_state=_UNSET, event_type=None,
                              event_payload=None) -> bool:
        """Update Goal bookkeeping without changing status/version.

        Used by the monitor-only path (pause/cancel), which must never look like
        a producer transition. ``monitor_done``/``monitor_state`` are mirrored
        into real columns so list_batch_monitor_goals can filter before LIMIT
        instead of paging through already-converged rows in Python. The event,
        when given, shares this commit.
        """
        with self.worker_transaction() as db:
            now = time.time()
            sets = ["checkpoint=?", "updated_at=?"]
            vals = [json.dumps(checkpoint, ensure_ascii=False), now]
            if monitor_done is not None:
                sets.append("monitor_done=?")
                vals.append(1 if monitor_done else 0)
            if monitor_state is not _UNSET:
                sets.append("monitor_state=?")
                vals.append(monitor_state)
            vals += [goal_id, lease_token, expected_version, now]
            cur = db.execute(
                "UPDATE agent_goals SET " + ", ".join(sets) +
                " WHERE goal_id=? AND lease_token=? AND version=? AND lease_until>?",
                vals)
            if not cur.rowcount:
                return False
            if event_type:
                self._append_goal_event_tx(
                    db, goal_id, event_type, event_payload or {})
            return True

    def list_batch_monitor_goals(self, *, limit: int = 200,
                                 execution_owner: str = "worker"):
        """Paused/cancelled Batch Goals that still need a monitor pass.

        The filter runs in SQL before LIMIT. Skipping finished rows in Python
        after fetching the newest 200 let a large converged control backlog
        starve an older paused Goal that still owns a live external job.
        ``updated_at ASC`` makes every processed row move to the back, so even a
        live backlog larger than ``limit`` rotates instead of starving.
        """
        rows = self._db().execute(
            f"SELECT {self._GOAL_COLS} FROM agent_goals "
            "WHERE kind='batch' AND execution_owner=? AND status IN ('PAUSED','CANCELLED') "
            "AND (monitor_done=0 OR monitor_state IS NULL "
            "     OR monitor_state<>status) "
            "AND (lease_until IS NULL OR lease_until<=?) "
            "ORDER BY updated_at ASC LIMIT ?",
            (execution_owner, time.time(), max(1, int(limit)))).fetchall()
        return [self._goal_row(row) for row in rows]

    def transition_goal_item(self, goal_id, *, step_id, expected_version,
                             status, lease_token, checkpoint=None,
                             error=_UNSET, next_wake_at=_UNSET,
                             verification=_UNSET, external_job_id=_UNSET,
                             capacity_reserved=_UNSET,
                             event_type="item_state_changed",
                             event_payload=None, extra_events=None) -> Optional[dict]:
        """CAS one batch Item and append its events in the same transaction.

        The Goal lease is the fencing token; the Step version is the long-lived
        identity. A stale worker (renewal lost, restart, cancel) returns None
        instead of overwriting the current owner's state.
        """
        valid = {"AWAITING_REVIEW", "REVIEW_REJECTED", "PENDING", "OPENING", "DETECTING", "MASK_READY", "SUBMITTING",
                 "WAITING_SR", "VERIFYING", "SUCCEEDED", "NO_ISSUE", "FAILED",
                 "BLOCKED", "SKIPPED", "RETRY_WAIT"}
        if status not in valid:
            raise ValueError(f"invalid batch item status: {status}")
        with self.worker_transaction() as db:
            now = time.time()
            goal = self.get_goal(goal_id)
            if (not goal or goal["lease_token"] != lease_token
                    or not goal["lease_until"] or goal["lease_until"] <= now):
                raise LeaseLost("batch monitor lost its Goal lease")
            row = db.execute(
                f"SELECT {self._STEP_COLS} FROM agent_goal_steps "
                "WHERE step_id=? AND goal_id=? AND kind='batch_item'",
                (step_id, goal_id)).fetchone()
            if not row:
                return None
            item = self._step_row(row)
            if int(item["version"]) != int(expected_version):
                return None
            cp = dict(item["checkpoint"])
            if checkpoint is not None:
                cp = dict(checkpoint)
            sets = ["status=?", "version=version+1", "updated_at=?"]
            vals = [status, now]
            if checkpoint is not None:
                sets.append("checkpoint=?")
                vals.append(json.dumps(cp, ensure_ascii=False))
            if error is not _UNSET:
                sets.append("error=?"); vals.append(error)
            if verification is not _UNSET:
                sets.append("verification=?")
                vals.append(json.dumps(verification or {}, ensure_ascii=False))
            if external_job_id is not _UNSET:
                sets.append("external_job_id=?"); vals.append(external_job_id)
            if next_wake_at is _UNSET:
                wake = None if status in {
                    "SUCCEEDED", "NO_ISSUE", "FAILED", "SKIPPED"} else item["next_wake_at"]
            else:
                wake = next_wake_at
            sets.append("next_wake_at=?"); vals.append(wake)
            if capacity_reserved is _UNSET:
                reserved = 0 if status in {
                    "SUCCEEDED", "NO_ISSUE", "FAILED", "SKIPPED"} else int(item["capacity_reserved"])
            else:
                reserved = 1 if capacity_reserved else 0
            sets.append("capacity_reserved=?"); vals.append(reserved)
            cur = db.execute(
                "UPDATE agent_goal_steps SET " + ", ".join(sets) +
                " WHERE step_id=? AND version=? AND goal_id=? AND kind='batch_item'",
                (*vals, step_id, int(expected_version), goal_id))
            if not cur.rowcount:
                return None
            payload = {
                "item_id": item["item_id"],
                "item_version": int(expected_version) + 1,
                "attempt": int(cp.get("attempt") or 0),
                "from": item["status"],
                "to": status,
                **(event_payload or {}),
            }
            if goal["execution_owner"] == "local_agent":
                from backend.services.batch_snapshot import item_todo

                payload["todo"] = item_todo(self.get_goal_item(goal_id, item["item_id"]))
            self._append_goal_event_tx(
                db, goal_id, event_type, payload, step_id=step_id)
            for extra_type, extra_payload in (extra_events or ()):
                self._append_goal_event_tx(
                    db, goal_id, extra_type, extra_payload, step_id=step_id)
            # Lifecycle: success keeps a SETTLED row (re-repair by a *newer*
            # confirmed plan is allowed by claim_batch_resource); pre-submit,
            # failed and capacity-free blocked outcomes become RELEASED; an
            # unknown external outcome (BLOCKED + capacity_reserved) stays
            # ACTIVE so nobody else submits the PAN.
            resource_key = (item.get("resource_key")
                            or (cp.get("target_image") or {}).get("image_key"))
            if resource_key:
                if (status in {"SUCCEEDED", "NO_ISSUE"}
                        or (status == "AWAITING_REVIEW" and not reserved
                            and (cp.get("quality_closure") or {}).get("state") != "restore_blocked")):
                    db.execute(
                        "UPDATE batch_resource_locks SET status='SETTLED',"
                        "settled_at=COALESCE(settled_at,?),updated_at=? "
                        "WHERE resource_key=? AND goal_id=? AND item_id=?",
                        (now, now, resource_key, goal_id, item["item_id"]))
                elif (status in {"FAILED", "SKIPPED", "MASK_READY"}
                      or (status == "BLOCKED" and not reserved
                          and (cp.get("quality_closure") or {}).get("state") != "restore_blocked")):
                    db.execute(
                        "UPDATE batch_resource_locks SET status='RELEASED',"
                        "settled_at=NULL,updated_at=? "
                        "WHERE resource_key=? AND goal_id=? AND item_id=?",
                        (now, resource_key, goal_id, item["item_id"]))
        return self.get_goal_item(goal_id, item["item_id"])

    def reserve_item_submission(self, goal_id, *, step_id, expected_version,
                                lease_token, intent_key, intent_args,
                                max_inflight=None, checkpoint=None,
                                tool_name="run_sr") -> Optional[dict]:
        """Atomically check capacity, CAS MASK_READY→SUBMITTING and create the
        Tool Intent that ``submit_run_sr`` will reuse.

        The intent is committed *before* the external side effect, exactly like
        the generic tool boundary. Its key embeds the SR task fingerprint, so a
        crash can look up the same ``sr_tasks`` row instead of re-submitting.
        An existing INTENDED intent is reused; anything further along means the
        external effect may exist and this call refuses to duplicate it.
        """
        with self.worker_transaction() as db:
            now = time.time()
            goal = self.get_goal(goal_id)
            if (not goal or goal["lease_token"] != lease_token
                    or not goal["lease_until"] or goal["lease_until"] <= now):
                raise LeaseLost("batch producer lost its Goal lease")
            row = db.execute(
                f"SELECT {self._STEP_COLS} FROM agent_goal_steps "
                "WHERE step_id=? AND goal_id=? AND kind='batch_item'",
                (step_id, goal_id)).fetchone()
            if not row:
                return None
            item = self._step_row(row)
            if (int(item["version"]) != int(expected_version)
                    or item["status"] != "MASK_READY"):
                return None
            if max_inflight is not None:
                held = db.execute(
                    "SELECT COUNT(*) FROM agent_goal_steps "
                    "WHERE goal_id=? AND kind='batch_item' "
                    "AND (status IN ('SUBMITTING','WAITING_SR') OR capacity_reserved=1)",
                    (goal_id,)).fetchone()[0]
                if int(held) >= int(max_inflight):
                    return None
            existing = self.get_tool_intent(goal_id, intent_key)
            if existing is not None and existing["status"] != "INTENDED":
                # Another attempt already left the intent behind; never attach
                # a second external submission to it.
                return None
            intent = existing or self.create_tool_intent(
                goal_id=goal_id, step_id=step_id, tool_name=tool_name,
                args=intent_args, idempotency_key=intent_key,
                side_effect_class="RECONCILE_REQUIRED",
                replay_policy="RECONCILE_BEFORE_REPLAY")
            cp = dict(checkpoint if checkpoint is not None else item["checkpoint"])
            cp["attempt"] = int(cp.get("attempt") or 0) + 1
            cp["intent_key"] = intent_key
            cp["submitted_at"] = now
            cur = db.execute(
                "UPDATE agent_goal_steps SET status='SUBMITTING',"
                "version=version+1,checkpoint=?,capacity_reserved=1,"
                "updated_at=?,next_wake_at=? "
                "WHERE step_id=? AND version=? AND goal_id=? AND kind='batch_item'",
                (json.dumps(cp, ensure_ascii=False), now, now, step_id,
                 int(expected_version), goal_id))
            if not cur.rowcount:
                return None
            payload = {
                "item_id": item["item_id"],
                "item_version": int(expected_version) + 1,
                "attempt": cp["attempt"],
                "from": "MASK_READY",
                "to": "SUBMITTING",
            }
            self._append_goal_event_tx(
                db, goal_id, "item_state_changed", payload, step_id=step_id)
            self._append_goal_event_tx(
                db, goal_id, "sr_submission_reserved",
                {"item_id": item["item_id"], "intent_key": intent_key,
                 "fingerprint": cp.get("sr_fingerprint"),
                 "attempt": cp["attempt"]}, step_id=step_id)
        return {"item": self.get_goal_item(goal_id, item["item_id"]),
                "intent": self.get_tool_intent(goal_id, intent_key)}

    def create_batch_goal(self, *, title: str, request_key: str,
                          content_sha256: str, checkpoint: dict, items: list[dict],
                          session_id: Optional[str] = None,
                          max_rounds: int = 20,
                          max_model_calls: int = 0,
                          execution_owner: str = "worker") -> dict:
        """Create one Goal and all Item Steps in a single fenced transaction.

        ``content_sha256`` covers the frozen manifest plus the exclusions that
        produced these items. Reusing the request key with the same content
        returns the existing Goal; different content is a conflict. A crash
        therefore leaves either the whole batch or no runnable Goal — never a
        Goal with a partial Item set.
        """
        if execution_owner not in {"worker", "local_agent"}:
            raise ValueError("invalid batch execution owner")
        if not isinstance(request_key, str) or not request_key.strip():
            raise ValueError("batch request key is required")
        if not isinstance(content_sha256, str) or not content_sha256:
            raise ValueError("batch content hash is required")
        if not items:
            raise ValueError("batch must contain at least one item")
        ordinals = [int(item["ordinal"]) for item in items]
        if sorted(ordinals) != list(range(1, len(items) + 1)):
            raise ValueError("batch item ordinals must be contiguous from 1")
        if not isinstance(checkpoint, dict):
            raise ValueError("batch checkpoint must be an object")
        now = time.time(); gid = uuid.uuid4().hex
        db = self._db(); db.execute("BEGIN IMMEDIATE")
        try:
            old = self.get_goal_by_request_key(request_key)
            if old:
                old_cp = old.get("checkpoint") or {}
                if old_cp.get("batch_content_sha256") != content_sha256:
                    raise BatchConflict(
                        "Idempotency-Key was already used for different batch content")
                db.rollback()
                return old
            cp = {**checkpoint, "batch_content_sha256": content_sha256}
            db.execute(
                f"INSERT INTO agent_goals ({self._GOAL_COLS}) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (gid, session_id, request_key, title, "QUEUED", "dispatching",
                 json.dumps(cp, ensure_ascii=False), 0, None, None, now,
                 max(1, int(max_rounds)), 0, max(0, int(max_model_calls)), 0,
                 None, now, now, None, None, "batch", 0, None, execution_owner))
            for item in items:
                item_status = str(item.get("status") or "PENDING")
                # MASK_READY is the manual-mask entry: the operator's saved
                # mask was verified and copied into the artifact root before
                # the Goal was created, so the normal Producer picks it up at
                # the submit-preparation step and never runs a detector.
                if item_status not in {"PENDING", "SKIPPED", "MASK_READY"}:
                    raise ValueError(f"invalid batch item status: {item_status}")
                db.execute(
                    "INSERT INTO agent_goal_steps(step_id,goal_id,ordinal,name,status,"
                    "verification,error,created_at,updated_at,kind,item_id,checkpoint,"
                    "version,resource_key,next_wake_at) "
                    "VALUES (?,?,?,?,?,'{}',NULL,?,?, 'batch_item',?,?,0,?,?)",
                    (uuid.uuid4().hex, gid, int(item["ordinal"]),
                     str(item.get("name") or item.get("item_id") or ""),
                     item_status, now, now, item.get("item_id"),
                     json.dumps(item.get("checkpoint") or {}, ensure_ascii=False),
                     item.get("resource_key"), item.get("next_wake_at", now)))
            self._append_goal_event_tx(
                db, gid, "batch_goal_created",
                {"items": len(items),
                 "pending": sum(1 for i in items if i.get("status", "PENDING") == "PENDING"),
                 "skipped": sum(1 for i in items if i.get("status") == "SKIPPED"),
                 "manifest_ref": cp.get("manifest_ref")})
            db.commit()
        except Exception:
            db.rollback(); raise
        return self.get_goal(gid)

    def put_goal_step(self, goal_id, *, ordinal: int, name: str, status="PENDING", tool_name=None):
        sid=uuid.uuid4().hex; now=time.time(); db=self._db()
        db.execute("INSERT INTO agent_goal_steps(step_id,goal_id,ordinal,name,status,tool_name,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(goal_id,ordinal) DO UPDATE SET name=excluded.name,status=excluded.status,tool_name=excluded.tool_name,updated_at=excluded.updated_at",(sid,goal_id,int(ordinal),name,status,tool_name,now,now)); db.commit()
        return next((x for x in self.list_goal_steps(goal_id) if x["ordinal"]==int(ordinal)),None)


# Cover the actual write boundary, including session/trajectory/SR writes made
# indirectly by tools. Ordinary chat calls retain their existing API.
for _name in (
    "create_session", "set_session_status", "append_message", "append_llm_usage",
    "create_agent_run", "interrupt_open_agent_runs", "finish_agent_run",
    "append_trajectory_event", "set_goal_session", "append_goal_event",
    "transition_goal", "create_tool_intent", "update_tool_intent", "put_goal_step",
    "put_sr_task", "update_sr_task_job", "set_sr_task_state", "complete_verified_goal",
    "create_batch_goal", "transition_goal_item", "reserve_item_submission",
    "patch_goal_checkpoint", "arm_goal", "upsert_repair_plan",
    "confirm_repair_plan", "bind_repair_plan_goal", "update_repair_plan_status",
    "claim_batch_resource", "release_batch_resource",
):
    setattr(Store, _name, _fenced_write(getattr(Store, _name)))
