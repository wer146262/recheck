import ast
import contextlib
import io
import os
import re
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from recheck import core, i18n, llm, review, web  # noqa: E402
from recheck.cli import main  # noqa: E402
from test_recheck import Sandbox  # noqa: E402

PKG = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "recheck")
HANGUL = re.compile(r"[\uac00-\ud7a3]")
SPEC = re.compile(r"%(?:[-+ 0#]*\d*(?:\.\d+)?[sdr]|%)")


@contextlib.contextmanager
def language(code, **env):
    """RECHECK_LANG과 그 밖의 언어 환경 변수를 잠시 바꾼다."""
    names = ["RECHECK_LANG", "LC_ALL", "LC_MESSAGES", "LANG"]
    saved = {n: os.environ.get(n) for n in names}
    for n in names:
        os.environ.pop(n, None)
    if code:
        os.environ["RECHECK_LANG"] = code
    os.environ.update(env)
    i18n.set_lang(None)
    try:
        yield
    finally:
        for n, v in saved.items():
            if v is None:
                os.environ.pop(n, None)
            else:
                os.environ[n] = v
        i18n.set_lang(None)


def source_strings():
    """소스에서 `_()`와 `N_()`에 넘긴 문자열."""
    found = set()
    for name in sorted(os.listdir(PKG)):
        if not name.endswith(".py") or name == "i18n.py":
            continue
        with open(os.path.join(PKG, name), encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("_", "N_")
                    and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
                found.add(node.args[0].value)
    return found | {core.PROMPT_HEADER, llm.SETUP_GUIDE} | set(core.JUDGE_LABEL.values())


def unwrapped_strings():
    """함수 안에 있으면서 `_()`로 감싸지 않은 한글 문자열 (docstring 제외)."""
    out = []
    for name in sorted(os.listdir(PKG)):
        if not name.endswith(".py") or name == "i18n.py":
            continue
        with open(os.path.join(PKG, name), encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
        skip = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.FunctionDef, ast.ClassDef)):
                body = node.body
                if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                    skip.add(id(body[0].value))
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("_", "N_"):
                for arg in node.args:
                    skip.add(id(arg))
        for func in ast.walk(tree):
            if not isinstance(func, ast.FunctionDef):
                continue
            for node in ast.walk(func):
                if (isinstance(node, ast.Constant) and isinstance(node.value, str) and HANGUL.search(node.value)
                        and id(node) not in skip):
                    out.append("%s:%d %r" % (name, node.lineno, node.value[:40]))
    return out


class TestCatalog(unittest.TestCase):
    def test_every_source_string_has_english(self):
        used = source_strings()
        self.assertEqual(sorted(used - set(i18n.EN)), [])
        self.assertEqual(sorted(set(i18n.EN) - used), [], "번역표에 쓰지 않는 항목이 있다")

    def test_no_unwrapped_korean_in_functions(self):
        self.assertEqual(unwrapped_strings(), [])

    def test_placeholders_match(self):
        for ko, en in i18n.EN.items():
            self.assertEqual(SPEC.findall(ko), SPEC.findall(en), ko)
            self.assertIsNone(HANGUL.search(en), en)

    def test_ui_strings_match_table(self):
        with open(os.path.join(PKG, "ui.html"), encoding="utf-8") as fh:
            page = fh.read()
        head, script = page.split("<script", 1)
        used = set(re.findall(r'\bt\("((?:[^"\\]|\\.)*)"', script))
        used |= set(re.findall(r"data-t>([^<]+)<", head))
        used |= {m for m in re.findall(r'(?:title|aria-label)="([^"]*)"', head) if HANGUL.search(m)}
        self.assertEqual(sorted(used - set(i18n.UI_EN)), [])
        self.assertEqual(sorted(set(i18n.UI_EN) - used), [])
        for ko, en in i18n.UI_EN.items():
            self.assertEqual(sorted(re.findall(r"\{\d\}", ko)), sorted(re.findall(r"\{\d\}", en)), ko)
            self.assertIsNone(HANGUL.search(en), en)
        # 스크립트에 번역 함수를 거치지 않는 한글 문구가 남아 있으면 안 된다
        left = [l for l in script.splitlines()
                if HANGUL.search(l) and "t(" not in l and "//" not in l and "/*" not in l]
        self.assertEqual(left, [])


class TestLanguageChoice(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(i18n.normalize("ko_KR.UTF-8"), "ko")
        self.assertEqual(i18n.normalize("ko"), "ko")
        self.assertEqual(i18n.normalize("en-US"), "en")
        self.assertEqual(i18n.normalize("fr_FR.UTF-8"), "en")
        for unknown in ("", "C", "POSIX", "C.UTF-8"):
            self.assertIsNone(i18n.normalize(unknown), unknown)

    def test_order(self):
        with language("en", LANG="ko_KR.UTF-8"):
            self.assertEqual(i18n.lang(), "en")  # RECHECK_LANG이 먼저
        with language(None, LANG="ko_KR.UTF-8"):
            self.assertEqual(i18n.lang(), "ko")
        with language(None, LC_ALL="en_US.UTF-8", LANG="ko_KR.UTF-8"):
            self.assertEqual(i18n.lang(), "en")  # LC_ALL이 LANG보다 먼저
        with language(None, LANG="C"):
            self.assertIn(i18n.lang(), ("ko", "en"))  # 모르는 값은 건너뛰고 시스템 언어나 영어
        with language("ko"):
            i18n.set_lang("en")
            self.assertEqual(i18n.lang(), "en")  # --lang이 가장 먼저

    def test_korean_is_untouched(self):
        with language("ko"):
            self.assertEqual(i18n._("승인 무효"), "승인 무효")
            self.assertEqual(i18n.ui_table(), {})
        with language("en"):
            self.assertEqual(i18n._("승인 무효"), "invalidated")
            self.assertEqual(i18n._("표에 없는 문장"), "표에 없는 문장")
            self.assertEqual(i18n.ui_table()["승인"], "Approve")

    def test_plural(self):
        with language("en"):
            text = i18n._("승인 %d개 영역 · 남은 것 %d개 영역")
            self.assertEqual(text % (1, 0), "Approved 1 hunk · 0 hunks left")
            self.assertEqual(text % (2, 1), "Approved 2 hunks · 1 hunk left")
            self.assertEqual(i18n._("영향 경고 %d건") % 1, "1 impact warning")
            self.assertEqual(i18n._("영향 경고 %d건") % 3, "3 impact warnings")
            # 함께 넣는 글에 든 "(s)"는 건드리지 않는다
            ended = i18n._("세션 %s 종료 · 회차 %d · 미검토 %d개 영역 · 열린 지적 %d개") % ("1 thing(s)", 2, 1, 5)
            self.assertEqual(ended, "Session 1 thing(s) ended · round 2 · 1 unreviewed hunk · 5 open findings")


class TestEnglishOutput(Sandbox):
    def en(self, *argv):
        buf, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
            try:
                code = main(["--lang", "en"] + list(argv))
            except SystemExit as e:  # --help
                code = e.code
        return code, buf.getvalue() + err.getvalue()

    def tearDown(self):
        i18n.set_lang(None)
        super().tearDown()

    def assert_english(self, text):
        self.assertTrue(text.strip())
        self.assertIsNone(HANGUL.search(text), text)

    def test_flow_has_no_korean(self):
        code, out = self.en("start", "--goal", "token check")
        self.assertEqual(code, 0)
        self.assertIn("Session", out)
        self.assert_english(out)
        self.edit("a.py", "x = 1", "x = 2")
        self.write("new.py", "def fresh():\n    return 1\n")
        for argv in (["snap"], ["status"], ["show"], ["note", "a.py:2", "expiry is not checked"],
                     ["findings"], ["prompt"], ["status", "--all"], ["config"], ["inbox"]):
            code, out = self.en(*argv)
            self.assertEqual(code, 0, (argv, out))
            self.assert_english(out)
        code, out = self.en("status")
        self.assertIn("To review", out)
        self.assertIn("[new]", out)
        self.assertIn("Findings", out)
        code, out = self.en("ok", "--all")
        self.assertRegex(out, r"Approved 2 hunks · 0 hunks left")
        self.edit("a.py", "x = 2", "x = 3")
        code, out = self.en("snap")
        self.assert_english(out)
        code, out = self.en("status")
        self.assertIn("invalidated", out)
        self.assertIn("response F1", out)
        self.assert_english(out)
        code, out = self.en("prompt")
        self.assertTrue(out.startswith("Please fix the findings below."))
        code, out = self.en("resolve", "F1")
        self.assert_english(out)
        code, out = self.en("end")
        self.assertIn("ended", out)
        self.assert_english(out)

    def test_errors_and_help(self):
        code, out = self.en("status")
        self.assertEqual(code, 1)
        self.assertIn("No active session", out)
        self.assert_english(out)
        code, out = self.en("--help")
        self.assertEqual(code, 0)
        self.assertIn("start a review session", out)
        self.assert_english(out)
        code, out = self.en("ok", "--help")
        self.assert_english(out)

    def test_version(self):
        import recheck
        self.assertRegex(recheck.__version__, r"^\d+\.\d+\.\d+$")
        os.chdir(os.path.dirname(self.dir))  # 저장소 밖에서도 나와야 한다
        for argv in (["--version"], ["-V"], ["--lang", "ko", "--version"], ["--version", "status"]):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), self.assertRaises(SystemExit) as cm:
                main(argv)
            self.assertEqual(cm.exception.code, 0, argv)
            self.assertEqual(buf.getvalue(), "recheck %s\n" % recheck.__version__, argv)
        code, out = self.en("--help")
        self.assertIn("show the version and exit", out)

    def test_lang_option_positions(self):
        self.en("start")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            main(["--lang", "ko"])
        self.assertIn("세션", buf.getvalue())
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            main(["--lang=en", "-C", self.dir])
        self.assertIn("session", buf.getvalue())
        self.assertIsNone(HANGUL.search(buf.getvalue()))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            main(["status"])  # 옵션이 없으면 환경(테스트에서는 한국어)을 따른다
        self.assertIn("세션", buf.getvalue())

    def test_impact_warning_text(self):
        from recheck import impact
        from recheck.gitio import Hunk
        h = Hunk(file="a.py", kind="text", old_start=1, old_count=0, new_start=1, new_count=1, added=["x"])
        dep = impact.Warning(hunk=h, hunk_id="aaaaa", kind="dep", symbol="total", cause_file="p.py", cause_line=3, key="k")
        caller = impact.Warning(hunk=h, hunk_id="aaaaa", kind="caller", symbol="total", cause_file="c.py", cause_line=9, key="k")
        with language("en"):
            self.assertEqual(dep.text(), "dependency changed: the definition of `total` (p.py:3) changed after approval")
            self.assertEqual(caller.text(), "caller changed: `total` is used at c.py:9, which changed after approval")
        with language("ko"):
            self.assertIn("의존 대상 변경", dep.text())


class TestEnglishPrompts(unittest.TestCase):
    def test_system_prompts_follow_language(self):
        with language("ko"):
            self.assertIs(review.system_prompt("extract"), review.EXTRACT_SYSTEM)
            self.assertIs(review.system_prompt("judge"), review.JUDGE_SYSTEM)
        with language("en"):
            self.assertIsNone(HANGUL.search(review.system_prompt("extract")))
            self.assertIsNone(HANGUL.search(review.system_prompt("judge")))
            self.assertIn("not_resolved", review.system_prompt("judge"))

    def test_own_prompt_is_stripped_in_both_languages(self):
        for code in ("ko", "en"):
            with language(code):
                header = i18n._(core.PROMPT_HEADER)
            pasted = header + "\n\n1. [F1] a.py:2\n   고쳐 주세요\n\n그리고 변수 이름도 바꿔 줘"
            for reader in ("ko", "en"):  # 요청문을 만든 언어와 읽는 언어가 달라도 걸러 낸다
                with language(reader):
                    left = review.strip_own_prompt(pasted)
                self.assertNotIn(header[:20], left)
                self.assertNotIn("[F1]", left)
                self.assertIn("변수 이름", left)


class TestEnglishWeb(Sandbox):
    def serve(self):
        httpd, app = web.make_server(self.dir, 0)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return app

    def test_page_and_view(self):
        self.round1()
        app = self.serve()
        with language("en"):
            page = app.page().decode("utf-8")
            self.assertIn('<html lang="en">', page)
            self.assertIn('"승인": "Approve"', page)
            self.assertNotIn("__I18N__", page)
            view = app.view()
            labels = {it["label"] for it in view["items"]}
            self.assertEqual(labels, {"new"})
            with self.assertRaises(web.ApiError) as cm:
                app.act("nope", {})
            self.assertEqual(str(cm.exception.message if hasattr(cm.exception, "message") else cm.exception), "Unknown request.")
        with language("ko"):
            page = app.page().decode("utf-8")
            self.assertIn('<html lang="ko">', page)
            self.assertIn("const I18N = {};", page)
            self.assertEqual({it["label"] for it in app.view()["items"]}, {"신규"})

    def test_table_cannot_close_the_script(self):
        saved = dict(i18n.UI_EN)
        i18n.UI_EN["승인"] = "</script><b>x"
        try:
            with language("en"):
                page = web.App(self.dir).page().decode("utf-8")
        finally:
            i18n.UI_EN.clear()
            i18n.UI_EN.update(saved)
        self.assertNotIn("</script><b>x", page)
        self.assertIn("<\\/script><b>x", page)


if __name__ == "__main__":
    unittest.main()
