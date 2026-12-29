from paperstage.domain.models import (
    EvidenceIndex,
    EvidenceItem,
    EvidenceKind,
    PaperMeta,
)

CASE_SPECS = (
    (
        "multi-agent",
        "面向复杂任务的多 Agent 协作方法研究",
        "复杂任务需要规划、执行和审核等多种能力协同。",
        "单 Agent 在长流程中容易出现上下文拥挤和职责冲突。",
        "本文提出主管、执行、审核三层协作结构，并用任务账本追踪进度。",
        "实验表明任务通过率相比单 Agent 基线提升 18.6%。",
        "当前实验主要在离线数据集上完成，真实环境验证仍然有限。",
    ),
    (
        "rag",
        "面向企业知识库的检索增强生成方法研究",
        "企业知识分散在文档、工单和数据库中，检索质量直接影响回答可信度。",
        "传统关键词检索难以处理同义表达和跨段落的证据组合。",
        "本文设计混合检索与证据重排模块，并为回答保留来源映射。",
        "在内部问答集上，引用命中率提升 12.4%，无依据回答率下降。",
        "知识库更新频繁时，索引同步延迟仍会影响时效性。",
    ),
    (
        "codegen",
        "基于执行反馈的代码生成与修复方法研究",
        "代码生成模型需要根据编译和测试结果持续修复错误。",
        "一次性生成难以处理跨文件依赖和隐藏测试失败。",
        "本文构建执行反馈循环，将错误定位、补丁生成和回归测试分离。",
        "在真实仓库任务上，测试通过率相比基线提升 9.8%。",
        "对大型仓库的上下文截断仍会造成调用关系误判。",
    ),
    (
        "timeseries",
        "面向工业设备的多尺度时间序列异常检测",
        "工业传感器数据具有周期性和突发异常并存的特点。",
        "单一尺度模型容易把正常工况波动误判为异常。",
        "本文融合窗口级、片段级和设备级特征，并加入异常解释模块。",
        "在多条产线数据上，误报率下降 21%，召回率保持稳定。",
        "不同设备的工况漂移较大，跨设备迁移仍需少量标注。",
    ),
    (
        "recommender",
        "面向冷启动用户的推荐系统研究",
        "新用户缺少历史行为，传统协同过滤难以给出可靠推荐。",
        "仅使用热门内容会导致推荐同质化，用户留存下降。",
        "本文将内容特征、探索策略和实时反馈结合，构建渐进式画像。",
        "线上实验显示新用户次日留存提升 6.3%。",
        "探索策略可能短期降低点击率，需要平衡长期收益。",
    ),
    (
        "security",
        "面向多云环境的日志异常检测与告警降噪",
        "多云环境日志量大，安全告警存在大量重复和误报。",
        "规则匹配难以覆盖跨服务攻击链，纯模型方法又缺少解释。",
        "本文结合规则、行为基线和图关系分析，生成可追溯的告警簇。",
        "在模拟攻防数据上，重复告警减少 43%，关键事件未漏报。",
        "加密流量和缺失日志会削弱关联分析的完整性。",
    ),
    (
        "database",
        "面向混合负载的数据库查询优化方法研究",
        "事务查询和分析查询混合运行时，资源竞争导致尾延迟升高。",
        "静态优化器难以感知运行时负载变化和参数漂移。",
        "本文设计负载感知的执行计划选择与资源隔离策略。",
        "在混合负载基准上，P95 延迟下降 17%，吞吐保持稳定。",
        "极端突发流量下，计划切换本身会引入额外开销。",
    ),
    (
        "robotics",
        "面向非结构化环境的移动机器人路径规划",
        "真实环境中障碍物动态变化，离线地图无法长期保持准确。",
        "传统全局规划在局部动态障碍前容易产生保守或抖动路径。",
        "本文融合全局拓扑规划和局部感知预测，加入安全裕度控制。",
        "在仿真和室内实测中，碰撞率下降，平均通行时间缩短 11%。",
        "传感器遮挡和地面材质变化仍会影响局部预测。",
    ),
    (
        "edge",
        "面向边缘设备的轻量化模型推理优化",
        "边缘设备算力和内存受限，大模型难以直接部署。",
        "简单剪枝会造成精度下降，动态批处理又增加调度复杂度。",
        "本文结合结构化剪枝、算子融合和自适应批处理。",
        "在目标设备上，推理延迟降低 35%，精度损失控制在 1% 以内。",
        "不同芯片的算子支持不一致，跨平台移植仍需额外适配。",
    ),
    (
        "hci",
        "面向协作学习的人机交互界面研究",
        "协作学习场景中，系统需要同时支持讨论、记录和反馈。",
        "传统界面把信息分散在多个窗口，增加认知切换成本。",
        "本文设计统一工作区和上下文提示机制，并支持教师干预。",
        "用户实验显示任务完成时间缩短 14%，主观负荷下降。",
        "样本量较小，长期使用是否持续有效仍需观察。",
    ),
)


def build_cases() -> list[dict]:
    cases = []
    for (
        case_id,
        title,
        background,
        problem,
        method,
        result,
        limitation,
    ) in CASE_SPECS:
        paper = PaperMeta(
            title=title,
            authors=["示例作者"],
            institution="示例大学",
            degree="硕士",
            source_name=f"{case_id}.pdf",
            page_count=10,
        )
        evidence = EvidenceIndex(
            paper=paper,
            items=[
                EvidenceItem(
                    evidence_id="EV-001",
                    kind=EvidenceKind.BACKGROUND,
                    section="1 研究背景",
                    page=1,
                    quote=background,
                    summary=background,
                    citation="[1]",
                ),
                EvidenceItem(
                    evidence_id="EV-002",
                    kind=EvidenceKind.PROBLEM,
                    section="1.2 问题定义",
                    page=2,
                    quote=problem,
                    summary=problem,
                    citation="[2]",
                ),
                EvidenceItem(
                    evidence_id="EV-003",
                    kind=EvidenceKind.METHOD,
                    section="3 方法",
                    page=5,
                    quote=method,
                    summary=method,
                    citation="[3]",
                ),
                EvidenceItem(
                    evidence_id="EV-004",
                    kind=EvidenceKind.RESULT,
                    section="5 实验结果",
                    page=8,
                    quote=result,
                    summary=result,
                    citation="[4]",
                    figure_label="表 5-1",
                ),
                EvidenceItem(
                    evidence_id="EV-005",
                    kind=EvidenceKind.LIMITATION,
                    section="6 局限",
                    page=10,
                    quote=limitation,
                    summary=limitation,
                    citation="[5]",
                ),
            ],
        )
        cases.append(
            {
                "id": case_id,
                "paper": paper,
                "evidence": evidence,
                "expected_kinds": (
                    EvidenceKind.BACKGROUND,
                    EvidenceKind.METHOD,
                    EvidenceKind.RESULT,
                    EvidenceKind.LIMITATION,
                ),
                "expected_question_kinds": (
                    EvidenceKind.METHOD,
                    EvidenceKind.RESULT,
                    EvidenceKind.LIMITATION,
                ),
            }
        )
    return cases
