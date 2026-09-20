# markdown-it-py 三链驱动与 Token 赋值追踪分析

本文从 `MarkdownIt.parse()` / `render()` 入口出发，追踪 core / block / inline 三套
ruler 如何各自驱动一个 State，说明 `level`、`map`、`markup`、`meta`、`children`
在什么阶段、由哪一层赋值；并借助 `trace_helper/`（一个只包裹规则、不改写解析逻辑
的追踪器）逐阶段记录一段真实文档的状态变化。所有数字均可用
`.venv/bin/python -m trace_helper` 复现。

- 样例文档：`trace_helper/sample.md`（懒续行、嵌套引用、列表、强调、反引号、实体、reference link）
- 追踪器：`trace_helper/tracer.py`；插件：`trace_helper/plugins.py`
- 稳定事件流：`trace_helper/sample-trace.jsonl`（170 个事件）
- 精确测试：`tests/test_trace_helper.py`（15 个用例）

## 0. 总入口与三条链的装配

`MarkdownIt.parse(src, env)`（`markdown_it/main.py:257`）只做三件事：

1. 规范化 `env`（调用方不传时新建一个 `{}`），构造 `StateCore(src, self, env)`；
2. 调用 `self.core.process(state)`；
3. 返回 `state.tokens`。

`render()` 则是 `renderer.render(md.parse(src, env), options, env)`——渲染器拿到的
是**已经定型的 token 流和 env**，不接触源码、也无法触发重新解析（见第 7 节）。

三个解析器在 `MarkdownIt.__init__` 里各自 `new` 出来，互不共享：
`self.core = ParserCore()`、`self.block = ParserBlock()`、`self.inline = ParserInline()`。
每个解析器构造时用 `ruler.push(name, fn, options)` 把规则**按固定顺序**放入一个
`Ruler`（inline 额外有 `ruler2` 用于配对后处理）。因此“另一个 `MarkdownIt` 实例”
天然拥有独立的 ruler 与 renderer 规则字典（第 6 节实证）。

`StateCore` 只有 5 个字段：`src / md / env / tokens / inlineMode`。真正丰富的游标
状态在 block 与 inline 阶段按需新建：

- core `block` 规则调用 `md.block.parse(src, md, env, state.tokens)`，内部新建
  `StateBlock`，构造时一次性切行，填好 `bMarks/eMarks/tShift/sCount/bsCount`
  （每行起点、行尾、首非空白列、展开 tab 后的缩进），并设 `lineMax`。
- core `inline` 规则遍历 block 产出的每个 `type == "inline"` 的 token，调用
  `md.inline.parse(token.content, md, env, token.children)`，内部新建 `StateInline`
  （`pos/posMax/level/pending/delimiters/cache/backticks/linkLevel` 等）。

因此三链的嵌套关系是：**core 编排；block 递归切块；inline 对每个 inline 容器再做
一次独立的游标解析**。State 都是“一次解析一个”，用完即弃，不挂在 `md` 上。

## 1. 执行管线与本样例实际触发的阶段

core ruler 默认 push 了 7 条规则，但 commonmark preset 用 `enableOnly` 只启用了
4 条（`linkify / replacements / smartquotes` 被关掉）。trace 中 `chain == "core"`
恰好 4 个事件，顺序为：

`normalize → block → inline → text_join`

| 阶段 | 读/写的状态 | 本样例的关键产物 |
| --- | --- | --- |
| normalize | 改写 `state.src` | `\r\n` 归一为 `\n`，`\0` → `\ufffd`；本样例 src 不变（11 行） |
| block | 新建 `StateBlock`，写 `state.tokens` 与 `env["references"]` | 25 个 block token；reference 定义**不产出 token**，只写 env |
| inline | 为 5 个 inline 容器各新建 `StateInline`，写其 `children` | 每个容器的 em/strong/code/link/softbreak/entity 子 token |
| text_join | 合并 inline children | `text_special`（实体）转成 `text` 并与相邻 text 合并 |

block 阶段本身又是递归的：`ParserBlock.tokenize`（`markdown_it/parser_block.py:60`）
从 `state.line` 起逐行尝试规则；blockquote/list 命中后会**在同一条规则内再次调用
`state.md.block.tokenize(state, startLine, nextLine)`**，于是同一套 ruler 用同一个
`StateBlock`（但缩进/行表已被临时改写）递归驱动子块。

## 2. 逐阶段记录（block token、inline pending、delimiter 配对、core 后处理）

源文件（0 基行号）：

```
0  # Heading with *em* &amp;
1  (空)
2  [ex]: https://example.com "Example"
3  (空)
4  > Outer `code` &amp; line
5  > > Nested **bold** quote
6  lazy continuation here
7  (空)
8  - first [Example][ex] item
9  - second *em* item
10 wrapped lazy line
```

### 2.1 block 阶段

trace 里 `chain == "block"` 且 `matched` 的事件（按 seq）给出每个块规则消费的行区间、
`state.level` 前后值以及 append 的 token（带最终流索引）：

- `heading` 行 `0→1`，append 索引 0/1/2：`heading_open(map=[0,1])`、
  `inline(map=[0,1], content='Heading with *em* and &amp;', children=[])`、
  `heading_close(map=None)`。
- `reference` 行 `2→3`：**append 0 个 token**，只在 env 写入
  `references["EX"] = {href, title, map:[2,3]}`。这是“块规则有副作用但流里无痕”的
  典型例子（见第 4 节对源码范围的讨论）。
- 嵌套引用由两次 blockquote 命中体现：
  - 内层 `blockquote 5→7`（在 level=1 的递归 `tokenize` 中），append
    `blockquote_open(map=[5,7], level=1)`、`paragraph_open(map=[5,7], level=2)`、
    `inline(content='Nested **bold** quote\nlazy continuation here', map=[5,7])` 等；
  - 外层 `blockquote 4→7`（level=0），其 appended 列表包含了整棵子树（索引 3..12）。
  - 第 6 行 `lazy continuation here` 没有 `>` 前缀，却被吃进 map=[5,7] 的段落：
    见 2.2 的“终止探针”。
- `list 8→11`：`bullet_list_open(map=[8,11], markup='-')`，两个
  `list_item_open(markup='-', map=[8,9] / [9,11])`；两个 item 的段落
  `paragraph_open/close` 被置 `hidden=True`（紧列表），但中间的 `inline` 不 hidden。

`markup` 的来源是各块规则自己：heading 用 `"########"[:level]`；blockquote 用 `">"`；
list 的 open/`list_item_open`/close 都写 marker 字符 `"-"`。`meta` 在本样例的普通
commonmark 路径上保持 `{}`；它是为插件保留的口袋（仓库扩展的 GFM task list 会写
`token.meta = {"checked": ...}`，见 `rules_block/list.py:243`；开启 `store_labels`
时 inline link 会写 `token.meta["label"]`，见 `rules_inline/link.py`）。

### 2.2 懒续行是怎样被决定的（终止探针）

paragraph 规则（`rules_block/paragraph.py`）逐行调用
`ruler.getRules("paragraph")` 这个 **alt chain** 做 silent 预判；blockquote/list
也用各自的 alt chain（`getRules("blockquote") / getRules("list")`）预判。trace 用
`chain == "block_probe"` 记录这些 `silent=True` 的调用：

- 第 6 行对内层段落做预判时，`fence/blockquote/hr/list/html_block/heading` 全部
  `matched=False` → 段落不终止，第 6 行作为**懒续行**并入 map=[5,7]。
- 作为对照，第 5 行的 `blockquote` 探针 `matched=True`（出现 2 次，分别对应外层/
  内层边界判定），第 9 行的 `list` 探针 `matched=True`——这些是真正终止上一个段落
  的信号。
- 第 10 行对 item 段落同样全部 False，于是并入第二个 item，形成
  `content='second *em* item\nwrapped lazy line'`、map=[9,11]。

alt chain 的过滤完全由规则 push 时的 `{"alt": [...]}` 决定（见
`parser_block.py:_rules` 的第三列），`Ruler.__compile__` 会为每个出现过的链名单独
缓存一份函数列表。

### 2.3 inline 阶段：pending 与 delimiter

每个 inline 容器经历：ruler 扫描（`inline` 事件）→ 一个 `inline_tokenized`
里程碑（ruler 结束、ruler2 开始前）→ 三条 ruler2 规则 → `inline_done`。

标题容器（block 索引 1，`'Heading with *em* and &amp;'`）ruler 命中序列：

`text(0→13) emphasis(13→14) text(14→16) emphasis(16→17) text(17→22) entity(22→27)`

- `text` 在终止符 `*` 前停下；两个单 `*` 由 `emphasis.tokenize` 各自 push 成
  **普通 text token**（content 是 `"*"`），同时往 `state.delimiters` 压两条
  `Delimiter(marker=42, token=1, open=True, close=False)` 与
  `(token=3, open=False, close=True)`。里程碑时 delimiter 是
  `[(*,1,-1,T,F), (*,3,-1,F,T)]`（`end=-1` 表示尚未配对）。
- `&amp;` 由 entity 规则直接 push `text_special(content='&', markup='&amp;', info='entity')`，
  **不经过 pending**。

嵌套引用容器（block 索引 9，含懒续行）是配对逻辑最完整的例子，里程碑时 4 条
`*` delimiter 对应 4 个独立 text token（token 索引 1,2,4,5）：

`[(*,1,T,F), (*,2,T,F), (*,4,F,T), (*,5,F,T)]`

随后 ruler2：

1. `balance_pairs`（`link_pairs`）只回填 `end`，不改 token：
   `{1→3, 2→2, 4→-1, 5→-1}`，即 opener token1 的 closer 是 token3，opener token2
   自配 token2（两个相邻 opener 合并成 strong），两条 closer 未被使用。
2. `emphasis.postProcess` 读 `end`，把 token1/2 改写成 `strong_open`、token4/5
   改写成 `strong_close`（相邻同 marker 且 token 相邻 ⇒ strong 而非两个 em），
   清掉被合并 marker 的 content。
3. `fragments_join` 重新计算全部 child 的 `level`，并合并相邻 text；token 数从 9
   收敛为 7，最终子流为：
   `text(0) strong_open(0) text(1) strong_close(0) text(0) softbreak(0) text(0)`。

注意三点：

- 懒续行的 `\n` 在这里变成 `softbreak`（`newline` 规则），源码换行符本身不保留；
  反引号容器中 entity 命中后里程碑子流是
  `['text','code_inline','text','text_special','text']`，要等 core 的 text_join
  才合并成最终的 `['text','code_inline','text']`（末段 `' & line'`）。
- reference link（block 索引 16）由 inline `link` 规则在 ruler 阶段完成：
  `text(0→6) link(6→19) text(19→24)`。它从 `env["references"]` 取 href/title，
  push `link_open(attrs={'href':...})`，然后**把 pos 缩回 label 区间递归调用
  `md.inline.tokenize(state)`** 解析链接文字（trace 中表现为 depth=2 的第二个
  `inline_tokenized`），最后 push `link_close` 并恢复 `pos/posMax`。这是 inline 层
  唯一的“嵌套 parse”，它靠 `state._prev_delimiters` 栈隔离 delimiter 列表。
- inline 子 token 的 `level` 不是 push 时的最终值：strong/em 把 text 改成开合标签
  会扰乱层级，所以 `fragments_join` 按 nesting 统一重算（与 block 的
  `StateBlock.push` 同一套开合约定）。

### 2.4 core 后处理

commonmark 下只剩 `text_join`：遍历每个 inline 容器，把 `text_special` 改成 `text`
并把相邻 text 用 `"".join` 合并。`linkify/replacements/smartquotes` 在 gfm-like
preset 才启用；插件想在“替换之后、转义合并之前”插手，通常就 before/after
`text_join` 挂规则（第 5 节的 token-only 插件即用 after）。

## 3. level、map 的精确定义

### 3.1 map 是**左闭右开**（half-open）的**源行**区间

`token.map = [line_begin, line_end]`，`line_end` 是“最后一行 + 1”：

- 标题占第 0 行 ⇒ `[0,1]`；引用占第 4、5、6 行 ⇒ `[4,7]`；列表占 8、9、10 行 ⇒ `[8,11]`。
- 懒续行使区间变大：内层段落与其 inline 容器都是 `[5,7]`（5 和 6 两行），第二个
  list item 是 `[9,11]`（9 和 10 两行）。
- 区间以**逻辑行**为单位，列偏移不可得；blockquote 递归时 `bMarks` 被临时挪过 `>`，
  退出时恢复，map 记录的依然是**原始 src 的行号**（所以是 4 而不是“去掉 > 后的 0”）。
- `heading_close / paragraph_close / blockquote_close` 等关闭 token 的 `map is None`：
  map 只挂在 open 或自包含 token 上。reference 定义的 `[2,3]` 不挂在任何 token 上，
  只存在于 `env["references"]["EX"]["map"]`。

### 3.2 level 在开合 token 上的变化（block 与 inline 同构）

`StateBlock.push(type, tag, nesting)`（`rules_block/state_block.py:113`）的顺序是：

1. `nesting == -1`（close）：先 `state.level -= 1`，再令 `token.level = state.level`；
2. `nesting == 0`：`token.level = state.level`（不变）；
3. `nesting == 1`（open）：先令 `token.level = state.level`，再 `state.level += 1`。

于是 open 与它的 close `level` 相同，且等于“该容器内部的层级”：本样例
`bullet_list_open=0`、`list_item_open=1`、item 内 `paragraph_open=2`、其 inline=2；
`paragraph_close=2`、`list_item_close=1`、`bullet_list_close=0`。嵌套引用同理（外层
blockquote open=0，内层 open=1，内层 paragraph=2）。

inline 侧 `StateInline.push` 同构，额外做两件事：open 时把当前 delimiter 列表压入
`_prev_delimiters` 栈并换空表（给链接文字用），close 时弹回；并维护
`pendingLevel`。由于 emphasis 是“事后把 text 改成开合标签”，最终层级由
`fragments_join` 统一重算，规则同上。

### 3.3 hidden paragraph（紧列表）

列表规则在列表整体为 tight 时调用 `markTightParagraphs`
（`rules_block/list.py:86`）：只把 `paragraph_open` 与对应的 `paragraph_close`
置 `hidden=True`，**inline 不 hidden**。渲染器对 hidden token 直接返回 `""`
（`renderer.py:128`），所以紧列表项不产生 `<p>`，但文字照常渲染。本样例两个 item
的段落 open/close 都是 hidden（trace 里程碑 1 中断言了这一点）。

## 4. 哪些 token 的源码范围不能从 map 直接得到

至少三类，限制分别来自不同层：

1. **所有 inline 子 token：`map is None`。** 例如 em_open、softbreak、link_open、
   code_inline。`StateInline` 的游标是**字符偏移**（`pos/posMax`），但这些偏移在
   `tokenize()` 返回后随 StateInline 一起销毁，从不写入 `Token`。这是 **inline
   tokenizer 层有意为之**：inline 内容可能跨多条源行（懒续行、链接文字、反引号
   折行），而 `Token.map` 的语义是块级行对。因此 em_open 的源码位置只能近似为
   “父 inline 容器 map=[9,11] 内的某处”，拿不到精确行列；测试
   `test_inline_tokens_have_no_map_but_inherit_container_range` 固化了这一事实。
2. **softbreak 丢失了换行的精确位置。** 第二个 item 的 inline children 里，换行被
   替换成一个 `softbreak` token（`markup=''`、`map=None`）；把所有 children 的
   `content` 拼起来得不到原始的 `'second *em* item\nwrapped lazy line'`，无法从
   token 流判断折行发生在第几列。信息是在 inline `newline` 规则消费 `pos` 时丢失的。
3. **reference 定义与列表/引用标记列。** reference 定义不产生 token，其行范围只在
   env（`map:[2,3]`），目标 URL/title 也只在 env；reference link 自身的
   `link_open` 不带“定义在哪一行”。同理，`-` 与 `>` 的列、blockquote 临时改写过的
   `bMarks`（marker 后第一列）只活在 StateBlock 的切行表里，map 给的是行而不是列。

换言之：**block 层负责行级 map，inline 层的字符级定位不出 StateInline**。

## 5. 三个最小插件与插入阶段

代码在 `trace_helper/plugins.py`，注册时机统一是 `md.use(plugin)`——它只是
`plugin(md)` 的语法糖，只操作当前实例上的 ruler/renderer。

### 5.1 before 插入：改的是 block 之前的 State

`plugin_insert_before_rule` 在 core ruler 的 `block` 之前插入
`trace_prepend_line`，向 `StateCore.src` 前缀一行并在 env 计数。随后 block 规则
基于新 src 新建 `StateBlock`，所以**变化发生在 block 阶段输入**：插入行自己被解析
成一个段落（`paragraph_open map=[0,1]`，inline content 为标记文本），原文档所有
block map 整体 +1（标题变 `[1,2]`、引用变 `[5,8]`）。env 里留下
`insert_count=1`。这说明在 `block` 之前改 src 等价于改输入，且会级联影响全部行号。

### 5.2 at 替换：只换函数，保留名字/位置，重置 alt

`plugin_replace_rule` 用 `md.inline.ruler.at("emphasis", disabled)` 把 emphasis
tokenize 换成恒 False。`Ruler.at`（`ruler.py:96`）按名字定位并替换 `fn`，
**同时把该规则的 `alt` 重置为 `options.get("alt", [])`**——不显式传 options 就清空。
效果：`*`/`_` 不再生成 delimiter，全部落到 text 兜底，标题里的 `*em*` 以字面文本
保留，em_open/strong_open 消失（有专门测试）。注意被 `enableOnly` 关掉的规则仍在
`__rules__` 里，仍可被 `at` 替换，只是不会进缓存链。

### 5.3 只改 token：after text_join，不碰 state/source

`plugin_token_only` 在 `text_join` 之后挂规则，遍历最终 token 流，给 text/
code_inline 的 `meta` 打标。它读不到 `StateBlock`/`StateInline`（那时已销毁），
改不动 delimiter 配对（ruler2 已结束）也改不动 map（block 已结束），证明“只修改
token”的作用域是**最终流**，与解析状态隔离。

### 5.4 before / after / at / enableOnly 对缓存与 alt chain 的影响

`Ruler` 用 `__rules__`（有序 Rule 列表）+ `__cache__`（链名 → 函数列表）。
`getRules(chain)` 在缓存为空时调用 `__compile__`：收集所有 enabled 规则涉及的
alt 名形成链名集合，再为每条链过滤——默认链 `""` 含全部 enabled 规则，具名链只含
`alt` 中包含该名的规则。

- `before/after/push`：在列表指定位置插入/追加一条 `enabled=True` 的新 Rule；
  一律 `__cache__ = None`，下次 `getRules` 重编译。`before("block", ...)` 出现在
  block 前；具名 alt chain 中是否出现取决于传入的 `options["alt"]`。
- `at(name, fn, options=None)`：原地换 `fn` 且 **alt 被重置为 `[]`**（不传 options
  时）——这是最容易踩的坑：原本属于 `"paragraph"` 等终止链的规则被 `at` 后会从
  那些 alt 链消失，进而改变段落终止判定；随后缓存失效。
- `enable/enableOnly/disable`：只翻转 `enabled`（enableOnly 先全关再开指定集合），
  不动顺序与函数，随后缓存失效。`MarkdownIt.enable/disable` 会跨 core/block/inline/
  inline2 四把 ruler 查找名字；preset 的 `configure` 则对每把 ruler 调
  `enableOnly(rules)`。

实证（可用一小段脚本复现）：push `a(alt=["paragraph"])` 与 `b` 后
`getRules("") == [a,b]`、`getRules("paragraph") == [a]`；任一变更后
`ruler.__cache__ is None`，再次 `getRules` 后重建。

### 5.5 实例隔离与注册时机

每把 ruler 与 `renderer.rules` 都是实例字段：在 md1 上
`md1.core.ruler.before(...)` 后，md1 的 `__rules__` 多一条，md2 不受影响
（`md1.core.ruler is not md2.core.ruler`，renderer 规则字典也不同）。预置字典
`_PRESETS` 是模块级常量，但 `configure` 只是读它来 `enableOnly`，不被插件改写。
因此“污染另一实例”只会在有人把**同一个 plugin 函数设计成去改全局变量/类属性**时
发生；库本身的注册路径无共享可变状态。测试
`test_plugins_do_not_pollute_another_instance` 固化这一点。

## 6. 规则抛错与嵌套 parse：env / state / 缓存是否残留

- **规则抛错**：`ParserCore.process` / `ParserBlock.tokenize` /
  `ParserInline.tokenize` 都是普通循环，没有 try/except。异常直接穿透 `parse()`；
  本次的 `StateCore/StateBlock/StateInline` 是 `parse()` 内局部对象，随栈展开不可达，
  不会挂回 `md`。`env` 是调用方传入的 dict（`parse` 默认新建 `{}`），**如果调用方
  自己持有引用，异常前已写入的键会保留**；不传 env 时则随临时 dict 一起回收。
  ruler 缓存只在**增删改规则**时失效，运行某条规则既不编辑 `__rules__` 也不编辑
  `__cache__`，所以抛错后缓存依旧有效、parser 可继续使用。测试
  `test_rule_exception_leaves_no_partial_global_state` 用“一次性”规则验证：抛错后
  再解析新文本正常，且新 env 为空。
- **嵌套 parse**：
  - inline 层的链接解析在**同一个 StateInline** 上缩回 `pos/posMax` 递归
    `tokenize`，靠 `_prev_delimiters` 栈与 `linkLevel` 隔离；恢复 pos 后外层继续，
    `state.level` 配平（测试 `test_nested_parse_inside_rule_restores_inline_state`）。
  - 若插件在 core/block 规则里**重新调用 `md.parse`**，那是全新的 StateCore/Block/
    Inline 与独立 env；唯一共享的是 `md` 本身和调用方传入的 env 引用。用 env 标志位
    防递归即可，内部解析不会改外层的 tokens/src（测试
    `test_nested_md_parse_uses_fresh_state_and_env`）。

## 7. renderer rule 的边界：消费 token，不重新解析

`RendererHTML.render(tokens, options, env)` 顺序扫描**已定稿**的 block 流：
遇到 `inline` 就递归 `renderInline(token.children)`；命中 `self.rules[type]` 就调
自定义渲染函数 `(tokens, idx, options, env) -> str`，否则走 `renderToken` 的默认
标签拼接。边界很明确：

- 渲染函数的输入是**token 索引与整个流**，没有 src、没有 State、没有 ruler；它可以
  读取/顺手改写 `tokens[idx].attrs/meta`（测试里给 em_open 加
  `data-traced="yes"`，输出 `<em data-traced="yes">em</em>`），但不能让某个语法
  “重新解析”，也不能新增/删除 token 影响配对——delimiter、pending、map 都已不存在。
- `add_render_rule(name, fn, fmt)` 的 `name` 必须等于**实际会出现的 token type**；
  注册一个永不产生的类型（测试里的 `"does_not_exist"`）会静默地永远不被调用。
- 覆盖发生在 renderer 实例上（绑定到该 renderer），不经过 ruler，因此与解析规则链、
  缓存完全无关；`fmt` 不匹配 `renderer.__output__` 时也不会注册。

## 8. trace helper 的用法与稳定性保证

```python
from markdown_it import MarkdownIt
from trace_helper import Tracer

md = MarkdownIt("commonmark")
tracer = Tracer(md)          # 包裹四把 ruler 的规则与两个 inline 方法
tokens = md.parse(src)       # 或 md.render(src)
tracer.events                # 有序事件列表（含 seq）
tracer.core_state("block")   # 里程碑 1：block 后的块流 + env.references
tracer.filter("inline2")     # 只看配对后处理
tracer.dump_jsonl("trace.jsonl")
tracer.detach()              # 完全还原；md 与未追踪实例行为一致
```

事件类型（`chain`）：`core`（每规则后快照，含 block_tokens、env，normalize 另带
normalized_src）、`block`（非 silent 命中，含消费行区间、level 前后、appended token
索引）、`block_probe`（silent 终止探针，用于解释懒续行）、`inline`（命中的扫描规则，
含 pos 前后、pending 长度、所属 block 索引、嵌套 depth）、`inline_tokenized`
（ruler 结束时的 pending/delimiters/children 里程碑）、`inline2`（balance_pairs/
emphasis/fragments_join 各步的 delimiter end 与 children）、`inline_start/inline_done`
（每个 inline 容器进入与最终 children，含换行字符偏移）。

稳定性与无副作用：

- 输出 JSON Lines，`json.dumps(..., sort_keys=True, ensure_ascii=False)`，字段与
  顺序固定；token 用 `index`、源码用 0 基行/偏移引用，**不含对象地址/repr**
  （测试 `test_json_is_stable_and_address_free` 跨两次追踪逐字节比对）。
- 追踪器只**包裹**规则（记录后原样转发参数与返回值），不替换解析行为；
  `detach()` 还原所有 `Rule.fn`、把四把 ruler 的 `__cache__` 置空并恢复
  `inline.parse/tokenize`。
- **关闭 trace（不构造 Tracer，或 detach 后）没有任何额外全局状态**：模块级只有
  常量与类/函数定义，事件缓存、`_child_ctx` 等都在 Tracer 实例上。
  `test_detach_restores_parser_and_no_global_state` 解析同一文本并与基线逐 token
  比较，另验证未触碰的独立实例结果一致。

命令行：

```bash
.venv/bin/python -m trace_helper                      # 追踪内置 sample.md
.venv/bin/python -m trace_helper some.md -o out.jsonl
.venv/bin/python -m trace_helper --chain core         # 只看 core 事件
```

## 9. 测试如何“精确核对阶段与两个关键中间状态”

`tests/test_trace_helper.py`（15 个用例）只钉住小而关键的投影，不固化整份 token
dump：

- 阶段：`test_core_phase_order` 断言 core 仅 4 条且顺序为
  `normalize/block/inline/text_join`，事件 seq 全局有序。
- 中间状态 1（block 刚结束）：`test_milestone_one_block_tokens_and_reference_env`
  精确核对 env.references（含 `map:[2,3]`）、标题/嵌套引用/紧列表段落 hidden 等
  少量索引与半开 map。
- 中间状态 2（配对前后）：`test_milestone_two_emphasis_pairing_and_join` 核对
  block 9 的 4 条 `*` delimiter、balance_pairs 后的 `end` 映射 `{1:3,2:2,4:-1,5:-1}`
  以及 fragments_join 后 7 个 `(type,level)` 子 token。
- 其余覆盖：inline 无 map 的限制、实体 text_special→text、JSON 稳定性与无地址、
  detach/无全局状态、三个插件的作用阶段、实例隔离、规则抛错、两类嵌套 parse、
  renderer 覆盖不触发重解析。

## 10. 复现

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[testing]'
.venv/bin/python -m trace_helper -o trace_helper/sample-trace.jsonl
.venv/bin/python -m pytest -q
```
