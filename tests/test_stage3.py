import http.client
import json
import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from recheck import impact, web  # noqa: E402
from test_recheck import Sandbox  # noqa: E402

PRICING = """def compute_total(items):
    total = sum(items)
    return total


def format_price(value):
    return "%.2f" % value
"""

CART = """from pricing import compute_total


def checkout(items):
    return compute_total(items)
"""

M1 = """def process(job):
    return job + 1
"""

M2 = """def process(job):
    return job + 2
"""

USER = """from m1 import process


def run_jobs(jobs):
    return [j for j in jobs]
"""


class Stage3(Sandbox):
    def setUp(self):
        super().setUp()
        for name, text in (("pricing.py", PRICING), ("cart.py", CART), ("m1.py", M1), ("m2.py", M2),
                           ("user.py", USER)):
            self.write(name, text)
        self.sh("git", "add", "-A")
        self.sh("git", "commit", "-q", "-m", "more")
        self.start()

    def approve_at(self, file, text):
        view = self.view()
        self.approve(view, self.item_at(view, file, text))

    def approved_cart_then_pricing_changes(self):
        """cart.py의 변경을 승인한 뒤, 그 코드가 부르는 compute_total의 본문이 바뀐다."""
        self.edit("cart.py", "    return compute_total(items)",
                  "    amount = compute_total(items)\n    return round(amount, 2)")
        self.snap()
        self.approve_at("cart.py", "amount = compute_total")
        self.edit("pricing.py", "total = sum(items)", "total = sum(items) * 1.1")
        self.snap()
        return self.view()


class TestDefs(unittest.TestCase):
    def names(self, path, text):
        return [(d.name, d.start, d.end) for d in impact.find_defs(path, text.split("\n"))]

    def test_python(self):
        text = "import os\n\nLIMIT = 3\n\nclass Box:\n    def put(self, v):\n        self.v = v\n\n    async def take(self):\n        return self.v\n\ndef free(\n    a,\n    b,\n):\n    return a\n"
        self.assertEqual(self.names("x.py", text),
                         [("LIMIT", 3, 3), ("Box", 5, 10), ("put", 6, 7), ("take", 9, 10), ("free", 12, 16)])

    def test_javascript(self):
        text = "export function load(id) {\n  return id;\n}\n\nconst save = async (row) => {\n  await put(row);\n};\n\nclass Store {\n  fetchAll(q) {\n    if (q) {\n      return 1;\n    }\n    return 2;\n  }\n}\n"
        got = self.names("x.ts", text)
        self.assertEqual([g[0] for g in got], ["load", "save", "Store", "fetchAll"])
        self.assertEqual(got[0], ("load", 1, 3))
        self.assertEqual(got[3], ("fetchAll", 10, 15))

    def test_other_languages(self):
        self.assertEqual(self.names("x.go", "func (s *Srv) Handle(w http.ResponseWriter) {\n\treturn\n}\n"),
                         [("Handle", 1, 3)])
        self.assertEqual(self.names("x.rs", "pub async fn fetch_all(db: &Db) -> Vec<Row> {\n    vec![]\n}\n"),
                         [("fetch_all", 1, 3)])
        java = "public class Cart {\n    private int total(List<Item> items) {\n        return 0;\n    }\n}\n"
        self.assertEqual([n for n, _, _ in self.names("Cart.java", java)], ["Cart", "total"])

    def test_control_flow_is_not_a_definition(self):
        java = "class A {\n    void run() {\n        if (ready(x)) {\n            return go(x);\n        }\n        else if (other(y)) {\n        }\n    }\n}\n"
        self.assertEqual([n for n, _, _ in self.names("A.java", java)], ["A", "run"])
        js = "function f() {\n  if (a) {\n  }\n  for (const x of y) {\n  }\n  while (z) {\n  }\n}\n"
        self.assertEqual([n for n, _, _ in self.names("a.js", js)], ["f"])

    def test_uses(self):
        uses = impact.find_uses("x.ts", ["const row = usage.withinStorage(client) // see makeReport",
                                         "this.service.cover(id); log('formatPrice')"])
        self.assertEqual(sorted(uses), ["client", "cover", "log", "row", "service", "usage", "withinStorage"])
        u = uses["withinStorage"][0]
        self.assertEqual((u.dotted, u.qualifier, u.offset), (True, "usage", 0))
        self.assertEqual((uses["cover"][0].qualifier, uses["cover"][0].offset), ("service", 1))
        self.assertFalse(uses["client"][0].dotted)
        self.assertEqual(sorted(impact.find_uses("x.py", ["total = compute(a)  # see helper_fn"])), ["compute", "total"])

    def test_module_name_and_test_paths(self):
        self.assertEqual(impact.module_name("apps/api/src/usage/index.mjs"), "usage")
        self.assertEqual(impact.module_name("apps/api/src/community/social.mjs"), "social")
        self.assertEqual(impact.module_name("a/notifications.test.mjs"), "notifications")
        for path in ("tests/a.mjs", "src/__tests__/a.ts", "src/a.test.ts", "pkg/a_test.go", "test_a.py", "x/test_a.py"):
            self.assertTrue(impact.is_test_path(path), path)
        for path in ("src/latest.ts", "src/contest/a.py", "attest.go"):
            self.assertFalse(impact.is_test_path(path), path)

    def test_local_const_is_not_a_definition(self):
        text = "export const LIMIT = 3\nexport function f(a) {\n  const bytes = a\n  let owner = a\n  return bytes\n}\n"
        self.assertEqual([n for n, _, _ in self.names("x.mjs", text)], ["LIMIT", "f"])

    def test_defs_touched(self):
        defs = impact.find_defs("pricing.py", PRICING.split("\n"))
        self.assertEqual([d.name for d in impact.defs_touched(defs, (2, 3))], ["compute_total"])
        self.assertEqual([d.name for d in impact.defs_touched(defs, (1, 8))], ["compute_total", "format_price"])
        self.assertEqual(impact.defs_touched(defs, (4, 5)), [])


class TestImpact(Stage3):
    def test_dependency_changed_after_approval(self):
        view = self.approved_cart_then_pricing_changes()
        self.assertEqual(len(view.warnings), 1)
        w = view.warnings[0]
        self.assertEqual((w.kind, w.symbol, w.cause_file), ("dep", "compute_total", "pricing.py"))
        self.assertEqual(w.hunk.file, "cart.py")
        self.assertIn("compute_total", w.text())
        # 승인 자체는 유지된다: 경고는 승인을 무효로 만들지 않는다.
        self.assertIn("cart.py", [h.file for _, h in view.approved])

    def test_caller_changed_after_approval(self):
        self.edit("pricing.py", "total = sum(items)", "total = sum(items) * 1.1")
        self.snap()
        self.approve_at("pricing.py", "* 1.1")
        self.edit("a.py", "def alpha():\n    x = 1", "from pricing import compute_total\n\n\ndef alpha():\n    y0 = 0\n    x = compute_total([1])")
        self.snap()
        view = self.view()
        self.assertEqual([(w.kind, w.symbol, w.cause_file) for w in view.warnings],
                         [("caller", "compute_total", "a.py")])
        self.assertEqual(view.warnings[0].cause_line, 1)  # 그 이름이 처음 나오는 바뀐 줄

    def test_same_name_without_import_is_not_linked(self):
        self.edit("pricing.py", "total = sum(items)", "total = sum(items) * 1.1")
        self.snap()
        self.approve_at("pricing.py", "* 1.1")
        self.edit("a.py", "x = 1", "x = compute_total([1])")  # pricing을 가져오지 않는 파일
        self.snap()
        self.assertEqual(self.view().warnings, [])

    def test_words_in_strings_and_comments_are_not_uses(self):
        self.edit("cart.py", "    return compute_total(items)",
                  "    # format_price is not needed here\n    label = 'format_price'\n    return compute_total(items)")
        self.snap()
        self.approve_at("cart.py", "label = ")
        self.edit("pricing.py", 'return "%.2f" % value', 'return "%.3f" % value')
        self.snap()
        self.assertEqual(self.view().warnings, [])

    def test_local_variable_is_not_a_definition(self):
        self.write("svc.js", "import { load } from './store.js'\n\nexport function run(id) {\n  return load(id)\n}\n")
        self.write("store.js", "export function load(id) {\n  return id\n}\n\nexport function other(x) {\n  return x\n}\n")
        self.sh("git", "add", "-A")
        self.sh("git", "commit", "-q", "-m", "js")
        self.led.end_session(self.sess.id)
        self.start()
        self.edit("svc.js", "  return load(id)", "  const total = load(id)\n  return total")
        self.snap()
        self.approve_at("svc.js", "const total")
        self.edit("store.js", "  return x", "  const total = x + 1\n  return total")  # 다른 함수의 지역 변수 total
        self.snap()
        self.assertEqual(self.view().warnings, [])
        self.edit("store.js", "  return id", "  return String(id)")  # 진짜 의존 대상
        self.snap()
        self.assertEqual([(w.kind, w.symbol) for w in self.view().warnings], [("dep", "load")])

    def test_own_declaration_and_unexported_names(self):
        self.write("svc.js", "import { load } from './store.js'\n\nconst missing = () => new Error('none')\n\nexport function run(id) {\n  return load(id)\n}\n")
        self.write("store.js", "const missing = () => new Error('gone')\nconst pool = makePool()\n\nexport function load(id) {\n  return id\n}\n")
        self.sh("git", "add", "-A")
        self.sh("git", "commit", "-q", "-m", "js")
        self.led.end_session(self.sess.id)
        self.start()
        self.edit("svc.js", "  return load(id)", "  if (!id) throw missing()\n  pool(id)\n  return load(id)")
        self.snap()
        self.approve_at("svc.js", "throw missing()")
        # store.js의 missing과 pool은 내보내지 않은 이름이고, svc.js에는 missing이 따로 있다.
        self.edit("store.js", "new Error('gone')", "new Error('really gone')")
        self.edit("store.js", "const pool = makePool()", "const pool = makePool(2)")
        self.snap()
        self.assertEqual(self.view().warnings, [])

    def test_test_files_are_ignored(self):
        self.edit("pricing.py", "total = sum(items)", "total = sum(items) * 1.1")
        self.snap()
        self.approve_at("pricing.py", "* 1.1")
        self.write("test_pricing.py", "from pricing import compute_total\n\n\ndef test_total():\n    assert compute_total([1]) > 1\n")
        self.snap()
        self.assertEqual(self.view().warnings, [])

    def test_big_container_is_not_owned_by_a_one_line_change(self):
        body = "".join("    v%d = %d\n" % (i, i) for i in range(80))
        self.write("big.py", "def build_everything():\n" + body + "    return v1\n")
        self.sh("git", "add", "-A")
        self.sh("git", "commit", "-q", "-m", "big")
        self.led.end_session(self.sess.id)
        self.start()
        self.edit("big.py", "    v40 = 40\n", "    v40 = 4000\n")
        self.snap()
        self.approve_at("big.py", "v40 = 4000")
        self.edit("a.py", "def alpha():\n    x = 1", "from big import build_everything\n\n\ndef alpha():\n    x = build_everything()")
        self.snap()
        self.assertEqual(self.view().warnings, [])

    def test_grouping(self):
        self.edit("cart.py", "    return compute_total(items)",
                  "    amount = compute_total(items)\n    return round(amount, 2)")
        self.edit("user.py", "from m1 import process", "from m1 import process\nfrom pricing import compute_total")
        self.edit("user.py", "return [j for j in jobs]", "return [compute_total([j]) for j in jobs]")
        self.snap()
        view = self.view()
        for it in list(view.items):
            self.approve(view, it)
        self.edit("pricing.py", "total = sum(items)", "total = sum(items) * 1.1")
        self.snap()
        warnings = self.view().warnings
        # user.py는 가져오는 줄과 쓰는 줄이 따로 승인돼 있어 두 번 걸린다.
        self.assertEqual(sorted(w.hunk.file for w in warnings), ["cart.py", "user.py", "user.py"])
        groups = impact.group_warnings(warnings)
        self.assertEqual(len(groups), 1)
        self.assertEqual(len(groups[0].members), 3)

    def test_unrelated_change_is_quiet(self):
        self.edit("cart.py", "    return compute_total(items)",
                  "    amount = compute_total(items)\n    return round(amount, 2)")
        self.snap()
        self.approve_at("cart.py", "amount = compute_total")
        self.edit("pricing.py", 'return "%.2f" % value', 'return "%.3f" % value')  # format_price만 바뀜
        self.edit("b.py", "return 2", "return 22")
        self.snap()
        self.assertEqual(self.view().warnings, [])

    def test_no_warning_in_same_round_or_first_round(self):
        self.edit("cart.py", "    return compute_total(items)", "    return compute_total(items) + 0")
        self.edit("pricing.py", "total = sum(items)", "total = sum(items) * 1.1")
        self.snap()
        view = self.view()
        self.approve(view, self.item_at(view, "cart.py", "+ 0"))
        self.assertEqual(self.view().warnings, [])  # 같은 회차에서 함께 본 변경은 경고 대상이 아니다

    def test_removed_definition(self):
        self.edit("cart.py", "    return compute_total(items)", "    return compute_total(items) + 0")
        self.snap()
        self.approve_at("cart.py", "+ 0")
        self.edit("pricing.py", "def compute_total(items):", "def sum_total(items):")
        self.snap()
        syms = [(w.kind, w.symbol) for w in self.view().warnings]
        self.assertIn(("dep", "compute_total"), syms)

    def test_ambiguous_name_needs_a_mention(self):
        self.edit("user.py", "return [j for j in jobs]", "return [process(j) for j in jobs]")
        self.snap()
        self.approve_at("user.py", "process(j)")
        self.edit("m2.py", "return job + 2", "return job + 20")
        self.snap()
        self.assertEqual(self.view().warnings, [])  # user.py는 m2를 언급하지 않는다
        self.edit("m1.py", "return job + 1", "return job + 10")
        self.snap()
        self.assertEqual([(w.symbol, w.cause_file) for w in self.view().warnings], [("process", "m1.py")])

    def test_ack_hides_until_cause_changes_again(self):
        view = self.approved_cart_then_pricing_changes()
        self.led.ack(self.sess.id, view.warnings[0].key)
        self.assertEqual(self.view().warnings, [])
        self.edit("pricing.py", "sum(items) * 1.1", "sum(items) * 1.2")
        self.snap()
        again = self.view().warnings
        self.assertEqual(len(again), 1)
        self.assertNotEqual(again[0].key, view.warnings[0].key)

    def test_reapproved_replacement_is_not_reported_as_reverted(self):
        self.edit("b.py", "return 2", "return 22")
        self.snap()
        self.approve_at("b.py", "return 22")
        self.edit("b.py", "return 22", "return 23")
        self.snap()
        view = self.view()
        item = self.item_at(view, "b.py", "return 23")
        self.assertEqual((item.category, view.reverted), ("invalidated", []))
        self.approve(view, item)
        view = self.view()
        self.assertEqual((view.items, view.reverted), ([], []))
        # 정말로 사라진 승인은 여전히 알린다.
        self.edit("b.py", "return 23", "return 2")
        self.snap()
        self.assertEqual(len(self.view().reverted), 1)

    def test_cli_status_ack_and_json(self):
        self.approved_cart_then_pricing_changes()
        code, out = self.cli("status")
        self.assertEqual(code, 0)
        self.assertIn("영향 경고", out)
        self.assertIn("compute_total", out)
        code, out = self.cli("status", "--json")
        data = json.loads(out)
        self.assertEqual(data["warnings"][0]["kind"], "dep")
        self.assertEqual(data["warnings"][0]["cause"], "pricing.py:1")
        code, out = self.cli("show", data["warnings"][0]["id"])
        self.assertIn("⚠", out)
        code, out = self.cli("ack", data["warnings"][0]["id"])
        self.assertEqual(code, 0)
        self.assertIn("1개 확인", out)
        code, out = self.cli("status")
        self.assertNotIn("영향 경고", out)
        code, out = self.cli("ack", "--all")
        self.assertIn("없습니다", out)

    def test_cli_ack_by_symbol(self):
        self.approved_cart_then_pricing_changes()
        code, out = self.cli("ack", "compute_total")
        self.assertEqual(code, 0)
        self.assertIn("1개 확인", out)
        self.assertEqual(self.view().warnings, [])

    def test_chdir_option(self):
        self.approved_cart_then_pricing_changes()
        here = os.getcwd()
        os.chdir(os.path.dirname(self.dir))
        try:
            code, out = self.cli("-C", self.dir, "status")
        finally:
            os.chdir(here)
        self.assertEqual(code, 0)
        self.assertIn("영향 경고", out)


class TestWeb(Stage3):
    def setUp(self):
        super().setUp()
        self.httpd, self.app = web.make_server(self.dir, 0)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
        super().tearDown()

    def call(self, method, path, body=None, token=True, host=None, raw=False):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            headers = {}
            if token:
                headers["X-Recheck-Token"] = self.app.token if token is True else token
            if host:
                headers["Host"] = host
            data = None
            if body is not None:
                data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=data, headers=headers)
            res = conn.getresponse()
            payload = res.read()
            if raw:
                return res.status, dict(res.getheaders()), payload.decode("utf-8")
            return res.status, json.loads(payload.decode("utf-8"))
        finally:
            conn.close()

    def test_page_and_guards(self):
        status, headers, html = self.call("GET", "/", token=False, raw=True)
        self.assertEqual(status, 200)
        self.assertIn(self.app.token, html)
        self.assertNotIn("__TOKEN__", html)
        self.assertNotIn("__NONCE__", html)
        csp = headers["Content-Security-Policy"]
        self.assertIn("default-src 'none'", csp)
        self.assertIn(self.app.nonce, csp)
        self.assertEqual(self.call("GET", "/api/view", token=False)[0], 403)
        self.assertEqual(self.call("GET", "/api/view", token="wrong")[0], 403)
        self.assertEqual(self.call("POST", "/api/ok", {"keys": []}, token=False)[0], 403)
        self.assertEqual(self.call("GET", "/api/view", host="evil.example:80")[0], 403)
        self.assertEqual(self.call("GET", "/", token=False, host="evil.example")[0], 403)
        self.assertEqual(self.call("GET", "/api/view", host="localhost:%d" % self.port)[0], 200)
        self.assertEqual(self.call("GET", "/../recheck/web.py")[0], 404)
        self.assertEqual(self.call("POST", "/api/nope", {})[0], 404)
        self.assertEqual(self.call("POST", "/api/ok", b"[1,2]")[0], 400)
        self.assertEqual(self.call("POST", "/api/ok", b"{not json")[0], 400)

    def test_view_before_first_round(self):
        status, data = self.call("GET", "/api/view")
        self.assertEqual(status, 200)
        self.assertEqual((data["round"], data["items"]), (0, []))
        self.assertEqual(self.call("POST", "/api/ok", {"keys": ["x"]})[0], 409)

    def test_review_flow(self):
        self.edit("cart.py", "    return compute_total(items)",
                  "    amount = compute_total(items)\n    return round(amount, 2)")
        status, out = self.call("POST", "/api/snap", {})
        self.assertEqual((status, out["round"]), (200, 1))
        self.assertEqual(self.call("POST", "/api/snap", {})[1]["round"], None)

        data = self.call("GET", "/api/view")[1]
        self.assertEqual(data["round"], 1)
        self.assertEqual(len(data["items"]), 1)
        item = data["items"][0]
        self.assertEqual(item["file"], "cart.py")
        self.assertEqual(item["removed"], ["    return compute_total(items)"])
        self.assertEqual(item["added"], [[5, "    amount = compute_total(items)"], [6, "    return round(amount, 2)"]])
        self.assertEqual(item["before"][-1], [4, "def checkout(items):"])

        # 지적 등록 → 대기열의 영역에 붙는다
        status, out = self.call("POST", "/api/note", {"key": item["key"], "message": "반올림 자릿수 확인"})
        self.assertEqual((status, out["finding"]), (200, "F1"))
        self.assertEqual(self.call("POST", "/api/note", {"key": item["key"], "message": "  "})[0], 400)
        self.assertEqual(self.call("POST", "/api/note", {"key": "nope", "message": "x"})[0], 404)
        self.assertEqual(self.call("POST", "/api/note", {"message": "전체적으로 테스트 추가"})[1]["finding"], "F2")
        data = self.call("GET", "/api/view")[1]
        f1 = data["findings"][0]
        self.assertEqual((f1["id"], f1["loc"], f1["status"]), ("F1", "cart.py:5-6", "open"))
        self.assertEqual(data["items"][0]["findings"], ["F1"])  # 방금 남긴 지적이 그 영역에 붙어 보인다
        self.assertFalse(data["done"])

        status, out = self.call("GET", "/api/prompt")
        self.assertIn("반올림 자릿수 확인", out["text"])
        self.assertIn("cart.py", out["text"])

        # 승인 → 숨김 목록으로
        self.assertEqual(self.call("POST", "/api/ok", {"keys": [item["key"], "bogus"]})[1]["approved"], 1)
        data = self.call("GET", "/api/view")[1]
        self.assertEqual(data["items"], [])
        self.assertEqual([d["key"] for d in data["approved"]], [item["key"]])

        # 지적 상태 변경
        self.assertEqual(self.call("POST", "/api/finding", {"id": "F1", "action": "resolve"})[1]["status"], "resolved")
        self.assertEqual(self.call("POST", "/api/finding", {"id": "F2", "action": "drop"})[1]["status"], "dropped")
        self.assertEqual(self.call("POST", "/api/finding", {"id": "F9", "action": "resolve"})[0], 404)
        self.assertEqual(self.call("POST", "/api/finding", {"id": "F1", "action": "explode"})[0], 400)
        data = self.call("GET", "/api/view")[1]
        self.assertEqual([(f["id"], f["status"]) for f in data["findings"]], [("F1", "resolved")])
        self.assertTrue(data["done"])
        self.assertEqual(self.call("POST", "/api/finding", {"id": "F1", "action": "reopen"})[1]["status"], "open")

        # 승인 취소
        self.assertEqual(self.call("POST", "/api/unok", {"keys": [item["key"]]})[1]["unapproved"], 1)
        self.assertEqual(len(self.call("GET", "/api/view")[1]["items"]), 1)

    def test_warning_and_ack(self):
        self.approved_cart_then_pricing_changes()
        data = self.call("GET", "/api/view")[1]
        self.assertEqual(len(data["warnings"]), 1)
        w = data["warnings"][0]
        self.assertEqual(w["kind"], "dep")
        self.assertEqual(data["warning_groups"][0]["keys"], [w["key"]])
        self.assertEqual(data["warning_groups"][0]["members"][0]["loc"], "cart.py:5-6")
        approved = [d for d in data["approved"] if d["key"] == w["hunk_key"]][0]
        self.assertEqual(approved["warnings"][0]["key"], w["key"])
        self.assertEqual(self.call("POST", "/api/ack", {"keys": ["bogus"]})[1]["acked"], 0)
        self.assertEqual(self.call("POST", "/api/ack", {"keys": [w["key"]]})[1]["acked"], 1)
        self.assertEqual(self.call("GET", "/api/view")[1]["warnings"], [])

    def test_stale_and_rev(self):
        self.edit("b.py", "return 2", "return 22")
        self.call("POST", "/api/snap", {})
        before = self.call("GET", "/api/rev")[1]["rev"]
        self.assertFalse(self.call("GET", "/api/view")[1]["stale"])
        self.edit("b.py", "return 22", "return 222")
        self.assertTrue(self.call("GET", "/api/view")[1]["stale"])
        self.call("POST", "/api/snap", {})
        self.assertNotEqual(self.call("GET", "/api/rev")[1]["rev"], before)

    def test_judge_without_llm_reports_error(self):
        saved = {k: os.environ.get(k) for k in ("RECHECK_LLM", "RECHECK_LLM_CMD", "PATH")}
        os.environ["RECHECK_LLM"] = "cmd"
        os.environ.pop("RECHECK_LLM_CMD", None)
        try:
            self.edit("b.py", "return 2", "return 22")
            self.call("POST", "/api/snap", {})
            data = self.call("GET", "/api/view")[1]
            self.call("POST", "/api/note", {"key": data["items"][0]["key"], "message": "값 확인"})
            self.edit("b.py", "return 22", "return 23")
            self.call("POST", "/api/snap", {})
            status, out = self.call("POST", "/api/judge", {})
            self.assertEqual(status, 400)
            self.assertIn("error", out)
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
