import ast
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app.guards import (
    COMP_MIRROR_SEP,
    _safe_name_part,
    apt_line_components,
    base_app_name,
    component_mirror_plan,
    components_error,
    deb_client_lines,
    deb_index_names,
    mirror_field_error,
    mirror_suites,
    normalize_components,
    normalize_suites,
    parse_components,
    parse_suites,
    suite_component_plan,
)
from app.schemas import MirrorCreate, MirrorUpdate
from app.services import procs
from app.services.stream import drain

ROOT = Path(__file__).resolve().parents[1]


def _load_functions(rel, names, ns=None):
    path = ROOT / rel
    tree = ast.parse(path.read_text(encoding="utf-8"))
    keep = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    scope = dict(ns or {})
    exec(compile(ast.Module(keep, []), str(path), "exec"), scope)
    return scope


class ComponentTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_components("main,universe"), ["main", "universe"])
        self.assertEqual(parse_components(" main , universe  main "), ["main", "universe"])
        self.assertEqual(parse_components("main universe"), ["main", "universe"])
        self.assertEqual(parse_components("updates/main, main"), ["updates/main", "main"])
        self.assertEqual(parse_components(""), [])
        self.assertEqual(parse_components(None), [])

    def test_normalize(self):
        self.assertEqual(normalize_components(" main , universe "), "main,universe")
        self.assertEqual(normalize_components("main\tuniverse"), "main,universe")
        self.assertEqual(normalize_components(""), "")

    def test_apt_line(self):
        self.assertEqual(apt_line_components("main,universe"), "main universe")
        self.assertEqual(apt_line_components("main universe"), "main universe")
        self.assertEqual(apt_line_components("main,main"), "main")
        self.assertEqual(apt_line_components(""), "main")
        self.assertEqual(apt_line_components(None), "main")

    def test_validation(self):
        self.assertIsNone(components_error("main, universe"))
        self.assertIsNone(components_error("updates/main"))
        self.assertIsNotNone(components_error(""))
        self.assertIsNotNone(components_error("main; rm -rf /"))
        self.assertIsNotNone(components_error("main, ../etc"))
        self.assertIsNotNone(components_error("main, a//b"))
        self.assertIsNone(mirror_field_error({"components": "main, universe"}))
        self.assertIsNone(mirror_field_error({"components": "updates/main"}))
        self.assertIsNotNone(mirror_field_error({"components": ""}))

    def test_deb_index_names_multi(self):
        self.assertEqual(
            deb_index_names("main, universe", "amd64"),
            ["main/binary-amd64/Packages.gz", "universe/binary-amd64/Packages.gz"],
        )
        self.assertEqual(
            deb_index_names("main universe", "amd64 arm64"),
            [
                "main/binary-amd64/Packages.gz",
                "main/binary-arm64/Packages.gz",
                "universe/binary-amd64/Packages.gz",
                "universe/binary-arm64/Packages.gz",
            ],
        )

    def test_schema_normalizes(self):
        created = MirrorCreate(
            name="Ubuntu22", type="deb", source_url="http://mirror.yandex.ru/ubuntu/",
            distribution="jammy", components=" main , universe main ",
        )
        self.assertEqual(created.components, "main,universe")
        updated = MirrorUpdate(components="main universe")
        self.assertEqual(updated.components, "main,universe")
        self.assertIsNone(MirrorUpdate(description="x").components)

    def test_new_component_error(self):
        ns = _load_functions("app/services/deb.py", {"_new_component_error"})
        check = ns["_new_component_error"]
        self.assertTrue(check("ERROR: unable to switch: components differ"))
        self.assertFalse(check("ERROR: database locked"))

    def test_release_components(self):
        ns = _load_functions(
            "app/services/deb.py",
            {"_release_components", "_components_match"},
            {"parse_components": parse_components, "Path": Path},
        )
        check = ns["_release_components"]
        self.assertIsNone(check(ROOT / "нет-такого-файла"))
        tmp = ROOT / "tests" / ".tmp-release-test"
        tmp.mkdir(exist_ok=True)
        path = tmp / "Release"
        try:
            path.write_text("Origin: T\nSuite: stable\nComponents: main universe\n", encoding="utf-8")
            self.assertEqual(check(path), ["main", "universe"])
            path.write_text("Origin: T\n", encoding="utf-8")
            self.assertIsNone(check(path))
        finally:
            path.unlink(missing_ok=True)
            tmp.rmdir()

    def test_components_match_is_order_insensitive(self):
        # aptly пишет Components: в Release в отсортированном порядке:
        # план main,extra и на диске 'extra main' — один набор, путь switch, не republish
        ns = _load_functions(
            "app/services/deb.py",
            {"_components_match"},
            {"parse_components": parse_components},
        )
        match = ns["_components_match"]
        self.assertTrue(match(["extra", "main"], ["main", "extra"]))
        self.assertTrue(match(["main", "multiverse", "restricted", "universe"], ["universe", "main", "restricted", "multiverse"]))
        self.assertTrue(match(["main"], ["main"]))
        self.assertFalse(match(["main"], ["main", "extra"]))
        self.assertFalse(match(["main", "extra"], ["main"]))
        self.assertFalse(match([], ["main"]))


class ComponentMirrorPlanTests(unittest.TestCase):
    def test_separator(self):
        self.assertEqual(COMP_MIRROR_SEP, "--")

    def test_single_component(self):
        # одна компонента — зеркало с именем приложения (обратная совместимость)
        self.assertEqual(component_mirror_plan("ubuntu26", "main"), [("ubuntu26", "main")])
        self.assertEqual(component_mirror_plan("ubuntu26", " main "), [("ubuntu26", "main")])

    def test_empty_components_defaults_to_main(self):
        self.assertEqual(component_mirror_plan("ubuntu26", ""), [("ubuntu26", "main")])
        self.assertEqual(component_mirror_plan("ubuntu26", None), [("ubuntu26", "main")])

    def test_multiple_components_order_kept(self):
        # порядок сохраняется: aptly сопоставляет снимки с компонентами позиционно
        plan = component_mirror_plan("ubuntu26", "universe,main,restricted,multiverse")
        self.assertEqual(plan, [
            ("ubuntu26--universe", "universe"),
            ("ubuntu26--main", "main"),
            ("ubuntu26--restricted", "restricted"),
            ("ubuntu26--multiverse", "multiverse"),
        ])

    def test_component_with_slash_is_sanitized(self):
        plan = component_mirror_plan("deb12", "updates/main,main")
        self.assertEqual(plan, [
            ("deb12--updates_main", "updates/main"),
            ("deb12--main", "main"),
        ])

    def test_duplicates_removed(self):
        self.assertEqual(component_mirror_plan("x", "main,main"), [("x", "main")])
        self.assertEqual(
            component_mirror_plan("x", "main, universe, main"),
            [("x--main", "main"), ("x--universe", "universe")],
        )

    def test_safe_name_part(self):
        self.assertEqual(_safe_name_part("updates/main"), "updates_main")
        self.assertEqual(_safe_name_part("a b"), "a_b")
        self.assertEqual(_safe_name_part("main.stable-1"), "main.stable-1")
        self.assertEqual(_safe_name_part("main+contrib"), "main_contrib")
        self.assertEqual(_safe_name_part(None), "")
        self.assertEqual(_safe_name_part(""), "")

    def test_base_app_name(self):
        self.assertEqual(base_app_name("ubuntu26--main"), "ubuntu26")
        self.assertEqual(base_app_name("ubuntu26--updates_main"), "ubuntu26")
        self.assertEqual(base_app_name("ubuntu26"), "ubuntu26")
        # имя приложения с '--' внутри: берётся последнее вхождение разделителя
        self.assertEqual(base_app_name("my--app--main"), "my--app")
        self.assertEqual(base_app_name(""), "")
        self.assertEqual(base_app_name(None), "")

    def test_plan_roundtrip_base_name(self):
        for name in ("ubuntu26", "deb12", "my--app"):
            plan = component_mirror_plan(name, "main,universe")
            for mirror_name, _comp in plan:
                self.assertEqual(base_app_name(mirror_name), name)

    def test_mirror_drop_ok_requires_all(self):
        drop = _load_functions("app/services/deb.py", {"mirror_drop_ok"})["mirror_drop_ok"]
        self.assertTrue(drop(["mirror: 0 removed", "mirror: 0 removed"]))
        self.assertTrue(drop(["mirror: 0 removed", "mirror: 1 ERROR: mirror with name X not found"]))
        self.assertFalse(drop(["mirror: 0 removed", "mirror: 1 ERROR: database locked"]))
        self.assertFalse(drop([]))
        self.assertFalse(drop(["snapshot x: 0"]))


class SuitePlanTests(unittest.TestCase):
    def test_parse_and_normalize(self):
        self.assertEqual(parse_suites("resolute resolute-updates,resolute-security resolute"),
                         ["resolute", "resolute-updates", "resolute-security"])
        self.assertEqual(parse_suites(""), [])
        self.assertEqual(parse_suites(None), [])
        self.assertEqual(normalize_suites(" a , b  a "), "a b")
        self.assertEqual(normalize_suites(""), "")

    def test_mirror_suites_fallback(self):
        self.assertEqual(mirror_suites("resolute", None), ["resolute"])
        self.assertEqual(mirror_suites("resolute", "a b"), ["a", "b"])
        self.assertEqual(mirror_suites(None, None), ["stable"])
        self.assertEqual(mirror_suites("", ""), ["stable"])

    def test_single_suite_backward_compatible(self):
        # одна suite — как раньше: имя приложения или name--component
        self.assertEqual(suite_component_plan("ubuntu26", "resolute", "main"),
                         [("ubuntu26", "resolute", "main")])
        self.assertEqual(suite_component_plan("ubuntu26", "resolute", "main,universe"),
                         [("ubuntu26--main", "resolute", "main"),
                          ("ubuntu26--universe", "resolute", "universe")])

    def test_multi_suite_names(self):
        # несколько suite — name--suite__component, порядок suite-мажорный
        plan = suite_component_plan("ubuntu26", "resolute resolute-updates", "main,universe")
        self.assertEqual(plan, [
            ("ubuntu26--resolute__main", "resolute", "main"),
            ("ubuntu26--resolute__universe", "resolute", "universe"),
            ("ubuntu26--resolute-updates__main", "resolute-updates", "main"),
            ("ubuntu26--resolute-updates__universe", "resolute-updates", "universe"),
        ])

    def test_multi_suite_sanitizes_double_dash(self):
        # '--' внутри suite схлопывается в имени зеркала, base_app_name продолжает работать
        plan = suite_component_plan("u", "foo--bar baz", "main")
        self.assertEqual(plan, [
            ("u--foo-bar__main", "foo--bar", "main"),
            ("u--baz__main", "baz", "main"),
        ])
        self.assertEqual(base_app_name(plan[0][0]), "u")

    def test_base_app_name_roundtrip_multi_suite(self):
        for name in ("ubuntu26", "deb12", "my--app"):
            for mirror_name, _suite, _comp in suite_component_plan(name, "resolute resolute-updates", "main,universe"):
                self.assertEqual(base_app_name(mirror_name), name)

    def test_safe_name_part_collapses_double_dash(self):
        self.assertEqual(_safe_name_part("resolute--updates"), "resolute-updates")
        self.assertEqual(_safe_name_part("a---b"), "a-b")
        self.assertEqual(_safe_name_part("main.stable-1"), "main.stable-1")

    def test_deb_client_lines(self):
        lines = deb_client_lines("host", "ubuntu26", "resolute resolute-updates", "main,universe")
        self.assertEqual(lines, [
            "deb [trusted=yes] http://host/repo/deb/ubuntu26 resolute main universe",
            "deb [trusted=yes] http://host/repo/deb/ubuntu26 resolute-updates main universe",
        ])
        # без trusted
        plain = deb_client_lines("host", "u", "resolute", "main", trusted=False)
        self.assertEqual(plain, ["deb http://host/repo/deb/u resolute main"])
        # одна suite по умолчанию (пусто -> stable)
        self.assertEqual(deb_client_lines("h", "u", "", "main"),
                         ["deb [trusted=yes] http://h/repo/deb/u stable main"])


class _FakeStdout:
    def __init__(self, chunks):
        self._chunks = list(chunks)

    async def read(self, n=-1):
        return self._chunks.pop(0) if self._chunks else b""


class StreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_cr_and_ansi_progress(self):
        procs.progress.clear()
        token = procs.set_mirror(7)
        try:
            chunks = []
            proc = SimpleNamespace(stdout=_FakeStdout([
                b"pkg1.rpm [downloaded] 5%\r",
                b"\x1b[32m 45%\x1b[0m\r100%\n",
            ]))
            await drain(proc, chunks)
            item = procs.get_progress(7)
            self.assertEqual(item["percent"], 100)
            self.assertEqual(item["files"], 1)
            self.assertNotIn("\x1b", item["line"])
            self.assertIn("100%", item["line"])
        finally:
            procs.current_mirror_id.reset(token)

    async def test_tail_without_newline(self):
        procs.progress.clear()
        token = procs.set_mirror(8)
        try:
            chunks = []
            proc = SimpleNamespace(stdout=_FakeStdout([b"no newline"]))
            await drain(proc, chunks)
            self.assertEqual(chunks, ["no newline"])
            self.assertEqual(procs.get_progress(8)["line"], "no newline")
        finally:
            procs.current_mirror_id.reset(token)


class SpeedTests(unittest.TestCase):
    def setUp(self):
        procs.progress.clear()
        procs._speed_samples.clear()
        procs._speed_smooth.clear()

    def test_ema_and_reset(self):
        token = procs.set_mirror(42)
        try:
            with mock.patch.object(procs.time, "time") as clock:
                clock.return_value = 1000.0
                self.assertEqual(procs.sample_bytes(42, 100), 0)
                clock.return_value = 1005.0
                self.assertAlmostEqual(procs.sample_bytes(42, 5_000_100), 1_000_000)
                clock.return_value = 1010.0
                self.assertAlmostEqual(procs.sample_bytes(42, 15_000_100), 1_600_000)
                self.assertEqual(procs.get_progress(42)["speed_bps"], 1_600_000)
                # слишком частый опрос: скорость не пересчитываем
                clock.return_value = 1012.0
                self.assertAlmostEqual(procs.sample_bytes(42, 15_500_100), 1_600_000)
                # объём не растёт дольше 20 с: скорость ноль
                clock.return_value = 1040.0
                self.assertEqual(procs.sample_bytes(42, 15_500_100), 0)
        finally:
            procs.current_mirror_id.reset(token)
        token = procs.set_mirror(42)
        try:
            with mock.patch.object(procs.time, "time") as clock:
                clock.return_value = 2000.0
                # после сброса первая точка всегда ноль
                self.assertEqual(procs.sample_bytes(42, 9_000_000), 0)
        finally:
            procs.current_mirror_id.reset(token)

    def test_decrease_drops_speed(self):
        token = procs.set_mirror(43)
        try:
            with mock.patch.object(procs.time, "time") as clock:
                clock.return_value = 100.0
                procs.sample_bytes(43, 1000)
                clock.return_value = 105.0
                self.assertAlmostEqual(procs.sample_bytes(43, 2000), 200)
                clock.return_value = 110.0
                self.assertIsNone(procs.sample_bytes(43, 500))
        finally:
            procs.current_mirror_id.reset(token)

    def test_none_and_unknown(self):
        self.assertIsNone(procs.sample_bytes(999, None))
        self.assertIsNone(procs.sample_bytes(None, 100))


class SyncProgressTests(unittest.TestCase):
    def setUp(self):
        self.ns = _load_functions(
            "app/api/sync.py",
            {"_downloaded_bytes", "_fallback_percent"},
            {"_sync_base": {}, "_totals": {}},
        )
        self.deb = SimpleNamespace(id=1, type="deb")
        self.rpm = SimpleNamespace(id=2, type="rpm")

    def test_downloaded_bytes(self):
        dl = self.ns["_downloaded_bytes"]
        self.ns["_sync_base"][1] = {"bytes": None}
        self.ns["_sync_base"][2] = {"bytes": None}
        # первая точка задаёт базу
        self.assertEqual(dl(self.deb, 999, 1000), 0)
        self.assertEqual(dl(self.deb, 0, 1500), 500)
        self.assertIsNone(dl(self.deb, 0, None))
        self.assertEqual(dl(self.rpm, 2000, None), 0)
        self.assertEqual(dl(self.rpm, 2750, None), 750)
        self.assertIsNone(dl(SimpleNamespace(id=99, type="deb"), 5, 5))

    def test_fallback_percent(self):
        fb = self.ns["_fallback_percent"]
        self.ns["_totals"][1] = {"packages": 200, "bytes": 1_000_000}
        self.assertEqual(fb(self.deb, 50, None), 25)
        self.assertEqual(fb(self.deb, 200, None), 99)
        self.assertIsNone(fb(self.deb, 0, None))
        # без счётчика пакетов процент идёт по байтам пула
        self.assertEqual(fb(self.deb, 0, 500_000), 50)
        # и по остатку оценки с учётом уже опубликованного
        already = SimpleNamespace(id=1, type="deb", size_bytes=600_000)
        self.assertEqual(fb(already, 0, 100_000), 25)
        # берётся максимум оценок
        self.assertEqual(fb(self.deb, 50, 500_000), 50)
        self.ns["_totals"][2] = {"packages": None, "bytes": 1_000_000}
        self.assertEqual(fb(self.rpm, 0, 250_000), 25)
        self.assertEqual(fb(self.rpm, 0, 2_000_000), 99)
        self.assertIsNone(fb(self.rpm, 0, None))
        self.assertIsNone(fb(SimpleNamespace(id=3, type="rpm"), 0, 100))


if __name__ == "__main__":
    unittest.main()
