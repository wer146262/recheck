"""핵심 로직: 스냅샷, 회차 간 분류, 지적 사항 추적."""
from __future__ import annotations

import fnmatch
import subprocess
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from . import impact
from .gitio import Hunk, Repo, by_file, touches
from .ledger import Finding, Ledger, Round, Session
from .i18n import _

# 지적 위치에서 이 줄 수 이내의 변경은 "지적한 곳이 바뀜"으로 본다.
MARGIN = 3
ORDER = ["invalidated", "response", "scope", "new", "carried"]
PROMPT_HEADER = ("다음 지적 사항을 수정해 주세요. 지적과 무관한 코드는 바꾸지 말고, "
                 "끝나면 지적 번호별로 무엇을 어디서 고쳤는지 알려 주세요.")
JUDGE_LABEL = {"resolved": "해결로 봄", "not_resolved": "미해결", "unclear": "판단 불가"}


def judge_label(verdict: str) -> str:
    return _(JUDGE_LABEL.get(verdict, verdict))


@dataclass
class Item:
    hunk: Hunk
    id: str
    category: str
    label: str
    findings: List[int] = field(default_factory=list)
    inter: List[Hunk] = field(default_factory=list)  # 직전 회차 이후 이 영역에서 바뀐 부분


@dataclass
class FindingView:
    finding: Finding
    verdict: str  # new | unchanged | changed | look | check_failed | resolved
    text: str
    items: List[str] = field(default_factory=list)
    hint: str = ""
    judge: str = ""  # 별도 모델의 이번 회차 판정 (resolved | not_resolved | unclear)
    judge_reason: str = ""


@dataclass
class View:
    session: Session
    round_n: int
    items: List[Item] = field(default_factory=list)
    approved: List[Tuple[str, Hunk]] = field(default_factory=list)
    reverted: List[Hunk] = field(default_factory=list)
    findings: List[FindingView] = field(default_factory=list)
    warnings: List[impact.Warning] = field(default_factory=list)  # 승인한 코드와 관련된 변경
    total_hunks: int = 0
    total_lines: int = 0
    stale: bool = False

    @property
    def review_lines(self) -> int:
        return sum(it.hunk.lines for it in self.items)

    @property
    def approved_lines(self) -> int:
        return sum(h.lines for _hid, h in self.approved)

    @property
    def open_findings(self) -> List[FindingView]:
        return [fv for fv in self.findings if fv.finding.status == "open"]

    @property
    def done(self) -> bool:
        return self.round_n > 0 and not self.items and not self.open_findings


def in_scope(path: str, scope: List[str]) -> bool:
    if not scope:
        return True
    for pat in scope:
        p = pat.rstrip("/")
        if path == p or path.startswith(p + "/") or fnmatch.fnmatchcase(path, pat):
            return True
    return False


def short_ids(keys: List[str], minlen: int = 5) -> Dict[str, str]:
    """각 키를 서로 구별되는 가장 짧은 앞부분(최소 minlen자)으로 줄인다."""
    ks = sorted(set(keys))

    def common(a: str, b: str) -> int:
        i = 0
        while i < min(len(a), len(b)) and a[i] == b[i]:
            i += 1
        return i

    out: Dict[str, str] = {}
    for i, k in enumerate(ks):
        need = minlen
        if i > 0:
            need = max(need, common(k, ks[i - 1]) + 1)
        if i + 1 < len(ks):
            need = max(need, common(k, ks[i + 1]) + 1)
        out[k] = k[:need]
    return out


def map_line(hunks: List[Hunk], line: int, side: str) -> int:
    """직전 회차의 줄 번호를 새 회차의 줄 번호로 옮긴다."""
    delta = 0
    for h in sorted(hunks, key=lambda x: x.old_iv()):
        a_s, a_e = h.old_iv()
        b_s, b_e = h.new_iv()
        if line < a_s:
            break
        if a_s <= line < a_e:
            return b_s if side == "start" else max(b_s, b_e - 1)
        delta += h.new_count - h.old_count
    return line + delta


def advance_findings(repo: Repo, led: Ledger, sess: Session, prev: Round, new: Round) -> None:
    """새 회차가 생기면 지적 위치를 새 줄 번호로 옮기고, 그 위치가 바뀌었는지 기록한다."""
    inter = by_file(repo.diff(prev.commit, new.commit))
    for f in led.findings(sess.id):
        if f.status == "dropped":
            continue
        f.anchor_round = new.n
        hs = inter.get(f.file or "", [])
        if f.file is None or not hs:
            led.save_finding(sess.id, f)
            continue
        if any(h.deleted_file for h in hs):
            f.start = f.end = None
            changed = True
        elif f.start is None or any(h.kind != "text" for h in hs):
            changed = True
        else:
            end = f.end if f.end is not None else f.start
            iv = (f.start, end + 1)
            changed = any(touches(h.old_iv(), iv, MARGIN) for h in hs)
            new_start = map_line(hs, f.start, "start")
            new_end = map_line(hs, end, "end")
            for h in hs:
                if touches(h.old_iv(), iv):
                    b_s, b_e = h.new_iv()
                    new_start = min(new_start, b_s)
                    new_end = max(new_end, b_e - 1)
            f.start = max(1, new_start)
            f.end = max(f.start, new_end)
        if changed and new.n not in f.changed_rounds:
            f.changed_rounds.append(new.n)
        led.save_finding(sess.id, f)


def snapshot(repo: Repo, led: Ledger, sess: Session) -> Optional[Round]:
    """작업 트리를 새 회차로 기록한다. 직전 회차와 같으면 None."""
    tree = repo.worktree_tree()
    rounds = led.rounds(sess.id)
    prev_tree = rounds[-1].tree if rounds else repo.tree_of(sess.base)
    if tree == prev_tree:
        return None
    n = len(rounds) + 1
    if rounds:
        parent: Optional[str] = rounds[-1].commit
    else:
        parent = sess.base if repo.is_commit(sess.base) else None
    commit = repo.commit_tree(tree, parent, "recheck %s round %d" % (sess.id, n))
    repo.set_ref(sess.id, n, commit)
    r = led.add_round(sess.id, n, commit, tree)
    if rounds:
        advance_findings(repo, led, sess, rounds[-1], r)
    return r


def _finding_view(f: Finding, n: int, items: List[Item]) -> FindingView:
    related = [it.id for it in items if f.id in it.findings]
    hint = ""
    if f.status == "resolved":
        verdict, text = "resolved", _("해결")
        if f.resolved_by == "check":
            text += _(" (확인 명령 통과)")
    elif f.check_cmd and f.check_round == n and f.check_ok is False:
        verdict, text = "check_failed", _("확인 실패")
        if f.reopened_round == n:
            text += _(" (재발)")
    elif n <= f.created_round:
        verdict, text = "new", _("새 지적")
    elif f.file is None:
        verdict, text = "look", _("확인 필요")
    elif n in f.changed_rounds:
        verdict, text = "changed", _("변경됨")
        if not related:
            hint = _("관련 영역 없음: 변경이 되돌려졌거나 이미 승인한 내용과 같습니다")
    else:
        verdict, text = "unchanged", _("그대로")
        others = len([it for it in items if it.hunk.file == f.file and it.category != "carried"])
        if others:
            hint = _("같은 파일의 다른 곳 %d개 영역은 바뀌었습니다") % others
    fv = FindingView(finding=f, verdict=verdict, text=text, items=related, hint=hint)
    if f.status == "open" and f.judge_verdict and f.judge_round == n and n > 0:
        fv.judge = f.judge_verdict
        fv.judge_reason = f.judge_reason or ""
        fv.text += _(" · AI %s") % judge_label(f.judge_verdict)
    return fv


def compute_view(repo: Repo, led: Ledger, sess: Session, check_stale: bool = True,
                 with_impact: bool = True) -> View:
    """최신 회차에서 무엇을 봐야 하는지 계산한다. 장부와 git만으로 매번 다시 계산한다."""
    rounds = led.rounds(sess.id)
    findings = [f for f in led.findings(sess.id) if f.status != "dropped"]
    view = View(session=sess, round_n=len(rounds))
    if check_stale:
        last_tree = rounds[-1].tree if rounds else repo.tree_of(sess.base)
        view.stale = repo.worktree_tree() != last_tree
    if not rounds:
        view.findings = [_finding_view(f, 0, []) for f in findings]
        return view

    cur = rounds[-1]
    n = cur.n
    hunks = repo.diff(sess.base, cur.commit)
    ids = short_ids([h.key for h in hunks])
    approvals = led.approvals(sess.id)
    cur_keys = {h.key for h in hunks}

    prev_hunks: List[Hunk] = []
    inter: Dict[str, List[Hunk]] = {}
    if len(rounds) > 1:
        prev = rounds[-2]
        prev_hunks = repo.diff(sess.base, prev.commit)
        inter = by_file(repo.diff(prev.commit, cur.commit))
    prev_keys = {h.key for h in prev_hunks}
    prev_files = {h.file for h in prev_hunks}
    prev_approved = by_file([h for h in prev_hunks if h.key in approvals])
    finding_files = {f.file for f in findings if f.file}
    covered: Set[str] = set()

    for h in hunks:
        hid = ids[h.key]
        if h.key in approvals:
            view.approved.append((hid, h))
            if n > 1 and h.key not in prev_keys:
                # 예전 승인을 대체한 변경을 다시 승인한 경우: 예전 승인을 '되돌려짐'으로 알리지 않는다.
                for ih in inter.get(h.file, []):
                    if not touches(ih.new_iv(), h.new_iv()):
                        continue
                    for hp in prev_approved.get(h.file, []):
                        if hp.key not in cur_keys and touches(ih.old_iv(), hp.new_iv()):
                            covered.add(hp.key)
            continue
        if n > 1 and h.key in prev_keys:
            view.items.append(Item(hunk=h, id=hid, category="carried", label=_("미검토")))
            continue
        item = Item(hunk=h, id=hid, category="new", label=_("신규"))
        tags: List[str] = []
        if n > 1:
            item.inter = [ih for ih in inter.get(h.file, []) if touches(ih.new_iv(), h.new_iv())]
            invalidated = False
            for hp in prev_approved.get(h.file, []):
                if hp.key in cur_keys:
                    continue
                if any(touches(ih.old_iv(), hp.new_iv()) for ih in item.inter):
                    covered.add(hp.key)
                    invalidated = True
            for f in findings:
                if f.file != h.file or n not in f.changed_rounds:
                    continue
                if f.start is None:
                    item.findings.append(f.id)
                else:
                    end = f.end if f.end is not None else f.start
                    if touches(h.new_iv(), (f.start, end + 1), MARGIN):
                        item.findings.append(f.id)
            if invalidated:
                item.category = "invalidated"
                tags.append(_("승인 무효"))
            if item.findings:
                if not invalidated:
                    item.category = "response"
                tags.append(_("지적 대응 ") + ", ".join("F%d" % i for i in item.findings))
        if not tags:
            if not in_scope(h.file, sess.scope):
                item.category = "scope"
                tags.append(_("범위 밖"))
            elif n > 1 and h.file not in prev_files and h.file not in finding_files:
                item.category = "scope"
                tags.append(_("새로 손댄 파일"))
        if tags:
            item.label = " · ".join(tags)
        view.items.append(item)

    for hp in prev_hunks:
        if hp.key in approvals and hp.key not in cur_keys and hp.key not in covered:
            view.reverted.append(hp)

    view.items.sort(key=lambda it: (ORDER.index(it.category), it.hunk.file, it.hunk.new_start))
    view.total_hunks = len(hunks)
    view.total_lines = sum(h.lines for h in hunks)
    view.findings = [_finding_view(f, n, view.items) for f in findings]
    if with_impact:
        view.warnings = impact.analyze(repo, rounds, approvals, view.approved, led.acks(sess.id))
    return view


def run_checks(repo: Repo, led: Ledger, sess: Session, timeout: int = 600) -> List[Tuple[Finding, bool, str]]:
    """지적에 붙은 확인 명령을 실행한다. 통과하면 해결, 해결됐던 것이 실패하면 다시 연다."""
    n = len(led.rounds(sess.id))
    results: List[Tuple[Finding, bool, str]] = []
    for f in led.findings(sess.id):
        if not f.check_cmd or f.status == "dropped":
            continue
        try:
            p = subprocess.run(f.check_cmd, shell=True, cwd=repo.root, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, timeout=timeout)
            ok = p.returncode == 0
            out = p.stdout.decode("utf-8", "replace")
        except subprocess.TimeoutExpired:
            ok, out = False, _("시간 초과 (%d초)") % timeout
        f.check_round, f.check_ok, f.check_output = n, ok, out[-2000:]
        change = ""
        if ok and f.status == "open":
            f.status, f.resolved_by, change = "resolved", "check", "resolved"
        elif not ok and f.status == "resolved":
            f.status, f.resolved_by, f.reopened_round, change = "open", None, n, "reopened"
        led.save_finding(sess.id, f)
        results.append((f, ok, change))
    return results


def build_prompt(view: View, include_resolved: bool = False) -> str:
    """열린 지적 사항을 에이전트에게 보낼 수정 요청문으로 만든다.

    별도 모델이 이번 회차에 '해결'로 본 지적은 다시 요청하지 않도록 기본으로 뺀다.
    """
    opens = [fv for fv in view.open_findings if include_resolved or fv.judge != "resolved"]
    if not opens:
        return ""
    lines = [_(PROMPT_HEADER), ""]
    for i, fv in enumerate(opens, 1):
        f = fv.finding
        lines.append("%d. [%s] %s" % (i, f.fid, f.loc()))
        for part in f.message.split("\n"):
            lines.append("   " + part)
        if fv.verdict == "unchanged":
            lines.append(_("   (직전 회차에서 이 위치의 코드가 바뀌지 않았습니다.)"))
        elif fv.verdict == "changed":
            lines.append(_("   (직전 회차에서 이 위치가 바뀌었지만 아직 해결로 확인되지 않았습니다.)"))
        elif fv.verdict == "check_failed":
            lines.append(_("   (확인 명령이 실패했습니다.)"))
        if fv.judge in ("not_resolved", "unclear") and fv.judge_reason:
            lines.append(_("   (별도 모델 판정: %s. %s)") % (judge_label(fv.judge), fv.judge_reason))
        if f.check_cmd:
            lines.append(_("   확인 명령: %s") % f.check_cmd)
    return "\n".join(lines) + "\n"
