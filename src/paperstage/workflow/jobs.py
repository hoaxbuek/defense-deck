import json
import logging
import os
import socket
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from threading import Condition, Event, Lock, local
from typing import Callable
from uuid import uuid4

from .fencing import LeaseLostError, guarded_writes
from .metrics import JobMetrics, current_metrics


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _env_seconds(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


@dataclass(frozen=True)
class JobState:
    job_id: str
    project_id: str
    kind: str
    status: str = "queued"
    message: str = "排队中"
    phase: str = ""
    error: str = ""
    queued_at: str = field(default_factory=_now)
    started_at: str = ""
    finished_at: str = ""
    metrics: dict | None = None

    def as_dict(self) -> dict:
        return asdict(self)


class JobManager:
    """SQLite 任务队列：单进程内线程池，或由多个进程/管理器共享同一队列。

    并发安全依赖：
    - 每次领取在 `BEGIN IMMEDIATE` 事务里原子更新一条 queued（或租约过期的
      running）任务，只有一个 worker 能拿到；
    - 领取时写入 worker_id、claim_id 和 lease_expires_at，执行期间由心跳线程续租；
    - 完成/失败回写必须匹配自己的 claim_id，租约失效后的过期结果不会覆盖新执行；
    - 默认 `workers(..., recover_running=False)` 不重置其他管理器正在执行的任务，
      只有显式开启或服务独占数据目录时才在启动时把 running 重新排队。
    """

    def __init__(
        self,
        path: Path,
        *,
        worker_id: str | None = None,
        lease_seconds: float | None = None,
        poll_interval: float | None = None,
        max_attempts: int | None = None,
    ):
        self.path = path
        self.worker_id = worker_id or f"{socket.gethostname()}:{os.getpid()}:{uuid4().hex[:8]}"
        self.lease_seconds = (
            lease_seconds if lease_seconds is not None
            else _env_seconds("PAPERSTAGE_JOB_LEASE_SECONDS", 30.0)
        )
        self.max_attempts = (
            max_attempts if max_attempts is not None
            else _env_int("PAPERSTAGE_JOB_MAX_ATTEMPTS", 3)
        )
        self.heartbeat_interval = max(0.01, self.lease_seconds / 3)
        self.poll_interval = (
            poll_interval if poll_interval is not None
            else min(1.0, _env_seconds("PAPERSTAGE_JOB_POLL_SECONDS", 0.25))
        )
        self._wake = Condition()
        self._stopping = False
        self._claim_local = local()
        self._active_claims: dict[str, str] = {}
        self._active_lock = Lock()
        with self._db() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("""
                CREATE TABLE IF NOT EXISTS jobs (
                    project_id TEXT PRIMARY KEY, job_id TEXT NOT NULL UNIQUE,
                    kind TEXT NOT NULL, status TEXT NOT NULL, message TEXT NOT NULL,
                    phase TEXT NOT NULL, error TEXT NOT NULL,
                    queued_at TEXT NOT NULL, started_at TEXT NOT NULL, finished_at TEXT NOT NULL,
                    payload TEXT NOT NULL, metrics TEXT
                )
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}
            if "metrics" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN metrics TEXT")
            # 多进程共享队列的租约字段；旧库启动时自动补齐。
            for column in (
                "worker_id TEXT NOT NULL DEFAULT ''",
                "claim_id TEXT NOT NULL DEFAULT ''",
                "lease_expires_at REAL NOT NULL DEFAULT 0",
                "attempts INTEGER NOT NULL DEFAULT 0",
            ):
                if column.split()[0] not in columns:
                    db.execute(f"ALTER TABLE jobs ADD COLUMN {column}")
            db.execute("CREATE INDEX IF NOT EXISTS jobs_pending ON jobs(status, queued_at, project_id)")

    @contextmanager
    def _db(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA busy_timeout = 5000")
            yield db

    def start(self, project_id: str, kind: str, payload: dict | None = None) -> JobState:
        job = JobState(uuid4().hex, project_id, kind)
        with self._wake:
            if self._stopping:
                raise RuntimeError("任务服务正在关闭，请稍后重试")
            with self._db() as db:
                saved = db.execute("""
                    INSERT INTO jobs (
                        project_id, job_id, kind, status, message, phase,
                        error, queued_at, started_at, finished_at, payload,
                        worker_id, claim_id, lease_expires_at, attempts
                    ) VALUES (
                        :project_id, :job_id, :kind, :status, :message, :phase,
                        :error, :queued_at, :started_at, :finished_at, :payload,
                        '', '', 0, 0
                    )
                    ON CONFLICT(project_id) DO UPDATE SET
                        job_id=excluded.job_id, kind=excluded.kind, status=excluded.status,
                        message=excluded.message, phase=excluded.phase, error=excluded.error,
                        queued_at=excluded.queued_at, started_at=excluded.started_at,
                        finished_at=excluded.finished_at, payload=excluded.payload, metrics=NULL,
                        worker_id='', claim_id='', lease_expires_at=0, attempts=0
                    WHERE jobs.status NOT IN ('queued', 'running')
                """, {**job.as_dict(), "payload": json.dumps(payload or {}, ensure_ascii=False)})
                if saved.rowcount != 1:
                    raise RuntimeError("该项目已有任务在运行")
            self._wake.notify()
        return job

    def cancel(self, project_id: str) -> bool:
        """取消排队或执行中的任务。

        执行中的任务靠作废 claim_id 打断：下一次进度更新或项目写入会抛
        LeaseLostError，过期执行者随即停止且不会回写结果。
        """
        with self._db() as db:
            cursor = db.execute(
                "UPDATE jobs SET status='cancelled', message='已取消', finished_at=?, "
                "worker_id='', claim_id='', lease_expires_at=0, payload='{}' "
                "WHERE project_id=? AND status IN ('queued', 'running')",
                (_now(), project_id),
            )
        return cursor.rowcount == 1

    def forget(self, project_id: str) -> bool:
        """删除项目的任务记录。仍在排队或执行时不动，返回是否可以删除。"""
        with self._db() as db:
            row = db.execute(
                "SELECT status FROM jobs WHERE project_id=?", (project_id,)
            ).fetchone()
            if row is None:
                return True
            if row["status"] in {"queued", "running"}:
                return False
            db.execute("DELETE FROM jobs WHERE project_id=?", (project_id,))
        return True

    def get(self, project_id: str) -> JobState | None:
        with self._db() as db:
            row = db.execute("""
                SELECT job_id, project_id, kind, status, message, phase, error,
                       queued_at, started_at, finished_at, metrics
                FROM jobs WHERE project_id=?
            """, (project_id,)).fetchone()
        if row is None:
            return None
        fields = dict(row)
        fields["metrics"] = json.loads(fields["metrics"]) if fields["metrics"] else None
        return JobState(**fields)

    def update(self, project_id: str, message: str, phase: str) -> None:
        if metrics := current_metrics.get():
            metrics.set_phase(phase)
        active = getattr(self._claim_local, "claim", None)
        with self._db() as db:
            if active:
                job_id, claim_id = active
                cursor = db.execute(
                    "UPDATE jobs SET message=?, phase=? "
                    "WHERE project_id=? AND job_id=? AND claim_id=? AND status='running' AND lease_expires_at > ?",
                    (message, phase, project_id, job_id, claim_id, time.time()),
                )
                if cursor.rowcount != 1:
                    raise LeaseLostError("任务租约已失效，停止更新执行状态")
            else:
                db.execute(
                    "UPDATE jobs SET message=?, phase=? WHERE project_id=? AND status='running'",
                    (message, phase, project_id),
                )

    def owns_claim(self, claim_id: str) -> bool:
        if not claim_id:
            return False
        with self._db() as db:
            row = db.execute(
                "SELECT 1 FROM jobs WHERE claim_id=? AND status='running' AND lease_expires_at > ? LIMIT 1",
                (claim_id, time.time()),
            ).fetchone()
        return row is not None

    @contextmanager
    def claim_guard(self, claim_id: str):
        def assert_owned() -> None:
            if not self.owns_claim(claim_id):
                raise LeaseLostError("任务租约已被接管或已过期，拒绝写入项目副作用")

        with guarded_writes(assert_owned):
            yield

    @contextmanager
    def workers(
        self,
        handle: Callable[[JobState, dict], None],
        count: int,
        *,
        recover_running: bool = False,
    ):
        """启动工作线程并定期刷新本管理器持有任务的租约。

        `recover_running=True` 只在独占数据目录（例如单服务进程重启）时使用：
        它会把上次进程遗留的 running 立刻改回 queued。多个管理器共享队列时保持
        False，让崩溃任务等租约过期后被任意 worker 接管，避免打断其他进程。
        """
        if recover_running:
            self._recover_running()
        stop_heartbeat = Event()
        heartbeat = threading.Thread(
            target=self._heartbeat_loop,
            args=(stop_heartbeat,),
            name="paperstage-heartbeat",
            daemon=True,
        )
        heartbeat.start()
        try:
            with ThreadPoolExecutor(max_workers=count, thread_name_prefix="paperstage") as executor:
                try:
                    for _ in range(count):
                        executor.submit(self._supervise, handle)
                    yield
                finally:
                    with self._wake:
                        self._stopping = True
                        self._wake.notify_all()
        finally:
            stop_heartbeat.set()
            heartbeat.join(timeout=max(1.0, self.heartbeat_interval * 4))

    def _recover_running(self) -> None:
        with self._db() as db:
            db.execute("""
                UPDATE jobs SET status='queued', message='服务重启，等待恢复', started_at='',
                    worker_id='', claim_id='', lease_expires_at=0
                WHERE status='running'
            """)

    def heartbeat_once(self) -> None:
        with self._active_lock:
            claim_ids = list(self._active_claims)
        if not claim_ids:
            return
        expires = time.time() + self.lease_seconds
        try:
            with self._db() as db:
                for claim_id in claim_ids:
                    db.execute(
                        "UPDATE jobs SET lease_expires_at=? "
                        "WHERE claim_id=? AND worker_id=? AND status='running'",
                        (expires, claim_id, self.worker_id),
                    )
        except sqlite3.Error:
            logging.getLogger(__name__).warning("刷新 PaperStage 任务租约失败", exc_info=True)

    def _heartbeat_loop(self, stop: Event) -> None:
        while not stop.wait(self.heartbeat_interval):
            self.heartbeat_once()

    def _claim(self):
        self._claim_local.claim = None
        claim_id = uuid4().hex
        now = time.time()
        lease = now + self.lease_seconds
        with self._db() as db:
            # BEGIN IMMEDIATE 先拿写锁，多个进程同时领取时严格串行。
            db.execute("BEGIN IMMEDIATE")
            # 租约反复过期的任务不再无限接管：达到上限就标成失败，保留错误原因。
            db.execute("""
                UPDATE jobs SET status='failed', message='重试次数用尽', error=?, finished_at=?,
                    worker_id='', claim_id='', lease_expires_at=0
                WHERE attempts >= ?
                  AND (status='queued'
                       OR (status='running' AND (lease_expires_at <= 0 OR lease_expires_at < ?)))
            """, (
                f"任务连续 {self.max_attempts} 次未能完成（租约过期），已停止重试",
                _now(),
                self.max_attempts,
                now,
            ))
            row = db.execute("""
                UPDATE jobs SET status='running', message='开始执行', started_at=?,
                    worker_id=?, claim_id=?, lease_expires_at=?, attempts=attempts + 1
                WHERE project_id = (
                    SELECT project_id FROM jobs
                    WHERE (status='queued'
                           OR (status='running' AND (lease_expires_at <= 0 OR lease_expires_at < ?)))
                      AND attempts < ?
                    ORDER BY CASE WHEN status='queued' THEN 0 ELSE 1 END, queued_at, project_id
                    LIMIT 1
                )
                RETURNING *
            """, (_now(), self.worker_id, claim_id, lease, now, self.max_attempts)).fetchone()
        if row is None:
            return None
        fields = dict(row)
        payload = fields["payload"]
        metrics = fields.get("metrics")
        state = JobState(
            job_id=fields["job_id"],
            project_id=fields["project_id"],
            kind=fields["kind"],
            status=fields["status"],
            message=fields["message"],
            phase=fields["phase"],
            error=fields["error"],
            queued_at=fields["queued_at"],
            started_at=fields["started_at"],
            finished_at=fields["finished_at"],
            metrics=json.loads(metrics) if metrics else None,
        )
        self._claim_local.claim = (state.job_id, claim_id)
        return state, payload

    def _supervise(self, handle):
        # A worker that loses its loop would silently shrink the pool, so restart it.
        while not self._stopping:
            try:
                self._work(handle)
                return
            except Exception:
                logging.getLogger(__name__).exception("PaperStage worker restarted")

    def _work(self, handle):
        retry_delay = 0.2
        while True:
            with self._wake:
                if self._stopping:
                    return
                try:
                    claimed = self._claim()
                except Exception:
                    logging.getLogger(__name__).exception("无法领取 PaperStage 任务")
                    self._wake.wait(timeout=retry_delay)
                    retry_delay = min(retry_delay * 2, 5)
                    continue
                retry_delay = 0.2
                if claimed is None:
                    # 跨进程启动的新任务不会唤醒本地 Condition，定时轮询兜底。
                    self._wake.wait(timeout=self.poll_interval)
                    continue
            job, payload = claimed
            current = getattr(self._claim_local, "claim", None)
            claim_id = current[1] if current and current[0] == job.job_id else ""
            if claim_id:
                with self._active_lock:
                    self._active_claims[claim_id] = job.job_id
            metrics = JobMetrics()
            token = current_metrics.set(metrics)
            lease_lost = False
            try:
                if claim_id:
                    with self.claim_guard(claim_id):
                        handle(job, json.loads(payload))
                else:
                    handle(job, json.loads(payload))
            except LeaseLostError:
                lease_lost = True
                logging.getLogger(__name__).info(
                    "PaperStage job %s 租约失效，已停止过期执行者的项目写入", job.job_id
                )
            except Exception as exc:
                status, message, error = "failed", "执行失败", str(exc)
                logging.getLogger(__name__).exception("PaperStage job %s failed", job.job_id)
            else:
                status, message, error = "completed", "完成", ""
            finally:
                current_metrics.reset(token)
            try:
                if not lease_lost:
                    self._finish(job, metrics, status, message, error, claim_id=claim_id)
            finally:
                if claim_id:
                    with self._active_lock:
                        self._active_claims.pop(claim_id, None)
                self._claim_local.claim = None

    def _finish(
        self,
        job: JobState,
        metrics: JobMetrics,
        status: str,
        message: str,
        error: str,
        *,
        claim_id: str = "",
    ) -> None:
        summary = metrics.snapshot()
        try:
            summary["queue_wait_ms"] = round((datetime.fromisoformat(job.started_at)
                                              - datetime.fromisoformat(job.queued_at)).total_seconds()*1000, 2)
        except (TypeError, ValueError):
            summary["queue_wait_ms"] = None
        encoded = json.dumps(summary)
        retry_delay = 0.2
        while True:
            try:
                with self._db() as db:
                    if claim_id:
                        cursor = db.execute(
                            "UPDATE jobs SET status=?, message=?, error=?, finished_at=?, payload='{}', metrics=? "
                            "WHERE job_id=? AND claim_id=? AND status='running'",
                            (status, message, error, _now(), encoded, job.job_id, claim_id),
                        )
                        if cursor.rowcount == 0:
                            logging.getLogger(__name__).warning(
                                "PaperStage job %s 的租约已失效，忽略过期执行结果", job.job_id
                            )
                            return
                    else:
                        db.execute(
                            "UPDATE jobs SET status=?, message=?, error=?, finished_at=?, payload='{}', metrics=? WHERE job_id=?",
                            (status, message, error, _now(), encoded, job.job_id),
                        )
                return
            except sqlite3.Error:
                logging.getLogger(__name__).exception("写入 PaperStage 任务状态失败：%s", job.job_id)
                # Preserve the outcome until SQLite recovers or the service shuts down.
                with self._wake:
                    if self._wake.wait_for(lambda: self._stopping, timeout=retry_delay):
                        return
                retry_delay = min(retry_delay * 2, 5)
