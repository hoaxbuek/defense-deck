"""共享 SQLite 任务队列：原子领取、租约/心跳、过期接管与旧结果隔离。"""

import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context

import pytest
from fastapi.testclient import TestClient

from paperstage.app import web
from paperstage.fixtures.demo import build_demo_project
from paperstage.workflow.fencing import LeaseLostError, check_write_guard, guarded_writes
from paperstage.workflow.jobs import JobManager
from paperstage.workflow.metrics import JobMetrics
from paperstage.workflow.store import ProjectStore, write_json_atomic
from paperstage.features.writing.checkpoint import WritingCheckpoint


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


def test_write_guard_covers_store_atomic_json_checkpoint_and_child_threads(tmp_path):
    active = True

    def guard():
        if not active:
            raise LeaseLostError("expired")

    project_path = tmp_path / "project.json"
    store = ProjectStore(project_path)
    original = build_demo_project()
    store.save(original)
    before = project_path.read_bytes()

    checkpoint_path = tmp_path / "work.writing.json"
    write_json_atomic(checkpoint_path, {"version": 2, "results": {"S01": {}}})
    checkpoint = WritingCheckpoint(checkpoint_path, {"a": 1})
    other_path = tmp_path / "snapshot.json"

    with guarded_writes(guard):
        active = False
        changed = original.model_copy(update={"output_language": "en"})
        with pytest.raises(LeaseLostError):
            store.save(changed)
        with pytest.raises(LeaseLostError):
            store.update(lambda item: item.model_copy(update={"output_language": "en"}))
        with pytest.raises(LeaseLostError):
            write_json_atomic(other_path, {"stale": True})
        with pytest.raises(LeaseLostError):
            checkpoint.finish()
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(copy_context().run, write_json_atomic, other_path, {"child": True})
            with pytest.raises(LeaseLostError):
                future.result(timeout=5)

    assert project_path.read_bytes() == before
    assert checkpoint_path.is_file()
    assert not other_path.exists()


def test_stale_worker_cannot_write_project_after_takeover(tmp_path):
    db_path = tmp_path / "jobs.sqlite3"
    project_path = tmp_path / "project.json"
    original = build_demo_project()
    ProjectStore(project_path).save(original)
    stale_path = tmp_path / "stale-output.json"

    old = JobManager(db_path, worker_id="worker-old", lease_seconds=30, poll_interval=0.02)
    new = JobManager(db_path, worker_id="worker-new", lease_seconds=30)
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    errors = []

    def old_handle(state, payload):
        try:
            started.set()
            release.wait(5)
            try:
                stale = original.model_copy(update={"output_language": "en"})
                ProjectStore(project_path).save(stale)
                errors.append("stale project.json write succeeded")
            except LeaseLostError:
                pass
            try:
                write_json_atomic(stale_path, {"stale": True})
                errors.append("stale atomic write succeeded")
            except LeaseLostError:
                pass
        finally:
            finished.set()

    job = old.start("project-takeover", "generate")
    with old.workers(old_handle, 1, recover_running=False):
        assert started.wait(5)
        old_claim = _row(db_path, "project-takeover")["claim_id"]
        with old._active_lock:
            old._active_claims.clear()
        with sqlite3.connect(db_path) as db:
            db.execute("UPDATE jobs SET lease_expires_at=? WHERE project_id=?",
                       (time.time() - 5, "project-takeover"))
        claimed = new._claim()
        assert claimed is not None and claimed[0].job_id == job.job_id
        new_claim = new._claim_local.claim[1]

        release.set()
        assert finished.wait(5)

    row = _row(db_path, "project-takeover")
    assert errors == []
    assert row["status"] == "running" and row["claim_id"] == new_claim
    assert ProjectStore(project_path).load().output_language == original.output_language
    assert not stale_path.exists()

    with pytest.raises(LeaseLostError):
        old._claim_local.claim = ("project-takeover", old_claim)
        try:
            old.update("project-takeover", "stale", "old")
        finally:
            old._claim_local.claim = None


def test_lease_lost_exception_is_not_marked_as_job_failure(tmp_path):
    path = tmp_path / "jobs.sqlite3"
    manager = JobManager(path, worker_id="worker-a", lease_seconds=30, poll_interval=0.02)
    called = threading.Event()

    def handle(state, payload):
        called.set()
        raise LeaseLostError("injected lease loss")

    manager.start("project-lease-error", "generate")
    with manager.workers(handle, 1, recover_running=False):
        assert called.wait(3)
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            row = _row(path, "project-lease-error")
            if row["status"] == "running" and not row.get("finished_at"):
                break
            time.sleep(0.02)

    row = _row(path, "project-lease-error")
    assert row["status"] == "running"
    assert row["error"] == "" and not row["finished_at"]


def test_shared_queue_web_processes_can_share_data_root(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
    monkeypatch.setenv("PAPERSTAGE_WEB_SHARED_QUEUE", "1")
    monkeypatch.setenv("PAPERSTAGE_WEB_WORKERS", "1")
    monkeypatch.setattr(web.app.state, "signer", None, raising=False)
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


def test_lease_expiry_stops_after_max_attempts(tmp_path):
    path = tmp_path / "jobs.sqlite3"
    manager = JobManager(path, worker_id="worker-a", lease_seconds=30, max_attempts=2)
    manager.start("project-poison", "generate")

    for expected in (1, 2):
        claimed = manager._claim()
        assert claimed is not None
        assert _row(path, "project-poison")["attempts"] == expected
        with sqlite3.connect(path) as db:
            db.execute(
                "UPDATE jobs SET lease_expires_at=? WHERE project_id=?",
                (time.time() - 5, "project-poison"),
            )

    assert manager._claim() is None
    state = manager.get("project-poison")
    assert state is not None
    assert state.status == "failed"
    assert state.message == "重试次数用尽"
    assert "2 次" in state.error


def test_max_attempts_defaults_to_three(tmp_path, monkeypatch):
    monkeypatch.delenv("PAPERSTAGE_JOB_MAX_ATTEMPTS", raising=False)
    assert JobManager(tmp_path / "jobs.sqlite3").max_attempts == 3
    monkeypatch.setenv("PAPERSTAGE_JOB_MAX_ATTEMPTS", "5")
    assert JobManager(tmp_path / "jobs.sqlite3").max_attempts == 5


def test_cancel_queued_job_prevents_claim(tmp_path):
    path = tmp_path / "jobs.sqlite3"
    manager = JobManager(path, worker_id="worker-a", lease_seconds=30)
    manager.start("project-queued", "outline")

    assert manager.cancel("project-queued") is True
    assert manager._claim() is None
    state = manager.get("project-queued")
    assert state is not None and state.status == "cancelled"
    assert manager.cancel("project-queued") is False
    # 取消后可以重新提交任务
    manager.start("project-queued", "outline")
    assert manager.get("project-queued").status == "queued"


def test_cancel_running_job_stops_stale_worker(tmp_path):
    path = tmp_path / "jobs.sqlite3"
    manager = JobManager(path, worker_id="worker-a", lease_seconds=30)
    job = manager.start("project-running", "generate")
    claimed = manager._claim()
    assert claimed is not None
    claim_id = manager._claim_local.claim[1]

    assert manager.cancel("project-running") is True
    assert manager.owns_claim(claim_id) is False
    with pytest.raises(LeaseLostError):
        manager.update("project-running", "还在跑", "write")
    with pytest.raises(LeaseLostError):
        with manager.claim_guard(claim_id):
            check_write_guard()

    # 过期执行者回写结果必须被忽略，任务保持已取消。
    manager._finish(claimed[0], JobMetrics(), "completed", "完成", "", claim_id=claim_id)
    state = manager.get("project-running")
    assert state is not None and state.status == "cancelled"
    assert state.job_id == job.job_id


def test_cancel_endpoint_stops_running_job(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
    monkeypatch.setenv("PAPERSTAGE_WEB_WORKERS", "1")
    monkeypatch.setattr(web.app.state, "signer", None, raising=False)
    started = threading.Event()
    release = threading.Event()

    def blocking_job(job, payload):
        started.set()
        release.wait(5)

    monkeypatch.setattr(web, "_execute_job", blocking_job)
    project_id = "abcdef123499"
    directory = tmp_path / project_id
    directory.mkdir(parents=True)
    ProjectStore(directory / "project.json").save(build_demo_project())

    with TestClient(web.app) as client:
        web.app.state.jobs.start(project_id, "generate")
        assert started.wait(5)

        response = client.post(f"/api/projects/{project_id}/cancel")

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["cancelled"] is True
        assert body["job"]["status"] == "cancelled"
        release.set()
        assert client.post(f"/api/projects/{project_id}/cancel").status_code == 409

    row = _row(tmp_path / "jobs.sqlite3", project_id)
    assert row["status"] == "cancelled" and row["claim_id"] == ""
