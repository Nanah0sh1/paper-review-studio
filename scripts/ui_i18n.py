"""Studio chrome only. Keys and parameters are explicit, never inferred from document text."""
import html
import json
import re


# English and Simplified Chinese, with named fields shared by Python and JS.
MESSAGES = {
    "studio": ("Paper Review", "论文审阅"),
    "language": ("Switch to Simplified Chinese", "切换到英文"),
    "theme": ("Toggle light/dark theme", "切换亮/暗色"),
    "views": ("Switch views", "切换视图"),
    "accent": ("Accent color", "主题色"),
    "obsidian": ("Obsidian", "墨黑"),
    "terracotta": ("Terracotta", "陶土"),
    "cobalt": ("Cobalt", "钴蓝"),
    "forest": ("Forest", "松林"),
    "nav": ("Views and chapters", "切换视图与章节"),
    "navClose": ("Close navigation", "关闭导航"),
    "more": ("More controls", "更多控制"),
    "moreClose": ("Close controls", "关闭更多控制"),
    "clearSelection": ("Clear selection", "取消选中"),
    "snapshot": ("Save snapshot", "保存快照"),
    "snapshotTitle": ("Save the live LaTeX draft", "保存当前 LaTeX 稿"),
    "snapshotPrompt": ("Save the live LaTeX draft as a snapshot. Optionally enter a description.",
                       "将当前 LaTeX 稿保存为快照。可选填版本说明。"),
    "snapshotFailed": ("Could not save snapshot{detail}", "快照保存失败{detail}"),
    "saving": ("Saving…", "保存中…"),
    "redlineLink": ("View redline PDF", "查看红线 PDF"),
    "redline": ("Redline", "红线"),
    "clean": ("Clean", "纯净"),
    "live": ("Live", "工作稿"),
    "mdSnapshot": ("{version} · Markdown Snapshot", "{version} · Markdown 快照"),
    "firstTexSnapshot": ("{version} · Initial LaTeX Snapshot", "{version} · 初始 LaTeX 快照"),
    "texSnapshot": ("{version} · LaTeX Snapshot", "{version} · LaTeX 快照"),
    "liveDraft": ("Live draft", "当前工作稿"),
    "base": ("Base", "基准"),
    "target": ("Target", "目标"),
    "baseVersion": ("Base version", "基准版本"),
    "targetVersion": ("Target version", "目标版本"),
    "pairs": ("Quick comparisons", "快捷版本对"),
    "full": ("Full comparison", "全量"),
    "chapters": ("chapters changed", "章变动"),
    "sections": ("sections changed", "节变动"),
    "new": ("New", "新增"),
    "unchanged": ("Unchanged", "无改动"),
    "readMode": ("Reading mode", "阅读模式"),
    "side": ("Side-by-Side", "并排对照"),
    "inline": ("Inline", "行内修订"),
    "raw": ("Raw LaTeX", "LaTeX 源码"),
    "changesOnly": ("Changes only", "仅看改动"),
    "browse": ("Browse changes", "浏览改动"),
    "prev": ("Previous change [", "上一改动 ["),
    "next": ("Next change ]", "下一改动 ]"),
    "change": ("Change {index} / {total}", "改动 {index} / {total}"),
    "noChanges": ("No changes between these versions", "当前版本之间没有改动"),
    "search": ("Search", "搜索"),
    "find": ("Search full text (/ or ⌘K)", "搜索全文（/ 或 ⌘K）"),
    "searchView": ("Search this view", "搜索当前视图"),
    "prevHit": ("Previous match (Shift + Enter)", "上一处（Shift + Enter）"),
    "nextHit": ("Next match (Enter)", "下一处（Enter）"),
    "closeSearch": ("Close search", "关闭搜索"),
    "noMatch": ("No matches", "无匹配"),
    "tableLeft": ("Scroll table left", "表格向左滚动"),
    "tableRight": ("Scroll table right", "表格向右滚动"),
    "scroll": ("Scroll horizontally", "横向滚动"),
    "stack": ("Stack tables", "上下对照"),
    "restore": ("Restore side-by-side", "恢复并排"),
    "notes": ("Notes", "批注"),
    "note": ("Note", "批注"),
    "noteList": ("Annotations", "批注列表"),
    "noteCount": ("Annotations · count shows open notes", "批注列表 · 数字为待处理条数"),
    "margin": ("Margin notes", "右侧边栏批注"),
    "addNote": ("Add Note", "添加批注"),
    "addAt": ("Add Note · {title}", "添加批注 · {title}"),
    "editAt": ("Edit Note · {title}", "编辑批注 · {title}"),
    "selection": ("Annotate selection", "批注选中"),
    "noteHint": ("Write a comment or suggest a change…", "写下修改意见或批注…"),
    "saveNote": ("Save note", "保存批注"),
    "save": ("Save", "保存"),
    "cancel": ("Cancel", "取消"),
    "close": ("Close", "关闭"),
    "copy": ("Copy Markdown", "复制 Markdown"),
    "copyAll": ("Copy all notes as Markdown", "复制全部批注为 Markdown"),
    "state": ("Note status", "批注状态"),
    "all": ("All", "全部"),
    "open": ("Open", "待处理"),
    "resolved": ("Resolved", "已解决"),
    "reopen": ("Reopen", "重开"),
    "resolve": ("Resolve", "解决"),
    "edit": ("Edit", "编辑"),
    "delete": ("Delete", "删除"),
    "missing": ("Paragraph not found in this version", "当前版本中找不到原段落"),
    "reopened": ("Note reopened", "已重新打开"),
    "marked": ("Marked as resolved", "已标记为已解决"),
    "confirmDelete": ("Delete this note?", "删除这条批注？"),
    "deleted": ("Note deleted", "批注已删除"),
    "count": ("Notes: {count}", "{count} 条"),
    "none": ("No matching notes", "暂无符合条件的批注"),
    "locate": ("Locate note", "定位批注"),
    "copied": ("Copied all notes ({count})", "已复制全部 {count} 条批注"),
    "clipboard": ("Clipboard unavailable. Allow copying and try again.", "无法访问剪贴板，请允许复制后重试"),
    "readFailed": ("Could not read notes", "无法读取批注"),
    "invalidNotes": ("Invalid annotation file", "批注文件格式错误"),
    "staleNotes": ("Notes changed in another window. Your changes were not saved. Review and retry.",
                   "其他窗口已更新批注。本次未保存，请核对后重试。"),
    "writeFailed": ("Save failed. Try again.", "保存失败，请重试"),
    "notReady": ("Notes are still loading. Try again shortly.", "批注尚未就绪，请稍后重试"),
    "required": ("Enter a note first", "请先填写批注内容"),
    "removed": ("The original note was deleted. Keep a copy of your draft.", "原批注已被删除，请保留草稿"),
    "saved": ("Note saved", "批注已保存"),
    "tag.general": ("Suggestion", "意见/建议"),
    "tag.revert": ("Revert", "改回原版"),
    "tag.style": ("Awkward phrasing", "写法不顺"),
    "tag.logic": ("Logic", "逻辑存疑"),
    "tag.shorten": ("Cut text", "太啰嗦/删减"),
    "tag.expand": ("More detail", "需要补充"),
    "tag.wording": ("Wording", "表达/用词"),
    "tag.rigor": ("Technical rigor", "技术严谨"),
    "tag.length": ("Brevity", "精简/篇幅"),
    "tag.more": ("Elaborate", "需补充"),
    "tag.restore": ("Restore original", "回退原句"),

    # Shared and live editors
    "edit.button": ("Edit", "编辑"),
    "edit.chapter": ("Edit Chapter", "编辑整章"),
    "edit.section": ("Edit Section", "编辑整节"),
    "edit.md": ("Edit Markdown", "编辑 Markdown"),
    "edit.tex": ("Edit LaTeX", "编辑 LaTeX"),
    "edit.visual": ("Visual", "可视化"),
    "edit.source": ("Source", "源码"),
    "edit.mode": ("LaTeX editing mode", "LaTeX 编辑模式"),
    "edit.visualLabel": ("Visual LaTeX editor", "可视化编辑 LaTeX"),
    "edit.sourceMode": ("Source Mode", "源码模式"),
    "edit.complex": ("Complex LaTeX · Source Mode", "复杂 LaTeX 结构 · 源码模式"),
    "edit.complexWarning": (
        "Staying in source mode because the LaTeX is complex or has unmatched delimiters.",
        "LaTeX 结构复杂或符号未配对，已保留源码模式。",
    ),
    "edit.chip": ("{raw}\nDouble-click to edit the source", "{raw}\n双击编辑源码"),
    "edit.citation": ("[Citation]", "[引用]"),
    "edit.reference": ("Reference", "引用"),
    "edit.comment": ("% Comment", "% 注释"),
    "edit.cancel": ("Cancel (Esc)", "取消 (Esc)"),
    "edit.save": ("Save (⌘↵)", "保存 (⌘↵)"),
    "edit.build": ("Save & Rebuild PDF (⇧⌘↵)", "保存并重编 PDF (⇧⌘↵)"),
    "edit.redline": ("Save & Rebuild Redline (⇧⌘↵)", "保存并重编红线 PDF (⇧⌘↵)"),
    "edit.cancelShort": ("Cancel", "取消"),
    "edit.saveShort": ("Save", "保存"),
    "edit.buildShort": ("Save & Rebuild PDF", "保存并重编 PDF"),
    "edit.redlineShort": ("Save & Rebuild Redline", "保存并重编红线 PDF"),
    "edit.merge": ("Load Latest File and Keep Draft", "载入最新文件并保留草稿"),
    "edit.unsaved": ("Save or cancel your current edit first.", "请先保存或取消当前编辑。"),
    "edit.snapshot": ("Save Snapshot ({version})", "保存快照 ({version})"),
    "edit.snapshotHint": ("Save all chapters of the live draft", "保存当前工作稿的全部章节"),
    "edit.snapshotSaved": ("Saved snapshot {version}", "已保存快照 {version}"),
    "edit.snapshotFailure": ("Could not save the snapshot. {detail}", "快照保存失败。{detail}"),
    "edit.liveHint": ("Saving updates the live draft.", "保存将更新实时工作稿。"),
    "edit.syncHint": (
        "Saving updates the live draft and the latest snapshot ({latest}).",
        "保存将更新实时工作稿并同步至最新快照 {latest}。",
    ),
    "edit.latestHint": (
        "Saving updates {latest} and the live draft. Earlier snapshots are read-only.",
        "保存将同步更新最新快照 {latest} 与实时工作稿。历史快照只读。",
    ),
    "edit.historyHint": (
        "Earlier snapshots are read-only. Saving updates the live draft and the latest snapshot ({latest}).",
        "历史快照只读。保存将更新实时工作稿并同步至最新快照 {latest}。",
    ),
    "edit.prFile": ("{path} · Saving updates only this PR until merge.", "{path} · 保存只更新此 PR，合并前不会修改原稿。"),
    "edit.liveFile": ("{path} · Saving updates the live draft.", "{path} · 保存将更新实时工作稿。"),
    "edit.syncFile": ("{path} · Saving updates the live draft and {latest}.", "{path} · 保存将更新实时工作稿并同步至 {latest}。"),
    "edit.readOnly": ("The live file is unavailable or read-only.", "实时文件不可用或只读。"),
    "edit.openFailure": ("Could not open the live file. {detail}", "无法打开实时文件。{detail}"),
    "edit.ambiguous": (
        "The paragraph could not be matched uniquely. The latest full file is open.",
        "无法唯一定位该段落，已打开最新完整文件。",
    ),
    "edit.previousDraft": (
        "Previous draft · Compare and merge with the latest file above",
        "之前的草稿 · 请对照上方最新文件手动合并",
    ),
    "edit.loaded": ("Loaded the file from disk.", "已载入磁盘版本。"),
    "edit.saving": ("Saving…", "保存中…"),
    "edit.building": ("Building…", "编译中…"),
    "edit.workerFailure": ("Could not start the save worker. Try again.", "无法启动保存服务，请重试。"),
    "edit.saveFailure": ("Save failed. {detail}", "保存失败。{detail}"),
    "edit.conflict": (
        "The file changed on disk. Your draft is still here. Compare it with the latest file before saving.",
        "文件已被外部修改，已保留你的草稿。请对照最新文件后重新保存。",
    ),
    "edit.disk": ("Current file on disk · Your draft is above", "当前磁盘内容 · 草稿仍在上方"),
    "edit.log": ("LaTeX build log", "LaTeX 编译日志"),
    "edit.buildFailure": (
        "Source saved. The PDF build failed and the previous PDF is still available. Fix the error and try again.",
        "源码已保存，PDF 编译失败。上次成功的 PDF 已保留，请修正后重试。",
    ),
    "edit.built": (
        "Saved and rebuilt PDF · Pages {pages} · Overfull hboxes {count}",
        "已保存并重编 PDF · {pages} 页 · {count} 处行溢出",
    ),
    "edit.saved": ("Saved the live draft", "已保存实时工作稿"),
    "edit.synced": ("Saved the live draft and synced {version}", "已保存实时工作稿并同步至 {version}"),
    "edit.viewPdf": ("View PDF", "查看 PDF"),
    "edit.viewRedline": ("View Redline", "查看红线 PDF"),

    # PDF source editing
    "hl.add": ("Highlight", "标黄"),
    "hl.count": ("Highlights {count}", "标黄 {count}"),
    "hl.remove": ("Remove", "取消标黄"),
    "hl.prev": ("Prev", "上一处"),
    "hl.next": ("Next", "下一处"),
    "hl.empty": ("No highlights", "暂无标黄"),
    "hl.copy": ("Copy Remaining", "复制未改列表"),
    "hl.copied": ("Highlights copied", "已复制标黄列表"),
    "hl.copyError": ("Could not copy highlights", "无法复制标黄列表"),
    "hl.clear": ("Clear All", "清空全部"),
    "hl.confirm": ("Remove all {count} highlights?", "确定清空全部 {count} 处标黄？"),
    "hl.cleared": ("Auto-cleared {removed} edited highlights ({count} remaining)",
                   "已自动消除 {removed} 处已修改的标黄，剩余 {count} 处"),
    "hl.loadError": ("Could not load highlights. Reload to retry.", "无法加载标黄，请刷新重试。"),
    "hl.saveError": ("Highlights could not be saved. Reload and retry.", "标黄未保存，请刷新重试。"),
    "hl.missing": ("Text unavailable in this PDF", "当前 PDF 中未找到此处文字"),
    "hl.selectionError": ("Select a longer passage with more context.", "请选取包含更多上下文的文字。"),
    "hl.section": ("Section {name}", "章节 {name}"),
    "hl.page": ("Page {page}", "第 {page} 页"),
    "pdfEdit.readonly": ("This version is read-only.", "此版本为只读。"),
    "pdfEdit.no_source": ("No editable LaTeX source is available.", "没有可编辑的 LaTeX 源文件。"),
    "pdfEdit.conflict": ("Choose Resolve Conflict in Files Changed first.", "请先在文件变更中选择解决冲突。"),
    "pdfEdit.not_found": ("No unique source match. Select a longer phrase.", "未能唯一定位源码，请选择更长的文字。"),
    "pdfEdit.edit": ("Edit", "编辑此段"),
    "pdfEdit.synctex": ("SyncTeX", "SyncTeX"),
    "pdfEdit.text_match": ("Text match", "文本匹配"),
    "pdfEdit.file": ("View full source", "查看完整源码"),
    "pdfEdit.clean": ("Save & Rebuild PDF (⌘↵)", "保存并重编 PDF (⌘↵)"),
    "pdfEdit.preview": ("Save & Rebuild Preview (⌘↵)", "保存并重编预览 PDF (⌘↵)"),
    "pdfEdit.redline": ("Save & Rebuild Redline (⌘↵)", "保存并重编红线 PDF (⌘↵)"),
    "pdfEdit.success": ("Saved and rebuilt PDF", "已保存并重编 PDF"),
    "pdfEdit.failed": ("Revision {number} saved. PDF build failed. Fix the error and retry.",
                       "已保存修订 {number}，PDF 编译失败。请修正后重试。"),
    "pdfEdit.reload": ("Source saved. Could not reload the PDF.", "已保存源码，PDF 重新载入失败。"),
    "pdfEdit.error": ("Could not open the editor. Please retry.", "无法打开编辑器，请重试。"),

    # PDF toolbar and navigation
    "pdf.version": ("Version", "版本"),
    "pdf.pages": ("Pages", "总页数"),
    "pdf.updated": ("Updated", "更新时间"),
    "pdf.stats": ("Notes", "批注统计"),
    "pdf.noneOpen": ("0 open", "0 条待处理"),
    "pdf.limit": ("{venue} body limit: {limit} pages · Total includes references and appendices", "{venue} 正文上限 {limit} 页 · 总页数含参考文献及附录"),
    "pdf.jump": ("Jump to Page", "页面跳转"),
    "pdf.outline": ("Outline", "章节目录"),
    "pdf.accent": ("Accent color", "主题色"),
    "pdf.obsidian": ("Obsidian", "墨黑"),
    "pdf.terracotta": ("Terracotta", "陶土"),
    "pdf.cobalt": ("Cobalt", "钴蓝"),
    "pdf.forest": ("Forest", "松林"),
    "pdf.theme": ("Toggle light and dark mode", "切换亮色与暗色模式"),
    "pdf.mode": ("PDF mode", "PDF 模式"),
    "pdf.modeClean": ("Clean PDF", "纯净 PDF"),
    "pdf.modeRedline": ("Redline", "红线对比"),
    "pdf.pdfVersion": ("PDF version", "PDF 版本"),
    "pdf.rebuild": ("Rebuild PDF", "重编 PDF"),
    "pdf.snapshotTitle": ("Save the live LaTeX draft as a snapshot", "将当前 LaTeX 稿保存为快照"),
    "pdf.snapshot": ("Save snapshot", "保存快照"),
    "pdf.base": ("Base version", "基准版本"),
    "pdf.target": ("Target version", "目标版本"),
    "pdf.force": ("Force a new redline PDF build", "强制重新生成红线 PDF"),
    "pdf.refresh": ("Refresh Redline", "刷新红线"),
    "pdf.tools": ("Annotation tools", "批注工具"),
    "pdf.highlight": ("Highlight", "划词批注"),
    "pdf.boxHint": ("Shift-drag to draw a box or Shift-click to drop a pin", "按住 Shift 拖动可框选，按住 Shift 单击可添加标记"),
    "pdf.box": ("Box", "框选区域"),
    "pdf.zoomOut": ("Zoom out", "缩小"),
    "pdf.zoom": ("Zoom", "缩放比例"),
    "pdf.fit": ("Fit Width", "适配宽度"),
    "pdf.column": ("Column (185%)", "栏宽 (185%)"),
    "pdf.zoomIn": ("Zoom in", "放大"),
    "pdf.download": ("Download PDF", "下载 PDF"),
    "pdf.notes": ("Notes", "批注"),
    "pdf.loading": ("Loading PDF…", "正在加载 PDF…"),
    "pdf.rail": ("Margin notes", "右侧边栏批注"),
    "pdf.pan": ("Hold Space and drag, or drag with the middle mouse button to pan.", "按住空格键拖动，或按住鼠标中键拖动可平移。"),
    # PDF annotation tools and feedback
    "pdf.selection": ("Add Note", "添加批注"),
    "pdf.add": ("Add PDF Note", "添加 PDF 批注"),
    "pdf.close": ("Close", "关闭"),
    "pdf.tagWording": ("Wording", "表达/用词"),
    "pdf.tagTechnical": ("Technical accuracy", "技术严谨"),
    "pdf.tagLayout": ("Layout / Figures", "排版/图表"),
    "pdf.tagShorten": ("Shorten", "删减/精简"),
    "pdf.tagExpand": ("Expand", "需补充"),
    "pdf.tagTranslation": ("Translation", "翻译偏差"),
    "pdf.comment": ("Write a note about the wording, layout, or figures…", "写下对措辞、排版或图表的修改意见…"),
    "pdf.shortcuts": ("⌘↵ Save · Esc Close", "⌘↵ 保存 · Esc 关闭"),
    "pdf.cancel": ("Cancel", "取消"),
    "pdf.save": ("Save Note", "保存批注"),
    "pdf.drawer": ("PDF Notes", "PDF 批注列表"),
    "pdf.copyTitle": ("Copy all notes as Markdown", "将全部批注复制为 Markdown"),
    "pdf.copy": ("Copy Markdown", "复制 Markdown"),
    "pdf.all": ("All", "全部"),
    "pdf.open": ("Open", "待处理"),
    "pdf.resolved": ("Resolved", "已解决"),
    "pdf.none": ("0 notes", "0 条"),
    "pdf.boxMode": ("Drag on the PDF to annotate a region, or click to drop a pin.", "在 PDF 页面上拖动可框选区域，单击可添加标记。"),
    "pdf.textMode": ("Select text in the PDF to highlight it and add a note.", "在 PDF 正文上选中文字以添加高亮批注。"),
    "pdf.readError": ("Could not load notes.", "无法读取批注。"),
    "pdf.badNotes": ("The notes file has an invalid format.", "批注文件格式错误。"),
    "pdf.stale": ("Another window updated the notes. Your draft is still here. Check the latest notes and try again.", "其他窗口已更新批注，草稿已保留。请核对最新内容后重试。"),
    "pdf.saveError": ("Could not save notes. Try again.", "批注未保存，请重试。"),
    "pdf.redline": ("Redline", "红线"),
    "pdf.editNote": ("Edit PDF Note", "编辑 PDF 批注"),
    "pdf.textKind": ("Text highlight", "划词高亮"),
    "pdf.boxKind": ("Region", "区域框选"),
    "pdf.pageKind": ("Page note", "整页批注"),
    "pdf.pageShort": ("P{number}", "第{number}页"),
    "pdf.page": ("Page {number}", "第 {number} 页"),
    "pdf.required": ("Write a note first.", "请先输入批注内容。"),
    "pdf.deletedElsewhere": ("The original note was deleted. Keep a copy of your draft.", "原批注已删除，请保留草稿。"),
    "pdf.saved": ("Note saved", "批注已保存"),
    "pdf.marked": ("Marked as resolved", "已标记为已解决"),
    "pdf.reopened": ("Note reopened", "已重新打开"),
    "pdf.confirmDelete": ("Delete this note?", "删除这条批注？"),
    "pdf.deleted": ("Note deleted", "批注已删除"),
    "pdf.missingPage": ("The page is no longer available. Check the updated PDF.", "原页面已不存在，请核对新版 PDF。"),
    "pdf.noNotes": ("No notes yet", "当前暂无批注"),
    "pdf.copied": ("Notes copied as Markdown ({count})", "已复制 {count} 条 Markdown 批注"),
    "pdf.copyError": ("Could not copy notes. Check the notes file.", "复制失败，请查看批注文件。"),
    "pdf.howTo": ("Annotate the PDF", "在论文上批注"),
    "pdf.selectHint": ("Select text, then click “Annotate Selection”.", "选中正文，点击「批注选中」。"),
    "pdf.pageHint": ("Use “Add Page Note” above a page to comment on the whole page.", "点击页眉的「批注本页」可添加整页意见。"),
    "pdf.openCount": ("{open} open", "{open} 条待处理"),
    "pdf.counts": ("{open} open / {total} total", "{open} 条待处理 / 共 {total} 条"),
    "pdf.origin": ("Go to original location", "查看原版位置"),
    "pdf.reopen": ("Reopen", "重开"),
    "pdf.resolve": ("Resolve", "解决"),
    "pdf.edit": ("Edit", "编辑"),
    "pdf.delete": ("Delete", "删除"),
    "pdf.noteCount": ("Notes: {count}", "{count} 条"),
    "pdf.noMatches": ("No matching notes", "暂无符合条件的批注"),
    # PDF versions and builds
    "pdf.noHeadings": ("No section headings found", "未检测到章节标题"),
    "pdf.pageError": ("Could not render page · {error}", "页面渲染失败 · {error}"),
    "pdf.pageNumber": ("Page {page} / {total}", "第 {page} 页 / 共 {total} 页"),
    "pdf.addPage": ("+ Add Page Note", "+ 批注本页"),
    "pdf.redlineHint": ("Blue underlines mark additions. Red strikethroughs mark deletions. Page totals include revision marks.", "蓝色下划线为新增，红色删除线为删减。红线版页数含修订标记。"),
    "pdf.live": ("Live", "当前稿"),
    "pdf.versionError": ("Unknown version · {version}", "版本不存在 · {version}"),
    "pdf.snapshotSaved": ("Snapshot {id} saved", "已保存快照 {id}"),
    "pdf.snapshotNoPdf": ("Snapshot {id} saved without a PDF", "已保存快照 {id} · 尚无 PDF"),
    "pdf.noOriginal": ("Original version not found", "找不到原始版本"),
    "pdf.buildingRedline": ("Building redline PDF with latexdiff…", "正在用 latexdiff 生成红线 PDF…"),
    "pdf.metaError": ("Could not load PDF information", "无法读取 PDF 信息"),
    "pdf.buildHint": ("Click “Rebuild PDF” to compile the LaTeX draft.", "请点击「重编 PDF」编译 LaTeX 稿。"),
    "pdf.noPdf": ("No PDF saved for this version", "此版本未保存 PDF"),
    "pdf.outlineLoading": ("Loading outline…", "正在读取目录…"),
    "pdf.outlineError": ("Could not load outline", "无法读取目录"),
    "pdf.loadError": ("Could not load PDF", "无法载入 PDF"),
    "pdf.building": ("Building…", "编译中…"),
    "pdf.built": ("PDF rebuilt · Pages: {pages} · Overfull hboxes: {overfull}", "编译成功 · {pages} 页 · 超宽行 {overfull} 处"),
    "pdf.buildError": ("LaTeX build failed", "LaTeX 编译失败"),
    "pdf.buildRequestError": ("Build request failed · {error}", "编译请求失败 · {error}"),
    "pdf.workspaceError": ("Could not load the review workspace", "审阅工作区加载失败"),

    # Proposals, status and revision history
    "pr.loading": ("Loading…", "加载中…"),
    "pr.unavailable": ("Use --paper-dir for a LaTeX project or --pdf for a standalone PDF.",
                       "请使用 --paper-dir 指定 LaTeX 稿件，或用 --pdf 打开 PDF。"),
    "pr.drawer": ("File list", "文件列表"),
    "pr.theme": ("Toggle theme", "切换主题"),
    "pr.light": ("Light mode", "浅色模式"),
    "pr.dark": ("Dark mode", "深色模式"),
    "pr.heading": ("Pull requests", "修改提案"),
    "pr.back": ("← All PRs", "← 全部提案"),
    "pr.active": ("Active", "待审"),
    "pr.open": ("Open", "待审"),
    "pr.merged": ("Merged", "已合并"),
    "pr.closed": ("Closed", "已关闭"),
    "pr.all": ("All", "全部"),
    "pr.changes_requested": ("Changes Requested", "已要求修改"),
    "pr.clean": ("Clean", "无冲突"),
    "pr.auto_mergeable": ("3-Way Auto-Mergeable", "可自动三方合并"),
    "pr.conflict": ("Conflict", "存在冲突"),
    "pr.already_applied": ("Already Applied", "已应用"),
    "pr.historical": ("Historical diff", "历史差异"),
    "pr.session": ("Session {id}", "会话 {id}"),
    "pr.searchHint": ("Search by title, author or file…", "搜索标题、作者或文件…"),
    "pr.search": ("Search PRs", "搜索提案"),
    "pr.noMatch": ("No matching PRs", "没有匹配的提案"),
    "pr.empty": ("No PRs yet", "还没有提案"),
    "pr.emptyHint": ("Agents submit proposals with scripts/submit_pr.py only when explicitly asked.",
                     "仅当用户明确要求提交提案时，代理才使用 scripts/submit_pr.py 提交。"),
    "pr.files": ("Files", "文件"),
    "pr.oneFile": ("1 file", "1 个文件"),
    "pr.fileCount": ("{count} files", "{count} 个文件"),
    "pr.selected": ("Selected {count} / {total} files", "已选 {count} / {total} 个文件"),
    "pr.select": ("Select {path}", "选择 {path}"),
    "pr.readOnly": ("Read-only", "只读"),
    "pr.rev": ("rev {number}", "修订 {number}"),
    "pr.manual": ("Manual edit: {file}", "手动编辑 · {file}"),
    "pr.history": ("Revision history", "修订记录"),
    "pr.summary": ("Summary", "提案说明"),
    "pr.noSummary": ("No summary provided", "暂无说明"),
    "pr.review": ("Review mode", "审阅方式"),
    "pr.filesTab": ("Files Changed", "文件变更"),
    "pr.filesSub": ("Text and source", "文字与源码对比"),
    "pr.redlineTab": ("Redline PDF", "红线 PDF"),
    "pr.redlineSub": ("Compare changes", "红线对比"),
    "pr.previewTab": ("Preview PDF", "预览 PDF"),
    "pr.previewSub": ("After merge", "合并后预览"),
    "pr.outdated": ("Outdated", "已过期"),
    "pr.stalePreview": ("Revision changed. Rebuild the PDF.", "修订已更新，请重新生成 PDF。"),

    # File and block labels
    "pr.add": ("Added", "新增"),
    "pr.modify": ("Modified", "修改"),
    "pr.delete": ("Deleted", "删除"),
    "pr.markdown": ("Markdown", "Markdown"),
    "pr.latex": ("LaTeX", "LaTeX"),
    "pr.bib": ("Bibliography", "参考文献"),
    "pr.text": ("Text", "文本"),
    "pr.paragraph": ("paragraph", "段落"),
    "pr.headingLevel": ("heading {level}", "{level} 级标题"),
    "pr.section": ("section", "节"),
    "pr.subsection": ("subsection", "小节"),
    "pr.subsubsection": ("subsubsection", "子小节"),
    "pr.code": ("code", "代码"),
    "pr.table": ("table", "表格"),
    "pr.figure": ("figure", "图片"),
    "pr.equation": ("equation", "公式"),
    "pr.hr": ("separator", "分隔线"),
    "pr.list": ("list", "列表"),
    "pr.item": ("list item", "列表项"),
    "pr.noDiff": ("No line changes", "无行差异"),
    "pr.rendered": ("Rendered", "渲染对比"),
    "pr.source": ("Source", "源码对比"),
    "pr.inline": ("Inline", "行内修订"),
    "pr.split": ("Side-by-Side", "并排对照"),
    "pr.prev": ("[ Prev", "[ 上一处"),
    "pr.next": ("Next ]", "下一处 ]"),
    "pr.expand": ("Expand all", "全部展开"),
    "pr.collapse": ("Collapse all", "全部折叠"),

    # Editor, conflict resolution and draft handling
    "pr.overlap": ("Overlapping edits block this merge. Expand to view conflict markers.",
                   "修改重叠，无法合并此文件。展开查看冲突标记。"),
    "pr.disjoint": ("A three-way merge will preserve the separate changes in the live draft.",
                    "当前稿另有不重叠的修改，三方合并会保留双方改动。"),
    "pr.resolveConflict": ("Resolve Conflict", "解决冲突并编辑"),
    "pr.editFile": ("Edit File", "编辑整文件"),
    "pr.editBlock": ("Edit Paragraph", "编辑段落"),
    "pr.edit": ("Edit", "编辑"),
    "pr.finishEdit": ("Save or cancel the current edit first.", "请先保存或取消当前编辑。"),
    "pr.fileLocked": ("This file is read-only. Reload the PR.", "此文件已只读，请刷新提案。"),
    "pr.conflictChanged": ("Conflict status changed. Reload the PR.", "冲突状态已变化，请刷新提案。"),
    "pr.blockMissing": ("Could not uniquely locate this paragraph. Opened the latest candidate file.",
                        "无法唯一定位该段落，已打开最新候选文件。"),
    "pr.lineMissing": ("Could not uniquely locate this line. Opened the latest candidate file.",
                       "无法唯一定位该行，已打开最新候选文件。"),
    "pr.newRevision": ("A newer revision was loaded. Check it before saving.", "已载入较新的修订，请核对后再保存。"),
    "pr.editorFile": ("{file} · rev {number}", "{file} · 修订 {number}"),
    "pr.removeMarkers": ("Combine both edits and remove all conflict markers.", "请合并双方改动并删除所有冲突标记。"),
    "pr.onlyPR": ("Saving updates only this PR. The live draft stays unchanged until merge.",
                  "保存只更新此提案，合并前不会修改原稿。"),
    "pr.willSelect": ("Rebuilding the redline will select this file.", "刷新红线 PDF 时会勾选此文件。"),
    "pr.cancelEdit": ("Cancel (Esc)", "取消 (Esc)"),
    "pr.saveEdit": ("Save (⌘↵)", "保存 (⌘↵)"),
    "pr.saveRev": ("Save as New Revision (⌘↵)", "保存为新修订 (⌘↵)"),
    "pr.saveBuild": ("Save & Rebuild Redline (⇧⌘↵)", "保存并刷新红线 PDF (⇧⌘↵)"),
    "pr.note": ("Revision note", "修订说明"),
    "pr.noteOptional": ("Revision note (optional)", "修订说明（可选）"),
    "pr.previousDraft": ("Previous draft · Compare with the latest file above and merge manually",
                         "之前的草稿 · 请对照上方最新文件手动合并"),
    "pr.readOnlyCandidate": ("Current candidate (read-only)", "当前候选文件（只读）"),
    "pr.readOnlyDraft": ("This PR or file is now read-only. Your draft was retained.", "此提案或文件已只读，草稿已保留。"),
    "pr.latestLoaded": ("Latest revision loaded. Your draft is below.", "已载入最新修订，草稿保留在下方。"),
    "pr.retained": ("Draft retained.", "草稿已保留。"),
    "pr.savingBuild": ("Saving and building…", "保存并编译中…"),
    "pr.saving": ("Saving…", "保存中…"),
    "pr.compareDraft": ("Load latest file and compare with draft", "载入最新文件并对照草稿"),
    "pr.stale": ("Revision or live draft changed · draft retained.", "修订或原稿已变化，草稿已保留。"),
    "pr.current": ("Current candidate · rev {number}", "当前候选文件 · 修订 {number}"),
    "pr.saved": ("Saved rev {number}", "已保存修订 {number}"),
    "pr.withdrawn": ("File changes withdrawn", "已撤回该文件的改动"),
    "pr.notUpdated": ("PDF not refreshed.", "PDF 未刷新。"),
    "pr.checkNotice": ("PDF not refreshed. See the notice above.", "PDF 未刷新，请查看页首提示。"),
    "pr.unchanged": ("No changes to save.", "没有可保存的修改。"),
    "pr.noFiles": ("No remaining changes. Close the PR to withdraw it.", "没有剩余改动。请关闭提案以撤回全部修改。"),
    "pr.failed": ("Request failed", "请求失败"),
    "pr.unreadable": ("Could not load the PR.", "无法读取提案。"),

    # Inline comments
    "pr.unresolved": ("{count} unresolved", "{count} 条未解决"),
    "pr.comment": ("Add Note", "批注"),
    "pr.lineNote": ("Add line comment", "添加行批注"),
    "pr.selection": ("＋ Annotate selection", "＋ 批注选中"),
    "pr.openNote": ("Unresolved", "未解决"),
    "pr.resolved": ("Resolved", "已解决"),
    "pr.resolve": ("Resolve", "解决"),
    "pr.reopen": ("Reopen", "重新打开"),
    "pr.deleteNote": ("Delete", "删除"),
    "pr.commentHint": ("Add a review comment…", "添加审阅意见…"),
    "pr.saveNote": ("Save Note", "保存批注"),
    "pr.cancel": ("Cancel", "取消"),
    "pr.discard": ("Discard the current comment draft?", "放弃当前批注草稿？"),
    "pr.confirmDelete": ("Delete this comment?", "删除这条批注？"),
    "pr.staleNotes": ("Comments changed in another window. Latest comments loaded, draft retained. Review before saving.",
                      "其他窗口已更新批注，已载入最新内容。草稿已保留，请核对后再保存。"),

    # Merge, snapshot and review decisions
    "pr.merge": ("Merge", "合并进原稿"),
    "pr.request": ("Request Changes", "退回修改"),
    "pr.close": ("Close", "关闭提案"),
    "pr.dismiss": ("Close", "关闭"),
    "pr.skipped": ("Skipped", "已跳过"),
    "pr.none": ("None", "无"),
    "pr.created": ("Snapshot created", "已创建快照"),
    "pr.synced": ("Snapshot synced", "已同步快照"),
    "pr.noUpdate": ("Snapshot unchanged", "未更新快照"),
    "pr.rebuilt": ("PDF rebuilt", "PDF 已重编"),
    "pr.notRebuilt": ("PDF not rebuilt", "PDF 未重编"),
    "pr.view": ("View {type}", "查看 {type}"),
    "pr.blocked": ("Resolve conflicts before merging", "存在冲突，无法合并"),
    "pr.selectFiles": ("Select files first", "请先选择文件"),
    "pr.three-way": ("3-Way Safe Merge", "三方安全合并"),
    "pr.fast-forward": ("Fast-Forward", "快进合并"),
    "pr.partial": ("Merging finishes this PR and skips unselected files.", "合并会结束此提案，未选文件将跳过。"),
    "pr.syncLatest": ("Sync the latest snapshot on merge (recommended, keeps the version number)",
                      "合并并同步最新快照（推荐，不产生多余版本号）"),
    "pr.noSnapshot": ("No snapshot yet. Only the live draft will change.", "暂无快照，默认只更新当前稿。"),
    "pr.newSnapshot": ("Create a new snapshot on merge", "合并并创建新版本快照"),
    "pr.snapshotLabel": ("Snapshot description (optional)", "快照说明（可选）"),
    "pr.autoBuild": ("Rebuild {file} after merge. A failed build automatically rolls back the merge.",
                     "合并后自动重编 {file}，编译失败会自动回滚。"),
    "pr.confirmMerge": ("Confirm Merge", "确认合并"),
    "pr.mergeChanged": ("Merge status changed. Review the PR again.", "合并状态已变化，请重新审阅。"),
    "pr.rollback": ("Merge failed and was automatically rolled back. The live draft and PDF are unchanged.",
                    "合并失败，已自动回滚。原稿与 PDF 保持不变。"),
    "pr.share": ("Send this Markdown to the submitter.", "将以下 Markdown 发给提交者。"),
    "pr.copy": ("Copy feedback", "复制反馈"),
    "pr.copied": ("Copied", "已复制"),
    "pr.overall": ("Overall feedback (optional)", "整体意见（可选）"),
    "pr.send": ("Request changes and generate feedback", "退回并生成反馈"),
    "pr.busy": ("Working…", "处理中…"),

    # Sandbox PDF builds and telemetry
    "pr.redlineNotice": ("Compare the live draft with selected files using latexdiff in a sandbox. Live files stay unchanged.",
                         "在独立沙盒中使用 latexdiff 对比当前稿与所选文件，不修改原稿。"),
    "pr.previewNotice": ("Build the merged draft in a sandbox. Live files stay unchanged.",
                         "在独立沙盒中编译合并后的候选稿，不修改原稿。"),
    "pr.building": ("Building…", "编译中…"),
    "pr.buildingSandbox": ("Compiling the selected files in the PR sandbox…", "正在 PR 沙盒中编译所选文件…"),
    "pr.rebuild": ("Rebuild", "重新构建"),
    "pr.buildRedline": ("Build Redline PDF", "生成红线 PDF"),
    "pr.buildPreview": ("Build Preview PDF", "生成预览 PDF"),
    "pr.checkFiles": ("Check the selection in Files Changed.", "请返回文件变更检查所选文件。"),
    "pr.inactive": ("Only active PRs can be built. See Files Changed for historical changes.",
                    "仅待审提案可构建，历史差异请查看文件变更。"),
    "pr.log": ("LaTeX build log", "LaTeX 编译日志"),
    "pr.redlinePages": ("Original {base} pages · Redline {pages} pages", "原稿 {base} 页 · 红线 {pages} 页"),
    "pr.pages": ("Pages · {base}p → {pages}p (Δ{delta})", "页数 · {base} 页 → {pages} 页（变化 {delta}）"),
    "pr.limit": ("Limit {count}p", "上限 {count} 页"),
    "pr.overfull": ("Overfull hbox · {count}", "超宽行 · {count}"),
    "pr.undefined": ("Undefined refs/cites · {refs}/{cites}", "未定义的交叉引用/文献引用 · {refs}/{cites}"),
    "pr.cached": ("Cached", "已缓存"),
    "pr.page": ("P{page} / {total} · {zoom}%", "第 {page} 页 / 共 {total} 页 · {zoom}%"),
    "pr.fitShort": ("Fit", "适宽"),
    "pr.columnShort": ("Col", "栏宽"),
    "pr.fit": ("Fit Width", "适应宽度"),
    "pr.column": ("Column (185%)", "栏宽 (185%)"),
    "pr.zoomOut": ("Zoom out", "缩小"),
    "pr.zoomIn": ("Zoom in", "放大"),
    "pr.openPDF": ("Open PDF in a new tab", "在新标签页打开 PDF"),
    "pr.downloadPDF": ("Download PDF", "下载 PDF"),
    "pr.loadingPDF": ("Loading PDF…", "加载 PDF…"),
    "pr.changed": ("Selection or revision changed. Try again.", "所选文件或版本已发生变化，请重试。"),
    "pr.buildFailed": ("PDF build failed.", "PDF 编译失败。"),
    "pr.renderFailed": ("PDF rendering failed.", "PDF 渲染失败。"),

    # Exported review feedback
    "pr.revision": ("Revision {number}", "修订版本 {number}"),
    "pr.reviewerNote": ("Reviewer note", "审阅意见"),
    "pr.file": ("File", "文件"),
    "pr.left": ("left", "左侧"),
    "pr.right": ("right", "右侧"),
    "pr.submit": ("Submit revision {number}", "提交修订版本 {number}"),
    "pr.instructions": ("Address the open comments. Leave live sources untouched.", "请处理未解决的批注，勿修改原稿。"),
    "pr.payload": ("Supply a JSON object on stdin with a `files` map of full texts or null for deletions.",
                   "通过标准输入提供 JSON 对象，在 `files` 中写入文件全文。删除文件时将其值设为 null。"),
}


LANGUAGES = ("en", "zh")
CATALOG = {lang: {key: pair[i] for key, pair in MESSAGES.items()} for i, lang in enumerate(LANGUAGES)}


def translate(lang, key, **variables):
    return CATALOG.get(lang, CATALOG["en"])[key].format(**variables)


def browser_language(header):
    """Negotiate supported languages in preference order. None lets JS use navigator."""
    choices = []
    for item in (header or "").lower().split(","):
        tag, _, options = item.strip().partition(";")
        try:
            weight = float(options.strip().removeprefix("q=") or 1)
        except ValueError:
            continue
        if 0 < weight <= 1 and tag.startswith(LANGUAGES):
            choices.append((weight, tag[:2]))
    return max(choices, key=lambda item: item[0])[1] if choices else None


def resolve_language(config, query=None, accept_language=""):
    configured = config.get("language")
    override = (query or {}).get("lang", [None])[0]
    if override in LANGUAGES:
        return override
    if configured in LANGUAGES:
        return configured
    return browser_language(accept_language) or "en"


BUTTON = """<button type="button" id="lang-toggle" class="tone-btn lang-toggle" data-variant="ghost"
    data-i18n-title="language" data-i18n-aria-label="language">
    <span aria-hidden="true" class="lang-zh"></span><span aria-hidden="true">/</span><span aria-hidden="true" class="lang-en">EN</span>
</button>"""

STYLE = r"""
button.lang-toggle, .topbar button.lang-toggle {
  display:inline-flex; align-items:center; justify-content:center; gap:4px; flex:none; width:58px;
  height:32px; padding:0; font:500 12px system-ui; border-radius:10px; white-space:nowrap;
  cursor:pointer; color:inherit; background:transparent; border:1px solid color-mix(in srgb,currentColor 16%,transparent);
}
.lang-toggle:hover { background:color-mix(in srgb,currentColor 7%,transparent) }
.lang-toggle > span { pointer-events:none; opacity:.55 }
.lang-zh::before { content:"\4e2d"; }
:lang(zh) > .lang-zh, :lang(en) > .lang-en { font-weight:750; opacity:1 }
"""

# Only marked tags in page templates are filled. Skip script/style bodies, including
# embedded JSON with arbitrary user text. Escaped manuscript HTML cannot be a tag.
_TAG = re.compile(r"<(?:script|style)\b[^>]*>.*?</(?:script|style)>|<[a-z][^<>]*\sdata-i18n[^<>]*>", re.S)
_BINDING = re.compile(r'\sdata-i18n(?:-(title|aria-label|placeholder))?="([\w.-]+)"')
_ARGS = re.compile(r"""\sdata-i18n-args=(["'])(.*?)\1""")


def render(markup, config, query=None, accept_language=""):
    lang = resolve_language(config, query, accept_language)
    locale = "zh-CN" if lang == "zh" else "en"

    def fill(match):
        tag = match[0]
        if tag.startswith(("<script", "<style")):
            return tag
        args = _ARGS.search(tag)
        params = json.loads(html.unescape(args[2])) if args else {}
        attrs, text = "", ""
        for attr, key in _BINDING.findall(tag):
            value = html.escape(translate(lang, key, **params))
            if attr:
                attrs += f' {attr}="{value}"'
            else:
                text = value
        return tag[:-1] + attrs + ">" + text

    markup = _TAG.sub(fill, markup)
    markup = markup.replace('<html lang="zh-CN"', f'<html lang="{locale}"', 1)
    settings = dict(initial=lang, configured=config.get("language") if config.get("language") in LANGUAGES else None,
                    browser=browser_language(accept_language), catalog=CATALOG)
    # ASCII JSON keeps inactive translations out of the rendered chrome and is
    # safe inside a script element, even if a translation contains HTML syntax.
    payload = json.dumps(settings, separators=(",", ":")).replace("<", r"\u003c")
    boot = CLIENT.replace("__STUDIO_SETTINGS__", payload)
    suffix = " · " + html.escape(translate(lang, "studio"))
    return markup.replace("</title>", suffix + "</title>\n<style>" + STYLE + "</style>\n<script>" + boot + "</script>", 1)


CLIENT = r"""
window.UI = (() => {
  const {initial, configured, browser, catalog} = __STUDIO_SETTINGS__;
  const root = document.documentElement, key = 'prs_ui_lang';
  const valid = value => value === 'en' || value === 'zh' ? value : null;
  const override = () => valid(new URL(location.href).searchParams.get('lang'));
  function resolve() {
    let stored;
    try { stored = valid(localStorage.getItem(key)); } catch {}
    const preferred = [...(navigator.languages || []), navigator.language].find(v => /^(zh|en)/i.test(v));
    return override() || stored || configured || browser || (/^zh/i.test(preferred) ? 'zh' : 'en');
  }
  let lang = resolve();
  const locale = () => lang === 'zh' ? 'zh-CN' : 'en';
  const t = (name, args = {}, language = lang) => {
    const pattern = catalog[language][name];
    if (typeof pattern !== 'string') throw new Error('Unknown UI translation: ' + name);
    return pattern.replace(/\{(\w+)\}/g, (_, field) => String(args[field] ?? ''));
  };
  const escape = str => String(str).replace(/[&<>"']/g, ch => (
    {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
  const binding = attr => attr ? 'data-i18n-' + attr : 'data-i18n';
  function marker(attr, name, args) {
    const id = binding(attr);
    return id + '="' + name + '"' + (args ? ' ' + id + '-args="' + escape(JSON.stringify(args)) + '"' : '');
  }
  function attrs(attr, name, args) {
    return marker(attr, name, args) + ' ' + attr + '="' + escape(t(name,args)) + '"';
  }
  function html(name, args) {
    return '<span ' + marker('', name, args) + '>' + escape(t(name,args)) + '</span>';
  }
  function write(el, attr, name, args) {
    const value = t(name, args);
    if (attr) el.setAttribute(attr, value);
    else if (el.textContent !== value) el.textContent = value;
  }
  function attr(el, attr, name, args) {
    const id = binding(attr);
    el.setAttribute(id, name);
    if (args) el.setAttribute(id + '-args', JSON.stringify(args));
    else el.removeAttribute(id + '-args');
    write(el, attr, name, args);
  }
  const set = (el, name, args) => attr(el, '', name, args);
  function text(name, args) {
    const span = document.createElement('span');
    set(span, name, args);
    return span;
  }
  function button() {
    const el = document.getElementById('lang-toggle').cloneNode(true);
    el.removeAttribute('id');
    return el;
  }
  const listeners = new Set();
  let preserveReadingPosition = update => update();
  let prefix = document.title.slice(0, -(' · ' + t('studio', {}, initial)).length);
  const title = () => { document.title = prefix + ' · ' + t('studio'); };
  function refresh() {
    root.lang = locale();
    title();
    for (const attr of ['', 'title', 'aria-label', 'placeholder']) {
      const id = binding(attr);
      for (const el of document.querySelectorAll('[' + id + ']')) {
        const args = el.getAttribute(id + '-args') || el.getAttribute('data-i18n-args');
        write(el, attr, el.getAttribute(id), args ? JSON.parse(args) : {});
      }
    }
    listeners.forEach(fn => fn(lang));
  }
  function change(next) {
    if (next === lang) return;
    preserveReadingPosition(() => {
      lang = next;
      refresh();
    });
  }
  // Before body parsing, hide a mismatched server render until bound labels
  // reflect the local preference. Normal negotiated pages can paint immediately.
  root.lang = locale();
  title();
  if (lang !== initial) {
    root.style.visibility = 'hidden';
    document.addEventListener('DOMContentLoaded', () => {
      try { refresh(); } finally { root.style.visibility = ''; }
    }, {once:true});
  }
  document.addEventListener('click', event => {
    if (!event.target.closest('.lang-toggle')) return;
    const next = lang === 'en' ? 'zh' : 'en';
    try { localStorage.setItem(key, next); } catch {}
    const url = new URL(location.href);
    if (url.searchParams.has('lang')) {
      url.searchParams.delete('lang');
      history.replaceState(history.state, '', url);
    }
    change(next);
  });
  window.addEventListener('storage', event => {
    if (event.key === key || event.key === null) change(resolve());
  });
  window.addEventListener('pageshow', event => { if (event.persisted) change(resolve()); });
  return {t, html, text, set, attr, attrs, button, onChange:fn => listeners.add(fn),
          preservePosition:fn => { preserveReadingPosition = fn; }, get lang() { return lang; },
          get titlePrefix() { return prefix; }, set titlePrefix(value) { prefix = value; title(); }};
})();
"""
