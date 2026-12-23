# Paper Review Studio

[English](./README.md) | **简体中文**

> **一句话简介**：这是一个专为“人 + AI 协作写论文”打造的本地离线审阅工作台。AI 帮你审稿或改稿时，不必在聊天框里硬啃大段文本，也不用担心它直接改坏原稿——你可以在浏览器（电脑和手机均可）里像用 Google Docs + GitHub PR 一样，逐词对比 Markdown / LaTeX 改动、划词批注或直接手改、预览不污染原稿的 `latexdiff` 红线 PDF 并核对页数，确认满意后再一键安全合并进正式论文。

同时它也打包为可复用的 Agent Skill，支持 **Markdown 草稿**、**LaTeX 源码**、**离线 PDF 批注 / 红线对比** 与 **GitHub 风格 PR 审阅合并流** 四视图一体化工作台，并内置中 / EN 双语界面切换。

## 推荐工作流：智能体对话改稿，网页可视化验收

日常写论文时，真正的讨论、审稿和改稿都发生在你的 **AI 智能体对话**（Antigravity / Claude Code / Codex / Paseo 等）里；Paper Review Studio 的定位是配在对话旁边的**可视化审阅台**——**对话负责写，网页负责看、批注和拍板**，彻底告别在聊天框里硬啃大段 diff 或盲猜排版是否超页。

```mermaid
flowchart LR
  C["1. 智能体对话改稿<br/>讨论 / 盲审 / 重写"] -->|"直接落盘 + 打快照"| V["2A. 网页看 Diff 与红线 PDF<br/>/ · /en · /pdf"]
  C -->|"显式要求提 PR（不改原稿）"| P["2B. 网页像 GitHub 一样审 PR<br/>/prs/pr-001"]
  V -->|"顺手双击微调<br/>或划词 / 框选留批注"| F["3. 回到智能体对话<br/>让 AI 读批注继续改"]
  P -->|"逐词 Diff + 双击可视化改稿<br/>+ 沙盒红线 / 预览 PDF"| D{"确认合入？"}
  D -->|"Merge（三方合并 + 失败自动回滚）"| V
  D -->|"Request Changes → 复制意见"| C
  F --> C
```

按改稿阶段与风险，日常推荐配合使用两条工作流：

### 模式 A · 快节奏迭代（对话直接改稿 → 网页可视化看变化与留批注）
适合初稿写作、大段重构或逐轮结构打磨：
1. **常驻审阅服务**：初始化工作区保存初始快照（`v1` / `en-v1`），让 `review_server.py` 常驻本地（也可配合反向隧道在手机端随时看）。
2. **在智能体对话里改稿**：直接让对话中的 AI（或多个并行分节审稿代理）修改稿件并打快照（`v2`、`en-v2`…）；即使暂不打新快照，网页也会自动展示 `最新版 → live` 实时差异。
3. **切到网页可视化验收**：打开 `/`（Markdown）、`/en`（LaTeX 逐词 Diff）或 `/pdf`（`latexdiff` 红线 PDF），并排逐词核对每一处修改、表格变动与页数。
4. **小改动顺手改，大改动留批注回传对话**：
   - **改几个词**：直接**双击段落原位编辑**（LaTeX 默认进入**可视化芯片模式**，直接敲 `15%` 自动转义，引用/公式锁定不怕误坏），保存即同步；
   - **需要深度重写**：在网页划词或按住 `Shift` 框选 PDF 区域留批注，然后回到智能体对话说一句：**“读取 `.review-studio/` 里未解决的批注，按章节逐条评估并修改”**，开启下一轮闭环。

### 模式 B · 审慎精修 / 多 Agent 并行（对话提 PR → 网页审核后再 Merge）
适合投稿前精修、敏感实验口径微调，或多个智能体会话同时改不同章节（例如共同修改 `references.bib` 怕撞车）：
1. **显式要求提 PR**：在对话里明确告诉智能体：**“不要直接改 `paper/`，把你这批改稿草稿提成一个 PR 到审阅服务。”**（系统默认绝不主动提 PR，完全由你显式触发。）
2. **在 `/prs/<id>` 逐文件验收与微调**：像审 GitHub PR 一样看渲染逐词 Diff 和源码行号 Diff；觉得某句差一点，直接**双击该段在 PR 内原位微调**（只递增 `rev 2`，依然不动正式 `paper/`）。
3. **沙盒预览红线 PDF 与页数**：点开 **Redline PDF** 和 **Preview PDF**，在不污染正式稿的前提下确认最终排版、总页数变化（如 `15p → 16p`）、`Overfull \hbox` 计数与引用完整性。
4. **一键安全合并或退回续改**：
   - 满意点 **Merge**：自动做三方行级合并防撞车、写入正式稿并重编 PDF（若 LaTeX 编译失败自动回滚原稿，零损坏风险）；
   - 还想让 AI 改一轮：在对应行留批注，点 **Request Changes → 复制**，直接粘贴回原智能体对话，Agent 改完后自动往同一个 PR 推送 `rev 2`。

## 核心特性

- **Markdown 视图 · `/`** — 顶部单行吸顶工具栏，支持任意两个快照版本（`v1`–`vN` / `live`）对比；`[` / `]` 逐处跳转变更，`⌘K` / `Ctrl+K` / `/` 全文搜索；并排、行内、纯净阅读三种模式无缝切换并自动保持阅读位置；宽表格支持横向联动滚动、首列固定与全宽上下对照。
- **LaTeX 视图 · `/en`** — 自动按主文件 `\input` / `\include` 顺序解析章节，支持渲染逐词 Diff（内置离线 KaTeX 公式渲染，兼容常见零参自定义宏）与 Raw LaTeX 源码对照，支持随时保存版本快照（`en-v1`、`en-v2`…）。
- **PDF 视图 · `/pdf`** — 内置离线 PDF.js 4.10.38 高清（HiDPI）渲染，支持原稿 PDF 与 `latexdiff` 红线 PDF 切换；支持双栏划词高亮、`Shift` 拖框、`Shift` 点击图钉与整页批注；移动端与桌面端缩放后均支持自由横向平移（桌面按住空格或中键拖动，手机双指缩放/栏宽 `185%` 横滑）。
- **PR 审阅流 · `/prs`** — [GitHub 风格的本地改稿提案工作台](#审阅-agent-提交的改稿-pr)：Agent 在不修改正式稿件的前提下提交 PR，审阅者在网页端查看渲染逐词 / 源码行号 Diff、行内留评审批注、直接在 PR 内手动编辑或解决冲突、在独立沙盒构建 Redline PDF 与 Preview PDF 检查页数与溢行警告，再执行带三方合并与编译失败自动回滚的 **Merge**。
- **全视图刷新位置记忆 & 移动端适配** — `/`、`/en`、`/pdf`、`/prs`、`/prs/<id>` 均自动记忆当前阅读页码/段落锚点、缩放倍率、子标签页与筛选条件，刷新或重开浏览器误差 ≤ 2px；完整适配 `390×844` 手机端（52px 单行顶栏、`☰` 侧栏抽屉、`⋯` 操作面板、触屏批注条与暗色/浅色主题同步）。
- **并发安全的批注与内联编辑** — 各视图独立持久化批注（`user_annotations.json`、`en_annotations.json`、`pdf_annotations.json`），支持编辑、解决/重开、筛选与一键导出 Markdown；所有批注与源码保存均带原子写入与 SHA-256 ETag 并发保护，冲突时返回 HTTP `412` 并保留未保存草稿。
- **多阶段学术审稿流程** — [SKILL.md](./SKILL.md) 与 [review-prompts.md](./references/review-prompts.md) 内置分节并行盲审、批注闭环裁决、声称强度校准、顶会风格精修与无先验二审模板。

## 环境要求

- **基础运行**：macOS 或 Linux，**Python 3.9+**（仅依赖 Python 标准库即可启动本地服务、源码对比与全部单元测试）。KaTeX 与 PDF.js 已离线打包在仓库内，无需联网即可浏览已有 PDF 与渲染公式。
- **LaTeX 编译与红线 PDF（可选，仅针对可信 LaTeX 项目）**：需安装 TeX Live（`pdflatex`、论文所需宏包及按需 `bibtex`）；生成红线对比 PDF 额外需要 `latexdiff`。缺少工具时界面会返回清晰提示，编译失败绝不会覆盖上一次成功的 PDF。
- **可选辅助工具**：Poppler 的 `pdfinfo`（用于精确统计 PDF 页数）；Chrome / Chromium（用于独立导出 Markdown A4 PDF 或运行浏览器端到端回归测试）。

## 仓库目录结构

```text
paper-review-studio/
├── SKILL.md                      # Agent Skill 规范说明（Antigravity / Claude Code / Codex / Paseo）
├── README.md                     # 英文说明文档
├── README.zh-CN.md               # 中文说明文档
├── scripts/
│   ├── init_workspace.py         # 扫描论文目录，生成 review_config.json 与初始 v1 快照
│   ├── snapshot_version.py       # 为当前 Markdown 稿件打 vN 快照并归档已处理批注
│   ├── review_server.py          # 本地四视图审阅服务（Markdown / LaTeX / PDF / PRs）
│   ├── ui_i18n.py                # 英文与简体中文界面文案和语言切换
│   ├── submit_pr.py              # 按用户显式要求提交或更新本地改稿 PR 的 CLI
│   ├── pr_engine.py              # PR 存储、三方冲突检测、沙盒红线/预览 PDF、手动编辑与安全合并引擎
│   ├── latex_diff.py             # LaTeX 版本快照、分章逐词 Diff 与 latexdiff 红线 PDF 构建
│   └── export_pdf.py             # Tone UI 风格 A4 PDF 离线导出器（Headless Chrome + KaTeX）
├── assets/
│   ├── pdfjs/                    # 离线 PDF.js 4.10.38、Worker、CMaps 与标准字体
│   └── katex/                    # 离线 KaTeX CSS、JS 与字体
├── tests/                        # 标准库单元测试、HTTP 服务测试与 Playwright 浏览器 E2E 回归测试
└── references/
    └── review-prompts.md         # 5 轮 PC 审稿与 Rebuttal 提示词模板
```

---

## 作为 Agent Skill 安装

将本仓库克隆到全局或项目级 skills 目录即可：

```bash
# 全局安装（Antigravity / Claude Code / Codex）
git clone https://github.com/Chengxin-Xu/paper-review-studio.git ~/.agents/skills/paper-review-studio

# 或 Antigravity 全局配置目录
git clone https://github.com/Chengxin-Xu/paper-review-studio.git ~/.gemini/config/skills/paper-review-studio

# 或项目本地安装
git clone https://github.com/Chengxin-Xu/paper-review-studio.git .agents/skills/paper-review-studio
```

---

## 快速开始（CLI）

在 skill 目录下执行以下命令；建议让审阅服务保持在独立终端运行，同时在另一终端编辑与打快照。

```bash
# 1. 从按章节拆分的 Markdown 目录初始化审阅工作区
python3 scripts/init_workspace.py \
  --source ./paper \
  --workspace ./.review-studio \
  --title "MyPaper" \
  --venue "USENIX Security" \
  --v1-label "v1 · 初始原稿"

# 2. 启动本地可视化审阅与批注服务
python3 scripts/review_server.py --workspace ./.review-studio --port 18765
# 浏览器打开 http://127.0.0.1:18765/

# 3. 论文改完一轮后，保存 v2 快照（可选归档已处理批注）
python3 scripts/snapshot_version.py \
  --workspace ./.review-studio \
  --label "v2 · 首轮 PC 修订" \
  --archive-annotations
# 刷新 http://127.0.0.1:18765/ 即可对比 v1 → v2

# 4. 将任意 Markdown 版本导出为 Tone UI 风格 A4 PDF（需安装 Chrome/Chromium）
python3 scripts/export_pdf.py \
  --workspace ./.review-studio \
  --version v2 \
  --output ./paper/MyPaper_v2.pdf
```

---

### 接入 LaTeX 稿件或已有 PDF

初始化新工作区时可在 `init_workspace.py` 追加 `--paper-dir ./tex --page-limit 13`（均为可选参数），也可直接在 `review_config.json` 中配置 `paper_dir`、`venue`、`page_limit` 与 `public_url`（相对路径以工作区目录为基准；只有设置了 `page_limit` 时 PDF 视图才会显示页数上限提示）。

在 `review_config.json` 中设置 `"language": "auto"`、`"en"` 或 `"zh"`。省略或无效时自动跟随浏览器语言。点击主题按钮旁的 **中 / EN** 即可切换，手机上可在 **⋯** 菜单中找到。浏览器会记住选择，并在所有视图和标签页间同步。链接中的 `?lang=en` 或 `?lang=zh` 优先级最高，仅对当前页面生效。正文、自定义标签和批注内容保持原样。

顶部默认四个标签页为 **Markdown | LaTeX | PDF | PRs**。如需自定义标签名称及浏览器标题，可在 `review_config.json` 中配置：

```json
{
  "tab_labels": {
    "markdown": "中文稿",
    "latex": "英文源码",
    "pdf": "排版 PDF",
    "prs": "改稿提案"
  }
}
```

对于已有工作区，可直接通过命令行参数指定 LaTeX 目录或独立 PDF：

```bash
python3 scripts/review_server.py --workspace ./.review-studio --paper-dir ./tex --port 18765
```

服务端支持 `--host`（仅限回环地址）、`--port`、`--main-tex`（默认 `main.tex`）与 `--pdf`（默认 `<paper-dir>/main.pdf`）。仅传 `--pdf ./draft.pdf` 即可对任意独立 PDF 做离线批注；纯 Markdown 工作区同样支持完整的 PR 审阅流（仅关闭 LaTeX PDF 预览）。

LaTeX 版本管理 CLI 统一输出 JSON，可在另一终端执行：

```bash
# 保存当前 LaTeX 快照（en-v1、en-v2...）
python3 scripts/latex_diff.py snapshot --workspace ./.review-studio --paper-dir ./tex --label "初稿"
# 列出所有版本
python3 scripts/latex_diff.py list --workspace ./.review-studio --paper-dir ./tex
# 分章逐词 Diff
python3 scripts/latex_diff.py section-diff --workspace ./.review-studio --paper-dir ./tex --base en-v1 --target en-v2
# 构建 latexdiff 红线 PDF（加 --force 可绕过缓存）
python3 scripts/latex_diff.py redline --workspace ./.review-studio --paper-dir ./tex --base en-v1 --target live
```

解析器按主文件中未注释的 `\input{...}` 与 `\include{...}` 顺序发现章节；若主文件未拆分子文件，则依次回退至排序后的 `sections/*.tex`、顶层其他 `.tex` 文件或主文件正文。如需自定义快照前缀，可在配置中设置 `snapshot_prefix` 或传 `--prefix rev-`。

---

### 审阅 Agent 提交的改稿 PR

> **显式触发原则（Opt-in）**：**PR 提交为严格按需机制。只有在用户明确要求“提交 PR / 走 PR 审阅 / 不直接落盘”时，Agent 才应调用 `submit_pr.py` 创建或更新 PR；默认绝不主动向审阅服务提交未经请求的 PR。** 普通的审稿、改稿、编译或打快照请求不构成提交 PR 的授权。所有 PR 数据均保存在本地工作区（`<workspace>/prs/`），不涉及 Git commit、push 或外部托管账号。

#### 1. 提交与更新 PR（不改动正式原稿）

将修改后的候选文件放在正式稿件目录之外（如 `/tmp`），使用相对于源码根目录的路径通过 `scripts/submit_pr.py` 提交：

```bash
# 提交新 PR（例如修改 sections/intro.tex）
python3 scripts/submit_pr.py \
  --workspace ./.review-studio \
  --paper-dir ./paper \
  --title "Clarify the introduction" \
  --author "Reviewer" \
  --session "review-1" \
  --summary-file /tmp/summary.md \
  --file sections/intro.tex=/tmp/intro.tex

# 根据审阅意见向同一个 PR 推送新修订（rev 2）
python3 scripts/submit_pr.py \
  --workspace ./.review-studio \
  --paper-dir ./paper \
  --pr pr-001 \
  --note "Address review comments" \
  --stdin-json < /tmp/revision.json
```

支持五种输入方式：`--file REL=PATH`（可重复）、`--delete REL`、`--dir <暂存目录>`、`--patch <标准 unified diff>`（内存严格校验上下文打补丁，绝不触碰原稿）以及 `--stdin-json`（如 `{"files":{"sections/intro.tex":"Revised text.\n","obsolete.tex":null}}`）。在纯 Markdown 工作区中，请通过 `--paper-dir` 显式传入 `source_dir`；在 `review_config.json` 配置 `public_url` 或传 `--base-url` 可直接输出可点击的审阅链接。

#### 2. 网页端 Diff、批注与手动编辑 PR

- 打开 `/prs` 按状态（`Active` / `Merged` / `Closed` / `All`）筛选或按标题、作者、文件名搜索；顶栏 `PRs` 徽章实时显示待处理 PR 数量。
- 打开 `/prs/<id>`（如 `/prs/pr-001`）进入 GitHub 风格审阅页：
  - **Files Changed**：支持 **渲染逐词 Diff**（含离线 KaTeX）与 **源码行号 Unified Diff** 切换，`[` / `]` 跳转变更；手机端可通过 `☰` 抽屉选文件；可在任意渲染段落或源码行上添加、解决/重开评审批注。
  - **退回修改（Request Changes）**：点击后将 PR 标为待修改，并汇总未解决批注与 `submit_pr.py --pr <id>` 续传命令，点击 **复制** 即可发回原 Agent。
  - **手动编辑 PR**：在 `Open` / `Changes Requested` 状态的 PR 中，双击段落文字直接原位编辑，也可点 **「编辑」**。双击源码中未删除的行会打开 **「编辑整文件」** 并定位到该行。用 `⌘/Ctrl+Enter` 保存为新修订（保留原作者信息，绝不改动正式 `paper/`），用 `Shift+⌘/Ctrl+Enter` 保存并立即重编沙盒红线 PDF；遇并发修改（HTTP `409` / `412`）时保留草稿并支持对比最新版。
  - **冲突解决**：若目标文件在 PR 打开后被其他改稿修改且存在重叠行冲突，可点击 **「解决冲突并编辑」** 直接在编辑器内处理三方冲突标记并刷新该文件的 PR 基线，无需改动正式稿件。

#### 3. 沙盒红线 PDF、预览 PDF 与安全合并

- **Redline PDF / Preview PDF**：在独立临时沙盒中基于当前正式稿 + 所选 PR 文件执行 `latexdiff` 与 `pdflatex`，实时展示页数、页数变化（`Δ`）、水平溢行（`Overfull \hbox`）数量以及未定义引用/文献计数，并通过离线 PDF.js 预览。修改正式稿、切换勾选文件或推送新修订会自动失效对应缓存。（注意：沙盒隔离构建输出，不作为不可信 TeX 代码的安全隔离边界。）
- **Merge 合并**：重新校验当前修订号与所选文件，自动对非重叠改动执行**三方行级合并**（保留多会话对 `references.bib` 等文件的并行修改），对重叠冲突阻断覆盖；支持按文件勾选部分合并；默认合并后同步最新快照，也可勾选顺便保存为新的带标签快照；开启自动重编 PDF 时，若 LaTeX 编译失败会**自动回滚正式目录中的所有文件变更**并展示编译日志。已合并或已关闭的 PR 永久保留历史 Diff 供追溯。

#### 4. 本地 JSON HTTP API 概览

所有写操作接口均受回环地址与同源校验保护：

- `GET /api/prs`、`POST /api/prs`、`GET /api/prs/<id>`、`POST /api/prs/<id>/update`
- `GET /api/prs/<id>/source?file=<path>`、`POST /api/prs/<id>/edit`（支持 `mode`: `block` / `file` / `resolve_conflict`，校验 `expected_rev` 与 `expected_etag`，支持可选 `rebuild_preview`）
- `POST /api/prs/<id>/preview`、`GET /api/prs/<id>/pdf`
- `POST /api/prs/<id>/merge`（支持 `selected_files`、`expected_rev`、`sync_latest`、`create_snapshot`、`rebuild_pdf`；冲突返回 `409`，编译失败回滚返回 `422`）
- `POST /api/prs/<id>/request-changes`、`POST /api/prs/<id>/feedback`（可选 `"lang": "en"` 或 `"lang": "zh"`，默认英文）、`POST /api/prs/<id>/close`、`POST /api/prs/<id>/reopen`
- `GET / POST /api/prs/<id>/comments`（带 `If-Match` / `expected_etag` `412` 并发保护）

---

### 在线编辑正式稿件（`/` 与 `/en`）

双击段落文字直接原位编辑，也可以点 **「编辑」**。并排模式保留左侧原文，拖选文字仍可批注。要编辑整个文件，请点 **「编辑整章」**（`/`）或 **「编辑整节 .tex」**（`/en`）。

在 `/en` 和可编辑的 PR 中，普通 LaTeX 段落默认用 **可视化** 模式。直接输入 `15%` 即可，保存时会自动转义。引用、交叉引用、行内公式和宏显示为锁定的标签，双击标签可切到 **源码** 并选中原文。编辑器会记住模式偏好。复杂结构和整文件始终用源码编辑。

- `⌘/Ctrl+Enter` 保存，`Esc` 取消；在 `/en` 中按 `Shift+⌘/Ctrl+Enter` 可 **保存并重编 PDF**（编译失败时保留已保存源码与上一版可用 PDF，并在编辑器内展示日志）。
- 保存后同时更新正式稿件与当前最新快照，历史快照始终保持只读；如需保留旧版请先点击 **保存快照**。
- 每次保存均校验完整文件的 SHA-256 ETag；若磁盘文件已被其他工具修改，返回 HTTP `412` 并保留编辑器中的草稿以便合并。
- 对应 API：`GET / POST /api/md/source|edit|snapshot`、`GET / POST /api/en/source|edit`。

---

## 运行测试

仅使用 Python 标准库即可运行全部单元与 HTTP 服务回归测试：

```bash
python3 -m unittest discover -s tests -v
```

如本机已安装 Chrome、Node.js、TeX Live、`latexdiff` 与 `pdfinfo`，还可运行独立隔离的浏览器端到端回归测试（测试会自动使用临时目录并关闭临时端口）：

```bash
uv run --with playwright tests/i18n_browser.py
uv run --with playwright tests/pr_workflow_browser.py
uv run --with playwright tests/pr_edit_browser.py
uv run --with playwright tests/pr_position_browser.py
uv run --with playwright tests/reading_position_browser.py
uv run --with playwright tests/pdf_panning_browser.py
```

---

## 致谢与许可

- 视觉设计令牌受 [ToneNote / Tone UI](https://github.com/realchendahuang/tonenote) 启发（Radix Sand 配色与克制排版体系）。
- 公式渲染由离线打包的 [KaTeX](https://katex.org/)（MIT License）驱动。
- PDF 渲染采用离线打包的 [PDF.js 4.10.38](https://github.com/mozilla/pdf.js)（[Apache-2.0](./assets/pdfjs/LICENSE)），内含 [CMaps](./assets/pdfjs/cmaps/LICENSE) 与 [标准字体](./assets/pdfjs/standard_fonts/) 及其各自许可声明。
- Paper Review Studio 基于 [MIT License](./LICENSE) 开源发布。
