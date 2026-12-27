"""绩效指标计算：收益、年化、最大回撤、夏普、胜率。

全部函数输入为净值/收益序列，输出为纯数值 —— 结果由引擎打包进
BacktestResult（Pydantic），Agent 只能引用不得自造（硬约束 1）。
"""

from __future__ import annotations

import numpy as np
import pandas as pd


def total_return(nav: pd.Series) -> float:
    """区间总收益率。"""
    if len(nav) < 2 or nav.iloc[0] == 0:
        return 0.0
    return float(nav.iloc[-1] / nav.iloc[0] - 1)


def annual_return(nav: pd.Series) -> float | None:
    """年化收益率：按首尾日期的自然日数几何外推（不依赖交易日历）。"""
    if len(nav) < 2 or nav.iloc[0] <= 0:
        return None
    days = (nav.index[-1] - nav.index[0]).days
    if days <= 0:
        return None
    return float((nav.iloc[-1] / nav.iloc[0]) ** (365.25 / days) - 1)


def max_drawdown(nav: pd.Series) -> float:
    """最大回撤（负值）：min(nav / 累计峰值 - 1)。"""
    if len(nav) < 2:
        return 0.0
    peak = nav.cummax()
    dd = nav / peak - 1
    return float(dd.min())


def sharpe(nav: pd.Series, periods_per_year: int = 252) -> float | None:
    """夏普比率（无风险利率 0）：日收益均值 / 日收益标准差 × 年化开方。

    periods_per_year：常规市场 252；加密货币 7x24 传 365。
    """
    ret = nav.pct_change().dropna()
    if len(ret) < 2 or float(ret.std(ddof=1)) == 0.0:
        return None
    return float(ret.mean() / ret.std(ddof=1) * np.sqrt(periods_per_year))


def win_rate(pnl_list: list[float]) -> float | None:
    """按笔胜率：盈利笔数 / 总笔数（0 笔成交返回 None）。"""
    if not pnl_list:
        return None
    wins = sum(1 for p in pnl_list if p > 0)
    return wins / len(pnl_list)


def compute_metrics(
    nav: pd.Series,
    trades_pnl: list[float],
    periods_per_year: int = 252,
    n_trades: int | None = None,
    gross_nav: pd.Series | None = None,
    period_cost: float = 0.0,
) -> dict[str, float | int | None]:
    """一次性计算全组指标，输出与 core.schemas.BacktestMetrics 字段对齐。

    Args:
        nav: 净值序列（**净口径**：已扣佣金/印花税/过户费/滑点）。
        trades_pnl: **平仓（卖出）笔**的已实现**净**盈亏（``trades[].pnl_net``），
            用于胜率统计；滑点已含在成交价内，explicit 费用已在 pnl_net 中扣除。
        periods_per_year: 年化因子。
        n_trades: 成交总笔数（买+卖）；缺省回退为 ``len(trades_pnl)``。
            显式传入是为了让 ``n_trades`` 表示「成交笔数」而非「平仓笔数」——
            买入后持有到区间结束的策略不应被误报为零成交。
        gross_nav: 毛净值序列；缺省 None 表示无法计算毛口径（``gross_total_return``
            为 None）。
            ⚠️ 口径边界：``gross_nav`` = 净净值 + 累计成本，是「**同一成交序列回补
            成本**」的反事实口径，**不是**零费率重新撮合的结果——费率会改变可买
            数量、整手取整与再平衡节奏，因此它不能解读为「若不收费真实能赚多少」。
            区间切分场景下必须按区间 rebase：样本外应传 ``nav + (cum_cost − 样本内
            累计成本)``，使毛净值只回补本区间成本（否则样本内成本会成为分母偏移）。
        period_cost: 该区间内发生的成本合计（佣金 + 印花税 + 过户费 + 滑点）。

    Returns:
        ``total_return`` / ``net_total_return`` 为净口径（两者同值，净收益率显式命名），
        ``gross_total_return`` 为毛口径（同成交序列回补成本的反事实，非零费率重跑），
        ``total_cost`` 为该区间成本合计。净口径字段语义与历史版本完全一致，未被替换。
    """
    net_return = total_return(nav)
    return {
        "total_return": net_return,
        "net_total_return": net_return,
        "gross_total_return": None if gross_nav is None else total_return(gross_nav),
        "total_cost": float(period_cost),
        "annual_return": annual_return(nav),
        "max_drawdown": max_drawdown(nav),
        "sharpe": sharpe(nav, periods_per_year),
        "win_rate": win_rate(trades_pnl),
        "n_trades": len(trades_pnl) if n_trades is None else int(n_trades),
        "n_days": len(nav),
    }
