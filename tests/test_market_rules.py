"""多市场交易规则测试：默认规则、不可变性、关键约束（硬约束 5 相关）。"""

from __future__ import annotations

import dataclasses
import warnings

import pytest

from backtest import market_rules
from backtest.market_rules import (
    CN_A_SHARE_2026_RULES,
    CN_STOCK_LEGACY_RULES,
    CN_STOCK_RULES,
    DEFAULT_RULES,
    US_STOCK_RULES,
    MarketRules,
    get_cost_preset,
    get_rules,
    resolve_cost_preset_from_env,
)
from core.markets import Market


def test_all_markets_have_rules() -> None:
    """五个市场均有默认规则注册。"""
    assert set(DEFAULT_RULES.keys()) == set(Market)


def test_get_rules_accepts_str() -> None:
    """get_rules 同时接受枚举与字符串（str Enum hash 一致）。"""
    assert get_rules("cn_stock") is CN_STOCK_RULES
    assert get_rules(Market.CRYPTO) is get_rules("crypto")
    with pytest.raises(ValueError, match="未知市场"):
        get_rules("jp_stock")


def test_cn_stock_legacy_constraints() -> None:
    """旧「双边各 0.15% 总口径」用户规格：显式走 legacy_bundled 预设后断言。

    归类说明（Step T1）：本用例测的是**旧规格本身**（历史打包口径），因此不改为
    新默认值，而是显式锁定 legacy 预设，保证历史口径可复现。
    「历史打包口径，具体构成已不可考」——分项全部为 0，仅由 commission_rate 承载。
    """
    r = CN_STOCK_LEGACY_RULES
    assert r.t_plus_1 is True
    assert r.has_price_limit is True
    assert r.suspend_aware is True
    assert r.commission_rate == 0.0015      # 历史打包口径：双边各 0.15%
    assert r.min_commission == 0.0          # 旧实现无最低佣金
    assert r.stamp_tax_rate == 0.0          # 印花税已并入打包口径
    assert r.stamp_tax_rate_buy == 0.0
    assert r.transfer_fee_rate == 0.0       # 旧实现无过户费
    assert r.slippage_bps == 10             # 0.1% 滑点
    assert r.min_trade_unit == 100          # 一手 100 股


def test_cn_stock_2026_defaults() -> None:
    """A 股当前默认规则 = ``cn_a_share_2026`` 预设（佣金万 2.5 + 最低 5 元等）。"""
    r = CN_STOCK_RULES
    assert r is CN_A_SHARE_2026_RULES
    assert get_rules(Market.CN_STOCK) is r
    assert r.commission_rate == 0.00025     # 万 2.5，双边
    assert r.min_commission == 5.0          # 单笔最低 5 元
    assert r.stamp_tax_rate == 0.0005       # 印花税 0.05%，仅卖出
    assert r.stamp_tax_rate_buy == 0.0
    assert r.transfer_fee_rate == 0.00001   # 过户费 0.001%，双边
    assert r.slippage_bps == 5              # 5bps
    assert r.slippage_rate == 0.0005


def test_cost_presets_are_named_and_isolated() -> None:
    """命名预设可显式选取；返回值是副本，改写不影响注册表与其他市场。"""
    preset = get_cost_preset("legacy_bundled")
    assert preset["commission_rate"] == 0.0015
    preset["commission_rate"] = 0.0
    assert get_cost_preset("legacy_bundled")["commission_rate"] == 0.0015

    # 预设只覆盖成本字段，其余市场规则（T+1/涨跌停/整手）保持不变
    switched = CN_STOCK_RULES.with_cost_preset("legacy_bundled")
    assert switched.commission_rate == 0.0015
    assert switched.t_plus_1 is True and switched.min_trade_unit == 100
    assert CN_STOCK_RULES.commission_rate == 0.00025  # 原实例未被污染

    with pytest.raises(ValueError, match="未知成本预设"):
        get_cost_preset("not_a_preset")


def test_negative_rate_rejected() -> None:
    """fail-closed：负费率 / 负滑点直接报错，不静默夹取。"""
    with pytest.raises(ValueError, match="不得为负"):
        CN_STOCK_RULES.with_overrides(commission_rate=-0.001)
    with pytest.raises(ValueError, match="不得为负"):
        CN_STOCK_RULES.with_overrides(slippage_bps=-5)


def test_load_migrates_legacy_keys() -> None:
    """旧字段名（commission_min / stamp_duty_* / slippage_rate）迁移到现行分项。"""
    legacy = {
        "market": "cn_stock",
        "t_plus_1": True,
        "has_price_limit": True,
        "default_limit_pct": 0.10,
        "commission_rate": 0.0015,
        "commission_min": 0.0,
        "stamp_duty_sell": 0.0,
        "stamp_duty_buy": 0.0,
        "slippage_rate": 0.001,
        "min_trade_unit": 100,
    }
    rules = MarketRules.load(legacy)
    assert rules.min_commission == 0.0
    assert rules.stamp_tax_rate == 0.0
    assert rules.stamp_tax_rate_buy == 0.0
    assert rules.slippage_bps == 10
    assert rules == CN_STOCK_LEGACY_RULES


def test_futures_leverage() -> None:
    """期货有保证金杠杆且可做空。"""
    r = get_rules(Market.FUTURES)
    assert r.margin_rate < 1.0
    assert r.allow_short is True


def test_crypto_7x24() -> None:
    """加密货币：T+0、无涨跌停、无停牌约束、允许小数仓位。"""
    r = get_rules(Market.CRYPTO)
    assert r.t_plus_1 is False
    assert r.has_price_limit is False
    assert r.suspend_aware is False
    assert r.min_trade_unit == 0.0


def test_rules_are_frozen() -> None:
    """规则对象不可变（防止运行期篡改成本参数）。"""
    with pytest.raises(dataclasses.FrozenInstanceError):
        CN_STOCK_RULES.commission_rate = 0.0  # type: ignore[misc]


def test_market_rules_accepts_override() -> None:
    """with_overrides 可按品种构建自定义规则（如科创板 20% 涨跌停）。"""
    star = CN_STOCK_RULES.with_overrides(default_limit_pct=0.20)
    assert star.default_limit_pct == 0.20
    assert star.t_plus_1 is True  # 其余字段继承默认


def test_dump_load_roundtrip() -> None:
    """dump/load 往返一致，未知键被忽略（沙箱 runner 反序列化路径）。"""
    data = CN_STOCK_RULES.dump()
    assert data["market"] == "cn_stock"
    data["unknown_field"] = 1  # 模拟旧版本字段
    assert MarketRules.load(data) == CN_STOCK_RULES


# ---------------------------------------------------------------------------
# 旧环境变量兼容（Step T1.1）
# ---------------------------------------------------------------------------

def _reset_legacy_env_warning(monkeypatch) -> None:
    """重置「只告警一次」的进程级标记，保证每个用例都能观察到 warning。"""
    monkeypatch.setattr(market_rules, "_legacy_env_warned", False)


def test_legacy_cost_env_maps_to_legacy_preset(monkeypatch) -> None:
    """仅设旧变量（A 股）→ 自动切 legacy_bundled 预设并告警一次。"""
    _reset_legacy_env_warning(monkeypatch)
    monkeypatch.setenv(market_rules.LEGACY_COST_ENV, "0.0015")

    with pytest.warns(DeprecationWarning, match="已弃用"):
        rules = get_rules("cn_stock")

    assert rules == CN_STOCK_LEGACY_RULES
    assert rules.commission_rate == 0.0015
    assert rules.slippage_bps == 10
    assert rules.min_commission == 0.0


def test_legacy_cost_env_warns_only_once(monkeypatch) -> None:
    """同一进程内只告警一次，避免逐组合/逐日调用刷屏。"""
    _reset_legacy_env_warning(monkeypatch)
    monkeypatch.setenv(market_rules.LEGACY_COST_ENV, "0.0015")

    with pytest.warns(DeprecationWarning):
        get_rules("cn_stock")

    with warnings.catch_warnings():
        warnings.simplefilter("error")  # 第二次不得再告警
        assert get_rules("cn_stock").commission_rate == 0.0015


def test_explicit_preset_env_overrides_legacy(monkeypatch) -> None:
    """显式指定预设优先：同时存在旧变量时按预设走，且不告警。"""
    _reset_legacy_env_warning(monkeypatch)
    monkeypatch.setenv(market_rules.LEGACY_COST_ENV, "0.0015")
    monkeypatch.setenv(market_rules.COST_PRESET_ENV, "cn_a_share_2026")

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        rules = get_rules("cn_stock")

    # 显式指定默认预设时返回等价实例（with_cost_preset 产生新对象，语义相同）
    assert rules == CN_STOCK_RULES
    assert rules.commission_rate == 0.00025


def test_legacy_env_ignored_for_other_markets(monkeypatch) -> None:
    """旧变量只在 A 股映射；其他市场保持自身默认，不受影响也不告警。"""
    _reset_legacy_env_warning(monkeypatch)
    monkeypatch.setenv(market_rules.LEGACY_COST_ENV, "0.0015")

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        assert get_rules("us_stock") is US_STOCK_RULES
        assert resolve_cost_preset_from_env("crypto") is None


def test_unknown_preset_env_rejected(monkeypatch) -> None:
    """fail-closed：未知预设名直接报错，不静默回落默认。"""
    monkeypatch.setenv(market_rules.COST_PRESET_ENV, "not_a_preset")
    with pytest.raises(ValueError, match="未知成本预设"):
        get_rules("cn_stock")


def test_cost_env_does_not_touch_env_file(monkeypatch) -> None:
    """兼容逻辑只读环境变量，绝不写 .env（写入会污染用户本地配置）。"""
    from pathlib import Path

    env_file = Path(".env")
    if not env_file.exists():
        pytest.skip("仓库根无 .env，跳过")
    before = env_file.read_bytes()

    _reset_legacy_env_warning(monkeypatch)
    monkeypatch.setenv(market_rules.LEGACY_COST_ENV, "0.0015")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        get_rules("cn_stock")

    assert env_file.read_bytes() == before
