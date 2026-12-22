# BaseSkiff

简洁的桌面数据库工作台，支持 **MySQL、PostgreSQL、SQLite、Oracle、MongoDB 和 Redis**，提供中文 / English 切换。

macOS 提供 **SwiftUI + AppKit 原生界面**，复用 Python 数据库服务；Windows / Linux 使用 **Python + PySide6** 版本。

## 主要功能

- **连接管理**：多数据源、SSH 隧道、只读模式，密码在本地加密保存，不使用系统钥匙串。
- **数据浏览**：多标签页、筛选、排序、分页、结构查看、导入导出和操作历史。
- **SQL 工作台**：表格编辑后统一提交，Console 草稿持久化、补全、手动事务、索引与 DDL 操作。
- **SQL 开发工具**：对象目录、结构快照与对比、迁移脚本、关系图和执行计划分析。
- **Redis 工具**：DB / Key 树、前缀与精确搜索、TTL、分类型编辑、序列化数据预览与编辑、批量操作。
- **Redis 扩展**：Cluster / Sentinel、Pub/Sub、Stream，以及 JSON、Bloom/Cuckoo、Search、TimeSeries 模块工具。

首次启动会创建可直接体验的 SQLite 示例库。扩展能力因数据库、权限和版本而异，具体限制见[工具扩展说明](docs/TOOLS_EXPANSION.md)。

## 工作台快捷入口

- **全局命令面板**通过顶部搜索按钮或 `⌘K` / `Ctrl+K` 打开。搜索连接、目录对象、打开的标签页和 SQL 收藏，也可新建 Console。查找 Redis 键时先选择连接和 DB，再提交前缀或精确搜索。
- **SQL 收藏**从命令面板进入。保存 SQL、标签和 `:name` 参数定义，可设置类型和默认值。执行时选择连接并填写参数，运行记录可在收藏中查看。
- **双向外键导航**从 SQL 表格选中一行后打开「外键关联记录」，可查看该行引用的记录和反向引用该行的记录。
- **跨环境行级对比**从 SQL 表格或连接的「数据对账」入口打开，选择两个连接及表，可限制比较范围并将行级差异导出为 JSON。
- **数据库对象搜索**从连接的「元数据搜索」入口打开，可按名称筛选数据库对象及字段。
- **导入导出模板**在数据传输界面保存和复用 CSV 格式及导入列映射。当前结果可导出为 CSV、Excel（`.xlsx`）或 NDJSON。
- **查询结果图表**从表格或查询结果的「当前结果图表」入口打开，选择横轴、数值列与可选分组，可切换折线图或柱状图。

## 隐私与反馈

首次运行时，BaseSkiff 在数据目录的 `telemetry.sqlite` 保存随机安装编号。Qt 和 macOS 原生版使用同一数据目录时共用安装编号、崩溃授权和待发队列。升级时沿用已有安装编号和已授予的崩溃发送权限。

- **启动统计**在主进程每次成功启动后自动异步发送一次。服务端保留启动明细 30 天，长期保留安装和每日活跃记录。
- **崩溃与异常报告**在本机脱敏后暂存，最多保留 20 条、7 天。启动时先清理过期日志，首次发现有效待发报告时会询问是否允许发送。允许后立即异步补报，后续每次启动最多补报 5 条。服务端保留明细 30 天，长期保留问题汇总。
- **拒绝发送**会清除当前待发报告，30 天内暂停询问。满 30 天后，只有启动时仍有有效待发报告才会再次询问。在「设置 → 隐私与诊断」中随时可以允许发送，补报范围包括拒绝期间新产生且仍有效的报告。关闭并保存会重新计算 30 天。
- 统计和诊断会发送应用标识 `base-skiff`、随机安装和事件编号、发生时间、应用版本及系统和架构信息。诊断可包含异常类型、固定说明、应用代码位置和运行时版本。字段白名单排除 SQL、查询结果、原始错误文本、路径和凭据。

「设置 → 意见反馈」可独立提交文字或截图，邮箱选填。截图在本机预览并去除元数据，确认公开展示并提交后才上传。原图和校验副本保存在私有桶中，**任何持有链接的人均可查看发布后的 WebP**。请先遮挡敏感内容。反馈与截图保留 90 天，成功后可复制回执号。

客户端通过 HTTPS 访问 `api.feiwenchao.com/api/telemetry/v1/`。服务端需登记并启用 `base-skiff`。截图直传还需在上海地域绑定同名私有 OSS 桶，新绑定默认开放 `feedback_screenshot`。纯文字反馈可独立使用。

## 快速开始

需要 **Python 3.11+**，运行、测试与打包共用 `requirements.txt`。推荐使用 Conda：

```sh
conda create -n base-skiff python=3.12
conda activate base-skiff
python -m pip install -r requirements.txt
python -m baseskiff
```

以上命令启动 PySide6 版本。macOS 原生版还需要 Swift 6 和 Xcode Command Line Tools，运行方法见[原生 macOS 使用说明](docs/NATIVE_MACOS.md)。

Linux 需要桌面图形环境，Ubuntu 可安装 Qt 运行库：

```sh
sudo apt-get install libegl1 libopengl0 libxkbcommon-x11-0 libxcb-cursor0
```

## 测试与打包

在已安装依赖的 Python 环境中执行：

```sh
python -m pytest -q
python scripts/build.py          # PySide6 版本：macOS / Windows / Linux
python scripts/build_native.py   # SwiftUI / AppKit 版本：仅 macOS
```

每次构建生成独立的 `dist/build-YYYYMMDDHHMMSS/` 目录。macOS 输出 `BaseSkiff.app`；Windows / Linux 输出 `BaseSkiff/`，需保留整个文件夹。必须在目标系统及对应 CPU 架构上构建。macOS 产物尚未经过 Developer ID 签名与公证。

## 文档

- [macOS 原生版与迁移范围](docs/NATIVE_MACOS.md) · [功能验收](docs/NATIVE_PARITY.md)
- [工作台使用说明](docs/WORKBENCH_OPTIMIZATION.md) · [多标签页](docs/TABLE_TABS.md)
- [Redis 浏览与编辑](docs/REDIS_TREE.md) · [Redis / SQL 工具扩展](docs/TOOLS_EXPANSION.md)
- [SSH 配置](docs/SSH_TESTING.md)
- [测试与构建记录](docs/VERIFICATION.md) · [真实数据库测试](docs/LIVE_TESTING.md) · [性能检查](docs/PERFORMANCE.md)

连接、凭据和历史保存在本机。迁移或备份时，请退出应用并同时保留应用数据目录中的 `metadata.sqlite` 与 `credentials.key`；历史可能包含查询和修改内容。
