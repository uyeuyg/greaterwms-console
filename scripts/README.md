# scripts 索引

> 为什么要这份索引：仓库里曾经有三个脚本（覆盖率、原子性探针、死锁率探针）
> **没有任何地方引用、文档也没提**。它们不是没用，而是没人知道它们存在——
> 等到要用的时候，人只会重新写一个。
>
> 运行环境：这些脚本面向 **Linux / WSL2**；PG 类演练需要本机有 PostgreSQL 且 `sudo -u postgres` 可用，
> 并让 `postgres` 用户对仓库目录与所用解释器有读/执行权限。
> 解释器默认取仓库 `.venv/bin/python`，没有则用 `python3`；也可显式指定：
> `PY=/path/to/venv/bin/python bash scripts/run-tests.sh`。
> 脚本会按自身位置定位仓库根目录，不依赖固定安装路径。

## 一、验收链（`acceptance.sh` 的 10 步）

一次跑完：`bash scripts/acceptance.sh`，末行必须是 `ACCEPTANCE=ALL PASS`。

| 步 | 脚本 | 证明什么 |
|---|---|---|
| 1 | `run-tests.sh` | 测试闸：文档一致性 + 领域单测 + 静态检查 + 迁移漂移 + Django 测试 |
| 2 | `verify_migration.sh` | 迁移正反向（PG）：往返后版本与数据不变 |
| 3 | `verify_concurrency.sh` | 并发与死锁（PG）＋反证：并发用例真的能抓到丢失更新 |
| 4 | `verify_deadlock_fix.sh` | 死锁修复反证：去掉修复必须红 |
| 5 | `verify_atomicity_mutation.sh` | 原子性变异反证：去掉事务必须红 |
| 6 | `verify_transfer_mutation.sh` | 转移变异反证：把转移改成直接赋值必须红 |
| 7 | `verify_backup_restore.sh` | 备份恢复演练：指纹一致、恢复后约束仍在 |
| 8 | `verify_lock_wait.sh` | 锁等待超时有界：不会无限挂起 |
| 9 | `verify_rollback.sh` | 回滚演练：恢复后业务可用 |
| 10 | `verify_flow.sh` | 端到端 A→B 段串跑：preflight / reconcile / shadow / check / diff_delta / risk_signals / ops_log / trace_audit |

`run_concurrency_pg.sh` 是并发用例套件，被 `verify_concurrency.sh`、`verify_acceptance_bites.sh` 等调用，
本身不是独立一步（依赖 PostgreSQL，见上文运行环境）。

## 二、诊断工具（不在验收链，按需手动跑）

这些脚本回答"为什么"，不参与"能不能上线"的判定，所以不进 `acceptance.sh`。
但它们是排障时的第一手工具，**别重新造**：

| 脚本 | 用途 | 怎么跑 |
|---|---|---|
| `coverage.sh` | 改造模块覆盖率（domain / inventory / asn / dn / stock / core） | `bash scripts/coverage.sh` |
| `probe_atomicity_axis.sh` | 查清"为什么把扣减改成先读再写、并发用例仍能过"（验证锁顺序修复顺带保住了原子性） | `bash scripts/probe_atomicity_axis.sh` |
| `probe_deadlock_rate.sh` | 死锁率多轮量化：排除"偶然碰上一次" | `bash scripts/probe_deadlock_rate.sh` |

## 三、这份索引由测试守着

`core/tests/test_scripts_index.py` 检查三件事：

1. `scripts/` 下每个 `.sh` 要么被 `acceptance.sh` 调用，要么在本文件的"诊断工具"表里；
2. 本文件里列出的脚本必须真实存在（索引不能指向已删的脚本）；
3. `acceptance.sh` 的步骤标注必须自洽：标注的分母 = 实际 `step "` 调用数，且编号连续。

不满足的失败信息会直接说"这个脚本没人跑，也没在索引里"——比半年后有人问"这个文件是干嘛的"便宜得多。

## 四、命令的租户范围（`--tenant` 哪些必填、哪些默认全部）

核查过所有管理命令，规则是：**只读报告默认全租户是运维便利，写命令不许跨租户**。

| 类别 | 命令 | `--tenant` |
|---|---|---|
| 只读报告 | `inventory_check` `preflight` `reconcile_inventory` `shadow_report` | 可选；不给就逐个租户扫（输出只有租户标识与商品编码，**不含成本价、客户名**） |
| 写（修数） | `recompute_backorder` `adjust_inventory` `ops_log` | **必填** |
| 判据/比对 | `shadow_verdict` `cutover_check` `diff_delta` `risk_signals` | **必填** |
| 探针/审计 | `legacy_write_probe` `trace_audit` | **必填** |
| 演示数据 | `seed_console` | 默认 `console` 租户，只碰这一个 |

`recompute_backorder` 原来是"不传就全部租户"——它是**写**命令，一次误操作会同时改所有租户的旧计数，
已改为必填（与"修数一次一条、可对照"一致）。

守卫：`core.tests.test_command_tenant_isolation`（两个租户、同一批命令，`--tenant A` 的输出里
不得出现 B 的商品编码或租户标识；变异去掉过滤会红）。

### 并发套件的单一来源

`verify_concurrency.sh`（验收第 3 步）现在**直接调用 `run_concurrency_pg.sh`**。

原来它自己硬编码了两个模块，而 runner 默认跑六个——于是"把新用例加进 runner"
并不等于"验收会跑到它"。现在目标清单只在 runner 里维护一份。

顺带修了 runner 的一个坑：它原来用管道过滤输出，**python 的退出码被 grep 替换**，
测试失败时手动跑也会"看起来成功"。现在先落 `/tmp/concurrency_raw.log` 再过滤，退出码原样带出。

### 覆盖率（`coverage.sh`，诊断工具）

`bash scripts/coverage.sh` 输出改造模块的语句覆盖率。当前 **94%**（2730 语句 / 157 未覆盖）。

它的正确用法是**找"以为测过其实没测"的分支**，不是追数字。上一轮就是靠它发现
`preflight`（上线前只读预检）有 5 个分支一行都没跑过——78% -> 99%。

已知低覆盖且**可以解释**的一处：`domain/outbox.py` 50%。外发事件的规则层与表已实现，
但业务侧尚未接入 `enqueue`，没有调用方自然没有覆盖（见 `docs/architecture/04-erp-integration.md` §2.0）。

### 写验收脚本的约定：每步都要表态

`verify_flow.sh` 里每个 `drill` / `manage` 调用后面必须紧跟一行：

```sh
expect_ok   "这一步必须成功"      # 退出码 0
expect_fail "这一步必须失败"      # 退出码非 0（用于反证）
```

原因：`drill()` / `manage()` 把退出码放进全局 `RC` 后 `return 0`，
调用点不查 RC 就等于没查；而很多命令是**先打结论再退出**，
所以"日志里有 PASS 字样"并不能证明这一步成功。

守卫：`core/tests/test_verify_flow_assertions.py`（变异删掉一条断言会红）。

### 验收的验收（`verify_acceptance_bites.sh`，诊断工具）

故意弄坏三处核心逻辑，确认对应层次的验收确实变红：

- 层1 对账差异条件恒不成立 -> 端到端流程必须拒绝切换
- 单号分配退回"读末号 +1" -> PG 并发必须抓到重号
- ASN 建明细去掉事务 -> 单元测试必须抓到半截写入

输出 `BITES=ALL BITE` 才算这套验收"会咬人"。**不进 acceptance**（跑一次几分钟），
在改动验收逻辑后或定期跑。

硬要求：每条 `[BITE]` 必须打印**真正失败的那条断言**（`←` 开头那行）。
没有证据行的变异测试，等于把"环境炸了"误当成"守住了"——我写这脚本时就这样被自己骗过两次。
