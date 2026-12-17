#!/bin/bash
# Entrypoint Repo Manager (Docker, Ubuntu 24.04).
# Готовит каталоги, api-allow.conf, кластер PostgreSQL и запускает supervisor
# (postgres + nginx + uvicorn в одном контейнере).
set -euo pipefail

STORAGE_ROOT="${STORAGE_ROOT:-/var/lib/repo-manager}"
POSTGRES_USER="${POSTGRES_USER:-repoman}"
POSTGRES_PASSWORD="${POSTGRES_PASSWORD:-changeme}"
POSTGRES_DB="${POSTGRES_DB:-repo_manager}"
API_ALLOW="${API_ALLOW:-127.0.0.1,172.16.0.0/12}"
PG_VERSION="${PG_VERSION:-16}"

log() { echo "[entrypoint] $*"; }

# ------------------------------------------------------------------ TZ
if [ -n "${TZ:-}" ] && [ -e "/usr/share/zoneinfo/${TZ}" ]; then
    ln -snf "/usr/share/zoneinfo/${TZ}" /etc/localtime
    echo "${TZ}" > /etc/timezone
    log "Часовой пояс: ${TZ}"
fi

# ------------------------------------------------------ конфиг aptly
# Генерируется при каждом старте из STORAGE_ROOT (это служебный конфиг,
# пользовательские настройки aptly живут в БД и каталогах хранилища).
cat > /etc/aptly.conf << APTEOF
{
  "rootDir": "${STORAGE_ROOT}/aptly",
  "downloadConcurrency": 4,
  "downloadSpeedLimit": 0,
  "architectures": [],
  "dependencyFollowSuggests": false,
  "dependencyFollowRecommends": false,
  "dependencyFollowAllVariants": false,
  "dependencyFollowSource": false,
  "gpgDisableSign": true,
  "gpgDisableVerify": true,
  "downloadSourcePackages": false,
  "skipLegacyPool": true,
  "ppaDistributorID": "ubuntu",
  "ppaCodename": "",
  "skipContentsPublishing": false,
  "FileSystemPublishEndpoints": {
    "default": {
      "rootDir": "${STORAGE_ROOT}/public",
      "linkMethod": "hardlink"
    }
  }
}
APTEOF

# ------------------------------------------------- каталоги хранилища
mkdir -p "${STORAGE_ROOT}"/{mirrors,local,uploads,logs,public,aptly,cache,tmp}
mkdir -p "${STORAGE_ROOT}"/mirrors/rpm "${STORAGE_ROOT}"/mirrors/deb "${STORAGE_ROOT}"/tmp/dnf
mkdir -p "${STORAGE_ROOT}"/updates  # каталог загрузки обновлений (в Docker не используется)

# --------------------------------------------- api-allow.conf (не затирается)
# Кто может открывать интерфейс и /api/. В Docker запросы к nginx приходят
# с адреса docker-бриджа, поэтому по умолчанию пущены 127.0.0.1 и 172.16.0.0/12.
# Файл создаётся только при первом старте; дальше редактируется вручную.
ALLOW_FILE="${STORAGE_ROOT}/api-allow.conf"
if [ ! -f "${ALLOW_FILE}" ]; then
    {
        echo "# Создан при первом старте из переменной API_ALLOW. Обновлением не затирается."
        echo "# Каталоги /repo/ и /cache/ этим файлом не ограничиваются."
        echo "allow 127.0.0.1;"
        IFS=',' read -ra _cidrs <<< "${API_ALLOW}"
        for _c in "${_cidrs[@]}"; do
            _c="$(echo "${_c}" | tr -d '[:space:]')"
            [ -n "${_c}" ] && echo "allow ${_c};"
        done
        echo "deny all;"
    } > "${ALLOW_FILE}"
    log "Создан ${ALLOW_FILE} (API_ALLOW=${API_ALLOW})"
fi

# ------------------------------------------------------ PostgreSQL: кластер
# ВАЖНО: /etc/postgresql — в файловой системе контейнера и при пересоздании
# контейнера пропадает. Поэтому конфиг кластера хранится в томе данных
# (/var/lib/postgresql/<ver>/etc) и восстанавливается при каждом старте.
PGBASE="/var/lib/postgresql/${PG_VERSION}"
PGDATA="${PGBASE}/main"
PGCONF="/etc/postgresql/${PG_VERSION}/main/postgresql.conf"

if [ ! -s "${PGDATA}/PG_VERSION" ]; then
    # первый старт: создаём кластер (данные + конфиг), конфиг сохраняем в том
    log "Инициализация кластера PostgreSQL ${PG_VERSION}/main"
    mkdir -p "${PGBASE}"
    chown -R postgres:postgres "${PGBASE}"
    rm -rf "/etc/postgresql/${PG_VERSION}"
    pg_createcluster "${PG_VERSION}" main -- \
        --encoding=UTF8 --locale=C.UTF-8 \
        --auth-host=scram-sha-256 --auth-local=peer
    mkdir -p "${PGBASE}/etc"
    cp -a "/etc/postgresql/${PG_VERSION}" "${PGBASE}/etc/${PG_VERSION}"
else
    # последующие старты: восстанавливаем конфиг из тома
    if [ -d "${PGBASE}/etc/${PG_VERSION}" ]; then
        rm -rf "/etc/postgresql/${PG_VERSION}"
        mkdir -p /etc/postgresql
        cp -a "${PGBASE}/etc/${PG_VERSION}" /etc/postgresql/
    elif [ ! -d "/etc/postgresql/${PG_VERSION}/main" ]; then
        # данные есть, сохранённого конфига нет (конфиг остался в ФС прежнего
        # контейнера). pg_createcluster умеет перенастроить существующий кластер,
        # но требует, чтобы postgresql.conf/pg_hba.conf/pg_ident.conf лежали в
        # каталоге данных (опции --force в postgresql-common нет!). Генерируем
        # эти файлы временным кластером и возвращаем их в каталог данных.
        log "Конфиг кластера PostgreSQL отсутствует — пересоздаю (данные сохраняются)"
        rm -rf "/etc/postgresql/${PG_VERSION}"
        mkdir -p /etc/postgresql
        TMPDATADIR="/tmp/pg-regen-${PG_VERSION}"
        rm -rf "${TMPDATADIR}" "/etc/postgresql/${PG_VERSION}/regen"
        pg_createcluster "${PG_VERSION}" regen --datadir="${TMPDATADIR}" --port=5432 -- \
            --encoding=UTF8 --locale=C.UTF-8 \
            --auth-host=scram-sha-256 --auth-local=peer
        for f in postgresql.conf pg_hba.conf pg_ident.conf; do
            cp -a "/etc/postgresql/${PG_VERSION}/regen/${f}" "${PGDATA}/${f}"
        done
        rm -rf "${TMPDATADIR}" "/etc/postgresql/${PG_VERSION}/regen"
        pg_createcluster "${PG_VERSION}" main -- \
            --encoding=UTF8 --locale=C.UTF-8 \
            --auth-host=scram-sha-256 --auth-local=peer
        mkdir -p "${PGBASE}/etc"
        cp -a "/etc/postgresql/${PG_VERSION}" "${PGBASE}/etc/${PG_VERSION}"
    fi
fi
# каталог для unix-сокета и статистики (в контейнере без systemd его нет)
mkdir -p /var/run/postgresql
chown postgres:postgres /var/run/postgresql

# --------------------------------------- PostgreSQL: роль и база (идемпотентно)
pg_ctlcluster "${PG_VERSION}" main start
for _i in $(seq 1 30); do
    if su postgres -c "pg_isready -q" 2>/dev/null; then break; fi
    [ "${_i}" = "30" ] && { log "PostgreSQL не поднялся за 30 секунд"; pg_ctlcluster "${PG_VERSION}" main stop || true; exit 1; }
    sleep 1
done

_pw_esc="$(printf '%s' "${POSTGRES_PASSWORD}" | sed "s/'/''/g")"
if ! su postgres -c "psql -tAc \"SELECT 1 FROM pg_roles WHERE rolname='${POSTGRES_USER}'\"" 2>/dev/null | grep -q 1; then
    log "Создание роли ${POSTGRES_USER}"
    su postgres -c "psql -qc \"CREATE USER \\\"${POSTGRES_USER}\\\" WITH PASSWORD '${_pw_esc}'\""
fi
if ! su postgres -c "psql -tAc \"SELECT 1 FROM pg_database WHERE datname='${POSTGRES_DB}'\"" 2>/dev/null | grep -q 1; then
    log "Создание базы ${POSTGRES_DB}"
    su postgres -c "psql -qc \"CREATE DATABASE \\\"${POSTGRES_DB}\\\" OWNER \\\"${POSTGRES_USER}\\\"\""
    su postgres -c "psql -d ${POSTGRES_DB} -qc \"GRANT ALL ON SCHEMA public TO \\\"${POSTGRES_USER}\\\"\"" 2>/dev/null || true
fi

# Останавливаем временный сервер: постоянно его запустит supervisor.
pg_ctlcluster "${PG_VERSION}" main stop

# ------------------------------------------------------------------ запуск
log "Запуск supervisor (postgres, nginx, приложение)"
exec /usr/bin/supervisord -c /etc/supervisord.conf
