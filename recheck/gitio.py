"""git 입출력: 저장소 탐색, 작업 트리 스냅샷, diff 파싱."""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .i18n import _

BIG = 10 ** 9
Interval = Tuple[int, int]

# 사용자 git 설정과 무관하게 항상 같은 결과가 나오도록 고정한다.
DIFF_OPTS = [
    "--no-renames", "--no-color", "--no-ext-diff", "--no-textconv",
    "--full-index", "-U0", "--diff-algorithm=histogram",
    "--src-prefix=a/", "--dst-prefix=b/",
]
HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@ ?(.*)$")
QUOTED_RE = re.compile(r'^"a/((?:[^"\\]|\\.)*)"')


SHA_RE = re.compile(r"^[0-9a-f]{40,64}$")
_FILE_CACHE: Dict[Tuple[str, str, str], List[str]] = {}


class GitError(Exception):
    pass


def _split_lines(text: str) -> List[str]:
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _remember(key: Tuple[str, str, str], lines: List[str]) -> None:
    if len(_FILE_CACHE) > 4000:
        _FILE_CACHE.clear()
    _FILE_CACHE[key] = lines


def git(cwd: str, args: List[str], env: Optional[Dict[str, str]] = None, check: bool = True) -> str:
    full = dict(os.environ)
    if env:
        full.update(env)
    try:
        p = subprocess.run(
            ["git", "-c", "core.quotePath=false"] + list(args),
            cwd=cwd, env=full, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
    except FileNotFoundError:
        raise GitError(_("git을 찾을 수 없습니다."))
    if check and p.returncode != 0:
        msg = p.stderr.decode("utf-8", "replace").strip()
        raise GitError(_("git %s 실패: %s") % (args[0], msg))
    return p.stdout.decode("utf-8", "surrogateescape")


def interval(start: int, count: int) -> Interval:
    """git의 (시작, 개수)를 반열린 구간 [s, e)로 바꾼다.

    개수가 0이면 git은 '그 줄 뒤'를 가리키므로 빈 구간 [start+1, start+1)이 된다.
    """
    if count > 0:
        return (start, start + count)
    return (start + 1, start + 1)


def touches(a: Interval, b: Interval, margin: int = 0) -> bool:
    """두 구간이 겹치거나 맞닿아 있으면 참."""
    return a[0] - margin <= b[1] and b[0] <= a[1] + margin


@dataclass
class Hunk:
    file: str
    old_start: int
    old_count: int
    new_start: int
    new_count: int
    header: str = ""
    removed: List[str] = field(default_factory=list)
    added: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    kind: str = "text"  # text | binary | meta
    meta: str = ""
    new_file: bool = False
    deleted_file: bool = False
    key: str = ""

    def old_iv(self) -> Interval:
        if self.kind != "text":
            return (0, BIG)
        return interval(self.old_start, self.old_count)

    def new_iv(self) -> Interval:
        if self.kind != "text":
            return (0, BIG)
        return interval(self.new_start, self.new_count)

    @property
    def lines(self) -> int:
        if self.kind != "text":
            return 1
        return len(self.removed) + len(self.added)

    def loc(self) -> str:
        if self.kind == "binary":
            return _("%s (바이너리)") % self.file
        if self.kind == "meta":
            return _("%s (파일 속성)") % self.file
        if self.new_count == 0:
            return _("%s:%d (삭제)") % (self.file, max(1, self.new_start))
        if self.new_count == 1:
            return "%s:%d" % (self.file, self.new_start)
        return "%s:%d-%d" % (self.file, self.new_start, self.new_start + self.new_count - 1)

    def finalize(self) -> None:
        """승인의 기준이 되는 키를 만든다.

        키 = 파일 + 기준(base) 쪽 줄 범위 + 바뀐 내용. 기준은 세션 동안 고정이므로
        코드가 위아래로 밀려도 키가 유지되고, 내용이 달라지면 키가 달라진다.
        """
        norm = lambda s: s.rstrip(" \t\r")
        body = "\n".join(
            ["-" + norm(l) for l in self.removed]
            + ["+" + norm(l) for l in self.added]
            + self.notes
        )
        raw = "\0".join([
            self.file, self.kind, "%d,%d" % (self.old_start, self.old_count), self.meta, body,
        ])
        self.key = hashlib.sha1(raw.encode("utf-8", "surrogateescape")).hexdigest()


def parse_diff(text: str) -> List[Hunk]:
    hunks: List[Hunk] = []
    file: Optional[str] = None
    cur: Optional[Hunk] = None
    sec: Dict[str, object] = {}
    sec_hunks: List[Hunk] = []
    last_side = ""

    def close() -> None:
        if file is None:
            return
        if not sec_hunks:
            sec_hunks.append(Hunk(
                file=file, old_start=0, old_count=0, new_start=0, new_count=0,
                kind="binary" if sec.get("binary") else "meta",
                meta="; ".join(list(sec.get("meta", [])) + [str(sec.get("index", ""))]),
            ))
        for h in sec_hunks:
            h.new_file = bool(sec.get("new"))
            h.deleted_file = bool(sec.get("deleted"))
            h.finalize()
            hunks.append(h)

    for line in text.split("\n"):
        if line.startswith("diff --git "):
            close()
            rest = line[len("diff --git "):]
            m = QUOTED_RE.match(rest)
            if m:
                file = m.group(1)
            else:
                # --no-renames라 양쪽 경로가 같다: "a/" + P + " b/" + P
                n = (len(rest) - 5) // 2
                file = rest[2:2 + n]
            sec = {"meta": [], "index": "", "binary": False, "new": False, "deleted": False}
            sec_hunks = []
            cur = None
        elif file is None:
            continue
        elif line.startswith("@@ "):
            m = HUNK_RE.match(line)
            if not m:
                continue
            cur = Hunk(
                file=file,
                old_start=int(m.group(1)),
                old_count=int(m.group(2)) if m.group(2) is not None else 1,
                new_start=int(m.group(3)),
                new_count=int(m.group(4)) if m.group(4) is not None else 1,
                header=m.group(5).strip(),
            )
            sec_hunks.append(cur)
            last_side = ""
        elif cur is not None:
            c = line[:1]
            if c == "-":
                cur.removed.append(line[1:])
                last_side = "-"
            elif c == "+":
                cur.added.append(line[1:])
                last_side = "+"
            elif c == "\\":
                cur.notes.append(last_side + line)
        else:
            if line.startswith("new file mode"):
                sec["new"] = True
                sec["meta"].append(line)  # type: ignore[union-attr]
            elif line.startswith("deleted file mode"):
                sec["deleted"] = True
                sec["meta"].append(line)  # type: ignore[union-attr]
            elif line.startswith("old mode") or line.startswith("new mode"):
                sec["meta"].append(line)  # type: ignore[union-attr]
            elif line.startswith("index "):
                sec["index"] = line
            elif line.startswith("Binary files ") or line.startswith("GIT binary patch"):
                sec["binary"] = True
    close()
    return hunks


def by_file(hunks: List[Hunk]) -> Dict[str, List[Hunk]]:
    out: Dict[str, List[Hunk]] = {}
    for h in hunks:
        out.setdefault(h.file, []).append(h)
    return out


@dataclass
class Repo:
    root: str
    gdir: str

    @staticmethod
    def discover(cwd: str) -> Optional["Repo"]:
        try:
            root = git(cwd, ["rev-parse", "--show-toplevel"]).strip()
            gdir = git(cwd, ["rev-parse", "--absolute-git-dir"]).strip()
        except (GitError, OSError):
            return None
        if not root or not gdir:
            return None
        return Repo(root=root, gdir=gdir)

    def git(self, args: List[str], env: Optional[Dict[str, str]] = None, check: bool = True) -> str:
        return git(self.root, args, env=env, check=check)

    def state_dir(self, create: bool = True) -> str:
        d = os.path.join(self.gdir, "recheck")
        if create:
            os.makedirs(d, exist_ok=True)
        return d

    def resolve_base(self, rev: Optional[str]) -> Tuple[str, str]:
        """(기준 객체 id, 표시용 이름). 커밋이 없는 저장소는 빈 트리를 기준으로 삼는다."""
        if rev is None:
            out = self.git(["rev-parse", "--verify", "-q", "HEAD^{commit}"], check=False).strip()
            if out:
                return out, "HEAD"
            empty = self.git(["hash-object", "-t", "tree", "/dev/null"]).strip()
            return empty, _("빈 저장소")
        out = self.git(["rev-parse", "--verify", "-q", rev + "^{commit}"], check=False).strip()
        if not out:
            raise GitError(_("기준 '%s'을(를) 커밋으로 해석할 수 없습니다.") % rev)
        return out, rev

    def tree_of(self, rev: str) -> str:
        return self.git(["rev-parse", "--verify", rev + "^{tree}"]).strip()

    def is_commit(self, rev: str) -> bool:
        return self.git(["cat-file", "-t", rev], check=False).strip() == "commit"

    def worktree_tree(self) -> str:
        """작업 트리 전체(추적 안 된 파일 포함, .gitignore 제외)를 트리 객체로 기록한다.

        임시 인덱스를 쓰므로 실제 인덱스와 작업 파일은 건드리지 않는다.
        """
        tmp = os.path.join(self.state_dir(), "index.%d.%d.tmp" % (os.getpid(), threading.get_ident()))
        real = self.git(["rev-parse", "--git-path", "index"]).strip()
        if not os.path.isabs(real):
            real = os.path.join(self.root, real)
        env = {"GIT_INDEX_FILE": tmp}
        try:
            if os.path.exists(real):
                shutil.copyfile(real, tmp)
                # 인덱스 파일의 시각까지 옮긴다. git은 "파일이 인덱스와 같은 초에 고쳐졌는가"를 이 시각으로
                # 가려서 내용을 다시 읽는데, 복사본의 시각이 새것이면 크기가 같은 변경을 놓친다.
                st = os.stat(real)
                os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
            self.git(["add", "-A", "--", "."], env=env)
            return self.git(["write-tree"], env=env).strip()
        finally:
            for p in (tmp, tmp + ".lock"):
                try:
                    os.remove(p)
                except OSError:
                    pass

    def commit_tree(self, tree: str, parent: Optional[str], message: str) -> str:
        env = {
            "GIT_AUTHOR_NAME": "recheck", "GIT_AUTHOR_EMAIL": "recheck@localhost",
            "GIT_COMMITTER_NAME": "recheck", "GIT_COMMITTER_EMAIL": "recheck@localhost",
        }
        args = ["commit-tree", "--no-gpg-sign", tree, "-m", message]
        if parent:
            args += ["-p", parent]
        return self.git(args, env=env).strip()

    def set_ref(self, session_id: str, n: int, commit: str) -> None:
        self.git(["update-ref", "refs/recheck/%s/%d" % (session_id, n), commit])

    def delete_refs(self, session_id: str) -> int:
        out = self.git(["for-each-ref", "--format=%(refname)", "refs/recheck/%s/" % session_id])
        refs = [r for r in out.split("\n") if r]
        for r in refs:
            self.git(["update-ref", "-d", r])
        return len(refs)

    def diff(self, a: str, b: str) -> List[Hunk]:
        return parse_diff(self.git(["diff"] + DIFF_OPTS + [a, b]))

    def file_lines(self, rev: str, path: str) -> List[str]:
        key = (self.gdir, rev, path)
        if key in _FILE_CACHE:
            return _FILE_CACHE[key]
        lines = _split_lines(self.git(["show", "%s:%s" % (rev, path)], check=False))
        if SHA_RE.match(rev):  # 커밋 id로 읽은 내용은 바뀌지 않으므로 기억해 둔다
            _remember(key, lines)
        return lines

    def prefetch(self, rev: str, paths: List[str]) -> None:
        """여러 파일을 git 한 번으로 읽어 둔다. 파일마다 git을 띄우면 큰 저장소에서 느리다."""
        if not SHA_RE.match(rev):
            return
        need = [p for p in dict.fromkeys(paths)
                if (self.gdir, rev, p) not in _FILE_CACHE and "\n" not in p]
        if len(need) < 2:
            return
        data = "".join("%s:%s\n" % (rev, p) for p in need).encode("utf-8", "surrogateescape")
        try:
            proc = subprocess.run(["git", "cat-file", "--batch"], cwd=self.root, input=data,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError:
            return
        out, pos = proc.stdout, 0
        for p in need:
            nl = out.find(b"\n", pos)
            if nl < 0:
                return  # 예상과 다른 출력: 나머지는 file_lines가 하나씩 읽는다
            parts = out[pos:nl].split()
            pos = nl + 1
            body = b""
            if len(parts) == 3 and parts[2].isdigit():
                size = int(parts[2])
                if parts[1] == b"blob":
                    body = out[pos:pos + size]
                pos += size + 1
            elif not (parts and parts[-1] == b"missing"):
                return
            _remember((self.gdir, rev, p), _split_lines(body.decode("utf-8", "surrogateescape")))

    def has_file(self, rev: str, path: str) -> bool:
        return self.git(["cat-file", "-t", "%s:%s" % (rev, path)], check=False).strip() == "blob"
