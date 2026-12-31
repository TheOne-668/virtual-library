#!/usr/bin/env bash
# Virtual Library 升级前安全自检与备份脚本
# 用途：在切换/重建镜像前强制核查 data/secrets/provider-password.key 是否已持久化到宿主机，
#       防止旧容器未挂载 secrets 导致重建后密钥丢失、Emby API Key 密文无法解密。
set -euo pipefail

SECRETS_DIR="${VL_HOST_SECRETS_DIR:-./data/secrets}"
KEY_FILE="${SECRETS_DIR}/provider-password.key"
COMPOSE_FILE="${VL_COMPOSE_FILE:-./docker-compose.yml}"
ENV_FILE="${VL_ENV_FILE:-./.env}"
OLD_CONTAINER="${VL_OLD_CONTAINER:-vl-app}"
DB_CONTAINER="${VL_DB_CONTAINER:-vl-db}"
DB_USER="${POSTGRES_USER:-vlib}"
DB_NAME="${POSTGRES_DB:-virtual_library}"
BACKUP_ROOT="./backups/pre-upgrade-$(date +%Y%m%d-%H%M%S)"

echo "=== Virtual Library 升级前安全检查 ==="

# 1. 强校验 secrets 目录与主密钥文件存在性（缺失时直接阻止升级！）
if [[ ! -s "${KEY_FILE}" ]]; then
  echo ""
  echo "❌ [阻止升级] 未在宿主机找到持久化密钥文件：${KEY_FILE}"
  echo "   若直接重建容器，数据库内已加密的 Emby API Key 将因密钥丢失而无法解密！"
  echo ""
  echo "   👉 如果旧版容器（如 ${OLD_CONTAINER}）仍在运行，请先执行以下命令导出旧密钥："
  echo "      mkdir -p ${SECRETS_DIR} && chmod 700 ${SECRETS_DIR}"
  echo "      docker cp ${OLD_CONTAINER}:/data/secrets/provider-password.key ${KEY_FILE}"
  echo "      chmod 600 ${KEY_FILE}"
  echo ""
  echo "   👉 同时确认 ${COMPOSE_FILE} 中已添加："
  echo "      environment: VL_SECRET_DIR=/data/secrets"
  echo "      volumes:     - ./data/secrets:/data/secrets"
  echo ""
  echo "   如确认是全新部署或允许重填 Emby API Key，可传入 ALLOW_MISSING_SECRET=1 强制继续。"
  if [[ "${ALLOW_MISSING_SECRET:-0}" != "1" ]]; then
    exit 1
  fi
  echo "⚠️ 已设置 ALLOW_MISSING_SECRET=1，跳过密钥存在性阻断。"
else
  chmod 700 "${SECRETS_DIR}"
  chmod 600 "${KEY_FILE}"
  echo "✅ 密钥文件已就绪且权限合规（目录 700 / 文件 600）：${KEY_FILE}"
fi

# 2. 检查 compose 是否声明了 VL_SECRET_DIR 与 /data/secrets 挂载
if [[ -f "${COMPOSE_FILE}" ]]; then
  if ! grep -q "/data/secrets" "${COMPOSE_FILE}"; then
    echo "❌ [阻止升级] ${COMPOSE_FILE} 未发现 /data/secrets 挂载配置，请先补充后再升级！"
    exit 1
  fi
  echo "✅ compose 已包含 /data/secrets 挂载声明"
fi

# 3. 备份数据库、.env、compose 与 data/secrets
mkdir -p "${BACKUP_ROOT}"
[[ -f "${COMPOSE_FILE}" ]] && cp -a "${COMPOSE_FILE}" "${BACKUP_ROOT}/"
[[ -f "${ENV_FILE}" ]] && cp -a "${ENV_FILE}" "${BACKUP_ROOT}/"
[[ -d "${SECRETS_DIR}" ]] && cp -a "${SECRETS_DIR}" "${BACKUP_ROOT}/secrets" && chmod 700 "${BACKUP_ROOT}/secrets"
if command -v docker >/dev/null 2>&1 && docker ps --format '{{.Names}}' | grep -qx "${DB_CONTAINER}"; then
  echo "正在备份 PostgreSQL (${DB_CONTAINER}/${DB_NAME}) ..."
  docker exec "${DB_CONTAINER}" pg_dump -U "${DB_USER}" "${DB_NAME}" > "${BACKUP_ROOT}/db.sql"
  echo "✅ 数据库已备份：${BACKUP_ROOT}/db.sql"
else
  echo "⚠️ 未检测到运行中的数据库容器 ${DB_CONTAINER}，跳过自动 pg_dump（请手动确认数据库已备份）。"
fi

echo ""
echo "✅ 升级前自检与备份全部通过！备份目录：${BACKUP_ROOT}"
echo "   下一步：只替换镜像标签（不删数据库与 ./data），执行 docker compose pull && docker compose up -d"
