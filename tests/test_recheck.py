import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["RECHECK_LANG"] = "ko"  # 아래 테스트는 한국어 출력을 기준으로 한다 (영어는 test_i18n.py)

from recheck import core  # noqa: E402
from recheck.cli import main  # noqa: E402
from recheck.gitio import Repo, interval, parse_diff, touches  # noqa: E402
from recheck.ledger import Ledger  # noqa: E402

A_PY = """def alpha():
    x = 1
    return x


def beta():
    y = 2
    return y


def gamma():
    z = 3
    return z


def delta():
    w = 4
    return w
"""

B_PY = """def one():
    return 1


def two():
    return 2
"""


class Sandbox(unittest.TestCase):
    def setUp(self):
        self.dir = os.path.realpath(tempfile.mkdtemp(prefix="recheck-test-"))
        self.sh("git", "init", "-q")
        self.sh("git", "config", "user.email", "t@example.com")
        self.sh("git", "config", "user.name", "t")
        self.write("a.py", A_PY)
        self.write("b.py", B_PY)
        self.sh("git", "add", "-A")
        self.sh("git", "commit", "-q", "-m", "base")
        self.repo = Repo.discover(self.dir)
        self.led = Ledger(self.repo.state_dir())
        self._cwd = os.getcwd()
        os.chdir(self.dir)

    def tearDown(self):
        os.chdir(self._cwd)
        self.led.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def sh(self, *args):
        subprocess.run(args, cwd=self.dir, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def write(self, name, text):
        with open(os.path.join(self.dir, name), "w") as fh:
            fh.write(text)

    def read(self, name):
        with open(os.path.join(self.dir, name)) as fh:
            return fh.read()

    def edit(self, name, old, new):
        text = self.read(name)
        self.assertIn(old, text)
        self.write(name, text.replace(old, new, 1))

    def start(self, **kw):
        base, label = self.repo.resolve_base(None)
        self.sess = self.led.create_session(base, label, kw.get("scope", []), None)
        return self.sess

    def snap(self):
        return core.snapshot(self.repo, self.led, self.sess)

    def view(self):
        return core.compute_view(self.repo, self.led, self.sess)

    def item_at(self, view, file, text):
        for it in view.items:
            if it.hunk.file == file and any(text in l for l in it.hunk.added + it.hunk.removed):
                return it
        self.fail("영역 없음: %s %r / %s" % (file, text, [(i.hunk.file, i.hunk.added) for i in view.items]))

    def approve(self, view, item):
        self.led.approve(self.sess.id, item.hunk.key, view.round_n, item.hunk.file)

    def cli(self, *argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = main(list(argv))
        return code, buf.getvalue()

    def round1(self):
        """기준 상태에서 세션을 시작하고 a.py 두 곳, b.py 한 곳을 바꾼다."""
        self.start()
        self.assertIsNone(self.snap())
        self.edit("a.py", "x = 1", "x = 10")
        self.edit("a.py", "w = 4", "w = 40")
        self.edit("b.py", "return 1", "return 100")
        r = self.snap()
        self.assertEqual(r.n, 1)
        return self.view()


class TestPrimitives(unittest.TestCase):
    def test_interval_and_touch(self):
        self.assertEqual(interval(5, 3), (5, 8))
        self.assertEqual(interval(5, 0), (6, 6))
        self.assertTrue(touches((5, 8), (8, 9)))
        self.assertFalse(touches((5, 8), (9, 10)))
        self.assertTrue(touches((5, 8), (11, 12), 3))

    def test_parse_plain_and_special(self):
        text = (
            "diff --git a/x y.py b/x y.py\nindex 1..2 100644\n--- a/x y.py\n+++ b/x y.py\n"
            "@@ -2 +2,2 @@ def f():\n-old\n+new\n+--- a/fake\n"
            "diff --git a/img.png b/img.png\nindex 3..4 100644\nBinary files a/img.png and b/img.png differ\n"
            "diff --git a/empty b/empty\nnew file mode 100644\nindex 0..e\n"
        )
        hs = parse_diff(text)
        self.assertEqual([h.file for h in hs], ["x y.py", "img.png", "empty"])
        self.assertEqual(hs[0].removed, ["old"])
        self.assertEqual(hs[0].added, ["new", "--- a/fake"])
        self.assertEqual(hs[0].header, "def f():")
        self.assertEqual(hs[1].kind, "binary")
        self.assertEqual(hs[2].kind, "meta")
        self.assertTrue(hs[2].new_file)

    def test_short_ids_unique(self):
        ids = core.short_ids(["abcdef1234", "abcdeg9999", "ffff000000"])
        self.assertEqual(ids["abcdef1234"], "abcdef")
        self.assertEqual(ids["abcdeg9999"], "abcdeg")
        self.assertEqual(ids["ffff000000"], "ffff0")


class TestRounds(Sandbox):
    def test_round1_everything_new(self):
        v = self.round1()
        self.assertEqual(len(v.items), 3)
        self.assertTrue(all(it.category == "new" for it in v.items))
        self.assertEqual(v.total_lines, 6)
        self.assertEqual(v.review_lines, 6)
        self.assertFalse(v.stale)

    def test_snapshot_leaves_worktree_and_index_alone(self):
        self.round1()
        status = subprocess.run(["git", "status", "--porcelain"], cwd=self.dir, stdout=subprocess.PIPE).stdout.decode()
        self.assertEqual(sorted(status.split("\n")), ["", " M a.py", " M b.py"])
        log = subprocess.run(["git", "log", "--oneline"], cwd=self.dir, stdout=subprocess.PIPE).stdout.decode()
        self.assertEqual(len(log.strip().split("\n")), 1)

    def test_untracked_and_ignored_files(self):
        self.start()
        self.write(".gitignore", "secret.txt\n")
        self.write("new.py", "print(1)\n")
        self.write("secret.txt", "x\n")
        self.snap()
        files = {it.hunk.file for it in self.view().items}
        self.assertEqual(files, {".gitignore", "new.py"})

    def test_same_second_same_size_edit_is_seen(self):
        """인덱스에 기록된 시각과 같은 초에, 크기가 같게 고친 파일도 스냅샷에 잡혀야 한다.

        git은 인덱스 파일의 시각으로 이런 경우를 가려내므로, 임시 인덱스를 만들 때 그 시각을 잃으면 변경을 놓친다.
        """
        self.sh("git", "config", "core.trustctime", "false")  # 테스트가 실제 시계에 기대지 않도록 mtime만 보게 한다
        path = os.path.join(self.dir, "a.py")
        index = os.path.join(self.dir, ".git", "index")
        t = 1_700_000_000
        os.utime(path, (t, t))
        self.sh("git", "add", "a.py")   # 인덱스 항목에 시각 t가 기록된다
        os.utime(index, (t, t))          # 인덱스도 같은 초에 쓰인 것처럼
        self.start()
        self.edit("a.py", "x = 1", "x = 7")  # 크기가 같다
        os.utime(path, (t, t))               # 같은 초에 고친 것처럼
        self.assertIsNotNone(self.snap())
        view = self.view()
        self.assertEqual([it.hunk.added for it in view.items], [["    x = 7"]])

    def test_stale_detection(self):
        self.round1()
        self.edit("b.py", "return 2", "return 200")
        self.assertTrue(self.view().stale)
        self.snap()
        self.assertFalse(self.view().stale)

    def test_round2_classification(self):
        v1 = self.round1()
        a1 = self.item_at(v1, "a.py", "x = 10")
        a2 = self.item_at(v1, "a.py", "w = 40")
        b1 = self.item_at(v1, "b.py", "return 100")
        self.approve(v1, a1)
        self.approve(v1, b1)
        f1 = self.led.add_finding(self.sess.id, "a.py", a2.hunk.new_start, a2.hunk.new_start, 1, "w는 음수여야 함", None)
        f2 = self.led.add_finding(self.sess.id, "a.py", 12, 12, 1, "z 이름 바꾸기", None)

        # 2회차: 지적 대응 + 승인한 곳 재수정 + 파일 위쪽에 줄 추가 + 새 파일
        self.edit("a.py", "w = 40", "w = -40")
        self.write("a.py", "import os\n\n" + self.read("a.py"))
        self.edit("b.py", "return 100", "return 101")
        self.write("c.py", "print('extra')\n")
        self.assertEqual(self.snap().n, 2)
        v2 = self.view()

        cats = {(it.hunk.file, it.category) for it in v2.items}
        self.assertEqual(cats, {("b.py", "invalidated"), ("a.py", "response"), ("c.py", "scope"), ("a.py", "new")})
        self.assertEqual(v2.items[0].category, "invalidated")
        # 줄이 2줄 밀렸어도 a.py의 첫 승인은 유지된다
        self.assertEqual([h.added for _, h in v2.approved], [["    x = 10"]])

        resp = self.item_at(v2, "a.py", "w = -40")
        self.assertEqual(resp.findings, [f1.id])
        self.assertIn("F1", resp.label)
        self.assertEqual(self.item_at(v2, "c.py", "extra").label, "새로 손댄 파일")

        fvs = {fv.finding.id: fv for fv in v2.findings}
        self.assertEqual(fvs[f1.id].verdict, "changed")
        self.assertEqual(fvs[f1.id].finding.start, 19)
        self.assertEqual(fvs[f1.id].items, [resp.id])
        self.assertEqual(fvs[f2.id].verdict, "unchanged")
        self.assertEqual(fvs[f2.id].finding.start, 14)
        self.assertIn("다른 곳", fvs[f2.id].hint)
        # 다시 읽을 양이 전체보다 적다
        self.assertLess(v2.review_lines, v2.total_lines)

    def test_carried_reverted_and_done(self):
        v1 = self.round1()
        for it in v1.items:
            if it.hunk.file == "a.py":
                self.approve(v1, it)
        # 2회차: b.py는 그대로 (미검토 이월), a.py의 승인한 변경 하나를 기준으로 되돌림
        self.edit("a.py", "x = 10", "x = 1")
        self.snap()
        v2 = self.view()
        self.assertEqual([(it.hunk.file, it.category) for it in v2.items], [("b.py", "carried")])
        self.assertEqual(len(v2.reverted), 1)
        self.assertEqual(v2.reverted[0].added, ["    x = 10"])
        self.assertEqual(len(v2.approved), 1)
        self.assertFalse(v2.done)
        self.approve(v2, v2.items[0])
        self.assertTrue(self.view().done)

    def test_reapproved_when_content_returns(self):
        v1 = self.round1()
        b1 = self.item_at(v1, "b.py", "return 100")
        self.approve(v1, b1)
        self.edit("b.py", "return 100", "return 999")
        self.snap()
        self.assertEqual(self.item_at(self.view(), "b.py", "return 999").category, "invalidated")
        self.edit("b.py", "return 999", "return 100")
        self.snap()
        v3 = self.view()
        self.assertNotIn("b.py", {it.hunk.file for it in v3.items})
        self.assertIn("b.py", {h.file for _, h in v3.approved})

    def test_explicit_scope(self):
        self.start(scope=["a.py"])
        self.edit("a.py", "x = 1", "x = 10")
        self.edit("b.py", "return 1", "return 100")
        self.snap()
        cats = {it.hunk.file: (it.category, it.label) for it in self.view().items}
        self.assertEqual(cats["a.py"], ("new", "신규"))
        self.assertEqual(cats["b.py"], ("scope", "범위 밖"))

    def test_finding_on_deleted_file(self):
        self.round1()
        f = self.led.add_finding(self.sess.id, "b.py", 2, 2, 1, "값 확인", None)
        os.remove(os.path.join(self.dir, "b.py"))
        self.snap()
        fv = [x for x in self.view().findings if x.finding.id == f.id][0]
        self.assertEqual(fv.verdict, "changed")
        self.assertIsNone(fv.finding.start)

    def test_checks_resolve_and_reopen(self):
        self.round1()
        f = self.led.add_finding(self.sess.id, None, None, None, 1, "fixed.txt가 있어야 함", "test -f fixed.txt")
        res = core.run_checks(self.repo, self.led, self.sess)
        self.assertEqual([(ok, ch) for _, ok, ch in res], [(False, "")])
        self.assertEqual(self.view().findings[0].verdict, "check_failed")

        self.write("fixed.txt", "ok\n")
        self.snap()
        res = core.run_checks(self.repo, self.led, self.sess)
        self.assertEqual([(ok, ch) for _, ok, ch in res], [(True, "resolved")])
        self.assertEqual(self.led.findings(self.sess.id)[0].status, "resolved")

        os.remove(os.path.join(self.dir, "fixed.txt"))
        self.snap()
        res = core.run_checks(self.repo, self.led, self.sess)
        self.assertEqual([(ok, ch) for _, ok, ch in res], [(False, "reopened")])
        fv = self.view().findings[0]
        self.assertEqual(fv.finding.status, "open")
        self.assertIn("재발", fv.text)
        del f

    def test_empty_repo_base(self):
        d = os.path.realpath(tempfile.mkdtemp(prefix="recheck-empty-"))
        try:
            subprocess.run(["git", "init", "-q"], cwd=d, check=True)
            repo = Repo.discover(d)
            led = Ledger(repo.state_dir())
            base, label = repo.resolve_base(None)
            sess = led.create_session(base, label, [], None)
            with open(os.path.join(d, "f.txt"), "w") as fh:
                fh.write("hello\n")
            self.assertEqual(core.snapshot(repo, led, sess).n, 1)
            v = core.compute_view(repo, led, sess)
            self.assertEqual([(it.hunk.file, it.hunk.added) for it in v.items], [("f.txt", ["hello"])])
            led.close()
        finally:
            shutil.rmtree(d, ignore_errors=True)


class TestCli(Sandbox):
    def test_full_flow(self):
        code, out = self.cli("start", "--goal", "값 수정")
        self.assertEqual(code, 0)
        self.assertIn("아직 변경이 없습니다", out)

        self.edit("a.py", "x = 1", "x = 10")
        self.edit("a.py", "w = 4", "w = 40")
        code, out = self.cli("status")
        self.assertIn("작업 트리가 바뀌었습니다", out)
        code, out = self.cli("snap")
        self.assertIn("회차 1 기록", out)

        code, out = self.cli("status", "--json")
        data = json.loads(out)
        self.assertEqual(data["review_hunks"], 2)
        first, second = data["items"][0]["id"], data["items"][1]["id"]

        code, out = self.cli("ok", first)
        self.assertIn("승인 1개 영역 · 남은 것 1개 영역", out)
        code, out = self.cli("note", second, "w는", "음수여야", "함")
        self.assertIn("F1 등록 · a.py:17", out)
        code, out = self.cli("note", "b.py:5-6", "two 이름 변경", "--check", "grep -q 'def deux' b.py")
        self.assertIn("F2 등록 · b.py:5-6", out)

        code, out = self.cli("prompt")
        self.assertIn("[F1] a.py:17", out)
        self.assertIn("확인 명령: grep -q 'def deux' b.py", out)

        # 에이전트가 F1만 고친 상황
        self.edit("a.py", "w = 40", "w = -40")
        code, out = self.cli("snap", "--check")
        self.assertIn("회차 2 기록", out)
        code, out = self.cli("status")
        self.assertIn("지적 대응 F1", out)
        self.assertIn("확인 실패", out)
        self.assertIn("숨김: 승인 후 변동 없는 1개 영역", out)

        code, out = self.cli("show")
        self.assertIn("w = -40", out)
        self.assertIn("직전 회차(1) 이후", out)
        code, out = self.cli("show", "F2")
        self.assertIn("마지막 실행(회차 2): 실패", out)

        code, out = self.cli("resolve", "F1")
        self.assertIn("F1 해결 처리", out)
        self.edit("b.py", "def two", "def deux")
        self.cli("snap")
        code, out = self.cli("check")
        self.assertEqual(code, 0)
        self.assertIn("해결 처리", out)
        code, out = self.cli("ok", "--all")
        code, out = self.cli("status")
        self.assertIn("검토 완료", out)

        code, out = self.cli("end")
        self.assertIn("종료", out)
        refs = subprocess.run(["git", "for-each-ref", "refs/recheck/"], cwd=self.dir, stdout=subprocess.PIPE).stdout
        self.assertEqual(refs, b"")

    def test_errors(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code, _ = self.cli("status")
        self.assertEqual(code, 1)
        self.assertIn("진행 중인 세션이 없습니다", err.getvalue())
        self.cli("start")
        with contextlib.redirect_stderr(err):
            code, _ = self.cli("ok", "zzzz")
        self.assertEqual(code, 1)

    def test_hook_stop_and_install(self):
        self.cli("start")
        self.edit("a.py", "x = 1", "x = 10")
        cmd = [sys.executable, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "recheck", "__main__.py"), "hook", "stop"]
        p = subprocess.run(cmd, input=json.dumps({"cwd": self.dir, "hook_event_name": "Stop"}).encode(),
                           cwd="/", stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("회차 1 기록", json.loads(p.stdout.decode())["systemMessage"])
        # 세션이 없는 저장소 밖에서도 조용히 끝나야 한다
        p = subprocess.run(cmd, input=b"{}", cwd=tempfile.gettempdir(), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, b"", b""))

        code, out = self.cli("hook", "install")
        self.assertIn("hook 설치 (Stop, UserPromptSubmit)", out)
        with open(os.path.join(self.dir, ".claude", "settings.local.json")) as fh:
            data = json.load(fh)
        self.assertIn("hook stop", data["hooks"]["Stop"][0]["hooks"][0]["command"])
        self.assertIn("hook prompt", data["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"])
        # 설정 파일이 검토 대상으로 잡히지 않는다
        self.cli("snap")
        code, out = self.cli("status", "--json")
        self.assertEqual({i["file"] for i in json.loads(out)["items"]}, {"a.py"})
        code, out = self.cli("hook", "install")
        self.assertIn("이미 설치", out)

    def hook(self, action, payload, cwd="/"):
        cmd = [sys.executable, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                            "recheck", "__main__.py"), "hook", action]
        return subprocess.run(cmd, input=json.dumps(payload).encode(), cwd=cwd,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def forget_recheck(self):
        """recheck를 한 번도 쓰지 않은 저장소 상태로 되돌린다 (setUp이 장부를 만들어 두므로)."""
        self.led.close()
        shutil.rmtree(os.path.join(self.dir, ".git", "recheck"))

    def test_hooks_leave_no_trace_without_a_session(self):
        # 모든 세션에서 불리도록 설치된 경우를 위해: recheck를 쓰지 않는 저장소와
        # 저장소가 아닌 폴더에서는 출력도, 파일도 남기지 않는다.
        self.forget_recheck()
        state = os.path.join(self.dir, ".git", "recheck")
        outside = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        for where in (self.dir, outside, os.path.join(outside, "없는폴더")):
            for action in ("stop", "prompt"):
                p = self.hook(action, {"cwd": where, "prompt": "이 부분을 고쳐줘"})
                self.assertEqual((p.returncode, p.stdout, p.stderr), (0, b"", b""), (where, action))
        self.assertFalse(os.path.exists(state))
        self.assertEqual(os.listdir(outside), [])
        # 세션이 필요한 명령도 물어본 것만으로 장부를 만들지 않는다
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code, _ = self.cli("status")
        self.assertEqual(code, 1)
        self.assertIn("recheck start", err.getvalue())
        self.assertFalse(os.path.exists(state))
        # 세션이 끝난 저장소에서도 hook은 조용하다
        self.cli("start")
        self.cli("end")
        self.edit("a.py", "x = 1", "x = 10")
        p = self.hook("stop", {"cwd": self.dir})
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, b"", b""))

    def test_hook_install_into_another_folder(self):
        # 세션을 저장소의 상위 폴더에서 시작하는 경우: 설정은 그 폴더에 있어야 읽힌다.
        self.forget_recheck()
        parent = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, parent, ignore_errors=True)
        code, out = self.cli("hook", "install", "--dir", parent)
        self.assertEqual(code, 0)
        path = os.path.join(parent, ".claude", "settings.local.json")
        self.assertIn(path, out)
        with open(path) as fh:
            data = json.load(fh)
        self.assertEqual(sorted(data["hooks"]), ["Stop", "UserPromptSubmit"])
        # 저장소 쪽에는 아무것도 만들지 않는다
        self.assertFalse(os.path.exists(os.path.join(self.dir, ".claude")))
        self.assertFalse(os.path.exists(os.path.join(self.dir, ".git", "recheck")))
        code, out = self.cli("hook", "install", "--dir", parent)
        self.assertIn("이미 설치", out)
        # 저장소 밖에서도 --dir만 주면 설치할 수 있고, 없으면 무엇이 필요한지 알려 준다
        os.chdir(parent)  # tearDown이 원래 폴더로 되돌린다
        os.remove(path)
        code, out = self.cli("hook", "install", "--dir", ".")
        self.assertEqual(code, 0)
        self.assertTrue(os.path.exists(path))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code, _ = self.cli("hook", "install")
        self.assertEqual(code, 1)
        self.assertIn("--dir", err.getvalue())
        with contextlib.redirect_stderr(err):
            code, _ = self.cli("hook", "install", "--dir", os.path.join(parent, "없는폴더"))
        self.assertEqual(code, 1)

    def test_hook_install_keeps_other_settings_and_refuses_broken_file(self):
        os.makedirs(os.path.join(self.dir, ".claude"))
        path = os.path.join(self.dir, ".claude", "settings.local.json")
        with open(path, "w") as fh:
            json.dump({"permissions": {"allow": ["Bash(ls:*)"]},
                       "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo done"}]}]}}, fh)
        code, out = self.cli("hook", "install")
        self.assertEqual(code, 0)
        with open(path) as fh:
            data = json.load(fh)
        self.assertEqual(data["permissions"], {"allow": ["Bash(ls:*)"]})
        self.assertEqual(len(data["hooks"]["Stop"]), 2)
        self.assertIn("--dir", out)  # 세션을 시작하는 폴더에 있어야 한다는 안내
        with open(path, "w") as fh:
            fh.write("{ 깨진 내용")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code, _ = self.cli("hook", "install")
        self.assertEqual(code, 1)
        with open(path) as fh:
            self.assertEqual(fh.read(), "{ 깨진 내용")

    def test_closed_pipe_is_quiet(self):
        # `recheck status | head -1`: 읽는 쪽이 먼저 닫아도 오류 메시지를 찍지 않는다.
        self.cli("start")
        for i in range(400):
            with open(os.path.join(self.dir, "f%03d.py" % i), "w") as fh:
                fh.write("value = %d\n" % i)
        self.cli("snap")
        cmd = [sys.executable, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                            "recheck", "__main__.py"), "status"]
        p = subprocess.Popen(cmd, cwd=self.dir, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        p.stdout.close()  # 아무것도 읽지 않고 닫는다
        err = p.stderr.read()
        p.stderr.close()
        self.assertEqual((p.wait(), err), (0, b""))


if __name__ == "__main__":
    unittest.main()
