# 三系统快速部署（PKG=A）

这套脚本用于**快速把控制台跑起来看/演练**，不是生产上线脚本。生产环境仍需按项目文档处理反向代理登录、密钥管理与备份。

## 选择一种方式

| 系统 | 脚本 | 前置条件 | 运行 |
|---|---|---|---|
| Windows | `deploy/windows/start.bat` | **Python 3.10 或 3.11**（3.12+ 可能因 `requirements.txt` 锁定的 numpy/pandas 无预编译包而装不上），安装时勾选 “Add Python to PATH” | 双击；或在项目根目录执行 `deploy\windows\start.bat` |
| Linux | `deploy/linux/start.sh` | `python3`（**3.10 / 3.11**）、`python3-venv` | `bash deploy/linux/start.sh` |
| macOS | `deploy/macos/start.sh` | Command Line Tools（`xcode-select --install`）或 Homebrew python3（**3.10 / 3.11**） | `bash deploy/macos/start.sh` |
| Docker（可选） | `deploy/docker/start.sh` 或 `start.bat` | Docker Desktop / Docker Engine + Compose 插件 | `bash deploy/docker/start.sh`（Windows 双击 `start.bat`） |

脚本会依次执行：建 `.venv` → 安装 `requirements.txt` → `migrate` → `seed_console` → `seed_sim_company` → 启动服务。

## 打开地址

```
最小演示租户：http://127.0.0.1:8000/ai/console/?token=console
完整演示租户：http://127.0.0.1:8000/ai/console/?token=sim_co
```

端口固定为 8000；结束服务按 `Ctrl+C`（Windows 批处理窗口也可直接关闭）。

若 8000 已被其它程序占用：把脚本里的 `0.0.0.0:8000` 改成 `0.0.0.0:8011`，浏览器地址也相应改为 `http://127.0.0.1:8011/ai/console/?token=...`。

## 已知边界

- **macOS 脚本只做了语法检查**，本机没有 Mac，未实跑。Windows 脚本通过 ASCII + CRLF 编写，避免中文编码问题。
- **Docker 镜像不是生产配置**：数据写在容器内，删容器即丢；仅用于快速试用。
- 模型配置：控制台「AI 大脑 → 模型接入」填写 Base URL / 模型名 / API Key 后保存，
  写入本机 `runtime/` 目录下的 `llm_config.json`（0600，`.gitignore` 已排除，不进仓库/源码包/日志，接口只回掩码）；
  也仍支持环境变量（`WMS_LLM_*` / `WMS_LOCAL_LLM_*`）。控制台保存的配置优先于环境变量，清除后回落。
  密钥不要写进仓库或源码包。
- `?token=` 仅适合本地/内网；对外暴露必须置于反向代理登录之后。
