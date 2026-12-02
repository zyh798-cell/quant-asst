"""辩论拓扑图契约（Step O：Studio Debate Graph 可视化）。

把既有辩论结果 ``DebateOutcome``（逐轮 ``round_transcripts`` + ``verdict``）映射为
拓扑图结构 ``{rounds: [...], meta: {...}}``，供 Studio「Debate Graph」面板渲染：

- **不新造业务模型**：bull / bear / risk 三类节点摘要直接取自现有辩论纪要，
  adjudication 取自裁决 verdict，门控拦截判定沿用 ``core.risk_gate`` 的确定性规则。
- **确定性 mock**：``mock_graph`` 返回固定结构（无随机、无时间戳），同输入两次一致，
  供离线演示与接口测试比对。
- **fail-closed 降级**：字段缺失或逐轮纪要为空时，节点回落为「待核验」骨架，
  严重级归一化复用 ``core.schemas.normalize_risk_level``（白名单外/缺失一律 critical），
  绝不把缺失风险回落为 low。
"""

from __future__ import annotations

from typing import Any

from core.schemas import (
    RISK_RANK,
    normalize_risk_level,
)
from server.schemas import (
    DebateGraphAdjudication,
    DebateGraphMeta,
    DebateGraphNode,
    DebateGraphResponse,
    DebateGraphRisk,
    DebateGraphRound,
)


#: 摘要截断长度（拓扑图节点卡片只放一行要点，全量文本交给 hover / 报告）
_SUMMARY_MAX = 80


def _clip(text: str, limit: int = _SUMMARY_MAX) -> str:
    """折叠换行为单行并截断到固定长度，避免节点卡片被长文本撑破布局。"""
    single = " ".join((text or "").split())
    if len(single) <= limit:
        return single
    return single[:limit].rstrip() + "…"


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _severity_from_findings(findings: list[dict[str, Any]]) -> str:
    """本轮风控严重级：取全部核验发现中的最高级别（fail-closed，缺失即 critical）。

    与红队审计的「取全部发现最高级」口径一致：单条发现缺失级别时按 critical 计，
    绝不上调为低级别。
    """
    if not findings:
        return normalize_risk_level(None)  # 无发现 -> fail-closed critical
    top = 0
    for finding in findings:
        level = normalize_risk_level(_as_dict(finding).get("severity"))
        top = max(top, RISK_RANK.get(level, RISK_RANK["critical"]))
    for name, rank in RISK_RANK.items():
        if rank == top:
            return name
    return "critical"


def _verdict_from_kept(kept: list[Any], has_points: bool) -> str:
    """单轮单方的节点状态：kept 索引非空且确有论点 -> 通过；
    风控有明确剔除（kept 为空但论点曾存在）-> 驳回；其余 -> 待核验。"""
    if not has_points:
        return "pending"
    return "kept" if kept else "rejected"


def outcome_to_graph(outcome: dict[str, Any]) -> DebateGraphResponse:
    """把 ``DebateOutcome.model_dump()`` 映射为拓扑图响应（纯展示层，不改判定）。

    逐轮节点：bull / bear 取该轮 stance 摘要 + 经风控校验的留存状态；
    risk 取该轮核验发现里的最高严重级 + 是否放行；adjudication 仅末轮填裁决摘要。
    逐轮纪要缺失时按轮次号补全「待核验」骨架，保证节点数与 total_rounds 对齐，前端不白屏。
    """
    symbol = str(outcome.get("symbol") or "")
    total_rounds = int(outcome.get("rounds") or 0)
    if total_rounds < 1:
        # rounds 缺失/为 0 时按实际逐轮纪要推断，仍保底 1 轮
        total_rounds = max(len(_as_list(outcome.get("round_transcripts"))), 1)

    verdict = _as_dict(outcome.get("verdict"))
    rationale = _clip(str(verdict.get("rationale") or ""))

    # 门控拦截判定：取全部 risk_checks 中最高严重级 + 裁决 blocked 时 meta.blocked 恒 True。
    severity_top = "low"
    for check in _as_list(outcome.get("risk_checks")):
        severity_top = _higher(
            severity_top, _severity_from_findings(_as_list(_as_dict(check).get("findings")))
        )
    decision = str(verdict.get("decision") or "")
    blocked = severity_top == "critical" or decision == "blocked"

    transcripts = {
        int(_as_dict(t).get("round") or idx + 1): _as_dict(t)
        for idx, t in enumerate(_as_list(outcome.get("round_transcripts")))
    }

    rounds: list[DebateGraphRound] = []
    for r in range(1, total_rounds + 1):
        transcript = transcripts.get(r, {})
        bull = _as_dict(transcript.get("bull"))
        bear = _as_dict(transcript.get("bear"))
        risk = _as_dict(transcript.get("risk_check"))

        bull_points = _as_list(bull.get("points"))
        bear_points = _as_list(bear.get("points"))
        kept_bull = _as_list(risk.get("kept_bull_points"))
        kept_bear = _as_list(risk.get("kept_bear_points"))
        findings = _as_list(risk.get("findings"))
        severity = _severity_from_findings(findings)
        # 本轮是否拦截：出现致命级发现，或某方确有论点却被风控全部剔除（kept 为空）。
        bull_rejected = bool(bull_points) and not kept_bull
        bear_rejected = bool(bear_points) and not kept_bear
        round_blocked = severity == "critical" or bull_rejected or bear_rejected

        rounds.append(
            DebateGraphRound(
                round=r,
                bull=DebateGraphNode(
                    summary=_clip(str(bull.get("stance") or "")),
                    verdict=_verdict_from_kept(kept_bull, bool(bull_points)),
                ),
                bear=DebateGraphNode(
                    summary=_clip(str(bear.get("stance") or "")),
                    verdict=_verdict_from_kept(kept_bear, bool(bear_points)),
                ),
                risk=DebateGraphRisk(
                    severity=severity,
                    blocked=round_blocked,
                ),
                adjudication=DebateGraphAdjudication(
                    summary=rationale if r == total_rounds else "",
                ),
            )
        )

    return DebateGraphResponse(
        rounds=rounds,
        meta=DebateGraphMeta(symbol=symbol, total_rounds=total_rounds, blocked=blocked),
    )


def _higher(level_a: str, level_b: str) -> str:
    """返回风险级别中较高者（fail-closed：未知级别按 critical）。"""
    rank_a = RISK_RANK.get(level_a, RISK_RANK["critical"])
    rank_b = RISK_RANK.get(level_b, RISK_RANK["critical"])
    if rank_a >= rank_b:
        return level_a
    return level_b


def mock_graph() -> DebateGraphResponse:
    """确定性 mock 拓扑图（离线演示 / 接口测试基准）。

    三轮 bull -> bear -> risk -> adjudication：前两轮风控放行（kept 非空），
    末轮风控识别出致命问题（critical + blocked），adjudication 摘要落在末轮。
    无任何随机或时间戳，同输入两次结果逐字一致。
    """
    outcome: dict[str, Any] = {
        "symbol": "cn:600519",
        "market": "cn_stock",
        "rounds": 3,
        "round_transcripts": [
            {
                "round": 1,
                "bull": {"stance": "趋势样本内有效，双均线金叉捕捉主升段", "points": [{"claim": "样本内年化优于基准"}]},
                "bear": {"stance": "参数窗口敏感，震荡市胜率被磨损", "points": [{"claim": "参数敏感性"}]},
                "risk_check": {
                    "stance": "neutral",
                    "findings": [{"severity": "low", "issue": "样本量偏小"}],
                    "kept_bull_points": [0],
                    "kept_bear_points": [0],
                },
            },
            {
                "round": 2,
                "bull": {"stance": "回撤集中于少数交易日，可容忍", "points": [{"claim": "回撤可控"}]},
                "bear": {"stance": "样本外收益衰减明显", "points": [{"claim": "样本外衰减"}]},
                "risk_check": {
                    "stance": "neutral",
                    "findings": [{"severity": "medium", "issue": "过拟合风险"}],
                    "kept_bull_points": [0],
                    "kept_bear_points": [0],
                },
            },
            {
                "round": 3,
                "bull": {"stance": "正期望成立，建议采纳", "points": [{"claim": "正期望"}]},
                "bear": {"stance": "未计入冲击成本，尾部风险未覆盖", "points": [{"claim": "尾部风险"}]},
                "risk_check": {
                    "stance": "neutral",
                    "findings": [
                        {"severity": "critical", "issue": "未附回测输出，多空论点均无可核验数字（fail-closed）"}
                    ],
                    "kept_bull_points": [],
                    "kept_bear_points": [],
                },
            },
        ],
        "risk_checks": [
            {"findings": [{"severity": "low", "issue": "样本量偏小"}]},
            {"findings": [{"severity": "medium", "issue": "过拟合风险"}]},
            {"findings": [{"severity": "critical", "issue": "未附回测输出"}]},
        ],
        "verdict": {
            "decision": "blocked",
            "credibility_score": 28,
            "rationale": "三轮风控一致指出未附回测指标，多空论点均无可核验数字，按 fail-closed 拦截。",
        },
    }
    return outcome_to_graph(outcome)
