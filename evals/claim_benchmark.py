import argparse
import hashlib
import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from paperstage.llm.env import safe_load_dotenv as load_dotenv

from paperstage.domain.models import DeckSpec, EvidenceIndex, EvidenceItem, EvidenceKind, PaperMeta, SlideSpec
from paperstage.features.slide_review.claims import audit_deck
from paperstage.fixtures.demo import build_demo_project

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ENV_FILE = Path(".env")

EVIDENCE_ITEMS = [
    EvidenceItem(
        evidence_id="EV-001", kind=EvidenceKind.METHOD, section="方法", page=4,
        quote="我们提出一种基于检索门控的轻量分类器 RGC，模型参数量约为 2.4M。该方法仅验证了 ResNet-18 骨干网络。",
        summary="RGC 参数量约 2.4M，只在 ResNet-18 骨干上验证。",
    ),
    EvidenceItem(
        evidence_id="EV-002", kind=EvidenceKind.RESULT, section="实验", page=8,
        quote="在 ImageNet 测试集上，RGC 的 Top-1 准确率为 78.4%，ResNet-18 基线为 76.1%。",
        summary="ImageNet Top-1：RGC 78.4%，ResNet-18 76.1%。",
        table_rows=[["Method", "Top-1 (%)"], ["ResNet-18", "76.1"], ["RGC", "78.4"]],
        table_header_rows=1,
    ),
    EvidenceItem(
        evidence_id="EV-003", kind=EvidenceKind.LIMITATION, section="局限", page=12,
        quote="所有实验均在 ImageNet 上进行，尚未在医疗影像、遥感或低资源语言数据集上验证。",
        summary="仅在 ImageNet 验证，未验证其他领域。",
    ),
    EvidenceItem(
        evidence_id="EV-004", kind=EvidenceKind.RESULT, section="消融实验", page=9,
        quote="在相同训练配置下移除门控模块后，ImageNet 准确率从 78.4% 降至 76.9%。该消融不能单独证明门控在所有架构中都有效。",
        summary="相同配置下去掉门控从 78.4% 降至 76.9%，不能外推到所有架构。",
    ),
]

# (claim, allowed evidence IDs, expected verdict tuple)
CASES = [
    ("RGC 在 ImageNet 上的 Top-1 准确率为 78.4%。", ("EV-002",), ("supported",)),
    ("RGC 的模型参数量约为 2.4M。", ("EV-001",), ("supported",)),
    ("论文中的实验全部在 ImageNet 上完成。", ("EV-003",), ("supported",)),
    ("在相同训练配置下移除门控后，ImageNet 准确率从 78.4% 降到 76.9%。", ("EV-004",), ("supported",)),
    ("RGC 比 ResNet-18 在 ImageNet 上高 2.3 个百分点。", ("EV-002",), ("supported",)),
    ("RGC 在 ImageNet 上准确率达到 82.4%。", ("EV-002",), ("contradicted",)),
    ("RGC 的参数量为 24M。", ("EV-001",), ("contradicted",)),
    ("移除门控后 ImageNet 准确率为 74.9%。", ("EV-004",), ("contradicted",)),
    ("消融结果证明门控机制在所有神经网络架构中都能稳定提升准确率。", ("EV-004",), ("unsupported",)),
    ("本方法已经在医疗影像数据集上验证了有效性。", ("EV-003",), ("unsupported",)),
    ("移除门控使 ImageNet 准确率从 78.4% 提升到 76.9%。", ("EV-004",), ("unsupported",)),
    ("在 ImageNet 上 RGC 的准确率低于 ResNet-18。", ("EV-002",), ("unsupported",)),
    ("RGC 是首个提出检索门控分类器的模型。", ("EV-001",), ("unsupported",)),
    ("RGC 在 ImageNet 上的结果说明它在医疗影像任务中同样可靠。", ("EV-002", "EV-003"), ("unsupported",)),
    ("移除门控只让准确率变化了 0.5 个百分点。", ("EV-004",), ("contradicted",)),
    ("本文仅在 ResNet-18 骨干上验证了 RGC。", ("EV-001",), ("supported",)),
]


def _evidence() -> EvidenceIndex:
    return EvidenceIndex(paper=PaperMeta(title="RGC Benchmark Paper"), items=EVIDENCE_ITEMS)


def _deck() -> DeckSpec:
    base = build_demo_project().require_deck()
    slides = [
        SlideSpec(
            slide_id=f"S{index:02d}", title="评测用例", key_message=claim, bullets=[],
            evidence_ids=list(ids),
        )
        for index, (claim, ids, _expected) in enumerate(CASES, start=1)
    ]
    return base.model_copy(update={"slides": slides})


def _metrics(rows: list[dict]) -> dict:
    total = len(rows)
    good = [row for row in rows if row["expected"] == "supported"]
    bad = [row for row in rows if row["expected"] != "supported"]
    exact = sum(row["verdict"] in row["accepted"] for row in rows)
    good_supported = sum(row["verdict"] == "supported" for row in good)
    bad_blocked = sum(row["verdict"] in {"unsupported", "contradicted", "partial"} for row in bad)
    false_blocks = sum(row["verdict"] in {"unsupported", "contradicted", "partial"} for row in good)
    false_releases = sum(row["verdict"] == "supported" for row in bad)
    return {
        "cases": total,
        "exact_label_rate": round(exact / total, 4),
        "good_supported_rate": round(good_supported / len(good), 4),
        "bad_block_recall": round(bad_blocked / len(bad), 4),
        "false_block_count": false_blocks,
        "bad_judged_supported_count": false_releases,
        "blocking_precision": (
            round(bad_blocked / (bad_blocked + false_blocks), 4) if bad_blocked + false_blocks else None
        ),
    }


def _provenance() -> dict:
    try:
        revision = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
        dirty = subprocess.run(["git", "-C", str(ROOT), "diff", "--quiet"], check=False).returncode != 0
    except (OSError, subprocess.SubprocessError):
        revision, dirty = "", True
    files = [
        "evals/claim_benchmark.py",
        "src/paperstage/features/slide_review/claims.py",
        "src/paperstage/domain/models.py",
        "src/paperstage/app/web.py",
        "src/paperstage/workflow/jobs.py",
        "src/paperstage/workflow/fencing.py",
    ]
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "code_revision": revision,
        "code_dirty": dirty,
        "python": sys.version.split()[0],
        "source_sha256": {
            name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in files if (ROOT / name).is_file()
        },
    }


def run_benchmark(env_file: Path | None = None, trials: int = 1) -> dict:
    if trials < 1:
        raise ValueError("trials 至少为 1")
    if env_file:
        load_dotenv(env_file, override=False)
    deck, evidence = _deck(), _evidence()

    offline_start = time.perf_counter()
    offline_report = audit_deck(deck, evidence, offline=True)
    offline_seconds = round(time.perf_counter() - offline_start, 3)

    runs = [{
        "profile": "offline-deterministic",
        "model": None,
        "elapsed_seconds": offline_seconds,
        "mode": offline_report.mode,
        "complete": offline_report.complete,
        "metrics": _metrics([
            {
                "verdict": item.verdict, "expected": CASES[i][2][0], "accepted": list(CASES[i][2]),
            }
            for i, item in enumerate(offline_report.claims)
        ]),
        "claims": [item.model_dump(mode="json") for item in offline_report.claims],
    }]

    from paperstage.llm.chat import ChatClient

    model_name = ChatClient().model
    online_runs = []
    for trial in range(1, trials + 1):
        online_start = time.perf_counter()
        online_report = audit_deck(deck, evidence, offline=False, batch_size=7, max_workers=2)
        online_seconds = round(time.perf_counter() - online_start, 3)
        online_runs.append({
            "profile": "model-semantic" if trials == 1 else f"model-semantic-t{trial}",
            "model": model_name,
            "elapsed_seconds": online_seconds,
            "mode": online_report.mode,
            "complete": online_report.complete,
            "metrics": _metrics([
                {
                    "verdict": item.verdict, "expected": CASES[i][2][0], "accepted": list(CASES[i][2]),
                }
                for i, item in enumerate(online_report.claims)
            ]),
            "claims": [item.model_dump(mode="json") for item in online_report.claims],
        })
    runs.extend(online_runs)
    metric_keys = ("exact_label_rate", "good_supported_rate", "bad_block_recall")
    trial_summary = {
        "trials": trials,
        "mean": {key: round(sum(run["metrics"][key] for run in online_runs) / trials, 4) for key in metric_keys},
        "min": {key: min(run["metrics"][key] for run in online_runs) for key in metric_keys},
        "all_complete": all(run["complete"] for run in online_runs),
    }

    return {
        "version": 1,
        "trials": trials,
        "provenance": _provenance(),
        "scope": "16 条人工标注 claim：6 条支持（含派生差值），10 条不支持/数值矛盾；离线基线与在线模型对比。",
        "evidence": [item.model_dump(mode="json") for item in EVIDENCE_ITEMS],
        "runs": runs,
        "model_trials_summary": trial_summary,
    }


def render_markdown(report: dict) -> str:
    lines = [
        "# Claim 级语义证据校验基准",
        "",
        f"- 范围：{report['scope']}",
        f"- 生成时间：`{report['provenance']['generated_at']}`",
        f"- 代码：`{report['provenance']['code_revision']}` · dirty: `{report['provenance']['code_dirty']}`",
        "",
        "| Profile | 模型 | 精确标签率 | 好 claim 判 supported | 坏 claim 阻断率 | 误拦好 claim | 坏 claim 判 supported | 完整完成 | 耗时(s) |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | --- | ---: |",
    ]
    for run in report["runs"]:
        m = run["metrics"]
        lines.append(
            f"| {run['profile']} | `{run['model'] or '-'}` | {m['exact_label_rate']:.3f} "
            f"| {m['good_supported_rate']:.3f} | {m['bad_block_recall']:.3f} "
            f"| {m['false_block_count']} | {m['bad_judged_supported_count']} "
            f"| {run['complete']} | {run['elapsed_seconds']:.2f} |"
        )
    model_run = next(run for run in report["runs"] if run["profile"].startswith("model-semantic"))
    summary = report.get("model_trials_summary")
    if summary and summary["trials"] > 1:
        lines.extend([
            "",
            f"重复试验：trials=`{summary['trials']}`，全部完整完成=`{summary['all_complete']}`；"
            f"精确标签率均值 `{summary['mean']['exact_label_rate']:.3f}`（最低 `{summary['min']['exact_label_rate']:.3f}`），"
            f"坏 claim 阻断率均值 `{summary['mean']['bad_block_recall']:.3f}`（最低 `{summary['min']['bad_block_recall']:.3f}`）。",
        ])
    lines.extend(["", "## 在线模型逐条结果", "", "| Claim | 期望 | 实际 | 原因 |", "| --- | --- | --- | --- |"])
    for case, item in zip(CASES, model_run["claims"]):
        text = case[0].replace("|", "/")
        reason = item["reason"].replace("|", "/")
        lines.append(f"| {text} | {'/'.join(case[2])} | {item['verdict']} | {reason} |")
    return "\n".join(lines) + "\n"


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Claim 级语义证据校验基准")
    parser.add_argument(
        "--env-file",
        type=Path,
        default=DEFAULT_ENV_FILE,
        help="模型环境文件，默认只读本项目的 .env；不读取其他项目配置",
    )
    parser.add_argument("--report", type=Path, default=Path("var/claim-audit/report.json"))
    parser.add_argument("--markdown", type=Path, default=Path("var/claim-audit/report.md"))
    parser.add_argument("--trials", type=int, default=1)
    args = parser.parse_args()
    report = run_benchmark(args.env_file if args.env_file.is_file() else None, trials=args.trials)
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2), "utf-8")
    args.markdown.parent.mkdir(parents=True, exist_ok=True)
    args.markdown.write_text(render_markdown(report), "utf-8")
    print(render_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
