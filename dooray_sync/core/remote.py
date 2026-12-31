"""원격 상태 축(R) 수집 — 규약_M2 §2 (강제 규칙 B1~B5).

3-way diff의 R을 만든다. 경로는 두 가지다.

- `full()`  : 목록 API 전체 순회. **완전한** 스냅샷(is_complete=True).
- `delta()` : changes 델타. **불완전한** 뷰다 — 이번에 관측한 항목만 안다.

이 구분이 M2 안전성의 핵심이다(규약_M2 I1). 델타 뷰에서 "entries에 없다"는
**삭제가 아니라 '이번에 확인하지 않았다'**는 뜻이며, 이것을 삭제로 읽으면 폴더 개명 한 번에
하위 전체가 사라진다(R8). 그래서 뷰가 자기 완전성을 `observed()`로 직접 답한다.

실측 근거: 검토보고서 §3.1(부분 페이지), §3.2(net-뷰), §3.3(시나리오별 changes 표현)
"""
from __future__ import annotations

import logging
import time
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace

from ..api.client import DoorayApiError
from ..api.drive import DriveAPI
from ..api.models import ChangeItem, Cursor, RemoteFile
from ..config import DEFAULT_EXCLUDE
from ..util.paths import join_remote, matches_any, name_issue, path_key, to_nfc

__all__ = [
    "RemoteEntry", "RemoteView", "RemoteCollector", "RemoteRootError",
    "rel_from_remote", "resolve_remote_root", "DEFAULT_PROBE_BUDGET",
]

log = logging.getLogger(__name__)

# 폴더 하나의 하위 재열람(B4) 상한. 넘으면 잘렸다고 표시하고 전체 재조정을 권한다.
_MAX_SUBTREE_ITEMS = 50_000

# 델타 패스가 미완료 레코드를 개별 조회로 확인할 수 있는 한 번의 상한(_probe_dirty).
# 이름을 붙여 밖으로 내보낸다 — 백로그가 이 수를 넘으면 델타로는 따라잡을 수 없고,
# 그 판단(전체 순회로 전환)은 CLI가 한다. 두 곳이 서로 다른 수를 쓰면 '전환했는데도
# 여전히 부분 처리' 같은 조용한 미수렴이 된다.
DEFAULT_PROBE_BUDGET = 500

# 서버가 보여 주지 않겠다고 한(403 등) 새 항목을 이 횟수만큼의 실행 동안 다시 물어본다 — 30분마다 돌면 하루다.
# 잠깐의 거절 한 번에 잊으면 새 폴더가 영영 오지 않고, 끝없이 묻는 것은 권한이 없는 폴더에는 헛일이다.
REFUSED_RUNS = 48
# 지우기 직전에 다시 볼 때, 한 폴더에서 이만큼까지는 목록 대신 하나씩 묻는다(changed_file).
ASK_SINGLY = 3
# 폴더 목록이 이만큼 잇달아 실패하면 그 하위를 더 읽지 않는다(_Web.subtree).
GIVE_UP_AFTER = 3

# 지울 폴더를 계획할 때 보고 이만큼(초) 지났으면 지우기 직전에 다시 본다(changed_inside).
LOOK_AGAIN_AFTER = 10.0


class RemoteRootError(ValueError):
    """동기화 시작 폴더를 확정할 수 없음. CLI가 설정 오류(종료코드 2)로 옮긴다."""


@dataclass(frozen=True)
class RemoteEntry:
    """원격 항목 하나의 관측값. rel_path는 **동기화 루트 기준** 상대경로다."""

    rel_path: str
    rel_path_key: str
    is_dir: bool
    file_id: str
    parent_id: str = ""
    server_name: str = ""          # 서버 저장명 정본(R14)
    version: int | None = None
    revision: int | None = None
    size: int | None = None
    md5: str | None = None         # changes에만 존재. 목록 API 응답에는 없다(실측 PoC-02)

    @classmethod
    def from_remote_file(cls, rf: RemoteFile, rel_path: str) -> RemoteEntry:
        return cls(
            rel_path=rel_path,
            rel_path_key=path_key(rel_path),
            is_dir=rf.is_dir,
            file_id=rf.id or "",
            parent_id=rf.parent_id or "",
            server_name=to_nfc(rf.name),
            version=rf.version,
            revision=rf.revision or None,
            size=rf.size,
            md5=(rf.md5 or None),
        )

    @classmethod
    def from_change(cls, ci: ChangeItem, rel_path: str) -> RemoteEntry:
        return cls(
            rel_path=rel_path,
            rel_path_key=path_key(rel_path),
            is_dir=(ci.file_type == "folder"),
            file_id=ci.file_id or "",
            server_name=to_nfc(ci.name or ""),
            version=ci.version,
            revision=ci.revision or None,
            size=ci.size,
            md5=(ci.md5 or None),
        )


@dataclass
class RemoteView:
    """이번 패스에서 확인한 원격 상태.

    `is_complete=False`(델타)일 때 관측하지 않은 키에 대해서는 **아무 판단도 하지 않는다**.
    """

    entries: dict[str, RemoteEntry] = field(default_factory=dict)
    deleted_keys: set[str] = field(default_factory=set)
    moved_out_keys: set[str] = field(default_factory=set)   # 동기화 범위 밖으로 이동됨
    is_complete: bool = False
    cursor: Cursor = field(default_factory=Cursor)
    unsyncable: list[tuple[str, str]] = field(default_factory=list)
    collisions: list[str] = field(default_factory=list)
    # 관측했지만 뷰에 넣지 않은 원격 항목 — (키, file_id, 버전, 사유: collision|excluded|shadowed|
    # unsyncable|unseen). 무엇을 동기화할지에는 쓰지 않는다 — 그 id 가 **살아 있다**는 증거로만 쓴다. 폴더째 휴지통에 가는 삭제를 사람이 동의할 때, 그 폴더 안에
    # 이 PC 가 모르는 것이 있었는지 알리고 동의를 거기에 묶으려고 남긴다(cli._delete_fingerprint).
    hidden: list[tuple[str, str, str, str]] = field(default_factory=list)
    truncated: bool = False
    # 변경 목록 자체를 중간에서 끊었다. truncated 와 따로 두는 이유: 그쪽은 폴더 하나의 목록을
    # 못 읽어도 켜지는데, 그것으로 폴더 삭제를 막으면 늘 못 읽는 폴더 하나가 전부를 막는다.
    changes_cut: bool = False
    probed_ids: set[str] = field(default_factory=set)
    probe_skipped: int = 0          # 예산을 넘겨 확인하지 못한 건수 — 반드시 보고할 것
    # 물어봐야 하는데 이번에 답을 못 들은 file_id(예산을 넘겼거나, 서버가 잠깐 답하지 못했다).
    unasked: set[str] = field(default_factory=set)
    # 그 가운데 이 PC 에서 사라진 것 → 답을 못 들은 실행이 이어서 몇 번인가. 부르는 쪽이 채운다.
    unasked_runs: dict[str, int] = field(default_factory=dict)
    changes_seen: int = 0
    subtrees_relisted: int = 0
    # 목록을 읽지 못한 폴더의 file_id(담은 폴더가 아니라 그 폴더) — 안에 무엇이 있는지 이번에 모른다.
    unlisted: set[str] = field(default_factory=set)
    # unlisted 에, 하위가 너무 많아 끊은 폴더까지.
    half_read: set[str] = field(default_factory=set)
    # 그 가운데 **이번 소식**으로 읽으려던 것 — file_id → [(소식 번호, 되살린 것일 수 있는가, 소식이 온
    # 폴더)]. 되살려 그 안에 둔 것이 아직 안 보였을 수 있다.
    unread_news: dict[str, list[tuple[int, bool, str]]] = field(default_factory=dict)
    # 이번 소식에서 지워졌다고 들은 file_id → 소식 번호.
    told_gone: dict[str, int] = field(default_factory=dict)
    # 그 가운데 파일이 아닌 것(기록에 없는 id 까지). 다음 실행들이 되살린 폴더를 알아보는 데 쓴다.
    dead_folders: set[str] = field(default_factory=set)
    # 지워진 줄 아는 것의 file_id → {아직 못 읽은 폴더: 기다린 실행 수}. 거기 살아 있을 수 있다
    # (carry_deleted). 사람이 '예'라고 하기 전에는 지우지 않는다.
    maybe_in: dict[str, dict[str, int]] = field(default_factory=dict)
    # 같은 것을 자리로 — 키 → 못 읽은 폴더들.
    doubtful: dict[str, set[str]] = field(default_factory=dict)
    # 지워졌다고 들었지만 확인하지 못해, 여기서 고친 것을 새 문서로 올리지 않는 자리.
    unverified: set[str] = field(default_factory=set)
    # 서버가 보여 주지 않겠다고 한 항목 → 지금까지 거절된 횟수(REFUSED_RUNS).
    refusals: dict[str, int] = field(default_factory=dict)
    # 이번에 판정하지 않고 다음 실행으로 넘기는 원격 항목 — (file_id, rel_path). 적어 둔 것
    # (revisit)을 이번에도 확인하지 못했거나, 옛것이 먼저 지워져야 놓을 수 있다.
    unrevisited: list[tuple] = field(default_factory=list)
    # 지워진 것을 본 file_id. deleted_keys(자리)와 따로 두는 이유: 지운 자리에 다른 항목이 개명돼
    # 오면 그 자리는 '있음'이 되지만, **옛것이 지워졌다는 사실은 그대로다**. 자리만 기억하면
    # 옛것이 로컬에 남아 새것이 옮겨 올 자리를 영영 막는다(2026-12-30 재현, --full 로도 안 풀렸다).
    gone_ids: set[str] = field(default_factory=set)
    # 동기화 범위 **밖으로**(또는 이 PC 가 받지 않는 자리로) 옮겨진 것을 본 file_id — 지워진 것이
    # 아니다(carry_moved_out).
    away_ids: set[str] = field(default_factory=set)
    # 밖에 있던 것이 지워졌다고 들었는데 확인하지 못한 것 — file_id → [종류, 물어본 실행 수]. 소식은 한 번뿐이라
    # 부르는 쪽이 적어 두었다가 다음 실행에 넘긴다(delta 의 told).
    outside_told: dict[str, list] = field(default_factory=dict)

    #: 전체 순회의 목록에 없는데 지워진 것인지 범위 밖으로 간 것인지 알아내지 못한 것(note_moved_out).
    #: 말없이 지우지도, 밖에 있다고 치고 영영 남기지도 않고 묻고 지운다.
    unsure_ids: set[str] = field(default_factory=set)
    # 하위를 이번에 **끝까지** 본 폴더의 file_id. 그 안에서 안 보인 것은 '모름'이 아니라 '없음'이다.
    listed: set[str] = field(default_factory=set)
    # 파일의 file_id → 이번 델타에서 마지막으로 본 자리(_absorb_entry).
    seen_at: dict[str, str] = field(default_factory=dict)

    def alive_ids(self) -> set[str]:
        """이번에 살아 있는 것을 본 file_id 전부 — 뷰에 넣지 않은 것(hidden)까지."""
        return {e.file_id for e in self.entries.values() if e.file_id} | {h[1] for h in self.hidden}

    def may_hide(self, holders: Iterable[str]) -> bool:
        """지워진 줄 아는 것이 사실은 이번에 못 본 데서 살아 있을 수 있는가. holders 는 그것을 담았던 폴더들.

        목록을 못 읽은 폴더가 하나라도 있으면 전부 '모름'으로 치던 구현은, 권한이 없어 늘 못 읽는 폴더
        하나가 그 프로파일의 원격 삭제를 전부 영영 막았다 — 사람이 '예'라고 해도 그랬다(2026-12-31
        검토에서 재현)."""
        return self.changes_cut or bool(self.unread_news) or not self.half_read.isdisjoint(holders)

    def folder_places(self) -> dict[str, str]:
        """살아 있는 폴더의 file_id → 지금 자리."""
        return {e.file_id: k for k, e in self.entries.items() if e.is_dir and e.file_id}

    @staticmethod
    def folder_left(key: str, base: dict, now: dict[str, str]) -> bool:
        """그 자리를 담던 폴더가 원격에서 다른 자리로 옮겨 갔는가(now 는 folder_places). 그러면
        지금 그 경로에 보이는 것은 새 폴더의 것이고, 기록의 항목과는 자리가 다르다."""
        parts = key.split("/")
        for i in range(len(parts) - 1, 0, -1):
            up = "/".join(parts[:i])
            rec = base.get(up)
            if rec is not None and rec.file_id and rec.file_id in now:
                return now[rec.file_id] != up
        return False

    def is_gone(self, file_id: str | None, alive: set[str]) -> bool:
        """그 id 가 원격에서 **지워진 것이 확인됐는가.** 델타에서 안 보이는 것은 '모름'이다(I1)."""
        return bool(file_id) and file_id not in alive and file_id not in self.away_ids and (
            self.is_complete or file_id in self.gone_ids)

    def observed(self, key: str) -> bool:
        """이번 뷰가 그 키의 원격 상태를 실제로 확인했는가(규약_M2 I1)."""
        if self.is_complete:
            return True
        return (key in self.entries or key in self.deleted_keys
                or key in self.moved_out_keys)

    def by_file_id(self) -> dict[str, RemoteEntry]:
        """file_id → 항목. 원격 이동/개명 판정(결정표 12)의 근거."""
        return {e.file_id: e for e in self.entries.values() if e.file_id}


def rel_from_remote(full_path: str, remote_prefix: str = "") -> str:
    """원격 전체 경로('/a/b.txt') → 동기화 루트 기준 상대경로('b.txt').

    remote_prefix 하위만 동기화 대상이므로 접두를 떼어낸다. 접두 자신이나 접두 밖의
    경로는 ''를 돌려줘 호출측이 건너뛰게 한다.
    비교는 path_key(대소문자·정규화 무시) 기준이다 — 서버 표기가 'WORK'이고 설정이
    'Work'여도 같은 폴더로 봐야 한다(2026-08-02 실측 결함).
    """
    rel = to_nfc(str(full_path or "").replace("\\", "/").lstrip("/"))
    if not remote_prefix:
        return rel
    pref = to_nfc(str(remote_prefix).replace("\\", "/").strip("/"))
    if not pref:
        return rel
    key, pkey = path_key(rel), path_key(pref)
    if key == pkey:
        return ""                       # 접두 폴더 자신
    if key.startswith(pkey + "/"):
        # 실제 잘라내는 길이는 원본 문자열 기준이어야 한다(NFC 길이 = key 길이가 아닐 수 있다)
        return rel.split("/", len([c for c in pref.split("/") if c]))[-1]
    return ""


def resolve_remote_root(
    drive: DriveAPI, drive_id: str, remote_path: str, *, create: bool = False,
    on_create: Callable[[str], None] | None = None,
) -> tuple[str, str]:
    """동기화 시작 폴더를 정한다. (folder_id, 정규화된 원격 접두) 반환.

    폴더 탐색은 **대소문자를 무시**한다(DriveAPI.find_child_by_name의 폴백).
    실측 결함(2026-08-02): 로컬 표기 'Writing'으로 정확 일치만 찾으면 원격 'WRITING'을
    놓치고 새로 만들려 하는데, 서버의 중복 검사는 대소문자를 무시하므로 409로 거부된다.

    create=True는 init 계열에서만 쓴다 — 경로 오타로 엉뚱한 폴더를 만드는 사고를 막기 위해
    기본값은 False다.
    """
    root_id = drive.find_root_folder(drive_id)
    pref = to_nfc(str(remote_path or "").replace("\\", "/").strip("/"))
    if not pref:
        return root_id, ""

    cur = root_id
    resolved: list[str] = []
    for part in pref.split("/"):
        if not part:
            continue
        child = drive.find_child_by_name(drive_id, cur, part)
        if child is not None and not child.is_dir:
            raise RemoteRootError(
                f"원격에 같은 이름의 파일이 있어 폴더로 쓸 수 없습니다: {pref} ({part})")
        if child is None:
            if not create:
                raise RemoteRootError(
                    f"원격 폴더를 찾을 수 없습니다: {pref}  (막힌 지점: {part})\n"
                    f"  새로 만들려면 init에 --create-remote 를 붙이세요.")
            created, is_new = drive.create_folder_ex(drive_id, cur, part)
            if on_create is not None:
                on_create(created.name or part)
            cur = created.id
            resolved.append(to_nfc(created.name) or part)
            continue
        cur = child.id
        # 서버 표기를 정본으로 접두를 재조립한다 — 이후 모든 경로 계산이 이 접두를 뗀다.
        resolved.append(to_nfc(child.name) or part)
    return cur, "/".join(resolved)


@dataclass(frozen=True)
class RootResolution:
    root_id: str
    prefix: str
    followed: bool = False          # 앵커로 개명/이동을 추종했는가
    old_remote_path: str = ""       # 실패했던 설정값(알림용)


def resolve_remote_root_anchored(
    drive: DriveAPI, drive_id: str, remote_path: str, *,
    anchor_id: str | None = None, create: bool = False,
    on_create: Callable[[str], None] | None = None,
) -> RootResolution:
    """경로 해석이 실패하면 앵커(folder_id)로 폴더를 되찾는다 — 원격 개명·이동 추종.

    안전 규칙(전부 fail-closed — 하나라도 어긋나면 **원래 오류**를 그대로 올린다):
    - 앵커 meta 응답에 parent_path가 없으면 위치를 추정하지 않는다
      (_probe_dirty와 같은 원칙 — 실측상 부모 경로가 빈 응답이 존재한다).
    - 재구성한 경로를 resolve_remote_root로 **재해석해 검증**한다. 루트에서의 정상
      하강 탐색은 휴지통을 지나지 않으므로, 휴지통에 들어간 폴더는 여기서 걸러진다.
    - 재해석 결과 id가 앵커와 다르면 추종하지 않는다(대소문자 무시 서버에서 동명
      재생성 시나리오 — 이 한 줄이 빠지면 엉뚱한 폴더에 push하는 사고가 된다).
    """
    try:
        rid, pref = resolve_remote_root(drive, drive_id, remote_path,
                                        create=create, on_create=on_create)
        return RootResolution(rid, pref)
    except RemoteRootError as orig:
        if not anchor_id:
            raise
        try:
            rf = drive.get_file_meta(drive_id, anchor_id)
        except DoorayApiError as exc:
            log.info("앵커 조회 실패(원래 오류로 진행) anchor=%s: %s", anchor_id, exc)
            raise orig from None
        if not rf.id or not rf.is_dir or not rf.parent_path:
            raise orig from None
        candidate = rf.full_path.strip("/")
        if not candidate:
            raise orig from None
        try:
            rid, pref = resolve_remote_root(drive, drive_id, candidate)
        except RemoteRootError:
            raise orig from None        # 휴지통·도달 불가 — 추종 금지
        if rid != anchor_id:
            raise orig from None        # 재구성 경로가 다른 폴더 — fail-closed
        return RootResolution(rid, pref, followed=True,
                              old_remote_path=str(remote_path or ""))


def _marks(rows: Iterable[tuple[RemoteFile, str]]) -> set[tuple]:
    """목록에서 본 것의 표 — 파일은 판까지(내용이 바뀌면 다르다)."""
    return {(rf.id, None if rf.is_dir else rf.version) for rf, _at in rows}


def _for_now(exc: DoorayApiError) -> bool:
    """잠깐의 실패인가 — 다음에는 답할 수 있다. 아니면 서버가 거절한 것이다."""
    return exc.status is None or exc.status >= 500 or exc.status in (401, 408, 429)


@dataclass
class _Below:
    """폴더 하나의 하위를 읽은 결과(_Web.subtree)."""

    rows: list[tuple[RemoteFile, str]] = field(default_factory=list)    # (항목, 상대경로)
    inner: set[str] = field(default_factory=set)            # 그 안의 폴더 id 들(자신 포함)
    whole: set[str] = field(default_factory=set)            # 그 가운데 하위를 끝까지 본 것
    # 못 읽은 폴더 → 까닭: 'failed'(이번에 못 읽었다) · 'denied'(서버가 거절했다) · 'cut'(너무 많다 —
    # 맨 위 폴더로 적는다)
    holes: dict[str, str] = field(default_factory=dict)

    @property
    def blind(self) -> bool:
        """무엇이 있는지 모르는 폴더가 끼어 있는가(너무 많아 끊은 것은 빼고)."""
        return any(why != "cut" for why in self.holes.values())


class _Web:
    """델타 한 번 동안 직접 물어본 원격의 모습. 같은 폴더의 목록을 두 번 묻지 않는다.

    목록에는 휴지통에 든 것이 나오지 않으므로 여기서 보이면 살아 있다. 항목 하나를 묻는 메타는 다르다 —
    휴지통에 든 것도 옛 자리에 있는 것처럼 올 수 있다(실측하지 못했다). 그래서 메타는 **어디를 볼지**에만
    쓰고, 있다는 판단은 늘 목록으로 한다.
    """

    def __init__(self, drive: DriveAPI, drive_id: str, root_id: str, prefix: str,
                 log: logging.Logger, asks: int):
        self.drive, self.drive_id, self.root_id = drive, drive_id, root_id
        self.prefix, self.log = prefix, log
        self.asks = max(0, asks)                    # 메타를 물을 수 있는 남은 횟수
        self._kids: dict[str, list[RemoteFile] | None] = {}
        self.missing: set[str] = set()              # 서버가 없다고 한 폴더
        self.refused: set[str] = set()              # 서버가 보여 주지 않겠다고 한 폴더(없다고 한 것 포함)
        self._metas: dict[str, RemoteFile | DoorayApiError] = {}
        self._tops: dict[str, str] | None = None    # 드라이브의 맨 위 폴더들 → subType(root · trash)
        self.in_a_row = 0                           # 목록이 (거절이 아니라) 잇달아 실패한 횟수

    def children(self, folder_id: str) -> list[RemoteFile] | None:
        """그 폴더 바로 아래. 못 읽었으면 None."""
        if folder_id not in self._kids:
            try:
                self._kids[folder_id] = [
                    c for c in self.drive.iter_children(self.drive_id, folder_id)
                    if c.sub_type != "trash"]
                self.in_a_row = 0
            except DoorayApiError as exc:
                self.log.warning("폴더 목록 조회 실패 file_id=%s: %s", folder_id, exc)
                self._kids[folder_id] = None
                if exc.status == 404:
                    self.missing.add(folder_id)
                if _for_now(exc):
                    self.in_a_row += 1
                else:
                    self.refused.add(folder_id)
                    self.in_a_row = 0
        return self._kids[folder_id]

    def meta(self, file_id: str) -> RemoteFile | DoorayApiError | None:
        """항목 하나의 메타. 못 받았으면 그 까닭, 물을 수 있는 횟수를 다 썼으면 None."""
        if file_id not in self._metas:
            if self.asks <= 0:
                return None
            self.asks -= 1
            try:
                self._metas[file_id] = self.drive.get_file_meta(self.drive_id, file_id)
            except DoorayApiError as exc:
                self.log.info("원격 메타 확인 실패 file_id=%s: %s", file_id, exc)
                self._metas[file_id] = exc
        return self._metas[file_id]

    def tops(self) -> dict[str, str]:
        """드라이브의 맨 위 폴더들 — {file_id: subType}. 담은 폴더 없이 물으면 root 와 trash 가 온다(실측)."""
        if self._tops is None:
            try:
                self._tops = {rf.id: rf.sub_type for rf in self.drive.iter_children(self.drive_id, "")}
            except DoorayApiError as exc:
                self.log.info("드라이브의 맨 위를 확인하지 못함: %s", exc)
                self._tops = {}
        return self._tops

    def climb(self, file_id: str) -> str:
        """동기화 범위 밖까지 따라 올라가 본 지금 — live(드라이브 맨 위까지 목록으로 이어진다) · trash(휴지통에
        들었다) · none(메타가 말하는 자리의 목록에 없다) · unknown(이번에는 모른다).

        휴지통도 폴더다. 거기 든 것의 메타는 휴지통을 담은 폴더로 말할 수 있고, 휴지통의 목록에는 그것이
        있다(실측하지 못했다). 담은 폴더의 목록에 있다는 것만으로 살아 있다고 하면, 정말 지워진 것의 사본이
        이 PC 에 영영 남는다(2026-12-31 검토에서 재현)."""
        fid, passed = file_id, set()
        while fid not in passed:
            passed.add(fid)
            rf = self.meta(fid)
            if not isinstance(rf, RemoteFile):
                if rf is None or _for_now(rf):
                    return "unknown"
                # 위쪽 폴더는 목록에서 봤다 — 더 올라가지 못할 뿐이다
                return "live" if fid != file_id else "none" if rf.status == 404 else "unknown"
            if rf.sub_type == "trash" or self.tops().get(rf.parent_id) == "trash":
                return "trash"
            if not rf.parent_id:
                return "live" if fid != file_id else "unknown"
            here = self.children(rf.parent_id)
            if here is None:
                return "none" if rf.parent_id in self.missing else "unknown"
            if not any(c.id == fid for c in here):
                return "none"
            fid = rf.parent_id
            if fid == self.root_id or self.tops().get(fid) == "root":
                return "live"
        return "live"

    def shut(self, rel: str) -> bool:
        """그 자리의 폴더를 못 읽는 까닭이 서버의 거절인가(잠깐의 실패가 아니라)."""
        fid = self.root_id
        for name in path_key(rel).split("/") if rel else ():
            here = self.children(fid)
            if here is None:
                break
            c = next((c for c in here if c.is_dir and path_key(to_nfc(c.name)) == name), None)
            if c is None:
                return False
            fid = c.id
        return self.children(fid) is None and fid in self.refused

    def trail(self, rel: str) -> list[tuple[RemoteFile, str]] | None:
        """동기화 루트에서 rel 까지 이름을 따라 내려가며 지나는 폴더들의 (항목, 경로). 중간에 없으면 거기서
        끝나고, 확인하지 못했으면 None."""
        out: list[tuple[RemoteFile, str]] = []
        fid, at, key = self.root_id, "", path_key(rel)
        for name in key.split("/") if key else ():
            here = self.children(fid)
            if here is None:
                return None
            c = next((c for c in here if c.is_dir and path_key(to_nfc(c.name)) == name), None)
            if c is None:
                break
            fid, at = c.id, to_nfc(join_remote(at, c.name).lstrip("/"))
            out.append((c, at))
        return out

    def inside(self, rel: str) -> dict[str, RemoteFile] | None:
        """그 자리에 있는 폴더의 {id: 항목}. 그런 폴더가 없으면 빈 dict, 확인하지 못했으면 None."""
        way = self.trail(rel)
        if way is None:
            return None
        if len(way) != (rel.strip("/").count("/") + 1 if rel.strip("/") else 0):
            return {}
        here = self.children(way[-1][0].id if way else self.root_id)
        return None if here is None else {c.id: c for c in here}

    def subtree(self, folder_id: str, rel: str,
                on_item: Callable[[str], None] | None = None) -> _Below:
        """폴더 하위 전부.

        **못 읽는 폴더가 있어도 그 옆의 것은 마저 읽는다.** 거기서 멈추던 구현은, 볼 권한이 없는 하위 폴더
        하나가 옆의 폴더를 전부 가렸다 — 옆에 온 새 파일이 영영 오지 않고, 거기로 옮겨 둔 살아 있는 파일을
        지워진 것으로 읽었다(2026-12-31 검토에서 재현, 0.3.7 도 같다). 다만 서버가 잇달아 답하지 못하면
        그만둔다 — 폴더마다 기다리면 한 번의 장애에 실행이 몇 시간이 된다."""
        got, above = _Below(inner={folder_id}), {}
        queue = [(folder_id, rel)]
        while queue:
            fid, at = queue.pop(0)
            here = self.children(fid)
            if here is None:
                got.holes[fid] = "denied" if fid in self.refused else "failed"
                if self.in_a_row >= GIVE_UP_AFTER:
                    got.holes = {f: why for f, why in got.holes.items() if why == "denied"}
                    got.holes[folder_id] = "failed"
                    return got
                continue
            for c in here:
                if len(got.rows) >= _MAX_SUBTREE_ITEMS:
                    got.holes[folder_id] = "cut"
                    return got
                full = to_nfc(join_remote(at, c.name).lstrip("/"))
                got.rows.append((replace(c, parent_id=c.parent_id or fid), full))
                if on_item is not None:
                    on_item(full)
                if c.is_dir and c.id and c.id not in got.inner:     # 서버가 순환 구조를 주더라도 멈춘다
                    got.inner.add(c.id)
                    above[c.id] = fid
                    queue.append((c.id, full))
        part = set()
        for f in got.holes:
            while f and f not in part:
                part.add(f)
                f = above.get(f)
        got.whole = got.inner - part
        return got

    def find(self, file_id: str, rel: str) -> tuple[str, RemoteFile | None, str]:
        """지금 어디 있는가 — rel 자리의 목록부터 보고, 없으면 메타로 물은 자리의 목록을 본다.
        (판단, 항목, 담은 폴더의 경로). 판단은 here · out(동기화 범위 밖) · none(그 자리에 없고 다른
        자리도 없다) · lost(메타는 다른 자리를 말하는데 거기에도 없다) · denied(서버가 답하지 않겠다고
        했다) · unknown(이번에는 모른다)."""
        up = rel.rpartition("/")[0]
        old = here = self.inside(up)
        if here and file_id in here:
            return "here", here[file_id], up
        rf = self.meta(file_id)
        if isinstance(rf, DoorayApiError) and not _for_now(rf):
            return ("none" if rf.status == 404 and here is not None else "denied"), None, ""
        if not isinstance(rf, RemoteFile) or not rf.id or not rf.parent_path:
            return "unknown", None, ""
        now = rel_from_remote(rf.full_path, self.prefix)
        if not now:
            return ("none" if self.climb(file_id) == "trash" else "out"), None, ""
        if path_key(now) == path_key(rel):
            return ("unknown" if here is None else "none"), None, ""
        up = now.rpartition("/")[0]
        here = self.inside(up)
        if here and file_id in here:
            return "here", here[file_id], up
        return ("unknown" if here is None or old is None else "lost"), None, ""


class RemoteCollector:
    """원격 뷰 생성기. DriveAPI 호출은 전부 여기에 모은다."""

    def __init__(self, drive: DriveAPI, drive_id: str, remote_prefix: str, root_id: str,
                 *, exclude: Sequence[str] = (), logger: logging.Logger | None = None) -> None:
        self.drive = drive
        self.drive_id = drive_id
        self.prefix = to_nfc(str(remote_prefix or "").replace("\\", "/").strip("/"))
        self.root_id = root_id
        # 스캐너의 상시 제외(도구 파일 포함)를 원격 축에도 동일하게 적용한다 —
        # 로컬만 제외하면 원격 사본이 '원격 신규'로 보여 매번 되받으려 든다.
        from .scanner import ALWAYS_EXCLUDE
        self.exclude = ALWAYS_EXCLUDE + tuple(p for p in (exclude or ()) if p)
        self._temp_files = ALWAYS_EXCLUDE + tuple(DEFAULT_EXCLUDE)
        self.log = logger or log
        # 이번 뷰를 읽기 시작한 때와, 그 뒤에 다시 본 목록 — changed_file
        self._read_at = time.monotonic()
        self._again: dict[str, tuple[float, float, list | None]] = {}   # 폴더 → (읽은 때, 걸린 시간, 목록)
        self._singly: Counter = Counter()           # 폴더 → 하나씩 본 횟수
        self._web: _Web | None = None               # 이번 델타가 읽은 목록 — carry_deleted 가 다시 쓴다
        self._looked: dict[str, tuple[float, set | None]] = {}      # unknown_inside 로 본 폴더 → (때, 본 것)

    # ------------------------------------------------------------------ 전체
    def full(self, *, on_item: Callable[[str], None] | None = None) -> RemoteView:
        """목록 API 전체 순회(B5). is_complete=True."""
        view = RemoteView(is_complete=True)
        base_path = ("/" + self.prefix) if self.prefix else ""
        bad_dirs: set[str] = set()
        seen: dict[str, str] = {}

        for rf, full in self.drive.walk(self.drive_id, self.root_id, base_path=base_path):
            rel = rel_from_remote(full, self.prefix)
            if not rel:
                continue
            if on_item is not None:
                on_item(rel)
            self._absorb(view, rf, rel, seen, bad_dirs)
        return view

    # ------------------------------------------------------------------ 델타
    def delta(self, cursor: Cursor, *, known_by_file_id: dict[str, str] | None = None,
              probe_file_ids: Iterable[str] = (), max_items: int = 20_000,
              max_probes: int = DEFAULT_PROBE_BUDGET,
              revisit: Iterable[tuple] = (), away: Iterable[str] = (), undone: Iterable[str] = (),
              parents: dict[str, str] | None = None, refusals: dict[str, int] | None = None,
              told: dict[str, list] | None = None,
              on_item: Callable[[str], None] | None = None) -> RemoteView:
        """changes 소비(B1~B4). is_complete=False.

        known_by_file_id: file_id → rel_path. `deleted`는 id만 오므로(실측) 경로를 알려면
        상태 DB의 역참조가 필요하다. 여기에 없는 id의 deleted는 **무시한다**(B3 — 동기화
        범위 밖이거나 애초에 모르던 객체다. 정상 동작이며 오류가 아니다).

        probe_file_ids: changes가 말해 주지 않는데 **이번 패스가 반드시 원격 상태를 알아야
        하는** 레코드의 file_id. 개별 메타 조회로 관측 목록에 넣는다(_probe_dirty).
        호출측이 무엇을 넣을지 정한다 — 미완료 레코드(I6)와 로컬에서 사라진 레코드가 그것이다.

        revisit: 지난 실행이 **보고도 반영하지 못한** 원격 항목의 (file_id, rel_path) — 또는
        그때 내용까지 알았으면 (…, version, md5). 레코드가 없어 probe_file_ids 로는 지목할 수
        없는 것들이다(_revisit).

        away: 동기화 범위 밖으로 옮겨진 것으로 적어 둔 id. 지금 그 이름을 쓰는 폴더와 헷갈리지
        않으려고 본다(_probe_dirty).

        undone: 지워진 것을 앞 실행이 이미 봤는데 아직 반영하지 못한 id(_revisit).

        parents: 기록의 file_id → 담은 폴더의 file_id(_probe_dirty).

        refusals: 지난 실행들의 view.refusals(_revisit).

        told: 지난 실행의 view.outside_told. 이번에 새 소식이 없으면 그 소식을 다시 들은 것으로 친다.
        """
        known = dict(known_by_file_id or {})
        revisit, away = list(revisit), set(away)        # 한 번만 읽히는 것일 수 있다
        view = RemoteView(is_complete=False, cursor=cursor)
        bad_dirs: set[str] = set()
        seen: dict[str, str] = {}
        relisted: set[str] = set()
        web = self._web = _Web(self.drive, self.drive_id, self.root_id, self.prefix, self.log,
                               max_probes)
        feed: list[ChangeItem] = []
        last = cursor
        # '완전히 소비한 마지막 revision'까지의 커서. 질의에 fileId를 싣지 않으므로
        # (models.Cursor 참조) 커서는 revision 단위로만 끊을 수 있다 — 같은 revision에
        # 항목이 여럿인데 그 중간에서 끊고 revision을 물려 버리면 나머지 형제가 누락된다.
        safe = cursor

        for ci, at in self.drive.iter_changes(self.drive_id, cursor):
            view.changes_seen += 1
            if view.changes_seen > max_items:
                # 잘렸다는 사실을 숨기지 않는다 — 호출측은 부분 처리로 간주하고 이어받는다.
                # 경계 항목의 revision을 다 소비했는지 알 수 없으므로 **완전히 소비한
                # 마지막 revision까지만** 물린다. 다시 받는 것은 무해하지만(상태 기반
                # 판정이라 멱등) 빠뜨리는 것은 치명적이다(R11 계열의 조용한 누락).
                view.truncated = view.changes_cut = True
                if at.revision <= last.revision:
                    # 같은 revision 한가운데서 끊겼다 — 그 revision의 형제를 잃지 않도록
                    # 직전에 완전히 소비한 revision까지만 물린다.
                    last = safe
                # 경계 항목이 새 revision이면 직전 revision까지는 전부 소비된 것이라
                # last를 그대로 쓴다(불필요한 재수신을 만들지 않는다).
                self.log.warning("changes 항목이 %d건을 넘어 이번 패스를 여기서 끊습니다", max_items)
                break
            if at.revision > last.revision:
                safe = last          # 직전 revision은 전부 소비됐다
            last = at
            feed.append(ci)
            if on_item is not None and not ci.is_deleted:
                on_item(ci.name or "")

        view.cursor = last
        heard, told = {ci.file_id for ci in feed}, dict(told or {})
        feed[:0] = [ChangeItem(revision=0, change_type="deleted", file_id=f, file_type=str(kind))
                    for f, (kind, _n) in told.items() if f in away and f in known and f not in heard]
        self._apply_feed(view, feed, known, revisit, away, seen, bad_dirs, relisted, web, told,
                         on_item)
        self._probe_dirty(view, probe_file_ids, known, seen, bad_dirs, max_probes, away, web,
                          {path_key(item[1]): item[0] for item in revisit}, parents or {})
        # 반드시 지목 확인 **뒤에** 본다. 옛 이름 자리에 새 파일을 먼저 넣으면 그 키가 '관측됨'이
        # 되어, 그 자리를 떠난 옛 파일(아직 못 옮긴 레코드)을 확인하지 않고 지나친다.
        self._revisit(view, revisit, known, seen, bad_dirs, relisted, web,
                      {ci.file_id for ci in feed}, set(undone), refusals or {}, on_item=on_item)
        return view

    def unknown_inside(self, folders: Iterable[tuple[str, str]],
                       known: Callable[[str, str, str], bool],
                       ) -> dict[str, list[tuple[RemoteFile, str, bool]] | None]:
        """원격 폴더들 (file_id, 경로) 안에 **지금** 있는데 이 PC 가 거기 있다고 알지 못하는 것 —
        {폴더 id: [(항목, 경로, 임시 파일인가)]}. 확인하지 못했으면 None.
        known(폴더 id, 항목 id, 경로)이 아는지를 답한다.

        임시 파일은 사무용 프로그램·이 도구가 만드는 것(기본 제외 규칙)만이다. 사람이 더한 규칙에 걸린
        것은 동료의 진짜 자료일 수 있다 — `raw/` 를 제외해 둔 폴더의 이름을 바꾸자 그 자료가 아무 말 없이
        함께 휴지통에 갔다(2026-12-31 검토에서 재현, 0.3.7 도 같다).

        폴더 삭제는 안의 것을 전부 데려간다. 이 PC 에 담을 수 없는 이름의 파일은 받지도 기록하지도 않아,
        이 PC 에서 폴더를 지우거나 옮기면 동료의 그 파일이 아무 말 없이 함께 휴지통에 갔다. changes 는
        한 번만 말하므로 이번 뷰에 보이는지로는 알 수 없다 — 지우기 직전에 목록을 읽는다(2026-12-31
        검토에서 재현, 0.3.7 도 같다)."""
        web, out = _Web(self.drive, self.drive_id, self.root_id, self.prefix, self.log, 0), {}
        for fid, rel in folders:
            got = web.subtree(fid, rel)
            out[fid] = None if got.blind and fid not in web.missing else [
                (rf, at, bool(matches_any(at, self._temp_files)))
                for rf, at in got.rows if not known(fid, rf.id, at)]
            self._looked[fid] = (time.monotonic(), None if out[fid] is None else _marks(got.rows))
        return out

    def changed_inside(self, folder_id: str, rel: str) -> str:
        """unknown_inside 로 본 뒤에 그 폴더에 새로 온 것이 있는가 — 지우면 안 되는 까닭, 없으면 ''.

        계획할 때 본 폴더를 지우는 것은 업로드와 받기가 다 끝난 뒤다. 그 몇 분 사이에 동료가 거기 저장한
        것이 묻지도 않고 함께 갔다(2026-12-31 검토에서 재현). 방금 본 것이면 다시 읽지 않는다."""
        when, seen = self._looked.get(folder_id, (0.0, None))
        if seen is None or time.monotonic() - when < LOOK_AGAIN_AFTER:
            return ""
        web = _Web(self.drive, self.drive_id, self.root_id, self.prefix, self.log, 0)
        got = web.subtree(folder_id, rel)
        if got.blind and folder_id not in web.missing:
            return "지우기 직전에 두레이의 그 폴더를 다시 확인하지 못했습니다"
        new = [at for rf, at in got.rows if not _marks([(rf, at)]) <= seen]
        return f"그 사이 두레이의 그 폴더에 새로 저장된 것이 있습니다({', '.join(new[:3])})" if new else ""

    def changed_file(self, seen: RemoteEntry) -> str:
        """이번 뷰에서 seen 으로 본 파일을 그 사이 동료가 고치거나 옮겼는가 — 지우면 안 되는 까닭, 없으면 ''.

        까닭은 changed_inside 와 같다. 폴더만 다시 보던 구현은 같은 일을 파일 하나로 하면 그대로 휴지통에
        보냈다(2026-12-31 검토에서 재현, 0.3.7 도 같다). 한 폴더의 파일을 여럿 지울 때 하나씩 묻지 않게
        목록으로 보고, 목록도 잠깐은 다시 쓴다. 다만 처음 몇 건과, 파일이 수천 개라 목록 한 번이 오래 걸리는
        폴더는 하나씩 묻는다 — 목록을 다 읽고 나면 이미 낡아 파일마다 폴더 전체를 다시 읽던 구현은, 3분이면
        될 삭제 300건에 한 시간이 걸렸다(같은 날 검토에서 재현)."""
        now = time.monotonic()
        if now - self._read_at < LOOK_AGAIN_AFTER:
            return ""
        up, here = seen.parent_id or "", None
        self._singly[up] += 1
        if up and self._singly[up] > ASK_SINGLY:
            read_at, took, here = self._again.get(up) or (0.0, 0.0, None)
            if now - read_at >= LOOK_AGAIN_AFTER:
                here = None
                if took * 5 <= LOOK_AGAIN_AFTER:
                    here = _Web(self.drive, self.drive_id, self.root_id, self.prefix, self.log,
                                0).children(up)
                    done = time.monotonic()
                    self._again[up] = done, done - now, here
        rf = next((c for c in here or () if c.id == seen.file_id), None)
        if rf is None and here is not None:
            return "그 사이 두레이에서 옮겨졌거나 지워졌습니다"
        if rf is None:
            try:
                rf = self.drive.get_file_meta(self.drive_id, seen.file_id)
            except DoorayApiError as exc:
                self.log.info("지우기 직전 메타 확인 실패 file_id=%s: %s", seen.file_id, exc)
                return "지우기 직전에 두레이의 그 파일을 다시 확인하지 못했습니다"
            if rf.parent_id and seen.parent_id and rf.parent_id != seen.parent_id:
                return "그 사이 두레이에서 옮겨졌습니다"
        if None not in (rf.version, seen.version) and rf.version != seen.version:
            return "그 사이 두레이에서 고쳐졌습니다"
        if to_nfc(rf.name) != to_nfc(seen.server_name or rf.name):
            return "그 사이 두레이에서 이름이 바뀌었습니다"
        return ""

    # ------------------------------------------------------------------ 내부
    def _note_listing(self, view: RemoteView, folder_id: str, rel: str, got: _Below, *,
                      news: int | None = None, back: Iterable[str] = ()) -> None:
        """하위를 읽은 결과를 뷰에 적는다. news 는 이번 소식의 번호, back 은 못 읽은 폴더 가운데 되살린
        것일 수 있는 것."""
        back = set(back)
        view.listed |= got.whole
        if not got.holes:
            return
        # 재열람 실패를 무시하면 그 하위가 '관측되지 않음'으로 남는다. 그것 자체는
        # 안전하지만(삭제로 읽히지 않는다) 뷰가 잘렸다는 사실은 반드시 남긴다.
        view.truncated = True
        for fid, why in got.holes.items():
            view.half_read.add(fid)
            if why != "cut":
                view.unlisted.add(fid)
            if news is not None:
                view.unread_news.setdefault(fid, []).append(
                    (news, why == "failed" or fid in back, folder_id))
        self.log.warning("하위 재열람 %s: %s", "실패" if got.blind else "상한을 넘음", rel)

    def _apply_feed(self, view: RemoteView, feed: list[ChangeItem], known: dict[str, str],
                    revisit: list[tuple], away: set[str], seen: dict[str, str],
                    bad_dirs: set[str], relisted: set[str], web: _Web, told: dict[str, list],
                    on_item: Callable[[str], None] | None = None) -> None:
        """다 읽은 변경을 뷰에 옮긴다.

        **항목에 실린 경로는 낡았을 수 있다.** 새 폴더에 옮겨 담고 그 폴더의 이름을 바꾸면, 안의 것의
        소식에는 바꾸기 전 경로가 실려 있을 수 있다(실측하지 못했다). 읽는 도중에 바뀌어도 같다. 믿으면
        이제 없는 폴더를 이 PC 와 원격에 만들고, 버리면 새 파일이 영영 오지 않거나 살아 있는 파일이 옛
        폴더와 함께 휴지통에 간다(2026-12-30·31 검토에서 네 번 재현).

        그래서 **다 읽은 뒤에, 나중 것부터** 본다. 경로가 낡으려면 그 위의 폴더가 **더 나중에** 바뀌어야
        하고, 바뀐 폴더는 하위 목록을 읽는다(폴더 개명·이동은 안의 것에 소식이 없어 어차피 읽어야
        한다 — R8 실측. 빠뜨리면 하위 전체가 '원격에서 사라진 것'처럼 보인다). 거기서 보인 자리가
        지금 자리다. 어느 목록에도 없는데 담은 폴더까지 이번에 바뀌었으면 자리를 모르는 것이다 —
        목록으로 확인한다(_settle).
        """
        last_of = {ci.file_id: n for n, ci in enumerate(feed)}      # 읽는 사이 또 바뀐 것
        content = {ci.file_id: ci for ci in feed if ci.md5 and not ci.is_deleted}
        dead = {ci.file_id for n, ci in enumerate(feed) if ci.is_deleted and last_of[ci.file_id] == n}
        spot: dict[str, tuple[int, RemoteFile, str]] = {}   # 목록에서 본 id → (소식 번호, 항목, 경로)
        was_dead = {ci.file_id for ci in feed if ci.is_deleted}
        read_before = {path_key(rel).rpartition("/")[0] for rel in known.values()} - {""}
        shut_already = {item[0] for item in revisit}        # 전부터 못 읽어 적어 둔 것까지
        now_at = {path_key(rel_from_remote(ci.full_path or "", self.prefix) or ""): ci.file_id
                  for n, ci in enumerate(feed) if last_of[ci.file_id] == n and not ci.is_deleted}

        def _maybe_back(top: str, rel: str, got: _Below) -> set[str]:
            """못 읽은 폴더 가운데 이 소식이 **되살린 것**일 수 있는 것. 이름도 자리도 그대로인데 소식이 왔거나,
            옛 이름을 다른 것이 쓰고 있으면(되살릴 때 이름이 겹쳐 바뀌었다) 그 폴더와 안의 것 전부다. 폴더의
            이름이 바뀌면 안의 것은 따로 보지 않으므로, 안의 폴더에 온 소식도 여기서 본다. 전에 안을 읽어
            본 폴더(거기 든 것의 기록이 있다)가 갑자기 거절하는 것도 같다 — 지웠다가 되살리며 이름을 바꾸면
            마지막 소식만 남아 지웠던 것이 보이지 않는다(2026-12-31 검토에서 재현).

            **폴더 안의 것을 하나 지워도 그 폴더의 소식이 온다**(실측). 그래서 제자리 폴더의 소식은 그 폴더
            자신을 못 읽었거나, 지워졌다던 것이 그 목록에 살아 있을 때만 되살린 것으로 본다. 가리지 않던
            구현은 볼 권한이 없는 하위 폴더 옆에서 지운 것을 하나하나 전부 물었다(같은 날 검토에서 재현)."""
            old, ids = path_key(known.get(top) or ""), {rf.id for rf, _at in got.rows}
            if (old == path_key(rel) and (top in got.holes or not was_dead.isdisjoint(ids))) or (
                    old and now_at.get(old, top) != top):
                return set(got.holes)
            names = {rf.id: path_key(at).rpartition("/")[2] for rf, at in got.rows}
            return {f for f in got.holes if f in was_dead or (
                path_key(known.get(f) or "") in read_before
                and (f == top or f in last_of or f not in shut_already)) or (
                f != top and f in last_of
                and path_key(known.get(f) or "").rpartition("/")[2] == names.get(f))}

        for n in range(len(feed) - 1, -1, -1):
            ci = feed[n]
            rel = rel_from_remote(ci.full_path or "", self.prefix)
            if (last_of[ci.file_id] != n or ci.is_deleted or ci.file_id in spot
                    or ci.file_type != "folder" or not rel):
                continue
            got = web.subtree(ci.file_id, rel, on_item)
            self._note_listing(view, ci.file_id, rel, got, news=n,
                               back=_maybe_back(ci.file_id, rel, got) if got.holes else ())
            relisted |= got.inner
            for rf, at in got.rows:
                was = spot.get(rf.id)
                # 이미 본 폴더가 이 폴더 안에 있으면 그 안의 것까지 여기 것이다
                if was is None or feed[was[0]].file_id in got.inner:
                    spot[rf.id] = (n, rf, at)
        # 목록은 소식을 다 받은 **뒤에** 읽었다. 지워졌다는 소식이 있어도 거기 보이면 그 뒤에 되살린 것이다 —
        # 폴더를 되살리면 소식은 폴더 하나뿐일 수 있다. 소식을 믿던 구현은 되살린 폴더의 파일을 전부 이 PC 의
        # 휴지통에 보냈고, 커서가 지나가 다시 오지도 않았다(2026-12-31 검토에서 재현).
        dead -= spot.keys()
        def _spot(n: int, rf: RemoteFile, at: str) -> tuple[int, RemoteFile, str]:
            """바깥 폴더의 목록이 안쪽 폴더까지만 읽고 끊겼으면, 안쪽의 것은 따로 읽어 둔 목록에만 있다.
            안쪽 폴더를 따라 옮겨 놓는다 — 버리면 거기로 옮겨 온 파일이 옛 폴더와 함께 휴지통에 간다
            (2026-12-31 무작위 검사에서 재현)."""
            while (host := feed[n].file_id) in spot:        # 바깥일수록 앞의 소식이라 끝난다
                own = rel_from_remote(feed[n].full_path or "", self.prefix)
                n, _, up = spot[host]
                at = up + at[len(own):]
            return n, rf, at

        below: dict[int, list[tuple[RemoteFile, str]]] = {}
        placed: dict[str, str] = {}                         # 이번에 본 폴더의 자리 → id
        for n, rf, at in sorted((_spot(*x) for x in spot.values()),
                                key=lambda x: (x[2].count("/"), x[2])):
            below.setdefault(n, []).append((rf, at))
            if rf.is_dir:
                placed[path_key(at)] = rf.id
        for n, ci in enumerate(feed):
            if (last_of[ci.file_id] == n and ci.file_id not in spot and not ci.is_deleted
                    and ci.file_type == "folder"
                    and (rel := rel_from_remote(ci.full_path or "", self.prefix))):
                placed.setdefault(path_key(rel), ci.file_id)
                view.subtrees_relisted += 1

        at_key = {path_key(rel): fid for fid, rel in known.items()}
        placed.update({path_key(item[1]): item[0] for item in revisit})
        unsettled = last_of.keys() | spot.keys() | away | {item[0] for item in revisit}

        def _sure(key: str) -> bool:
            """담고 있는 폴더가 전부, 이번에 아무 일도 없던 **아는** 폴더인가."""
            parts = key.split("/")
            return all(at_key.get(up) and at_key[up] not in unsettled
                       and placed.get(up, at_key[up]) == at_key[up]
                       for up in ("/".join(parts[:i]) for i in range(1, len(parts))))

        def _entry(rf: RemoteFile, rel: str) -> RemoteEntry:
            """목록에는 해시가 없다. 같은 판을 이번 변경에서 봤으면 그 값을 쓴다."""
            e, ci = RemoteEntry.from_remote_file(rf, rel), content.get(rf.id)
            return replace(e, md5=ci.md5) if ci is not None and not e.md5 \
                and ci.version == e.version else e

        # 제외한 폴더 안의 것은 기록이 없어 늘 '모르는 폴더'다. 뒤에 바뀐 폴더가 없으면 묻지 않는다.
        last_folder = max((n for n, ci in enumerate(feed) if ci.file_type == "folder"), default=-1)
        doubts: list[tuple[RemoteEntry, list[tuple[RemoteFile, str]], bool]] = []
        for n, ci in enumerate(feed):
            if last_of[ci.file_id] != n or ci.file_id in spot:
                continue
            if ci.is_deleted and ci.file_id in away and ci.file_id in known \
                    and self._still_outside(view, ci.file_id, ci.file_type, web, told):
                self._note_away(view, ci.file_id, path_key(known[ci.file_id]))
                continue
            if ci.is_deleted:
                view.told_gone[ci.file_id] = n
                if ci.file_type != "file":
                    view.dead_folders.add(ci.file_id)
                self._absorb_deleted(view, ci, known)
                continue
            rel = rel_from_remote(ci.full_path or "", self.prefix)
            if not rel:
                # 접두 밖이다. 원래 우리 것이던 파일이 밖으로 나갔다면 '범위 이탈'로 보고만 한다.
                # 삭제로 단정하지 않는다 — 사용자는 지운 적이 없다(규약_M2 I2).
                if prev := known.get(ci.file_id or ""):
                    self._note_away(view, ci.file_id, path_key(prev))
                continue
            entry = RemoteEntry.from_change(ci, rel)
            if not _sure(entry.rel_path_key) and not (
                    n > last_folder and not view.changes_cut
                    and self.exclude and matches_any(rel, self.exclude)):
                ups = _ups(entry.rel_path_key, at_key)
                doubts.append((entry, below.get(n, []),
                               any(up in dead and last_of[up] > n for up in ups)))
                continue
            self._absorb_entry(view, entry, seen, bad_dirs)
            for rf, at in below.get(n, ()):
                self._absorb_entry(view, _entry(rf, at), seen, bad_dirs)
        self._settle(view, doubts, known, _entry, away, seen, bad_dirs, web,
                     {path_key(item[1]): item[0] for item in revisit})

    def _settle(self, view: RemoteView,
                doubts: list[tuple[RemoteEntry, list[tuple[RemoteFile, str]], bool]],
                known: dict[str, str], as_entry: Callable[[RemoteFile, str], RemoteEntry],
                away: set[str], seen: dict[str, str], bad_dirs: set[str], web: _Web,
                waiting: dict[str, str]) -> None:
        """소식은 있는데 지금 자리를 모르는 것 — 직접 찾아본다(_Web.find).

        못 찾았다고 지워진 것은 아니다. 그렇게 치는 것은 둘뿐이다. 바뀐 폴더의 목록을 하나도 빠짐없이
        읽었고 거기에도 그 자리에도 없는데, 기록에도 **바로 그 자리**이거나 그 자리의 폴더가 **그 뒤에**
        지워졌다(doubts 의 셋째 값). 담고 있던 폴더와 함께 간 것이다(폴더의 삭제는 소식 하나로만 올 수
        있다). 나머지는 모르는 것이라 다음 실행이 다시 보게
        남긴다(unrevisited) — 버리면 새 파일은 영영 오지 않고, 기록에 있는 것은 옛 폴더와 함께
        휴지통에 간다.
        """
        at_key = {path_key(rel): fid for fid, rel in known.items()}
        # 지금 그 이름을 쓰는 폴더 — 이번에 본 것이 먼저다. 기록만 보던 구현은 옛 이름을 이어받은 새 폴더 안의
        # 것을 옛 폴더에 있다고 적어, 옛 폴더가 지워지자 살아 있는 파일을 지웠다(2026-12-31 검토에서 재현).
        now_key = {**at_key, **waiting,
                   **{path_key(at): r.id for _e, rows, _s in doubts for r, at in rows if r.is_dir},
                   **{e.rel_path_key: e.file_id for e, _r, _s in doubts if e.is_dir}}

        def _home(fid: str) -> str:
            return path_key(known.get(fid) or "")

        def _with_guests(e: RemoteEntry, rows: list[tuple[RemoteFile, str]],
                         was: str) -> list[RemoteEntry]:
            """자기와, 폴더 하나로는 대신하지 못하는 것 — 다른 데 기록돼 있는데 그 안으로 옮겨 온 것과, 이
            폴더와 그것 **사이의** 폴더가 지워진 것. 안의 폴더를 새로 만들어 갈아 끼운 것이다. 적지 않으면
            목록에서 살아 있는 것을 보고도 옛 폴더와 함께 이 PC 의 휴지통에 보낸다(2026-12-31 재현). 이 폴더의
            위쪽이 지워진 것은 상관없다 — 안의 것을 하나하나 적으면 나중에 폴더가 지워져도 사본이 남는다."""
            home = _home(e.file_id)
            above = {e.file_id, *_ups(home, at_key)}
            return [e] + [as_entry(r, e.rel_path + at[len(was):]) for r, at in rows
                          if _home(r.id) and (not _home(r.id).startswith(home + "/") or any(
                              up in view.gone_ids and up not in above for up in _ups(_home(r.id), at_key)))]

        def _later(items: list[RemoteEntry]) -> None:
            view.unrevisited += [(x.file_id, x.rel_path) + (
                (x.version, x.md5) if x.md5 and x.version and not x.is_dir else ()) for x in items]

        def _wait(items: list[RemoteEntry], unseen: bool) -> None:
            """못 본 것을 적어 둔다. 소식의 경로는 낡았을 수 있어 담은 폴더의 지금 자리로 고쳐 적는다(그 자리에
            지금 다른 폴더가 있으면 어느 쪽인지 모르니 그대로 둔다). 볼 수 없는 것(unseen)이 이 PC 가 받지
            않는 자리에 있으면 밖으로 간 것이다 — 거기는 기록에 없는 자리라, 기다리는 것으로 적으면 그 폴더가 또 옮겨 갈 때 따라갈 길이
            없다(2026-12-31 검토에서 재현 — 볼 수 없는 폴더째 두 번 옮겨진 살아 있는 파일을 지웠다)."""
            for x in items:
                up = view.entries.get(x.rel_path_key.rpartition("/")[0])
                at = x.rel_path if up is not None and up.is_dir else self._followed(
                    view, x.rel_path, now_key)
                if unseen and _home(x.file_id) and (at is None or not self._takes(at)):
                    self._note_away(view, x.file_id, _home(x.file_id))
                else:
                    _later([replace(x, rel_path=at or x.rel_path)])

        for e, rows, sunk in sorted(doubts, key=lambda x: (x[0].rel_path_key.count("/"),
                                                     x[0].rel_path_key)):
            found, rf, up = web.find(e.file_id, e.rel_path)
            if found == "here":
                here = as_entry(rf, to_nfc(join_remote(up, rf.name).lstrip("/")))
                if self._takes(here.rel_path) and self._strangers(view, web, up, at_key, waiting):
                    # 폴더의 소식이 아직 안 왔다 — 함께 놓는다(_strangers)
                    _later(_with_guests(here, rows, e.rel_path))
                    continue
                self._absorb_entry(view, here, seen, bad_dirs)
                for r, at in rows:
                    self._absorb_entry(view, as_entry(r, here.rel_path + at[len(e.rel_path):]),
                                       seen, bad_dirs)
                continue
            mine = _with_guests(e, rows, e.rel_path)
            unsure = view.may_hide(_ups(e.rel_path_key, at_key) + _ups(_home(e.file_id), at_key))
            if found == "out":
                for x in mine:
                    if _home(x.file_id):
                        self._note_away(view, x.file_id, _home(x.file_id))
                continue
            if found == "none" and not unsure and sunk:
                for x in mine:
                    self._note_gone(view, x.file_id, _home(x.file_id))
                continue
            if found == "none" and not unsure and _home(e.file_id) == e.rel_path_key:
                if set(_ups(e.rel_path_key, at_key)) & (away | view.away_ids):
                    continue                    # 폴더째 밖으로 갔다 — 폴더 하나만 적는다
                for fid, key in [(e.file_id, e.rel_path_key)] + [
                        (r.id, path_key(at)) for r, at in rows if _home(r.id) == path_key(at)]:
                    self._note_gone(view, fid, key)
                continue
            _wait(mine, found in ("denied", "unknown"))

    @staticmethod
    def _note_gone(view: RemoteView, fid: str, key: str) -> None:
        """기록에 key 로 있는 항목이 담고 있던 폴더와 함께 지워졌다."""
        if key:
            view.gone_ids.add(fid)
            if key not in view.entries:
                view.deleted_keys.add(key)

    @staticmethod
    def _followed(view: RemoteView, rel: str, at_key: dict[str, str],
                  dead: Iterable[str] = ()) -> str | None:
        """전에 본 자리를, 담은 폴더를 따라 지금 자리로 고친다. 그 폴더가 밖으로(또는 이 PC 가 받지 않는
        데로) 갔으면 None. at_key 는 그 자리들의 폴더 id 다.

        옛 자리로 적어 두던 구현은, 못 읽는 폴더의 위쪽 이름이 한 번 바뀐 뒤로는 그 폴더가 밖으로 나가도
        함께 나간 줄 몰랐다 — 살아 있는 파일이 이 PC 의 휴지통에 갔다(2026-12-31 검토에서 재현)."""
        parts, places = rel.split("/"), view.folder_places()
        for i in range(len(parts) - 1, 0, -1):
            up = at_key.get(path_key("/".join(parts[:i])))
            if up is None:
                continue
            if up in view.gone_ids or up in dead:
                break
            if up in places:
                return "/".join([view.entries[places[up]].rel_path, *parts[i:]])
            if up in view.away_ids or any(h[1] == up and h[3] in ("unsyncable", "excluded")
                                          for h in view.hidden):
                return None
        return rel

    def _takes(self, rel: str) -> bool:
        """이 PC 가 받는 자리인가 — 제외했거나 담을 수 없는 이름이 끼어 있지 않다."""
        return not (self.exclude and matches_any(rel, self.exclude)) \
            and not any(map(name_issue, rel.split("/")))

    @staticmethod
    def _strangers(view: RemoteView, web: _Web, up: str, at_key: dict[str, str],
                   waiting: dict[str, str]) -> list[tuple[RemoteFile, str]]:
        """up 까지의 폴더 가운데, 이번 뷰와 기록이 **거기 있다고 알지 못하는** 것의 (항목, 경로).

        변경을 다 읽은 뒤에 폴더의 이름이 바뀌면, 목록은 새 이름을 보여 주는데 뷰와 기록은 옛 이름이다.
        안의 것만 새 이름에 놓으면 기록 없는 폴더가 이 PC 에 생기고, 그 폴더가 나중에 지워지면 '이 PC 에
        새로 생긴 폴더'로 읽혀 두레이에 되살아난다(2026-12-31 무작위 검사에서 재현). waiting 은 지난
        실행이 적어 둔 (자리 → id) — 폴더는 맨 위 하나만 적으므로, 그 안의 것도 이번에 놓인다.

        두레이에는 이름이 대소문자·정규화만 다른 폴더가 나란히 있을 수 있고 이 PC 에는 하나로 있다. 아는
        쪽이 거기 그대로 있으면 다른 쪽도 낯선 폴더가 아니다 — 낯설다고 보던 구현은 그 안의 것을 실행마다
        '아직 확인하지 못했다'고 적어, 그것을 담은 폴더를 영영 지우지 못했다(같은 날 검토에서 재현)."""
        places = view.folder_places()
        out, noted, holder = [], False, web.root_id
        for rf, at in web.trail(up) or ():
            key, seen_here = path_key(at), view.entries.get(path_key(at))
            noted = noted or waiting.get(key) == rf.id
            known_here = seen_here.file_id if seen_here is not None else at_key.get(key)
            same_name = {c.id for c in web.children(holder) or ()
                         if c.is_dir and path_key(to_nfc(c.name)) == key.rpartition("/")[2]}
            holder = rf.id
            if (seen_here is not None and seen_here.file_id == rf.id) or (
                    known_here != rf.id and known_here in same_name):
                continue
            if seen_here is not None or places.get(rf.id, key) != key or not (
                    noted or at_key.get(key) == rf.id):
                out.append((rf, at))
        return out

    def _absorb(self, view: RemoteView, rf: RemoteFile, rel: str,
                seen: dict[str, str], bad_dirs: set[str]) -> None:
        self._absorb_entry(view, RemoteEntry.from_remote_file(rf, rel), seen, bad_dirs)

    def _absorb_entry(self, view: RemoteView, entry: RemoteEntry,
                      seen: dict[str, str], bad_dirs: set[str]) -> None:
        key = entry.rel_path_key
        rel = entry.rel_path

        prev = seen.get(key)
        if prev is not None and prev != rel:
            # 대소문자/정규화만 다른 이름은 Windows에 함께 저장할 수 없다.
            view.collisions.append(f"{rel}  (이미 {prev})")
            view.hidden.append((key, entry.file_id, str(entry.version), "collision"))
            return
        seen[key] = rel

        if self.exclude and matches_any(rel, self.exclude):
            view.hidden.append((key, entry.file_id, str(entry.version), "excluded"))
            return

        # 델타에는 고친 파일 하나만 온다 — 담고 있는 폴더의 이름은 여기서 직접 본다. 그냥 두면 받을 수
        # 없는 것을 실행마다 받으려다 실패한다.
        parent_key = key.rpartition("/")[0]
        if parent_key and (parent_key in bad_dirs or any(map(name_issue, rel.split("/")[:-1]))):
            if entry.is_dir:
                bad_dirs.add(key)
            view.unsyncable.append((rel, "상위 폴더가 Windows에 저장 불가"))
            view.hidden.append((key, entry.file_id, str(entry.version), "unsyncable"))
            return
        issue = name_issue(entry.server_name or rel.rpartition("/")[2])
        if issue:
            if entry.is_dir:
                bad_dirs.add(key)
            view.unsyncable.append((rel, issue))
            view.hidden.append((key, entry.file_id, str(entry.version), "unsyncable"))
            return

        # 같은 키를 델타에서 두 번 보면 나중 것이 최신이다(항목은 revision 오름차순).
        # 다른 file_id 가 같은 이름으로 겹치면(NFC 로 같아지는 이름 등) 앞의 것이 조용히
        # 가려진다 — 판단은 지금처럼 두되, 가려진 사실은 남긴다.
        old = view.entries.get(key)
        if old is not None and old.file_id and old.file_id != entry.file_id:
            view.hidden.append((key, old.file_id, str(old.version), "shadowed"))
        if not view.is_complete and not entry.is_dir:
            # 읽는 사이 옮겨진 파일을 두 자리에서 봤다. 둘 다 두면 두 벌을 받고, 하나는 두레이에
            # 없는 채로 남는다. 나중에 본 것이 지금 자리다.
            was = view.seen_at.get(entry.file_id, key)
            if was != key and (e := view.entries.get(was)) is not None and e.file_id == entry.file_id:
                del view.entries[was]
                seen.pop(was, None)
            view.seen_at[entry.file_id] = key
        view.entries[key] = entry
        view.gone_ids.discard(entry.file_id)        # 지웠다가 되살린 것
        view.away_ids.discard(entry.file_id)        # 밖으로 옮겼다가 되돌린 것
        view.deleted_keys.discard(key)
        view.moved_out_keys.discard(key)

    def _absorb_deleted(self, view: RemoteView, ci: ChangeItem,
                        known: dict[str, str]) -> None:
        """deleted 항목 반영. **미지 id는 무시한다**(B3 — 정상 동작).

        deleted 는 id 만 온다. 기록에 적힌 자리로 풀면 그 자리에 **이미 다른 것이 와 있을 수
        있다** — 편집기의 안전 저장(옛 파일을 비켜 두고 → 그 이름으로 새로 쓰고 → 비켜 둔 것을
        지운다)은 새 파일이 먼저, 삭제가 나중에 온다. 그것까지 빼면 로컬 파일은 지워지고 새
        파일은 전체 순회 전까지 오지 않았다(2026-12-30 재현).
        """
        rel = known.get(ci.file_id or "")
        if not rel:
            return
        key = path_key(rel)
        view.gone_ids.add(ci.file_id or "")
        view.away_ids.discard(ci.file_id or "")
        here = view.entries.get(key)
        if here is not None and here.file_id != ci.file_id:
            if here.file_id in known:
                return              # 다른 자리에서 옮겨 온 것 — 옛것부터 비우고 옮긴다(differ)
            if here.is_dir == (ci.file_type == "folder"):
                return              # 새로 만든 것 — 삭제가 먼저 왔을 때와 같게, 내용이 바뀐 자리로 본다
            # 종류가 다른 새것이다. 옛것이 있는 동안은 놓을 수 없으니 이번에는 삭제만 반영하고,
            # 온 것은 (안의 것까지) 다음 실행에서 다시 본다.
            view.unrevisited.append((here.file_id, here.rel_path))
            if here.is_dir:
                for k in [k for k in view.entries if k.startswith(key + "/")]:
                    del view.entries[k]
        view.deleted_keys.add(key)
        view.entries.pop(key, None)

    def carry_deleted(self, view: RemoteView, file_ids: Iterable[str], base: dict,
                      away: Iterable[str] = (), maybe_in: dict[str, dict[str, int]] | None = None,
                      gone: Iterable[str] = ()) -> tuple[set[str], set[str]]:
        """지난 실행이 **보고도 로컬에서 못 지운** 원격 삭제를 이번 델타 뷰에 되살린다.

        changes 의 deleted 는 한 번만 온다. 삭제를 미루면서 커서를 전진시키면 다음 델타는
        그 항목을 '변경 없음'으로 읽고, 그 파일은 로컬에 영영 남는다 — 미룬 것이 아니라
        잊은 것이 된다(2026-12-30 재현: 무인 임계로 미룬 6건이 다음 실행부터 0건).
        그래서 호출측이 file_id 를 적어 두었다가 여기로 다시 넘긴다.

        미룬 동안 사람이 두레이 웹에서 **되살렸을 수 있다**(지우지 말라는 가장 자연스러운
        답이 그것이다). 그래서 부모 폴더의 목록을 다시 보고, 살아 있으면 삭제로 치지 않는다.
        개별 메타가 아니라 목록을 보는 이유: 휴지통에 든 파일의 메타가 어떻게 오는지는
        실측한 적이 없고, 목록에 휴지통 항목이 안 나오는 것은 전체 순회가 이미 기대는 사실이다.
        목록을 못 읽으면 지난 관측(삭제됨)은 유지하되 **묻지 않고 지우지는 말라고** 알린다
        (view.doubtful) — 확인하지 못한 것을 근거로 지우지 않는다(I1).

        **id 만 견주지 않는다.** 되살리는 대신 같은 이름으로 다시 올리거나 폴더를 다시 만들면
        id 가 새것이다. 옛 id 가 목록에 없다는 이유로 지우면 그 자리에 살아 있는 파일을
        지우고, 커서는 이미 지나가 다시 받지도 않는다(2026-12-30 재검토에서 재현).

        **그 자리에 다른 항목이 옮겨 와 있어도 옛것은 지워진 채다.** 이 PC 가 다른 자리의 것으로
        아는 id 가 그 이름을 쓰고 있으면, 되살아난 것도 다시 올린 것도 아니다(지우고 다른
        폴더를 그 이름으로 바꿨다). 그때 '살아 있음'으로 읽으면 옛것이 로컬에 남아 개명이
        영영 막힌다. 이 경우 view.gone_ids 에만 적고 자리는 건드리지 않는다. 담고 있던 폴더가
        옮겨 간 경우도 같다(folder_left) — 새 자리에 같은 이름의 새것이 있어도 옛것은 지워졌다.

        **어디 있는지 찾는 중인 것(view.unrevisited)은 지워진 것이 아니다.** 지워졌다는 소식 뒤에 다시
        소식이 온 것이다. 그것과 그 폴더 안의 것은 적어 둔 채로 기다린다. 목록을 못 읽은 폴더가 있을 때도
        그 폴더에 들어 있던 것만이다.

        **되살린 폴더를 아직 못 읽었으면 그 안에 있을 수 있다**(_may_be_back). maybe_in 은 지난 실행이 적어
        둔 view.maybe_in, gone 은 지워졌는데 기록이 이미 없는 폴더의 id 다(META_GONE_FOLDERS).

        **모르는 것은 끝없이 미루지 않고 묻는다.** 못 읽는 폴더가 영영 그대로일 수 있다. 말없이 미루기만
        하던 구현은 상관없는 폴더 하나가 다른 삭제를 전부 막았고, 사람이 '예'라고 해도 지우지 않았고, 창은
        물을 것이 없다며 조용해졌다(2026-12-31 검토에서 재현). 여기서 고친 것도 REFUSED_RUNS 번까지만
        기다렸다 올린다 — 같은 문서가 둘이 되는 것이 영영 안 올라가는 것보다 낫다.

        **되살려서 폴더째 동기화 범위 밖으로 옮겼을 수도 있다.** 소식은 폴더 하나뿐이라, 안의 것은
        기록에 적힌 그 폴더의 목록으로 본다 — 그 이름에는 이미 다른 폴더가 와 있을 수 있다.

        base 는 path_key → FileRecord, away 는 밖에 있다고 적어 둔 id. 전체 뷰는 부재가 곧 삭제라,
        폴더째 밖으로 간 것과 적어 둔 짝만 본다(_restored_outside).
        반환: (변경을 다 읽지 못해 이번에는 묻지도 말아야 할 키, 되살아난 것이 확인된 file_id).
        """
        alive_now = view.alive_ids()
        outside = (view.away_ids | set(away)) - alive_now - view.gone_ids
        tops = {key for key, rec in base.items() if rec.file_id in outside}
        by_id = {rec.file_id: key for key, rec in base.items() if rec.file_id}

        def _inside(key: str, tops: set[str]) -> bool:
            parts = key.split("/")
            return any("/".join(parts[:i]) in tops for i in range(1, len(parts)))

        def _went_with(key: str) -> bool:
            """지워진 폴더 안의 것인가. 그 폴더보다 먼저 밖으로 간 폴더를 만나면 아니다 — 거기 그대로 있다
            (2026-12-31 검토에서 재현 — 안의 폴더를 밖으로 옮긴 뒤 원래 폴더를 지웠을 때)."""
            while key := key.rpartition("/")[0]:
                if key in tops or key in view.deleted_keys:
                    return key not in tops
            return False

        # 이번에 지워졌다고 들은 것도, 담은 폴더가 지금 밖에 있으면 그 폴더의 목록으로 본다. 지웠다가
        # 되살려 밖으로 옮긴 것이면 소식은 폴더 하나뿐이다(2026-12-31 검토에서 재현, 0.3.7 도 같다).
        file_ids = [f for f in dict.fromkeys([*file_ids, *sorted(
            f for f in view.gone_ids if f in by_id and _inside(by_id[f], tops))]) if f not in outside]
        before = maybe_in or {}
        pairs, unverified, restored = self._may_be_back(view, file_ids, base, by_id, alive_now, before,
                                                         gone)
        file_ids = [f for f in file_ids if f not in restored]

        def _doubt(fid: str, folders: Iterable[str]) -> None:
            for f in folders:
                pairs.setdefault(fid, {})[f] = before.get(fid, {}).get(f, 0) + 1

        def _done() -> tuple[set[str], set[str]]:
            view.gone_ids -= restored
            view.deleted_keys -= {by_id[f] for f in restored if f in by_id}
            view.maybe_in = {f: w for f, w in pairs.items() if f not in restored}
            view.doubtful = {by_id[f]: set(w) for f, w in view.maybe_in.items()}
            view.unverified = unverified | {by_id[f] for f, w in view.maybe_in.items()
                                            if min(w.values()) <= REFUSED_RUNS}
            return unverified, restored

        if view.is_complete:
            blind, back = self._restored_outside(file_ids, base, tops)
            for fid, folder in blind.items():
                _doubt(fid, [folder])
            restored |= back
            return _done()
        places = view.folder_places()

        def _moved_in(key: str, fid: str, is_dir: bool) -> bool:
            """그 자리의 fid 가 옛것을 **다시 올린 것이 아닌가** — 이 PC 가 다른 자리의 것으로 아는
            항목이거나, 종류(파일·폴더)가 다르다."""
            return by_id.get(fid, key) != key or is_dir != bool(base[key].is_dir)

        todo = [(by_id[f], f) for f in file_ids
                if f in by_id and f not in alive_now
                and (not view.observed(by_id[f]) or view.folder_left(by_id[f], base, places)
                     or _inside(by_id[f], tops) or (
                    (e := view.entries.get(by_id[f])) is not None
                    and _moved_in(by_id[f], e.file_id, e.is_dir)))]
        listed: dict[str, dict[str, tuple[str, bool]] | None] = {}  # 폴더 id → {이름 키: (id, 폴더?)}
        live_id: dict[str, str] = {}                       # 살아 있음을 본 자리 → 지금 id

        waits = {item[0] for item in view.unrevisited}
        for key, fid in sorted(todo, key=lambda t: (t[0].count("/"), t[0])):
            ups = _holders(key, base)
            if fid in waits or not waits.isdisjoint(ups):
                unverified.add(key)
                continue
            if view.changes_cut:            # 되살려 다른 데로 옮겼다는 소식이 아직 남았다
                unverified.add(key)
            # 그것을 담았던 폴더의 목록을 못 읽었다 — 거기 살아 있을 수 있다
            _doubt(fid, view.half_read.intersection(ups))
            # 폴더가 되살아났다고 안의 것까지 되살아난 것은 아니다(먼저 따로 지운 파일은 휴지통에
            # 남는다) — 그 폴더의 목록으로 하나씩 본다. 지워진 폴더 안의 것은 볼 목록이 없다.
            if not _went_with(key):
                parent_key = key.rpartition("/")[0]
                # 폴더가 옮겨 갔으면 그 폴더의 목록을 본다
                left = view.folder_left(key, base, places) or _inside(key, tops)
                parent = (None if left else view.entries.get(parent_key)) or base.get(parent_key)
                pid = self.root_id if not parent_key else (
                    live_id.get(parent_key) or (parent.file_id if parent else ""))
                if pid and pid not in listed:
                    try:
                        listed[pid] = {path_key(to_nfc(c.name)): (c.id, c.is_dir) for c in
                                       self.drive.iter_children(self.drive_id, pid)
                                       if c.sub_type != "trash"}
                    except DoorayApiError as exc:
                        self.log.info("되살아났는지 확인 실패(삭제된 것으로 유지) %s: %s", key, exc)
                        listed[pid] = None
                here = listed.get(pid) or {}
                same_name, its_dir = here.get(key.rpartition("/")[2]) or ("", False)
                present = any(i == fid for i, _d in here.values())
                if same_name and not present and (left or _moved_in(key, same_name, its_dir)):
                    # 옮겨 간 폴더 안에 같은 이름의 새것이 있는 경우도 여기다 — 새것은 새 자리의
                    # 것이고, 옛것은 아직 옛 자리에 남아 옮겨 올 자리를 막을 수 있다.
                    view.gone_ids.add(fid)
                    live_id[key] = same_name        # 안의 것은 옮겨 온 폴더의 목록으로 본다
                    continue
                if same_name or present:
                    self.log.info("원격에 살아 있어 삭제 대기에서 뺌: %s", key)
                    live_id[key] = same_name or fid
                    restored.add(fid)
                    view.deleted_keys.discard(key)  # 폴더면 안의 것도 그 목록으로 본다
                    unverified.discard(key)         # 살아 있는 것을 봤다 — 고친 것을 올려도 된다
                    continue
                if pid and listed[pid] is None:
                    _doubt(fid, [pid])
            if key in view.entries and not view.folder_left(key, base, places):
                continue            # 옮겨 온 것이 보이는데 목록에는 없다 — 다음 실행에서 다시 본다
            view.gone_ids.add(fid)
            if key in view.entries:
                continue            # 그 자리에 새 폴더의 것이 있다 — 옛것은 폴더와 함께 정리한다
            view.deleted_keys.add(key)
        return _done()

    def _may_be_back(self, view: RemoteView, undone: list[str], base: dict, by_id: dict[str, str],
                     alive: set[str], maybe_in: dict[str, dict[str, int]], gone: Iterable[str] = (),
                     ) -> tuple[dict[str, dict[str, int]], set[str], set[str]]:
        """지워진 줄 아는 것 가운데, **그 뒤에** 소식이 온 폴더 안에 되살아나 있을 수 있는 것.

        폴더를 되살리면 소식은 폴더 하나뿐일 수 있다. 그 목록을 못 읽으면 안에 무엇이 돌아왔는지 모른다.
        지우기 전에 다른 데로 옮겨 둔 것이면 기록에 적힌 폴더를 봐도 없다 — 그것을 지워진 것으로 읽어,
        살아 있는 파일을 묻지 않고 이 PC 의 휴지통에 보냈다(2026-12-31 검토에서 재현). 그래서 **어느 폴더를
        기다리는지** 짝지어 적어 다음 실행으로 넘긴다(view.maybe_in).

        잠깐의 실패이거나, 되살린 것일 수 있는 폴더(지워졌던 것을 아는 폴더, 이름도 자리도 그대로인데 소식이
        온 폴더, 그것을 담았던 폴더)일 때만 짝짓는다. 볼 권한이 없는 폴더의 이름이 바뀔 때마다 상관없는
        삭제를 물을 까닭은 없다.

        기다리던 폴더를 읽었더니 **거기 있는데 이 PC 가 받는 자리가 아니면** 밖으로 옮겨진 것이다
        (view.away_ids). 짝으로 남겨 두던 구현은 실행마다 그 폴더를 통째로 다시 읽었고, 전체 순회는 짝을
        잊고 그 사본을 휴지통에 보냈다(같은 날 검토에서 재현).

        반환: (짝, 변경을 다 읽지 못해 모르는 키, 살아 있는 것을 확인한 file_id)."""
        web = self._web if self._web is not None and not view.is_complete else _Web(
            self.drive, self.drive_id, self.root_id, self.prefix, self.log, DEFAULT_PROBE_BUDGET)
        dead, waits = {*undone, *gone}, {item[0] for item in view.unrevisited}
        pairs: dict[str, dict[str, int]] = {}
        unsure: set[str] = set()
        found: set[str] = set()
        places = {fid: base[key].rel_path for fid, key in by_id.items()}
        below: dict[str, tuple[dict[str, str], set[str]]] = {}      # 폴더 → ({안의 id: 자리}, 못 읽은 폴더)
        spots: dict[str, tuple[str, str]] = {}                      # 폴더 → (_Web.find 의 판단, 자리)

        def _still_blind(folder: str, fid: str) -> set[str]:
            """그 폴더에서 아직 못 읽은 자리들. 다 읽었으면 빈 집합 — 거기서 fid 를 봤으면 found 에 적는다."""
            if folder == self.root_id or folder in view.listed or (
                    view.is_complete and folder in alive):
                return set()                            # 다 봤는데 없었다(맨 위는 옛 자리를 볼 때 본다)
            if folder in view.half_read or folder in waits:
                return {folder}
            if folder in view.gone_ids or folder in view.told_gone or (
                    folder in dead and folder not in alive):
                return set()                            # 다시 지워졌다 — 함께 간 것이다
            if folder not in below:                     # 이 PC 가 받지 않는 자리의 폴더다
                got = web.subtree(folder, "")
                below[folder] = {rf.id: at for rf, at in got.rows}, set(got.holes)
            rows, holes = below[folder]
            if fid not in rows:
                return holes
            if folder not in spots:
                what, rf, up = web.find(folder, places.get(folder, ""))
                spots[folder] = what, (join_remote(up, rf.name) if rf is not None else "")
            what, at = spots[folder]
            if what in ("none", "lost"):
                return set()                            # 폴더째 휴지통에 있다
            at = to_nfc(join_remote(at, rows[fid]).lstrip("/"))
            if what == "out" or (what == "here" and not self._takes(at)):
                self._note_away(view, fid, by_id[fid])
                found.add(fid)
                return set()
            if what == "here" and path_key(at) == by_id[fid]:
                return set()                            # 옛 자리 그대로다 — 부르는 쪽이 거기를 본다
            if what == "here":
                view.unrevisited.append((fid, at))      # 받는 자리다 — 다음 실행이 놓는다
            return {folder}

        for fid in dict.fromkeys([*undone, *view.told_gone]):
            if fid not in by_id or fid in alive:
                continue
            heard = view.told_gone.get(fid, -1)         # 앞 실행이 이미 본 것은 모든 소식보다 먼저다
            was = maybe_in.get(fid) or {}
            keep: set[str] = set()
            for folder in was:
                keep |= _still_blind(folder, fid)
            if fid in found:
                continue
            held_by = _holders(by_id[fid], base)
            keep |= {f for f, news in view.unread_news.items() if f != fid and any(
                n > heard and (back or f in dead or top in dead or f in held_by)
                for n, back, top in news)}
            if keep:
                # 못 읽는 자리가 그 안의 폴더로 좁혀져도 기다린 횟수는 잇는다
                waited = max(was.values(), default=0)
                pairs[fid] = {f: was.get(f, 0 if f in view.unread_news else waited) + 1 for f in keep}
            if view.changes_cut:
                unsure.add(by_id[fid])
        return pairs, unsure, found

    def note_moved_out(self, view: RemoteView, cursor: Cursor, known: dict[str, str],
                       waiting: Iterable[tuple] = (), max_items: int = 20_000, *,
                       away: Iterable[str] = (), told: dict[str, list] | None = None,
                       on_item: Callable[[str], None] | None = None) -> bool:
        """지난 실행 뒤에 동기화 범위 밖으로 옮겨진 것을 전체 뷰에 적는다.

        전체 순회는 커서를 끝으로 옮기므로 그 사이의 변경을 하나도 읽지 않는다. 목록에 없는
        까닭이 '밖으로 옮겨서'인 것까지 지워진 것으로 읽는다. 밖에 있던 것이 지워졌다는 소식도
        여기서만 온다 — 놓치면 '밖에 있다'고 적힌 채 영영 남는다. 끝까지 읽었으면 True. 못 읽었으면
        '목록에 없다'가 지워진 것인지 옮긴 것인지 모르므로, 부르는 쪽이 묻지 않고 지우면 안 된다.

        폴더가 나가면 소식은 폴더 하나뿐이다. 나가기 전에 그 안으로 옮긴 것(아직 못 옮기고
        기다리는 waiting 포함)은 범위 안에서 움직인 것이 마지막 소식인데 목록에는 없다. 그런 것만
        하나씩 물어 밖에 있으면 적는다(2026-12-30 재현 — 옮겨 넣은 파일만 휴지통에 갔다). away 는 전부터
        밖에 있다고 적어 둔 id, told 는 그 가운데 지워졌다고 들었지만 확인하지 못한 것이다(_still_outside).

        물었는데 답하지 않으면(거절 포함) 담은 폴더가 어떻게 됐는지로 가른다(_fate). 넘어가던 구현은 사람이
        시킨 --full 에서 볼 수 없는 폴더와 함께 나간 살아 있는 것을 묻지 않고 지웠고(2026-12-31 검토에서
        재현, 0.3.7 도 같다), 밖에 있는 것으로 두던 구현은 정말 지워진 것의 사본을 영영 남겼다(같은 날 검토).
        모르면 묻는다(view.unsure_ids). 한 번에 물어볼 수 있는 수를 넘은 것도 답하지 않은 것과 같다 — 파일
        540개를 옮긴 폴더가 나가자 뒤의 40개만 묻지 않고 지웠다(같은 날 검토)."""
        alive, away = view.alive_ids(), set(away)
        told, kind, heard = dict(told or {}), {}, set()
        last_at = {item[0]: item[1] for item in waiting}        # 마지막으로 들은 자리
        lost = known.keys() & last_at.keys()
        left: set[str] = set()                          # 범위 밖에서 소식이 온 폴더들의 이름
        held_by: dict[str, set[str]] = {}               # 자리 → 거기 있던 것들의 id
        for fid, rel in [*known.items(), *last_at.items()]:
            held_by.setdefault(path_key(rel), set()).add(fid)
        read = True
        try:
            for n, (ci, _at) in enumerate(self.drive.iter_changes(self.drive_id, cursor)):
                if n >= max_items:
                    read = False
                    break
                if on_item is not None:
                    on_item(ci.name or "")
                if ci.is_deleted and ci.file_type != "file":
                    view.dead_folders.add(ci.file_id)
                rel = "" if ci.is_deleted else rel_from_remote(ci.full_path or "", self.prefix)
                if rel:
                    last_at[ci.file_id] = rel
                    held_by.setdefault(path_key(rel), set()).add(ci.file_id)
                elif not ci.is_deleted and ci.file_type != "file":
                    left.add(path_key(ci.name or ""))
                prev = known.get(ci.file_id or "")
                if not prev:
                    continue
                lost.discard(ci.file_id)
                heard.add(ci.file_id)
                kind[ci.file_id] = ci.file_type
                if ci.is_deleted or rel:
                    view.moved_out_keys.discard(path_key(prev))
                    view.away_ids.discard(ci.file_id)
                    if not ci.is_deleted:
                        lost.add(ci.file_id)
                    elif ci.file_id not in alive:
                        view.gone_ids.add(ci.file_id)
                else:
                    self._note_away(view, ci.file_id, path_key(prev))
        except DoorayApiError as exc:
            self.log.warning("전체 순회 전의 변경을 읽지 못함: %s", exc)
            read = False
        web = _Web(self.drive, self.drive_id, self.root_id, self.prefix, self.log, DEFAULT_PROBE_BUDGET)
        again = {f for f in told if f in known and f not in heard and f not in alive}
        for fid in sorted((view.gone_ids | again).intersection(away)):
            if self._still_outside(view, fid, kind.get(fid) or told[fid][0], web, told):
                view.gone_ids.discard(fid)
                self._note_away(view, fid, path_key(known[fid]))
            else:
                view.gone_ids.add(fid)
        # 전부터 밖에 있던 폴더(away)는 넣지 않는다 — 그 뒤에 그 이름의 자리로 옮겼으면 다른 폴더였다
        out, dead = set(view.away_ids), view.gone_ids | view.dead_folders

        def _fate(at: str) -> str:
            """그 자리에 있던 것이 어떻게 됐나 — "out"·"gone", 모르면 "unsure". 가장 가까운 폴더부터 본다. 폴더의
            삭제 소식에는 자리가 없고, 앞 실행이 이미 읽은 삭제는 다시 오지 않는다. 그래서 담은 폴더가
            **어느 것이었는지 알 때만** 단정한다."""
            while at := at.rpartition("/")[0]:
                ids = held_by.get(at, set())
                if ids and ids <= out:
                    return "out"
                if ids and ids <= dead and at.rpartition("/")[2] not in left:
                    return "gone"
                if not ids or ids & (out | dead | alive):
                    return "unsure"             # 폴더가 목록에 보이는데 그 안에 없다 — 같은 이름의 다른 폴더였다
            return "unsure"

        for n, fid in enumerate(sorted(lost - alive - view.gone_ids)):
            rf = None
            try:
                if n < DEFAULT_PROBE_BUDGET:
                    rf = self.drive.get_file_meta(self.drive_id, fid)
            except DoorayApiError as exc:
                self.log.info("원격 메타 확인 실패 file_id=%s: %s", fid, exc)
            if rf is None:
                if (now := _fate(path_key(last_at[fid]))) == "out":
                    self._note_away(view, fid, path_key(known[fid]))
                elif now == "unsure":
                    view.unsure_ids |= {f for f, rel in known.items() if f == fid
                                        or path_key(rel).startswith(path_key(known[fid]) + "/")}
                continue
            if rf.id and rf.parent_path and not rel_from_remote(rf.full_path, self.prefix):
                self._note_away(view, fid, path_key(known[fid]))
        return read

    @staticmethod
    def _still_outside(view: RemoteView, file_id: str, kind: str, web: _Web,
                       told: dict[str, list]) -> bool:
        """동기화 범위 밖에 있던 것이 지워졌다고 들었다 — 담은 폴더째 지웠다가 되살린 것이 아닌가. 그러면
        폴더의 소식은 그 폴더 하나뿐이고, 기록에는 그것이 어느 폴더로 갔는지가 없다(_Web.climb).

        알아낼 수 없으면 밖에 있는 것으로 두되 **적어 두고 다시 묻는다**(view.outside_told). 소식은 한
        번뿐이라 그냥 넘어가던 구현은, 조회가 한 번 실패했거나 한꺼번에 500건 넘게 지워지면 이 PC 의 사본이
        영영 남아 그 이름을 막았다(2026-12-31 검토에서 재현). 영영 못 보는 폴더일 수 있어 REFUSED_RUNS
        번까지다 — 그 뒤로는 밖에 있는 것으로 둔다."""
        now = web.climb(file_id)
        if now == "unknown" and (n := (told.get(file_id) or ("", 0))[1] + 1) <= REFUSED_RUNS:
            view.outside_told[file_id] = [kind, n]
        return now in ("live", "unknown")

    def _restored_outside(self, file_ids: Iterable[str], base: dict,
                          tops: set[str]) -> tuple[dict[str, str], set[str]]:
        """carry_deleted 의 전체 순회판. 지워진 폴더를 되살려 동기화 범위 밖으로 옮기면 소식은 폴더
        하나뿐이라, 안의 것은 '이미 지워진 것'으로 남아 이 PC 에서 휴지통에 간다. 그 폴더의
        목록에 있으면 되살아난 것이다. tops 는 밖으로 간 폴더의 자리. 반환: ({확인하지 못한 file_id: 목록을
        못 읽은 폴더}, 되살아난 것이 확인된 file_id)."""
        by_id = {rec.file_id: key for key, rec in base.items() if rec.file_id}
        todo = {by_id[f]: f for f in file_ids if f in by_id}
        blind: dict[str, str] = {}
        restored: set[str] = set()
        listed: dict[str, set[str] | None] = {}
        for key in sorted(todo, key=lambda k: (k.count("/"), k)):
            parts = key.split("/")
            if not any("/".join(parts[:i]) in tops for i in range(1, len(parts))):
                continue
            parent = key.rpartition("/")[0]
            if parent not in base or (parent in todo and todo[parent] not in restored):
                continue                # 담고 있는 폴더가 지워진 채다 — 볼 목록이 없다
            pid = base[parent].file_id
            if pid not in listed:
                try:
                    listed[pid] = {c.id for c in self.drive.iter_children(self.drive_id, pid)
                                   if c.sub_type != "trash"}
                except DoorayApiError as exc:
                    self.log.info("되살아났는지 확인 실패(삭제된 것으로 유지) %s: %s", key, exc)
                    listed[pid] = None
            ids = listed[pid]
            if ids is None:
                blind[todo[key]] = pid
            elif todo[key] in ids:
                restored.add(todo[key])
        return blind, restored

    @staticmethod
    def _note_away(view: RemoteView, fid: str, key: str) -> None:
        """그 항목이 동기화 범위 밖으로 갔다고 적는다. 그 이름으로 온 새것이 이미 보이면 자리는
        새것의 것이다 — 덮으면 새것을 이번 실행에서 받지 않는다."""
        view.away_ids.add(fid)
        if key not in view.entries:
            view.moved_out_keys.add(key)

    def carry_moved_out(self, view: RemoteView, previous: Iterable[str], base: dict,
                        local: dict, undone: Iterable[str] = (),
                        waiting: Iterable[tuple] = (),
                        shut_out: Iterable[str] = ()) -> list[str]:
        """동기화 범위 밖으로 옮겨진 것을 이번 뷰에 이어 적는다. 다음에도 적어 둘 id 를 돌려준다.

        그런 것은 지운 것이 아니라서 로컬을 그대로 둔다. 그런데 changes 는 옮긴 것을 한 번만
        말하고, 전체 순회는 **목록에 없으면 지워진 것**으로 읽는다 — 잊으면 다음 전체 순회가
        그대로 두기로 한 폴더를 휴지통에 보낸다. 이름이 막힌 이동을 풀려고 전체 순회를 스스로
        하게 되면서(META_RECHECK_FULL) 사람이 시키지 않아도 그렇게 됐다(2026-12-30 재현).

        폴더는 폴더 하나의 변경으로만 오므로 그 안의 것도 밖에 있는 것으로 본다. 다만 적어 두는
        것은 폴더뿐이다 — 안의 것까지 적으면 폴더가 돌아온 뒤에도 '밖에 있다'로 남아, 밖에 있는
        동안 지워진 파일의 자리가 전체 순회로도 풀리지 않는다. 이 PC 에도 없으면 남길 것이
        없으니 전체 순회가 기록을 정리하게 둔다.

        undone 은 **지워진 것을 이미 본** 항목이다(사람이 지우지 말라고 했거나 아직 못 지웠다).
        담고 있던 폴더가 그 뒤에 밖으로 갔어도 함께 간 것이 아니다. 함께 갔다고 읽으면 지울 것이
        0건이 되어 사람의 '아니오'까지 거둔다(2026-12-30 검토에서 재현).

        waiting 은 아직 옮기지 못한 것의 원격 자리다(_left_behind). 이 PC 에서는 옛 자리에
        있어도 원격에서는 그 폴더 안에 있었으므로, 그 폴더가 밖으로 가면 함께 간 것이다. 폴더가
        그렇게 기다리고 있었으면 그 안의 것도 같다. 이름이 아니라 **어느 기록의 폴더인가**로
        따라간다 — 기다리는 자리에는 밖으로 간 옛것의 사본이 같은 이름으로 있을 수 있다.

        **이 PC 가 받지 않는 자리로 간 것도 밖으로 간 것이다** — 담을 수 없는 이름이 되었거나, 그런
        폴더·제외한 폴더로 들어갔다. 이 PC 에 남은 것은 원격과 이어지지 않은 사본이라, 사람이 그것을
        치우거나 옮겨도 원본에 하라는 뜻이 아니다. 적어 두지 않은 때는 이름이 돌아온 원본을 휴지통에
        보냈고, 사본을 옮기면 원본을 그 폴더에서 꺼내 왔다(2026-12-30 검토에서 재현).

        shut_out 은 제외 규칙 때문에 스캔에 없을 뿐 이 PC 에 그대로 있는 것의 키다. 양쪽 다 제자리에
        있으니 밖으로 간 것이 아니다 — 폴더를 잠깐 제외했다가 되돌리면 기준선을 잃어, 아무도 손대지
        않은 파일이 전부 충돌이 됐다(2026-12-30 재검토에서 재현).
        """
        shut_out = set(shut_out)
        known = {rec.file_id: key for key, rec in base.items()
                 if rec.file_id and rec.sync_status not in ("unsyncable", "ignored")}
        placed = view.by_file_id()
        held = {fid: key for key, fid, _ver, why in view.hidden
                if why in ("unsyncable", "excluded") and fid in known and fid not in placed
                and not (known[fid] == key and key in shut_out)}

        def _with_parent(fid: str) -> bool:
            """담고 있던 폴더와 함께 간 것인가 — 폴더 하나만 적으면 된다."""
            above = base.get(known[fid].rpartition("/")[0])
            return (above is not None and above.file_id in held
                    and held[above.file_id] == held[fid].rpartition("/")[0])

        # 되살려서 밖으로 옮긴 것을 이번에 봤으면 뺀다
        dead = set(undone) - view.away_ids - held.keys()
        place = {item[0]: path_key(item[1]) for item in waiting}
        previous = set(previous)
        if view.is_complete and not self.prefix:
            previous &= held.keys()     # 드라이브 전체를 봤다 — 안 보이면 지워진 것이다
        view.away_ids |= (previous - dead) | {f for f in held if not _with_parent(f)}
        if not view.away_ids:
            return []
        alive = view.alive_ids() - held.keys()
        view.away_ids -= alive | view.gone_ids
        away = {key for key, rec in base.items() if rec.file_id in view.away_ids}
        moving = {place[rec.file_id]: key for key, rec in base.items()
                  if rec.is_dir and rec.file_id in place}
        went: dict[str, bool] = {}

        def _inside(key: str, tops: set[str]) -> bool:
            parts = key.split("/")
            return bool(tops) and any("/".join(parts[:i]) in tops for i in range(1, len(parts)))

        def _record_of(where: str) -> str:
            """원격의 그 자리에 있는 폴더의 기록 자리."""
            if where in moving:
                return moving[where]
            parent, _, name = where.rpartition("/")
            return f"{_record_of(parent)}/{name}" if parent else where

        def _went(key: str) -> bool:
            """그 기록의 항목이 밖으로 갔는가 — 스스로 갔거나, 담고 있던 폴더와 함께."""
            if key not in went:
                fid = base[key].file_id if key in base else None
                went[key] = False                       # 서로를 담는 자리면 여기서 멈춘다
                if key in away:
                    went[key] = True
                elif fid not in alive and fid not in view.gone_ids and fid not in dead:
                    at = place.get(fid)
                    parent = (at or key).rpartition("/")[0]
                    went[key] = bool(parent) and _went(_record_of(parent) if at else parent)
            return went[key]

        # 지워진 폴더의 자리. 그 이름을 다른 것이 쓰고 있으면 deleted_keys 에는 없다(carry_deleted).
        gone_at = view.deleted_keys | {key for key, rec in base.items()
                                       if rec.is_dir and rec.file_id in view.gone_ids}
        ids: set[str] = set()
        for key, rec in base.items():
            if not rec.file_id or rec.file_id in alive or rec.file_id in view.gone_ids \
                    or rec.file_id in dead or not _went(key):
                continue
            ids.add(rec.file_id)
            # 델타에서는 담고 있던 폴더가 지워졌을 때만 적는다 — 그대로 두기로 한 것이 폴더와 함께
            # 휴지통에 가지 않게. 늘 적으면 같은 보고가 실행마다 나온다.
            if key in local and key not in view.entries \
                    and (view.is_complete or _inside(key, gone_at)):
                view.moved_out_keys.add(key)
        view.away_ids = ids
        return sorted(rec.file_id for key, rec in base.items() if key in away)

    def settle_replaced(self, view: RemoteView, base: dict) -> list[str]:
        """지워진 폴더의 자리에 다른 폴더가 (옮겨 왔든 새로 생겼든) 있으면, 옛 폴더 **안의 것**도 지워진 것으로 적는다.

        폴더 삭제는 폴더 하나의 사건으로만 올 수 있고, 그 자리가 새 폴더로 '있음'이 되면 폴더
        삭제로도 전파되지 않는다. 그러면 옛 파일들이 새 폴더의 것과 섞여 남는다. 근거는 그
        자리의 하위를 이번에 끝까지 봤다는 것뿐이다(view.listed) — 못 봤으면 아무것도 적지 않는다.

        그런데 거기 없다고 다 지워진 것은 아니다. 폴더를 지우기 전에 **다른 데로 옮겨 둔 것**은 살아 있다.
        옮긴 것은 저마다 소식이 있으므로, 자리를 아직 못 찾은 것(view.unrevisited, 그런 폴더 안의 것까지)과
        소식을 다 읽지 못한 실행(changes_cut)에서는 지워졌다고 하지 않는다. 그런 것의 file_id 를 돌려주니
        부르는 쪽이 '지워졌는지 볼 것'으로 이어 적는다 — 잊으면 정말 지워진 것이 이 PC 에 남는다. 가리지
        않고 적던 구현은 새 폴더로 옮긴 파일을, 그 폴더의 목록을 한 번 못 읽은 실행이 이 PC 의 휴지통에
        보냈다(2026-12-31 검토에서 재현).
        """
        if view.is_complete:
            return []
        tops = [key for key, e in view.entries.items()
                if e.is_dir and e.file_id in view.listed
                and (rec := base.get(key)) is not None and rec.is_dir
                and rec.file_id != e.file_id and rec.file_id in view.gone_ids]
        if not tops:
            return []
        alive = view.alive_ids()
        waits, later = {item[0] for item in view.unrevisited}, []
        for key, rec in base.items():
            if not rec.file_id or rec.file_id in alive or rec.file_id in view.away_ids \
                    or key in view.moved_out_keys \
                    or not any(key.startswith(t + "/") for t in tops):
                continue
            if view.changes_cut or rec.file_id in waits \
                    or not waits.isdisjoint(_holders(key, base)):
                later.append(rec.file_id)
                continue
            here = view.entries.get(key)
            if here is None:
                view.deleted_keys.add(key)
            view.gone_ids.add(rec.file_id)
        return later

    def _revisit(self, view: RemoteView, revisit: Iterable[tuple], known: dict[str, str],
                 seen: dict[str, str], bad_dirs: set[str], relisted: set[str],
                 web: _Web, changed: set[str], dead: set[str], refusals: dict[str, int], *,
                 on_item: Callable[[str], None] | None = None) -> None:
        """지난 실행이 보고도 반영하지 못한 원격 항목을 다시 뷰에 넣는다.

        changes 는 같은 변경을 두 번 말하지 않는다. 이름이 옮겨 간 자리에 온 새 파일처럼 그
        실행에서 처리하지 못한 것은 커서가 지나가면 전체 순회 전까지 오지 않았다(2026-12-30
        재현). 그래서 호출측이 (file_id, 경로)를 커서와 함께 적어 두었다가 여기로 넘긴다.

        적어 둔 뒤에 바뀐 것은 changes 에 다시 나온다 — 파일은 자기 항목으로, 상위 폴더의
        개명·이동은 하위 재열람으로. 그러니 여기까지 남은 것은 **그 자리에 그대로 있거나, 상위
        폴더와 함께 지워졌다.** 어느 쪽인지는 동기화 루트에서 폴더 목록을 따라 내려가 확인한다.
        개별 메타로 묻지 않는 이유는 carry_deleted 와 같다 — 휴지통에 든 것의 메타가 어떻게
        오는지 실측한 적이 없고, 루트에서 내려가는 길은 휴지통을 지나지 않는다.

        경로가 아니라 **id 로** 맞춘다. 그 자리에 다른 것이 있으면 적어 둔 것이 아니다. 목록을
        못 읽어 확인하지 못한 것만 view.unrevisited 에 남긴다(다음 실행이 다시 본다).

        dead 는 지워진 것을 앞 실행이 이미 본 id 다. 담고 있던 폴더가 지워졌다는 소식은 그때 한 번뿐이라
        같이 보지 않으면, 함께 지워진 것이 아무 말 없이 이 PC 에 남는다(2026-12-31 재현).

        **서버가 거절한 것(403)은 없는 것이 아니다.** 잊던 구현은 볼 권한이 없는 폴더로 옮긴 파일을 다음
        실행이 옛 폴더와 함께 이 PC 의 휴지통에 보냈고, 한 번 거절된 새 폴더는 영영 오지 않았다(2026-12-31
        검토에서 재현). 이 PC 에 기록이 있는 것은 계속 적어 둔다. 새것은 REFUSED_RUNS 번까지다. refusals 는
        지금까지 거절된 횟수 — 거절된 적이 있고 폴더가 여전히 닫혀 있으면 하나씩 다시 묻지 않는다.
        """
        now = view.by_file_id()
        waiting = {path_key(item[1]): item[0] for item in revisit}
        record_at = {path_key(rel): fid for fid, rel in known.items()}
        at_key = {**record_at, **waiting}       # 적어 둔 자리는 원격의 자리다 — 아직 못 옮긴 폴더가 먼저다

        def _in_use(rel: str | None) -> bool:
            """그 폴더의 옛 이름 밑에 이번에 이미 놓은 것이 있는가. 읽는 사이 이름이 바뀐 것이라, 여기서만 새
            이름으로 놓으면 한 폴더가 둘로 보인다 — 폴더는 옮기고 안의 것은 옛 이름에 놓는다."""
            return bool(rel) and any(k.startswith(path_key(rel) + "/") for k in view.entries)

        def _moved_away(ups: list[str]) -> str:
            """담은 폴더 가운데 가장 안쪽의, 이번에 소식이 온 것이 살아 있으면 그 id."""
            for up in reversed(ups):
                if up in view.gone_ids or up in dead:
                    return ""
                if up in changed:
                    return up
            return ""

        for item in revisit:
            fid, rel, *content = item
            if not fid or not rel or fid in changed:
                continue
            entry = now.get(fid)
            if entry is None:
                # 적어 둔 경로도 낡았을 수 있다(_apply_feed). 거기 없다고 버리면 영영 잊는다.
                found, rf, parent_rel = (
                    ("denied", None, "") if refusals.get(fid) and web.shut(rel.rpartition("/")[0])
                    else web.find(fid, rel))
                if found == "denied":
                    view.refusals[fid] = refusals.get(fid, 0) + 1
                if found in ("denied", "unknown"):
                    at = self._followed(view, rel, at_key, dead)
                    if at is None and fid in known:
                        self._note_away(view, fid, path_key(known[fid]))
                    elif found == "unknown" or fid in known or view.refusals[fid] <= REFUSED_RUNS:
                        view.unrevisited.append((fid, at or rel, *content))
                elif found == "out" and fid in known:
                    self._note_away(view, fid, path_key(known[fid]))
                elif found == "none" and fid in known and (
                        moved := _moved_away(_ups(path_key(rel), at_key))):
                    # 옛 자리의 위쪽이 지워졌어도, 담은 폴더는 그 전에 다른 데로 갔다 — 그 폴더를 따라간다
                    # (2026-12-31 검토에서 재현 — 볼 수 없는 폴더로 옮겨 둔 살아 있는 파일을 지웠다)
                    if (at := self._followed(view, rel, at_key, dead)) is None:
                        self._note_away(view, fid, path_key(known[fid]))
                    elif moved not in view.listed:
                        view.unrevisited.append((fid, at, *content))
                elif found == "none" and fid in known and any(
                        up in view.gone_ids or up in dead for up in _ups(path_key(rel), at_key)):
                    if view.may_hide(_ups(path_key(rel), at_key)
                                     + _ups(path_key(known[fid]), at_key)):
                        view.unrevisited.append(tuple(item))
                    else:
                        self._note_gone(view, fid, path_key(known[fid]))    # 옮겨 간 폴더가 지워졌다
                if found != "here":
                    # 상위 폴더와 함께 지워졌다 — 더 기다릴 것이 없다. 이름이 바뀐 뒤에 지워졌으면
                    # 메타는 그 바뀐 자리를 말한다(lost). 붙들고 있으면 옛 폴더를 영영 못 치운다.
                    continue
                here = web.inside(parent_rel) or {}
                entry = RemoteEntry.from_remote_file(
                    rf, join_remote(parent_rel, rf.name).lstrip("/"))
                if content and not entry.md5 and entry.version == content[0]:
                    # 목록에는 해시가 없다. 그대로 두면 보류한 충돌을 실행마다 통째로 받아
                    # 다시 잰다(크기가 같을 때). 판이 그대로면 그때 안 값이 지금 값이다.
                    entry = replace(entry, md5=content[1])
                seen_here = view.entries.get(entry.rel_path_key)
                if seen_here is not None and seen_here.file_id == fid:
                    continue                    # 방금 재열람으로 들어왔다
                # 그 자리의 옛것이 지워졌다는 변경을 이번에 봤으면 그것부터 반영하게 둔다.
                # deleted 도 한 번만 오는데, 여기서 넣으면 그 삭제가 덮인다 — 옛 파일 자리에
                # 폴더가 온 경우 옛 파일이 영영 남아 폴더를 막았다(무작위 비교에서 재현).
                # 그 자리에서 본 다른 것이 목록에도 있으면(이름이 겹친다) 어느 쪽도 덮지 않는다.
                # 목록에 없으면 이미 떠났거나 휴지통에 있는 것이다 — 나중에 읽은 목록을 따른다.
                # 폴더는 조심해서 다룬다 — 목록에 없다는 것만으로는 비키지 않고, 개별 메타로만
                # 본 것일 때만이다(휴지통에 든 폴더의 메타가 옛 경로 그대로 올 수 있다).
                if entry.rel_path_key in view.deleted_keys or (
                        seen_here is not None
                        and (seen_here.file_id in here
                             or (seen_here.is_dir and seen_here.file_id not in view.probed_ids))):
                    view.unrevisited.append(tuple(item))
                    if seen_here is not None and seen_here.file_id in here:
                        # 못 찾은 것이 아니라 이름이 겹쳐 놓을 자리가 없다 — 기다려도 그대로다.
                        view.hidden.append((entry.rel_path_key, fid, str(entry.version), "collision"))
                    continue
                if seen_here is not None and seen_here.is_dir:
                    # 옛 폴더 안의 것도 개별 메타로만 본 낡은 모습이다 — 새 폴더의 것이 아니다.
                    inside = entry.rel_path_key + "/"
                    for k in [k for k, e in view.entries.items()
                              if k.startswith(inside) and e.file_id in view.probed_ids]:
                        del view.entries[k]
                if on_item is not None:
                    on_item(entry.rel_path)
                ups = (self._strangers(view, web, parent_rel, record_at, waiting)
                       if self._takes(entry.rel_path) else [])
                if any(path_key(at) in view.entries or f.id in view.folder_places()
                       or _in_use(known.get(f.id)) for f, at in ups):
                    view.unrevisited.append(tuple(item))    # 폴더가 방금 또 바뀌었다
                    continue
                for f, at in ups:           # 한 번 기다려도 소식이 없었다 — 목록에서 본 대로 놓는다
                    self._absorb(view, f, at, seen, bad_dirs)
                self._absorb_entry(view, entry, seen, bad_dirs)
            if entry.is_dir and fid not in relisted:
                # 폴더는 맨 위 하나만 적어 둔다(cli._left_behind) — 안의 것은 여기서 다시 본다.
                got = web.subtree(fid, entry.rel_path, on_item)
                self._note_listing(view, fid, entry.rel_path, got)
                view.subtrees_relisted += 1
                relisted |= got.inner
                for rf, rel in got.rows:
                    self._absorb(view, rf, rel, seen, bad_dirs)

    def _probe_dirty(self, view: RemoteView, probe_file_ids: Iterable[str],
                     known: dict[str, str], seen: dict[str, str],
                     bad_dirs: set[str], max_probes: int, away: set[str], web: _Web,
                     waiting: dict[str, str], parents: dict[str, str]) -> None:
        """호출측이 지목한 항목만 원격 메타를 직접 확인한다(규약_M2 I6).

        델타는 '변경이 없으면 아무 말도 하지 않는' 뷰다. 그래서 changes가 언급하지 않는
        두 부류는 여기서 따로 확인해 주지 않으면 영원히 관측되지 않는다.

        1. 지난 실행에서 전송이 실패한 항목(sync_status != 'synced')
        2. **로컬에서 사라진 항목** — 로컬 삭제는 원격에 아무 사건도 만들지 않으므로
           changes에 나올 수가 없다. 이것을 빠뜨리면 삭제 전파를 켜도 사용자가
           'sync --full'을 직접 치기 전에는 아무 일도 일어나지 않는다(2026-08-10 사용자 보고).

        어느 쪽이든 비용은 **지목된 건수**에 비례하고 드라이브 크기와 무관하다.

        담고 있던 폴더가 지워진 것을 이번에 봤으면 메타가 살아 있다고 해도 지워진 것으로 본다 —
        폴더째 지우면 안의 것은 알림도 표시도 없이 옛 자리에 있는 것처럼 올 수 있고, 그러면 양쪽에서
        지운 것을 다시 받는다(2026-12-30 무작위 검사에서 재현). 상위 폴더는 기록의 **자리**로
        찾으므로, 밖으로 옮겨진 폴더를 지나면 거기서 멈춘다 — 그 이름은 이제 다른 폴더의 것이다.

        메타가 말하는 폴더가 기록과 이번 뷰가 아는 **그 폴더**가 아니면 목록으로 확인한다. 믿고 놓으면
        이미 지워진 폴더를 이 PC 에 만들고, 다음 실행이 두레이에 되살린다(2026-12-31 무작위 검사에서
        재현). 이름은 같은데 새로 만든 폴더일 때도 같다 — 지워진 파일을 살아 있다고 읽어, 이 PC 에서
        옮긴 것을 원격에서도 옮기려다 실행마다 실패했다(같은 날 검토에서 재현, 0.3.7 도 같다).
        parents 는 기록의 file_id → 담은 폴더의 id. 바로 위만 보면 안 된다 — 지우고 다시 만든 폴더 안에
        옛 하위 폴더의 기록이 남아 있으면, 그 안의 것은 바로 위가 맞아도 지워진 것이다.
        """
        id_at = {path_key(rel): fid for fid, rel in known.items()}

        hosts = dict(parents)

        def _host(folder_id: str) -> str:
            """그 폴더를 담은 폴더의 id. 소식으로 처음 온 폴더는 기록에 없어(changes 는 경로만 준다) 한 번
            물어본다. 못 물어봤으면 어느 id 와도 다른 값 — 목록으로 확인하게 한다."""
            if not hosts.get(folder_id):
                try:
                    hosts[folder_id] = self.drive.get_file_meta(self.drive_id, folder_id).parent_id or ""
                except DoorayApiError as exc:
                    self.log.info("폴더 메타 확인 실패 file_id=%s: %s", folder_id, exc)
                    hosts[folder_id] = "?"
            return hosts[folder_id]

        def _still_inside(key: str) -> bool:
            """기록의 그 폴더가, 위로 끝까지, 지금 그 이름의 폴더에 들어 있던 것인가."""
            while (above := key.rpartition("/")[0]) and key not in view.entries:
                host = _host(id_at[key]) if key in id_at else ""
                seen_above = view.entries.get(above)
                now = seen_above.file_id if seen_above is not None else id_at.get(above)
                if host and now and host != now:
                    return False
                key = above
            return True

        def _in_a_deleted_folder(folder_id: str | None) -> bool:
            on_the_way: set[str] = set()
            while folder_id and folder_id not in view.gone_ids:
                if folder_id in away or folder_id in view.away_ids:
                    return False
                on_the_way.add(folder_id)
                folder_id = id_at.get(path_key(known.get(folder_id, "")).rpartition("/")[0])
            # 지금 자리를 아직 모르는 폴더(_settle 이 적은 것)를 지났으면 기록의 위쪽은 옛 위쪽이다
            return bool(folder_id) and not on_the_way & (
                view.folder_places().keys() | {item[0] for item in view.unrevisited})

        for fid in probe_file_ids:
            if not fid or fid in view.probed_ids:
                continue
            rel_known = known.get(fid, "")
            if rel_known and view.observed(path_key(rel_known)):
                continue
            if len(view.probed_ids) >= max(0, max_probes):
                # init 직후처럼 미완료 레코드가 수천 건이면 개별 조회가 폭주한다.
                # 자르되 **숨기지 않는다** — 남은 건수는 호출측이 보고하고, 다음 실행이나
                # 'sync --full'에서 이어서 확인한다.
                view.probe_skipped += 1
                view.unasked.add(fid)
                continue
            view.probed_ids.add(fid)
            try:
                rf = self.drive.get_file_meta(self.drive_id, fid)
            except DoorayApiError as exc:
                # 없어졌는지 권한이 없는지 구분할 수 없다. **삭제로 단정하지 않는다** —
                # 관측하지 않은 것으로 두면 이번 패스에서 아무 일도 일어나지 않는다(안전).
                self.log.info("원격 메타 확인 실패(삭제로 단정하지 않음) file_id=%s: %s", fid, exc)
                if _for_now(exc):
                    view.unasked.add(fid)
                continue
            if not rf.id:
                continue
            if (view.gone_ids and fid not in away and fid not in view.away_ids
                    and _in_a_deleted_folder(rf.parent_id)):
                self._absorb_deleted(view, ChangeItem(
                    revision=0, change_type="deleted", file_id=fid, file_type=rf.type), known)
                continue
            if rf.parent_path:
                rel = rel_from_remote(rf.full_path, self.prefix)
            else:
                # 메타에 부모 경로가 없으면 위치를 알 수 없다. 루트에 있다고 **추정하지 않는다** —
                # 엉뚱한 경로로 흡수되면 그 자리의 다른 파일을 덮어쓸 계획이 만들어진다.
                # 아는 경로(base)가 있으면 그 자리의 최신 메타로만 쓴다.
                rel = rel_known
            if not rel:
                if rel_known:
                    view.moved_out_keys.add(path_key(rel_known))
                    view.away_ids.add(fid)
                continue
            here = view.entries.get(path_key(rel))
            if here is not None and here.file_id != fid and here.file_id not in view.probed_ids:
                # 그 자리에 있는 것을 이번에 목록이나 변경에서 봤다. 휴지통에 든 파일의 메타는 옛
                # 자리에 있는 것처럼 올 수 있어, 덮으면 새로 온 파일을 잊는다(무작위 검사에서 재현).
                view.hidden.append((path_key(rel), fid, str(rf.version), "shadowed"))
                continue
            up = rel.rpartition("/")[0]
            seen_up = view.entries.get(path_key(up))
            holder = seen_up.file_id if seen_up is not None else id_at.get(path_key(up))
            if up and self._takes(rel) and not (holder and rf.parent_id in (None, "", holder)
                                                and _still_inside(path_key(up))):
                inside = web.inside(up)
                if inside is not None and fid not in inside:
                    if path_key(rel) == path_key(rel_known) and not view.may_hide(
                            _ups(path_key(rel), id_at)):
                        self._note_gone(view, fid, path_key(rel))   # 담고 있던 폴더와 함께 지워졌다
                    continue
                if inside is None or self._strangers(view, web, up, id_at, waiting):
                    view.unrevisited.append((fid, rel))
                    continue
            self._absorb(view, rf, rel, seen, bad_dirs)


def _ups(key: str, at_key: dict[str, str]) -> list[str]:
    """key 를 담은 폴더들 가운데 기록에 있는 것의 file_id."""
    return [at_key[key[:i]] for i, c in enumerate(key) if c == "/" and key[:i] in at_key]


def _holders(key: str, base: dict) -> list[str]:
    """기록에서 그 자리를 담은 폴더들의 file_id — 자리로 찾은 것과, 기록이 적어 둔 담은 폴더의 id. 둘은
    다를 수 있다(지우고 다시 만든 폴더의 자리에 남은 옛것)."""
    out: list[str] = []
    while key:
        rec = base.get(key)
        if rec is not None and rec.parent_id:
            out.append(str(rec.parent_id))
        key = key.rpartition("/")[0]
        if key and (up := base.get(key)) is not None and up.file_id:
            out.append(str(up.file_id))
    return out


def iter_known_by_file_id(records: Iterable) -> dict[str, str]:
    """FileRecord 목록에서 file_id → rel_path 역색인을 만든다(deleted 역참조용)."""
    out: dict[str, str] = {}
    for rec in records:
        fid = getattr(rec, "file_id", None)
        if fid:
            out.setdefault(str(fid), rec.rel_path)
    return out
