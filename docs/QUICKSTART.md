# 快速上手（给第一次运行的人）

> 本仓库是 GreaterWMS + 一层"企业仓库全景台 + AI 操作员"。
> 实测环境：**WSL2 Ubuntu 22.04 / Python 3.10 / Django 4.1.2 / SQLite**。
> 请用 **Python 3.10 或 3.11**；3.12+ 可能因 `requirements.txt` 锁定的 numpy/pandas 无预编译包而装不上。
> 三系统一键脚本（Windows / Linux / macOS / Docker）见 `docs/DEPLOY.md`。

## 1. 起服务（3 条命令）

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python manage.py migrate
python manage.py seed_console       # 建一个带演示数据的租户 console（可重复执行）
python manage.py runserver 0.0.0.0:8000
```

打开控制台：

```
http://127.0.0.1:8000/ai/console/?token=console
```

Windows（PowerShell）激活虚拟环境用 `.venv\Scripts\activate`，其余相同。
若依赖编译失败，建议在 WSL 里跑。

### 想要更像一家真公司的数据？跑「模拟企业仓」

`seed_console` 只是最小演示；想要看**各种业务状态都有**的样子，再跑一条命令：

```bash
python manage.py seed_sim_company
```

打开：`http://127.0.0.1:8000/ai/console/?token=sim_co`

它造的是「华东精密机电有限公司（模拟）」：1 仓 9 库位、5 个岗位员工、12 个 SKU（螺栓/轴承/
电机/三角带/液压油/继电器/电缆…）、3 供应商、3 客户、1 名司机。**所有单据都是走真实接口一步步跑出来的**，
所以计数/账本/派生天然一致（`python manage.py reconcile_inventory --tenant sim_co` 复核为 0 差异）：

| 类型 | 状态覆盖 |
|---|---|
| 入库单 8 张 | 已上架完成 ×5、已到货待分拣 ×1、在途 ×2；另有回收站 2 张（空草稿可恢复 ×1、有明细只能复制 ×1） |
| 出库单 7 张 | 草稿、已下达待分配、拣货中、已拣待发、已发运、已签收关闭、已取消，各 1 张 |
| 其他 | 5 条拣货任务、2 条 AI 操作留痕（移库 + 盘点盘亏）、1 个完全权限 AI 操作员 |

可重复执行：租户已存在会跳过；想再要一份换名字：`python manage.py seed_sim_company --tenant sim_co2`。

## 2. 看什么

| 标签 | 内容 |
|---|---|
| 概览 | 在库总量 / 总持有 / 可用库存 / 未完成单据 / 回收站 / AI 待办；库存分布条；单据状态分布；风险与待办 |
| 单据 | 入库单 / 出库单（含状态中文名、搜索） |
| 库存 | 在库 / 可下单 / 在途 / 已分配 / 拣货中 / 分拣区 / 欠货 |
| 回收站 | 无明细草稿「恢复」；有明细「复制为新草稿」 |
| 日志 | 全量操作留痕（AI 操作 / 被拒 / 启停 / 切换 / 回滚 / 人工修数） |
| 备份 | **只读**：备份目录文件列表 + 切换/回滚留痕（没有备份/恢复按钮） |
| AI 大脑 | 模型接入（填 URL / 密钥 / 模型名，测试连接、保存、清除）、操作员清单（可停用）、审批、对话 |

> 首次打开控制台会先弹出「选择界面语言」层：17 种界面语言（简体中文、繁體中文、English、日本語、
> 한국어、Deutsch、Français、Español、Português (Brasil)、Italiano、Русский、العربية、Türkçe、
> Tiếng Việt、ไทย、Bahasa Indonesia、हिन्दी），按浏览器语言预选，选一次记住后不再弹；
> 之后想换语言，点顶栏的地球图标。阿拉伯语自动切 RTL。
> 只翻译界面与状态名；单据号、品名、备注、AI 对话内容属业务数据，保持原文。

## 3. 对话能做什么

**查询（只读，答不出就说"不猜"）**

```
查库存 G1
查单据 ASN-DEMO-1
回收站
帮助
```

**命令（去做事；免确认，写 `ai_action` 留痕）**

```
到货 ASN-DEMO-1            开始分拣 ASN-DEMO-1
分拣结算 ASN-DEMO-1        上架 ASN-DEMO-1 A-01
分配出库单 DN-xxx          确认拣货 DN-xxx
发运 DN-xxx 李四           签收出库单 DN-xxx
取消出库单 DN-xxx 原因     批量分配出库单
建出库单 DN-xxx C1         加出库明细 DN-xxx G1 3
建商品 G9 垫片 S1          建客户 华东客户        建供应商 江南供应商
建仓库 二号仓              建库位 C-01            建员工 李四 拣货员
移库 G1 A-01 B-01 2        盘点调整 G1 A-01 8 破损未登记
```

前提：本租户有一个启用且完全权限的 AI 操作员（`seed_console` 已建 `rules-v1`）。

## 4. 接大模型（可选；不配也能用）

不配任何变量 → 对话走内置**规则引擎**（离线可用）。配置后由模型理解那句话并选工具，
执行仍然走同一套接口。

### 方式 A：在控制台里填（推荐，保存后立即生效、无需重启）

打开「AI 大脑 → 模型接入（OpenAI 兼容）」，填 **接口地址（Base URL）/ 模型名称 / API Key / 超时**：

1. 点「测试连接」→ 会用最小请求验证 URL、鉴权与模型名（不落盘、不写日志）；
2. 点「保存」→ 写入运行机本地 `runtime/` 目录下的 `llm_config.json`（权限 0600，已在 `.gitignore`，
   **不进仓库、源码包与日志**），立刻生效；
3. 接口永远只回掩码（`sk-…1234`）；页面刷新后密钥框显示"已保存（掩码）；留空表示不修改"；
4. 控制台保存的配置**优先于环境变量**；点「清除」即回落到环境变量或规则模式。

任何 OpenAI 兼容服务都行：DeepSeek、通义、Agnes AI、OpenAI，或本地 Ollama（`http://127.0.0.1:11434/v1`，
免鉴权服务 Key 可留空）。

### 方式 B：环境变量（部署级）

```bash
# 本地（Ollama / vLLM / LM Studio，OpenAI 兼容端点）
export WMS_LOCAL_LLM_BASE_URL=http://127.0.0.1:11434/v1
export WMS_LOCAL_LLM_MODEL=qwen2.5:7b

# 外部（OpenAI / DeepSeek / 通义…）
export WMS_LLM_BASE_URL=https://api.deepseek.com/v1
export WMS_LLM_API_KEY=sk-xxx
export WMS_LLM_MODEL=deepseek-chat

export WMS_LLM_PROVIDER=auto   # auto（控制台配置优先，其次本地优先）/ local / external
```

**已实测（2026-12-15）：Agnes AI（OpenAI 兼容）**

```bash
export WMS_LLM_BASE_URL=https://api.agnes-ai.cn/v1   # 国际站 apihub.agnes-ai.com/v1
export WMS_LLM_API_KEY=sk-...                        # 走环境变量或控制台保存，别写进仓库
export WMS_LLM_MODEL=agnes-3.0-flash                 # 可选 agnes-2.5-flash / agnes-2.5-pro 等
export WMS_LLM_PROVIDER=external
```

实测结果：中文命令「帮我把入库单 ASN-LLM-001 做到货确认 / 开始分拣」→ 模型选工具 →
执行 → 单据状态 1→2→3，写 `ai_action` 审计。**本地模型（Ollama/vLLM）尚未实连**（开发机无服务）。

> 发给模型的内容只有用户那句话与工具参数（最小片段）。
> 注意：任何客户端带 `Authorization: Bearer <key>` 调外部模型，请求里就有 key；
> 控制台页面的 `?token=` 也不要暴露到公网。

## 5. 跑测试

```bash
python manage.py test core.tests.test_console_panorama core.tests.test_console_design \
    core.tests.test_console_structure core.tests.test_console_i18n core.tests.test_console_ai_config \
    core.tests.test_ai_llm core.tests.test_ai_chat_commands \
    core.tests.test_ai_dn_chat core.tests.test_ai_inbound_rest core.tests.test_ai_adjust_chat
```

全量测试（实测 740 条 Django + 106 条领域层，skip 5）见 `scripts/` 里的门禁脚本；领域层与 Django 层分开跑。

## 6. 目录速览

```
core/console.py        全景台接口（overview/docs/stock/recycle/backup/logs/chat/agents/approvals/ai-config）+ i18n.js 出口
core/recycle.py        回收站「复制为新草稿」
core/ai/               操作员(operator)、权限策略(policy)、对话(chat)、大模型适配(llm，含控制台运行时配置)、进程内 HTTP
console/ai_console.html 唯一前端页面（原生 JS，无外网依赖）
console/i18n.js        17 种界面语言字典（单个纯 JSON 赋值，无外链）
inventory/adjust_api.py 盘点调账受控入口 POST /inventory/adjust/
docs/decisions/        所有取舍记录（D1~D48）
docs/START-HERE.md     从这里开始读
```

## 7. 安全边界（必须知道）

- 控制台用 `?token=<租户openid>` 传令牌，**只适合本地/内网**；生产要放反向代理登录之后。
- 备份/恢复**没有网页按钮**，按 runbook 用命令行执行；`POST /ai/api/backup/` 返回 405。
- AI 写操作免确认，但**每一步写 `ai_action` 留痕**；`by` 必须是本租户员工，不能是 `ai:`。
