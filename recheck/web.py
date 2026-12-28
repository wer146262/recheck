"""브라우저 검토 화면: 이 컴퓨터에서만 접속되는 작은 웹 서버.

- 127.0.0.1에만 바인딩한다.
- 모든 API 요청은 시작할 때 만든 토큰을 헤더로 보내야 한다 (다른 웹 페이지가 몰래 호출하지 못하게).
- Host 헤더가 localhost가 아니면 거절한다 (DNS 리바인딩 방지).
- 셸 명령을 받거나 실행하는 기능(확인 명령)은 화면에 두지 않는다.
"""
from __future__ import annotations

import json
import os
import secrets
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from . import core, i18n, impact, llm, review
from .gitio import GitError, Hunk, Repo, touches
from .i18n import _
from .ledger import Ledger, Round, Session

PKG_DIR = os.path.dirname(os.path.abspath(__file__))
MAX_BODY = 1 << 20
MAX_LINES = 400  # 한 영역에서 화면으로 보내는 줄 수 상한
LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]"}


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def clean(s: str) -> str:
    return s.encode("utf-8", "replace").decode("utf-8")


class App:
    def __init__(self, root: str) -> None:
        self.root = root
        self.token = secrets.token_urlsafe(24)
        self.nonce = secrets.token_urlsafe(12)
        self.lock = threading.Lock()

    # ----- 공통 -----
    def open(self) -> Tuple[Repo, Ledger, Session]:
        repo = Repo.discover(self.root)
        if repo is None:
            raise ApiError(500, _("git 저장소를 찾을 수 없습니다."))
        led = Ledger(repo.state_dir())
        sess = led.active()
        if sess is None:
            led.close()
            raise ApiError(409, _("진행 중인 세션이 없습니다. 터미널에서 `recheck start`를 실행하세요."))
        return repo, led, sess

    def page(self) -> bytes:
        with open(os.path.join(PKG_DIR, "ui.html"), encoding="utf-8") as fh:
            html = fh.read()
        table = json.dumps(i18n.ui_table(), ensure_ascii=False).replace("</", "<\\/")
        return (html.replace("__TOKEN__", self.token).replace("__NONCE__", self.nonce)
                .replace("__LANG__", i18n.lang()).replace("__I18N__", table).encode("utf-8"))

    def rev(self) -> dict:
        """화면이 다시 그려야 하는지 싸게 판단하기 위한 값 (장부가 바뀌면 달라진다)."""
        repo = Repo.discover(self.root)
        path = os.path.join(repo.state_dir(), "ledger.db") if repo else ""
        return {"rev": str(os.stat(path).st_mtime_ns) if path and os.path.exists(path) else "0"}

    # ----- 보기 -----
    def _hunk(self, repo: Repo, rev: str, cache: Dict[str, List[str]], hid: str, h: Hunk) -> dict:
        d = {
            "id": hid, "key": h.key, "file": h.file, "loc": h.loc(), "header": clean(h.header),
            "kind": h.kind, "meta": clean(h.meta), "added_n": len(h.added), "removed_n": len(h.removed),
            "before": [], "removed": [], "added": [], "after": [], "more": 0,
        }
        if h.kind != "text":
            return d
        if h.file not in cache:
            cache[h.file] = [] if h.deleted_file else repo.file_lines(rev, h.file)
        lines = cache[h.file]
        s, e = h.new_iv()
        d["before"] = [[n, clean(lines[n - 1])] for n in range(max(1, s - 3), s) if n <= len(lines)]
        d["removed"] = [clean(l) for l in h.removed[:MAX_LINES]]
        d["added"] = [[s + i, clean(l)] for i, l in enumerate(h.added[:MAX_LINES])]
        d["after"] = [[n, clean(lines[n - 1])] for n in range(e, e + 3) if 1 <= n <= len(lines)]
        while d["after"] and not d["after"][-1][1].strip():
            d["after"].pop()
        while d["before"] and not d["before"][0][1].strip():
            d["before"].pop(0)
        d["more"] = max(0, len(h.removed) - MAX_LINES) + max(0, len(h.added) - MAX_LINES)
        return d

    def view(self) -> dict:
        repo, led, sess = self.open()
        try:
            view = core.compute_view(repo, led, sess)
            rounds = led.rounds(sess.id)
            cfg = led.config()
            try:
                backend: Optional[str] = llm.pick_backend(cfg)
            except llm.LLMUnavailable:
                backend = None
            rev = rounds[-1].commit if rounds else sess.base
            cache: Dict[str, List[str]] = {}
            repo.prefetch(rev, [it.hunk.file for it in view.items if not it.hunk.deleted_file]
                          + [h.file for _hid, h in view.approved if not h.deleted_file])
            def noted(h: Hunk) -> List[str]:
                """이 영역에 걸친 열린 지적 (대응 여부와 상관없이 화면에 붙여 보여 준다)."""
                out = []
                for fv in view.open_findings:
                    f = fv.finding
                    if f.file != h.file or f.start is None:
                        continue
                    if h.kind != "text" or touches((f.start, (f.end or f.start) + 1), h.new_iv()):
                        out.append(f.fid)
                return out

            items = []
            for it in view.items:
                d = self._hunk(repo, rev, cache, it.id, it.hunk)
                same = (len(it.inter) == 1 and it.inter[0].removed == it.hunk.removed
                        and it.inter[0].added == it.hunk.added)
                d.update({
                    "category": it.category, "label": it.label,
                    "findings": sorted(set(["F%d" % i for i in it.findings] + noted(it.hunk)),
                                       key=lambda s: int(s[1:])),
                    "inter": [] if same else [
                        {"removed": [clean(l) for l in ih.removed[:MAX_LINES]],
                         "added": [clean(l) for l in ih.added[:MAX_LINES]]} for ih in it.inter],
                })
                items.append(d)
            warn_by_key: Dict[str, List[dict]] = {}
            for w in view.warnings:
                warn_by_key.setdefault(w.hunk.key, []).append({"key": w.key, "text": w.text(), "kind": w.kind})
            approved = []
            for hid, h in view.approved:
                d = self._hunk(repo, rev, cache, hid, h)
                d["warnings"] = warn_by_key.get(h.key, [])
                d["findings"] = noted(h)
                approved.append(d)
            return {
                "session": {"id": sess.id, "base": sess.base[:7], "base_label": sess.base_label,
                            "goal": sess.goal or ""},
                "round": view.round_n, "stale": view.stale, "done": view.done,
                "stats": {
                    "total_hunks": view.total_hunks, "total_lines": view.total_lines,
                    "review_hunks": len(view.items), "review_lines": view.review_lines,
                    "approved_hunks": len(view.approved), "approved_lines": view.approved_lines,
                },
                "items": items,
                "approved": approved,
                "reverted": [{"loc": h.loc(), "text": clean(" / ".join(h.added) or " / ".join(h.removed))[:200]}
                             for h in view.reverted],
                "warnings": [{"key": w.key, "id": w.hunk_id, "hunk_key": w.hunk.key, "loc": w.hunk.loc(),
                              "text": w.text(), "kind": w.kind} for w in view.warnings],
                "warning_groups": [{
                    "text": g.text(), "kind": g.first.kind, "symbol": g.first.symbol,
                    "keys": [w.key for w in g.members],
                    "members": [{"hunk_key": w.hunk.key, "loc": w.hunk.loc()} for w in g.members],
                } for g in impact.group_warnings(view.warnings)],
                "findings": [{
                    "id": fv.finding.fid, "n": fv.finding.id, "status": fv.finding.status,
                    "verdict": fv.verdict, "text": fv.text, "loc": fv.finding.loc(),
                    "message": clean(fv.finding.message), "source": fv.finding.source,
                    "judge": fv.judge, "judge_reason": clean(fv.judge_reason), "hint": fv.hint,
                    "items": fv.items, "check": fv.finding.check_cmd or "",
                } for fv in view.findings],
                "llm": backend, "model": llm.settings(cfg)["model"],
            }
        finally:
            led.close()

    def prompt(self, include_resolved: bool) -> dict:
        repo, led, sess = self.open()
        try:
            view = core.compute_view(repo, led, sess, check_stale=False, with_impact=False)
            skipped = [] if include_resolved else [
                fv.finding.fid for fv in view.open_findings if fv.judge == "resolved"]
            return {"text": core.build_prompt(view, include_resolved=include_resolved), "skipped": skipped}
        finally:
            led.close()

    # ----- 동작 -----
    def act(self, name: str, body: dict) -> dict:
        if name not in ("snap", "judge", "ok", "unok", "ack", "note", "finding"):
            raise ApiError(404, _("알 수 없는 요청입니다."))
        repo, led, sess = self.open()
        try:
            if name == "snap":
                r = core.snapshot(repo, led, sess)
                return {"round": r.n if r else None}
            if name == "judge":
                try:
                    judged = review.judge_findings(repo, led, sess, force=bool(body.get("force")))
                except llm.LLMError as e:
                    raise ApiError(400, str(e))
                return {"judged": len(judged)}

            view = core.compute_view(repo, led, sess, check_stale=False, with_impact=name == "ack")
            if view.round_n == 0:
                raise ApiError(409, _("아직 기록된 회차가 없습니다."))
            keys = body.get("keys") or []
            if not isinstance(keys, list):
                raise ApiError(400, _("keys는 목록이어야 합니다."))
            if name == "ok":
                pool = {it.hunk.key: it.hunk for it in view.items}
                done = [k for k in keys if k in pool]
                for k in done:
                    led.approve(sess.id, k, view.round_n, pool[k].file)
                return {"approved": len(done)}
            if name == "unok":
                pool = {h.key for _hid, h in view.approved}
                done = [k for k in keys if k in pool]
                for k in done:
                    led.unapprove(sess.id, k)
                return {"unapproved": len(done)}
            if name == "ack":
                pool = {w.key for w in view.warnings}
                done = [k for k in keys if k in pool]
                for k in done:
                    led.ack(sess.id, k)
                return {"acked": len(done)}
            if name == "note":
                message = str(body.get("message") or "").strip()
                if not message:
                    raise ApiError(400, _("지적 내용을 적어 주세요."))
                file = start = end = None
                key = body.get("key")
                if key:
                    pool = {it.hunk.key: it.hunk for it in view.items}
                    pool.update({h.key: h for _hid, h in view.approved})
                    if key not in pool:
                        raise ApiError(404, _("그 영역은 지금 회차에 없습니다. 화면을 새로 고치세요."))
                    h = pool[key]
                    file = h.file
                    if h.kind == "text":
                        s, e = h.new_iv()
                        start, end = (s, e - 1) if e > s else (max(1, h.new_start),) * 2
                f = led.add_finding(sess.id, file, start, end, view.round_n, message, None)
                return {"finding": f.fid}
            if name == "finding":
                action = body.get("action")
                status = {"resolve": "resolved", "reopen": "open", "drop": "dropped"}.get(action)
                if status is None:
                    raise ApiError(400, _("알 수 없는 동작입니다."))
                f = next((x for x in led.findings(sess.id) if x.fid == body.get("id")), None)
                if f is None:
                    raise ApiError(404, _("지적을 찾을 수 없습니다."))
                f.status = status
                f.resolved_by = "user" if status == "resolved" else None
                if status == "open":
                    f.reopened_round = view.round_n
                led.save_finding(sess.id, f)
                return {"finding": f.fid, "status": status}
            raise ApiError(404, _("알 수 없는 요청입니다."))
        finally:
            led.close()


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "recheck"

        def log_message(self, fmt, *args):  # 터미널을 어지럽히지 않는다
            return

        def _send(self, status: int, body: bytes, ctype: str, extra: Optional[dict] = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, data: dict) -> None:
            self._send(status, json.dumps(data, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

        def _guard(self, api: bool) -> bool:
            host = self.headers.get("Host", "")
            name = host.rsplit(":", 1)[0] if not host.endswith("]") else host
            if name not in LOCAL_HOSTS:
                self._json(403, {"error": _("이 주소로는 접속할 수 없습니다.")})
                return False
            if api and not secrets.compare_digest(self.headers.get("X-Recheck-Token", ""), app.token):
                self._json(403, {"error": _("토큰이 맞지 않습니다. 페이지를 새로 고치세요.")})
                return False
            return True

        def _run(self, fn) -> None:
            try:
                self._json(200, fn())
            except ApiError as e:
                self._json(e.status, {"error": e.message})
            except GitError as e:
                self._json(500, {"error": str(e)})
            except Exception as e:  # noqa: BLE001
                self._json(500, {"error": _("내부 오류: %s") % e})

        def do_GET(self):  # noqa: N802
            url = urlparse(self.path)
            if url.path == "/":
                if not self._guard(api=False):
                    return
                csp = ("default-src 'none'; style-src 'nonce-%s'; script-src 'nonce-%s'; "
                       "connect-src 'self'; base-uri 'none'; form-action 'none'" % (app.nonce, app.nonce))
                self._send(200, app.page(), "text/html; charset=utf-8",
                           {"Content-Security-Policy": csp, "Referrer-Policy": "no-referrer"})
                return
            if not url.path.startswith("/api/"):
                self._json(404, {"error": _("없는 주소입니다.")})
                return
            if not self._guard(api=True):
                return
            if url.path == "/api/rev":
                self._run(app.rev)
            elif url.path == "/api/view":
                with app.lock:
                    self._run(app.view)
            elif url.path == "/api/prompt":
                include = parse_qs(url.query).get("all", ["0"])[0] == "1"
                with app.lock:
                    self._run(lambda: app.prompt(include))
            else:
                self._json(404, {"error": _("없는 주소입니다.")})

        def do_POST(self):  # noqa: N802
            url = urlparse(self.path)
            if not url.path.startswith("/api/"):
                self._json(404, {"error": _("없는 주소입니다.")})
                return
            if not self._guard(api=True):
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            if length < 0 or length > MAX_BODY:
                self._json(413, {"error": _("요청이 너무 큽니다.")})
                return
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            except ValueError:
                body = None
            if not isinstance(body, dict):
                self._json(400, {"error": _("요청 본문이 JSON 객체가 아닙니다.")})
                return
            name = url.path[len("/api/"):]
            with app.lock:
                self._run(lambda: app.act(name, body))

    return Handler


def make_server(root: str, port: int = 0) -> Tuple[ThreadingHTTPServer, App]:
    app = App(root)
    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", port), make_handler(app))
    except OSError:
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    httpd.daemon_threads = True
    return httpd, app


def serve(root: str, port: int = 8787, open_browser: bool = True) -> int:
    httpd, _app = make_server(root, port)
    url = "http://127.0.0.1:%d/" % httpd.server_address[1]
    print(_("검토 화면: %s  (끝내려면 Ctrl+C)") % url, flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0
