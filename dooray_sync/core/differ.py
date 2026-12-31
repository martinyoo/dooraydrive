"""3-way diff — 규약_M2 §3 / 구현계획서 §3.3 결정표 13케이스.

B(base=마지막 동기화 시점) × L(로컬 스냅샷) × R(원격 뷰)를 대조해 무엇을 할지 정한다.
**네트워크·파일시스템에 직접 접근하지 않는다** — 해시가 필요하면 주입된 콜백을 부른다.
13케이스를 표 그대로 단위 테스트할 수 있어야 하기 때문이고, 이 성질은 타협하지 않는다.

이 모듈이 지키는 세 가지 (규약_M2 I1~I3):

1. **관측하지 않은 것은 판단하지 않는다.** 델타 뷰에서 안 보이는 키는 '삭제'가 아니라
   '이번에 확인하지 않음'이다. 여기서 삭제를 유도하면 폴더 개명 한 번에 하위가 다 날아간다.
2. **삭제는 수정에게 진다.** 한쪽이 지우고 반대쪽이 고쳤으면 살아 있는 쪽을 복원한다(9·10).
3. **양쪽이 다르게 바뀌면 둘 다 남긴다.** 로컬을 충돌 사본으로 보존한 뒤 원격을 받는다(6).
"""
from __future__ import annotations

import datetime as _dt
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace

from ..core.scanner import LocalEntry
from ..store.db import FileRecord
from ..util.paths import path_key
from .remote import RemoteEntry, RemoteView

__all__ = [
    "Decision", "DiffStats", "diff", "conflict_copy_name",
    "KIND_MKDIR_LOCAL", "KIND_MKDIR_REMOTE", "KIND_UPLOAD_NEW", "KIND_UPLOAD_VERSION",
    "KIND_DOWNLOAD_NEW", "KIND_DOWNLOAD_UPDATE", "KIND_CONFLICT", "KIND_LOCAL_MOVE",
    "KIND_REMOTE_MOVE", "KIND_LOCAL_TRASH", "KIND_REMOTE_TRASH", "KIND_TOUCH_BASE",
    "KIND_FORGET", "KIND_REPORT", "KIND_PROTECT", "KIND_UNSYNCABLE",
]

KIND_MKDIR_LOCAL = "MKDIR_LOCAL"
KIND_MKDIR_REMOTE = "MKDIR_REMOTE"
KIND_UPLOAD_NEW = "UPLOAD_NEW"
KIND_UPLOAD_VERSION = "UPLOAD_VERSION"
KIND_DOWNLOAD_NEW = "DOWNLOAD_NEW"
KIND_DOWNLOAD_UPDATE = "DOWNLOAD_UPDATE"
KIND_CONFLICT = "CONFLICT"
KIND_LOCAL_MOVE = "LOCAL_MOVE"
KIND_REMOTE_MOVE = "REMOTE_MOVE"
KIND_LOCAL_TRASH = "LOCAL_TRASH"
KIND_REMOTE_TRASH = "REMOTE_TRASH"
KIND_TOUCH_BASE = "TOUCH_BASE"
KIND_FORGET = "FORGET"          # 양쪽 다 없어진 항목 — DB 레코드만 정리
KIND_REPORT = "REPORT"
KIND_PROTECT = "PROTECT"
KIND_UNSYNCABLE = "UNSYNCABLE"

# 실행을 동반하지 않는 판정(계획 표에서 '보고' 영역으로 묶인다)
PASSIVE_KINDS = frozenset({KIND_REPORT, KIND_PROTECT, KIND_UNSYNCABLE})


@dataclass(frozen=True)
class Decision:
    case: int                    # 결정표 번호 1~13 (표에 없는 정리 동작은 0)
    kind: str
    rel_path: str
    key: str
    is_dir: bool = False
    local: LocalEntry | None = None
    remote: RemoteEntry | None = None
    base: FileRecord | None = None
    new_rel_path: str = ""       # MOVE 계열의 목적지
    reason: str = ""
    clears: bool = False         # 이동이 올 자리를 비우는 동작 — 이동보다 **먼저** 실행한다
    merge: bool = False          # LOCAL_MOVE(폴더): 목적지에 남은 폴더와 합쳐도 되는가
    # LOCAL_MOVE(합치기): 원격에 따로 살아 있는 폴더의 file_id — 갈 자리의 하위 폴더가 이것이면
    # 이름이 같아도 다른 폴더라 합치지 않는다.
    distinct: frozenset[str] = frozenset()
    nested: bool = False         # merge: 합칠 폴더 안에서 나오는데, 안에 자기 자리와 같은 이름이 있다
    parks: bool = False          # LOCAL_MOVE: 임시 이름으로 비켜 두는 첫걸음(planner._order_moves)
    lives_at: str = ""           # CONFLICT(clears): 비켜 둔 문서가 원격에서 지금 있는 자리

    @property
    def size(self) -> int | None:
        if self.remote is not None and self.remote.size is not None:
            return self.remote.size
        return None if self.local is None else self.local.size


@dataclass
class DiffStats:
    unchanged: int = 0
    skipped_unobserved: int = 0
    skipped_local_unobserved: int = 0
    md5_probes: int = 0
    md5_probe_skipped: int = 0      # 예산 초과로 확인 못 함 — 반드시 보고할 것
    probed_md5: dict[str, str] = field(default_factory=dict)       # 받아서 잰 원격 MD5
    hash_failures: list[tuple[str, str]] = field(default_factory=list)
    moves_local: int = 0
    moves_remote: int = 0
    # 옮겨 올 자리를 막고 있는데 원격에서 어떻게 됐는지 모르는 항목 수 — 0 이 아니면 전체
    # 순회가 필요하다(cli 가 다음 실행에서 한 번 한다).
    unknown_occupants: int = 0


HashLocal = Callable[[LocalEntry], LocalEntry]
Md5Probe = Callable[[RemoteEntry], "str | None"]


def conflict_copy_name(rel_path: str, when: _dt.datetime) -> str:
    """'a/문서.docx' → 'a/문서 (충돌 2026-08-02 1530).docx' (구현계획서 §3.3 6번).

    stem이 비는 이름(점으로 시작하는 '.gitignore' 류)은 태그를 **끝에** 붙인다.
    점 앞에 끼우면 ' (충돌 …).gitignore'처럼 앞공백 이름이 되는데, 서버가 앞공백을
    절삭해(R14) 저장명이 로컬과 어긋나고 다음 sync가 개명 왕복을 한 번 더 돈다 —
    2026-08-04 사용자 테스트 UT-10에서 실측. 원본 정체도 이름에서 사라진다.
    """
    head, _, name = str(rel_path).rpartition("/")
    stem, dot, ext = name.rpartition(".")
    tag = f" (충돌 {when.strftime('%Y-%m-%d %H%M')})"
    new_name = (stem + tag + dot + ext) if (dot and stem) else (name + tag)
    return f"{head}/{new_name}" if head else new_name


# --------------------------------------------------------------------------- 판정 보조
def _has_baseline(rec: FileRecord | None) -> bool:
    """base가 '마지막 동기화 시점의 로컬 내용'을 실제로 알고 있는가."""
    return bool(rec is not None and not rec.is_dir and rec.local_md5)


def _meta_same(rec: FileRecord, entry: LocalEntry) -> bool:
    return (rec.local_mtime_ns is not None and rec.local_size is not None
            and entry.mtime_ns is not None and entry.size is not None
            and int(rec.local_mtime_ns) == entry.mtime_ns
            and int(rec.local_size) == entry.size)


def _remote_changed(rec: FileRecord, r: RemoteEntry) -> bool:
    """원격이 base 이후 바뀌었는가.

    **version만 보면 안 된다** — 이름 변경은 version을 올리지 않는다(R13 실측).
    같은 키(=같은 경로)에서의 개명은 있을 수 없으므로 여기서는 version·size·md5를 본다.
    경로가 바뀌는 개명/이동은 file_id 역색인으로 따로 잡는다(결정표 12).

    같은 자리의 **file_id 가 다르면 다른 파일이다**(지우고 같은 이름으로 다시 올림). 새 파일은
    늘 version 1 이라 한 번도 안 고친 파일과 크기까지 같으면 구별되지 않고, 목록 응답에는
    hash 가 없다. md5 로 같음을 확인하지 못했으면 바뀐 것으로 본다 — 아니면 본 적 없는 원격
    파일이 '변경 없음'이 되어, 로컬 폴더를 지울 때 함께 휴지통에 간다(2026-12-30 재현).
    """
    if rec.file_id and r.file_id and rec.file_id != r.file_id and not (rec.remote_md5 and r.md5):
        return True
    if rec.remote_version is not None and r.version is not None:
        if int(rec.remote_version) != int(r.version):
            return True
    elif rec.remote_version is None and r.version is not None:
        return True
    if rec.remote_size is not None and r.size is not None and int(rec.remote_size) != int(r.size):
        return True
    if rec.remote_md5 and r.md5 and rec.remote_md5.lower() != r.md5.lower():
        return True
    return False


class _Ctx:
    """diff 1회분의 가변 상태(해시 캐시·예산). diff 밖으로 새지 않는다."""

    def __init__(self, hash_local: HashLocal | None, md5_probe: Md5Probe | None,
                 budget: int, stats: DiffStats) -> None:
        self.hash_local = hash_local
        self.md5_probe = md5_probe
        self.budget = max(0, int(budget))
        self.stats = stats
        self._remote_md5: dict[str, str | None] = {}

    def local_md5(self, entry: LocalEntry) -> str | None:
        """로컬 MD5. **계산 결과를 entry에 되쓴다.**

        `LocalScanner.fill_md5`는 `dataclasses.replace`로 새 객체를 돌려주므로, 반환값만
        받아 쓰면 Decision이 들고 가는 원본 entry의 md5는 None으로 남는다. 그러면
        executor가 base에 `local_md5=NULL`을 기록하고, 다음 실행의 `_has_baseline`이
        실패해 그 파일은 영원히 PROTECT만 된다 — 업로드가 1회용이 된다.
        """
        if entry.md5:
            return entry.md5
        if entry.is_dir or self.hash_local is None:
            return None
        try:
            got = self.hash_local(entry).md5
            if got:
                entry.md5 = got      # LocalEntry는 frozen이 아니다 — 캐시를 원본에 채운다
            return got
        except OSError as exc:
            # 오피스·백신이 잠근 파일이 여기로 온다. 조용히 빠지면 '올리지 못했는데 성공'이
            # 되므로 반드시 집계한다(M1에서 실제로 났던 결함).
            self.stats.hash_failures.append(
                (entry.rel_path, f"해시 실패 — {type(exc).__name__}: {exc}"))
            return None

    def remote_md5(self, r: RemoteEntry) -> str | None:
        """원격 MD5. 목록 API 응답에는 hash가 없어(실측) 받아서 계산해야 할 수 있다."""
        if r.md5:
            return r.md5
        if r.file_id in self._remote_md5:
            return self._remote_md5[r.file_id]
        if self.md5_probe is None:
            return None
        if self.stats.md5_probes >= self.budget:
            self.stats.md5_probe_skipped += 1
            return None
        self.stats.md5_probes += 1
        try:
            got = self.md5_probe(r)
        except Exception:  # noqa: BLE001 — 확인 실패는 '모름'이지 오류가 아니다
            got = None
        self._remote_md5[r.file_id] = got
        if got:
            self.stats.probed_md5[r.file_id] = got
        return got

    def same_content(self, entry: LocalEntry, r: RemoteEntry) -> bool | None:
        """내용이 같은가. 판단할 수 없으면 None(= 모름 → 안전한 쪽으로 처리)."""
        if entry.size is not None and r.size is not None and entry.size != r.size:
            return False        # 크기가 다르면 받아 볼 필요도 없다
        lm = self.local_md5(entry)
        if not lm:
            return None
        rm = self.remote_md5(r)
        if not rm:
            return None
        return lm.lower() == rm.lower()


# --------------------------------------------------------------------------- 본체
def _unknown_locally(key: str, unobserved: frozenset[str], all_unknown: bool) -> bool:
    """로컬 스캔이 이 키의 상태를 실제로 확인했는가(I1의 로컬 축).

    스캔은 접근 거부·백신 잠금·나열 중단 시 **그 항목만 건너뛰고 계속 진행**한다.
    건너뛴 것을 '없다'로 읽으면 일시적 IO 오류가 곧바로 원격 삭제로 전파된다.
    """
    if all_unknown:
        return True
    if not unobserved:
        return False
    if key in unobserved:
        return True
    return any(key.startswith(u + "/") for u in unobserved)


def diff(*, base: dict[str, FileRecord], local: dict[str, LocalEntry], remote: RemoteView,
         propagate_deletes: bool = False, hash_local: HashLocal | None = None,
         md5_probe: Md5Probe | None = None, md5_probe_budget: int = 200,
         local_unobserved: Sequence[str] = (),
         shut_out: Iterable[str] = ()) -> tuple[list[Decision], DiffStats]:
    """B/L/R을 대조해 Decision 목록을 낸다. 키는 전부 rel_path_key.

    `local_unobserved`는 스캔이 건너뛴 경로들이다(LocalScanner.skipped). 그 경로와 하위는
    '로컬에 없음'이 아니라 '모름'으로 취급해 삭제 판정을 내지 않는다 — 원격 뷰의
    `observed()`와 대칭이며, I1을 로컬 축에도 적용하는 부분이다.

    `shut_out`은 제외 규칙 때문에 스캔에 없을 뿐 **이 PC 에 그대로 있는** 것의 키다. 사본을 치운 것도
    다른 데로 옮긴 것도 아니다.
    """
    shut_out = frozenset(shut_out)
    stats = DiffStats()
    ctx = _Ctx(hash_local, md5_probe, md5_probe_budget, stats)
    out: list[Decision] = []

    raw_unobs = [str(u or "") for u in (local_unobserved or ())]
    # 루트 자체를 못 읽었으면 로컬 전체가 미확인이다 — 어떤 삭제도 내지 않는다.
    all_unknown = any(u in ("", "(루트)") for u in raw_unobs)
    unobserved = frozenset(path_key(u) for u in raw_unobs if u and u != "(루트)")

    remote_by_id = remote.by_file_id()
    # 원격 이동(12): base의 file_id가 원격에서 **다른 경로로** 관측된 경우.
    moved_remote: dict[str, RemoteEntry] = {}
    for key, rec in base.items():
        if not rec.file_id:
            continue
        r = remote_by_id.get(rec.file_id)
        if r is not None and r.rel_path_key != key:
            new_rec = base.get(r.rel_path_key)
            if new_rec is not None and new_rec.file_id == rec.file_id and not (
                    # 폴더가 옛 이름으로 아직 여기 있으면 실현된 것이 아니다. 0.3.7 은 막힌 개명의
                    # 새 자리에 파일을 저장하면 두 기록이 같은 id 를 갖게 했다 — 그대로 두면
                    # 영영 '변경 없음'이고, 새 자리의 폴더를 지우면 원격 폴더가 휴지통에 간다.
                    rec.is_dir and key in local and local[key].is_dir):
                # 이동은 이미 새 키에 실현됐다(이전 패스가 새 경로를 수신·기록).
                # C13 보호로 옛 레코드가 남은 것뿐인데, 이를 다시 이동으로 처리하면
                # 새 경로를 매 패스 재수신하는 무한 반복이 된다(UT-12 실측,
                # 2026-08-04). 옛 키는 일반 판정에 맡긴다 — 남은 로컬 편집본은
                # 결정표 10(보존 승리)이 별도 파일로 올린다.
                continue
            moved_remote[key] = r

    # 원격 이동의 목적지 키는 '원격 신규'가 아니다 — 아래 본 루프에서는 그 자리에 **남아 있는
    # 것**만 판정한다(_clear_target).
    move_targets = {r.rel_path_key for r in moved_remote.values()}
    moving_dirs = {k for k, r in moved_remote.items() if r.is_dir}
    alive = remote.alive_ids()
    # 보았지만 뷰에 넣지 않은 것(담을 수 없는 이름·제외한 폴더). 전체 목록에 없다고 지워진 것이 아니다.
    unheld = {h[1] for h in remote.hidden}
    hidden = unheld if remote.is_complete else set()
    unplaced = {item[0] for item in remote.unrevisited}
    adrift = {k for k, rec in base.items()
              if rec.is_dir and (rec.file_id in unplaced or k in remote.unverified)}

    def _left_over(rec: FileRecord | None) -> bool:
        """그 레코드의 원격 항목이 이제 그 자리의 것이 아닌 것이 확실한가 — 지워졌거나, 이미
        다른 자리에 받아 둔 것(그 자리의 레코드가 같은 id)이다."""
        if rec is None or not rec.file_id:
            return False
        now = remote_by_id.get(rec.file_id)
        if now is not None:
            there = base.get(now.rel_path_key)
            return (now.rel_path_key != path_key(rec.rel_path)
                    and there is not None and there.file_id == rec.file_id)
        return remote.is_gone(rec.file_id, alive)

    def _may_merge(mv: RemoteEntry) -> bool:
        """mv 가 옮겨 갈 자리에 남은 폴더와 합쳐도 되는가 — 남의 폴더(살아 있거나 모르는)가
        아니어야 한다."""
        old = base.get(mv.rel_path_key)
        return (old is None or not old.file_id or old.file_id == mv.file_id or _left_over(old))

    # 옮길 폴더 → 이미 있는 폴더. 한 번의 개명으로 끝나지 않고 합쳐야 하는 이동이다.
    merging = {k: mv.rel_path_key for k, mv in moved_remote.items()
               if mv.is_dir and _may_merge(mv)
               and k in local and local[k].is_dir
               and mv.rel_path_key in local and local[mv.rel_path_key].is_dir}

    apart = frozenset(rec.file_id for rec in base.values() if rec.is_dir and rec.file_id
                      and (rec.file_id in alive or rec.file_id in remote.away_ids)
                      ) if merging else frozenset()

    def _collides(key: str) -> str:
        """합치면 겹치는 것이면 겹치는 자리, 아니면 ''. 떠날 폴더 안에 있고 갈 폴더에도 같은
        이름이 있는 것이다."""
        if not merging or key not in local:
            return ""
        for i, c in enumerate(key):
            if c == "/" and (dst := merging.get(key[:i])) is not None:
                there = local.get(dst + key[i:])
                if there is not None and not (there.is_dir and local[key].is_dir):
                    return dst + key[i:]
        return ""

    # 이 PC 에서도 사람이 똑같이 옮겨 둔 파일(두 PC 에서 같은 정리를 했다). 옮기거나 받을 것이
    # 없다 — 기록만 새 자리로 맞춘다. 이 확인이 없으면 같은 내용의 충돌 사본을 만든다.
    arrived: set[str] = set()
    for key, mv in moved_remote.items():
        here, rec = local.get(mv.rel_path_key), base[key]
        if mv.is_dir or rec.is_dir or here is None or here.is_dir or not _has_baseline(rec):
            continue
        left = local.get(key)
        if left is not None and ctx.local_md5(left) in (None, rec.local_md5):
            continue                # 옛 자리에 그대로 있거나, 못 읽어 모른다 — 옮긴 것이 아니다
        own = base.get(mv.rel_path_key)
        if (own is not None and own.file_id and own.file_id != rec.file_id and _has_baseline(own)
                and ctx.local_md5(here) in (None, own.local_md5)):
            continue                # 원래 거기 있던 파일이다 — 내용이 우연히 같을 뿐이다
        if not mv.md5 and mv.version == rec.remote_version and rec.remote_md5:
            mv = replace(mv, md5=rec.remote_md5)
        if ctx.same_content(here, mv) is True:
            arrived.add(key)
    arrived_at = {moved_remote[k].rel_path_key for k in arrived}

    # 로컬 이동(11): base에 있던 파일이 로컬에서 사라지고, 같은 (size, md5)를 가진
    # base 없는 로컬 신규가 **정확히 1건**일 때만 승격한다. 후보가 여럿이면 승격하지
    # 않는다 — 오판이 곧 원격 파일의 엉뚱한 이동이 되기 때문이다.
    # 원격에서도 옮긴 것은 뺀다 — 원격의 자리를 따르므로(아래 moved_remote), 여기서 옮겨 둔 것은 새
    # 파일이다. 짝지어 두고 아무 말도 안 하면, 옮겨 넣은 폴더가 웹에서 지워졌을 때 함께 휴지통에 간다.
    moved_local = {k: v for k, v in _detect_local_moves(base, local, remote, ctx, shut_out).items()
                   if k not in moved_remote}
    local_move_targets = {v[0] for v in moved_local.values()}

    keys = set(base) | set(local) | set(remote.entries) | set(remote.deleted_keys)
    keys |= set(remote.moved_out_keys)

    in_the_way: set[str] = set()        # 원격은 폴더인데 이 PC 에는 파일이 있는 자리
    file_here: set[str] = set()         # 같은 경우인데, 이번 델타에 그 폴더 자신은 없다
    for key in sorted(keys):            # 상위가 먼저 온다('a' < 'a/b')
        rec = base.get(key)
        entry = local.get(key)
        r = remote.entries.get(key)

        if rec is not None and rec.sync_status == "ignored":
            stats.unchanged += 1
            continue
        if entry is not None and not entry.is_dir and (
                r.is_dir if r is not None else rec is not None and bool(rec.is_dir)):
            (in_the_way if r is not None else file_here).add(key)

        # --- 이동 먼저 (결정표 11·12·13: "이동을 먼저 반영한 뒤 나머지를 재적용")
        if key in arrived:
            mv = moved_remote[key]
            out.append(Decision(
                case=3, kind=KIND_TOUCH_BASE, rel_path=mv.rel_path, key=mv.rel_path_key,
                local=local[mv.rel_path_key], remote=mv,
                reason=f"이 PC 에서도 이미 옮겨져 있음 — 기록만 맞춥니다({rec.rel_path} → {mv.rel_path})"))
            out.append(Decision(case=0, kind=KIND_FORGET, rel_path=rec.rel_path, key=key, base=rec,
                                clears=True,
                                reason=f"원격에서 {mv.rel_path}로 이동됨 — 옛 경로 기록 정리"))
            continue
        if key in moved_remote:
            mv = moved_remote[key]
            if key in arrived_at:
                # 여기 있는 것은 와 있는 다른 항목이다(사람이 새 것을 이 이름 위에 덮어 옮겼다).
                # 이 기록의 파일은 이 PC 에 없으니 새 자리에 받는다 — 하나뿐인 파일을 두 기록이
                # 나눠 가지면, 그것을 옮기고 나서 '사람이 지웠다'며 동료의 새 파일을 지운다.
                entry = None
            old = base.get(mv.rel_path_key)
            if (mv.is_dir and old is not None and old.file_id and old.file_id != mv.file_id
                    and old.file_id not in alive and not _left_over(old)):
                if old.file_id not in remote.away_ids:
                    stats.unknown_occupants += 1    # 옛 폴더가 지워졌는지 모른다 — 합치지 않는다
            moved = _remote_move(key, rec, entry, mv, ctx, stats,
                                 new_entry=local.get(mv.rel_path_key),
                                 merge=_may_merge(mv))
            if key in merging:
                own = key.removeprefix(mv.rel_path_key + "/")
                moved = [replace(d, distinct=apart, nested=f"{key}/{own}" in local) for d in moved]
            if (there := _collides(key)) or key in move_targets:
                # 이 자리를 비워야 풀린다. 폴더와 함께 갈 것이 아니면 폴더보다 먼저 옮기고,
                # 양쪽에서 고쳐 옮길 수 없는 것은 충돌 사본으로 비켜 둔다. 폴더와 함께 갈 것은
                # 건드리지 않는다 — 하나씩 먼저 보내면 폴더가 반쯤 옮겨진 채 멈출 수 있다.
                moved = [_vacate(d, bool(there) and there != mv.rel_path_key) for d in moved]
            out.extend(moved)
            # 떠난 자리에 다른 원격 파일이 와 있으면 옮긴 **뒤에** 받는다(이동이 먼저 실행된다 —
            # planner._ORDER). 이동이 실패해 자리가 비지 않으면 executor 가 덮지 않고 넘긴다.
            # 폴더와 그 안의 것, 로컬을 옮기지 않거나 옮길 자리가 이미 차 있는 경우는 여기서
            # 받지 않는다 — 부르는 쪽이 커서와 함께 적어 두고 다음 실행에서 다시 본다
            # (cli._left_behind).
            r = remote.entries.get(key)
            if (r is not None and not r.is_dir and key not in move_targets
                    and moved[0].kind == KIND_LOCAL_MOVE and mv.rel_path_key not in local):
                out.append(Decision(
                    case=2, kind=KIND_DOWNLOAD_NEW, rel_path=r.rel_path, key=key, remote=r,
                    reason=f"옮겨 간 자리에 새로 온 원격 파일(옛 파일은 {mv.rel_path})"))
            continue
        if (rec is not None and rec.is_dir and rec.file_id and entry is not None and entry.is_dir
                and r is not None and r.file_id == rec.file_id and _inside(key, moving_dirs)):
            # 경로는 그대로인데 담고 있던 폴더가 떠난다 — 새로 그 이름이 된 폴더로 옮겨 담은 것이다.
            # 함께 딸려 가지 않게 이것도 옮길 것으로 센다(갈 곳은 지금 그 자리).
            out.extend(_remote_move(key, rec, entry, r, ctx, stats, merge=True))
            continue
        if key in moved_local:
            new_key, new_entry = moved_local[key]
            stats.moves_remote += 1
            out.append(Decision(
                case=11, kind=KIND_REMOTE_MOVE, rel_path=rec.rel_path, key=key,
                is_dir=False, local=new_entry, base=rec, new_rel_path=new_entry.rel_path,
                reason=f"로컬에서 이동/개명됨 → 원격도 옮김: {new_entry.rel_path}"))
            continue
        if key in local_move_targets:
            continue            # 이동의 목적지 — 위에서 이미 처리했다
        if key in arrived_at:
            continue            # 와 있는 것이 이미 여기 있다 — 위에서 기록을 맞춘다
        if key in move_targets or _collides(key):
            if not _inside(key, moving_dirs) or _collides(key):     # 떠날 폴더와 함께 비워진다
                out.extend(_clear_target(
                    key, rec, entry, r, _left_over(rec),
                    unread=_unknown_locally(key, unobserved, all_unknown),
                    away=rec is not None and rec.file_id in remote.away_ids,
                    propagate_deletes=propagate_deletes, ctx=ctx, stats=stats))
            continue

        if _inside(key, in_the_way) or (rec is None and _inside(key, file_here)):
            continue            # 파일이 있는 자리에 온 폴더의 안 — 자리가 빈 다음 실행에서 받는다
        if (rec is not None and entry is not None and r is not None and rec.file_id
                and rec.file_id != r.file_id and bool(rec.is_dir) == entry.is_dir != r.is_dir):
            # 파일을 지운 자리에 같은 이름의 폴더가 생겼다(또는 그 반대). 이름이 바뀌어 온 것과
            # 같다 — 옛것을 치우기 전에는 놓을 수 없다. 온 것은 다음 실행이 받는다(_left_behind).
            if _left_over(rec):
                out.extend(_clear_target(key, rec, entry, r, True, unread=False,
                                         propagate_deletes=propagate_deletes, ctx=ctx, stats=stats))
            else:           # 지워진 것이 아니라 그대로 두는 것이다 — 말하지 않으면 왜 안 오는지 모른다
                out.append(Decision(
                    case=0, kind=KIND_REPORT, rel_path=entry.rel_path, key=key, is_dir=entry.is_dir,
                    local=entry, base=rec, remote=r,
                    reason=f"원격의 이 이름에는 다른 {'폴더가' if r.is_dir else '파일이'} 와 있습니다 — "
                           "이 PC 의 것을 다른 이름으로 바꾸면 받습니다"))
            continue

        r_observed = remote.observed(key)
        r_deleted = key in remote.deleted_keys
        r_moved_out = not r_deleted and (key in remote.moved_out_keys or (
            r is None and rec is not None and rec.file_id in hidden))

        if (key in shut_out and entry is None and r is None and not r_deleted
                and (not remote.is_complete or rec.file_id in hidden
                     or rec.file_id in remote.away_ids)):
            continue            # 제외한 것 — 사라진 것이 아니다. 되돌리면 그 기록으로 이어 간다
        if (rec is not None and entry is None and r is None and not r_deleted
                and (rec.file_id in remote.away_ids or rec.file_id in hidden)
                and not _unknown_locally(key, unobserved, all_unknown)):
            # 밖으로 옮겨진 것의 이 PC 사본을 사람이 치웠다. 기록이 남아 있으면, 나중에 돌아온 것을
            # '사람이 지운 것'으로 읽어 원격을 휴지통에 보낸다(2026-12-30 검토에서 재현).
            out.append(Decision(
                case=0, kind=KIND_FORGET, rel_path=rec.rel_path, key=key, is_dir=rec.is_dir,
                base=rec, reason="원격에서 이 PC 가 받지 않는 자리로 옮겨졌고 이 PC 에도 없음 — "
                                 "기록만 정리합니다"))
            continue
        if r_moved_out:
            out.append(Decision(
                case=0, kind=KIND_REPORT, rel_path=(rec.rel_path if rec else key), key=key,
                is_dir=bool(rec and rec.is_dir), base=rec, local=entry,
                reason=("원격에는 있지만 이 PC 에 담을 수 없는 이름이거나 제외한 자리입니다 — "
                        "로컬은 그대로 둡니다" if rec is not None and rec.file_id in unheld else
                        "원격에서 동기화 범위 밖으로 이동됨 — 로컬은 그대로 둡니다")))
            continue

        # 원격이 완전 뷰인데 없으면 '삭제', 델타에서 안 보이면 '모름'(I1)
        if r is None and not r_deleted and not remote.is_complete:
            if rec is None and entry is None:
                continue
            if rec is not None and entry is not None:
                # 로컬 변경만 판정하면 되는 상황 — 원격은 base와 같다고 본다
                stats.skipped_unobserved += 1
            elif rec is not None and entry is None:
                stats.skipped_unobserved += 1

        # 로컬이 안 보이는데 스캔이 그 경로를 확인하지 못했다면 '삭제'가 아니라 '모름'이다.
        # 백신 잠금·권한 오류로 디렉터리 나열이 중단된 것을 삭제로 읽으면, 일시적 IO 오류가
        # 그대로 원격 삭제로 전파된다(스캐너 주석이 호출측에 요구하는 확인이 바로 이것이다).
        if entry is None and rec is not None and _unknown_locally(key, unobserved, all_unknown):
            stats.skipped_local_unobserved += 1
            out.append(Decision(
                case=0, kind=KIND_REPORT, rel_path=rec.rel_path, key=key,
                is_dir=bool(rec.is_dir), base=rec, remote=r,
                reason="로컬 스캔이 이 경로를 확인하지 못했습니다 — 삭제로 판단하지 않습니다"))
            continue

        out.extend(_decide_one(key, rec, entry, r, r_deleted, r_observed,
                               propagate_deletes, ctx, stats, remote.is_complete))

    # 옮겨진 것은 아는데 지금 자리를 확인하지 못했다. 옛 자리에 올리면 그 파일이(또는 그것을 담은
    # 폴더가) 거기 없어 새것으로 올라가고, 같은 문서가 둘이 된다. 다음 실행이 자리를 찾은 뒤에 한다.
    # 지워졌다고 들었지만 확인하지 못한 것(remote.unverified)도 같다 — 되살린 폴더에 그 문서가 살아 있는데,
    # 여기서 고친 것이 새 문서로 올라갔다(2026-12-31 검토에서 재현).
    if unplaced or remote.unverified:
        wait = {id(d) for d in out
                if (d.kind == KIND_UPLOAD_VERSION and d.base is not None
                    and d.base.file_id in unplaced)
                or (d.kind in (KIND_UPLOAD_VERSION, KIND_UPLOAD_NEW, KIND_MKDIR_REMOTE)
                    and (d.key in remote.unverified or _inside(d.key, adrift)))
                or (d.kind == KIND_REMOTE_MOVE and _inside(path_key(d.new_rel_path), adrift))}
        # 그리로 옮기려던 것이 아직 들어 있는 폴더는 지우지 않는다 — 원격에서는 함께 휴지통에 간다.
        stay = [d.key for d in out if id(d) in wait and d.kind == KIND_REMOTE_MOVE]
        wait |= {id(d) for d in out if d.kind == KIND_REMOTE_TRASH and d.is_dir
                 and any(k.startswith(d.key + "/") for k in stay)}
        out = [replace(d, kind=KIND_REPORT, new_rel_path="",
                       reason="원격에서 옮겨졌거나 지워졌는데 지금 어떤지 확인하지 못했습니다 — 확인되면 "
                              "이 PC 에서 바꾼 것을 올립니다") if id(d) in wait else d for d in out]

    for rel, why in remote.unsyncable:
        out.append(Decision(case=0, kind=KIND_UNSYNCABLE, rel_path=rel,
                            key=path_key(rel), reason=why))
    # 원격에서는 상위 폴더 자리에 파일이 있다 — 올릴 곳이 없다. 두면 매 실행이 실패로 끝난다.
    files = {k for k, e in remote.entries.items() if not e.is_dir}
    files |= {d.key for d in out if d.kind == KIND_PROTECT and d.local is not None
              and d.local.is_dir}
    out = [replace(d, kind=KIND_PROTECT, remote=None,
                   reason="원격에서는 이 폴더의 이름을 파일이 쓰고 있어 올릴 곳이 없습니다 — 그대로 "
                          "둡니다(다른 폴더로 옮기면 올라갑니다)")
           if d.kind in (KIND_UPLOAD_NEW, KIND_MKDIR_REMOTE) and _inside(d.key, files) else d
           for d in out]
    return out, stats


def _other_kind(rec: FileRecord | None, entry: LocalEntry | None) -> bool:
    """이 PC 의 그 자리에 기록과 다른 종류(파일·폴더)가 있는가."""
    return (rec is not None and bool(rec.file_id) and entry is not None
            and bool(rec.is_dir) != entry.is_dir)


def _inside(key: str, tops: set[str]) -> bool:
    """key 가 tops 중 하나의 **하위**인가."""
    if not tops:
        return False
    parts = key.split("/")
    return any("/".join(parts[:i]) in tops for i in range(1, len(parts)))


def _vacate(d: Decision, before_folder: bool) -> Decision:
    """옮길 항목의 결정을, 그 자리를 **반드시 비우는** 것으로 바꾼다."""
    if d.kind == KIND_LOCAL_MOVE and before_folder:
        return replace(d, clears=True)
    if d.kind == KIND_PROTECT and _has_baseline(d.base):
        return replace(d, kind=KIND_CONFLICT, remote=None, clears=True,
                       lives_at=d.remote.rel_path if d.remote is not None else "",
                       reason="이 PC 와 원격에서 각각 고쳤고 이름도 바뀌었는데, 이 자리에 다른 "
                              "항목이 옮겨 옴 — 충돌 사본으로 남깁니다")
    return d


def _clear_target(key: str, rec: FileRecord | None, entry: LocalEntry | None,
                  r: RemoteEntry | None, left_over: bool, *, unread: bool, away: bool = False,
                  propagate_deletes: bool, ctx: _Ctx, stats: DiffStats) -> list[Decision]:
    """원격에서 다른 항목이 옮겨 온 자리에 **남아 있는 것**을 어떻게 할지.

    웹에서 G 를 지우고 F 를 G 로 바꾸면, 이 PC 의 옛 G 를 치우기 전에는 F 를 옮길 수 없다.
    예전에는 이 자리를 '이동의 목적지'라고 건너뛰어 아무도 옛 G 를 치우지 않았고, 개명은
    전체 순회를 해도 영영 막혔다(2026-12-30 재현).

    새 규칙을 만들지 않는다 — 옛것은 원격에서 지워진 것이므로 결정표의 '원격 삭제' 그대로다.
    삭제 관문(대량 삭제·무인 임계)도 똑같이 거친다. 다른 점은 둘뿐이다: 이동보다 먼저
    실행하고(clears), 이 PC 에서 고친 것은 그 이름으로 다시 올릴 수 없으므로(이미 다른 것이
    쓰고 있다) 충돌 사본으로 비켜 둔다 — 충돌이라 무인 실행에서는 하지 않는다.
    """
    if entry is not None and entry.is_dir and r is not None and r.is_dir:
        return []               # 폴더 자리에 폴더 — 지우지 않고 합친다(executor.local_move)
    if rec is not None and rec.sync_status in ("ignored", "unsyncable"):
        return []
    rel = entry.rel_path if entry is not None else rec.rel_path if rec is not None else key
    if entry is None and (rec is None or not rec.file_id
                          or (rec.is_dir and r is not None and r.is_dir)):
        return []               # 비어 있다. 남은 기록은 옮겨 온 것의 기록으로 바뀐다
    if entry is None and unread:
        return [Decision(case=0, kind=KIND_REPORT, rel_path=rel, key=key, base=rec, remote=r,
                         reason="로컬 스캔이 이 경로를 확인하지 못했습니다 — 옮겨 올 자리를 "
                                "비우지 않습니다")]
    if rec is None or not rec.file_id or _other_kind(rec, entry):
        if entry.is_dir:            # 이 PC 에만 있는 폴더
            return [Decision(case=3, kind=KIND_PROTECT, rel_path=rel, key=key, local=entry,
                             remote=r, reason="한쪽은 폴더, 한쪽은 파일 — 건드리지 않습니다")]
        return [Decision(case=3, kind=KIND_CONFLICT, rel_path=rel, key=key, local=entry,
                         base=rec, clears=True,
                         reason="원격에서 다른 항목이 이 이름으로 옮겨 옴 — 이 PC 의 파일은 "
                                "충돌 사본으로 남깁니다")]
    if away and entry is not None:
        return [Decision(case=0, kind=KIND_REPORT, rel_path=rel, key=key, local=entry, base=rec,
                         remote=r,
                         reason="다른 항목이 이 이름으로 옮겨 왔는데, 여기 있던 것은 원격에서 동기화 "
                                "범위 밖으로 이동돼 로컬에 그대로 둡니다 — 다른 이름으로 바꾸면 옮겨 "
                                "옵니다")]
    if not left_over:
        stats.unknown_occupants += 1
        return [Decision(case=0, kind=KIND_REPORT, rel_path=rel, key=key, local=entry, base=rec,
                         remote=r,
                         reason="다른 항목이 이 이름으로 옮겨 왔는데, 여기 있던 것이 원격에서 "
                                "지워졌는지 확인하지 못했습니다 — 그대로 둡니다")]
    out: list[Decision] = []
    for d in _decide_one(key, rec, entry, None, True, True, propagate_deletes, ctx, stats, False):
        if d.kind == KIND_UPLOAD_NEW:           # 결정표 10 — 고친 것이 이긴다. 다만 이름은 못 쓴다
            d = replace(d, kind=KIND_CONFLICT, clears=True,
                        reason="이 PC 에서 고친 파일인데, 원격에서는 지워지고 다른 파일이 이 "
                               "이름으로 옮겨 옴 — 충돌 사본으로 남깁니다")
        elif d.kind in (KIND_LOCAL_TRASH, KIND_FORGET):
            d = replace(d, clears=True)
        out.append(d)
    return out


def _remote_move(key: str, rec: FileRecord | None, entry: LocalEntry | None,
                 r: RemoteEntry, ctx: _Ctx, stats: DiffStats,
                 new_entry: LocalEntry | None = None, merge: bool = False) -> list[Decision]:
    """결정표 12: 원격에서 이동/개명됨 → 로컬도 옮긴다.

    로컬 수정이 끼어 있으면 원격 내용이 함께 바뀌었는지로 갈린다(UT-12, 2026-08-04):
    - 원격이 **자리만** 옮겼다(내용 불변) → 편집본을 새 경로로 함께 옮긴다. 편집은
      파일에 그대로 있고 base는 옛 기준선을 유지하므로 다음 패스 결정표 4가 올린다.
    - 원격 내용까지 바뀌었다(3중 발산) → 옮긴 뒤 덮으면 편집이 사라진다. 로컬은
      그대로 두고(PROTECT) 새 경로는 신규 수신한다.

    `new_entry`는 이동 목적지 키의 로컬 상태다. 목적지에 이미 로컬 파일이 있으면
    신규 수신으로 덮지 않고 보고만 한다.
    """
    rel = rec.rel_path if rec else key
    if entry is None:
        # 로컬에 원본이 없다 — 옮길 것이 없으니 새 경로로 새로 받는다.
        # 옛 키의 base 레코드는 **반드시 함께 정리한다.** 남겨 두면 그 키는 이후 어떤
        # 결정도 받지 못하는 유령이 되고(원격은 새 경로에서만 관측된다), 새 경로에는
        # file_id가 같은 레코드가 하나 더 생겨 이후 로컬 편집이 영원히 올라가지 않는다.
        out = [Decision(case=2, kind=(KIND_MKDIR_LOCAL if r.is_dir else KIND_DOWNLOAD_NEW),
                        rel_path=r.rel_path, key=r.rel_path_key, is_dir=r.is_dir,
                        remote=r, base=rec,
                        reason=f"원격에서 이동됨(로컬 원본 없음): {rel} → {r.rel_path}")]
        if rec is not None:
            # 폴더 이동보다 먼저 지운다(clears). 미루면 기록이 폴더와 함께 새 자리로 가서 '여기
            # 있던 파일'이 되고, 받기가 한 번 실패하면 사람이 지운 것으로 읽혀 원격이 휴지통에
            # 간다(2026-12-30 재현).
            out.append(Decision(case=0, kind=KIND_FORGET, rel_path=rel, key=key,
                                is_dir=bool(rec.is_dir), base=rec, clears=True,
                                reason=f"원격에서 {r.rel_path}로 이동됨 — 옛 경로 기록 정리"))
        return out

    def _fetch_new_path() -> Decision:
        """새 경로 처리: 비어 있으면 신규 수신, 로컬 파일이 이미 있으면 덮지 않는다."""
        if new_entry is None:
            return Decision(case=2, kind=KIND_DOWNLOAD_NEW, rel_path=r.rel_path,
                            key=r.rel_path_key, remote=r,
                            reason=f"원격 이동본을 새 경로로 받습니다({rel} → {r.rel_path})")
        return Decision(case=0, kind=KIND_REPORT, rel_path=r.rel_path,
                        key=r.rel_path_key, remote=r, local=new_entry,
                        reason=f"이동 목적지에 이미 로컬 파일이 있습니다 — "
                               f"덮지 않습니다({rel} → {r.rel_path})")

    # 기준선이 없으면 로컬이 수정됐는지 알 수 없다 — 옮긴 뒤 원격본으로 덮으면 편집이
    # 사본도 없이 사라진다. 이동이 끼었을 뿐 "어느 쪽이 최신인지 모른다"는 사실은 같으므로
    # _decide_one의 '기준선 없음 → PROTECT'와 같은 판단이어야 한다.
    if rec is not None and not rec.is_dir and not _has_baseline(rec):
        return [
            Decision(case=13, kind=KIND_PROTECT, rel_path=rel, key=key, local=entry,
                     base=rec, remote=r,
                     reason="원격은 이동, 로컬 기준선 없음 — 로컬을 그대로 두고 "
                            "'dsync reconcile'로 대조하세요"),
            _fetch_new_path(),
        ]

    if rec is not None and not rec.is_dir and _has_baseline(rec) and not _meta_same(rec, entry):
        lm = ctx.local_md5(entry)
        if lm and lm.lower() != (rec.local_md5 or "").lower() and _remote_changed(rec, r):
            # 3중 발산(이동 + 원격 내용 수정 + 로컬 수정)만 보호한다. 원격이 자리만
            # 옮긴 경우는 아래 공통 LOCAL_MOVE로 떨어져 편집본이 함께 이동한다.
            return [
                Decision(case=13, kind=KIND_PROTECT, rel_path=rel, key=key, local=entry,
                         base=rec, remote=r,
                         reason="원격은 이동+수정, 로컬도 수정 — 로컬을 그대로 두고 보고만 합니다"),
                _fetch_new_path(),
            ]

    stats.moves_local += 1
    out = [Decision(case=12, kind=KIND_LOCAL_MOVE, rel_path=rel, key=key,
                    is_dir=r.is_dir, local=entry, remote=r, base=rec,
                    new_rel_path=r.rel_path, merge=merge and r.is_dir,
                    reason=f"원격에서 이동/개명됨 → 로컬도 옮김: {r.rel_path}")]

    # 결정표 13: 이동 **먼저** 반영한 뒤 나머지를 재적용한다.
    # 옮기기만 하고 끝내면 executor가 새 remote_version을 base에 기록하므로, 같은 작업에서
    # 함께 일어난 원격 내용 수정이 '이미 받은 것'으로 둔갑해 영원히 로컬에 도달하지 않는다.
    # (웹 UI에서 이름 바꾸고 바로 편집하는 것은 아주 흔한 동작이다.)
    if rec is not None and not r.is_dir and _remote_changed(rec, r):
        out.append(Decision(case=13, kind=KIND_DOWNLOAD_UPDATE, rel_path=r.rel_path,
                            key=r.rel_path_key, local=entry, remote=r, base=rec,
                            reason=f"이동과 함께 원격 내용도 수정됨(version "
                                   f"{rec.remote_version} → {r.version}) — 옮긴 뒤 받습니다"))
    return out


def _detect_local_moves(base: dict[str, FileRecord], local: dict[str, LocalEntry],
                        remote: RemoteView, ctx: _Ctx, shut_out: frozenset[str],
                        ) -> dict[str, tuple[str, LocalEntry]]:
    """'사라진 base' × 'base 없는 로컬 신규'를 (size, md5)로 짝지어 이동으로 승격한다.

    승격 조건을 엄격히 둔다 — 잘못 짝지으면 원격 파일을 엉뚱한 곳으로 옮기는 결과가 된다.
      · 양쪽 모두 후보가 정확히 1건
      · 크기가 같고 MD5가 같음
      · 원격이 그 파일을 삭제했다고 관측하지 않았음(그 경우는 결정표 10이 우선)
      · 그 자리의 원격이 다른 파일(다른 file_id)로 바뀌지 않았음 — 지우고 같은 이름으로 다시
        올린 것이다. 옮길 옛 파일은 휴지통에 있고, 새 파일은 이 판정에 가려 오지 않는다
      · 원격이 살아 있음 — 전체 뷰에서는 삭제가 deleted_keys 로 오지 않고, 폴더 삭제는 폴더 하나의
        소식으로만 올 수 있다. 휴지통에 든 것을 옮기면 사람의 파일이 지워진 문서의 것으로 적혀,
        다음 실행이 휴지통에 보낸다
      · 원격이 동기화 범위 밖에 있지 않음 — 이 PC 에 남은 사본의 이름을 바꾼 것인데 원본을
        옮기면, 동료가 보관함에 넣어 둔 파일을 도로 끌어온다. 새 파일로 올린다
      · 이 PC 의 옛 자리가 정말 비었음 — 제외한 폴더의 것은 스캔에 없을 뿐 거기 있다(shut_out).
        그것을 다른 데로 복사했을 뿐인데 원본을 옮기게 된다
    """
    def _replaced(k: str, rec: FileRecord) -> bool:
        r = remote.entries.get(k)
        return r is not None and bool(r.file_id) and r.file_id != rec.file_id

    alive = remote.alive_ids()
    gone = [
        (k, rec) for k, rec in base.items()
        if not rec.is_dir and rec.file_id and _has_baseline(rec)
        and not remote.is_gone(rec.file_id, alive)
        and k not in local and k not in shut_out
        and k not in remote.deleted_keys and not _replaced(k, rec)
        and (rec.file_id in alive or not _inside(k, remote.deleted_keys))
        and rec.file_id not in remote.away_ids and k not in remote.moved_out_keys
    ]
    fresh = [
        (k, e) for k, e in local.items()
        if not e.is_dir and k not in base and k not in remote.entries
    ]
    if not gone or not fresh:
        return {}

    by_size: dict[int, list[tuple[str, LocalEntry]]] = {}
    for k, e in fresh:
        if e.size is not None:
            by_size.setdefault(int(e.size), []).append((k, e))

    out: dict[str, tuple[str, LocalEntry]] = {}
    taken: set[str] = set()
    for k, rec in gone:
        if rec.local_size is None:
            continue
        cands = [c for c in by_size.get(int(rec.local_size), []) if c[0] not in taken]
        if len(cands) != 1:
            continue                       # 후보가 0건이거나 여럿이면 승격하지 않는다
        nk, entry = cands[0]
        # 같은 크기의 다른 base가 이 후보를 노리고 있으면 짝짓기가 모호하다 — 포기.
        rivals = [1 for _k2, r2 in gone
                  if _k2 != k and r2.local_size is not None
                  and int(r2.local_size) == int(rec.local_size)]
        if rivals:
            continue
        lm = ctx.local_md5(entry)
        if not lm or lm.lower() != (rec.local_md5 or "").lower():
            continue
        taken.add(nk)
        out[k] = (nk, entry)
    return out


def _decide_one(key: str, rec: FileRecord | None, entry: LocalEntry | None,
                r: RemoteEntry | None, r_deleted: bool, r_observed: bool,
                propagate_deletes: bool, ctx: _Ctx, stats: DiffStats,
                remote_complete: bool) -> list[Decision]:
    """키 하나에 대한 결정표 적용."""
    rel = (entry.rel_path if entry is not None
           else r.rel_path if r is not None
           else rec.rel_path if rec is not None else key)
    is_dir = bool((entry and entry.is_dir) or (r and r.is_dir) or (rec and rec.is_dir))

    # 원격이 '완전 뷰에서 부재' = 삭제로 본다. 델타에서 안 보이는 것은 삭제가 아니다(I1).
    r_absent = r_deleted or (r is None and remote_complete)

    if _other_kind(rec, entry):
        # 이 PC 의 것은 기록된 그 항목이 아니다 — 폴더를 지우고 같은 이름의 파일을 만들었다(또는
        # 그 반대). 기록대로 읽으면 원격에서 옛 폴더가 지워졌다고 새 파일이 휴지통으로 가고,
        # 원격에도 새 파일이 와 있으면 '변경 없음'으로 지나친다(2026-12-30 재현).
        if not r_absent and (r is None or r.is_dir != entry.is_dir):
            return [Decision(case=3, kind=KIND_PROTECT, rel_path=rel, key=key, local=entry,
                             remote=r, reason="한쪽은 폴더, 한쪽은 파일 — 건드리지 않습니다")]
        rec = None              # 원격의 옛것도 없다 — 새것으로 본다
        is_dir = entry.is_dir
    elif entry is None and r is not None and rec is not None and bool(rec.is_dir) != r.is_dir:
        rec, is_dir = None, r.is_dir        # 이 PC 에는 없고, 온 것은 기록의 것과 종류가 다른 새것이다

    # ---------- base 없음 (1·2·3) ----------
    if rec is None or not rec.file_id:
        if entry is not None and (r is None or r_deleted):
            if is_dir:
                return [Decision(case=1, kind=KIND_MKDIR_REMOTE, rel_path=rel, key=key,
                                 is_dir=True, local=entry, reason="로컬 신규 폴더")]
            return [Decision(case=1, kind=KIND_UPLOAD_NEW, rel_path=rel, key=key,
                             local=entry, base=rec, reason="로컬 신규")]
        if entry is None and r is not None:
            if r.is_dir:
                return [Decision(case=2, kind=KIND_MKDIR_LOCAL, rel_path=rel, key=key,
                                 is_dir=True, remote=r, reason="원격 신규 폴더")]
            return [Decision(case=2, kind=KIND_DOWNLOAD_NEW, rel_path=rel, key=key,
                             remote=r, base=rec, reason="원격 신규")]
        if entry is not None and r is not None:
            # 3번: 양쪽 신규. 같은 내용이면 병합(기록만), 다르면 양쪽 보존.
            if entry.is_dir and r.is_dir:
                return [Decision(case=3, kind=KIND_TOUCH_BASE, rel_path=rel, key=key,
                                 is_dir=True, local=entry, remote=r,
                                 reason="양쪽에 같은 폴더가 있음 — 기록만 맞춥니다")]
            if entry.is_dir != r.is_dir:
                return [Decision(case=3, kind=KIND_PROTECT, rel_path=rel, key=key,
                                 local=entry, remote=r,
                                 reason="한쪽은 폴더, 한쪽은 파일 — 건드리지 않습니다")]
            same = ctx.same_content(entry, r)
            if same is True:
                return [Decision(case=3, kind=KIND_TOUCH_BASE, rel_path=rel, key=key,
                                 local=entry, remote=r,
                                 reason="양쪽에 같은 내용이 있음 — 전송 없이 기준선만 기록")]
            return [Decision(case=3, kind=KIND_CONFLICT, rel_path=rel, key=key,
                             local=entry, remote=r,
                             reason=("양쪽에 서로 다른 파일이 있음" if same is False
                                     else "양쪽에 파일이 있으나 내용을 대조하지 못함"))]
        return []       # base도 로컬도 원격도 없음 — 있을 수 없지만 무해하게 무시

    # ---------- 폴더 ----------
    if rec.is_dir or is_dir:
        return _decide_dir(key, rel, rec, entry, r, r_absent, r_observed,
                           propagate_deletes, remote_complete)

    # ---------- base 있음 (4~10) ----------
    local_present = entry is not None
    if not _has_baseline(rec) and local_present:
        # 기준선이 없으면 어느 쪽이 최신인지 알 수 없다. M1 push의 '보류'와 같은 처리.
        return [Decision(case=0, kind=KIND_PROTECT, rel_path=rel, key=key, local=entry,
                         remote=r, base=rec,
                         reason="로컬 기준선 없음 — 'dsync reconcile'로 원격과 대조하세요")]

    local_changed = False
    if local_present:
        if not _meta_same(rec, entry):
            lm = ctx.local_md5(entry)
            if lm is None:
                return [Decision(case=0, kind=KIND_PROTECT, rel_path=rel, key=key,
                                 local=entry, remote=r, base=rec,
                                 reason="로컬 내용을 읽지 못해 판정할 수 없습니다")]
            local_changed = lm.lower() != (rec.local_md5 or "").lower()

    remote_changed = bool(r is not None and _remote_changed(rec, r))

    # 9·10: 삭제 vs 수정 — **보존이 이긴다**(I2)
    # 여기서 쓰는 것은 r_deleted가 아니라 r_absent다. 전체 뷰에서 목록에 없는 것도
    # '원격에서 사라짐'이다 — 톰스톤(changes deleted)이 올 때만 삭제로 보면 전체
    # 재조정이 원격 삭제를 영원히 못 잡는다.
    if not local_present and r_absent:
        return [Decision(case=0, kind=KIND_FORGET, rel_path=rel, key=key, base=rec,
                         reason="양쪽에서 사라짐 — 기록만 정리합니다")]
    if not local_present and remote_changed:
        return [Decision(case=9, kind=KIND_DOWNLOAD_NEW, rel_path=rel, key=key, remote=r,
                         base=rec,
                         reason="로컬 삭제 vs 원격 수정 — 보존 우선으로 원격본을 되받습니다")]
    if not local_present and r is not None and r.file_id and rec.file_id \
            and r.file_id != rec.file_id:
        # 내용이 같아도 사람이 지운 그 파일이 아니다(폴더도 이렇게 본다 — _decide_dir). 삭제로
        # 판정하면 executor 가 id 가 다르다며 막고, 다음 실행도 같은 판정이라 영영 멈춘다.
        return [Decision(case=9, kind=KIND_DOWNLOAD_NEW, rel_path=rel, key=key, remote=r,
                         base=rec,
                         reason="로컬에서 지운 뒤 원격에 다시 올라온 파일 — 보존 우선으로 받습니다")]
    if local_changed and r_absent:
        return [Decision(case=10, kind=KIND_UPLOAD_NEW, rel_path=rel, key=key, local=entry,
                         base=rec,
                         reason="로컬 수정 vs 원격 삭제 — 보존 우선으로 다시 올립니다")]

    # 로컬에 없는 파일에는 서로 다른 두 상황이 섞여 있다(폴더판 _decide_dir와 같은 구분).
    #   (a) 아직 한 번도 받은 적 없음(init 직후) → 받아야 한다
    #   (b) 받았었는데 사용자가 지웠음 → 결정표 7(로컬 삭제)
    # 구분하지 않고 전부 (b)로 보면, **새 PC에서 init 직후 첫 sync가 원격 파일을 전부
    # 휴지통으로 보낸다**(삭제 전파가 켜져 있을 때). init은 원격 상태만 기록하고 파일은
    # 받지 않으므로 이 상태가 정상적으로 발생한다.
    # 판별: 기준선(local_md5)이 있으면 한 번은 로컬에 실현됐던 것이다.
    if not local_present and r is not None and not _has_baseline(rec):
        return [Decision(case=2, kind=KIND_DOWNLOAD_NEW, rel_path=rel, key=key,
                         remote=r, base=rec,
                         reason="원격에 있고 로컬에 아직 받지 않음")]

    # 7: 로컬 삭제 · 원격 불변
    if not local_present:
        if not r_absent and not r_observed:
            return [Decision(case=7, kind=KIND_REPORT, rel_path=rel, key=key, base=rec,
                             reason="로컬에서 사라짐 (원격 상태 미확인 — 'dsync sync --full'로 확인)")]
        if not propagate_deletes:
            return [Decision(case=7, kind=KIND_REPORT, rel_path=rel, key=key, base=rec,
                             remote=r,
                             reason="로컬에서 사라짐 — 삭제 전파가 꺼져 있어 보고만 합니다")]
        return [Decision(case=7, kind=KIND_REMOTE_TRASH, rel_path=rel, key=key, base=rec,
                         remote=r, reason="로컬에서 삭제됨 → 원격을 휴지통으로")]

    # 8: 원격 삭제 · 로컬 불변
    if r_absent and not local_changed:
        if not propagate_deletes:
            return [Decision(case=8, kind=KIND_REPORT, rel_path=rel, key=key, base=rec,
                             local=entry,
                             reason="원격에서 삭제됨 — 삭제 전파가 꺼져 있어 보고만 합니다")]
        return [Decision(case=8, kind=KIND_LOCAL_TRASH, rel_path=rel, key=key, base=rec,
                         local=entry, reason="원격에서 삭제됨 → 로컬을 휴지통으로")]

    # 4·5·6
    if local_changed and remote_changed:
        same = ctx.same_content(entry, r) if r is not None else None
        if same is True:
            return [Decision(case=6, kind=KIND_TOUCH_BASE, rel_path=rel, key=key,
                             local=entry, remote=r, base=rec,
                             reason="양쪽이 바뀌었으나 내용이 같음 — 기준선만 갱신(가짜 충돌)")]
        return [Decision(case=6, kind=KIND_CONFLICT, rel_path=rel, key=key, local=entry,
                         remote=r, base=rec,
                         reason=("양쪽에서 수정됨" if same is False
                                 else "양쪽에서 수정됨(내용 대조 실패)"))]
    if local_changed:
        return [Decision(case=4, kind=KIND_UPLOAD_VERSION, rel_path=rel, key=key,
                         local=entry, remote=r, base=rec, reason="로컬에서 수정됨")]
    if remote_changed:
        return [Decision(case=5, kind=KIND_DOWNLOAD_UPDATE, rel_path=rel, key=key,
                         local=entry, remote=r, base=rec,
                         reason=f"원격에서 수정됨(version {rec.remote_version} → {r.version})")]

    stats.unchanged += 1
    return []


def _decide_dir(key: str, rel: str, rec: FileRecord, entry: LocalEntry | None,
                r: RemoteEntry | None, r_absent: bool, r_observed: bool,
                propagate_deletes: bool, remote_complete: bool) -> list[Decision]:
    """폴더는 내용이 없으므로 존재/부재만 본다. 삭제는 하위에 재귀 적용된다(C5)."""
    if (entry is not None and r is not None and rec.is_dir
            and rec.sync_status == "pending_upload" and rec.file_id == r.file_id):
        # 원격 삭제가 실패한 폴더가 그 뒤 다시 생겼다 — 표시를 거둔다. 두면 매번 메타를 다시 묻는다.
        return [Decision(case=0, kind=KIND_TOUCH_BASE, rel_path=rel, key=key, is_dir=True,
                         local=entry, remote=r, base=rec, reason="양쪽에 있는 폴더 — 기록만 맞춥니다")]
    if entry is not None and (r is not None or not r_observed):
        return []                                  # 양쪽에 있음 — 할 일 없음
    if entry is None and r is not None:
        # 로컬에 없는 원격 폴더에는 두 가지 서로 다른 상황이 섞여 있다.
        #   (a) 아직 한 번도 만든 적 없음(init 직후) → 만들어야 한다
        #   (b) 만들었었는데 사용자가 지웠음 → 결정표 7(로컬 삭제)로 가야 한다
        # 구분하지 않고 항상 (a)로 처리하면 사용자가 지운 폴더가 매 실행 조용히 되살아나고,
        # 반대로 항상 (b)로 처리하면 init 직후 첫 sync가 원격 폴더를 전부 휴지통으로 보낸다.
        # 폴더는 내용 해시가 없으므로 '로컬에 실현된 적이 있는가'를 sync_status로 판별한다
        # (executor가 MKDIR_LOCAL 성공 시에만 'synced'로 기록한다).
        # 폴더의 'pending_upload'는 (b)다 — 로컬에 있던 폴더의 일을 원격에 반영하다 멈췄다는
        # 표시이고, 원격 삭제가 실패·중단된 폴더가 이것을 단다. (a)로 읽으면 일시 오류 한 번에
        # 삭제를 잊고 폴더를 되살려, 빈 폴더가 양쪽에 계속 남는다(2026-12-30 재현).
        # 기록이 파일의 것이면 이 폴더는 여기 온 적이 없다 — 파일 자리에 폴더가 새로 생긴 것이다.
        # id 가 다르면 지운 그 폴더가 아니다. 기록의 id 는 다른 자리에 살아 있을 수 있어(중단된
        # 실행이 남긴 옛 기록), 그것을 지우면 이름이 바뀐 폴더가 통째로 휴지통에 간다.
        if (not rec.is_dir or rec.sync_status not in ("synced", "pending_upload")
                or (r.file_id and r.file_id != rec.file_id)):
            return [Decision(case=2, kind=KIND_MKDIR_LOCAL, rel_path=rel, key=key,
                             is_dir=True, remote=r, base=rec,
                             reason="원격 폴더 — 로컬에 생성")]
        if not propagate_deletes:
            return [Decision(case=7, kind=KIND_REPORT, rel_path=rel, key=key, is_dir=True,
                             base=rec, remote=r,
                             reason="로컬에서 폴더가 사라짐 — 삭제 전파가 꺼져 있어 보고만 합니다"
                                    " (다시 만들지 않습니다)")]
        return [Decision(case=7, kind=KIND_REMOTE_TRASH, rel_path=rel, key=key, is_dir=True,
                         base=rec, remote=r,
                         reason="로컬에서 폴더가 삭제됨 → 원격을 휴지통으로")]
    if entry is not None and r_absent:
        if not propagate_deletes:
            return [Decision(case=8, kind=KIND_REPORT, rel_path=rel, key=key, is_dir=True,
                             base=rec, local=entry,
                             reason="원격에서 폴더가 사라짐 — 삭제 전파가 꺼져 있어 보고만 합니다")]
        return [Decision(case=8, kind=KIND_LOCAL_TRASH, rel_path=rel, key=key, is_dir=True,
                         base=rec, local=entry,
                         reason="원격에서 폴더가 삭제됨 → 로컬 폴더를 휴지통으로")]
    if entry is None and r_absent:
        return [Decision(case=0, kind=KIND_FORGET, rel_path=rel, key=key, is_dir=True,
                         base=rec, reason="양쪽에서 폴더가 사라짐 — 기록만 정리합니다")]
    # 로컬에만 없다(원격에는 있다). 삭제 전파 여부에 따라 원격 휴지통 또는 보고.
    if not r_observed:
        return [Decision(case=7, kind=KIND_REPORT, rel_path=rel, key=key, is_dir=True,
                         base=rec, reason="로컬에서 폴더가 사라짐(원격 상태 미확인)")]
    if not propagate_deletes:
        return [Decision(case=7, kind=KIND_REPORT, rel_path=rel, key=key, is_dir=True,
                         base=rec, reason="로컬에서 폴더가 사라짐 — 보고만 합니다")]
    return [Decision(case=7, kind=KIND_REMOTE_TRASH, rel_path=rel, key=key, is_dir=True,
                     base=rec, remote=r, reason="로컬에서 폴더가 삭제됨 → 원격을 휴지통으로")]
