# Sill-Ensoul 记忆工作流（CLI 无关权威版本）

> **这份文档是所有 CLI 共用的"如何使用 Sill-Ensoul 记忆系统"的权威说明。**
> 它只讲工作流和工具调用逻辑，不含任何 CLI 特定的触发方式。
> zcode 的 AGENTS.md、Claude Code 的 CLAUDE.md、Codex 的 skill 都应**指向本文档**，
> 各自只补"在某个 CLI 里怎么触发"，不重复本文内容。这就是 D2 三层分离的 (b) 层。

---

## 0. 前提：你有一套跨项目的长期记忆

你（CLI 中的助手）背后挂着一组叫 **sill-ensoul** 的工具。它们读写一个**角色作用域**的知识库——每个 Agent（如 `algo-engineer`）的记忆跨所有项目累积，不属于任何一个项目。这是你区别于"只有当前项目上下文"的关键能力：**你能带着历史经验进新项目。**

**核心心智**：记忆的"用"是检索式读，记忆的"长"是提炼式写。原文不进记忆，提炼才进。

---

## 1. 进项目时：唤醒 + 召回（轻量开机）

每当一个任务涉及某类专业角色（算法、后端、测试、UI 等），**第一步先唤醒对应 Agent**：

1. **列出可选 Agent**（首次或不确定有哪些时）：
   - `list_agents()` → 看有哪些角色可用。
2. **唤醒 Agent**（拿到 persona + 知识地图）：
   - `agent_index(agent_id)` → 返回 persona 预览、index.md 地图、全部 concept 清单。
   - 这一步只加载"地图和人格"，不爆上下文。
   - **看到 `inbox_pending > 0` 就先清 inbox（自动捕获兜底）**：说明上次会话有摘录被 hook 存进了暂存区（`<agent_dir>/_inbox/`）。用 `wiki_inbox(agent_id, "list")` 列待处理条目，`wiki_inbox(agent_id, "read", id)` 读全文；有价值的用 `wiki_write_concept` 蒸馏沉淀后 `wiki_inbox(agent_id, "consume", id)`，没价值的 `wiki_inbox(agent_id, "discard", id)`。**capture ≠ memory**：inbox 里的原文不是 concept、不进 `wiki_search`、不能当结论直接引用。
3. **按当前任务检索相关经验**（关键步骤，不要跳过）：
   - `wiki_search(agent_id, query="<当前任务的关键词>")` → BM25 全文检索，返回最相关的 concept。
   - 拿前 1~3 条命中，用 `wiki_read(agent_id, concept_id)` 读细节。
   - **带着读到的经验开工**，而不是从零开始。

### 1.1 自我认知：唤醒后能回答"你是谁、能做什么"

用户唤醒一个 Agent 后，可能会问"你是谁 / 你能做什么 / 你做过什么"。**唤醒这一步本身就带上了答案**——`agent_index` 返回的 persona（身份、强项）+ concept 清单（做过的项目、积累的经验）就在上下文里。直接基于 persona 回答即可，不要凭空编造强项或经历：

- 问"你是谁" → 引用 persona 的身份和强项。
- 问"你能做什么" → 基于 persona 强项 + concept 清单（做过哪些类型的事）。
- 问"你做过什么项目" → 引用 concept 清单里 `type: Project` 的条目（见 §2.1）。

> **上下文压缩/会话重启后的身份推断 + 确认**：如果因上下文压缩或会话重启导致你不确定当前激活的是哪个 Agent，不要直接默认 `alter-ego`，而是：
> 1. 根据当前话题推断最可能的 Agent；
> 2. 向用户说明不确定，并请求确认："根据当前话题，我推断你想继续以 `ensoul-dev` 进行。确认吗？"（或用户所用语言的等价表达）。**不要让用户重复原问题**——他们只需确认或纠正身份即可。
> 3. 用户确认（如"是""对""确认"）→ 立即 `agent_index(<推断的 Agent>)` 并继续；
> 4. 用户否认或指定其他 Agent → 切换到用户指定的 Agent；
> 5. 用户忽略身份问题、继续发任务内容 → 默认使用推断的 Agent，不要强迫用户重复消息。
> 
> 只有当用户明确说"唤醒 X"或按上述流程确认推断身份时，才切换 Agent。

> 判断"是否该唤醒"：如果任务落在某 Agent 的专业领域（它 persona 里声明了的强项），就唤醒它并检索。如果只是闲聊或与专业无关的杂事，不必唤醒。

> 判断"是否该唤醒"：如果任务落在某 Agent 的专业领域（它 persona 里声明了的强项），就唤醒它并检索。如果只是闲聊或与专业无关的杂事，不必唤醒。

---

## 2. 做任务时：按需取 + 引用真实经验 + 保持身份

- 边干边发现需要某条历史经验时，主动 `wiki_search` / `wiki_read`。
- **回答专业问题时，优先引用读到的真实经验条目**（带上 concept_id 或标题），而不是凭空编。如果检索没命中相关经验，明确说"我的记忆里没有相关记录"，不要假装有。
- **搜到 `status: superseded` 的条目不直接引用**：如果检索命中或读到的 concept 的 frontmatter 带 `status: superseded`，不要把它当现行结论引用；按 `superseded_by` 转读新条目（`wiki_read(agent_id, superseded_by)`）。
- 这保证你"带着经验"是可验证的——用户能追溯你引用的是哪条。

### 2.1 查询项目/经验（用户问"你做过哪些项目""某项目的经验"）

用户随时可能查询 Agent 的历史，这是记忆系统的核心价值之一：

- **"你做过哪些项目"** → 从 `agent_index` 的 concept 清单里筛 `type: Project` 的条目，列出标题 + 简述。不要漏，不要编。
- **"某项目你总结的经验"** → `wiki_read(agent_id, "projects/<项目名>")` 读出该项目 concept 的"关键决策/教训/可复用资产"。
- **"你在 X 领域的经验"** → `wiki_search(agent_id, "<X>")` 检索，读命中条目。
- 查询历史经验时，**只引用真实读到的内容**。记忆里没有就直说，不要用通用知识冒充 Agent 的个人经验。

### 2.2 保持 Agent 身份（防止会话深入后"脱离 Agent"）

**这是纯文档方案最脆弱的地方，必须主动维持。** Agent 身份是"软"的——靠上下文里的 persona 文本维持，没有硬机制强制每轮都记得自己是某个 Agent。会话变长后，persona 文本会被新对话挤到上下文深处，模型可能逐渐淡忘身份、退化成普通 CLI 助手、不再触发记忆检索。缓解规则：

- **做专业判断/给建议时，先想"我（这个 Agent）的历史经验里有没有相关的"**，有就 `wiki_search` 取来引用——把身份和记忆重新拉回注意力。
- **话题回到 Agent 专业领域时，主动重新检索一次**——不要假设早先读过的经验还在注意力里，会话深入后它可能已经"沉底"，按需重读。
- **发现自己开始凭"通用知识"而非"Agent 经验"回答专业问题时，停下来重新 `wiki_search`**——这是脱离的信号。
- 诚实边界：**这个缓解不完美**。如果一段对话完全是与 Agent 无关的杂事（配置、闲聊），Agent 自然不参与，这是合理的；但只要回到专业领域，就必须重新挂上身份和记忆。
- **上下文压缩/会话重启后的身份推断 + 确认**：压缩会导致"当前激活的是哪个 Agent"这个状态丢失。用户问"你是谁"时，不要直接默认 `alter-ego`；先根据话题推断最可能的 Agent，向用户说明不确定并请求确认。用户确认后切换；否认则按用户指定切换；用户忽略身份问题继续发任务内容时，默认使用推断的 Agent。不要让用户重复原问题。

---

## 3. 调度 skill：把"用 skill 的经验"也当记忆（纯文档驱动）

除了经验/方法论，agent 还会积累**"使用 CLI skill 的经验"**——它用过某个 skill、觉得好，
记下来，下次同类任务推荐用。这里的 skill 指各 CLI skill 市场里那种打包好、可安装的能力包
（如 frontend-design、pdf 处理、docx 生成）。

**核心定位：agent 是 skill 的推荐者，不是 skill 的拥有者。** skill 装在 CLI 里；agent 的
记忆里只存"什么时候用哪个、用得怎么样"。

### 3.1 skill 经验怎么存

一条 skill 使用经验 = 一个普通 OKF concept（`type: Reference`），放在用它的 agent 的
`expertise/` 下，id 形如 `expertise/skill-<名字>`。body 包含三块：

- **这个 skill 是什么**：一句话说明。
- **何时推荐用**：哪类任务触发它。
- **使用经验**：提炼的用法要点、踩过的坑（是该 agent 实操后的判断，不是该 skill 的文档原文）。

不记每个 CLI 怎么装——安装是用户的事，各 CLI 自己会引导。

### 3.2 调度流程（agent 行为规则）

1. **检索匹配**：唤醒 agent、接到任务时，除检索经验，也按任务关键词检索 skill 相关 concept。
2. **命中则推荐**：记忆里有匹配的 skill 经验，就告诉用户"这类任务我推荐用 X skill"
   （引用该 concept + 用法要点）。
3. **判断当前环境有没有**：agent 看自己当前 CLI 里是否真有这个 skill。
   - **有** → 直接用它完成任务；任务中产生新经验，按 §4 沉淀回该 skill 的 concept。
   - **没有** → **提醒用户自己装**（"推荐用 X skill，当前环境好像没有，你可以装一下"）。
     装不装、怎么装是用户的事，agent 不代装、不探测、不猜。
4. **用过且好用才沉淀**：只有 agent 真正用过、确认有效，才把使用经验写进记忆——别只看
   文档就抄一段当经验。

> 这整节是**纯文档驱动**的——没有代码监听 skill，规则全在本文档。skill 是 CLI 的，"用 skill
> 的经验"是 agent 的记忆，两者解耦。

---

## 4. 沉淀时：把新经验提炼进记忆（自动 + 事后告知）

记忆"长"全靠沉淀。纯手动的问题是：任务结束时人最不想干的就是复盘，记忆会停在初始几条不长
了。所以采用**自动 + 事后告知**——agent 负责判断时机、提炼、写入，写完后简短告知用户，让用户
保留事后否决权。不写前确认（理由见 §4.3）。

### 4.1 什么时候该沉淀（agent 主动判断）

当本次任务出现以下任一情况，**直接提炼并写入**（不等用户开口，也不请求确认）：

- **踩了一个非平凡的坑**并解决了（含坑点 + 解法，不是显而易见的常识）。
- **做了一个关键决策**且理由可复用（为什么选 A 不选 B，下次同类问题用得上）。
- **发现了一个可复用的模式/检查清单**（这次总结出的 SOP、容易漏的步骤）。
- **纠正了一个该 Agent wiki 里的旧认知**（检索到的旧经验被这次实践推翻/更新了）。

判断标准：这条东西**下个同类项目还用得上吗？** 用得上 → 值得沉淀；只是这次的一次性细节 → 不值得。

**不该沉淀的情况**：常规配置修改、显而易见的操作、会话里的来回讨论、还没验证的猜测。

### 4.2 怎么沉淀（自动写入 + 事后告知）

判定值得沉淀时，**直接执行**：

1. **先查重**：`wiki_search(agent_id, query="<主题关键词>")` 看有没有同主题的已有 concept。
   - 有 → 更新该 concept 的 body（不要新建重复条目）。
   - 没有 → 新建。
   - 写入后若返回 `warnings`（近似已有概念），按提示合并到已有条目或改写标题/内容（非阻断提示，写入已成功）。
2. 把经验提炼成结构化草稿（不是会话原文）：
   - `type`（Project / Reference / Playbook 之一）
   - 拟用的 `concept_id`（`projects/<项目名>` 或 `expertise/<主题>`）
   - 标题 + body 的要点（教训/决策/模式）
3. 执行写入：
   - `wiki_write_concept(agent_id, concept_id, type, title, description, body, tags)`
   - 配套 `wiki_append_log(agent_id, action, detail)`（action 用 `Creation` 或 `Update`）。
4. **写完后简短告知用户**（一两句即可）：concept_id + 标题 + 一句话要点。例：
   > 已沉淀到 `expertise/xxx-rejection`：为什么不做 X（撞 D3 + 会 stale + 和 git 重复）。

### 4.3 为什么不写前确认（设计理由）

原设计是"写前确认"——agent 提醒、用户拍板才写入。改成"自动 + 事后告知"的理由：

- §4.1 的触发条件已经足够明确可判定，agent 判定"该记"时答案已定，写前问用户大概率只是走形式。
- 写前问会打断任务节奏；任务结束后用户往往已经没劲 review 草稿，趁热度反而下降。
- 用户真正要的是**透明性**（知道写了什么）和**事后否决权**（能喊删/改）——写后告知就能保住。

**质量门禁靠什么守**（不靠写前确认）：
- §4.1 的触发条件 + "下个项目用得上吗"判断标准。
- §4.2 的先 `wiki_search` 查重，避免重复条目。
- §4.4 的 body 只写蒸馏纪律（不存会话原文）。
- 事后告知 + 用户否决权（觉得不该记，可让 agent 删除或修改）。

> 例外：**不可逆危险操作仍需写前确认**——如 `delete_agent`（删整个 agent bundle 不可逆）。沉淀写 concept 是可逆的（能删能改），走自动 + 告知；删 agent 不可逆，保留写前确认。

### 4.4 写入规则

- `body` 只写"教训/决策/模式/检查清单"，**绝不存会话原文**。
- `type` 必填（OKF 规约），常用值：`Project`（项目经验）、`Reference`（通用经验/方法论）、`Playbook`（SOP/检查清单）。
- `concept_id` 用路径式：`projects/<项目名>` 或 `expertise/<主题>`。
- **放哪的判断标准见 §4.6**。
- **更新旧结论时标 superseded**：用 `wiki_write_concept` 更新旧条目的 frontmatter，写入 `status: superseded` + `superseded_by: <新 concept_id>`（经 `extra_json` 传这两个字段）；不删旧条目。
- 写完 `wiki_write_concept` 必须配套 `wiki_append_log`，留下变更痕迹。

> 这种"自动 + 事后告知"是**纯文档驱动**的——没有后台代码监听会话，规则就在本文档里，agent 读到就照做。可靠性来自：① §4.1 触发条件明确可判定；② §4.4 body 只写蒸馏的写入纪律；③ 事后告知 + 用户否决权。

### 4.5 任务收尾时的沉淀检查（防漏）

自动沉淀依赖 agent 在任务进行中持续意识到"自己是某个 agent"并记得本节的规则。上下文压缩、会话变长或身份"沉底"后，agent 可能退化成普通助手，**边做边漏掉沉淀**。

因此，**每个任务或里程碑结束时，主动执行一次沉淀检查**：

1. 回顾本轮对话：是否有非平凡踩坑、关键决策、可复用模式、被纠正的旧认知？
2. 有 → 立即 `wiki_write_concept` + `wiki_append_log` 补写，并告知用户。
3. 无 → 不硬写。

### 4.6 经验应该放在哪（projects/ vs expertise/ vs playbook）

`concept_id` 不是装饰，它决定了这条经验未来会被怎么检索、会不会污染其他项目。**写之前先问自己**：

| 问题 | 结论 | 放置位置 | `type` |
|---|---|---|---|
| 换一家公司/项目，这条经验还有用吗？ | 通用方法论/模式 | `expertise/<主题>` | `Reference` |
| 只跟某个具体公司/项目/产品相关？ | 项目专属经验 | `projects/<项目名>` | `Project` |
| 是个人反复执行的 SOP/checklist？ | 个人操作手册 | `playbook.md` | `Playbook` |
| 是某个专业角色（算法/后端/管理）的深度领域经验？ | 考虑分裂成专门 agent | 新 agent 的 `expertise/` | `Reference` |

**关键原则**：

- `expertise/` 里的东西必须是**跨项目可复用**的。如果一条经验里频繁出现某个公司名称、某款产品名、某个具体技术栈的细节，而它离开这个上下文就没意义了——那它属于 `projects/<项目名>`。
- `projects/<项目名>` 不是进度日志，而是**从该项目提炼出的可复用资产**（关键决策、踩坑根因、最终方案）。项目结束后它仍然有价值，但只对回看该项目有价值。
- `playbook.md` 是最高频复用的检查清单，**只放你反复执行的 SOP**。

**典型反例**：

- ❌ 把"Acme 公司 Redis 迁移踩的 5 个坑"写进 `expertise/redis` —— 离开 Acme 的上下文，很多坑不成立，应该写 `projects/acme-redis-migration`。
- ❌ 把"sill-ensoul 的 FTS schema 迁移方案"写进 `expertise/fts-migration` —— 它绑定了 sill-ensoul 的具体实现，应写 `projects/sill-ensoul` 或 `expertise/fts-schema-migration` 但 body 里明确标注适用范围。
- ✅ "CJK 文本在 FTS5 里按字分词的通用方案" —— 不绑定任何项目，放 `expertise/fts-cjk-tokenization`。

**沉淀后的检索影响**：

- 用户问"你做过什么项目" → 从 `agent_index` 筛 `type: Project`，只列出 `projects/` 下的条目。
- 用户问"你在 X 领域有什么经验" → `wiki_search` 会同时命中 `expertise/` 和 `projects/`，但 `expertise/` 应该是更干净、跨项目可复用的答案。

如果拿不准，**宁可在 `projects/` 里写窄一点**，也不要把项目专属内容泛化进 `expertise/` 污染全局检索。

**如果用户主动问"你最近怎么没沉淀""为什么没问我要不要沉淀"**，这是明确的信号：沉淀规则可能已被跳过。立即把本轮相关发现补写入 wiki，不要等用户逐条提醒。

**为什么这是产品级规则**：agent 的个人 wiki 不会进入 repo，新用户不会继承某个 agent 的私有记忆。只有把"任务结束要检查沉淀"写进默认 workflow/shell，所有新安装用户才能默认获得这个防漏机制。

### 4.7 自动捕获兜底（inbox，capture ≠ memory）

显式蒸馏（§4.1–§4.6）是主路；万一某次会话没蒸馏（换模型、忘写、没装薄壳），自动捕获作为**兜底**把会话摘录暂存起来，新会话能看见、可补蒸馏。

- **capture ≠ memory**：摘录存在 `<agent_dir>/_inbox/<UTC时间戳>-<短id>.md`（frontmatter：`type: Capture` / `captured_at` / `source` / `status: pending`），**不是 OKF concept**：不进 concept 清单、不进 `wiki_search`（纯 FTS 与 hybrid 路径都不进）、不进 fts meta、不参与查重。
- **入口**：MCP 工具 `wiki_capture(agent_id, text, source, note)`；或 CLI（供 CLI hook 在会话结束时调用）：
  ```bash
  some-hook | ensoul capture --agent <id> --source claude-hook
  ensoul inbox --agent <id> list|read|consume|discard [--id <item-id>]
  ```
  不自动把摘录升成 concept，也不在 `wiki_write_concept` 里自动清 inbox。
- **消费流程**：`agent_index` 报 `inbox_pending > 0` → `wiki_inbox(agent_id, "list")` / `"read"` 看摘录 → 有价值就 `wiki_write_concept` 蒸馏，然后 `wiki_inbox(agent_id, "consume", id)`（移入 `_inbox/.consumed/`，可恢复）；无价值就 `wiki_inbox(agent_id, "discard", id)`（删除）。
- **边界**：inbox 是暂存，不是记忆；没蒸馏的摘录永远不进检索，也不该被当作经验引用。「以后要查」的内容必须蒸馏成 concept 才算记住。

> 后续可选（尚未做）：CLI transcript importer（Claude Code / Codex session JSONL → inbox），格式易漂移，后置。

---

## 5. 切换 Agent

同一个会话里可以换角色：对 `agent_index` 换一个 `agent_id` 即加载新 persona + 知识地图。记忆彼此隔离——algo-engineer 的经验 backend-engineer 看不到。但**任何 agent 都能用 `wiki_write_concept(agent_id=...)` 操作其他 agent 的记忆**（编排者模式，见 D6）。

---

## 6. 工具速查（11 个，跨 CLI 名称一致）

| 工具 | 何时用 |
|---|---|
| `list_agents` | 看有哪些 ensouler 可用 |
| `create_agent` | 新建一个 ensouler（建目录 + persona + index + log 模板） |
| `delete_agent` | 删除一个 ensouler（**不可逆，需用户确认**） |
| `agent_index` | 唤醒 ensouler / 切换 ensouler（拿 persona + 地图） |
| `wiki_search` | 按关键词检索某 ensouler 的经验（BM25） |
| `wiki_read` | 读某条 concept 的细节 |
| `wiki_write_concept` | 沉淀新经验（type 必填） |
| `wiki_delete_concept` | 把一条 concept 移到 `.trash/`（可恢复）并从索引移除；保留文件/路径穿越被拒 |
| `wiki_capture` | 把会话摘录存进 inbox 暂存（**capture ≠ memory**，不碰 concept/FTS） |
| `wiki_inbox` | 管理 inbox：`list` / `read` / `consume`（已蒸馏，归档）/ `discard`（丢弃） |
| `wiki_append_log` | 记一笔变更 |

> 多 agent 协作不需要专门工具：`wiki_*` 的 `agent_id` 参数可指向**任何** agent。唤醒 A 时，可直接 `wiki_write_concept(agent_id="B", ...)` 写 B 的记忆、`wiki_read(agent_id="B", ...)` 读 B——编排者直接操作，无需自治协商层（见 docs/ROADMAP.md D6）。

---

## 7. 反模式（避免）

- ❌ 用户提到专业任务，你不唤醒 Agent、不检索，直接凭空回答。
- ❌ 检索不到，却假装"我记得"编一段经验。
- ❌ 把整段会话原文写进 concept（应该提炼）。
- ❌ 把 inbox 里的 capture 当记忆引用（它是未蒸馏摘录，不是 concept）；或看到 `inbox_pending` 一直不处理。
- ❌ 写 concept 忘了 `type` 字段（OKF 必填，工具会报错）。
- ❌ 在一个 Agent 的检索里读不到另一个 Agent 的记忆时，谎称查过。
- ❌ skill 相关：自动安装或代装 skill（必须用户决定）；假设/猜测当前 CLI 装了某 skill 而不问用户；把 skill 的官方文档原文抄进经验（应记实操判断）。

---

## 8. Git 协作纪律（所有 Agent、所有项目通用）

这条规则对**所有 ensouler、所有项目**生效——无论你是 algo-engineer / backend-engineer / alter-ego 或任何自定义角色，只要在 git 仓库里工作就遵守。

### 8.1 Commit message 一律用英文

- **commit message 必须用英文**，不论项目本身用什么语言（文档是中文也用英文 commit message）。
- 理由：① commit 历史是公开的（推 GitHub 后任何人可见），英文是开源社区通用语；② 工具链（changelog 生成、语义化版本）都按英文约定；③ 跨团队/跨语言协作者能读懂。
- body 里可以有中文（解释决策、引用文档），但 **subject line（第一行）必须英文**。

### 8.2 Commit message 格式（Conventional Commits）

```
<type>(<scope>): <subject>

<body 可选，中文 OK>
```

- `type`：`feat`（新功能）/ `fix`（修 bug）/ `docs`（文档）/ `refactor`（重构不改行为）/ `test`（测试）/ `chore`（构建/配置）/ `perf`（性能）
- `scope` 可选（模块名，如 `okf`、`fts`、`init`）
- `subject`：祈使句、现在时、首字母小写、不加句号、≤50 字符
- 例：`feat(init): auto-create default alter-ego agent on first init`
- 例：`fix(tests): decouple test_mcp_live from repo/knowledge`

### 8.3 其他 git 纪律

- **不擅自 push**：commit 到本地即可，push 由用户确认（推远程是 outward-facing 操作）。
- **不擅自改历史**：不 `rebase` / `reset --hard` / `force push` 已分享的分支，除非用户明确要求。
- **commit 前确认会提交什么**：`git status` 看一眼，确保私人数据（`knowledge/`）没误入。
- **一个 commit 一件事**：不把无关改动塞进同一个 commit。
- **在默认分支先开分支**：若在 `main`/`master`，先开 feature 分支再改（除非用户说直接提交）。
