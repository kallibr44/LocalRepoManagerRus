# PLAN — DEB-зеркала с несколькими компонентами (per-component aptly)

Статус: **план утверждён, реализация не начата**. Документ для новой сессии.
Дата: 2026-12-18. Версия проекта на момент плана: 1.2.30.

## Задача

Зеркало DEB с несколькими компонентами (например `ubuntu26`: `main,multiverse,restricted,universe`)
после sync публикуется только с компонентом `main`: все пакеты (75 328 = сумма всех четырёх
компонент) лежат в одном индексе `main`, в `dists/resolute/` и `pool/` только `main/`,
в Release `Components: main`.

Пример на сервере: `http://repo-mirror.home.dom/repo/deb/ubuntu26/` (192.168.1.13).
Зеркала в БД сервера: `Ubuntu24` (id=1, noble, 4 компонента, ещё не sync), `ubuntu26` (id=2, resolute, sync прошёл, 165 ГБ, баг).

## Диагноз (подтверждено стендом, НЕ гипотеза)

Одно зеркало aptly с несколькими компонентами **всегда сливается в первый компонент** —
это документированное ограничение aptly (https://aptly.info/doc/feature/multi-component):

> "By default, aptly mirrors all components from remote repository and merges them into one
> 'single component'. If we'd like to preserve package split by components, individual mirrors
> should be created for each component."

Текущий код (`app/services/deb.py::create_mirror`) создаёт ОДНО зеркало aptly
`aptly mirror create -architectures=... name url dist comp1 comp2 ...` — aptly такое зеркало
хранит как моно-компонентный список и при публикации сваливает всё в `main`.

Фичу «несколько компонентов в одном зеркале» (1.2.30) нельзя реализовать одним зеркалом aptly.
Правильно: **отдельное зеркало aptly на каждую компоненту + публикация всех снимков одной командой**.

## Подтверждённое поведение aptly 1.5.0 (стенды в `.benches/`, запуск через repo-manager:1.2.30)

1. `.benches/.tmp-aptly-test.sh` — сценарии A/B:
   - A (одно зеркало `main extra`): публикация = только `main`, все пакеты в его индексе. БАГ.
   - B (зеркала `m-main`, `m-extra` + `publish snapshot -component=main,extra -distribution=stable snap-main snap-extra filesystem:default:pubB`):
     `dists/stable/{main,extra}`, `pool/{main,extra}`, `Components: main extra`, пакеты по своим компонентам.
   - C (те же снимки, но `-component=extra,main`): компоненты перепутаны →
     **aptly сопоставляет снимки с компонентами ПОЗИЦИОННО: i-й снимок → i-я компонента**.
2. `.benches/.tmp-pool-test.sh` — **пул переиспользуется**: новое зеркало тех же пакетов
   качает только индексы, .deb не перекачивает (hardlink из общего пула).
   Значит миграция 165 ГБ на сервере не потребует перекачки.
3. `.benches/.tmp-pubsw-test.sh` — обновление опубликованного мультимонпонентного зеркала:
   - `publish update` НЕ работает для снимков (`not a local repository publish`);
   - `publish switch -component=<comp> <dist> <prefix> <snapshot>` работает ПОШТУЧНО на компоненту,
     остальные компоненты не трогаются;
   - первая публикация: `publish snapshot -component=c1,..,cn -distribution=<dist> <snap1>..<snapN> <prefix>`;
   - `publish switch` принимает ОДИН снимок за вызов (поэтому на компоненту — отдельный вызов).
4. Release в корне отсутствует — это НОРМАЛЬНО для aptly (`dists/<suite>/Release`), не чинить.
   Клиентская строка из приложения на это рассчитана.

## План реализации

### 1. `app/guards.py` — хелперы (чистые функции)

```python
COMP_MIRROR_SEP = "--"

def _safe_name_part(value):  # [^A-Za-z0-9._-] -> "_"
def component_mirror_plan(name, components) -> list[tuple[str, str]]:
    # [(aptly_mirror_name, component)]
    # 1 компонента  -> [(name, comp)]            (обратная совместимость)
    # несколько     -> [(f"{name}--{safe(c)}", c) for c in comps]
def base_app_name(aptly_mirror_name) -> str:      # "ubuntu26--main" -> "ubuntu26"
```

### 2. `app/services/deb.py`

- `create_mirror(name, url, dist, components, arch)` — реконсиляция + создание:
  - план = `component_mirror_plan`; existing = `list_mirrors()`;
  - удалить зеркала с `base_app_name(m) == name`, которых нет в плане (legacy-слитое `name`,
    лишние `name--*` при смене набора) — через `mirror drop -force` (при ошибке про publish —
    снять публикацию и повторить, как сейчас в `reconfigure`);
  - для каждого планового: есть и совпадает (`aptly_show_mismatch`) → «подхвачено»;
    есть и не совпадает / нет → `mirror create -architectures=... <mirror_name> <url> <dist> <comp>`;
  - частичный сбой → откатить созданные.
- `reconfigure(...)` — сравнивать СТАРЫЙ и НОВЫЙ план по именам зеркал (+ дистрибутив):
  планы различаются → снести старые зеркала плана и создать новые; иначе `mirror edit`
  url/arch для каждого plan-зеркала.
- `update_mirror(name, components)` — `mirror update` для каждого зеркала плана (последовательно).
- `publish_mirror(name, dist, arch, components)` — НОВОЕ:
  - снимок на каждое зеркало плана: `snapshot create <mirror_name>-<ts> from mirror <mirror_name>`;
  - если публикации нет → `publish snapshot <arch-flag> -component=<c1,..,cn> -distribution=<dist> <snap1>..<snapN> filesystem:default:<name>`
    (порядок снимков = порядок компонентов!);
  - если публикация есть и набор компонентов совпадает → поштучно
    `publish switch <arch-flag> -component=<ci> <dist> filesystem:default:<name> <snap_i>`;
  - если публикация есть, но набор компонентов ≠ плану (миграция слитого зеркала) или switch
    падает с ошибкой про компонент → `publish drop` + свежая `publish snapshot` полным набором;
  - сохран существующую логику «published» через `list_publishes()` и очистку каталога без Release.
- `forget_mirror(name, dist, components=None)` / `drop_mirror(...)` — сносить ВСЕ зеркала плана,
  их снимки (`<mirror_name>-*`), публикацию `filesystem:default:<name>`; для single-component
  поведение как сейчас.
- `drop_orphans(keep)` — зеркало aptly `m` считается сиротой, только если `base_app_name(m) not in keep`
  (иначе `name--comp` активного зеркала будет удалено). Каталоги public/mirrors — по-прежнему по base-имени.
- `list_publishes()` не менять (публикация одна на приложение-зеркало).
- `estimate` не менять (уже работает по компонентам).

### 3. Вызывающий код

- `app/api/sync.py::_run_sync_body` (deb-ветка):
  - читать `components = mirror.components`;
  - перед update вызывать реконсиляцию (`create_mirror(...)` идемпотентен) — это авто-миграция
    старых зеркал при обычном sync;
  - передать `components` в `update_mirror` и `publish_mirror`.
- `app/api/mirrors.py`:
  - `delete_mirror` / `bulk_delete`: передавать `components` в `drop_mirror`;
  - `mirror_contents` (deb): опрашивать `mirror show -with-packages` для каждого зеркала плана,
    объединять списки пакетов (total/пагинация по объединению);
  - `create_mirror`/`import`/`client_file`/`client_check` — без изменений (компоненты уже передаются,
    sources.list и URL Release корректны).
- `app/services/rpm.py` не трогать.

### 4. Миграция на сервере (ubuntu26, 165 ГБ)

Автоматическая при следующем sync после деплоя:
1. реконсиляция создаст `ubuntu26--main/--multiverse/--restricted/--universe`;
2. старое слитое зеркало `ubuntu26` будет снято (пул не чистится);
3. `mirror update` скачает только индексы, .deb возьмёт из пула (проверено);
4. публикация `filesystem:default:ubuntu26` пересоздаётся с 4 компонентами
   (текущая однокомпонентная — сначала `publish drop`).
Ожидаемый результат: `dists/resolute/{main,multiverse,restricted,multiverse}/`,
`pool/{main,multiverse,restricted,multiverse}/`, `Components: main multiverse restricted universe`.
Проверка: `curl .../dists/resolute/Release | grep Components`, клиентская строка из UI.

### 5. Тесты

- Новые юнит-тесты (`tests/test_components.py` или отдельный файл):
  - `component_mirror_plan`: 1 компонента → `[(name, comp)]`; несколько → `name--comp`, порядок сохраняется;
  - санитизация (`updates/main` → `name--updates_main`);
  - `base_app_name`;
  - план при пустых/дублях компонентов.
- Существующие тесты не сломать (42 passed до правок).
- Прогон: `$env:PYTHONUTF8=1; python -m pytest tests -q` (Windows без PYTHONUTF8 падает на encoding).
- Интеграционно — стенды `.benches/` (копируются в контейнер `repo-manager:1.2.30`,
  `--entrypoint bash`, `sed 's/\r$//'` из-за CRLF): при необходимости расширить сценарием миграции
  (слитое зеркало → реконсиляция → 4 компонента).

### 6. Версия и docs

- `VERSION` → `1.2.31`; запись в README (история 1.2.31); `docker-compose.yml` (`image:`),
  `docker/Dockerfile`, `docker/README.md` — версии/упоминания.
- В README (раздел Docker/возможности) уточнить: несколько компонентов DEB = отдельные зеркала
  aptly под капотом, одна публикация.

### 7. Выкладка и git

- Ветка: `feature/1.2.30-sync-progress-multicomponent` (или новая от неё), репо `LocalRepoManagerRus`.
- Коммит(ы) с фиксом; пуш в форк `kallibr44/LocalRepoManagerRus` (креды сохранены: helper=store + GCM).
- Upstream `MrKus1/LocalRepoManagerRus`: PR создать нельзя — pull requests отключены
  (`has_pull_requests=false`); ветка/сравнение доступны в форке.
- Локально: `docker compose up -d --build`, прогон тестового sync, затем сервер
  (192.168.1.13): обновить исходники, `docker compose up -d --build`, повторный sync `ubuntu26`.

## Критерии приёмки

1. Юнит-тесты зелёные (существующие + новые).
2. На стенде: зеркало с 2+ компонентами публикуется с `dists/<dist>/{каждая компонента}`,
   `Components:` полный, пакеты по своим компонентам (порядок снимков = порядок компонентов).
3. Повторный sync опубликованного зеркала обновляет все компоненты (`publish switch` поштучно).
4. Слитое legacy-зеркало мигрирует при sync без перекачки пула.
5. Single-component зеркала работают как раньше (зеркало aptly с именем приложения).
6. На сервере `ubuntu26`: 4 компонента в Release и в каталогах, клиентский `.list` из UI работает.

## Контекст окружения

- Репо: `C:\Users\kallibr44\Documents\migrate-kus\LocalRepoManagerRus` (git), cwd сессии — на уровень выше.
- Ветка `feature/1.2.30-sync-progress-multicomponent`, HEAD `13994f3` (ci: GitHub Actions),
  выше `a114b63` (postgres password fix), `a96d516`, `2f206dc` (1.2.30), база `4c90c4b` (upstream v1.2.29).
- Untracked: `INSTALL-SERVER.md` (не коммитить), `.benches/` (стенды aptly, не коммитить).
- Локальный контейнер `repo-manager` (образ 1.2.30) — для стендов; Docker Desktop должен быть запущен.
- Сервер `repo-mirror.home.dom` = 192.168.1.13, Docker; API доступен с этой машины
  (`http://repo-mirror.home.dom/api/mirrors/`), SSH без ключа нет — только HTTP API + файлы репо.
- GitHub: токен в git credential (helper=store, `~/.git-credentials`), пользователь `kallibr44`.
- Тесты: `python -m pytest tests -q` при `$env:PYTHONUTF8=1` — 42 passed до правок.

## Риски

- Правка ядра DEB-sync; обязательны юнит-тесты + стенд до выкладки.
- Миграция трогает продакшн-зеркало; пул не перекачивается, но старый снимок/публикация пересоздаются.
- Имя aptly-зеркала `name--comp`: теоретическая коллизия с именем приложения, содержащим `--`
  (practically никогда; orphan-проверка идёт по `base_app_name`).
- `mirror show`/`mirror create` для 4 зеркал = +N быстрых вызовов aptly на sync (незаметно).
