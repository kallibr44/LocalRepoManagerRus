# syntax=docker/dockerfile:1
# Repo Manager — веб-менеджер зеркал deb/rpm в одном контейнере на Ubuntu 24.04.
# Состав: nginx (порт 80) + приложение FastAPI (127.0.0.1:8000) + PostgreSQL 16 + aptly.
#
# Сборка:  docker build -f docker/Dockerfile -t repo-manager:1.2.30 .
# Запуск:  docker compose up -d   (или см. docker/README.md)

FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    TZ=Etc/UTC

# ------------------------------------------------------------------
# Системные пакеты:
#   python3.12        — среда приложения (в noble по умолчанию 3.12)
#   dnf, dnf-plugins-core, createrepo-c, rpm — зеркала RPM (reposync, метаданные)
#   nginx             — роздача /repo/ и прокси к приложению
#   postgresql        — база данных приложения
#   supervisor        — запуск трёх служб в одном контейнере
#   xz-utils, bzip2, zstd — внешние упаковщики для aptly (индексы и contents)
# ------------------------------------------------------------------
RUN apt-get update && apt-get install -y --no-install-recommends \
        python3.12 \
        python3.12-venv \
        dnf \
        dnf-plugins-core \
        createrepo-c \
        rpm \
        curl \
        ca-certificates \
        rsync \
        nginx \
        postgresql \
        supervisor \
        openssl \
        tzdata \
        procps \
        xz-utils \
        bzip2 \
        zstd \
    && rm -rf /var/lib/apt/lists/* \
    # дефолтный сайт Ubuntu занимает 80 порт — убираем
    && rm -f /etc/nginx/sites-enabled/default \
    # кластер, созданный пакетом при установке, удаляем:
    # его данные попадут в том; при первом старте entrypoint создаст кластер заново
    && (pg_dropcluster 16 main --stop 2>/dev/null || true) \
    && rm -rf /var/lib/postgresql/16 /etc/postgresql/16

# ------------------------------------------------------------------
# Python-окружение приложения
# ------------------------------------------------------------------
RUN python3.12 -m venv /opt/repo-manager/venv
ENV PATH="/opt/repo-manager/venv/bin:${PATH}"

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt \
    && rm -f /tmp/requirements.txt

# ------------------------------------------------------------------
# Код приложения (раскладка как в оригинале: VERSION рядом с app/)
# ------------------------------------------------------------------
WORKDIR /opt/repo-manager
COPY app/ /opt/repo-manager/app/
COPY VERSION /opt/repo-manager/VERSION

# ------------------------------------------------------------------
# aptly (статический бинарник из репозитория, linux/amd64)
# ------------------------------------------------------------------
COPY bin/aptly /usr/local/bin/aptly
RUN chmod 0755 /usr/local/bin/aptly \
    && ln -s /usr/local/bin/aptly /usr/bin/aptly \
    && aptly version

# ------------------------------------------------------------------
# Конфигурация
# ------------------------------------------------------------------
# nginx: тот же конфиг, что и для «железной» установки (scripts/)
COPY scripts/nginx-repo-manager.conf /etc/nginx/conf.d/repo-manager.conf
COPY docker/supervisord.conf /etc/supervisord.conf
COPY docker/entrypoint.sh /entrypoint.sh

# CRLF недопустим в bash-скриптах и INI-конфиге supervisor
RUN sed -i 's/\r$//' /entrypoint.sh /etc/supervisord.conf \
    && chmod 0755 /entrypoint.sh

# Флаг Docker-сборки: скрывает «Настройки → Обновление» в интерфейсе
ENV RM_DOCKER=1

VOLUME ["/var/lib/repo-manager", "/var/lib/postgresql"]
EXPOSE 80

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/health || exit 1

ENTRYPOINT ["/entrypoint.sh"]
