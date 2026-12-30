"""recheck 명령줄 인터페이스."""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import unicodedata
from typing import List, Optional, Tuple

from . import __version__, core, i18n, llm, review, impact
from .gitio import GitError, Hunk, Repo
from .ledger import CONFIG_DEFAULTS, Finding, Ledger, Round, Session
from .i18n import _

PKG_DIR = os.path.dirname(os.path.abspath(__file__))
FID_RE = re.compile(r"^F(\d+)$")
HEX_RE = re.compile(r"^[0-9a-f]{4,40}$")


class Fail(Exception):
    pass


class Ctx:
    def __init__(self, repo: Repo, led: Ledger, sess: Optional[Session]) -> None:
        self.repo = repo
        self.led = led
        self.sess = sess


# ---------- 출력 도우미 ----------

def use_color() -> bool:
    return sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def col(code: str, s: str) -> str:
    return "\033[%sm%s\033[0m" % (code, s) if use_color() else s


def clean(s: str) -> str:
    return s.encode("utf-8", "replace").decode("utf-8")


def out(s: str = "") -> None:
    print(clean(s))


def width(s: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in s)


def pad(s: str, w: int) -> str:
    return s + " " * max(0, w - width(s))


def first_line(s: str, limit: int = 70) -> str:
    line = s.split("\n")[0]
    return line if len(line) <= limit else line[: limit - 1] + "…"


CAT_COLOR = {"invalidated": "1;31", "response": "33", "scope": "35", "new": "36", "carried": "2"}
VERDICT_COLOR = {"unchanged": "1;31", "check_failed": "1;31", "changed": "33", "look": "33",
                 "new": "36", "resolved": "32"}


# ---------- 공통 ----------

def has_ledger(repo: Repo) -> bool:
    return os.path.isfile(os.path.join(repo.state_dir(create=False), "ledger.db"))


def open_ctx(need_session: bool = True, cwd: Optional[str] = None) -> Ctx:
    repo = Repo.discover(cwd or os.getcwd())
    if repo is None:
        raise Fail(_("git 저장소 안에서 실행해 주세요."))
    no_session = Fail(_("진행 중인 세션이 없습니다. 먼저 `recheck start`를 실행하세요."))
    if need_session and not has_ledger(repo):
        raise no_session  # 장부가 없으면 세션도 없다. 물어본 것만으로 장부를 만들지 않는다.
    led = Ledger(repo.state_dir())
    sess = led.active()
    if need_session and sess is None:
        raise no_session
    return Ctx(repo, led, sess)


def open_existing(cwd: str) -> Optional[Ctx]:
    """hook과 백그라운드 작업자용. 저장소가 아니거나 recheck 세션이 없는 곳에서는
    아무것도 만들지 않고 None을 돌려준다 (모든 세션에서 불려도 흔적을 남기지 않도록)."""
    repo = Repo.discover(cwd)
    if repo is None or not has_ledger(repo):
        return None
    led = Ledger(repo.state_dir())
    sess = led.active()
    if sess is None:
        led.close()
        return None
    return Ctx(repo, led, sess)


def need_round(view: core.View) -> None:
    if view.round_n == 0:
        raise Fail(_("아직 기록된 회차가 없습니다. 변경이 생긴 뒤 `recheck snap`을 실행하세요."))


def stale_warning(view: core.View) -> None:
    if view.stale:
        out(col("33", _("⚠ 마지막 스냅샷 이후 작업 트리가 바뀌었습니다. `recheck snap`으로 새 회차를 기록하세요.")))


def find_hunks(pool: List[Tuple[str, Hunk]], token: str) -> List[Tuple[str, Hunk]]:
    return [(i, h) for i, h in pool if h.key.startswith(token)]


def pick_hunk(pool: List[Tuple[str, Hunk]], token: str) -> Tuple[str, Hunk]:
    if not HEX_RE.match(token):
        raise Fail(_("'%s'은(는) 영역 id가 아닙니다.") % token)
    ms = find_hunks(pool, token)
    if not ms:
        raise Fail(_("영역 '%s'을(를) 찾을 수 없습니다. `recheck`로 현재 id를 확인하세요.") % token)
    if len(ms) > 1:
        raise Fail(_("'%s'에 해당하는 영역이 여러 개입니다. 더 길게 입력하세요.") % token)
    return ms[0]


def pick_finding(ctx: Ctx, token: str) -> Finding:
    m = FID_RE.match(token)
    if not m:
        raise Fail(_("'%s'은(는) 지적 번호가 아닙니다. 예: F1") % token)
    for f in ctx.led.findings(ctx.sess.id):
        if f.id == int(m.group(1)):
            return f
    raise Fail(_("지적 %s을(를) 찾을 수 없습니다.") % token)


def repo_path(repo: Repo, path: str) -> str:
    full = os.path.realpath(os.path.abspath(path))
    rel = os.path.relpath(full, os.path.realpath(repo.root))
    if rel.startswith(".."):
        raise Fail(_("'%s'은(는) 저장소 밖의 경로입니다.") % path)
    return rel.replace(os.sep, "/")


# ---------- 화면 ----------

def render_status(view: core.View, show_all: bool = False) -> None:
    s = view.session
    out(_("%s  세션 %s · 회차 %d · 기준 %s (%s)") % (
        col("1", "recheck"), s.id, view.round_n, s.base[:7], s.base_label))
    if s.goal:
        out(_("목표: %s") % s.goal)
    stale_warning(view)
    if view.round_n == 0:
        out(_("아직 변경이 없습니다. 에이전트 작업이 끝난 뒤 `recheck snap`을 실행하세요."))
        return
    pct = (100 * view.review_lines // view.total_lines) if view.total_lines else 0
    out(_("전체 변경 %d개 영역 %d줄 → 이번에 볼 것 %d개 영역 %d줄 (%d%%)") % (
        view.total_hunks, view.total_lines, len(view.items), view.review_lines, pct))

    if view.findings:
        out()
        out(col("1", _("지적 사항")))
        for fv in view.findings:
            f = fv.finding
            line = "  %s  %s  %s  %s" % (
                pad(f.fid, 4), col(VERDICT_COLOR.get(fv.verdict, "0"), pad(fv.text, 22)),
                pad(f.loc(), 24), first_line(f.message))
            if f.source == "auto":
                line += col("2", _(" [자동]"))
            if fv.items:
                line += "  → " + ", ".join(fv.items)
            out(line)
            if fv.hint:
                out(col("2", "        " + fv.hint))
            if fv.judge_reason:
                out(col("2", "        AI: " + first_line(fv.judge_reason, 110)))

    if view.items:
        out()
        out(col("1", _("봐야 할 영역")))
        for it in view.items:
            h = it.hunk
            out("  %s  %s  %s  %s  %s" % (
                it.id, col(CAT_COLOR[it.category], pad("[%s]" % it.label, 20)),
                pad(h.loc(), 28), pad("+%d -%d" % (len(h.added), len(h.removed)), 8),
                col("2", first_line(h.header, 40))))

    if view.reverted:
        out()
        out(col("1", _("되돌려진 승인")) + _(" (승인했던 변경이 사라졌습니다)"))
        for h in view.reverted:
            out("  %s  %s" % (pad(h.loc(), 28), first_line(" / ".join(h.added) or " / ".join(h.removed), 50)))

    if view.warnings:
        out()
        groups = impact.group_warnings(view.warnings)
        out(col("1", _("영향 경고 %d건") % len(groups))
            + _(" (승인한 코드는 그대로지만 관련 코드가 바뀌었습니다. 확인 후 `recheck ack <id 또는 이름>`)"))
        for g in groups:
            out("  " + col("33", g.text()))
            shown = ["%s %s" % (w.hunk_id, w.hunk.loc()) for w in g.members[:4]]
            more = _(" 외 %d곳") % (len(g.members) - 4) if len(g.members) > 4 else ""
            out(col("2", _("      승인 영역: ") + ", ".join(shown) + more))

    out()
    if view.approved:
        out(col("2", _("숨김: 승인 후 변동 없는 %d개 영역 %d줄") % (len(view.approved), view.approved_lines)))
        if show_all:
            for hid, h in view.approved:
                out(col("2", "  %s  %s  +%d -%d" % (hid, pad(h.loc(), 28), len(h.added), len(h.removed))))
    if view.done:
        out(col("32", _("✓ 검토 완료: 볼 영역과 열린 지적이 없습니다."))
            + (col("33", _(" (영향 경고 %d건은 남아 있습니다)") % len(impact.group_warnings(view.warnings)))
               if view.warnings else ""))
    elif not view.items and view.open_findings:
        out(_("볼 영역은 없지만 열린 지적이 %d개 있습니다. `recheck prompt`로 수정 요청문을 만드세요.") % len(view.open_findings))


def render_item(ctx: Ctx, view: core.View, it: core.Item, cur: Round) -> None:
    h = it.hunk
    out(col("1", "── %s [%s] %s  +%d -%d" % (it.id, it.label, h.loc(), len(h.added), len(h.removed))))
    for fv in view.findings:
        if fv.finding.id in it.findings:
            out(col("33", "   %s: %s" % (fv.finding.fid, first_line(fv.finding.message, 90))))
    if h.kind != "text":
        out("   " + (h.meta or _("내용 변경")))
        return
    if h.header:
        out(col("2", "   @@ " + h.header))
    lines = [] if h.deleted_file else ctx.repo.file_lines(cur.commit, h.file)
    s, e = h.new_iv()
    for ln in range(max(1, s - 3), s):
        if ln <= len(lines):
            out(col("2", "%6d   %s" % (ln, lines[ln - 1])))
    for l in h.removed:
        out(col("31", "       - %s" % l))
    for i, l in enumerate(h.added):
        out(col("32", "%6d + %s" % (s + i, l)))
    for ln in range(e, e + 3):
        if 1 <= ln <= len(lines):
            out(col("2", "%6d   %s" % (ln, lines[ln - 1])))
    same = len(it.inter) == 1 and it.inter[0].removed == h.removed and it.inter[0].added == h.added
    if it.inter and not same:
        out(col("1", _("   직전 회차(%d) 이후 이 영역에서 바뀐 부분:") % (view.round_n - 1)))
        for ih in it.inter:
            for l in ih.removed:
                out(col("31", "       - %s" % l))
            for l in ih.added:
                out(col("32", "       + %s" % l))


def view_json(view: core.View) -> str:
    data = {
        "session": view.session.id, "round": view.round_n, "stale": view.stale,
        "total_hunks": view.total_hunks, "total_lines": view.total_lines,
        "review_hunks": len(view.items), "review_lines": view.review_lines,
        "approved_hunks": len(view.approved), "done": view.done,
        "items": [{
            "id": it.id, "category": it.category, "label": it.label, "file": it.hunk.file,
            "loc": it.hunk.loc(), "added": len(it.hunk.added), "removed": len(it.hunk.removed),
            "findings": ["F%d" % i for i in it.findings],
        } for it in view.items],
        "findings": [{
            "id": fv.finding.fid, "status": fv.finding.status, "verdict": fv.verdict,
            "loc": fv.finding.loc(), "message": fv.finding.message, "items": fv.items,
            "check": fv.finding.check_cmd, "source": fv.finding.source,
            "judge": fv.judge or None, "judge_reason": fv.judge_reason or None,
        } for fv in view.findings],
        "reverted": [h.loc() for h in view.reverted],
        "warnings": [{
            "id": w.hunk_id, "loc": w.hunk.loc(), "kind": w.kind, "symbol": w.symbol,
            "cause": "%s:%d" % (w.cause_file, w.cause_line), "text": w.text(),
        } for w in view.warnings],
    }
    return json.dumps(data, ensure_ascii=False, indent=2)


def brief(view: core.View) -> str:
    return _("볼 것 %d개 영역 %d줄 (전체 %d줄) · 열린 지적 %d개") % (
        len(view.items), view.review_lines, view.total_lines, len(view.open_findings))


# ---------- 명령 ----------

def cmd_start(args) -> int:
    ctx = open_ctx(need_session=False)
    if ctx.sess is not None:
        if not args.force:
            raise Fail(_("이미 진행 중인 세션(%s)이 있습니다. `recheck end`로 끝내거나 --force를 쓰세요.") % ctx.sess.id)
        ctx.repo.delete_refs(ctx.sess.id)
        ctx.led.end_session(ctx.sess.id)
    base, label = ctx.repo.resolve_base(args.base)
    sess = ctx.led.create_session(base, label, args.scope or [], args.goal)
    r = core.snapshot(ctx.repo, ctx.led, sess)
    out(_("세션 %s 시작 · 기준 %s (%s)") % (sess.id, base[:7], label))
    if r:
        out(_("현재 변경을 회차 1로 기록했습니다. `recheck`로 검토 대기열을 확인하세요."))
    else:
        out(_("아직 변경이 없습니다. 에이전트 작업 뒤 `recheck snap`(또는 Stop hook)이 회차를 기록합니다."))
    return 0


def cmd_snap(args) -> int:
    ctx = open_ctx()
    r = core.snapshot(ctx.repo, ctx.led, ctx.sess)
    if args.check:
        core.run_checks(ctx.repo, ctx.led, ctx.sess)
    view = core.compute_view(ctx.repo, ctx.led, ctx.sess, check_stale=False)
    if r is None:
        out(_("변경 없음 (회차 %d 유지) · %s") % (view.round_n, brief(view)))
    else:
        out(_("회차 %d 기록 · %s") % (r.n, brief(view)))
    return 0


def cmd_status(args) -> int:
    ctx = open_ctx()
    view = core.compute_view(ctx.repo, ctx.led, ctx.sess)
    if args.json:
        out(view_json(view))
    else:
        render_status(view, show_all=args.all)
    return 0


def cmd_show(args) -> int:
    ctx = open_ctx()
    view = core.compute_view(ctx.repo, ctx.led, ctx.sess)
    need_round(view)
    stale_warning(view)
    cur = ctx.led.rounds(ctx.sess.id)[-1]
    if not args.ids:
        if not view.items:
            out(_("볼 영역이 없습니다."))
        for it in view.items:
            render_item(ctx, view, it, cur)
            out()
        return 0
    for token in args.ids:
        if FID_RE.match(token):
            f = pick_finding(ctx, token)
            fv = next((x for x in view.findings if x.finding.id == f.id), None)
            out(col("1", "── %s [%s] %s" % (f.fid, fv.text if fv else f.status, f.loc())))
            out("   " + f.message.replace("\n", "\n   "))
            if f.check_cmd:
                out(_("   확인 명령: %s") % f.check_cmd)
                if f.check_round is not None:
                    out(_("   마지막 실행(회차 %d): %s") % (f.check_round, _("통과") if f.check_ok else _("실패")))
                    if not f.check_ok and f.check_output:
                        out(col("2", "   " + f.check_output.strip().replace("\n", "\n   ")))
            if f.judge_verdict:
                out(_("   AI 판정(회차 %d): %s. %s") % (
                    f.judge_round, core.judge_label(f.judge_verdict), f.judge_reason or ""))
            for it in view.items:
                if f.id in it.findings:
                    render_item(ctx, view, it, cur)
        else:
            items = {it.hunk.key: it for it in view.items}
            pool = [(it.id, it.hunk) for it in view.items] + view.approved
            hid, h = pick_hunk(pool, token)
            it = items.get(h.key) or core.Item(hunk=h, id=hid, category="carried", label=_("승인됨"))
            render_item(ctx, view, it, cur)
            for w in view.warnings:
                if w.hunk.key == h.key:
                    out(col("33", "   ⚠ " + w.text()))
        out()
    return 0


def cmd_ok(args) -> int:
    ctx = open_ctx()
    view = core.compute_view(ctx.repo, ctx.led, ctx.sess)
    need_round(view)
    pool = [(it.id, it.hunk) for it in view.items]
    chosen: List[Tuple[str, Hunk]] = []
    if args.all:
        chosen = list(pool)
    if args.file:
        target = repo_path(ctx.repo, args.file)
        chosen += [(i, h) for i, h in pool if h.file == target or h.file.startswith(target.rstrip("/") + "/")]
    for token in args.ids:
        chosen.append(pick_hunk(pool, token))
    if not chosen:
        raise Fail(_("승인할 영역을 지정하세요: id, --file 경로, 또는 --all"))
    keys = set()
    for _hid, h in chosen:
        if h.key not in keys:
            ctx.led.approve(ctx.sess.id, h.key, view.round_n, h.file)
            keys.add(h.key)
    out(_("승인 %d개 영역 · 남은 것 %d개 영역") % (len(keys), len(pool) - len(keys)))
    stale_warning(view)
    return 0


def cmd_unok(args) -> int:
    ctx = open_ctx()
    view = core.compute_view(ctx.repo, ctx.led, ctx.sess, check_stale=False)
    need_round(view)
    for token in args.ids:
        _hid, h = pick_hunk(view.approved, token)
        ctx.led.unapprove(ctx.sess.id, h.key)
        out(_("승인 취소: %s") % h.loc())
    return 0


def cmd_ack(args) -> int:
    ctx = open_ctx()
    view = core.compute_view(ctx.repo, ctx.led, ctx.sess, check_stale=False)
    if not view.warnings:
        out(_("확인할 영향 경고가 없습니다."))
        return 0
    if args.all:
        chosen = list(view.warnings)
    else:
        if not args.ids:
            raise Fail(_("확인할 영역 id를 주거나 --all을 쓰세요."))
        symbols = {w.symbol for w in view.warnings}
        keys = {pick_hunk(view.approved, t)[1].key for t in args.ids if t not in symbols}
        chosen = [w for w in view.warnings if w.hunk.key in keys or w.symbol in args.ids]
    for w in chosen:
        ctx.led.ack(ctx.sess.id, w.key)
    out(_("영향 경고 %d개 확인 · 남은 것 %d개") % (len(chosen), len(view.warnings) - len(chosen)))
    return 0


def cmd_ui(args) -> int:
    from . import web
    ctx = open_ctx()
    return web.serve(ctx.repo.root, port=args.port, open_browser=not args.no_open)


def parse_target(ctx: Ctx, view: core.View, target: str):
    if target == "-":
        return None, None, None
    if HEX_RE.match(target):
        pool = [(it.id, it.hunk) for it in view.items] + view.approved
        ms = find_hunks(pool, target)
        if len(ms) == 1:
            h = ms[0][1]
            if h.kind != "text":
                return h.file, None, None
            s, e = h.new_iv()
            if e > s:
                return h.file, s, e - 1
            line = max(1, h.new_start)
            return h.file, line, line
        if len(ms) > 1:
            raise Fail(_("'%s'에 해당하는 영역이 여러 개입니다. 더 길게 입력하세요.") % target)
    m = re.match(r"^(.+?)(?::(\d+)(?:-(\d+))?)?$", target)
    path = repo_path(ctx.repo, m.group(1))
    if m.group(2) is None:
        return path, None, None
    start = int(m.group(2))
    end = int(m.group(3)) if m.group(3) else start
    if end < start:
        raise Fail(_("줄 범위가 올바르지 않습니다: %s") % target)
    return path, start, end


def cmd_note(args) -> int:
    ctx = open_ctx()
    view = core.compute_view(ctx.repo, ctx.led, ctx.sess)
    need_round(view)
    file, start, end = parse_target(ctx, view, args.target)
    cur = ctx.led.rounds(ctx.sess.id)[-1]
    if file is not None and not ctx.repo.has_file(cur.commit, file):
        out(col("33", _("⚠ %s은(는) 최신 스냅샷에 없는 파일입니다.") % file))
    f = ctx.led.add_finding(ctx.sess.id, file, start, end, view.round_n, " ".join(args.message), args.check)
    out(_("%s 등록 · %s") % (f.fid, f.loc()))
    stale_warning(view)
    return 0


def cmd_findings(args) -> int:
    ctx = open_ctx()
    view = core.compute_view(ctx.repo, ctx.led, ctx.sess, check_stale=False)
    by_id = {fv.finding.id: fv for fv in view.findings}
    allf = ctx.led.findings(ctx.sess.id)
    if not allf:
        out(_("등록된 지적이 없습니다."))
    for f in allf:
        fv = by_id.get(f.id)
        text = fv.text if fv else _("제외")
        out("%s  %s  %s  %s%s" % (pad(f.fid, 4), pad(text, 22), pad(f.loc(), 24), first_line(f.message),
                                  _(" [자동]") if f.source == "auto" else ""))
        if f.check_cmd:
            out(col("2", _("        확인 명령: %s") % f.check_cmd))
    return 0


def set_status(args, status: str, label: str) -> int:
    ctx = open_ctx()
    n = len(ctx.led.rounds(ctx.sess.id))
    for token in args.ids:
        f = pick_finding(ctx, token)
        f.status = status
        f.resolved_by = "user" if status == "resolved" else None
        if status == "open":
            f.reopened_round = n
        ctx.led.save_finding(ctx.sess.id, f)
        out("%s %s" % (f.fid, label))
    return 0


def cmd_check(args) -> int:
    ctx = open_ctx()
    view = core.compute_view(ctx.repo, ctx.led, ctx.sess)
    stale_warning(view)
    results = core.run_checks(ctx.repo, ctx.led, ctx.sess)
    if not results:
        out(_("확인 명령이 붙은 지적이 없습니다. `recheck note <위치> <내용> --check '<명령>'`으로 붙일 수 있습니다."))
        return 0
    failed = 0
    for f, ok, change in results:
        extra = {"resolved": _(" → 해결 처리"), "reopened": _(" → 다시 열림 (재발)")}.get(change, "")
        mark = col("32", _("통과")) if ok else col("1;31", _("실패"))
        out("%s  %s  %s%s" % (pad(f.fid, 4), mark, f.check_cmd, extra))
        failed += 0 if ok else 1
    return 1 if failed else 0


def cmd_prompt(args) -> int:
    ctx = open_ctx()
    view = core.compute_view(ctx.repo, ctx.led, ctx.sess, check_stale=False)
    text = core.build_prompt(view, include_resolved=args.all)
    skipped = [] if args.all else [fv.finding.fid for fv in view.open_findings if fv.judge == "resolved"]
    if skipped:
        ids = ", ".join(skipped)
        sys.stderr.write(_("%s: AI가 해결로 봐서 요청문에서 뺐습니다. 확인 후 `recheck resolve %s`, "
                         "그래도 넣으려면 `recheck prompt --all`.\n") % (ids, " ".join(skipped)))
    if not text:
        if not skipped:
            sys.stderr.write(_("열린 지적이 없습니다.\n"))
        return 0
    sys.stdout.write(clean(text))
    return 0


def cmd_end(args) -> int:
    ctx = open_ctx()
    view = core.compute_view(ctx.repo, ctx.led, ctx.sess, check_stale=False)
    if not args.keep_refs:
        ctx.repo.delete_refs(ctx.sess.id)
    ctx.led.end_session(ctx.sess.id)
    out(_("세션 %s 종료 · 회차 %d · 미검토 %d개 영역 · 열린 지적 %d개") % (
        ctx.sess.id, view.round_n, len(view.items), len(view.open_findings)))
    return 0


def cmd_extract(args) -> int:
    ctx = open_ctx()
    if not ctx.led.rounds(ctx.sess.id):
        raise Fail(_("아직 기록된 회차가 없습니다. 지적은 변경이 기록된 뒤에 추출할 수 있습니다."))
    if args.pending or not args.text:
        results = review.process_inbox(ctx.repo, ctx.led, ctx.sess)
        if not results:
            out(_("처리할 메시지가 없습니다. 직접 넣으려면 `recheck extract \"메시지\"`."))
            return 0
        failed = 0
        for m, found, err in results:
            if found is None:
                failed += 1
                out(_("메시지 #%d  %s") % (m.id, col("1;31", _("실패: ") + err)))
                continue
            out(_("메시지 #%d  %s") % (m.id, first_line(m.text, 60)))
            for f in found:
                out(_("  %s 등록 · %s · %s") % (f.fid, f.loc(), first_line(f.message)))
            if not found:
                out(col("2", _("  지적 없음")))
        return 1 if failed else 0
    text = sys.stdin.read() if args.text == ["-"] else " ".join(args.text)
    found = review.extract_findings(ctx.repo, ctx.led, ctx.sess, text)
    for f in found:
        out(_("%s 등록 · %s · %s") % (f.fid, f.loc(), first_line(f.message)))
    if not found:
        out(_("지적 없음"))
    return 0


def cmd_judge(args) -> int:
    ctx = open_ctx()
    ids = {pick_finding(ctx, t).id for t in args.ids} or None
    judged = review.judge_findings(ctx.repo, ctx.led, ctx.sess, ids, force=args.force or bool(ids))
    if not judged:
        out(_("판정할 지적이 없습니다. 열린 지적이 없거나, 이번 회차에 이미 판정했거나, "
            "이번 회차에 새로 등록된 지적입니다. (다시 하려면 --force)"))
        return 0
    for f in judged:
        label = core.judge_label(f.judge_verdict or "")
        color = {"resolved": "32", "not_resolved": "1;31"}.get(f.judge_verdict or "", "33")
        out("%s  %s  %s  %s" % (pad(f.fid, 4), col(color, pad(label, 10)), pad(f.loc(), 24), first_line(f.message)))
        out(col("2", "      " + (f.judge_reason or "")))
    out()
    out(_("판정은 참고용입니다. 확인한 뒤 `recheck resolve F번호`로 확정하세요."))
    return 0


def cmd_config(args) -> int:
    ctx = open_ctx(need_session=False)
    cfg = ctx.led.config()
    if args.key is None:
        for k in CONFIG_DEFAULTS:
            out("%s = %s" % (pad(k, 6), cfg[k] or _("(없음)")))
        try:
            out(col("2", _("실제로 쓰는 LLM 경로: %s") % llm.pick_backend(cfg)))
        except llm.LLMUnavailable as e:
            out(col("33", str(e)))
        return 0
    if args.key not in CONFIG_DEFAULTS:
        raise Fail(_("알 수 없는 설정: %s (%s 중 하나)") % (args.key, ", ".join(CONFIG_DEFAULTS)))
    if args.value is None:
        out(cfg[args.key])
        return 0
    allowed = {"llm": ("auto", "api", "cli", "cmd"), "auto": ("on", "off")}.get(args.key)
    if allowed and args.value not in allowed:
        raise Fail(_("%s 값은 %s 중 하나여야 합니다.") % (args.key, ", ".join(allowed)))
    ctx.led.set_config(args.key, args.value)
    out("%s = %s" % (args.key, args.value))
    return 0


def cmd_inbox(args) -> int:
    ctx = open_ctx()
    msgs = ctx.led.messages(ctx.sess.id)
    if not msgs:
        out(_("받은 메시지가 없습니다. (hook이 설치되어 있고 회차가 1 이상일 때부터 쌓입니다)"))
    label = {"pending": _("대기"), "working": _("처리 중"), "done": _("완료"), "error": _("오류")}
    for m in msgs:
        out(_("#%d  회차 %d  %s  %s  %s") % (
            m.id, m.round, pad(label.get(m.status, m.status), 8),
            pad(first_line(m.result or "", 30), 30), first_line(m.text, 50)))
    return 0


def cmd_work(args) -> int:
    """hook이 백그라운드로 띄우는 작업자: 쌓인 메시지에서 지적을 뽑고, 필요하면 판정까지 한다."""
    ctx = open_existing(os.getcwd())
    if ctx is None:
        return 0
    review.process_inbox(ctx.repo, ctx.led, ctx.sess)
    if args.mode == "all":
        review.judge_findings(ctx.repo, ctx.led, ctx.sess)
    return 0


HOOK_EVENTS = (("Stop", "stop"), ("UserPromptSubmit", "prompt"))


def hook_command(action: str) -> str:
    return '"%s" "%s" hook %s' % (sys.executable, os.path.join(PKG_DIR, "__main__.py"), action)


def auto_ready(ctx: Ctx) -> bool:
    cfg = ctx.led.config()
    if cfg.get("auto") != "on":
        return False
    try:
        llm.pick_backend(cfg)
    except llm.LLMUnavailable:
        return False
    return True


def spawn_worker(repo: Repo, mode: str) -> None:
    """hook이 끝난 뒤에도 계속 도는 독립 프로세스로 작업자를 띄운다."""
    with open(os.path.join(repo.state_dir(), "worker.log"), "ab") as log:
        subprocess.Popen(
            [sys.executable, os.path.join(PKG_DIR, "__main__.py"), "work", mode],
            cwd=repo.root, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
        )


def read_hook_input() -> dict:
    if sys.stdin.isatty():
        return {}
    raw = sys.stdin.read()
    data = json.loads(raw) if raw.strip() else {}
    return data if isinstance(data, dict) else {}


def hook_stop() -> None:
    data = read_hook_input()
    ctx = open_existing(data.get("cwd") or os.getcwd())
    if ctx is None:
        return
    r = core.snapshot(ctx.repo, ctx.led, ctx.sess)
    pending = any(m.status == "pending" for m in ctx.led.messages(ctx.sess.id, limit=200))
    working = (r is not None or pending) and auto_ready(ctx)
    if working:
        spawn_worker(ctx.repo, "all")
    if r is not None:
        view = core.compute_view(ctx.repo, ctx.led, ctx.sess, check_stale=False, with_impact=False)
        msg = _("recheck 회차 %d 기록 · %s") % (r.n, brief(view))
        if working and view.open_findings:
            msg += _(" · 지적 판정 중")
        sys.stdout.write(json.dumps({"systemMessage": msg}, ensure_ascii=False) + "\n")


def hook_prompt() -> None:
    """사용자가 에이전트에게 보낸 메시지를 쌓아 둔다. 표준 출력에는 아무것도 쓰지 않는다
    (UserPromptSubmit hook의 출력은 모델 문맥에 들어가기 때문)."""
    data = read_hook_input()
    prompt = str(data.get("prompt") or "")
    text = prompt.strip()
    if len(text) < 2 or text.startswith("/"):
        return
    ctx = open_existing(data.get("cwd") or os.getcwd())
    if ctx is None:
        return
    rounds = ctx.led.rounds(ctx.sess.id)
    if not rounds:
        return  # 아직 검토할 변경이 없으면 첫 작업 지시이므로 지적이 아니다
    ctx.led.add_message(ctx.sess.id, len(rounds), prompt)
    if auto_ready(ctx):
        spawn_worker(ctx.repo, "extract")


def cmd_hook(args) -> int:
    if args.action in ("stop", "prompt"):
        # 에이전트를 막지 않도록 어떤 경우에도 0으로 끝낸다.
        if os.environ.get(llm.INTERNAL_ENV):
            return 0  # recheck가 띄운 LLM 호출 안에서 불린 hook
        try:
            hook_stop() if args.action == "stop" else hook_prompt()
        except Exception as e:  # noqa: BLE001
            sys.stderr.write("recheck hook: %s\n" % e)
        return 0

    wanted = {event: [{"hooks": [{"type": "command", "command": hook_command(action)}]}]
              for event, action in HOOK_EVENTS}
    if args.action == "print":
        out(json.dumps({"hooks": wanted}, ensure_ascii=False, indent=2))
        return 0

    # install
    here = Repo.discover(os.getcwd())
    rel = ".claude/settings.local.json"
    if args.dir:
        target = os.path.abspath(os.path.expanduser(args.dir))
        if not os.path.isdir(target):
            raise Fail(_("폴더가 없습니다: %s") % target)
    elif here is not None:
        target = here.root
    else:
        raise Fail(_("git 저장소 안에서 실행하거나 `--dir <폴더>`로 설치할 폴더를 지정하세요."))
    path = os.path.join(target, ".claude", "settings.local.json")
    shown = path if args.dir else rel
    data = {}
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except ValueError:
            data = None
        if not isinstance(data, dict) or not isinstance(data.get("hooks", {}), dict):
            raise Fail(_("설정 파일을 읽을 수 없어 그대로 두었습니다 (JSON 형식 확인): %s") % path)
    hooks = data.setdefault("hooks", {})
    added = []
    for event, action in HOOK_EVENTS:
        groups = hooks.setdefault(event, [])
        exists = any("recheck" in hk.get("command", "") and ("hook %s" % action) in hk.get("command", "")
                     for grp in groups for hk in grp.get("hooks", []))
        if not exists:
            groups.extend(wanted[event])
            added.append(event)
    if added:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        out(_("hook 설치 (%s): %s") % (", ".join(added), shown))
    else:
        out(_("이미 설치되어 있습니다: %s") % shown)
    # 설정 파일이 검토 대상 변경으로 잡히지 않도록, 그 파일이 놓인 저장소에서만 무시한다.
    # (추적되지 않고 아직 무시되지도 않은 경우에만 `??`로 나온다.)
    owner = Repo.discover(target)
    if owner is not None:
        inside = os.path.relpath(os.path.realpath(path), os.path.realpath(owner.root)).replace(os.sep, "/")
        probe = owner.git(["status", "--porcelain", "--", inside]).strip()
        if probe.startswith("??"):
            exclude = os.path.join(owner.git(["rev-parse", "--git-common-dir"]).strip(), "info", "exclude")
            if not os.path.isabs(exclude):
                exclude = os.path.join(owner.root, exclude)
            os.makedirs(os.path.dirname(exclude), exist_ok=True)
            with open(exclude, "a", encoding="utf-8") as fh:
                fh.write("\n%s\n" % inside)
            out(_(".git/info/exclude에 %s 추가 (이 저장소에서만 무시)") % inside)
    if not args.dir:
        out(_("Claude Code는 세션을 시작한 폴더에서만 이 설정을 읽습니다. 상위 폴더처럼 다른 곳에서 "
              "세션을 시작한다면 `recheck hook install --dir <그 폴더>`로 그곳에도 설치하세요."))
    if added:
        out(_("실행 중인 세션에 반영되지 않으면 세션을 새로 시작하세요."))
    if here is not None and (not args.dir or has_ledger(here)):
        cfg = open_ctx(need_session=False).led.config()
        if cfg.get("auto") == "on":
            try:
                out(_("자동 추출·판정 켜짐 (LLM 경로: %s, 모델: %s). 끄려면 `recheck config auto off`.") % (
                    llm.pick_backend(cfg), llm.settings(cfg)["model"]))
            except llm.LLMUnavailable:
                out(_("LLM이 준비되지 않아 자동 추출·판정은 동작하지 않습니다. `recheck config`로 확인하세요."))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="recheck", description=_("AI 코딩 에이전트 결과물의 재반복 점검 도구"))
    p.add_argument("-C", dest="chdir", metavar=_("경로"), help=_("이 폴더의 저장소에서 실행"))
    p.add_argument("--lang", choices=i18n.LANGS, help=_("표시 언어 (기본: 환경에 맞춤)"))
    p.add_argument("-V", "--version", action="version", version="recheck %s" % __version__,
                   help=_("버전을 보여 주고 끝냄"))
    sub = p.add_subparsers(dest="cmd", metavar=_("명령"))

    s = sub.add_parser("start", help=_("검토 세션 시작"))
    s.add_argument("--base", help=_("비교 기준 커밋 (기본: HEAD)"))
    s.add_argument("--scope", action="append", help=_("작업 범위 경로/패턴 (여러 번 지정 가능)"))
    s.add_argument("--goal", help=_("작업 목표 메모"))
    s.add_argument("--force", action="store_true", help=_("진행 중인 세션을 끝내고 새로 시작"))
    s.set_defaults(fn=cmd_start)

    s = sub.add_parser("snap", help=_("현재 작업 트리를 새 회차로 기록"))
    s.add_argument("--check", action="store_true", help=_("기록 후 확인 명령도 실행"))
    s.set_defaults(fn=cmd_snap)

    s = sub.add_parser("status", help=_("이번 회차에 봐야 할 것 보기 (기본 명령)"))
    s.add_argument("--all", action="store_true", help=_("승인된 영역도 표시"))
    s.add_argument("--json", action="store_true", help=_("JSON으로 출력"))
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser("show", help=_("영역 또는 지적의 내용 보기 (id 생략 시 전부)"))
    s.add_argument("ids", nargs="*")
    s.set_defaults(fn=cmd_show)

    s = sub.add_parser("ok", help=_("영역 승인"))
    s.add_argument("ids", nargs="*")
    s.add_argument("--all", action="store_true", help=_("대기열 전체 승인"))
    s.add_argument("--file", help=_("해당 파일/폴더의 영역 전체 승인"))
    s.set_defaults(fn=cmd_ok)

    s = sub.add_parser("ack", help=_("영향 경고를 확인 처리"))
    s.add_argument("ids", nargs="*", help=_("경고가 붙은 영역 id, 또는 경고에 나온 이름"))
    s.add_argument("--all", action="store_true", help=_("경고 전부"))
    s.set_defaults(fn=cmd_ack)

    s = sub.add_parser("ui", help=_("브라우저 검토 화면 열기"))
    s.add_argument("--port", type=int, default=8787, help=_("포트 (기본 8787, 사용 중이면 빈 포트)"))
    s.add_argument("--no-open", action="store_true", help=_("브라우저를 자동으로 열지 않음"))
    s.set_defaults(fn=cmd_ui)

    s = sub.add_parser("unok", help=_("승인 취소"))
    s.add_argument("ids", nargs="+")
    s.set_defaults(fn=cmd_unok)

    s = sub.add_parser("note", help=_("지적 사항 등록"))
    s.add_argument("target", help=_("영역 id, 경로[:줄[-줄]], 또는 - (전체)"))
    s.add_argument("message", nargs="+")
    s.add_argument("--check", help=_("해결 여부를 판정할 명령 (종료 코드 0이면 해결)"))
    s.set_defaults(fn=cmd_note)

    s = sub.add_parser("findings", help=_("지적 사항 전체 목록"))
    s.set_defaults(fn=cmd_findings)

    for name, status, label, helptext in (
        ("resolve", "resolved", _("해결 처리"), _("지적을 해결로 표시")),
        ("reopen", "open", _("다시 열림"), _("지적을 다시 열기")),
        ("drop", "dropped", _("제외"), _("지적을 목록에서 제외")),
    ):
        s = sub.add_parser(name, help=helptext)
        s.add_argument("ids", nargs="+")
        s.set_defaults(fn=lambda a, st=status, lb=label: set_status(a, st, lb))

    s = sub.add_parser("check", help=_("지적에 붙은 확인 명령 실행"))
    s.set_defaults(fn=cmd_check)

    s = sub.add_parser("prompt", help=_("열린 지적으로 수정 요청문 출력"))
    s.add_argument("--all", action="store_true", help=_("AI가 해결로 본 지적도 포함"))
    s.set_defaults(fn=cmd_prompt)

    s = sub.add_parser("end", help=_("세션 종료"))
    s.add_argument("--keep-refs", action="store_true", help=_("스냅샷 ref를 지우지 않음"))
    s.set_defaults(fn=cmd_end)

    s = sub.add_parser("extract", help=_("메시지에서 지적을 자동 추출 (LLM)"))
    s.add_argument("text", nargs="*", help=_("메시지 본문. - 는 표준 입력. 생략하면 hook이 쌓아 둔 메시지를 처리"))
    s.add_argument("--pending", action="store_true", help=_("hook이 쌓아 둔 메시지를 처리"))
    s.set_defaults(fn=cmd_extract)

    s = sub.add_parser("judge", help=_("열린 지적이 해결됐는지 별도 모델로 판정 (LLM)"))
    s.add_argument("ids", nargs="*", help=_("지적 번호. 생략하면 열린 지적 전부"))
    s.add_argument("--force", action="store_true", help=_("이번 회차에 이미 판정한 것도 다시"))
    s.set_defaults(fn=cmd_judge)

    s = sub.add_parser("config", help=_("설정 보기/바꾸기 (llm, model, cmd, auto)"))
    s.add_argument("key", nargs="?")
    s.add_argument("value", nargs="?")
    s.set_defaults(fn=cmd_config)

    s = sub.add_parser("inbox", help=_("hook이 받은 메시지와 처리 상태"))
    s.set_defaults(fn=cmd_inbox)

    s = sub.add_parser("work")  # 내부용: help를 주지 않아 목록에 나오지 않는다
    s.add_argument("mode", choices=["extract", "all"])
    s.set_defaults(fn=cmd_work)

    s = sub.add_parser("hook", help=_("Claude Code hook 연동"))
    s.add_argument("action", choices=["stop", "prompt", "install", "print"])
    s.add_argument("--dir", metavar=_("폴더"),
                   help=_("install: 저장소 루트 대신 이 폴더에 설치 (세션을 다른 폴더에서 시작할 때)"))
    s.set_defaults(fn=cmd_hook)
    return p


def global_options(argv: List[str]) -> Tuple[Optional[str], bool]:
    """명령 앞에 놓인 옵션을 훑어 (고른 언어, 명령이 있는지)를 돌려준다."""
    lang, i = None, 0
    while i < len(argv) and argv[i].startswith("-"):
        if argv[i] == "--lang" and i + 1 < len(argv):
            lang = argv[i + 1]
        elif argv[i].startswith("--lang="):
            lang = argv[i].split("=", 1)[1]
        i += 2 if argv[i] in ("-C", "--lang") else 1
    return lang, i < len(argv)


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    lang, has_command = global_options(argv)
    i18n.set_lang(lang)  # 도움말도 고른 언어로 나오도록 parser를 만들기 전에 정한다
    if not has_command and not any(a in ("-h", "--help") for a in argv):
        argv = argv + ["status"]
    args = build_parser().parse_args(argv)
    if not getattr(args, "fn", None):
        build_parser().print_help()
        return 2
    try:
        if args.chdir:
            os.chdir(args.chdir)
        code = args.fn(args)
        sys.stdout.flush()  # 끊긴 파이프는 여기서 드러나야 아래에서 조용히 처리할 수 있다
        return code
    except (Fail, GitError, llm.LLMError) as e:
        sys.stderr.write(_("오류: %s\n") % e)
        return 1
    except BrokenPipeError:
        # `recheck status | head`처럼 읽는 쪽이 먼저 닫은 경우. 남은 출력을 버리지 않으면
        # 파이썬이 끝나면서 다시 flush하다가 오류 메시지를 찍는다.
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        except (OSError, ValueError, AttributeError):
            pass
        return 0
