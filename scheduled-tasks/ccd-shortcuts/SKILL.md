---
name: ccd-shortcuts
description: 每周一 10:17 输出 Claude Code Desktop 快捷键全量表，并标记相对上次的新增 / 改键
---

每周输出 Claude Code Desktop（`/Applications/Claude.app`）的**快捷键全量表**，翻译成中文，并在表内标记出相对上次的变化。

## 步骤

1. 运行提取脚本。它产出一份完整的 Markdown 全量表（三个 section），变化行已用 🆕 / ✏️ 标好：

```bash
python3 ~/.claude/scheduled-tasks/ccd-shortcuts/extract.py
```

2. **把表格重新输出给我，"命令 / 说明"那一列全部翻成中文。**

   - 标签是从 app bundle 里扒出来的英文（`Toggle sidebar`）或内部命令名（`cycleTranscriptMode`），**你直接翻，不要保留英文原文**。用户英文不好，看不懂英文表格等于白给。
   - 翻译要说人话、说清楚**实际效果**，不要字面直译。例：`cycleTranscriptMode` → "循环切换 transcript 视图"，不是"循环转录模式"；`Send in a forked session` → "发到 fork 出的新会话（仅本地会话）"。
   - 遇到含义拿不准的命令，去 bundle 里搜它的实现再翻，别猜。用脚本自带的 `--grep`：

     ```bash
     python3 ~/.claude/scheduled-tasks/ccd-shortcuts/extract.py --grep 'cycleTranscriptMode'
     ```

     参数是 Python 正则，按内容搜全部已缓存 chunk，命中处前后各打印约 240 字符并标出所在 chunk 文件名。
     不要自己去 `/Applications/Claude.app` 里翻：6.x 起本地只剩一个占位页，界面代码是从 claude.ai 远程加载的，落在 Electron 的 HTTP 缓存里，且多数是 zstd 压缩，`grep` 和 `cat` 都搜不到。
   - 三个 section 全都要，不要节选、不要只列变化、不要因为长就压成摘要。
   - 脚本输出末尾若有 `<!-- CHANGELOG ... -->` 注释块，不要显示给我，那是给你看的。

3. 表格**之后**追加一段中文说明：

   - **有变化时**（表头写着"共 N 处变动"，N > 0）：逐条讲清楚每个 🆕 / ✏️ / 移除项对应界面上什么操作、值不值得记。
   - **无变化时**（N = 0）：只写一行"相比上次无变化"，然后从全量表里挑 2–3 个我大概率还不知道、但实用的快捷键，各用一句话讲讲。不要每天重复推荐同样的几个。

4. **stderr 出现 WARN 或 ERROR** —— 说明 bundle 结构变了、正则失效，**不是快捷键被删了**。此时明确告诉我 `extract.py` 需要修，指出哪个 section（pane / registry / modal）解析不出来了，并给出你判断的新结构。绝对不要把解析失败汇报成"快捷键被移除"。

   stderr 里还有三行 `source:`，写明每个 section 是从哪个 chunk 读出来的、那份缓存是什么时候落盘的。只在排查"这行怪数据哪来的"时看它；**日期不等于版本新旧**——内容没变的 chunk 跨版本不会被重新写入，日期旧不代表过时。

   **先看有没有「the cached ⌘/ modal chunk … is from an older build」这条 WARN，以及「the pane / modal chunk is not in the cache at all」。**这两条都别碰 `extract.py`：⌘/ 弹窗和 pane 键位表是按需加载的 chunk，很久没开过就只剩旧 build 留在缓存里，甚至被 LRU 清掉。处理办法就一条：**在 Claude.app 里按一次 ⌘/，然后重跑**——⌘/ 那个 chunk 自己 import pane 键位表，一次按键把两个都拉回来。这两条 WARN 在时，其他 modal / registry 的 NOTE 大概率都是连带结果，脚本会在提示里直接写明「extract.py does NOT need fixing for this」。

   `NOTE:` 开头的那行不是待修项——有少数行的键位是父组件当 prop 传进来的，或者来自一个 hook，bundle 文本里根本没写，脚本按设计把它们略去。

   真正需要改脚本的，是没有 skew WARN 却仍然出现「extract.py needs updating」的情况。

## 三个 section 的含义

- **pane** —— 面板/输入框硬编码键位表，这一列是内部命令名。**其中一部分不出现在 ⌘/ 弹窗里**（例如 `⌃O` 循环 transcript 视图），这类"隐藏快捷键"是重点，新出现时要特别指出。
- **registry** —— 全局命令注册表，带界面上的英文标签。
- **modal** —— ⌘/ 内置弹窗里实际渲染的行，即官方文档化的那批。

同一个键在不同 section 含义可能不同（例如 `⌘⇧I` 在 pane 层是模型菜单、在注册表里是 Import issue / 无痕对话），汇报时注意区分，别当成冲突。

快照存在 `~/.claude/scheduled-tasks/ccd-shortcuts/snapshot.json`，脚本每次运行后自动更新。

解析失败的行会从上次快照原样带回来（carry_forward），所以表是全的；代价是脚本以前读错的值也会一直留着，而且会和新读对的值并排出现（比如 `⌥Q Find next` 挨着 `⌘G Find next`）。碰到这种并排，说明该重建基线了：

```bash
python3 ~/.claude/scheduled-tasks/ccd-shortcuts/extract.py --rebaseline
```

`--rebaseline` 只用这一次运行的结果重写快照，不带回任何旧行、不打变化标记。跑完那轮没有"相比上次"可言，汇报时要说明这是重建基线。平时不要用；三个 section 里只要有一个没读全，脚本会直接拒绝它。

**CCD 19.x 把 bundle 整个重写了，`extract.py` 的三个解析器 2026-12-14 换过一轮。**快照里多了一个 `schema` 字段：旧快照是 schema 1，新解析器写 schema 2。两者的行不是一个口径（registry 的英文标签换了来源；modal 一节现在只取 ⌘/ 的分组表，不再混进模拟器面板那类"界面上任何一行快捷键"），所以**脚本遇到 schema 不一致会自动按"重建基线"处理**：不按行带回旧数据、不打任何变化标记，并在 stderr 说明这一轮没有"相比上次"。整节为空的 section 仍然保留上次的行，不会丢。这件事不需要你做任何动作，但那一轮的汇报要写明是重建基线。

换下来的东西，排查时用得上：

- registry 不再是"标签和键位写在同一个条目里"，键位改成一张紧凑表（值可以是裸字符串，也可以是带 platform / app / code / matchBy 的对象），运行时展开；`mod+` 在 mac 上变 `cmd+`。
- 英文标签从 registry 条目里拆走了，现在来自 ⌘/ 的标签表和一张"命令描述表"。拿不到标签的行直接显示命令 id，脚本会出 NOTE 说明是哪种原因。
- ⌘/ 弹窗不再是渲染出来的 JSX 行，改成"分组表 + 自带键表 + 回退"：命令在 pane 表里就取 pane 的键，否则取 registry 的。所以 **pane 一节缺了，modal 一节会跟着少三分之一**——这种情况下脚本会用上次快照的 pane 把那些行补回来，并注明键位是上一轮的。
- 缓存里同一个 chunk 名会对应**不同 build 的不同模块**（有一份 16 KB 是命令描述表，同名的另一份只有 285 B，内容完全无关），所以 `chunk_src` 现在按确切文件名解析，按逻辑名取最新只是兜底。以前取最新会拿错文件，明明在 bundle 里的标签会读成"不存在"；`--grep` 也只搜得到一部分缓存。

数据来源是 Electron 的 HTTP 缓存（`~/Library/Application Support/Claude/Cache/Cache_Data`），也就是"这台机器最近加载过的 chunk"，不是完整 bundle。某个界面长期没打开，对应的 chunk 可能根本不在缓存里，那个 section 会报 `NOT FOUND`——这时打开对应界面（⌘/ 开弹窗）再跑一次。自检：`extract.py --demo`。