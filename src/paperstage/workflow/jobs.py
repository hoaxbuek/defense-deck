import json
import logging
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from threading import Condition
from typing import Callable
from uuid import uuid4

from .metrics import JobMetrics, current_metrics


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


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
    """Local SQLite queue with one service process and a bounded worker pool."""

    def __init__(self, path: Path):
        self.path = path
        self._wake = Condition()
        self._stopping = False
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
            if "metrics" not in {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}:
                db.execute("ALTER TABLE jobs ADD COLUMN metrics TEXT")
            db.execute("CREATE INDEX IF NOT EXISTS jobs_pending ON jobs(status, queued_at, project_id)")

    @contextmanager
    def _db(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.row_factory = sqlite3.Row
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
                        error, queued_at, started_at, finished_at, payload
                    ) VALUES (
                        :project_id, :job_id, :kind, :status, :message, :phase,
                        :error, :queued_at, :started_at, :finished_at, :payload
                    )
                    ON CONFLICT(project_id) DO UPDATE SET
                        job_id=excluded.job_id, kind=excluded.kind, status=excluded.status,
                        message=excluded.message, phase=excluded.phase, error=excluded.error,
                        queued_at=excluded.queued_at, started_at=excluded.started_at,
                        finished_at=excluded.finished_at, payload=excluded.payload, metrics=NULL
                    WHERE jobs.status NOT IN ('queued', 'running')
                """, {**job.as_dict(), "payload": json.dumps(payload or {}, ensure_ascii=False)})
                if saved.rowcount != 1:
                    raise RuntimeError("该项目已有任务在运行")
            self._wake.notify()
        return job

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
        with self._db() as db:
            db.execute(
                "UPDATE jobs SET message=?, phase=? WHERE project_id=? AND status='running'",
                (message, phase, project_id),
            )

    @contextmanager
    def workers(self, handle: Callable[[JobState, dict], None], count: int):
        # The caller owns the workspace lock throughout worker startup and shutdown.
        with self._db() as db:
            db.execute("""
                UPDATE jobs SET status='queued', message='服务重启，等待恢复', started_at=''
                WHERE status='running'
            """)
        with ThreadPoolExecutor(max_workers=count, thread_name_prefix="paperstage") as executor:
            try:
                for _ in range(count):
                    executor.submit(self._supervise, handle)
                yield
            finally:
                with self._wake:
                    self._stopping = True
                    self._wake.notify_all()

    def _claim(self):
        with self._db() as db:
            row = db.execute("""
                UPDATE jobs SET status='running', message='开始执行', started_at=?
                WHERE project_id = (
                    SELECT project_id FROM jobs WHERE status='queued' ORDER BY queued_at, project_id LIMIT 1
                )
                RETURNING *
            """, (_now(),)).fetchone()
        if row is None:
            return None
        fields = dict(row)
        payload = fields.pop("payload")
        return JobState(**fields), payload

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
                    self._wake.wait()
                    continue
            job, payload = claimed
            metrics = JobMetrics()
            token = current_metrics.set(metrics)
            try:
                handle(job, json.loads(payload))
            except Exception as exc:
                status, message, error = "failed", "执行失败", str(exc)
                logging.getLogger(__name__).exception("PaperStage job %s failed", job.job_id)
            else:
                status, message, error = "completed", "完成", ""
            finally:
                current_metrics.reset(token)
            self._finish(job, metrics, status, message, error)

    def _finish(self, job: JobState, metrics: JobMetrics, status: str, message: str, error: str) -> None:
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
