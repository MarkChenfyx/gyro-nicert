"""Tools the research agent may call, plus the research discipline enforced around them.

Every tool wraps an existing platform function. Tools that execute strategy code run in a
spawned child process with a timeout, so generated code cannot hang or crash the API process.
Results handed back to the model are compact summaries, never raw daily rows or trade lists.
"""
from __future__ import annotations

import json
import math
import multiprocessing
import time
from collections import defaultdict
from datetime import date, timedelta
from typing import Any, Callable

HOLDOUT_MONTHS = 6
MAX_EXPERIMENTS = 30
MAX_GRID_CANDIDATES = 150
DEFAULT_TIMEOUT_SECONDS = 900
LONG_TIMEOUT_SECONDS = 3600
GENERATION_TIMEOUT_SECONDS = 150

# Tools whose effects persist in shared platform data or cost a lot; the user approves each call.
CONFIRM_TOOLS = {"download_data", "add_to_pool", "propose_plan", "create_portfolio"}
# Read-only tools allowed in plan mode before the user approves a plan.
PLANNING_TOOLS = {"list_symbols", "check_data", "propose_plan", "list_documents", "read_document", "list_pool_items", "list_portfolios"}
DOCUMENT_SUFFIXES = {".pdf", ".txt", ".md"}
DOCUMENT_CHAR_LIMIT = 20000
# Once the holdout is evaluated the rules are frozen: nothing may produce a new version.
# Pooling the evaluated version and robustness checks (still capped at research_end) stay allowed.
LOCKED_AFTER_HOLDOUT = {"generate_strategy", "backtest_strategy", "run_optimization", "download_data"}
MIN_HOLDOUT_TRADES = 10


class ToolError(ValueError):
    """A rule violation or bad argument the model should read and correct."""


# ---------------------------------------------------------------------------
# Research discipline
# ---------------------------------------------------------------------------

def _parse_day(value: Any) -> date:
    return date.fromisoformat(str(value)[:10])


def _minus_months(value: date, months: int) -> date:
    month_index = value.year * 12 + value.month - 1 - months
    year, month = divmod(month_index, 12)
    for day in (value.day, 30, 29, 28):
        try:
            return date(year, month + 1, day)
        except ValueError:
            continue
    raise ValueError(f"cannot shift {value} by {months} months")


def split_vt_symbol(vt_symbol: str) -> tuple[str, str]:
    symbol, _, exchange = str(vt_symbol or "").strip().partition(".")
    if not symbol or not exchange:
        raise ToolError(f"标的格式应为 代码.交易所，例如 511380.SSE，收到：{vt_symbol}")
    return symbol, exchange.upper()


def research_window(state: dict[str, Any], vt_symbol: str, interval: str, holdout_months: int | None = None) -> dict[str, str]:
    """Fix the research/holdout split for a symbol once per session from local coverage.

    The holdout is the most recent stretch of data. It is never backtested on its own: once the
    rules are final, evaluate_holdout runs one continuous backtest through research and holdout
    and scores the part after research_end.
    """
    key = f"{vt_symbol}|{interval}"
    windows = state.setdefault("windows", {})
    if key in windows:
        return windows[key]
    months = int(holdout_months or state.get("holdout_months") or HOLDOUT_MONTHS)
    if not 3 <= months <= 36:
        raise ToolError("测试集长度需要在 3～36 个月之间")
    from backend.data_manager import market_repository

    symbol, exchange = split_vt_symbol(vt_symbol)
    coverage = market_repository.get_coverage(symbol, exchange, interval, source="rqdata")
    if not coverage or not coverage.get("end_date"):
        raise ToolError(f"本地没有 {vt_symbol} {interval} 行情，请先 check_data / download_data")
    data_start = _parse_day(coverage["start_date"])
    data_end = _parse_day(coverage["end_date"])
    research_end = _minus_months(data_end, months)
    if research_end <= data_start + timedelta(days=180):
        raise ToolError(f"{vt_symbol} 本地数据太短（{data_start}～{data_end}），留出 {months} 个月测试集后不足半年研究期")
    windows[key] = {
        "holdout_months": months,
        "data_start": data_start.isoformat(),
        "research_end": research_end.isoformat(),
        "holdout_start": (research_end + timedelta(days=1)).isoformat(),
        "holdout_end": data_end.isoformat(),
    }
    return windows[key]


def clamp_research_dates(state: dict[str, Any], vt_symbol: str, interval: str, start_date: Any, end_date: Any) -> tuple[str, str, list[str]]:
    window = research_window(state, vt_symbol, interval)
    notes: list[str] = []
    start = max(_parse_day(start_date), _parse_day(window["data_start"])) if start_date else _parse_day(window["data_start"])
    end = _parse_day(end_date) if end_date else _parse_day(window["research_end"])
    if end > _parse_day(window["research_end"]):
        notes.append(f"结束日期已截断到研究期末 {window['research_end']}；之后 {HOLDOUT_MONTHS} 个月是测试集，只能用 evaluate_holdout 评估一次")
        end = _parse_day(window["research_end"])
    if start >= end:
        raise ToolError(f"回测区间无效：{start}～{end}")
    return start.isoformat(), end.isoformat(), notes


def consume_experiment(state: dict[str, Any]) -> None:
    used = int(state.get("experiments_used") or 0)
    if used >= MAX_EXPERIMENTS:
        raise ToolError(f"本次会话的回测预算（{MAX_EXPERIMENTS} 次）已用完，请根据已有结果写报告并调用 finish")
    state["experiments_used"] = used + 1


def grid_size(parameter_ranges: dict[str, Any]) -> int:
    total = 1
    for name, spec in parameter_ranges.items():
        try:
            low, high, step = float(spec["low"]), float(spec["high"]), float(spec["step"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ToolError(f"参数 {name} 的范围需要 low/high/step 三个数字") from exc
        if step <= 0 or high < low:
            raise ToolError(f"参数 {name} 的范围无效：low={low} high={high} step={step}")
        total *= int(math.floor((high - low) / step + 1e-9)) + 1
    return total


# ---------------------------------------------------------------------------
# Result summaries (unit-position cumulative return, the platform's standard measure)
# ---------------------------------------------------------------------------

def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def unit_daily_returns(daily_results: list[dict[str, Any]]) -> list[tuple[str, float, float]]:
    """(date, strategy %, buy-and-hold %) per day: net_pnl / previous close × 100."""
    from backend.strategy_optimization.optimizers.common import _close_value, _reference_close

    rows: list[tuple[str, float, float]] = []
    previous_close: float | None = None
    for row in daily_results or []:
        if not isinstance(row, dict):
            continue
        close = _close_value(row)
        denominator = _reference_close(row, previous_close)
        if close is not None and close > 0:
            previous_close = close
        if denominator is None or denominator <= 0:
            continue
        net_pnl = _number(row.get("net_pnl")) or 0.0
        benchmark = (close / denominator - 1.0) * 100.0 if close else 0.0
        rows.append((str(row.get("date") or "")[:10], net_pnl / denominator * 100.0, benchmark))
    return rows


def _max_drawdown(values: list[float]) -> float:
    cumulative = peak = worst = 0.0
    for value in values:
        cumulative += value
        peak = max(peak, cumulative)
        worst = min(worst, cumulative - peak)
    return worst


def _unit_sharpe(values: list[float], annual_days: int = 240) -> float:
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    variance = sum((value - mean) ** 2 for value in values) / (len(values) - 1)
    return mean / math.sqrt(variance) * math.sqrt(annual_days) if variance > 0 else 0.0


def summarize_backtest(metrics: dict[str, Any], daily_results: list[dict[str, Any]], trades: list[dict[str, Any]]) -> dict[str, Any]:
    days = unit_daily_returns(daily_results)
    strategy = [item[1] for item in days]
    benchmark = [item[2] for item in days]
    total = sum(strategy)
    positive = sorted((value for value in strategy if value > 0), reverse=True)
    by_year: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
    for day, value, bench in days:
        by_year[day[:4]][0] += value
        by_year[day[:4]][1] += bench
    active_days = sum(1 for value in strategy if abs(value) > 1e-12)
    return {
        "period": f"{days[0][0]}～{days[-1][0]}" if days else "",
        "unit_return_pct": round(total, 3),
        "buy_hold_return_pct": round(sum(benchmark), 3),
        "excess_return_pct": round(total - sum(benchmark), 3),
        "unit_max_drawdown_pct": round(_max_drawdown(strategy), 3),
        "sharpe": round(_number(metrics.get("sharpe")) if _number(metrics.get("sharpe")) is not None else _unit_sharpe(strategy), 3),
        "trade_count": len(trades or []),
        "active_day_ratio": round(active_days / len(days), 3) if days else 0.0,
        "top5_days_share_of_gains": round(sum(positive[:5]) / sum(positive), 3) if positive else None,
        "yearly": {year: {"strategy_pct": round(values[0], 3), "buy_hold_pct": round(values[1], 3)} for year, values in sorted(by_year.items())},
    }


def detail_view(aspect: str, daily_results: list[dict[str, Any]], trades: list[dict[str, Any]]) -> dict[str, Any]:
    days = unit_daily_returns(daily_results)
    if aspect == "monthly":
        months: dict[str, float] = defaultdict(float)
        for day, value, _ in days:
            months[day[:7]] += value
        return {"monthly_unit_return_pct": {month: round(value, 3) for month, value in sorted(months.items())}}
    if aspect == "extreme_days":
        ordered = sorted(days, key=lambda item: item[1])
        pick = lambda items: [{"date": day, "unit_return_pct": round(value, 4)} for day, value, _ in items]
        return {"worst_days": pick(ordered[:8]), "best_days": pick(ordered[-8:][::-1])}
    if aspect == "trades":
        sample = list(trades or [])
        hours: dict[str, int] = defaultdict(int)
        directions: dict[str, int] = defaultdict(int)
        for trade in sample:
            stamp = str(trade.get("datetime") or "")
            if len(stamp) >= 13:
                hours[stamp[11:13]] += 1
            directions[f"{trade.get('direction')}{trade.get('offset')}"] += 1
        keep = ("datetime", "direction", "offset", "price", "volume")
        return {
            "trade_count": len(sample),
            "by_direction": dict(directions),
            "by_hour": dict(sorted(hours.items())),
            "first_trades": [{key: trade.get(key) for key in keep} for trade in sample[:6]],
            "last_trades": [{key: trade.get(key) for key in keep} for trade in sample[-6:]],
        }
    raise ToolError("aspect 只能是 monthly / extreme_days / trades")


# ---------------------------------------------------------------------------
# Child-process isolation
# ---------------------------------------------------------------------------

def _child_entry(name: str, kwargs: dict[str, Any], connection: Any) -> None:
    try:
        connection.send({"ok": True, "value": ISOLATED[name](**kwargs)})
    except ToolError as exc:
        connection.send({"ok": False, "tool_error": True, "error": str(exc)})
    except Exception as exc:  # report anything the strategy or engine raises back to the model
        connection.send({"ok": False, "error": f"{type(exc).__name__}: {exc}"})
    finally:
        connection.close()


def run_isolated(name: str, kwargs: dict[str, Any], timeout: float) -> Any:
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(target=_child_entry, args=(name, kwargs, sender))
    process.start()
    sender.close()
    deadline = time.monotonic() + timeout
    try:
        # Poll in short slices: on Windows a pipe whose writer died does not always wake poll().
        while not receiver.poll(1.0):
            if not process.is_alive():
                raise ToolError(f"{name} 的子进程意外退出（退出码 {process.exitcode}），可能是策略代码崩溃")
            if time.monotonic() > deadline:
                raise ToolError(f"{name} 超过 {int(timeout)} 秒未完成，已终止。请缩小区间或参数网格后重试")
        message = receiver.recv()
    except EOFError as exc:
        raise ToolError(f"{name} 的子进程意外退出（可能是策略代码崩溃）") from exc
    finally:
        if process.is_alive():
            process.terminate()
        process.join(5)
        receiver.close()
    if not message.get("ok"):
        raise ToolError(message["error"]) if message.get("tool_error") else RuntimeError(message["error"])
    return message["value"]


# ---------------------------------------------------------------------------
# Implementations that execute strategy code (run inside the child process)
# ---------------------------------------------------------------------------

def _iso_backtest(strategy_name: str, strategy_code: str, parameters: dict[str, Any], config: dict[str, Any], return_rows: bool = False) -> dict[str, Any]:
    from backend.services import research_workflow_service

    created = research_workflow_service.create_baseline_run_from_manual_code(
        strategy_name=strategy_name,
        strategy_code=strategy_code,
        config_payload=config,
        strategy_parameters=parameters,
    )
    if created.get("error") or not created.get("baseline"):
        raise ToolError(f"回测失败：{created.get('error') or '未知错误'}")
    backtest = dict(created.get("backtest") or {})
    run = dict(created["baseline"]["run"])
    from backend.services import optimization_service

    space = optimization_service.get_search_space(str(run["run_id"]))
    daily_results = list(backtest.get("daily_results") or [])
    trades = list(backtest.get("trades") or [])
    return {
        "run_id": run["run_id"],
        "strategy_name": strategy_name,
        "parameters": space.get("base_parameters") or {},
        "summary": summarize_backtest(dict(backtest.get("metrics") or {}), daily_results, trades),
        **({"daily_results": daily_results, "trades": trades} if return_rows else {}),
    }


def _iso_optimize(run_id: str, parameter_ranges: dict[str, Any], objective: str) -> dict[str, Any]:
    from backend.services import optimization_service, query_service

    result = optimization_service.run_optimization(
        run_id=run_id,
        method="manual_grid",
        selected_parameters=list(parameter_ranges),
        parameter_ranges=parameter_ranges,
        objective=objective,
        max_trials=MAX_GRID_CANDIDATES,
    )
    if result.get("error"):
        raise ToolError(f"参数优化失败：{result['error']}")
    variant = str(result.get("selected_variant") or "manual_grid")
    recommended = dict(dict(result.get("optimization") or {}).get("recommended") or {})
    curve = query_service.get_variant_curve(run_id, variant).get("data") or []
    trades = query_service.get_variant_trades(run_id, variant).get("data") or []
    rows = list(result.get("grid_summary") or [])
    scored = [row for row in rows if _number(row.get("score")) is not None]
    scores = [float(row["score"]) for row in scored]
    top = sorted(scored, key=lambda row: float(row["score"]), reverse=True)[:5]
    keep = ("parameters", "score", "sharpe", "strategy_return", "excess_return", "calmar")
    return {
        "run_id": run_id,
        "variant": variant,
        "objective": objective,
        "candidates": len(rows),
        "positive_score_ratio": round(sum(score > 0 for score in scores) / len(scores), 3) if scores else None,
        "best_parameters": recommended.get("parameters") or {},
        "best_summary": summarize_backtest(dict(recommended.get("metrics") or {}), curve, trades),
        "top5": [{key: row.get(key) for key in keep} for row in top],
    }


def _iso_heatmap(pool_item_id: str, x_parameter: str, y_parameter: str, parameter_ranges: dict[str, Any], objective: str, end_date: str) -> dict[str, Any]:
    from backend.services import strategy_research_service

    result = strategy_research_service.run_pool_parameter_heatmap(
        pool_item_id,
        x_parameter=x_parameter,
        y_parameter=y_parameter,
        parameter_ranges=parameter_ranges,
        objective=objective,
        end_date=end_date,
    )
    return {"pool_item_id": pool_item_id, "objective": objective, "research_end": end_date, "stability": result.get("stability"), "cells": len(result.get("grid_summary") or [])}


def _iso_walk_forward(pool_item_id: str, selected_parameters: list[str], parameter_ranges: dict[str, Any], training_months: int, end_date: str) -> dict[str, Any]:
    from backend.services import walk_forward_research_service

    result = walk_forward_research_service.run_pool_walk_forward(
        pool_item_id,
        training_months=training_months,
        selected_parameters=selected_parameters,
        parameter_ranges=parameter_ranges,
        end_date=end_date,
    )

    def brief(metrics: Any) -> dict[str, Any]:
        metrics = dict(metrics or {})
        return {key: metrics.get(key) for key in ("sharpe", "strategy_return", "excess_return", "total_return") if key in metrics}

    windows = [
        {
            "test": f"{window.get('test_start')}～{window.get('test_end')}",
            "selected_parameters": window.get("selected_parameters"),
            "rolling": brief(window.get("test_metrics")),
            "fixed": brief(window.get("fixed_test_metrics")),
        }
        for window in list(result.get("windows") or [])
    ]
    return {
        "pool_item_id": pool_item_id,
        "research_end": end_date,
        "window_count": result.get("window_count"),
        "rolling_out_of_sample": brief(result.get("metrics")),
        "fixed_parameters_same_windows": brief(result.get("fixed_metrics")),
        "windows": windows,
    }


def _iso_pool_rerun(pool_item_id: str) -> dict[str, Any]:
    from backend.services import pool_service

    rerun = pool_service.rerun_pool_items_to_latest([pool_item_id])
    if not rerun.get("items"):
        problems = "; ".join(str(item.get("message")) for item in rerun.get("diagnostics") or [])
        raise ToolError(f"策略池快照重跑失败：{problems or '未知原因'}")
    return {"rerun_end": rerun.get("rerun_end") or ""}


ISOLATED: dict[str, Callable[..., Any]] = {
    "pool_rerun": _iso_pool_rerun,
    "backtest": _iso_backtest,
    "optimize": _iso_optimize,
    "heatmap": _iso_heatmap,
    "walk_forward": _iso_walk_forward,
}


# ---------------------------------------------------------------------------
# Tool handlers (run in the agent thread)
# ---------------------------------------------------------------------------

def _run_paths(run_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    from backend.services import query_service

    detail = query_service.get_run_detail(run_id)
    return detail, dict(detail.get("config") or {})


def _variant_rows(run_id: str, variant: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    from backend.services import query_service

    return (
        list(query_service.get_variant_curve(run_id, variant).get("data") or []),
        list(query_service.get_variant_trades(run_id, variant).get("data") or []),
    )


def tool_list_symbols(state: dict[str, Any], **_: Any) -> dict[str, Any]:
    from backend.data_manager.database import get_market_db_connection

    with get_market_db_connection() as connection:
        rows = connection.execute(
            "SELECT symbol, exchange, interval, start_date, end_date FROM data_coverage ORDER BY symbol, interval"
        ).fetchall()
    return {"items": [
        {"vt_symbol": f"{row[0]}.{row[1]}", "interval": row[2], "start": str(row[3])[:10], "end": str(row[4])[:10]}
        for row in rows
    ]}


def tool_check_data(state: dict[str, Any], vt_symbol: str, interval: str = "1m", holdout_months: int | None = None, **_: Any) -> dict[str, Any]:
    window = research_window(state, vt_symbol, interval, holdout_months)
    return {
        "vt_symbol": vt_symbol,
        "interval": interval,
        **window,
        "rule": (
            f"研究、调参只能用 {window['data_start']}～{window['research_end']}；"
            f"{window['holdout_start']}～{window['holdout_end']} 是测试集。规则定稿后用 evaluate_holdout "
            "跑一次包含测试集的连续回测，评估后锁定"
        ),
        "warmup_note": "指标要预热的根数会占用研究期开头；长周期指标（如几年均线）需要更早的数据，必要时把下载起点前移，日线级策略可直接用 1d 行情",
    }


def tool_download_data(state: dict[str, Any], vt_symbol: str, start_date: str, end_date: str, interval: str = "1m", **_: Any) -> dict[str, Any]:
    from backend.data_manager.download_service import download_bars

    symbol, exchange = split_vt_symbol(vt_symbol)
    result = download_bars(symbol, exchange, interval, start_date, end_date)
    state.get("windows", {}).pop(f"{vt_symbol}|{interval}", None)
    return {key: result.get(key) for key in ("success", "start_date", "end_date", "error")}


def _document_sources() -> dict[str, Path]:
    """Uploaded documents plus the workbench's strategy description texts, by display name."""
    from backend.core.paths import DOCUMENTS_ROOT, NATURAL_LANGUAGE_ROOT

    found: dict[str, Path] = {}
    for root, prefix in ((DOCUMENTS_ROOT, ""), (NATURAL_LANGUAGE_ROOT, "策略文本/")):
        if root.exists():
            for path in sorted(root.iterdir()):
                if path.is_file() and path.suffix.lower() in DOCUMENT_SUFFIXES:
                    found[prefix + path.name] = path
    return found


def tool_list_documents(state: dict[str, Any], **_: Any) -> dict[str, Any]:
    sources = _document_sources()
    return {"documents": [{"name": name, "kind": path.suffix.lower().lstrip("."), "bytes": path.stat().st_size} for name, path in sources.items()]}


def read_document_text(path: Path, start_page: int = 1) -> dict[str, Any]:
    if path.suffix.lower() == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(str(path))
        total = len(reader.pages)
        first = max(1, min(int(start_page or 1), total or 1))
        parts: list[str] = []
        last = first - 1
        for index in range(first - 1, total):
            text = (reader.pages[index].extract_text() or "").strip()
            if parts and sum(len(part) for part in parts) + len(text) > DOCUMENT_CHAR_LIMIT:
                break
            parts.append(f"[第 {index + 1} 页]\n{text}")
            last = index + 1
        payload = {"pages": f"{first}-{last}", "total_pages": total, "text": "\n\n".join(parts)[:DOCUMENT_CHAR_LIMIT]}
        if last < total:
            payload["next"] = f"还有 {total - last} 页，需要时用 start_page={last + 1} 继续读"
        return payload
    raw = path.read_bytes()
    for encoding in ("utf-8", "gbk"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw.decode("utf-8", errors="replace")
    return {"text": text[:DOCUMENT_CHAR_LIMIT], **({"truncated": True} if len(text) > DOCUMENT_CHAR_LIMIT else {})}


def tool_read_document(state: dict[str, Any], name: str, start_page: int = 1, **_: Any) -> dict[str, Any]:
    sources = _document_sources()
    path = sources.get(str(name))
    if path is None:
        raise ToolError(f"找不到文档：{name}。可用的文档用 list_documents 查看")
    return {"name": name, **read_document_text(path, start_page)}


def tool_generate_strategy(state: dict[str, Any], idea: str, **_: Any) -> dict[str, Any]:
    from backend.strategy_generation.generation import generate_strategy_from_text

    result = generate_strategy_from_text(idea, {"timeout": GENERATION_TIMEOUT_SECONDS})
    if not result.get("success"):
        raise ToolError(f"策略生成失败：{result.get('error')}。可以按规则自己编写代码后直接 backtest_strategy")
    return {
        "strategy_name": result.get("strategy_name"),
        "class_name": result.get("class_name"),
        "parameters": result.get("params") or {},
        "strategy_code": result.get("strategy_code"),
        "next": "用 backtest_strategy 回测这份代码；需要修改时直接改代码后再回测",
    }


def tool_backtest_strategy(
    state: dict[str, Any],
    strategy_name: str,
    strategy_code: str,
    vt_symbol: str,
    interval: str = "1m",
    start_date: str | None = None,
    end_date: str | None = None,
    parameters: dict[str, Any] | None = None,
    rate: float = 0.000045,
    slippage: float = 0.001,
    **_: Any,
) -> dict[str, Any]:
    start, end, notes = clamp_research_dates(state, vt_symbol, interval, start_date, end_date)
    consume_experiment(state)
    config = {"vt_symbol": vt_symbol, "interval": interval, "start_date": start, "end_date": end, "rate": rate, "slippage": slippage}
    result = run_isolated("backtest", {
        "strategy_name": strategy_name,
        "strategy_code": strategy_code,
        "parameters": dict(parameters or {}),
        "config": config,
    }, DEFAULT_TIMEOUT_SECONDS)
    state.setdefault("runs", {})[result["run_id"]] = {"strategy_name": strategy_name, "vt_symbol": vt_symbol, "interval": interval}
    return {**result, "notes": notes, "experiments_left": MAX_EXPERIMENTS - int(state["experiments_used"])}


def tool_get_backtest_details(state: dict[str, Any], run_id: str, aspect: str, variant: str = "baseline", **_: Any) -> dict[str, Any]:
    daily_results, trades = _variant_rows(run_id, variant)
    return {"run_id": run_id, "variant": variant, **detail_view(aspect, daily_results, trades)}


def tool_get_parameters(state: dict[str, Any], run_id: str, ai_suggest: bool = False, **_: Any) -> dict[str, Any]:
    from backend.services import optimization_service

    space = optimization_service.get_search_space(run_id)
    parameters = [
        {key: item.get(key) for key in ("name", "type", "current", "role", "low", "high", "step") if key in item}
        for item in space.get("parameters") or []
    ]
    payload: dict[str, Any] = {"run_id": run_id, "parameters": parameters}
    if ai_suggest:
        suggestion = optimization_service.suggest_optimization_space(run_id)
        payload["ai_suggestion"] = [
            {key: item.get(key) for key in ("name", "optimize", "low", "high", "step", "reason") if key in item}
            for item in suggestion.get("parameters") or []
        ]
    return payload


def tool_run_optimization(state: dict[str, Any], run_id: str, parameter_ranges: dict[str, Any], objective: str = "sharpe", **_: Any) -> dict[str, Any]:
    if run_id not in state.get("runs", {}):
        raise ToolError("只能优化本次会话中 backtest_strategy 创建的 run")
    size = grid_size(parameter_ranges)
    if size > MAX_GRID_CANDIDATES:
        raise ToolError(f"参数网格 {size} 组，超过上限 {MAX_GRID_CANDIDATES} 组，请放大步长或减少参数")
    consume_experiment(state)
    result = run_isolated("optimize", {"run_id": run_id, "parameter_ranges": parameter_ranges, "objective": objective}, LONG_TIMEOUT_SECONDS)
    return {**result, "experiments_left": MAX_EXPERIMENTS - int(state["experiments_used"])}


def tool_add_to_pool(state: dict[str, Any], run_id: str, variant: str = "baseline", note: str = "", **_: Any) -> dict[str, Any]:
    from backend.services import pool_service

    if run_id not in state.get("runs", {}):
        raise ToolError("只能把本次会话创建的 run 加入策略池")
    evaluated = state.get("evaluated") or {}
    if state.get("holdout_used") and run_id != evaluated.get("run_id"):
        raise ToolError(f"测试集已评估，只能把评估过的全区间版本入池：run_id={evaluated.get('run_id')}，variant=baseline")
    run_info = state["runs"][run_id]
    item = pool_service.add_variant_to_pool(
        run_id,
        variant,
        note=note or "研究助手加入",
        vt_symbol=run_info["vt_symbol"],
        strategy_name=run_info["strategy_name"],
    )
    pool_item_id = str(item.get("pool_item_id"))
    state.setdefault("pool_items", {})[pool_item_id] = {"run_id": run_id, "variant": variant}
    return {"pool_item_id": pool_item_id, "name": item.get("display_name") or item.get("strategy_name")}


def _snapshot_research_end(detail: dict[str, Any]) -> str:
    """The last day a snapshot's research looked at; older snapshots fall back to their pool entry date."""
    config = dict(detail.get("config") or {})
    item = dict(detail.get("pool_item") or {})
    return str(config.get("research_end") or item.get("created_at") or "")[:10]


def _pool_research_end(state: dict[str, Any], pool_item_id: str) -> str:
    """Pool snapshots are rerun to today, so robustness tools must be capped at the research end."""
    pool_info = state.get("pool_items", {}).get(pool_item_id)
    if pool_info:
        run_info = state.get("runs", {}).get(pool_info["run_id"]) or {}
        return research_window(state, run_info["vt_symbol"], run_info["interval"])["research_end"]
    from backend.services import pool_service

    end = _snapshot_research_end(pool_service.get_pool_item_detail(pool_item_id))
    if not end:
        raise ToolError(f"策略池快照 {pool_item_id} 没有研究截止日，无法区分样本内外")
    return end


def tool_run_parameter_heatmap(state: dict[str, Any], pool_item_id: str, x_parameter: str, y_parameter: str, parameter_ranges: dict[str, Any], objective: str = "sharpe", **_: Any) -> dict[str, Any]:
    end_date = _pool_research_end(state, pool_item_id)
    size = grid_size(parameter_ranges)
    if size > 100:
        raise ToolError(f"热力图最多 100 组，当前 {size} 组")
    consume_experiment(state)
    return run_isolated("heatmap", {
        "pool_item_id": pool_item_id, "x_parameter": x_parameter, "y_parameter": y_parameter,
        "parameter_ranges": parameter_ranges, "objective": objective, "end_date": end_date,
    }, LONG_TIMEOUT_SECONDS)


def tool_run_walk_forward(state: dict[str, Any], pool_item_id: str, parameter_ranges: dict[str, Any], training_months: int = 24, **_: Any) -> dict[str, Any]:
    end_date = _pool_research_end(state, pool_item_id)
    size = grid_size(parameter_ranges)
    if size > 100:
        raise ToolError(f"滚动优化每个窗口最多 100 组，当前 {size} 组")
    consume_experiment(state)
    return run_isolated("walk_forward", {
        "pool_item_id": pool_item_id, "selected_parameters": list(parameter_ranges),
        "parameter_ranges": parameter_ranges, "training_months": int(training_months), "end_date": end_date,
    }, LONG_TIMEOUT_SECONDS)


def split_at(rows: list[dict[str, Any]], boundary: str, key: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    before = [row for row in rows if str(row.get(key) or "")[:10] < boundary]
    after = [row for row in rows if str(row.get(key) or "")[:10] >= boundary]
    return before, after


def _version_parameters(run_id: str, variant: str, detail: dict[str, Any]) -> dict[str, Any]:
    if variant == "baseline":
        from backend.services import optimization_service

        return dict(optimization_service.get_search_space(run_id).get("base_parameters") or {})
    result = dict(detail.get("variant_results", {}).get(variant) or {})
    parameters = dict(result.get("recommended", {}).get("parameters") or {})
    if not parameters:
        raise ToolError(f"找不到 {variant} 的最终参数")
    return parameters


def tool_cost_stress(state: dict[str, Any], run_id: str, variant: str = "baseline", multiplier: float = 2.0, **_: Any) -> dict[str, Any]:
    """Same rules and period, costs scaled up: does the edge survive worse execution?"""
    run_info = state.get("runs", {}).get(run_id)
    if not run_info:
        raise ToolError("只能对本次会话创建的 run 做成本压力测试")
    factor = float(multiplier)
    if not 1.0 < factor <= 5.0:
        raise ToolError("成本倍数需要在 1～5 之间，例如 2 表示手续费和滑点都加倍")
    detail, config = _run_paths(run_id)
    parameters = _version_parameters(run_id, variant, detail)
    consume_experiment(state)
    rate = float(config.get("rate", 0.000045))
    slippage = float(config.get("slippage", 0.001))
    stressed = run_isolated("backtest", {
        "strategy_name": f"{run_info['strategy_name']}_成本x{factor:g}",
        "strategy_code": str(detail.get("strategy_code") or ""),
        "parameters": parameters,
        "config": {
            "vt_symbol": run_info["vt_symbol"], "interval": run_info["interval"],
            "start_date": config.get("start_date"), "end_date": config.get("end_date"),
            "rate": rate * factor, "slippage": slippage * factor,
        },
    }, DEFAULT_TIMEOUT_SECONDS)
    daily_results, trades = _variant_rows(run_id, variant)
    original = summarize_backtest({}, daily_results, trades)
    kept = (
        round(stressed["summary"]["unit_return_pct"] / original["unit_return_pct"], 3)
        if original["unit_return_pct"] > 0 else None
    )
    return {
        "run_id": run_id,
        "variant": variant,
        "multiplier": factor,
        "costs": {"rate": [rate, rate * factor], "slippage": [slippage, slippage * factor]},
        "original": original,
        "stressed": stressed["summary"],
        "return_kept_ratio": kept,
        "experiments_left": MAX_EXPERIMENTS - int(state["experiments_used"]),
    }


def tool_evaluate_holdout(state: dict[str, Any], run_id: str, variant: str = "baseline", **_: Any) -> dict[str, Any]:
    if state.get("holdout_used"):
        raise ToolError("测试集已经评估过一次，不能再次评估；请直接写报告")
    run_info = state.get("runs", {}).get(run_id)
    if not run_info:
        raise ToolError("只能评估本次会话创建的 run")
    detail, config = _run_paths(run_id)
    parameters = _version_parameters(run_id, variant, detail)
    window = research_window(state, run_info["vt_symbol"], run_info["interval"])
    state["holdout_used"] = True
    full = run_isolated("backtest", {
        "strategy_name": f"{run_info['strategy_name']}_全区间",
        "strategy_code": str(detail.get("strategy_code") or ""),
        "parameters": parameters,
        "config": {
            "vt_symbol": run_info["vt_symbol"], "interval": run_info["interval"],
            "start_date": config.get("start_date") or window["data_start"], "end_date": window["holdout_end"],
            "rate": config.get("rate", 0.000045), "slippage": config.get("slippage", 0.001),
            "research_end": window["research_end"],
        },
        "return_rows": True,
    }, LONG_TIMEOUT_SECONDS)
    state.setdefault("runs", {})[full["run_id"]] = {**run_info, "strategy_name": full["strategy_name"]}
    state["evaluated"] = {"run_id": full["run_id"], "source_run_id": run_id, "variant": variant}
    boundary = window["holdout_start"]
    research_days, holdout_days = split_at(full["daily_results"], boundary, "date")
    research_trades, holdout_trades = split_at(full["trades"], boundary, "datetime")
    notes = ["研究期和测试集来自同一次连续回测，测试集开头沿用研究期末的指标和持仓"]
    if len(holdout_trades) < MIN_HOLDOUT_TRADES:
        notes.append(f"测试集只有 {len(holdout_trades)} 笔成交，样本太少，测试集结论不可靠，报告里必须写明")
    return {
        "run_id": full["run_id"],
        "source_run_id": run_id,
        "variant": variant,
        "parameters": parameters,
        "holdout_start": boundary,
        "holdout_months": window.get("holdout_months", HOLDOUT_MONTHS),
        "research": summarize_backtest({}, research_days, research_trades),
        "holdout": summarize_backtest({}, holdout_days, holdout_trades),
        "notes": notes,
        "locked": "规则已锁定，不能再回测或优化。结论为推荐或观察时可以用 add_to_pool 把这个全区间版本入池（之后仍可做只用研究期的热力图和滚动优化），然后 finish",
    }


def tool_propose_plan(state: dict[str, Any], **plan: Any) -> dict[str, Any]:
    # Only reached after the user pressed "确认执行"; a rejection never calls the handler.
    state["plan_approved"] = True
    state["plan"] = plan
    return {"approved": True, "next": "用户已确认计划，按计划执行，完成后 finish"}


def tool_list_pool_items(state: dict[str, Any], vt_symbol: str = "", **_: Any) -> dict[str, Any]:
    from backend.services import pool_service

    items = []
    for item in pool_service.list_pool_items(vt_symbol=vt_symbol or None, limit=200):
        pool_item_id = str(item.get("pool_item_id"))
        try:
            research_end = _snapshot_research_end(pool_service.get_pool_item_detail(pool_item_id))
        except FileNotFoundError:
            research_end = ""
        items.append({
            "pool_item_id": pool_item_id,
            "name": item.get("display_name") or item.get("strategy_name"),
            "vt_symbol": item.get("vt_symbol"),
            "entered": str(item.get("created_at") or "")[:10],
            "research_end": research_end,
            "from_this_session": pool_item_id in state.get("pool_items", {}),
        })
    return {"count": len(items), "items": items}


def tool_analyze_pool_item(state: dict[str, Any], pool_item_id: str, rerun: bool = True, **_: Any) -> dict[str, Any]:
    """Rerun a pooled strategy to today and compare its record before and after the research end."""
    from backend.services import pool_service

    rerun_end = ""
    if rerun:
        rerun_end = run_isolated("pool_rerun", {"pool_item_id": pool_item_id}, LONG_TIMEOUT_SECONDS)["rerun_end"]
    detail = pool_service.get_pool_item_detail(pool_item_id)
    item = dict(detail.get("pool_item") or {})
    boundary = _snapshot_research_end(detail)
    daily = list(dict(detail.get("daily_results") or {}).get("data") or [])
    trades = list(dict(detail.get("trades") or {}).get("data") or [])
    after_start = (date.fromisoformat(boundary) + timedelta(days=1)).isoformat() if boundary else "9999-12-31"
    before_days, after_days = split_at(daily, after_start, "date")
    before_trades, after_trades = split_at(trades, after_start, "datetime")
    before = summarize_backtest({}, before_days, before_trades)
    after = summarize_backtest({}, after_days, after_trades)
    months = max(1, len(before_days) / 21)
    notes = []
    if not after_days:
        notes.append("研究截止日之后还没有数据，无法判断样本外表现")
    elif len(after_trades) < MIN_HOLDOUT_TRADES:
        notes.append(f"样本外只有 {len(after_trades)} 笔成交，结论不可靠")
    return {
        "pool_item_id": pool_item_id,
        "name": item.get("display_name") or item.get("strategy_name"),
        "vt_symbol": item.get("vt_symbol"),
        "research_end": boundary,
        "rerun_end": rerun_end,
        "in_sample": before,
        "out_of_sample": after,
        "in_sample_trades_per_month": round(len(before_trades) / months, 2),
        "out_of_sample_trades_per_month": round(len(after_trades) / max(1, len(after_days) / 21), 2) if after_days else None,
        "out_of_sample_monthly": detail_view("monthly", after_days, after_trades)["monthly_unit_return_pct"] if after_days else {},
        "notes": notes,
    }


def tool_list_portfolios(state: dict[str, Any], **_: Any) -> dict[str, Any]:
    from backend.services import portfolio_service

    items = []
    for item in portfolio_service.list_portfolios():
        metrics = dict(item.get("metrics") or {})
        items.append({
            "portfolio_id": item.get("portfolio_id"),
            "name": item.get("name"),
            "metrics": {key: metrics.get(key) for key in ("total_return", "sharpe", "max_drawdown", "trading_days") if key in metrics},
            "stale_sources": item.get("stale_source_count"),
        })
    return {"count": len(items), "items": items}


def _portfolio_summary(detail: dict[str, Any]) -> dict[str, Any]:
    portfolio = dict(detail.get("portfolio") or {})
    snapshot = dict(detail.get("snapshot") or {})
    metrics = dict(snapshot.get("metrics") or {})
    # Portfolio snapshots store daily rows as a plain list (pool snapshots wrap them in {"data": ...}).
    raw_rows = snapshot.get("daily_results") or []
    rows = list(raw_rows.get("data") or []) if isinstance(raw_rows, dict) else list(raw_rows)
    monthly: dict[str, float] = defaultdict(float)
    for row in rows:
        monthly[str(row.get("date") or "")[:7]] += _number(row.get("daily_return")) or 0.0
    keep_component = ("pool_item_id", "strategy_name", "vt_symbol", "weight", "effective_weight", "total_return", "weighted_contribution", "max_drawdown", "cash_ratio")
    return {
        "portfolio_id": portfolio.get("portfolio_id"),
        "name": portfolio.get("name"),
        "period": f"{rows[0].get('date')}～{rows[-1].get('date')}" if rows else "",
        "metrics": {key: metrics.get(key) for key in ("total_return", "annual_return", "max_drawdown", "sharpe", "calmar", "trade_count", "average_cash_weight") if key in metrics},
        "components": [{key: component[key] for key in keep_component if key in component} for component in snapshot.get("components") or []],
        "recent_monthly_return_pct": {month: round(value, 3) for month, value in sorted(monthly.items())[-12:]},
        "stale_sources": detail.get("stale_pool_item_ids") or [],
    }


def tool_create_portfolio(state: dict[str, Any], name: str, components: list[dict[str, Any]], description: str = "", **_: Any) -> dict[str, Any]:
    from backend.services import portfolio_service

    cleaned = [{"pool_item_id": str(item.get("pool_item_id")), "weight": float(item.get("weight") or 1.0)} for item in components or []]
    if len(cleaned) < 2:
        raise ToolError("组合至少需要 2 个策略池快照")
    detail = portfolio_service.create_portfolio({
        "name": name[:80],
        "description": (description or "研究助手创建")[:1000],
        # Same default as the workbench form; returns are unit-position, so this only scales P&L figures.
        "virtual_capital": 1_000_000.0,
        "components": cleaned,
    })
    return _portfolio_summary(detail)


def tool_analyze_portfolio(state: dict[str, Any], portfolio_id: str, refresh: bool = False, **_: Any) -> dict[str, Any]:
    from backend.services import portfolio_service

    detail = portfolio_service.refresh_portfolio(portfolio_id) if refresh else portfolio_service.get_portfolio_detail(portfolio_id)
    return _portfolio_summary(detail)


def tool_finish(state: dict[str, Any], report: str, verdict: str, **_: Any) -> dict[str, Any]:
    state["finished"] = True
    return {"verdict": verdict, "report": report}


HANDLERS: dict[str, Callable[..., dict[str, Any]]] = {
    "list_symbols": tool_list_symbols,
    "check_data": tool_check_data,
    "download_data": tool_download_data,
    "generate_strategy": tool_generate_strategy,
    "backtest_strategy": tool_backtest_strategy,
    "get_backtest_details": tool_get_backtest_details,
    "get_parameters": tool_get_parameters,
    "run_optimization": tool_run_optimization,
    "add_to_pool": tool_add_to_pool,
    "run_parameter_heatmap": tool_run_parameter_heatmap,
    "run_walk_forward": tool_run_walk_forward,
    "evaluate_holdout": tool_evaluate_holdout,
    "cost_stress": tool_cost_stress,
    "list_pool_items": tool_list_pool_items,
    "analyze_pool_item": tool_analyze_pool_item,
    "list_portfolios": tool_list_portfolios,
    "create_portfolio": tool_create_portfolio,
    "analyze_portfolio": tool_analyze_portfolio,
    "propose_plan": tool_propose_plan,
    "list_documents": tool_list_documents,
    "read_document": tool_read_document,
    "finish": tool_finish,
}


def ui_hint(name: str, result: dict[str, Any]) -> dict[str, Any] | None:
    """Where the workbench should navigate to show what the tool just did."""
    if name in {"backtest_strategy", "run_optimization", "evaluate_holdout"} and result.get("run_id"):
        return {"page": "optimize", "run_id": result["run_id"]}
    if name == "analyze_pool_item" and result.get("pool_item_id"):
        return {"page": "research", "pool_item_id": result["pool_item_id"]}
    if name in {"create_portfolio", "analyze_portfolio"} and result.get("portfolio_id"):
        return {"page": "portfolio", "portfolio_id": result["portfolio_id"]}
    if name == "add_to_pool" and result.get("pool_item_id"):
        return {"page": "pool", "pool_item_id": result["pool_item_id"]}
    if name in {"run_parameter_heatmap", "run_walk_forward"} and result.get("pool_item_id"):
        return {"page": "research", "pool_item_id": result["pool_item_id"]}
    return None


def execute_tool(name: str, arguments: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    handler = HANDLERS.get(name)
    if handler is None:
        raise ToolError(f"没有这个工具：{name}")
    if state.get("plan_mode") and not state.get("plan_approved") and name not in PLANNING_TOOLS:
        raise ToolError("规划模式：研究计划确认前只能查看数据（list_symbols / check_data），请先和用户确认需求，再用 propose_plan 提交计划")
    if state.get("holdout_used") and name in LOCKED_AFTER_HOLDOUT:
        raise ToolError("测试集已经评估，规则已锁定：本次研究不能再回测或优化。请如实写报告；要试新想法请让用户开始新的研究")
    return handler(state, **arguments)


# ---------------------------------------------------------------------------
# Tool schemas for the model
# ---------------------------------------------------------------------------

def _schema(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": properties, "required": required,
    }}}


_RANGES = {
    "type": "object",
    "description": "参数名 → {low, high, step}，只填要搜索的参数",
    "additionalProperties": {
        "type": "object",
        "properties": {"low": {"type": "number"}, "high": {"type": "number"}, "step": {"type": "number"}},
        "required": ["low", "high", "step"],
    },
}
_STR = {"type": "string"}

TOOL_SCHEMAS: list[dict[str, Any]] = [
    _schema("list_symbols", "列出本地已有行情的标的、周期和起止日期。", {}, []),
    _schema("check_data", f"检查某标的本地行情，并确定本会话的研究期和留出的测试集（默认最近 {HOLDOUT_MONTHS} 个月）。研究前必须先调用；同一标的第一次调用后划分就固定了。",
            {"vt_symbol": {**_STR, "description": "如 511380.SSE"}, "interval": {**_STR, "description": "1m；日线级长周期策略用 1d"},
             "holdout_months": {"type": "integer", "description": f"测试集长度（月），默认 {HOLDOUT_MONTHS}；用户指定或策略很低频时可以设长一些"}},
            ["vt_symbol"]),
    _schema("download_data", "从 RQData 下载行情写入本地库（需要用户确认）。起始日期可以早到标的上市日；长周期策略要把预热所需的历史一起下载。",
            {"vt_symbol": _STR, "interval": _STR, "start_date": _STR, "end_date": _STR}, ["vt_symbol", "start_date", "end_date"]),
    _schema("generate_strategy", "用平台的策略生成器把中文策略想法写成 vn.py CTA 代码，不会回测。",
            {"idea": {**_STR, "description": "完整的中文策略描述：标的、周期、入场、出场、止损"}}, ["idea"]),
    _schema("backtest_strategy",
            "回测一份完整的 vn.py CTA 策略代码，创建 run。结束日期会被自动限制在研究期内。"
            "代码要求：继承 CtaTemplate；开仓数量只用 self.fixed_size；不访问文件、网络、数据库。消耗 1 次回测预算。",
            {"strategy_name": _STR, "strategy_code": _STR, "vt_symbol": _STR, "interval": _STR,
             "start_date": _STR, "end_date": _STR,
             "parameters": {"type": "object", "description": "覆盖代码里的参数默认值，可省略"},
             "rate": {"type": "number", "description": "手续费率，默认 0.000045"},
             "slippage": {"type": "number", "description": "滑点（价格），默认 0.001"}},
            ["strategy_name", "strategy_code", "vt_symbol"]),
    _schema("get_backtest_details", "读取某个 run 的细节：monthly 月度收益、extreme_days 最好/最差交易日、trades 成交结构。",
            {"run_id": _STR, "aspect": {"type": "string", "enum": ["monthly", "extreme_days", "trades"]},
             "variant": {**_STR, "description": "baseline 或优化后的 variant，默认 baseline"}}, ["run_id", "aspect"]),
    _schema("get_parameters", "列出 run 的可优化参数及默认值；ai_suggest=true 时附带 AI 建议范围。",
            {"run_id": _STR, "ai_suggest": {"type": "boolean"}}, ["run_id"]),
    _schema("run_optimization", f"对 run 做网格参数优化（最多 {MAX_GRID_CANDIDATES} 组），返回最优参数、前 5 名和正分比例。消耗 1 次回测预算。",
            {"run_id": _STR, "parameter_ranges": _RANGES, "objective": {"type": "string", "enum": ["sharpe", "excess_return"]}},
            ["run_id", "parameter_ranges"]),
    _schema("add_to_pool", "把 run 的某个版本加入策略池（需要用户确认）。测试集评估后只能入池评估过的全区间版本；入池后可以做热力图和滚动优化。结论为放弃的策略不要入池。",
            {"run_id": _STR, "variant": _STR, "note": _STR}, ["run_id"]),
    _schema("list_pool_items", "列出策略池里已入池的策略（包括以前入池的），可按标的过滤。", {"vt_symbol": _STR}, []),
    _schema("analyze_pool_item", "分析一个已入池策略：先重跑到最新数据，再按研究截止日拆成样本内和样本外两段，比较收益、Sharpe、回撤、成交频率，并给出样本外月度收益，用来判断入池后是否失效。",
            {"pool_item_id": _STR, "rerun": {"type": "boolean", "description": "是否先重跑到今天，默认 true"}}, ["pool_item_id"]),
    _schema("list_portfolios", "列出已有的虚拟组合及其收益、Sharpe、回撤。", {}, []),
    _schema("create_portfolio", "用策略池快照按相对权重创建虚拟组合（需要用户确认），返回组合表现和各成分贡献。",
            {"name": _STR, "description": _STR,
             "components": {"type": "array", "items": {"type": "object", "properties": {"pool_item_id": _STR, "weight": {"type": "number"}}, "required": ["pool_item_id"]}}},
            ["name", "components"]),
    _schema("analyze_portfolio", "读取一个虚拟组合的表现、成分贡献和最近 12 个月月度收益；refresh=true 时先用成分的最新曲线重算。",
            {"portfolio_id": _STR, "refresh": {"type": "boolean"}}, ["portfolio_id"]),
    _schema("run_parameter_heatmap", "对策略池快照做双参数稳定性热力图（最多 100 组），只用研究截止日之前的数据。消耗 1 次回测预算。",
            {"pool_item_id": _STR, "x_parameter": _STR, "y_parameter": _STR, "parameter_ranges": _RANGES,
             "objective": {"type": "string", "enum": ["sharpe", "excess_return"]}},
            ["pool_item_id", "x_parameter", "y_parameter", "parameter_ranges"]),
    _schema("run_walk_forward", "对策略池快照做滚动优化样本外检验（每窗口最多 100 组，测试窗 6 个月），只用研究截止日之前的数据。消耗 1 次回测预算。",
            {"pool_item_id": _STR, "parameter_ranges": _RANGES, "training_months": {"type": "integer"}},
            ["pool_item_id", "parameter_ranges"]),
    _schema("cost_stress", "成本压力测试：同样的规则、参数和研究期，把手续费和滑点乘以 multiplier 再回测，看收益保留多少。不改变规则，测试集评估后也可以用。消耗 1 次回测预算。",
            {"run_id": _STR, "variant": {**_STR, "description": "baseline 或优化后的 variant"}, "multiplier": {"type": "number", "description": "成本倍数，默认 2"}},
            ["run_id"]),
    _schema("evaluate_holdout", "规则定稿后，用 run 某个版本的最终参数跑一次包含测试集的连续回测，分别给出研究期和测试集的表现。每次研究只能调用一次，之后规则锁定。",
            {"run_id": _STR, "variant": {**_STR, "description": "baseline 或优化后的 variant，默认 baseline"}}, ["run_id"]),
    _schema("list_documents", "列出用户上传的文档（论文、研报、笔记）和平台里的策略描述文本。", {}, []),
    _schema("read_document", "读取一个文档的文字。PDF 按页读取，每次约 2 万字，内容没读完时用 start_page 继续。",
            {"name": {**_STR, "description": "list_documents 返回的 name"}, "start_page": {"type": "integer"}}, ["name"]),
    _schema("propose_plan", "规划模式下提交研究计划，由用户确认后才能执行回测等操作。需求还不清楚时先用文字提问，不要急着提交。",
            {"goal": {**_STR, "description": "一句话研究目标"},
             "vt_symbol": _STR, "interval": _STR,
             "strategy": {**_STR, "description": "策略规则：入场、出场、止损、周期合成方式"},
             "steps": {"type": "array", "items": _STR, "description": "按顺序要做的步骤"},
             "budget": {**_STR, "description": "预计回测/优化次数和网格规模"},
             "assumptions": {"type": "array", "items": _STR, "description": "替用户做的默认假设"}},
            ["goal", "vt_symbol", "strategy", "steps"]),
    _schema("finish", "结束研究并提交报告。",
            {"report": {**_STR, "description": "中文 Markdown 研究报告"},
             "verdict": {"type": "string", "enum": ["推荐", "观察", "放弃"]}},
            ["report", "verdict"]),
]


def compact_json(value: Any, limit: int = 8000) -> str:
    text = json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + "…（已截断）"
