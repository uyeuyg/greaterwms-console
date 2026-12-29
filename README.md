<div align="center">
  <img src="static/img/logo.png" alt="GreaterWMS logo" width="200" height="auto" />
  <h1>GreaterWMS</h1>
  <h3>Open Source Warehouse Management System — Customized for Your Business</h3>
</div>

---

## 本仓库：企业仓库改造版（GreaterWMS + 账本 / 对账 / 全景控制台 / AI 操作员）

在 [GreaterWMS](https://github.com/GreaterWMS/GreaterWMS)（Apache-2.0）基础上做的企业仓改造，核心新增：

- **库存账本 + 六层对账**：`stock_move` 只追加流水、`stock_balance` 余额投影，旧字段双写并按日对账（影子期 → 切换 → 回滚）。
- **企业仓库全景台**（`/ai/console/?token=...`）：概览 / 单据 / 库存 / 回收站 / 日志 / 备份 / AI 大脑；
  17 种界面语言（含阿拉伯语 RTL），首次进入先选语言，之后记住。
- **AI 操作员与模型接入**：规则引擎离线可用；可在控制台填 Base URL / API Key / 模型名接入任意 OpenAI 兼容模型
  （测试连接、保存即生效、密钥只回掩码 `sk-…1234`）。
- **可复核的工程质量**：领域层 106 + Django 740 条测试（skip 5）、文档一致性门禁、一键验收脚本、
  并发 / 死锁 / 备份恢复 / 回滚演练脚本。

**入口**：[`docs/QUICKSTART.md`](docs/QUICKSTART.md)（3 条命令起服务） ·
[`docs/DEPLOY.md`](docs/DEPLOY.md)（Windows / Linux / macOS / Docker 快速部署） ·
[`docs/START-HERE.md`](docs/START-HERE.md)（30 分钟接手） ·
[`docs/decisions/`](docs/decisions/)（D1–D48 取舍与回退办法） ·
[`docs/OSS_AUDIT.md`](docs/OSS_AUDIT.md)（开源前全量审计记录）。

**安全边界**：控制台 `?token=` 仅适合本地/内网，对外请置于反向代理登录之后；模型密钥只存运行机
`runtime/`（0600，不进仓库 / 源码包 / 日志）。许可沿用上游 **Apache-2.0**（见 `LICENSE`）。

**运行环境**：Python **3.10 / 3.11**（`requirements.txt` 锁定的 numpy / pandas 在 3.12+ 可能无预编译包）；
SQLite（默认）或 PostgreSQL（演练脚本默认 PG）。

---

> ## 🎉 GreaterWMS 3.0 Released · Rebuilt with Bomiot
>
> GreaterWMS 3.0 is now officially released, with its core fully **rebuilt** using [Bomiot](https://github.com/Bomiot/Bomiot). The Rust-based plugin architecture and app marketplace make custom development and feature extension more efficient.
>
> 👉 **[Visit Bomiot to Learn More](https://github.com/Bomiot/Bomiot)**



## 🎬 Open Source Version Feature Video

Want to quickly understand what GreaterWMS can do? We've recorded a complete open-source feature demo, covering core workflows such as inbound, outbound, inventory management, and PDA scanning.

👉 **[Watch the GreaterWMS Open Source Version Feature Video](https://www.bilibili.com/video/BV1r1Em6QE5v/?vd_source=e27ed0e4cbc69fce7cb662cddc3ceae1)**

## 🔓 Why Choose GreaterWMS

Traditional commercial WMS software is often closed-source and difficult to extend with secondary development. Once an enterprise chooses such software, secondary development becomes bound to the original vendor, with high costs and long cycles. GreaterWMS was created to solve this problem — the author has worked in the supply chain industry for 15 years and knows firsthand that the industry lacks a **highly flexible, highly customizable** solution to deeply support enterprise business. GreaterWMS is designed **for customization**: whether you only need to build inventory or warehouse management, or need to integrate with IoT, ERP, and distribution systems, GreaterWMS can serve as your foundation platform.

**Powered by the Bomiot Framework**

GreaterWMS 3.0 is now officially released, with its core fully **rebuilt** using [Bomiot](https://github.com/Bomiot/Bomiot). Bomiot's core is written in Rust, providing a plugin-based architecture, an app marketplace (extend via `pip install`), signal mechanisms, and more, making **custom development and feature extension more efficient**. It builds a new CLI-based software model that eliminates the need for manual environment configuration, making delivery more direct and efficient.

👉 **[Visit Bomiot to Explore the Plugin Marketplace and Developer Docs](https://github.com/Bomiot/Bomiot)**

**Developer Documentation**

All developer documentation has been migrated to [Bomiot](https://github.com/Bomiot/Bomiot). Install it with the following command:

```shell
pip install bomiot
```

## 🎯 Customization Capabilities

**Frontend-Backend Separation Architecture**

The system uses a Django REST Framework backend + Quasar (Vue.js) frontend separated architecture, with APIs following the RESTful protocol. This design makes it very convenient to **add features or modify business logic**, allowing the frontend and backend to evolve independently.

**Modular Business Design**

The system organizes business logic by module (ASN receiving, DN shipping, inventory, storage locations, etc.), with each module having clear responsibilities. You can **modify or extend only the modules you need** without affecting other features.

**Unified Multi-Platform and Flexible Extension**

The OneAPP concept allows the same backend to serve multiple terminals such as PDAs, mobile apps, desktop, and websites. The frontend is based on the Quasar framework, and the code can be compiled into Web, Android, and PDA programs, and even WeChat Mini Programs.

## 📦 Real-World Customization Scenarios

GreaterWMS has been successfully customized and deployed across multiple industries:

**Third-Party Logistics & Cloud Warehouses (3PL)**: Based on the native code, extended multi-warehouse cluster management, one-truck multi-warehouse sequential loading/unloading, cold-chain IoT temperature control, batch expiry management, multi-tenant cargo-owner isolation, and more. Native Milk-Run capabilities can be adapted so that line-haul vehicles stop at multiple warehouses sequentially for loading and unloading.

**Pharmaceutical Distribution**: A custom batch management module enables automatic drug expiry alerts and integrates with IoT devices to monitor temperature and humidity, meeting GSP compliance requirements. After one pharmaceutical distribution enterprise went live, inventory turnover days dropped from 45 to 28.

**Cold-Chain Warehousing**: Added temperature recording and alerting on top of the standard WMS, achieving full-chain temperature control traceability across cold storage and refrigerated trucks.

**Cross-Border E-Commerce**: Developed international logistics and customs declaration integration interfaces to adapt to the special process needs of cross-border business.

**Manufacturing**: Satisfied component traceability needs through batch management and FIFO control, and integrated with MES systems to implement pull-based material management. After an automotive parts enterprise adopted it, inventory turnover improved by 25%.

## 🧭 Quick Start

### Get the Code

```bash
git clone https://github.com/GreaterWMS/GreaterWMS.git
cd GreaterWMS
```

### Backend Startup

```bash
pip install -r requirements.txt
daphne -b 0.0.0.0 -p 8008 greaterwms.asgi:application
```

### Frontend Development

```bash
cd templates
npm install
quasar dev
```

**Request address configuration**: `templates/public/statics/baseurl.txt`

### Tech Stack

- **Backend**: Python 3.8+ / Django 3.1+ / Django REST Framework
- **Frontend**: Quasar 1.7.2+ / Vue 2.6+
- **Database**: SQLite (default) / MySQL / PostgreSQL

## 📬 Contact

**Official Website**: [https://www.bomiot.com/](https://www.bomiot.com/)

**Email**: dawnup888@163.com

**WeChat**: ts-Wlm

If you have customization needs, business cooperation intentions, or wish to consult about secondary development, feel free to contact us through the channels above.

## License

Apache 2.0
