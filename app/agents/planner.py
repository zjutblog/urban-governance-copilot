"""确定性工作流路由器。

规划只负责从固定流程中选择动作，不需要语言模型：模型规划容易产生
不稳定步骤，而动作集合、执行顺序和安全边界本来就是代码定义的。
"""
from __future__ import annotations

from app.domain.plan import Plan, PlanStep


FLOOD_KEYWORDS = ("洪水", "内涝", "积水", "暴雨", "排水", "防洪", "汛期")
TRAFFIC_KEYWORDS = ("堵车", "交通", "拥堵", "道路", "出行", "通勤", "车流")
LIVING_KEYWORDS = ("社区", "生活配套", "便民", "15分钟生活圈")


def build_plan(state: dict) -> Plan:
    """按固定且可审计的步骤构造计划，不调用任何 LLM/API。"""
    complaint = state.get("complaint")
    if complaint is None:
        return Plan(summary="缺少留言，无法创建计划", steps=[])

    perception = state.get("perception") or {}
    content = complaint.content or ""
    steps: list[PlanStep] = []

    def add(action: str, objective: str, args: dict | None = None) -> None:
        steps.append(PlanStep(
            step_id=len(steps) + 1,
            action_type=action,
            objective=objective,
            args=args or {},
            depends_on=[steps[-1].step_id] if steps else [],
        ))

    if not perception.get("category"):
        add("perceive", "使用本地分类器识别留言类别")
    # 记忆升级：先查本地经验库（LLM Wiki），把历史上沉淀的办理模式带进分析与决策
    add("wiki_query", "检索历史沉淀的治理经验（知识库，只读）", {"top_k": 3})
    add("analyze", "提取事件摘要、紧急度、地点和责任部门线索")
    add("retrieve", "检索相似历史案例，为决策提供可追溯依据", {"top_k": 6})

    # 专业模型仅在明确命中主题时启用；地图步骤由分析后节点按地点实体动态插入。
    if any(k in content for k in FLOOD_KEYWORDS):
        add("mcp_call", "洪涝主题需要专业模型评估", {
            "server": "model_tools", "tool": "run_model",
            "arguments": {"model_name": "swmm_simulation", "parameters": {
                "simulation_duration": 24, "time_step": 5, "return_period": 10,
            }},
        })
    elif any(k in content for k in TRAFFIC_KEYWORDS):
        add("mcp_call", "交通主题需要专业模型评估", {
            "server": "model_tools", "tool": "run_model",
            "arguments": {"model_name": "traffic_prediction", "parameters": {
                "prediction_horizon": 60, "time_step": 5, "include_weather": 1,
            }},
        })
    elif any(k in content for k in LIVING_KEYWORDS):
        add("mcp_call", "生活配套主题需要生活圈分析", {
            "server": "model_tools", "tool": "run_model",
            "arguments": {"model_name": "living_area_analysis", "parameters": {
                "routing_mode": 2, "contour_threshold": 15, "contour_type": "minutes",
            }},
        })

    add("decide", "根据留言、检索证据和分析结果生成治理建议")
    return Plan(
        summary=f"针对留言 {complaint.complaint_id} 的确定性 {len(steps)} 步流程",
        steps=steps,
    )
