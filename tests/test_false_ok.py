"""Cases where a script said "ok" without having checked, found in the review after 2.3.1.

The people this skill serves trust the exit code and the first lines of the output, so each
test holds one way of passing in silence. All data is synthetic; nothing touches the network.

Run: python -m unittest discover -s tests
Author: Alex Camacho Castilho
"""
import contextlib
import importlib.util
import io
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "skills" / "principal-secops-dev-token-optimizer" / "scripts"

spec = importlib.util.spec_from_file_location("fontes_false_ok", SCRIPTS / "fontes.py")
fontes = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fontes)


def flaw(vid, *ranges, cve=None, kind="ECOSYSTEM", **extra):
    """OSV record; each range is (introduced, fixed), fixed None = never fixed."""
    events = []
    for introduced, fixed in ranges:
        events.append({"introduced": introduced})
        if fixed:
            events.append({"fixed": fixed})
    return dict({"id": vid, "aliases": [cve] if cve else [], "database_specific": {"severity": "HIGH"},
                 "affected": [{"package": {"name": "django"}, "ranges": [{"type": kind, "events": events}]}]}, **extra)


class FakeSource(fontes.Fetcher):
    """OSV, KEV and endoflife.date in memory. `down` lists the sources that do not answer."""

    def __init__(self, flaws=(), down=(), pages=None, latest=None, kev=None):
        super().__init__(pathlib.Path(tempfile.gettempdir()), offline=True)
        self.flaws = {f["id"]: f for f in flaws}
        self.down, self.pages, self.latest = down, pages, latest
        self.kev = {"vulnerabilities": [{"cveID": "CVE-2020-0001"}]} if kev is None else kev
        self.sent = []

    def get_json(self, url, kind, body=None):
        if url == fontes.OSV_BATCH:
            self.sent += [q["package"]["name"] for q in body["queries"]]
            if self.pages is not None:
                return {"results": [self.pages[q.get("page_token")] for q in body["queries"]]}
            first = {"vulns": [{"id": i} for i in self.flaws]}
            return {"results": [first] + [{}] * (len(body["queries"]) - 1)}
        if url == fontes.KEV_URL and "kev" not in self.down:
            return self.kev
        if url.startswith("https://api.osv.dev/v1/vulns/") and "detail" not in self.down:
            return self.flaws[url.rsplit("/", 1)[1]]
        if url.startswith("https://endoflife.date/") and self.latest:
            return {"result": {"releases": [{"name": c, "isMaintained": True, "latest": {"name": v}}
                                            for c, v in self.latest.items()]}}
        raise fontes.Unchecked("fonte fora do ar no teste")


class FontesCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        self._private = fontes._pip_private_index
        fontes._pip_private_index = lambda: False  # the machine's own pip settings do not matter here
        self.addCleanup(setattr, fontes, "_pip_private_index", self._private)

    def write(self, name, text, encoding="utf-8"):
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode(encoding))
        return path

    def run_main(self, source, *argv):
        original = fontes.Fetcher
        fontes.Fetcher = lambda cache, offline: source
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                code = fontes.main(list(argv))
        finally:
            fontes.Fetcher = original
        return code, out.getvalue()

    def deps(self, source=None):
        return self.run_main(source or FakeSource(), "deps", str(self.dir))

    def deps_json(self, source):
        return json.loads(self.run_main(source, "--json", "deps", str(self.dir))[1])

    def names(self):
        return {(n, v) for _, n, v, _ in fontes.read_locks(self.dir)[0]}


class VersionBehindTest(FontesCase):
    JAVA = {"21": "21.0.13.1+2", "8": "8u514-b01", "25": "25.0.5.1+2"}

    def versao(self, tech, in_use, latest):
        return self.run_main(FakeSource(latest=latest), "versao", tech, "--em-uso", in_use)

    def test_fewer_numbers_than_the_latest_patch_are_still_compared(self):
        for in_use in ("21.0.1", "21.0.1+12", "jdk-21.0.2", "8u100", "1.8.0_362", "jdk8u100-b01", "jdk-8u100", "21.0.13"):
            with self.subTest(in_use=in_use):
                code, out = self.versao("java", in_use, self.JAVA)
                self.assertEqual(code, fontes.ACT, out)
                self.assertIn("atrás do patch", out)

    def test_current_versions_are_not_behind(self):
        for tech, in_use, latest in (("java", "21.0.13.1+2", self.JAVA), ("java", "8u514", self.JAVA),
                                     ("sqlserver", "16.0.4335.5", {"16.0": "16.0.4335.5 CU28+GDR"}),
                                     ("django", "4.2", {"4.2": "4.2.0"})):
            with self.subTest(tech=tech, in_use=in_use):
                code, out = self.versao(tech, in_use, latest)
                self.assertEqual(code, fontes.OK, out)
                self.assertNotIn("atrás do patch", out)
                self.assertNotIn("não comparado", out)

    def test_incomplete_version_says_the_patch_was_not_compared(self):
        for in_use in ("21", "21.0"):
            _, out = self.versao("java", in_use, self.JAVA)
            self.assertIn("Patch não comparado", out)


class UnreadLockTest(FontesCase):
    def test_hashed_requirements_are_read(self):
        self.write("requirements.txt", "django==3.2.0 \\\n    --hash=sha256:aa \\\n    --hash=sha256:bb\n"
                                       "flask==1.0 --hash=sha256:cc  # via app\n")
        self.assertEqual(self.names(), {("django", "3.2.0"), ("flask", "1.0")})

    def test_files_saved_by_windows_tools_are_read(self):
        lock = json.dumps({"packages": {"node_modules/ms": {"version": "0.7.0", "resolved": fontes.NPM_REGISTRY + "ms.tgz"}}})
        for encoding in ("utf-8-sig", "utf-16"):
            with self.subTest(encoding=encoding):
                self.write("requirements.txt", "django==3.2.0\r\nflask==1.0\r\n", encoding)
                self.write("package-lock.json", lock, encoding)
                self.assertEqual(self.names(), {("django", "3.2.0"), ("flask", "1.0"), ("ms", "0.7.0")})

    def test_private_source_is_seen_whatever_the_encoding(self):
        for encoding in ("utf-8-sig", "utf-16"):
            with self.subTest(encoding=encoding):
                self.write("requirements.txt", "--index-url https://pypi.empresa.local/simple\ninterno==1.0\n", encoding)
                self.write("packages.lock.json", json.dumps({"dependencies": {"net8.0": {
                    "Interno.Lib": {"type": "Direct", "resolved": "1.0.0"}}}}))
                self.write("nuget.config", '<add key="e" value="https://nuget.empresa.local/v3/index.json" />', encoding)
                self.assertEqual(self.names(), set())

    def test_unreadable_lock_is_unchecked_not_ok(self):
        for name, text in (("package-lock.json", "{ quebrado"), ("composer.lock", "[]"),
                           ("yarn.lock", "# yarn lockfile v1\n"), ("pnpm-lock.yaml", "lockfileVersion: '9.0'\n"),
                           ("Pipfile.lock", "{}")):
            with self.subTest(name=name):
                path = self.write(name, text)
                code, out = self.deps()
                path.unlink()
                self.assertEqual(code, fontes.UNCHECKED, out)
                self.assertIn(name, out)
                self.assertIn("Não lidos", out)

    def test_unreadable_lock_next_to_a_clean_one_is_still_unchecked(self):
        self.write("requirements.txt", "django==3.2.0\n")
        self.write("web/yarn.lock", "# yarn lockfile v1\n")
        code, out = self.deps()
        self.assertEqual(code, fontes.UNCHECKED, out)
        self.assertIn("yarn.lock", out)

    def test_known_flaw_wins_over_unread_files_and_the_warning_survives_the_cut(self):
        self.write("requirements.txt", "django==3.2.0\n")
        self.write("yarn.lock", "# yarn lockfile v1\n")
        source = FakeSource([flaw("GHSA-a", ("0", "3.2.14"))])
        code, out = self.run_main(source, "--max-chars", "300", "deps", str(self.dir))
        self.assertEqual(code, fontes.ACT)
        self.assertIn("yarn.lock", out)

    def test_first_line_counts_unread_files_even_when_the_rest_is_cut(self):
        self.write("requirements.txt", "django==3.2.0\n")
        self.write("pasta-" * 10 + "/yarn.lock", "# yarn lockfile v1\n")
        _, out = self.run_main(FakeSource(), "--max-chars", "200", "deps", str(self.dir))
        self.assertIn("1 arquivos NÃO lidos", out)

    def test_old_npm_locks_are_read_to_the_bottom(self):
        entry = {"version": "1.0.0", "resolved": fontes.NPM_REGISTRY + "x.tgz"}
        lock = json.dumps({"lockfileVersion": 1, "dependencies": {"a": dict(entry, dependencies={"b": entry})}})
        for name in ("package-lock.json", "npm-shrinkwrap.json"):
            with self.subTest(name=name):
                path = self.write(name, lock)
                self.assertEqual(self.names(), {("a", "1.0.0"), ("b", "1.0.0")})
                path.unlink()

    def test_nested_workspace_packages_are_read(self):
        entry = {"version": "0.7.0", "resolved": fontes.NPM_REGISTRY + "ms.tgz"}
        self.write("package-lock.json", json.dumps({"packages": {
            "packages/app": {"version": "1.0.0"}, "node_modules/app": {"resolved": "packages/app", "link": True},
            "packages/app/node_modules/ms": entry, "packages/app/node_modules/@a/b": entry}}))
        self.assertEqual(self.names(), {("ms", "0.7.0"), ("@a/b", "0.7.0")})


class FlawDetailTest(FontesCase):
    def setUp(self):
        super().setUp()
        self.write("requirements.txt", "django==3.2.0\n")

    def test_suggested_version_is_not_hit_by_another_known_flaw(self):
        source = FakeSource([flaw("GHSA-a", ("0", "3.2.14"), ("4.0", "4.1.2")), flaw("GHSA-b", ("0", "4.0.8"))])
        _, out = self.deps(source)
        self.assertIn("atualizar para 4.1.2", out)

    def test_same_branch_is_kept_when_it_fixes_everything(self):
        source = FakeSource([flaw("GHSA-a", ("0", "3.2.14"), ("4.0", "4.0.6")), flaw("GHSA-b", ("0", "3.2.10"))])
        _, out = self.deps(source)
        self.assertIn("atualizar para 3.2.14", out)

    def test_flaw_without_a_fix_is_not_hidden_by_the_others(self):
        source = FakeSource([flaw("GHSA-a", ("0", "3.2.14")), flaw("GHSA-b", ("0", None))])
        _, out = self.deps(source)
        self.assertNotIn("atualizar para", out)
        self.assertIn("3.2.14 corrige 1 de 2", out)

    def test_last_affected_closes_a_range(self):
        record = flaw("GHSA-b", ("0", None))
        record["affected"][0]["ranges"][0]["events"].append({"last_affected": "3.2.5"})
        _, out = self.deps(FakeSource([flaw("GHSA-a", ("0", "3.2.14")), record]))
        self.assertIn("atualizar para 3.2.14", out)

    def test_commit_hash_is_never_a_version(self):
        _, out = self.deps(FakeSource([flaw("GHSA-a", ("0", "6879efc2c1596d11a6a6"), kind="GIT")]))
        self.assertNotIn("6879", out)
        self.assertIn("sem versão corrigida informada", out)

    def test_kev_down_is_said_and_never_reads_as_not_exploited(self):
        for source in (FakeSource([flaw("GHSA-a", ("0", "3.2.14"), cve="CVE-2020-0001")], down=("kev",)),
                       FakeSource([flaw("GHSA-a", ("0", "3.2.14"), cve="CVE-2020-0001")], kev={"outro": 1})):
            _, out = self.deps(source)
            self.assertIn("CISA KEV não conferido", out)
            data = self.deps_json(source)
            self.assertIsNone(data["falhas"][0]["explorada_ativamente"])
            self.assertIsNone(data["por_pacote"][0]["kev"])

    def test_detail_down_is_not_reported_as_no_fix(self):
        source = FakeSource([flaw("GHSA-a", ("0", "3.2.14"), cve="CVE-2020-0001")], down=("detail",))
        code, out = self.deps(source)
        self.assertEqual(code, fontes.ACT)
        self.assertNotIn("sem versão corrigida", out)
        self.assertIn("detalhe não conferido", out)
        self.assertIsNone(self.deps_json(source)["falhas"][0]["explorada_ativamente"])

    def test_free_text_of_the_source_never_reaches_the_output(self):
        source = FakeSource([flaw("GHSA-a", ("0", "3.2.14"), summary="TEXTO-LIVRE", details="TEXTO-LIVRE")])
        self.assertNotIn("TEXTO-LIVRE", json.dumps(self.deps_json(source)))

    def test_next_pages_are_read(self):
        flaws = [flaw("GHSA-a", ("0", "3.2.14")), flaw("GHSA-b", ("0", "3.2.15"))]
        pages = {None: {"vulns": [{"id": "GHSA-a"}], "next_page_token": "p2"}, "p2": {"vulns": [{"id": "GHSA-b"}]}}
        _, out = self.deps(FakeSource(flaws, pages=pages))
        self.assertIn("2 falhas conhecidas", out)
        self.assertIn("atualizar para 3.2.15", out)
        self.assertNotIn("incompleta", out)

    def test_endless_pages_stop_and_say_the_list_is_incomplete(self):
        pages = {None: {"next_page_token": "p"}, "p": {"next_page_token": "p"}}
        code, out = self.deps(FakeSource(pages=pages))
        self.assertEqual(code, fontes.UNCHECKED, out)
        self.assertIn("incompleta", out)


class ScannerTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)

    write = FontesCase.write

    def scan(self, *args):
        result = subprocess.run([sys.executable, "-I", str(SCRIPTS / "revisar_codigo.py"), "--json", *args, str(self.dir)],
                                capture_output=True, text=True, encoding="utf-8", errors="replace")
        return json.loads(result.stdout)

    def rules(self, name, text):
        path = self.write(name, text)
        found = [f["rule"] for f in self.scan()["findings"]]
        path.unlink()
        return found

    def test_code_after_a_closed_block_comment_is_read(self):
        for line in ("/* x */ system(cmd);", "/* a */ /* b */ system(cmd);", "*/ system(cmd);"):
            with self.subTest(line=line):
                self.assertEqual(self.rules("a.c", line + "\n"), ["c-comando-shell"])

    def test_code_after_a_closed_html_comment_is_read(self):
        for end in ("-->", "--!>"):  # browsers close a comment on both
            with self.subTest(end=end):
                self.assertEqual(self.rules("a.php", f"<!-- x {end} <?php echo $_GET['a']; ?>\n"), ["echo-sem-escape"])
                self.assertEqual(self.rules("a.php", f"<!-- <?php echo $_GET['a']; ?> {end}\n"), [])

    def test_comment_only_lines_are_still_skipped(self):
        for line in ("/* system(cmd); */", "/* system(cmd);", "/* a */ // system(cmd);", "* system(cmd);"):
            with self.subTest(line=line):
                self.assertEqual(self.rules("a.c", line + "\n"), [])

    def test_safeloader_in_a_comment_does_not_count(self):
        self.assertEqual(self.rules("a.py", "yaml.load(d)  # SafeLoader\n"), ["yaml-load"])
        for line in ("yaml.load(d, Loader=yaml.SafeLoader)  # ok", "yaml.load('a#b', Loader=SafeLoader)"):
            self.assertEqual(self.rules("a.py", line + "\n"), [])

    def test_bare_except_with_a_comment_is_flagged(self):
        self.assertEqual(self.rules("a.py", "try:\n    x()\nexcept:  # ignora\n    y()\n"), ["except-generico"])

    def delivery(self):
        return sum(self.scan("--entrega")["delivery"].values(), [])

    def test_package_declared_by_the_workspace_root_counts(self):
        self.write("package.json", '{"workspaces": ["packages/*"], "dependencies": {"lodash": "^4"}}')
        self.write("packages/app/package.json", '{"name": "app"}')
        self.write("packages/app/index.js", "const l = require('lodash')\n")
        self.assertEqual(self.delivery(), [])
        self.write("packages/app/outro.js", "const m = require('ms')\n")
        self.assertEqual(len(self.delivery()), 1)

    def test_package_json_with_bom_is_valid(self):
        for encoding in ("utf-8-sig", "utf-16"):
            with self.subTest(encoding=encoding):
                self.write("package.json", '{"dependencies": {"ms": "1"}}', encoding)
                self.write("i.js", "require('ms')\n")
                self.assertEqual(self.delivery(), [])


if __name__ == "__main__":
    unittest.main()
