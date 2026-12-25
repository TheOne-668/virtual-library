#!/bin/sh
# Virtual Library 一键安装：自动生成 .env 密钥并启动三容器
set -e
cd "$(dirname "$0")"
if [ ! -f .env ]; then
  gen() { head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n'; }
  cat > .env <<EOF
VL_PORT=${VL_PORT:-18097}
VL_IMAGE=${VL_IMAGE:-ghcr.io/theone-668/virtual-library:latest}
TZ=${TZ:-Asia/Shanghai}
VL_DB_PASSWORD=$(gen)
VL_API_TOKEN=$(gen)
VL_EMBY_USERNAME=owner
VL_EMBY_PASSWORD=
VL_EMBY_SERVER_NAME=Virtual Library
EMBY_NEW_HOST=http://host.docker.internal:8096
EMBY_NEW_APIKEY=
MP_BASE_URL=http://host.docker.internal:3001
MP_API_TOKEN=
TMDB_API_KEY=
VL_TRAKT_CLIENT_ID=
HTTP_PROXY=
HTTPS_PROXY=
VL_SYNC_INTERVAL_HOURS=6
EOF
  chmod 600 .env
  echo "已生成 .env（随机数据库密码与 API Token，权限 600）"
fi
mkdir -p data/db data/posters data/backups data/secrets
# 容器以 uid 10001 运行，bind mount 目录须归它所有，否则海报缓存/备份写不进去
if ! chown -R 10001:10001 data/posters data/backups data/secrets 2>/dev/null; then
  if command -v sudo >/dev/null 2>&1 && sudo chown -R 10001:10001 data/posters data/backups data/secrets; then
    echo "已用 sudo 把 data/posters、data/backups 属主改为 10001"
  else
    echo "错误：无法把 data/posters、data/backups 属主改为容器用户 10001，海报将无法缓存。"
    echo "请手动执行后重跑本脚本： sudo chown -R 10001:10001 data/posters data/backups data/secrets"
    exit 1
  fi
fi
docker compose up -d
PORT=$(grep '^VL_PORT=' .env | cut -d= -f2)
echo ""
echo "Virtual Library 已启动。浏览器打开 http://<本机IP>:${PORT:-18097} 进入首次配置向导。"
echo "基本盘 Emby 与代理都可跳过，之后在设置页补。"
