"""표시 언어: 한국어(원문)와 영어.

소스의 문자열은 한국어로 쓰고 `_()`로 감싼다. 영어일 때만 아래 표에서 바꿔 준다.
표에 없는 문자열은 원문 그대로 나온다.

언어를 고르는 순서: `--lang` 옵션, RECHECK_LANG, LC_ALL, LC_MESSAGES, LANG,
macOS의 시스템 언어, 그래도 모르면 영어.
"""
from __future__ import annotations

import os
import re
from typing import Dict, Optional

LANGS = ("ko", "en")

_forced: Optional[str] = None
_system: Optional[str] = None  # macOS 시스템 언어는 한 번만 읽는다 ("" = 알 수 없음)


def normalize(value: str) -> Optional[str]:
    """'ko_KR.UTF-8', 'en-US', 'ko' 같은 값을 'ko' 또는 'en'으로. 모르면 None."""
    v = (value or "").strip().lower()
    if not v or v in ("c", "posix") or v.startswith(("c.", "posix.")):
        return None
    return "ko" if v.startswith("ko") else "en"


def _system_lang() -> Optional[str]:
    global _system
    if _system is None:
        _system = ""
        path = os.path.expanduser("~/Library/Preferences/.GlobalPreferences.plist")
        try:
            import plistlib
            with open(path, "rb") as fh:
                langs = plistlib.load(fh).get("AppleLanguages") or []
            if langs:
                _system = normalize(str(langs[0])) or ""
        except Exception:
            _system = ""
    return _system or None


def set_lang(value: Optional[str]) -> None:
    """명령줄에서 고른 언어. None이면 환경에서 다시 고른다."""
    global _forced
    _forced = normalize(value) if value else None


def lang() -> str:
    if _forced:
        return _forced
    for name in ("RECHECK_LANG", "LC_ALL", "LC_MESSAGES", "LANG"):
        got = normalize(os.environ.get(name, ""))
        if got:
            return got
    return _system_lang() or "en"


_SPEC = re.compile(r"%(?:%|[-+ 0#]*\d*(?:\.\d+)?[sdr])")
_PLURAL = re.compile(r" ((?:[a-z]+ )?[a-z]+)\(s\)")


class Text(str):
    """영어 문장의 `%d hunk(s)`를 넣는 수에 맞춰 `1 hunk` / `3 hunks`로 바꿔 주는 문자열.

    수를 넣는 자리 바로 뒤의 `(s)`만 바꾸므로, 함께 넣는 다른 글(코드, 사용자 메시지)은 건드리지 않는다.
    """

    def __mod__(self, args):  # type: ignore[override]
        tup = args if isinstance(args, tuple) else (args,)
        tpl, parts, pos, i = str(self), [], 0, 0
        for m in _SPEC.finditer(tpl):
            if m.group() == "%%":
                continue
            val = tup[i] if i < len(tup) else None
            i += 1
            m2 = _PLURAL.match(tpl, m.end())
            if m2 and isinstance(val, int) and not isinstance(val, bool):
                parts.append(tpl[pos:m.end()] + " " + m2.group(1) + ("" if val == 1 else "s"))
                pos = m2.end()
        parts.append(tpl[pos:])
        return str.__mod__("".join(parts), args)


def _(text: str) -> str:
    if lang() != "en":
        return text
    got = EN.get(text)
    if got is None:
        return text
    return Text(got) if "(s)" in got else got


def N_(text: str) -> str:
    """모듈을 읽을 때 정해지는 상수용 표시. 쓰는 자리에서 `_()`로 바꾼다."""
    return text


def ui_table() -> Dict[str, str]:
    """검토 화면(JavaScript)에 넘길 번역표. 한국어일 때는 비어 있다."""
    return dict(UI_EN) if lang() == "en" else {}


# ---------------------------------------------------------------------------
# 명령 출력 (Python). 자리 표시는 원문과 같은 순서, 같은 개수여야 한다.
# ---------------------------------------------------------------------------
EN: Dict[str, str] = {
    # --- 공통 오류 ---
    "git 저장소 안에서 실행해 주세요.": "Run this inside a git repository.",
    "진행 중인 세션이 없습니다. 먼저 `recheck start`를 실행하세요.": "No active session. Run `recheck start` first.",
    "아직 기록된 회차가 없습니다. 변경이 생긴 뒤 `recheck snap`을 실행하세요.":
        "No round recorded yet. Run `recheck snap` once there are changes.",
    "⚠ 마지막 스냅샷 이후 작업 트리가 바뀌었습니다. `recheck snap`으로 새 회차를 기록하세요.":
        "⚠ The working tree changed since the last snapshot. Run `recheck snap` to record a new round.",
    "'%s'은(는) 영역 id가 아닙니다.": "'%s' is not a hunk id.",
    "영역 '%s'을(를) 찾을 수 없습니다. `recheck`로 현재 id를 확인하세요.":
        "Hunk '%s' not found. Run `recheck` to see the current ids.",
    "'%s'에 해당하는 영역이 여러 개입니다. 더 길게 입력하세요.": "'%s' matches more than one hunk. Type more of the id.",
    "'%s'은(는) 지적 번호가 아닙니다. 예: F1": "'%s' is not a finding number. Example: F1",
    "지적 %s을(를) 찾을 수 없습니다.": "Finding %s not found.",
    "'%s'은(는) 저장소 밖의 경로입니다.": "'%s' is outside the repository.",
    "오류: %s\n": "error: %s\n",

    # --- status ---
    "%s  세션 %s · 회차 %d · 기준 %s (%s)": "%s  session %s · round %d · base %s (%s)",
    "목표: %s": "Goal: %s",
    "아직 변경이 없습니다. 에이전트 작업이 끝난 뒤 `recheck snap`을 실행하세요.":
        "No changes yet. Run `recheck snap` after the agent finishes.",
    "전체 변경 %d개 영역 %d줄 → 이번에 볼 것 %d개 영역 %d줄 (%d%%)":
        "All changes: %d hunk(s), %d line(s) → to review now: %d hunk(s), %d line(s) (%d%%)",
    "지적 사항": "Findings",
    " [자동]": " [auto]",
    "봐야 할 영역": "To review",
    "되돌려진 승인": "Reverted approvals",
    " (승인했던 변경이 사라졌습니다)": " (changes you approved are gone)",
    "영향 경고 %d건": "%d impact warning(s)",
    " (승인한 코드는 그대로지만 관련 코드가 바뀌었습니다. 확인 후 `recheck ack <id 또는 이름>`)":
        " (approved code is unchanged but related code changed. After checking: `recheck ack <id or name>`)",
    " 외 %d곳": " and %d more",
    "      승인 영역: ": "      approved hunks: ",
    "숨김: 승인 후 변동 없는 %d개 영역 %d줄": "Hidden: %d approved hunk(s), %d line(s), unchanged since approval",
    "✓ 검토 완료: 볼 영역과 열린 지적이 없습니다.": "✓ Review complete: no hunks to review and no open findings.",
    " (영향 경고 %d건은 남아 있습니다)": " (%d impact warning(s) remain)",
    "볼 영역은 없지만 열린 지적이 %d개 있습니다. `recheck prompt`로 수정 요청문을 만드세요.":
        "No hunks to review, but %d open finding(s) remain. Build a fix request with `recheck prompt`.",
    "내용 변경": "content changed",
    "   직전 회차(%d) 이후 이 영역에서 바뀐 부분:": "   Changed in this hunk since the previous round (%d):",
    "볼 것 %d개 영역 %d줄 (전체 %d줄) · 열린 지적 %d개":
        "to review: %d hunk(s), %d line(s) (of %d) · %d open finding(s)",

    # --- start / snap / show ---
    "이미 진행 중인 세션(%s)이 있습니다. `recheck end`로 끝내거나 --force를 쓰세요.":
        "A session (%s) is already active. End it with `recheck end` or use --force.",
    "세션 %s 시작 · 기준 %s (%s)": "Session %s started · base %s (%s)",
    "현재 변경을 회차 1로 기록했습니다. `recheck`로 검토 대기열을 확인하세요.":
        "Recorded the current changes as round 1. Run `recheck` to see the review queue.",
    "아직 변경이 없습니다. 에이전트 작업 뒤 `recheck snap`(또는 Stop hook)이 회차를 기록합니다.":
        "No changes yet. After the agent works, `recheck snap` (or the Stop hook) records a round.",
    "변경 없음 (회차 %d 유지) · %s": "No change (still round %d) · %s",
    "회차 %d 기록 · %s": "Recorded round %d · %s",
    "볼 영역이 없습니다.": "Nothing to review.",
    "   확인 명령: %s": "   check command: %s",
    "   마지막 실행(회차 %d): %s": "   last run (round %d): %s",
    "   AI 판정(회차 %d): %s. %s": "   AI verdict (round %d): %s. %s",
    "승인됨": "approved",

    # --- ok / unok / ack ---
    "승인할 영역을 지정하세요: id, --file 경로, 또는 --all": "Say which hunks to approve: ids, --file PATH, or --all",
    "승인 %d개 영역 · 남은 것 %d개 영역": "Approved %d hunk(s) · %d hunk(s) left",
    "승인 취소: %s": "Approval removed: %s",
    "확인할 영향 경고가 없습니다.": "No impact warnings to acknowledge.",
    "확인할 영역 id를 주거나 --all을 쓰세요.": "Give the hunk ids to acknowledge, or use --all.",
    "영향 경고 %d개 확인 · 남은 것 %d개": "Acknowledged %d impact warning(s) · %d left",

    # --- note / findings / check / prompt ---
    "줄 범위가 올바르지 않습니다: %s": "Invalid line range: %s",
    "⚠ %s은(는) 최신 스냅샷에 없는 파일입니다.": "⚠ %s is not in the latest snapshot.",
    "%s 등록 · %s": "%s added · %s",
    "등록된 지적이 없습니다.": "No findings.",
    "제외": "dropped",
    "        확인 명령: %s": "        check command: %s",
    "확인 명령이 붙은 지적이 없습니다. `recheck note <위치> <내용> --check '<명령>'`으로 붙일 수 있습니다.":
        "No finding has a check command. Attach one with `recheck note <target> <text> --check '<command>'`.",
    " → 해결 처리": " → resolved",
    " → 다시 열림 (재발)": " → reopened (came back)",
    "통과": "pass",
    "실패": "fail",
    "%s: AI가 해결로 봐서 요청문에서 뺐습니다. 확인 후 `recheck resolve %s`, 그래도 넣으려면 `recheck prompt --all`.\n":
        "%s: left out because the AI judged it fixed. After checking: `recheck resolve %s`; to include it anyway: `recheck prompt --all`.\n",
    "열린 지적이 없습니다.\n": "No open findings.\n",
    "해결 처리": "resolved",
    "다시 열림": "reopened",

    # --- end / extract / judge / config / inbox ---
    "세션 %s 종료 · 회차 %d · 미검토 %d개 영역 · 열린 지적 %d개":
        "Session %s ended · round %d · %d unreviewed hunk(s) · %d open finding(s)",
    "아직 기록된 회차가 없습니다. 지적은 변경이 기록된 뒤에 추출할 수 있습니다.":
        "No round recorded yet. Findings can be extracted once changes are recorded.",
    "처리할 메시지가 없습니다. 직접 넣으려면 `recheck extract \"메시지\"`.":
        "No messages to process. To pass one directly: `recheck extract \"message\"`.",
    "실패: ": "failed: ",
    "메시지 #%d  %s": "message #%d  %s",
    "  %s 등록 · %s · %s": "  %s added · %s · %s",
    "  지적 없음": "  no findings",
    "%s 등록 · %s · %s": "%s added · %s · %s",
    "지적 없음": "no findings",
    "판정할 지적이 없습니다. 열린 지적이 없거나, 이번 회차에 이미 판정했거나, 이번 회차에 새로 등록된 지적입니다. (다시 하려면 --force)":
        "Nothing to judge: there are no open findings, or they were already judged this round, or they were added this round. (Use --force to judge again.)",
    "판정은 참고용입니다. 확인한 뒤 `recheck resolve F번호`로 확정하세요.":
        "Verdicts are advisory. After checking, confirm with `recheck resolve F<number>`.",
    "(없음)": "(none)",
    "실제로 쓰는 LLM 경로: %s": "LLM backend in use: %s",
    "알 수 없는 설정: %s (%s 중 하나)": "Unknown setting: %s (one of %s)",
    "%s 값은 %s 중 하나여야 합니다.": "%s must be one of %s.",
    "받은 메시지가 없습니다. (hook이 설치되어 있고 회차가 1 이상일 때부터 쌓입니다)":
        "No messages received. (They are collected once the hook is installed and round 1 exists.)",
    "대기": "pending",
    "처리 중": "working",
    "완료": "done",
    "오류": "error",
    "#%d  회차 %d  %s  %s  %s": "#%d  round %d  %s  %s  %s",

    # --- hook ---
    "recheck 회차 %d 기록 · %s": "recheck recorded round %d · %s",
    " · 지적 판정 중": " · judging findings",
    "hook 설치 (%s): %s": "Installed hooks (%s): %s",
    "이미 설치되어 있습니다: %s": "Already installed: %s",
    "폴더가 없습니다: %s": "No such folder: %s",
    "git 저장소 안에서 실행하거나 `--dir <폴더>`로 설치할 폴더를 지정하세요.":
        "Run this inside a git repository, or name the folder to install into with `--dir <folder>`.",
    "설정 파일을 읽을 수 없어 그대로 두었습니다 (JSON 형식 확인): %s":
        "Could not read the settings file, so it was left as it is (check its JSON): %s",
    "Claude Code는 세션을 시작한 폴더에서만 이 설정을 읽습니다. 상위 폴더처럼 다른 곳에서 "
    "세션을 시작한다면 `recheck hook install --dir <그 폴더>`로 그곳에도 설치하세요.":
        "Claude Code reads these settings only from the folder a session starts in. If you start "
        "sessions somewhere else, such as a parent folder, install there too with "
        "`recheck hook install --dir <that folder>`.",
    "실행 중인 세션에 반영되지 않으면 세션을 새로 시작하세요.":
        "If a running session does not pick this up, start a new session.",
    ".git/info/exclude에 %s 추가 (이 저장소에서만 무시)": "Added %s to .git/info/exclude (ignored in this repository only)",
    "자동 추출·판정 켜짐 (LLM 경로: %s, 모델: %s). 끄려면 `recheck config auto off`.":
        "Automatic extraction and judging are on (LLM backend: %s, model: %s). Turn off with `recheck config auto off`.",
    "LLM이 준비되지 않아 자동 추출·판정은 동작하지 않습니다. `recheck config`로 확인하세요.":
        "No LLM is set up, so automatic extraction and judging will not run. Check with `recheck config`.",

    # --- 도움말 ---
    "AI 코딩 에이전트 결과물의 재반복 점검 도구": "Re-review tool for AI coding agents' output",
    "경로": "PATH",
    "이 폴더의 저장소에서 실행": "run in the repository at this folder",
    "표시 언어 (기본: 환경에 맞춤)": "display language (default: from the environment)",
    "버전을 보여 주고 끝냄": "show the version and exit",
    "명령": "command",
    "검토 세션 시작": "start a review session",
    "비교 기준 커밋 (기본: HEAD)": "base commit to compare against (default: HEAD)",
    "작업 범위 경로/패턴 (여러 번 지정 가능)": "path or pattern of the task scope (repeatable)",
    "작업 목표 메모": "note describing the goal",
    "진행 중인 세션을 끝내고 새로 시작": "end the active session and start a new one",
    "현재 작업 트리를 새 회차로 기록": "record the current working tree as a new round",
    "기록 후 확인 명령도 실행": "also run the check commands after recording",
    "이번 회차에 봐야 할 것 보기 (기본 명령)": "show what needs review this round (default command)",
    "승인된 영역도 표시": "also list approved hunks",
    "JSON으로 출력": "print JSON",
    "영역 또는 지적의 내용 보기 (id 생략 시 전부)": "show hunks or findings (all of the queue if no id)",
    "영역 승인": "approve hunks",
    "대기열 전체 승인": "approve the whole queue",
    "해당 파일/폴더의 영역 전체 승인": "approve every hunk in this file or folder",
    "영향 경고를 확인 처리": "acknowledge impact warnings",
    "경고가 붙은 영역 id, 또는 경고에 나온 이름": "id of a hunk with a warning, or a name shown in a warning",
    "경고 전부": "all warnings",
    "브라우저 검토 화면 열기": "open the review screen in a browser",
    "포트 (기본 8787, 사용 중이면 빈 포트)": "port (default 8787; a free one if it is taken)",
    "브라우저를 자동으로 열지 않음": "do not open the browser",
    "승인 취소": "undo an approval",
    "지적 사항 등록": "add a finding",
    "영역 id, 경로[:줄[-줄]], 또는 - (전체)": "hunk id, path[:line[-line]], or - (the whole change)",
    "해결 여부를 판정할 명령 (종료 코드 0이면 해결)": "command that decides whether it is fixed (exit code 0 means fixed)",
    "지적 사항 전체 목록": "list all findings",
    "지적을 해결로 표시": "mark findings as resolved",
    "지적을 다시 열기": "reopen findings",
    "지적을 목록에서 제외": "remove findings from the list",
    "지적에 붙은 확인 명령 실행": "run the check commands attached to findings",
    "열린 지적으로 수정 요청문 출력": "print a fix request built from the open findings",
    "AI가 해결로 본 지적도 포함": "include findings the AI judged as fixed",
    "세션 종료": "end the session",
    "스냅샷 ref를 지우지 않음": "keep the snapshot refs",
    "메시지에서 지적을 자동 추출 (LLM)": "extract findings from a message (LLM)",
    "메시지 본문. - 는 표준 입력. 생략하면 hook이 쌓아 둔 메시지를 처리":
        "message text; - reads standard input; with none, process the messages collected by the hook",
    "hook이 쌓아 둔 메시지를 처리": "process the messages collected by the hook",
    "열린 지적이 해결됐는지 별도 모델로 판정 (LLM)": "ask a separate model whether open findings are fixed (LLM)",
    "지적 번호. 생략하면 열린 지적 전부": "finding numbers; all open findings if omitted",
    "이번 회차에 이미 판정한 것도 다시": "judge again even if already judged this round",
    "설정 보기/바꾸기 (llm, model, cmd, auto)": "show or change settings (llm, model, cmd, auto)",
    "hook이 받은 메시지와 처리 상태": "messages received by the hook and their state",
    "Claude Code hook 연동": "Claude Code hook integration",
    "폴더": "folder",
    "install: 저장소 루트 대신 이 폴더에 설치 (세션을 다른 폴더에서 시작할 때)":
        "install: put the hooks in this folder instead of the repository root "
        "(for sessions that start in another folder)",

    # --- 분류와 판정 (core) ---
    "다음 지적 사항을 수정해 주세요. 지적과 무관한 코드는 바꾸지 말고, 끝나면 지적 번호별로 무엇을 어디서 고쳤는지 알려 주세요.":
        "Please fix the findings below. Do not change code unrelated to them, and when you are done, tell me for each finding number what you changed and where.",
    "해결로 봄": "fixed",
    "미해결": "not fixed",
    "판단 불가": "unclear",
    " · AI %s": " · AI: %s",
    "해결": "resolved",
    " (확인 명령 통과)": " (check passed)",
    "확인 실패": "check failed",
    " (재발)": " (came back)",
    "새 지적": "new",
    "확인 필요": "needs a look",
    "변경됨": "changed",
    "그대로": "unchanged",
    "관련 영역 없음: 변경이 되돌려졌거나 이미 승인한 내용과 같습니다":
        "no related hunk: the change was reverted or matches what you already approved",
    "같은 파일의 다른 곳 %d개 영역은 바뀌었습니다": "%d other hunk(s) in the same file changed",
    "미검토": "unreviewed",
    "신규": "new",
    "승인 무효": "invalidated",
    "지적 대응 ": "response ",
    "범위 밖": "out of scope",
    "새로 손댄 파일": "newly touched",
    "시간 초과 (%d초)": "timed out (%d s)",
    "   (직전 회차에서 이 위치의 코드가 바뀌지 않았습니다.)": "   (The code at this place did not change in the last round.)",
    "   (직전 회차에서 이 위치가 바뀌었지만 아직 해결로 확인되지 않았습니다.)":
        "   (This place changed in the last round but has not been confirmed as fixed.)",
    "   (확인 명령이 실패했습니다.)": "   (The check command failed.)",
    "   (별도 모델 판정: %s. %s)": "   (Verdict from a separate model: %s. %s)",
    "(전체)": "(whole change)",

    # --- git ---
    "git을 찾을 수 없습니다.": "git was not found.",
    "git %s 실패: %s": "git %s failed: %s",
    "%s (바이너리)": "%s (binary)",
    "%s (파일 속성)": "%s (file mode)",
    "%s:%d (삭제)": "%s:%d (deleted)",
    "빈 저장소": "empty repository",
    "기준 '%s'을(를) 커밋으로 해석할 수 없습니다.": "Base '%s' does not name a commit.",

    # --- 영향 경고 ---
    "의존 대상 변경: `%s`의 정의(%s)가 승인 이후 바뀜": "dependency changed: the definition of `%s` (%s) changed after approval",
    "호출부 변경: `%s`을(를) 쓰는 %s이(가) 승인 이후 바뀜": "caller changed: `%s` is used at %s, which changed after approval",

    # --- LLM 호출 ---
    "LLM을 호출할 방법이 없습니다. 다음 중 하나를 준비하세요.\n"
    "  1) Claude Code CLI 설치 (`claude` 명령이 PATH에 있으면 자동으로 사용)\n"
    "  2) `pip install anthropic` 후 `ant auth login` (또는 ANTHROPIC_API_KEY 설정)\n"
    "  3) `recheck config cmd '<명령>'` 으로 직접 지정 (프롬프트는 표준 입력, 답은 JSON)":
        "There is no way to call an LLM. Set up one of these.\n"
        "  1) Install the Claude Code CLI (used automatically when `claude` is on PATH)\n"
        "  2) `pip install anthropic`, then `ant auth login` (or set ANTHROPIC_API_KEY)\n"
        "  3) Name a command with `recheck config cmd '<command>'` (prompt on standard input, JSON answer)",
    "llm=cmd인데 명령이 없습니다. `recheck config cmd '<명령>'`으로 지정하세요.":
        "llm=cmd but no command is set. Set one with `recheck config cmd '<command>'`.",
    "llm=cli인데 `claude` 명령을 찾을 수 없습니다.": "llm=cli but the `claude` command was not found.",
    "llm=api인데 anthropic 패키지가 없습니다. `pip install anthropic`을 실행하세요.":
        "llm=api but the anthropic package is missing. Run `pip install anthropic`.",
    "알 수 없는 llm 설정: %s (auto, api, cli, cmd 중 하나)": "Unknown llm setting: %s (one of auto, api, cli, cmd)",
    "모델 답이 JSON이 아닙니다: %s": "The model's answer is not JSON: %s",
    "모델 답이 JSON 객체가 아닙니다.": "The model's answer is not a JSON object.",
    "\n\n답은 아래 JSON 스키마를 따르는 JSON 객체 하나만 출력하세요. 다른 글은 쓰지 마세요.\n":
        "\n\nAnswer with a single JSON object that follows the JSON schema below. Write nothing else.\n",
    "Claude API 인증에 실패했습니다. `ant auth login`을 실행하거나 ANTHROPIC_API_KEY를 설정하세요.":
        "Claude API authentication failed. Run `ant auth login` or set ANTHROPIC_API_KEY.",
    "Claude API 권한 오류: %s": "Claude API permission error: %s",
    "모델 '%s'을(를) 찾을 수 없습니다. `recheck config model <id>`로 바꾸세요.":
        "Model '%s' was not found. Change it with `recheck config model <id>`.",
    "Claude API 요청 한도에 걸렸습니다. 잠시 뒤 다시 시도하세요.": "Claude API rate limit reached. Try again shortly.",
    "Claude API 오류 (%s): %s": "Claude API error (%s): %s",
    "Claude API에 연결할 수 없습니다. 네트워크를 확인하세요.": "Cannot reach the Claude API. Check your network.",
    "모델이 쓸 수 있는 답을 내지 않았습니다 (stop_reason=%s).": "The model gave no usable answer (stop_reason=%s).",
    "claude 실행이 300초 안에 끝나지 않았습니다.": "claude did not finish within 300 seconds.",
    "claude 실행 실패: %s": "claude failed: %s",
    "claude 출력이 JSON이 아닙니다: %s": "claude's output is not JSON: %s",
    "claude 오류: %s": "claude error: %s",
    "LLM 명령이 300초 안에 끝나지 않았습니다.": "The LLM command did not finish within 300 seconds.",
    "LLM 명령 실패 (종료 코드 %d): %s": "The LLM command failed (exit code %d): %s",

    # --- 추출과 판정 요청문 (review) ---
    "… (%d줄 생략)": "… (%d line(s) omitted)",
    "\n… (메시지가 길어 여기까지만 전달됨)": "\n… (message cut here because it is long)",
    "<변경_영역>\n%s\n</변경_영역>\n\n<기존_지적>\n%s\n</기존_지적>\n\n<사용자_메시지>\n%s\n</사용자_메시지>":
        "<changed_hunks>\n%s\n</changed_hunks>\n\n<existing_findings>\n%s\n</existing_findings>\n\n<user_message>\n%s\n</user_message>",
    "\n… (diff가 커서 여기서 잘림)\n": "\n… (diff cut here because it is large)\n",
    "(변경 없음)": "(no changes)",
    "(특정 위치 없음)": "(no specific place)",
    "(%s 파일은 현재 없습니다)": "(the file %s does not exist now)",
    "(파일이 길어 생략함. diff를 보세요)": "(file omitted because it is long; see the diff)",
    "<지적>\n위치: %s\n내용: %s\n</지적>\n\n<현재_코드 설명=\"> 표시가 지적한 줄\">\n%s\n</현재_코드>\n\n<지적_이후_변경>\n%s\n</지적_이후_변경>":
        "<finding>\nplace: %s\ntext: %s\n</finding>\n\n<current_code note=\"lines marked > are the flagged lines\">\n%s\n</current_code>\n\n<changes_since_finding>\n%s\n</changes_since_finding>",
    " (변경이 커서 일부만 보고 판정함)": " (judged from only part of a large change)",

    # --- 검토 화면 서버 (web) ---
    "검토 화면: %s  (끝내려면 Ctrl+C)": "Review screen: %s  (Ctrl+C to stop)",
    "git 저장소를 찾을 수 없습니다.": "No git repository found.",
    "진행 중인 세션이 없습니다. 터미널에서 `recheck start`를 실행하세요.": "No active session. Run `recheck start` in a terminal.",
    "알 수 없는 요청입니다.": "Unknown request.",
    "아직 기록된 회차가 없습니다.": "No round recorded yet.",
    "keys는 목록이어야 합니다.": "keys must be a list.",
    "지적 내용을 적어 주세요.": "Write what the finding is.",
    "그 영역은 지금 회차에 없습니다. 화면을 새로 고치세요.": "That hunk is not in the current round. Reload the page.",
    "알 수 없는 동작입니다.": "Unknown action.",
    "지적을 찾을 수 없습니다.": "Finding not found.",
    "이 주소로는 접속할 수 없습니다.": "This address is not allowed.",
    "토큰이 맞지 않습니다. 페이지를 새로 고치세요.": "The token does not match. Reload the page.",
    "내부 오류: %s": "Internal error: %s",
    "없는 주소입니다.": "Not found.",
    "요청이 너무 큽니다.": "The request is too large.",
    "요청 본문이 JSON 객체가 아닙니다.": "The request body is not a JSON object.",
}

# ---------------------------------------------------------------------------
# 모델에 주는 지시문. 영어일 때는 통째로 바꾼다.
# ---------------------------------------------------------------------------
EXTRACT_SYSTEM_EN = """\
You are one part of a tool that keeps a code review ledger. You receive one message that a user sent to an AI coding agent, and you pick out only the "findings about code the agent has already written". A finding is a request to fix something or a problem being raised.

The list is used in the next round to track whether each finding was really fixed. So leave out anything that is not something to track: new feature requests, questions, praise, instructions to proceed, small talk. The user has to delete wrong entries by hand, so when it is unclear whether something is a finding, it is better to leave it out.

- Split findings that are independent of each other.
- Write message as one sentence that keeps the user's language and wording. Do not add anything the user did not say.
- target is the place the finding points at. If a hunk in the list of changed hunks matches, use the id in square brackets as it is; otherwise use "path:start-end" or "path". If the place cannot be determined, leave it as an empty string. Do not guess a place.
- Do not add a finding that says the same thing as an existing one.
- If there are no findings, return an empty array."""

JUDGE_SYSTEM_EN = """\
You judge whether one finding from a code review has been fixed by later code changes. The explanation written by the agent that made the changes is deliberately not given. Judge only from the code and the diff you are given.

- resolved: the diff or the current code gives direct evidence that the problem is gone.
- not_resolved: there is no related change, or only part was fixed, or a fix was attempted but the problem remains.
- unclear: the code needed to decide was not given.

The fix may have been made somewhere other than the flagged place, so read the whole diff. In reason, give the basis for your verdict in one or two sentences and quote the relevant code briefly. Do not look for and report other problems unrelated to the finding. That is a person's job."""

# ---------------------------------------------------------------------------
# 검토 화면 (JavaScript). 자리 표시는 {0}, {1} …
# ---------------------------------------------------------------------------
UI_EN: Dict[str, str] = {
    "불러오는 중…": "Loading…",
    "현재 작업 폴더 상태를 새 회차로 기록": "Record the current working folder as a new round",
    "새 회차 기록": "Record round",
    "열린 지적이 해결됐는지 별도 모델로 판정": "Ask a separate model whether open findings are fixed",
    "AI 판정": "AI judge",
    "열린 지적으로 에이전트에게 보낼 요청문 만들기": "Build a request for the agent from the open findings",
    "수정 요청문": "Fix request",
    "검토 대기열": "Review queue",
    "지적 사항": "Findings",
    "AI가 해결로 본 지적도 포함": "Include findings the AI judged as fixed",
    "닫기": "Close",
    "복사": "Copy",
    "요청 실패 ({0})": "Request failed ({0})",
    "지적": "Finding",
    "승인": "Approve",
    "승인을 취소했습니다": "Approval removed",
    "승인 취소": "Undo approval",
    "승인됨": "approved",
    "내용 변경 (바이너리 또는 파일 속성)": "content changed (binary or file mode)",
    "… {0}줄 더 있습니다. 터미널에서 `recheck show {1}`": "… {0} more line(s). In a terminal: `recheck show {1}`",
    "직전 회차 이후 이 영역에서 바뀐 부분": "Changed in this hunk since the previous round",
    "무엇이 문제인지 적으세요": "Describe the problem",
    "지적 내용": "Finding text",
    "{0} 등록": "{0} added",
    "등록": "Add",
    "자동": "auto",
    "관련 영역으로 이동": "Go to the related hunk",
    "확인 명령: {0}": "check command: {0}",
    "해결 처리": "Resolved",
    "해결": "Resolve",
    "제외": "Drop",
    "다시 열림": "Reopened",
    "다시 열기": "Reopen",
    "세션 {0} · 회차 {1} · 기준 {2}": "session {0} · round {1} · base {2}",
    "볼 것 {0}개 영역 {1}줄 / 전체 {2}줄": "to review: {0} hunk(s), {1} line(s) / {2} in all",
    "열린 지적이 해결됐는지 별도 모델({0})로 판정": "Ask a separate model ({0}) whether open findings are fixed",
    "LLM이 준비되지 않았습니다. 터미널에서 `recheck config`로 확인하세요.": "No LLM is set up. Check with `recheck config` in a terminal.",
    "마지막 스냅샷 이후 작업 폴더가 바뀌었습니다. 지금 보이는 내용은 이전 상태입니다.":
        "The working folder changed since the last snapshot. What you see is the earlier state.",
    "✓ 검토 완료: 볼 영역과 열린 지적이 없습니다.": "✓ Review complete: no hunks to review and no open findings.",
    " (영향 경고 {0}건은 남아 있습니다)": " ({0} impact warning(s) remain)",
    "아직 기록된 변경이 없습니다. 에이전트 작업이 끝난 뒤 ‘새 회차 기록’을 누르세요.":
        "No changes recorded yet. Press “Record round” after the agent finishes.",
    "봐야 할 영역 ({0})": "To review ({0})",
    "이번 회차에 볼 영역이 없습니다.": "Nothing to review this round.",
    "{0}개 영역 {1}줄": "{0} hunk(s), {1} line(s)",
    "{0}: {1}개 영역 승인": "{0}: approved {1} hunk(s)",
    "이 파일 {0}개 승인": "Approve all {0} in this file",
    "영향 경고 ({0}) · 승인한 코드는 그대로지만 관련 코드가 바뀌었습니다":
        "Impact warnings ({0}) · approved code is unchanged but related code changed",
    "승인한 코드 보기": "Show the approved code",
    "외 {0}곳": "and {0} more",
    "확인 처리했습니다": "Acknowledged",
    "확인": "Acknowledge",
    "되돌려진 승인 ({0}) · 승인했던 변경이 사라졌습니다": "Reverted approvals ({0}) · changes you approved are gone",
    "승인됨 · 변동 없음 ({0}개 영역 {1}줄)": "Approved · unchanged ({0} hunk(s), {1} line(s))",
    "지적 사항 ({0}개 열림)": "Findings ({0} open)",
    "등록된 지적이 없습니다. 영역의 ‘지적’ 버튼으로 남기세요.": "No findings yet. Add one with a hunk's “Finding” button.",
    "특정 위치가 없는 지적 추가": "Add a finding with no specific place",
    "위치 없는 지적": "Finding without a place",
    "추가": "Add",
    " 이동 · ": " move · ",
    " 승인 · ": " approve · ",
    " 지적": " finding",
    "회차 {0} 기록": "Recorded round {0}",
    "변경 없음: 직전 회차와 같습니다": "No change: same as the previous round",
    "이 지적과 연결된 영역이 대기열에 없습니다": "No hunk in the queue is linked to this finding",
    "{0}: AI가 해결로 봐서 뺐습니다": "{0}: left out because the AI judged it fixed",
    "열린 지적이 없습니다": "No open findings",
    "판정 중입니다…": "Judging…",
    "{0}개 지적을 판정했습니다": "Judged {0} finding(s)",
    "판정할 지적이 없습니다": "Nothing to judge",
    "복사했습니다": "Copied",
}
