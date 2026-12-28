"""검토 장부: 세션, 회차, 승인, 지적 사항, 받은 메시지, 설정을 SQLite에 기록한다."""
from __future__ import annotations

import json
import os
import secrets
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional

from .i18n import _

SCHEMA = """
CREATE TABLE IF NOT EXISTS session(
  id TEXT PRIMARY KEY, base TEXT NOT NULL, base_label TEXT, scope TEXT, goal TEXT,
  created_at TEXT, ended_at TEXT);
CREATE TABLE IF NOT EXISTS round(
  session_id TEXT, n INTEGER, commit_sha TEXT, tree TEXT, at TEXT,
  PRIMARY KEY(session_id, n));
CREATE TABLE IF NOT EXISTS approval(
  session_id TEXT, key TEXT, round INTEGER, file TEXT, at TEXT,
  PRIMARY KEY(session_id, key));
CREATE TABLE IF NOT EXISTS finding(
  session_id TEXT, id INTEGER, file TEXT, line_start INTEGER, line_end INTEGER,
  anchor_round INTEGER, message TEXT, check_cmd TEXT, status TEXT,
  created_round INTEGER, changed_rounds TEXT, resolved_by TEXT,
  check_round INTEGER, check_ok INTEGER, check_output TEXT, reopened_round INTEGER,
  PRIMARY KEY(session_id, id));
CREATE TABLE IF NOT EXISTS inbox(
  id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, round INTEGER, text TEXT,
  at TEXT, status TEXT, result TEXT);
CREATE TABLE IF NOT EXISTS config(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS ack(session_id TEXT, key TEXT, at TEXT, PRIMARY KEY(session_id, key));
"""

# 1단계 장부에 없던 열. 기존 장부를 열 때 추가한다.
FINDING_ADDED_COLUMNS = {
    "source": "TEXT",          # user | auto (메시지에서 자동 추출)
    "judge_round": "INTEGER",
    "judge_verdict": "TEXT",   # resolved | not_resolved | unclear
    "judge_reason": "TEXT",
}

CONFIG_DEFAULTS = {
    "llm": "auto",              # auto | api | cli | cmd
    "model": "claude-opus-5-6",
    "cmd": "",                  # llm=cmd일 때 실행할 명령 (프롬프트는 표준 입력)
    "auto": "on",               # hook에서 추출·판정을 자동 실행
}


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


@dataclass
class Session:
    id: str
    base: str
    base_label: str
    scope: List[str]
    goal: Optional[str]
    created_at: str
    ended_at: Optional[str] = None


@dataclass
class Round:
    n: int
    commit: str
    tree: str
    at: str


@dataclass
class Message:
    id: int
    round: int
    text: str
    at: str
    status: str  # pending | working | done | error
    result: Optional[str]


@dataclass
class Finding:
    id: int
    file: Optional[str]
    start: Optional[int]
    end: Optional[int]
    anchor_round: int
    message: str
    check_cmd: Optional[str] = None
    status: str = "open"  # open | resolved | dropped
    created_round: int = 0
    changed_rounds: List[int] = field(default_factory=list)
    resolved_by: Optional[str] = None  # user | check
    check_round: Optional[int] = None
    check_ok: Optional[bool] = None
    check_output: Optional[str] = None
    reopened_round: Optional[int] = None
    source: str = "user"
    judge_round: Optional[int] = None
    judge_verdict: Optional[str] = None
    judge_reason: Optional[str] = None

    @property
    def fid(self) -> str:
        return "F%d" % self.id

    def loc(self) -> str:
        if self.file is None:
            return _("(전체)")
        if self.start is None:
            return self.file
        if self.end is None or self.end == self.start:
            return "%s:%d" % (self.file, self.start)
        return "%s:%d-%d" % (self.file, self.start, self.end)


class Ledger:
    def __init__(self, state_dir: str) -> None:
        self.path = os.path.join(state_dir, "ledger.db")
        self.db = sqlite3.connect(self.path, timeout=10)
        self.db.executescript(SCHEMA)
        have = {r[1] for r in self.db.execute("PRAGMA table_info(finding)")}
        for name, kind in FINDING_ADDED_COLUMNS.items():
            if name not in have:
                with self.db:
                    self.db.execute("ALTER TABLE finding ADD COLUMN %s %s" % (name, kind))

    def close(self) -> None:
        self.db.close()

    # --- 세션 ---
    def _session(self, row) -> Session:
        return Session(
            id=row[0], base=row[1], base_label=row[2] or "", scope=json.loads(row[3] or "[]"),
            goal=row[4], created_at=row[5], ended_at=row[6],
        )

    def active(self) -> Optional[Session]:
        row = self.db.execute(
            "SELECT id, base, base_label, scope, goal, created_at, ended_at FROM session "
            "WHERE ended_at IS NULL ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        return self._session(row) if row else None

    def create_session(self, base: str, base_label: str, scope: List[str], goal: Optional[str]) -> Session:
        s = Session(id=secrets.token_hex(3), base=base, base_label=base_label,
                    scope=list(scope), goal=goal, created_at=now())
        with self.db:
            self.db.execute(
                "INSERT INTO session(id, base, base_label, scope, goal, created_at) VALUES(?,?,?,?,?,?)",
                (s.id, s.base, s.base_label, json.dumps(s.scope, ensure_ascii=False), s.goal, s.created_at),
            )
        return s

    def end_session(self, session_id: str) -> None:
        with self.db:
            self.db.execute("UPDATE session SET ended_at=? WHERE id=?", (now(), session_id))

    # --- 회차 ---
    def rounds(self, session_id: str) -> List[Round]:
        rows = self.db.execute(
            "SELECT n, commit_sha, tree, at FROM round WHERE session_id=? ORDER BY n", (session_id,)
        ).fetchall()
        return [Round(n=r[0], commit=r[1], tree=r[2], at=r[3]) for r in rows]

    def add_round(self, session_id: str, n: int, commit: str, tree: str) -> Round:
        r = Round(n=n, commit=commit, tree=tree, at=now())
        with self.db:
            self.db.execute(
                "INSERT INTO round(session_id, n, commit_sha, tree, at) VALUES(?,?,?,?,?)",
                (session_id, n, commit, tree, r.at),
            )
        return r

    # --- 승인 ---
    def approvals(self, session_id: str) -> Dict[str, int]:
        rows = self.db.execute(
            "SELECT key, round FROM approval WHERE session_id=?", (session_id,)
        ).fetchall()
        return {r[0]: r[1] for r in rows}

    def approve(self, session_id: str, key: str, round_n: int, file: str) -> None:
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO approval(session_id, key, round, file, at) VALUES(?,?,?,?,?)",
                (session_id, key, round_n, file, now()),
            )

    def unapprove(self, session_id: str, key: str) -> None:
        with self.db:
            self.db.execute("DELETE FROM approval WHERE session_id=? AND key=?", (session_id, key))

    # --- 지적 사항 ---
    def findings(self, session_id: str) -> List[Finding]:
        rows = self.db.execute(
            "SELECT id, file, line_start, line_end, anchor_round, message, check_cmd, status, "
            "created_round, changed_rounds, resolved_by, check_round, check_ok, check_output, "
            "reopened_round, source, judge_round, judge_verdict, judge_reason "
            "FROM finding WHERE session_id=? ORDER BY id", (session_id,)
        ).fetchall()
        out = []
        for r in rows:
            out.append(Finding(
                id=r[0], file=r[1], start=r[2], end=r[3], anchor_round=r[4], message=r[5],
                check_cmd=r[6], status=r[7], created_round=r[8],
                changed_rounds=json.loads(r[9] or "[]"), resolved_by=r[10], check_round=r[11],
                check_ok=None if r[12] is None else bool(r[12]), check_output=r[13],
                reopened_round=r[14], source=r[15] or "user", judge_round=r[16],
                judge_verdict=r[17], judge_reason=r[18],
            ))
        return out

    def add_finding(self, session_id: str, file: Optional[str], start: Optional[int],
                    end: Optional[int], round_n: int, message: str,
                    check_cmd: Optional[str], source: str = "user",
                    created_round: Optional[int] = None) -> Finding:
        row = self.db.execute(
            "SELECT COALESCE(MAX(id), 0) + 1 FROM finding WHERE session_id=?", (session_id,)
        ).fetchone()
        f = Finding(id=row[0], file=file, start=start, end=end, anchor_round=round_n,
                    message=message, check_cmd=check_cmd, source=source,
                    created_round=round_n if created_round is None else created_round)
        self.save_finding(session_id, f)
        return f

    def save_finding(self, session_id: str, f: Finding) -> None:
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO finding(session_id, id, file, line_start, line_end, "
                "anchor_round, message, check_cmd, status, created_round, changed_rounds, "
                "resolved_by, check_round, check_ok, check_output, reopened_round, source, "
                "judge_round, judge_verdict, judge_reason) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (session_id, f.id, f.file, f.start, f.end, f.anchor_round, f.message, f.check_cmd,
                 f.status, f.created_round, json.dumps(f.changed_rounds), f.resolved_by,
                 f.check_round, None if f.check_ok is None else int(f.check_ok),
                 f.check_output, f.reopened_round, f.source, f.judge_round, f.judge_verdict,
                 f.judge_reason),
            )

    # --- 받은 메시지 (지적 추출 대기열) ---
    def add_message(self, session_id: str, round_n: int, text: str) -> int:
        with self.db:
            cur = self.db.execute(
                "INSERT INTO inbox(session_id, round, text, at, status) VALUES(?,?,?,?,'pending')",
                (session_id, round_n, text, now()),
            )
        return int(cur.lastrowid)

    def claim_messages(self, session_id: str) -> List[Message]:
        """대기 중인 메시지를 '처리 중'으로 바꿔 가져온다. 다른 작업자와 겹치지 않는다."""
        rows = self.db.execute(
            "SELECT id FROM inbox WHERE session_id=? AND status='pending' ORDER BY id", (session_id,)
        ).fetchall()
        claimed = []
        for (mid,) in rows:
            with self.db:
                cur = self.db.execute(
                    "UPDATE inbox SET status='working' WHERE id=? AND status='pending'", (mid,))
            if cur.rowcount == 1:
                claimed.append(mid)
        return [m for m in self.messages(session_id, limit=10000) if m.id in claimed]

    def finish_message(self, message_id: int, status: str, result: str) -> None:
        with self.db:
            self.db.execute("UPDATE inbox SET status=?, result=? WHERE id=?", (status, result, message_id))

    def messages(self, session_id: str, limit: int = 20) -> List[Message]:
        rows = self.db.execute(
            "SELECT id, round, text, at, status, result FROM inbox WHERE session_id=? "
            "ORDER BY id DESC LIMIT ?", (session_id, limit)
        ).fetchall()
        return [Message(id=r[0], round=r[1], text=r[2], at=r[3], status=r[4], result=r[5])
                for r in reversed(rows)]

    # --- 확인한 영향 경고 ---
    def acks(self, session_id: str) -> set:
        return {r[0] for r in self.db.execute("SELECT key FROM ack WHERE session_id=?", (session_id,))}

    def ack(self, session_id: str, key: str) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO ack(session_id, key, at) VALUES(?,?,?)",
                            (session_id, key, now()))

    # --- 설정 (저장소 단위) ---
    def config(self) -> Dict[str, str]:
        out = dict(CONFIG_DEFAULTS)
        for k, v in self.db.execute("SELECT key, value FROM config"):
            out[k] = v
        return out

    def set_config(self, key: str, value: str) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO config(key, value) VALUES(?,?)", (key, value))
