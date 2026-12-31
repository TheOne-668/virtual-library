# Virtual Library (`vl-rs`)

**私人虚拟影院与跨源媒体聚合中枢（Rust 高性能重构版 · `v3.6.3`）**

Virtual Library 是一个专为自建 NAS 与多片源玩家打造的**虚拟 Emby 聚合服务与 Web 管理台**。它不直接存储视频文件，而是将你的自建 Emby、网盘/公益服、MoviePilot、Trakt、TMDB 等多源媒体元数据统一聚合，再通过标准 **Emby 协议** 与现代化 **Web UI** 对外输出纯净、可控、支持多空间硬隔离与 AI 选片的私人影院体验。

---

## 核心特色

### 1. Rust 全栈重构，极致轻量与稳定
- 后端由 Python 完整重构为 **Rust**（`Axum` + `Tokio` + `SQLx` + `PostgreSQL 18`），生产镜像仅 **~185 MB**，内存占用极低，高并发下响应丝滑。
- 严格保留并兼容 **Emby 协议 (`4.9.1.0`)**，目前已实测适配 **Vidora**（**现阶段推荐，体验更好**）、**SenPlayer**（Infuse、VidHub 等其他 Emby 客户端暂未测试；后续也将深度联动自研 **VeLa 播放器**）。
- 前端采用 **Vue 3 + TypeScript + Vite** 构建，支持暗色沉浸式海报墙、动态 Hero 推荐与全局快捷键（`Esc` 秒回常规空间）。

### 2. 三空间硬隔离（全站与协议级联动）
一套服务同时管理三套完全隔离的影院空间，Web 端、API 与 Emby 路由前缀物理隔离、绝不串台：
- **常规空间 (`regular` / `/regular/emby`)**：纯净的 6 大内容主库 —— `电影` / `电视剧` / `动漫` / `综艺` / `纪录片` / `演唱会`。
- **午夜空间 (`midnight` / `/midnight/emby`)**：独立隔离的成人向艺术/分级剧场，支持按地区与层级细筛，并独立管理待审核灰区。
- **AV 独立空间 (`av` / `/AV/emby`)**：独立的番号/创作者/厂牌元数据体系，支持 6 一级 → 24 二级手风琴分类树、竖版海报自动高斯模糊横版适配（防裁切变形）、非番号合集折叠与女优头像回源。

### 3. 全栈儿童模式（7 大分类 + 二级菜单 + 三档分龄）
专为家庭场景设计的独立儿童观影模式，支持 **专用儿童账号** 与 **成人免密一键切换** 两条路径：
- **7 大云端儿童分类**：`动画电影`、`少儿剧集`、`英语启蒙`、`自然与科普`、`儿歌与音乐`、`经典国漫`、`家长精选片单`（VeLa 客户端另带本地 `随身离线`）。
- **轻量化二级菜单**：`动画电影`（欧美/日本/国产/其他）、`少儿剧集`（低幼启蒙/成长冒险/国产少儿）、`自然与科普`（纪录剧集/纪录电影）、`经典国漫`（上美怀旧/国漫电影/国漫剧集），多精选片单自动展开。
- **三档分龄与家长锁**：统一 **`0-6 岁 (G)` / `7-12 岁 (PG)` / `13+ (PG-13)`**（兼容旧 `3-6`）。支持从侧栏顶部快速切档；未设家长 PIN 时点击直切，一旦设置 4~6 位独立家长 PIN，**升龄与退出儿童模式均强制验 PIN** 防误越权。
- **全链路 Fail-Closed 零泄漏**：观看中、待观看、观看历史、我的片单、评分中心、AI 选片、Emby `Resume / NextUp / Similar / BoxSets` 全部强制叠加儿童策略与多国分级白名单，未知分级默认拦截，越权访问午夜/AV 返回 `403`。

### 4. 追看、收藏、评分与片单玩法
- **追看与收藏解耦**：`待观看`、`观看中`、`观看历史` 独立于 `影视收藏` 与 `百看不厌`，精确追踪剧集进度与播放来源（诚实时间轴，不伪造观看日期）。
- **评分金字塔与百看不厌**：个人评分（1~10 分）与公网评分对比偏差分析，9 分以上或手动标记自动归入 `百看不厌`。
- **自定义片单与子片单编排**：支持跨空间过滤的手动片单、智能片单，以及 Emby 映射视图的 **拖拽排序、显隐、升为主映射与自定义改名**。
- **墓碑回收站**：误删/不想再看到的作品移入墓碑，支持按原因与空间筛选、无损恢复或彻底清除。

### 5. AI 2.0 影视助手（多供应商网关 + 双域操作卡）
- **多供应商接入**：兼容 Gemini / OpenAI 兼容中转 / ChatGPT Device Code OAuth 授权，密钥采用 Fernet 加密存储，绝不回显。
- **聊片、语义找片与观影画像**：严格按当前空间（及儿童策略）限定候选片库，支持 SSE 流式对话、自然语言找片、一键保存为片单、字幕翻译。
- **双域操作卡 (`vl_server` / `vela_client`)**：直接通过对话下发设置修改、片单整理、标签/分类调整指令；`L1`/`L2` 分级确认并支持一键回滚。
- **用户反馈自动脱敏**：聊天中识别到 Bug 反馈或功能建议时，自动生成脱敏工单（剥离密钥、IP、隐私路径）并支持同步 Notion。

### 6. 与 VeLa 播放器深度联动
- 原生支持 `sync/delta` 增量元数据同步（仅同步轻量元数据，不搬运敏感凭据）、7 天冲突备份。
- 支持受限播放票据（4~6 小时单作品+单空间作用域 `X-Emby-Token`），Web 端可一键直跳 VeLa 播放器播放。
- 与 VeLa 双向同步首页布局、分区粒度、主映射与儿童模式三档分龄契约。

---

## 常见玩法指南

| 玩法 | 操作方式 |
| :--- | :--- |
| **把 VL 当成统一 Emby 服挂进播放器** | 在已适配的 **Vidora（现阶段推荐）** / **SenPlayer**（其他客户端暂未测试）添加地址：`http://<你的NAS-IP>:18097/regular/emby`（常规）、`/midnight/emby`（午夜）、`/AV/emby`（AV） |
| **给孩子看动画/科普** | 点击 Web 左下角 **`儿童模式`** → 选年龄档（`0-6` / `7-12` / `13+`）进入；想锁定退出/升龄，在「设置与维护 → 多用户与权限」设置 4~6 位家长 PIN 即可 |
| **导入高分儿童经典（不虚增已拥有数）** | 运行内置脚本 `scripts/seed_kids_classics.py --dry-run` 预演，确认后 `--apply` 通过 TMDB 实时核验导入 66 部全年龄经典并自动绑定「儿童殿堂精选」 |
| **用 AI 帮我挑今晚看什么** | 点击侧栏 **`AI 影视助手`**，直接说「帮我找几部 90 分钟内的治愈动画」或「整理一个适合周末刷的高分悬疑片单」 |
| **自定义 Emby 客户端侧边栏与封面** | 进入「设置与维护 → 映射设置」，拖拽调整合集/子片单顺序、改名或升为主映射，刷新客户端即时生效 |

---

## 从 v3.5.90 升级到 v3.6.3（安全迁移与防丢密钥必读）

> **核心原则**：**只换镜像，绝不删数据库与 `./data` 目录**；正式 `docker-compose.yml` 必须配置 `VL_SECRET_DIR=/data/secrets` 并挂载 `./data/secrets:/data/secrets`。

1. **升级前强校验与备份（强烈建议先执行）**
   ```bash
   chmod +x ./scripts/pre-upgrade-check.sh
   ./scripts/pre-upgrade-check.sh
   ```
   - 脚本会强制检查宿主机 `./data/secrets/provider-password.key` 是否存在（缺失时会**阻断重建**并给出从旧容器 `docker cp` 导出命令），自动校正目录权限 `700`、密钥文件权限 `600`，并一次性备份 PostgreSQL、`.env`、`docker-compose.yml` 与 `./data/secrets`。
   - 若旧版 v3.5.90 未挂载 `data/secrets`，请务必在停止/重建旧容器前先导出密钥：
     ```bash
     mkdir -p ./data/secrets && chmod 700 ./data/secrets
     docker cp vl-app:/data/secrets/provider-password.key ./data/secrets/provider-password.key
     chmod 600 ./data/secrets/provider-password.key
     ```
2. **更新编排并切换正式镜像**
   - 使用仓库根目录提供的正式 [`docker-compose.yml`](./docker-compose.yml)，确认包含：
     - `image: ghcr.io/theone-668/virtual-library:3.6.3`（或 `:latest`）
     - `VL_SECRET_DIR: /data/secrets` 与卷挂载 `./data/secrets:/data/secrets`
     - 若经独立反代容器访问，按需设置 `VL_TRUSTED_PROXY_CIDRS`（默认仅信任回环 `127.0.0.0/8,::1/128`，防公网伪造 `X-Forwarded-For`）。
   - 执行升级：
     ```bash
     docker compose pull && docker compose up -d
     ```
3. **如旧密钥已遗失**
   - v3.6.3 启动日志与设置页会明确提示 **「密钥丢失，需要重新填写 Emby API Key」**，不会伪装成空白未配置；在确认挂载 `./data/secrets:/data/secrets` 后重新填入保存，重启/重建容器均持久有效。

---

## 快速部署（Docker Compose）

### 环境要求
- Docker & Docker Compose v2
- PostgreSQL 18（随 Compose 一同编排）

### 构建与启动

```bash
# 1. 构建镜像
docker build -t virtual-library-rs:3.6.3 .

# 2. 准备环境变量与 compose（请按需修改数据库密码、VL_API_TOKEN 等）
docker compose up -d
```

服务默认监听容器内 `8000` 端口（生产建议映射如 `18097:8000`）。

### 健康检查

```bash
curl http://127.0.0.1:18097/api/v1/health
# {"db":true,"project":"Virtual Library","status":"ok","version":"3.6.3"}
```

---

## 仓库结构

```text
virtual-library-rs/
├── crates/
│   ├── vl-core/          # 配置、三空间枚举、Fernet 加密、SSRF 防护、播放票据、封面生成
│   ├── vl-domain/        # 领域策略（评分金字塔、观看状态机、AV 番号识别、缓存）
│   ├── vl-db/            # PostgreSQL 数据模型、儿童模式多国分级过滤、各表 Repository
│   ├── vl-connectors/    # Emby / AVDB / HTTP 客户端与熔断器
│   ├── vl-api-emby/      # 标准 Emby 协议层（Views/Items/Images/Playback/UserData）
│   ├── vl-api-web/       # Web 主域 API + 扩展域（AI 2.0/片单/评分/人物/备份/多用户/同步）
│   ├── vl-jobs/          # Emby / MoviePilot 主动同步与后台任务
│   └── vl-server/        # Axum HTTP 服务入口与空间前缀路由
├── frontend/             # Vue 3 + TypeScript + Vite Web UI
├── scripts/              # 辅助脚本（含 TMDB 核验版儿童经典导入脚本）
├── docs/                 # 协议与交接文档
├── static/               # 编译后的静态资源与字体
└── Dockerfile            # 多阶段构建镜像
```

---

## 开发与测试

```bash
# 后端工作区全量单元测试
cargo test --workspace

# 前端类型检查与生产构建
cd frontend && npx vue-tsc --noEmit && npm run build
```

---

## 安全与隐私说明
- 所有外部凭据（API Key、Token、密码）均通过 Fernet 加密或 PBKDF2-HMAC-SHA256 哈希保存，接口对外返回自动脱敏。
- 上游请求内置 SSRF 校验与重定向上限控制，严禁记录明文 Token。
- 儿童模式采用 Fail-Closed 策略：未知分级默认拦截，仅放行白名单与显式儿童标记内容。

---

## 版权与声明
本项目为个人自建媒体库管理与聚合工具，**不提供任何影视资源或盗版内容**。所有元数据与海报均由用户自行配置的合法接口（如 TMDB、自建 Emby 等）获取。
