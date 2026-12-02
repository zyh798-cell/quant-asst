"""辩论拓扑图接口测试（server/debate_graph + GET /api/studio/debate-graph，Step O）。

覆盖：
- mock 拓扑的**确定性**（两次调用逐字一致，供离线演示 / 前端契约校验）；
- 响应**契约形状**（rounds / meta / 四类节点字段完整）；
- 未知 task_id **回落** mock（前端不白屏）；
- ``outcome_to_graph`` 映射：真实辩论 outcome -> 拓扑结构；
- **fail-closed**：严重级缺失 / 白名单外一律 critical，绝不回落 low；
- 逐轮纪要为空时**兜底**骨架（保底 1 轮，节点数对齐 total_rounds）；
- 真实任务映射：task_id 指向已完成任务时，meta.symbol / blocked 与该任务辩论产物一致。

行情数据沿用 test_api.py 的预置 Parquet 缓存（``_seed_market_cache``），离线可复现。
"""

from __future__ import annotations

import json
import time
from typing import Any

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from server.debate_graph import mock_graph, outcome_to_graph
from server.main import create_app
from server.schemas import DebateGraphResponse
from server.tasks import TaskManager

from tests.test_api import _seed_market_cache, _wait_terminal

STRATEGY = "双均线策略，5 日线上穿 20 日线买入，死叉卖出"
SYMBOL = "cn:600519"


@pytest.fixture()
def client(test_settings, monkeypatch):
    """mock 模式 + 隔离配置的客户端（teardown 等待后台任务终态，避免跨用例污染）。"""
    _seed_market_cache(test_settings)
    monkeypatch.setenv("QUANT_ASST_LLM_MOCK", "1")
    manager = TaskManager(settings=test_settings)
    yield TestClient(create_app(manager=manager))
    manager.wait_all()


def _create(client: TestClient) -> dict[str, Any]:
    resp = client.post(
        "/api/analyses",
        json={
            "strategy": STRATEGY,
            "symbol": SYMBOL,
            "market": "cn_stock",
            "period_start": "2024-01-01",
            "period_end": "2024-12-31",
            "mode": "mock",
            "sandbox": "local",
            "debate_rounds": 2,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


# ---------------------------------------------------------------------------
# 契约与确定性
# ---------------------------------------------------------------------------


def test_mock_graph_is_deterministic() -> None:
    """mock 拓扑两次生成逐字一致（无随机 / 无时间戳）。"""
    a = json.dumps(mock_graph().model_dump(), ensure_ascii=False, sort_keys=True)
    b = json.dumps(mock_graph().model_dump(), ensure_ascii=False, sort_keys=True)
    assert a == b


def test_mock_graph_contract_shape() -> None:
    """mock 拓扑满足固定契约：rounds[3] + meta + 四类节点字段齐全。"""
    graph = mock_graph()
    assert isinstance(graph, DebateGraphResponse)
    assert len(graph.rounds) == 3
    for round_no, rnd in enumerate(graph.rounds, start=1):
        assert rnd.round == round_no
        assert isinstance(rnd.bull.summary, str)
        assert rnd.bull.verdict in ("kept", "rejected", "pending")
        assert rnd.bear.verdict in ("kept", "rejected", "pending")
        assert rnd.risk.severity in ("low", "medium", "high", "critical")
        assert isinstance(rnd.risk.blocked, bool)
        assert isinstance(rnd.adjudication.summary, str)
    assert graph.meta.symbol == "cn:600519"
    assert graph.meta.total_rounds == 3
    assert graph.meta.blocked is True  # 末轮 critical -> fail-closed 拦截


def test_debate_graph_endpoint_returns_mock(client: TestClient) -> None:
    """不带 task_id 时接口返回确定性 mock 拓扑。"""
    resp = client.get("/api/studio/debate-graph")
    assert resp.status_code == 200
    body = resp.json()
    mock = mock_graph().model_dump()
    assert body == mock, "接口的 mock 响应必须与 mock_graph() 逐字一致"


def test_debate_graph_unknown_task_falls_back_to_mock(client: TestClient) -> None:
    """未知 / 空 task_id 回落 mock，前端永远拿到合法结构（不白屏）。"""
    resp = client.get("/api/studio/debate-graph", params={"task_id": "qs-doesnotexist"})
    assert resp.status_code == 200
    assert resp.json() == mock_graph().model_dump()
    # 空 task_id 同样回落
    assert client.get("/api/studio/debate-graph").json() == mock_graph().model_dump()


# ---------------------------------------------------------------------------
# outcome_to_graph 映射
# ---------------------------------------------------------------------------


def _outcome(rounds: int = 2, severity: str = "low", decision: str = "revise") -> dict[str, Any]:
    """构造一个最小但字段齐全的 DebateOutcome dump（映射单测基准）。"""
    transcripts = []
    checks = []
    for r in range(1, rounds + 1):
        transcripts.append(
            {
                "round": r,
                "bull": {"stance": f"多头第 {r} 轮", "points": [{"claim": "看多"}]},
                "bear": {"stance": f"空头第 {r} 轮", "points": [{"claim": "看空"}]},
                "risk_check": {
                    "stance": "neutral",
                    "findings": [{"severity": severity, "issue": "核验"}],
                    "kept_bull_points": [0],
                    "kept_bear_points": [0],
                },
            }
        )
        checks.append({"findings": [{"severity": severity, "issue": "核验"}]})
    return {
        "run_id": "qs-test",
        "symbol": "cn:600519",
        "market": "cn_stock",
        "rounds": rounds,
        "round_transcripts": transcripts,
        "risk_checks": checks,
        "verdict": {"decision": decision, "credibility_score": 50, "rationale": "裁决理由"},
    }


def test_outcome_to_graph_maps_rounds_and_meta() -> None:
    graph = outcome_to_graph(_outcome(rounds=2))
    assert graph.meta.symbol == "cn:600519"
    assert graph.meta.total_rounds == 2
    assert len(graph.rounds) == 2
    # kept 非空 -> 通过（kept 状态）
    assert graph.rounds[0].bull.verdict == "kept"
    assert graph.rounds[0].bear.verdict == "kept"
    # 裁决摘要只落在末轮
    assert graph.rounds[0].adjudication.summary == ""
    assert "裁决理由" in graph.rounds[1].adjudication.summary
    # 低风险 + revise -> 未拦截
    assert graph.meta.blocked is False


def test_outcome_fail_closed_severity() -> None:
    """白名单外 / 缺失的严重级一律 critical（fail-closed，绝不回落 low）。"""
    # 未知级别
    assert outcome_to_graph(_outcome(severity="bogus")).rounds[0].risk.severity == "critical"
    # 缺失级别（findings 里 severity 键缺失）
    outcome = _outcome()
    outcome["round_transcripts"][0]["risk_check"]["findings"] = [{"issue": "无级别"}]
    assert outcome_to_graph(outcome).rounds[0].risk.severity == "critical"
    # 空 findings -> fail-closed critical
    outcome2 = _outcome()
    outcome2["round_transcripts"][0]["risk_check"]["findings"] = []
    assert outcome_to_graph(outcome2).rounds[0].risk.severity == "critical"


def test_outcome_blocked_on_critical_or_rejected() -> None:
    """critical 严重级或某方被风控全剔除时，本轮 blocked=True。"""
    # critical 严重级
    g = outcome_to_graph(_outcome(severity="critical"))
    assert g.rounds[0].risk.blocked is True
    assert g.meta.blocked is True  # 全局 meta 也拦截
    # 全剔除（kept 为空 + 确有论点）
    outcome = _outcome(severity="low")
    outcome["round_transcripts"][0]["risk_check"]["kept_bull_points"] = []
    outcome["round_transcripts"][0]["risk_check"]["kept_bear_points"] = []
    g2 = outcome_to_graph(outcome)
    assert g2.rounds[0].risk.blocked is True
    assert g2.rounds[0].bull.verdict == "rejected"
    assert g2.rounds[0].bear.verdict == "rejected"


def test_outcome_empty_transcripts_falls_back_to_skeleton() -> None:
    """逐轮纪要缺失时按轮次号补全骨架，节点数对齐 total_rounds，不白屏。"""
    outcome = _outcome(rounds=3)
    outcome["round_transcripts"] = []  # 清空逐轮原文
    graph = outcome_to_graph(outcome)
    assert graph.meta.total_rounds == 3
    assert len(graph.rounds) == 3
    # 无逐轮数据：节点回落「待核验」，摘要为空
    for rnd in graph.rounds:
        assert rnd.bull.verdict in ("pending", "rejected")
        assert rnd.bull.summary == ""


def test_outcome_rounds_zero_infers_from_transcripts() -> None:
    """rounds 字段缺失（为 0）时按实际逐轮纪要推断轮次。"""
    outcome = _outcome(rounds=2)
    outcome["rounds"] = 0
    assert outcome_to_graph(outcome).meta.total_rounds == 2


# ---------------------------------------------------------------------------
# 真实任务映射（端到端：task_id 指向已完成任务）
# ---------------------------------------------------------------------------


def test_debate_graph_reflects_real_task(client: TestClient) -> None:
    """task_id 指向已完成任务时，meta.symbol 与 debate 阶段产物一致。"""
    data = _create(client)
    final = _wait_terminal(client, data["id"])
    assert final["status"] == "completed", final.get("error")

    resp = client.get("/api/studio/debate-graph", params={"task_id": data["id"]})
    assert resp.status_code == 200
    body = resp.json()

    # 该任务 meta.symbol 来自其辩论产物（而非 mock 的固定值）
    assert body["meta"]["symbol"] == SYMBOL
    # blocked 判定与任务辩论裁决 / 风险级一致（映射逻辑与 mock 同源）
    graph = outcome_to_graph(
        next(s["data"] for s in final["stages"] if s["stage"] == "debate")
    ).model_dump()
    assert body == graph
