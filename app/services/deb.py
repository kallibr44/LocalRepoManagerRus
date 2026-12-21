"""
Сервис для работы с deb-репозиториями через aptly.
На Oracle Linux aptly устанавливается как бинарник.
"""

import asyncio
import gzip
import io
import json
import logging
import shutil
import time
from pathlib import Path
from typing import Optional, Tuple

from app.config import settings
from app.guards import (
    aptly_show_mismatch,
    base_app_name,
    indexes_from_release,
    normalize_components,
    parse_components,
    parse_suites,
    publish_arch_flag,
    suite_component_plan,
    sum_package_sizes,
)

logger = logging.getLogger(__name__)


async def run_cmd(cmd: list[str], cwd: Optional[str] = None) -> Tuple[int, str, str]:
    """Запуск команды асинхронно. stdbuf отдаёт строки сразу, чтобы счётчик не ждал конца процесса."""
    from app.services.procs import track, untrack
    from app.services.proxy import proxy_env
    from app.services.stream import drain
    env = proxy_env()
    env["PYTHONUNBUFFERED"] = "1"
    if cmd and cmd[0] != "stdbuf" and Path("/usr/bin/stdbuf").is_file():
        cmd = ["/usr/bin/stdbuf", "-oL", "-eL", *cmd]
    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        cwd=cwd,
        env=env,
        start_new_session=True,
    )
    mirror_id = track(process)
    chunks = []
    try:
        assert process.stdout is not None
        await drain(process, chunks)
        code = await process.wait()
        output = "".join(chunks)
        return code, output, ""
    finally:
        untrack(mirror_id)


def aptly_bin() -> str:
    configured = str(settings.APTLY_BIN or "aptly")
    if configured != "aptly" and Path(configured).is_file():
        return configured
    for candidate in ("/usr/local/bin/aptly", "/usr/bin/aptly"):
        if Path(candidate).is_file():
            return candidate
    return configured


_ESTIMATE_TTL = 12 * 3600
_estimate_lock = asyncio.Lock()


def _estimate_file() -> Path:
    return settings.STORAGE_ROOT / "tmp" / "estimates.json"


def _estimate_cache() -> dict:
    path = _estimate_file()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _estimate_key(url: str, distribution: str, components: str, architectures: str) -> str:
    return "|".join([
        (url or "").rstrip("/").lower(),
        (distribution or "stable").strip(),
        normalize_components(components) or "main",
        architectures or "amd64",
    ])


def read_index_text(blob: bytes, limit: int = 200 * 1024 * 1024) -> str:
    """Читает Packages или Packages.gz, не разворачивая больше limit байт."""
    if blob[:2] == b"\x1f\x8b":
        chunks = []
        total = 0
        with gzip.GzipFile(fileobj=io.BytesIO(blob)) as handle:
            while True:
                piece = handle.read(1024 * 1024)
                if not piece:
                    break
                total += len(piece)
                if total > limit:
                    raise ValueError("индекс Packages больше 200 МБ")
                chunks.append(piece)
        return b"".join(chunks).decode("utf-8", "replace")
    if len(blob) > limit:
        raise ValueError("индекс Packages больше 200 МБ")
    return blob.decode("utf-8", "replace")


class DebService:
    def __init__(self):
        self.aptly = aptly_bin()

    async def create_mirror(
        self,
        name: str,
        url: str,
        suites: str,
        components: str = "main",
        architectures: str = "amd64",
    ) -> Tuple[bool, str]:
        """
        Реконсиляция зеркал aptly под план (suite, компонента): одно зеркало aptly
        на каждую пару suite+компонента (aptly сливает несколько компонент одного
        зеркала в первую). Одна suite — имя приложения или name--component
        (обратная совместимость); несколько suite — name--suite__component.
        Лишние зеркала приложения (legacy-слитое, устаревшие) удаляются,
        недостающие создаются:
        aptly mirror create -architectures=amd64 name--suite__comp url suite comp
        """
        ss = parse_suites(suites) or ["stable"]
        plan = suite_component_plan(name, ss, components)
        plan_names = {mirror_name for mirror_name, _suite, _comp in plan}
        try:
            present = set(await self.list_mirrors())
        except RuntimeError as exc:
            return False, str(exc)

        # 1. Снести зеркала приложения, которых нет в плане
        for stale in sorted(present - plan_names):
            if base_app_name(stale) != name:
                continue
            ok, msg = await self._drop_aptly_mirror(stale, ss[0])
            if not ok:
                return False, msg
            present.discard(stale)

        # 2. Подхватить или создать зеркала плана
        created: list[str] = []
        picked: list[str] = []
        for mirror_name, suite, comp in plan:
            if mirror_name in present:
                code, out, err = await run_cmd([self.aptly, "mirror", "show", mirror_name])
                text = out or err
                if code != 0:
                    await self._rollback(created, ss[0])
                    return False, (text or "aptly mirror show")[:800]
                reason = aptly_show_mismatch(text, url, suite, comp, architectures)
                if reason:
                    # имя занято с другими параметрами: сносим и создаём заново
                    ok, msg = await self._drop_aptly_mirror(mirror_name, ss[0])
                    if not ok:
                        await self._rollback(created, ss[0])
                        return False, msg
                else:
                    picked.append(mirror_name)
                    continue
            cmd = [
                self.aptly, "mirror", "create",
                f"-architectures={architectures}",
                mirror_name,
                url,
                suite,
                comp,
            ]
            code, out, err = await run_cmd(cmd)
            if code != 0:
                await self._rollback(created, ss[0])
                return False, (err or out or f"mirror create {mirror_name}: {code}")[:800]
            created.append(mirror_name)

        if created:
            return True, "создано зеркал aptly: " + ", ".join(created)
        if picked:
            return True, "подхвачено существующее зеркало aptly"
        return True, "зеркала aptly уже соответствовали плану"

    async def _drop_aptly_mirror(self, name: str, distribution: str = "") -> Tuple[bool, str]:
        """mirror drop -force. Если aptly ссылается на публикацию — снять публикацию и повторить."""
        code, out, err = await run_cmd([self.aptly, "mirror", "drop", "-force", name])
        if code == 0:
            return True, (out or "").strip()
        text = err or out or ""
        if "publish" not in text.lower():
            return False, text[:800]
        await self._drop_publishes(name, distribution)
        code, out, err = await run_cmd([self.aptly, "mirror", "drop", "-force", name])
        if code != 0:
            return False, (err or out or text)[:800]
        return True, (out or "").strip()

    async def _drop_publishes(self, name: str, distribution: str = "") -> None:
        """Снять все публикации с коротким именем name (и guessed-пару prefix/distribution)."""
        try:
            publishes = await self.list_publishes()
        except RuntimeError:
            publishes = []
        seen = set()
        for prefix, dist, pub_name in publishes:
            if pub_name != name:
                continue
            seen.add((prefix, dist))
            await run_cmd([self.aptly, "publish", "drop", dist, prefix])
        guessed = (distribution or "").strip()
        if guessed and (f"filesystem:default:{name}", guessed) not in seen:
            await run_cmd([self.aptly, "publish", "drop", guessed, f"filesystem:default:{name}"])

    async def _rollback(self, created: list[str], distribution: str) -> None:
        """Откат частично созданного плана: снести уже созданные зеркала."""
        for mirror_name in created:
            await self._drop_aptly_mirror(mirror_name, distribution)

    async def reconfigure(
        self,
        name: str,
        url: str,
        suites: str,
        components: str,
        architectures: str,
        old_suites: str,
        old_components: str,
    ) -> Tuple[bool, str]:
        """Применяет URL и архитектуру в aptly. Смена suite или плана компонентов пересоздаёт зеркала."""
        architectures = (architectures or "amd64").replace(" ", "")
        ss = parse_suites(suites) or ["stable"]
        old_ss = parse_suites(old_suites) or ["stable"]
        comps = parse_components(components) or ["main"]
        old_plan = suite_component_plan(name, old_ss, old_components)
        new_plan = suite_component_plan(name, ss, components)

        if ss != old_ss or [m for m, _s, _c in old_plan] != [m for m, _s, _c in new_plan]:
            # планы различаются: снести старые зеркала плана, создать новые (реконсиляция доведёт остальное)
            for mirror_name, _suite, _comp in old_plan:
                ok, msg = await self._drop_aptly_mirror(mirror_name, old_ss[0])
                if not ok:
                    return False, msg
            return await self.create_mirror(name, url, " ".join(ss), ",".join(comps), architectures)

        try:
            present = set(await self.list_mirrors())
        except RuntimeError as exc:
            return False, str(exc)
        if not all(mirror_name in present for mirror_name, _s, _c in new_plan):
            return await self.create_mirror(name, url, " ".join(ss), ",".join(comps), architectures)

        texts = []
        for mirror_name, _suite, _comp in new_plan:
            code, out, err = await run_cmd([
                self.aptly, "mirror", "edit",
                f"-archive-url={url}",
                f"-architectures={architectures}",
                mirror_name,
            ])
            if code != 0:
                return False, err or out
            texts.append(out)
        return True, "\n".join(texts)

    async def update_mirror(self, name: str, suites: str, components: str = "main") -> Tuple[bool, str]:
        """aptly mirror update для каждого зеркала плана (suite, компонента), последовательно."""
        ss = parse_suites(suites) or ["stable"]
        plan = suite_component_plan(name, ss, components)
        texts = []
        for mirror_name, _suite, _comp in plan:
            code, out, err = await run_cmd([self.aptly, "mirror", "update", mirror_name])
            if code != 0:
                return False, (err or out or f"mirror update {mirror_name}: {code}")[:800]
            texts.append(out)
        return True, "\n".join(texts)

    async def publish_mirror(
        self,
        name: str,
        suites: str,
        architectures: str = "amd64",
        components: str = "main",
    ) -> Tuple[bool, str]:
        """Снимок на каждое зеркало плана и публикация каждой suite в filesystem:default:<name>.

        Несколько suite = несколько публикаций (prefix+distribution) в один каталог:
        dists/<suite>/..., общий pool/. Внутри suite aptly сопоставляет снимки с
        компонентами позиционно. Первая публикация suite — publish snapshot полным
        набором компонентов; обновление — publish switch поштучно; несовпадение
        компонентов — publish drop и свежая публикация.
        """
        from datetime import datetime
        public = settings.STORAGE_ROOT / "public"
        public.mkdir(parents=True, exist_ok=True)
        ss = parse_suites(suites) or ["stable"]
        plan = suite_component_plan(name, ss, components)
        arch = publish_arch_flag(architectures)
        prefix = f"filesystem:default:{name}"
        # микросекунды: два publish подряд не должны пересечься по имени снимка
        stamp = datetime.utcnow().strftime("%Y%m%d%H%M%S%f")

        # устаревший каталог без единого валидного Release — чистим один раз до публикаций
        target = public / name
        try:
            publishes = await self.list_publishes()
        except RuntimeError as exc:
            return False, str(exc)
        published_dists = {dist for _prefix, dist, pub_name in publishes if pub_name == name}
        if target.is_dir() and not any(
            (target / "dists" / suite / "Release").is_file() for suite in ss
        ) and not published_dists:
            shutil.rmtree(target)

        # сгруппировать план по suite с сохранением порядка
        by_suite: dict[str, list[tuple[str, str]]] = {}
        for mirror_name, suite, comp in plan:
            by_suite.setdefault(suite, []).append((mirror_name, comp))

        messages = []
        for suite, entries in by_suite.items():
            snapshots: list[str] = []
            for mirror_name, _comp in entries:
                snapshot = f"{mirror_name}-{stamp}"
                ok, msg = await self.create_snapshot(mirror_name, snapshot)
                if not ok:
                    return False, msg
                snapshots.append(snapshot)
            suite_comps = [comp for _mirror, comp in entries]
            ok, msg = await self._publish_suite(
                name, prefix, suite, arch, suite_comps, snapshots, published_dists,
            )
            if not ok:
                return False, msg
            messages.append(msg)
        return True, "\n".join(messages)

    async def _publish_suite(
        self,
        name: str,
        prefix: str,
        distribution: str,
        arch: str,
        comps: list[str],
        snapshots: list[str],
        published_dists: set[str],
    ) -> Tuple[bool, str]:
        """Одна публикация suite: switch если уже опубликована, иначе publish snapshot."""
        public = settings.STORAGE_ROOT / "public"
        target = public / name
        release = target / "dists" / distribution / "Release"
        published = distribution in published_dists

        if published:
            on_disk = _release_components(release)
            if on_disk is not None and not _components_match(on_disk, comps):
                # набор компонентов в публикации не тот — пересоздать
                return await self._republish(name, distribution, arch, prefix, comps, snapshots, "компоненты публикации не совпадают с планом")
            ok, msg = await self._switch_components(arch, distribution, prefix, list(zip(comps, snapshots)))
            if ok:
                return True, msg
            if not _new_component_error(msg):
                return False, msg
            # switch не принял компоненту: перепубликуем снимки полным набором
            return await self._republish(name, distribution, arch, prefix, comps, snapshots, msg)

        cmd = [
            self.aptly, "publish", "snapshot",
            arch,
            f"-component={','.join(comps)}",
            f"-distribution={distribution}",
            *snapshots,
            prefix,
        ]
        code, out, err = await run_cmd(cmd)
        text = err or out or ""
        if code == 0:
            return True, out
        if "already" in text.lower():
            ok, msg = await self._switch_components(arch, distribution, prefix, list(zip(comps, snapshots)))
            if ok:
                return True, msg
            return False, msg
        return False, text or f"publish snapshot: {code}"

    async def _switch_components(
        self,
        arch: str,
        distribution: str,
        prefix: str,
        pairs: list[tuple[str, str]],
    ) -> Tuple[bool, str]:
        """publish switch поштучно: каждый снимок — свою компоненту."""
        texts = []
        for comp, snapshot in pairs:
            code, out, err = await run_cmd([
                self.aptly, "publish", "switch", arch,
                f"-component={comp}",
                distribution, prefix, snapshot,
            ])
            if code != 0:
                return False, (err or out or f"publish switch {comp}: {code}")[:800]
            texts.append(out)
        return True, "\n".join(texts)

    async def _republish(
        self,
        name: str,
        distribution: str,
        arch: str,
        prefix: str,
        comps: list[str],
        snapshots: list[str],
        reason: str,
    ) -> Tuple[bool, str]:
        """Снять публикацию и опубликовать снимки заново полным набором компонентов."""
        code, out, err = await run_cmd([self.aptly, "publish", "drop", distribution, prefix])
        if code != 0:
            return False, ((err or out or reason)[:400])
        cmd = [
            self.aptly, "publish", "snapshot",
            arch,
            f"-component={','.join(comps)}",
            f"-distribution={distribution}",
            *snapshots,
            prefix,
        ]
        code, out, err = await run_cmd(cmd)
        if code != 0:
            return False, ((err or out or "")[:400] + "\nПубликация снята, повторите sync").strip()
        return True, (reason + "\n" + out).strip()

    async def create_snapshot(self, mirror_name: str, snapshot_name: str) -> Tuple[bool, str]:
        cmd = [self.aptly, "snapshot", "create", snapshot_name, "from", "mirror", mirror_name]
        code, out, err = await run_cmd(cmd)
        return code == 0, err or out

    async def publish_snapshot(
        self,
        snapshot_name: str,
        distribution: str,
        prefix: str = ".",
    ) -> Tuple[bool, str]:
        """
        aptly publish snapshot -distribution=jammy snapshot_name prefix
        """
        cmd = [
            self.aptly, "publish", "snapshot",
            f"-distribution={distribution}",
            snapshot_name,
            prefix,
        ]
        code, out, err = await run_cmd(cmd)
        return code == 0, err or out

    async def create_local_repo(self, name: str) -> Tuple[bool, str]:
        """Создать локальный репозиторий для своих пакетов"""
        cmd = [self.aptly, "repo", "create", name]
        code, out, err = await run_cmd(cmd)
        return code == 0, err or out

    async def add_package_to_repo(self, repo_name: str, package_path: str) -> Tuple[bool, str]:
        """Добавить .deb в локальный репозиторий"""
        cmd = [self.aptly, "repo", "add", repo_name, package_path]
        code, out, err = await run_cmd(cmd)
        return code == 0, err or out

    async def publish_repo(
        self,
        repo_name: str,
        distribution: str,
        component: str = "main",
        architectures: str = "amd64",
        prefix: str = ".",
    ) -> Tuple[bool, str]:
        cmd = [
            self.aptly, "publish", "repo",
            f"-distribution={distribution}",
            f"-component={component}",
            f"-architectures={architectures}",
            repo_name,
            prefix,
        ]
        code, out, err = await run_cmd(cmd)
        return code == 0, err or out

    async def estimate(self, url: str, suites: str, components: str, architectures: str) -> dict:
        """Сколько пакетов и байт в индексах. Для нескольких suite — сумма по ним. Кэш 12 часов."""
        ss = parse_suites(suites) or ["stable"]
        if len(ss) == 1:
            return await self._estimate_cached(url, ss[0], components, architectures)
        total_packages = 0
        total_bytes = 0
        got = False
        errors = []
        for suite in ss:
            payload = await self._estimate_cached(url, suite, components, architectures)
            if payload.get("error"):
                errors.append(f"{suite}: {payload['error']}")
                continue
            got = True
            total_packages += int(payload.get("packages") or 0)
            total_bytes += int(payload.get("bytes") or 0)
        if not got:
            return {"packages": None, "bytes": None, "error": "; ".join(errors)[:200] or "индекс не скачался"}
        return {"packages": total_packages, "bytes": total_bytes, "error": ""}

    async def _estimate_cached(self, url: str, distribution: str, components: str, architectures: str) -> dict:
        key = _estimate_key(url, distribution, components, architectures)
        cached = _estimate_cache().get(key) or {}
        if cached and time.time() - float(cached.get("at") or 0) < _ESTIMATE_TTL and not cached.get("error"):
            return {"packages": cached.get("packages"), "bytes": cached.get("bytes"), "error": ""}
        async with _estimate_lock:
            cached = _estimate_cache().get(key) or {}
            if cached and time.time() - float(cached.get("at") or 0) < _ESTIMATE_TTL and not cached.get("error"):
                return {"packages": cached.get("packages"), "bytes": cached.get("bytes"), "error": ""}
            if cached.get("error") and time.time() - float(cached.get("at") or 0) < 600:
                return {"packages": None, "bytes": None, "error": cached.get("error")}
            payload = await self._fetch_estimate(url, distribution, components, architectures)
            store = _estimate_cache()
            store[key] = {**payload, "at": time.time()}
            path = _estimate_file()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(store))
            return payload

    async def _fetch_estimate(self, url: str, distribution: str, components: str, architectures: str) -> dict:
        from app.services.rpm import download_checked

        root = (url or "").rstrip("/")
        dist = distribution or "stable"
        dest = settings.STORAGE_ROOT / "tmp" / "estimate-index"
        dest.parent.mkdir(parents=True, exist_ok=True)
        release_url = f"{root}/dists/{dist}/Release"
        final, err = await download_checked(release_url, dest)
        if err or not dest.exists():
            dest.unlink(missing_ok=True)
            return {"packages": None, "bytes": None, "error": err or "Release недоступен"}
        release = dest.read_text(errors="replace")
        dest.unlink(missing_ok=True)
        texts = []
        for name in indexes_from_release(release, components, architectures):
            final, err = await download_checked(f"{root}/dists/{dist}/{name}", dest)
            if err or not dest.exists():
                dest.unlink(missing_ok=True)
                continue
            try:
                texts.append(read_index_text(dest.read_bytes()))
            except (OSError, ValueError, gzip.BadGzipFile) as exc:
                dest.unlink(missing_ok=True)
                return {"packages": None, "bytes": None, "error": str(exc)[:200]}
            dest.unlink(missing_ok=True)
        if not texts:
            return {"packages": None, "bytes": None, "error": "индекс Packages не скачался"}
        count, total = sum_package_sizes(texts)
        return {"packages": count, "bytes": total, "error": ""}

    async def run_check(self, cmd: list[str]) -> Tuple[int, str, str]:
        return await run_cmd(cmd)

    async def recover(self) -> Tuple[bool, str]:
        code, out, err = await run_cmd([self.aptly, "db", "recover"])
        text = (err or out or "").strip()
        return code == 0 and not _db_broken(text), text

    async def _listed(self, args: list[str]) -> Tuple[int, str]:
        code, out, err = await run_cmd([self.aptly, *args])
        text = err or out
        if code != 0 and _db_broken(text):
            ok, msg = await self.recover()
            if not ok:
                return 1, "База aptly повреждена, восстановление не удалось: " + (msg or text)[:800]
            code, out, err = await run_cmd([self.aptly, *args])
            text = err or out
        return code, text

    async def cleanup(self) -> Tuple[bool, str]:
        code, text = await self._listed(["db", "cleanup"])
        return code == 0, text

    async def list_mirrors(self) -> list[str]:
        code, text = await self._listed(["mirror", "list", "-raw"])
        if code != 0:
            raise RuntimeError((text or "aptly mirror list")[:800])
        return [line.strip() for line in text.splitlines() if line.strip()]

    async def list_publishes(self) -> list[tuple[str, str, str]]:
        """prefix, distribution, короткое имя публикации."""
        code, text = await self._listed(["publish", "list", "-raw"])
        if code != 0:
            raise RuntimeError((text or "aptly publish list")[:800])
        rows = []
        for line in text.splitlines():
            parts = line.split()
            if len(parts) < 2:
                continue
            prefix, distribution = parts[0], parts[-1]
            name = prefix.rstrip("/").split(":")[-1]
            rows.append((prefix, distribution, name))
        return rows

    async def forget_mirror(self, name: str, suites: str = "", components: str = "") -> list[str]:
        """Снимает снимки, все публикации (по suite) и все зеркала aptly приложения. Пул не чистит."""
        notes = []
        try:
            existing = await self.list_mirrors()
        except RuntimeError:
            existing = []
        ss = parse_suites(suites)
        targets = {name}
        if ss:
            targets.update(mirror_name for mirror_name, _s, _c in suite_component_plan(name, ss, components))
        for item in existing:
            if item != name and base_app_name(item) == name:
                targets.add(item)

        # публикацию снимаем ПЕРЕД снимками: aptly не даёт удалить опубликованный снимок
        seen = set()
        for prefix, dist, pub_name in await self.list_publishes():
            if pub_name != name:
                continue
            seen.add((prefix, dist))
            c, o, e = await run_cmd([self.aptly, "publish", "drop", dist, prefix])
            notes.append(e or o or f"publish {prefix} {dist}: {c}")
        prefix = f"filesystem:default:{name}"
        for suite in ss:
            if (prefix, suite) not in seen:
                c, o, e = await run_cmd([self.aptly, "publish", "drop", suite, prefix])
                notes.append(e or o or f"publish {prefix} {suite}: {c}")
        code, out, err = await run_cmd([self.aptly, "snapshot", "list", "-raw"])
        snapshots = [line.strip() for line in out.splitlines() if line.strip()] if code == 0 else []
        for snapshot in snapshots:
            if not any(snapshot == item or snapshot.startswith(f"{item}-") for item in targets):
                continue
            c, o, e = await run_cmd([self.aptly, "snapshot", "drop", "-force", snapshot])
            notes.append(e or o or f"snapshot {snapshot}: {c}")
        for item in sorted(targets):
            c, o, e = await run_cmd([self.aptly, "mirror", "drop", "-force", item])
            text = (e or o or "").strip()
            notes.append(("mirror: %s %s" % (c, text)).strip())
        return notes

    async def drop_mirror(self, name: str, suites: str = "stable", cleanup: bool = True, components: str = "") -> Tuple[bool, str]:
        """Удаляет зеркала приложения и его снимки. Чужие зеркала не трогает."""
        notes = await self.forget_mirror(name, suites, components)
        text = "\n".join(notes)
        ok = mirror_drop_ok(notes)
        if not cleanup:
            return ok, text
        c, o, e = await run_cmd([self.aptly, "db", "cleanup"])
        notes.append(e or o or f"cleanup: {c}")
        return ok and c == 0, "\n".join(notes)

    async def drop_orphans(self, keep: set[str]) -> Tuple[list[str], str]:
        """Снимает публикации и каталоги, которых уже нет в базе."""
        try:
            names = {name for name in await self.list_mirrors() if base_app_name(name) not in keep}
            for _prefix, _dist, name in await self.list_publishes():
                if name not in keep:
                    names.add(name)
        except RuntimeError as exc:
            return [], str(exc)
        roots = [
            settings.STORAGE_ROOT / "public",
            settings.MIRRORS_DIR / "deb",
            settings.MIRRORS_DIR / "rpm",
        ]
        for root in roots:
            if not root.is_dir():
                continue
            for child in root.iterdir():
                if child.is_dir() and child.name not in keep:
                    names.add(child.name)
        removed = []
        errors = []
        for name in sorted(names):
            if not _orphan_name(name) or name in keep:
                continue
            try:
                await self.forget_mirror(name)
            except Exception as exc:
                errors.append(f"{name}: {exc}")
            for root in roots:
                path = root / base_app_name(name)
                if not path.is_dir():
                    continue
                target = path.resolve()
                base = root.resolve()
                if base not in target.parents:
                    errors.append(f"пропуск {target}")
                    continue
                shutil.rmtree(target)
            removed.append(name)
        return removed, "\n".join(errors)


def mirror_drop_ok(notes: list[str]) -> bool:
    """True, если aptly снял все зеркала из notes (или их уже не было)."""
    seen = False
    for line in notes:
        if not line.startswith("mirror:"):
            continue
        if line.startswith("mirror: 0"):
            seen = True
            continue
        low = line.lower()
        if "not found" in low or "не найден" in low:
            seen = True
            continue
        return False
    return seen


def _new_component_error(text: str) -> bool:
    """Ошибка aptly про компонент: значит в снимке появился новый компонент."""
    return "component" in (text or "").lower()


def _release_components(release_path: Path) -> list[str] | None:
    """Компоненты из строки Components: опубликованного Release. None, если файл не читается."""
    try:
        text = release_path.read_text(errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        if line.lower().startswith("components:"):
            return parse_components(line.split(":", 1)[1])
    return None


def _components_match(on_disk: list[str], want: list[str]) -> bool:
    """Наборы компонентов совпадают? aptly пишет Components: в Release в отсортированном
    порядке, поэтому сравниваем множества: план main,extra и на диске 'extra main' — одно и то же."""
    return set(on_disk) == set(want)


def _db_broken(text: str) -> bool:
    low = (text or "").lower()
    return "leveldb" in low or "manifest corrupted" in low


def _orphan_name(name: str) -> bool:
    if not name or name in (".", "..", "dists", "pool"):
        return False
    return "/" not in name and "\\" not in name and ".." not in name


deb_service = DebService()
