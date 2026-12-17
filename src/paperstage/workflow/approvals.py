from datetime import datetime, timezone

from ..domain.models import ApprovalGate, ApprovalStatus, DeckProject, ProjectStage

OUTLINE_GATE = "GATE-OUTLINE"
EXPORT_GATE = "GATE-EXPORT"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def default_gates() -> list[ApprovalGate]:
    return [
        ApprovalGate(
            gate_id=OUTLINE_GATE,
            title="确认答辩大纲",
            required_stage=ProjectStage.OUTLINE_READY,
        ),
        ApprovalGate(
            gate_id=EXPORT_GATE,
            title="批准最终导出",
            required_stage=ProjectStage.RENDERED,
        ),
    ]


def approve_gate(
    project: DeckProject,
    gate_id: str,
    decided_by: str,
    note: str = "",
) -> DeckProject:
    if not decided_by.strip():
        raise ValueError("审批人不能为空")
    gates = [gate.model_copy(deep=True) for gate in project.approvals]
    for gate in gates:
        if gate.gate_id == gate_id:
            gate.status = ApprovalStatus.APPROVED
            gate.decided_by = decided_by
            gate.note = note
            gate.decided_at = _now_iso()
            return project.model_copy(update={"approvals": gates})
    raise ValueError(f"不存在的审批门禁：{gate_id}")


def gate_status(project: DeckProject, gate_id: str) -> ApprovalStatus:
    for gate in project.approvals:
        if gate.gate_id == gate_id:
            return gate.status
    return ApprovalStatus.PENDING


def reset_gate(project: DeckProject, gate_id: str) -> DeckProject:
    gates = [
        gate.model_copy(update={
            "status": ApprovalStatus.PENDING, "decided_by": "", "note": "", "decided_at": None,
        })
        if gate.gate_id == gate_id
        else gate
        for gate in project.approvals
    ]
    return project.model_copy(update={"approvals": gates})
