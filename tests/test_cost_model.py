"""交易成本与滑点模型测试（Step T1 / T1.1）。

覆盖：最低佣金边界、买卖双边费用方向、印花税仅卖出、滑点方向与原始价保留、
费率配置覆盖、零费率退化、现金/持仓守恒、成本分项汇总、毛净口径分离、
成交级净盈亏（``pnl_net`` 与现金变动一致性、胜率用净口径、空头对称口径），
以及 legacy 打包口径的资金计算回归（确保分项重构未改变历史行为）。

全部使用合成数据，不依赖网络。
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest

from backtest.engine import run_event_backtest
from backtest.market_rules import CN_STOCK_LEGACY_RULES, CN_STOCK_RULES, CRYPTO_RULES


def make_ohlcv(prices: list[float]) -> pd.DataFrame:
    """构造标准 OHLCV 合成数据（open=close=给定价格，含约定列）。"""
    return make_ohlcv_oc(prices, prices)


def make_ohlcv_oc(opens: list[float], closes: list[float]) -> pd.DataFrame:
    """构造 open/close 分离的合成数据（用于「跳空开盘」类撮合场景）。"""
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
    """恒满仓策略（用于单点买入/卖出成本校验）。"""
    return pd.Series(1.0, index=df.index)


def hold_above(threshold: float):
    """收盘价高于阈值满仓、否则空仓（用于制造买卖往返）。"""
    def generate_positions(df: pd.DataFrame) -> pd.Series:
        return (df.set_index("date")["close"] > threshold).astype(float)
    return generate_positions


#: 买入（index6）→ 卖出（index8）的最小往返场景
_ROUND_TRIP = [10.0] * 5 + [12.0] * 2 + [9.0] * 3


# ---------------------------------------------------------------------------
# 最低佣金 / 双边费用
# ---------------------------------------------------------------------------

def test_min_commission_floor_applies() -> None:
    """小额成交：佣金取单笔最低 5 元，而不是 成交额 × 万 2.5。"""
    df = make_ohlcv([10.0] * 10)
    result = run_event_backtest(df, always_in, CN_STOCK_RULES, initial_capital=20_000)
    buy = result["trades"][0]
    assert buy["amount"] * 0.00025 < 5.0            # 费率口径下不足 5 元
    assert buy["commission"] == pytest.approx(5.0)  # 实际按最低 5 元收


def test_commission_follows_rate_when_above_floor() -> None:
    """大额成交：佣金按费率（万 2.5）计，高于最低 5 元。"""
    df = make_ohlcv([10.0] * 10)
    result = run_event_backtest(df, always_in, CN_STOCK_RULES, initial_capital=1_000_000)
    buy = result["trades"][0]
    assert buy["commission"] == pytest.approx(buy["amount"] * 0.00025, abs=0.01)
    assert buy["commission"] > 5.0


def test_commission_charged_on_both_sides() -> None:
    """佣金双边收取：买入与卖出两笔都产生佣金。"""
    df = make_ohlcv(_ROUND_TRIP)
    result = run_event_backtest(df, hold_above(10.5), CN_STOCK_RULES, initial_capital=100_000)
    buys = [t for t in result["trades"] if t["side"] == "buy"]
    sells = [t for t in result["trades"] if t["side"] == "sell"]
    assert buys and sells
    assert buys[0]["commission"] > 0
    assert sells[0]["commission"] > 0


# ---------------------------------------------------------------------------
# 印花税
# ---------------------------------------------------------------------------

def test_stamp_tax_sell_only() -> None:
    """印花税仅卖出单边：买入为 0，卖出按成交额 0.05% 计。"""
    df = make_ohlcv(_ROUND_TRIP)
    result = run_event_backtest(df, hold_above(10.5), CN_STOCK_RULES, initial_capital=100_000)
    buy = next(t for t in result["trades"] if t["side"] == "buy")
    sell = next(t for t in result["trades"] if t["side"] == "sell")
    assert buy["stamp_tax"] == 0.0
    assert sell["stamp_tax"] == pytest.approx(sell["amount"] * 0.0005, abs=0.01)
    assert sell["stamp_tax"] > 0


# ---------------------------------------------------------------------------
# 滑点
# ---------------------------------------------------------------------------

def test_slippage_direction_and_raw_price_kept() -> None:
    """滑点不利偏移：买入成交价上移、卖出成交价下移；原始开盘价保留。"""
    df = make_ohlcv(_ROUND_TRIP)
    result = run_event_backtest(df, hold_above(10.5), CN_STOCK_RULES, initial_capital=100_000)
    buy = next(t for t in result["trades"] if t["side"] == "buy")
    sell = next(t for t in result["trades"] if t["side"] == "sell")

    assert buy["price_raw"] == pytest.approx(12.0)
    assert buy["price"] == pytest.approx(12.0 * 1.0005, abs=1e-6)   # 买上偏 5bps
    assert buy["price"] > buy["price_raw"]

    assert sell["price_raw"] == pytest.approx(9.0)
    assert sell["price"] == pytest.approx(9.0 * 0.9995, abs=1e-6)   # 卖下偏 5bps
    assert sell["price"] < sell["price_raw"]

    # 滑点成本 = 数量 × |成交价 − 原始价|，且与成交价方向一致
    assert buy["slippage_cost"] == pytest.approx(
        buy["shares"] * (buy["price"] - buy["price_raw"]), abs=0.02
    )
    assert sell["slippage_cost"] == pytest.approx(
        sell["shares"] * (sell["price_raw"] - sell["price"]), abs=0.02
    )


def test_zero_slippage_uses_raw_price() -> None:
    """滑点可设 0：成交价为原始开盘价，滑点成本为 0。"""
    rules = CN_STOCK_RULES.with_overrides(slippage_bps=0)
    df = make_ohlcv([10.0] * 10)
    result = run_event_backtest(df, always_in, rules, initial_capital=100_000)
    buy = result["trades"][0]
    assert buy["price"] == pytest.approx(buy["price_raw"])
    assert buy["slippage_cost"] == 0.0


# ---------------------------------------------------------------------------
# 配置覆盖 / 退化
# ---------------------------------------------------------------------------

def test_rate_override_changes_commission() -> None:
    """费率可配置：覆盖 commission_rate 后佣金按新费率计（撮合内无硬编码）。"""
    rules = CRYPTO_RULES.with_overrides(commission_rate=0.002, min_commission=0.0)
    df = make_ohlcv([10.0] * 10)
    result = run_event_backtest(df, always_in, rules, initial_capital=100_000)
    buy = result["trades"][0]
    assert buy["commission"] == pytest.approx(buy["amount"] * 0.002, abs=0.01)


def test_zero_fee_degrades_to_gross_return() -> None:
    """零费率 + 零滑点：总成本为 0，毛收益率与净收益率完全一致（退化校验）。"""
    rules = CN_STOCK_RULES.with_overrides(
        commission_rate=0.0,
        min_commission=0.0,
        stamp_tax_rate=0.0,
        stamp_tax_rate_buy=0.0,
        transfer_fee_rate=0.0,
        slippage_bps=0,
    )
    df = make_ohlcv(_ROUND_TRIP)
    result = run_event_backtest(df, hold_above(10.5), rules, initial_capital=100_000)
    overall = result["metrics"]["overall"]
    assert result["total_cost"] == 0.0
    assert all(t["cost"] == 0.0 for t in result["trades"])
    assert overall["gross_total_return"] == pytest.approx(overall["total_return"], abs=1e-12)
    assert overall["net_total_return"] == pytest.approx(overall["total_return"], abs=1e-12)


# ---------------------------------------------------------------------------
# 毛 / 净口径
# ---------------------------------------------------------------------------

def test_gross_and_net_returns_are_separated() -> None:
    """毛收益率不低于净收益率，且差额与成本口径自洽。"""
    df = make_ohlcv([10.0, 10.0, 10.0, 10.0, 10.0, 11.0, 12.0, 13.0, 14.0, 15.0])
    result = run_event_backtest(df, hold_above(10.5), CN_STOCK_RULES, initial_capital=100_000)
    overall = result["metrics"]["overall"]
    assert overall["gross_total_return"] > overall["net_total_return"]
    assert overall["net_total_return"] == pytest.approx(overall["total_return"], abs=1e-12)
    # 毛净值 = 净净值 + 累计成本（同成交序列反事实，可精确加回）
    nav = result["equity_curve"]["nav"][-1]
    gross = result["equity_curve"]["gross_nav"][-1]
    assert gross == pytest.approx(nav + result["total_cost"], abs=0.05)


def test_cost_breakdown_sums_to_total() -> None:
    """成本分项（佣金/印花税/过户费/滑点）之和等于总成本。"""
    df = make_ohlcv(_ROUND_TRIP)
    result = run_event_backtest(df, hold_above(10.5), CN_STOCK_RULES, initial_capital=100_000)
    cb = result["cost_breakdown"]
    assert cb["total"] == pytest.approx(result["total_cost"], abs=0.01)
    parts = cb["commission"] + cb["stamp_tax"] + cb["transfer_fee"] + cb["slippage"]
    assert parts == pytest.approx(cb["total"], abs=0.02)
    assert cb["stamp_tax"] > 0 and cb["transfer_fee"] > 0 and cb["slippage"] > 0


# ---------------------------------------------------------------------------
# 成交级净盈亏（Step T1.1）
# ---------------------------------------------------------------------------

def test_pnl_net_equals_cash_change_on_full_round_trip() -> None:
    """完整买卖且无持仓残留：卖出笔净盈亏 = 期末净值 − 初始资金（现金守恒）。"""
    df = make_ohlcv(_ROUND_TRIP)
    initial = 100_000.0
    result = run_event_backtest(df, hold_above(10.5), CN_STOCK_RULES, initial_capital=initial)
    sell = next(t for t in result["trades"] if t["side"] == "sell")

    assert result["trades"][-1]["position_after"] == 0.0  # 无持仓残留
    assert sell["pnl_net"] == pytest.approx(result["final_equity"] - initial, abs=0.02)


def test_pnl_net_is_below_gross_pnl() -> None:
    """净盈亏严格小于毛盈亏（explicit 费用已扣除，滑点两边都已含在成交价里）。"""
    df = make_ohlcv(_ROUND_TRIP)
    result = run_event_backtest(df, hold_above(10.5), CN_STOCK_RULES, initial_capital=100_000)
    buy = next(t for t in result["trades"] if t["side"] == "buy")
    sell = next(t for t in result["trades"] if t["side"] == "sell")

    # 毛盈亏只反映价差；开仓笔两列均为 0（费用资本化进基准）
    assert buy["pnl"] == 0.0 and buy["pnl_net"] == 0.0
    assert sell["pnl"] == pytest.approx(
        (sell["price"] - buy["price"]) * sell["shares"], abs=0.02
    )
    assert sell["pnl_net"] < sell["pnl"]
    # 差额 ≈ 买卖双边 explicit 费用（佣金+过户费；印花税仅卖出）
    fee_total = buy["cost"] + sell["cost"]
    assert (sell["pnl"] - sell["pnl_net"]) == pytest.approx(fee_total, abs=0.02)


def test_win_rate_uses_net_pnl() -> None:
    """胜率按净口径：毛盈利但净亏损的一笔必须计为负（旧口径会误计为胜）。"""
    df = make_ohlcv_oc(
        opens=[10.0] * 5 + [10.0, 10.0, 10.0, 10.03, 10.03],
        closes=[10.0] * 4 + [10.2, 10.2, 10.2, 9.8, 9.8, 9.8],
    )
    # 旧打包口径（0.15% 双边 + 10bps 滑点）费用更高，便于构造「毛盈净亏」
    result = run_event_backtest(
        df, hold_above(10.1), CN_STOCK_LEGACY_RULES, initial_capital=100_000
    )
    sell = next(t for t in result["trades"] if t["side"] == "sell")
    assert sell["pnl"] > 0.0            # 毛口径为正
    assert sell["pnl_net"] < 0.0        # 净口径为负
    assert result["metrics"]["overall"]["win_rate"] == 0.0


def test_short_round_trip_uses_symmetric_net_fees() -> None:
    """空头路径费用口径对称：平空笔净盈亏 = 期末净值 − 初始资金，且净 < 毛。"""
    df = make_ohlcv_oc(
        opens=[10.0] * 6 + [10.0, 8.5, 8.5, 8.0],
        closes=[10.0] * 6 + [9.0, 9.0, 9.6, 9.6],
    )

    def short_on_dip(frame: pd.DataFrame) -> pd.Series:
        close = frame.set_index("date")["close"]
        return (close < 9.5).astype(float) * -1

    initial = 100_000.0
    result = run_event_backtest(
        df, short_on_dip, CRYPTO_RULES, initial_capital=initial
    )
    cover = next(t for t in result["trades"] if t["side"] == "buy")
    assert cover["position_after"] == 0.0
    assert cover["pnl"] > 0.0
    assert cover["pnl_net"] < cover["pnl"]
    assert cover["pnl_net"] == pytest.approx(result["final_equity"] - initial, abs=0.02)


# ---------------------------------------------------------------------------
# 现金 / 持仓守恒
# ---------------------------------------------------------------------------

def test_cash_and_position_conservation() -> None:
    """记账守恒：期末净值 = 初始资金 − Σ买入(金额+费用) + Σ卖出(金额−费用) + 持仓市值。"""
    df = make_ohlcv(_ROUND_TRIP)
    initial = 100_000.0
    result = run_event_backtest(df, hold_above(10.5), CN_STOCK_RULES, initial_capital=initial)

    trades = result["trades"]
    shares = sum(t["shares"] if t["side"] == "buy" else -t["shares"] for t in trades)
    cash = initial
    for t in trades:
        if t["side"] == "buy":
            cash -= t["amount"] + t["cost"]
        else:
            cash += t["amount"] - t["cost"]

    close_last = float(df["close"].iloc[-1])
    assert result["final_equity"] == pytest.approx(cash + shares * close_last, abs=0.05)
    # 现金不得为负（最低佣金与费率均已预留）
    assert cash >= -0.01


# ---------------------------------------------------------------------------
# legacy 打包口径回归
# ---------------------------------------------------------------------------

def test_legacy_preset_preserves_bundled_cash_flow() -> None:
    """旧「双边各 0.15% 总口径」的资金计算逐位复现（分项重构不得改变历史行为）。"""
    initial = 50_000.0
    df = make_ohlcv([10.0] * 5 + [11.0] * 5)
    result = run_event_backtest(
        df, hold_above(10.5), CN_STOCK_LEGACY_RULES, initial_capital=initial
    )
    buy = result["trades"][0]

    # 旧实现公式：price_eff = open × (1 + 0.001)；佣金 = 成交额 × 0.0015（无最低佣金）
    price_eff = 11.0 * (1 + 0.001)
    affordable = initial / (price_eff * (1 + 0.0015))
    qty = math.floor(affordable / 100) * 100
    amount = qty * price_eff
    cost = amount * 0.0015
    expected_cash = initial - amount - cost
    expected_equity = expected_cash + qty * 11.0

    assert buy["shares"] == qty
    assert buy["price"] == pytest.approx(price_eff, abs=1e-6)
    assert buy["cost"] == pytest.approx(cost, abs=0.01)
    assert buy["stamp_tax"] == 0.0 and buy["transfer_fee"] == 0.0
    assert result["final_equity"] == pytest.approx(expected_equity, abs=0.02)
