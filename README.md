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
