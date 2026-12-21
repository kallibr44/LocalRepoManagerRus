# Repo Manager в Docker (Ubuntu 24.04)

Адаптация [LocalRepoManagerRus](https://github.com/MrKus1/LocalRepoManagerRus) для запуска
на Ubuntu в Docker. Всё в одном контейнере: **nginx** (порт 80) + **FastAPI-приложение**
(127.0.0.1:8000) + **PostgreSQL 16** + **aptly** + инструменты RPM (`dnf reposync`, `createrepo_c`).

Функциональность как у оригинала: зеркала RPM и DEB, свои локальные репозитории,
кэш по запросу, расписания sync в cron, прокси, очистка кэша, импорт/экспорт списка зеркал.
Несколько компонентов DEB — под капотом отдельные aptly-зеркала (по одному на компоненту),
публикация при этом одна.

Отличие от «железной» установки: обновление из интерфейса отключено (код жив в образе —
обновление = собрать/pull новый образ), вместо systemd — supervisor.

## Требования

- Docker Engine 20+ и Docker Compose (или просто `docker run`);
- **x86_64** (бинарник aptly в репозитории — amd64);
- много места на диске под том с зеркалами (полный Debian — сотни гигабайт).

## Быстрый старт

```bash
# 1. Настройки
cp docker/.env.example .env
nano .env   # минимум: POSTGRES_PASSWORD и API_ALLOW

# 2. Сборка и запуск
docker compose up -d --build

# 3. Проверка
curl -s http://127.0.0.1:8000/health
```

Веб-интерфейс: `http://IP-сервера/`. Клиентские репозитории: `http://IP-сервера/repo/rpm/...`
и `http://IP-сервера/repo/deb/...` — как в оригинале, см. корневой README.md.

Если 80 порт на хосте занят — поменяйте в `docker-compose.yml` маппинг, например `"8080:80"`.

## Без compose (чистый docker)

```bash
docker build -f docker/Dockerfile -t repo-manager:1.2.32 .

docker run -d --name repo-manager \
  --restart unless-stopped \
  -p 80:80 \
  -e POSTGRES_PASSWORD='свой-пароль' \
  -e API_ALLOW='192.168.3.0/24,172.16.0.0/12' \
  -e TZ='Europe/Moscow' \
  -v repo-manager-data:/var/lib/repo-manager \
  -v repo-manager-pg:/var/lib/postgresql \
  repo-manager:1.2.32
```

## Переменные окружения

| Переменная | По умолчанию | Назначение |
|---|---|---|
| `POSTGRES_PASSWORD` | `changeme` | пароль пользователя БД (задайте свой!) |
| `POSTGRES_USER` | `repoman` | пользователь БД |
| `POSTGRES_DB` | `repo_manager` | имя базы |
| `API_ALLOW` | `127.0.0.1,172.16.0.0/12` | кто может открывать UI и `/api/` |
| `TZ` | `Etc/UTC` | часовой пояс для cron-планировщика |
| `DEBUG` | `false` | режим отладки (echo SQL) |

Остальные переменные оригинала (`STORAGE_ROOT` и пр.) — см. `.env.example` в корне.
**`STORAGE_ROOT` в Docker не меняйте**: nginx-конфиг и aptly рассчитаны на `/var/lib/repo-manager`.

### Про API_ALLOW — важно

В оригинале интерфейс пускали только с `127.0.0.1` и `192.168.3.0/24`. В Docker запросы
к nginx приходят с адреса docker-бриджа (обычно `172.17.0.1`), поэтому по умолчанию
в список добавлена подсеть `172.16.0.0/12`. **Сузьте его под свою сеть** через `API_ALLOW`.
Файл `/var/lib/repo-manager/api-allow.conf` создаётся при первом старте и больше не
перезаписывается — его можно править вручную (потом `docker exec repo-manager nginx -s reload`).

## Хранилище и том

| Путь в контейнере | Том | Что лежит |
|---|---|---|
| `/var/lib/repo-manager` | `repo-manager-data` | зеркала, публикации, кэш, логи, `api-allow.conf`, настройки |
| `/var/lib/postgresql` | `repo-manager-pg` | данные PostgreSQL |

Оба пути должны быть на **одном томе/разделе** для данных и на диске с большим запасом —
зеркала занимают сотни гигабайт.

### Резервное копирование

```bash
# база
docker exec repo-manager pg_dumpall -U postgres > backup-$(date +%F).sql
# настройки и список зеркал (БД не включает файлы пакетов)
docker run --rm -v repo-manager-data:/data -v $(pwd):/backup alpine \
  tar czf /backup/rm-settings.tar.gz -C /data . --exclude=mirrors --exclude=cache --exclude=public
```

Файлы самих зеркал обычно не бэкапят — их можно заново синхронизировать.

## Обновление

1. На машине с интернетом: `git pull` (или obtain новых исходников), затем
   `docker compose build && docker compose up -d`.
2. Томы с данными не трогаются: зеркала, база и настройки сохраняются.
3. Кнопка «Настройки → Обновление» в интерфейсе скрыта (в Docker-сборке API обновления
   отвечает 403).

## Структура

```
docker/Dockerfile        — образ ubuntu:24.04 + все службы
docker/entrypoint.sh     — каталоги, api-allow.conf, aptly.conf, кластер PostgreSQL
docker/supervisord.conf  — postgres + nginx + uvicorn в одном контейнере
docker-compose.yml       — запуск, тома, переменные
docker/.env.example      — шаблон настроек
```

Патчи к коду приложения (минимальные, только для Docker):

- `app/main.py` — флаг `DOCKER_MODE` (`RM_DOCKER=1`), переменная `hide_update` в шаблоны;
- `app/templates/_nav.html`, `app/templates/_shell.html` — скрытие пункта и окна «Обновление»;
- `app/api/update.py` — 403 на все эндпоинты `/api/update/*` в Docker-режиме.

Вне Docker-режима (`RM_DOCKER` не задан) поведение приложения полностью как в оригинале.

## Диагностика

```bash
docker compose logs -f repo-manager        # логи всех трёх служб
docker exec repo-manager supervisorctl status
curl -s http://127.0.0.1:8000/health       # БД,aptly,nginx,свободное место
```

Если контейнер перезапускается по healthcheck — смотрите `docker compose logs`:
чаще всего причина — недоступна база (посмотрите лог `postgres`) или не хватило места на томе.
