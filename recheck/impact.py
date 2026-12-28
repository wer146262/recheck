"""영향 경고: 승인한 코드는 그대로인데 그와 관련된 코드가 승인 이후에 바뀐 경우를 찾는다.

두 가지를 본다.
- dep:    승인한 코드가 쓰는 이름의 정의가 바뀜 (의존 대상 변경)
- caller: 승인한 코드가 정의·수정한 이름을 쓰는 곳이 바뀜 (호출부 변경)

언어별 파서 없이 정규식과 들여쓰기로 추정하므로 틀릴 수 있다. 그래서 승인을 무효로 만들지 않고
경고만 한다. 실제 저장소에 돌려 보면 이름만 맞추는 방식은 경고가 너무 많아서, 다음으로 좁힌다.
- 문자열과 주석 안의 단어는 사용으로 보지 않는다.
- 함수 안의 지역 변수는 정의로 보지 않는다.
- 다른 파일과의 연결은 쓰는 쪽이 정의 파일의 모듈 이름을 언급할 때만 인정한다.
- 쓰는 쪽 파일에 같은 이름의 선언이 따로 있으면 그쪽을 가리킨다고 본다.
- JavaScript/TypeScript에서는 내보내지(export) 않은 이름을 다른 파일과 연결하지 않는다.
- 테스트 파일은 경고의 원인으로도, 대상으로도 삼지 않는다.
"""
from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Set, Tuple

from .gitio import Hunk, Interval, Repo, by_file, touches
from .i18n import _
from .ledger import Round

IDENT_RE = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]*")
N = r"(?P<n>[A-Za-z_$][\w$]*)"
MODS = r"(?:(?:public|private|protected|internal|static|final|abstract|override|open|export|default|declare|async|inline|virtual)\s+)*"

GENERIC_DEFS = [re.compile(p) for p in (
    r"^\s*(?:async\s+)?def\s+" + N,                                          # Python, Ruby
    r"^\s*" + MODS + r"(?:data\s+|sealed\s+)?class\s+" + N,
    r"^\s*" + MODS + r"function\s*\*?\s*" + N,                               # JS, PHP
    r"^" + MODS + r"(?:const|let|var|val)\s+" + N + r"\s*(?::[^=]+)?=(?!=)",  # 최상위만: 지역 변수는 정의가 아니다
    r"^\s*func\s+(?:\([^)]*\)\s*)?" + N,                                     # Go, Swift
    r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:const\s+)?(?:async\s+)?(?:unsafe\s+)?fn\s+" + N,  # Rust
    r"^\s*" + MODS + r"fun\s+(?:<[^>]+>\s*)?(?:[\w.]+\.)?" + N,              # Kotlin
    r"^\s*" + MODS + r"(?:pub(?:\([^)]*\))?\s+)?(?:interface|type|enum|struct|trait|object)\s+" + N,
    r"^(?P<n>[A-Z][A-Z0-9_]{2,})\s*(?::[^=]+)?=(?!=)",                       # 모듈 수준 상수
)]
JS_METHOD = re.compile(
    r"^\s*(?:(?:public|private|protected|static|async|get|set|readonly|override)\s+)*" + N
    + r"\s*(?:<[^>]*>)?\s*\([^;{}]*\)\s*(?::\s*[^{;]+)?\{\s*$")
C_LIKE = re.compile(
    r"^\s*(?P<pre>(?:[\w<>\[\],.*&:~?]+\s+)+)[*&]?" + N
    + r"\s*\([^;{}]*\)\s*(?:const\s*)?(?:throws\s+[\w.,\s]+)?\{?\s*$")
JS_EXT = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs"}
C_EXT = {".java", ".cs", ".c", ".h", ".cc", ".cpp", ".hpp", ".m", ".mm", ".dart", ".scala", ".kt", ".swift", ".php"}
HASH_EXT = {".py", ".rb", ".sh", ".bash", ".zsh", ".yml", ".yaml", ".toml", ".pl", ".r", ".ex", ".exs"}
# 가져오기 없이 같은 폴더의 이름을 쓸 수 있는 언어.
IMPLICIT_EXT = {".go", ".swift", ".kt", ".rb", ".php", ".cs"}

CONTROL = set("""if else for while switch catch return new throw await yield case do try function typeof
delete sizeof in of not and or elif with assert raise import from using namespace goto defer go select
when match where""".split())

# 너무 흔해서 연결 근거가 되지 못하는 이름.
STOP = CONTROL | set("""self this cls super None True False null undefined true false nil void int str
string bool float double char long short byte list dict set tuple map array object any number len print
range type isinstance def class const let var val public private protected static final async lambda
pass break continue except finally extends implements interface struct enum trait impl package fmt
init main test data value values name key keys item items result results args kwargs error err errors
res req ctx obj tmp temp idx index count size path file line text msg message config options opts
get put post run start stop open close read write add remove update create make build new_ old_""".split())

GENERIC_MODULES = {"index", "__init__", "mod", "main", "lib", "utils", "util", "helpers"}
SMALL_DEF = 60  # 이보다 큰 정의는, 그 안의 한 줄을 고쳤다고 해서 '그 정의를 고쳤다'고 보지 않는다
STRING_RE = re.compile(r'"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'|`(?:\\.|[^`\\\n])*`')
QUALIFIER_RE = re.compile(r"(?:([A-Za-z_$][\w$]*)|[\])])\s*(?:\?\.|\.|->|::)\s*$")
TEST_PATH_RE = re.compile(
    r"(^|/)(tests?|__tests__|specs?|e2e)/|\.(test|spec)\.[^/]+$|(^|/)test_[^/]+$|_test\.[^/]+$")


@dataclass
class Def:
    name: str
    start: int  # 1부터, 정의가 시작하는 줄
    end: int    # 정의 본문의 마지막 줄
    indent: int = 0  # 0보다 크면 다른 정의 안에 든 것(메서드, 중첩 함수)

    def iv(self) -> Interval:
        return (self.start, self.end + 1)

    @property
    def member(self) -> bool:
        return self.indent > 0


@dataclass
class Use:
    name: str
    dotted: bool               # `x.name`, `x->name`, `x::name`처럼 무언가에 붙어 쓰였는가
    qualifier: Optional[str]   # 붙어 쓰였다면 바로 앞의 이름
    offset: int                # 넘겨받은 줄 목록에서 몇 번째 줄인가 (0부터)


@dataclass
class Warning:
    hunk: Hunk
    hunk_id: str
    kind: str  # dep | caller
    symbol: str
    cause_file: str
    cause_line: int
    key: str  # 확인(ack) 키. 원인이 된 변경이 다시 바뀌면 키도 달라진다.

    def where(self) -> str:
        return "%s:%d" % (self.cause_file, self.cause_line)

    def text(self) -> str:
        if self.kind == "dep":
            return _("의존 대상 변경: `%s`의 정의(%s)가 승인 이후 바뀜") % (self.symbol, self.where())
        return _("호출부 변경: `%s`을(를) 쓰는 %s이(가) 승인 이후 바뀜") % (self.symbol, self.where())


@dataclass
class Group:
    """원인이 같은 경고 묶음. 한 가지 변경이 승인한 영역 여러 곳에 걸릴 때 한 줄로 보여 준다."""
    members: List[Warning]

    @property
    def first(self) -> Warning:
        return self.members[0]

    def text(self) -> str:
        return self.first.text()


def group_warnings(warnings: List[Warning]) -> List[Group]:
    groups: Dict[Tuple[str, str, str, int], Group] = {}
    for w in warnings:
        groups.setdefault((w.kind, w.symbol, w.cause_file, w.cause_line), Group(members=[])).members.append(w)
    return list(groups.values())


def _indent(line: str) -> int:
    expanded = line.expandtabs(4)
    return len(expanded) - len(expanded.lstrip(" "))


def is_test_path(path: str) -> bool:
    return bool(TEST_PATH_RE.search(path))


def module_name(path: str) -> str:
    """가져올 때 쓰는 이름: 파일 이름의 첫 마디. `index` 같은 이름이면 폴더 이름."""
    name = os.path.basename(path).split(".")[0]
    if name in GENERIC_MODULES or not name:
        name = os.path.basename(os.path.dirname(path)) or name
    return name


def code_only(path: str, line: str) -> str:
    """문자열과 주석을 지운 줄. 그 안의 단어를 코드의 이름으로 착각하지 않기 위해서다."""
    text = line.strip()
    if text.startswith(("*", "/*", "//", "<!--")):
        return ""
    ext = os.path.splitext(path)[1].lower()
    if ext in HASH_EXT and text.startswith("#"):
        return ""
    out = STRING_RE.sub('""', line)
    cut = out.find("//")
    if cut >= 0:
        out = out[:cut]
    if ext in HASH_EXT:
        cut = out.find("#")
        if cut >= 0:
            out = out[:cut]
    return re.sub(r"/\*.*?\*/", " ", out)


def def_name(path: str, line: str) -> Optional[str]:
    """한 줄이 무언가를 정의하는 줄이면 그 이름."""
    for pat in GENERIC_DEFS:
        m = pat.match(line)
        if m and m.group("n") not in CONTROL:
            return m.group("n")
    ext = os.path.splitext(path)[1].lower()
    if ext in JS_EXT:
        m = JS_METHOD.match(line)
        if m and m.group("n") not in CONTROL:
            return m.group("n")
    if ext in C_EXT:
        m = C_LIKE.match(line)
        if m and m.group("n") not in CONTROL and not (set(IDENT_RE.findall(m.group("pre"))) & CONTROL):
            return m.group("n")
    return None


def find_defs(path: str, lines: List[str]) -> List[Def]:
    """정의와 그 범위를 찾는다. 범위는 들여쓰기로 추정한다: 정의 줄보다 깊이 들여쓴 줄이 이어지는 동안."""
    defs: List[Def] = []
    for i, line in enumerate(lines):
        name = def_name(path, line)
        if not name:
            continue
        base = _indent(line)
        last = i
        for j in range(i + 1, len(lines)):
            text = lines[j].strip()
            if not text:
                continue
            ind = _indent(lines[j])
            if ind > base:
                last = j
            elif ind == base and text[0] in ")]}":
                last = j  # 여러 줄 시그니처의 닫는 괄호, 또는 블록을 닫는 중괄호
                if text[0] == "}":
                    break
            else:
                break
        defs.append(Def(name=name, start=i + 1, end=last + 1, indent=base))
    return defs


def defs_touched(defs: List[Def], iv: Interval) -> List[Def]:
    """구간이 속한 가장 안쪽 정의와, 구간 안에서 시작하는 정의들."""
    lo = iv[0]
    hi = max(iv[1] - 1, lo)
    out: List[Def] = []
    containing = [d for d in defs if d.start <= lo <= d.end]
    if containing:
        out.append(min(containing, key=lambda d: d.end - d.start))
    for d in defs:
        if lo <= d.start <= hi and d not in out:
            out.append(d)
    return out


def defs_owned(defs: List[Def], iv: Interval) -> List[Def]:
    """이 구간의 변경이 '고쳤다'고 볼 만한 정의: 구간 안에서 시작하는 정의와, 크지 않은 가장 안쪽 정의."""
    lo = iv[0]
    hi = max(iv[1] - 1, lo)
    out = [d for d in defs if lo <= d.start <= hi]
    containing = [d for d in defs if d.start <= lo <= d.end]
    if containing:
        inner = min(containing, key=lambda d: d.end - d.start)
        if inner.end - inner.start + 1 <= SMALL_DEF and inner not in out:
            out.append(inner)
    return out


def find_uses(path: str, lines: List[str]) -> Dict[str, List[Use]]:
    """줄들에서 쓰인 이름. 문자열·주석 안의 단어와 너무 흔한 이름은 뺀다."""
    found: Dict[str, List[Use]] = {}
    for offset, line in enumerate(lines):
        code = code_only(path, line)
        for m in IDENT_RE.finditer(code):
            name = m.group(0)
            if len(name) < 3 or name in STOP:
                continue
            q = QUALIFIER_RE.search(code[:m.start()])
            found.setdefault(name, []).append(
                Use(name=name, dotted=q is not None, qualifier=q.group(1) if q else None, offset=offset))
    return found


def idents(lines: List[str]) -> Set[str]:
    return set(find_uses("", lines))


class Analyzer:
    def __init__(self, repo: Repo, rev: str) -> None:
        self.repo = repo
        self.rev = rev
        self._lines: Dict[str, List[str]] = {}
        self._defs: Dict[str, List[Def]] = {}
        self._mentions: Dict[Tuple[str, str], bool] = {}
        self._declares: Dict[Tuple[str, str], bool] = {}
        self._exported: Dict[Tuple[str, str], bool] = {}

    def lines(self, path: str) -> List[str]:
        if path not in self._lines:
            self._lines[path] = self.repo.file_lines(self.rev, path)
        return self._lines[path]

    def defs(self, path: str) -> List[Def]:
        if path not in self._defs:
            self._defs[path] = find_defs(path, self.lines(path))
        return self._defs[path]

    def mentions(self, user_file: str, def_file: str) -> bool:
        """쓰는 파일이 정의 파일을 가져오거나 이름으로 언급하는가."""
        key = (user_file, def_file)
        if key not in self._mentions:
            ext = os.path.splitext(def_file)[1].lower()
            same_dir = os.path.dirname(user_file) == os.path.dirname(def_file)
            if same_dir and ext in IMPLICIT_EXT and os.path.splitext(user_file)[1].lower() == ext:
                self._mentions[key] = True
            else:
                pat = r"(?<![\w$])%s(?![\w$])" % re.escape(module_name(def_file))
                self._mentions[key] = bool(re.search(pat, "\n".join(self.lines(user_file))))
        return self._mentions[key]

    def declares(self, path: str, name: str) -> bool:
        """이 파일이 그 이름을 스스로 선언하는가 (지역 변수, 중첩 함수 포함)."""
        key = (path, name)
        if key not in self._declares:
            pat = r"(?:const|let|var|val|function\*?|def|class|fn|func|interface|type|enum|struct)\s+%s(?![\w$])" % re.escape(name)
            self._declares[key] = bool(re.search(pat, "\n".join(self.lines(path))))
        return self._declares[key]

    def exported(self, path: str, name: str, def_line: str) -> bool:
        """다른 파일에서 쓸 수 있게 내보낸 이름인가. JavaScript/TypeScript만 따진다."""
        if os.path.splitext(path)[1].lower() not in JS_EXT:
            return True
        if re.match(r"\s*export\b", def_line):
            return True
        key = (path, name)
        if key not in self._exported:
            n = re.escape(name)
            pat = (r"export\s*(?:type\s*)?\{[^}]*(?<![\w$])%s(?![\w$])[^}]*\}|export\s+default\s+%s(?![\w$])"
                   r"|module\.exports|exports\.%s(?![\w$])" % (n, n, n))
            self._exported[key] = bool(re.search(pat, "\n".join(self.lines(path))))
        return self._exported[key]

    def linked(self, use: Use, user_file: str, def_file: str, member: bool, def_line: str = "") -> bool:
        """user_file의 이 사용이 def_file의 그 정의를 가리킨다고 볼 만한가."""
        if user_file == def_file:
            return True
        if not self.mentions(user_file, def_file):
            return False
        if use.dotted:
            if member:
                return True
            return (bool(use.qualifier) and use.qualifier.lower() == module_name(def_file).lower()
                    and self.exported(def_file, use.name, def_line))
        if member:
            return False  # 다른 파일의 메서드나 중첩 함수를 맨이름으로 부를 수는 없다
        if self.declares(user_file, use.name):
            return False  # 쓰는 파일에 같은 이름이 따로 있다
        return self.exported(def_file, use.name, def_line)


def _ack_key(h: Hunk, kind: str, symbol: str, cause: Hunk) -> str:
    raw = "\0".join([h.key, kind, symbol, cause.file, "\n".join(cause.removed), "\n".join(cause.added)])
    return hashlib.sha1(raw.encode("utf-8", "surrogateescape")).hexdigest()


def analyze(repo: Repo, rounds: List[Round], approvals: Dict[str, int],
            approved: List[Tuple[str, Hunk]], acked: Set[str], per_hunk: int = 4) -> List[Warning]:
    """승인된 채 그대로인 영역마다, 승인한 회차 이후의 변경 가운데 관련 있는 것을 찾는다."""
    if len(rounds) < 2 or not approved:
        return []
    cur = rounds[-1]
    az = Analyzer(repo, cur.commit)
    groups: Dict[int, List[Tuple[str, Hunk]]] = {}
    for hid, h in approved:
        r = approvals.get(h.key, cur.n)
        if 1 <= r < cur.n and h.kind == "text" and not is_test_path(h.file):
            groups.setdefault(r, []).append((hid, h))
    if not groups:
        return []
    inters = {r: [ih for ih in repo.diff(rounds[r - 1].commit, cur.commit) if ih.kind == "text"]
              for r in groups}
    repo.prefetch(cur.commit, [h.file for hs in groups.values() for _hid, h in hs]
                  + [ih.file for hs in inters.values() for ih in hs if not ih.deleted_file])

    warnings: List[Warning] = []
    for r, hs in sorted(groups.items()):
        inter = inters[r]
        if not inter:
            continue
        # 승인 이후 바뀐 정의: 이름 -> [(파일, 정의 줄 번호, 메서드인가, 정의 줄, 원인이 된 변경)]
        changed: Dict[str, List[Tuple[str, int, bool, str, Hunk]]] = {}
        for ih in inter:
            now = az.defs(ih.file) if not ih.deleted_file else []
            for d in defs_touched(now, ih.new_iv()):
                changed.setdefault(d.name, []).append(
                    (ih.file, d.start, d.member, az.lines(ih.file)[d.start - 1], ih))
            still = {d.name for d in now}
            for line in ih.removed:  # 정의가 사라졌거나 이름이 바뀐 경우
                name = def_name(ih.file, line)
                if name and name not in still:
                    changed.setdefault(name, []).append(
                        (ih.file, max(1, ih.new_start), _indent(line) > 0, line, ih))
        callers = [(ih, find_uses(ih.file, ih.added)) for ih in inter
                   if ih.added and not is_test_path(ih.file)]

        for hid, h in hs:
            found: List[Warning] = []
            file_defs = az.defs(h.file)
            lo = h.new_iv()[0]
            enclosing = {d.name for d in file_defs if d.start <= lo <= d.end}
            enclosing |= {d.name for d in defs_touched(file_defs, h.new_iv())}
            uses = find_uses(h.file, h.added)

            for name in sorted(set(uses) & set(changed)):
                if name in enclosing:
                    continue
                hit = None
                for cfile, cline, member, dline, ih in changed[name]:
                    if cfile == h.file and touches(ih.new_iv(), h.new_iv()):
                        continue
                    if any(az.linked(u, h.file, cfile, member, dline) for u in uses[name]):
                        hit = Warning(h, hid, "dep", name, cfile, cline, _ack_key(h, "dep", name, ih))
                        break
                if hit:
                    found.append(hit)

            for d in sorted(defs_owned(file_defs, h.new_iv()), key=lambda d: d.name):
                if len(d.name) < 3 or d.name in STOP:
                    continue
                hit = None
                for ih, names in callers:
                    if d.name not in names:
                        continue
                    if ih.file == h.file and touches(ih.new_iv(), d.iv()):
                        continue  # 같은 정의 안의 변경은 호출부가 아니다
                    for u in names[d.name]:
                        if def_name(ih.file, ih.added[u.offset]) == d.name:
                            continue  # 같은 이름의 다른 정의이지 사용이 아니다
                        if az.linked(u, ih.file, h.file, d.member, az.lines(h.file)[d.start - 1]):
                            hit = Warning(h, hid, "caller", d.name, ih.file, ih.new_start + u.offset,
                                          _ack_key(h, "caller", d.name, ih))
                            break
                    if hit:
                        break
                if hit:
                    found.append(hit)

            warnings.extend([w for w in found if w.key not in acked][:per_hunk])
    return warnings
