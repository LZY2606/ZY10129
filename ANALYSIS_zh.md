# markdown-it-py 解析管线追踪分析

本文从 `MarkdownIt.parse()` / `render()` 入口出发，追踪 core / block / inline
三套 ruler 如何驱动各自的 State，逐步给 `Token` 的 `level`、`map`、`markup`、
`meta`、`children` 赋值，并解释一段具体文本为何形成最终 token 流。配套的可运行
工具是仓库根目录的 `trace_helper.py`，精确断言见
`tests/test_trace_helper.py`。

所有行号结论都可用 `.venv/bin/python trace_helper.py` 重新生成的 JSON 复核。

## 0. 样例文档（`trace_helper.DOCUMENT`，13 行，0 基编号）

```text
 0  # Title `code` &amp; ref
 1  (空行)
 2  > Outer *em **strong***
 3  >lazy `x &amp; y` [label]
 4  >
 5  >> Inner quote
 6  (空行)
 7  - one *a*
 8    1. nested `c`
 9    2. [label][label]
10  - two
11  (空行)
12  [label]: /url "T"
```

它覆盖：懒续行（line 3）、嵌套引用（line 5）、列表与嵌套有序列表（7-10）、
强调/强强调（line 2、7）、反引号代码段（0、3、8）、实体（line 0、3）、
reference link（3、9）与其定义（12）。

## 1. 入口与三套 ruler / 三个 State

`MarkdownIt.parse(src, env)`（`markdown_it/main.py:257`）只做三件事：校验
`env` 是 MutableMapping、构造 `StateCore(src, self, env)`、调用
`self.core.process(state)` 并返回 `state.tokens`。`render()`（`main.py:280`）
就是 `parse(...)` 后把 token 流交给 `renderer.render(...)`，渲染阶段不再解析。

`StateCore`（`markdown_it/rules_core/state_core.py:13`）极简：`src`、`md`、
`env`、`tokens: list[Token]`、`inlineMode`。它是贯穿整个 parse 的“总线”。

core ruler 在 `ParserCore.__init__` 中 push 7 条规则
（`markdown_it/parser_core.py:21`），但 **commonmark preset 只启用 4 条**：
`normalize → block → inline → text_join`；`linkify / replacements / smartquotes`
存在但被 `enableOnly` 关闭（`pyproject` 依赖的 preset：
`markdown_it/presets/commonmark.py:44`）。`ParserCore.process`
（`parser_core.py:43`）每次都执行 `self.ruler.getRules("")` 拿到默认链。

block 与 inline 各自有独立的 parser 和 State：

| 链 | 规则容器 | State | 驱动方法 | 产物位置 |
|---|---|---|---|---|
| core | `md.core.ruler` | `StateCore` | `core.process` | `state.tokens`（块流） |
| block | `md.block.ruler` | `StateBlock` | `block.tokenize(state, start, end)` | 传入的 outTokens |
| inline ruler1 | `md.inline.ruler` | `StateInline` | `inline.tokenize(state)` | `state.tokens` |
| inline ruler2 | `md.inline.ruler2` | 同上（复用） | `parse` 末尾逐条执行 | 原地改写 token 与 delimiter |

block 规则构造时带 `alt` 数组（`parser_block.py:25` 起），例如
`blockquote` 的 alt 是 `["paragraph","reference","blockquote","list"]`，
表示它同时注册到这些“终止探测链”里——这正是段落/引用/列表在不产生 token 的
`silent=True` 探测时互相终止的机制。inline 规则没有 alt 概念。

## 2. `Token` 的五个关键字段在哪里被赋值

- `level`：块级 token 在 `StateBlock.push()`（`state_block.py:113`）里赋值——
  先看 nesting：闭 token 先 `state.level -= 1` 再记录，因此开闭同层；开 token
  记录当前层后 `+= 1`。inline token 在 `StateInline.push()`
  （`state_inline.py:155`）里做同样的事，但 **ruler2 的 `fragments_join`
  会把 inline children 的 level 全部重新计算一遍**（`fragments_join.py:16`），
  所以最终 inline 子 token 的 level 从 0 开始计数（`em_open` 是 0、其内部
  text 是 1），不继承块级 `inline` 容器的 level。
- `map`：只由 block 规则写，格式 `[lineBegin, lineEnd)`，**半开区间**
  （`token.py:34` 注释与每个 block 规则一致）。只有这些 token 有 map：
  `*_open`（heading/blockquote/list/list_item）、`inline` 容器、自闭合的
  `fence/code_block/html_block` 等。`*_close`、所有 inline 子 token 恒为
  `map=None`。
- `markup`：记录触发语法的字面标记：heading 是 `#`×n（`heading.py:60`）、
  blockquote/list 的开闭是 `>`/`-`/`.`、fence 是 ``` ``` ``` 串、emphasis
  在 ruler2 里被改写成 `*` 或 `**`（`emphasis.py:60`）、code_inline 是
  反引号串（`backticks.py:55`）、text_special 是原始的 `&amp;` / `\x`。
- `meta`：默认为空 dict，是“插件自由区”。样例中唯一非空的是 reference：
  link rule 在 `store_labels` 开启时才写 `meta["label"]`；ref 定义本身
  不产生 token，而是写进 `env["references"][label] = {href,title,map}`
  （`reference.py:213`）。list 任务项（tasklists 选项）会写
  `list_item_open.meta["checked"]`，本 fork 还支持 alert/definition。
- `children`：只有块级 `inline` 容器（以及 image token）有 children。
  block 阶段先 `token.children = []` 占位（如 `paragraph.py:51`），
  core 的 `inline` 规则（`rules_core/inline.py:5`）逐个找到
  `type=="inline"` 的块 token，调用 `md.inline.parse(token.content, ...,
  token.children)` 填充。

## 3. 逐阶段追踪样例文档

### 阶段 A：core `normalize`

`NEWLINES_RE` 把 `\r\n?` 归一为 `\n`，NUL 替换为 U+FFFD，直接改 `state.src`
（`rules_core/normalize.py:14`）。本样例无变化。归一化后再分行，保证
`StateBlock` 的行缓存与源码行一一对应。

### 阶段 B：core `block` —— `StateBlock` 的行缓存与递归 tokenize

`ParserBlock.parse`（`parser_block.py:105`）构造 `StateBlock`，其构造函数
（`state_block.py:16` 起）扫描整个 src 建立五张并行的“每行表”：

- `bMarks[i]`/`eMarks[i]`：第 i 行在 src 中的字符起止偏移（末尾追加一个
  fake sentinel 行，`lineMax = len(bMarks)-1 = 13`）；
- `tShift[i]`：首个非空白字符的偏移（tab 不展开）；
- `sCount[i]`：把 tab 展开成空格后的缩进；`bsCount[i]` 是给 blockquote
  覆写 bMarks 时保留 tab 信息的 hack。

`tokenize`（`parser_block.py:60`）是一个 `while line < endLine` 循环：
跳过空行 → 检查缩进终止与 `maxNesting` → 按 ruler 默认链顺序试规则，
第一条返回 True 的负责推进 `state.line` 并写 token。trace 记录到的
block_enter 嵌套层级（深度）为：

```text
depth 0: lines [0, 13)  blkIndent=0   （根）
depth 1: lines [2, 6)   blkIndent=0   （外层 blockquote 递归 tokenize）
depth 2: lines [5, 6)   blkIndent=0   （内层 blockquote）
depth 1: lines [7, 13)  blkIndent=2   （list 处理第一个 li 时递归）
depth 2: lines [8, 13)                （嵌套 ol 的第 1 项）
depth 2: lines [9, 13)                （嵌套 ol 的第 2 项）
depth 1: lines [10, 13)               （外层 ul 第 2 项 "- two"）
```

关键行级事件（trace 的 `block_rule` 事件）：

1. line 0：`code/fence/blockquote/hr/list/...` 全部 False，`heading` 命中，
   一次 push 三个 token：`heading_open(map=[0,1], markup="#", level=0)`、
   `inline(map=[0,1], level=1, children=[], content="Title `code` &amp; ref")`、
   `heading_close(level=0)`。
2. line 2：根层 `blockquote` 命中。它在正式解析前会**就地改写**
   bMarks/tShift/sCount/bsCount（剥掉 `> ` 前缀）并把旧值压栈，
   然后 push `blockquote_open(markup=">", map=[2,_])` 并
   **递归调用 `state.md.block.tokenize(state, 2, 6)`**，结束后恢复行表、
   回填 `map[1] = state.line = 6`（`blockquote.py:272` 起）。
3. **懒续行（line 3）**：在 depth-1 的 tokenize 里，line 2 先落到
   `paragraph` 规则。段落规则（`paragraph.py:10`）逐行向下扫描，对
   line 3 调用 alt 链 `ruler.getRules("paragraph")` 做 silent 探测：
   blockquote 规则在 line 3 发现该行没有 `>` 标记，而上一行（line 2
   剥前缀后）非空（`lastLineEmpty=False`），于是把 line 3 当作段落续行，
   并把 `state.sCount[3]` 置为 **-1** 作为“懒续行”标记
   （`blockquote.py:262`）。paragraph 因此一路吃到 line 4（空行）停止，
   产出 `paragraph_open/inline/paragraph_close(map=[2,4])`，
   inline.content 是两行经 `getLines` 拼接并 `mdTrim` 的：
   `"Outer *em **strong***\nlazy `x &amp; y` [label]"`。line 3 属于
   map `[2,4)` 但 **没有任何 token 的 map 以 3 为端点**——它的归属只能
   从“谁吃掉了它”的规则行为推断。
4. line 5：外层引用扫描到 line 5 仍有 `>>`（第二个 `>` 属于内层引用）。
   外层剥掉一个 `>`，depth-1 的 blockquote silent 探测在 line 5 命中，
   于是 depth-1 的 blockquote 规则递归 tokenize `[5,6)`：内部再剥一个
   `>` 并产出内层 `blockquote_open(map=[5,6], level=1)` 及其段落。
5. line 7：根层 `list` 命中（`list.py:101`）。它先 push
   `bullet_list_open(map=[7,_], markup="-")`，然后**每个 li 都临时修改
   `state.blkIndent`（line 7 时为 2）/listIndent/行首偏移并递归
   tokenize**，子调用结束再恢复。li 内的 paragraph 因此以 blkIndent=2
   解析，`1.`/`2.` 在更深的 tokenize 里被识别为嵌套有序列表（markup
   为 `.`，`list_item_open.info` 是序号串 `"1"`/`"2"`）。
6. 列表是否 tight：每个 li 子解析后，若中间出现空行则 `tight=False`；
   本列表整体 tight。`markTightParagraphs`（`list.py:86`）事后扫描，
   把 4 个 li 段落的 `paragraph_open` 与对应 `paragraph_close`
   （以及 `inline` 之后那一个 close）**只标记 `hidden=True`**，不删
   token、也不改 level。trace 在 `text_join` 快照里能看到 8 个 hidden
   token，level 仍是 2 或 4。
7. line 12：`reference` 规则（`reference.py`）命中，
   **不 push 任何 token**（`tokens_added=0`），只把定义写进
   `env["references"]["LABEL"] = {"title":"T","href":"/url","map":[12,13]}`
   （label 经 `normalizeReference` 折叠大小写/空白），并把
   `state.line` 推进到 13。这也是为什么最终块 token 只有 37 个，
   ref 定义的源码范围只存在于 env，而不存在于 token.map。

block 阶段结束时（trace 的 `core_done@block` 快照）共 37 个块 token，
其中 7 个 `inline` 容器（标题、引用两段、4 个列表项段落）
的 children 都还是空列表。

### 阶段 C：core `inline` —— pending 文本、delimiter 与 ruler2 配对

`rules_core/inline.py` 对每个块 `inline` token 调
`md.inline.parse(content, md, env, token.children)`。
`ParserInline.parse`（`parser_inline.py:206`）新建 `StateInline`（pos/posMax、
`pending`、`delimiters`、`backticks` 缓存、`cache` 回溯表），先跑 ruler1
`tokenize`，再顺序跑 ruler2。

ruler1 循环（`parser_inline.py:174`）在每个 pos 依次试
`text, linkify, newline, escape, backticks, strikethrough, emphasis,
link, image, autolink, html_inline, entity`（后两者 commonmark 启用）：

- `text` 用 `terminator_re` 一次跳到下一个终止符，把普通字面子串
  `append_pending`，不立即产生 token；
- `backticks` 命中 `` `code` `` 时先 `state.push()`（push 会先 flush
  pending 成 text token），再产 `code_inline(markup="`")`，content 里
  `\n` 变空格并按 CommonMark 去一侧空格。**代码段内部不再过 entity 等
  规则**，所以 `` `x &amp; y` `` 的 content 原样保留 `&amp;`；
- `entity` 命中 `&amp;` 时产 `text_special(content="&", markup="&amp;",
  info="entity")`；
- `emphasis` 对每个 `*`/`_` 都 push 一个**独立的单字符 text token**，
  同时往 `state.delimiters` 追加 `Delimiter(marker, length, token=该 token
  下标, end=-1, open, close)`；
- `link` 在 `[label]` 后没有 `(` 时走 reference 分支，查
  `env["references"]`，命中后 push `link_open`，临时把
  `state.pos/posMax` 缩到 label 区间，**递归 `inline.tokenize(state)`**
  解析链接文字，再 push `link_close`。开 token 时 `StateInline.push` 会把
  当前 delimiter 列表压入 `_prev_delimiters` 并给该 token 的
  `tokens_meta` 挂一个全新 delimiter 列表，保证链接内外定界符隔离。

以引用段落 `Outer *em **strong***\nlazy ...` 为例，ruler1 刚结束时
（trace 的 `inline2@balance_pairs.before`）：

- token 流里 6 个 `*` 都是 text：`text("Outer "), text("*")@1, text("em "),
  text("*")@3, text("*")@4, text("strong"), text("*")@6, text("*")@7,
  text("*")@8, softbreak, ...`；
- delimiters 为 6 项，token 下标 `[1,3,4,6,7,8]`，前三个 open、后三个
  close，**所有 `end` 都是 -1**：

```text
[(',*', open=True,  close=False, end=-1, token=1),
 ('*', open=True,  close=False, end=-1, token=3),
 ('*', open=True,  close=False, end=-1, token=4),
 ('*', open=False, close=True,  end=-1, token=6),
 ('*', open=False, close=True,  end=-1, token=7),
 ('*', open=False, close=True,  end=-1, token=8)]
```

ruler2（commonmark 启用 3 条：`balance_pairs → emphasis →
fragments_join`，strikethrough 被 preset 关闭）：

1. `balance_pairs`（`balance_pairs.py` 的 `processDelimiters`）实现
   CommonMark “rule of 3” 的线性算法：从右向左为每个 closer 找 opener，
   命中就写 `opener.end = closerIdx`。配对后变成
   `token1.end=5, token3.end=4, token4.end=3`（closer 6/7/8 对应下标
   5/4/3）。这一步只改 delimiter，不动 token。
2. `emphasis.postProcess`（`emphasis.py:41`）倒序遍历 delimiter，把配对的
   text token 原地改写成开/闭标签：token 1 → `em_open(markup="*")`，
   token 3/4 相邻且与 token 7/6 相邻配对 → 合并成
   `strong_open/strong_close(markup="**")`（相邻两个同 marker 合并为
   strong），token 8 → `em_close`，多余的 `*` text 被清空内容。
3. `fragments_join` 把相邻 text 合并、删除空 text，并且**按 nesting
   重算所有 inline token 的 level**（从 0 开始）。最终该 inline 的
   children 为：

```text
text("Outer ") lvl0, em_open lvl0, text("em ") lvl1,
strong_open lvl1, text("strong") lvl2, strong_close lvl1,
text("") lvl1, em_close lvl0, softbreak lvl0,
text("lazy ") lvl0, code_inline lvl0, text(" ") lvl0,
link_open lvl0, text("label") lvl1, link_close lvl0
```

### 阶段 D：core `text_join`

对每个块 inline 容器，把残留的 `text_special` 改名为 `text` 并把相邻 text
一次性 `"".join` 合并（`rules_core/text_join.py:21`）。因此标题行在
`inline` 阶段刚产出的 5 个 children
`text("Title "), code_inline("code"), text(" "), text_special("&",
markup="&amp;",info="entity"), text(" ref")` 到最终流只剩 3 个：
`text("Title "), code_inline("code"), text(" & ref")`。**实体的原始书写
`&amp;` 在最终 token 里已经丢失**（markup 被 text 化），渲染时看到的
`&amp;` 是 renderer 对解码后的 `&` 再 `escapeHtml` 产生的。

## 4. level、map、hidden 的规律总结

- **开闭同层**：`blockquote_open` level=0，包住的段落 open level=1，
  `blockquote_close` 也是 0；嵌套内层 open 是 1、其 close 也是 1。
- **inline children 独立从 0 计层**：与块级 `inline` 容器自身的 level
  （1/2/3/5...）无关，因为 ruler2 重算。
- **hidden 不改 level、不删 token**：tight 列表里的 `paragraph_open/close`
  仍占位并保持 level 2/4，`RendererHTML.renderToken` 见到 `hidden`
  直接返回 `""`（`renderer.py:117`），从而得到 `<li>one <em>a</em>` 而
  没有 `<p>`；hidden 还参与“在隐藏段落后补一个换行”的排版判断。
- **map 全部半开**：`[a,b)` 覆盖的源码行正好是 `src_lines[a:b]`；
  heading `[0,1)` 只覆盖第 0 行；paragraph `[2,4)` 覆盖 2、3 两行
  （含懒续行）；blockquote `[2,6)` 覆盖 2-5（含中间空 line 4 与内层
  quote line 5）；list `[7,12)` 覆盖 7-11（含空行与嵌套项）；
  ref 定义 `[12,13)`。
## 5. 至少一个 token 的源码范围无法从 map 直接得到——限制在哪层

可以举出多个，本质都来自 **inline 层只拿到“抽取后的子串”，且
`Token.map` 的设计粒度只到“行”**：

1. 引用段落里的 `code_inline("x &amp; y")` 位于源码 line 3（懒续行），
   但它 `map=None`；所属的块 `inline` 容器 map 是 `[2,4)`，跨越两行，
   无法据此判断该 code span 在第几行、更无法得到列偏移。
2. line 9 的 reference link `link_open` 同样 `map=None`；它的文本
   `[label][label]` 在容器 `[9,10)` 内，但没有任何字段记录起止列。
3. 即使在单行 heading（map `[0,1)`）里，`&amp;` 对应的字符区间也无记录，
   且如前述 markup 在 text_join 后被抹掉。

根因在分层边界，而不是某个规则疏忽：

- block 规则调 `getLines()`/读 `bMarks` 时知道字符位置，但只把**拼接后的
  content 字符串**交给 inline（`paragraph.py:45`、`rules_core/inline.py:9`），
  行首缩进、`>` 前缀、懒续行拼接等信息在 content 里已经被抹平
  （`\n` 是唯一残留，且 backticks/newline 还会进一步转换它）；
- `StateInline` 内部确实有 `pos/posMax`（相对 content 的字符偏移），
  但 `StateInline.push()`（`state_inline.py:155`）从不把 pos 写进 token，
  `Token.map` 也只接受 `list[int]` 行对；
- 因此限制来自 **inline 层的 token 模型**（只存 content/markup，不存
  source location）加上 **core 层把块 content 抽取成独立字符串时丢失
  行映射**。想要列级 range，只能在自定义 inline 规则里读 `state.pos`
  自行写入 `token.meta`（插件逃生舱），框架本身不提供。

同理，reference 定义的范围在 `env["references"][...]["map"]` 而非任何
token 里——因为 `reference` 规则选择“零 token + env 元数据”的设计。

## 6. 三个最小插件与 Ruler 缓存语义

`trace_helper.py` 提供三个插件（签名都是 `plugin(md)`，用 `md.use(...)`）：

1. `callout_before_plugin`：`md.block.ruler.before("paragraph",
   "trace_callout", fn, {"alt": ["paragraph","blockquote","list"]})`。
   它在默认链里插队到 paragraph 之前，因此改变 **block 阶段**：对
   `@@!` 行抢先返回 True、推进 `state.line`、push 自定义开闭 token；
   注册 alt 后，段落的 silent 终止链也会调到它，使 `text\n@@!` 中的
   段落止于第一行（map `[0,1)`）。另加了对应的 renderer rule。
2. `custom_entity_plugin`：`md.inline.ruler.at("entity", entity_plus)`
   替换已有规则；新函数识别 `&custom;`（产 ★），其余委托原 entity。
   它改变 **inline 阶段**的 token（text_special 内容），发生在
   `state.pos` 推进期间。
3. `annotate_code_plugin`：`md.core.ruler.after("inline", ...)`，只在
   **core 后处理**遍历既有 token，给 `code_inline` 写
   `meta["annotated"]` 和 `data-code` 属性；不移动任何 state 游标、不
   重新解析。

### before / after / at / enableOnly 对缓存与 alt chain 的影响

`Ruler`（`markdown_it/ruler.py`）内部是 `__rules__: list[Rule]` 加一个
惰性缓存 `__cache__: dict[chain, list[fn]] | None`：

- `push/before/after/at/enable/disable/enableOnly` 全部把
  `__cache__ = None`（见对应方法末尾）；下次 `getRules(chain)` 时
  `__compile__()`（`ruler.py:91`）重建：收集所有启用规则的 alt 名作为
  chain 集合，默认链 `""` 含全部启用规则，命名链只含 `chain in rule.alt`
  的规则。所以缓存失效是“懒重建”，不是注册时立即算。
- `before/after` 插入 `Rule(name, enabled=True, fn, alt=options.alt)`
  （默认 `alt=[]`）：只进默认链；显式给 alt 才进 paragraph/list 等
  终止链。`at` 原地换 fn，**并把 alt 重置为传入值（默认 `[]`）**——用
  `at` 替换 block 规则若忘了回传 alt，会把它从所有终止链里摘掉。
- `enableOnly(names)` 先把所有规则 `enabled=False` 再 enable 指定集合，
  同样令缓存失效；preset 的 `configure` 正是用它裁剪规则
  （commonmark 因此没有 strikethrough/smartquotes/linkify）。
- 实例隔离：`MarkdownIt.__init__` 各自 new 一个 `Ruler`（经
  `ParserBlock/Inline/Core`），规则函数与缓存都挂在实例上。在 md_a 上
  `at/use` 不会触及 md_b 的 `__rules__`（测试
  `test_plugin_registration_does_not_pollute_other_instance` 验证两个
  entity fn 不是同一对象，且 md_b 输出不含 ★）。模块级 `_PRESETS` 是
  配置数据而不是规则函数共享源，因此也不存在“污染另一实例”的路径。
### 规则抛错与嵌套 parse：env / state / 缓存残留

- **State 不残留**：`StateCore/StateBlock/StateInline` 都在每次 parse /
  每次 `block.parse` / 每次 `inline.parse` 内部新建（`main.py:273`、
  `parser_block.py:111`、`parser_inline.py:208`），异常传播后这些对象
  只被调用栈引用，随后被回收；`delimiters`、`pending`、`pos`、行表等
  都不会回流到 md 实例。
- **env 会保留“已完成规则”的副作用**：在 `block` 之后插入一个必抛错的
  规则，parse 抛出后传入的 env 里已经有 `references`（reference 规则
  先于异常执行）。env 是调用者传入、跨规则共享的沙盒，这是设计使然，
  不是缓存残留。
- **规则缓存不残留也不损坏**：异常发生在“执行链中某个 fn”期间，
  `getRules` 早已返回函数列表；异常既不会让 `__cache__` 变 None 也不会
  破坏它（trace 实测异常后 `md.core.ruler.__cache__ is not None`）。
  disable 掉坏规则后，同一实例可立即正常解析出 37 个 token。
- **嵌套 parse**：在一个自定义 block 规则里调用 `state.md.parse(...)`
  会建立全新的 StateCore/StateBlock/StateInline 与独立的
  delimiter 栈，但若传入 `dict(state.env)` 的浅拷贝，嵌套 parse 里
  reference 解析与外层共享同一个 `env["references"]` 对象（测试
  `test_nested_parse_uses_fresh_state_and_shared_env` 用预填的
  `{"LABEL": {...}}` 验证子 parse 得到
  `link_open/text/link_close`，且 `is` 同一引用）。嵌套结束后外层
  继续用自己的 state 写 token，互不串扰；ruler 缓存也不受影响。
  注意顺序陷阱：ref 定义在外层 block 扫描的后面才入 env，嵌套 parse
  若要解析 reference link，需要 env 已预填或定义出现在前面。
- 递归保护：两层 parser 的 tokenize 都用 `state.level` 与
  `options.maxNesting` 限制嵌套深度；inline 的 `skipToken` 也用
  `state.cache: {start:end}` 记忆回溯结果（`parser_inline.py:127`），
  缓存属于单次 StateInline，parse 结束即销毁。

### renderer rule 的边界：消费 token，不重新解析

`md.add_render_rule(name, fn)`（`main.py:225`）只是在
`renderer.rules[type]` 里放一个按 **token.type** 索引的函数，且经
`function.__get__(self.renderer)` 绑定到该 renderer。渲染时
`RendererHTML.render`（`renderer.py:56`）线性遍历块 token，遇到
`type=="inline"` 才下钻 children，其余按 type 查 rules，查不到走
`renderToken`。因此：

- renderer rule 拿到的是 `(tokens, idx, options, env)`，只能读/改 token
  属性并返回字符串，**没有 state、没有 ruler、不会触发 inline 解析**；
- 覆盖 `em_open/em_close` 只会把 `<em>` 换成 `<i>`（测试验证 token 流
  类型序列在 render 前后完全一致）；
- 注册一个从不产生的 token type（`nonexistent_type`）永远不会被调用，
  不会报错；
- 它甚至可以在渲染时改 attr（例如 `image` 渲染时才计算 alt 文本），
  但这种改动作用于 token 对象，属于渲染副作用，不改变解析结构。

## 7. trace helper 的设计与“无全局状态”保证

`trace_helper.py` 的 `Tracer(md)` 只在构造时临时改 **这一个实例**：

- 不修改任何 `Rule.fn`/`Rule.alt`/enabled，因此缓存结构与 alt 成员关系
  保持原样；改为包一层 `ruler.getRules`：它从原始缓存取 fn 列表后映射
  成事件包装（含 paragraph/list/blockquote 的 silent alt 链），对安装
  tracer **之后**才注册的插件规则也能即时包装；
- 用方法替换包住 `core.process`、`block.tokenize`、`inline.tokenize`、
  `inline.parse`，记录 stage 进入/退出、规则名、行号/pos、matched、
  token 增量、pending、delimiter 快照；
- `uninstall()` 恢复绑定方法与 `getRules`，没有模块级可变状态；普通
  `MarkdownIt()`（未安装 tracer）解析时完全不经过 helper 任何代码，
  关闭 trace 无额外全局状态；
- 输出 `to_json()` 为稳定 JSON：`sort_keys=True`、每次 trace 重置 run
  序号、事件只含规则名/token 索引/源码行/标量字段与文本，含
  `src`、`lines`、`active_rules`、`events`，连续两次输出字节相同，
  不含对象地址（测试 `test_trace_json_is_stable_and_address_free`）。
- 事件记录避免固化整棵 token 树：只在 `block` 与 `text_join` 两个最有
  解释力的点输出块级 token 摘要，inline2 记录定界符前后配对表与
  token 类型流，测试据此精确断言而不 pin 全量 dump。

复现方式：

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[testing]'
.venv/bin/python trace_helper.py > /tmp/trace.json   # 完整稳定 JSON
.venv/bin/python -m pytest -q                          # 全量测试
.venv/bin/python -m pytest tests/test_trace_helper.py -q
```

测试集 `tests/test_trace_helper.py`（20 个）精确核对：core 四规则顺序、
block 递归深度/行区间、map 半开与懒续行归属、hidden 段落的 level、
实体 text_special 中间态、emphasis 定界符 end 配对的前后两态、三个
插件、Ruler 缓存失效与 alt 链、实例隔离、规则异常后的可复用性、嵌套
parse 的状态/env 关系、renderer rule 不改 token 流、以及 JSON 稳定性
与 uninstall 还原。
