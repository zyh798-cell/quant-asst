"""pytest 全局夹具与环境隔离。"""

from __future__ import annotations

import os

import pytest

from core.config import Settings

# 固定测试环境变量，避免依赖本机 .env 内容
os.environ.setdefault("QUANT_ASST_LLM_MODEL", "deepseek/deepseek-chat")
os.environ.setdefault("QUANT_ASST_QDRANT_MODE", "local")

# 成本相关环境变量必须清除：core.secrets 的 load_dotenv 会把 .env 里的旧变量写进
# os.environ，而 MarketRules.get_rules 会据此切到 legacy_bundled 预设，
# 导致测试结果随本机 .env 漂移（兼容性行为由 test_market_rules 用 monkeypatch 显式覆盖）。
os.environ.pop("QUANT_ASST_TRADE_COST_RATE", None)
os.environ.pop("QUANT_ASST_COST_PRESET", None)

# 单元测试（test_graph / test_hypothesis_agent 等）通过 monkeypatch 替换
# ``litellm.completion`` 注入确定性响应，必须走真实 LiteLLM 后端路径。
# 若外部（CI / 本机 .env / shell）注入 QUANT_ASST_LLM_MOCK，get_completion_backend
# 会切换到 MockCompletionBackend，导致这些测试收不到注入响应而失败。
# 此处强制清除，保证本地与 CI 行为一致；示例测试在子进程内自设 mock，不受影响。
os.environ.pop("QUANT_ASST_LLM_MOCK", None)


@pytest.fixture(autouse=True)
def _isolate_cost_env(monkeypatch) -> None:
    """每个用例开始前清除成本类环境变量。

    模块级 ``os.environ.pop`` 只在 conftest 导入时生效；一旦其他模块（如
    ``core.secrets`` 的 ``load_dotenv``）在运行期重新把 ``.env`` 写回
    ``os.environ``，``get_rules`` 就会切到 legacy_bundled 预设，导致与执行顺序
    相关的假失败。逐用例清除可彻底阻断这类跨模块污染。
    """
    for key in (
        "QUANT_ASST_TRADE_COST_RATE",
        "QUANT_ASST_SLIPPAGE_RATE",
        "QUANT_ASST_COST_PRESET",
    ):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture()
def test_settings(tmp_path, monkeypatch) -> Settings:
    """指向临时目录的配置实例（不读 .env，不污染真实 var/）。

    注意：``core.secrets`` 在部分用例中会 ``load_dotenv(override=False)``，把仓库
    根 ``.env`` 的值写进 ``os.environ``，从而绕过 ``_env_file=None`` 覆盖默认值
    （历史陷阱：成本默认值断言曾被 .env 的同值"碰巧"满足）。此处显式清除成本类
    环境变量，保证断言测的是代码默认值。
    """
    for key in ("QUANT_ASST_TRADE_COST_RATE", "QUANT_ASST_SLIPPAGE_RATE"):
        monkeypatch.delenv(key, raising=False)
    s = Settings(_env_file=None, var_dir=tmp_path / "var")
    s.ensure_dirs()
    return s
