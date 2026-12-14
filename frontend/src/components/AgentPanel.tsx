import { Fragment, ReactNode, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Button, Input, Modal, Popconfirm, Select, Spin, Switch, Tag, Tooltip, message } from "antd";
import {
  AgentEvent,
  AgentSession,
  confirmAgentAction,
  createAgentSession,
  deleteAgentSession,
  getAgentSession,
  listAgentSessions,
  sendAgentMessage,
  stopAgentSession,
  uploadAgentDocument
} from "../api";

export type AgentUiHint = { page: "optimize" | "pool" | "research" | "portfolio"; run_id?: string; pool_item_id?: string; portfolio_id?: string };
export type AgentActivity = { label: string; detail?: string; heavy?: boolean } | null;

const ACTIVE = new Set(["running", "waiting_confirmation"]);
// Tools that start a platform task with its own progress, shown in the workspace activity bar.
const HEAVY_TOOLS = new Set(["analyze_pool_item", "cost_stress", "backtest_strategy", "run_optimization", "run_parameter_heatmap", "run_walk_forward", "evaluate_holdout", "add_to_pool"]);
const POLL_MS = 1500;
const PLAN_MODE_STORAGE_KEY = "quanta.agent_plan_mode";
const WIDTH_STORAGE_KEY = "quanta.agent_panel_width";
const DEFAULT_WIDTH = 440;
const MIN_WIDTH = 360;

function clampWidth(value: number) {
  const max = Math.max(MIN_WIDTH, Math.min(1100, window.innerWidth - 120));
  return Math.round(Math.min(max, Math.max(MIN_WIDTH, value)));
}

const TOOL_LABELS: Record<string, string> = {
  list_symbols: "查看本地行情",
  check_data: "检查数据并划分测试集",
  download_data: "下载行情",
  generate_strategy: "生成策略代码",
  backtest_strategy: "回测策略",
  get_backtest_details: "读取回测细节",
  get_parameters: "读取可优化参数",
  run_optimization: "参数优化",
  add_to_pool: "加入策略池",
  run_parameter_heatmap: "参数热力图",
  run_walk_forward: "滚动优化检验",
  evaluate_holdout: "测试集评估",
  cost_stress: "成本压力测试",
  list_pool_items: "查看策略池",
  analyze_pool_item: "分析入池策略",
  list_portfolios: "查看组合",
  create_portfolio: "创建组合",
  analyze_portfolio: "分析组合",
  propose_plan: "研究计划",
  list_documents: "查看文档列表",
  read_document: "阅读文档",
  finish: "提交研究报告"
};

const DETAIL_LABELS: Record<string, string> = { monthly: "月度收益", extreme_days: "最好/最差交易日", trades: "成交结构" };

const STATUS_TEXT: Record<string, string> = {
  idle: "等待指令",
  running: "研究中",
  waiting_confirmation: "等待确认",
  finished: "研究完成",
  stopped: "已停止",
  error: "出错",
  interrupted: "已中断"
};

const EXAMPLES = [
  "帮我研究 511380：用 1 分钟数据合成 30 分钟 K 线，做唐奇安通道突破做多 + ATR 止损，完整做完研究并写报告。",
  "看看本地有哪些标的的行情数据。",
  "在 518880 上做一个 RSI 超跌反弹策略，回测并诊断问题，先不用优化。"
];

type Step =
  | { kind: "user" | "assistant"; key: string; text: string; planMode?: boolean; queued?: boolean }
  | { kind: "tool"; key: string; callId: string; tool: string; args: Record<string, any>; startedAt: string; status: "running" | "done" | "error" | "rejected"; result?: any; ui?: AgentUiHint | null; error?: string; confirm?: "pending" | "approved" | "rejected" }
  | { kind: "report"; key: string; verdict: string; report: string }
  | { kind: "notice"; key: string; text: string; tone: "error" | "info" };

function buildSteps(events: AgentEvent[]): Step[] {
  const steps: Step[] = [];
  const tools = new Map<string, Extract<Step, { kind: "tool" }>>();
  for (const event of events) {
    const key = `e${event.seq}`;
    if (event.type === "user") {
      // A new turn means anything still open from the previous one was interrupted.
      for (const step of tools.values()) {
        if (step.status === "running") Object.assign(step, { status: "error", error: "这一步被中断，没有完成" });
      }
    }
    if (event.type === "user" || event.type === "assistant") {
      steps.push({ kind: event.type, key, text: String(event.content || ""), planMode: Boolean(event.plan_mode), queued: Boolean(event.queued) });
    } else if (event.type === "tool_call") {
      const step: Extract<Step, { kind: "tool" }> = { kind: "tool", key, callId: event.call_id, tool: event.tool, args: event.arguments || {}, startedAt: event.at, status: "running" };
      tools.set(event.call_id, step);
      steps.push(step);
    } else if (event.type === "tool_result" || event.type === "tool_error" || event.type === "confirm_request" || event.type === "confirm_result") {
      const step = tools.get(event.call_id);
      if (!step) continue;
      if (event.type === "tool_result") Object.assign(step, { status: "done", result: event.result, ui: event.ui });
      if (event.type === "tool_error") Object.assign(step, { status: "error", error: event.message });
      if (event.type === "confirm_request") step.confirm = "pending";
      if (event.type === "confirm_result") {
        step.confirm = event.approved ? "approved" : "rejected";
        if (!event.approved) step.status = "rejected";
      }
    } else if (event.type === "report") {
      steps.push({ kind: "report", key, verdict: String(event.verdict || ""), report: String(event.report || "") });
    } else if (event.type === "error") {
      steps.push({ kind: "notice", key, text: `出错：${event.message}`, tone: "error" });
    } else if (event.type === "status" && event.message) {
      steps.push({ kind: "notice", key, text: String(event.message), tone: "info" });
    }
  }
  return steps;
}

function pct(value: any, digits = 2) {
  const number = Number(value);
  return Number.isFinite(number) ? `${number >= 0 ? "+" : ""}${number.toFixed(digits)}%` : "—";
}

function num(value: any, digits = 2) {
  const number = Number(value);
  return Number.isFinite(number) ? number.toFixed(digits) : "—";
}

type Chip = { label: string; value: string; tone?: "good" | "bad" };

function tone(value: any): Chip["tone"] {
  const number = Number(value);
  if (!Number.isFinite(number) || number === 0) return undefined;
  return number > 0 ? "good" : "bad";
}

function summaryChips(summary: any): Chip[] {
  if (!summary) return [];
  return [
    { label: "单位仓位收益", value: pct(summary.unit_return_pct), tone: tone(summary.unit_return_pct) },
    { label: "超额", value: pct(summary.excess_return_pct), tone: tone(summary.excess_return_pct) },
    { label: "最大回撤", value: pct(summary.unit_max_drawdown_pct) },
    { label: "Sharpe", value: num(summary.sharpe), tone: tone(summary.sharpe) },
    { label: "成交", value: String(summary.trade_count ?? "—") }
  ];
}

function resultChips(tool: string, result: any): Chip[] {
  if (!result) return [];
  switch (tool) {
    case "check_data":
      return [
        { label: "研究期", value: `${result.data_start} ～ ${result.research_end}` },
        { label: "测试集", value: `${result.holdout_start} ～ ${result.holdout_end}` }
      ];
    case "list_symbols":
      return [{ label: "标的数", value: String((result.items || []).length) }];
    case "generate_strategy":
      return [
        { label: "策略", value: String(result.strategy_name || result.class_name || "") },
        { label: "参数", value: Object.keys(result.parameters || {}).join("、") || "—" }
      ];
    case "backtest_strategy":
      return [{ label: "区间", value: String(result.summary?.period || "") }, ...summaryChips(result.summary)];
    case "evaluate_holdout":
      return [
        { label: "研究期", value: String(result.research?.period || "") },
        { label: "收益", value: pct(result.research?.unit_return_pct), tone: tone(result.research?.unit_return_pct) },
        { label: "Sharpe", value: num(result.research?.sharpe), tone: tone(result.research?.sharpe) },
        { label: "测试集", value: String(result.holdout?.period || "") },
        ...summaryChips(result.holdout)
      ];
    case "run_optimization":
      return [
        { label: "组合数", value: String(result.candidates ?? "—") },
        { label: "正分比例", value: result.positive_score_ratio == null ? "—" : `${Math.round(result.positive_score_ratio * 100)}%` },
        { label: "最优参数", value: Object.entries(result.best_parameters || {}).filter(([name]) => name !== "fixed_size").map(([name, value]) => `${name}=${value}`).join("  ") },
        ...summaryChips(result.best_summary)
      ];
    case "get_parameters":
      return [{ label: "可优化参数", value: (result.parameters || []).map((item: any) => `${item.name}=${item.current}`).join("  ") || "—" }];
    case "list_pool_items":
      return [{ label: "策略数", value: String(result.count ?? (result.items || []).length) }];
    case "analyze_pool_item":
      return [
        { label: "研究截止", value: String(result.research_end || "—") },
        { label: "样本内", value: `${pct(result.in_sample?.unit_return_pct)} · Sharpe ${num(result.in_sample?.sharpe)}`, tone: tone(result.in_sample?.sharpe) },
        { label: "样本外", value: result.out_of_sample?.period ? `${pct(result.out_of_sample?.unit_return_pct)} · Sharpe ${num(result.out_of_sample?.sharpe)}` : "暂无", tone: tone(result.out_of_sample?.unit_return_pct) },
        { label: "样本外区间", value: String(result.out_of_sample?.period || "—") },
        { label: "样本外成交", value: String(result.out_of_sample?.trade_count ?? "—") }
      ];
    case "list_portfolios":
      return [{ label: "组合数", value: String(result.count ?? (result.items || []).length) }];
    case "create_portfolio":
    case "analyze_portfolio":
      return [
        { label: "组合", value: String(result.name || result.portfolio_id) },
        { label: "成分", value: String((result.components || []).length) },
        { label: "收益", value: pct(result.metrics?.total_return), tone: tone(result.metrics?.total_return) },
        { label: "最大回撤", value: pct(result.metrics?.max_drawdown) },
        { label: "Sharpe", value: num(result.metrics?.sharpe), tone: tone(result.metrics?.sharpe) }
      ];
    case "cost_stress":
      return [
        { label: `成本×${result.multiplier}`, value: `收益 ${pct(result.original?.unit_return_pct)} → ${pct(result.stressed?.unit_return_pct)}`, tone: tone(result.stressed?.unit_return_pct) },
        { label: "Sharpe", value: `${num(result.original?.sharpe)} → ${num(result.stressed?.sharpe)}`, tone: tone(result.stressed?.sharpe) },
        { label: "收益保留", value: result.return_kept_ratio == null ? "—" : `${Math.round(result.return_kept_ratio * 100)}%` }
      ];
    case "read_document":
      return [
        ...(result.total_pages ? [{ label: "页", value: `${result.pages} / 共 ${result.total_pages}` }] : []),
        { label: "字数", value: String(String(result.text || "").length) }
      ];
    case "list_documents":
      return [{ label: "文档数", value: String((result.documents || []).length) }];
    case "add_to_pool":
      return [{ label: "快照", value: String(result.name || result.pool_item_id) }];
    case "run_parameter_heatmap":
      return [
        { label: "稳定性", value: String(result.stability?.label || "—") },
        { label: "Sharpe 为正", value: result.stability?.positive_ratio == null ? "—" : `${Math.round(result.stability.positive_ratio * 100)}%` },
        { label: "网格", value: `${result.cells} 组` }
      ];
    case "run_walk_forward":
      return [
        { label: "窗口", value: String(result.window_count ?? "—") },
        { label: "滚动样本外 Sharpe", value: num(result.rolling_out_of_sample?.sharpe), tone: tone(result.rolling_out_of_sample?.sharpe) },
        { label: "固定参数 Sharpe", value: num(result.fixed_parameters_same_windows?.sharpe), tone: tone(result.fixed_parameters_same_windows?.sharpe) }
      ];
    default:
      return [];
  }
}

// Pages a call will touch before its result exists, so "follow" mode can switch there right away.
function hintFromCall(tool: string, args: Record<string, any>): AgentUiHint | null {
  if (tool === "evaluate_holdout" && args.pool_item_id) {
    return { page: "pool", pool_item_id: String(args.pool_item_id) };
  }
  if (["run_optimization", "get_backtest_details", "get_parameters"].includes(tool) && args.run_id) {
    return { page: "optimize", run_id: String(args.run_id) };
  }
  if (["run_parameter_heatmap", "run_walk_forward", "analyze_pool_item"].includes(tool) && args.pool_item_id) {
    return { page: "research", pool_item_id: String(args.pool_item_id) };
  }
  return null;
}

function argsText(tool: string, args: Record<string, any>) {
  if (tool === "get_backtest_details") return DETAIL_LABELS[args.aspect] || args.aspect;
  if (tool === "backtest_strategy") return [args.strategy_name, args.vt_symbol, args.start_date && `${args.start_date} 起`].filter(Boolean).join(" · ");
  if (tool === "check_data" || tool === "download_data") return [args.vt_symbol, args.interval].filter(Boolean).join(" · ");
  if (tool === "run_optimization" || tool === "run_parameter_heatmap" || tool === "run_walk_forward") {
    return Object.entries(args.parameter_ranges || {}).map(([name, spec]: [string, any]) => `${name} ${spec.low}~${spec.high}/${spec.step}`).join("  ");
  }
  if (tool === "generate_strategy") return String(args.idea || "").slice(0, 60);
  if (tool === "read_document") return [args.name, args.start_page > 1 && `从第 ${args.start_page} 页`].filter(Boolean).join(" · ");
  return "";
}

function inline(text: string): ReactNode[] {
  return text.split(/(\*\*[^*]+\*\*|`[^`]+`)/g).map((part, index) => {
    if (part.startsWith("**") && part.endsWith("**")) return <strong key={index}>{part.slice(2, -2)}</strong>;
    if (part.startsWith("`") && part.endsWith("`")) return <code key={index}>{part.slice(1, -1)}</code>;
    return <Fragment key={index}>{part}</Fragment>;
  });
}

// Just enough Markdown for agent replies and reports: headings, lists, tables, bold and code.
function Markdown({ text }: { text: string }) {
  const blocks: ReactNode[] = [];
  const lines = text.replace(/\r/g, "").split("\n");
  let index = 0;
  while (index < lines.length) {
    const line = lines[index];
    if (!line.trim()) {
      index += 1;
      continue;
    }
    const heading = /^(#{1,4})\s+(.*)$/.exec(line);
    if (heading) {
      const level = Math.min(heading[1].length + 2, 6);
      const Tag = `h${level}` as keyof JSX.IntrinsicElements;
      blocks.push(<Tag key={index}>{inline(heading[2])}</Tag>);
      index += 1;
      continue;
    }
    if (line.trim().startsWith("|")) {
      const rows: string[][] = [];
      while (index < lines.length && lines[index].trim().startsWith("|")) {
        const cells = lines[index].trim().replace(/^\||\|$/g, "").split("|").map((cell) => cell.trim());
        if (!cells.every((cell) => /^:?-{2,}:?$/.test(cell))) rows.push(cells);
        index += 1;
      }
      blocks.push(
        <table key={index} className="agent-md-table">
          <thead><tr>{rows[0]?.map((cell, cellIndex) => <th key={cellIndex}>{inline(cell)}</th>)}</tr></thead>
          <tbody>{rows.slice(1).map((row, rowIndex) => <tr key={rowIndex}>{row.map((cell, cellIndex) => <td key={cellIndex}>{inline(cell)}</td>)}</tr>)}</tbody>
        </table>
      );
      continue;
    }
    if (/^\s*([-*]|\d+\.)\s+/.test(line)) {
      const ordered = /^\s*\d+\./.test(line);
      const items: string[] = [];
      while (index < lines.length && /^\s*([-*]|\d+\.)\s+/.test(lines[index])) {
        items.push(lines[index].replace(/^\s*([-*]|\d+\.)\s+/, ""));
        index += 1;
      }
      const List = ordered ? "ol" : "ul";
      blocks.push(<List key={index}>{items.map((item, itemIndex) => <li key={itemIndex}>{inline(item)}</li>)}</List>);
      continue;
    }
    const paragraph: string[] = [];
    while (index < lines.length && lines[index].trim() && !/^(#{1,4}\s|\s*\||\s*([-*]|\d+\.)\s)/.test(lines[index])) {
      paragraph.push(lines[index]);
      index += 1;
    }
    blocks.push(<p key={index}>{inline(paragraph.join(" "))}</p>);
  }
  return <div className="agent-md">{blocks}</div>;
}

function PlanView({ plan }: { plan: Record<string, any> }) {
  const list = (items: any) => (Array.isArray(items) ? items.filter(Boolean).map(String) : []);
  return (
    <div className="agent-plan">
      {plan.goal && <div className="agent-plan-goal">{plan.goal}</div>}
      <dl>
        {(plan.vt_symbol || plan.interval) && <><dt>标的</dt><dd>{[plan.vt_symbol, plan.interval].filter(Boolean).join(" · ")}</dd></>}
        {plan.strategy && <><dt>策略</dt><dd>{plan.strategy}</dd></>}
        {plan.budget && <><dt>预算</dt><dd>{plan.budget}</dd></>}
      </dl>
      {list(plan.steps).length > 0 && (
        <>
          <div className="agent-plan-label">步骤</div>
          <ol>{list(plan.steps).map((item) => <li key={item}>{item}</li>)}</ol>
        </>
      )}
      {list(plan.assumptions).length > 0 && (
        <>
          <div className="agent-plan-label">默认假设</div>
          <ul>{list(plan.assumptions).map((item) => <li key={item}>{item}</li>)}</ul>
        </>
      )}
    </div>
  );
}

type SpeechRecognitionLike = {
  lang: string;
  continuous: boolean;
  interimResults: boolean;
  onresult: ((event: any) => void) | null;
  onend: (() => void) | null;
  onerror: ((event: any) => void) | null;
  start: () => void;
  stop: () => void;
};

function speechRecognitionClass(): (new () => SpeechRecognitionLike) | null {
  const scope = window as any;
  return scope.SpeechRecognition || scope.webkitSpeechRecognition || null;
}

function elapsedText(since: string, now: number) {
  const started = Date.parse(since);
  if (!Number.isFinite(started)) return "";
  const seconds = Math.max(0, Math.round((now - started) / 1000));
  return seconds < 60 ? `${seconds} 秒` : `${Math.floor(seconds / 60)} 分 ${seconds % 60} 秒`;
}

function latestTime(...values: string[]) {
  return values.reduce((latest, value) => (Date.parse(value) > Date.parse(latest || "0") ? value : latest), "");
}

// Ticks once a second while something is running, so waiting shows a live timer.
function useNow(active: boolean) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) return;
    setNow(Date.now());
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [active]);
  return now;
}

function ToolCard({ step, sessionStatus, now, onNavigate, onConfirm }: {
  step: Extract<Step, { kind: "tool" }>;
  sessionStatus: string;
  now: number;
  onNavigate: (hint: AgentUiHint) => void;
  onConfirm: (approved: boolean) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const running = step.status === "running" && ACTIVE.has(sessionStatus) && step.confirm !== "pending";
  const chips = resultChips(step.tool, step.result);
  const detail = argsText(step.tool, step.args);
  const isPlan = step.tool === "propose_plan";
  if (step.tool === "finish") return null;
  return (
    <div className={`agent-tool is-${step.status}${running ? " is-live" : ""}`}>
      <div className="agent-tool-head">
        <span className="agent-tool-dot" />
        <span className="agent-tool-name">{TOOL_LABELS[step.tool] || step.tool}</span>
        {running && <span className="agent-tool-state"><Spin size="small" /> 运行中 · {elapsedText(step.startedAt, now)}</span>}
        {step.status === "error" && <span className="agent-tool-state is-error">失败</span>}
        {step.status === "rejected" && <span className="agent-tool-state is-error">{isPlan ? "需要修改" : "已拒绝"}</span>}
        {isPlan && step.status === "done" && <span className="agent-tool-state">已确认</span>}
        {step.ui && <Button size="small" type="link" className="agent-tool-open" onClick={() => onNavigate(step.ui!)}>查看</Button>}
      </div>
      {detail && <div className="agent-tool-args">{detail}</div>}
      {isPlan && <PlanView plan={step.args} />}
      {chips.length > 0 && (
        <div className="agent-chips">
          {chips.map((chip) => (
            <span key={chip.label} className={`agent-chip${chip.tone ? ` is-${chip.tone}` : ""}`}>
              <em>{chip.label}</em>{chip.value}
            </span>
          ))}
        </div>
      )}
      {step.result?.notes?.length > 0 && <div className="agent-tool-note">{step.result.notes.join("；")}</div>}
      {step.error && <div className="agent-tool-note is-error">{step.error}</div>}
      {step.confirm === "pending" && sessionStatus === "waiting_confirmation" && (
        <div className="agent-confirm">
          <span>{isPlan ? "确认后研究助手开始按计划执行；要调整就点修改，再告诉它怎么改。" : `研究助手请求${TOOL_LABELS[step.tool] || step.tool}，需要你确认。`}</span>
          <div>
            <Button size="small" onClick={() => onConfirm(false)}>{isPlan ? "修改计划" : "拒绝"}</Button>
            <Button size="small" type="primary" onClick={() => onConfirm(true)}>{isPlan ? "确认执行" : "确认"}</Button>
          </div>
        </div>
      )}
      {(step.result || Object.keys(step.args).length > 0) && (
        <button type="button" className="agent-tool-toggle" onClick={() => setExpanded((value) => !value)}>
          {expanded ? "收起原始数据" : "原始数据"}
        </button>
      )}
      {expanded && <pre className="agent-tool-raw">{JSON.stringify(step.result ? { arguments: step.args, result: step.result } : { arguments: step.args }, null, 2)}</pre>}
    </div>
  );
}

export default function AgentPanel({ open, onClose, onNavigate, onActivity, onPoolChanged }: {
  open: boolean;
  onClose: () => void;
  onNavigate: (hint: AgentUiHint) => void;
  onActivity: (activity: AgentActivity) => void;
  onPoolChanged: () => void;
}) {
  const [sessions, setSessions] = useState<AgentSession[]>([]);
  const [session, setSession] = useState<AgentSession | null>(null);
  const [events, setEvents] = useState<AgentEvent[]>([]);
  const [draft, setDraft] = useState("");
  const [sending, setSending] = useState(false);
  // When the user last sent something; the new turn's timer starts here, not at the previous turn's last event.
  const [sentAt, setSentAt] = useState("");
  const [autoNavigate, setAutoNavigate] = useState(true);
  const [width, setWidth] = useState(() => {
    try {
      return clampWidth(Number(window.localStorage.getItem(WIDTH_STORAGE_KEY)) || DEFAULT_WIDTH);
    } catch {
      return DEFAULT_WIDTH;
    }
  });
  const [resizing, setResizing] = useState(false);

  // Drag the left edge to resize; the panel is docked to the right edge.
  const startResize = (event: React.PointerEvent<HTMLDivElement>) => {
    event.preventDefault();
    setResizing(true);
    const move = (moveEvent: PointerEvent) => setWidth(clampWidth(window.innerWidth - moveEvent.clientX));
    const stop = () => {
      setResizing(false);
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", stop);
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", stop);
  };

  useEffect(() => {
    document.documentElement.style.setProperty("--agent-width", `${width}px`);
  }, [width]);

  useEffect(() => {
    if (resizing) return;
    try {
      window.localStorage.setItem(WIDTH_STORAGE_KEY, String(width));
    } catch {
      // Remembering the width is a convenience only.
    }
  }, [resizing, width]);
  const [planMode, setPlanMode] = useState(() => {
    try {
      return window.localStorage.getItem(PLAN_MODE_STORAGE_KEY) === "1";
    } catch {
      return false;
    }
  });
  const [reportOpen, setReportOpen] = useState<string | null>(null);
  const lastSeqRef = useRef(-1);
  const speechSupported = useMemo(() => Boolean(speechRecognitionClass()), []);
  const [listening, setListening] = useState(false);
  const recognitionRef = useRef<SpeechRecognitionLike | null>(null);
  const draftBeforeSpeechRef = useRef("");
  const fileInputRef = useRef<HTMLInputElement>(null);
  const [uploading, setUploading] = useState(false);

  const uploadDocument = async (file: File) => {
    if (file.size > 15 * 1024 * 1024) {
      message.warning("文档不能超过 15MB");
      return;
    }
    setUploading(true);
    try {
      const contentBase64 = await new Promise<string>((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result).split(",", 2)[1] || "");
        reader.onerror = () => reject(reader.error);
        reader.readAsDataURL(file);
      });
      const saved = await uploadAgentDocument(file.name, contentBase64);
      setDraft((current) => `${current ? `${current.trimEnd()}\n` : ""}请阅读文档《${saved.name}》，`);
      message.success(`已上传 ${saved.name}`);
    } catch (error) {
      message.error(String(error instanceof Error ? error.message : error));
    } finally {
      setUploading(false);
      if (fileInputRef.current) fileInputRef.current.value = "";
    }
  };

  const toggleListening = () => {
    if (listening) {
      recognitionRef.current?.stop();
      return;
    }
    const Recognition = speechRecognitionClass();
    if (!Recognition) return;
    const recognition = new Recognition();
    recognition.lang = "zh-CN";
    recognition.continuous = true;
    recognition.interimResults = true;
    draftBeforeSpeechRef.current = draft ? `${draft.trimEnd()} ` : "";
    recognition.onresult = (event: any) => {
      let spoken = "";
      for (let index = 0; index < event.results.length; index += 1) spoken += event.results[index][0].transcript;
      setDraft(draftBeforeSpeechRef.current + spoken);
    };
    recognition.onerror = (event: any) => {
      if (event?.error === "not-allowed") message.warning("浏览器没有麦克风权限");
      else if (event?.error && event.error !== "aborted" && event.error !== "no-speech") message.warning(`语音识别失败：${event.error}`);
    };
    recognition.onend = () => setListening(false);
    recognitionRef.current = recognition;
    recognition.start();
    setListening(true);
  };

  useEffect(() => () => recognitionRef.current?.stop(), []);
  const listRef = useRef<HTMLDivElement>(null);
  const autoNavigateRef = useRef(autoNavigate);
  autoNavigateRef.current = autoNavigate;

  useEffect(() => {
    try {
      window.localStorage.setItem(PLAN_MODE_STORAGE_KEY, planMode ? "1" : "0");
    } catch {
      // Remembering the switch is a convenience only.
    }
  }, [planMode]);

  const refreshSessions = useCallback(async () => {
    try {
      setSessions((await listAgentSessions()).items || []);
    } catch {
      // The panel still works for the current session if the history list fails.
    }
  }, []);

  useEffect(() => {
    if (open) void refreshSessions();
  }, [open, refreshSessions]);

  const applyEvents = useCallback((incoming: AgentEvent[], live: boolean) => {
    if (!incoming.length) return;
    lastSeqRef.current = incoming[incoming.length - 1].seq;
    setEvents((current) => [...current, ...incoming]);
    if (!live) return;
    for (const event of incoming) {
      if (event.type === "tool_call" && autoNavigateRef.current) {
        const hint = hintFromCall(event.tool, event.arguments || {});
        if (hint) onNavigate(hint);
      }
      if (event.type !== "tool_result") continue;
      if (event.tool === "add_to_pool") onPoolChanged();
      if (event.ui && autoNavigateRef.current) onNavigate(event.ui as AgentUiHint);
    }
  }, [onNavigate, onPoolChanged]);

  const openSession = useCallback(async (sessionId: string) => {
    lastSeqRef.current = -1;
    setEvents([]);
    const payload = await getAgentSession(sessionId);
    const { events: loaded = [], ...meta } = payload;
    setSession(meta);
    applyEvents(loaded, false);
  }, [applyEvents]);

  const sessionId = session?.session_id;
  const sessionActive = session ? ACTIVE.has(session.status) : false;
  const now = useNow(sessionActive);

  useEffect(() => {
    if (!sessionId || !sessionActive) return;
    let disposed = false;
    const timer = window.setInterval(async () => {
      try {
        const payload = await getAgentSession(sessionId, lastSeqRef.current);
        if (disposed) return;
        const { events: incoming = [], ...meta } = payload;
        applyEvents(incoming, true);
        setSession(meta);
        if (!ACTIVE.has(meta.status)) void refreshSessions();
      } catch {
        // Keep polling through brief backend reloads.
      }
    }, POLL_MS);
    return () => {
      disposed = true;
      window.clearInterval(timer);
    };
  }, [sessionId, sessionActive, applyEvents, refreshSessions]);

  useEffect(() => {
    listRef.current?.scrollTo({ top: listRef.current.scrollHeight, behavior: "smooth" });
  }, [events.length, session?.status]);

  const steps = useMemo(() => buildSteps(events), [events]);

  useEffect(() => {
    if (!session || !ACTIVE.has(session.status)) {
      onActivity(null);
      return;
    }
    // Only the current turn counts: a step left open by an earlier, interrupted turn is not what the agent is doing now.
    const lastUser = steps.map((step) => step.kind).lastIndexOf("user");
    const running = steps.slice(lastUser + 1).reverse().find((step) => step.kind === "tool" && step.status === "running") as Extract<Step, { kind: "tool" }> | undefined;
    if (session.status === "waiting_confirmation") onActivity({ label: "研究助手在等你确认" });
    else if (running) onActivity({ label: `研究助手正在${TOOL_LABELS[running.tool] || running.tool}`, detail: argsText(running.tool, running.args), heavy: HEAVY_TOOLS.has(running.tool) });
    else onActivity({ label: "研究助手正在思考下一步" });
  }, [steps, session, onActivity]);

  const send = async (text: string) => {
    const content = text.trim();
    if (!content || sending) return;
    recognitionRef.current?.stop();
    setSending(true);
    setSentAt(new Date().toISOString());
    try {
      if (session) {
        // While a run is in progress the backend queues this and hands it over before the next step.
        setSession(await sendAgentMessage(session.session_id, content, planMode));
      } else {
        lastSeqRef.current = -1;
        setEvents([]);
        setSession(await createAgentSession(content, planMode));
      }
      setDraft("");
      void refreshSessions();
    } catch (error) {
      message.error(String(error instanceof Error ? error.message : error));
    } finally {
      setSending(false);
    }
  };

  const confirm = async (approved: boolean) => {
    if (!session) return;
    try {
      setSession(await confirmAgentAction(session.session_id, approved));
    } catch (error) {
      message.error(String(error instanceof Error ? error.message : error));
    }
  };

  const stop = async () => {
    if (!session) return;
    try {
      setSession(await stopAgentSession(session.session_id));
    } catch (error) {
      message.error(String(error instanceof Error ? error.message : error));
    }
  };

  const removeSession = async () => {
    if (!session) return;
    try {
      await deleteAgentSession(session.session_id);
      setSession(null);
      setEvents([]);
      lastSeqRef.current = -1;
      void refreshSessions();
      message.success("已删除这个会话");
    } catch (error) {
      message.error(String(error instanceof Error ? error.message : error));
    }
  };

  const newSession = () => {
    setSession(null);
    setEvents([]);
    lastSeqRef.current = -1;
  };

  const tokens = session ? session.usage.prompt_tokens + session.usage.completion_tokens : 0;

  return (
    <aside
      className={`agent-panel${open ? " is-open" : ""}${resizing ? " is-resizing" : ""}`}
      aria-hidden={!open}
      style={{ width }}
    >
      <div className="agent-resize" onPointerDown={startResize} onDoubleClick={() => setWidth(clampWidth(DEFAULT_WIDTH))} title="拖动调整宽度，双击恢复默认" />
      <header className="agent-panel-head">
        <div className="agent-panel-title">
          <strong>研究助手</strong>
          {session && <Tag className={`agent-status is-${session.status}`}>{STATUS_TEXT[session.status] || session.status}</Tag>}
        </div>
        <div className="agent-panel-actions">
          <Tooltip title="开启：主页面跟着研究助手切到它正在使用的功能；关闭：它在后台运行，你可以自由操作">
            <span className="agent-autonav"><Switch size="small" checked={autoNavigate} onChange={setAutoNavigate} />跟踪</span>
          </Tooltip>
          <Button size="small" onClick={newSession}>新会话</Button>
          <Button size="small" type="text" onClick={onClose} aria-label="收起研究助手">✕</Button>
        </div>
      </header>
      <div className="agent-panel-sub">
        <Select
          size="small"
          className="agent-history"
          placeholder="历史会话"
          value={session?.session_id}
          onChange={(value) => void openSession(value)}
          options={sessions.map((item) => ({ value: item.session_id, label: `${item.title} · ${STATUS_TEXT[item.status] || item.status}` }))}
          popupMatchSelectWidth={360}
        />
        {session && (
          <Popconfirm
            title="删除这个会话？"
            description="只删除对话记录，已生成的回测、策略池和组合保留。"
            okText="删除"
            cancelText="取消"
            onConfirm={() => void removeSession()}
          >
            <Tooltip title="删除当前会话">
              <Button size="small" type="text" danger aria-label="删除当前会话">✕</Button>
            </Tooltip>
          </Popconfirm>
        )}
        {session && (
          <span className="agent-budget">
            回测 {session.experiments_used}/{session.experiments_limit} · 测试集{session.holdout_used ? "已用" : "未用"} · {Math.round(tokens / 1000)}k tokens
          </span>
        )}
      </div>

      <div className="agent-stream" ref={listRef}>
        {!session && (
          <div className="agent-welcome">
            <p>用中文描述你的研究需求，研究助手会调用平台功能完成回测、诊断、优化和稳健性检验，最后用留出的 6 个月测试集评估一次并写报告。</p>
            <p>需求还不确定时打开“规划”：它会先和你确认需求、提交研究计划，你确认后才开始执行。</p>
            {EXAMPLES.map((example) => (
              <button key={example} type="button" className="agent-example" onClick={() => setDraft(example)}>{example}</button>
            ))}
          </div>
        )}
        {steps.map((step) => {
          if (step.kind === "user") return <div key={step.key} className="agent-msg is-user">{step.queued && <span className="agent-msg-tag">补充</span>}{step.planMode && <span className="agent-msg-tag">规划</span>}{step.text}</div>;
          if (step.kind === "assistant") return <div key={step.key} className="agent-msg is-assistant"><Markdown text={step.text} /></div>;
          if (step.kind === "notice") return <div key={step.key} className={`agent-notice is-${step.tone}`}>{step.text}</div>;
          if (step.kind === "report") {
            return (
              <div key={step.key} className="agent-report">
                <div className="agent-report-head">
                  <strong>研究报告</strong>
                  <Tag color={step.verdict === "推荐" ? "green" : step.verdict === "放弃" ? "red" : "gold"}>{step.verdict}</Tag>
                  <Button size="small" type="link" onClick={() => setReportOpen(step.report)}>全屏查看</Button>
                </div>
                <div className="agent-report-body"><Markdown text={step.report} /></div>
              </div>
            );
          }
          return <ToolCard key={step.key} step={step as Extract<Step, { kind: "tool" }>} sessionStatus={session?.status || ""} now={now} onNavigate={onNavigate} onConfirm={(approved) => void confirm(approved)} />;
        })}
        {session && session.status === "running" && !steps.some((step) => step.kind === "tool" && step.status === "running") && (
          <div className="agent-thinking">
            <Spin size="small" />
            <div>
              <strong>正在思考下一步 · 已 {elapsedText(latestTime(events[events.length - 1]?.at || "", sentAt), now)}</strong>
              <span>模型在读结果、决定下一步；做规划或写长报告时可能需要 1～3 分钟。等待时可以继续输入补充要求。</span>
            </div>
          </div>
        )}
      </div>

      <footer className="agent-input">
        <Input.TextArea
          value={draft}
          onChange={(event) => setDraft(event.target.value)}
          placeholder={sessionActive ? "研究进行中，可以继续补充要求，会在它下一步之前送达" : session ? "继续追问或给出新指令" : "例如：帮我研究 511380 的均线突破策略"}
          autoSize={{ minRows: 2, maxRows: 6 }}
          onPressEnter={(event) => {
            if (!event.shiftKey) {
              event.preventDefault();
              void send(draft);
            }
          }}
        />
        <div className="agent-input-actions">
          <Tooltip title="开启：先对话确认需求，提交研究计划，你确认后才开始回测">
            <span className="agent-autonav"><Switch size="small" checked={planMode} onChange={setPlanMode} />规划</span>
          </Tooltip>
          <span className="agent-input-hint">{listening ? "正在听…再点一次麦克风结束" : "Enter 发送，Shift+Enter 换行"}</span>
          {!sessionActive && (
            <Tooltip title="上传论文、研报或笔记（PDF / txt / md）">
              <Button className="agent-mic" loading={uploading} onClick={() => fileInputRef.current?.click()} aria-label="上传文档">
                {!uploading && (
                  <svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true">
                    <path fill="currentColor" d="M16.5 6.5v10a4.5 4.5 0 0 1-9 0V5a3 3 0 0 1 6 0v10.5a1.5 1.5 0 0 1-3 0V6.5H9v9a3 3 0 0 0 6 0V5a4.5 4.5 0 0 0-9 0v11.5a6 6 0 0 0 12 0v-10h-1.5Z" />
                  </svg>
                )}
              </Button>
            </Tooltip>
          )}
          <input
            ref={fileInputRef}
            type="file"
            accept=".pdf,.txt,.md"
            hidden
            onChange={(event) => {
              const file = event.target.files?.[0];
              if (file) void uploadDocument(file);
            }}
          />
          {speechSupported && !sessionActive && (
            <Tooltip title={listening ? "停止语音输入" : "语音输入"}>
              <Button className={`agent-mic${listening ? " is-listening" : ""}`} onClick={toggleListening} aria-label="语音输入">
                <svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true">
                  <path fill="currentColor" d="M12 15a3 3 0 0 0 3-3V6a3 3 0 1 0-6 0v6a3 3 0 0 0 3 3Zm5-3a5 5 0 0 1-10 0H5a7 7 0 0 0 6 6.92V21h2v-2.08A7 7 0 0 0 19 12h-2Z" />
                </svg>
              </Button>
            </Tooltip>
          )}
          {sessionActive && <Button danger onClick={() => void stop()}>停止</Button>}
          <Button type="primary" loading={sending} disabled={!draft.trim()} onClick={() => void send(draft)}>{sessionActive ? "补充" : "发送"}</Button>
        </div>
      </footer>

      <Modal open={reportOpen !== null} onCancel={() => setReportOpen(null)} footer={null} width={860} title="研究报告">
        {reportOpen && <div className="agent-report-full"><Markdown text={reportOpen} /></div>}
      </Modal>
    </aside>
  );
}
