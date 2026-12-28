"""LLM을 쓰는 두 기능: 메시지에서 지적 추출, 지적의 해결 여부 판정."""
from __future__ import annotations

import re
from typing import List, Optional, Set, Tuple

from . import core, i18n, llm
from .gitio import Hunk, Repo
from .i18n import _
from .ledger import Finding, Ledger, Message, Session

MAX_CHARS = 60000        # 모델에 보내는 diff·영역 목록의 상한
MAX_MESSAGE_CHARS = 20000
HEX_RE = re.compile(r"^[0-9a-f]{4,40}$")
PATH_RE = re.compile(r"^(.+?)(?::(\d+)(?:-(\d+))?)?$")
# `recheck prompt`가 만든 수정 요청문의 항목. 이미 장부에 있는 지적이므로 추출에서 뺀다.
OWN_ITEM_RE = re.compile(r"^\d+\. \[F\d+\].*(?:\n {3}.*)*\n?", re.M)

EXTRACT_SYSTEM = """\
당신은 코드 검토 장부를 관리하는 도구의 한 부분입니다. 사용자가 AI 코딩 에이전트에게 보낸 메시지 \
하나를 받아, 그 안에서 "에이전트가 이미 작성한 코드에 대한 지적"만 골라 냅니다. 지적이란 고쳐 \
달라는 요청이나 문제 제기입니다.

이 목록은 다음 회차에서 각 지적이 실제로 고쳐졌는지 추적하는 데 쓰입니다. 그래서 추적할 대상이 \
아닌 것, 곧 새 기능 요청, 질문, 칭찬, 진행 지시, 잡담은 넣지 않습니다. 잘못 들어간 항목은 \
사용자가 직접 지워야 하므로, 지적인지 애매하면 넣지 않는 편이 낫습니다.

- 서로 독립적인 지적은 하나씩 나눕니다.
- message는 사용자의 언어와 표현을 살려 한 문장으로 씁니다. 사용자가 말하지 않은 내용을 보태지 않습니다.
- target은 지적이 가리키는 위치입니다. 변경 영역 목록에 해당하는 영역이 있으면 대괄호 안의 id를 \
그대로 쓰고, 없으면 "경로:시작줄-끝줄"이나 "경로"를 씁니다. 위치를 특정할 수 없으면 빈 문자열로 \
둡니다. 위치를 추측해서 만들지 않습니다.
- 기존 지적과 같은 내용은 다시 넣지 않습니다.
- 지적이 없으면 빈 배열을 돌려줍니다."""

EXTRACT_SCHEMA = {
    "type": "object",
    "properties": {
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"target": {"type": "string"}, "message": {"type": "string"}},
                "required": ["target", "message"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["findings"],
    "additionalProperties": False,
}

JUDGE_SYSTEM = """\
당신은 코드 리뷰에서 나온 지적 하나가 이후의 코드 변경으로 해결됐는지 판정합니다. 변경을 작성한 \
에이전트의 설명은 일부러 주지 않았습니다. 주어진 코드와 diff만 보고 판단하세요.

- resolved: 지적한 문제가 없어졌다는 직접적인 근거가 diff나 현재 코드에 있을 때.
- not_resolved: 관련 변경이 없거나, 일부만 고쳤거나, 고치려 했지만 문제가 남아 있을 때.
- unclear: 판단에 필요한 코드가 주어지지 않았을 때.

지적한 위치가 아닌 다른 곳을 고쳐서 해결했을 수도 있으니 diff 전체를 보세요. reason에는 판정의 \
근거를 한두 문장으로 쓰고, 근거가 되는 코드를 짧게 인용하세요. 지적과 무관한 다른 문제를 새로 \
찾아 보고하지는 마세요. 그 일은 사람이 합니다."""

JUDGE_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["resolved", "not_resolved", "unclear"]},
        "reason": {"type": "string"},
    },
    "required": ["verdict", "reason"],
    "additionalProperties": False,
}


def clean(s: str) -> str:
    return s.encode("utf-8", "replace").decode("utf-8")


def system_prompt(kind: str) -> str:
    """모델에 주는 지시문. 표시 언어를 따라가므로 판정 근거도 그 언어로 돌아온다."""
    if i18n.lang() == "en":
        return i18n.EXTRACT_SYSTEM_EN if kind == "extract" else i18n.JUDGE_SYSTEM_EN
    return EXTRACT_SYSTEM if kind == "extract" else JUDGE_SYSTEM


def strip_own_prompt(text: str) -> str:
    text = OWN_ITEM_RE.sub("", text)
    heads = (core.PROMPT_HEADER[:20], i18n.EN[core.PROMPT_HEADER][:20])  # 어느 언어로 만든 요청문이든 걸러 낸다
    return "\n".join(l for l in text.split("\n") if not l.startswith(heads))


def _hunk_block(hid: str, h: Hunk, body: bool) -> str:
    head = "[%s] %s" % (hid, h.loc())
    if h.header:
        head += "  @@ " + h.header
    if not body or h.kind != "text":
        return head
    lines = ["-" + l for l in h.removed] + ["+" + l for l in h.added]
    if len(lines) > 40:
        lines = lines[:40] + [_("… (%d줄 생략)") % (len(lines) - 40)]
    return head + "\n" + "\n".join(lines)


def hunk_listing(pool: List[Tuple[str, Hunk]]) -> str:
    """변경 영역 목록. 너무 크면 뒤쪽 영역은 내용 없이 위치만 싣는다."""
    blocks: List[str] = []
    used = 0
    for hid, h in pool:
        block = _hunk_block(hid, h, body=used < MAX_CHARS)
        used += len(block)
        blocks.append(block)
    return "\n\n".join(blocks) or _("(없음)")


def resolve_target(repo: Repo, pool: List[Tuple[str, Hunk]], rev: str, target: str):
    """모델이 준 target을 (파일, 시작줄, 끝줄)로 바꾼다. 확인할 수 없는 위치는 '전체'로 둔다."""
    t = target.strip().strip("[]")
    if not t:
        return None, None, None
    if HEX_RE.match(t):
        ms = [h for hid, h in pool if hid == t or h.key.startswith(t)]
        if len(ms) == 1:
            h = ms[0]
            if h.kind != "text":
                return h.file, None, None
            s, e = h.new_iv()
            if e > s:
                return h.file, s, e - 1
            line = max(1, h.new_start)
            return h.file, line, line
    m = PATH_RE.match(t)
    if not m or not repo.has_file(rev, m.group(1)):
        return None, None, None
    if m.group(2) is None:
        return m.group(1), None, None
    start = int(m.group(2))
    end = int(m.group(3)) if m.group(3) else start
    return m.group(1), start, max(start, end)


def extract_findings(repo: Repo, led: Ledger, sess: Session, text: str,
                     created_round: Optional[int] = None) -> List[Finding]:
    """메시지에서 지적을 뽑아 장부에 넣는다. 넣은 지적을 돌려준다."""
    rounds = led.rounds(sess.id)
    if not rounds:
        return []
    body = strip_own_prompt(text).strip()
    if len(body) < 2 or body.startswith("/"):
        return []
    if len(body) > MAX_MESSAGE_CHARS:
        body = body[:MAX_MESSAGE_CHARS] + _("\n… (메시지가 길어 여기까지만 전달됨)")
    view = core.compute_view(repo, led, sess, check_stale=False)
    pool = [(it.id, it.hunk) for it in view.items] + view.approved
    existing = "\n".join(
        "%s %s: %s" % (fv.finding.fid, fv.finding.loc(), fv.finding.message) for fv in view.findings
    ) or _("(없음)")
    user = clean(
        _("<변경_영역>\n%s\n</변경_영역>\n\n<기존_지적>\n%s\n</기존_지적>\n\n<사용자_메시지>\n%s\n</사용자_메시지>")
        % (hunk_listing(pool), existing, body)
    )
    data = llm.complete_json(led.config(), system_prompt("extract"), user, EXTRACT_SCHEMA)
    made = view.round_n if created_round is None else min(created_round, view.round_n)
    out: List[Finding] = []
    for raw in data.get("findings") or []:
        if not isinstance(raw, dict):
            continue
        message = str(raw.get("message", "")).strip()
        if not message:
            continue
        file, start, end = resolve_target(repo, pool, rounds[-1].commit, str(raw.get("target", "")))
        out.append(led.add_finding(sess.id, file, start, end, view.round_n, message, None,
                                   source="auto", created_round=made))
    return out


def process_inbox(repo: Repo, led: Ledger, sess: Session) -> List[Tuple[Message, Optional[List[Finding]], str]]:
    """hook이 쌓아 둔 메시지를 처리한다. (메시지, 추출된 지적 또는 None, 오류) 목록을 돌려준다."""
    results: List[Tuple[Message, Optional[List[Finding]], str]] = []
    claimed = led.claim_messages(sess.id)
    for i, m in enumerate(claimed):
        try:
            found = extract_findings(repo, led, sess, m.text, created_round=m.round)
        except llm.LLMUnavailable as e:
            # 준비가 되면 다시 처리할 수 있게 남은 메시지를 대기 상태로 되돌린다.
            for rest in claimed[i:]:
                led.finish_message(rest.id, "pending", str(e))
            results.append((m, None, str(e)))
            break
        except llm.LLMError as e:
            led.finish_message(m.id, "error", str(e))
            results.append((m, None, str(e)))
            continue
        led.finish_message(m.id, "done", ", ".join(f.fid for f in found) or _("지적 없음"))
        results.append((m, found, ""))
    return results


def diff_since(repo: Repo, a: str, b: str, first_file: Optional[str]) -> Tuple[str, bool]:
    """a→b diff. 지적이 걸린 파일을 맨 앞에 두고, 상한을 넘으면 자른 뒤 잘렸다고 알린다."""
    out = repo.git(["diff", "--no-color", "--no-ext-diff", "--no-renames", "-U3", a, b])
    sections = [s for s in re.split(r"(?m)^(?=diff --git )", out) if s]
    if first_file:
        mark = "diff --git a/%s b/" % first_file
        sections.sort(key=lambda s: 0 if s.startswith(mark) else 1)
    text, truncated = "", False
    for s in sections:
        if len(text) + len(s) > MAX_CHARS:
            room = MAX_CHARS - len(text)
            if room > 2000:
                text += s[:room]
            text += _("\n… (diff가 커서 여기서 잘림)\n")
            truncated = True
            break
        text += s
    return text or _("(변경 없음)"), truncated


def code_around(repo: Repo, rev: str, f: Finding) -> str:
    if f.file is None:
        return _("(특정 위치 없음)")
    if not repo.has_file(rev, f.file):
        return _("(%s 파일은 현재 없습니다)") % f.file
    lines = repo.file_lines(rev, f.file)
    if f.start is None:
        if len(lines) > 300:
            return _("(파일이 길어 생략함. diff를 보세요)")
        lo, hi, s, e = 1, len(lines), 0, 0
    else:
        s, e = f.start, f.end if f.end is not None else f.start
        lo, hi = max(1, s - 15), min(len(lines), e + 15)
    return "\n".join(
        "%s%5d  %s" % (">" if s <= n <= e else " ", n, lines[n - 1]) for n in range(lo, hi + 1)
    )


def judge_findings(repo: Repo, led: Ledger, sess: Session, ids: Optional[Set[int]] = None,
                   force: bool = False) -> List[Finding]:
    """열린 지적마다 '지적 이후의 변경으로 해결됐는가'를 묻고 결과를 장부에 적는다.

    확정은 하지 않는다. 지적 상태는 사람이 `resolve`로 바꾼다.
    """
    rounds = led.rounds(sess.id)
    if not rounds:
        return []
    cur = rounds[-1]
    judged: List[Finding] = []
    for f in led.findings(sess.id):
        if f.status != "open" or (ids and f.id not in ids):
            continue
        if f.created_round >= cur.n or (f.judge_round == cur.n and not force):
            continue
        since = rounds[f.created_round - 1].commit if 1 <= f.created_round <= len(rounds) else sess.base
        diff, truncated = diff_since(repo, since, cur.commit, f.file)
        user = clean(
            _("<지적>\n위치: %s\n내용: %s\n</지적>\n\n<현재_코드 설명=\"> 표시가 지적한 줄\">\n%s\n</현재_코드>\n\n"
            "<지적_이후_변경>\n%s\n</지적_이후_변경>")
            % (f.loc(), f.message, code_around(repo, cur.commit, f), diff)
        )
        data = llm.complete_json(led.config(), system_prompt("judge"), user, JUDGE_SCHEMA)
        verdict = data.get("verdict")
        if verdict not in ("resolved", "not_resolved", "unclear"):
            verdict = "unclear"
        reason = str(data.get("reason", "")).strip()
        if truncated:
            reason += _(" (변경이 커서 일부만 보고 판정함)")
        # 모델을 기다리는 동안 사용자가 상태를 바꿨을 수 있으므로 다시 읽어 판정만 덧붙인다.
        fresh = next((x for x in led.findings(sess.id) if x.id == f.id), None)
        if fresh is None:
            continue
        fresh.judge_round, fresh.judge_verdict, fresh.judge_reason = cur.n, verdict, reason
        led.save_finding(sess.id, fresh)
        judged.append(fresh)
    return judged
