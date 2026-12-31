"""실행 계획 — 규약_M2 §4.

Decision(무엇을 해야 하는가)을 Action(어떤 순서로 실행하는가)으로 바꾸고, 실행 **전에**
안전 게이트를 건다. differ와 마찬가지로 **순수 함수**다 — 네트워크·파일시스템에 닿지 않는다.

여기서 막아야 하는 사고는 두 가지다.

- **대량 오삭제**: 삭제 건수가 임계를 넘으면 아무것도 실행하지 않고 중단한다(C5).
  반쯤 지우고 멈추는 것이 가장 나쁜 결과라, 부분 실행을 허용하지 않는다.
- **순서 사고**: 폴더가 없는데 파일을 내려받거나, 이동 전 경로에 쓰거나, 이미 휴지통에
  들어간 폴더의 자식을 또 지우려 하는 것.
"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace

from ..config import Profile
from ..util.paths import path_key
from .differ import (
    PASSIVE_KINDS,
    KIND_CONFLICT,
    KIND_DOWNLOAD_NEW,
    KIND_DOWNLOAD_UPDATE,
    KIND_FORGET,
    KIND_LOCAL_MOVE,
    KIND_LOCAL_TRASH,
    KIND_MKDIR_LOCAL,
    KIND_MKDIR_REMOTE,
    KIND_PROTECT,
    KIND_REMOTE_MOVE,
    KIND_REMOTE_TRASH,
    KIND_REPORT,
    KIND_TOUCH_BASE,
    KIND_UNSYNCABLE,
    KIND_UPLOAD_NEW,
    KIND_UPLOAD_VERSION,
    Decision,
)

__all__ = ["Action", "Plan", "BulkDeleteAbort", "BULK_DELETE_FLAG_HINT", "plan", "ACTION_LABEL",
           "effective_delete_count"]

# 계획 표에 쓰는 한국어 라벨
ACTION_LABEL = {
    KIND_MKDIR_REMOTE: "원격폴더생성",
    KIND_MKDIR_LOCAL: "로컬폴더생성",
    KIND_UPLOAD_NEW: "신규업로드",
    KIND_UPLOAD_VERSION: "새버전업로드",
    KIND_DOWNLOAD_NEW: "신규받기",
    KIND_DOWNLOAD_UPDATE: "갱신받기",
    KIND_CONFLICT: "충돌보존",
    KIND_LOCAL_MOVE: "로컬이동",
    KIND_REMOTE_MOVE: "원격이동",
    KIND_LOCAL_TRASH: "로컬휴지통",
    KIND_REMOTE_TRASH: "원격휴지통",
    KIND_TOUCH_BASE: "기록갱신",
    KIND_FORGET: "기록정리",
}

# 비율 기반 대량삭제 임계를 적용하기 시작하는 최소 기준선 크기.
# 이보다 작으면 비율이 한두 건에 걸려 정상 삭제까지 막는다(경보 피로 → 게이트 무력화).
RATIO_MIN_BASE = 20

TRASH_KINDS = (KIND_LOCAL_TRASH, KIND_REMOTE_TRASH)
MOVE_KINDS = (KIND_LOCAL_MOVE, KIND_REMOTE_MOVE)
MKDIR_KINDS = (KIND_MKDIR_REMOTE, KIND_MKDIR_LOCAL)
# 이 PC 의 어떤 자리에 무엇을 놓는 동작
_LANDS_KINDS = (KIND_DOWNLOAD_NEW, KIND_DOWNLOAD_UPDATE, KIND_MKDIR_LOCAL, KIND_LOCAL_MOVE)

# 실행 순서 그룹. 낮을수록 먼저.
_ORDER = {
    KIND_MKDIR_REMOTE: 0,
    KIND_MKDIR_LOCAL: 0,
    KIND_LOCAL_MOVE: 1,
    KIND_REMOTE_MOVE: 1,
    KIND_CONFLICT: 2,
    KIND_DOWNLOAD_NEW: 2,
    KIND_DOWNLOAD_UPDATE: 2,
    KIND_UPLOAD_NEW: 2,
    KIND_UPLOAD_VERSION: 2,
    KIND_TOUCH_BASE: 3,
    KIND_FORGET: 3,
    KIND_LOCAL_TRASH: 4,
    KIND_REMOTE_TRASH: 4,
}


# 대량 삭제로 멈췄을 때 마지막에 붙는 안내(두 줄). 사람이 직접 `dsync sync` 를 친 경우의
# 문구다 — 무인 실행(자동 동기화 창)은 CLI 가 이 두 줄을 '창에서 y' 안내로 바꿔 찍는다
# (BulkDeleteAbort.text). 그 창에는 명령을 칠 사람이 없으므로 명령이 한 줄도 남으면 안 된다.
BULK_DELETE_FLAG_HINT = (
    "  의도한 삭제가 맞다면 --allow-bulk-delete 를 붙여 다시 실행하세요.\n"
    "  아니라면 원격/로컬 어느 쪽이 통째로 사라졌는지 먼저 확인하세요"
    "('dsync sync --full --dry-run').")


class BulkDeleteAbort(RuntimeError):
    """대량 삭제 임계 초과. 실행 **전에** 전체를 중단시킨다(C5).

    메시지 문자열뿐 아니라 판정 근거를 속성으로 들고 간다 — 무인 러너가 보고서(JSON)에
    옮겨, 화면 문구를 다시 해석하지 않게 하려고(문구가 바뀌어도 안 깨지게).
      why     : '삭제 대상 56건 ≥ 임계 50건' 같은 한 줄 판정
      count   : 실제로 사라질 항목 수(폴더는 하위 전체)
      actions : 삭제 동작 수
    """

    def __init__(self, message: str = "", *, why: str = "", count: int = 0,
                 actions: int = 0, body: str = "") -> None:
        super().__init__(message)
        self.why = why
        self.count = count
        self.actions = actions
        self._body = body          # 안내 줄 자리(_HINT_SLOT)를 남긴 본문 — text() 가 채운다

    def text(self, hint: str = BULK_DELETE_FLAG_HINT) -> str:
        """안내 줄만 바꾼 메시지. 본문이 없으면(직접 만든 예외) 원문 그대로."""
        if not self._body:
            return str(self)
        return self._body.replace(_HINT_SLOT, hint)


# 안내 줄 자리 표시. 경로에 들어갈 수 없는 NUL 로 감싼다 — 파일 이름이 우연히 같은
# 글자를 담아도 그 자리가 바뀌지 않게.
_HINT_SLOT = "\0HINT\0"


@dataclass(frozen=True)
class Action:
    kind: str
    rel_path: str
    key: str
    is_dir: bool = False
    decision: Decision | None = None
    new_rel_path: str = ""
    note: str = ""

    @property
    def size(self) -> int | None:
        return None if self.decision is None else self.decision.size


@dataclass
class Plan:
    actions: list[Action] = field(default_factory=list)
    reports: list[tuple[str, str]] = field(default_factory=list)
    protected: list[tuple[str, str]] = field(default_factory=list)
    unsyncable: list[tuple[str, str]] = field(default_factory=list)
    deferred: list[tuple[str, str]] = field(default_factory=list)
    late_dirs: set[str] = field(default_factory=set)    # 다음 실행으로 미룬 폴더 이동(옛 자리의 키)
    counts: dict[str, int] = field(default_factory=dict)
    delete_count: int = 0        # 실제로 사라질 항목 수(폴더는 하위 포함)
    delete_actions: int = 0      # 삭제 동작 수(폴더 1건 = Action 1건)
    bytes_up: int = 0
    bytes_down: int = 0

    @property
    def is_empty(self) -> bool:
        return not self.actions


def _depth(key: str) -> int:
    return key.count("/")


def _under(key: str, prefix_key: str) -> bool:
    """key가 prefix_key의 **하위**인가(자기 자신은 제외)."""
    return bool(prefix_key) and key.startswith(prefix_key + "/")


def effective_delete_count(deletes: Sequence[Decision | Action],
                           base_keys: Sequence[str]) -> int:
    """**실제로 사라질 항목 수.**

    폴더 삭제는 하위에 재귀 적용되므로 Action 1건이 수천 개를 지울 수 있다. 게이트가
    Action 수를 세면 가장 위험한 경우(트리 통째 삭제)에서 정확히 무력화된다 — 5,000개를
    지우는 계획이 '삭제 1건'으로 통과한다. 그래서 base 키로 서브트리 크기를 환산한다.
    """
    if not deletes:
        return 0
    total = 0
    for d in deletes:
        if not d.is_dir:
            total += 1
            continue
        prefix = d.key + "/"
        n = sum(1 for k in base_keys if k == d.key or k.startswith(prefix))
        total += max(1, n)
    return total


def plan(decisions: Sequence[Decision], *, base_count: int = 0, p: Profile | None = None,
         allow_bulk_delete: bool = False, trash_ok: bool = True,
         trash_reason: str = "", base_keys: Sequence[str] = (),
         must_ask: Callable[[Decision], bool] | None = None,
         unjudged: Sequence[str] = ()) -> Plan:
    """Decision을 실행 순서의 Action으로. 안전 게이트를 통과하지 못하면 예외를 올린다.

    must_ask 는 부르는 쪽이 사람의 답을 들을 때까지 떼어 둘 삭제인가를 답한다. 대량 삭제 게이트는
    그것을 세지 않는다 — 어차피 지우지 않을 것 때문에 폴더 전체가 멈추면, 묻는 동안 업로드와
    받기까지 끊긴다(2026-12-30 검토에서 재현).

    unjudged 는 함께 사라졌는데 두레이가 답하지 않아 판정하지 못한 것의 키다. 게이트는 이것까지 세되, 지울
    것이 하나라도 있을 때만 멈춘다.
    """
    prof = p or Profile()
    out = Plan()

    # 1) 보고 계열 분리
    live: list[Decision] = []
    for d in decisions:
        if d.kind == KIND_REPORT:
            out.reports.append((d.rel_path, d.reason))
        elif d.kind == KIND_PROTECT:
            out.protected.append((d.rel_path, d.reason))
        elif d.kind == KIND_UNSYNCABLE:
            out.unsyncable.append((d.rel_path, d.reason))
        else:
            live.append(d)

    # 2) send2trash를 쓸 수 없으면 로컬 삭제는 실행하지 않고 보고로 강등한다.
    #    삭제를 os.remove로 대체하지 않는 것이 이 프로젝트의 불변식이다(규약_M2 I5).
    if not trash_ok:
        keep: list[Decision] = []
        for d in live:
            if d.kind == KIND_LOCAL_TRASH:
                out.reports.append((
                    d.rel_path,
                    f"원격에서 삭제됨 — 휴지통을 쓸 수 없어 로컬은 그대로 둡니다({trash_reason or 'send2trash 없음'})"))
            else:
                keep.append(d)
        live = keep

    # 3) 폴더 삭제는 하위에 재귀 적용된다 — 자손을 또 지우려 하면 실패한다(C5).
    #    '보호'로 빠진 로컬 파일은 위에서 분리돼 live 에 없다. 따로 넘기지 않으면 화면에는 로컬을
    #    그대로 둔다고 적으면서 폴더째 휴지통에 보낸다.
    live = _collapse_trash_subtrees(live, out, held=[
        d.key for d in decisions
        if d.kind in (KIND_PROTECT, KIND_REPORT) and d.local is not None])

    # 4) 이동이 계획된 폴더의 하위는 이번 패스에서 다루지 않는다.
    #    이동 후 경로가 바뀌므로 같은 패스에서 자손을 처리하면 엉뚱한 자리에 쓴다.
    live = _defer_moved_subtrees(live, out)

    # 5) 대량 삭제 게이트 — 실행 전에 전부 막는다
    #    세는 값은 Action 수가 아니라 **실제로 사라질 항목 수**다(폴더는 하위 재귀).
    deletes = [d for d in live if d.kind in TRASH_KINDS]
    effective = effective_delete_count(deletes, tuple(base_keys))
    out.delete_count = effective
    out.delete_actions = len(deletes)
    if must_ask is not None:
        deletes = [d for d in deletes if not must_ask(d)]
        effective = effective_delete_count(deletes, tuple(base_keys))
    if deletes:
        dirs = tuple(d.key + "/" for d in deletes if d.is_dir)
        effective += sum(1 for k in unjudged if not (dirs and k.startswith(dirs)))
    if deletes and not allow_bulk_delete:
        limit_n = max(0, int(getattr(prof, "bulk_delete_abort_count", 50) or 0))
        ratio = float(getattr(prof, "bulk_delete_abort_ratio", 0.20) or 0.0)
        # 비율 임계는 기준선이 충분히 클 때만 의미가 있다. 파일 5개짜리 폴더에서는
        # 20%가 1건이라 **정상적인 파일 하나 삭제조차 매번 막힌다** — 그러면 사용자가
        # 습관적으로 --allow-bulk-delete 를 붙이게 되고 안전장치가 통째로 무력화된다.
        # 작은 기준선에서는 절대 건수(기본 50) 임계만 적용한다.
        limit_r = (int(base_count * ratio)
                   if (base_count >= RATIO_MIN_BASE and ratio > 0) else 0)
        why = ""
        if limit_n and effective >= limit_n:
            why = f"삭제 대상 {effective}건 ≥ 임계 {limit_n}건"
        elif limit_r and effective >= limit_r:
            why = f"삭제 대상 {effective}건 ≥ 기준선 {base_count}건의 {ratio:.0%}({limit_r}건)"
        if why:
            sample = "\n".join(
                f"    - {d.rel_path}" + ("  (폴더 — 하위 전체)" if d.is_dir else "")
                for d in deletes[:10])
            body = (
                f"대량 삭제로 판단해 **아무것도 실행하지 않고** 중단했습니다: {why}\n"
                f"{sample}\n"
                f"    ... 삭제 동작 {len(deletes)}건 / 실제로 사라질 항목 {effective}건\n"
                f"{_HINT_SLOT}"
            )
            raise BulkDeleteAbort(
                body.replace(_HINT_SLOT, BULK_DELETE_FLAG_HINT),
                why=why, count=effective, actions=len(deletes), body=body)

    # 6) 정렬 + 집계
    moves, live = _order_moves([d for d in live if d.kind == KIND_LOCAL_MOVE]), [
        d for d in live if d.kind != KIND_LOCAL_MOVE]
    landing = {path_key(d.new_rel_path) for d in moves if d.is_dir}
    leaving = {d.key for d in moves}

    def _rank(d: Decision) -> float:
        if d.clears and d.kind != KIND_LOCAL_MOVE:
            return 0.5                  # 옮겨 올 자리를 비우는 일은 이동보다 먼저
        if d.kind == KIND_MKDIR_LOCAL and (d.key in leaving or _in_any(d.key, landing)):
            # 폴더가 옮겨 올 자리 안에 먼저 만들면 그 자리가 찬다. 떠날 것이 아직 있는 자리에
            # 만들면 그것의 기록을 덮어, 떠날 것이 '모르는 것'이 되어 못 떠난다.
            return 1.5
        return _ORDER.get(d.kind, 9)

    ordered = sorted(live, key=lambda x: (_rank(x), _depth(x.key), x.key))
    at = next((i for i, d in enumerate(ordered) if _rank(d) >= _ORDER[KIND_LOCAL_MOVE]),
              len(ordered))
    for d in [*ordered[:at], *moves, *ordered[at:]]:
        act = Action(kind=d.kind, rel_path=d.rel_path, key=d.key, is_dir=d.is_dir,
                     decision=d, new_rel_path=d.new_rel_path, note=d.reason)
        out.actions.append(act)
        out.counts[d.kind] = out.counts.get(d.kind, 0) + 1
        size = d.size or 0
        if d.kind in (KIND_UPLOAD_NEW, KIND_UPLOAD_VERSION):
            out.bytes_up += size
        elif d.kind in (KIND_DOWNLOAD_NEW, KIND_DOWNLOAD_UPDATE):
            out.bytes_down += size
        elif d.kind == KIND_CONFLICT and d.remote is not None:
            out.bytes_down += size
    return out


def _collapse_trash_subtrees(decisions: list[Decision], out: Plan, *,
                             held: Sequence[str] = ()) -> list[Decision]:
    """이미 삭제 대상인 폴더의 자손 삭제를 제거한다.

    실측: 폴더를 휴지통으로 보내면 하위에 재귀 적용된다. 자식마다 다시 move를 부르면
    '이미 휴지통' 오류(HTTP 200 + resultCode=-15700100)가 무더기로 난다.

    다만 폴더 아래에 **삭제가 아닌 작업**이 하나라도 남아 있으면 그 폴더는 통째로
    지우지 않는다. 대표적인 것이 결정표 10의 '보존 승리'(로컬에서 수정된 파일을 다시
    올림)다 — 형제 폴더가 삭제된다는 이유로 그 파일까지 휴지통에 들어가면 보존 승리가
    무효가 된다. 그런 폴더의 삭제는 보고로 강등하고 다음 실행으로 미룬다.

    held 는 '보호'나 '보고'(동기화 범위 밖으로 옮겨진 것 등)로 판정된 로컬 파일의 키다. 실행할 작업은 아니지만 **그대로 두기로 한 것**이라
    마찬가지로 폴더째 지우지 않는다. 다른 PC 가 고쳐서 밖으로 옮긴 뒤 폴더를 지웠고 이 PC 도
    그 파일을 고쳤으면, 올린 적 없는 수정본이 폴더와 함께 휴지통에 갔다(2026-12-30 무작위
    검사에서 재현, 0.3.7 에도 있었다).
    """
    dirs = [d for d in decisions if d.kind in TRASH_KINDS and d.is_dir]
    if not dirs:
        return decisions

    blocked: set[str] = set()
    for d in dirs:
        if d.kind == KIND_LOCAL_TRASH and any(_under(k, d.key) for k in held):
            blocked.add(d.key)
            continue
        for other in decisions:
            if other.kind in TRASH_KINDS or other.kind in PASSIVE_KINDS:
                continue
            # 이 폴더 **안으로** 옮겨 오는 것도 센다. 이 PC 에서 지운 폴더에 동료가 다른 폴더를
            # 옮겨 넣었으면, 원격 삭제가 아무도 지우지 않은 그 폴더까지 데려간다.
            if _under(other.key, d.key) or (
                    other.new_rel_path and _under(path_key(other.new_rel_path), d.key)):
                blocked.add(d.key)
                break

    keep: list[Decision] = []
    dir_keys = {(d.kind, d.key) for d in dirs if d.key not in blocked}
    for d in decisions:
        if d.kind in TRASH_KINDS and d.is_dir and d.key in blocked:
            out.reports.append((
                d.rel_path,
                "이 폴더 아래에 아직 처리할 작업이 남아 있어 폴더 삭제를 미룹니다"
                " — 다음 실행에서 다시 판단합니다"))
            out.deferred.append((d.rel_path, "하위 작업 완료 후 다음 실행에서 삭제 판단"))
            continue
        if d.kind in TRASH_KINDS and any(
                kind == d.kind and _under(d.key, dkey) for kind, dkey in dir_keys):
            continue        # 상위 폴더 삭제에 포함된다 — 조용히 빼도 결과가 같다
        keep.append(d)
    return keep


def _in_any(key: str, tops: set[str]) -> bool:
    """key 가 tops 중 하나의 하위인가(자기 자신은 제외)."""
    parts = key.split("/")
    return bool(tops) and any("/".join(parts[:i]) in tops for i in range(1, len(parts)))


def _parked_name(rel: str, file_id: str) -> str:
    """서로 이름을 바꾸는 이동에서 한쪽이 잠깐 머무는 이름. 같은 폴더 안이라야 한 번의
    개명으로 끝난다. 이 이름으로 멈춰도 레코드가 함께 옮겨져 있어 다음 실행이 이어서 옮긴다."""
    head, _, name = rel.rpartition("/")
    stem, dot, ext = name.rpartition(".")
    if not (dot and stem) or len(ext) > 20:     # 그렇게 긴 것은 확장자가 아니다
        stem, dot, ext = name, "", ""
    tag = f" (옮기는 중 {(file_id or 'x')[-6:]})"
    if stem.endswith(tag):      # 지난 실행이 비켜 둔 채로 막혔다. 또 붙이면 실행마다 길어진다
        return rel
    # 이름은 255자까지다. 긴 이름에 그대로 붙이면 개명이 실행마다 실패한다.
    new = stem[:max(1, 255 - len(tag + dot + ext))].rstrip() + tag + dot + ext
    return f"{head}/{new}" if head else new


def _prefixes(key: str) -> list[str]:
    """key 의 상위들과 자기 자신. 위에서부터."""
    parts = key.split("/")
    return ["/".join(parts[:i]) for i in range(1, len(parts) + 1)]


def _order_moves(moves: list[Decision]) -> list[Decision]:
    """로컬 이동의 실행 순서 — **떠날 것이 먼저 떠난 뒤에** 그 자리로 옮긴다.

    웹에서 B 를 C 로, A 를 B 로 바꾸면 이 PC 에서도 그 순서여야 한다. 이름순으로 하면 A 가
    아직 있는 B 에 막히고, 다음 실행에서야(또는 서로 맞바꾼 것이면 영영) 풀린다.
    서로 맞바꾼 것처럼 고리가 되면 하나를 임시 이름으로 비켜 두었다가 마지막에 옮긴다.
    자기 안으로 들어가는 이동(F → F/G: F 를 새로 만들고 옛 F 를 그 안에 넣었다)도 고리다.

    하나씩 옮긴 셈 치며 **지금 누가 어디 있는지**를 따라간다. 폴더를 옮기거나 비켜 두면 안의 것도 함께
    간다 — 처음 자리만 보고 정하면 그 사이 그리로 온 **다른 것**을 옮기거나, 거기에 막힌다.
    """
    todo = {d.key: d for d in sorted(moves, key=lambda x: (_depth(x.key), x.key))}
    dst = {path_key(d.new_rel_path): d.key for d in moves}
    at = {d.key: d.rel_path for d in moves}     # 옮길 것 → 지금 자리
    here = {d.key: d for d in moves}            # 지금 자리의 키 → 아직 가지 못한 것
    parked: set[str] = set()                    # 임시 이름에 비켜 둔 것
    out: list[Decision] = []

    def _go(d: Decision, new_rel: str, **how: object) -> None:
        old, rels = at[d.key], {}
        now = path_key(old)
        if d.is_dir:
            rels = {k: new_rel + at[k][len(old):] for k in todo if _under(path_key(at[k]), now)}
        if "parks" in how:
            rels[d.key] = new_rel
        else:
            del todo[d.key]
        for k in {d.key, *rels}:
            here.pop(path_key(at[k]), None)
        at.update(rels)
        here.update({path_key(rel): todo[k] for k, rel in rels.items()})
        if old == new_rel:
            return
        if old != d.rel_path:
            d = replace(d, rel_path=old, key=now,
                        local=replace(d.local, rel_path=old, rel_path_key=now, disk_path=""),
                        reason=d.reason + (" (임시 이름에서)" if d.key in parked else ""))
        out.append(replace(d, new_rel_path=new_rel, **how))

    def _park(d: Decision) -> None:
        rel = _parked_name(at[d.key], d.base.file_id or "")
        _go(d, rel, parks=True, merge=False, reason=f"이름이 서로 바뀜 — 잠시 비켜 둠: {rel}")
        parked.add(d.key)

    def _waits(d: Decision) -> tuple[Decision, bool] | None:
        """d 보다 먼저 끝나야 하는 것 하나. 둘째 값은 비켜 두기만 해도 되는가이다."""
        target, now = path_key(d.new_rel_path), path_key(at[d.key])
        if target == now:                       # 떠날 폴더 안에서 제자리에 남을 것(differ)
            up = next((here[p] for p in _prefixes(now)[:-1] if p in here), None)
            return (up, True) if up is not None else None
        for p in _prefixes(target):
            if p in here and p != now or p == now != target:
                return here[p], True            # 그 이름을 쓰던 것이 떠나고
            # 폴더가 먼저 자리를 잡아야 그 안으로 옮긴다 — 먼저 들어가면 없는 폴더를 만들어, 올 폴더가
            # 막힌다(2026-12-30 재현). 다만 합칠 폴더에서 먼저 나가야 하는 것은 기다리지 않는다.
            up = todo.get(dst.get(p, "")) if p != target else None
            if up is not None and up is not d and not (d.clears and _under(d.key, up.key)):
                return up, False
        rest = [x for x in todo.values() if x.key not in parked] if d.is_dir or d.merge else []
        for x in rest:
            there = path_key(at[x.key])
            if d.is_dir and x.clears and _under(there, now):        # 이 폴더에서 먼저 나갈 것
                return x, True
            # 합칠 자리에서 나갈 것 — 남으면 다른 폴더와 섞인다. 자기도 거기서 나가는 것이면 안의 것을
            # 바로 꺼내면 된다. 꺼낼 것의 이름이 자기와 같을 때만 비켜 둔다 — 겹쳐서 못 합치는 동안
            # 사람의 폴더가 임시 이름으로 남는다.
            if (d.merge and _under(there, target) and not _under(there, now)
                    and (x is not d or d.nested)):
                return x, True
        return None

    def _ring(d: Decision) -> list[tuple[Decision, bool]]:
        """d 에서 기다리는 것을 따라가다 만나는 고리. 고리가 아니면 빈 목록."""
        seen: dict[str, tuple[Decision, bool]] = {}
        while d.key not in seen:
            w = _waits(d)
            if w is None:
                return []
            seen[d.key] = w
            d = w[0]
        steps = list(seen.items())
        return [w for _, w in steps[[k for k, _ in steps].index(d.key):]]

    for start in list(todo):
        trail = [start]                         # 뒤의 것이 끝나기를 기다리는 것들
        while trail:
            d = todo.get(trail[-1])
            w = _waits(d) if d is not None else None
            if d is None:
                trail.pop()
            elif w is None:
                _go(d, d.new_rel_path)
            elif w[0].key not in trail:
                trail.append(w[0].key)
            elif ring := _ring(w[0]):
                aside = next((x for x, parkable in reversed(ring) if parkable), None)
                if aside is not None:
                    _park(aside)
                else:
                    _go(d, d.new_rel_path)      # 원격에서는 있을 수 없는 모양이다 — 멈추지만 않게
            else:
                del trail[trail.index(w[0].key) + 1:]
    return out


def _carried(key: str, go: dict[str, str]) -> str:
    """key 를 따로 옮기지 않으면 담고 있는 폴더를 따라 가게 될 자리. go: 이번에 옮길 폴더 → 갈 자리."""
    up = next((p for p in reversed(_prefixes(key)[:-1]) if p in go), None)
    return go[up] + key[len(up):] if up is not None else key


def _going_now(decisions: list[Decision], moved_dirs: set[str]) -> dict[str, str]:
    """이번에 옮길 폴더 → 갈 자리. 옮길 폴더 안에 있어도 **미룰 수 없는** 것까지 넣는다.

    안의 것은 미루는 것이 보통이다 — 바깥 폴더와 함께 간 뒤에 제자리로 옮기면 된다. 그런데 미룬 것이
    다른 것을 막으면 그것도 못 가고, 서로 막으면 아무 말 없이 **영영** 옮기지 않는다. 폴더 안의 폴더를
    꺼내고 바깥 폴더를 그 안에 넣은 것(X/U → U, X → U/X)이 그랬다(2026-12-30 전수 검사에서 재현).
    """
    moves = [d for d in decisions if d.kind == KIND_LOCAL_MOVE and d.is_dir]
    go = {d.key: path_key(d.new_rel_path) for d in moves
          if d.clears or not _in_any(d.key, moved_dirs)}
    inner = [d for d in moves if d.key not in go]
    taken = set(go.values())
    above = {p for to in taken for p in _prefixes(to)[:-1]}
    while True:
        for d in inner:
            to, carried = path_key(d.new_rel_path), _carried(d.key, go)
            if d.key in go or carried == to:
                continue
            # 갈 자리의 안으로 다른 것이 들어가거나, 따라가면 앉게 될 자리가 다른 것의 자리다.
            if to in above or carried in above or carried in taken:
                go[d.key] = to
                taken.add(to)
                above.update(_prefixes(to)[:-1])
                break
        else:
            return go


def _defer_moved_subtrees(decisions: list[Decision], out: Plan) -> list[Decision]:
    """폴더 이동이 있으면 그 하위 작업은 다음 실행으로 미룬다."""
    moved_dirs = [d.key for d in decisions if d.kind in MOVE_KINDS and d.is_dir]
    if not moved_dirs:
        return decisions
    go = _going_now(decisions, set(moved_dirs))
    keep: list[Decision] = []
    waiting: set[str] = set()           # 미룬 이동이 갈 자리
    for d in decisions:
        if any(_under(d.key, mk) for mk in moved_dirs) and not d.clears and not (
                d.key in go and d.kind == KIND_LOCAL_MOVE):
            if d.kind == KIND_LOCAL_MOVE and d.new_rel_path:
                # 담고 있는 폴더를 따라 제자리로 갈 뿐이면 기다릴 것이 없다. 그것까지 기다리면
                # 그 안으로 들어갈 폴더가 자리를 비켜 주지 못해 서로 막는다.
                if _carried(d.key, go) != path_key(d.new_rel_path):
                    waiting.add(path_key(d.new_rel_path))
                if d.is_dir:
                    out.late_dirs.add(d.key)
            # 이동 계열도 함께 미룬다. 폴더가 통째로 옮겨지면 자손은 이미 새 자리에 있어
            # 개별 이동은 원본을 찾지 못하고 전부 실패한다(허위 경고 + 유령 레코드).
            # 단, 폴더를 옮기기 **전에** 치워야 하는 것(clears)은 옛 자리에서 먼저 한다 — 미루면
            # 폴더는 그것과 겹쳐서 못 옮기고, 그것은 폴더를 기다린다.
            out.deferred.append((d.rel_path, "상위 폴더 이동에 포함됨 — 다음 실행에서 재판단"))
            continue
        keep.append(d)
    while waiting:
        # 미룬 이동이 갈 자리에 새 내용만 먼저 받으면, 옛 자리의 파일은 '이미 옮긴 것'이 되어
        # 전체 순회 전까지 남는다. 폴더가 갈 자리의 **안**도 같다 — 기록에 없는 폴더가 생겨, 그
        # 사이 웹에서 지우면 이 PC 가 되살린다(2026-12-30 무작위 검사에서 재현). 함께 미룬다 —
        # 다음 실행이 옮기고 받는다(_left_behind).
        late = [d for d in keep if d.kind in _LANDS_KINDS and not d.clears
                and ((to := path_key(d.new_rel_path) or d.key) in waiting or _in_any(to, waiting))]
        if not late:
            break
        out.deferred += [(d.rel_path, "상위 폴더 이동에 포함됨 — 다음 실행에서 재판단") for d in late]
        gone = {id(d) for d in late}
        keep = [d for d in keep if id(d) not in gone]
        waiting |= {path_key(d.new_rel_path) for d in late if d.new_rel_path}
        out.late_dirs |= {d.key for d in late if d.kind == KIND_LOCAL_MOVE and d.is_dir}
    return keep
