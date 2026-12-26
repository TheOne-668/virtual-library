[中文](README.md) | [English](README.en.md)

![Virtual Library 架构图](docs/images/architecture.jpg)

## Virtual Library｜项目特色

不只是一个虚拟媒体库，更是一套独立、持久、可扩展的个人影视资源资产管理系统。

Virtual Library 以资源资产为核心，将分散在不同 Emby 服务器和媒体库中的影视资源统一登记、聚合和管理。它不存储、不搬运媒体文件，而是建立一套独立的影视资源账本，让资源管理不再受单一服务器和目录结构限制。

### 核心特色

1. **存算分离，零额外媒体存储**：媒体文件仍由 Emby 等原有系统管理，Virtual Library 只记录资源信息和访问入口，不增加媒体存储容量负担。
2. **多库聚合，跨服务器统一管理**：打通多个 Emby 服务器和媒体库，将分散的电影、剧集及不同版本统一汇总。
3. **自动归类，智能整理资源**：结合资源分类规则，对收藏资源进行二次整理和归类。
4. **资产独立，数据长期沉淀**：收藏、分类及资源记录独立于 Emby 保存，配合定期备份降低数据丢失风险。
5. **虚拟管理，不破坏原有结构**：不调整原有媒体目录，不搬运、不重复存储文件。
6. **多版本管理，完整保留资源入口**：同一部作品可关联不同服务器、不同画质和不同版本的资源。
7. **历史留存，资源变化可追溯**：资源暂时不可用或从源端消失，历史记录仍保留。

### 产品架构

* **Vidora**：个人影视中心——负责收藏、片单、评分、观看记录和用户体验。
* **Virtual Library**：虚拟资源账本——负责作品身份、资源聚合、多版本管理和资产沉淀。
* **Emby / MoviePilot / 其他来源**：资源接入层——负责媒体资源提供与订阅获取。

### 核心理念

**文件归 Emby 管，资源资产归 Virtual Library 管，个人影视体验归 Vidora 管。**

---

把你的 Emby 媒体库登记成一座虚拟影视库：只记 ID 与元信息、不存文件，单向同步只增不减，再以标准 Emby 协议映射给 Vidora / SenPlayer / Infuse 等播放器。支持多服聚合、智能片单、观看历史、待观看/观看中、午夜剧场与 AV 独立空间隔离、MoviePilot 订阅中心、Trakt 同步、多用户三级权限、一级横版/二级竖版封面、虚拟 Emby 服看板，管理台内置「系统规则图解」说明系统规则与玩法。当前版本 v3.5.11。

> 开源软件，GPL-3.0 许可（见 [LICENSE](LICENSE)）。全部功能可用，无激活、无试用期、无功能降级。

![Virtual Library 设计理念、终极效果与规则图解](docs/images/guide-overview.png)

## 快速开始

需要 Docker 与 Docker Compose v2。两种方式任选：

### 方式一：拉取预构建镜像

```bash
git clone https://github.com/TheOne-668/virtual-library.git
cd virtual-library
./install.sh
```

`install.sh` 会自动生成 `.env`（随机数据库密码与 API Token，权限 600）并启动三个容器：`vl-db`（PostgreSQL）、`vl-app`（管理台 + Emby 虚拟服）、`vl-worker`（定时同步与备份），镜像为 `ghcr.io/theone-668/virtual-library:latest`。

也可以手动：复制 `.env.example` 为 `.env` 填好密钥后 `docker compose pull && docker compose up -d`。

### 方式二：源码构建

```bash
git clone https://github.com/TheOne-668/virtual-library.git
cd virtual-library
./install.sh   # 先生成 .env 并启动（之后改源码用下面一行重建）
docker compose up -d --build
```

`docker-compose.yml` 里 `vl-app` / `vl-worker` 同时声明了 `image` 与 `build: ./backend`：`pull` 走预构建镜像，`--build` 用本地源码构建并打上同一镜像名。Vue 3 前端源码在 `frontend/`，改前端后先 `cd frontend && npm ci && npm run build`（产物写入 `backend/app/static/v3`），再 `docker compose up -d --build`。

启动后浏览器打开 `http://<本机IP>:18097`，自动进入**首次配置向导**（九步）：

1. 部署检查（密钥已自动生成）
2. 网络代理（可选，可跳过；TMDB/海报/Trakt 外网走代理，填了测试连通并立即保存生效）
3. 连接基本盘 Emby（可选，可跳过：地址 + API Key，点测试连通保存）
4. 连接 MoviePilot（可选，可跳过）
5. TMDB API Key（可选，可跳过）
6. Trakt 授权（可选，可跳过；需自备 Trakt 应用 Client ID）
7. 媒体库映射（默认一级 12 项，可直接继续）
8. 首次同步（进度可见，可后台继续）
9. 完成页（播放器挂载地址）

跳过的项之后在管理台「同步与配置」随时补。填错会当场提示原因，不会保存错误配置。

**基本盘说明**：开源版不内置任何影视元信息快照，新装为空库；配置基本盘 Emby 后同步你的库构成基本盘。不填基本盘/代理的影响：海报墙与资源信息获取不完整（无自有 Emby 资源线路、TMDB/海报外网可能不通），向导会当场提示，之后随时补填。代码保留可选初始源快照支持：把自制快照放到 `backend/app/data/initial_snapshot.json.gz`（或用环境变量 `VL_INITIAL_SNAPSHOT` 指定路径）后空库首启会自动导入；文件缺失不影响启动。

## 播放器挂载

三个独立空间各一个 Emby 虚拟库地址（常规 / 午夜 / AV 硬隔离，旧 /full 全库入口已取消），在播放器里各加一个服务器：

| 模式 | 地址 |
|---|---|
| 常规（隐藏午夜） | `http://<本机IP>:18097/regular` |
| AV 独立空间 | `http://<本机IP>:18097/AV` |
| 午夜剧场 | `http://<本机IP>:18097/midnight` |

用户名默认 `owner`（向导里可改），密码默认留空（内网免密，可在向导或设置页设置）。

**安全提醒：请勿把本服务直接暴露到公网。** 需要外网访问请走 Tailscale / WireGuard 等 VPN，或在反向代理上加鉴权。详见 [SECURITY.md](SECURITY.md)。

## 配置说明

- 端口：改 `.env` 的 `VL_PORT`（默认 18097），重启生效。
- 数据持久化：`./data/db`（数据库）、`./data/posters`（海报缓存）、`./data/backups`（自动备份快照）。
- 同步间隔默认 6 小时、MoviePilot 订阅同步默认 60 分钟、排序默认混合推荐、午夜默认常规隔离，均可在管理台调整。
- 代理：出站请求（TMDB / Trakt / 海报）如需代理，在设置页填 HTTP/HTTPS 代理。
- 挂载指南地址：环境变量 `VL_MOUNT_LAN_HOST` / `VL_MOUNT_TAILSCALE_HOST`（主机:端口）或管理台「同步与配置」里填，默认留空（指南用当前访问地址）。

## 升级

预构建镜像：

```bash
docker compose pull
docker compose up -d
```

源码构建：`git pull && docker compose up -d --build`。

数据在 `./data` 卷里，升级不丢。升级前建议先在管理台「防灾备份」手动跑一次备份。

## 备份与恢复

- 自动备份默认开启：每 24 小时一份 JSONL 资产快照，保留 3 份，存 `./data/backups`。
- 恢复：管理台备份卡片选择快照恢复（只增不减合并，不删除现有作品）。
- 整机迁移：停容器后打包整个目录（含 `.env` 与 `data/`）到新机，`docker compose up -d` 即可。

## 开发与测试

```bash
# 隔离容器里跑全量测试（conftest 把数据库指向临时 sqlite，不碰真实库）
docker run --rm -v "$PWD:/src" -w /src/backend python:3.12-slim \
  sh -c "pip install -q -r requirements.txt && cd /src && PYTHONPATH=backend python -m pytest tests -q"
```

贡献方式见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 常见问题

- **向导里 Emby 连不上**：确认地址在容器内可达。Emby 与本服务同机时用 `http://host.docker.internal:8096`；不同机用局域网 IP。API Key 在 Emby 后台 → 高级 → API 密钥新建。
- **播放器加不上服务器**：确认地址带模式后缀（/regular 等）、用户名与向导设置一致、防火墙放行端口。
- **海报不显示**：多为 TMDB 未配置或出站网络不通，设置页补 TMDB Key 或代理后等下轮补全。
- **改了 .env 不生效**：`docker compose up -d` 重建容器；数据库密码改动需与已有数据卷一致，勿随意改。

## v3.5.11 更新要点

- 旧版数据卷直升自动补列：v2.6.4 等旧库升级时自动补齐新表新列，不再因缺列启动失败。

- AV 收藏自动订阅：AV 作品收藏时库里没资源，自动加入 AVDB 订阅（已订不重复、取消收藏不连带取消，失败明确提示）；AV 评分（JavDB）全站显示与排序，订阅卡、看板双评分（公众/JavDB + 个人）并排。

- 全新 VL 紫蓝渐变圆形 logo：侧边栏、登录页、favicon 与触摸图标统一换新，小尺寸裁切适配。
- 三空间硬隔离定型：常规 `/regular`、午夜 `/midnight`、AV `/AV` 独立入口，旧 `/full` 全库混排取消；AV 看板只显示主映射媒体库。
- Vidora 映射修复：一级主映射文件夹成员与详情恢复，墓碑作品不再计入文件夹计数；上游取流补 Emby UserId，播放流恢复。
- 女优收藏卡等高：无作品展示时卡片高度与有作品时保持统一。
- Vue 3 + TypeScript 管理台为默认前端，旧版单文件前端保留在 `/legacy`。

## 第三方组件

- 字体：封面生成使用 Noto CJK 字体（SIL Open Font License 1.1）；Docker 镜像构建时通过 Debian `fonts-noto-cjk` 包安装，源码仓库不内置字体文件。本地开发如需指定字体，可把 `NotoSansSC.ttf` 放到 `backend/app/static/fonts/`（已被 `.gitignore` 忽略）。
- Python 依赖见 `backend/requirements.txt`，各归其原许可。
- TMDB / Trakt / MoviePilot / Emby 为第三方服务，元数据与接口使用须遵守各自条款；本项目与它们无隶属关系。

## 许可

Copyright (C) TheOne and contributors.

本项目以 GNU General Public License v3.0 开源，见 [LICENSE](LICENSE)。
