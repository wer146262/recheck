"""LLM 호출. 세 가지 경로를 지원한다.

- api: 공식 Anthropic Python SDK (`pip install anthropic`)
- cli: Claude Code의 `claude -p` (이미 로그인된 Claude Code를 그대로 사용)
- cmd: 사용자가 지정한 명령 (프롬프트를 표준 입력으로 받고 JSON을 표준 출력으로 냄)
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
from typing import Dict

from .i18n import _

# 이 값이 설정된 환경에서 실행된 recheck hook은 아무 일도 하지 않는다.
# (cli 경로에서 띄운 claude가 다시 recheck hook을 부르는 것을 막는다.)
INTERNAL_ENV = "RECHECK_INTERNAL"

# 거부 시 서버 쪽 대체 모델(fallbacks)을 켤 수 있는 모델.
FALLBACK_MODELS = {
    "claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-6", "claude-opus-5-5",
    "claude-opus-5", "claude-sonnet-5-6", "claude-sonnet-5-5",
}

SETUP_GUIDE = (
    "LLM을 호출할 방법이 없습니다. 다음 중 하나를 준비하세요.\n"
    "  1) Claude Code CLI 설치 (`claude` 명령이 PATH에 있으면 자동으로 사용)\n"
    "  2) `pip install anthropic` 후 `ant auth login` (또는 ANTHROPIC_API_KEY 설정)\n"
    "  3) `recheck config cmd '<명령>'` 으로 직접 지정 (프롬프트는 표준 입력, 답은 JSON)"
)


class LLMError(Exception):
    pass


class LLMUnavailable(LLMError):
    pass


def settings(cfg: Dict[str, str]) -> Dict[str, str]:
    return {
        "llm": os.environ.get("RECHECK_LLM") or cfg.get("llm", "auto"),
        "model": os.environ.get("RECHECK_MODEL") or cfg.get("model", "claude-opus-5-6"),
        "cmd": os.environ.get("RECHECK_LLM_CMD") or cfg.get("cmd", ""),
    }


def pick_backend(cfg: Dict[str, str]) -> str:
    s = settings(cfg)
    b = s["llm"]
    if b == "auto":
        if s["cmd"]:
            return "cmd"
        if shutil.which("claude"):
            return "cli"
        if importlib.util.find_spec("anthropic") is not None:
            return "api"
        raise LLMUnavailable(_(SETUP_GUIDE))
    if b == "cmd" and not s["cmd"]:
        raise LLMUnavailable(_("llm=cmd인데 명령이 없습니다. `recheck config cmd '<명령>'`으로 지정하세요."))
    if b == "cli" and not shutil.which("claude"):
        raise LLMUnavailable(_("llm=cli인데 `claude` 명령을 찾을 수 없습니다."))
    if b == "api" and importlib.util.find_spec("anthropic") is None:
        raise LLMUnavailable(_("llm=api인데 anthropic 패키지가 없습니다. `pip install anthropic`을 실행하세요."))
    if b not in ("api", "cli", "cmd"):
        raise LLMUnavailable(_("알 수 없는 llm 설정: %s (auto, api, cli, cmd 중 하나)") % b)
    return b


def extract_json(text: str) -> dict:
    """모델 답에서 JSON 객체를 꺼낸다. 앞뒤에 설명이나 코드 울타리가 붙어 있어도 된다."""
    text = text.strip()
    try:
        data = json.loads(text)
    except ValueError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise LLMError(_("모델 답이 JSON이 아닙니다: %s") % text[:200])
        try:
            data = json.loads(text[start:end + 1])
        except ValueError:
            raise LLMError(_("모델 답이 JSON이 아닙니다: %s") % text[:200])
    if not isinstance(data, dict):
        raise LLMError(_("모델 답이 JSON 객체가 아닙니다."))
    return data


def _json_instruction(schema: dict) -> str:
    return (_("\n\n답은 아래 JSON 스키마를 따르는 JSON 객체 하나만 출력하세요. 다른 글은 쓰지 마세요.\n")
            + json.dumps(schema, ensure_ascii=False))


def _api(model: str, system: str, user: str, schema: dict) -> dict:
    import anthropic

    client = anthropic.Anthropic()
    params = dict(
        model=model,
        max_tokens=16000,
        system=system,
        messages=[{"role": "user", "content": user}],
        output_config={"effort": "medium", "format": {"type": "json_schema", "schema": schema}},
    )
    last_stop = ""
    for _attempt in range(2):  # 스키마 불일치로 멈춘 답은 버리고 한 번 다시 보낸다
        try:
            if model in FALLBACK_MODELS:
                response = client.beta.messages.create(
                    betas=["server-side-fallback-2026-07-01"], fallbacks="default", **params)
            else:
                response = client.messages.create(**params)
        except anthropic.AuthenticationError:
            raise LLMUnavailable(_("Claude API 인증에 실패했습니다. `ant auth login`을 실행하거나 "
                                 "ANTHROPIC_API_KEY를 설정하세요."))
        except anthropic.PermissionDeniedError as e:
            raise LLMError(_("Claude API 권한 오류: %s") % e.message)
        except anthropic.NotFoundError:
            raise LLMError(_("모델 '%s'을(를) 찾을 수 없습니다. `recheck config model <id>`로 바꾸세요.") % model)
        except anthropic.RateLimitError:
            raise LLMError(_("Claude API 요청 한도에 걸렸습니다. 잠시 뒤 다시 시도하세요."))
        except anthropic.APIStatusError as e:
            raise LLMError(_("Claude API 오류 (%s): %s") % (e.status_code, e.message))
        except anthropic.APIConnectionError:
            raise LLMError(_("Claude API에 연결할 수 없습니다. 네트워크를 확인하세요."))
        last_stop = response.stop_reason or ""
        if last_stop == "end_turn":
            texts = [b.text for b in response.content if b.type == "text"]
            if texts:
                return extract_json(texts[-1])
        if last_stop != "schema_enforcement_failed":
            break
    raise LLMError(_("모델이 쓸 수 있는 답을 내지 않았습니다 (stop_reason=%s).") % last_stop)


def _cli(model: str, system: str, user: str, schema: dict) -> dict:
    env = dict(os.environ)
    env[INTERNAL_ENV] = "1"
    args = [
        "claude", "-p", user + _json_instruction(schema),
        "--output-format", "json",
        "--model", model,
        "--system-prompt", system,
        "--tools", "",
        "--settings", json.dumps({"disableAllHooks": True}),
    ]
    # 저장소 밖에서 실행해 프로젝트 설정과 hook이 끼어들지 않게 한다.
    with tempfile.TemporaryDirectory(prefix="recheck-llm-") as tmp:
        try:
            p = subprocess.run(args, cwd=tmp, env=env, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=300)
        except subprocess.TimeoutExpired:
            raise LLMError(_("claude 실행이 300초 안에 끝나지 않았습니다."))
    out = p.stdout.decode("utf-8", "replace")
    if p.returncode != 0:
        raise LLMError(_("claude 실행 실패: %s") % (p.stderr.decode("utf-8", "replace").strip() or out[:300]))
    try:
        envelope = json.loads(out)
    except ValueError:
        raise LLMError(_("claude 출력이 JSON이 아닙니다: %s") % out[:200])
    if envelope.get("is_error"):
        raise LLMError(_("claude 오류: %s") % str(envelope.get("result", ""))[:300])
    return extract_json(str(envelope.get("result", "")))


def _cmd(cmd: str, system: str, user: str, schema: dict) -> dict:
    env = dict(os.environ)
    env[INTERNAL_ENV] = "1"
    prompt = system + "\n\n" + user + _json_instruction(schema)
    try:
        p = subprocess.run(cmd, shell=True, env=env, input=prompt.encode("utf-8"),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=300)
    except subprocess.TimeoutExpired:
        raise LLMError(_("LLM 명령이 300초 안에 끝나지 않았습니다."))
    if p.returncode != 0:
        raise LLMError(_("LLM 명령 실패 (종료 코드 %d): %s") % (
            p.returncode, p.stderr.decode("utf-8", "replace").strip()[:300]))
    return extract_json(p.stdout.decode("utf-8", "replace"))


def complete_json(cfg: Dict[str, str], system: str, user: str, schema: dict) -> dict:
    """system/user 프롬프트를 보내고 schema를 따르는 JSON 객체를 받는다."""
    s = settings(cfg)
    backend = pick_backend(cfg)
    if backend == "api":
        return _api(s["model"], system, user, schema)
    if backend == "cli":
        return _cli(s["model"], system, user, schema)
    return _cmd(s["cmd"], system, user, schema)
