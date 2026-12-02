# AI Factory OS — T2-B-02 多源插件市场接入调查与实施设计

> 日期：2026-11-22 · 版本 v1.4.0
> 性质：**调查 / 核实 / 设计**。未写代码、未安装、未改生产。
> 核心原则：**Reuse First**。所有 API 结论均有本轮实测或官方文档依据。

---

## 1. 保护状态

| 项 | 值 |
|---|---|
| 仓库 | `/home/shenl/projects/AI_factory_OS/ai-software-factory` |
| Git HEAD | `1b436056e66709e79b815dfd77812e418f4674f8` |
| 分支 | `main` |
| modified / untracked | 266 / 49 |
| stash | 0 |
| 生产 `models.json` SHA | `bb99897d…` **未变** |
| 生产 `providers.json` SHA | `0208c5fe…` **未变** |
| 生产 `.env` SHA | `122e1bb6…` **未变** |
| 生产 `ops/` | **不存在** |

**未执行**：git reset / clean / stash / checkout / restore / commit / push；未安装任何插件到生产；未执行 `skillhub install`。
所有探测在 `/tmp` 完成并已清理。

---

## 2. 三个生态真实能力与接口

### 2.1 SkillHub（腾讯，skillhub.cn）

| 项 | 事实 |
|---|---|
| 官方仓库 | `github.com/Tencent/skillhub` |
| 仓库许可证 | **MIT**（GitHub API 实测 `"license": {"spdx_id": "MIT"}`） |
| 仓库内容 | Open API 文档 + **DeepSeek Harness 插件**（`dsh-plugin/`）+ 官方 Skills |
| 规模 | 平台 **234,053** 个 Skill（API `total` 字段实测） |
| Base URL | `https://api.skillhub.cn` |

**官方公布的接口总览（`docs/api/README.md`）**

| 能力 | 方法 | 路径 | 本轮实测 |
|---|---|---|---|
| Skill 列表（分页筛选） | GET | `/api/skills` | ✅ 200，返回 `{code,data:{total,skills}}` |
| Top 排行榜 | GET | `/api/skills/top` | 未测 |
| Skill 详情 | GET | `/api/v1/skills/{slug}` | ✅ 200，含 `securityReports` |
| 批量详情 | POST | `/api/v1/skills/batch` | 未测 |
| 下载 | GET | `/api/v1/download` | ✅ 对 HEAD 返回 **405**（需 GET 且 302 跳转） |
| 文件列表 | GET | `/api/v1/skills/{slug}/files` | 未测 |
| 单文件内容 | GET | `/api/v1/skills/{slug}/file` | 未测 |
| 版本列表 | GET | `/api/v1/skills/{slug}/versions` | ✅ 200 |
| 版本差异 | GET | `/api/v1/skills/{slug}/diff` | 未测 |
| 质量结果（TRACE） | GET | `/api/v1/skills/{slug}/evaluation` | 未测 |
| 一级分类 | GET | `/api/v1/categories` | ✅ 200，**13 个**分类 |
| **内容签名** | GET | `/api/v1/open/skills/{slug}/versions/{ver}/signature` | ✅ 200 |
| **平台公钥** | GET | `/api/v1/open/platform/keys` | ✅ 200，Ed25519 |
| DSH 插件目录 | GET | `/api/v1/plugins` | 未测 |
| 插件安装计划 | GET | `/api/v1/plugins/{owner}/{name}/install-plan` | 未测 |

**真实响应结构（实测抓取，非文档抄写）**

`GET /api/skills?sortBy=score&pageSize=2`：
```json
{"code":0,"data":{"total":234053,"skills":[{
  "slug":"dev-god","name":"编程大神.Skill","category":"dev-programming",
  "namespace":{"canonicalName":"@ake/dev-god","handle":"ake","publicSlug":"dev-god"},
  "publisher":{"name":"阿客实验室","verified":true,"certifiedName":"阿客（北京）科技有限公司","orgId":"org-m3rw44qx"},
  "version":"1.2.4","score":100000,"downloads":12191275,"installs":0,"stars":142,
  "labels":{"requires_api_key":"false"},
  "subCategories":[{"key":"dev-code-gen","name":"代码生成"}],
  "source":"enterprise","updated_at":1795333971992
}]},"message":"success"}
```

`GET /api/v1/open/skills/{slug}/versions/{ver}/signature`：
```json
{"content_hash":"7e1ba391...","hash_version":1,"key_id":"skillhub-platform-v1",
 "payload":"{\"content_hash\":\"...\",\"file_count\":2,\"issued_at\":...,
            \"issuer\":\"skillhub.cn\",\"package_md5\":\"...\",\"publisher_id\":86046,...}",
 "signature":"...","signed":true}
```

`GET /api/v1/open/platform/keys`：
```json
{"keys":[{"key_id":"skillhub-platform-v1","algorithm":"Ed25519",
          "public_key_raw_b64":"Wrh8O72FAuN+qwuYh6l7+c1yKPAHjdUNNij+nb9c9Ok=",
          "status":"active","issuer":"skillhub.cn"}]}
```

**鉴权与限流（官方文档明确）**

| 项 | 说明 |
|---|---|
| 当前鉴权 | **公开接口无需鉴权**；`X-API-Key` 现在只用于识别来源，**后续会要求必填** |
| `X-Client-User-Id` | 脱敏用户标识，用于统计独立用户 |
| 限流 | 服务端按共享资源负载保护；**对 429/5xx/超时做指数退避** |
| 时间戳 | Unix **毫秒**（13 位） |
| 版本号 | semver |
| 302 跳转 | 下载与单文件接口 302 到对象存储，**需 `curl -L`** |
| 错误体 | `{"error": "..."}`，状态码 400/404/413/429/500/503 |

**内容指纹算法（官方给出完整可复现步骤）**
```
1. 遍历 zip，跳过目录及 _meta.json、__MACOSX、.DS_Store、._*、Thumbs.db
2. 每个文件算 SHA-256（64 位小写 hex）
3. 相对路径按字典序升序（统一 /，区分大小写）
4. 逐行拼「路径:sha256」+ \n
5. 对拼接串再算 SHA-256 = content_hash
```
Ed25519 验签：对 **原始 payload 字符串**验签，**不要重新序列化 JSON**。

**平台原生安全能力**：每个版本带 `securityReports`（实测字段：`keen.status = "benign"`、`statusText`、`reportUrl` 指向 tix.qq.com）。
官方称覆盖 Prompt 投毒、恶意代码、数据泄露、供应链风险。

### 2.2 OpenClaw / ClawHub

| 项 | 事实（GitHub API 实测） |
|---|---|
| OpenClaw 主仓库 | `openclaw/openclaw`，**MIT**，395,008★，pushed 2026-11-22（今日） |
| ClawHub 仓库 | `openclaw/clawhub`，**MIT**，9,557★，pushed 2026-11-21 |
| ClawHub 定位 | "Skill + Plugin Registry for OpenClaw" |

**必须区分的四层**

| 层 | 是什么 | 能否独立用 |
|---|---|---|
| **OpenClaw Agent Runtime** | 完整 Agent 运行时（Gateway、workspace、plugins） | Factory **不需要**，也不应依赖 |
| **SKILL.md 格式** | Markdown + YAML frontmatter 的**文本约定** | ✅ **可独立复用**（纯格式） |
| **ClawHub 市场** | Convex 后端的公开注册表 + HTTP API | ✅ 只读 API 可用 |
| **OpenClaw 插件机制** | `cordis.patch.yml` + Node 包 | ❌ Factory 不用 |

**Skill 磁盘结构（官方 `docs/skill-format.md`）**
```
<skill>/
  SKILL.md          必填（或 skill.md；legacy skills.md）
  任意支持文件
  .clawhubignore    可选
  .clawhub/origin.json      CLI 写入的安装元数据
<workdir>/.clawhub/lock.json  CLI 写入的安装状态
```

**SKILL.md frontmatter（官方示例）**
```yaml
---
name: my-skill
description: Manage tasks via the Todoist API.
version: 1.0.0
metadata:
  openclaw:
    requires:
      env:
        - TODOIST_API_KEY
      bins:
        - curl
    primaryEnv: TODOIST_API_KEY
---
```
别名：`metadata.clawdbot` / `metadata.clawdis`。
**关键**：`requires.env` / `requires.bins` 是**安全分析依据**（声明与实际行为交叉校验）。

**加载优先级（OpenClaw 官方，7 层）**
```
1 workspace/skills → 2 .agents/skills → 3 ~/.agents/skills
→ 4 <state-dir>/skills → 5 workshop-skills → 6 bundled/custodian → 7 extraDirs
```

**安装命令（OpenClaw 生态）**
```
openclaw skills install @owner/<slug>
openclaw skills install git:owner/repo@ref
openclaw skills update --all
```

**ClawHub API（本轮实测）**

| 端点 | 结果 |
|---|---|
| `GET https://clawhub.ai/api/v1/skills?limit=3` | ✅ 200，返回 `{items:[...], nextCursor:"..."}` |
| `GET https://clawhub.ai/api/skills` | ❌ 404（旧路径已废） |

真实响应字段：`ownerHandle, slug, displayName, summary, description, categories, topics, tags{latest:版本}, stats{comments,downloads,installs,stars}, createdAt, updatedAt, latestVersion, metadata`

**分页是 cursor 制**（`nextCursor` 是 JSON 字符串），不是 offset。

**ClawHub 产品规则（spec.md 官方）**
- 存储 Convex；**公开读，上传需 OAuth 鉴权**
- 版本 + tags（`latest` + 用户 tag）+ changelog + rollback
- `moderationStatus: active|hidden|removed`
- `badges`: redactionApproved / highlighted / official / deprecated
- 排序：词法/语义相关性 → 60 天滚动安装量 → Bookmarks → 新鲜度
- **不支持付费 Skill**

**能否脱离 OpenClaw Runtime 单独用 Skill？**
✅ **能**。SKILL.md 是纯文本格式，`metadata.openclaw` 是声明性的。
Factory 只需**按格式解析 + 按声明做门禁**，不需要 OpenClaw 运行时。

### 2.3 DeepSeek Harness 插件

| 项 | 事实 |
|---|---|
| 载体 | `Tencent/skillhub` 仓库的 `dsh-plugin/` |
| npm 包 | `@tencent/skillhub` **v0.2.16** |
| 许可证 | MIT（`dsh-plugin/LICENSE`） |
| 仓库整体 license | GitHub API 返回 **NOASSERTION**（因含多部分，需看子目录 LICENSE） |
| Stars | 50（非常小，2026-08-24 创建） |
| 环境要求 | Node ≥22、pnpm 11、DeepSeek Harness Web |

**插件包结构**
```
dsh-plugin/
  package.json        main: lib/host.js, exports: ./client, ./cordis.patch.yml
  cordis.patch.yml    ← 插件补丁清单（极其简单）
  src/host.ts         Cordis 入口：工具注册、systemPrompt、settings
  src/local-api.ts    本机 /skillhub HTTP
  src/install.ts      zip 下载、解压、安装/卸载
  src/unzip.ts        zip 解压
  src/skill-detail.ts 版本历史与 TRACE 评测
  ...
```

**`cordis.patch.yml` 全文（实测抓取）**
```yaml
- insert:
    - id: skillhub
      name: '@tencent/skillhub'
```

**安装方式**
```
dsh plugin --profile web add github:Tencent/skillhub#path:dsh-plugin
dsh plugin --profile web add @tencent/skillhub
```

**关键设计观察**
1. **Profile 机制**：`--profile web` —— 插件装在某个 profile 下，非全局。
2. **Patch 机制**：`cordis.patch.yml` 用 `insert` 声明"往容器里插一个节点"，**不是**直接改宿主代码。
3. **安全边界明确**：官方 README 写「技能包来自第三方，**插件不执行其中的代码**」；
   安装 zip 时**拒绝路径穿越**，且**要求解压结果含 SKILL.md**。
4. **技能目录约定**：`$DSH_HOME/skills` 或项目 `.dsh/skills`。

**可直接复用 / 只可借鉴**

| 项 | 判断 |
|---|---|
| SkillHub Open API 调用方式 | ✅ **直接复用**（HTTP+JSON，无鉴权依赖） |
| 验签算法（Ed25519 + content_hash） | ✅ **直接复用**（官方给了完整步骤） |
| zip 安装拒绝路径穿越 + 必须含 SKILL.md | ✅ **直接复用**（安全规则） |
| `cordis.patch.yml` 插件声明 | ⚠ **仅借鉴**（它是 Cordis 容器专属，Factory 无此容器） |
| `dsh plugin --profile` 机制 | ⚠ **仅借鉴**（profile 概念可映射到 Factory 的 root，但实现不同） |
| 整个 dsh-plugin 代码 | ❌ **不引入**（TypeScript + Cordis 依赖，与 Factory Python 栈无关） |

---

## 3. 原始数据结构对照

| 概念 | SkillHub | ClawHub | DeepSeek Harness | Factory 现状 |
|---|---|---|---|---|
| 标识 | `slug` + `namespace.canonicalName`（`@handle/slug`） | `ownerHandle` + `slug` | npm 包名 | `plugin_id` 字符串 |
| 版本 | semver `1.2.4` | `tags.latest` = 版本号 | npm semver | `version` 字符串 |
| 描述 | `description_zh` / `description` | `summary` / `description` | package.json description | `description` |
| 分类 | `category`（13 个一级）+ `subCategories` | `categories[]` + `topics[]` | 无 | **无** |
| 热度 | `downloads` / `installs` / `stars` / `score` | `stats.{downloads,installs,stars,comments}` | 无 | **无** |
| 安全 | `securityReports.{keen,...}` | `moderationStatus` / `moderationFlags` / `badges` | 拒绝路径穿越 | **无** |
| 签名 | Ed25519 + content_hash | 无（有 moderation） | 无 | **无** |
| 打包 | zip（302 → 对象存储） | 文件 bundle（50MB 上限） | zip | 无 |
| 依赖声明 | `SKILL.md` frontmatter | `metadata.openclaw.requires.{env,bins}` | package.json deps | 无 |

---

## 4. Factory 当前能力对照

### 4.1 已具备（代码存在）

| 文件 | 行数 | 能力 | 生产验证 |
|---|---|---|---|
| `infrastructure/plugins/kernel.py` | 420 | 注册/生命周期/解析/健康/审计 | ✅ T2-A 已验证，52 项专项测试 |
| `plugins/mcp/client.py` | 616 | **完整 MCP 客户端**（JSON-RPC stdio） | ✅ T2-B-01 实测连真实 server |
| `plugins/skills/loader.py` | 147 | `parse_skill_md` + `load_external_skills` | ✅ 真实读 Hermes skills |
| `plugins/skills/skill.py` | 483 | SkillRegistry + 系统技能 | ⚠ 仅单测 |
| `plugins/tools/registry.py` | 172 | Tool 注册表 | ⚠ CLI 可用 |
| `plugins/agents/registry.py` | 263 | Agent 注册表 | ⚠ 仅单测 |
| `plugins/tools/discovery.py` | 210 | 发现外部 AI CLI + MCP server | ✅ 实测发现 codex + hermes |

### 4.2 ★ 关键兼容缺口（本轮实证）

Factory 的 `parse_skill_md` **只支持扁平 `key: value`**：

```python
for line in m.group(1).splitlines():
    if ":" in line:
        k, _, v = line.partition(":")
        meta[k.strip().lower()] = v.strip()
```

**实测结果**（用 OpenClaw 官方格式的 SKILL.md）：

```
--- s1（嵌套 metadata.openclaw.requires.env）---
  name: nested-demo | version: 1.0.0 | category: external
  是否解析出 requires.env: False      ← ★ 关键字段被丢弃
--- s2（扁平 frontmatter）---
  name: flat-demo | version: 1.0.0
```

⇒ **不能宣称"兼容 SKILL.md"**。ClawHub/SkillHub 的 Skill 大量带嵌套
`metadata.openclaw.requires.{env,bins}`，那是安全声明的核心。Factory 现在**读不到**。

这是**新增问题 P-085**。

### 4.3 外部已成熟、Factory 应直接复用

| 能力 | 谁已成熟 | Factory 判断 |
|---|---|---|
| Skill 市场搜索/详情/版本 | SkillHub Open API | **直接复用**，不自建市场 |
| 内容签名与验签 | SkillHub（Ed25519 + 算法公开） | **直接复用算法**，不自创 |
| 安全扫描 | SkillHub `securityReports` / ClawHub moderation | **直接复用结果**，不自建扫描器 |
| Skill 包格式 | SKILL.md（AgentSkills 规范） | **直接复用格式**，不改 |
| MCP 协议 | MCP 官方 server | **直接复用**（T2-B-01 已选 filesystem） |

### 4.4 Factory 必须自己实现的 OS 能力

| 能力 | 为什么必须自己建 |
|---|---|
| 安装后的**统一注册** | 只有 Factory 知道自己的 Plugin Kernel 语义 |
| **Capability Contract** 映射 | Skill 能力 ≠ 模型能力 ≠ MCP 工具能力，需 Factory 裁决 |
| **License 合规检查** | 市场不替你做 GPL 传染判断 |
| **本地完整性复核** | 市场签名可信 ≠ 本地文件没被改 |
| **多源去重与优先级** | 三家市场同一个 Skill 可能是三份不同内容 |
| **审计** | 跨市场动作需统一留痕 |

### 4.5 避免第三套、第四套 Registry

**现状**：已有 **4 套**并行注册表
```
plugins/kernel.py      ops/plugins/plugins.json       ← 治理内核（T2-A 已修）
plugins/tools/registry.py      代码内 dict           ← Tool
plugins/agents/registry.py     代码内 dict           ← Agent
plugins/skills/skill.py        SkillRegistry         ← Skill
```

**新增问题 P-086**。统一市场接入**绝不能再造第 5 套**。

**设计约束**：市场层只产出**规范化包描述**，最终**一律通过 `kernel.register_plugin()` 落地**。
其余 3 套用「投影」而非「复制」接入（T2-B-03 起逐步处理）。

---

## 5. 统一市场接入架构

### 5.1 六层分离（关键：市场 API 不得绕过 Plugin Manager）

```
┌─ A. 市场发现与搜索 ─────────────────────────────┐
│  MarketplaceProvider (协议)                     │
│    ├─ SkillHubProvider   (HTTP /api/skills)     │
│    ├─ ClawHubProvider    (HTTP /api/v1/skills)  │
│    └─ LocalDirProvider   (本地目录)              │
│  → 只读，返回 CatalogEntry，不安装不执行          │
└─────────────────────────────────────────────────┘
                    ↓ CatalogEntry（统一元数据）
┌─ B. 下载与完整性校验 ───────────────────────────┐
│  PackageDownloader → zip 落到 staging/          │
│  IntegrityVerifier → content_hash + Ed25519     │
└─────────────────────────────────────────────────┘
                    ↓ 已验签的 zip
┌─ C. 安全检查 ───────────────────────────────────┐
│  SecurityInspector                              │
│    · 平台报告（SkillHub securityReports）        │
│    · LicenseInspector（SPDX 白/黑名单）          │
│    · 静态检查（路径穿越、可执行脚本、网络出口）    │
└─────────────────────────────────────────────────┘
                    ↓ SecurityVerdict
┌─ D. 安装与依赖 ─────────────────────────────────┐
│  IsolatedInstaller → <root>/plugins/<id>/<ver>/ │
│  DependencyResolver → requires.env / bins / deps │
└─────────────────────────────────────────────────┘
                    ↓ 已解包的插件目录
┌─ E. 注册（唯一入口）────────────────────────────┐
│  ★ PluginRegistrar → kernel.register_plugin()   │
│    不写第二份注册表；manifest 也走同一入口        │
└─────────────────────────────────────────────────┘
                    ↓ plugin_id
┌─ F. 运行时执行 ─────────────────────────────────┐
│  MCP → StdioMCPClient                           │
│  Skill → SkillRuntime（只做提示注入，不执行）      │
│  两者都经 kernel.execute_plugin() 出审计         │
└─────────────────────────────────────────────────┘
```

### 5.2 强制约束

| 约束 | 理由 |
|---|---|
| 市场 Provider **只读** | 不能因为查了一次市场就装东西 |
| 安装必须经 `kernel.register_plugin()` | 避免第 5 套 Registry |
| 执行必须经 `kernel.execute_plugin()` | 统一审计与权限 |
| 签名校验**失败即拒装** | 不提供"忽略"开关 |
| License 不合规**默认拒装** | 需显式 `--allow-license <spdx>` 放行 |
| 所有网络调用走**单一 HTTP 客户端** | 便于限流、退避、UA、审计 |

### 5.3 各层对象职责

| 层 | 输入 | 输出 | 是否写盘 |
|---|---|---|---|
| A Provider | 查询参数 | `CatalogEntry[]` | ❌ |
| B Downloader+Verifier | `CatalogEntry` | `VerifiedPackage(path, sha256)` | ✅ staging |
| C Inspector | `VerifiedPackage` | `SecurityVerdict(ok, reasons[], license)` | ❌ |
| D Installer+Resolver | `VerifiedPackage` | 解包目录 + 依赖需求 | ✅ `<root>/plugins/` |
| E Registrar | 解包目录 + manifest | `plugin_id`（kernel 记录） | ✅ `ops/plugins/` |
| F Runtime | `plugin_id` + input | 执行结果 + 审计 | ✅ 审计 |

---

## 6. 统一对象模型

```
MarketplaceSource       市场来源（skillhub / clawhub / github / local）
    │ 1:N
    ▼
CatalogEntry            市场返回的一条记录（原始字段 + 归一化字段）
    │ 1:N（同一 slug 多版本）
    ▼
PluginPackage           下载到的**包**（zip / dir + sha256 + signature + license）
    │ 1:1 安装
    ▼
PluginInstance          已安装的**实例**（<root>/plugins/<id>/<version>/）
    │ 1:N 注册
    ▼
PluginRecord            kernel 里的记录（plugin_id, type, status, caps...）
    │
    ├── SkillPackage / SkillInstance   ← type="skill"（SKILL.md，纯提示）
    ├── AgentPlugin                    ← type="agent"
    ├── ToolPlugin                     ← type="tool"
    ├── MCPServer                      ← type="mcp"（有独立进程）
    ├── ServiceProvider                ← type="provider"
    └── RuntimePlugin                  ← type="runtime"（echo/hermes/...）
```

**核心区分（不可混用）**

| 概念 | 本质 | 运行方式 | 是否有进程 |
|---|---|---|---|
| **Skill** | Markdown 指令文本 | 注入提示词 | ❌ |
| **Agent** | 角色 + 提示 + 技能绑定 | 由 Runtime 驱动 | ❌ |
| **Tool** | 函数/命令 | 进程内调用 | ❌ |
| **MCP Server** | 独立 JSON-RPC 服务 | stdio/HTTP 子进程 | ✅ |
| **Runtime** | 执行引擎（hermes/codex） | 子进程 | ✅ |

> **统一治理 ≠ 统一运行格式。** Kernel 统一的是
> 注册、生命周期、权限、审计；**不统一**的是执行方式。

**Capability 三种命名空间（必须分开）**

| 命名空间 | 例子 | 谁声明 |
|---|---|---|
| 模型能力 | `chat` / `code` / `reasoning` | `models.json` |
| MCP 工具能力 | `fs.read` / `fs.list` | MCP server |
| 插件能力 | `llm.complete` / `execute.code` | plugin manifest |

⚠ 现状**没有区分**（P-083 已登记），本轮再次确认。

---

## 7. 安全与治理要求

| # | 要求 | 依据 |
|---|---|---|
| 1 | **签名校验必过**，Ed25519 对原始 payload（不重序列化） | SkillHub 官方流程 |
| 2 | **content_hash 本地重算**，与 payload 比对 | 同上，算法可复现 |
| 3 | **zip 解包拒绝路径穿越** | DSH 插件已实现此规则 |
| 4 | **解包必须含 SKILL.md**（Skill 类） | DSH 插件已实现 |
| 5 | **License 白名单**：MIT / Apache-2.0 / BSD / ISC 默认允许；**GPL/AGPL 默认拒绝** | Serena GPL 教训（T2-B-01） |
| 6 | **平台安全报告作为输入而非结论** | `securityReports.status = "benign"` 是平台判断，需本地复核 |
| 7 | **安装隔离**：`<root>/plugins/<id>/<ver>/`，不污染源码树 | 多版本共存 |
| 8 | **网络单一出口**：所有市场调用走一个 client，统一退避 | SkillHub 明确要求 429/5xx 指数退避 |
| 9 | **市场调用默认只读**，安装需显式动作 | 防止"查询即安装" |
| 10 | **审计**：每次市场查询/下载/安装/执行都留痕 | kernel `_audit` 已可用（T2-A 修复） |

---

## 8. 三条实施路线比较

### 路线 A：先完成 `mcp.filesystem` 真实接入

| 维度 | 评价 |
|---|---|
| 依赖现有代码 | ✅ `StdioMCPClient` 已实测可用 |
| 实现成本 | **低**（manifest + 健康检查 + `mcp test` 真连） |
| 生产价值 | **中**（补文件能力，但不解决生态接入） |
| 风险 | 低（只读模式，无网络无凭据） |
| 验证难度 | **低**（读文件内容可断言） |
| 解决 P-081/P-082 | ✅ 是 |

### 路线 B：先做 SkillHub / ClawHub 只读市场接入

| 维度 | 评价 |
|---|---|
| 依赖现有代码 | ⚠ 几乎零复用（要新建 Provider/HTTP client） |
| 实现成本 | **中**（两家 API 结构不同：offset vs cursor） |
| 生产价值 | **中**（能搜索，但装不了、跑不了） |
| 风险 | 中（网络依赖、限流、数据不稳定） |
| 验证难度 | **高**（结果随线上数据变化，难断言） |
| 解决 | 无现有问题关闭 |

### 路线 C：先建统一市场层再接入一个真实 Skill

| 维度 | 评价 |
|---|---|
| 依赖现有代码 | ⚠ 要先补 P-085（嵌套 YAML）才能真装 |
| 实现成本 | **高**（6 层 × 4 个 Provider = 面太大） |
| 生产价值 | 高（长期方向正确） |
| 风险 | **高**（一次性建太多，无法逐步验证） |
| 验证难度 | 高 |

### ★ 明确推荐：**A → B → C**

**理由（不是"各有利弊"，是判断）**：

1. **A 是唯一能立即闭合的事**：代码已实测可用（T2-B-01 已连上真实 server），
   只差 manifest + 接线。**1 个任务就能拿到第一个"真实外部能力进 Kernel"的证据**。
2. **A 会暴露 Kernel 的真实缺口**：接 MCP 会撞上"`type="mcp"` 的健康检查怎么做"、
   "外部进程生命周期谁来管"——这些答案**B 和 C 都要用**。
3. **B 之前必须先补 P-085**：现在装了 Skill 也读不到 `requires.env`，
   等于**安全声明失效**。先装市场再补解析 = 先开门再装锁。
4. **C 面太大**：6 层 × 多 Provider，一次做必然烂尾。应该等 A、B 各自跑通后，
   把公共部分抽出来才是统一层——**先有 2 个实例再抽象，而不是先抽象再找实例**。

**反过来说**：不选 B 先做，因为 B 的产物（搜索结果列表）**无法验证正确性**
（线上数据天天变），只能验证"没崩"。而 A 的产物（文件内容）**可精确断言**。

---

## 9. 明确实施顺序

```
第 1 步（下周）：mcp.filesystem 真实接入          ← 立即可做
第 2 步：P-085 修 parse_skill_md 支持嵌套 YAML     ← 装任何 Skill 之前必须
第 3 步：SkillHub 只读市场接入（先一家）           ← 复用第 2 步的解析
第 4 步：ClawHub 只读接入（第二家，验证抽象是否成立）
第 5 步：抽统一 Marketplace 层（此时才有资格抽象）
第 6 步：签名验签 + License 检查 + 隔离安装
```

**关键纪律**：**第 4 步之前不要抽象**。一家 Provider 抽出来的一定是错的。

---

## 10. 需要新增的问题编号

| 编号 | 问题 | 严重度 |
|---|---|---|
| **P-081** | `factory mcp test` 是桩，只返回 `connected: False`，从不真连 | 中 |
| **P-082** | `plugins/mcp/client.py`（616 行）零生产调用者、零专项测试 | 中 |
| **P-083** | MCP 工具能力 / 模型能力 / 插件能力共用 "capability" 概念，无命名空间 | 中 |
| **P-084** | `plugins/` 下 6 个目录完全空（connectors/controllers/healers/notifiers/storages/triggers） | 低 |
| **P-085** | **`parse_skill_md` 只支持扁平 frontmatter，丢弃嵌套 `metadata.openclaw.requires.*`** | **高** |
| **P-086** | 已有 **4 套并行注册表**（kernel/tools/agents/skills），市场接入绝不能再加第 5 套 | **高** |
| **P-087** | SkillHub `X-API-Key` 官方称"后续会要求必填"，当前无鉴权但有被收紧风险 | 中 |

（P-081~P-084 沿用 T2-B-01 编号，本轮复核仍成立。）

---

## 11. 台账状态

| 编号 | 状态 |
|---|---|
| P-077 两套命名空间 | **OPEN**（本轮升级为 P-086：4 套注册表） |
| P-076 build_command 缺失 | **OPEN** |
| P-081~P-087 | **OPEN（新登记）** |

---

## 12. 下一步可执行任务与验收标准

### T2-B-02a：`mcp.filesystem` 真实接入 Plugin Kernel

**代码范围**

| 文件 | 改动 |
|---|---|
| `ops/plugins/manifests/mcp.filesystem.json` | 新增 manifest |
| `infrastructure/plugins/kernel.py` | `plugin_health()` 对 `type=="mcp"` 做真实连接检查 |
| `plugins/mcp/client.py` | 加 `health_check()` 薄封装（不重写协议） |
| `apps/cli/main.py` | `factory mcp test` 改真连（关 P-081） |
| `scripts/test_mcp_plugin_integration.py` | 新增专项测试 |

**验收标准**

- [ ] 投放 manifest → `plugin list` 出现 `mcp.filesystem`（**动态发现首次真实验证**）
- [ ] `plugin health mcp.filesystem` → `OK` 且工具数 ≥ 8
- [ ] `factory mcp test <id>` 真连成功（**P-081 关闭**）
- [ ] 读已知文件内容正确
- [ ] `--read-only` 下写工具不可用
- [ ] 审计出现 `MCP_CONNECTED` / `MCP_TOOL_CALLED`
- [ ] 版本 <2.3.0 被拒绝加载（CVE 防护）
- [ ] 全量测试 ≥723 passed 无回归
- [ ] 生产 `~/.factory` SHA 三项未变
- [ ] 不新建第二套 Registry

**不做**：不碰 SkillHub/ClawHub、不改 `parse_skill_md`（那是第 2 步）、不迁移 42 个 plugins 模块。

---

## 13. 结论分级

| 项 | 分级 |
|---|---|
| SkillHub 官方仓库/许可证/API | **VERIFIED**（MIT，14 个端点，本轮实测 7 个） |
| ClawHub 官方仓库/许可证/API | **VERIFIED**（MIT，本轮实测 200） |
| DeepSeek Harness 插件结构 | **VERIFIED**（npm v0.2.16，cordis.patch.yml 全文抓取） |
| 市场 / 包 / 插件 / Skill / 运行时区分 | **VERIFIED** |
| Factory 现有能力对照 | **VERIFIED**（含 T2-A/T2-B-01 继承） |
| **SKILL.md 兼容缺口** | **VERIFIED（实测丢弃 requires.env）** |
| 统一接入架构 | **设计完成，未实施** |
| 对象模型 | **设计完成** |
| 实施顺序 | **明确：A → B → C** |
| 未改生产 / 未覆盖用户修改 | **VERIFIED** |
| P-085 / P-086 | **OPEN（高优先）** |

**本轮未做的**：任何代码、安装、生产变更。按任务要求在此停止。
