# Sill-Ensoul

[English](README.md) | 简体中文

**跟随你的 agent 跨工具、跨项目、跨会话的长期记忆。**

给 CLI agent 装上一份不会因为换项目、换工具、重开会话就消失的经验——不动你的工作流，只给你已经在用的 agent 加记忆。

> *ensoul* /ɪnˈsoʊl/ — 动词。赋予某个 CLI agent 跨会话延续的记忆，让它在每次新对话里不只是从零开始的空白助手。一个被 ensoul 过的 agent 叫 **ensouler**。

---

## 它能做什么

- **跨工具**：一份记忆，在 Claude Code / Codex / zcode / Cursor / OpenCode 之间通用。今天用 Claude，明天切 Codex，你的 agent 记忆不丢。
- **跨项目**：记忆存在全局 KB，不绑定任何项目仓库。algo-engineer 在项目 A 踩的坑，项目 B 直接召回。
- **跨会话**：每次新对话，agent 先 `wiki_search` 自己的历史经验，带着记忆开工，而不是从零。
- **agent 记忆隔离**：建多个 ensouler（算法工程师、后端、测试、UI……），各自独立记忆 bundle，互不污染。唤醒谁，就用谁的经验。
- **记忆即文件**：纯 markdown（遵循 [OKF](https://github.com/GoogleCloudPlatform/knowledge-catalog/blob/main/okf/SPEC.md)），可 git、可 diff、用 Obsidian 直接读改。向量库只是索引，md 永远是 source of truth。
- **零外部依赖**：SQLite FTS5 全文检索（CJK 按字分词 + BM25），无需 OpenAI key、无需 Docker、无需云服务。模型供应商无关——推理始终在你的 CLI 里。
- **主动沉淀**：agent 在任务中踩了非平凡的坑、做了可复用的决策，会**直接提炼并写入 wiki，写完告诉你**（concept_id + 一句话要点）——既不靠你自律去记，你也有事后否决权（可让它删/改）。

---

## 快速开始

clone 仓库后，在你的 CLI（Claude Code / Codex / zcode / OpenCode 等）里**任选以下一种方式**：

```text
# 方式 A：让 CLI 的 AI 自己装（推荐，全程你只发一句）
说：帮我配置 sill-ensoul，按 <repo>/SETUP.md 来

# 方式 B：更直接——把 SETUP.md 内容粘贴进对话框，回车
```

CLI 的 AI 会按 [SETUP.md](SETUP.md)：装包 → 建知识库 → 建默认 agent `alter-ego` → 注册 MCP server → 装薄壳。装完重启 CLI，说：

```text
唤醒 alter-ego      # 或 wake up alter-ego / 唤醒分身
```

`alter-ego` 是你的数字分身（默认 agent，空记忆）。先用它积累经验，攒够某个领域（算法/后端/…）后，对 CLI 说"帮我建一个叫 algo-engineer 的 agent"分裂出专门 ensouler。

> **推荐形态 = 远程 MCP**（多人 / 多机共享一份记忆）：服务器跑一个 `sill-ensoul-http`，每个 CLI 只是客户端——**不 clone 代码、不装 Python 包、不建本地 KB**，只要一个地址 + 一个 token。上面的 Quick Start 是**本机单机**形态（离线 / 只给自己用，零服务零 token）。
>
> **给朋友 / 同事开账号**：owner 在服务器上 `sill-ensoul-admin user create` 生成接入卡，把卡片和 [deploy/cli-setup/cli-remote.md](deploy/cli-setup/cli-remote.md) 给对方，他自己在 CLI 里粘一句就接完（不需要仓库访问权）。

## 选择部署形态

| # | 你的场景 | 要读的文件（按顺序） | 说明 |
|---|---|---|---|
| 1 | **连现成服务器**（最常见：朋友 / 同事 / 多机自己用） | [deploy/cli-setup/cli-remote.md](deploy/cli-setup/cli-remote.md) | **不需要 clone 代码、不装本地包**；只要有地址 + token。薄壳向对方要 `SHELL.md` 正文 |
| 2 | **自建服务器** | ① [docs/deployment.md](docs/deployment.md) ② [deploy/cli-setup/cli-remote.md](deploy/cli-setup/cli-remote.md) | 先部署服务器（含 `sill-ensoul-admin user create` 开账号），再配客户端 |
| 3 | **本地单机** | [SETUP.md](SETUP.md) | 离线 / 只给自己用；上面 Quick Start 就是这条 |
| 4 | **原本地 → 切远程** | [deploy/cli-setup/cli-remote.md](deploy/cli-setup/cli-remote.md) | 旧注册备份后替换；本机旧 KB 闲置或按 deployment.md 迁移 |
| 升级 | 已装过（本地或远程） | [UPGRADE.md](UPGRADE.md) 或 [deploy/cli-setup/update-machine-id.md](deploy/cli-setup/update-machine-id.md) | 后者专用于补 `X-Machine-Id` 机器头（SIL-9） |
| Multica | 平台 agent 绑定 | [deploy/cli-setup/multica.md](deploy/cli-setup/multica.md) | 只做平台侧，不做 MCP 安装 |

不确定？最简单的问题：**你手上有服务器地址 + token 吗？** 有 → 场景 1（或 4）；没有、想自己一个人用 → 场景 3；想给同事开一份共享记忆 → 场景 2。

<details>
<summary>不想让 AI 装包？手动 3 步</summary>

```bash
pip install -e <repo>          # 或发布后 pip install sill-ensoul
sill-ensoul-init               # 建全局 KB + 默认 agent alter-ego
# 然后让 CLI 的 AI 读 SETUP.md 完成 MCP 注册 + 薄壳放置
```

需要 **Python >= 3.10**。
</details>

<details>
<summary>记忆存在哪？能放云盘同步吗？</summary>

全局 KB，不在任何项目仓库里（私人记忆绝不进 git）：

| 平台 | 默认路径 |
|---|---|
| Windows | `%LOCALAPPDATA%\ensoul\knowledge` |
| macOS | `~/Library/Application Support/ensoul/knowledge` |
| Linux | `$XDG_DATA_HOME/ensoul/knowledge`（默认 `~/.local/share/ensoul/knowledge`） |

设环境变量 `ENSOUL_KB=<路径>` 可放到任意位置（比如 Dropbox / iCloud 目录做多设备同步）。用 Obsidian 打开这个目录，每个 agent 是一个子文件夹，里面的 `.md` 就是记忆。
</details>

<details>
<summary>CLI 维护命令</summary>

安装后，`sill-ensoul-init` 提供几个维护命令：

| 命令 | 作用 |
|---|---|
| `sill-ensoul-init` | 初始化全局 KB + 默认 `alter-ego` agent（幂等）。 |
| `sill-ensoul-init --print-shell` | 打印 CLI 无关的薄壳内容，供手动追加到 CLI 指令文件。 |
| `sill-ensoul-init --sync-shell` | 自动更新已支持 CLI 指令文件里的 sill-ensoul 薄壳段（Claude Code、Zcode、Codex、OpenCode、pi）。 |
| `sill-ensoul-admin user create \| list \| revoke \| reset` | 仅远程部署：创建 / 列出 / 吊销 / 重置租户用户，并生成可直接转发的接入卡（URL + token + 分 CLI 小节）。 |
| `sill-ensoul-init --rebuild-index` | 为每个 agent 从 `.md` 权威源重建 SQLite FTS 索引（已配置 embedding 时一并批量补嵌入）。 |
| `sill-ensoul-init --version` | 打印已安装包版本（升级前检查用）。 |

已支持的 CLI 指令文件会自动检测；只更新存在且已包含 sill-ensoul 定界标记的文件。
</details>

---

## 升级

升级已安装的 sill-ensoul 分两部分、三个命令——**绝不碰你的 KB**（升级只更新包代码 + 重新同步薄壳规则，agent 记忆原封不动）：

```bash
sill-ensoul-init --version                                        # 当前装的版本
pip install -U "git+https://github.com/sillogic/sill-ensoul.git"  # 或：git pull && pip install -e <repo>
sill-ensoul-init --sync-shell                                     # 刷新 CLI 指令文件里的薄壳规则
```

然后重启你的 CLI。完整的机器可读升级意图（安装方式识别、验证、注意事项）在 [UPGRADE.md](UPGRADE.md)——对你的 CLI 说*"帮我升级 sill-ensoul，按 `<repo>`/UPGRADE.md 来"*，剩下的交给它。

---

## 它怎么工作

```
  Claude Code / Codex / zcode / Cursor   ← 推理发生在各 CLI 的模型供应商，不锁死
           |  加载 persona + wiki 切片（薄壳：AGENTS.md / CLAUDE.md）
        sill-ensoul-mcp（MCP server，11 个工具，读写检索）
           |  读写
  knowledge/agents/<id>/   ← 每个 ensouler 一个 OKF bundle（markdown 文件）
  knowledge/agents/<id>/.fts/index.db   ← 本地 SQLite FTS5 索引，由 .md 文件派生
```

**三层分离**（设计决策 D1/D2，详见 [docs/ROADMAP.md](docs/ROADMAP.md)）：

- **引擎层**（`ensoul/`）— CLI 无关，只管数据/工具，不碰推理。`server.py` 是薄 MCP 壳，只透传。
- **薄壳层**（`AGENTS.md` / `CLAUDE.md`）— 每 CLI 一份，定义"何时唤醒/检索/沉淀"，引用共享的 [WORKFLOW.md](WORKFLOW.md)。
- **记忆本体**（`knowledge/agents/<id>/`）— OKF markdown 文件，可 git、可 diff、人可读。

**关于 `.fts/index.db` 文件**：每个 agent bundle 都有一个本地 SQLite FTS5 索引，用于缓存元数据并加速检索。它是**派生数据**——`.md` 文件永远是唯一权威源。你可以随时删除 `.fts/`，它会在需要时自动重建。SQLite 是 Python 标准库的一部分，不需要额外安装，也没有独立数据库进程。

**可选混合检索（P0，默认关闭）**：配置 OpenAI 兼容的 embedding 端点（或本地 Ollama 的 `/v1/embeddings`）后，`wiki_search` 会把 FTS5 BM25 与向量召回用 RRF（k=60）融合。不配 URL/model 时仍是纯 FTS5，行为与之前完全一致（不发网络请求、零额外依赖）。设置 `ENSOUL_EMBEDDING_URL`（服务基址，如 `http://localhost:11434/v1`）和 `ENSOUL_EMBEDDING_MODEL`；可选 `ENSOUL_EMBEDDING_KEY`（Bearer）与 `ENSOUL_EMBEDDING_TIMEOUT`（默认约 5s）。向量缓存在派生的 `.fts/index.db` 里，缺失时惰性重算；`sill-ensoul-init --rebuild-index` 可批量补嵌入。隐私：只有显式配置了 URL 才会把文本发出去。

核心循环：**唤醒**（加载 persona + 知识地图）→ **召回**（检索相关经验）→ **引用**（带 concept_id 引用真实记忆）→ **沉淀**（提炼新经验，直接写入并告知）→ 跨项目/会话留存。

**自动捕获兜底（P2，capture ≠ memory）**：会话摘录可以通过 `wiki_capture` 或 CLI hook（`ensoul capture --agent <id> --source <hook>`）暂存进 `<agent_dir>/_inbox/`。capture **不是** concept——它不进 `wiki_search`、不进 concept 清单、不参与查重。只要有待处理捕获，`agent_index` 就会返回 `inbox_pending: N`；用 `wiki_inbox(agent_id, "list"|"read")` 查看，有价值的用 `wiki_write_concept` 蒸馏，再 `wiki_inbox(agent_id, "consume", id)`（归档到 `_inbox/.consumed/`）或 `"discard"` 丢弃。

---

## 11 个工具

| 工具 | 作用 |
|---|---|
| `list_agents` | 列出所有 ensouler |
| `create_agent` | 新建 ensouler（目录 + persona + index + log 模板） |
| `delete_agent` | 删除 ensouler（不可逆，需确认） |
| `agent_index` | 唤醒/切换 ensouler（persona + 知识地图） |
| `wiki_search` | 检索某 ensouler 的经验（FTS5 + BM25，支持中文；配置 embedding 端点后可选混合向量召回） |
| `wiki_read` | 读某条经验的细节 |
| `wiki_write_concept` | 沉淀新经验（type 必填） |
| `wiki_delete_concept` | 把一条 concept 移到 `.trash/`（可恢复）并从索引移除；保留文件与路径穿越会被拒 |
| `wiki_capture` | 把会话摘录存进 agent 的 `_inbox/` 暂存（capture ≠ memory：不写 concept、不进索引） |
| `wiki_inbox` | 管理捕获 inbox：`list` / `read` / `consume`（已蒸馏，归档）/ `discard`（丢弃） |
| `wiki_append_log` | 记一笔变更 |

> 多 ensouler 协作不需要专门工具：任何 agent 都能用 `wiki_write_concept(agent_id=...)` 操作**其他** agent 的记忆——编排者直接读写（见 [docs/ROADMAP.md](docs/ROADMAP.md) D6）。

---

## 远程部署（HTTP server）

把**同一套 11 个工具**以 Streamable HTTP MCP server 形式跑在任何机器上（VPS / 家用服务器 /
tailnet），让多台机器共享**同一份**记忆。每个请求都被静态 **Bearer token** 门禁拦住
（SIL-7 / D11）——当前单租户，预留「身份 → KB 根」映射口子供未来多租户。

```bash
pip install "sill-ensoul[http]"            # stdio 安装保持零额外依赖
ENSOUL_MCP_TOKEN=$(openssl rand -hex 32)   # 或: python -c "import secrets;print(secrets.token_hex(32))"
ENSOUL_MCP_TOKEN=... sill-ensoul-http      # 默认绑定 0.0.0.0:8930
```

- **Fail-closed**：不设 `ENSOUL_MCP_TOKEN` 服务器**拒绝启动**——无鉴权的远程 server 正是
  这个功能要消灭的东西。
- 可选：`ENSOUL_MCP_HOST` / `ENSOUL_MCP_PORT` 环境变量覆盖（或 `--host` / `--port`）。KB
  根仍是 `ENSOUL_KB` / 平台默认。

把 CLI 的 MCP 配置指过去（streamable-http 客户端每个请求都会带 header）：

```jsonc
{ "type": "streamable-http", "url": "http://<server>:8930/mcp",
  "headers": { "Authorization": "Bearer <token>" } }
```

或走 stdio↔HTTP 桥：
`npx mcp-remote http://<server>:8930/mcp --allow-http --transport http-only --header "Authorization: Bearer <token>"`。
`--allow-http` 必须加（mcp-remote 默认拒绝非 HTTPS 地址）；`--transport http-only` 必须加（默认 `http-first` 会先做 SSE 回退探测，与 FastMCP 的 session 管理冲突，所有调用报 `400 Bad Request: Missing session ID`）。

> **安全提示**：token 是鉴权边界——别提交进仓库；传输层安全交给私有网络（Tailscale /
> VPN / 防火墙）；stdio server（`sill-ensoul-mcp`）保持仅本机、无需 token。

---

## 测试

```bash
pip install -e .
python -m tests.run_tests
```

四个发布测试全绿 = 核心闭环跑通（都自建临时 KB，clone 后直接跑）：

| 测试 | 验什么 |
|---|---|
| `test_search` | FTS5 检索 + persona 排除（11 项回归） |
| `test_mcp_live` | MCP 壳层（11 工具，走真实 stdio） |
| `test_http_live` | HTTP transport + Bearer 鉴权（fail-closed、401 门禁、真实 uvicorn 端到端） |
| `test_cross_project` | 跨项目记忆留存（端到端） |

---

## 状态

- ✅ 核心闭环跑通：唤醒 → 召回 → 引用 → 沉淀 → 跨项目留存
- ✅ 可安装：`pip install` + `sill-ensoul-init` 自举适配各 CLI
- ✅ 跨 CLI 验证：zcode + Claude Code 均适配成功
- ✅ 设计定案：自动沉淀 + 写后告知（非写前确认，也非全自动）；多 agent 协作走编排者模式（D6）
- 详见 [docs/ROADMAP.md](docs/ROADMAP.md)

---

## 深入阅读

- [docs/DESIGN.md](docs/DESIGN.md) — 设计背景：为什么 OKF、为什么 MCP、与 mem0/letta/graphiti 的对比
- [docs/ROADMAP.md](docs/ROADMAP.md) — 进度跟踪 + 设计决策 D1-D11 + 历史踩坑 H1-H12
- [docs/multica.md](docs/multica.md) — 平台集成指南（Multica）：唤醒块模板、降级规则、批量上架模式
- [WORKFLOW.md](WORKFLOW.md) — CLI 无关的工作流权威版（唤醒/召回/沉淀/skill 调度）
- [SETUP.md](SETUP.md) — 给 CLI 的 AI 读的适配意图（机器可读，本地 MCP）
- [deploy/cli-setup/cli-remote.md](deploy/cli-setup/cli-remote.md) — 远程 MCP CLI 安装意图（Claude Code / Codex / zcode / pi / 其他，含已验证版本与踩坑）
- [deploy/cli-setup/multica.md](deploy/cli-setup/multica.md) — Multica 平台 agent 绑定意图（前提：MCP 已配好）
- [UPGRADE.md](UPGRADE.md) — 给 CLI 的 AI 读的升级意图（机器可读）

## 许可证

基于 [MIT 协议](LICENSE) 发布 © 2026 sillogic。
