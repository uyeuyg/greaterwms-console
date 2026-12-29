# 开源前审计记录（2026-12-29）

> 目的：开源前证明"仓库里没有实战/演练留下的数据，代码与文档自洽，没有密钥与个人路径"。
> 分母：**git 跟踪的 1470 个文件（含本文档）**；源码包由同一份 `git ls-files` 清单生成，条目与清单逐一比对。

## 1. 全集覆盖矩阵（每个文件至少被一项检查覆盖）

| 类别 | 数量 | 检查方式 | 结果 |
|---|---|---|---|
| Python（后端/测试/迁移/脚本） | 621 | 逐文件 `compile()`；全仓 `pyflakes`；改动模块 `bandit` | 语法 **621/621**；`undefined name` **0**；其余 105 条为上游遗留（103 unused import/var、2 redefinition）；改动模块 bandit 仅 3 条 LOW（见下） |
| JS（含 `console/i18n.js` 与页面内联脚本） | 278 | 逐文件 `node --check` | **278/278** 通过 |
| Shell 脚本 | 21 | 逐文件 `sh -n` | **21/21** 通过 |
| JSON / YAML | 10 / 7 | 逐个解析 | 全部通过 |
| Markdown | 35 | 相对链接存在性 + `scripts/check_docs.py` | 链接 0 失效；`DOCS_CONSISTENT` |
| HTML / CSS | 5 / 28 | 控制台 HTML 结构守卫（配对 + 7 个 section）；CSS 括号平衡 | 通过（控制台无外链资源） |
| 图片/字体/SVG/map 等二进制资产 | 320 | 存在性、打包完整性与逐字节一致 | 通过（仅素材，不含数据） |
| 其他（`.vue` 105、txt、lock、配置等） | 145 | 存在性、非空、打包清单与逐字节比对 | 通过（上游 Vue 前端未逐行业务审计） |

`bandit` 对改动模块（`core/ai/`、`core/console.py`、`core/recycle.py`、`greaterwms/settings.py`）剩 3 条 LOW，已人工确认：
`B110` 回收站清理 `except: pass`（有意，不覆盖原始失败）、`B105` DRF `UNAUTHENTICATED_TOKEN: None`（误报）、
`B112` 批量下达跳过单张失败单据（有意）；原 `B310 urlopen` 已通过"仅允许 http(s) + `# nosec B310`"消除（中/高危 0）。

## 2. 安全专项

- **密钥扫描**：全树与全 git 历史无真实 `sk-` / `ghp_` / `AKIA` / 私钥 / 长 Bearer。
  唯一命中为 `core/tests/test_console_ai_config.py` 里的测试假密钥（`sk-verysecret-…` 等，用于断言"不回显"）。
- **个人路径**：当前跟踪文件中，本机盘符路径、Windows 用户目录、WSL 挂载路径与固定虚拟环境路径命中 **0**。
- **接口鉴权**：`core/console.py` 中 13 个 `/ai/api/*` 接口逐个人工/AST 核对，全部先取 `_tenant(request)`（13/13）；
  `/ai/console/i18n.js` 是公开静态字典，不含敏感信息（有意不需令牌）。
- **XSS**：控制台 24 处 `innerHTML` 赋值逐处核对——所有动态业务值经 `esc()`、纯数字或 `textContent`；
  对话消息用 `textContent`；翻译字典为仓库内静态数据且有守卫禁止 HTML/脚本片段（`test_console_i18n`）。
- **URL scheme**：模型接口地址在保存校验、运行时配置读取、发请求前都只允许 `http/https`；
  手改成 `file://` 或环境变量给非 http(s) 会被拒绝且不会调用 `urlopen`（新增用例）。
- **CSRF/限流边界**：控制台接口沿用 `TOKEN` 头 + `csrf_exempt` 的既定设计，无内置限流；
  `?token=` 仅适合本地/内网，对外必须放在反向代理登录之后（README 与各文档已写明）。
- **危险调用**：改动模块无 `eval/exec/shell=True/pickle.loads/os.system/document.write/new Function`。

## 3. 数据残留专项（源码包）

- zip 条目与 `git ls-files` **完全一致**（1470 = 1470），且每个条目与工作树逐字节相同。
- 不含 `db.sqlite3` / 任何 SQLite 文件（魔数 `SQLite format 3` 命中 0）/ `logs/` / `runtime/` / `media/upload_example/` /
  `_analysis` `_env` `_audit` / 截图 / `.coverage` / `__pycache__`。
- 演示与模拟企业数据只存在于 seed 命令代码中（`seed_console` / `seed_sim_company`），运行时写入本机被忽略的 `db.sqlite3`；
  `sim_co` 字样只出现在 seed、测试、部署脚本与文档。
- git 历史：从未提交过 `db.sqlite3`、日志、`runtime/`、媒体上传；历史中有 3 个旧提交含 `.coverage`（内容只有
  `/mnt/…/wms/...` 机器路径、无密钥/无数据）。**若要推 git 历史，建议用当前源码包新建仓库，或只推当前树**；本 zip 不含 `.git`。

## 4. 行为验证（本轮实测）

- 全量测试闸 `PY=<venv>/bin/python bash scripts/run-tests.sh`：领域层 **106** + Django **740**（skip 5）→ `RESULT=ALL GREEN`。
- Playwright v2（Chromium）：首次语言引导（必选/焦点陷阱/记忆）、17 种语言经地球图标切换、7 个标签、
  AI 配置全流程（假 OpenAI：测试连接→保存→刷新生效→对话→401 不泄露→清除）、390px 手机布局 → **0 失败**。
- 示例态自愈实测：路由拦断全部 `/ai/api/` → 页面进入示例态（横幅 + 示例数字 + "未连接后端 · 显示示例"）；
  放行后 **不点任何按钮**，约 5 秒内自动探测并恢复真实数据（在库 772），横幅自动消失 → **0 失败**。
- 干净解压实战：从源码包解压到全新目录 → 新建 venv 仅装 `requirements.txt` → `migrate` → 两个 seed →
  `sh scripts/run-tests.sh` ALL GREEN → 起服务 → 浏览器冒烟（首次弹层→选语言→真实数据→7 标签）→ **0 失败**。

## 5. 本轮发现并修复

1. 示例态下概览导语/时间仍显示"数据更新于 …"造成误导 → 示例态改为静态说明与"未连接后端 · 显示示例"；任一请求成功后自动退出示例态。
2. 示例态只能手动点"重试连接" → 增加 5 秒轻探（`GET /ai/api/overview/`），后端恢复后自动重载当前标签。
3. `urlopen` 对 `file:` 等 scheme 的潜在滥用 → 运行时配置与请求前双重限制 `http/https`。
4. 干净检出时 `check_docs` 失败（3 篇笔记在仓库外）→ 纳入 `docs/notes/` 并更新引用。
5. 19 个脚本硬编码机器路径 / 固定 venv → 按脚本位置定位根目录，`PY` 可覆盖。

## 6. 复现命令（Linux / WSL2）

```bash
export PY=/path/to/venv/bin/python          # 或用 .venv/bin/python
bash scripts/run-tests.sh                   # 文档一致性 + 领域 + pyflakes + 迁移漂移 + Django 740
$PY scripts/check_docs.py                   # DOCS_CONSISTENT
$PY -m pyflakes $(git ls-files '*.py') | grep 'undefined name' || true   # 期望 0
for f in $(git ls-files '*.py');  do $PY -m py_compile "$f" || echo "BAD $f"; done
for f in $(git ls-files '*.sh');  do sh -n "$f" || echo "BAD $f"; done
for f in $(git ls-files '*.js');  do node --check "$f" || echo "BAD $f"; done
```

> 未覆盖声明：上游 Quasar/Vue 前端与第三方静态库只做了语法/打包/引用检查，未逐行业务审计；
> PG 并发/死锁/回滚演练脚本需要本机 PostgreSQL，本轮只做了语法与路径可移植性核对，未重跑 PG 演练。
