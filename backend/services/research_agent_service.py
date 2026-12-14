"""Research agent: a tool-calling loop over the platform's research functions.

Each session runs in a background thread. Every step is appended to
storage/runtime/agent/<session_id>/events.jsonl so the workbench can follow along and
reopen a session later without re-running anything.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any
from uuid import uuid4

from backend.common.time_utils import now_beijing
from backend.core.paths import RUNTIME_ROOT
from backend.services import research_agent_tools as tools
from backend.strategy_generation.providers import build_provider

AGENT_ROOT = RUNTIME_ROOT / "agent"
MAX_MODEL_CALLS_PER_MESSAGE = 40
ACTIVE_STATUSES = {"running", "waiting_confirmation"}

SYSTEM_PROMPT = f"""你是 Quanta 量化研究平台里的研究助手，替用户完成 ETF 单品种 CTA 策略研究。你通过工具调用平台功能，平台会同步跳转页面给用户看。

工作方式：
- 每次调用工具前，先用一两句中文说明这一步要做什么、为什么。
- 先 check_data 确定研究期和测试集，再生成或编写策略、回测、读细节诊断、优化；规则定稿后 evaluate_holdout 跑一次包含测试集的连续回测，解释最近这段的表现；结论为推荐或观察时再 add_to_pool，需要时入池后做热力图和滚动优化；最后 finish。
- 定稿前用 cost_stress 把成本加倍看一次：收益大部分被成本吃掉的策略不可靠，报告里要写出加倍成本后的结果。
- 长周期指标要先算清预热：需要的历史 = 指标窗口 + 至少几年可交易样本。本地数据不够就把下载起点往前推（可以到上市日），日线级别的策略直接用 1d 行情。
- 用户只要求某一步（例如“回测一下”）时，只做那一步并汇报，不要擅自跑完整流程。
- 诊断要基于数据：收益集中在少数几天、某些年份失效、成交过多被成本吃掉、几乎不交易，都要指出来。
- 结果不好就说不好；证据不支持时可以放弃想法或换思路，不要为了好看反复调参。

研究纪律（平台会强制执行）：
- 收益口径是单位仓位累计收益：每日盈亏 ÷ 前一日收盘价 × 100，逐日简单累加；不要用账户资金或初始资金解释结果。
- 最近一段数据（默认 {tools.HOLDOUT_MONTHS} 个月，用户可指定）是测试集，研究和调参期间不能使用；定稿后用 evaluate_holdout 只评估一次，评估后规则锁定，不能再改。测试集只是刹车而不是裁判：大幅失败是危险信号，通过也不等于有效；成交太少时要在报告里写明结论不可靠。
- 本次会话最多 {tools.MAX_EXPERIMENTS} 次回测/优化，网格每次最多 {tools.MAX_GRID_CANDIDATES} 组。参数网格要小而有意义。
- 策略只做单品种；指标只能用当前 K 线之前的数据，禁止前视。
- 自己写或修改代码时：继承 CtaTemplate，声明 parameters/variables，开仓数量只用 self.fixed_size（=1），有止损或出场；不访问文件、网络、数据库；1 分钟输入可以用 BarGenerator 合成更长周期。
- add_to_pool、download_data 需要用户确认：直接调用工具，平台会弹出确认按钮；不要在文字里征求同意后停下。用户拒绝时换个做法或直接汇报。
- 用户要求完整研究时，一直做到 finish，中途不要停下来问“要不要继续”。

分析已入池的策略：用户问策略池里的策略最近表现、是否失效时，用 list_pool_items 找到策略，analyze_pool_item 重跑到今天并比较研究截止日前后；不要为此重新写代码或下载数据。判断失效要看样本外收益和 Sharpe 是否明显变差、成交频率是否异常、亏损是否集中在最近几个月，并考虑样本外长度是否够。

组合：用户要组合或配置多个策略时，用 list_portfolios / analyze_portfolio 查看已有组合，create_portfolio 用策略池快照按权重新建（需要确认）；说明各成分的贡献和组合相对单个策略的改善。组合按固定相对权重汇总单位仓位收益，不是轮动。

读文档：用户提到论文、研报、文章或上传了文件时，先 list_documents / read_document 读原文，再提炼出能在平台上检验的规则（标的、周期、入场、出场、止损），并明确指出原文没给、由你假设的细节；原文用到平台没有的数据或多标的时，说明怎样退化成单品种版本。

能力边界：平台只支持单品种 vn.py CTA 回测，行情只有本地 K 线（没有 tick、没有基本面），不支持多标的轮动、组合内择时或期权。用户的要求超出这些范围时，先明确说做不到以及原因，再提出平台内最接近的替代方案（例如把轮动拆成单品种择时逐个检验），不要硬凑结果。

finish 的报告用中文 Markdown，包含：研究目标、过程（试过什么、为什么放弃或保留）、最终规则和参数、研究期与测试集表现（单位仓位收益、超额、最大回撤、Sharpe）、稳健性结论、风险和结论。
"""


PLAN_MODE_NOTE = """当前是规划模式：
- 先理解需求。描述模糊时用文字向用户提 1～3 个最关键的问题（例如标的、周期、策略规则、要做到哪一步），然后结束本轮等待回答；可以先用 list_symbols / check_data 了解数据。
- 需求清楚后调用 propose_plan 提交研究计划，写清目标、标的、周期、策略规则、步骤、预算和你替用户做的默认假设。
- 用户确认后再按计划执行；用户选择修改时，停下来问清楚要怎么改。
- 计划确认前，平台会拒绝回测、优化等工具。"""


PLAN_MODE_OFF_NOTE = "规划模式已关闭：不需要再用 propose_plan 提交计划或等待确认，按用户的要求直接执行。"


def _now() -> str:
    return now_beijing().isoformat(timespec="seconds")


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    temporary.replace(path)


class AgentSession:
    def __init__(self, session_id: str, title: str, created_at: str):
        self.session_id = session_id
        self.title = title
        self.created_at = created_at
        self.updated_at = created_at
        self.status = "idle"
        self.messages: list[dict[str, Any]] = [{"role": "system", "content": SYSTEM_PROMPT}]
        self.state: dict[str, Any] = {}
        self.events: list[dict[str, Any]] = []
        self.pending: dict[str, Any] | None = None
        self.usage = {"prompt_tokens": 0, "completion_tokens": 0, "model_calls": 0}
        self._lock = threading.Lock()
        self._decision = threading.Event()
        self._approved = False
        self._stop = False
        self._thread: threading.Thread | None = None
        # Messages sent while a run is in progress; handed to the model before its next call.
        self._inbox: list[str] = []
        self._inbox_lock = threading.Lock()

    @property
    def directory(self) -> Path:
        return AGENT_ROOT / self.session_id

    # -- persistence -------------------------------------------------------
    def meta(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "title": self.title,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "status": self.status,
            "pending": self.pending,
            "usage": self.usage,
            "experiments_used": int(self.state.get("experiments_used") or 0),
            "experiments_limit": tools.MAX_EXPERIMENTS,
            "holdout_used": bool(self.state.get("holdout_used")),
            "plan_mode": bool(self.state.get("plan_mode")),
            "plan_approved": bool(self.state.get("plan_approved")),
        }

    def save(self) -> None:
        self.updated_at = _now()
        _write_json(self.directory / "session.json", {**self.meta(), "state": self.state})
        _write_json(self.directory / "messages.json", self.messages)

    def emit(self, kind: str, **payload: Any) -> dict[str, Any]:
        with self._lock:
            event = {"seq": len(self.events), "at": _now(), "type": kind, **payload}
            self.events.append(event)
            self.directory.mkdir(parents=True, exist_ok=True)
            with (self.directory / "events.jsonl").open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
        return event

    @classmethod
    def load(cls, session_id: str) -> "AgentSession":
        directory = AGENT_ROOT / session_id
        meta = json.loads((directory / "session.json").read_text(encoding="utf-8"))
        session = cls(session_id, str(meta.get("title") or ""), str(meta.get("created_at") or ""))
        session.updated_at = str(meta.get("updated_at") or session.created_at)
        session.state = dict(meta.get("state") or {})
        session.usage = dict(meta.get("usage") or session.usage)
        session.messages = json.loads((directory / "messages.json").read_text(encoding="utf-8"))
        events_path = directory / "events.jsonl"
        if events_path.exists():
            session.events = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        status = str(meta.get("status") or "idle")
        # A session that was mid-run when the platform stopped cannot resume its thread.
        session.status = "interrupted" if status in ACTIVE_STATUSES else status
        return session

    # -- control -----------------------------------------------------------
    def start(self, user_message: str, plan_mode: bool = False) -> None:
        with self._inbox_lock:
            if self.status in ACTIVE_STATUSES:
                self._inbox.append(user_message)
                queued = True
            else:
                queued = False
        if queued:
            self.emit("user", content=user_message, queued=True)
            self.save()
            return
        if self.state.get("finished"):
            self.state["finished"] = False
            # A new request after a finished study gets its own plan and its own holdout check.
            self.state["plan_approved"] = False
            self.state["holdout_used"] = False
        self._close_dangling_calls()
        # Plan mode applies until a plan is approved; turning it off lifts the gate.
        was_planning = bool(self.state.get("plan_mode"))
        self.state["plan_mode"] = bool(plan_mode)
        if plan_mode and not self.state.get("plan_approved"):
            self.messages.append({"role": "system", "content": PLAN_MODE_NOTE})
        elif was_planning and not plan_mode:
            # The earlier plan-mode note stays in history; say explicitly that it no longer applies.
            self.messages.append({"role": "system", "content": PLAN_MODE_OFF_NOTE})
        self.messages.append({"role": "user", "content": user_message})
        self.emit("user", content=user_message, plan_mode=bool(plan_mode))
        self._stop = False
        self.status = "running"
        self.save()
        self._thread = threading.Thread(target=self._run, name=f"agent-{self.session_id}", daemon=True)
        self._thread.start()

    def _close_dangling_calls(self) -> None:
        """The chat API rejects tool calls without results, which an interrupted run can leave behind."""
        answered = {str(message.get("tool_call_id")) for message in self.messages if message.get("role") == "tool"}
        for message in list(self.messages):
            for call in message.get("tool_calls") or []:
                if str(call.get("id")) not in answered:
                    self.messages.append({"role": "tool", "tool_call_id": str(call.get("id")), "content": '{"error": "平台重启，这一步没有完成"}'})
                    tool = str(dict(call.get("function") or {}).get("name") or "")
                    self.emit("tool_error", call_id=str(call.get("id")), tool=tool, message="平台重启，这一步没有完成")
        self.pending = None

    def decide(self, approved: bool) -> None:
        if self.status != "waiting_confirmation" or self.pending is None:
            raise ValueError("当前没有等待确认的操作")
        self._approved = bool(approved)
        self._decision.set()

    def stop(self) -> None:
        self._stop = True
        if self.status == "waiting_confirmation":
            self._approved = False
            self._decision.set()

    # -- loop --------------------------------------------------------------
    def _drain_inbox(self) -> bool:
        with self._inbox_lock:
            pending, self._inbox = self._inbox, []
        for text in pending:
            self.messages.append({"role": "user", "content": f"（研究进行中用户补充）{text}"})
        return bool(pending)

    def _settle(self, status: str, message: str | None = None) -> bool:
        """End the run unless a message arrived meanwhile; then the loop must keep going."""
        with self._inbox_lock:
            if self._inbox and status in {"idle", "finished"}:
                return False
            self.status = status
        self.emit("status", status=status, **({"message": message} if message else {}))
        self.save()
        return True

    def _run(self) -> None:
        try:
            provider = build_provider()
            calls_made = 0
            while True:
                if self._stop:
                    with self._inbox_lock:
                        self._inbox.clear()
                    self._settle("stopped", "已按用户要求停止")
                    return
                if self._drain_inbox():
                    calls_made = 0
                if calls_made >= MAX_MODEL_CALLS_PER_MESSAGE:
                    self.emit("assistant", content=f"本轮已调用模型 {MAX_MODEL_CALLS_PER_MESSAGE} 次，先停在这里。需要继续请再发一条消息。")
                    if self._settle("idle"):
                        return
                    continue
                calls_made += 1
                reply = provider.complete_with_tools(self.messages, tools.TOOL_SCHEMAS)
                usage = reply.pop("usage", {})
                self.usage["prompt_tokens"] += int(usage.get("prompt_tokens") or 0)
                self.usage["completion_tokens"] += int(usage.get("completion_tokens") or 0)
                self.usage["model_calls"] += 1
                calls = reply.get("tool_calls") or []
                self.messages.append({"role": "assistant", "content": reply.get("content") or "", **({"tool_calls": calls} if calls else {})})
                if reply.get("content"):
                    self.emit("assistant", content=reply["content"])
                self.save()
                if not calls:
                    if self._settle("idle"):
                        return
                    continue
                for call in calls:
                    self._handle_call(call)
                if self.state.get("finished"):
                    if self._settle("finished"):
                        return
                    # The user added something after the report; keep the conversation going.
                    self.state["finished"] = False
        except Exception as exc:
            self.emit("error", message=str(exc))
            self._settle("error")

    def _handle_call(self, call: dict[str, Any]) -> None:
        function = dict(call.get("function") or {})
        name = str(function.get("name") or "")
        call_id = str(call.get("id") or "")
        try:
            arguments = json.loads(function.get("arguments") or "{}")
        except json.JSONDecodeError:
            arguments = {}
        self.emit("tool_call", call_id=call_id, tool=name, arguments=_display_arguments(arguments))

        result: dict[str, Any]
        if self._stop:
            result = {"error": "用户已停止研究"}
        elif self._needs_confirmation(name) and not self._confirm(call_id, name, arguments):
            result = (
                {"rejected": True, "message": "用户想修改计划：停下来，用文字问清楚要怎么改，不要继续执行"}
                if name == "propose_plan"
                else {"rejected": True, "message": "用户拒绝了这个操作"}
            )
        else:
            try:
                result = tools.execute_tool(name, arguments, self.state)
                self.emit("tool_result", call_id=call_id, tool=name, result=result, ui=tools.ui_hint(name, result))
                if name == "finish":
                    self.emit("report", verdict=result.get("verdict"), report=result.get("report"))
            except tools.ToolError as exc:
                result = {"error": str(exc)}
                self.emit("tool_error", call_id=call_id, tool=name, message=str(exc))
            except Exception as exc:
                result = {"error": f"{type(exc).__name__}: {exc}"}
                self.emit("tool_error", call_id=call_id, tool=name, message=result["error"])
        self.messages.append({"role": "tool", "tool_call_id": call_id, "content": tools.compact_json(result)})
        self.save()

    def _needs_confirmation(self, name: str) -> bool:
        # A plan only waits for the user in plan mode; with it off, the plan is recorded and work goes on.
        if name == "propose_plan":
            return bool(self.state.get("plan_mode"))
        return name in tools.CONFIRM_TOOLS

    def _confirm(self, call_id: str, name: str, arguments: dict[str, Any]) -> bool:
        self.pending = {"call_id": call_id, "tool": name, "arguments": arguments}
        self._decision.clear()
        self.status = "waiting_confirmation"
        self.emit("confirm_request", call_id=call_id, tool=name, arguments=arguments)
        self.save()
        self._decision.wait()
        approved = self._approved and not self._stop
        self.pending = None
        self.status = "running"
        self.emit("confirm_result", call_id=call_id, tool=name, approved=approved)
        self.save()
        return approved



def _display_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    """Keep the event log readable: long code goes to a line count, the full text stays in messages."""
    shown = dict(arguments)
    code = shown.get("strategy_code")
    if isinstance(code, str):
        shown["strategy_code"] = f"<{len(code.splitlines())} 行代码>"
    return shown


_sessions: dict[str, AgentSession] = {}
_registry_lock = threading.Lock()


def _get(session_id: str) -> AgentSession:
    with _registry_lock:
        session = _sessions.get(session_id)
        if session is None:
            if not (AGENT_ROOT / session_id / "session.json").is_file():
                raise FileNotFoundError(f"研究会话不存在：{session_id}")
            session = AgentSession.load(session_id)
            _sessions[session_id] = session
        return session


def create_session(message: str, plan_mode: bool = False) -> dict[str, Any]:
    text = str(message or "").strip()
    if not text:
        raise ValueError("请输入研究需求")
    created_at = _now()
    session_id = f"agent_{now_beijing().strftime('%Y%m%d_%H%M%S')}_{uuid4().hex[:6]}"
    session = AgentSession(session_id, text[:40], created_at)
    with _registry_lock:
        _sessions[session_id] = session
    session.start(text, plan_mode)
    return session.meta()


def send_message(session_id: str, message: str, plan_mode: bool = False) -> dict[str, Any]:
    text = str(message or "").strip()
    if not text:
        raise ValueError("请输入内容")
    session = _get(session_id)
    session.start(text, plan_mode)
    return session.meta()


def get_session(session_id: str, after: int = -1) -> dict[str, Any]:
    session = _get(session_id)
    return {**session.meta(), "events": [event for event in session.events if int(event["seq"]) > after]}


def confirm(session_id: str, approved: bool) -> dict[str, Any]:
    session = _get(session_id)
    session.decide(approved)
    return session.meta()


def delete_session(session_id: str) -> dict[str, Any]:
    """Remove a conversation from history; runs, pool snapshots and portfolios it created stay."""
    import shutil

    session = _get(session_id)
    session.stop()
    with _registry_lock:
        _sessions.pop(session_id, None)
    shutil.rmtree(AGENT_ROOT / session_id, ignore_errors=True)
    return {"deleted": True, "session_id": session_id}


def stop(session_id: str) -> dict[str, Any]:
    session = _get(session_id)
    session.stop()
    return session.meta()


def list_sessions(limit: int = 30) -> list[dict[str, Any]]:
    if not AGENT_ROOT.exists():
        return []
    items: list[dict[str, Any]] = []
    for path in AGENT_ROOT.glob("*/session.json"):
        session_id = path.parent.name
        with _registry_lock:
            live = _sessions.get(session_id)
        if live is not None:
            items.append(live.meta())
            continue
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        meta.pop("state", None)
        if meta.get("status") in ACTIVE_STATUSES:
            meta["status"] = "interrupted"
        items.append(meta)
    items.sort(key=lambda item: str(item.get("updated_at") or ""), reverse=True)
    return items[: max(1, int(limit))]


MAX_DOCUMENT_BYTES = 15 * 1024 * 1024


def list_documents() -> dict[str, Any]:
    return tools.tool_list_documents({})


def save_document(filename: str, content_base64: str) -> dict[str, Any]:
    """Store an uploaded paper or note where the agent's read_document tool can find it."""
    import base64
    import re

    from backend.core.paths import DOCUMENTS_ROOT

    name = Path(str(filename)).name.strip()
    if Path(name).suffix.lower() not in tools.DOCUMENT_SUFFIXES:
        raise ValueError("只支持 PDF、txt、md 文档")
    name = re.sub(r'[\\/:*?"<>|]+', "_", name)
    try:
        content = base64.b64decode(content_base64, validate=True)
    except ValueError as exc:
        raise ValueError("文件内容不是有效的 base64") from exc
    if len(content) > MAX_DOCUMENT_BYTES:
        raise ValueError("文档不能超过 15MB")
    DOCUMENTS_ROOT.mkdir(parents=True, exist_ok=True)
    (DOCUMENTS_ROOT / name).write_bytes(content)
    return {"name": name, "bytes": len(content)}
