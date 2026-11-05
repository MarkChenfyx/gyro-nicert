from __future__ import annotations

import json
import time

import pytest

from backend.services import research_agent_service as agent
from backend.services import research_agent_tools as tools


@pytest.fixture
def coverage(monkeypatch):
    from backend.data_manager import market_repository

    monkeypatch.setattr(
        market_repository,
        "get_coverage",
        lambda *args, **kwargs: {"start_date": "2020-01-02T09:31:00", "end_date": "2026-09-11T15:00:00"},
    )


def test_research_window_reserves_last_six_months(coverage):
    state: dict = {}
    window = tools.research_window(state, "511380.SSE", "1m")
    assert window == {
        "holdout_months": 6,
        "data_start": "2020-01-02",
        "research_end": "2026-03-11",
        "holdout_start": "2026-03-12",
        "holdout_end": "2026-09-11",
    }


def test_backtest_end_date_is_clamped_to_research_period(coverage):
    start, end, notes = tools.clamp_research_dates({}, "511380.SSE", "1m", "2019-01-01", "2026-08-01")
    assert (start, end) == ("2020-01-02", "2026-03-11")
    assert notes


def test_experiment_budget_is_enforced():
    state = {"experiments_used": tools.MAX_EXPERIMENTS - 1}
    tools.consume_experiment(state)
    with pytest.raises(tools.ToolError):
        tools.consume_experiment(state)


def test_grid_size_counts_inclusive_steps_and_rejects_bad_ranges():
    assert tools.grid_size({"a": {"low": 1, "high": 4, "step": 1}, "b": {"low": 0.1, "high": 0.3, "step": 0.1}}) == 12
    with pytest.raises(tools.ToolError):
        tools.grid_size({"a": {"low": 5, "high": 1, "step": 1}})


def test_holdout_can_only_be_evaluated_once():
    with pytest.raises(tools.ToolError):
        tools.tool_evaluate_holdout({"holdout_used": True, "runs": {"r1": {}}}, run_id="r1")


def test_holdout_length_is_configurable(coverage):
    window = tools.research_window({}, "511380.SSE", "1m", holdout_months=12)
    assert (window["research_end"], window["holdout_months"]) == ("2025-09-11", 12)
    with pytest.raises(tools.ToolError):
        tools.research_window({}, "511380.SSE", "1m", holdout_months=48)


def test_holdout_is_scored_on_one_continuous_backtest_and_then_locks(monkeypatch, coverage):
    from backend.services import optimization_service

    daily = [
        {"date": "2026-03-10", "close_price": 10.0, "pre_close": 10.0, "net_pnl": 0.1},
        {"date": "2026-03-11", "close_price": 10.0, "pre_close": 10.0, "net_pnl": 0.2},
        {"date": "2026-03-12", "close_price": 10.0, "pre_close": 10.0, "net_pnl": -0.3},
    ]
    trades = [{"datetime": "2026-03-11T10:00:00"}, {"datetime": "2026-03-12T10:00:00"}]
    calls = []

    def fake_isolated(name, kwargs, timeout):
        calls.append((name, kwargs["config"]["end_date"], kwargs["return_rows"]))
        return {"run_id": "full1", "strategy_name": "s_全区间", "daily_results": daily, "trades": trades}

    monkeypatch.setattr(tools, "run_isolated", fake_isolated)
    monkeypatch.setattr(tools, "_run_paths", lambda run_id: ({"strategy_code": "code"}, {"start_date": "2020-01-02"}))
    monkeypatch.setattr(optimization_service, "get_search_space", lambda run_id: {"base_parameters": {"n": 20}})
    state = {"runs": {"r1": {"vt_symbol": "511380.SSE", "interval": "1m", "strategy_name": "s"}}}

    result = tools.tool_evaluate_holdout(state, run_id="r1")

    assert calls == [("backtest", "2026-09-11", True)]
    assert result["holdout_start"] == "2026-03-12"
    assert result["research"]["unit_return_pct"] == pytest.approx(3.0)
    assert result["holdout"]["unit_return_pct"] == pytest.approx(-3.0)
    assert result["holdout"]["trade_count"] == 1
    assert any("样本太少" in note for note in result["notes"])
    with pytest.raises(tools.ToolError, match="锁定"):
        tools.execute_tool("run_optimization", {"run_id": "r1", "parameter_ranges": {}}, state)
    with pytest.raises(tools.ToolError, match="全区间版本"):
        tools.execute_tool("add_to_pool", {"run_id": "r1"}, state)
    assert state["evaluated"]["run_id"] == "full1"


def test_summary_uses_unit_position_returns():
    daily = [
        {"date": "2025-01-02", "close_price": 10.0, "pre_close": 10.0, "net_pnl": 0.0},
        {"date": "2025-01-03", "close_price": 11.0, "pre_close": 10.0, "net_pnl": 0.5},
        {"date": "2026-01-05", "close_price": 10.0, "pre_close": 11.0, "net_pnl": -1.1},
    ]
    summary = tools.summarize_backtest({"sharpe": 1.0}, daily, [{"datetime": "2025-01-03T10:00:00"}])
    assert summary["unit_return_pct"] == pytest.approx(-5.0)
    assert summary["yearly"]["2025"]["strategy_pct"] == pytest.approx(5.0)
    assert summary["unit_max_drawdown_pct"] == pytest.approx(-10.0)


class FakeProvider:
    def __init__(self, replies):
        self.replies = list(replies)
        self.seen: list[list[dict]] = []

    def complete_with_tools(self, messages, tools_schema):
        self.seen.append([dict(message) for message in messages])
        return self.replies.pop(0)


def _call(call_id: str, name: str, arguments: dict) -> dict:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def _wait(session_id: str, statuses: set[str]) -> dict:
    for _ in range(200):
        payload = agent.get_session(session_id)
        if payload["status"] in statuses:
            return payload
        time.sleep(0.02)
    raise AssertionError(f"session stuck in {payload['status']}")


@pytest.fixture
def isolated_agent(monkeypatch, tmp_path):
    monkeypatch.setattr(agent, "AGENT_ROOT", tmp_path)
    monkeypatch.setattr(agent, "_sessions", {})


def test_loop_runs_tools_and_finishes_with_report(monkeypatch, isolated_agent, coverage):
    provider = FakeProvider([
        {"content": "先确认数据和测试集。", "tool_calls": [_call("c1", "check_data", {"vt_symbol": "511380.SSE"})], "usage": {"prompt_tokens": 10}},
        {"content": "", "tool_calls": [_call("c2", "finish", {"report": "# 报告", "verdict": "观察"})], "usage": {}},
    ])
    monkeypatch.setattr(agent, "build_provider", lambda: provider)

    created = agent.create_session("研究 511380")
    payload = _wait(created["session_id"], {"finished", "error"})

    assert payload["status"] == "finished"
    kinds = [event["type"] for event in payload["events"]]
    assert kinds[:4] == ["user", "assistant", "tool_call", "tool_result"]
    assert "report" in kinds
    tool_message = next(message for message in provider.seen[1] if message["role"] == "tool")
    assert json.loads(tool_message["content"])["research_end"] == "2026-03-11"
    assert payload["usage"]["prompt_tokens"] == 10


def test_tool_errors_are_returned_to_the_model(monkeypatch, isolated_agent):
    provider = FakeProvider([
        {"content": "", "tool_calls": [_call("c1", "no_such_tool", {})], "usage": {}},
        {"content": "工具不存在，我直接汇报。", "tool_calls": [], "usage": {}},
    ])
    monkeypatch.setattr(agent, "build_provider", lambda: provider)

    created = agent.create_session("随便看看")
    payload = _wait(created["session_id"], {"idle", "error"})

    assert payload["status"] == "idle"
    assert any(event["type"] == "tool_error" for event in payload["events"])
    tool_message = next(message for message in provider.seen[1] if message["role"] == "tool")
    assert "没有这个工具" in json.loads(tool_message["content"])["error"]


def test_confirmation_tools_wait_for_user_and_respect_rejection(monkeypatch, isolated_agent):
    executed: list[str] = []
    monkeypatch.setitem(tools.HANDLERS, "add_to_pool", lambda state, **kwargs: executed.append("add") or {"pool_item_id": "p1"})
    provider = FakeProvider([
        {"content": "", "tool_calls": [_call("c1", "add_to_pool", {"run_id": "r1"})], "usage": {}},
        {"content": "好的，不加入策略池。", "tool_calls": [], "usage": {}},
    ])
    monkeypatch.setattr(agent, "build_provider", lambda: provider)

    created = agent.create_session("加入策略池")
    waiting = _wait(created["session_id"], {"waiting_confirmation"})
    assert waiting["pending"]["tool"] == "add_to_pool"

    agent.confirm(created["session_id"], approved=False)
    payload = _wait(created["session_id"], {"idle", "error"})

    assert payload["status"] == "idle"
    assert executed == []
    assert any(event["type"] == "confirm_result" and event["approved"] is False for event in payload["events"])


def test_reloaded_session_closes_interrupted_tool_calls(isolated_agent):
    session = agent.AgentSession("s1", "t", "2026-11-03T00:00:00")
    session.messages.append({"role": "assistant", "content": "", "tool_calls": [_call("c1", "check_data", {})]})
    session.status = "running"
    session.save()

    reloaded = agent.AgentSession.load("s1")
    assert reloaded.status == "interrupted"
    reloaded._close_dangling_calls()
    assert reloaded.messages[-1] == {"role": "tool", "tool_call_id": "c1", "content": '{"error": "平台重启，这一步没有完成"}'}


def test_pool_research_end_date_cap_only_shortens_window():
    from backend.services.strategy_research_service import _cap_end_date

    assert _cap_end_date({"end_date": "2026-11-04"}, "2026-03-11")["end_date"] == "2026-03-11"
    assert _cap_end_date({"end_date": "2025-12-31"}, "2026-03-11")["end_date"] == "2025-12-31"
    assert _cap_end_date({"end_date": "2026-11-04"}, None)["end_date"] == "2026-11-04"


def test_robustness_tools_use_any_snapshots_research_end(monkeypatch):
    from backend.services import pool_service

    monkeypatch.setattr(pool_service, "get_pool_item_detail", lambda pool_item_id: {
        "config": {"research_end": "2026-09-11"}, "pool_item": {"created_at": "2026-09-13T19:00:00+08:00"},
    })
    assert tools._pool_research_end({}, "old_item") == "2026-09-11"
    monkeypatch.setattr(pool_service, "get_pool_item_detail", lambda pool_item_id: {
        "config": {}, "pool_item": {"created_at": "2026-09-13T19:00:00+08:00"},
    })
    assert tools._pool_research_end({}, "older_item") == "2026-09-13"


def test_analyze_pool_item_splits_the_record_at_the_research_end(monkeypatch):
    from backend.services import pool_service

    daily = [
        {"date": "2026-09-10", "close_price": 10.0, "pre_close": 10.0, "net_pnl": 0.2},
        {"date": "2026-09-11", "close_price": 10.0, "pre_close": 10.0, "net_pnl": 0.1},
        {"date": "2026-09-14", "close_price": 10.0, "pre_close": 10.0, "net_pnl": -0.4},
    ]
    calls = []
    monkeypatch.setattr(tools, "run_isolated", lambda name, kwargs, timeout: calls.append(name) or {"rerun_end": "2026-11-05"})
    monkeypatch.setattr(pool_service, "get_pool_item_detail", lambda pool_item_id: {
        "config": {"research_end": "2026-09-11"},
        "pool_item": {"pool_item_id": pool_item_id, "strategy_name": "s", "vt_symbol": "511380.SSE"},
        "daily_results": {"data": daily},
        "trades": {"data": [{"datetime": "2026-09-10T10:00:00"}, {"datetime": "2026-09-14T10:00:00"}]},
    })

    result = tools.execute_tool("analyze_pool_item", {"pool_item_id": "p1"}, {})

    assert calls == ["pool_rerun"]
    assert result["in_sample"]["unit_return_pct"] == pytest.approx(3.0)
    assert result["out_of_sample"]["unit_return_pct"] == pytest.approx(-4.0)
    assert result["out_of_sample"]["trade_count"] == 1
    assert result["out_of_sample_monthly"] == {"2026-09": pytest.approx(-4.0)}
    assert tools.ui_hint("analyze_pool_item", result) == {"page": "research", "pool_item_id": "p1"}


def test_portfolio_creation_needs_two_components_and_confirmation():
    assert "create_portfolio" in tools.CONFIRM_TOOLS
    with pytest.raises(tools.ToolError):
        tools.tool_create_portfolio({}, name="x", components=[{"pool_item_id": "p1"}])


def test_plan_mode_blocks_research_tools_until_plan_is_approved(coverage):
    state = {"plan_mode": True}
    with pytest.raises(tools.ToolError, match="规划模式"):
        tools.execute_tool("backtest_strategy", {"strategy_name": "x", "strategy_code": "", "vt_symbol": "511380.SSE"}, state)
    assert tools.execute_tool("check_data", {"vt_symbol": "511380.SSE"}, state)["research_end"] == "2026-03-11"

    tools.execute_tool("propose_plan", {"goal": "g", "vt_symbol": "511380.SSE", "strategy": "s", "steps": ["a"]}, state)
    assert state["plan_approved"] is True


def test_plan_mode_waits_for_plan_confirmation_and_rejection_stops_execution(monkeypatch, isolated_agent):
    plan = {"goal": "研究 511380", "vt_symbol": "511380.SSE", "strategy": "唐奇安突破", "steps": ["回测"]}
    provider = FakeProvider([
        {"content": "我先提交计划。", "tool_calls": [_call("c1", "propose_plan", plan)], "usage": {}},
        {"content": "好的，你想怎么改？", "tool_calls": [], "usage": {}},
    ])
    monkeypatch.setattr(agent, "build_provider", lambda: provider)

    created = agent.create_session("帮我研究一下 511380", plan_mode=True)
    waiting = _wait(created["session_id"], {"waiting_confirmation"})
    assert waiting["pending"]["tool"] == "propose_plan"
    assert any(message["role"] == "system" and "规划模式" in message["content"] for message in provider.seen[0])

    agent.confirm(created["session_id"], approved=False)
    payload = _wait(created["session_id"], {"idle", "error"})

    assert payload["status"] == "idle"
    assert payload["plan_approved"] is False
    tool_message = next(message for message in provider.seen[1] if message["role"] == "tool")
    assert "修改计划" in json.loads(tool_message["content"])["message"]


def test_documents_are_listed_read_and_validated(monkeypatch, tmp_path):
    import base64

    from backend.core import paths

    documents = tmp_path / "documents"
    texts = tmp_path / "natural_language"
    texts.mkdir()
    (texts / "均线.txt").write_text("5 日均线上穿 20 日均线买入", encoding="gbk")
    monkeypatch.setattr(paths, "DOCUMENTS_ROOT", documents)
    monkeypatch.setattr(paths, "NATURAL_LANGUAGE_ROOT", texts)

    saved = agent.save_document("../论文.md", base64.b64encode("# 动量\n过去 20 日涨幅".encode()).decode())
    assert saved["name"] == "论文.md"
    assert (documents / "论文.md").exists()
    with pytest.raises(ValueError):
        agent.save_document("evil.exe", base64.b64encode(b"x").decode())

    names = [item["name"] for item in tools.tool_list_documents({})["documents"]]
    assert names == ["论文.md", "策略文本/均线.txt"]
    assert "过去 20 日涨幅" in tools.tool_read_document({}, name="论文.md")["text"]
    assert "均线上穿" in tools.tool_read_document({}, name="策略文本/均线.txt")["text"]
    with pytest.raises(tools.ToolError):
        tools.tool_read_document({}, name="../../.env")


def test_cost_stress_scales_costs_on_the_same_period(monkeypatch):
    from backend.services import optimization_service

    captured = {}

    def fake_isolated(name, kwargs, timeout):
        captured.update(kwargs["config"])
        return {"run_id": "s1", "summary": {"unit_return_pct": 6.0, "sharpe": 0.8}}

    monkeypatch.setattr(tools, "run_isolated", fake_isolated)
    monkeypatch.setattr(tools, "_run_paths", lambda run_id: ({"strategy_code": "c"}, {"start_date": "2023-01-01", "end_date": "2026-03-11", "rate": 0.0001, "slippage": 0.002}))
    monkeypatch.setattr(tools, "_variant_rows", lambda run_id, variant: ([
        {"date": "2025-01-02", "close_price": 10.0, "pre_close": 10.0, "net_pnl": 0.0},
        {"date": "2025-01-03", "close_price": 10.0, "pre_close": 10.0, "net_pnl": 1.0},
    ], []))
    monkeypatch.setattr(optimization_service, "get_search_space", lambda run_id: {"base_parameters": {"n": 1}})
    state = {"runs": {"r1": {"vt_symbol": "511380.SSE", "interval": "1m", "strategy_name": "s"}}, "holdout_used": True}

    result = tools.execute_tool("cost_stress", {"run_id": "r1"}, state)

    assert (captured["rate"], captured["slippage"]) == pytest.approx((0.0002, 0.004))
    assert (captured["start_date"], captured["end_date"]) == ("2023-01-01", "2026-03-11")
    assert result["return_kept_ratio"] == pytest.approx(0.6)
    with pytest.raises(tools.ToolError):
        tools.execute_tool("cost_stress", {"run_id": "r1", "multiplier": 10}, state)


def test_messages_sent_during_a_run_reach_the_model_before_its_next_call(monkeypatch, isolated_agent):
    import threading

    release = threading.Event()

    class SlowProvider(FakeProvider):
        def complete_with_tools(self, messages, tools_schema):
            if not self.seen:
                release.wait(5)
            return super().complete_with_tools(messages, tools_schema)

    provider = SlowProvider([
        {"content": "先想想。", "tool_calls": [], "usage": {}},
        {"content": "收到补充，按 60 分钟做。", "tool_calls": [], "usage": {}},
    ])
    monkeypatch.setattr(agent, "build_provider", lambda: provider)

    created = agent.create_session("研究 511380")
    queued = agent.send_message(created["session_id"], "改用 60 分钟 K 线")
    assert queued["status"] == "running"
    release.set()
    payload = _wait(created["session_id"], {"idle", "error"})

    assert payload["status"] == "idle"
    assert len(provider.seen) == 2
    assert provider.seen[1][-1]["content"] == "（研究进行中用户补充）改用 60 分钟 K 线"
    users = [event for event in payload["events"] if event["type"] == "user"]
    assert users[-1]["queued"] is True


def test_plan_is_not_confirmed_again_after_plan_mode_is_turned_off(monkeypatch, isolated_agent):
    plan = {"goal": "g", "vt_symbol": "511380.SSE", "strategy": "s", "steps": ["a"]}
    provider = FakeProvider([
        {"content": "先问一下周期。", "tool_calls": [], "usage": {}},
        {"content": "", "tool_calls": [_call("c1", "propose_plan", plan)], "usage": {}},
        {"content": "直接开始。", "tool_calls": [], "usage": {}},
    ])
    monkeypatch.setattr(agent, "build_provider", lambda: provider)

    created = agent.create_session("研究 511380", plan_mode=True)
    _wait(created["session_id"], {"idle"})
    agent.send_message(created["session_id"], "用 30 分钟，直接做", plan_mode=False)
    payload = _wait(created["session_id"], {"idle", "error"})

    assert payload["status"] == "idle"
    assert not any(event["type"] == "confirm_request" for event in payload["events"])
    assert any(message["role"] == "system" and "规划模式已关闭" in message["content"] for message in provider.seen[1])


def test_portfolio_summary_reads_snapshot_rows_and_contributions():
    detail = {
        "portfolio": {"portfolio_id": "pf1", "name": "等权"},
        "snapshot": {
            "metrics": {"total_return": 5.0, "sharpe": 1.2, "max_drawdown": -2.0},
            "components": [{"pool_item_id": "p1", "weight": 1.0, "weighted_contribution": 3.0, "extra": "x"}],
            "daily_results": [
                {"date": "2026-09-30", "daily_return": "0.5"},
                {"date": "2026-10-08", "daily_return": "-0.2"},
                {"date": "2026-10-09", "daily_return": "0.1"},
            ],
        },
        "stale_pool_item_ids": [],
    }
    summary = tools._portfolio_summary(detail)
    assert summary["period"] == "2026-09-30～2026-10-09"
    assert summary["recent_monthly_return_pct"] == {"2026-09": 0.5, "2026-10": pytest.approx(-0.1)}
    assert summary["components"] == [{"pool_item_id": "p1", "weight": 1.0, "weighted_contribution": 3.0}]

