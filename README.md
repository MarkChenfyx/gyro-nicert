# Quanta

本地量化研究工作台。Quanta 将策略代码生成、市场数据、vn.py CTA 回测、参数优化、策略池、虚拟组合与参数稳定性研究放在同一条工作流中。

当前版本面向本地单用户研究：浏览器前端只通过 FastAPI 调用后端；行情和业务索引使用 SQLite；真实回测从本地行情库读取，不会在回测过程中访问 RQData。

## 研究助手（AI Agent）

工作台右侧的研究助手用中文对话驱动整个研究流程。它通过工具调用（tool calling）使用平台已有的功能，每一步都显示在对话里；打开“跟踪”时，主页面会切到它正在使用的功能，顶部状态条显示平台任务进度。手动操作的页面全部保留。

**它能调用的工具**（`backend/services/research_agent_tools.py`）：查看本地行情、检查数据并划分测试集、下载行情、读取上传的论文/笔记、生成策略代码、回测、读取回测细节（月度、极端交易日、成交结构）、读取参数与 AI 建议范围、网格优化、成本压力测试、测试集评估、加入策略池、参数热力图、滚动优化、提交研究计划、提交报告。

**研究流程**：

1. 检查数据，把最近一段（默认 6 个月，可调）留作测试集；
2. 在研究期内生成或编写策略、回测、读细节诊断、优化，必要时修改代码；
3. 成本压力测试：手续费和滑点加倍后看收益保留多少；
4. 规则定稿后，用最终参数跑一次包含测试集的连续回测，分别给出研究期与测试集表现，之后规则锁定；
5. 结论为推荐或观察时入池（需用户确认），入池后可做只用研究期数据的热力图和滚动优化；
6. 提交中文研究报告：过程、规则、两段表现、稳健性、风险与结论（推荐 / 观察 / 放弃）。

**由代码强制的研究纪律**（不依赖提示词）：

- 研究期回测的结束日期自动截断，测试集在评估前不可见；测试集每次研究只评估一次，评估后不能再回测或优化；
- 每个会话最多 30 次回测/优化，网格每次最多 150 组；
- 策略代码在独立子进程中运行，超时自动终止，生成的代码出错或死循环不会影响平台；
- 下载行情、加入策略池需要用户点确认；规划模式下，研究计划确认前只能查看数据；
- 收益统一用单位仓位累计收益口径，工具只把压缩后的摘要交给模型。

**规划模式**：打开后，研究助手先对话理解需求、提交研究计划卡片（目标、标的、规则、步骤、预算、默认假设），用户确认后才开始执行。

**输入方式**：文字、浏览器语音输入（Chrome / Edge），或上传 PDF / txt / md 文档让它阅读后验证。

**会话记录**：每一步保存在 `storage/runtime/agent/<会话>/events.jsonl`，历史会话可重新打开，不会触发重新回测。模型通过兼容 OpenAI 的接口调用（`.env` 中的 `GYRO_LLM_*`）。

策略池快照记录入池日期，之后每次重跑到最新，入池以来的部分就是持续积累的样本外表现，策略研究页会显示入池以来的天数和收益。快照配置里另外记录研究截止日，供研究助手分析样本外是否失效。

## 已实现能力

### 固定模型策略

新建运行的“本地代码”支持同时选择一个主 `.py` 和配套 `.model/.pkl/.pickle/.joblib/.npy` 文件，合计不超过16MB。保持继承 `CtaTemplate`；原单文件策略用法不变。当前不支持ZIP或多个Python模块，模型附件刷新页面后需重新选择。

上传模型按原文件名保存，兼容 `open("foo.model")` 和现有策略的 `open("strategies/foo.model")`。后端也接受包内相对路径附件。缺少静态引用的模型时会提示具体文件名。模型内容以Base64及SHA256指纹随运行配置保存，并随策略池快照复制；重跑和优化不依赖原上传目录。执行时恢复到临时资源目录，结束后清理。

固定模型不重新训练。当前KBins系列仅开放 `long_label/short_label/holding_window` 中已声明的参数，其他参数锁定；其他模型策略可回测，但暂不自动开放优化参数。特征周期、K线聚合周期和分箱规则需保持与训练时一致。上传模型的训练区间未被验证，历史成绩不自动视为样本外成绩。收益仍使用单位仓位累计收益口径。

- 自然语言策略生成：保存策略描述文本、调用兼容 OpenAI 的模型服务，生成 vn.py CTA `strategy.py`；本地文本支持按名称或最近编辑排序，以及中文、拼音和常用英文策略词搜索。
- 本地策略上传：在工作台直接选择单个 `.py` 文件，读取代码后登记、回测并进入参数优化。
- 直接粘贴策略代码：粘贴完整 `strategy.py`，后端登记策略后运行 baseline 回测；上传和粘贴均可先调用“AI 修正代码”，并区分可运行、需要人工处理和修正失败。
- 数据管理：检查本地行情覆盖范围，按需通过 RQData 下载并写入 SQLite。
- 真实回测：使用项目内适配的 vn.py CTA `BacktestingEngine` 与本地 SQLite K 线数据运行回测。
- 参数优化：支持 Optuna 自适应优化和手动网格搜索；手动网格保留 Top 10 候选的轻量日度曲线，可在结果表中点击临时预览。
- 策略池：将代码、参数、配置、结果、曲线和成交记录保存为独立快照，支持备注、比较、重跑，以及从池快照重新回测为 baseline 后继续优化。
- 虚拟组合：从策略池快照选择多个子策略，以固定相对权重汇总单位仓位收益；缺失数据日期对应权重按现金计且不重新分配，保存不可变计算快照并检测来源更新；查看组合不会触发回测。
- 策略研究：从策略池快照运行双参数稳定性热力图和滚动优化样本外检验，对比滚动选参与固定参数表现，不修改原快照。
- 任务与产物：记录策略、任务、run、variant、曲线、成交和池快照的索引关系。

## 技术结构

```text
frontend/                 React + Vite + Ant Design + ECharts
backend/                  FastAPI 后端与全部服务端模块
  api/                    API 路由
  services/               工作流与业务服务
  repositories/           SQLite 索引仓储
  backtesting/            本地行情适配与 vn.py CTA 回测边界
  data_manager/           RQData 下载、本地行情 SQLite 与覆盖范围查询
  strategy_generation/    自然语言到 vn.py 策略代码的生成边界
  strategy_optimization/  参数清单、自动优化与手动网格优化
storage/natural_language/ 工作台可选择的自然语言策略文本
storage/strategies/       策略生成、校验和模板目录
storage/db/               app.sqlite 与 market_data.sqlite
storage/runtime/          临时 run 产物
storage/runtime/research/ 参数热力图与滚动优化研究结果
storage/pool/             长期策略池快照
storage/portfolios/       虚拟组合计算快照与贡献明细
scripts/                  运维脚本，例如初始化数据库
tests/                    自动化测试
```

## 环境要求

本地开发：

- Python 3.11+
- Node.js 18+
- npm
- 可选：vn.py CTA 及其运行依赖（真实回测需要）
- 可选：RQData 凭据和 `rqdatac`（自动下载行情需要）
- 可选：兼容 OpenAI 的模型 API Key（自然语言生成需要）
- 可选：策略自身依赖的第三方库（例如加载 scikit-learn 模型文件的策略需要 `scikit-learn`）


安装 Python 基础依赖：

```powershell
pip install -e .
```

`requirements.txt` 记录本机验证过的直接依赖版本（Windows / Python 3.13），包括 `rqdatac`、`scikit-learn` 和 `TA-Lib`，需要时用 `pip install -r requirements.txt` 安装。

真实回测环境还需要安装与你的 vn.py 部署匹配的 `vnpy` 与 `vnpy_ctastrategy`。工作台实际导入的是 `backend/backtesting/cta_engine.py`，不会直接使用 site-packages 中的 vn.py CTA 回测引擎。若使用 RQData 下载行情，还需要安装 `rqdatac`。

## 配置

复制环境变量示例：

```powershell
Copy-Item .env.example .env
```

`.env` 支持以下配置：

- `GYRO_LLM_API_KEY`、`GYRO_LLM_BASE_URL`、`GYRO_LLM_MODEL`：自然语言策略生成。
- `GYRO_RQDATA_USERNAME`、`GYRO_RQDATA_PASSWORD`：RQData 行情下载。
- `GYRO_CORS_ORIGINS`：允许直接访问后端 API 的浏览器来源，多个来源用逗号分隔。
- `GYRO_TASK_STALE_AFTER_HOURS`：运行中或排队任务连续多久未更新后自动取消并归档，默认 `6` 小时；设为 `0` 可关闭。

RQData 凭据统一配置在项目根目录的 `.env`：

```text
GYRO_RQDATA_USERNAME=你的用户名
GYRO_RQDATA_PASSWORD=你的密码
```

不要提交 `.env`、RQData 密码或模型 API Key。

## 服务器 / 演示运行（无需 Node）

`frontend/dist` 已随代码提交，后端在同一端口直接提供页面。双击 `start-server.bat`（优先使用项目内 `.venv`），或运行 `python scripts/serve.py`，然后在浏览器打开 <http://127.0.0.1:8000>。前端改动后需在本地执行 `npm --prefix frontend run build` 并提交 `frontend/dist`。

## 本地开发

最简单的方式是在项目根目录双击 `start.bat`，或只运行一条命令：

```powershell
python scripts/dev.py
```

它会自动初始化数据库、在首次运行时安装前端依赖，并同时启动前后端。按 `Ctrl+C` 可一起关闭。下面是分别启动前后端的手动方式。

以下命令均从项目根目录运行。先初始化数据库：

```powershell
python scripts/init_db.py
```

启动后端：

```powershell
python -m uvicorn backend.main:app --reload
```

- 健康检查：<http://127.0.0.1:8000/api/health>
- API 文档：<http://127.0.0.1:8000/docs>

另开一个终端启动前端：

```powershell
npm --prefix frontend install
npm --prefix frontend run dev
```

默认工作台地址为 <http://127.0.0.1:5173>。开发服务器会将 `/api` 代理到 `http://127.0.0.1:8000`；只有后端位于其他地址时，才需要在构建前设置 `VITE_API_BASE_URL`。

## 工作台使用流程

### 1. 选择策略来源

启动配置提供三种方式：

1. **自然语言生成**：选择或新建策略描述文本，生成 vn.py CTA 策略代码。文本列表可按名称或最近编辑排序，并支持文件名、拼音和常用英文策略术语搜索；排序方式和启动草稿保存在浏览器本地。
2. **直接粘贴策略代码**：填写策略名称并粘贴完整 `strategy.py`。
3. **从本地上传策略代码**：直接选择单个 `.py` 文件，平台读取、预览并登记其代码。

本地上传和粘贴代码复用相同的后端流程：可选 AI 修正 → 后端校验与单位仓位规范化 → 策略登记 → baseline 回测 → 参数优化页面。AI 修正只有在返回结构化 `runnable` 状态时才会自动应用；仍依赖本地文件、外部数据或缺失依赖时会标为 `warning`，保留原代码等待人工处理。

### 2. 配置回测

填写：

- 标的与交易所，例如 `511380.SSE`
- 输入周期，例如 `1m`
- 回测起止日期
- 手续费率、滑点、资金、合约大小和最小价格变动

对于策略内部用 `BarGenerator` 将 1 分钟 K 线聚合为 60 分钟 K 线的策略，工作台输入周期应选择 **`1m`**，不要选择 `60m` 或 `1h`。

### 3. 行情覆盖与真实回测

提交前端请求时，工作台会检查所选标的、周期和日期范围的本地行情覆盖情况。缺失或不完整时，前端会尝试调用数据下载接口补齐行情；真实回测只读取 `storage/db/market_data.sqlite` 中的数据。

`mode="real"` 为默认模式。真实模式使用项目内适配引擎的委托撮合、停止单、逐日盈亏和统计逻辑，同时通过适配器从 `storage/db/market_data.sqlite` 读取 K 线，不依赖 vn.py 的全局 MySQL/SQLite 数据库配置。`mode="mock"` 仅用于离线测试或明确的模拟回退。

当前工作台数据层只落库 K 线，因此平台回测默认并仅开放该引擎的 `BAR` 模式。引擎本身保留 `TICK` 撮合能力；在本地 Tick 表、覆盖检查和下载链路接入前，请求 `data_mode="tick"` 会返回明确错误，不会静默改用 K 线。

### 4. 查看结果与优化

回测完成后可以查看：

- 策略累计收益与 Buy & Hold 对比
- 策略与 Buy & Hold 的回撤阴影及最大回撤
- 夏普、交易数与其他 vn.py 指标
- 日度结果、成交记录和策略代码
- 可优化参数及自动/手动网格优化结果

Optuna 默认最多评估 200 次。若所有已选参数都是离散范围且唯一组合不足 200 组，平台会自动使用 Optuna `GridSampler` 将每个组合只回测一次，不会用重复参数补足 200 次；组合超过 200 组或包含连续分布时使用 TPE 抽样 200 次。

AI 生成的参数范围会按 run 和 baseline 版本缓存，包含参数分类、是否启用、范围、步长、解释、约束、虚拟参数和风险提示。重新进入参数优化页面时会恢复缓存内容；再次点击“AI 生成参数范围”会重新请求并覆盖旧缓存。手动网格结果使用高密度 Top 10 表格，点击候选行会按需读取已缓存的 `daily_results` 并临时叠加曲线；行末“诊断”抽屉展示候选与 Baseline 的核心指标及轻量交易结构摘要，不会创建正式 variant，也不会保存完整候选成交记录。

参数表中的“本次默认值”可以直接编辑：未选中的参数会在本次优化中固定为该值，选中的参数仍按配置范围搜索。编辑只影响本次优化及其候选回测，不会改写策略源码、已有 baseline 或历史结果；隐藏的仓位和系统参数不可从该入口覆盖。

### 5. 加入策略池

接受某个 baseline 或优化变体后，可将其加入策略池。新快照以北京时间入池时刻生成 `pool_version` 和 `pool_item_id`，名称统一显示为“名称 | pool_version”。池快照会复制策略代码、配置、最终参数、结果、曲线、成交记录和用户备注，因此原 runtime run 被保留策略清理后，列表、详情、比较和重跑仍可独立工作。

从策略池选择“继续参数优化”时，平台读取池快照中的代码和最终参数，重新回测并创建一个新的 baseline run，再跳转到参数优化页；不会复制旧 run 的 variants。新 run 的 `manifest.lineage` 只记录系统来源关系，和用户可编辑的 `notes.md` 备注相互独立。

### 6. 策略研究

将候选策略加入策略池后，可在“策略研究”页面选择一个池快照进行分析。页面会读取快照中的策略代码、回测配置、固定参数、收益曲线和备注；研究结果单独保存，不会修改策略池快照或原参数优化结果。

**参数热力图**用于观察两个参数附近是否存在连续的有效区域：

- 横轴和纵轴选择两个不同的数值参数，并分别设置最小值、最大值和步长。
- 每个参数至少需要两个有效取值，两个维度的组合总数最多为 100 组。
- 评分指标可选择超额收益或 Sharpe；平台使用真实回测逐一评估组合。
- 热力图会标记当前参数与当前指标最优组合，并按指标为正的组合比例给出“较稳定 / 一般 / 较敏感”的提示。该提示是当前网格内的启发式摘要，不代表未来收益保证。

**滚动优化**用于检查滚动选参的样本外表现：

- 选择 1～3 个参数；每个训练窗口的参数组合总数必须在 2～100 组之间。
- 训练窗口可设置为 6～120 个月，默认 24 个月；样本外测试窗口固定为 6 个月，并每 6 个月向前滚动。
- 每个窗口只使用训练期数据按 Sharpe 选参，再将选出的参数用于紧随其后的 6 个月样本外回测。
- 滚动优化主流程会保存每个窗口的训练期完整参数网格；结果生成后，可点击“计算全量样本外”按需复测相同参数横截面，无需每次运行滚动优化都承担这部分计算。
- 全量样本外分析会计算训练 Sharpe 与样本外 Sharpe 排名的 Spearman Rank IC；结果写回当前实验并缓存，重复进入页面不会重新计算。
- 参数横截面按训练排名从低到高分为最多五组，展示各组样本外 Sharpe、分组单调性、训练前 20% 参数的样本外提升，以及训练最优参数的样本外百分位。
- 页面会将所有完整样本外窗口拼接成曲线，并与策略池快照中的固定参数在相同测试区间进行对照。
- 每个样本外窗口均独立冷启动，不继承上一窗口的持仓或策略内部状态；汇总指标不包含训练期表现。

研究前应确保整个训练和测试区间的本地行情完整。常规滚动优化的主要计算量约为“窗口数 × 参数组合数”，另加滚动选中参数与固定参数对照；点击“计算全量样本外”后，再增加约“窗口数 × 参数组合数”的计算。旧实验没有保存训练网格时，第一次全量分析还会补算训练横截面。每个实验保存到 `storage/runtime/research/<pool_item_id>/<experiment_id>/result.json`，重新进入页面时会恢复最近一次热力图和滚动优化结果。

## 曲线与最大回撤口径

工作台的策略曲线使用单位仓位累计收益口径：

```text
C(t) = Σ(日 net_pnl / 昨日 close_price) × 100
DD(t) = C(t) - max(C(0...t))
最大回撤 = min(DD(t))
```

曲线、曲线最大回撤、优化表现表和策略池比较使用这一口径。策略曲线和 Buy & Hold 都会计算并展示各自的回撤阴影。它与 vn.py 基于账户资金 `balance` 计算的账户回撤是不同概念，页面不会将两者混为同一展示指标。

为了使不同策略可比，本地上传和直接粘贴的策略在登记时会检查 `fixed_size`：不是 `1` 时平台会自动将实际回测代码标准化为 `fixed_size = 1`，并在页面提示；原始上传文本仍作为来源记录保存。

## API 概览

主要 API：

| 目的 | API |
| --- | --- |
| 健康检查 | `GET /api/health` |
| 自然语言源文件 | `GET/POST /api/natural-language/sources` |
| 生成策略 | `POST /api/strategies/generate` |
| 从策略 ID 创建 baseline | `POST /api/research/baseline` |
| 从直接代码创建 baseline | `POST /api/research/baseline-from-code` |
| 行情覆盖、下载、标的 | `/api/data/coverage`、`/api/data/download`、`/api/data/symbols` |
| run、正式曲线、候选曲线、成交 | `/api/runs` |
| 参数优化 | `/api/optimization/methods`、`/api/optimization/search-space`、`/api/optimization/suggest-space`、`/api/optimization/run` |
| 策略池、备注、继续优化 | `/api/pool` |
| 虚拟组合管理、刷新与净值导出 | `/api/portfolios` |
| 策略研究上下文 | `GET /api/strategy-research/pool/{pool_item_id}/context` |
| 参数稳定性热力图 | `POST /api/strategy-research/pool/{pool_item_id}/heatmap` |
| 滚动优化检验 | `POST /api/strategy-research/pool/{pool_item_id}/walk-forward` |
| 滚动优化全量样本外分析 | `POST /api/strategy-research/pool/{pool_item_id}/walk-forward/{experiment_id}/rank-analysis` |
| 任务 | `/api/tasks` |

完整请求与响应结构以运行中的 <http://127.0.0.1:8000/docs> 为准。

## 数据与存储

- `storage/db/app.sqlite`：策略、任务、run、variant、策略池、虚拟组合和产物索引。
- `storage/db/market_data.sqlite`：本地 K 线、覆盖范围和下载任务。
- `storage/runtime/runs/<run_id>/`：临时运行产物，包括 `strategy.py`、`config.json`、`result.json`、曲线与成交 CSV。
- `storage/runtime/research/<pool_item_id>/<experiment_id>/`：参数热力图与滚动优化实验结果。
- `storage/pool/strategies/<pool_item_id>/`：长期池快照。

`scripts/init_db.py` 使用 `CREATE TABLE IF NOT EXISTS`，可重复运行，不会删除已有表。

## 测试与构建

后端测试：

```powershell
python -m pytest -q
```

前端构建：

```powershell
cd frontend
npm run build
```

## 当前限制与注意事项

- 本项目面向本地研究工作流，不是多用户生产交易系统。
- 真实回测依赖本地行情完整性；没有本地数据时应先下载行情。
- 自然语言生成需要可用模型服务；自动化测试不依赖真实模型、RQData 或网络。
- 上传和粘贴的策略代码会在后端回测环境加载。只应使用你信任的策略文件。
- 策略代码应定义一个继承 `vnpy_ctastrategy.CtaTemplate` 的公开策略类，并实现平台所需回调。
- README 描述的是当前工作台行为；历史阶段性实现细节以 Git 提交记录为准。
