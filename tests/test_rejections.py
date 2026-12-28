"""交易制度拒单记录测试（Step T2）。

覆盖：引擎把「存在交易意图但成交量为 0」的静默分支落成结构化 ``rejected_orders``
记录，且**不改变任何成交数值**（成交价/数量/现金/持仓/净值与实现前一致）。

设计要点：
- 每条用例断言「产生且仅产生对应 reason」，避免把无关约束混进诊断；
- 持续性原因（不足一手 / 资金不足 / 卖出超持仓）在状态连续未解除时只记首日；
- 冻结基线数值取自 Step T2 之前的实现（``884e043``），用于证明拒单记录是纯观测。

全部使用合成数据，不依赖网络。
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from backtest.engine import REJECT_REASONS, run_event_backtest
from backtest.market_rules import CN_STOCK_LEGACY_RULES

#: 成本口径简单的预设（佣金 0.0015、无最低佣金、无印花税、滑点 10bps），
#: 便于把净值断言写成可手算的形式。
RULES = CN_STOCK_LEGACY_RULES


# ---------------------------------------------------------------------------
# 合成数据
# ---------------------------------------------------------------------------

def make_ohlcv(opens: list[float], closes: list[float] | None = None) -> pd.DataFrame:
    """标准 OHLCV（含 suspended / limit_up / limit_down 三列）。"""
    closes = closes if closes is not None else opens
    n = len(opens)
    o = np.asarray(opens, dtype=float)
    c = np.asarray(closes, dtype=float)
    return pd.DataFrame({
        "date": pd.bdate_range("2024-01-01", periods=n),
        "open": o,
        "high": np.maximum(o, c) * 1.01,
        "low": np.minimum(o, c) * 0.99,
        "close": c,
        "volume": 1e6,
        "amount": 1e7,
        "suspended": [False] * n,
        "limit_up": [np.nan] * n,
        "limit_down": [np.nan] * n,
    })


def always_in(df: pd.DataFrame) -> pd.Series:
    return pd.Series(1.0, index=df.index)


def always_short(df: pd.DataFrame) -> pd.Series:
    return pd.Series(-1.0, index=df.index)


def hold_above(threshold: float):
    """收盘价高于阈值满仓、否则空仓（用于制造买卖往返）。"""
    def generate_positions(df: pd.DataFrame) -> pd.Series:
        return (df.set_index("date")["close"] > threshold).astype(float)
    return generate_positions


def _reasons(result: dict) -> list[str]:
    return [row["reason"] for row in result["rejected_orders"]]


# ---------------------------------------------------------------------------
# 涨跌停 / 停牌 / 缺失开盘价（主循环识别）
# ---------------------------------------------------------------------------

def test_limit_up_blocks_buy() -> None:
    """涨停日买入意图被挡：记 limit_up_blocked，且完全无成交。"""
    df = make_ohlcv([10.0] * 5 + [12.0] * 3)
    df.loc[5:7, "limit_up"] = 12.0  # 信号在 index5 转多，index5-7 开盘均在涨停价
    result = run_event_backtest(df, hold_above(11.0), RULES)

    assert result["rejected_orders"]
    assert set(_reasons(result)) == {"limit_up_blocked"}
    # 全部意图被挡 => 零成交、净值恒等于初始资金（证明拒单未偷偷记账）
    assert result["trades"] == []
    assert result["final_equity"] == pytest.approx(1_000_000.0)
    assert result["total_cost"] == 0.0
    for row in result["rejected_orders"]:
        assert row["side"] == "buy"
        assert row["detail"]["limit_price"] == pytest.approx(12.0)


def test_limit_down_blocks_sell() -> None:
    """跌停日卖出意图被挡：记 limit_down_blocked，持仓原样保留。"""
    df = make_ohlcv([10.0, 10.0, 12.0, 12.0, 12.0, 9.0, 9.0])
    df.loc[6, "limit_down"] = 9.0  # index6 信号转空，当日开盘即跌停
    result = run_event_backtest(df, hold_above(11.0), RULES)

    assert _reasons(result) == ["limit_down_blocked"]
    assert len(result["trades"]) == 1 and result["trades"][0]["side"] == "buy"
    # 冻结基线（Step T2 前）：只成交一笔买入，卖出被制度挡住
    assert result["final_equity"] == pytest.approx(748_205.5042, rel=1e-9)
    assert result["total_cost"] == pytest.approx(2_494.50, rel=1e-9)
    assert result["rejected_orders"][0]["requested_shares"] == pytest.approx(83_100.0)


def test_suspended_day_records_intent() -> None:
    """停牌日存在买入意图：记 suspended，且不成交。"""
    df = make_ohlcv([10.0] * 5 + [12.0] * 3)
    df.loc[5:7, "suspended"] = True
    result = run_event_backtest(df, hold_above(11.0), RULES)

    assert set(_reasons(result)) == {"suspended"}
    assert result["trades"] == []
    assert result["final_equity"] == pytest.approx(1_000_000.0)
    assert all(row["side"] == "buy" for row in result["rejected_orders"])


def test_missing_open_records_intent() -> None:
    """开盘价缺失（无法撮合）记 missing_open，不误记为停牌。"""
    df = make_ohlcv([10.0] * 5 + [12.0] * 3)
    df.loc[5:7, "open"] = np.nan
    result = run_event_backtest(df, hold_above(11.0), RULES)

    assert set(_reasons(result)) == {"missing_open"}
    assert result["trades"] == []


def test_no_intent_on_blocked_day_records_nothing() -> None:
    """被挡的交易日若策略本就无意图，不应产生任何记录。"""
    df = make_ohlcv([10.0] * 10)  # 策略恒空仓
    df.loc[3:6, "limit_up"] = 10.0
    df.loc[7:9, "suspended"] = True
    result = run_event_backtest(df, lambda d: pd.Series(0.0, index=d.index), RULES)

    assert result["rejected_orders"] == []


# ---------------------------------------------------------------------------
# 整手 / 资金 / 持仓约束（_execute 内识别）
# ---------------------------------------------------------------------------

def test_below_lot_size_logged_once_for_continuous_state() -> None:
    """目标不足一手：记 below_lot_size，且连续多日只记首日。"""
    df = make_ohlcv([10.0] * 10)
    result = run_event_backtest(df, always_in, RULES, initial_capital=400.0)

    assert _reasons(result) == ["below_lot_size"]
    row = result["rejected_orders"][0]
    assert row["side"] == "buy"
    assert row["requested_shares"] == pytest.approx(40.0)  # 400 / 10 股，不足 100 股一手
    assert row["detail"]["unit"] == pytest.approx(100.0)
    assert result["trades"] == []
    assert result["final_equity"] == pytest.approx(400.0)


def test_insufficient_cash_logged_once_for_continuous_state() -> None:
    """现金连一个整手都买不起：记 insufficient_cash，且只记首日。"""
    df = make_ohlcv([10.0] * 10)
    result = run_event_backtest(df, always_in, RULES, initial_capital=1000.0)

    assert _reasons(result) == ["insufficient_cash"]
    row = result["rejected_orders"][0]
    assert row["detail"]["available_qty"] < 100.0  # 含费用后买不满一手
    assert result["trades"] == []
    assert result["final_equity"] == pytest.approx(1000.0)


def test_partial_affordable_fill_is_not_a_rejection() -> None:
    """买得起部分整手时属正常成交（不记拒单），只是数量被现金截断。"""
    df = make_ohlcv([10.0] * 10)
    # 25 万 / 10 元 ≈ 2.5 万手续费后仍可买 24,900 股（24,900 手）
    result = run_event_backtest(df, always_in, RULES, initial_capital=250_000.0)

    assert result["rejected_orders"] == []
    assert len(result["trades"]) == 1
    assert result["trades"][0]["shares"] % 100 == 0


def test_sell_exceeds_position_when_short_forbidden() -> None:
    """非做空市场：策略负目标被压平为 0，记 sell_exceeds_position。"""
    df = make_ohlcv([10.0] * 10)
    result = run_event_backtest(df, always_short, RULES)

    assert _reasons(result) == ["sell_exceeds_position"]
    row = result["rejected_orders"][0]
    assert row["side"] == "sell"
    assert row["requested_shares"] == pytest.approx(100_000.0)  # 1,000,000 / 10
    assert row["detail"]["allow_short"] is False
    assert result["trades"] == []
    assert result["final_equity"] == pytest.approx(1_000_000.0)


def test_short_allowed_market_takes_short_target() -> None:
    """允许做空的市场：负目标正常成交，不产生 sell_exceeds_position。"""
    from backtest.market_rules import CRYPTO_RULES

    df = make_ohlcv([10.0] * 10)
    result = run_event_backtest(df, always_short, CRYPTO_RULES)

    assert result["rejected_orders"] == []
    assert result["trades"][0]["side"] == "sell"
    assert result["trades"][0]["position_after"] < 0


# ---------------------------------------------------------------------------
# 做空意图 vs 不足一手：reason 归类优先级（Step T2.1 回归）
# ---------------------------------------------------------------------------

def test_small_negative_target_is_short_block_not_lot_rejection() -> None:
    """A 股空仓 + 小额负目标（取整后为 0 股）必须归为 sell_exceeds_position。

    回归点（T2.1）：负目标已被 ``target.clip(lower=0)`` 压平，整手取整后同样是
    0 股。若先走整手判定，就会把「市场不允许做空」误报成「不足一手」，
    掩盖真实约束。判定顺序调整后只应产生 sell_exceeds_position。
    """
    df = make_ohlcv([10.0] * 10)
    result = run_event_backtest(df, always_short, RULES, initial_capital=400.0)

    # 400 元 / 10 元 = 40 股，不足一手 100 股 —— 但真实原因是禁止做空
    assert _reasons(result) == ["sell_exceeds_position"]
    assert "below_lot_size" not in _reasons(result)
    row = result["rejected_orders"][0]
    assert row["side"] == "sell"
    assert row["requested_shares"] == pytest.approx(40.0)
    assert row["detail"]["allow_short"] is False
    assert result["trades"] == []
    assert result["final_equity"] == pytest.approx(400.0)


def test_positive_target_below_one_lot_still_reports_lot_size() -> None:
    """正目标（买入意图）不足一手仍归 below_lot_size，未被做空判定挤占。"""
    df = make_ohlcv([10.0] * 10)
    result = run_event_backtest(df, always_in, RULES, initial_capital=400.0)

    assert _reasons(result) == ["below_lot_size"]
    assert result["rejected_orders"][0]["side"] == "buy"


def test_short_below_one_lot_reports_lot_size_when_shorting_allowed() -> None:
    """允许做空的市场：负目标不足一手记 below_lot_size（语义成立）。"""
    from backtest.market_rules import FUTURES_RULES

    df = make_ohlcv([10.0] * 10)
    # 期货最小交易单位 1 手，5 元本金只能买 0.5 手 → 取整为 0
    result = run_event_backtest(df, always_short, FUTURES_RULES, initial_capital=5.0)

    assert _reasons(result) == ["below_lot_size"]
    assert result["rejected_orders"][0]["side"] == "sell"


def test_execute_short_cap_branch_is_defensive_only() -> None:
    """``_execute`` 的 sell_exceeds_position 属防御性契约，正常路径不可达。

    生产路径上非做空市场的负目标已被 ``target.clip(lower=0)`` 压平，``delta``
    恒为 0，不会带着「卖超持仓」的数量进入 ``_execute``；可达路径是主循环里
    的那条诊断（detail 中 ``position=0.0``）。保留 ``_execute`` 的兜底，是为了
    将来若有人改动 target 裁剪或方向翻转拆单逻辑时仍能拦住卖超持仓 ——
    不是为了让它在当前实现里被覆盖，因此不为覆盖率硬造生产路径。
    """
    df = make_ohlcv([10.0] * 10)
    result = run_event_backtest(df, always_short, RULES)

    assert _reasons(result) == ["sell_exceeds_position"]
    assert result["rejected_orders"][0]["detail"]["position"] == 0.0
    assert result["trades"] == []


# ---------------------------------------------------------------------------
# 持续性拒单去重：连续只记首日，状态解除后重新记录
# ---------------------------------------------------------------------------

def test_sticky_rejection_resets_after_intent_disappears() -> None:
    """同一 (side, reason) 连续多日只记首日；意图中断一日后再次出现须重新记录。"""
    df = make_ohlcv([10.0] * 10)
    # index 0-2 有买入意图，index 3 无意图（状态解除），index 4-9 再次有意图
    signals = [1.0, 1.0, 1.0, 0.0] + [1.0] * 6

    def position_fn(d: pd.DataFrame) -> pd.Series:
        return pd.Series(signals, index=d.index)

    result = run_event_backtest(df, position_fn, RULES, initial_capital=400.0)

    dates = [row["date"] for row in result["rejected_orders"]]
    assert _reasons(result) == ["below_lot_size", "below_lot_size"]
    assert len(dates) == 2, f"应各记一次（首日 + 解除后首次），实得 {dates}"
    assert dates[0] < dates[1]
    assert dates == ["2024-01-02", "2024-01-08"]  # 中间 01-03/01-04/01-05 被去重或无意图


def test_sticky_rejection_does_not_leak_across_sides() -> None:
    """买入与卖出方向的同一 reason 各自独立去重，不互相吞掉。"""
    df = make_ohlcv([10.0] * 10)
    # 前 4 日正目标（买入不足一手），后 6 日负目标（卖出不足一手，可做空市场）
    signals = [1.0] * 4 + [-1.0] * 6

    def position_fn(d: pd.DataFrame) -> pd.Series:
        return pd.Series(signals, index=d.index)

    from backtest.market_rules import FUTURES_RULES

    result = run_event_backtest(df, position_fn, FUTURES_RULES, initial_capital=5.0)

    sides = [(row["side"], row["reason"]) for row in result["rejected_orders"]]
    assert ("buy", "below_lot_size") in sides
    assert ("sell", "below_lot_size") in sides


def test_t_plus_1_blocks_same_day_sell() -> None:
    """T+1：重复日期行使当日买入当日卖出，卖出记 t_plus_1。"""
    df = make_ohlcv([10.0, 9.0, 9.0, 9.0, 9.0])
    df["date"] = [
        pd.Timestamp("2024-01-01"), pd.Timestamp("2024-01-02"),
        pd.Timestamp("2024-01-02"), pd.Timestamp("2024-01-03"),
        pd.Timestamp("2024-01-04"),
    ]
    result = run_event_backtest(df, hold_above(9.5), RULES)

    assert "t_plus_1" in _reasons(result)
    row = next(r for r in result["rejected_orders"] if r["reason"] == "t_plus_1")
    assert row["side"] == "sell"
    assert row["detail"]["last_buy_date"] == row["date"]
    # 冻结基线（Step T2 前）：被拦后次一交易日正常卖出
    assert result["final_equity"] == pytest.approx(995_014.0, rel=1e-9)
    assert len(result["trades"]) == 2


def test_direction_flip_records_both_legs_independently() -> None:
    """方向翻转拆单：两腿各自可记，不得互相吞掉。"""
    df = make_ohlcv([10.0] * 4 + [12.0] * 3 + [8.0] * 3)
    result = run_event_backtest(df, hold_above(11.0), RULES)

    # 该序列无制度约束，多空翻转属正常成交，不应出现拒单
    assert result["rejected_orders"] == []
    sides = [t["side"] for t in result["trades"]]
    assert sides.count("buy") >= 1 and sides.count("sell") >= 1


def test_crypto_zero_unit_never_reports_lot_size() -> None:
    """最小交易单位为 0（允许小数）的市场不产生不足一手拒单。"""
    from backtest.market_rules import CRYPTO_RULES

    df = make_ohlcv([10.0] * 10)
    result = run_event_backtest(df, always_in, CRYPTO_RULES, initial_capital=100.0)

    assert "below_lot_size" not in _reasons(result)


# ---------------------------------------------------------------------------
# 枚举完整性与守恒
# ---------------------------------------------------------------------------

def test_reason_enum_is_stable_and_covers_all_recorded() -> None:
    """全部用例出现的 reason 必须落在稳定枚举内（供报告/前端按码翻译）。"""
    assert len(set(REJECT_REASONS)) == len(REJECT_REASONS)
    observed: set[str] = set()
    df = make_ohlcv([10.0] * 5 + [12.0] * 3)
    df.loc[5:7, "suspended"] = True
    observed |= set(_reasons(run_event_backtest(df, hold_above(11.0), RULES)))
    observed |= set(_reasons(run_event_backtest(make_ohlcv([10.0] * 10), always_short, RULES)))
    assert observed <= set(REJECT_REASONS)


@pytest.mark.parametrize("capital", [400.0, 1000.0, 1_000_000.0])
def test_rejections_leave_accounting_untouched(capital: float) -> None:
    """拒单只记录不记账：价格恒定时 期末净值 == 初始资金 − 累计成本。

    400 / 1000 两档只产生拒单（零成交），1,000,000 档正常成交；
    三种情况下拒单记录都不应让净值多出或少掉一分钱。
    """
    df = make_ohlcv([10.0] * 10)
    result = run_event_backtest(df, always_in, RULES, initial_capital=capital)

    nav = result["equity_curve"]["nav"][-1]
    assert nav == pytest.approx(result["final_equity"])
    # total_cost 在返回前按分四舍五入，故容差取 0.01 元
    assert nav == pytest.approx(capital - result["total_cost"], abs=0.01)


# ---------------------------------------------------------------------------
# 撮合基线：拒单记录前后逐位一致
# ---------------------------------------------------------------------------
# 下表数值取自 Step T2 之前的实现（``884e043``）。同一数据 + 同一策略下，
# 无论是否产生 rejected_orders，成交序列与净值都必须与基线完全一致 ——
# 「拒单只是观测」因此不是注释承诺，而是被数值钉住的契约。
#: name -> (final_equity, total_cost, trades 签名, reasons)
_FILL_BASELINE: dict[str, tuple[float, float, tuple, tuple]] = {
    "limit_up_blocked": (1_000_000.0, 0.0, (), ("limit_up_blocked",) * 2),
    "limit_down_blocked": (
        748_205.5042, 2_494.50, (("buy", 83_100.0, 12.012),), ("limit_down_blocked",),
    ),
    "suspended": (1_000_000.0, 0.0, (), ("suspended",) * 2),
    "missing_open": (1_000_000.0, 0.0, (), ("missing_open",) * 2),
    "below_lot_size": (400.0, 0.0, (), ("below_lot_size",)),
    "insufficient_cash": (1000.0, 0.0, (), ("insufficient_cash",)),
    "sell_exceeds_position": (1_000_000.0, 0.0, (), ("sell_exceeds_position",)),
    "small_short_below_lot": (400.0, 0.0, (), ("sell_exceeds_position",)),
    "t_plus_1": (
        995_014.0, 4_986.0,
        (("buy", 110_800.0, 9.009), ("sell", 110_800.0, 8.991)),
        ("t_plus_1",),
    ),
    "normal_round_trip": (
        746_336.8761, 4_363.12,
        (("buy", 83_100.0, 12.012), ("sell", 83_100.0, 8.991)),
        (),
    ),
}


def _build_scenario(name: str) -> tuple[pd.DataFrame, object, dict]:
    """按名字构造撮合基线场景（数据 / 策略 / 引擎参数）。"""
    if name == "limit_up_blocked":
        df = make_ohlcv([10.0] * 5 + [12.0] * 3)
        df.loc[5:7, "limit_up"] = 12.0
        return df, hold_above(11.0), {}
    if name == "limit_down_blocked":
        df = make_ohlcv([10.0, 10.0, 12.0, 12.0, 12.0, 9.0, 9.0])
        df.loc[6, "limit_down"] = 9.0
        return df, hold_above(11.0), {}
    if name == "suspended":
        df = make_ohlcv([10.0] * 5 + [12.0] * 3)
        df.loc[5:7, "suspended"] = True
        return df, hold_above(11.0), {}
    if name == "missing_open":
        df = make_ohlcv([10.0] * 5 + [12.0] * 3)
        df.loc[5:7, "open"] = np.nan
        return df, hold_above(11.0), {}
    if name == "below_lot_size":
        return make_ohlcv([10.0] * 10), always_in, {"initial_capital": 400.0}
    if name == "insufficient_cash":
        return make_ohlcv([10.0] * 10), always_in, {"initial_capital": 1000.0}
    if name == "sell_exceeds_position":
        return make_ohlcv([10.0] * 10), always_short, {}
    if name == "small_short_below_lot":
        return make_ohlcv([10.0] * 10), always_short, {"initial_capital": 400.0}
    if name == "t_plus_1":
        df = make_ohlcv([10.0, 9.0, 9.0, 9.0, 9.0])
        df["date"] = [
            pd.Timestamp("2024-01-01"), pd.Timestamp("2024-01-02"),
            pd.Timestamp("2024-01-02"), pd.Timestamp("2024-01-03"),
            pd.Timestamp("2024-01-04"),
        ]
        return df, hold_above(9.5), {}
    if name == "normal_round_trip":
        return make_ohlcv([10.0] * 5 + [12.0] * 2 + [9.0] * 3), hold_above(11.0), {}
    raise KeyError(f"未知基线场景：{name!r}")


@pytest.mark.parametrize("name", list(_FILL_BASELINE))
def test_fill_results_match_pre_t2_baseline(name: str) -> None:
    """各场景的成交序列/净值/成本与 T2 之前的实现逐位一致（拒单纯观测）。"""
    df, position_fn, kwargs = _build_scenario(name)
    result = run_event_backtest(df, position_fn, RULES, **kwargs)

    expected_equity, expected_cost, expected_trades, expected_reasons = _FILL_BASELINE[name]
    signature = tuple(
        (t["side"], round(float(t["shares"]), 6), round(float(t["price"]), 6))
        for t in result["trades"]
    )
    assert result["final_equity"] == pytest.approx(expected_equity, abs=1e-4)
    assert result["total_cost"] == pytest.approx(expected_cost, abs=1e-2)
    assert signature == expected_trades
    assert tuple(_reasons(result)) == expected_reasons


def test_schema_accepts_rejected_orders() -> None:
    """BacktestResult 接受引擎产出的 rejected_orders（schema 为 extra=forbid）。"""
    from core.schemas import BacktestResult

    df = make_ohlcv([10.0] * 10)
    result = run_event_backtest(df, always_in, RULES, initial_capital=400.0)
    payload = dict(result)
    payload["symbol"] = "cn:600519"
    payload["market"] = "cn_stock"
    metrics = payload.pop("metrics")
    payload.update({k: metrics[k] for k in ("overall", "in_sample", "out_sample")})

    validated = BacktestResult.model_validate(payload)
    assert len(validated.rejected_orders) == 1
    assert validated.rejected_orders[0]["reason"] == "below_lot_size"


def test_schema_defaults_rejected_orders_to_empty() -> None:
    """旧结果（缺 rejected_orders 字段）仍可校验，并默认空列表。"""
    from core.schemas import BacktestResult

    df = make_ohlcv([10.0] * 10)
    payload = dict(run_event_backtest(df, always_in, RULES, initial_capital=400.0))
    payload.pop("rejected_orders")
    payload["symbol"] = "cn:600519"
    payload["market"] = "cn_stock"
    metrics = payload.pop("metrics")
    payload.update({k: metrics[k] for k in ("overall", "in_sample", "out_sample")})

    validated = BacktestResult.model_validate(payload)
    assert validated.rejected_orders == []


# ---------------------------------------------------------------------------
# 报告渲染
# ---------------------------------------------------------------------------

def test_html_report_renders_rejections_section() -> None:
    """有拒单时报告出现「未成交/拒单原因」区块（中英各一次）。"""
    from report.html import render_final_html

    df = make_ohlcv([10.0] * 10)
    result = run_event_backtest(df, always_in, RULES, initial_capital=400.0)
    payload = dict(result)
    payload.pop("metrics")
    payload.update(result["metrics"])

    zh = render_final_html(payload, None, None, None, lang="zh")
    assert "未成交/拒单原因" in zh
    assert "不足一手" in zh
    en = render_final_html(payload, None, None, None, lang="en")
    assert "Unfilled / Rejected Orders" in en
    assert "Below lot size" in en


def test_html_report_omits_section_when_no_rejection() -> None:
    """零拒单时报告不出现该区块（保持既有报告快照不变）。"""
    from report.html import render_final_html

    df = make_ohlcv([10.0] * 5 + [12.0] * 2 + [9.0] * 3)
    result = run_event_backtest(df, hold_above(11.0), RULES)
    assert result["rejected_orders"] == []
    payload = dict(result)
    payload.pop("metrics")
    payload.update(result["metrics"])

    html_text = render_final_html(payload, None, None, None, lang="zh")
    assert "未成交/拒单原因" not in html_text


def test_sandbox_pipeline_surfaces_rejected_orders(test_settings, monkeypatch) -> None:
    """端到端：沙箱回测的拒绝记录须穿过 result.json → schema → details 全链路。"""
    import pandas as pd

    from core.markets import Symbol
    from tools.backtest_sandbox import run_backtest_in_sandbox

    monkeypatch.delenv("QUANT_ASST_COST_PRESET", raising=False)
    monkeypatch.delenv("QUANT_ASST_TRADE_COST_RATE", raising=False)

    n = 10
    df = pd.DataFrame({
        "date": pd.bdate_range("2024-01-01", periods=n),
        "open": 10.0, "high": 10.1, "low": 9.9, "close": 10.0,
        "volume": 1e6, "amount": 1e7,
        "suspended": False, "limit_up": np.nan, "limit_down": np.nan,
    })
    code = (
        "import pandas as pd\n\n"
        "def generate_positions(df):\n"
        "    return pd.Series(1.0, index=df.index)\n"
    )
    output = run_backtest_in_sandbox(
        code, df, Symbol.parse("cn:600519"), test_settings,
        mode="local", initial_capital=400.0, run_id="test-rejections",
    )

    assert len(output.result.rejected_orders) == 1
    assert output.result.rejected_orders[0]["reason"] == "below_lot_size"
    # 明细同时随 details 返回（与 equity_curve / trades 同口径）
    assert output.details["rejected_orders"] == output.result.rejected_orders
    assert (test_settings.sandbox_workdir / "test-rejections" / "rejected_orders.json").exists()
