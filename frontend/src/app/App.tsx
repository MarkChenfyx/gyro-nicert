import { memo, useCallback, useEffect, useRef, useState } from "react";
import { ConfigProvider, message } from "antd";
import { listPool, listTasks } from "../api";
import Sidebar from "../components/Sidebar";
import AgentPanel, { AgentActivity, AgentUiHint } from "../components/AgentPanel";
import LaunchFlowPage from "../pages/LaunchFlowPage";
import StrategyGenerationPage from "../pages/StrategyGenerationPage";
import ParameterOptimizationPage from "../pages/ParameterOptimizationPage";
import PoolPage from "../pages/PoolPage";
import PortfolioPage from "../pages/PortfolioPage";
import StrategyResearchPage from "../pages/StrategyResearchPage";
import {
  PAGE_STORAGE_KEY,
  PageKey,
  PoolNavigation,
  ResearchNavigation,
  TaskRunNavigation,
  WorkbenchTask,
  WorkflowUiState,
  loadInitialPage,
  taskTargetPage
} from "./shared";

const AGENT_OPEN_STORAGE_KEY = "quanta.agent_panel_open";
const CachedLaunchFlowPage = memo(LaunchFlowPage);
const CachedStrategyGenerationPage = memo(StrategyGenerationPage);
const CachedParameterOptimizationPage = memo(ParameterOptimizationPage);
const CachedPoolPage = memo(PoolPage);
const CachedPortfolioPage = memo(PortfolioPage);
const CachedStrategyResearchPage = memo(StrategyResearchPage);

const APP_THEME = {
  token: {
    colorPrimary: "#17b8b1",
    colorPrimaryHover: "#19c0ba",
    colorPrimaryActive: "#0ea5a0",
    colorInfo: "#2d6cdf",
    colorSuccess: "#169b94",
    colorWarning: "#b45309",
    colorError: "#be123c",
    colorText: "#202938",
    colorTextSecondary: "#667085",
    colorTextTertiary: "#98a2b3",
    colorBgLayout: "#f4f6f8",
    colorBgContainer: "#ffffff",
    colorFillAlter: "#fafbfc",
    colorBorder: "#e3e8ef",
    colorBorderSecondary: "#edf1f5",
    borderRadius: 6,
    borderRadiusLG: 8,
    controlHeight: 36,
    controlHeightSM: 30,
    fontSize: 14,
    lineHeight: 1.5,
    fontFamily: '-apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei UI", "PingFang SC", sans-serif'
  },
  components: {
    Button: {
      fontWeight: 600,
      primaryShadow: "none",
      defaultShadow: "none"
    },
    Input: {
      activeBorderColor: "#17b8b1",
      hoverBorderColor: "#19c0ba",
      activeShadow: "0 0 0 2px rgba(23, 184, 177, 0.12)"
    },
    InputNumber: {
      activeBorderColor: "#17b8b1",
      hoverBorderColor: "#19c0ba",
      activeShadow: "0 0 0 2px rgba(23, 184, 177, 0.12)"
    },
    Select: {
      activeBorderColor: "#17b8b1",
      hoverBorderColor: "#19c0ba",
      activeOutlineColor: "rgba(23, 184, 177, 0.12)",
      optionSelectedBg: "#ecfdf5"
    },
    DatePicker: {
      activeBorderColor: "#17b8b1",
      hoverBorderColor: "#19c0ba",
      activeShadow: "0 0 0 2px rgba(23, 184, 177, 0.12)"
    },
    Table: {
      headerBg: "#f7f8fa",
      headerColor: "#475467",
      rowHoverBg: "#f0fdfa",
      borderColor: "#edf1f5",
      cellPaddingBlock: 10,
      cellPaddingInline: 12
    },
    Tabs: {
      itemColor: "#667085",
      itemHoverColor: "#17b8b1",
      itemSelectedColor: "#0f766e",
      inkBarColor: "#17b8b1"
    },
    Modal: {
      titleFontSize: 18,
      titleColor: "#202938"
    }
  }
};

export default function App() {
  const [page, setPage] = useState<PageKey>(() => loadInitialPage());
  const [visitedPages, setVisitedPages] = useState<Set<PageKey>>(() => new Set([page]));
  const [taskRunNavigation, setTaskRunNavigation] = useState<TaskRunNavigation | null>(null);
  const taskNavigationSequenceRef = useRef(0);
  const [poolNavigation, setPoolNavigation] = useState<PoolNavigation | null>(null);
  const poolNavigationSequenceRef = useRef(0);
  const [researchNavigation, setResearchNavigation] = useState<ResearchNavigation | null>(null);
  const researchNavigationSequenceRef = useRef(0);
  const [tasks, setTasks] = useState<WorkbenchTask[]>([]);
  const [taskConnectionError, setTaskConnectionError] = useState(false);
  const [poolItems, setPoolItems] = useState<any[]>([]);
  const [lastResearch, setLastResearch] = useState<any>(null);
  const [lastGenerated, setLastGenerated] = useState<any>(null);
  const [workflowUi, setWorkflowUi] = useState<WorkflowUiState>({
    stageKey: "idle",
    message: "当前没有活动任务。",
    startedAt: "",
    isRunning: false,
    progress: 0,
    sourceFilename: "",
    downloadDiagnostics: null,
    error: null
  });
  const [displayWorkflowProgress, setDisplayWorkflowProgress] = useState(0);
  const [agentOpen, setAgentOpen] = useState(() => {
    try {
      return window.localStorage.getItem(AGENT_OPEN_STORAGE_KEY) !== "0";
    } catch {
      return true;
    }
  });
  const [agentActivity, setAgentActivity] = useState<AgentActivity>(null);
  const displayWorkflowStartedAtRef = useRef("");

  const openPage = useCallback((nextPage: PageKey) => {
    setVisitedPages((current) => {
      if (current.has(nextPage)) return current;
      const next = new Set(current);
      next.add(nextPage);
      return next;
    });
    setPage(nextPage);
    if (nextPage === "generate") {
      window.requestAnimationFrame(() => {
        window.scrollTo({ top: 0, left: 0, behavior: "auto" });
      });
    }
  }, []);
  const openLaunchPage = useCallback(() => openPage("launch"), [openPage]);
  const openGenerationPage = useCallback(() => openPage("generate"), [openPage]);
  const openOptimizationPage = useCallback(() => openPage("optimize"), [openPage]);

  useEffect(() => {
    if (!workflowUi.startedAt) {
      displayWorkflowStartedAtRef.current = "";
      setDisplayWorkflowProgress(0);
      return;
    }
    const target = Math.max(0, Math.min(1, Number(workflowUi.progress || 0)));
    if (displayWorkflowStartedAtRef.current !== workflowUi.startedAt) {
      displayWorkflowStartedAtRef.current = workflowUi.startedAt;
      setDisplayWorkflowProgress(Math.min(0.05, target));
    }
    if (workflowUi.stageKey === "backtest" && target >= 0.65) {
      setDisplayWorkflowProgress((current) => Math.max(0.65, current));
    }
    if (!workflowUi.isRunning || target >= 1) {
      setDisplayWorkflowProgress(target);
      return;
    }
    const isWaitingForGenerationApi = workflowUi.stageKey === "generation" && target === 0.25;
    const timer = window.setInterval(() => {
      setDisplayWorkflowProgress((current) => {
        if (isWaitingForGenerationApi && current >= target) {
          return Math.min(0.45, current + 0.0025);
        }
        const distance = target - current;
        if (Math.abs(distance) < 0.003) return target;
        const step = Math.max(0.0025, Math.min(0.018, Math.abs(distance) * 0.1));
        return Math.max(0, Math.min(1, current + Math.sign(distance) * step));
      });
    }, isWaitingForGenerationApi ? 250 : 60);
    return () => window.clearInterval(timer);
  }, [workflowUi.isRunning, workflowUi.progress, workflowUi.stageKey, workflowUi.startedAt]);

  const refreshTasks = useCallback(async () => {
    try {
      const payload = await listTasks({ view: "recent", limit: 50 });
      setTasks(payload.tasks || []);
      setTaskConnectionError(false);
    } catch (error) {
      setTaskConnectionError(true);
      throw error;
    }
  }, []);

  const refreshPool = useCallback(async () => {
    const payload = await listPool();
    setPoolItems(payload.items || []);
  }, []);

  const navigateToOptimizationRun = useCallback((runId: string) => {
    const resolvedRunId = String(runId || "").trim();
    if (!resolvedRunId) return;
    taskNavigationSequenceRef.current += 1;
    setTaskRunNavigation({ runId: resolvedRunId, requestId: taskNavigationSequenceRef.current });
    openPage("optimize");
  }, [openPage]);

  const navigateToPool = useCallback((poolItemId: string, vtSymbol: string) => {
    poolNavigationSequenceRef.current += 1;
    setPoolNavigation({
      poolItemId: String(poolItemId || "").trim(),
      vtSymbol: String(vtSymbol || "").trim(),
      requestId: poolNavigationSequenceRef.current,
    });
    openPage("pool");
  }, [openPage]);

  const navigateToResearch = useCallback((poolItemId: string) => {
    const resolvedPoolItemId = String(poolItemId || "").trim();
    if (!resolvedPoolItemId) return;
    researchNavigationSequenceRef.current += 1;
    setResearchNavigation({ poolItemId: resolvedPoolItemId, requestId: researchNavigationSequenceRef.current });
    openPage("research");
  }, [openPage]);

  const navigateFromTask = useCallback((task: WorkbenchTask) => {
    const targetPage = taskTargetPage(task);
    const relatedRunId = String(task.related_run_id || "").trim();
    const relatedPoolItemId = String(task.related_pool_item_id || "").trim();
    if (targetPage === "research" && relatedPoolItemId) {
      navigateToResearch(relatedPoolItemId);
      return;
    }
    if (targetPage === "optimize" && relatedRunId) {
      navigateToOptimizationRun(relatedRunId);
      return;
    }
    openPage(targetPage);
  }, [navigateToOptimizationRun, navigateToResearch, openPage]);

  const handleAgentNavigate = useCallback((hint: AgentUiHint) => {
    if (hint.page === "optimize" && hint.run_id) navigateToOptimizationRun(hint.run_id);
    else if (hint.page === "pool" && hint.pool_item_id) navigateToPool(hint.pool_item_id, "");
    else if (hint.page === "research" && hint.pool_item_id) navigateToResearch(hint.pool_item_id);
    else if (hint.page === "portfolio") {
      refreshPool().catch(() => undefined);
      openPage("portfolio");
    }
  }, [navigateToOptimizationRun, navigateToPool, navigateToResearch, openPage, refreshPool]);

  const handleAgentPoolChanged = useCallback(() => {
    refreshPool().catch(() => undefined);
  }, [refreshPool]);

  useEffect(() => {
    try {
      window.localStorage.setItem(AGENT_OPEN_STORAGE_KEY, agentOpen ? "1" : "0");
    } catch {
      // Remembering the panel state is a convenience only.
    }
  }, [agentOpen]);

  const handleTaskRunApplied = useCallback((requestId: number) => {
    setTaskRunNavigation((current) => current?.requestId === requestId ? null : current);
  }, []);

  const handlePoolNavigationApplied = useCallback((requestId: number) => {
    setPoolNavigation((current) => current?.requestId === requestId ? null : current);
  }, []);

  const handleResearchNavigationApplied = useCallback((requestId: number) => {
    setResearchNavigation((current) => current?.requestId === requestId ? null : current);
  }, []);

  const handleResearchCreated = useCallback((payload: any) => {
    setLastResearch(payload);
    refreshPool().catch((error) => message.error(String(error)));
  }, [refreshPool]);

  const handleGenerated = useCallback((payload: any) => {
    setLastGenerated(payload);
    setLastResearch(null);
  }, []);

  const handleWorkflowChange = useCallback((patch: Partial<WorkflowUiState>) => {
    setWorkflowUi((current) => ({ ...current, ...patch }));
  }, []);

  useEffect(() => {
    refreshTasks().catch((error) => message.error(String(error)));
    refreshPool().catch((error) => message.error(String(error)));
  }, []);

  // The task the agent's current heavy step started: the newest running platform task.
  const agentTask = agentActivity?.heavy
    ? tasks.find((task) => String(task.status).toLowerCase() === "running") || null
    : null;

  const hasActiveTasks = Boolean(agentActivity) || tasks.some((task) => ["running", "queued"].includes(String(task.status).toLowerCase()));

  useEffect(() => {
    let disposed = false;
    let timer: number | undefined;
    const delay = hasActiveTasks ? 1000 : 10000;

    const schedule = () => {
      if (disposed || document.hidden) return;
      timer = window.setTimeout(async () => {
        try {
          await refreshTasks();
        } catch {
          // The status card exposes connection failures without repeated toast noise.
        }
        schedule();
      }, delay);
    };

    const handleVisibility = () => {
      if (timer) window.clearTimeout(timer);
      if (!document.hidden) {
        void refreshTasks().catch(() => undefined);
        schedule();
      }
    };

    document.addEventListener("visibilitychange", handleVisibility);
    schedule();
    return () => {
      disposed = true;
      if (timer) window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", handleVisibility);
    };
  }, [hasActiveTasks]);

  useEffect(() => {
    window.localStorage.setItem(PAGE_STORAGE_KEY, page);
  }, [page]);

  return (
    <ConfigProvider theme={APP_THEME}>
      <div className={`shell${agentOpen ? " agent-open" : ""}`}>
        <Sidebar
          page={page}
          onPageChange={openPage}
          onTaskNavigate={navigateFromTask}
          tasks={tasks}
          onRefreshTasks={refreshTasks}
          taskConnectionError={taskConnectionError}
          workflowUi={workflowUi}
          workflowProgress={displayWorkflowProgress}
        />
        <main className="workspace">
          {agentActivity && (
            <div className="agent-activity" role="status">
              <div className="agent-activity-row">
                <span className="agent-activity-pulse" />
                <strong>{agentActivity.label}</strong>
                {agentActivity.detail && <span>{agentActivity.detail}</span>}
                {agentTask && <em>{Math.round(Number(agentTask.progress || 0) * 100)}% · {agentTask.message}</em>}
                {!agentOpen && <button type="button" onClick={() => setAgentOpen(true)}>打开研究助手</button>}
              </div>
              {agentTask && <div className="agent-activity-bar"><span style={{ width: `${Math.max(3, Math.round(Number(agentTask.progress || 0) * 100))}%` }} /></div>}
            </div>
          )}
          {visitedPages.has("launch") && (
            <div hidden={page !== "launch"}>
              <CachedLaunchFlowPage
                onResearchCreated={handleResearchCreated}
                onGenerated={handleGenerated}
                onOpenGenerated={openGenerationPage}
                onWorkflowChange={handleWorkflowChange}
                refreshTasks={refreshTasks}
              />
            </div>
          )}
          {visitedPages.has("generate") && (
            <div hidden={page !== "generate"}>
              <CachedStrategyGenerationPage
                lastGenerated={lastGenerated}
                lastResearch={lastResearch}
                workflowUi={workflowUi}
                workflowProgress={displayWorkflowProgress}
                onBackLaunch={openLaunchPage}
                onGoOptimize={openOptimizationPage}
              />
            </div>
          )}
          {visitedPages.has("optimize") && (
            <div hidden={page !== "optimize"}>
              <CachedParameterOptimizationPage
                lastResearch={lastResearch}
                taskRunNavigation={taskRunNavigation}
                onTaskRunApplied={handleTaskRunApplied}
                refreshPool={refreshPool}
                refreshTasks={refreshTasks}
                onOpenPool={navigateToPool}
              />
            </div>
          )}
          {visitedPages.has("pool") && (
            <div hidden={page !== "pool"}>
              <CachedPoolPage poolItems={poolItems} poolNavigation={poolNavigation} onPoolNavigationApplied={handlePoolNavigationApplied} refreshPool={refreshPool} refreshTasks={refreshTasks} onContinueOptimization={navigateToOptimizationRun} onOpenResearch={navigateToResearch} />
            </div>
          )}
          {visitedPages.has("portfolio") && (
            <div hidden={page !== "portfolio"}>
              <CachedPortfolioPage poolItems={poolItems} />
            </div>
          )}
          {visitedPages.has("research") && (
            <div hidden={page !== "research"}>
              <CachedStrategyResearchPage
                poolItems={poolItems}
                navigation={researchNavigation}
                onNavigationApplied={handleResearchNavigationApplied}
                refreshTasks={refreshTasks}
              />
            </div>
          )}
        </main>
        <AgentPanel
          open={agentOpen}
          onClose={() => setAgentOpen(false)}
          onNavigate={handleAgentNavigate}
          onActivity={setAgentActivity}
          onPoolChanged={handleAgentPoolChanged}
        />
        {!agentOpen && (
          <button type="button" className="agent-fab" onClick={() => setAgentOpen(true)}>研究助手</button>
        )}
      </div>
    </ConfigProvider>
  );
}
