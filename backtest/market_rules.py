"""多市场交易规则与成本模型（Step 1 定骨架，Step T1 拆为显式分项成本）。

硬约束 5 在 A 股上的完整落地：滑点、手续费、涨跌停、停牌、T+1、样本外区间。
其他市场按各自真实规则参数化（数字为默认近似值，可按品种覆盖）：

- **A股**：T+1；涨跌停 ±10%（创业板/科创板 ±20% 以数据层 limit_up/down 精确价为准）；
  成本见下方双轨预设；停牌期间禁止成交。
- **美股**：T+0；无涨跌停；佣金与 SEC/TAF 费用近似为费率；可做空。
- **港股**（中国香港市场）：T+0；无涨跌停；印花税买卖双方各 0.1%。
- **期货**：T+0；保证金制度（杠杆）；按品种涨跌停；双边手续费。
- **加密货币**：7x24；T+0；无涨跌停；maker/taker 费率近似；无停牌概念。

成本模型（Step T1，显式分项、全部可配置）：
    ``commission_rate``  佣金费率（双边，占成交额）
    ``min_commission``   单笔最低佣金（A 股 5 元；0 表示不设下限）
    ``stamp_tax_rate``   印花税（卖出单边）
    ``stamp_tax_rate_buy`` 印花税（买入；A 股为 0，港股双边各 0.1%）
    ``transfer_fee_rate`` 过户费（双边，A 股 0.001%）
    ``slippage_bps``     滑点（bps，1bp = 0.01%），作用于成交价：买上偏、卖下偏

成交计价（引擎按此执行）：
    买入现金减少 = 成交额 + 佣金 + 买入印花税 + 过户费
    卖出现金增加 = 成交额 - 佣金 - 卖出印花税 - 过户费

⚠️ 费率说明：本模块默认值是对 A 股市场常见费率的**默认假设**，用于回测研究，
不构成任何投资建议。实际费率以券商/交易所公布为准；历史区间的适用费率
（如印花税下调、佣金战）与当前默认值可能不同，长区间回测须自行评估。

双轨预设（Step T1 裁定）：
- ``cn_a_share_2026``：当前默认，佣金万 2.5 双边 + 最低 5 元、印花税 0.05% 仅卖出、
  过户费 0.001% 双边、滑点 5bps；
- ``legacy_bundled``：历史打包口径，``commission_rate=0.0015`` 且各项分项为 0、
  滑点 10bps。**历史打包口径，具体构成已不可考** —— 保持其资金计算逻辑与旧实现
  逐位一致，不重新解释为"纯佣金"。

统一 OHLCV Parquet 约定（数据层产出）：``date/open/high/low/close/volume/amount/
suspended/limit_up/limit_down``，其中 ``limit_up/limit_down`` 为 None 表示该市场
无涨跌停机制，回测引擎按 MarketRules 决定是否启用约束。
"""

from __future__ import annotations

import os
import warnings
from dataclasses import asdict, dataclass, fields, replace
from typing import Any

from core.markets import Market

#: 旧版成本环境变量（已弃用，仅用于兼容映射到 legacy_bundled 预设）
LEGACY_COST_ENV = "QUANT_ASST_TRADE_COST_RATE"
#: 现行成本预设环境变量（显式指定预设名）
COST_PRESET_ENV = "QUANT_ASST_COST_PRESET"

#: 进程内只告警一次（避免逐日/逐组合调用刷屏）
_legacy_env_warned = False

#: 旧版 MarketRules 字段名 → 现行分项字段名（load 时迁移，兼容历史 result/spec）
_LEGACY_KEY_MAP: dict[str, str] = {
    "commission_min": "min_commission",
    "stamp_duty_sell": "stamp_tax_rate",
    "stamp_duty_buy": "stamp_tax_rate_buy",
}

#: 旧版滑点字段（占成交价小数）→ 现行 bps 字段
_LEGACY_SLIPPAGE_KEY = "slippage_rate"


@dataclass(frozen=True)
class MarketRules:
    """单一市场的可回测交易规则（frozen：运行期不可篡改）。

    注意：本模块刻意不依赖 pydantic —— backtest 包需在 Docker 沙箱内
    随引擎一起运行，沙箱镜像只装纯计算依赖（numpy/pandas/pyarrow）。

    成本字段的**裸默认值**（``commission_rate=0.0003``、``min_commission=0``、
    印花税/过户费为 0、``slippage_bps=10``）是**中性近似**，仅用于未显式配置的非 A 股
    路径，**不是** ``legacy_bundled`` 预设（后者佣金 0.0015、分项全 0、滑点 10bps）。
    A 股当前默认是 ``cn_a_share_2026``（见 :data:`CN_STOCK_RULES`）；需要历史复现
    请显式使用 ``legacy_bundled``（:data:`CN_STOCK_LEGACY_RULES`）。
    """

    market: str = ""                      # Market 枚举值（字符串，兼容 str/枚举两种传参）
    t_plus_1: bool = False                # 买入当日不可卖出
    has_price_limit: bool = False         # 是否存在涨跌停机制
    default_limit_pct: float | None = None  # 默认涨跌停幅度（如 0.10 = ±10%）；精确价以数据层为准
    # ---- 成本模型（显式分项，全部可配置；费率以券商/交易所实际为准）----
    commission_rate: float = 0.0003       # 佣金费率（双边，占成交额）
    min_commission: float = 0.0           # 单笔最低佣金（A 股 5 元；0 = 不设下限）
    stamp_tax_rate: float = 0.0           # 印花税：卖出单边
    stamp_tax_rate_buy: float = 0.0       # 印花税：买入（A 股 0；港股双边）
    transfer_fee_rate: float = 0.0        # 过户费（双边，A 股 0.001%）
    slippage_bps: int = 10                # 滑点（bps，1bp=0.01%）：买上偏 / 卖下偏
    allow_short: bool = False             # 是否允许做空
    margin_rate: float = 1.0              # 保证金比例（期货 < 1 表示杠杆）
    suspend_aware: bool = True            # 停牌期间禁止成交
    min_trade_unit: float = 1.0           # 最小交易单位：A 股 100（股），期货 1（手），加密 0 表示允许小数

    def __post_init__(self) -> None:
        """fail-closed 校验：负费率/负滑点一律报错，不做静默夹取。"""
        for name in (
            "commission_rate",
            "min_commission",
            "stamp_tax_rate",
            "stamp_tax_rate_buy",
            "transfer_fee_rate",
            "slippage_bps",
            "margin_rate",
        ):
            value = getattr(self, name)
            if value is None or value < 0:
                raise ValueError(f"交易规则字段 {name} 不得为负：{value!r}")
        if self.slippage_bps >= 10_000:
            raise ValueError(f"滑点不得达到 100%（slippage_bps={self.slippage_bps}）")

    @property
    def slippage_rate(self) -> float:
        """滑点占成交价的小数比例（由 bps 换算，供引擎与报告使用）。"""
        return self.slippage_bps / 10_000.0

    def dump(self) -> dict[str, Any]:
        """序列化为纯字典（JSON 兼容，供 result.json / trajectory 落盘）。

        同时写入 ``slippage_rate`` 派生字段，便于旧版读取方（含历史归档）
        仍能拿到小数口径的滑点。
        """
        data = asdict(self)
        data["slippage_rate"] = self.slippage_rate
        return data

    @classmethod
    def load(cls, data: dict[str, Any]) -> MarketRules:
        """从字典重建规则（沙箱 runner 反序列化用），忽略未知键。

        兼容旧版字段名（``commission_min`` / ``stamp_duty_*`` / ``slippage_rate``），
        避免历史 spec/result 反序列化后成本静默归零。
        """
        known = {f.name for f in fields(cls)}
        payload: dict[str, Any] = {}
        for key, value in data.items():
            if key in known:
                payload[key] = value
            elif key in _LEGACY_KEY_MAP:
                payload.setdefault(_LEGACY_KEY_MAP[key], value)
        if "slippage_bps" not in payload and _LEGACY_SLIPPAGE_KEY in data:
            payload["slippage_bps"] = round(float(data[_LEGACY_SLIPPAGE_KEY]) * 10_000)
        return cls(**payload)

    def with_overrides(self, **overrides: Any) -> MarketRules:
        """按品种覆盖个别参数（如科创板涨跌停 20%），返回新实例。"""
        return replace(self, **overrides)

    def with_cost_preset(self, name: str) -> MarketRules:
        """套用命名成本预设（:func:`get_cost_preset`），其余规则继承自身。"""
        return replace(self, **get_cost_preset(name))


# ---- 成本预设（Step T1：双轨，旧口径不删除、不重新解释）----

#: ``cn_a_share_2026``：A 股当前默认假设（非投资建议，以券商实际为准）
CN_A_SHARE_2026_COSTS: dict[str, float] = {
    "commission_rate": 0.00025,   # 万 2.5，双边
    "min_commission": 5.0,        # 单笔最低 5 元
    "stamp_tax_rate": 0.0005,     # 印花税 0.05%，仅卖出
    "stamp_tax_rate_buy": 0.0,    # 买入不征
    "transfer_fee_rate": 0.00001,  # 过户费 0.001%，双边
    "slippage_bps": 5,            # 滑点 5bps
}

#: ``legacy_bundled``：历史打包口径（双边各 0.15% 总口径 + 10bps 滑点）。
#: 历史打包口径，具体构成已不可考 —— 分项全部置 0，仅由 commission_rate 承载，
#: 以逐位复现旧实现的资金计算（max(amount*0.0015, 0) + 0）。
LEGACY_BUNDLED_COSTS: dict[str, float] = {
    "commission_rate": 0.0015,
    "min_commission": 0.0,
    "stamp_tax_rate": 0.0,
    "stamp_tax_rate_buy": 0.0,
    "transfer_fee_rate": 0.0,
    "slippage_bps": 10,
}

#: 命名成本预设注册表（可按品种组合使用）
COST_PRESETS: dict[str, dict[str, float]] = {
    "cn_a_share_2026": CN_A_SHARE_2026_COSTS,
    "legacy_bundled": LEGACY_BUNDLED_COSTS,
}


def get_cost_preset(name: str) -> dict[str, float]:
    """取命名成本预设（返回副本，防止调用方改写注册表）。"""
    if name not in COST_PRESETS:
        raise ValueError(f"未知成本预设：{name!r}，支持：{sorted(COST_PRESETS)}")
    return dict(COST_PRESETS[name])


def resolve_cost_preset_from_env(market: Market | str) -> str | None:
    """按环境变量解析成本预设名（Step T1.1 旧变量兼容）。

    优先级与映射规则：
    1. ``QUANT_ASST_COST_PRESET`` 显式指定 → 直接使用（未知名称 fail-closed 报错）；
    2. 仅设置旧变量 ``QUANT_ASST_TRADE_COST_RATE`` 且市场为 A 股 → 自动选用
       ``legacy_bundled``，并输出一次 DeprecationWarning（旧变量未来移除，
       建议改用预设或 MarketRules 分项字段）；
    3. 都没有 → 返回 None，用市场默认预设。

    注意：本函数**只读**环境变量，绝不写入或改写 ``.env``。旧变量历史上并未参与
    撮合（引擎一直读 MarketRules），因此这里只做兼容映射，不改变其他市场的默认行为。
    """
    key = market.value if isinstance(market, Market) else market

    explicit = (os.environ.get(COST_PRESET_ENV) or "").strip()
    if explicit:
        if explicit not in COST_PRESETS:
            raise ValueError(
                f"未知成本预设：{explicit!r}（环境变量 {COST_PRESET_ENV}），"
                f"支持：{sorted(COST_PRESETS)}"
            )
        return explicit

    if (os.environ.get(LEGACY_COST_ENV) or "").strip() and key == Market.CN_STOCK.value:
        global _legacy_env_warned
        if not _legacy_env_warned:
            warnings.warn(
                (
                    f"环境变量 {LEGACY_COST_ENV} 已弃用：检测到旧成本变量，"
                    "已自动切换到 legacy_bundled 成本预设（历史打包口径，约双边 0.15% + 10bps）。"
                    "该变量将在未来版本移除；请改用 "
                    f"{COST_PRESET_ENV}=cn_a_share_2026 或直接配置 MarketRules 分项字段"
                    "（commission_rate / min_commission / stamp_tax_rate / "
                    "transfer_fee_rate / slippage_bps）。"
                ),
                DeprecationWarning,
                stacklevel=2,
            )
            _legacy_env_warned = True
        return "legacy_bundled"
    return None


# ---- 各市场默认规则 ----

#: A股 —— 2026 默认假设（佣金万 2.5 + 最低 5 元、印花税仅卖出 0.05%、过户费双边、滑点 5bps）
CN_A_SHARE_2026_RULES = MarketRules(
    market=Market.CN_STOCK,
    t_plus_1=True,
    has_price_limit=True,
    default_limit_pct=0.10,
    min_trade_unit=100,       # 一手 = 100 股
).with_cost_preset("cn_a_share_2026")

#: A股 —— 历史打包口径（旧「双边各 0.15% 总口径」用户规格），仅供历史复现
CN_STOCK_LEGACY_RULES = MarketRules(
    market=Market.CN_STOCK,
    t_plus_1=True,
    has_price_limit=True,
    default_limit_pct=0.10,
    min_trade_unit=100,
).with_cost_preset("legacy_bundled")

#: A股 当前默认规则（= cn_a_share_2026 预设）
CN_STOCK_RULES = CN_A_SHARE_2026_RULES

#: 美股 —— T+0、无涨跌停、可做空
US_STOCK_RULES = MarketRules(
    market=Market.US_STOCK,
    t_plus_1=False,
    has_price_limit=False,
    commission_rate=0.0005,   # 佣金 + SEC/TAF 近似
    slippage_bps=5,
    allow_short=True,
    suspend_aware=False,
)

#: 港股 —— T+0、无涨跌停、印花税买卖双方各 0.1%
HK_STOCK_RULES = MarketRules(
    market=Market.HK_STOCK,
    t_plus_1=False,
    has_price_limit=False,
    commission_rate=0.0003,
    stamp_tax_rate=0.001,      # 卖出
    stamp_tax_rate_buy=0.001,  # 买入
    slippage_bps=10,
)

#: 期货 —— T+0、保证金杠杆、按品种涨跌停
FUTURES_RULES = MarketRules(
    market=Market.FUTURES,
    t_plus_1=False,
    has_price_limit=True,
    default_limit_pct=0.08,   # 默认近似；实际按品种由数据层 limit_up/down 精确给定
    commission_rate=0.0001,   # 费率近似（实际多为按手固定费用）
    allow_short=True,
    margin_rate=0.10,         # 默认 10% 保证金（约 10 倍杠杆），按品种可覆盖
)

#: 加密货币 —— 7x24、T+0、无涨跌停、taker 费率近似
CRYPTO_RULES = MarketRules(
    market=Market.CRYPTO,
    t_plus_1=False,
    has_price_limit=False,
    commission_rate=0.001,
    slippage_bps=5,
    allow_short=True,
    suspend_aware=False,
    min_trade_unit=0.0,       # 0 = 允许任意小数仓位
)

#: 市场默认规则注册表
DEFAULT_RULES: dict[Market, MarketRules] = {
    Market.CN_STOCK: CN_STOCK_RULES,
    Market.US_STOCK: US_STOCK_RULES,
    Market.HK_STOCK: HK_STOCK_RULES,
    Market.FUTURES: FUTURES_RULES,
    Market.CRYPTO: CRYPTO_RULES,
}


def get_rules(market: Market | str) -> MarketRules:
    """取某市场默认规则（str Enum 的 hash 与其 value 一致，字符串键可直接查询）。

    成本预设按 :func:`resolve_cost_preset_from_env` 解析：显式
    ``QUANT_ASST_COST_PRESET`` 优先，其次旧变量 ``QUANT_ASST_TRADE_COST_RATE``
    （仅 A 股，自动映射到 legacy_bundled 并告警一次）。
    """
    key = market.value if isinstance(market, Market) else market
    if key not in DEFAULT_RULES:
        raise ValueError(f"未知市场：{key!r}，支持：{[m.value for m in DEFAULT_RULES]}")
    rules = DEFAULT_RULES[key]
    preset = resolve_cost_preset_from_env(key)
    return rules if preset is None else rules.with_cost_preset(preset)
