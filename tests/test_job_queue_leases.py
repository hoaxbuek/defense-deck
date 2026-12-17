"""共享 SQLite 任务队列：原子领取、租约/心跳、过期接管与旧结果隔离。"""

import sqlite3
import threading
import time

import pytest
from fastapi.testclient import TestClient

from paperstage.app import web
from paperstage.workflow.jobs import JobManager
from paperstage.workflow.metrics import JobMetrics


def _row(path, project_id: str) -> dict:
    with sqlite3.connect(path) as db:
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT * FROM jobs WHERE project_id=?", (project_id,)).fetchone()
    assert row is not None
    return dict(row)


def test_two_managers_claim_same_queued_job_only_once(tmp_path):
    path = tmp_path / "jobs.sqlite3"
    first = JobManager(path, worker_id="worker-a", lease_seconds=30)
    second = JobManager(path, worker_id="worker-b", lease_seconds=30)
    job = first.start("project-one", "outline")

    claimed = first._claim()
    assert claimed is not None and claimed[0].job_id == job.job_id
    assert first._claim_local.claim is not None
    assert second._claim() is None
    assert second._claim_local.claim is None

    row = _row(path, "project-one")
    assert row["status"] == "running"
    assert row["worker_id"] == "worker-a"
    assert row["claim_id"] == first._claim_local.claim[1]
    assert row["attempts"] == 1
    assert row["lease_expires_at"] > time.time()


def test_concurrent_claims_across_two_managers_never_duplicate(tmp_path):
    path = tmp_path / "jobs.sqlite3"
    managers = [
        JobManager(path, worker_id="worker-a", lease_seconds=30),
        JobManager(path, worker_id="worker-b", lease_seconds=30),
    ]
    project_ids = [f"project-{index}" for index in range(8)]
    jobs = {project_id: managers[0].start(project_id, "outline") for project_id in project_ids}
    claimed: dict[str, list[str]] = {"worker-a": [], "worker-b": []}
    errors: list[BaseException] = []
    barrier = threading.Barrier(2)

    def drain(manager: JobManager, name: str):
        try:
            barrier.wait(timeout=5)
            while True:
                result = manager._claim()
                if result is None:
                    return
                claimed[name].append(result[0].job_id)
        except BaseException as exc:  # noqa: BLE001 - 在线程里收集断言
            errors.append(exc)

    threads = [
        threading.Thread(target=drain, args=(managers[0], "worker-a")),
        threading.Thread(target=drain, args=(managers[1], "worker-b")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(8)
    assert not errors
    all_claimed = claimed["worker-a"] + claimed["worker-b"]
    assert sorted(all_claimed) == sorted(job.job_id for job in jobs.values())
    assert len(all_claimed) == len(set(all_claimed)) == len(project_ids)

    with sqlite3.connect(path) as db:
        rows = db.execute(
            "SELECT project_id, status, worker_id, claim_id, attempts FROM jobs"
        ).fetchall()
    assert all(row[1] == "running" and row[2] in {"worker-a", "worker-b"} for row in rows)
    assert all(row[3] and row[4] == 1 for row in rows)


def test_two_managers_workers_execute_job_once(tmp_path):
    path = tmp_path / "jobs.sqlite3"
    first = JobManager(path, worker_id="worker-a", lease_seconds=5, poll_interval=0.03)
    second = JobManager(path, worker_id="worker-b", lease_seconds=5, poll_interval=0.03)
    job = first.start("project-shared", "generate")
    executions: list[tuple[str, str]] = []
    lock = threading.Lock()

    def handle(name: str):
        def run(state, payload):
            with lock:
                executions.append((name, state.job_id))
            time.sleep(0.15)
        return run

    with first.workers(handle("a"), 1, recover_running=False):
        with second.workers(handle("b"), 1, recover_running=False):
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                state = second.get("project-shared")
                if state is not None and state.status in {"completed", "failed"}:
                    break
                time.sleep(0.03)

    state = first.get("project-shared")
    assert state is not None and state.status == "completed", state
    assert executions in ([("a", job.job_id)], [("b", job.job_id)])
    row = _row(path, "project-shared")
    assert row["attempts"] == 1
    assert row["worker_id"] in {"worker-a", "worker-b"}


def test_expired_lease_is_reclaimed_and_stale_finish_ignored(tmp_path):
    path = tmp_path / "jobs.sqlite3"
    old = JobManager(path, worker_id="worker-old", lease_seconds=0.1)
    new = JobManager(path, worker_id="worker-new", lease_seconds=30)
    job = old.start("project-stale", "generate")

    first = old._claim()
    assert first is not None
    first_claim = old._claim_local.claim[1]
    # 租约还没过期时，另一个管理器不能抢走。
    assert new._claim() is None

    with sqlite3.connect(path) as db:
        db.execute(
            "UPDATE jobs SET lease_expires_at=? WHERE project_id=?",
            (time.time() - 5, "project-stale"),
        )

    second = new._claim()
    assert second is not None and second[0].job_id == job.job_id
    second_claim = new._claim_local.claim[1]
    row = _row(path, "project-stale")
    assert row["status"] == "running"
    assert row["worker_id"] == "worker-new"
    assert row["claim_id"] == second_claim
    assert row["attempts"] == 2

    # 旧执行者恢复后写回结果：租约/claim 已不匹配，必须被忽略。
    old._finish(first[0], JobMetrics(), "completed", "完成", "", claim_id=first_claim)
    still_running = new.get("project-stale")
    assert still_running is not None
    assert still_running.status == "running"
    assert still_running.message == "开始执行"

    new._finish(second[0], JobMetrics(), "completed", "完成", "", claim_id=second_claim)
    finished = new.get("project-stale")
    assert finished is not None
    assert finished.status == "completed"
    assert finished.error == ""


def test_heartbeat_keeps_lease_alive_for_long_running_job(tmp_path):
    path = tmp_path / "jobs.sqlite3"
    manager = JobManager(
        path, worker_id="worker-heartbeat", lease_seconds=0.15, poll_interval=0.03
    )
    other = JobManager(path, worker_id="worker-other", lease_seconds=5)
    started = threading.Event()
    release = threading.Event()

    def handle(state, payload):
        started.set()
        if not release.wait(5):
            raise TimeoutError("等待测试释放任务超时")

    manager.start("project-long", "generate")
    with manager.workers(handle, 1, recover_running=False):
        assert started.wait(3)
        # 超过初始租约时长，心跳应已多次续租，其他管理器不能接管。
        time.sleep(0.45)
        assert other._claim() is None
        assert _row(path, "project-long")["lease_expires_at"] > time.time()
        release.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            state = manager.get("project-long")
            if state is not None and state.status == "completed":
                break
            time.sleep(0.02)
    finished = manager.get("project-long")
    assert finished is not None and finished.status == "completed"


def test_recover_running_is_opt_in_for_shared_queue(tmp_path):
    path = tmp_path / "jobs.sqlite3"
    first = JobManager(path, worker_id="worker-a", lease_seconds=30)
    first.start("project-recover", "outline")
    claimed = first._claim()
    assert claimed is not None
    assert first._claim_local.claim is not None
    second = JobManager(path, worker_id="worker-b", lease_seconds=30)
    # 默认不重置其他管理器的 running 任务。
    assert second._claim() is None
    second._recover_running()
    row = _row(path, "project-recover")
    assert row["status"] == "queued"
    assert row["worker_id"] == ""
    assert row["claim_id"] == ""
    assert row["lease_expires_at"] == 0
    assert row["started_at"] == ""
    recovered = second._claim()
    assert recovered is not None and recovered[0].job_id == claimed[0].job_id


def test_shared_queue_web_processes_can_share_data_root(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
    monkeypatch.setenv("PAPERSTAGE_WEB_SHARED_QUEUE", "1")
    monkeypatch.setenv("PAPERSTAGE_WEB_WORKERS", "1")
    monkeypatch.setattr(web.app.state, "signer", None)
    first_manager = None
    second_manager = None
    with TestClient(web.app) as first:
        first_manager = web.app.state.jobs
        with TestClient(web.app) as second:
            second_manager = web.app.state.jobs
            assert first.get("/api/health").status_code == 200
            assert second.get("/api/health").status_code == 200
            assert first_manager.worker_id != second_manager.worker_id
    assert first_manager is not None and second_manager is not None
