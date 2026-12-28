# Virtual Library（虚拟影视总账本与三空间虚拟 Emby 服）

> **当前版本**：`v3.5.77` ｜ **架构基线**：见 [ARCHITECTURE.md](./ARCHITECTURE.md)（含六大冻结红线与核心业务契约 `C1 ~ C29`）

## 简介：Vidora × Virtual Library

打造属于自己的个人影视中心。

**Virtual Library：你的影视资产账本——只记录资产，不搬运文件。文件属于服务器，资产属于你。**

项目特色：

- **存算分离**：不存储媒体文件，不额外占用媒体容量。
- **多库聚合**：统一管理多个 Emby 服务器的影视资源。
- **智能归类**：自动整理分类，让影视收藏更加有序。
- **资产独立**：收藏与资源记录独立保存，不依赖单一 Emby。
- **多版本管理**：同一作品的不同画质、版本和来源统一呈现。
- **历史留存**：资源变化可追溯，保留长期资产记录。
- **三空间独立**：`/regular` 常规、`/midnight` 午夜、`/AV` 独立空间，硬隔离，旧 `/full` 全库入口已取消。

产品架构：

- **Vidora**：负责个人影视体验。
- **Virtual Library**：负责影视资源管理。
- **Emby / MoviePilot / TTD**：负责资源接入与获取。

核心理念：**文件归 Emby 管，资产归 Virtual Library 管，体验归 Vidora 管。**

让影视收藏不再只是收藏，而是可以长期积累的个人数字资产。

开源：GPL-3.0，全功能免费，不需要激活码，欢迎 Issue / Pull Request。安装/更新与说明书见本仓库。

## MP+TTD 联动介绍

MpTtdLink 是 MoviePilot 与 TgtoDrive（TTD）的联动插件：MP 负责订阅与搜索，TTD 负责 115 网盘转存与整理，插件把两边打通，实现订阅、转存、整理入库、洗版、通知全链路联动。配置只在 MP 侧填，TTD 侧只读同步显示。选片按片源、动态范围、分辨率、高码等维度择优，严格更好才洗版；积分只花在真正缺集时。

配套插件：订阅助手 SubscribeAssistantPlus、Emby精准刷新增强 EmbyRefreshPlus。

## 各项目仓库（分开）

- Virtual Library：https://github.com/TheOne-668/virtual-library
- MpTtdLink：https://github.com/TheOne-668/MpTtdLink
- 插件聚合仓（MoviePilot 插件市场添加此源安装更新）：https://github.com/TheOne-668/MoviePilot-Plugins
- Emby精准刷新增强：https://github.com/TheOne-668/MP-EmbyRefreshPlus

---

## 技术说明（长版）

**Virtual Library（VL）** 是一套面向多 Emby 媒体源的**个人虚拟影院与永久资产总账本**：
- **零实体视频文件搬运**：以永久 `work_id`（UUID）记录全部作品元数据、个人评分/短评、观看历史、追看队列、收藏、智能/自定义片单与离线高清海报；换盘、换服或外服失效时个人数据零丢失。
- **标准 Emby Server 协议伪装**：原生供 **Vidora** 等 Emby 客户端挂载播放，自动聚合多供源线路并智能选线，零侵入客户端代码。
- **三空间物理硬隔离**：**常规（`/regular`）**、**午夜（`/midnight`）**、**AV 独立域（`/AV`）** 三套独立虚拟服、独立鉴权与独立海报目录，彻底取消 `/full` 聚合与客厅开关。

---

## 核心特性

### 1. 三空间物理硬隔离与分空间独立锁
- **独立挂载入口**：`/regular`（常规）、`/midnight`（午夜）、`/AV`（AV 独立域），支持通过 `VL_SPACE_PATHS` 配置自定义隐蔽路径并隐藏默认路径。
- **AV 独立域零外泄**：代码层永久禁止向 TMDB / Trakt / MoviePilot 发送任何 AV 数据；AV 独立走四轨身份识别（番号 / 里番 / 欧美场景 / 无番号指纹）、8 步分类漏斗（6 大一级 × 24 精细二级，含「国产成人 → 成人短剧」）与可插拔 AVDB 元数据/高清海报适配。
- **多用户 RBAC 与单空间踢线**：按空间细粒度授权；支持为午夜 / AV 单独配置独立登录别名与独立空间密码，改密仅踢对应空间旧会话。

### 2. 永久资产账本、只增不减与可控墓碑回收站
- **只增不减铁律**：外部媒体服删片、空库熔断、取消收藏均永不自动删库。
- **墓碑回收站（`C4`）**：支持按删除原因/分类双维筛选、一键无损恢复，以及 24 张关联子表级联彻底清除（默认保留防复活指纹，也可按需解除防复活）。
- **离线高清海报（方案 A）**：主海报 900px / 横版 1920px（质量 92）分空间落盘 `POSTER_DIR/{space}/`，外服离线也能秒显。

### 3. 个人状态机、多服同步与播放器体验
- **全局默认排序**：Web 与播放器默认统一按**真实入库时间倒序**展示（取 Emby `DateCreated` / `first_seen_at` / `created_at`，不受例行全量扫库刷新干扰）。
- **单轨追看与收藏分层**：一剧一条单轨队列自动流转；VL Web / 三虚拟服 / AV 双服 / 评分 ≥ 8 分记为真收藏（`loved`），外部影视供源服红心记为想看（`want`）；1–10 整分评分金字塔（≥ 9 分或标记重刷自动进「百看不厌」）。
- **多服顺序进度同步**：播片线路启用与进度同步解耦；支持全服逐服顺序同步并实时回显各服进展、用时与结束时间。
- **高性能切换与映射**：前后端分空间 SWR 缓存 + 后台预取，支持可视化拖拽编排 Vidora 首页一级/二级映射与片单升主。

### 4. 零密钥防灾备份
- 每日自动导出分空间可移植 JSONL 快照（支持多目的地 WebDAV 推送），严格排除明文凭据与 Token 表；支持一键校验与无损恢复。

---

## 目录结构

```text
.
├── ARCHITECTURE.md            # 架构冻结宪法与 C1 ~ C24 核心业务契约
├── docker-compose.example.yml # 脱敏版 Docker Compose 部署模板
├── backend/                   # FastAPI 后端 + 虚拟 Emby 协议层 + 定时 Worker
│   ├── Dockerfile             # 正式构建镜像（含前端完整性门禁校验）
│   └── app/
│       ├── api/v1/            # Web 管理台 REST API（分领域拆分）
│       ├── adapters/          # 可插拔适配器层（AVDB 元数据/高清图等）
│       ├── domain/            # 纯领域逻辑（AV 四轨身份 & 8 步分类漏斗）
│       ├── emby_server/       # 标准 Emby 协议伪装层（供 Vidora 挂载）
│       ├── infra/             # 存储、凭据加密、源校准与 AV 账本查询
│       ├── models/            # SQLAlchemy 数据模型
│       └── services/          # 同步引擎、选线器、追看、备份与缓存层
├── frontend/                  # Vue 3 + TypeScript + Vite 前端（构建至 backend/app/static/v3）
└── tests/                     # 单元、契约与集成回归测试（tests/v3/）
```

---

## 快速部署（Docker Compose）

1. 复制并修改部署配置模板（真实 `docker-compose.yaml` 与 `.env` 已被 `.gitignore` 排除，切勿提交到仓库）：

```bash
cp docker-compose.example.yml docker-compose.yaml
# 按注释填入 PostgreSQL 密码、挂载主机地址、可选 TMDB / MoviePilot / 代理配置
```

2. 构建并启动服务（PostgreSQL + `vl-app` Web/Emby 网关 + `vl-worker` 后台调度器）：

```bash
docker compose up -d --build
```

3. 首次安装向导 Token（防同网段抢占）：
   - 全新安装、向导未完成期间，配置写/探测接口须携带一次性安装 Token（请求头 `X-Setup-Token`）。
   - 启动后查看 `docker logs vl-app` 中「首次安装向导 token」一行（或 secrets 卷 `setup-token.txt`，权限 `0600`），粘入向导第一步即可。
   - Token 72 小时有效、完成向导即销毁；脚本化部署可通过环境变量 `VL_SETUP_TOKEN`（≥ 16 字符）预置。

4. 挂载到 Vidora / Emby 客户端：
   - 常规服：`http://<你的主机>:<端口>/regular`
   - 午夜服：`http://<你的主机>:<端口>/midnight`
   - AV 独立服：`http://<你的主机>:<端口>/AV`
   - 进入 Web「同步与配置 → 播放器挂载指南」可查看完整地址并配置分空间独立账密与自定义隐蔽路径。

---

## 工程规范与口径

### 数据库迁移口径
数据库演进采用**幂等自动建表 + 增量补列**单路径：
1. **新表**：在 `backend/app/models/schema.py` 定义模型，启动时由 `Base.metadata.create_all(engine)` 自动建表。
2. **已有表加列/加索引**：在 `backend/app/db/session.py:_ensure_columns()` 登记幂等 `ALTER TABLE ... ADD COLUMN IF NOT EXISTS` / `CREATE INDEX IF NOT EXISTS`。
3. **数据回填**：在 `_ensure_columns()` 中以条件 `UPDATE` 幂等执行；破坏性改列/删列须人工评估备份后单独执行。

### 缓存与事务规范
- **进程内缓存**：常规缓存统一走 `app/core/ttl_cache.py:TtlCache`；核心聚合接口使用带 SWR 与用户上下文隔离的 `perf_cache.py` 响应缓存。
- **PostgreSQL 短事务红线（`C22`）**：严禁在持有 DB 事务期间执行任何外网 HTTP 请求、探源或 WebDAV 上传，防止触发 60s `idle-in-transaction` 超时。

### 封面字体与生僻字
内置 `NotoSansSC` 全字库（覆盖 30,890 码点）+ `NotoSerifSC` 衬线子集，衬线缺字自动回退黑体，极罕见扩展字安全降级为 `·`，确保影视人名零豆腐块。

---

## 本地开发与测试

```bash
# 前端构建（产出至 backend/app/static/v3/）
npm --prefix frontend run build

# 运行全量 V3 契约与回归测试（当前 71 项）
.venv/bin/pytest tests/v3/ -q
```

---

## 核心架构契约（摘要）

完整 24 条冻结契约详见 [ARCHITECTURE.md](./ARCHITECTURE.md)：
- **`C1 – C4`**：三空间物理硬隔离、AV 零外泄、人工锁最高优先、墓碑可控彻底清除。
- **`C5 – C8`**：最小权限与 Fernet 静态加密、单轨追看与 SWR 上下文隔离、收藏分层（`loved` vs `want`）、1–10 整分评分金字塔。
- **`C9 – C14`**：诚实播放日期、播片与进度同步解耦、全服逐服顺序同步、外部 AV 4 守卫同步与精准番号聚合、AV 首页净化。
- **`C15 – C24`**：零硬依赖优雅降级、0 字节空壳清理、方案 A 高清海报、统一分页不跳回首屏、演员全集、PG 短事务与 AVDB 45s 熔断。
