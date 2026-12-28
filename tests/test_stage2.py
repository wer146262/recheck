"""2단계(지적 자동 추출, 해결 판정) 테스트. 실제 모델 대신 가짜 LLM 명령을 쓴다."""
import contextlib
import io
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from test_recheck import Sandbox  # noqa: E402

from recheck import core, llm, review  # noqa: E402
from recheck.ledger import Ledger  # noqa: E402

MAIN = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "recheck", "__main__.py")

FAKE_LLM = """\
import os, sys
data = sys.stdin.read()
with open(os.environ["FAKE_LOG"], "a") as fh:
    fh.write(data + "\\n=====\\n")
name = "FAKE_JUDGE" if "<지적_이후_변경>" in data else "FAKE_EXTRACT"
sys.stdout.write(open(os.environ[name]).read())
"""

ENV_KEYS = ("RECHECK_LLM", "RECHECK_LLM_CMD", "RECHECK_MODEL", "RECHECK_INTERNAL",
            "FAKE_LOG", "FAKE_JUDGE", "FAKE_EXTRACT")


class Stage2(Sandbox):
    def setUp(self):
        super().setUp()
        self._env = {k: os.environ.get(k) for k in ENV_KEYS}
        self.aux = os.path.realpath(tempfile.mkdtemp(prefix="recheck-fake-"))
        fake = os.path.join(self.aux, "fake_llm.py")
        with open(fake, "w") as fh:
            fh.write(FAKE_LLM)
        os.environ.pop("RECHECK_INTERNAL", None)
        os.environ["RECHECK_LLM"] = "cmd"
        os.environ["RECHECK_LLM_CMD"] = '"%s" "%s"' % (sys.executable, fake)
        os.environ["FAKE_LOG"] = os.path.join(self.aux, "log.txt")
        os.environ["FAKE_JUDGE"] = os.path.join(self.aux, "judge.json")
        os.environ["FAKE_EXTRACT"] = os.path.join(self.aux, "extract.json")
        self.set_extract([])
        self.set_judge("unclear", "기본값")

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.aux, ignore_errors=True)
        super().tearDown()

    def set_extract(self, findings):
        with open(os.environ["FAKE_EXTRACT"], "w") as fh:
            json.dump({"findings": findings}, fh, ensure_ascii=False)

    def set_judge(self, verdict, reason):
        with open(os.environ["FAKE_JUDGE"], "w") as fh:
            json.dump({"verdict": verdict, "reason": reason}, fh, ensure_ascii=False)

    def log(self):
        path = os.environ["FAKE_LOG"]
        if not os.path.exists(path):
            return ""
        with open(path) as fh:
            return fh.read()

    def findings(self):
        return self.led.findings(self.sess.id)

    def wait_for(self, cond, seconds=20):
        end = time.time() + seconds
        while time.time() < end:
            if cond():
                return True
            time.sleep(0.2)
        return False

    def run_hook(self, action, payload, env=None):
        full = dict(os.environ)
        full.update(env or {})
        return subprocess.run([sys.executable, MAIN, "hook", action], input=json.dumps(payload).encode(),
                              cwd="/", env=full, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


class TestLlm(unittest.TestCase):
    def test_extract_json(self):
        self.assertEqual(llm.extract_json('{"a": 1}'), {"a": 1})
        self.assertEqual(llm.extract_json('설명입니다.\n```json\n{"a": {"b": 2}}\n```\n끝'), {"a": {"b": 2}})
        with self.assertRaises(llm.LLMError):
            llm.extract_json("JSON 없음")
        with self.assertRaises(llm.LLMError):
            llm.extract_json("[1, 2]")

    def test_backend_selection(self):
        with self.assertRaises(llm.LLMUnavailable):
            llm.pick_backend({"llm": "cmd", "cmd": ""})
        with self.assertRaises(llm.LLMUnavailable):
            llm.pick_backend({"llm": "이상한값"})
        self.assertEqual(llm.pick_backend({"llm": "auto", "cmd": "cat"}), "cmd")

    def test_cli_backend_isolates_the_call(self):
        """가짜 `claude`로 우리 쪽 호출 방식만 확인한다 (실제 CLI의 동작은 검증하지 않는다)."""
        tmp = os.path.realpath(tempfile.mkdtemp(prefix="recheck-cli-"))
        old_path = os.environ["PATH"]
        try:
            record = os.path.join(tmp, "record.json")
            script = os.path.join(tmp, "claude")
            with open(script, "w") as fh:
                fh.write("#!%s\nimport json, os, sys\n" % sys.executable)
                fh.write("json.dump({'argv': sys.argv[1:], 'cwd': os.getcwd(), "
                         "'internal': os.environ.get('RECHECK_INTERNAL')}, open(%r, 'w'))\n" % record)
                fh.write("print(json.dumps({'is_error': False, 'result': '```json\\n{\"verdict\": \"resolved\", "
                         "\"reason\": \"ok\"}\\n```'}))\n")
            os.chmod(script, os.stat(script).st_mode | stat.S_IEXEC)
            os.environ["PATH"] = tmp + os.pathsep + old_path
            got = llm.complete_json({"llm": "cli", "model": "claude-opus-5-6"}, "시스템", "질문", review.JUDGE_SCHEMA)
            self.assertEqual(got, {"verdict": "resolved", "reason": "ok"})
            with open(record) as fh:
                rec = json.load(fh)
            self.assertEqual(rec["internal"], "1")
            self.assertNotEqual(rec["cwd"], os.getcwd())
            argv = rec["argv"]
            self.assertEqual(argv[0], "-p")
            self.assertIn("질문", argv[1])
            self.assertEqual(argv[argv.index("--model") + 1], "claude-opus-5-6")
            self.assertEqual(argv[argv.index("--system-prompt") + 1], "시스템")
            self.assertEqual(argv[argv.index("--tools") + 1], "")
            self.assertEqual(json.loads(argv[argv.index("--settings") + 1]), {"disableAllHooks": True})
        finally:
            os.environ["PATH"] = old_path
            shutil.rmtree(tmp, ignore_errors=True)

    def test_api_backend_request_shape(self):
        """가짜 anthropic 모듈로 요청 형태와 재시도만 확인한다 (실제 API는 호출하지 않는다)."""
        calls = []

        class Block:
            def __init__(self, type_, text=""):
                self.type, self.text = type_, text

        class Resp:
            def __init__(self, stop, text):
                self.stop_reason = stop
                self.content = [Block("thinking"), Block("text", text)]

        class Messages:
            def __init__(self, kind, queue):
                self.kind, self.queue = kind, queue

            def create(self, **kw):
                calls.append((self.kind, kw))
                return self.queue.pop(0)

        queue = [Resp("schema_enforcement_failed", "{"), Resp("end_turn", '{"verdict": "unclear", "reason": "r"}'),
                 Resp("end_turn", '{"findings": []}'), Resp("refusal", "")]
        fake = types.ModuleType("anthropic")

        class Client:
            def __init__(self):
                self.messages = Messages("plain", queue)
                self.beta = types.SimpleNamespace(messages=Messages("beta", queue))

        fake.Anthropic = Client
        for name in ("AuthenticationError", "PermissionDeniedError", "NotFoundError", "RateLimitError",
                     "APIStatusError", "APIConnectionError"):
            setattr(fake, name, type(name, (Exception,), {}))
        saved = sys.modules.get("anthropic")
        sys.modules["anthropic"] = fake
        try:
            got = llm._api("claude-opus-5-6", "sys", "user", review.JUDGE_SCHEMA)
            self.assertEqual(got["verdict"], "unclear")
            self.assertEqual([k for k, _ in calls], ["beta", "beta"])  # 스키마 불일치 뒤 한 번 재시도
            kw = calls[0][1]
            self.assertEqual(kw["betas"], ["server-side-fallback-2026-07-01"])
            self.assertEqual(kw["fallbacks"], "default")
            self.assertEqual(kw["output_config"]["effort"], "medium")
            self.assertEqual(kw["output_config"]["format"]["type"], "json_schema")
            self.assertNotIn("thinking", kw)
            self.assertNotIn("temperature", kw)
            # 대체 모델을 지원하지 않는 모델은 일반 경로로 보낸다
            llm._api("claude-haiku-5-5", "sys", "user", review.EXTRACT_SCHEMA)
            self.assertEqual(calls[-1][0], "plain")
            self.assertNotIn("fallbacks", calls[-1][1])
            with self.assertRaises(llm.LLMError):
                llm._api("claude-opus-5-6", "sys", "user", review.JUDGE_SCHEMA)
        finally:
            if saved is None:
                sys.modules.pop("anthropic", None)
            else:
                sys.modules["anthropic"] = saved


class TestLedgerMigration(unittest.TestCase):
    def test_stage1_ledger_opens(self):
        d = tempfile.mkdtemp(prefix="recheck-mig-")
        try:
            db = sqlite3.connect(os.path.join(d, "ledger.db"))
            db.execute(
                "CREATE TABLE finding(session_id TEXT, id INTEGER, file TEXT, line_start INTEGER, "
                "line_end INTEGER, anchor_round INTEGER, message TEXT, check_cmd TEXT, status TEXT, "
                "created_round INTEGER, changed_rounds TEXT, resolved_by TEXT, check_round INTEGER, "
                "check_ok INTEGER, check_output TEXT, reopened_round INTEGER, PRIMARY KEY(session_id, id))")
            db.execute("INSERT INTO finding(session_id, id, file, message, status, created_round, changed_rounds) "
                       "VALUES('s', 1, 'a.py', '예전 지적', 'open', 1, '[]')")
            db.commit()
            db.close()
            led = Ledger(d)
            f = led.findings("s")[0]
            self.assertEqual((f.message, f.source, f.judge_verdict), ("예전 지적", "user", None))
            f.judge_verdict = "resolved"
            led.save_finding("s", f)
            self.assertEqual(led.findings("s")[0].judge_verdict, "resolved")
            self.assertEqual(led.config()["model"], "claude-opus-5-6")
            led.close()
        finally:
            shutil.rmtree(d, ignore_errors=True)


class TestExtract(Stage2):
    def test_own_prompt_is_stripped(self):
        text = core.PROMPT_HEADER + "\n\n1. [F1] a.py:3\n   내용\n   (직전 회차에서 ...)\n2. [F2] (전체)\n   둘째\n\n그리고 b.py도 봐줘"
        self.assertEqual(review.strip_own_prompt(text).strip(), "그리고 b.py도 봐줘")

    def test_extract_anchors_and_marks_auto(self):
        v = self.round1()
        target = self.item_at(v, "a.py", "w = 40")
        self.set_extract([
            {"target": target.id, "message": "w는 음수여야 함"},
            {"target": "b.py:5-6", "message": "two 이름 변경"},
            {"target": "없는/파일.py:3", "message": "위치를 모르는 지적"},
            {"target": "", "message": "  "},
        ])
        found = review.extract_findings(self.repo, self.led, self.sess, "w가 양수면 안 돼. two 이름도 바꿔줘.")
        self.assertEqual([(f.loc(), f.source) for f in found],
                         [("a.py:17", "auto"), ("b.py:5-6", "auto"), ("(전체)", "auto")])
        sent = self.log()
        self.assertIn("w가 양수면 안 돼", sent)
        self.assertIn("[%s] a.py:17" % target.id, sent)
        self.assertIn("+    w = 40", sent)
        # 다음 추출에는 방금 넣은 지적이 '기존 지적'으로 전달된다
        review.extract_findings(self.repo, self.led, self.sess, "또 다른 말")
        self.assertIn("F1 a.py:17: w는 음수여야 함", self.log())

    def test_no_llm_call_for_commands_and_own_prompt(self):
        self.round1()
        self.led.add_finding(self.sess.id, "a.py", 2, 2, 1, "기존", None)
        own = core.build_prompt(self.view())
        for text in ("/clear", own, " "):
            self.assertEqual(review.extract_findings(self.repo, self.led, self.sess, text), [])
        self.assertEqual(self.log(), "")

    def test_inbox_goes_back_to_pending_when_llm_missing(self):
        self.round1()
        self.led.add_message(self.sess.id, 1, "이 부분 고쳐줘")
        os.environ["RECHECK_LLM_CMD"] = ""
        res = review.process_inbox(self.repo, self.led, self.sess)
        self.assertIsNone(res[0][1])
        self.assertEqual(self.led.messages(self.sess.id)[0].status, "pending")

    def test_prompt_hook_queues_and_worker_extracts(self):
        v = self.round1()
        target = self.item_at(v, "b.py", "return 100")
        self.set_extract([{"target": target.id, "message": "100이 아니라 10"}])
        payload = {"cwd": self.dir, "hook_event_name": "UserPromptSubmit", "prompt": "b.py 값은 100이 아니라 10이야"}
        # recheck가 띄운 LLM 호출 안에서는 아무것도 하지 않는다
        p = self.run_hook("prompt", payload, env={"RECHECK_INTERNAL": "1"})
        self.assertEqual((p.returncode, p.stdout), (0, b""))
        self.assertEqual(self.led.messages(self.sess.id), [])

        p = self.run_hook("prompt", payload)
        self.assertEqual((p.returncode, p.stdout), (0, b""), p.stderr)  # 모델 문맥에 아무것도 넣지 않는다
        self.assertTrue(self.wait_for(lambda: self.findings()), "작업자가 지적을 넣지 않음")
        f = self.findings()[0]
        self.assertEqual((f.loc(), f.source, f.created_round), ("b.py:2", "auto", 1))
        self.assertTrue(self.wait_for(lambda: self.led.messages(self.sess.id)[0].status == "done"))
        self.assertEqual(self.led.messages(self.sess.id)[0].result, "F1")

    def test_prompt_hook_ignores_first_task_message(self):
        self.start()
        p = self.run_hook("prompt", {"cwd": self.dir, "prompt": "로그인 기능을 만들어줘"})
        self.assertEqual((p.returncode, p.stdout), (0, b""))
        self.assertEqual(self.led.messages(self.sess.id), [])


class TestJudge(Stage2):
    def fix_round(self):
        v = self.round1()
        a2 = self.item_at(v, "a.py", "w = 40")
        f = self.led.add_finding(self.sess.id, "a.py", a2.hunk.new_start, a2.hunk.new_start, 1, "w는 음수여야 함", None)
        self.edit("a.py", "w = 40", "w = -40")
        return f

    def test_judge_records_verdict_without_resolving(self):
        f = self.fix_round()
        self.assertEqual(review.judge_findings(self.repo, self.led, self.sess), [])  # 아직 같은 회차
        self.snap()
        late = self.led.add_finding(self.sess.id, "b.py", 2, 2, 2, "이번 회차에 새로 단 지적", None)
        self.set_judge("resolved", "`w = -40`으로 바뀜")
        judged = review.judge_findings(self.repo, self.led, self.sess)
        self.assertEqual([x.id for x in judged], [f.id])

        sent = self.log()
        self.assertIn("내용: w는 음수여야 함", sent)
        self.assertIn(">   17      w = -40", sent)
        self.assertIn("-    w = 40\n+    w = -40", sent)
        self.assertNotIn(late.message, sent)

        fv = {x.finding.id: x for x in self.view().findings}[f.id]
        self.assertEqual(fv.finding.status, "open")  # 확정은 사람이 한다
        self.assertEqual((fv.judge, fv.judge_reason), ("resolved", "`w = -40`으로 바뀜"))
        self.assertIn("AI 해결로 봄", fv.text)
        # 해결로 본 지적은 수정 요청문에서 빠진다 (새 지적만 남음)
        self.assertNotIn("[F%d]" % f.id, core.build_prompt(self.view()))
        self.assertIn("[F%d]" % f.id, core.build_prompt(self.view(), include_resolved=True))
        self.assertEqual(review.judge_findings(self.repo, self.led, self.sess), [])  # 같은 회차 재판정 안 함
        self.assertEqual(len(review.judge_findings(self.repo, self.led, self.sess, force=True)), 1)

    def test_not_resolved_reason_goes_into_prompt_and_expires_next_round(self):
        f = self.fix_round()
        self.snap()
        self.set_judge("not_resolved", "부호만 바뀌고 검증이 없음")
        review.judge_findings(self.repo, self.led, self.sess)
        self.assertIn("(별도 모델 판정: 미해결. 부호만 바뀌고 검증이 없음)", core.build_prompt(self.view()))
        # 다음 회차에는 지난 판정을 보여주지 않는다
        self.edit("b.py", "return 2", "return 200")
        self.snap()
        fv = {x.finding.id: x for x in self.view().findings}[f.id]
        self.assertEqual(fv.judge, "")
        self.assertNotIn("AI", fv.text)

    def test_judge_keeps_status_changed_meanwhile(self):
        f = self.fix_round()
        self.snap()
        real = review.llm.complete_json

        def slow(cfg, system, user, schema):
            cur = [x for x in self.led.findings(self.sess.id) if x.id == f.id][0]
            cur.status, cur.resolved_by = "resolved", "user"  # 모델을 기다리는 사이 사용자가 해결 처리
            self.led.save_finding(self.sess.id, cur)
            return real(cfg, system, user, schema)

        review.llm.complete_json = slow
        try:
            review.judge_findings(self.repo, self.led, self.sess)
        finally:
            review.llm.complete_json = real
        self.assertEqual(self.findings()[0].status, "resolved")

    def test_large_diff_is_truncated_and_said_so(self):
        f = self.fix_round()
        self.write("big.txt", "".join("line %d\n" % i for i in range(20000)))
        self.snap()
        self.set_judge("resolved", "바뀜")
        review.judge_findings(self.repo, self.led, self.sess)
        sent = self.log()
        self.assertIn("diff가 커서 여기서 잘림", sent)
        self.assertLess(sent.index("w = -40"), sent.index("line 1\n"))  # 지적이 걸린 파일이 먼저
        self.assertIn("일부만 보고 판정함", self.findings()[0].judge_reason)
        del f

    def test_stop_hook_snapshots_then_judges_in_background(self):
        f = self.fix_round()
        self.set_judge("not_resolved", "아직")
        p = self.run_hook("stop", {"cwd": self.dir, "hook_event_name": "Stop"})
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("지적 판정 중", json.loads(p.stdout.decode())["systemMessage"])
        self.assertTrue(self.wait_for(lambda: self.findings()[0].judge_round == 2), "백그라운드 판정이 끝나지 않음")
        self.assertEqual(self.findings()[0].judge_verdict, "not_resolved")
        # 자동 실행을 끄면 스냅샷만 한다
        self.led.set_config("auto", "off")
        self.edit("b.py", "return 2", "return 222")
        p = self.run_hook("stop", {"cwd": self.dir})
        self.assertNotIn("판정", json.loads(p.stdout.decode())["systemMessage"])
        time.sleep(1.0)
        self.assertEqual(self.findings()[0].judge_round, 2)
        del f


class TestStage2Cli(Stage2):
    def test_commands(self):
        self.cli("start")
        self.edit("a.py", "w = 4", "w = 40")
        self.cli("snap")
        code, out = self.cli("config")
        self.assertIn("model  = claude-opus-5-6", out)
        self.assertIn("실제로 쓰는 LLM 경로: cmd", out)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code, _ = self.cli("config", "auto", "maybe")
        self.assertEqual(code, 1)
        code, out = self.cli("config", "auto", "off")
        self.assertEqual(self.cli("config", "auto")[1].strip(), "off")

        item = json.loads(self.cli("status", "--json")[1])["items"][0]["id"]
        self.set_extract([{"target": item, "message": "w는 음수여야 함"}])
        code, out = self.cli("extract", "w가", "양수면", "안 돼")
        self.assertIn("F1 등록 · a.py:17 · w는 음수여야 함", out)
        code, out = self.cli("status")
        self.assertIn("[자동]", out)

        self.edit("a.py", "w = 40", "w = -40")
        self.cli("snap")
        self.set_judge("resolved", "음수로 바뀜")
        code, out = self.cli("judge")
        self.assertIn("해결로 봄", out)
        self.assertIn("recheck resolve", out)
        code, out = self.cli("status")
        self.assertIn("AI 해결로 봄", out)
        self.assertIn("AI: 음수로 바뀜", out)
        self.assertIn("AI 판정(회차 2): 해결로 봄", self.cli("show", "F1")[1])
        data = json.loads(self.cli("status", "--json")[1])["findings"][0]
        self.assertEqual((data["source"], data["judge"]), ("auto", "resolved"))
        self.assertIn("판정할 지적이 없습니다", self.cli("judge")[1])

        # hook이 쌓아 둔 메시지를 수동으로 처리
        sess = self.led.active()
        self.led.add_message(sess.id, 2, "하나 더: delta 이름도 바꿔")
        self.set_extract([{"target": "a.py", "message": "delta 이름 변경"}])
        code, out = self.cli("extract")
        self.assertIn("F2 등록 · a.py · delta 이름 변경", out)
        self.assertIn("완료", self.cli("inbox")[1])

    def test_llm_missing_is_a_clear_error(self):
        self.cli("start")
        self.edit("a.py", "w = 4", "w = 40")
        self.cli("snap")
        os.environ["RECHECK_LLM_CMD"] = ""
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code, _ = self.cli("extract", "이거 고쳐줘")
        self.assertEqual(code, 1)
        self.assertIn("recheck config cmd", err.getvalue())


if __name__ == "__main__":
    unittest.main()
