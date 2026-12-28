"""自研事件驱动日频回测引擎（仅依赖 pandas/numpy，可在沙箱内独立运行）。

硬约束 5 的落地清单：
1. **滑点**：成交价按不利方向偏移（买价 ×(1+s)、卖价 ×(1-s)），原始价与实际
   成交价分别记录在 ``trades[].price_raw`` / ``trades[].price``；
2. **手续费**：显式分项 —— 佣金（费率 + 单笔最低）+ 印花税（买/卖分开计）
   + 过户费（双边），见 :mod:`backtest.market_rules` 的成本预设；
3. **涨跌停**：成交开盘价触及涨停（买入）或跌停（卖出）时视为无法成交；
4. **停牌**：``suspended=True`` 的交易日禁止一切成交，净值照常记账；
5. **T+1**：显式记录最近买入日，当日买入当日禁止卖出（日频「信号次日执行」
   结构本身即满足 T+1，此处为防御性双保险）；
6. **样本外区间**：按 ``train_ratio`` 切分，样本内/外指标分别输出，供过拟合审计。
   样本外毛净值会**重新设定成本基数**（只回补样本外发生的成本），避免样本内累计
   成本成为样本外毛收益的分母偏移。

信号-执行分离（防未来函数的结构性保障）：
    策略函数在 t 日收盘后输出目标仓位 ``target[t]``，引擎在 t+1 日开盘执行 ——
    策略代码在结构上不可能用到未来数据成交（残留的越权取数由 Step 5 红队审计）。

记账模型（现金账户简化口径）：
- 多头：``NAV = cash + shares × close``；
- 空头（``allow_short`` 市场）：``shares < 0``，``NAV = cash + shares × close``（负市值），
  目标仓位幅值上限 = ``1 / margin_rate``（名义杠杆上限）；
- 期货逐日保证金追缴/强平暂未实现（Step 2 后增强），当前以杠杆上限近似。
"""

from __future__ import annotations

import math
from typing import Callable

import numpy as np
import pandas as pd

from backtest.market_rules import MarketRules
from backtest.metrics import compute_metrics

#: 策略函数签名：输入标准 OHLCV 全量 DataFrame，输出逐日目标仓位序列（index 与 df 对齐）
PositionFn = Callable[[pd.DataFrame], pd.Series]


#: 再平衡容差：目标占比与当前占比差异低于该阈值时不交易（贴近实盘的 rebalance band）
REBALANCE_TOL = 0.01

#: 拒单原因稳定枚举（Step T2）：对外契约，新增原因只能追加，不得改语义或改名。
REJECT_REASONS: tuple[str, ...] = (
    "suspended",             # 当日停牌，禁止成交
    "missing_open",          # 当日开盘价缺失，无法撮合
    "limit_up_blocked",      # 开盘价触及涨停，买不进
    "limit_down_blocked",    # 开盘价触及跌停，卖不出
    "t_plus_1",              # 当日买入，当日不可卖出
    "below_lot_size",        # 整手取整后目标为 0（不足一个交易单位）
    "insufficient_cash",     # 现金不足：可买数量为 0，或兜底校验不通过
    "sell_exceeds_position", # 非做空市场要求卖出超过持仓（含做空意图被压平）
    "other",                 # 兜底：未来新增约束在归类明确前使用
)

#: 持续性拒单原因：同一（方向, 原因）连续多日重复时只记首日，避免长区间刷屏。
#: 某日该状态未再触发即视为解除，去重基线随之复位（下次出现会重新记录）。
_STICKY_REJECT_REASONS: frozenset[str] = frozenset({
    "below_lot_size", "insufficient_cash", "sell_exceeds_position",
})


def _align_target(raw: object, df: pd.DataFrame) -> pd.Series:
    """把策略输出按**行序**对齐到 ``df.date``（返回索引类型无关）。

    历史 bug（2026-11 零成交事故）：策略返回以 ``df.index``（RangeIndex）为索引的
    ``Series`` 时，旧实现 ``target.reindex(df["date"])`` 会因索引类型不匹配而**全量
    落空**，再经 ``ffill().fillna(0.0)`` 变成全程零仓位 —— 回测「成功」但零成交、
    净值恒等于初始资金，且无任何报错。

    因此这里统一按位置取值、再挂 ``df.date`` 索引，并强制长度一致：
    - 兼容 ``RangeIndex`` / ``df.date`` / 任意索引的 ``Series``；
    - 兼容 ``numpy`` 数组（便于策略简化返回）；
    - 长度不符直接报错，杜绝静默错位。
    """
    if isinstance(raw, pd.Series):
        values = raw.to_numpy(dtype=float)
    else:
        values = np.asarray(raw, dtype=float)
    if values.ndim != 1 or len(values) != len(df):
        raise ValueError(
            f"策略输出 shape={values.shape} 与 K 线数 {len(df)} 不一致，无法对齐"
        )
    target = pd.Series(values, index=pd.Index(df["date"]), dtype=float)
    return target.ffill().fillna(0.0)


def run_event_backtest(
    df: pd.DataFrame,
    position_fn: PositionFn,
    rules: MarketRules,
    initial_capital: float = 1_000_000.0,
    train_ratio: float = 0.7,
    periods_per_year: int = 252,
) -> dict:
    """执行事件驱动日频回测。

    Args:
        df: 标准 OHLCV 数据（data.adapters.base schema，按 date 升序）。
        position_fn: 策略函数，输出与 ``df.date`` 对齐的目标仓位（1=满仓多头，
            0=空仓，-1=满仓空头；幅值受 1/margin_rate 限幅）。
        rules: 市场交易规则（frozen MarketRules）。
        initial_capital: 初始资金。
        train_ratio: 样本内占比（样本外 = 1 - train_ratio，硬约束 5）。
        periods_per_year: 年化因子（常规市场 252，加密货币 365）。

    Returns:
        含 equity_curve / trades / rejected_orders / metrics / out_sample_start /
        signal_nonzero_days 的字典（纯 JSON 可序列化，宿主侧再经 BacktestResult
        schema 校验）。``rejected_orders`` 为未成交意图的结构化记录（Step T2），
        仅用于解释「为什么没成交」，不参与撮合与记账。

    Raises:
        ValueError: 数据行数不足或策略输出与日历不对齐。
    """
    if len(df) < 5:
        raise ValueError(f"回测至少需要 5 根 K 线，收到 {len(df)} 根")
    if not isinstance(df.get("date"), pd.Series):
        raise ValueError("输入 df 必须包含标准列 date（见 data.adapters.base schema）")

    # ---- 策略信号：t 日收盘后确定，t+1 执行 ----
    target = _align_target(position_fn(df), df)
    raw_target = target.copy()  # 裁剪前信号（仅用于拒单诊断：做空意图被压平，不参与撮合）
    max_leverage = 1.0 / rules.margin_rate if rules.margin_rate > 0 else 1.0
    target = target.clip(-max_leverage, max_leverage)
    if not rules.allow_short:
        target = target.clip(lower=0.0)  # 不允许做空的市场：负目标仓位一律压平为 0

    # 诊断：策略目标仓位非零的交易日数（0 说明信号全空，便于定位「零成交」类问题）
    n_signal_days = int((target != 0).sum())

    dates = df["date"].tolist()
    opens = df["open"].to_numpy(dtype=float)
    closes = df["close"].to_numpy(dtype=float)
    suspended = df["suspended"].to_numpy(dtype=bool)
    limit_up = df["limit_up"].to_numpy(dtype=float)
    limit_down = df["limit_down"].to_numpy(dtype=float)

    # ---- 逐日事件循环 ----
    cash = float(initial_capital)
    shares = 0.0            # 净持仓（负值为空头）
    avg_cost = 0.0          # 持仓平均成本（仅价格口径，用于费前盈亏 pnl）
    avg_cost_net = 0.0      # 持仓平均成本（含买入 explicit 费用，用于净盈亏 pnl_net）
    last_buy_date: str | None = None  # T+1 防御检查用
    nav_list: list[float] = []
    # 毛净值口径：nav + 累计成本。注意这是「同一成交序列回补成本」的反事实口径，
    # 不是零费率重新撮合的结果（费率会改变可买数量、整手取整与再平衡）。
    gross_nav_list: list[float] = []
    cum_cost_list: list[float] = []    # 与 nav 对齐的累计成本
    trades: list[dict] = []
    # 拒单/未成交记录（Step T2）：只做可观测性，不参与任何撮合与记账。
    # 语义：交易意图存在，但因交易制度或资金约束**最终成交量为 0**（或被截断到 0）。
    # 被截断后仍有部分成交的不记（避免噪声）；再平衡容差未触发也不记（策略主动不交易）。
    rejected_orders: list[dict] = []
    # 持续性拒单去重：同一 (side, reason) 状态连续多日只记首日，状态解除后重新记录。
    prev_sticky: set[tuple[str, str]] = set()  # 上一交易日**触发过**的键
    seen_sticky: set[tuple[str, str]] = set()  # 本交易日触发过的键（含被去重跳过的）
    total_cost = 0.0                    # 佣金 + 印花税 + 过户费 + 滑点（与 schema 描述一致）
    total_commission = total_stamp = total_transfer = total_slippage = 0.0

    def _reject(i: int, side: str, requested: float, reason: str,
                detail: dict | None = None) -> None:
        """追加一条拒单记录（纯诊断：不写现金、不改持仓、不影响净值）。

        reason 为稳定英文枚举，见模块常量 :data:`REJECT_REASONS`；
        requested_shares 取意图数量的绝对值，方向由 side 表达。
        持续性原因（见 :data:`_STICKY_REJECT_REASONS`）在状态连续未解除时只记首日。
        """
        key = (side, reason)
        if reason in _STICKY_REJECT_REASONS:
            seen_sticky.add(key)  # 先标记"今日确实触发过"，再按昨日基线判定是否记录
            if key in prev_sticky:
                return
        rejected_orders.append({
            "date": dates[i].strftime("%Y-%m-%d"),
            "side": side,
            "requested_shares": round(abs(float(requested)), 6),
            "reason": reason,
            "detail": detail or {},
        })

    def _execute(delta: float, i: int) -> None:
        """按方向执行一笔成交（含分项成本 / 滑点 / 涨跌停 / T+1 检查）。

        成本分项（费率全部读自 ``rules``，撮合逻辑内不硬编码）：
            commission = max(成交额 × commission_rate, min_commission)（双边）
            stamp_tax  = 成交额 × (买入用 stamp_tax_rate_buy / 卖出用 stamp_tax_rate)
            transfer   = 成交额 × transfer_fee_rate（双边）
            slippage   = 数量 × |实际成交价 − 原始开盘价|（买入多付 / 卖出少收）

        现金口径：
            买入  cash -= 成交额 + 佣金 + 买入印花税 + 过户费
            卖出  cash += 成交额 − 佣金 − 卖出印花税 − 过户费

        盈亏口径（两条并行维护的持仓成本基准）：
            pnl     费前盈亏 —— 仅用价格基准 ``avg_cost``；滑点已含在 ``price_eff``
                    内，但**未扣**佣金 / 印花税 / 过户费（故不可解读为到手收益）；
            pnl_net 净盈亏   —— 用含买入 explicit 费用的基准 ``avg_cost_net``，
                    卖出/平空时再扣本次卖出的 explicit 费用，即真正到手口径；
            开仓笔（加多 / 开空）两列均为 0，费用资本化进基准，由平仓笔实现。

        拒单记录（Step T2）：本函数内所有「意图存在但成交量为 0」的 return 分支
        都会调用 :func:`_reject` 落一条记录；截断后仍有成交的不记。
        """
        nonlocal cash, shares, avg_cost, avg_cost_net, last_buy_date, total_cost
        nonlocal total_commission, total_stamp, total_transfer, total_slippage
        if abs(delta) < 1e-9:
            # 零意图（如方向翻转拆单时第二腿为 0）：既无成交也不构成拒单
            return
        o = opens[i]
        date_str = dates[i].strftime("%Y-%m-%d")
        unit = float(rules.min_trade_unit)

        if delta > 0:
            # 买入（多头加仓或空头平仓）：滑点统一按不利方向（买价上偏）
            price_eff = o * (1 + rules.slippage_rate)
            qty = delta if unit == 0 else math.floor(delta / unit) * unit
            if qty <= 0:
                # 意图存在但不足一个交易单位（防御分支：正常路径的 delta 已按整手对齐）
                _reject(i, "buy", delta, "below_lot_size",
                        {"unit": unit, "price": round(float(o), 6)})
                return
            # 现金约束（刻意保守的近似）：
            #   比例分支  cash / (price_eff × (1 + 费率合计))
            #   最低佣金分支 (cash − min_commission) / (price_eff × (1 + 费率合计))
            #   取两者较小值，保证无论佣金走比例还是走下限，成交后现金都不会透支；
            #   代价是最坏情况下会少买不足一个取整单位（零股）的金额，属可接受偏差。
            ratio = 1.0 + rules.commission_rate + rules.transfer_fee_rate + rules.stamp_tax_rate_buy
            affordable = cash / (price_eff * ratio)
            if rules.min_commission > 0:
                affordable = min(
                    affordable,
                    max(0.0, (cash - rules.min_commission) / (price_eff * ratio)),
                )
            qty = min(qty, affordable if unit == 0 else math.floor(affordable / unit) * unit)
            if qty <= 0:
                # 可买数量被现金（含最低佣金预留）压到 0：连一个交易单位都买不起
                _reject(i, "buy", delta, "insufficient_cash",
                        {"cash": round(float(cash), 2), "price": round(float(price_eff), 6),
                         "available_qty": round(max(0.0, float(affordable)), 6)})
                return
            amount = qty * price_eff
            commission = max(amount * rules.commission_rate, rules.min_commission)
            stamp_tax = amount * rules.stamp_tax_rate_buy
            transfer = amount * rules.transfer_fee_rate
            slippage_cost = qty * abs(price_eff - o)
            fee = commission + stamp_tax + transfer
            if amount + fee - cash > 1e-6:  # 兜底：取整/浮点误差导致的最后一笔超出
                _reject(i, "buy", delta, "insufficient_cash",
                        {"cash": round(float(cash), 2),
                         "required": round(float(amount + fee), 2)})
                return
            cash -= amount + fee
            total_cost += fee + slippage_cost
            total_commission += commission
            total_stamp += stamp_tax
            total_transfer += transfer
            total_slippage += slippage_cost
            if shares < 0:  # 平空：费前 = (开空均价 − 平空价) × 数量；净再扣本次买入费用
                pnl = (avg_cost - price_eff) * qty
                pnl_net = avg_cost_net * qty - (price_eff * qty + fee)
                new_shares = shares + qty
                if new_shares == 0:
                    avg_cost = avg_cost_net = 0.0
            else:           # 加多：费用资本化进两条基准，开仓笔盈亏记 0
                pnl = 0.0
                pnl_net = 0.0
                avg_cost = (avg_cost * shares + amount) / (shares + qty)
                avg_cost_net = (avg_cost_net * shares + amount + fee) / (shares + qty)
                last_buy_date = date_str  # T+1：记录买入日
            shares += qty
            trades.append({
                "date": date_str, "side": "buy", "shares": qty,
                "price_raw": round(o, 6), "price": round(price_eff, 6),
                "amount": round(amount, 2), "cost": round(fee, 2),
                "commission": round(commission, 2), "stamp_tax": round(stamp_tax, 2),
                "transfer_fee": round(transfer, 2), "slippage_cost": round(slippage_cost, 2),
                "pnl": round(pnl, 2), "pnl_net": round(pnl_net, 2),
                "position_after": shares,
            })
        else:
            # 卖出（多头减仓或空头开仓）：滑点统一按不利方向（卖价下偏）
            if rules.t_plus_1 and last_buy_date == date_str:
                # T+1：当日买入当日禁止卖出（防御性检查，正常日历下不可达）
                _reject(i, "sell", -delta, "t_plus_1", {"last_buy_date": last_buy_date})
                return
            price_eff = o * (1 - rules.slippage_rate)
            qty = -delta if unit == 0 else math.floor(-delta / unit) * unit
            if qty <= 0:
                _reject(i, "sell", -delta, "below_lot_size",
                        {"unit": unit, "price": round(float(o), 6)})
                return
            # 做空权限防御：不允许做空的市场，卖出数量不得超过当前多头持仓。
            # 截断后仍有成交属正常（不记拒单）；截断到 0 才记 sell_exceeds_position。
            if not rules.allow_short:
                capped = min(qty, max(shares, 0.0))
                if capped <= 0:
                    _reject(i, "sell", -delta, "sell_exceeds_position",
                            {"position": round(float(shares), 6), "allow_short": False})
                    return
                qty = capped
            amount = qty * price_eff
            commission = max(amount * rules.commission_rate, rules.min_commission)
            stamp_tax = amount * rules.stamp_tax_rate
            transfer = amount * rules.transfer_fee_rate
            slippage_cost = qty * abs(price_eff - o)
            fee = commission + stamp_tax + transfer
            cash += amount - fee
            total_cost += fee + slippage_cost
            total_commission += commission
            total_stamp += stamp_tax
            total_transfer += transfer
            total_slippage += slippage_cost
            if shares > 0:  # 卖出多头：费前 = (卖价 − 价格均价) × 数量；净再扣本次卖出费用
                pnl = (price_eff - avg_cost) * qty
                pnl_net = (price_eff * qty - fee) - avg_cost_net * qty
                new_shares = shares - qty
                if new_shares == 0:
                    avg_cost = avg_cost_net = 0.0
            else:           # 开空/加空：费用从卖出收入中扣除后资本化进两条基准
                pnl = 0.0
                pnl_net = 0.0
                avg_cost = (avg_cost * (-shares) + amount) / ((-shares) + qty)
                avg_cost_net = (avg_cost_net * (-shares) + amount - fee) / ((-shares) + qty)
            shares -= qty
            trades.append({
                "date": date_str, "side": "sell", "shares": qty,
                "price_raw": round(o, 6), "price": round(price_eff, 6),
                "amount": round(amount, 2), "cost": round(fee, 2),
                "commission": round(commission, 2), "stamp_tax": round(stamp_tax, 2),
                "transfer_fee": round(transfer, 2), "slippage_cost": round(slippage_cost, 2),
                "pnl": round(pnl, 2), "pnl_net": round(pnl_net, 2),
                "position_after": shares,
            })

    for i in range(1, len(df)):
        o = opens[i]
        tgt = float(target.iloc[i - 1])  # 用 t-1 日信号（即 t 日收盘后产出）
        raw_tgt = float(raw_target.iloc[i - 1])  # 裁剪前信号（仅诊断：做空意图是否被压平）

        # 停牌禁止成交；开盘价缺失同样跳过
        tradable = (not suspended[i]) and not math.isnan(o)
        if tradable:
            equity_now = cash + shares * o
            raw_shares = tgt * equity_now / o
            unit = float(rules.min_trade_unit)
            if unit > 0:
                # 按可执行粒度逼近目标：买入方向 floor、卖出方向 ceil。
                # 防止「高股价 + 大一手」场景（如茅台一手 15 万 >> 1% 容差）中
                # 取整粒度远超容差，导致目标永远未达成而每日过度调仓。
                desired_shares = (
                    math.floor(raw_shares / unit) * unit if raw_shares >= shares
                    else math.ceil(raw_shares / unit) * unit
                )
            else:
                desired_shares = raw_shares

            # 涨跌停约束：触及涨停买不进 / 触及跌停卖不出
            buy_blocked = sell_blocked = False
            lu = ld = float("nan")
            if rules.has_price_limit:
                lu, ld = limit_up[i], limit_down[i]
                if not math.isnan(lu) and o >= lu:
                    buy_blocked = True
                if not math.isnan(ld) and o <= ld:
                    sell_blocked = True

            delta = desired_shares - shares
            # 再平衡容差：目标占比变化过小不交易（防满仓持有被价格微动触发无意义调仓）
            rebalance_needed = abs(delta * o) > equity_now * REBALANCE_TOL

            # ---- 拒单可观测性（只读：不影响任何成交与净值）----
            # 这两个分支在旧实现里是静默的：意图存在，但目标本身被制度压平，
            # 因此根本不会走进 _execute。连续多日重复只记首日，避免长区间报告刷屏。
            #
            # 判定顺序有语义：**先识别「做空被制度禁止」，再判定「整手取整为 0」**。
            # 非做空市场的负目标已被上面的 clip(lower=0) 压平，若先走整手判定，
            # 小额负目标（取整后为 0 股）会被误记成 below_lot_size，
            # 掩盖真实原因（市场根本不允许做空）。
            if (not rules.allow_short and shares == 0 and raw_tgt < 0
                    and abs(raw_tgt) > REBALANCE_TOL):
                # 非做空市场：策略负目标被压平为 0，且当前空仓（无券可卖）
                _reject(i, "sell", raw_tgt * equity_now / o,
                        "sell_exceeds_position",
                        {"position": 0.0, "allow_short": False})
            elif (unit > 0 and shares == 0 and desired_shares == 0
                    and abs(raw_shares) * o > equity_now * REBALANCE_TOL
                    and (raw_shares > 0 or rules.allow_short)):
                # 整手取整后目标为 0：目标仓位不足一个交易单位。
                # 仅对「有效买入意图」或「允许做空市场的卖出开仓意图」记；
                # 已被识别为做空禁止的请求不在此重复归类。
                _reject(i, "buy" if raw_shares > 0 else "sell", raw_shares,
                        "below_lot_size",
                        {"unit": unit, "price": round(float(o), 6),
                         "target_shares": round(float(raw_shares), 6)})

            # 仓位方向翻转时拆两笔：先清仓到 0，再反向建仓。
            # 注意：first 的金额必须用「执行前的旧持仓」计算，且第二笔 = delta - first，
            # 否则第一笔执行会更新 nonlocal shares，导致第二笔金额翻倍（历史 bug）。
            if rebalance_needed:
                if delta > 0 and buy_blocked:
                    # 触及涨停买不进：意图存在但当日无法成交
                    _reject(i, "buy", delta, "limit_up_blocked",
                            {"limit_price": round(float(lu), 4),
                             "price": round(float(o), 4)})
                elif delta < 0 and sell_blocked:
                    # 触及跌停卖不出：意图存在但当日无法成交
                    _reject(i, "sell", -delta, "limit_down_blocked",
                            {"limit_price": round(float(ld), 4),
                             "price": round(float(o), 4)})
                elif delta > 0 and shares < 0:
                    old = shares                              # 旧持仓（负值）
                    first = min(-old, delta)                  # 平空部分（正数）
                    _execute(first, i)
                    _execute(delta - first, i)                # 剩余建多部分
                elif delta < 0 and shares > 0:
                    old = shares                              # 旧持仓（正值）
                    first = max(-old, delta)                  # 平多部分（负数）
                    _execute(first, i)
                    _execute(delta - first, i)                # 剩余开空部分
                else:
                    _execute(delta, i)

        else:
            # 停牌 / 开盘价缺失：当日无成交。仅在存在实质交易意图时记录拒单。
            # 开盘价缺失时用当日收盘价估计「是否想交易」（仅用于判定意图，不参与撮合）。
            est = o if not math.isnan(o) else closes[i]
            if not math.isnan(est) and est > 0:
                equity_now = cash + shares * est
                unit = float(rules.min_trade_unit)
                raw_shares = tgt * equity_now / est
                if unit > 0:
                    desired = (
                        math.floor(raw_shares / unit) * unit if raw_shares >= shares
                        else math.ceil(raw_shares / unit) * unit
                    )
                else:
                    desired = raw_shares
                delta = desired - shares
                if abs(delta * est) > equity_now * REBALANCE_TOL:
                    _reject(i, "buy" if delta > 0 else "sell", delta,
                            "suspended" if suspended[i] else "missing_open",
                            {"price": round(float(est), 6)})

        # 逐日记账：停牌/未交易日净值照常记录（持仓以收盘价估值）
        nav_net = cash + shares * closes[i]
        nav_list.append(nav_net)
        cum_cost_list.append(total_cost)
        # 毛净值：把已发生成本加回（成交序列不变的反事实），用于 gross/net 分离
        gross_nav_list.append(nav_net + total_cost)

        # 持续性拒单去重滚动：今日触发过的键作为下一交易日的判定基线，
        # 未再次触发即视为状态解除（下一次出现会重新记录）。
        prev_sticky = set(seen_sticky)
        seen_sticky.clear()

    # ---- 样本内/外切分与指标 ----
    nav = pd.Series(nav_list, index=pd.DatetimeIndex(dates[1:]), name="nav")
    gross_nav = pd.Series(gross_nav_list, index=nav.index, name="gross_nav")
    cum_cost = pd.Series(cum_cost_list, index=nav.index, name="cum_cost")
    split_idx = max(1, int(len(nav) * train_ratio))
    out_sample_start = nav.index[split_idx].strftime("%Y-%m-%d")
    cost_in = float(cum_cost.iloc[split_idx - 1])
    cost_out = float(cum_cost.iloc[-1] - cum_cost.iloc[split_idx - 1])

    # 胜率以「卖出/平仓」笔为样本（买入开仓笔的 pnl_net 恒为 0，不参与统计）；
    # 口径为**净**：pnl_net 已扣买卖双边 explicit 费用，滑点已含在成交价内。
    # n_trades 则统计全部成交（买+卖），避免买入持有到末期被误报为零成交。
    sell_trades = [t for t in trades if t["side"] == "sell"]
    pnl_in = [t["pnl_net"] for t in sell_trades if t["date"] < out_sample_start]
    pnl_out = [t["pnl_net"] for t in sell_trades if t["date"] >= out_sample_start]
    n_trades_in = sum(1 for t in trades if t["date"] < out_sample_start)
    n_trades_out = len(trades) - n_trades_in

    # 样本外毛净值必须**重新设定成本基数**（Step T1.2）：
    # 直接切片全局 gross_nav 会把样本内累计成本当作样本外毛净值的起始偏移，
    # 使 gross_total_return 的分母混入样本内成本而失真。
    # 口径：gross_out = nav_out + (cum_cost_out − base_out)，
    # base_out = 样本外起点之前的累计成本（= 样本内成本 cost_in，边界为 0 时取 0），
    # 于是该区间毛净值只回补**本区间**发生的成本，与下面传入的 period_cost=cost_out
    # 严格同口径（gross_out 期末 − nav 期末 == cost_out）。
    base_out = float(cum_cost.iloc[split_idx - 1]) if split_idx > 0 else 0.0
    gross_out = nav.iloc[split_idx:] + (cum_cost.iloc[split_idx:] - base_out)

    metrics = {
        "overall": compute_metrics(
            nav, [t["pnl_net"] for t in sell_trades], periods_per_year, n_trades=len(trades),
            gross_nav=gross_nav, period_cost=float(cum_cost.iloc[-1]),
        ),
        "in_sample": compute_metrics(
            nav.iloc[:split_idx], pnl_in, periods_per_year, n_trades=n_trades_in,
            gross_nav=gross_nav.iloc[:split_idx], period_cost=cost_in,
        ),
        "out_sample": compute_metrics(
            nav.iloc[split_idx:], pnl_out, periods_per_year, n_trades=n_trades_out,
            gross_nav=gross_out, period_cost=cost_out,
        ),
    }

    return {
        "period_start": dates[0].strftime("%Y-%m-%d"),
        "period_end": dates[-1].strftime("%Y-%m-%d"),
        "initial_capital": float(initial_capital),
        "final_equity": float(nav.iloc[-1]),
        "total_cost": round(total_cost, 2),
        "cost_breakdown": {
            "commission": round(total_commission, 2),
            "stamp_tax": round(total_stamp, 2),
            "transfer_fee": round(total_transfer, 2),
            "slippage": round(total_slippage, 2),
            "total": round(total_cost, 2),
        },
        "out_sample_start": out_sample_start,
        "signal_nonzero_days": n_signal_days,
        "equity_curve": {
            "dates": [d.strftime("%Y-%m-%d") for d in nav.index],
            "nav": [round(float(v), 6) for v in nav.to_numpy()],
            # 全局毛净值（nav + 累计成本，基数从区间起点算起），供报告整段绘制；
            # 样本外指标用的是 rebase 后的 gross_out，不写进这里以保持归档口径不变。
            "gross_nav": [round(float(v), 6) for v in gross_nav.to_numpy()],
        },
        "trades": trades,
        "rejected_orders": rejected_orders,
        "metrics": metrics,
        "rules": rules.dump(),
    }
