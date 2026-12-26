# Paper Review Studio

**简体中文** | [English](./README.en.md) [![License: MITNC-1.1](https://img.shields.io/badge/License-MITNC--1.1-red.svg)](./LICENSE)

Paper Review Studio 是一个本地论文审阅工作台。和智能体一起改稿时，你可以逐词对照 Markdown 和 LaTeX 稿件，在 PDF 上做批注，也可以先审阅改稿提案，再决定哪些改动写入原稿。

既可以把它装成 Agent Skill，也可以直接在电脑或手机浏览器里使用 **Markdown、LaTeX、PDF、PRs** 四个视图。KaTeX 和 PDF.js 支持离线使用，界面可在中文和英文之间切换。

## 推荐工作流

把 **智能体对话** 和 **Paper Review Studio** 并排打开：在对话里讨论和改稿，在浏览器里可视化看逐词 Diff、检查排版并决定是否合入。

**PR 为显式触发（Opt-in）。** 只有在你明确要求时，智能体才会新建或更新 PR；合并始终由你确认。

### 用同一个 PR 持续精修

```mermaid
flowchart TD
  A["在智能体对话里讨论并改稿"] -->|"明确要求提 PR"| B["在 Studio 里看逐词 Diff"]
  B -->|"微调措辞或留批注"| C["回对话继续改或双击原位改"]
  C -->|"更新同一个 PR"| B
  B -->|"文字定稿"| D["检查沙盒红线 PDF 与预览 PDF"]
  D -->|"确认合入"| E["一次安全合并"]
```

1. **[提交一条 PR](#审阅-agent-提交的改稿-pr)。** 在对话里要求智能体将改稿提交为 Studio PR 且不改动 `paper/`。后续多轮修订都复用这同一个审阅链接（如 `/prs/pr-001`），无需每改一次就保存一份原稿快照。
2. **连着上下文看 Diff。** 在 **文件变更** 中按 `[` 和 `]` 逐处查看词级对比，需要核对行号、引文或公式时切到 **源码对比**。
3. **对话迭代或网页直接手改。**
   - 较大改写直接在对话里让智能体更新同一个 PR，然后刷新原标签页验收（阅读位置会自动保持）。
   - 只差几个词时，直接在 **PR 里双击段落原位编辑**——LaTeX 默认进入 **可视化** 模式，输入 `15%` 自动转义，引用、交叉引用与公式锁定为芯片不怕误坏。
   - 攒了多条意见时，可逐行添加批注，点 **退回修改 → 复制反馈** 贴回对话让智能体推新修订。
4. **核对排版，一次合并。** LaTeX 稿件在 PR 沙盒中构建 **红线 PDF** 与 **预览 PDF**，核对页数限制、溢行和引用完整性。确认勾选的文件后点 **合并进原稿**（支持三方合并保留非重叠改动，编译失败自动回滚）。

### 直接改初稿

写初稿时，可以先保存快照，再让智能体直接改稿。到 Markdown（`/`）或 LaTeX（`/en`）对照快照和 `live`，在 `/pdf` 检查重新编译的 PDF，把未解决的批注带回对话。 **在 `/` 或 `/en` 双击段落并保存，会同时更新原稿和最新快照。** 要保留上一版，先另存一份快照再改。

## 核心特性

- **Markdown 视图 · `/`** — 顶部单行吸顶工具栏，支持任意两个快照版本（`v1`–`vN` / `live`）对比；`[` / `]` 逐处跳转变更，`⌘K` / `Ctrl+K` / `/` 全文搜索；并排、行内、纯净阅读三种模式无缝切换并自动保持阅读位置；宽表格支持横向联动滚动、首列固定与全宽上下对照。
- **LaTeX 视图 · `/en`** — 自动按主文件 `\input` / `\include` 顺序解析章节，支持渲染逐词 Diff（内置离线 KaTeX 公式渲染，兼容常见零参自定义宏）与 Raw LaTeX 源码对照，支持随时保存版本快照（`en-v1`、`en-v2`…）。
- **PDF 视图 · `/pdf`** — 内置离线 PDF.js 4.10.38 高清（HiDPI）渲染，支持原稿 PDF 与 `latexdiff` 红线 PDF 切换；支持双栏划词高亮、`Shift` 拖框、`Shift` 点击图钉与整页批注；移动端与桌面端缩放后均支持自由横向平移（桌面按住空格或中键拖动，手机双指缩放/栏宽 `185%` 横滑）。
- **PR 审阅 · `/prs`** — [明确要求智能体提交本地改稿提案](#审阅-agent-提交的改稿-pr)，逐文件核对、批注或手改，在沙盒里检查 PDF，最后选择要合并的文件。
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
├── README.md                     # 中文说明文档（默认）
├── README.en.md                  # 英文说明文档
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
git clone https://github.com/Nanah0sh1/paper-review-studio.git ~/.agents/skills/paper-review-studio

# 或 Antigravity 全局配置目录
git clone https://github.com/Nanah0sh1/paper-review-studio.git ~/.gemini/config/skills/paper-review-studio

# 或项目本地安装
git clone https://github.com/Nanah0sh1/paper-review-studio.git .agents/skills/paper-review-studio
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

> **只有用户明确要求，智能体才能新建或更新 PR。** 审稿、起草、编译、保存快照或要求“先别动原稿”，都不构成提交授权。合并需要单独确认。提案保存在本地工作区（`<workspace>/prs/`），无需 Git 提交、推送或外部托管账号。

#### 1. 提交与更新 PR（不改动正式原稿）

将修改后的候选文件放在正式稿件目录之外，使用相对于源码根目录的路径通过 `scripts/submit_pr.py` 提交。更新已有文件时，以 PR 中的最新候选稿为准，提交该文件的完整内容。没提交的文件保留原有提案。

```bash
# 提交新 PR（例如修改 sections/intro.tex）
python3 scripts/submit_pr.py \
  --workspace ./.review-studio \
  --paper-dir ./paper \
  --title "Clarify the introduction" \
  --author "Reviewer" \
  --session "review-1" \
  --summary-file ./candidate/summary.md \
  --file sections/intro.tex=./candidate/intro.tex

# 按作者确认的措辞，更新同一个 PR
python3 scripts/submit_pr.py \
  --workspace ./.review-studio \
  --paper-dir ./paper \
  --pr pr-001 \
  --note "Limit the claim to survey respondents" \
  --stdin-json < ./candidate/revision.json
```

支持五种输入方式：`--file REL=PATH`（可重复）、`--delete REL`、`--dir <暂存目录>`、`--patch <标准 unified diff>`（内存严格校验上下文打补丁，绝不触碰原稿）以及 `--stdin-json`（假设整个示例文件只有一句话，可传 `{"files":{"sections/intro.tex":"Most respondents preferred the new format.\n"}}`）。只有要提议删除某个文件时，才把该文件的值设为 `null`。在纯 Markdown 工作区中，请通过 `--paper-dir` 显式传入 `source_dir`；在 `review_config.json` 配置 `public_url` 或传 `--base-url` 可直接输出可点击的审阅链接。

#### 2. 网页端 Diff、批注与手动编辑 PR

- 打开 `/prs` 按状态（`Active` / `Merged` / `Closed` / `All`）筛选或按标题、作者、文件名搜索；顶栏 `PRs` 徽章实时显示待处理 PR 数量。
- 打开 `/prs/<id>`（如 `/prs/pr-001`）进入 GitHub 风格审阅页：
  - **Files Changed**：支持 **渲染逐词 Diff**（含离线 KaTeX）与 **源码行号 Unified Diff** 切换，`[` / `]` 跳转变更；手机端可通过 `☰` 抽屉选文件；可在任意渲染段落或源码行上添加、解决/重开评审批注。
  - **退回修改（Request Changes）** 会将 PR 标为待修改，并汇总未解决批注与 `submit_pr.py --pr <id>` 命令。点 **复制反馈**，把内容粘回智能体对话，并明确要求更新同一个 PR。
  - **手动编辑 PR**：在 `Open` / `Changes Requested` 状态的 PR 中，双击段落文字直接原位编辑，也可点 **「编辑」**。双击源码中未删除的行会打开 **「编辑整文件」** 并定位到该行。用 `⌘/Ctrl+Enter` 保存为新修订（保留原作者信息，绝不改动正式 `paper/`），用 `Shift+⌘/Ctrl+Enter` 保存并立即重编沙盒红线 PDF；遇并发修改（HTTP `409` / `412`）时保留草稿并支持对比最新版。
  - **冲突解决**：若目标文件在 PR 打开后被其他改稿修改且存在重叠行冲突，可点击 **「解决冲突并编辑」** 直接在编辑器内处理三方冲突标记并刷新该文件的 PR 基线，无需改动正式稿件。

#### 3. 沙盒红线 PDF、预览 PDF 与安全合并

- 打开或刷新进行中 PR 的 **预览 PDF** 或 **红线 PDF** 时，若当前修订和所选文件没有有效缓存，系统会自动编译并恢复阅读位置。编译失败后可查看日志并手动重试。
- **Redline PDF / Preview PDF**：在独立临时沙盒中基于当前正式稿 + 所选 PR 文件执行 `latexdiff` 与 `pdflatex`，实时展示页数、页数变化（`Δ`）、水平溢行（`Overfull \hbox`）数量以及未定义引用/文献计数，并通过离线 PDF.js 预览。修改正式稿、切换勾选文件或推送新修订会自动失效对应缓存。（注意：沙盒隔离构建输出，不作为不可信 TeX 代码的安全隔离边界。）
- 在红线或预览标签页，点击 **PDF ↗** 旁的 **下载 PDF** 即可保存当前显示的文件。文件名包含 PR 编号、修订号和 PDF 类型，例如 `Example_pr-001_rev2_redline.pdf`。
- **合并进原稿（Merge）** 前会重新核对修订号和所选文件。三方合并会保留原稿中互不重叠的修改，重叠冲突需要先处理。只合并部分文件也会结束整个 PR，系统会列出跳过的文件。合并默认同步最新快照，也可选 **合并并创建新版本快照** 来保留上一版。启用自动重编 PDF 后，如果编译失败，系统会回滚本次合并并展示日志。已合并或已关闭的 PR 保留历史差异。

#### 4. 本地 JSON HTTP API 概览

所有写操作接口均受回环地址与同源校验保护：

- `GET /api/prs`、`POST /api/prs`、`GET /api/prs/<id>`、`POST /api/prs/<id>/update`（更新时可传 `expected_rev`，修订号过期会返回 `409`。请重新读取候选稿，核对改动后再提交。）
- `GET /api/prs/<id>/source?file=<path>`、`POST /api/prs/<id>/edit`（支持 `mode`: `block` / `file` / `resolve_conflict`，校验 `expected_rev` 与 `expected_etag`，支持可选 `rebuild_preview`）
- `POST /api/prs/<id>/preview`、`GET /api/prs/<id>/pdf`
- `POST /api/prs/<id>/merge`（支持 `selected_files`、`expected_rev`、`sync_latest`、`create_snapshot`、`rebuild_pdf`；冲突返回 `409`，编译失败回滚返回 `422`）
- `POST /api/prs/<id>/request-changes`、`POST /api/prs/<id>/feedback`（可选 `"lang": "en"` 或 `"lang": "zh"`，默认英文）、`POST /api/prs/<id>/close`、`POST /api/prs/<id>/reopen`
- `GET / POST /api/prs/<id>/comments`（带 `If-Match` / `expected_etag` `412` 并发保护）

---

### 在线编辑正式稿件（`/` 与 `/en`）

双击段落文字直接原位编辑，也可以点 **「编辑」**。并排模式保留左侧原文，拖选文字仍可批注。要编辑整个文件，请点 **「编辑整章」**（`/`）或 **「编辑整节 .tex」**（`/en`）。

在 `/pdf` 或 PR 的预览和红线 PDF 中选中文字，点 **标黄**，即可用工具栏中的 **标黄 N** 跳转、移除或复制剩余列表。重编工作稿或完整 PR 预览后，未改的文字即使换行、换页也会保留标黄，已修改或删除的文字会自动取消标黄，历史快照和红线视图不会触发自动清除。

在 `/pdf` 或进行中的 PR **预览 PDF / 红线 PDF** 里双击文字，或在手机上选中文字后点 **编辑此段**。工作稿和预览优先用 SyncTeX 定位，缺少映射时和红线视图中按文字匹配。在弹出的 **可视化** 编辑器里按 **⌘/Ctrl+Enter** 保存并重编，保留页码、缩放和滚动位置。工作稿与最新快照同步，历史快照只读。PR 内的编辑只生成新修订，可将此前未改过的章节加入 PR。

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
uv run --with playwright tests/pdf_edit_browser.py
uv run --with playwright tests/pdf_highlights_browser.py
```

---

## 致谢与许可

- 视觉设计令牌受 [ToneNote / Tone UI](https://github.com/realchendahuang/tonenote) 启发（Radix Sand 配色与克制排版体系）。
- 公式渲染由离线打包的 [KaTeX](https://katex.org/)（MIT License）驱动。
- PDF 渲染采用离线打包的 [PDF.js 4.10.38](https://github.com/mozilla/pdf.js)（[Apache-2.0](./assets/pdfjs/LICENSE)），内含 [CMaps](./assets/pdfjs/cmaps/LICENSE) 与 [标准字体](./assets/pdfjs/standard_fonts/) 及其各自许可声明。
- Paper Review Studio 基于 [MIT + No Capture License (MITNC-1.1)](./LICENSE)（`LicenseRef-MITNC-1.1`，源码可用协议，非 OSI 开源协议）发布。
