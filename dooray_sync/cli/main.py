"""dsync CLI 진입점 — 규약 §11.

    dsync init      토큰 확인 → 드라이브 선택 → 로컬 루트 지정 → 설정/DB 생성
                    → 원격 전체 순회로 files 테이블 구축 → changes 커서를 live tip으로 전진
    dsync status    설정/DB 요약, sync_status별 건수, 커서, 마지막 동기화 시각
    dsync push      로컬 → 원격 단방향. **원격의 어떤 것도 삭제·이동하지 않는다.**
    dsync pull      원격 → 로컬 단방향. **수정된 로컬 파일은 절대 덮어쓰지 않는다.**
    dsync doctor    토큰/연결/rate-limit/긴 경로/DB 무결성 점검

M1 범위이므로 삭제 전파는 어느 방향으로도 하지 않는다(구현계획서 §5 M1).
로컬에서 사라진 항목·원격에서 사라진 항목은 **보고만** 한다.

종료코드: 0 성공 / 1 실패 / 2 설정·토큰 문제 / 3 잠금 실패 / 4 무인 보류(사람 확인 필요).
"""
from __future__ import annotations

import dataclasses
import datetime as _dt
import json
import os
import sqlite3
import sys
import unicodedata
import uuid
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Iterator, NamedTuple

# 규약 §0-1: 진입점에서 즉시 UTF-8 재설정. import 부수효과지만 여기가 유일한 진입점이고,
# 아래 import들이 한국어 메시지를 출력할 수 있으므로 가장 먼저 해야 한다.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    except (AttributeError, ValueError, OSError):
        pass  # 파이프·리다이렉트 등 reconfigure 불가 스트림 — 기본 인코딩으로 진행

# truststore 주입(SSL 검사망 대응)은 api/client.py에 있다 — HTTP 단일 관문이라
# sync_here 등 in-process 호출 경로까지 전부 지나가기 때문이다.

import typer

from .. import __version__
from ..api.client import DoorayApiError, DoorayClient
# NO_ACCESS_AUTHORITY: resolve --keep remote의 원격 사본 정리(-15700100 관용)가 참조.
# import 누락 상태로 배포돼 그 오류 경로에서 NameError가 났다(2026-08-07 설계 검토에서 발견).
from ..api.drive import NO_ACCESS_AUTHORITY, DriveAPI
from ..api.models import RemoteFile
from ..auth import TokenNotFound, get_token, mask
from ..config import (
    DEFAULT_EXCLUDE,
    Profile,
    config_exists,
    config_path,
    db_path,
    load_config,
    lock_path,
    save_config,
    state_dir,
)
from ..core.differ import (
    KIND_CONFLICT, KIND_LOCAL_TRASH, KIND_REMOTE_MOVE, KIND_REMOTE_TRASH, KIND_UPLOAD_NEW,
    KIND_UPLOAD_VERSION, DiffStats, _remote_changed, conflict_copy_name, diff,
)
from ..core.executor import SyncExecutor
from ..core.journal import SyncJournal, recover
from ..core.planner import (
    ACTION_LABEL, TRASH_KINDS, BulkDeleteAbort, effective_delete_count,
)
from ..core.planner import plan as build_plan
from ..core.remote import (
    DEFAULT_PROBE_BUDGET,
    REFUSED_RUNS,
    RemoteCollector,
    RemoteRootError,
    iter_known_by_file_id,
    rel_from_remote,
    resolve_remote_root_anchored,
)
from ..core.scanner import LocalScanner
from ..logging_setup import current_log_path, setup_logging
from ..store.db import (
    META_LAST_FULL_SCAN,
    META_ASK_FIRST,
    META_CAME_BACK,
    META_GONE_FOLDERS,
    META_LEFT_BEHIND,
    META_MAYBE_IN,
    META_MOVED_OUT,
    META_OUTSIDE_TOLD,
    META_RECHECK_FULL,
    META_REFUSALS,
    META_UNASKED,
    META_REMOTE_ROOT_ID,
    META_UNDONE_LOCAL_TRASH,
    FileRecord,
    Store,
    now_iso,
)
from ..util.hashing import md5_file
from ..util.lock import AlreadyRunning, SingleInstanceLock
from ..util.trash import unavailable_reason as trash_unavailable_reason
from ..util.paths import (
    ext_path,
    local_path,
    name_issue,
    path_key,
    real_path,
    rel_posix,
    server_name_will_differ,
    to_nfc,
)
from ..util.trash import send_to_trash

# ---------------------------------------------------------------------------
# 상수
# ---------------------------------------------------------------------------

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_CONFIG = 2
EXIT_LOCK = 3
# 무인 실행(--unattended)이 위험 신호를 보고 **아무것도 하지 않고** 물러난 상태.
# 실패(1)와 구분한다 — 재시도로 풀리지 않고 사람의 확인이 필요하다(설계 §5.3).
EXIT_HELD = 4

# status가 읽는 meta 키. db.py의 META_LAST_FULL_SCAN(init/전체 재조정)과 별개로
# 명령별 마지막 수행 시각을 남긴다.
META_LAST_PUSH_AT = "last_push_at"
META_LAST_PULL_AT = "last_pull_at"

# dry-run 표에 한 번에 찍는 최대 행 수. 수만 건짜리 계획을 콘솔에 다 쏟지 않는다.
_MAX_PLAN_ROWS = 200
_MAX_GONE_FOLDERS = 2000

# 충돌 해결 선택지 — 번호와 이름을 **둘 다** 받는다.
# 번호를 넣은 이유: 매 건마다 'both/local/remote'를 타이핑하게 하면 오타가 잦고,
# 예전 코드는 오타를 만나면 그 건을 조용히 건너뛰었다(사용자 피드백 2026-09-04).
# --keep 은 이름만 받던 기존 계약을 유지하므로 이름 쪽을 지우면 안 된다.
_KEEP_CHOICES = ("both", "local", "remote")
_KEEP_BY_NUM = {"1": "both", "2": "local", "3": "remote"}


def _normalize_keep(raw: str) -> str:
    """'1'·'both' 등 입력 하나를 정본 이름으로. 알 수 없으면 ''."""
    s = (raw or "").strip().lower()
    if s in _KEEP_BY_NUM:
        return _KEEP_BY_NUM[s]
    return s if s in _KEEP_CHOICES else ""


# '그만'은 _KEEP_BY_NUM 에 넣지 않는다 — 그 표는 `--keep` 검증과 공유하므로
# `--keep 0` 이 조용히 통과해 _resolve_one 에 알 수 없는 pick 이 들어간다.
_QUIT_WORDS = ("0", "q", "quit", "그만")


def _prompt_keep(tries: int = 3, *, allow_quit: bool = False) -> str:
    """번호(또는 이름)로 충돌 선택지 하나를 받는다. 못 받으면 ''.

    allow_quit 이면 0/q/그만 에 'quit' 을 돌려준다 — 대화형 루프에만 준다.
    `--keep` 검증은 _normalize_keep 을 그대로 쓰므로 영향이 없다.

    **반드시 유한하다.** EOF/Ctrl+C면 즉시 그만두고, 오입력도 tries회까지만
    되묻는다 — isatty()가 True인데 stdin이 EOF인 환경이 실재하므로(Windows의
    NUL은 문자 장치다) 무한 루프를 만들면 그 환경에서 창이 영영 멈춘다.
    """
    for _ in range(max(1, tries)):
        try:
            raw = input("    번호를 고르세요 [1]: ").strip()
        except (EOFError, KeyboardInterrupt, OSError, ValueError):
            _out("")
            return ""
        if allow_quit and raw.lower() in _QUIT_WORDS:
            return "quit"
        pick = _normalize_keep(raw or "1")
        if pick:
            return pick
        _err("    1, 2, 3 중 하나를 고르세요(both/local/remote 도 됩니다)."
             + (" 그만두려면 0." if allow_quit else ""))
    return ""


def _ask_apply_rest(pick: str, remaining: int) -> bool:
    """남은 전부에 같은 선택을 적용할지 **한 번** 묻는다. 기본은 '아니오'.

    왜 번호 목록에 '4) 전부'를 끼워 넣지 않았나 — AGENTS.md 「넘지 말아야 할 선」이
    영향 범위가 그 항목 하나로 닫히는 선택만 번호로 주라고 한다. 그래서 순서를
    뒤집었다: 1건을 **실제로 처리해 결과를 보여 준 뒤**, 남은 건수를 밝히고 별도
    질문으로 동의를 받는다. 오타 하나가 3,869건을 움직이지 못한다.

    안전한 이유는 되돌릴 수 있기 때문이다 — 어느 선택지도 영구 삭제하지 않는다
    (로컬·원격 모두 휴지통). 되돌릴 수 없는 전역 스위치(`--assume-local-newer`)와
    같은 자리에 두지 않는 근거가 그것이다.

    EOF·Ctrl+C·죽은 스트림은 전부 '아니오'다. 배치 UI가 ANY-KEY 를 훈련시켜 두어
    타입어헤드가 그대로 답이 되는 일이 있으므로, 안전한 쪽으로 떨어뜨린다.
    """
    if remaining <= 0 or sys.stdin is None or sys.stdout is None:
        return False
    label = {"both": "둘 다 유지", "local": "내 사본을 원래 자리로",
             "remote": "사본 버림"}.get(pick, pick)
    _out("")
    _out(f"    남은 {remaining}건도 전부 '{pick} — {label}' 로 처리할까요?")
    _out("    (되돌릴 수 있습니다 — 어느 쪽도 영구 삭제하지 않고 휴지통으로 갑니다)")
    try:
        ans = input("    전부 같게 [y/N]: ").strip().lower()
    except (EOFError, KeyboardInterrupt, OSError, ValueError):
        _out("")
        return False
    return ans in ("y", "yes", "예")

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Dooray Drive 로컬 동기화 CLI (M1: 수동 단방향 push/pull)",
)


# ---------------------------------------------------------------------------
# 출력 유틸
# ---------------------------------------------------------------------------


def _out(msg: str = "") -> None:
    # flush 고정: stdout은 리다이렉트되면 블록 버퍼링이라 stderr(무버퍼) 경고와
    # 순서가 뒤집힌다. 어떤 경고가 어느 단계에서 났는지가 진단의 핵심이라 순서를 지킨다.
    print(msg, flush=True)


def _err(msg: str = "") -> None:
    print(msg, file=sys.stderr, flush=True)


def _dw(s: object) -> int:
    """한글·전각 문자를 2칸으로 계산한 표시 너비. 표 정렬용."""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in str(s))


def _pad(s: object, width: int) -> str:
    return str(s) + " " * max(0, width - _dw(s))


def _kv(rows: list[tuple[str, object]], indent: str = "  ") -> None:
    if not rows:
        return
    w = max(_dw(k) for k, _ in rows)
    for k, v in rows:
        _out(f"{indent}{_pad(k, w)} : {v}")


def _table(headers: list[str], rows: list[list[object]], indent: str = "  ") -> None:
    if not rows:
        return
    widths = [_dw(h) for h in headers]
    for r in rows:
        for i, cell in enumerate(r):
            widths[i] = max(widths[i], _dw(cell))
    _out(indent + "  ".join(_pad(h, widths[i]) for i, h in enumerate(headers)))
    _out(indent + "  ".join("-" * widths[i] for i in range(len(headers))))
    for r in rows:
        _out(indent + "  ".join(_pad(c, widths[i]) for i, c in enumerate(r)))


def _human_size(n: int | None) -> str:
    if n is None:
        return "-"
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f}{unit}" if unit == "B" else f"{size:.1f}{unit}"
        size /= 1024
    return f"{size:.1f}TB"


def _section(title: str) -> None:
    _out("")
    _out(f"== {title}")


class _Progress:
    """긴 순회의 진행 표시. tty면 한 줄을 갱신하고, 아니면 일정 간격으로 줄을 남긴다."""

    def __init__(self, label: str, every: int = 100) -> None:
        self.label = label
        self.every = max(1, every)
        self.n = 0
        self._tty = bool(getattr(sys.stdout, "isatty", lambda: False)())

    def tick(self, n: int = 1) -> None:
        self.n += n
        if self.n % self.every:
            return
        if self._tty:
            print(f"\r  {self.label}: {self.n}건", end="", flush=True)
        else:
            _out(f"  {self.label}: {self.n}건")

    def done(self, suffix: str = "") -> None:
        line = f"  {self.label}: {self.n}건 완료{suffix}"
        _out(("\r" + line + " " * 20) if self._tty else line)


# ---------------------------------------------------------------------------
# 실패 처리
# ---------------------------------------------------------------------------


def _fail(message: str, code: int = EXIT_FAIL) -> None:
    _err("")
    for line in str(message).splitlines() or [""]:
        _err(line)
    raise typer.Exit(code)


# 실행 중인 명령의 보고 슬롯. sync가 채우고 _error_boundary가 예외 경로에서
# 집어간다. 명령 하나가 프로세스 하나이므로 전역이어도 경합이 없다 — 대안은
# sync 본문 전체를 try로 감싸는 재들여쓰기인데, 그쪽이 훨씬 위험하다.
_ACTIVE_REPORT: dict | None = None
_ACTIVE_REPORT_PATH: str = ""


def _fail_report(exc: BaseException) -> None:
    """예외로 끝나는 실행의 보고를 남긴다(설정돼 있을 때만).

    안 남기면 무인 러너에게는 '종료코드 1'만 보이고, 그것으로는 와이파이가
    끊긴 것과 Dooray가 아픈 것과 토큰이 만료된 것을 구분할 수 없다 — 셋은
    사람이 할 일이 완전히 다르다(기다린다 / 문의한다 / 토큰을 다시 넣는다).
    """
    from ..api.faults import classify

    report, path = _ACTIVE_REPORT, _ACTIVE_REPORT_PATH
    if report is None or not path:
        return
    report.setdefault("outcome", "failed")
    report["fault"] = classify(exc)
    report["error"] = f"{type(exc).__name__}: {exc}"
    report["finished_at"] = now_iso()
    _write_report_json(path, report)


@contextmanager
def _error_boundary(log) -> Iterator[None]:
    """명령 본문의 예외를 사용자 메시지 + 종료코드로 옮긴다.

    상세(트레이스백)는 로그 파일에만 남긴다 — 콘솔에는 다음 행동을 알 수 있는
    한 줄이면 충분하고, 트레이스백에 토큰이 섞여 나갈 여지도 줄인다.
    """
    try:
        yield
    except typer.Exit:
        raise
    except typer.Abort:
        _err("")
        _err("사용자가 중단했습니다.")
        raise typer.Exit(EXIT_FAIL) from None
    except KeyboardInterrupt:
        _err("")
        _err("중단됨(Ctrl+C).")
        raise typer.Exit(EXIT_FAIL) from None
    except AlreadyRunning as exc:
        _fail(str(exc), EXIT_LOCK)
    except TokenNotFound as exc:
        _fail_report(exc)
        _fail(str(exc), EXIT_CONFIG)
    except DoorayApiError as exc:
        from ..api.faults import ADVICE, LABEL, classify
        fault = classify(exc)
        _fail_report(exc)
        log.error("API 오류(%s): %s", fault, exc)
        log.debug("API 오류 상세", exc_info=True)
        # 사람에게는 분류와 다음 행동을 먼저 보인다 — 원문은 그 아래.
        _err("")
        _err(f"  [{LABEL.get(fault, fault)}] {ADVICE.get(fault, '')}")
        _fail(f"API 오류: {exc}", EXIT_FAIL)
    except Exception as exc:  # noqa: BLE001 — 최상위 경계
        _fail_report(exc)
        log.exception("명령 실행 실패")
        _fail(f"실패: {type(exc).__name__}: {exc}", EXIT_FAIL)


# ---------------------------------------------------------------------------
# 공통 준비
# ---------------------------------------------------------------------------


def _load_profile(name: str) -> Profile:
    try:
        return load_config(name)
    except FileNotFoundError as exc:
        _fail(str(exc), EXIT_CONFIG)
    except ValueError as exc:
        _fail(f"설정이 올바르지 않습니다: {exc}", EXIT_CONFIG)
    raise AssertionError("도달 불가")


def _require_ready(p: Profile) -> None:
    """push/pull이 성립하는 최소 설정인지."""
    problems: list[str] = []
    if not p.drive_id:
        problems.append("drive_id가 비어 있습니다")
    if not p.local_root:
        problems.append("local_root가 비어 있습니다")
    if problems:
        _fail(
            "설정이 불완전합니다:\n  - " + "\n  - ".join(problems)
            + f"\n\n  'dsync init --profile {p.name}' 을 먼저 실행하세요.",
            EXIT_CONFIG,
        )


def _token() -> str:
    try:
        return get_token()
    except TokenNotFound as exc:
        _fail(str(exc), EXIT_CONFIG)
    raise AssertionError("도달 불가")


@contextmanager
def _drive_api(p: Profile, log) -> Iterator[DriveAPI]:
    token = _token()
    with DoorayClient(p.base_url, token, logger=log) as client:
        yield DriveAPI(client)


@contextmanager
def _instance_lock(profile_name: str) -> Iterator[None]:
    """단일 인스턴스 잠금(규약 §11). 실패 시 종료코드 3.

    dry-run에도 건다 — 다른 인스턴스가 동시에 쓰는 중이면 계획 자체가 사실과
    달라지므로, "아무것도 바꾸지 않는다"는 보장보다 "정확한 계획"이 중요하다.
    """
    lock = SingleInstanceLock(lock_path(profile_name))
    try:
        lock.acquire()
    except AlreadyRunning as exc:
        _fail(f"{exc}\n\n  다른 dsync 프로세스가 끝난 뒤 다시 실행하세요.", EXIT_LOCK)
    try:
        yield
    finally:
        lock.release()


def _rel_from_remote(full_path: str, remote_prefix: str = "") -> str:
    """원격 전체 경로 → 동기화 루트 기준 상대경로. 정본은 core.remote."""
    return rel_from_remote(full_path, remote_prefix)


def _resolve_remote_root(drive: DriveAPI, drive_id: str, remote_path: str,
                         *, create: bool = False, log=None,
                         store: Store | None = None,
                         profile: Profile | None = None,
                         persist: bool = True) -> tuple[str, str]:
    """동기화 시작 폴더를 정한다. (folder_id, 정규화된 원격 접두) 반환.

    구현은 core.remote.resolve_remote_root_anchored에 있다(대소문자 무시 탐색 +
    앵커 추종). 여기서는 예외를 CLI 종료코드로 옮기고, 추종 시 알림·설정 갱신·
    앵커 지연 백필을 처리한다.

    - store를 주면 meta의 앵커(remote_root_id)로 원격 개명·이동을 추종하고,
      성공 해석 때 앵커가 없으면 저장한다(지연 백필 — 기존 프로파일 마이그레이션 불필요).
    - persist=False(dry-run)면 설정·meta를 일절 쓰지 않는다 — "아무것도 변경하지
      않았습니다" 약속 유지.
    - config.toml은 프로그램 소유 파일이므로 추종 시 remote_path 자동 갱신이 정당하다.
      단, 같은 config를 다른 프로파일의 실행이 동시에 저장하면 나중 쓰기가 이 갱신을
      되돌릴 수 있다(인스턴스 잠금은 프로파일별) — 되돌아가도 다음 실행의 앵커 추종이
      다시 고쳐 쓰므로 수렴한다.
    """
    def _notify(name: str) -> None:
        _out(f"  원격 폴더 생성: {name}")
        if log:
            log.info("원격 폴더 생성: %s", name)

    anchor = store.get_meta(META_REMOTE_ROOT_ID) if store is not None else None
    try:
        res = resolve_remote_root_anchored(drive, drive_id, remote_path,
                                           anchor_id=anchor, create=create,
                                           on_create=_notify)
    except RemoteRootError as exc:
        _fail(str(exc), EXIT_CONFIG)
        raise AssertionError("도달 불가")

    if res.followed:
        _err("  알림: 원격 동기화 폴더가 개명/이동되었습니다 — 앵커(folder_id)로 추적했습니다.")
        _err(f"        remote_path: '{res.old_remote_path}' → '{res.prefix}'")
        if log:
            log.warning("원격 루트 개명 추종: %r → %r (folder_id=%s)",
                        res.old_remote_path, res.prefix, res.root_id)
        if persist and profile is not None:
            profile.remote_path = res.prefix
            save_config(profile)
            _err(f"        설정 파일을 갱신했습니다: {config_path()}")
        else:
            _err("        (dry-run — 설정 파일은 갱신하지 않았습니다)")

    # 지연 백필: 성공 해석 때 앵커가 없거나 다르면 저장 (dry-run 제외)
    if store is not None and persist and store.get_meta(META_REMOTE_ROOT_ID) != res.root_id:
        store.set_meta(META_REMOTE_ROOT_ID, res.root_id)
    return res.root_id, res.prefix


def _stat_or_none(path: Path) -> os.stat_result | None:
    try:
        return os.stat(ext_path(path))
    except OSError:
        return None


# ---------------------------------------------------------------------------
# init
# ---------------------------------------------------------------------------


def _collect_drives(drive: DriveAPI) -> list[dict]:
    """개인 + 프로젝트(비공개/공개) 드라이브를 한 목록으로. id 기준 중복 제거.

    실측(01_auth_drives): type=private / type=project&scope=private|public 3종이
    각각 다른 목록을 준다. 한 번의 호출로는 전부 보이지 않는다.
    """
    seen: dict[str, dict] = {}
    for kwargs in (
        {"type_": "private"},
        {"type_": "project", "scope": "private"},
        {"type_": "project", "scope": "public"},
    ):
        try:
            items = drive.list_drives(**kwargs)
        except DoorayApiError:
            # 기관 설정에 따라 특정 조합이 막혀 있을 수 있다 — 조회된 것만 쓴다.
            continue
        for d in items:
            did = str(d.get("id") or "")
            if did and did not in seen:
                merged = dict(d)
                merged.setdefault("_query", kwargs.get("scope") or kwargs["type_"])
                seen[did] = merged
    return list(seen.values())


def _drive_label(d: dict) -> str:
    name = d.get("name") or d.get("title") or "(이름 없음)"
    kind = d.get("type") or d.get("_query") or ""
    return f"{name}" + (f" [{kind}]" if kind else "")


def _choose_drive(drive: DriveAPI, preset: str) -> str:
    drives = _collect_drives(drive)
    if not drives:
        _fail("접근 가능한 드라이브가 없습니다. 토큰 권한과 IP ACL 설정을 확인하세요.", EXIT_CONFIG)

    if preset:
        for d in drives:
            if str(d.get("id")) == preset:
                _out(f"  드라이브: {_drive_label(d)} ({preset})")
                return preset
        # 목록에 없어도 접근은 될 수 있다(목록 API 필터 밖). 경고만 하고 진행한다.
        _err(f"경고: --drive-id {preset} 가 조회된 목록에 없습니다. 그대로 사용합니다.")
        return preset

    _out("")
    _table(
        ["#", "드라이브", "id"],
        [[i + 1, _drive_label(d), d.get("id")] for i, d in enumerate(drives)],
    )
    if not sys.stdin.isatty():
        _fail(
            "대화형 입력이 불가능한 환경입니다. --drive-id 로 지정하세요.",
            EXIT_CONFIG,
        )
    while True:
        raw = typer.prompt("\n동기화할 드라이브 번호").strip()
        if raw.isdigit() and 1 <= int(raw) <= len(drives):
            return str(drives[int(raw) - 1].get("id"))
        _err(f"1~{len(drives)} 사이의 번호를 입력하세요.")


def _resolve_local_root(preset: str) -> Path:
    raw = preset.strip()
    if not raw:
        if not sys.stdin.isatty():
            _fail("대화형 입력이 불가능한 환경입니다. --local-root 로 지정하세요.", EXIT_CONFIG)
        raw = typer.prompt("로컬 동기화 루트 경로").strip().strip('"')
    if not raw:
        _fail("로컬 루트가 비어 있습니다.", EXIT_CONFIG)
    root = Path(raw)
    if not root.is_absolute():
        _fail(f"로컬 루트는 절대경로여야 합니다: {raw}", EXIT_CONFIG)
    return root


def _init_files_table(
    store: Store, drive: DriveAPI, drive_id: str, log, remote_path: str = "",
    *, create_remote: bool = False,
) -> tuple[int, int, int, list[str]]:
    """원격 walk 결과로 files 테이블 구축(원격 상태만 기록, 파일은 받지 않는다).

    반환: (기록 건수, 폴더 수, unsyncable 수, 경로키 충돌 목록)
    """
    # init에는 앵커를 물리지 않는다 — init은 **새 의도 선언**이므로 낡은 앵커로
    # 옛 폴더에 끌려가면 안 된다. 해석 성공 후 새 앵커를 기록할 뿐이다.
    root_id, prefix = _resolve_remote_root(drive, drive_id, remote_path,
                                           create=create_remote, log=log)
    store.set_meta(META_REMOTE_ROOT_ID, root_id)
    log.info("원격 동기화 시작 폴더: %s (%s)", root_id, prefix or "드라이브 루트")

    progress = _Progress("원격 항목 스캔", every=100)
    seen_keys: dict[str, str] = {}
    collisions: list[str] = []
    bad_dirs: set[str] = set()
    n_dirs = 0
    n_unsyncable = 0
    ts = now_iso()

    # 원격 순회(네트워크)와 DB 쓰기를 분리한다. walk를 트랜잭션 안에서 돌리면
    # BEGIN IMMEDIATE가 수 분간 유지돼 다른 창의 push/pull이 database is locked로 죽는다.
    prev_records = store.all_by_key(drive_id)
    pending: list[FileRecord] = []

    for rf, full in drive.walk(drive_id, root_id, base_path=("/" + prefix) if prefix else ""):
        rel = _rel_from_remote(full, prefix)
        if not rel:
            continue
        key = path_key(rel)
        progress.tick()

        prev_seen = seen_keys.get(key)
        if prev_seen is not None:
            # 대소문자/정규화만 다른 이름은 Windows에서 공존할 수 없다.
            collisions.append(f"{rel}  (이미 {prev_seen})")
            continue
        seen_keys[key] = rel

        parent_key = key.rpartition("/")[0]
        issue = None
        if parent_key and parent_key in bad_dirs:
            issue = "상위 폴더가 Windows에 저장 불가"
        else:
            issue = name_issue(rf.name)
        if issue and rf.is_dir:
            bad_dirs.add(key)
        if issue:
            n_unsyncable += 1

        if rf.is_dir:
            n_dirs += 1

        # 재실행(--force) 시 기존 로컬 기준선을 파괴하지 않는다. upsert_file은 부분
        # 갱신이 아니라 전체 상태 반영이라, 넘기지 않은 컬럼은 NULL로 덮인다.
        # local_*를 날리면 다음 push가 모든 파일을 '변경됨'으로 보고 원격을 덮어쓴다.
        old = prev_records.get(key)
        keep = old is not None and not old.is_dir and not rf.is_dir and old.local_md5
        if issue:
            status = "unsyncable"
        elif keep:
            status = "synced"
        else:
            status = "pending_download"

        pending.append(FileRecord(
            drive_id=drive_id,
            rel_path=rel,
            file_id=rf.id or None,
            parent_id=rf.parent_id or None,
            # R14: 서버 저장명이 정본. 로컬 파일명을 쓰지 않는다(규약 §12-7).
            server_name=rf.name or None,
            is_dir=rf.is_dir,
            local_mtime_ns=old.local_mtime_ns if keep else None,
            local_size=old.local_size if keep else None,
            local_md5=old.local_md5 if keep else None,
            remote_revision=rf.revision or None,
            remote_version=rf.version,
            remote_md5=rf.md5 or (old.remote_md5 if keep else None),
            remote_size=rf.size,
            sync_status=status,
            error_msg=issue,
            last_synced_at=ts,
        ))

    # 순회가 끝난 뒤에야 쓰기 락을 잡는다 — 반쪽짜리 base 방지는 그대로 유지된다.
    with store.transaction():
        for rec in pending:
            store.upsert_file(rec)
    progress.done()
    return len(seen_keys), n_dirs, n_unsyncable, collisions


@app.command()
def init(
    profile: str = typer.Option("default", "--profile", "-p", help="프로파일 이름"),
    drive_id: str = typer.Option("", "--drive-id", help="드라이브 id(비대화형 지정)"),
    local_root: str = typer.Option("", "--local-root", help="로컬 동기화 루트(절대경로)"),
    remote_path: str = typer.Option(
        "", "--remote-path",
        help="동기화할 원격 하위 폴더(예: 'WORK/2026'). 비우면 드라이브 전체"),
    create_remote: bool = typer.Option(
        False, "--create-remote", help="--remote-path의 원격 폴더가 없으면 새로 만듦"),
    base_url: str = typer.Option("", "--base-url", help="API base URL(기본: 공공 클라우드)"),
    force: bool = typer.Option(False, "--force", help="기존 프로파일 설정을 덮어씀"),
    dry_run: bool = typer.Option(False, "--dry-run", help="계획만 출력하고 아무것도 바꾸지 않음"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="상세 로그"),
) -> None:
    """토큰 확인 → 드라이브 선택 → 로컬 루트 지정 → 설정/DB 생성 → 원격 상태 수집."""
    log = setup_logging(profile, verbose=verbose)
    with _error_boundary(log):
        _section(f"init (profile={profile})")

        if config_exists(profile) and not force:
            _fail(
                f"프로파일 '{profile}' 설정이 이미 있습니다: {config_path()}\n"
                "  덮어쓰려면 --force 를 붙이세요. 현재 상태는 'dsync status'로 확인할 수 있습니다.",
                EXIT_CONFIG,
            )

        token = _token()
        _out(f"  토큰: {mask(token)}")

        p = Profile(name=profile)
        if config_exists(profile):
            p = _load_profile(profile)     # 기존 값을 토대로 덮어쓴다(exclude 등 보존)
        if base_url.strip():
            p.base_url = base_url.strip().rstrip("/")
        _out(f"  base_url: {p.base_url}")

        with _drive_api(p, log) as drive:
            chosen = _choose_drive(drive, drive_id.strip() or p.drive_id)
            root = _resolve_local_root(local_root or p.local_root)

            p.drive_id = chosen
            p.local_root = str(root)
            if remote_path.strip():
                p.remote_path = remote_path.strip().replace("\\", "/").strip("/")
            if not p.exclude:
                p.exclude = list(DEFAULT_EXCLUDE)

            _section("설정")
            _kv([
                ("프로파일", p.name),
                ("base_url", p.base_url),
                ("drive_id", p.drive_id),
                ("원격 폴더", p.remote_path or "(드라이브 전체)"),
                ("local_root", p.local_root),
                ("설정 파일", config_path()),
                ("상태 디렉터리", state_dir(p.name)),
                ("DB", db_path(p.name)),
                ("exclude", ", ".join(p.exclude)),
            ])

            if dry_run:
                _section("dry-run")
                _out("  설정 저장·DB 생성·원격 스캔·커서 전진을 모두 건너뜁니다.")
                raise typer.Exit(EXIT_OK)

            os.makedirs(ext_path(root), exist_ok=True)
            save_config(p)
            _out("")
            _out(f"  설정 저장 완료: {config_path()}")

            with Store(db_path(p.name)) as store:
                _section("원격 상태 수집 (파일은 받지 않습니다)")
                old_root = store.get_meta(META_REMOTE_ROOT_ID) or ""
                total, n_dirs, n_unsync, collisions = _init_files_table(
                    store, drive, p.drive_id, log, p.remote_path,
                    create_remote=create_remote,
                )
                _kv([
                    ("기록", f"{total}건 (폴더 {n_dirs}, 파일 {total - n_dirs})"),
                    ("unsyncable", f"{n_unsync}건"),
                    ("경로키 충돌", f"{len(collisions)}건"),
                ])
                for c in collisions[:20]:
                    _err(f"  경고: 경로키 충돌로 제외 — {c}")
                if len(collisions) > 20:
                    _err(f"  경고: 외 {len(collisions) - 20}건")

                _section("changes 커서 전진 (과거 이력은 재생하지 않습니다)")
                before = store.get_cursor()
                tip = drive.advance_to_tip(p.drive_id, before)
                store.set_cursor(tip)
                if old_root != (store.get_meta(META_REMOTE_ROOT_ID) or ""):
                    # 다른 원격 폴더로 바뀌었다 — 옛 폴더에서 본 삭제는 여기서 뜻이 없다.
                    # 같은 폴더면 남긴다: init 은 살아 있는 것만 다시 적으므로, 비우면 기다리던
                    # 삭제를 잊는다(커서도 끝으로 간다).
                    store.set_meta(META_UNDONE_LOCAL_TRASH, "")
                    store.set_meta(META_LEFT_BEHIND, "")
                    store.set_meta(META_MOVED_OUT, "")
                    store.set_meta(META_OUTSIDE_TOLD, "")
                    store.set_meta(META_ASK_FIRST, "")
                    store.set_meta(META_CAME_BACK, "")
                    store.set_meta(META_GONE_FOLDERS, "")
                store.set_meta(META_LAST_FULL_SCAN, now_iso())
                _kv([("커서", f"revision={tip.revision} file_id={tip.file_id or '-'}")])

        _out("")
        _out("초기화 완료. 다음: 'dsync pull --dry-run' 또는 'dsync push --dry-run'")


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


def _profile_health(store: Store, p: Profile) -> dict:
    """상태 DB 요약의 단일 리더 — status 화면과 --auto status(M3)가 같은 값을
    본다(설계 §4.3). SYNC.ps1이 last_sync를 따로 sqlite로 읽는 중복도 이것으로
    수렴시킨다. 읽기 전용."""
    cursor = store.get_cursor()
    return {
        "total": store.count_files(p.drive_id),
        "counts": dict(store.count_by_status(p.drive_id)),
        "cursor_revision": cursor.revision,
        "cursor_file_id": cursor.file_id or "",
        "last_full_scan": store.get_meta(META_LAST_FULL_SCAN) or "",
        "last_sync": store.get_meta(META_LAST_SYNC_AT) or "",
        "last_push": store.get_meta(META_LAST_PUSH_AT) or "",
        "last_pull": store.get_meta(META_LAST_PULL_AT) or "",
        "conflicts": list(store.iter_unresolved()),
        "incomplete": list(store.iter_incomplete()),
    }


@app.command()
def status(
    profile: str = typer.Option("default", "--profile", "-p", help="프로파일 이름"),
    dry_run: bool = typer.Option(False, "--dry-run", help="(status는 읽기 전용 — 동작 동일)"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="상세 로그"),
) -> None:
    """설정 요약, sync_status별 건수, 커서, 마지막 동기화 시각, 미해결 충돌 수."""
    log = setup_logging(profile, verbose=verbose)
    with _error_boundary(log):
        p = _load_profile(profile)

        _section(f"설정 (profile={p.name})")
        root_exists = os.path.isdir(ext_path(p.root_path)) if p.local_root else False
        _kv([
            ("버전", f"dsync {__version__}"),
            ("base_url", p.base_url),
            ("drive_id", p.drive_id or "(미설정)"),
            ("local_root", f"{p.local_root or '(미설정)'}" + ("" if root_exists else "  ← 없음")),
            ("설정 파일", config_path()),
            ("로그", current_log_path() or "(파일 로그 없음)"),
            ("propagate_deletes", p.propagate_deletes),
            ("exclude", ", ".join(p.exclude)),
        ])

        _section("토큰")
        try:
            _kv([("keyring/환경변수", mask(get_token()))])
        except TokenNotFound:
            _err("  토큰 없음 — 'dsync doctor' 로 등록 방법을 확인하세요.")

        db = db_path(p.name)
        if not os.path.exists(ext_path(db)):
            _section("상태 DB")
            _err(f"  DB가 없습니다: {db}")
            _err("  'dsync init' 을 먼저 실행하세요.")
            raise typer.Exit(EXIT_CONFIG)

        with Store(db) as store:
            h = _profile_health(store, p)
            counts = h["counts"]
            conflicts = h["conflicts"]
            incomplete = h["incomplete"]

            _section("상태 DB")
            _kv([("경로", db), ("총 항목", f"{h['total']}건")])
            if counts:
                _out("")
                _table(
                    ["sync_status", "건수"],
                    [[k, v] for k, v in sorted(counts.items(), key=lambda kv: -kv[1])],
                )

            _section("동기화 지점")
            _kv([
                ("changes 커서",
                 f"revision={h['cursor_revision']} file_id={h['cursor_file_id'] or '-'}"),
                ("마지막 전체 스캔", h["last_full_scan"] or "-"),
                ("마지막 sync", h["last_sync"] or "-"),
                ("마지막 push", h["last_push"] or "-"),
                ("마지막 pull", h["last_pull"] or "-"),
                ("미해결 충돌", f"{len(conflicts)}건"),
                ("미완료 저널", f"{len(incomplete)}건"),
            ])
            for c in conflicts[:10]:
                _out(f"    충돌: {c['rel_path']}  ({c['kind']}, {c['ts']})")
            for j in incomplete[:10]:
                _out(f"    미완료: {j['op']} {j['rel_path'] or ''} phase={j['phase']} ({j['ts']})")
        _out("")


# ---------------------------------------------------------------------------
# push — 로컬 → 원격 (원격 무손상)
# ---------------------------------------------------------------------------


@dataclass
class _PushItem:
    op: str                 # 'FOLDER' | 'NEW' | 'UPDATE' | 'TOUCH'
    rel: str
    is_dir: bool = False
    size: int | None = None
    mtime_ns: int | None = None
    md5: str | None = None
    note: str = ""
    # 디스크 원본 표기 경로. rel은 NFC로 정규화돼 있어 NFD 이름의 파일을 열 수 없다.
    disk_path: str = ""


_PUSH_LABEL = {
    "FOLDER": "폴더생성",
    "NEW": "신규업로드",
    "UPDATE": "새버전",
    "TOUCH": "기록갱신",
}


@dataclass
class _PushPlan:
    items: list[_PushItem] = field(default_factory=list)
    skipped_same: int = 0
    local_missing: int = 0
    warnings: list[str] = field(default_factory=list)
    # 해시를 읽지 못해 계획에서 빠진 파일. 경고로만 흘리면 "올리지 못했는데 종료코드 0"이
    # 되므로 호출측이 DB error 기록 + 실패 집계에 반드시 반영한다.
    hash_failures: list[tuple[str, str]] = field(default_factory=list)
    # 원격에는 있는데 로컬 기준선(local_md5)이 없어 어느 쪽이 최신인지 알 수 없는 파일.
    # 올리면 원격을 덮어쓰므로 기본은 보류한다.
    ambiguous: list[str] = field(default_factory=list)


def _plan_push(scanner: LocalScanner, entries: dict, base: dict, p: Profile, log,
               *, assume_local_newer: bool = False) -> _PushPlan:
    """로컬 스냅샷과 DB base를 비교해 업로드 계획을 만든다. API 호출 없음.

    원격 존재 여부는 실행 단계에서 부모 폴더 목록으로 재확인한다(D1) — 그래서
    'NEW'가 실행 중 'UPDATE'로 바뀔 수 있고, 그 경우 note에 근거를 남긴다.
    """
    plan = _PushPlan()
    warn_bytes = max(0, int(p.max_file_mb_warn)) * 1024 * 1024

    for key, entry in entries.items():
        rec = base.get(key)
        if entry.is_dir:
            if rec is None or not rec.is_dir or not rec.file_id:
                plan.items.append(_PushItem(op="FOLDER", rel=entry.rel_path, is_dir=True,
                                            disk_path=entry.disk_path))
            continue

        note = ""
        if server_name_will_differ(entry.rel_path.rpartition("/")[2]):
            # R14: 서버가 앞뒤 공백을 절삭하고 '"'를 '%22'로 바꾼다. 업로드 응답의
            # 저장명을 정본으로 기록해야 매 실행 재전송 루프에 빠지지 않는다.
            note = "서버가 이름을 변경할 수 있음(R14)"

        unchanged = (
            rec is not None
            and not rec.is_dir
            and rec.file_id
            and rec.local_mtime_ns is not None
            and rec.local_size is not None
            and int(rec.local_mtime_ns) == (entry.mtime_ns or -1)
            and int(rec.local_size) == (entry.size or -1)
        )
        if unchanged:
            plan.skipped_same += 1
            continue

        # (mtime,size)가 달라졌을 때만 해시한다 — 스캔 비용의 대부분이 해시 IO다.
        if scanner.needs_hash(entry, rec):
            try:
                entry = scanner.fill_md5(entry)
            except OSError as exc:
                # 오피스/한글이 배타 잠금한 파일, 백신 잠금, 권한 거부가 여기로 온다.
                # 계획에서 빼되 '실패'로 기록해야 종료코드·status에 드러난다.
                plan.hash_failures.append(
                    (entry.rel_path, f"해시 실패 — {type(exc).__name__}: {exc}"))
                continue

        if rec is not None and not rec.is_dir and rec.file_id and rec.local_md5 == entry.md5:
            # 내용은 그대로고 타임스탬프만 바뀐 경우 — 전송하지 않고 base만 맞춘다.
            plan.items.append(_PushItem(
                op="TOUCH", rel=entry.rel_path, size=entry.size, disk_path=entry.disk_path,
                mtime_ns=entry.mtime_ns, md5=entry.md5, note="내용 동일(mtime만 변경)",
            ))
            continue

        # init 직후처럼 원격 레코드는 있는데 로컬 기준선이 없는 상태에서 UPDATE를 내면,
        # 로컬이 원격보다 오래됐어도 그대로 덮어쓴다. 목록 API에는 hash가 없어(실측)
        # 원격 내용과 비교할 방법도 없다 → 기본은 보류하고 pull을 먼저 권한다.
        if (rec is not None and rec.file_id and not rec.is_dir
                and not rec.local_md5 and not assume_local_newer):
            plan.ambiguous.append(entry.rel_path)
            continue

        if warn_bytes and (entry.size or 0) >= warn_bytes:
            note = (note + " / " if note else "") + f"대용량({_human_size(entry.size)})"

        plan.items.append(_PushItem(
            op=("UPDATE" if (rec is not None and rec.file_id and not rec.is_dir) else "NEW"),
            rel=entry.rel_path, size=entry.size, mtime_ns=entry.mtime_ns,
            md5=entry.md5, note=note, disk_path=entry.disk_path,
        ))

    for key, rec in base.items():
        if key not in entries and not rec.is_dir:
            plan.local_missing += 1
    return plan


class _PushExecutor:
    """계획 실행. 원격 삭제·이동은 어떤 경로로도 하지 않는다."""

    def __init__(self, drive: DriveAPI, store: Store, p: Profile, base: dict, log) -> None:
        self.drive = drive
        self.store = store
        self.p = p
        self.base = base
        self.log = log
        self.root = p.root_path
        self.drive_id = p.drive_id
        self.root_id, _ = _resolve_remote_root(drive, p.drive_id, p.remote_path,
                                               log=log, store=store, profile=p)
        self.folder_ids: dict[str, str] = {"": self.root_id}
        self._index: dict[str, dict[str, RemoteFile]] = {}
        # 대소문자 무시 보조 색인. 서버의 이름 중복 검사가 대소문자를 무시하므로
        # (실측 2026-08-02) 정확 일치만 보면 원격 'WRITING'을 로컬 'Writing'으로 찾지 못하고
        # 새로 만들려다 409 Duplicate request로 영원히 막힌다.
        self._folded: dict[str, dict[str, RemoteFile]] = {}
        self.failures: list[tuple[str, str]] = []
        self.done: dict[str, int] = {"FOLDER": 0, "NEW": 0, "UPDATE": 0, "TOUCH": 0}

    # ---- 원격 조회 ----
    def _dir_index(self, parent_id: str) -> dict[str, RemoteFile]:
        """부모 폴더의 이름→항목 색인. 폴더당 한 번만 목록을 읽는다.

        D1 분기(동일 이름 존재 → PUT / 부재 → POST)의 근거이자, 폴더 재귀 생성의
        존재 확인 수단이다. 경쟁 상태로 색인이 낡으면 409로 드러나고 그때 재조회한다.
        """
        idx = self._index.get(parent_id)
        if idx is None:
            idx = {}
            folded: dict[str, RemoteFile] = {}
            for child in self.drive.iter_children(self.drive_id, parent_id):
                if child.sub_type == "trash":
                    continue
                name = to_nfc(child.name)
                idx[name] = child
                folded.setdefault(path_key(name), child)   # 먼저 본 쪽을 유지
            self._index[parent_id] = idx
            self._folded[parent_id] = folded
        return idx

    def _idx_find(self, parent_id: str, *names: str) -> RemoteFile | None:
        """부모 폴더 색인 조회. 주어진 이름들로 정확 일치를 먼저 보고, 없으면 대소문자 무시."""
        idx = self._dir_index(parent_id)
        for n in names:
            if n and n in idx:
                return idx[n]
        folded = self._folded.get(parent_id) or {}
        for n in names:
            key = path_key(n) if n else ""
            if key and key in folded:
                return folded[key]
        return None

    def _idx_put(self, parent_id: str, rf: RemoteFile) -> None:
        """새로 만들거나 확인한 항목을 두 색인에 함께 반영한다."""
        name = to_nfc(rf.name)
        self._dir_index(parent_id)[name] = rf
        self._folded.setdefault(parent_id, {})[path_key(name)] = rf

    def _forget_index(self, parent_id: str) -> None:
        self._index.pop(parent_id, None)
        self._folded.pop(parent_id, None)

    def ensure_folder(self, rel: str) -> str:
        """폴더 상대경로 → 원격 folder id. 상위부터 재귀적으로 확인·생성한다."""
        key = path_key(rel)
        if key in self.folder_ids:
            return self.folder_ids[key]

        parent_rel, _, name = rel.rpartition("/")
        parent_id = self.ensure_folder(parent_rel) if parent_rel else self.root_id

        rec = self.base.get(key)
        lookup = to_nfc(rec.server_name) if (rec and rec.server_name) else ""
        found = self._idx_find(parent_id, lookup, to_nfc(name))

        if found is not None and not found.is_dir:
            raise DoorayApiError(
                f"원격에 같은 이름의 파일이 있어 폴더를 만들 수 없습니다: {rel}"
            )
        if found is not None:
            fid = found.id
            server_name = found.name
        else:
            # R14: 서버 저장명을 정본으로 받는다. 로컬 이름을 기록하면 다음 push가
            # 같은 폴더를 다시 만들려 하고 파일들이 엉뚱한 부모로 흩어진다.
            # create_folder_full은 409(대소문자만 다른 폴더 존재 포함)를 기존 폴더 반환으로
            # 흡수하므로, 여기서 새로 만든 것인지 찾은 것인지는 id로 구분하지 않는다.
            created, is_new = self.drive.create_folder_ex(self.drive_id, parent_id, name)
            fid = created.id
            server_name = created.name or to_nfc(name)
            self._idx_put(parent_id, created)
            if is_new:
                # 방금 만든 폴더는 비어 있다 — 목록 조회를 건너뛴다.
                # 409로 기존 폴더를 받은 경우에는 절대 비었다고 가정하면 안 된다.
                self._index[fid] = {}
                self._folded[fid] = {}
                self.done["FOLDER"] += 1

        self.folder_ids[key] = fid
        self.store.upsert_file(FileRecord(
            drive_id=self.drive_id, rel_path=rel, file_id=fid, parent_id=parent_id,
            server_name=server_name, is_dir=True,
            sync_status="synced", last_synced_at=now_iso(),
        ))
        self.base[key] = self.store.get_by_path(self.drive_id, rel) or self.base.get(key)
        return fid

    # ---- 파일 업로드 ----
    def upload(self, item: _PushItem) -> str:
        """한 파일을 업로드하고 실제로 수행한 동작('NEW'/'UPDATE')을 돌려준다."""
        rel = item.rel
        key = path_key(rel)
        rec = self.base.get(key)
        parent_rel, _, name = rel.rpartition("/")
        parent_id = self.ensure_folder(parent_rel) if parent_rel else self.root_id
        # 디스크 원본 표기로 연다 — rel은 NFC 정규화본이라 NFD 이름은 열리지 않는다.
        src = Path(item.disk_path) if item.disk_path else local_path(self.root, rel)

        lookup = to_nfc(rec.server_name) if (rec and rec.server_name) else ""
        # 대소문자만 다른 동명 항목도 서버에는 '같은 이름'이다(실측) — 정확 일치가 없으면
        # 대소문자 무시로 한 번 더 본다. 못 찾고 POST하면 409로 막힌다.
        found = self._idx_find(parent_id, lookup, to_nfc(name))

        op = "UPDATE" if (found is not None and not found.is_dir) else "NEW"
        if found is not None and found.is_dir:
            raise DoorayApiError(f"원격에 같은 이름의 폴더가 있어 업로드할 수 없습니다: {rel}")

        if op == "UPDATE":
            res = self.drive.upload_version(self.drive_id, found.id, name, src)
            file_id = str(res.get("id") or found.id)
            version = res.get("version")
            server_name = found.name           # 정본은 서버가 준 이름(R14)
        else:
            try:
                rf = self.drive.upload_new(self.drive_id, parent_id, name, src)
            except DoorayApiError as exc:
                if exc.status != 409:
                    raise
                # D1: 409 = 순수 이름 충돌(경쟁 상태). 색인을 버리고 재조회 후 재판정.
                # find_child_by_name은 대소문자 무시 폴백을 포함하므로, 서버가 같은 이름으로
                # 보는 항목을 여기서 반드시 찾아낸다(못 찾으면 원인 없는 409가 반복된다).
                self.log.warning("409 이름 충돌 → 재조회 후 새 버전으로 전환: %s", rel)
                self._forget_index(parent_id)
                existing = self.drive.find_child_by_name(self.drive_id, parent_id, name)
                if existing is None or existing.is_dir:
                    raise
                res = self.drive.upload_version(self.drive_id, existing.id, name, src)
                file_id = str(res.get("id") or existing.id)
                version = res.get("version")
                server_name = existing.name
                self._idx_put(parent_id, existing)
                self._commit(rel, file_id, parent_id, server_name, version, item)
                return "UPDATE"
            file_id = rf.id
            version = rf.version
            server_name = rf.name or to_nfc(name)   # R14: 업로드 응답의 저장명이 정본
            self._idx_put(parent_id, dataclasses.replace(rf, name=server_name))

        self._commit(rel, file_id, parent_id, server_name, version, item)
        return op

    def _commit(self, rel: str, file_id: str, parent_id: str, server_name: str,
                version, item: _PushItem) -> None:
        """전송 후 base 갱신. 전송 도중 로컬이 또 바뀌었으면 다음 실행이 잡도록 표시한다."""
        st = _stat_or_none(Path(item.disk_path) if item.disk_path else local_path(self.root, rel))
        moved = st is not None and (st.st_mtime_ns != item.mtime_ns or st.st_size != item.size)
        if server_name and to_nfc(server_name) != to_nfc(rel.rpartition("/")[2]):
            _err(f"  알림: 서버 저장명이 다릅니다 — 로컬 '{rel.rpartition('/')[2]}' → 서버 '{server_name}' (R14)")

        self.store.upsert_file(FileRecord(
            drive_id=self.drive_id, rel_path=rel, file_id=file_id or None,
            parent_id=parent_id or None, server_name=server_name or None, is_dir=False,
            local_mtime_ns=item.mtime_ns, local_size=item.size, local_md5=item.md5,
            remote_version=version if isinstance(version, int) else None,
            # 업로드 직후 원격 내용 = 방금 올린 로컬 내용. MD5는 동일하다(실측 확인된 알고리즘).
            remote_md5=item.md5, remote_size=item.size,
            sync_status="pending_upload" if moved else "synced",
            error_msg="전송 중 로컬 파일이 변경됨 — 다음 push에서 재전송" if moved else None,
            last_synced_at=now_iso(),
        ))
        self.base[path_key(rel)] = self.store.get_by_path(self.drive_id, rel)

    def touch(self, item: _PushItem) -> None:
        """내용이 같고 타임스탬프만 바뀐 파일 — 전송 없이 base만 맞춘다."""
        rec = self.base.get(path_key(item.rel))
        self.store.upsert_file(FileRecord(
            drive_id=self.drive_id, rel_path=item.rel,
            file_id=rec.file_id if rec else None,
            parent_id=rec.parent_id if rec else None,
            server_name=rec.server_name if rec else None, is_dir=False,
            local_mtime_ns=item.mtime_ns, local_size=item.size, local_md5=item.md5,
            remote_revision=rec.remote_revision if rec else None,
            remote_version=rec.remote_version if rec else None,
            remote_md5=rec.remote_md5 if rec else None,
            remote_size=rec.remote_size if rec else None,
            sync_status="synced", last_synced_at=now_iso(),
        ))
        self.done["TOUCH"] += 1


@app.command()
def push(
    profile: str = typer.Option("default", "--profile", "-p", help="프로파일 이름"),
    dry_run: bool = typer.Option(False, "--dry-run", help="계획만 출력하고 아무것도 바꾸지 않음"),
    assume_local_newer: bool = typer.Option(
        False, "--assume-local-newer",
        help="로컬 기준선이 없는 파일도 로컬이 최신이라고 보고 업로드(원격을 덮어씀)"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="상세 로그"),
) -> None:
    """로컬 → 원격 단방향 업로드. 원격의 어떤 것도 삭제·이동하지 않습니다."""
    log = setup_logging(profile, verbose=verbose)
    with _error_boundary(log):
        p = _load_profile(profile)
        _require_ready(p)

        with _instance_lock(p.name):
            _section(f"push (profile={p.name}{', dry-run' if dry_run else ''})")
            root = p.root_path
            if not os.path.isdir(ext_path(root)):
                _fail(f"로컬 루트가 없습니다: {root}", EXIT_CONFIG)

            with Store(db_path(p.name)) as store:
                scanner = LocalScanner(root, p.exclude, logger=log)
                _out("  로컬 스캔 중...")
                entries = scanner.scan()
                base = store.all_by_key(p.drive_id)
                _kv([
                    ("로컬 항목", f"{len(entries)}건"),
                    ("base 레코드", f"{len(base)}건"),
                    ("스캔 제외", f"{len(scanner.skipped)}건"),
                ])
                for s in scanner.skipped[:10]:
                    _err(f"  건너뜀: {s.rel_path} — {s.reason}")

                plan = _plan_push(scanner, entries, base, p, log,
                                  assume_local_newer=assume_local_newer)
                _print_push_plan(plan)

                if dry_run:
                    _out("")
                    _out("dry-run — 아무것도 변경하지 않았습니다.")
                    raise typer.Exit(EXIT_OK)

                # 해시를 못 읽어 계획에서 빠진 파일을 DB와 종료코드에 반영한다.
                # dry-run 이후에 두어 --dry-run이 DB를 건드리지 않도록 한다.
                for rel, reason in plan.hash_failures:
                    _record_error(store, p.drive_id, rel, False, reason)
                    log.error("계획 제외 %s: %s", rel, reason)

                if not plan.items:
                    _out("")
                    _out("업로드할 항목이 없습니다.")
                    store.set_meta(META_LAST_PUSH_AT, now_iso())
                    raise typer.Exit(EXIT_FAIL if plan.hash_failures else EXIT_OK)

                with _drive_api(p, log) as drive:
                    ex = _PushExecutor(drive, store, p, base, log)
                    _section("업로드")
                    progress = _Progress("처리", every=20)
                    for item in plan.items:
                        try:
                            if item.op == "FOLDER":
                                ex.ensure_folder(item.rel)
                            elif item.op == "TOUCH":
                                ex.touch(item)
                            else:
                                actual = ex.upload(item)
                                ex.done[actual] += 1
                                log.info("%s: %s", _PUSH_LABEL[actual], item.rel)
                        except Exception as exc:  # 파일 단위 격리 — 하나가 실패해도 계속
                            reason = f"{type(exc).__name__}: {exc}"
                            ex.failures.append((item.rel, reason))
                            log.error("실패 %s: %s", item.rel, reason)
                            log.debug("실패 상세 %s", item.rel, exc_info=True)
                            _record_error(store, p.drive_id, item.rel, item.is_dir, reason)
                        progress.tick()
                    progress.done()

                    store.set_meta(META_LAST_PUSH_AT, now_iso())
                    _push_summary(ex, plan)
                    if ex.failures or plan.hash_failures:
                        raise typer.Exit(EXIT_FAIL)


def _print_push_plan(plan: _PushPlan) -> None:
    _section("계획")
    if not plan.items:
        _out("  변경 없음")
    else:
        rows = [
            [_PUSH_LABEL.get(i.op, i.op), i.rel, "-" if i.is_dir else _human_size(i.size), i.note]
            for i in plan.items[:_MAX_PLAN_ROWS]
        ]
        _table(["동작", "경로", "크기", "비고"], rows)
        if len(plan.items) > _MAX_PLAN_ROWS:
            _out(f"  ... 외 {len(plan.items) - _MAX_PLAN_ROWS}건")
    _out("")
    _kv([
        ("변경 없음(건너뜀)", f"{plan.skipped_same}건"),
        ("로컬에서 사라짐", f"{plan.local_missing}건 — M1은 원격을 삭제하지 않습니다(보고만)"),
    ])
    if plan.ambiguous:
        _out("")
        _err(f"  보류 {len(plan.ambiguous)}건: 원격에도 있지만 로컬 기준선이 없어 "
             f"어느 쪽이 최신인지 알 수 없습니다.")
        _err("        'dsync reconcile'을 먼저 실행하세요 — 원격 내용을 받아 대조해서")
        _err("        같으면 기준선만 기록하고(전송 없음), 다르면 알려 줍니다.")
        # 여기서 --assume-local-newer 를 권하지 않는다. 그것은 보류 **전체**를 여는
        # 전역 스위치라 이 파일들 중 하나만 고르는 수단이 아니다(AGENTS.md '넘지 말아야
        # 할 선'). reconcile 이 파일마다 번호로 묻고 그 자리에서 처리한다.
        _err("        내용이 다른 파일은 reconcile이 파일마다 어느 쪽을 살릴지 묻습니다.")
        for rel in plan.ambiguous[:10]:
            _err(f"        - {rel}")
        if len(plan.ambiguous) > 10:
            _err(f"        ... 외 {len(plan.ambiguous) - 10}건")
    if plan.hash_failures:
        _out("")
        _err(f"  읽기 실패 {len(plan.hash_failures)}건 — 업로드하지 못했습니다:")
        for rel, reason in plan.hash_failures[:10]:
            _err(f"        - {rel}: {reason}")
    for w in plan.warnings[:20]:
        _err(f"  경고: {w}")


def _push_summary(ex: _PushExecutor, plan: _PushPlan) -> None:
    _section("결과")
    _kv([
        ("폴더 생성", f"{ex.done['FOLDER']}건"),
        ("신규 업로드", f"{ex.done['NEW']}건"),
        ("새 버전", f"{ex.done['UPDATE']}건"),
        ("기록만 갱신", f"{ex.done['TOUCH']}건"),
        ("실패", f"{len(ex.failures)}건"),
    ])
    if ex.failures:
        _out("")
        _table(["경로", "사유"], [[r, s[:120]] for r, s in ex.failures[:_MAX_PLAN_ROWS]])
        if len(ex.failures) > _MAX_PLAN_ROWS:
            _out(f"  ... 외 {len(ex.failures) - _MAX_PLAN_ROWS}건")


def _record_error(store: Store, drive_id: str, rel: str, is_dir: bool, reason: str) -> None:
    """실패를 DB에 남긴다. 기존 레코드가 있으면 상태/사유만 바꿔 base를 보존한다."""
    rec = store.get_by_path(drive_id, rel)
    if rec is None:
        rec = FileRecord(drive_id=drive_id, rel_path=rel, is_dir=is_dir)
    rec.sync_status = "error"
    rec.error_msg = reason[:500]
    store.upsert_file(rec)


# ---------------------------------------------------------------------------
# pull — 원격 → 로컬 (수정된 로컬은 절대 덮어쓰지 않음)
# ---------------------------------------------------------------------------


@dataclass
class _PullItem:
    op: str                 # 'MKDIR' | 'NEW' | 'UPDATE'
    rel: str
    rf: RemoteFile | None = None
    note: str = ""

    @property
    def size(self) -> int | None:
        return None if self.rf is None else self.rf.size


_PULL_LABEL = {"MKDIR": "폴더생성", "NEW": "신규받기", "UPDATE": "갱신받기"}


class _LocalChangedDuringPull(RuntimeError):
    """전송 중 로컬이 바뀌어 교체를 포기했다는 신호. 실패가 아니라 보호로 집계한다."""


@dataclass
class _PullPlan:
    items: list[_PullItem] = field(default_factory=list)
    up_to_date: int = 0
    unsyncable: list[tuple[str, str]] = field(default_factory=list)
    protected: list[tuple[str, str]] = field(default_factory=list)  # 로컬 수정 → 보호(skip)
    remote_missing: int = 0


def _local_modified(entry, rec: FileRecord | None, scanner: LocalScanner) -> str | None:
    """로컬 파일이 base와 다른지. 다르면 사유 문자열(= 덮어쓰기 금지 근거), 같으면 None.

    C2의 근간이다. base를 모르는 파일(init 직후 등)은 **모른다 = 위험**으로 보고
    보호한다 — 확인되지 않은 파일을 덮어쓰는 것이 이 프로그램에서 가장 큰 사고다.
    """
    if rec is None or rec.local_md5 is None:
        return "기준선 없음 — 'dsync reconcile'로 원격과 대조하세요"
    if entry.mtime_ns is None or entry.size is None:
        return "로컬 메타를 읽을 수 없음"
    if (rec.local_mtime_ns is not None and rec.local_size is not None
            and int(rec.local_mtime_ns) == entry.mtime_ns
            and int(rec.local_size) == entry.size):
        return None
    try:
        entry = scanner.fill_md5(entry)
    except OSError as exc:
        return f"해시 실패 — {type(exc).__name__}: {exc}"
    return None if entry.md5 == rec.local_md5 else "로컬에서 수정됨"


def _plan_pull(drive: DriveAPI, scanner: LocalScanner, entries: dict, base: dict,
               p: Profile, log, *, root_id: str, prefix: str) -> _PullPlan:
    plan = _PullPlan()
    progress = _Progress("원격 항목 스캔", every=100)
    seen: set[str] = set()
    bad_dirs: set[str] = set()
    # file_id 역색인. 서버가 업로드 시 이름을 바꾸면(R14: 앞뒤 공백 절삭) 원격 경로가
    # base의 어떤 키와도 안 맞아 '신규'로 보인다. 그대로 받으면 같은 원격 파일이
    # 로컬에 두 벌 생기고 이후 서로를 덮어쓴다. id로 한 번 더 확인해서 막는다.
    by_file_id = {r.file_id: r for r in base.values() if r.file_id and not r.is_dir}

    for rf, full in drive.walk(p.drive_id, root_id, base_path=("/" + prefix) if prefix else ""):
        rel = _rel_from_remote(full, prefix)
        if not rel:
            continue
        progress.tick()
        key = path_key(rel)
        if key in seen:
            plan.unsyncable.append((rel, "경로키 충돌(대소문자/정규화만 다른 이름)"))
            continue
        seen.add(key)

        if scanner.is_excluded(rel):
            continue

        parent_key = key.rpartition("/")[0]
        if parent_key and parent_key in bad_dirs:
            if rf.is_dir:
                bad_dirs.add(key)
            plan.unsyncable.append((rel, "상위 폴더가 Windows에 저장 불가"))
            continue
        issue = name_issue(rf.name)
        if issue:
            if rf.is_dir:
                bad_dirs.add(key)
            plan.unsyncable.append((rel, issue))
            continue

        rec = base.get(key)
        entry = entries.get(key)

        if rf.is_dir:
            if entry is None:
                plan.items.append(_PullItem(op="MKDIR", rel=rel, rf=rf))
            elif not entry.is_dir:
                plan.protected.append((rel, "원격은 폴더, 로컬은 파일 — 건드리지 않음"))
            else:
                plan.up_to_date += 1
            continue

        if entry is not None and entry.is_dir:
            plan.protected.append((rel, "원격은 파일, 로컬은 폴더 — 건드리지 않음"))
            continue

        if entry is not None:
            why = _local_modified(entry, rec, scanner)
            if why is not None:
                # C2: 수정된(또는 확인 불가한) 로컬 파일은 절대 덮어쓰지 않는다.
                plan.protected.append((rel, why))
                continue
            same_remote = (
                rec is not None
                and rec.remote_version == rf.version
                and (rec.remote_size is None or rf.size is None or rec.remote_size == rf.size)
            )
            if same_remote:
                plan.up_to_date += 1
                continue
            plan.items.append(_PullItem(op="UPDATE", rel=rel, rf=rf,
                                        note=f"version {rec.remote_version if rec else '-'} → {rf.version}"))
            continue

        twin = by_file_id.get(rf.id) if rf.id else None
        if twin is not None and path_key(twin.rel_path) != key:
            # 같은 원격 파일이 base에 다른 로컬 경로로 이미 잡혀 있다(서버 개명 등).
            # 새로 받으면 중복본이 생기므로 받지 않고 보고만 한다.
            plan.protected.append((
                rel, f"같은 원격 파일이 로컬 '{twin.rel_path}'로 이미 기록됨 — 중복 생성 방지"))
            continue

        plan.items.append(_PullItem(op="NEW", rel=rel, rf=rf))

    progress.done()
    for key, rec in base.items():
        if key not in seen and rec.file_id:
            plan.remote_missing += 1
    return plan


def _execute_pull(drive: DriveAPI, store: Store, scanner: LocalScanner, entries: dict,
                  base: dict, plan: _PullPlan, p: Profile, log) -> list[tuple[str, str]]:
    failures: list[tuple[str, str]] = []
    root = p.root_path
    done = {"MKDIR": 0, "NEW": 0, "UPDATE": 0, "SKIP": 0}
    progress = _Progress("처리", every=20)

    for item in plan.items:
        rel = item.rel
        rf = item.rf
        dest = real_path(root, rel)
        try:
            if item.op == "MKDIR":
                os.makedirs(ext_path(dest), exist_ok=True)
                store.upsert_file(FileRecord(
                    drive_id=p.drive_id, rel_path=rel, file_id=rf.id or None,
                    parent_id=rf.parent_id or None, server_name=rf.name or None, is_dir=True,
                    remote_revision=rf.revision or None, remote_version=rf.version,
                    sync_status="synced", last_synced_at=now_iso(),
                ))
                done["MKDIR"] += 1
                progress.tick()
                continue

            # C2: 전송 시작 전 1차 확인. 스캔 시점과 다르면 그 사이 로컬이 바뀐 것이므로
            # 검증 없이 덮어쓰지 않는다(규약 §12-6).
            entry = entries.get(path_key(rel))
            st = _stat_or_none(dest)
            if entry is not None:
                if st is None:
                    log.info("스캔 후 로컬 파일이 사라짐 — 신규로 받습니다: %s", rel)
                elif st.st_mtime_ns != entry.mtime_ns or st.st_size != entry.size:
                    plan.protected.append((rel, "다운로드 직전 로컬이 변경됨(재-stat 불일치)"))
                    done["SKIP"] += 1
                    progress.tick()
                    continue
            elif st is not None:
                # 스캔에는 없었는데 지금은 있다 = 방금 만들어진 파일. 덮어쓰지 않는다.
                plan.protected.append((rel, "스캔 이후 로컬에 새로 생김 — 덮어쓰지 않음"))
                done["SKIP"] += 1
                progress.tick()
                continue

            # C2 본검사: 전송에 걸린 시간(대용량은 수 분) 동안 사용자가 저장했을 수
            # 있으므로 os.replace 바로 직전에 한 번 더 본다. 여기서 걸리면 받은 내용을
            # 버리고 로컬을 지킨다 — 편집 손실이 '성공'으로 집계되는 것을 막는 마지막 방어선.
            expect = (st.st_mtime_ns, st.st_size) if st is not None else None

            def _guard(_dest: Path = dest, _rel: str = rel, _expect=expect) -> None:
                now = _stat_or_none(_dest)
                if _expect is None:
                    if now is not None:
                        raise _LocalChangedDuringPull(f"전송 중 로컬에 파일이 생성됨: {_rel}")
                    return
                if now is None:
                    raise _LocalChangedDuringPull(f"전송 중 로컬 파일이 사라짐: {_rel}")
                if (now.st_mtime_ns, now.st_size) != _expect:
                    raise _LocalChangedDuringPull(f"전송 중 로컬 파일이 수정됨: {_rel}")

            os.makedirs(ext_path(dest.parent), exist_ok=True)
            info = drive.download(
                p.drive_id, rf.id, dest,
                expected_size=rf.size, expected_md5=rf.md5,
                pre_replace_guard=_guard,
            )
            md5 = str(info.get("md5") or "") or None
            fresh = _stat_or_none(dest)
            store.upsert_file(FileRecord(
                drive_id=p.drive_id, rel_path=rel, file_id=rf.id or None,
                parent_id=rf.parent_id or None,
                server_name=rf.name or None,   # R14: 서버 저장명이 정본
                is_dir=False,
                local_mtime_ns=fresh.st_mtime_ns if fresh else None,
                local_size=fresh.st_size if fresh else info.get("bytes"),
                local_md5=md5,
                remote_revision=rf.revision or None, remote_version=rf.version,
                remote_md5=rf.md5 or md5, remote_size=rf.size,
                sync_status="synced", last_synced_at=now_iso(),
            ))
            done[item.op] += 1
            log.info("%s: %s (%s)", _PULL_LABEL[item.op], rel, _human_size(info.get("bytes")))
        except _LocalChangedDuringPull as exc:
            # 실패가 아니라 '보호'다 — 로컬을 지킨 것이므로 종료코드를 실패로 만들지 않는다.
            plan.protected.append((rel, str(exc)))
            done["SKIP"] += 1
            log.warning("보호: %s", exc)
        except Exception as exc:  # 파일 단위 격리
            reason = f"{type(exc).__name__}: {exc}"
            failures.append((rel, reason))
            log.error("실패 %s: %s", rel, reason)
            log.debug("실패 상세 %s", rel, exc_info=True)
            _record_error(store, p.drive_id, rel, item.op == "MKDIR", reason)
        progress.tick()

    progress.done()
    _section("결과")
    _kv([
        ("폴더 생성", f"{done['MKDIR']}건"),
        ("신규 받기", f"{done['NEW']}건"),
        ("갱신 받기", f"{done['UPDATE']}건"),
        ("보호로 건너뜀", f"{done['SKIP']}건"),
        ("실패", f"{len(failures)}건"),
    ])
    if failures:
        _out("")
        _table(["경로", "사유"], [[r, s[:120]] for r, s in failures[:_MAX_PLAN_ROWS]])
    return failures


def _mark_unsyncable(store: Store, drive_id: str, plan: _PullPlan) -> None:
    for rel, reason in plan.unsyncable:
        rec = store.get_by_path(drive_id, rel) or FileRecord(drive_id=drive_id, rel_path=rel)
        rec.sync_status = "unsyncable"
        rec.error_msg = reason[:500]
        store.upsert_file(rec)


@app.command()
def pull(
    profile: str = typer.Option("default", "--profile", "-p", help="프로파일 이름"),
    dry_run: bool = typer.Option(False, "--dry-run", help="계획만 출력하고 아무것도 바꾸지 않음"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="상세 로그"),
) -> None:
    """원격 → 로컬 단방향 다운로드. 수정된 로컬 파일은 절대 덮어쓰지 않습니다."""
    log = setup_logging(profile, verbose=verbose)
    with _error_boundary(log):
        p = _load_profile(profile)
        _require_ready(p)

        with _instance_lock(p.name):
            _section(f"pull (profile={p.name}{', dry-run' if dry_run else ''})")
            root = p.root_path
            if not dry_run:
                os.makedirs(ext_path(root), exist_ok=True)
            if not os.path.isdir(ext_path(root)):
                _fail(f"로컬 루트가 없습니다: {root}", EXIT_CONFIG)

            with Store(db_path(p.name)) as store:
                scanner = LocalScanner(root, p.exclude, logger=log)
                _out("  로컬 스캔 중...")
                entries = scanner.scan()
                base = store.all_by_key(p.drive_id)
                _kv([
                    ("로컬 항목", f"{len(entries)}건"),
                    ("base 레코드", f"{len(base)}건"),
                    ("스캔 제외", f"{len(scanner.skipped)}건"),
                ])

                with _drive_api(p, log) as drive:
                    root_id, prefix = _resolve_remote_root(
                        drive, p.drive_id, p.remote_path, log=log,
                        store=store, profile=p, persist=not dry_run)
                    plan = _plan_pull(drive, scanner, entries, base, p, log,
                                      root_id=root_id, prefix=prefix)
                    _print_pull_plan(plan)

                    if dry_run:
                        _out("")
                        _out("dry-run — 아무것도 변경하지 않았습니다.")
                        raise typer.Exit(EXIT_OK)

                    _mark_unsyncable(store, p.drive_id, plan)
                    if not plan.items:
                        _out("")
                        _out("받을 항목이 없습니다.")
                        store.set_meta(META_LAST_PULL_AT, now_iso())
                        raise typer.Exit(EXIT_OK)

                    _section("다운로드")
                    failures = _execute_pull(drive, store, scanner, entries, base, plan, p, log)
                    store.set_meta(META_LAST_PULL_AT, now_iso())
                    if plan.protected:
                        _out("")
                        _err(f"  보호로 건너뛴 항목 {len(plan.protected)}건 — 로컬 내용을 지키기 위해 받지 않았습니다.")
                        _list_reasons("보호", plan.protected)
                    if failures:
                        raise typer.Exit(EXIT_FAIL)


class _DiffItem(NamedTuple):
    """내용이 다른 파일 하나 — 번호 선택에 필요한 재료를 전부 들고 다닌다.

    예전에는 `(rel, why)` 튜플이라 화면에 찍고 버렸다. 그래서 할 수 있는 일이
    "명령을 적어 주고 끝내는 것"밖에 없었다(CLAUDE.md '화면이 명령을 시키면 그
    기능은 없는 것이다'). 판정 시점에 이미 손에 있던 것을 버리지 않는다.
    """
    rel: str
    why: str
    entry: object            # LocalEntry
    rec: object              # FileRecord — file_id·parent_id·server_name·원격 메타
    remote_md5: str          # 크기 불일치 경로에서는 '' (받아보지 않았다)


# 번호와 이름을 둘 다 받는다 — _KEEP_BY_NUM과 같은 계약(main.py 상단).
_BASELINE_BY_NUM = {"1": "local", "2": "remote", "3": "skip"}
_BASELINE_CHOICES = ("local", "remote", "skip")

# [일시 차단 2026-09-15] '로컬 살리기'는 실계정에서 **반대로 동작했다** — 표시한 뒤 다음
# 계획이 '새버전업로드'가 아니라 '갱신받기'(로컬을 원격본으로 교체)가 됐다. 고른 것과
# 정반대이고 로컬을 덮는다. 단위 테스트는 원격 항목에 md5·version 을 채워 넣고 시험해서
# 못 잡았다 — 실제 Dooray 목록 API 응답에는 해시가 없다(core/remote.py). 안전장치를
# 그것이 필요 없는 조건에서 시험한 전형이다. 원인을 규명할 때까지 고를 수 없게 둔다.
#
# **목록에서 지우지 않는다.** 2026-09-21 실측: 지웠더니 화면이 2부터 시작했고, 사용자는
# 당연히 1을 눌렀으며, 그때 도구는 사유만 말하고 **되묻지 않고 그 파일을 건너뛰었다.**
# 오입력 안내는 그때도 "1, 2, 3 중 하나"라고 말하고 있었다 — 화면·입력 검증·실제 동작
# 셋이 서로 다른 말을 했다. 보이게 두고, 고르면 사유를 말하고 되묻는다.
_BASELINE_BLOCKED = {
    "local": ("    1은 지금 고를 수 없습니다 — 2026-09-15 실계정에서 고른 것과 "
              "반대로 동작했습니다(원인 규명 중).\n"
              "    로컬 내용을 지키려면 2를 고르십시오. 로컬은 '(충돌 …)' 사본으로 "
              "남고, 다음 동기화가 그 사본을 원격에도 올립니다."),
}


def _prompt_baseline(tries: int = 3, blocked: dict[str, str] | None = None) -> str:
    """내용이 다른 파일 하나를 어떻게 할지 번호로 받는다. 못 받으면 'skip'.

    계약은 `_prompt_keep`과 같다 — 오타를 만나면 그 건을 **조용히 건너뛰지 않고**
    되묻되 유한하고, EOF·Ctrl+C·죽은 스트림은 즉시 포기한다. 기본값은 언제나
    안전한 쪽(아무것도 하지 않음)이다.

    `blocked`는 `{선택지: 사유}`다. **고를 수 없는 것도 오타와 같게 다룬다** — 사유를
    말하고 되묻되 그 건을 건너뛰지 않는다. 오입력 안내도 남은 번호만 말한다(막아 둔
    번호를 "고르세요"라고 안내하던 것이 2026-09-21에 실제로 사람을 헤매게 했다).
    """
    nums = [n for n, v in _BASELINE_BY_NUM.items() if not (blocked and v in blocked)]
    names = [v for v in _BASELINE_CHOICES if not (blocked and v in blocked)]
    hint = f"    {', '.join(nums)} 중 하나를 고르세요({'/'.join(names)} 도 됩니다)."
    for _ in range(max(1, tries)):
        try:
            raw = input("    번호를 고르세요 [3]: ").strip()
        except (EOFError, KeyboardInterrupt, OSError):
            _out("")
            return "skip"
        if not raw:
            return "skip"
        low = raw.lower()
        pick = _BASELINE_BY_NUM.get(low)
        if pick is None and low in _BASELINE_CHOICES:
            pick = low
        if pick is None:
            _err(hint)
            continue
        if blocked and pick in blocked:
            _err(blocked[pick])
            continue
        return pick
    return "skip"


def _keep_local_next_sync(store: Store, p: Profile, item: _DiffItem, log) -> bool:
    """이 파일 하나만 '로컬을 올린다'로 표시한다. 전역 스위치를 쓰지 않는다.

    `resolve --keep local`과 같은 기법이다(`_resolve_one` 참조): 기준선은 **원격
    내용의 해시**로 두고 `(mtime, size)`만 비운다. 그러면 다음 동기화가 해시를 다시
    계산해 '로컬이 기준선과 다르다'고 보고 **이 파일 하나를** 올린다.

    `--assume-local-newer`를 쓰지 않는 이유: 그것은 보류 **전체**를 여는 전역
    스위치라 영향 범위가 이 파일 하나로 닫히지 않는다(CLAUDE.md '넘지 말아야 할 선').

    기준선으로 쓸 원격 해시가 없으면(크기만 보고 다르다고 판정한 경로) 그때 한 번
    받아서 구한다 — 사용자가 고른 파일 하나에 대한 왕복이라 정당하다. 구하지
    못하면 **아무것도 하지 않는다**: 기준선을 모르는 채로 표시하면 다음 동기화가
    다시 보류하거나(무동작) 잘못된 기준선으로 판정하게 된다.
    """
    baseline = item.remote_md5
    if not baseline:
        # 크기만 보고 다르다고 판정한 경로에는 원격 해시가 없다. 사용자가 고른 파일
        # 하나에 대해서만 그때 받아서 구한다. 대조 단계의 연결은 이 시점에 이미
        # 닫혀 있으므로(결과 절은 `with _drive_api` 밖이다) 짧게 새로 연다.
        try:
            with _drive_api(p, log) as drive:
                baseline = drive.remote_md5(
                    p.drive_id, item.rec.file_id, state_dir(p.name) / "verify") or ""
        except Exception as exc:                      # noqa: BLE001
            _err(f"    원격 해시를 구하지 못했습니다 — {type(exc).__name__}: {exc}")
            return False
    if not baseline:
        _err("    원격 해시를 구하지 못해 표시하지 않았습니다 — 이 파일은 그대로 둡니다.")
        return False
    rec = store.get_by_path(p.drive_id, item.rel) or FileRecord(
        drive_id=p.drive_id, rel_path=item.rel)
    # upsert_file은 부분 갱신이 아니라 레코드 전체 덮어쓰기다 — 넘기지 않은 필드는
    # NULL이 된다(store/db.py). 그래서 기존 값을 읽어 채운 뒤 필요한 것만 바꾼다.
    rec.file_id = item.rec.file_id or rec.file_id
    rec.parent_id = item.rec.parent_id or rec.parent_id
    rec.server_name = item.rec.server_name or rec.server_name
    rec.is_dir = False
    # **remote_* 는 손대지 않는다.** `_resolve_one`(검증된 경로)도 local_* 만 바꾼다.
    # 2026-09-15 실측: 여기에 remote_md5 를 채웠더니 다음 계획이 '새버전업로드'가
    # 아니라 **'갱신받기'** 가 됐다 — 사용자가 고른 것과 정반대로 로컬을 덮을 뻔했다.
    # Dooray 목록 API 응답에는 해시가 없어서(core/remote.py: "changes에만 존재"),
    # 기준선에만 해시가 있고 원격 쪽에는 없는 상태가 '원격이 바뀌었다'로 읽힌다.
    rec.local_md5 = baseline          # '마지막으로 원격과 일치했던 내용' = 원격 것
    rec.local_mtime_ns = None         # 비워야 다음 diff가 해시를 다시 계산한다
    rec.local_size = None
    rec.sync_status = "pending_upload"
    rec.error_msg = "기준선 결정(로컬 우선) — 다음 동기화에서 올립니다"
    store.upsert_file(rec)
    return True


def _keep_remote_next_sync(p: Profile, item: _DiffItem) -> str:
    """로컬 파일을 충돌 사본 이름으로 옮겨 원래 자리를 비운다. 실패하면 ''.

    화면이 지금까지 "로컬 파일을 다른 이름으로 옮긴 뒤 dsync pull"이라고 **적어 주던
    바로 그 일**을 대신 한다. 원래 자리가 비면 다음 동기화가 원격본을 받는다.

    **아무것도 지우지 않는다.** 로컬 내용은 사본으로 남고, 그 사본은 다음 동기화가
    (프로파일의 `upload_conflict_copy` 기본값대로) 원격에도 올린다 — 즉 되돌릴 수
    있다. 충돌 사본 이름은 충돌 처리와 같은 생성기를 쓴다(`conflict_copy_name`).
    """
    src = real_path(p.root_path, item.rel)
    dst = real_path(p.root_path, conflict_copy_name(item.rel, _dt.datetime.now()))
    try:
        os.replace(ext_path(src), ext_path(dst))
    except OSError as exc:
        _err(f"    옮기지 못했습니다 — {type(exc).__name__}: {exc}")
        return ""
    return dst


def _decide_diffs(store: Store, p: Profile, items: list[_DiffItem], log) -> None:
    """내용이 다른 파일을 하나씩 보여 주고 **번호로 결정해 그 자리에서 처리한다.**

    예전에는 여기서 `dsync push --assume-local-newer`와 `로컬 파일을 다른 이름으로
    옮긴 뒤 dsync pull`을 화면에 적어 주고 끝났다. 전자는 보류 **전체**를 덮어쓰는
    전역 스위치라 `SYNC.ps1`이 화면에서 따로 "쓰지 마세요"라고 반박하고 있었다 —
    도구가 자기 안내문을 신뢰하지 않는 상태였다.

    두 선택지 모두 **영향 범위가 그 파일 하나로 닫히고 되돌릴 수 있다**: 1은 DB
    표시만 바꾸고(전송은 다음 동기화가 한다), 2는 로컬을 사본으로 남긴 채 자리만
    비운다. **아무것도 지우지 않는다.**

    어떤 실패도 reconcile의 결과·종료코드를 바꾸지 않는다 — 결정은 부가 기능이다.
    """
    done_local = done_remote = 0
    for i, it in enumerate(items, 1):
        try:
            _out("")
            _out(f"  [{i}/{len(items)}] {it.rel}")
            _out(f"        {it.why}")
            _out("        1) 로컬 것을 살린다 — 지금 고를 수 없습니다")
            _out("           (2026-09-15 실계정에서 고른 것과 반대로 동작했습니다 — 원인 규명 중)")
            _out("        2) 로컬을 '(충돌 …)' 이름으로 보존하고, 원격 것을 이 자리에 둡니다")
            _out("           → 로컬 내용은 사라지지 않고, 그 사본은 다음 동기화가 원격에도 올립니다")
            _out("        3) 나중에 (기본)")
            pick = _prompt_baseline(blocked=_BASELINE_BLOCKED)
            if pick == "local":
                # 방어선. `blocked`를 넘기는 한 여기 닿지 않는다 — 누가 그 인자를 빼먹었을
                # 때 되돌릴 수 없는 쪽이 조용히 실행되는 일이 없도록 남겨 둔다.
                _err(_BASELINE_BLOCKED["local"])
            elif pick == "remote":
                dst = _keep_remote_next_sync(p, it)
                if dst:
                    done_remote += 1
                    _out(f"    → 로컬을 보존했습니다: {dst}")
            else:
                _out("    → 그대로 둡니다.")
        except KeyboardInterrupt:
            _out("")
            _out("    중단했습니다 — 나머지는 그대로 둡니다.")
            return
        except Exception as exc:                      # noqa: BLE001
            _err(f"    처리하지 못했습니다 — {type(exc).__name__}: {exc}")
            continue
    if done_local or done_remote:
        _out("")
        _out(f"  결정됨 — 로컬 우선 {done_local}건 · 원격 우선 {done_remote}건. "
             f"실제 전송은 다음 동기화가 합니다.")


@app.command()
def reconcile(
    profile: str = typer.Option("default", "--profile", "-p", help="프로파일 이름"),
    dry_run: bool = typer.Option(False, "--dry-run", help="대조만 하고 DB를 바꾸지 않음"),
    trust_size: bool = typer.Option(
        False, "--trust-size",
        help="크기가 같으면 내용도 같다고 보고 원격을 받지 않음(빠르지만 덜 엄밀)"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="상세 로그"),
) -> None:
    """로컬·원격에 같은 파일이 있는데 기준선이 없는 상태를 해소합니다.

    이 상태에서는 push가 '보류'하고 pull이 '보호'해 양쪽 다 멈춘다 — 어느 쪽이
    최신인지 알 수 없기 때문이다. 원격 사본을 받아 MD5로 대조해서, 내용이 같으면
    기준선만 기록하고(전송 없음) 다르면 충돌로 표시한다.
    **로컬 파일은 어떤 경우에도 건드리지 않는다.**
    """
    log = setup_logging(profile, verbose=verbose)
    with _error_boundary(log):
        p = _load_profile(profile)
        _require_ready(p)
        _section(f"reconcile (profile={p.name}{', dry-run' if dry_run else ''})")

        root = p.root_path
        if not os.path.isdir(ext_path(root)):
            _fail(f"로컬 루트가 없습니다: {root}", EXIT_CONFIG)

        with _instance_lock(p.name), Store(db_path(p.name)) as store:
            scanner = LocalScanner(root, p.exclude, logger=log)
            _out("  로컬 스캔 중...")
            entries = scanner.scan()
            base = store.all_by_key(p.drive_id)

            targets = []
            # DB 레코드가 없는(또는 file_id를 모르는) 로컬 파일. init 이후 원격에
            # 새로 생긴 파일은 DB에 기록이 없어, 원격을 직접 걸어야 상대를 찾는다.
            # (pull이 '기준선 없음 — reconcile로 대조하세요'라고 안내하는 상태가
            #  정확히 이것인데, 예전에는 DB만 봐서 대조 대상 0건으로 끝났다 —
            #  2026-08-04 사용자 테스트 UT-04에서 발견)
            orphans: dict[str, object] = {}
            for key, entry in entries.items():
                if entry.is_dir:
                    continue
                rec = base.get(key)
                # 대상: 원격에도 있고(file_id) 기준선이 없는(local_md5 없음) 파일
                if rec is not None and rec.file_id and not rec.is_dir and not rec.local_md5:
                    targets.append((key, entry, rec))
                    continue
                if rec is None or (not rec.local_md5 and not rec.file_id
                                   and not rec.is_dir):
                    orphans[key] = entry

            _kv([("로컬 항목", f"{len(entries)}건"),
                 ("대조 대상(DB 기록)", f"{len(targets)}건"),
                 ("DB에 없는 로컬 파일", f"{len(orphans)}건 — 원격에서 상대를 찾습니다")])
            if not targets and not orphans:
                _out("")
                _out("해소할 항목이 없습니다.")
                raise typer.Exit(EXIT_OK)

            same: list[str] = []
            diff: list[_DiffItem] = []
            failed: list[tuple[str, str]] = []
            verify_dir = state_dir(p.name) / "verify"

            _section("대조" + (" (크기만)" if trust_size else " (원격 내용 확인)"))
            progress = _Progress("대조", every=10)
            with _drive_api(p, log) as drive:
                if orphans:
                    # 원격 walk로 같은 경로키의 파일을 찾는다. 경로키 충돌(대소문자·
                    # 정규화만 다른 이름)은 pull과 같은 규칙 — 먼저 본 것이 정본이고
                    # 뒤에 온 것은 무시한다.
                    root_id, prefix = _resolve_remote_root(
                        drive, p.drive_id, p.remote_path, log=log,
                        store=store, profile=p, persist=not dry_run)
                    seen_rkeys: set[str] = set()
                    matched = 0
                    for rf, full in drive.walk(
                            p.drive_id, root_id,
                            base_path=("/" + prefix) if prefix else ""):
                        rel_r = _rel_from_remote(full, prefix)
                        if not rel_r or rf.is_dir or not rf.id:
                            continue
                        rkey = path_key(rel_r)
                        if rkey in seen_rkeys:
                            continue
                        seen_rkeys.add(rkey)
                        ent = orphans.pop(rkey, None)
                        if ent is None:
                            continue
                        targets.append((rkey, ent, FileRecord(
                            drive_id=p.drive_id, rel_path=ent.rel_path,
                            file_id=rf.id, parent_id=rf.parent_id or "",
                            server_name=rf.name, is_dir=False,
                            remote_size=rf.size, remote_version=rf.version,
                            remote_revision=rf.revision)))
                        matched += 1
                    _kv([("원격에서 상대 확인", f"{matched}건"),
                         ("원격에 없음(push 대상)", f"{len(orphans)}건")])
                    if not targets:
                        _out("")
                        _out("해소할 항목이 없습니다. (원격에 상대가 없는 로컬 파일은 push가 올립니다)")
                        raise typer.Exit(EXIT_OK)
                for key, entry, rec in targets:
                    rel = entry.rel_path
                    try:
                        # 크기가 다르면 내용도 다르다 — **단, 여기서 쓰는 '원격 크기'는
                        # 살아 있는 원격이 아니라 DB에 저장된 값이고 그것은 낡을 수 있다.**
                        # 2026-09-15 실측: DB 575B / 실제 원격 566B 였고 내용은 로컬과
                        # 바이트 단위로 같았는데, 이 지름길이 **받아보지도 않고** "내용
                        # 다름"이라 선언해 사용자에게 선택을 요구했다. 그 잘못된 전제 위에서
                        # 다음 계획까지 거꾸로 섰다.
                        # reconcile 의 목적 자체가 '살아 있는 원격과 대조'이므로 기본값은
                        # 해시로 확인한다. 이 지름길이 절약해 주는 것은 **크기가 다를 때의
                        # 다운로드 한 번**인데, 그때가 바로 저장된 값이 틀렸을 가능성이 가장
                        # 큰 경우다 — 아낄 곳이 아니었다.
                        # --trust-size 를 준 경우에만 쓴다(덜 엄밀함을 사용자가 고른 것).
                        if (trust_size and rec.remote_size is not None
                                and entry.size != rec.remote_size):
                            diff.append(_DiffItem(
                                rel, f"크기 다름(로컬 {_human_size(entry.size)} / "
                                     f"DB 기록 {_human_size(rec.remote_size)})",
                                entry, rec, ""))
                            progress.tick()
                            continue

                        local_md5 = scanner.fill_md5(entry).md5
                        if trust_size:
                            same.append(rel)
                        else:
                            rmd5 = drive.remote_md5(p.drive_id, rec.file_id, verify_dir)
                            if rmd5 and rmd5 == local_md5:
                                same.append(rel)
                            else:
                                diff.append(_DiffItem(rel, "내용 다름(MD5 불일치)",
                                                      entry, rec, rmd5 or ""))
                                progress.tick()
                                continue

                        if not dry_run:
                            store.upsert_file(FileRecord(
                                drive_id=p.drive_id, rel_path=rel, file_id=rec.file_id,
                                parent_id=rec.parent_id, server_name=rec.server_name,
                                is_dir=False,
                                local_mtime_ns=entry.mtime_ns, local_size=entry.size,
                                local_md5=local_md5,
                                remote_revision=rec.remote_revision,
                                remote_version=rec.remote_version,
                                # 내용이 같다는 것을 방금 해시로 확인했으므로 크기도 같다.
                                # 낡아 있던 rec.remote_size 를 여기서 바로잡는다 — 그 값을
                                # 그대로 되쓰면 오탐의 원인이 DB 에 그대로 남는다.
                                remote_md5=local_md5, remote_size=entry.size,
                                sync_status="synced", last_synced_at=now_iso(),
                            ))
                    except Exception as exc:
                        failed.append((rel, f"{type(exc).__name__}: {exc}"))
                        log.error("대조 실패 %s: %s", rel, exc)
                    progress.tick()
            progress.done()

            _section("결과")
            _kv([
                ("내용 동일(기준선 기록)", f"{len(same)}건"),
                ("내용 다름(사용자 판단 필요)", f"{len(diff)}건"),
                ("대조 실패", f"{len(failed)}건"),
            ])
            if diff:
                _out("")
                _err(f"  로컬과 원격의 내용이 다른 파일 {len(diff)}건 — 어느 쪽을 살릴지 "
                     f"파일마다 정합니다.")
                if dry_run:
                    for it in diff[:_MAX_PLAN_ROWS]:
                        _err(f"      - {it.rel}: {it.why}")
                    _out("    (dry-run — 묻지 않습니다)")
                else:
                    _decide_diffs(store, p, diff, log)
            if failed:
                _out("")
                _list_reasons("실패", failed)
            if dry_run:
                _out("")
                _out("dry-run — DB를 바꾸지 않았습니다.")
            raise typer.Exit(EXIT_FAIL if failed else EXIT_OK)


# ---------------------------------------------------------------------------
# sync — 양방향 (M2)
# ---------------------------------------------------------------------------


META_LAST_SYNC_AT = "last_sync_at"

# 백로그가 전체의 이 비율을 넘으면 델타를 포기하고 전체 순회로 간다.
# 건수만 보고 전환하면 20만 건짜리 드라이브가 501건 때문에 매번 전체를 돈다 —
# 전체 순회 비용은 폴더 수에 비례하므로(폴더당 목록 호출 최소 1회) 백로그가 전체의
# 일부에 불과할 땐 개별 조회가 더 싸다. 그래서 건수와 비율을 **둘 다** 넘을 때만 전환한다.
_BACKLOG_FULL_RATIO = 0.10


def _decide_full_pass(*, forced: bool, cursor_revision: int, scanned_before: bool,
                      synced_before: bool, dirty: int, total: int,
                      recheck: bool = False) -> tuple[bool, str]:
    """이번 패스를 전체 순회로 돌릴지와 그 사유. 사유 ''는 '설명할 것이 없음'.

    델타는 changes에 안 나온 항목을 '변경 없음'으로 두고, 뒤처진 레코드는 개별 조회로만
    따라잡는다(core.remote._probe_dirty). 그 예산이 DEFAULT_PROBE_BUDGET건이므로 백로그가
    그보다 크면 이번 패스는 **어차피 부분 처리로 끝난다**.

    init 직후가 정확히 그 상황이다 — init은 원격 목록을 base로만 기록하고(전 항목
    pending_download) changes 커서는 tip까지 밀어 둔다. 그래서 이어지는 첫 sync가 델타로
    들어가면 changes는 0건이고 예산만큼만 처리한 뒤 나머지는 '원격 미확인'으로 남았다
    (2026-08-10 실측: 15085건 중 500건만 처리, 14585건 보류).
    """
    if forced:
        return True, ""                       # 사용자가 --full로 지시 — 사유 설명 불필요
    if cursor_revision <= 0:
        return True, "changes 커서가 없습니다"
    if not scanned_before:
        return True, "원격 전체 스캔 이력이 없습니다"
    if not synced_before:
        return True, "이 프로파일의 첫 sync입니다"
    if recheck:
        return True, "이름이 바뀐 항목이 옮겨 올 자리에 남은 것이 원격에 있는지 확인합니다"
    if (dirty > DEFAULT_PROBE_BUDGET and total > 0
            and dirty >= total * _BACKLOG_FULL_RATIO):
        return True, (f"미완료 레코드 {dirty}건 / 전체 {total}건 — 델타 예산"
                      f"({DEFAULT_PROBE_BUDGET}건)으로는 부분 처리로 끝납니다")
    return False, ""


# 되돌리기 어려운 동작을 사용자가 표에서 바로 알아보게 한다.
_KIND_EFFECT = {
    "DOWNLOAD_UPDATE": "로컬 파일을 원격본으로 교체",
    "UPLOAD_VERSION": "원격 파일을 로컬본으로 교체",
    "CONFLICT": "로컬 원본을 충돌 사본으로 개명 후 원격본 수신",
    "LOCAL_TRASH": "로컬을 휴지통으로",
    "REMOTE_TRASH": "원격을 휴지통으로",
    "LOCAL_MOVE": "로컬 파일 이동",
    "REMOTE_MOVE": "원격 파일 이동",
}


def _print_sync_plan(pl, stats: DiffStats, view) -> None:
    _section("계획")
    if not pl.actions:
        _out("  변경 없음")
    else:
        rows = [
            [ACTION_LABEL.get(a.kind, a.kind), a.rel_path,
             "-" if a.is_dir else _human_size(a.size), a.note]
            for a in pl.actions[:_MAX_PLAN_ROWS]
        ]
        _table(["동작", "경로", "크기", "비고"], rows)
        if len(pl.actions) > _MAX_PLAN_ROWS:
            _out(f"  ... 외 {len(pl.actions) - _MAX_PLAN_ROWS}건")

    # 표가 잘려도 무엇이 얼마나 일어나는지는 반드시 보이게 한다. 특히 '덮어쓰기'
    # 계열(갱신받기 / 새버전업로드)과 '충돌 사본 생성', '휴지통'은 되돌리기 어렵다.
    if pl.counts:
        _out("")
        _out("  동작별 건수")
        _table(["동작", "건수", "설명"], [
            [ACTION_LABEL.get(k, k), f"{pl.counts[k]}건", _KIND_EFFECT.get(k, "")]
            for k in sorted(pl.counts, key=lambda x: -pl.counts[x])
        ])

    delete_line = f"{pl.delete_count}건"
    if pl.delete_actions and pl.delete_count != pl.delete_actions:
        delete_line += f" (삭제 동작 {pl.delete_actions}건 — 폴더는 하위 전체가 함께 사라짐)"
    _out("")
    _kv([
        ("올릴 용량", _human_size(pl.bytes_up)),
        ("받을 용량", _human_size(pl.bytes_down)),
        ("실제로 사라질 항목", delete_line),
        ("변경 없음", f"{stats.unchanged}건"),
        ("원격 미확인(판단 보류)", f"{stats.skipped_unobserved}건"),
        ("로컬 미확인(판단 보류)", f"{stats.skipped_local_unobserved}건"),
        ("보고만", f"{len(pl.reports)}건"),
        ("보호", f"{len(pl.protected)}건"),
        ("unsyncable", f"{len(pl.unsyncable)}건"),
        ("다음 실행으로 미룸", f"{len(pl.deferred)}건"),
    ])
    if stats.md5_probe_skipped:
        _err(f"  주의: 원격 내용 대조 예산을 넘겨 {stats.md5_probe_skipped}건을 확인하지 못했습니다"
             " — 그 항목은 충돌로 처리됩니다(--md5-probes 로 늘릴 수 있습니다).")
    if stats.hash_failures:
        _err(f"  읽기 실패 {len(stats.hash_failures)}건:")
        _list_reasons("읽기 실패", stats.hash_failures)
    if view is not None and view.truncated:
        _err("  주의: 원격 변경 목록이 잘렸습니다 — 이번 실행은 부분 처리이며 다음 실행에서 이어집니다.")
    if view is not None and view.probe_skipped:
        _err(f"  주의: 미완료 레코드 {view.probe_skipped}건의 원격 상태를 확인하지 못했습니다"
             " — 'dsync sync --full' 로 한 번 전체 재조정하는 것을 권합니다.")
    _list_reasons("보고", pl.reports)
    _list_reasons("보호", pl.protected)
    _list_reasons("unsyncable", pl.unsyncable)
    # 나눠 지우는 실행은 묶음마다 이 화면을 다시 찍는다 — 다음 차례인 것까지 매번 늘어놓으면
    # 이번에 지우는 것이 묻힌다. 건수는 위 표에 그대로 있다.
    _list_reasons("미룸", [r for r in pl.deferred if r[1] != _NOT_THIS_BATCH])


# 로컬에서 사라진 항목의 원격 확인(전파 꺼짐/보류 시) 상한과 재확인 유예.
# 전파되지 않는 '사라짐'은 해소되지 않고 남으므로, 유예 없이 매 실행 전량을
# 조회하면 사라진 건수만큼 탐침 예산을 상시 점유한다(WRITING 실측 143건).
GONE_PROBE_BUDGET = 100
GONE_RECHECK_H = 24.0


def _opt_int(value, default: int) -> int:
    """typer 옵션의 함수 직접 호출(테스트) 방어 — OptionInfo면 기본값."""
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def _gone_probe_ids(base: dict, entries: dict, *, do_delete: bool) -> list[str]:
    """로컬에서 사라진 항목 중 이번에 원격 메타를 확인할 file_id 목록.

    사라진 항목은 원격에 아무 사건도 만들지 않아 changes에 나올 수 없다 — 지목
    확인 없이는 델타가 영원히 '원격 상태 미확인'으로 남긴다(2026-08-10 사용자 보고).

    - 삭제를 전파하는 실행: **전량** 확인(예전 동작 유지). 삭제가 base 레코드를
      정리하므로 반복 비용이 없다.
    - 전파하지 않는 실행(M3 단위 4): 예전에는 아예 확인하지 않았는데, 그러면
      differ의 '삭제 전파가 꺼져 있어 보고만 합니다' 경로가 델타에서 도달 불가라
      '삭제 대기 N건'이 구조적으로 0을 가리킨다(거짓 안전 신호, 설계 §0.6).
      확인하되 (1) 상한 GONE_PROBE_BUDGET, (2) 오래 확인 안 된 것부터,
      (3) GONE_RECHECK_H 안에 확인한 것은 건너뛴다 — 확인 시각은 touch_seen이
      last_synced_at에 남기므로 회전이 실제로 돈다.
    """
    cand = [rec for key, rec in base.items()
            if rec.file_id and key not in entries
            and rec.sync_status not in ("unsyncable", "ignored")]
    if do_delete:
        return [rec.file_id for rec in cand]
    cutoff = (_dt.datetime.now() - _dt.timedelta(hours=GONE_RECHECK_H)) \
        .isoformat(timespec="seconds")
    fresh = [rec for rec in cand if (rec.last_synced_at or "") < cutoff]
    fresh.sort(key=lambda r: (r.last_synced_at or "", r.file_id or ""))
    return [rec.file_id for rec in fresh[:GONE_PROBE_BUDGET]]


def _delete_bytes(action, base: dict) -> int:
    """삭제 1건이 없앨 바이트 수. 폴더는 base의 하위 항목을 합산한다 —
    delete_count가 Action 수 대신 실제 항목 수를 세는 것과 같은 이유다."""
    def _size(rec) -> int:
        return int(rec.local_size or rec.remote_size or 0)
    if not action.is_dir:
        rec = base.get(action.key)
        return _size(rec) if rec is not None else 0
    prefix = action.key + "/"
    return sum(_size(rec) for key, rec in base.items()
               if key == action.key or key.startswith(prefix))


# 무인 실행이 대량 삭제로 멈췄을 때의 안내(플래그 대신). 자동 동기화 창이 이 보류를 보고
# '계획 보기 → y/N' 을 연다(dooray_sync/auto/runner.py 의 삭제 보류 처리). 명령은 적지
# 않는다 — 그 창에는 칠 사람이 없다(AGENTS.md "화면이 명령을 시키면 그 기능은 없는 것이다").
_BULK_UNATTENDED_HINT = (
    "  의도한 삭제가 맞다면 자동 동기화 창에서 y 를 누르세요 — 지울 계획을 먼저 보여 주고\n"
    "  진행할지 묻습니다. 한쪽 폴더가 통째로 사라진 사고라면 누르지 마세요"
    "(그 폴더의 synchere.bat 을 실행해도 같은 질문이 나옵니다).")
_BULK_UNATTENDED_DRY_HINT = (
    "  (dry-run — 아무것도 지우지 않았습니다. 실제 자동 동기화에서는 그 창이 지울 계획을\n"
    "  보여 주고 진행할지 묻습니다.)")


def _delete_fingerprint(pl, *, view=None, local=None, base=None) -> tuple[str, int]:
    """실행될 삭제의 지문과, 지울 원격 폴더 안에 있지만 기준선에 없는 항목 수.

    사람이 본 계획과 실행되는 계획이 같은지 한 줄로 대조하려는 것이다. 들어가는 것:
      - 삭제 동작의 종류·경로 키(순서 무관, path_key 라 실행마다 같다)
      - 질문에 적어 보인 '실제로 사라질 항목' 수(pl.delete_count — 기준선 기준)
      - **지울 폴더 안**에서 관측된 모든 것: 원격 항목(키·file_id·버전), 로컬 항목(키·
        크기·수정 시각), 계획의 다른 항목(이동 — 옮겨 갈 자리 포함 — ·보고·보호·동기화
        불가·미룸)
    폴더 삭제는 동작 하나로 하위 전체를 가져간다. 동작 목록과 기준선 건수만 보면, 미리보기
    뒤에 그 원격 폴더 안으로 들어온 것 — 이 PC 에 담을 수 없는 이름의 파일(동기화 불가라
    폴더 삭제를 막지 않는다), 다른 곳에서 옮겨 들어온 폴더 — 이 지문을 바꾸지 못해 옛
    동의로 함께 휴지통에 갔다(2026-11-10 검토에서 재현). 그래서 폴더 안을 함께 넣는다.

    뷰에 넣지 않은 원격 항목(view.hidden — 이름 충돌로 가려진 것, 제외 규칙에 걸린 것,
    같은 이름의 다른 파일에 가려진 것)도 지울 폴더 안에 있으면 넣고 둘째 반환값에 센다.
    모두 이 PC 에는 없지만 폴더와 함께 휴지통에 간다.

    델타 실행의 원격 뷰는 커서 이후 바뀐 것만 담는다. 미리보기 전부터 원격 폴더 안에 있던 것은
    _look_into_trash 가 지울 폴더의 목록을 직접 읽어 view.hidden 에 더해 준다.

    반환: (지문 16자, 지울 원격 폴더 안의 기준선 밖 관측 항목 수).
    """
    trash = [a for a in pl.actions if a.kind in TRASH_KINDS]
    items = sorted(f"{a.kind}\t{a.key}" for a in trash)
    items.append(f"#count={pl.delete_count}")
    hood, extra = _delete_hood(pl, trash, view=view, local=local, base=base)
    items.extend(sorted(hood))
    return _sha16("\n".join(items)), extra


def _sha16(text: str) -> str:
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _delete_hood(pl, trash, *, view=None, local=None, base=None) -> tuple[set[str], int]:
    """`trash` 중 폴더들의 **안**에서 관측된 모든 것(줄 집합)과, 그중 지울 원격 폴더 안에
    있지만 기준선에 없는 항목 수. 왜 보는지는 _delete_fingerprint 참조.

    살아 있을 수 있는 것(view.doubtful)은 파일 하나라도 **어느 폴더를 못 읽어 모르는지**까지 넣는다.
    사람이 그것을 보고 '예'라고 했으면 지우고, 그 뒤에 되살린 폴더가 나타났으면 다시 묻는다."""
    doubtful = getattr(view, "doubtful", {})
    hood = {f"B\t{k}\t{f}" for a in trash if doubtful and a.kind == KIND_LOCAL_TRASH
            for k in ([a.key, *(k for k in doubtful if k.startswith(a.key + "/"))]
                      if a.is_dir else [a.key])
            for f in doubtful.get(k, ())}
    dir_prefixes = tuple(a.key + "/" for a in trash if a.is_dir)
    remote_prefixes = tuple(a.key + "/" for a in trash if a.is_dir and a.kind == KIND_REMOTE_TRASH)
    extra = 0
    if dir_prefixes:
        def under(key: str, prefixes: tuple = dir_prefixes) -> bool:
            return bool(key) and key.startswith(prefixes)

        def here(key: str) -> bool:
            """이 PC 에 있는 것으로 세는가(_held_keys)."""
            return base is not None and key in base and base[key].sync_status != "unsyncable"

        for a in pl.actions:
            if a.kind in TRASH_KINDS:
                continue
            dest = path_key(a.new_rel_path) if getattr(a, "new_rel_path", "") else ""
            if under(a.key) or under(dest):
                hood.add(f"A\t{a.kind}\t{a.key}\t{dest}")
        for tag, rows in (("R", pl.reports), ("P", pl.protected),
                          ("U", pl.unsyncable), ("D", pl.deferred)):
            for rel, _why in rows:
                k = path_key(rel)
                if under(k):
                    hood.add(f"{tag}\t{k}")
                    if tag == "U" and remote_prefixes and k.startswith(remote_prefixes) \
                            and not here(k):
                        extra += 1
        if view is not None:
            for k, e in getattr(view, "entries", {}).items():
                if under(k):
                    hood.add(f"V\t{k}\t{e.file_id}\t{e.version}")
                    if remote_prefixes and k.startswith(remote_prefixes) \
                            and (base is None or k not in base):
                        extra += 1
            for k, fid, ver, why in getattr(view, "hidden", []):
                if under(k):
                    tag = f"H\t{k}\t{fid}\t{ver}"       # 사유는 넣지 않는다 — 실행마다 다를 수 있다
                    # 담을 수 없는 이름은 위의 "U" 에서 이미 셌다.
                    if why != "unsyncable" and tag not in hood and remote_prefixes \
                            and k.startswith(remote_prefixes) \
                            and not (here(k) and base[k].file_id == fid):
                        extra += 1
                    hood.add(tag)
        if local is not None:
            for k, le in local.items():
                if under(k):
                    hood.add(f"L\t{k}\t{le.size}\t{le.mtime_ns}")
    return hood, extra


# --------------------------------------------------------------------------
# 나눠 지우기 — 사람이 본 항목만, 부르는 쪽이 고른 묶음만 (--confirmed-deletes)
# --------------------------------------------------------------------------
# 무인 임계(--max-auto-deletes/-mb)를 넘은 삭제는 자동 동기화 창이 목록을 보여 주고 묻는다.
# '예'면 몇 건씩 나눠 이 실행을 여러 번 부른다(tools/sync_here.py 의 gradual_delete_flow).
# 전체 지문 하나(--expect-delete-fp)로는 그렇게 못 한다 — 첫 묶음을 지운 순간 남은 계획이
# 달라져 지문이 어긋난다. 그래서 동의를 **항목마다** 묶는다: 그 사이 바뀐 항목만 빠지고
# 나머지는 진행하며, 목록에 없던 새 삭제는 언제나 남겨 둔다(다시 보여 주고 묻는다).
_NOT_THIS_BATCH = "이번 묶음이 아님 - 지우지 않고 남겨 둠"
_UNSEEN_INSIDE = "폴더 안에 아직 확인하지 못한 원격 파일이 있음 - 확인될 때까지 지우지 않음"
_FOUND_LATE = "전체 순회가 뒤늦게 찾아낸 삭제 - 확인하기 전에는 지우지 않음"
_STRANGERS_INSIDE = "두레이의 그 폴더에 이 PC 가 받지 않은 파일이 있음 - 확인하기 전에는 지우지 않음"
_PART_OF_BULK = "한꺼번에 지울 것으로 나온 많은 항목의 일부임 - 확인하기 전에는 지우지 않음"
_MAYBE_BACK = "두레이의 폴더를 읽지 못해 거기 살아 있는지 모름 - 확인하기 전에는 지우지 않음"
_UNVERIFIED_GONE = "원격에서 되살아났는지 아직 확인하지 못함 - 다음 실행에서 다시 봄"


def _held_keys(base: dict) -> tuple[str, ...]:
    """지우면 몇 건이 사라지는지 세는 자리 — 담을 수 없는 이름이라 적어만 둔 것은 뺀다. 이 PC 에 없는
    것이라 따로 센다(_delete_hood). 두 번 세면 셋이 가는데 '3건과 이 PC 에 없는 1건'이라고 묻는다."""
    return tuple(k for k, r in base.items() if r.sync_status != "unsyncable")


def _delete_items(pl, *, view, local, base: dict) -> list[tuple[object, dict]]:
    """계획의 삭제를 한 건씩 — [(동작, 설명)]. 계획을 고치기 **전에** 부른다(미리보기와
    실행이 같은 단계에서 재야 같은 신원이 나온다).

    설명의 id 는 '무엇을 지우나'의 신원이다: 종류·경로·원격 id·기준선 내용. 같은 이름의
    다른 파일로 바뀌면 달라진다. hood 는 폴더 안에서 관측된 것들(과 살아 있을 수 있는 까닭)이다 — 실행 때의 hood 가
    미리보기 때의 것에 **들어 있으면** 통과다. 같은지가 아니라 포함인지를 보는 이유: 앞
    묶음의 실행이 커서를 전진시키면 이미 본 변경은 다시 안 보인다(줄어드는 것은 정상).
    늘어난 것이 있으면 그것은 사람이 못 본 것이다.
    """
    keys = _held_keys(base)
    out: list[tuple[object, dict]] = []
    for a in pl.actions:
        if a.kind not in TRASH_KINDS:
            continue
        rec = base.get(a.key)
        ident = [a.kind, a.key, str(getattr(rec, "file_id", "") or ""),
                 str(getattr(rec, "local_md5", "") or ""),
                 str(getattr(rec, "remote_version", "") or "")]
        hood, extra = _delete_hood(pl, [a], view=view, local=local, base=base)
        out.append((a, {
            "id": _sha16("\t".join(ident)),
            "path": a.rel_path,
            "side": "local" if a.kind == KIND_LOCAL_TRASH else "remote",
            "dir": bool(a.is_dir),
            "n": effective_delete_count([a], keys),
            "bytes": _delete_bytes(a, base),
            "extra": extra,
            "hood": sorted(_sha16(h) for h in hood),
        }))
    return out


def _read_confirmed(path: str) -> dict[str, frozenset[str]]:
    """확인된 삭제 목록 파일 → {id: 허용된 hood}. 못 읽으면 예외 — 부르는 쪽이 아무것도
    하지 않고 멈춘다(빈 목록으로 읽으면 '동의했는데 조용히 안 지움'이 된다)."""
    with open(ext_path(path), encoding="utf-8") as f:
        data = json.load(f)
    return {str(i["id"]): frozenset(str(h) for h in i.get("hood") or ())
            for i in data["items"]}


def _defer_deletes(pl, drop: list, reason: str, base_keys) -> None:
    """삭제 동작 `drop` 만 계획에서 떼어 미룸으로 옮기고, 삭제 관련 수를 다시 센다."""
    gone = {id(a) for a in drop}
    for a in drop:
        pl.deferred.append((a.rel_path, reason))
    pl.actions = [a for a in pl.actions if id(a) not in gone]
    left = [a for a in pl.actions if a.kind in TRASH_KINDS]
    for k in TRASH_KINDS:
        n = sum(1 for a in left if a.kind == k)
        if n:
            pl.counts[k] = n
        else:
            pl.counts.pop(k, None)
    pl.delete_actions = len(left)
    pl.delete_count = effective_delete_count(left, base_keys)


def _trash_over_unseen(pl, view, base: dict) -> list:
    """원격 휴지통으로 보낼 폴더 가운데, **이 PC 가 아직 맞춰 보지 못한** 원격 파일이 든 것.

    폴더 삭제는 하위를 통째로 가져간다. 받기가 실패했거나 충돌로 미룬 파일은 원격에 이 PC 가
    본 적 없는 내용이 있는데, 하필 그 실행의 메타 조회까지 실패하면 그 파일은 '확인 못 함'으로만
    남고 폴더는 그대로 지워졌다(2026-12-30 무작위 비교에서 재현). 조회되면 받기·충돌로 판정돼
    planner 가 폴더 삭제를 스스로 미룬다.

    기록조차 없는 것도 있다 — 적어 두었는데 이번에 확인하지 못한 항목(view.unrevisited)과
    하위 목록을 못 읽은 폴더(view.unlisted). 폴더는 안에 무엇이 있는지 모르는 것이라, 그것을
    담은 폴더뿐 아니라 그 안의 폴더도 미룬다.

    로컬 폴더의 삭제도 하나는 같다 — 원격에서 다른 데로 옮겨져 **옮기기를 기다리는** 것이 아직 그
    안에 있는데 이번에 확인하지 못했으면, 폴더째 지울 때 살아 있는 그것까지 간다. 거꾸로 그 폴더로
    옮겨 **올** 것이었으면 폴더와 함께 지워졌을 수 있다 — 폴더의 기록을 먼저 지우면 그것을 알 길이 없어
    옛 자리에 영영 남는다.

    이름이 겹쳐 뷰에서 가려진 것(_name_twins)은 뺀다. 기다려도 가려진 채라 폴더를 영영 못 지운다 —
    그런 것은 _look_into_trash 가 이름을 대고 묻는다."""
    waits = {item[0] for item in view.unrevisited}
    noted = [path_key(item[1]) for item in view.unrevisited]
    waiting = [k for k, rec in base.items() if rec.file_id in waits] + noted if waits else []
    here = [a for a in pl.actions if waiting and a.kind == KIND_LOCAL_TRASH and a.is_dir
            and any(k.startswith(a.key + "/") for k in waiting)]
    twins = _name_twins(view)
    unseen = [k for k, rec in base.items()
              if rec.file_id and not rec.is_dir and not view.observed(k) and rec.file_id not in twins
              and rec.sync_status not in ("synced", "unsyncable", "ignored")]
    if view.changes_cut:                # 변경을 다 읽지 못했다 — 무엇이 들어오고 나갔는지 모른다
        return [a for a in pl.actions if a.kind in TRASH_KINDS and a.is_dir]
    blind = [path_key(item[1]) for item in view.unrevisited if item[0] not in twins]
    blind += [k for k, e in view.entries.items() if e.file_id in view.unlisted]
    return here + [a for a in pl.actions if a.kind == KIND_REMOTE_TRASH and a.is_dir
                   and (any(k.startswith(a.key + "/") for k in unseen)
                        or any(k == a.key or k.startswith(a.key + "/") or a.key.startswith(k + "/")
                               for k in blind))]


def _name_twins(view) -> dict[str, str]:
    """살아 있는데 대소문자·정규화만 다른 이름의 항목이 자리를 쓰고 있어 뷰에 못 넣은 것 — {file_id: 판}."""
    return {h[1]: h[2] for h in view.hidden if h[3] in ("collision", "shadowed")}


def _look_into_trash(pl, view, base: dict, collector,
                     looked: dict[str, list[str] | None]) -> tuple[list, list]:
    """원격 휴지통으로 보낼 폴더 안을 직접 본다 — (이 PC 가 받지 않은 것이 든 폴더, 확인하지 못한 폴더).

    본 것은 view.hidden 에 더한다. 그래야 사람에게 보여 주는 건수와 동의의 지문에 들어간다. looked 는 이번
    실행에서 이미 본 폴더({폴더 id: 받지 않은 것의 이름들, 못 읽었으면 None}) — 한 번만 읽는다."""
    every = {rec.file_id: a for a in pl.actions if a.kind == KIND_REMOTE_TRASH and a.is_dir
             and (rec := base.get(a.key)) is not None and rec.file_id}
    dirs = {f: a for f, a in every.items() if f not in looked}
    twins = _name_twins(view)
    home = {r.file_id: key for key, r in base.items()
            if r.file_id and r.sync_status not in ("unsyncable", "ignored")
            # 겹친 이름에 가려 그 뒤의 내용을 받지 못한 것은 아는 것이 아니다
            and not (r.file_id in twins and (r.sync_status != "synced" or (
                not r.is_dir and str(r.remote_version) != twins[r.file_id])))}
    told = view.alive_ids()

    def _known(folder: str, fid: str, at: str) -> bool:
        """그 폴더에 들어 있던 것으로 기록됐거나, 거기 있다고 이번에 들었다. 다른 데 있는 줄 아는 것이면
        동료가 방금 옮겨 넣은 것이다 — 아는 파일이라고 함께 지웠다(2026-12-31 무작위 검사에서 재현)."""
        e = view.entries.get(path_key(at))
        return home.get(fid, "").startswith(dirs[folder].key + "/") or (
            fid in home and e is not None and e.file_id == fid)

    for fid, rows in (collector.unknown_inside(
            [(f, a.rel_path) for f, a in dirs.items()], _known) if dirs else {}).items():
        looked[fid] = None if rows is None else [at for _rf, at, temp in rows if not temp]
        if rows is None:
            continue
        view.hidden += [(path_key(at), rf.id, str(rf.version), "excluded" if temp else "unseen")
                        for rf, at, temp in rows if rf.id not in told or rf.id in home]
        if names := looked[fid]:
            _err(f"  두레이의 '{dirs[fid].rel_path}' 폴더에는 이 PC 가 받지 않은 항목이 {len(names)}건 "
                 f"있습니다: {', '.join(names[:3])}{' 등' if len(names) > 3 else ''}")
    return ([a for f, a in every.items() if looked.get(f)],
            [a for f, a in every.items() if f in looked and looked[f] is None])


def _keep_confirmed(pl, items: list[tuple[object, dict]],
                    confirmed: dict[str, frozenset[str]], base: dict) -> int:
    """확인된 삭제만 계획에 남긴다. 반환: 남겨 둔(이번에 지우지 않는) 항목 수."""
    before = pl.delete_count
    drop = [a for a, it in items
            if it["id"] not in confirmed or not set(it["hood"]) <= confirmed[it["id"]]]
    if drop:
        _defer_deletes(pl, drop, _NOT_THIS_BATCH, _held_keys(base))
    return before - pl.delete_count


def _seen_deleted_ids(view, base: dict, *, do_delete: bool, previous: list[str],
                      restored: set[str]) -> list[str]:
    """이번까지 '원격에서 지워졌다'고 본 항목의 file_id — **실행 전에** 부른다.

    이번에 무엇으로 판정했는지는 보지 않는다. 판정이 LOCAL_TRASH 인 것만 적으면 그 순간
    파일을 못 읽었거나(백신·잠금) 상위 폴더가 함께 개명된 것이 빠지고, 원격의 deleted 는
    이미 지나갔으므로 그대로 잊는다(2026-12-30 검토에서 재현). 빼는 근거는 둘뿐이다 —
    살아 있는 것을 봤거나(id 로든, **그 자리에서든**), 실행이 끝나 레코드가 없어졌거나
    (_still_recorded). 자리를 함께 보는 이유: 같은 이름으로 다시 올린 파일은 id 가 새것이라
    id 만 보면 옛 삭제가 남고, 다음 실행이 살아 있는 파일을 지운다(재검토에서 재현).
    """
    alive = view.alive_ids() | restored
    home = {rec.file_id: key for key, rec in base.items() if rec.file_id}
    places = view.folder_places()

    def _moved_in(key: str) -> bool:
        """그 자리에 있는 것이 이 PC 가 **다른 자리**의 것으로 알거나 종류가 다른 항목인가. 그러면
        옛것은 다시 올린 것이 아니라 지워진 채다 — 잊으면 새것이 올 자리를 영영 막는다."""
        e, rec = view.entries.get(key), base.get(key)
        return e is not None and (home.get(e.file_id, key) != key
                                  or (rec is not None and e.is_dir != bool(rec.is_dir)))

    def _other(key: str) -> bool:
        """그 자리에 보이는 것이 기록의 항목을 **대신한 것이 아닌가**."""
        return _moved_in(key) or view.folder_left(key, base, places)

    occupied = {str(rec.file_id) for key, rec in base.items()
                if rec.file_id and ((key in view.entries and not _other(key))
                                    or key in view.moved_out_keys)}
    ids = [f for f in previous if f not in alive and f not in occupied and f not in view.away_ids]
    if do_delete:
        # 폴더가 지워졌다는 소식은 폴더 하나로 올 수 있다. 안의 것까지 적는다 — 이 PC 에서 그 폴더에
        # 새로 넣은 것이 있어 폴더째 지우지 못하면, 폴더는 다시 만들어지고 안의 것은 잊혔다.
        tops = {k for k in view.deleted_keys if (r := base.get(k)) is not None and r.is_dir}
        apart = view.away_ids | {item[0] for item in view.unrevisited}

        def _with_folder(key: str, rec) -> bool:
            return bool(tops) and key not in view.entries and rec.file_id not in apart and any(
                key[:i] in tops for i, c in enumerate(key) if c == "/")

        for key, rec in base.items():
            gone = (key in view.deleted_keys or _with_folder(key, rec)
                    or (view.is_gone(rec.file_id, alive) and _other(key))
                    or (view.is_complete and key not in view.entries
                        and key not in view.moved_out_keys
                        and rec.sync_status not in ("unsyncable", "ignored")))
            if gone and rec.file_id and rec.file_id not in alive:
                ids.append(str(rec.file_id))
    return list(dict.fromkeys(ids))


def _still_away(store: Store, drive_id: str, view, explicit: list[str]) -> list[str]:
    """동기화 범위 밖에 있는 것으로 이어 적을 id — **실행 뒤에** 부른다.

    폴더 하나만 적어 두면 그 안의 것도 밖에 있는 것으로 읽는다(carry_moved_out). 그런데 그
    이름으로 새 폴더가 오거나 이 PC 가 안의 것을 고쳐 올리면 폴더의 기록이 새 id 로 바뀌고, 옛
    id 는 아무 기록에도 없게 된다. 안에 남은 것이 밖에 있다는 것을 그때 잊어, 다음 전체 순회가
    지웠다(2026-12-30 검토에서 재현). 그래서 담고 있는 폴더의 기록이 바뀐 것은 하나씩 적는다."""
    if not view.away_ids:
        return []
    named = set(explicit)
    recs = {path_key(r.rel_path): r for r in store.iter_files(drive_id)
            if r.file_id and r.file_id in view.away_ids}

    def _covered(key: str, rec) -> bool:
        """바로 위 폴더의 기록도 밖의 것인가. 더 위만 그러면 안 된다 — 사이에 새로 만들어진 살아
        있는 폴더가 끼면 carry_moved_out 은 거기서 멈춘다. 기록에 적힌 폴더 id 가 그 폴더의 것이
        아니어도(웹에서 폴더를 다시 만들었거나, 다른 폴더에서 옮겨 온 것) 하나씩 적는다 — 폴더가
        돌아왔을 때 _returned_ids 가 함께 온 것으로 알아보지 못한다."""
        above = recs.get(key.rpartition("/")[0])
        return above is not None and bool(above.is_dir) and rec.parent_id in (
            None, "", above.file_id)

    return sorted({str(r.file_id) for k, r in recs.items()
                   if r.file_id in named or not _covered(k, r)})


def _newly_missing(base: dict, gone: list[str], known: set[str]) -> set[str]:
    """이번 전체 순회가 '목록에 없다'는 것만으로 **처음** 찾아낸 원격 삭제의 file_id.

    known 은 지워졌다는 소식을 들은 것(지난 실행이 적어 두었거나 changes 로 왔다)이다. 폴더의
    소식은 그 안의 것까지다. 나머지는 지워진 것인지 옛 버전 때 밖으로 옮겨진 것인지 알 길이 없다."""
    told = {k for k, r in base.items() if r.file_id in known}
    at = {r.file_id: k for k, r in base.items() if r.file_id}
    return {f for f in gone if f not in known and f in at
            and not any(at[f][:i] in told for i, c in enumerate(at[f]) if c == "/")}


def _must_ask(base: dict, ask_first: set[str], doubtful: Iterable[str] = ()) -> Callable[[object], bool]:
    """물어보고 지울 항목(ask_first, 살아 있을 수 있는 자리 doubtful)이 든 로컬 삭제인가 — 폴더째 지우는
    것은 안에 하나만 있어도 든다."""
    keys = {k for k, r in base.items() if r.file_id in ask_first} | set(doubtful)
    return lambda a: a.kind == KIND_LOCAL_TRASH and (
        a.key in keys or (a.is_dir and any(k.startswith(a.key + "/") for k in keys)))


def _returned_ids(view, base: dict, out: set[str], waiting: set[str]) -> set[str]:
    """밖에 있던(또는 지워졌던) 것 가운데 원격에서 제자리로 돌아온 것의 file_id.

    그 사이 이 PC 의 사본을 사람이 치웠어도 원본을 지우라는 뜻이 아니다(동기화하지 않는 것이었다).
    그냥 두면 '이 PC 에서 지웠다'로 읽어 돌아온 원본을 휴지통에 보낸다(2026-12-30 검토에서 재현).

    폴더로 적어 둔 것은 안의 것까지다. 다만 **그 폴더에 들어 있던 것만** — 같은 이름의 새 폴더에
    사람이 새로 올린 파일은 밖에 있은 적이 없다. 목록을 못 읽어 안의 것이 보이지 않아도 넣는다.
    waiting 은 지난 실행이 아직 맞춰 보지 못한 것이다(META_CAME_BACK)."""
    found = {r.file_id for r in base.values() if r.file_id in waiting}
    if not out:
        return found
    alive = view.by_file_id()
    state: dict[str, tuple[bool, bool]] = {}            # 자리 → (밖에 있었나, 돌아왔나)
    for key in sorted(base, key=lambda k: k.count("/")):
        rec, above = base[key], key.rpartition("/")[0]
        was = back = False
        if above in state and (not rec.parent_id or rec.parent_id == base[above].file_id):
            was, back = state[above]
        was = bool(rec.file_id) and (was or rec.file_id in out)
        back = was and (back or rec.file_id in alive)
        state[key] = (was, back)
        if back:
            found.add(rec.file_id)
    return found


def _shut_out(root: Path, base: dict, entries: dict, scanner: LocalScanner) -> set[str]:
    """제외 규칙에 걸려 스캔에 없을 뿐 이 PC 에 그대로 있는 것의 키 — 치운 것과 다르다."""
    return {k for k, r in base.items() if k not in entries and scanner.is_excluded(r.rel_path)
            and os.path.lexists(ext_path(real_path(root, r.rel_path)))}


def _came_back(view, base: dict, local: dict, returned: set[str], unread: list[str]) -> list[str]:
    """돌아온 것 가운데 이 PC 에 없어 다시 받을 자리 — 기록을 빼면 새것으로 받는다."""
    alive = view.by_file_id()
    blind = [path_key(u) for u in unread if u]
    return [k for k, r in base.items() if k not in local and r.file_id in returned
            and r.file_id in alive and not any(k == b or k.startswith(b + "/") for b in blind)]


def _moved_here(view, base: dict, local: dict, keys: list[str], hash_local) -> set[str]:
    """이 PC 에서 치운 것이 아니라 **이름을 바꾸거나 옮긴** 것의 키 — 같은 내용이 기록에 없는 자리에 있다.

    지울 것으로 미뤄 둔 폴더를 웹에서 되살렸고, 그 사이 사람이 이 PC 에서 이름을 바꿨을 때다. 치운 것으로 보면
    옛 이름은 다시 받고 새 이름은 새 문서로 올라가 같은 문서가 둘이 된다(2026-12-31 검토에서 재현).

    거꾸로 틀리면 **동료가 방금 되살린 것을 다시 두레이 휴지통에 보낸다.** 내용이 같은 새 파일이 하나 있다는
    것만으로 옮긴 것이라 치던 구현이 그랬다 — 폴더를 치우고 그 안에 있던 양식을 두 폴더에 새로 저장했을
    뿐이었다(같은 날 검토에서 재현). 그래서 폴더째 없어졌으면 안의 것이 **절반 넘게** 다른 데 있을 때만이다 —
    기록에 없던 폴더 하나에 같은 이름으로 모여 있거나, 같은 내용이 꼭 하나씩이다. 여러 군데 있으면(다른 한쪽에는
    일부만 있어도) 옮긴 것이 아니라 베낀 것이다. 절반은 되살아난 것이 아니라 그 폴더에 있던 것 전부로 센다 — 하나만 되살렸을 수 있다.
    파일 하나가 없어졌으면 꼭 하나일 때만이다. 빈 파일만으로는 알 수 없다. 두레이에도 이미 있는 파일은 옮겨 간
    자리가 아니다. 못 알아보면 둘이 되지만 잃는 것은 없다."""
    def _top(k: str) -> str | None:
        """통째로 없어진 맨 위 폴더."""
        return next((u for i, c in enumerate(k) if c == "/" and (u := k[:i]) in base and u not in local), None)

    back = set(keys)
    tops = {_top(k) for k in back} - {None}
    files = [k for k, r in base.items() if not r.is_dir and r.local_md5 and k not in local
             and (k in back or tops and _top(k) in tops)]
    sizes = {base[k].local_size for k in files}
    at: dict[str, set[str]] = {}                # 내용 → 그 내용의 새 파일들이 있는 자리
    new_sized: Counter = Counter()
    for k, e in local.items():
        if e.is_dir or k in base or k in view.entries or e.size not in sizes:
            continue
        new_sized[e.size] += 1
        try:
            at.setdefault(e.md5 or hash_local(e).md5, set()).add(k)
        except OSError:
            continue
    same = Counter(base[k].local_md5 for k in files)

    def _paired(k: str) -> bool:
        return bool(base[k].local_size) and same[base[k].local_md5] == 1 \
            and len(at.get(base[k].local_md5, ())) == 1
    whole: dict[str, list[str]] = {}            # 통째로 없어진 폴더(맨 위) → 그 안의 파일
    moved: set[str] = set()                     # 폴더 하나로 옮겨 간 것
    pairs: set[str] = set()                     # 내용만 보고 하나씩 짝지은 것
    for k in files:
        if (top := _top(k)) is not None:
            whole.setdefault(top, []).append(k)
        elif _paired(k):
            pairs.add(k)
    for top, inside in whole.items():
        went_to = Counter(new[:-len(k) + len(top)] for k in inside
                          for new in at.get(base[k].local_md5, ()) if new.endswith(k[len(top):]))
        to = min(went_to, key=lambda t: (-went_to[t], len(t), t), default="")
        its = {to + k[len(top):] for k in inside}       # 거기로 옮겼으면 있을 자리
        # 한 폴더의 두 깊이에 같은 것이 있으면(__init__.py) 안쪽 폴더도 옮겨 간 자리처럼 보인다 — 베낀 것이
        # 아니다. 빈 파일은 아무 데나 있으므로, 다른 한 폴더에 절반 넘게 있을 때만 베낀 것으로 친다
        other = [(new[:-len(k) + len(top)], base[k].local_size) for k in inside
                 for new in at.get(base[k].local_md5, ()) if new.endswith(k[len(top):]) and new not in its]
        copied = any(size for _t, size in other) or any(
            2 * n > len(inside) for n in Counter(t for t, _size in other).values())
        here = [k for k in inside if to + k[len(top):] in at.get(base[k].local_md5, ())
                ] if not copied and to not in base else []
        # 내용으로도 절반이 넘어야 한다 — 양식 하나가 여러 깊이에 있거나 빈 파일이 많으면, 폴더를 치우고 빈
        # 양식만 새로 만든 것이 이름을 바꾼 것으로 읽혔다(2026-12-31 검토에서 재현)
        texts, found = ({base[k].local_md5 for k in ks if base[k].local_size} for ks in (inside, here))
        if 2 * len(here) > len(inside) and 2 * len(found) > len(texts):
            moved.update(here)
        elif 2 * len(here := [k for k in inside if _paired(k)]) > len(inside):
            pairs.update(here)
    # differ 의 _detect_local_moves 도 짝지을 것만 남긴다 — 크기가 같은 것이 또 있으면 거기서는 포기한다.
    # 거기서 못 지은 것을 옮긴 것이라 치면 '이 PC 에서 지웠다'로 읽혀, 되살린 원본이 휴지통에 간다.
    alive = view.alive_ids()
    rivals = Counter(r.local_size for k, r in base.items() if not r.is_dir and k not in local and (
        k in moved or k in pairs or k not in back and not view.is_gone(r.file_id, alive)))
    moved |= {k for k in pairs if rivals[base[k].local_size] == new_sized[base[k].local_size] == 1}
    moved &= back
    # 안의 것을 전부 옮긴 폴더는 폴더도 옮긴 것이다
    stays = {k[:i] for k in keys if not base[k].is_dir and k not in moved
             for i, c in enumerate(k) if c == "/"}
    went = {k[:i] for k in moved for i, c in enumerate(k) if c == "/"}
    return moved | {k for k in keys if base[k].is_dir and k in went and k not in stays}


def _still_back(store: Store, drive_id: str, view, local: dict, returned: set[str]) -> list[str]:
    """돌아온 것 가운데 이번에도 맞춰 보지 못한 것 — **실행 뒤에** 부른다. 이 PC 에 있거나 다시 받은
    것은 끝났고, 아직 밖에 있는 것은 META_MOVED_OUT 이 기억한다."""
    if not returned:
        return []
    return sorted({str(r.file_id) for r in store.iter_files(drive_id)
                   if r.file_id in returned and r.file_id not in view.away_ids
                   and path_key(r.rel_path) not in local})


def _follow_new_ids(store: Store, view, local, base: dict) -> int:
    """같은 자리에 다시 만들어진 원격 항목의 새 id 를 레코드에 옮긴다. 옮긴 건수를 돌려준다.

    내용이 같은 파일과 폴더는 할 일이 없는 것으로 판정돼 레코드에 옛 id(휴지통에 든 것)가
    남는다. 그러면 그 폴더 안의 것을 확인할 때 옛 폴더의 목록을 보고, 받기가 한 번 실패한
    파일은 다시 확인할 id 가 없어 영영 오지 않는다. 옛 id 가 다른 자리에 살아 있거나(이름을
    서로 바꿈) 새 id 가 이미 다른 레코드의 것이면(지운 이름으로 다른 항목이 개명돼 옴) 이동
    판정의 몫이다(담고 있던 폴더가 옮겨 가고 새 폴더가 온 것도 같다) — 한 id 를 두 레코드가 가지면 빈 로컬 폴더를 지운 것이 살아 있는 원격
    폴더를 휴지통에 보낸다. 로컬에 없는 것은 원격 삭제의 대상이 될 수 있어 — 사람이 지운
    것은 옛것이다 — 역시 건드리지 않는다.

    **id 를 옮기는 것은 '그 내용을 안다'는 뜻이 아니다.** executor 는 id 가 다르면 덮지 않고
    넘기는데, id 만 옮기면 그 가드가 풀려 한 번도 본 적 없는 동료의 파일을 덮는다(세 번째
    검토에서 재현: 무인 충돌 보류 → 다음 틱). 그래서 md5 로 같음이 확인된 파일만 아는 것으로
    적고, 아니면 '아직 대조하지 않은 버전'(0)으로 적는다 — 다음 실행이 반드시 다시 확인하고,
    그때까지는 버전 가드가 막는다. 버전·크기만 같은 것은 같은 내용이 아니다."""
    alive = set(view.by_file_id()) | {h[1] for h in view.hidden}
    # 옛것이 어디 갔는지 이번에 못 찾았으면 한 번 기다린다. 먼저 옮겨 적으면 다음 실행이 옛 폴더가
    # 지워진 것을 알아도 이 PC 의 무엇이 거기 들어 있었는지 모른다 — 안의 것이 영영 남았다(무작위
    # 검사에서 재현). 두 번째에도 못 찾으면 옮긴다 — 늘 못 읽는 데로 갔으면 끝이 없고, 그동안 그
    # 폴더에서 고친 것을 올리지 못한다(differ 의 unplaced).
    asked = {str(item[0]) for item in _load_left_behind(store)}
    alive |= {str(item[0]) for item in view.unrevisited} - asked
    ids = [str(rec.file_id) for rec in base.values() if rec.file_id]
    taken = set(ids)
    # 두 자리가 같은 id 를 적고 있으면 그 문서는 이름이 바뀌어 다른 자리에 받아 둔 것이다(고친 옛
    # 것은 그대로 두고). 새 id 로 바꾸면 이 자리의 것이 원래 어느 문서였는지를 잊는다.
    alive |= {i for i, c in Counter(ids).items() if c > 1}
    places = view.folder_places()
    n = 0
    with store.transaction():
        for key, r in view.entries.items():
            rec = base.get(key)
            if rec is None or key not in local or not (rec.file_id and r.file_id) \
                    or rec.file_id == r.file_id or bool(rec.is_dir) != bool(r.is_dir) \
                    or rec.file_id in alive or r.file_id in taken \
                    or view.folder_left(key, base, places) \
                    or rec.sync_status in ("ignored", "unsyncable"):
                continue
            rec.file_id, rec.parent_id = r.file_id, r.parent_id or rec.parent_id
            if not r.is_dir:
                if r.md5 and rec.remote_md5 and r.md5.lower() == rec.remote_md5.lower():
                    rec.remote_version = r.version
                else:
                    rec.remote_version, rec.sync_status = 0, "pending_download"
            store.upsert_file(rec)
            n += 1
    return n


def _left_behind(store: Store, view, pl, drive_id: str,
                 probed_md5: dict[str, str] | None = None,
                 met: list[tuple[str, str]] | tuple = ()) -> list[tuple]:
    """이번에 봤지만 이 PC 에 반영하지 못한 원격 항목 — **실행 뒤에** 부른다.
    (file_id, 경로), 내용을 알면 (file_id, 경로, 판, md5) — 다음 실행이 다시 받아 재지 않게.

    델타는 같은 변경을 두 번 말하지 않으므로, 커서만 전진시키면 이것들은 전체 순회 전까지
    오지 않는다. 옛 이름 자리에 새 파일이 온 것(이동만 하고 지나갔다), 개명된 폴더 아래라 미룬
    것, 보류한 '양쪽 신규' 충돌, 스캔이 못 읽은 파일의 원격 수정이 모두 그랬다(2026-12-30 재현).

    **왜 처리하지 못했는지는 보지 않는다.** 경우를 나열하면 다음 경우를 또 놓친다. 본 것과 지금
    기록이 다르면(그 자리에 그 id 의 기록이 없거나, 본 버전이 아니다) 반영하지 못한 것이다.
    레코드에 새 id 를 적어 두는 것으로 대신하지 않는다 — 그것은 '그 내용을 안다'는 뜻이 되어
    본 적 없는 파일을 덮는 가드를 푼다(_follow_new_ids).

    이 PC 가 방금 원격에서 바꾼 것(삭제·이동·업로드)은 뺀다. 본 것은 바꾸기 전 모습이고,
    바뀐 모습은 다음 델타에 다시 온다.

    met 은 올리려던 자리에서 만난, 이 PC 가 모르는 원격 파일이다. 기록에 맞는 id 가 없으면(0.3.7 이
    두 PC 의 같은 개명 뒤에 남겼다) 아무도 그것을 다시 보지 않아, 고친 내용이 영영 올라가지 않는다."""
    out = {item[0]: tuple(item[1:]) for item in view.unrevisited}
    out.update({fid: (rel,) for fid, rel in met if fid})
    if view.entries:
        now = store.all_by_key(drive_id)
        ours: set[str] = set()
        trashed: tuple[str, ...] = ()
        for a in (pl.actions if pl is not None else ()):
            if a.kind not in (KIND_REMOTE_TRASH, KIND_REMOTE_MOVE,
                              KIND_UPLOAD_NEW, KIND_UPLOAD_VERSION):
                continue
            rec = a.decision.base if a.decision else None
            if rec is None or not rec.file_id:
                continue
            ours.add(rec.file_id)
            here = view.entries.get(a.key)
            if (a.kind == KIND_REMOTE_TRASH and a.is_dir and a.key not in now
                    and (here is None or here.file_id == rec.file_id)):
                trashed += (a.key + "/",)            # 안의 것도 함께 휴지통에 갔다
        for key, e in view.entries.items():
            rec = now.get(key)
            if (not e.file_id or e.file_id in ours or key.startswith(trashed)
                    or (rec is not None and rec.sync_status == "ignored")):
                continue
            if (rec is None or rec.file_id != e.file_id or e.file_id in view.unlisted
                    or (not e.is_dir and _remote_changed(rec, e))):
                md5 = e.md5 or (probed_md5 or {}).get(e.file_id)
                out[e.file_id] = ((e.rel_path, e.version, md5) if md5 and e.version and not e.is_dir
                                  else (e.rel_path,))
    # 폴더를 적으면 그 안은 적지 않는다 — 다시 볼 때 하위를 통째로 재열람한다. 다만 다른 데서 그
    # 안으로 **옮겨 온** 것과 그 안에서 자리를 옮긴 것은 적는다 — 폴더가 밖으로 나가면, 함께 나간
    # 것인지 지워진 것인지를 적어 둔 자리로만 안다(remote.carry_moved_out). 재열람이 도중에 끊겨도
    # 같다 — 잊으면 떠나온 폴더가 지워질 때 살아 있는 것이 함께 간다(2026-12-31 재현).
    dirs = {e.rel_path_key: e.file_id for e in view.entries.values()
            if e.is_dir and e.file_id in out}
    home: dict[str, str | None] = {}

    def _home(fid: str) -> str | None:
        if fid not in home:
            rec = store.get_by_file_id(fid)
            home[fid] = path_key(rec.rel_path) if rec is not None else None
        return home[fid]

    def _covered(fid: str, key: str) -> bool:
        up = next((key[:i] for i in range(len(key) - 1, 0, -1)
                   if key[i] == "/" and key[:i] in dirs), None)
        if up is None:
            return False
        mine, its = _home(fid), _home(dirs[up])
        return mine is None or (its is not None and mine == its + key[len(up):])

    return [(fid, *what) for fid, what in out.items() if not _covered(fid, path_key(what[0]))]


def _still_recorded(store: Store, file_ids: list[str]) -> list[str]:
    """실행이 끝난 뒤에도 레코드가 남은 것 = 아직 로컬에서 못 지운 것. 경로가 아니라 id 로
    찾는다 — 같은 실행에서 상위 폴더가 개명되면 경로는 이미 바뀌어 있다."""
    return [f for f in file_ids if store.get_by_file_id(f) is not None]


def _open_deletes(store: Store, root: Path, local_gone: list[str], undone: list[str]) -> int:
    """아직 끝나지 않은 삭제 — 한쪽에서 사라졌는데 기록이 남아 있는 항목 수.

    미룬 것뿐 아니라 이번에 **판정하지 못한 것**(원격 메타 조회 실패, 로컬 스캔 실패, 상위
    폴더 이동)도 든다. 자동 동기화 창은 '아니오'라는 답을 이것이 0일 때만 거둔다 —
    '미룬 것 0건'으로 거두면, 조회가 한 번 실패한 실행 하나가 거절을 지우고 다음 차례가
    거절한 것을 묻지 않고 지운다(2026-12-30 검토에서 재현).

    기준선(해시)이 없는 파일은 빼고 센다. 그런 것은 늘 '보호'로 판정돼 이 도구가 지울 수
    없으므로, 세면 하나만 있어도 답이 영영 안 걷힌다."""
    n = sum(1 for rec in map(store.get_by_file_id, undone)
            if rec is not None and (rec.is_dir or rec.local_md5))
    for fid in local_gone:
        rec = store.get_by_file_id(fid)
        if rec is not None and not os.path.lexists(ext_path(real_path(root, rec.rel_path))):
            n += 1
    return n


def _load_list(store: Store, key: str) -> list:
    """지난 실행이 meta 에 적어 둔 목록(JSON). 깨졌으면 빈 목록."""
    try:
        data = json.loads(store.get_meta(key) or "[]")
    except ValueError:
        return []
    return data if isinstance(data, list) else []


def _load_dict(store: Store, key: str) -> dict:
    """지난 실행이 meta 에 적어 둔 표(JSON). 깨졌으면 빈 표."""
    try:
        data = json.loads(store.get_meta(key) or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _load_undone(store: Store) -> list[str]:
    """보고도 못 지운 원격 삭제. 깨졌으면 삭제를 못 전파할 뿐 아무것도 안 지운다."""
    return [str(x) for x in _load_list(store, META_UNDONE_LOCAL_TRASH)]


def _load_told(store: Store) -> dict[str, list]:
    """밖에 있던 것이 지워졌다고 들었지만 확인하지 못한 것. 깨졌으면 밖에 있는 것으로 남는다."""
    return {f: v for f, v in _load_dict(store, META_OUTSIDE_TOLD).items()
            if isinstance(v, list) and len(v) == 2 and isinstance(v[1], int)}


def _load_left_behind(store: Store) -> list[tuple]:
    """보고도 반영하지 못한 원격 항목. 깨졌으면 전체 순회 때 온다(적어 두기 전과 같다)."""
    return [(str(x[0]), str(x[1])) if len(x) == 2 else (str(x[0]), str(x[1]), x[2], str(x[3]))
            for x in _load_list(store, META_LEFT_BEHIND)
            if isinstance(x, list) and len(x) in (2, 4)]


def _apply_delete_grade(pl, base: dict, *, max_deletes: int, max_mb: int,
                        base_count: int, unjudged: list[str] | tuple = ()) -> tuple[int, str]:
    """무인 삭제 등급화(설계 I-A1'). 임계 초과면 **삭제 동작만** 계획에서 떼어
    deferred로 옮긴다 — 업로드/다운로드는 그대로 진행한다. 삭제는 되돌리기
    어렵고(휴지통이라도 사람이 모르는 새 비워지면 같다) 사람에게 한 번 묻는 편이 싸다.
    묻는 것은 자동 동기화 창이다 — 목록을 보여 주고 '예'면 이 임계 이하로 나눠
    --confirmed-deletes 로 지운다(2026-12-30 사용자 요구). 기존 대량 삭제 게이트(bulk_delete_abort_*)는 바깥
    그물로 그대로 둔다(이중 방어 — 이 함수는 그 안쪽에서만 동작한다).

    허용 조건(전부 만족): 건수 <= max_deletes AND 용량 <= max_mb AND
    건수 <= 기준선의 1%. 임계값 확정은 5영업일 관측 후(단위 14) — 초기값은
    러너가 보수적으로 넘긴다.

    unjudged 는 함께 사라졌는데 두레이가 답하지 않아 판정하지 못한 것이다. 임계는 이것까지 센다 — 확인된
    것만 세던 구현은 조회가 막힌 동안 45건을 30분마다 4건씩, 한 번도 묻지 않고 전부 두레이 휴지통에 보냈다
    (2026-12-31 검토에서 재현, 0.3.7 도 같다).

    반환: (보류한 삭제 항목 수, 사유). 임계 이하면 (0, "").
    """
    dels = [a for a in pl.actions if a.kind in TRASH_KINDS]
    if not dels or pl.delete_count <= 0:
        return 0, ""
    over: list[str] = []
    dirs = tuple(a.key + "/" for a in dels if a.is_dir)
    more = [k for k in unjudged if not (dirs and k.startswith(dirs))]
    count = pl.delete_count + len(more)
    if max_deletes >= 0 and count > max_deletes:
        over.append(f"건수 {count} > {max_deletes}")
    if max_mb >= 0:
        total = sum(_delete_bytes(a, base) for a in dels) + sum(
            int(base[k].local_size or 0) for k in more if k in base)
        if total > max_mb * 1024 * 1024:
            over.append(f"용량 {_human_size(total)} > {max_mb}MB")
    ratio_cap = max(1, base_count // 100)
    if base_count and count > ratio_cap:
        over.append(f"기준선 {base_count}건의 1%({ratio_cap}건) 초과")
    if not over:
        return 0, ""
    deferred = pl.delete_count
    reason = "무인 삭제 임계 초과(" + ", ".join(over) + ") - 사람 확인 대기"
    _defer_deletes(pl, dels, reason, _held_keys(base))
    return deferred, reason


def _demote_conflicts(pl) -> int:
    """--unattended: 충돌 결정을 실행 전에 보류로 강등한다(설계 I-A2).

    충돌 실행의 첫 동작이 로컬 원본 개명(executor.conflict의 os.replace)인데,
    로컬 루트가 Google Drive 미러 폴더라 다른 복제기가 방금 쓴 파일이 충돌로
    보이는 일이 구조적으로 잦다(설계 §0.2). 원본 개명은 사람이 보는 실행에서만
    한다 — 같은 계획을 사람이 더블클릭하면 그대로 실행된다. md5 대조 예산
    초과분이 충돌로 처리되는 경로(md5_probe_skipped)도 이 강등이 함께 막는다.
    """
    confs = [a for a in pl.actions if a.kind == KIND_CONFLICT]
    if not confs:
        return 0
    for a in confs:
        pl.deferred.append(
            (a.rel_path, "무인 실행은 충돌을 처리하지 않음 - 사람 실행에서 처리"))
        if a.decision and a.decision.remote is not None:
            pl.bytes_down -= a.decision.size or 0
    pl.actions = [a for a in pl.actions if a.kind != KIND_CONFLICT]
    pl.counts.pop(KIND_CONFLICT, None)
    return len(confs)


def _write_report_json(path: str, data: dict) -> None:
    """실행 보고 JSON(임시파일 → 원자 교체, UTF-8). 실패해도 sync 결과를 바꾸지
    않는다 — 보고는 관측 수단이지 실행의 일부가 아니다(무인 러너가 소비, 설계 §4.2).
    """
    # 테스트가 sync()를 함수로 직접 부르면 typer 기본값이 OptionInfo 객체로
    # 들어온다(다른 옵션은 전부 명시 전달하는 관례지만 새 옵션까지 강제할 수 없다).
    # 문자열 경로가 아니면 '보고 요청 없음'이다.
    if not path or not isinstance(path, str):
        return
    try:
        dest = Path(path)
        if str(dest.parent):
            os.makedirs(ext_path(dest.parent), exist_ok=True)
        tmp = dest.with_name(f"{dest.name}.{uuid.uuid4().hex}.tmp")
        with open(ext_path(tmp), "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, ensure_ascii=False, indent=1, default=str)
        os.replace(ext_path(tmp), ext_path(dest))
    except OSError as exc:
        _err(f"  (보고 JSON 기록 실패 — 무시함: {type(exc).__name__}: {exc})")


def _plan_report(pl, stats: DiffStats, view, *, cursor_before: int,
                 cursor_after: int, use_full: bool, why_full: str) -> dict:
    """계획·관측 수치의 JSON 표현. 화면(_print_sync_plan)과 **같은 객체**
    (pl/stats/view)에서 나오므로 두 표면의 숫자가 어긋날 수 없다(설계 I-A10)."""
    return {
        "mode": "full" if use_full else "delta",
        "why_full": why_full or "",
        "remote": {
            "observed": len(view.entries),
            "deleted": len(view.deleted_keys),
            "moved_out": len(view.moved_out_keys),
            "changes_seen": view.changes_seen,
            "subtrees_relisted": view.subtrees_relisted,
            "truncated": bool(getattr(view, "truncated", False)),
        },
        "cursor": {
            "before": cursor_before,
            "after": cursor_after,
            # 델타가 changes를 봤는데 커서가 안 전진하면 R11 계열(커서 갇힘) 신호다.
            # 판정은 러너가 연속 관측으로 한다 — 1회는 정상일 수 있다(설계 §4.4).
            "advanced": cursor_after > cursor_before,
        },
        "plan": {
            "actions": len(pl.actions),
            "counts": dict(pl.counts),
            "delete_count": pl.delete_count,
            "delete_actions": pl.delete_actions,
            "bytes_up": pl.bytes_up,
            "bytes_down": pl.bytes_down,
            "reports": len(pl.reports),
            "protected": len(pl.protected),
            "unsyncable": len(pl.unsyncable),
            "deferred": len(pl.deferred),
        },
        "stats": {
            "unchanged": stats.unchanged,
            "skipped_unobserved": stats.skipped_unobserved,
            "skipped_local_unobserved": stats.skipped_local_unobserved,
            "md5_probes": stats.md5_probes,
            "md5_probe_skipped": stats.md5_probe_skipped,
            "hash_failures": len(stats.hash_failures),
        },
    }


@app.command()
def sync(
    profile: str = typer.Option("default", "--profile", "-p", help="프로파일 이름"),
    dry_run: bool = typer.Option(False, "--dry-run", help="계획만 출력하고 아무것도 바꾸지 않음"),
    full: bool = typer.Option(False, "--full", help="원격 전체 재조정(목록 API 전체 순회)"),
    propagate_deletes: bool = typer.Option(
        False, "--propagate-deletes",
        help="이번 실행에 한해 삭제를 반대쪽에 전파(설정은 바꾸지 않음)"),
    allow_bulk_delete: bool = typer.Option(
        False, "--allow-bulk-delete", help="대량 삭제 임계를 넘겨 진행"),
    md5_probes: int = typer.Option(
        200, "--md5-probes", help="내용 대조를 위해 원격을 받아 볼 최대 건수"),
    report_json: str = typer.Option(
        "", "--report-json",
        help="실행 보고를 JSON으로 기록할 경로(무인 러너용 — 화면과 같은 계산에서 나옴)"),
    max_auto_deletes: int = typer.Option(
        -1, "--max-auto-deletes",
        help="무인 실행용: 삭제 계획이 이 건수를 넘으면 삭제만 보류(-1=게이트 없음)"),
    max_auto_delete_mb: int = typer.Option(
        -1, "--max-auto-delete-mb",
        help="무인 실행용: 삭제 계획 총량 상한 MB(-1=용량 기준 없음)"),
    unattended: bool = typer.Option(
        False, "--unattended",
        help="무인 실행 강등 모드: 충돌 미처리(보류), 로컬 붕괴 시 통째 보류(exit 4)"),
    expect_delete_fp: str = typer.Option(
        "", "--expect-delete-fp",
        help="사람이 미리보기에서 확인한 삭제 계획의 지문(보고서 deletes.fp). 지금 계획의 "
             "삭제가 그것과 다르면 아무것도 하지 않고 중단 — 본 계획만 실행한다"),
    preview_asked: bool = typer.Option(
        False, "--preview-asked", hidden=True,
        help="창이 물어보려고 하는 미리보기용(--dry-run 과 함께): 사람의 답을 기다리는 삭제도 "
             "지울 목록에 넣는다"),
    confirmed_deletes: str = typer.Option(
        "", "--confirmed-deletes",
        help="사람이 확인한 삭제 목록(JSON)의 경로. 거기 적힌 항목만 지우고 나머지 삭제는 "
             "남겨 둔다 — 자동 동기화 창이 몇 건씩 나눠 지울 때 쓴다"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="상세 로그"),
) -> None:
    """양방향 동기화 1회. 충돌은 양쪽을 모두 보존하고, 삭제는 어떤 충돌에서도 이기지 않습니다."""
    log = setup_logging(profile, verbose=verbose)
    unattended = unattended is True   # 함수 직접 호출(테스트)의 OptionInfo 방어
    expect_delete_fp = expect_delete_fp.strip() if isinstance(expect_delete_fp, str) else ""
    with _error_boundary(log):
        p = _load_profile(profile)
        _require_ready(p)
        # sync 정책 게이트(fail-closed). 래퍼만 보게 두면 'dsync sync -p writing'을
        # 직접 치는 사고 경로가 열려 있다 — writing의 제외 사유가 바로 "sync가
        # 보류 4건을 충돌보존으로 판정해 로컬 원본을 개명한다"이므로, 이것은
        # BulkDeleteAbort와 같은 급의 게이트다. 우회 플래그는 두지 않는다 —
        # 결정 변경은 tools/set_sync_mode.py 한 곳으로(단일 정본 유지).
        if p.sync_mode != "sync":
            if p.sync_mode in ("push", "pull"):
                alt = f"  대안: dsync {p.sync_mode} -p {p.name}\n"
            else:
                alt = f"  수동 운용: dsync push -p {p.name} / dsync pull -p {p.name}\n"
            _fail(
                f"프로파일 '{p.name}'은(는) sync_mode={p.sync_mode!r} 로 설정되어 "
                "sync를 실행하지 않습니다.\n"
                + (f"  사유: {p.sync_note}\n" if p.sync_note else "")
                + alt
                + f"  전환하려면: python tools\\set_sync_mode.py {p.name} sync",
                EXIT_CONFIG)
        do_delete = bool(propagate_deletes or p.propagate_deletes)

        # 무인 러너가 소비하는 실행 보고(--report-json). 화면과 같은 객체에서
        # 값을 뽑으므로(I-A10) 여기 담기는 숫자는 화면과 다를 수 없다.
        # 비정상 종료(크래시)면 파일이 안 남는다 — 러너는 '보고 없음 + rc!=0'을
        # 크래시로 분류한다(설계 §4.5). 그래서 일부러 finally로 감싸지 않는다.
        run_report: dict = {
            "schema": 1,
            "version": __version__,
            "profile": p.name,
            "command": "sync",
            "dry_run": bool(dry_run),
            "propagate_deletes": do_delete,
            "started_at": now_iso(),
        }
        # 예외로 끝나도 보고가 남도록 경계에 넘겨 둔다(_fail_report).
        global _ACTIVE_REPORT, _ACTIVE_REPORT_PATH
        _ACTIVE_REPORT = run_report
        _ACTIVE_REPORT_PATH = report_json if isinstance(report_json, str) else ""
        # 확인 목록을 못 읽으면 여기서 멈춘다(아직 아무것도 하지 않았다).
        confirmed = (_read_confirmed(confirmed_deletes)
                     if isinstance(confirmed_deletes, str) and confirmed_deletes else None)

        with _instance_lock(p.name):
            # 실제 모드는 DB(커서·백로그)를 열어 봐야 정해진다(_decide_full_pass).
            # 여기서 "델타"라고 단정하면 자동 전환된 실행의 머리말이 거짓말을 한다.
            mode = "전체" if full else "자동"
            _section(f"sync (profile={p.name}, {mode}{', dry-run' if dry_run else ''})")
            root = p.root_path
            if not os.path.isdir(ext_path(root)):
                _fail(f"로컬 루트가 없습니다: {root}", EXIT_CONFIG)

            with Store(db_path(p.name)) as store:
                # 1) 크래시 복구 — 반드시 잠금 안에서, 다른 무엇보다 먼저
                incomplete = list(store.iter_incomplete())
                # 저널이 비어 있어도 임시파일 찌꺼기는 남을 수 있다(기록 직전에 죽은 경우).
                # 그래서 실제 실행에서는 복구를 **항상** 부른다 — 할 일이 없으면 값이 싸다.
                if incomplete or not dry_run:
                    if dry_run:
                        _section("중단된 작업 복구")
                        _out(f"  미완료 저널 {len(incomplete)}건 — 실제 실행 시 복구합니다(지금은 건드리지 않음)")
                    else:
                        rep = recover(store, p.drive_id, root, logger=log)
                        if rep.scanned or rep.tmp_removed:
                            _section("중단된 작업 복구")
                            _kv([
                                ("복구 표시", f"{rep.scanned}건"),
                                ("임시파일 정리", f"{rep.tmp_removed}건"),
                                ("보존한 충돌 사본", f"{len(rep.conflicts_kept)}건"),
                            ])
                            for rel, status in rep.marked[:10]:
                                _out(f"    재검사 대상: {rel} ({status})")

                # 2) 로컬 스캔
                scanner = LocalScanner(root, p.exclude, logger=log)
                _out("")
                _out("  로컬 스캔 중...")
                entries = scanner.scan()
                base = store.all_by_key(p.drive_id)
                _kv([
                    ("로컬 항목", f"{len(entries)}건"),
                    ("base 레코드", f"{len(base)}건"),
                    ("스캔 제외", f"{len(scanner.skipped)}건"),
                ])
                for s in scanner.skipped[:10]:
                    _err(f"  건너뜀: {s.rel_path} — {s.reason}")
                run_report["local"] = {
                    "entries": len(entries),
                    "base": len(base),
                    "skipped": len(scanner.skipped),
                }

                # 무인 로컬 붕괴 방어(I-A5) — 드라이브 미마운트·GDrive 오프라인·백신
                # 격리·복원 진행 중이면 로컬이 '대량 삭제'처럼 보인다. 그 방향의
                # 오판은 원격을 비우므로, 스캔이 기준선의 절반 미만이면 이번 실행을
                # **통째로** 보류한다(부분 진행 없음). 원격 연결 전에 판정한다.
                # 대량 삭제 게이트보다 앞선 방어선이다 — 그 게이트는 삭제 계획이 선
                # 뒤에 걸리지만, 이 상태에서는 업로드·충돌 판정 자체가 이미 오염돼 있다.
                if unattended and base and len(entries) < len(base) * 0.5:
                    msg = (f"로컬 스캔 {len(entries)}건 < 기준선 {len(base)}건의 50% — "
                           f"로컬이 일시적으로 무너진 상태일 수 있어 무인 실행을 "
                           f"보류합니다. 폴더를 확인한 뒤 synchere.bat 더블클릭으로 "
                           f"직접 실행하세요.")
                    from ..api.faults import Fault
                    run_report["outcome"] = "held"
                    run_report["fault"] = Fault.HELD
                    run_report["held_reason"] = "local_collapse"
                    run_report["finished_at"] = now_iso()
                    _write_report_json(report_json, run_report)
                    log.warning("무인 보류(local_collapse): %s", msg)
                    _fail(msg, EXIT_HELD)

                with _drive_api(p, log) as drive:
                    root_id, prefix = _resolve_remote_root(
                        drive, p.drive_id, p.remote_path, log=log,
                        store=store, profile=p, persist=not dry_run)
                    collector = RemoteCollector(drive, p.drive_id, prefix, root_id,
                                                exclude=p.exclude, logger=log)
                    cursor = store.get_cursor()
                    # dirty 목록은 전환 판정과 델타 수집이 **같은 값**을 봐야 한다.
                    # 따로 조회하면 그 사이에 상태가 바뀌어 판정과 실제가 어긋난다.
                    # 지난 실행이 보고도 못 지운 원격 삭제(아래 carry_deleted). 이것들은 개별
                    # 메타로 확인하지 않는다 — 휴지통에 든 파일의 메타가 '살아 있음'이나 '범위
                    # 밖'으로 읽히면 그 삭제를 다시 잊는다.
                    undone = _load_undone(store)
                    skip = set(undone)
                    dirty = [f for f in store.dirty_file_ids(p.drive_id) if f not in skip]
                    # 로컬에서 사라진 항목의 원격 메타 지목 확인 — 규칙·상한·회전은
                    # _gone_probe_ids docstring 참조(전파 여부로 전량/유예가 갈린다).
                    gone_ids = [f for f in _gone_probe_ids(base, entries, do_delete=do_delete)
                                if f not in skip]
                    # 제외 규칙에 걸린 것은 지울 것이 아니다. 앞에 두면 예산을 다 써서, 수백 개가 든 폴더를
                    # 제외한 뒤로는 정말 지운 것을 묻지 못한다.
                    # 그 가운데서도 이 PC 에 그대로 있는 것이 맨 뒤다 — 그것이 예산을 다 쓰면 제외한 동안
                    # 치운 것을 알아보지 못해, 규칙을 거두는 순간 두레이 휴지통에 간다.
                    on_disk = {base[k].file_id for k in _shut_out(root, base, entries, scanner)}
                    ruled_out = {r.file_id: r.file_id in on_disk for k, r in base.items()
                                 if k not in entries and scanner.is_excluded(r.rel_path)}
                    recheck_due = store.get_meta(META_RECHECK_FULL) == "1"
                    use_full, why_full = _decide_full_pass(
                        forced=full,
                        cursor_revision=cursor.revision,
                        scanned_before=bool(store.get_meta(META_LAST_FULL_SCAN)),
                        synced_before=bool(store.get_meta(META_LAST_SYNC_AT)),
                        dirty=len(dirty),
                        total=store.count_files(p.drive_id),
                        recheck=recheck_due,
                    )
                    rechecking = use_full and recheck_due and not full
                    if rechecking and not dry_run:
                        # 하기로 한 때 표시를 시각으로 바꾼다. 끝난 뒤에 지우면, 목록을 못 읽는
                        # 폴더 하나로 순회가 실패할 때마다 다음 실행도 순회하다 실패해 그
                        # 폴더의 동기화가 통째로 멈춘다(2026-12-30 재현).
                        store.set_meta(META_RECHECK_FULL, now_iso())

                    _section("원격 상태 " + ("전체 순회" if use_full else "변경 수집"))
                    if why_full:
                        # 자동 전환은 반드시 사유를 밝힌다 — 전체 순회는 델타보다 오래
                        # 걸리므로, 이유를 안 적으면 '왜 갑자기 느리지'가 된다.
                        _out(f"  자동 전환: {why_full}")
                    progress = _Progress("원격 항목", every=100)
                    unread = False              # 전체 순회 전의 변경을 못 읽었는가
                    if use_full:
                        # 순회 중에 일어난 변경을 건너뛰지 않도록 커서를 **먼저** 확보한다.
                        tip = drive.advance_to_tip(p.drive_id, cursor)
                        view = collector.full(on_item=lambda _rel: progress.tick())
                        next_cursor = tip
                        # 드라이브 전체를 동기화하면 '범위 밖'이 없다 — 오래 꺼져 있던 PC 가 변경을
                        # 몇 분씩 읽을 까닭도 없다.
                        if cursor.revision > 0 and prefix and not collector.note_moved_out(
                                view, cursor, iter_known_by_file_id(base.values()),
                                [w for w in _load_left_behind(store) if w[0] not in skip],
                                away=map(str, _load_list(store, META_MOVED_OUT)),
                                told=_load_told(store),
                                on_item=lambda _n: progress.tick()):
                            # '목록에 없다'가 지워진 것인지 밖으로 옮긴 것인지 모른다 — 누가 시킨
                            # 순회든 묻고 지운다. 스스로 한 순회면 다음 실행이 그 변경을 읽게 커서를
                            # 둔다. 사람이 시킨 순회면 넘어간다 — 영영 못 읽는 변경이면 --full 이
                            # 그 폴더를 다시 돌게 하는 하나뿐인 길이다.
                            unread, next_cursor = True, tip if full else cursor
                    else:
                        view = collector.delta(
                            cursor,
                            known_by_file_id=iter_known_by_file_id(base.values()),
                            # 사라진 항목을 앞에 둔다 — 예산을 공유하므로, 사용자가 방금 한
                            # 행동(삭제)의 결과가 먼저 보이는 편이 낫다.
                            probe_file_ids=[*(f for f in gone_ids if f not in ruled_out), *dirty,
                                            *sorted((f for f in gone_ids if f in ruled_out),
                                                    key=ruled_out.__getitem__)],
                            # 예산을 명시해 전환 판정과 같은 수를 쓰게 한다(암묵 기본값 금지).
                            max_probes=DEFAULT_PROBE_BUDGET,
                            # 지난 실행이 보고도 반영하지 못한 것(_left_behind). 전체 순회는
                            # 다 보므로 필요 없다.
                            revisit=_load_left_behind(store),
                            away=map(str, _load_list(store, META_MOVED_OUT)), undone=undone,
                            told=_load_told(store),
                            parents={r.file_id: r.parent_id for r in base.values()
                                     if r.file_id and r.parent_id},
                            refusals={f: int(n) for f, n in _load_dict(store, META_REFUSALS).items()
                                      if isinstance(n, int)},
                            on_item=lambda _rel: progress.tick(),
                        )
                        next_cursor = view.cursor
                    told = set(undone) | view.gone_ids
                    was_out = list(map(str, _load_list(store, META_MOVED_OUT)))
                    waited = set(map(str, _load_list(store, META_CAME_BACK)))
                    returned = _returned_ids(view, base, {*was_out, *undone}, waited)
                    # 이 PC 에 그대로 있는 것은 다시 받을 것이 없다. 실행 **전의** 자리로 본다 — 다른
                    # 이름으로 돌아온 것은 이번 실행이 옮기므로, 새 자리는 지금 스캔에 없다.
                    had_copy = {r.file_id for k, r in base.items() if k in entries}
                    came_back = _came_back(view, base, entries, returned,
                                           [s.rel_path for s in scanner.skipped])
                    # 밖에 있던 것은 뺀다 — 이 PC 에 남은 사본을 옮긴 것이지 원본을 옮기라는 뜻이 아니다.
                    ours = returned - waited - _returned_ids(view, base, set(was_out), set())
                    moved_here = _moved_here(
                        view, base, entries, [k for k in came_back if base[k].file_id in ours],
                        scanner.fill_md5)
                    returned -= {base[k].file_id for k in moved_here}
                    came_back = [k for k in came_back if k not in moved_here]
                    back_recs = [base.pop(key) for key in came_back]
                    for r in back_recs:
                        log.info("밖에 있다가 돌아옴 — 다시 받습니다: %s", r.rel_path)
                    shut_out = _shut_out(root, base, entries, scanner)
                    unverified, restored = collector.carry_deleted(
                        view, undone, base, was_out,
                        {f: {str(x): int(n) for x, n in v.items() if isinstance(n, int)}
                         for f, v in _load_dict(store, META_MAYBE_IN).items() if isinstance(v, dict)},
                        gone=map(str, _load_list(store, META_GONE_FOLDERS)))
                    returned |= restored
                    away = collector.carry_moved_out(
                        view, was_out, base, entries,
                        [f for f in undone if f not in restored],
                        _load_left_behind(store), shut_out)
                    # 다시 만든 폴더에서 다른 데로 옮겨 둔 것일 수 있어 아직 지워졌다고 못 하는 것까지 적는다
                    maybe_gone = collector.settle_replaced(view, base)
                    seen_alive = view.alive_ids()
                    view.dead_folders |= {r.file_id for r in base.values()
                                          if r.is_dir and view.is_gone(r.file_id, seen_alive)}
                    seen_deleted = _seen_deleted_ids(view, base, do_delete=do_delete,
                                                     previous=[*undone, *maybe_gone],
                                                     restored=restored)
                    # 묻고 지울 것(META_ASK_FIRST). 지난 실행이 적은 것에 이번에 찾아낸 것을 더한다.
                    # 드라이브 전체를 동기화하면 목록에 없는 것은 지워진 것뿐이라 물을 까닭이 없다.
                    ask_first = set(map(str, _load_list(store, META_ASK_FIRST)))
                    if prefix and (unread or (use_full and not full)):
                        ask_first |= _newly_missing(base, seen_deleted, told)
                    ask_first = (ask_first | view.unsure_ids) & set(seen_deleted)
                    # 로컬에서 사라진 것(받은 적이 있는 것만 — init 만 하고 아직 안 받은 것은
                    # 삭제가 아니다). 실행 뒤 _open_deletes 가 남은 것을 센다.
                    local_gone = [r.file_id for k, r in base.items()
                                  if r.file_id and k not in entries and (r.is_dir or r.local_md5)
                                  and r.sync_status not in ("unsyncable", "ignored")]
                    progress.done()
                    _kv([
                        ("관측 항목", f"{len(view.entries)}건"),
                        ("원격 삭제", f"{len(view.deleted_keys)}건"),
                        ("범위 밖 이동", f"{len(view.moved_out_keys)}건"),
                        ("changes 항목", f"{view.changes_seen}건"),
                        ("하위 재열람", f"{view.subtrees_relisted}건"),
                        ("커서", f"revision={next_cursor.revision}"),
                    ])
                    for c in view.collisions[:10]:
                        _err(f"  경고: 경로키 충돌로 제외 — {c}")

                    # 3) 3-way diff
                    verify_dir = state_dir(p.name) / "verify"

                    def _probe(r) -> str | None:
                        return drive.remote_md5(p.drive_id, r.file_id, verify_dir) or None

                    decisions, stats = diff(
                        base=base, local=entries, remote=view,
                        propagate_deletes=do_delete,
                        hash_local=scanner.fill_md5,
                        md5_probe=_probe, md5_probe_budget=max(0, md5_probes),
                        # 스캔이 못 읽은 경로는 '없음'이 아니라 '모름'이다 — 삭제 판정 금지.
                        local_unobserved=[s.rel_path for s in scanner.skipped],
                        shut_out=shut_out,
                    )

                    def _finish_report(outcome: str, *, result: dict | None = None,
                                       error: str = "") -> None:
                        """종료 시점의 보고 완성 + 기록. rate 카운터는 마지막에
                        스냅샷한다 — 실행 단계에서도 계속 증가하기 때문이다."""
                        from ..api.faults import Fault
                        run_report["outcome"] = outcome
                        run_report["fault"] = {
                            "ok": Fault.OK, "no_changes": Fault.OK,
                            "dry_run": Fault.OK, "partial": Fault.PARTIAL,
                            "aborted_bulk_delete": Fault.HELD,
                            "aborted_plan_changed": Fault.HELD,
                        }.get(outcome, Fault.UNKNOWN)
                        # 보류 사유를 이름으로 남긴다 — 러너가 화면 문구를 해석하지 않고
                        # '무엇 때문에 멈췄나'를 알아야 사람에게 맞는 길을 낼 수 있다.
                        held = {"aborted_bulk_delete": "bulk_delete",
                                "aborted_plan_changed": "plan_changed"}.get(outcome)
                        if held:
                            run_report["held_reason"] = held
                        run_report["finished_at"] = now_iso()
                        # 페이크 클라이언트(테스트)는 counters가 없다 — 보고는 관측
                        # 수단이므로 없으면 빈 dict로 넘어간다(실행에 영향 금지).
                        run_report["rate"] = dict(
                            getattr(getattr(drive, "client", None), "counters", None) or {})
                        if result is not None:
                            run_report["result"] = result
                        if error:
                            run_report["error"] = error
                        _write_report_json(report_json, run_report)

                    def _back(taken: bool = False) -> list[str]:
                        """taken 이면 다시 받기로 한 것은 끝난 것으로 친다(기록을 이미 뺐다)."""
                        done = had_copy | {r.file_id for r in back_recs} if taken else had_copy
                        return _still_back(store, p.drive_id, view, entries, returned - done)

                    # 4) 계획 + 안전 게이트
                    trash_why = trash_unavailable_reason()
                    # 무인 삭제 0건(사람이 '아니오'라고 한 폴더)이면 아래에서 삭제를 모두 떼어
                    # 둔다. 그런데도 대량 삭제 게이트로 멈추면, 거절한 것이 쌓여 기준에 닿는
                    # 순간 지울 것도 없이 업로드·받기까지 멈춘다(재검토에서 재현).
                    no_deletes = (unattended and confirmed is None
                                  and _opt_int(max_auto_deletes, -1) == 0)
                    _max_del = _opt_int(max_auto_deletes, -1)
                    _max_del_mb = _opt_int(max_auto_delete_mb, -1)
                    # 시키지 않은 전체 순회가 처음 찾아낸 것은 몇 건이든, 어느 창에서든 묻는다.
                    # '목록에 없다'는 지웠다는 뜻만은 아니다 — 옛 버전 때 밖으로 옮겨진 것은 적어 둔
                    # 곳이 없다. 묻는 것은 그것뿐이고 나머지 동기화는 이어진다(대량 삭제로 세지
                    # 않는다). 물어보려고 보여 주는 미리보기(--preview-asked)에서는 떼지 않는다 —
                    # 사람이 직접 친 --dry-run 은 실제 실행이 할 일을 그대로 보여야 한다.
                    # 못 읽은 폴더에 살아 있을 수 있는 것(view.doubtful)도 같다 — 끝없이 미루지 않고 묻는다.
                    ask_apart = bool((ask_first or view.doubtful) and confirmed is None
                                     and not expect_delete_fp and preview_asked is not True)
                    held_keys = _held_keys(base)
                    late_ask = _must_ask(base, ask_first, view.doubtful) if ask_apart else None
                    looked: dict[str, list[str] | None] = {}
                    in_all = 0      # 대량 삭제 기준을 넘었는데 일부만 지울 수 있을 때, 넘은 그 건수

                    def _plan(allow: bool, must_ask, unjudged=()):
                        return build_plan(decisions, base_count=len(base), p=p,
                                          allow_bulk_delete=allow,
                                          trash_ok=trash_why is None,
                                          trash_reason=trash_why or "",
                                          # 폴더 삭제가 실제로 몇 건을 지우는지 환산하는 근거
                                          base_keys=held_keys, must_ask=must_ask,
                                          unjudged=unjudged)

                    def _not_now(pl) -> tuple[list, list, list]:
                        """어느 실행도 이번에 지우지 않을 것 — (되살아났는지 모르는 것, 안에 무엇이 있는지
                        모르는 폴더), 그리고 사람에게 물어볼 것이 든 폴더."""
                        # 변경을 다 읽지 못했다. 그것이 든 폴더도 같다.
                        unsure = [a for a in pl.actions if a.kind == KIND_LOCAL_TRASH
                                  and any(a.key == k or a.key.startswith(k + "/")
                                          or k.startswith(a.key + "/") for k in unverified)]
                        gone = {id(a) for a in unsure}
                        unmet = [a for a in _trash_over_unseen(pl, view, base) if id(a) not in gone]
                        if no_deletes:
                            return unsure, unmet, []
                        gone |= {id(a) for a in unmet}
                        ask, unread = _look_into_trash(pl, view, base, collector, looked)
                        return (unsure, unmet + [a for a in unread if id(a) not in gone],
                                [a for a in ask if id(a) not in gone])

                    # 함께 사라졌는데 두레이가 답하지 않아 판정하지 못한 것. 제외 규칙에 걸린 것은 사라진 것이
                    # 아니고, 하루가 지나도록 답이 없는 것은 함께 사라진 것이 아니다 — 세면 평범한 삭제가 전부
                    # 질문이 된다(2026-12-31 검토에서 재현).
                    unjudged = [k for k, r in base.items() if r.file_id in view.unasked
                                and k not in entries and not view.observed(k)
                                and r.file_id not in ruled_out and (r.is_dir or r.local_md5)]
                    tries = _load_dict(store, META_UNASKED)
                    view.unasked_runs = {
                        base[k].file_id: 1 + (n if isinstance(n := tries.get(base[k].file_id), int) else 0)
                        for k in unjudged}
                    unjudged = [k for k in unjudged if view.unasked_runs[base[k].file_id] <= REFUSED_RUNS]

                    def _gated_plan():
                        nonlocal in_all
                        try:
                            fits = _plan(allow_bulk_delete or no_deletes, late_ask)
                            if unjudged and not (allow_bulk_delete or no_deletes):
                                # 조회가 막힌 동안에는 200건이 사라져도 확인된 몇 건만 보인다. 그것만 세던
                                # 구현은 실행마다 몇 건씩, 한 번도 묻지 않고 전부 두레이 휴지통에 보냈다
                                # (2026-12-31 검토에서 재현, 0.3.7 도 같다).
                                try:
                                    _plan(False, late_ask, unjudged)
                                except BulkDeleteAbort as over:
                                    in_all = over.count
                            return fits
                        except BulkDeleteAbort as over:
                            # 어차피 지우지 않을 것까지 세어 멈췄을 수 있다. 그러면 창은 '지울 것이
                            # 없다'며 묻지도 못하고, 하위 폴더 하나를 못 읽는 동안 폴더 전체의 동기화가
                            # 영영 멈춘다(2026-12-31 검토에서 재현). 그것을 빼고 다시 센다.
                            # 기준 아래로 내려가도 **남은 것을 그냥 지우지는 않는다** — 한꺼번에 사라진
                            # 것의 일부다. 폴더 둘이 사고로 없어졌는데 하나를 못 읽자, 다른 하나가 묻지도
                            # 않고 두레이 휴지통에 갔다(같은 날 검토에서 재현). 떼어 두고 묻는다(아래).
                            unsure, unmet, _ask = _not_now(_plan(True, late_ask))
                            off = {(a.kind, a.key) for a in [*unsure, *unmet]}
                            if not off:
                                raise
                            less = _plan(False, lambda d: (d.kind, d.key) in off or bool(
                                late_ask is not None and late_ask(d)))
                            in_all = over.count
                            return less

                    try:
                        pl = _gated_plan()
                    except BulkDeleteAbort as exc:
                        run_report["bulk_delete"] = {
                            "why": getattr(exc, "why", ""),
                            "count": int(getattr(exc, "count", 0) or 0),
                            "actions": int(getattr(exc, "actions", 0) or 0),
                        }
                        # 무인 실행에는 플래그를 붙여 다시 칠 사람이 없다. 자동 동기화
                        # 창이 계획을 보여 주고 묻는다는 사실을 그 자리에서 말한다
                        # ("화면이 명령을 시키면 그 기능은 없는 것이다" — AGENTS.md).
                        if not unattended:
                            text = str(exc)
                        else:
                            text = exc.text(_BULK_UNATTENDED_DRY_HINT if dry_run
                                            else _BULK_UNATTENDED_HINT)
                        if rechecking and not dry_run:
                            # 스스로 한 전체 순회가 잊고 있던 삭제를 찾아냈다. 적어 두지 않으면 답할
                            # 때까지 실행마다 전체를 다시 훑는다. 커서는 그대로 둔다 — 적은 것은
                            # 하나도 반영하지 않았다.
                            _save_cursor(store, cursor, True, view=view, undone=seen_deleted, away=away,
                                         left=_left_behind(store, view, None, p.drive_id,
                                                           stats.probed_md5),
                                         ask=ask_first, back=_back())
                        _finish_report("aborted_bulk_delete", error=text)
                        _fail(text, EXIT_FAIL)
                        raise AssertionError("도달 불가")

                    # 무인 삭제 등급화(I-A1') — 대량 게이트 통과분 중에서도 임계를
                    # 넘는 삭제는 떼어 보류한다. 화면 출력 **전에** 적용해, 사람이
                    # 보는 계획과 실행되는 계획이 같게 한다(I-A10).
                    unsure, unmet, strangers = _not_now(pl)
                    if unsure:
                        _defer_deletes(pl, unsure, _UNVERIFIED_GONE, held_keys)
                        log.warning("변경을 다 읽지 못해 삭제 %d건을 다음으로 미룸", len(unsure))
                    if unmet:
                        _defer_deletes(pl, unmet, _UNSEEN_INSIDE, held_keys)
                        log.warning("확인하지 못한 원격 파일이 든 폴더 삭제 %d건을 미룸", len(unmet))
                    # '아니오'라고 한 폴더의 실행은 이것도 함께 세어 미룬다. 묻는 쪽이 건수를 맞추게 적는다.
                    shut = [a for a in unmet if (r := base.get(a.key)) is not None
                            and looked.get(r.file_id, ()) is None]
                    planned_deletes = pl.delete_count
                    deferred_deletes, defer_why = 0, ""
                    found_late, blind = 0, []
                    if ask_apart:
                        late = list(filter(_must_ask(base, ask_first), pl.actions))
                        if late:
                            _defer_deletes(pl, late, _FOUND_LATE, held_keys)
                            found_late = planned_deletes - pl.delete_count
                            log.warning("전체 순회가 뒤늦게 찾아낸 삭제 %d건은 확인을 기다림", found_late)
                        blind = list(filter(late_ask, pl.actions))
                        if blind:
                            n = pl.delete_count
                            _defer_deletes(pl, blind, _MAYBE_BACK, held_keys)
                            found_late = planned_deletes - pl.delete_count
                            log.warning("두레이의 폴더를 읽지 못해, 살아 있을 수 있는 삭제 %d건은 확인을 기다림",
                                        n - pl.delete_count)
                    if confirmed is None and not expect_delete_fp and preview_asked is not True:
                        # 이 PC 에서 폴더를 지우거나 옮긴 사람은 그 안의 이것을 본 적이 없다.
                        here = {id(a) for a in pl.actions}
                        strangers = [a for a in strangers if id(a) in here]
                        if strangers:
                            _defer_deletes(pl, strangers, _STRANGERS_INSIDE, held_keys)
                            found_late = planned_deletes - pl.delete_count
                            log.warning("이 PC 가 받지 않은 파일이 든 폴더 삭제 %d건은 확인을 기다림",
                                        len(strangers))
                        rest = [a for a in pl.actions if a.kind in TRASH_KINDS] if in_all else []
                        if rest:
                            n = pl.delete_count
                            _defer_deletes(pl, rest, _PART_OF_BULK, held_keys)
                            found_late = planned_deletes - pl.delete_count
                            _err(f"  지울 것으로 나온 항목이 모두 {in_all}건입니다. 지금 확인할 수 없는 것은 "
                                 f"그대로 두고, 나머지 {n}건도 확인하기 전에는 지우지 않습니다")
                            log.warning("한꺼번에 지울 것으로 나온 %d건 가운데 %d건은 확인을 기다림",
                                        in_all, n)
                    # 한 건씩의 신원 — 미리보기는 보고서에 적고, 나눠 지우는 실행은 대조한다.
                    del_items = (_delete_items(pl, view=view, local=entries, base=base)
                                 if dry_run or confirmed is not None else [])
                    if confirmed is not None:
                        # 사람이 확인한 것만 남긴다. 임계는 여기서 다시 보지 않는다 — 한 번에
                        # 몇 건인지는 묶음을 고른 쪽이 이미 임계로 정했다.
                        deferred_deletes = _keep_confirmed(pl, del_items, confirmed, base)
                    elif _max_del >= 0:
                        deferred_deletes, defer_why = _apply_delete_grade(
                            pl, base, max_deletes=_max_del, max_mb=_max_del_mb,
                            base_count=len(base), unjudged=unjudged)
                    if found_late:
                        deferred_deletes += found_late
                        defer_why = defer_why or (_PART_OF_BULK if in_all else
                                                  _STRANGERS_INSIDE if strangers else
                                                  _MAYBE_BACK if blind else _FOUND_LATE)
                    conflicts_deferred = _demote_conflicts(pl) if unattended else 0

                    _print_sync_plan(pl, stats, view)
                    if confirmed is not None:
                        _out(f"  이번 묶음에서 지울 항목 {pl.delete_count}건"
                             f" · 남겨 둔 항목 {deferred_deletes}건")
                        log.info("확인된 삭제 묶음: 지울 항목 %d건 · 남김 %d건",
                                 pl.delete_count, deferred_deletes)
                    elif deferred_deletes:
                        what = "무인 삭제 보류" if unattended else "삭제 보류"
                        _err(f"  {what} {deferred_deletes}건 — {defer_why}")
                        log.warning("%s %d건 — %s", what, deferred_deletes, defer_why)
                    if conflicts_deferred:
                        _err(f"  무인 충돌 보류 {conflicts_deferred}건 — 로컬 원본을 "
                             f"개명하지 않고 사람 실행으로 미룹니다")
                        log.warning("무인 충돌 보류 %d건", conflicts_deferred)
                    run_report.update(_plan_report(
                        pl, stats, view,
                        cursor_before=cursor.revision,
                        cursor_after=next_cursor.revision,
                        use_full=use_full, why_full=why_full))
                    run_report["unattended"] = unattended
                    delete_fp, delete_extra = _delete_fingerprint(pl, view=view, local=entries,
                                                                  base=base)
                    run_report["deletes"] = {
                        "planned": planned_deletes,
                        "deferred": deferred_deletes,
                        "gone_probed": len(gone_ids),
                        # 이번에 **실행될** 삭제(등급화 뒤)의 건수와 지문. 사람이 미리보기를
                        # 보고 동의하면 실행 쪽이 --expect-delete-fp 로 이 지문을 들고 온다.
                        "count": pl.delete_count,
                        "actions": pl.delete_actions,
                        "fp": delete_fp,
                        # 지울 원격 폴더 안에서 관측됐지만 기준선에 없는 항목(이 PC 에 없는
                        # 것 — 담을 수 없는 이름, 옮겨 들어온 것). 폴더와 함께 휴지통에 간다.
                        "extra_remote": delete_extra,
                        "aside": effective_delete_count(shut, held_keys) + len(unjudged),
                    }
                    if dry_run or confirmed is not None:
                        # 자동 동기화 창이 목록을 보여 주고, 나눠 지울 묶음을 고르는 근거.
                        # 나눠 지우는 실행에도 **이번 묶음이 아닌 것까지** 적는다 — 뒤 묶음의
                        # 폴더에 방금 들어온 것은 이 실행만 본다(커서가 지나가면 안 보인다).
                        run_report["deletes"]["items"] = [it for _a, it in del_items]
                    if found_late:
                        # 건수가 임계 이하여도 창이 물어야 한다. 답할 때까지 지우지 않는 것은 창의
                        # 표시가 아니라 META_ASK_FIRST 가 지킨다.
                        run_report["deletes"]["ask"] = True
                    if deferred_deletes:
                        # 남겨 둔 것이 지난번과 같은가 — 같은 목록에 '아니오'라고 한 사람에게
                        # 30분마다 다시 묻지 않기 위한 표식.
                        run_report["deletes"]["deferred_fp"] = _sha16("\n".join(sorted(
                            path_key(rel) for rel, why in pl.deferred
                            if why in (defer_why, _NOT_THIS_BATCH, _FOUND_LATE, _MAYBE_BACK,
                                       _STRANGERS_INSIDE, _PART_OF_BULK))))
                    run_report["conflicts_deferred"] = conflicts_deferred

                    # 동의한 계획만 실행한다. 미리보기와 실행 사이(사람이 읽고 답하는 동안)에
                    # 삭제 대상이 바뀌었으면 — 늘었든 줄었든 — 그 동의는 지금 계획의 동의가
                    # 아니다. 아무것도 하지 않고 멈추고, 다시 보여 주고 묻게 한다.
                    if expect_delete_fp and expect_delete_fp != delete_fp:
                        msg = (
                            "확인한 삭제 계획과 지금 계획이 달라 **아무것도 실행하지 않고** "
                            f"중단했습니다(지금 삭제 {pl.delete_count}건).\n"
                            "  미리보기를 다시 보고 결정하세요 — 그 사이 원격이나 로컬이 바뀌었습니다.")
                        _finish_report("aborted_plan_changed", error=msg)
                        _fail(msg, EXIT_FAIL)
                        raise AssertionError("도달 불가")

                    # 보호·보고 판정을 파일 로그에도 남긴다. 화면에만 나오면 창을 닫는
                    # 순간 증거가 사라져, 일시 상태('기준선 없음' 등)의 사후 진단이
                    # 불가능하다(2026-08-07 spri2026 사건).
                    for _rel, _why in pl.protected:
                        log.info("보호: %s — %s", _rel, _why)
                    for _rel, _why in pl.reports:
                        log.info("보고: %s — %s", _rel, _why)

                    def _count_open() -> list[str]:
                        """남은 삭제를 세어 보고서에 적고, 이어 갈 원격 삭제 목록을 돌려준다."""
                        still = _still_recorded(store, seen_deleted)
                        run_report["deletes"]["open"] = _open_deletes(
                            store, Path(p.local_root), local_gone, still)
                        return still

                    if dry_run:
                        _count_open()
                        _finish_report("dry_run")
                        _out("")
                        _out("dry-run — 아무것도 변경하지 않았습니다.")
                        raise typer.Exit(EXIT_OK)

                    if view.away_ids or returned:
                        # 폴더 기록의 id 를 새 폴더의 것으로 바꾸기 **전에** 안의 것까지 하나씩 적는다.
                        # 바꾸고 나서 꺼지면 무엇이 밖에 있었는지 알 길이 없다.
                        with store.transaction():
                            store.set_meta(META_MOVED_OUT, json.dumps(sorted(view.away_ids)))
                            store.set_meta(META_CAME_BACK, json.dumps(_back()))
                    for key in came_back:
                        store.delete_by_key(p.drive_id, key)    # 받기가 실패해도 지운 것으로 읽지 않게
                    moved_ids = _follow_new_ids(store, view, entries, base)
                    if moved_ids:
                        log.info("같은 자리에 다시 만들어진 원격 항목 %d건의 id 를 갱신", moved_ids)
                    for rel, reason in stats.hash_failures:
                        _record_error(store, p.drive_id, rel, False, reason)
                    _mark_unsyncable_rows(store, p.drive_id, pl.unsyncable)

                    if not pl.actions:
                        store.set_meta(META_LAST_SYNC_AT, now_iso())
                        _save_cursor(store, next_cursor, use_full, view=view, undone=_count_open(),
                                     left=_left_behind(store, view, pl, p.drive_id, stats.probed_md5),
                                     away=_still_away(store, p.drive_id, view, away), ask=ask_first,
                                     back=_back(taken=True),
                                     recheck=_needs_recheck(store, stats, was_full=use_full,
                                                            do_delete=do_delete))
                        _finish_report("partial" if stats.hash_failures else "no_changes")
                        _out("")
                        _out("변경 없음.")
                        raise typer.Exit(EXIT_FAIL if stats.hash_failures else EXIT_OK)

                    if rechecking:
                        # 스스로 한 전체 순회가 찾아낸 것을 **먼저** 적는다(커서는 그대로). 막힌
                        # 이동만 끝내고 창이 닫히면, 다시 전체를 볼 까닭이 없어져 나머지를 잊는다.
                        _save_cursor(store, cursor, True, view=view, undone=seen_deleted, ask=ask_first,
                                     away=_still_away(store, p.drive_id, view, away), back=_back(taken=True),
                                     left=_left_behind(store, view, None, p.drive_id,
                                                       stats.probed_md5))
                    # 5) 실행
                    _section("실행")
                    journal = SyncJournal(store)
                    ex = SyncExecutor(drive, store, p, base, journal,
                                      root_id=root_id, remote_prefix=prefix, logger=log,
                                      # 폴더 삭제 직전 하위 전체를 스캔 시점과 대조하는 근거
                                      local_snapshot=entries,
                                      # 스캔이 못 읽은 경로는 실행 단계에서도 삭제 금지
                                      local_unobserved=[s.rel_path for s in scanner.skipped],
                                      kept={k for k, r in base.items()
                                            if r.file_id in view.away_ids},
                                      remote_dirs={k: e for k, e in view.entries.items()
                                                   if e.is_dir and e.file_id},
                                      look_again=collector.changed_inside,
                                      look_at_file=collector.changed_file)
                    run_progress = _Progress("처리", every=20)
                    trash_plan = [(a, effective_delete_count([a], held_keys))
                                  for a in pl.actions if a.kind in TRASH_KINDS]
                    report = ex.run(pl, on_progress=lambda _a: run_progress.tick())
                    run_progress.done()
                    # 지운 것은 executor 가 base 에서 뺀다 — 남아 있으면 못 지운 것이다(열려
                    # 있는 파일, 직전 변경 보호). 창이 "몇 건 지웠습니다"를 이 수로 말한다.
                    # 그 자리에 다른 항목이 옮겨 와 있으면(id 가 다르다) 지운 것이 맞다.
                    def _still(a) -> bool:
                        rec, was = base.get(a.key), a.decision.base if a.decision else None
                        return rec is not None and (was is None or not was.file_id
                                                    or rec.file_id == was.file_id)

                    run_report["deletes"]["done"] = sum(
                        n for a, n in trash_plan if not _still(a))
                    run_report["deletes"]["failed"] = sum(
                        n for a, n in trash_plan if _still(a))
                    if confirmed is not None:
                        # 어느 항목인지도 남긴다. 폴더 안 건수는 실행 사이에 달라질 수 있어
                        # (담을 수 없는 이름이 그 사이 기록되면 8건이 9건이 된다) 창은 사람이
                        # 본 목록의 건수로 센다 — "(10/9) 지웠습니다"가 나오지 않게.
                        tried = {id(a) for a, _n in trash_plan}
                        run_report["deletes"]["done_ids"] = [
                            it["id"] for a, it in del_items if id(a) in tried and not _still(a)]
                        run_report["deletes"]["failed_ids"] = [
                            it["id"] for a, it in del_items if id(a) in tried and _still(a)]
                        # 왜 못 지웠는지는 실행기가 안다 — 창이 짐작해서 말하지 않게 넘긴다.
                        why_not = {path_key(rel): str(why)
                                   for rel, why in [*report.protected, *report.failures]}
                        run_report["deletes"]["failed_why"] = {
                            it["id"]: why_not.get(a.key, "") for a, it in del_items
                            if id(a) in tried and _still(a)}

                    store.set_meta(META_LAST_SYNC_AT, now_iso())
                    # 이번에 원격 상태를 확인한 미완료 레코드에 확인 시각을 남긴다 —
                    # 다음 실행의 dirty 회전이 그 뒤부터 시작한다(앞부분만 반복 확인 방지).
                    if view.probed_ids:
                        store.touch_seen(p.drive_id, sorted(view.probed_ids))
                    # 커서는 실행이 끝난 뒤에만 전진시킨다. 실패한 항목은 sync_status가
                    # 'synced'가 아니므로 다음 실행의 dirty 조회가 반드시 다시 확인한다.
                    _save_cursor(store, next_cursor, use_full, view=view, undone=_count_open(),
                                 left=_left_behind(store, view, pl, p.drive_id, stats.probed_md5,
                                                   met=report.met),
                                 away=_still_away(store, p.drive_id, view, away), ask=ask_first,
                                     back=_back(taken=True),
                                 recheck=_needs_recheck(store, stats, was_full=use_full,
                                                        do_delete=do_delete))
                    _sync_summary(report, pl)
                    _finish_report(
                        "partial" if (report.failures or stats.hash_failures) else "ok",
                        result={
                            "done": dict(report.done),
                            "bytes_up": report.bytes_up,
                            "bytes_down": report.bytes_down,
                            "conflicts": len(report.conflicts),
                            "protected": len(report.protected),
                            "failures": len(report.failures),
                            "renamed_by_server": len(report.renamed_by_server),
                        })

                    if report.failures or stats.hash_failures:
                        raise typer.Exit(EXIT_FAIL)


# 막힌 이동 때문에 스스로 전체 순회로 바꾸는 것은 이 시간에 한 번까지다. 전체 순회가 끝나면
# 모르던 것이 남지 않으므로 보통 한 번이면 된다 — 어긋나더라도 30분마다 돌지 않게 하는 상한이다.
RECHECK_FULL_H = 24.0


def _needs_recheck(store: Store, stats: DiffStats, *, was_full: bool, do_delete: bool) -> bool:
    """다음 실행을 전체 순회로 돌려야 막힌 이동이 풀리는가. 삭제를 전파하지 않는 설정이면
    알아낸들 자리를 비우지 않으므로 하지 않는다."""
    if was_full or not do_delete or not stats.unknown_occupants:
        return False
    cutoff = (_dt.datetime.now() - _dt.timedelta(hours=RECHECK_FULL_H)).isoformat(timespec="seconds")
    return max(store.get_meta(META_LAST_FULL_SCAN) or "",
               store.get_meta(META_RECHECK_FULL) or "") < cutoff


def _gone_folders(store: Store, view, undone: set[str]) -> list[str]:
    """지워졌는데 기록이 이미 없는 폴더(META_GONE_FOLDERS). 살아 있는 것을 봤거나 소식이 다시 온 것은 뺀다 —
    그때부터는 어느 폴더를 기다리는지 짝(META_MAYBE_IN)이 말해 준다. 드라이브 어디서 지워진 것이든 오므로
    최근 것만 둔다."""
    seen = view.alive_ids() | view.unread_news.keys() | undone
    old = [str(x) for x in _load_list(store, META_GONE_FOLDERS)]
    new = sorted(view.dead_folders, key=lambda f: (view.told_gone.get(f, -1), f))
    return [f for f in dict.fromkeys([*old, *new]) if f not in seen][-_MAX_GONE_FOLDERS:]


def _save_cursor(store: Store, cursor, was_full: bool, *, view, undone: list[str],
                 left: list[tuple], away: list[str], ask: set[str] | frozenset = frozenset(),
                 back: list[str] | tuple = (), recheck: bool = False) -> None:
    """커서와 '보고도 못 지운 원격 삭제'·'보고도 반영하지 못한 원격 항목'을 **한 트랜잭션으로**
    남긴다. 커서만 남으면 그 사이의 변경을 영영 잊고, 목록만 남으면 다음 실행이 같은 변경을
    다시 볼 뿐이라 해가 없다."""
    with store.transaction():
        store.set_meta(META_UNDONE_LOCAL_TRASH, json.dumps(undone) if undone else "")
        store.set_meta(META_LEFT_BEHIND, json.dumps(left, ensure_ascii=False) if left else "")
        still = set(undone)
        where = {f: w for f, w in view.maybe_in.items() if f in still}
        store.set_meta(META_MAYBE_IN, json.dumps(where) if where else "")
        lost = _gone_folders(store, view, still) if undone else []
        store.set_meta(META_GONE_FOLDERS, json.dumps(lost) if lost else "")
        store.set_meta(META_REFUSALS, json.dumps(view.refusals) if view.refusals else "")
        store.set_meta(META_UNASKED, json.dumps(view.unasked_runs) if view.unasked_runs else "")
        store.set_meta(META_MOVED_OUT, json.dumps(away) if away else "")
        store.set_meta(META_OUTSIDE_TOLD, json.dumps(view.outside_told) if view.outside_told else "")
        store.set_meta(META_CAME_BACK, json.dumps(back) if back else "")
        store.set_meta(META_ASK_FIRST, json.dumps(ask) if (ask := sorted(ask & set(undone))) else "")
        if recheck or was_full:
            store.set_meta(META_RECHECK_FULL, "1" if recheck else "")
        store.set_cursor(cursor)
        if was_full:
            store.set_meta(META_LAST_FULL_SCAN, now_iso())


def _mark_unsyncable_rows(store: Store, drive_id: str, rows: list[tuple[str, str]]) -> None:
    for rel, reason in rows:
        rec = store.get_by_path(drive_id, rel) or FileRecord(drive_id=drive_id, rel_path=rel)
        rec.sync_status = "unsyncable"
        rec.error_msg = reason[:500]
        store.upsert_file(rec)


def _sync_summary(report, pl) -> None:
    _section("결과")
    rows = [(ACTION_LABEL.get(k, k), f"{v}건") for k, v in sorted(report.done.items())]
    _kv(rows or [("수행", "0건")])
    _out("")
    _kv([
        ("올림", _human_size(report.bytes_up)),
        ("받음", _human_size(report.bytes_down)),
        ("충돌 사본", f"{len(report.conflicts)}건"),
        ("보호로 건너뜀", f"{len(report.protected)}건"),
        ("실패", f"{len(report.failures)}건"),
    ])
    for rel, copy in report.conflicts[:20]:
        _err(f"  충돌: {rel} — 로컬 사본 보존: {copy}")
    if report.conflicts:
        _err("        'dsync resolve' 로 어느 쪽을 살릴지 정할 수 있습니다.")
    for old, new in report.renamed_by_server[:10]:
        _err(f"  알림: 서버 저장명이 다릅니다 — 로컬 '{old}' → 서버 '{new}' (R14)")
    _list_reasons("보호", report.protected)
    if report.failures:
        _out("")
        _table(["경로", "사유"], [[r, s[:120]] for r, s in report.failures[:_MAX_PLAN_ROWS]])
        if len(report.failures) > _MAX_PLAN_ROWS:
            _out(f"  ... 외 {len(report.failures) - _MAX_PLAN_ROWS}건")


# ---------------------------------------------------------------------------
# resolve — 충돌 해결 (M2)
# ---------------------------------------------------------------------------


@app.command()
def resolve(
    profile: str = typer.Option("default", "--profile", "-p", help="프로파일 이름"),
    list_only: bool = typer.Option(False, "--list", help="목록만 출력"),
    conflict_id: int = typer.Option(0, "--id", help="해결할 충돌 id(0이면 전체 대화식)"),
    keep: str = typer.Option("", "--keep", help="local | remote | both"),
    dry_run: bool = typer.Option(False, "--dry-run", help="무엇을 할지만 출력"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="상세 로그"),
) -> None:
    """미해결 충돌을 확인하고 어느 쪽을 살릴지 정합니다.

    충돌이 생기면 로컬 원본은 '이름 (충돌 날짜 시각).확장자'로 보존되고 원격본이 원래
    경로에 놓입니다. **어느 선택지도 파일을 영구 삭제하지 않습니다**(로컬은 휴지통).
    """
    log = setup_logging(profile, verbose=verbose)
    with _error_boundary(log):
        p = _load_profile(profile)
        _section(f"resolve (profile={p.name}{', dry-run' if dry_run else ''})")

        with _instance_lock(p.name), Store(db_path(p.name)) as store:
            rows = list(store.iter_unresolved())
            if not rows:
                _out("  미해결 충돌이 없습니다.")
                raise typer.Exit(EXIT_OK)

            _table(
                ["id", "경로", "종류", "보존된 로컬 사본", "시각"],
                [[r["id"], r["rel_path"], r["kind"], r["local_copy_path"] or "-", r["ts"]]
                 for r in rows],
            )
            if list_only:
                _out("")
                _out("  해결: dsync resolve --id <id> --keep local|remote|both")
                raise typer.Exit(EXIT_OK)

            targets = [r for r in rows if not conflict_id or int(r["id"]) == conflict_id]
            if conflict_id and not targets:
                _fail(f"충돌 id {conflict_id} 를 찾을 수 없습니다.", EXIT_FAIL)

            choice = _normalize_keep(keep)
            if (keep or "").strip() and not choice:
                _fail("--keep 은 local, remote, both 중 하나여야 합니다.", EXIT_CONFIG)
            if not choice and not sys.stdin.isatty():
                _fail("대화형 입력이 불가능한 환경입니다. --keep 을 지정하거나 --list 를 쓰세요.",
                      EXIT_CONFIG)

            # local/remote 선택은 원격 사본까지 정리해야 수렴한다 — 그때만 연결한다.
            need_remote = choice in ("local", "remote") or not choice
            drive_cm = _drive_api(p, log) if (need_remote and p.drive_id) else None
            drive = None
            if drive_cm is not None:
                try:
                    drive = drive_cm.__enter__()
                except Exception as exc:  # noqa: BLE001 — 연결 실패해도 로컬 처리는 진행
                    _err(f"  경고: 원격에 연결하지 못해 원격 사본은 그대로 둡니다 — {exc}")
                    drive_cm = None

            done = 0
            quit_early = False
            asked_rest = False
            total = len(targets)
            for idx, row in enumerate(targets):
                pick = choice
                if not pick:
                    _out("")
                    _out(f"  충돌 #{row['id']}: {row['rel_path']}  "
                         f"({idx + 1}/{total})")
                    _out(f"    원래 경로  : 원격본 (지금 이 자리에 있음)")
                    _out(f"    로컬 사본  : {row['local_copy_path'] or '-'}")
                    _out("      1) both   - 둘 다 유지 (기본)")
                    _out("      2) local  - 내 사본을 원래 자리로")
                    _out("      3) remote - 사본 버림")
                    _out("      0) 그만   - 여기서 멈춤(남은 건 그대로)")
                    # 오입력은 건너뛰지 않고 다시 묻는다(유한 — _prompt_keep 참조).
                    pick = _prompt_keep(allow_quit=True)
                    if pick == "quit":
                        quit_early = True
                        break
                    if not pick:
                        _err("    건너뜁니다(선택을 받지 못했습니다).")
                        continue
                if _resolve_one(store, p, row, pick, dry_run, log, drive=drive):
                    done += 1
                # 1건을 실제로 처리해 결과를 보여 준 **뒤에** 한 번만 묻는다.
                # 화면이 "CLI 인자를 치세요"로 끝나면 그 기능은 없는 것이다
                # (AGENTS.md) — 3,869건을 한 건씩 누르다 중단한 실사용이 근거다.
                if not choice and not asked_rest and total - (idx + 1) > 0:
                    asked_rest = True
                    if _ask_apply_rest(pick, total - (idx + 1)):
                        choice = pick

            if drive_cm is not None:
                drive_cm.__exit__(None, None, None)

            _out("")
            _out(f"{'(dry-run) ' if dry_run else ''}처리한 충돌: {done}건")
            if quit_early:
                left = len(targets) - done
                _out(f"  중단했습니다 — 남은 {left}건은 그대로 있습니다. "
                     f"다시 실행하면 이어서 처리합니다.")


def _drop_remote_copy(store: Store, p: Profile, copy_rel: str, drive, dry_run: bool) -> None:
    """충돌 사본의 **원격본**까지 휴지통으로 보낸다(휴지통이므로 복구 가능).

    사본은 기본 설정에서 원격에도 올라간다(`upload_conflict_copy`). 로컬만 정리하고
    원격을 남기면 **다음 sync가 그 사본을 다시 받아와** 사용자가 방금 해결한 상태로
    되돌아간다(실계정에서 확인). 'local'/'remote' 선택은 "이 사본은 더 필요 없다"는
    뜻이므로 양쪽에서 정리해야 해결이 수렴한다. 'both'는 아무것도 지우지 않는다.
    """
    if not copy_rel:
        return
    rec = store.get_by_path(p.drive_id, copy_rel)
    if rec is None:
        return
    if rec.file_id and drive is not None:
        _out(f"    → 원격 사본도 휴지통으로 보냅니다: {copy_rel}")
        if not dry_run:
            try:
                drive.move_to_trash(p.drive_id, rec.file_id)
            except DoorayApiError as exc:
                if exc.result_code != NO_ACCESS_AUTHORITY:
                    _err(f"    경고: 원격 사본 정리 실패(로컬은 처리됨) — {exc}")
    elif rec.file_id:
        _err(f"    알림: 원격 사본이 남아 있습니다 — 다음 sync가 다시 받아옵니다: {copy_rel}")
    if not dry_run:
        store.delete_by_key(p.drive_id, path_key(copy_rel))


def _resolve_one(store: Store, p: Profile, row: dict, pick: str, dry_run: bool, log,
                 drive=None) -> bool:
    """충돌 1건 처리. 어떤 선택지에서도 파일을 영구 삭제하지 않는다(휴지통만)."""
    rel = str(row["rel_path"])
    copy_path = row["local_copy_path"]
    cid = int(row["id"])

    if pick == "both":
        _out(f"    → 둘 다 유지하고 해결 처리합니다: {rel}")
        if not dry_run:
            store.resolve_conflict(cid)
        return True

    if not copy_path or not os.path.exists(ext_path(copy_path)):
        _err(f"    사본을 찾을 수 없어 '둘 다 유지'로 처리합니다: {copy_path or '-'}")
        if not dry_run:
            store.resolve_conflict(cid)
        return True

    copy_rel = _rel_of(p, copy_path)

    if pick == "remote":
        _out(f"    → 로컬 사본을 휴지통으로 보냅니다: {copy_path}")
        _drop_remote_copy(store, p, copy_rel, drive, dry_run)
        if not dry_run:
            send_to_trash(copy_path)
            store.resolve_conflict(cid)
        return True

    # local: 사본을 원래 자리로 되돌리고, 원래 자리에 있던 원격본은 휴지통으로 보낸다.
    dest = real_path(p.root_path, rel)
    _out(f"    → 사본을 원래 경로로 되돌립니다: {copy_path} → {dest}")
    # 사본을 원래 경로로 되돌리므로 그 내용은 원래 경로에서 이어진다 — 사본 자체는
    # 더 이상 필요 없다. 원격에 남겨 두면 다음 sync가 다시 받아와 해결이 되돌아간다.
    _drop_remote_copy(store, p, copy_rel, drive, dry_run)
    if dry_run:
        return True
    if os.path.exists(ext_path(dest)):
        send_to_trash(dest)          # 원격본도 지우지 않고 휴지통으로
    os.replace(ext_path(copy_path), ext_path(dest))
    rec = store.get_by_path(p.drive_id, rel) or FileRecord(drive_id=p.drive_id, rel_path=rel)
    # 기준선(local_md5)은 '마지막으로 원격과 일치했던 내용'의 해시다 — 지금 원래 자리에
    # 있던 **원격본**의 해시이며, download()가 넣어 둔 값이다. 이것을 복원한 사본의
    # 해시로 덮어쓰면 다음 diff가 '로컬 = base'로 보아 **아무 일도 하지 않는다.**
    # (기준선을 NULL로 지우면 영구 PROTECT, 새 내용으로 덮으면 영구 무동작 — 둘 다 틀렸다.)
    # 기준선은 그대로 두고 (mtime, size)만 비워 다음 diff가 반드시 해시를 다시 계산하게 한다.
    baseline = rec.local_md5 or rec.remote_md5 or None
    rec.local_mtime_ns = None
    rec.local_size = None
    rec.local_md5 = baseline
    rec.sync_status = "pending_upload"
    rec.error_msg = "충돌 해결(로컬 우선) — 다음 sync에서 업로드"
    if not baseline:
        # 기준선을 모르면 어느 쪽이 최신인지 판단할 수 없다. 조용히 넘어가지 말고
        # 다음 sync가 '보호'로 드러내게 둔다(무성 실패보다 눈에 보이는 편이 낫다).
        rec.sync_status = "error"
        rec.error_msg = "충돌 해결(로컬 우선) — 기준선 없음, 다음 sync가 보류합니다"
        _err("    경고: 기준선이 없어 다음 sync가 이 파일을 보류합니다"
             " — 'dsync reconcile'로 대조하세요.")
    store.upsert_file(rec)
    store.resolve_conflict(cid)          # 사본 레코드는 _drop_remote_copy가 이미 정리했다
    return True


def _rel_of(p: Profile, abs_path: str) -> str:
    """동기화 루트 기준 상대경로. 루트 밖이면 빈 문자열."""
    try:
        return rel_posix(p.root_path, Path(abs_path))
    except ValueError:
        return ""


def _print_pull_plan(plan: _PullPlan) -> None:
    _section("계획")
    if not plan.items:
        _out("  변경 없음")
    else:
        rows = [
            [_PULL_LABEL.get(i.op, i.op), i.rel,
             "-" if i.op == "MKDIR" else _human_size(i.size), i.note]
            for i in plan.items[:_MAX_PLAN_ROWS]
        ]
        _table(["동작", "경로", "크기", "비고"], rows)
        if len(plan.items) > _MAX_PLAN_ROWS:
            _out(f"  ... 외 {len(plan.items) - _MAX_PLAN_ROWS}건")
    _out("")
    _kv([
        ("이미 최신", f"{plan.up_to_date}건"),
        ("보호(로컬 우선)", f"{len(plan.protected)}건 — 덮어쓰지 않습니다"),
        ("unsyncable", f"{len(plan.unsyncable)}건 — Windows에 저장할 수 없는 이름"),
        ("원격에서 사라짐", f"{plan.remote_missing}건 — M1은 로컬을 삭제하지 않습니다(보고만)"),
    ])
    _list_reasons("보호", plan.protected)
    _list_reasons("unsyncable", plan.unsyncable)


def _list_reasons(label: str, rows: list[tuple[str, str]], limit: int = 20) -> None:
    for rel, why in rows[:limit]:
        _err(f"  {label}: {rel} — {why}")
    if len(rows) > limit:
        _err(f"  {label}: ... 외 {len(rows) - limit}건 (자세한 내역은 로그 파일 참조)")


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------


def _check(ok: bool | None, title: str, detail: object = "") -> bool:
    marker = {True: "[정상]", False: "[실패]", None: "[경고]"}[ok]
    _out(f"  {marker} {title}" + (f" — {detail}" if detail != "" else ""))
    return ok is not False


def _doctor_long_path(root: Path) -> tuple[bool | None, str]:
    r"""\\?\ 접두로 260자 초과 경로를 실제로 만들고 읽고 지운다(C3)."""
    stem = Path(root) / ".dooraysync_tmp" / f"doctor_{uuid.uuid4().hex[:8]}"
    deep = stem
    for _ in range(8):
        deep = deep / ("d" * 40)
    target = deep / "긴경로테스트.txt"
    created: list[Path] = []
    try:
        os.makedirs(ext_path(deep), exist_ok=True)
        node = deep
        while node != stem.parent:
            created.append(node)
            node = node.parent
        with open(ext_path(target), "w", encoding="utf-8") as f:
            f.write("ok")
        with open(ext_path(target), "r", encoding="utf-8") as f:
            if f.read() != "ok":
                return False, "쓰기/읽기 내용 불일치"
        return True, f"{len(str(target))}자 경로 생성·읽기 성공"
    except OSError as exc:
        return False, f"{type(exc).__name__}: {exc}"
    finally:
        try:
            os.remove(ext_path(target))
        except OSError:
            pass
        for node in created:      # 깊은 쪽부터 비어 있을 때만 정리
            try:
                os.rmdir(ext_path(node))
            except OSError:
                pass


def _doctor_db(path: Path) -> tuple[bool | None, str]:
    """PRAGMA integrity_check. Store를 열면 스키마를 만들어 버리므로 별도 연결로 읽는다."""
    if not os.path.exists(ext_path(path)):
        return None, f"DB 없음 ({path}) — 'dsync init' 필요"
    conn = None
    try:
        conn = sqlite3.connect(ext_path(path))
        rows = conn.execute("PRAGMA integrity_check").fetchall()
        result = ", ".join(str(r[0]) for r in rows) if rows else "(응답 없음)"
        if result.lower() != "ok":
            return False, result[:200]
        n = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        return True, f"integrity_check=ok, files {n}건"
    except sqlite3.Error as exc:
        return False, f"{type(exc).__name__}: {exc}"
    finally:
        if conn is not None:
            conn.close()


@app.command()
def doctor(
    profile: str = typer.Option("default", "--profile", "-p", help="프로파일 이름"),
    dry_run: bool = typer.Option(False, "--dry-run", help="(doctor는 진단 전용 — 동작 동일)"),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="상세 로그"),
) -> None:
    """토큰/연결/rate-limit 헤더/긴 경로/DB 무결성/설정 유효성 점검."""
    log = setup_logging(profile, verbose=verbose)
    with _error_boundary(log):
        _section(f"doctor (profile={profile})")
        ok = True
        config_problem = False

        # 1) 토큰
        _out("")
        _out("1. 토큰")
        token = ""
        try:
            token = get_token()
            source = "환경변수 DOORAY_API_TOKEN" if os.environ.get("DOORAY_API_TOKEN", "").strip() else "keyring"
            ok &= _check(True, f"토큰 확인 ({source})", mask(token))
        except TokenNotFound as exc:
            config_problem = True
            ok &= _check(False, "토큰 없음")
            for line in str(exc).splitlines()[1:]:
                _out(f"      {line}")

        # 2) 설정
        _out("")
        _out("2. 설정")
        p: Profile | None = None
        if not config_exists(profile):
            config_problem = True
            ok &= _check(False, "설정 없음", f"{config_path()} — 'dsync init' 필요")
        else:
            try:
                p = load_config(profile)
            except (FileNotFoundError, ValueError) as exc:
                config_problem = True
                ok &= _check(False, "설정 읽기 실패", exc)
        if p is not None:
            _check(True, "설정 파일", config_path())
            # 값이 비었으면 '실패'가 아니라 '설정 문제'다 — 종료코드 2로 보내야
            # 사용자가 init을 다시 돌려야 한다는 걸 스크립트로도 구분할 수 있다.
            ok &= _check(bool(p.drive_id), "drive_id", p.drive_id or "(미설정)")
            root_ok = bool(p.local_root) and os.path.isdir(ext_path(p.root_path))
            ok &= _check(root_ok, "local_root", p.local_root or "(미설정)")
            config_problem = config_problem or not p.drive_id or not root_ok
            _check(p.base_url.startswith("https://") or None, "base_url", p.base_url)

        # 3) API 연결 + rate-limit
        _out("")
        _out("3. API 연결")
        if not token or p is None:
            _check(None, "연결 점검 생략", "토큰 또는 설정이 없습니다")
        else:
            try:
                with DoorayClient(p.base_url, token, logger=log) as client:
                    drive = DriveAPI(client)
                    drives = _collect_drives(drive)
                    ok &= _check(True, "드라이브 목록 조회", f"{len(drives)}개")
                    if p.drive_id:
                        try:
                            info = drive.get_drive(p.drive_id)
                            ok &= _check(True, "대상 드라이브 접근",
                                         info.get("name") or p.drive_id)
                        except DoorayApiError as exc:
                            ok &= _check(False, "대상 드라이브 접근", exc)
                    rl = client.last_rate_limit
                    _check(
                        True, "rate-limit 헤더",
                        f"remaining={rl.get('remaining')} burst={rl.get('burst')} "
                        f"replenish={rl.get('replenish')}/s requested={rl.get('requested')}",
                    )
            except DoorayApiError as exc:
                ok &= _check(False, "API 호출 실패", exc)
            except Exception as exc:  # 네트워크·TLS
                ok &= _check(False, "연결 실패", f"{type(exc).__name__}: {exc}")

        # 4) 긴 경로 (\\?\)
        _out("")
        _out("4. 긴 경로 지원 (\\\\?\\)")
        target_root = p.root_path if (p is not None and p.local_root
                                      and os.path.isdir(ext_path(p.root_path))) else state_dir(profile)
        os.makedirs(ext_path(target_root), exist_ok=True)
        lp_ok, lp_msg = _doctor_long_path(Path(target_root))
        ok &= _check(lp_ok, f"260자 초과 경로 ({target_root})", lp_msg)

        # 5) DB 무결성
        _out("")
        _out("5. 상태 DB")
        db_ok, db_msg = _doctor_db(db_path(profile))
        ok &= _check(db_ok, str(db_path(profile)), db_msg)

        # 6) 휴지통 — 삭제 전파(M2)의 전제. 없으면 삭제는 '보고'로만 처리된다.
        #    '실패'가 아니라 '경고'다: push/pull은 삭제를 하지 않으므로 이것 없이도 동작한다.
        _out("")
        _out("6. 휴지통(send2trash)")
        trash_why = trash_unavailable_reason()
        _check(
            True if trash_why is None else None,
            "로컬 삭제 → 휴지통",
            "사용 가능" if trash_why is None
            else f"{trash_why} — 'pip install send2trash' 전까지 삭제 전파는 보고만 합니다",
        )

        _out("")
        if config_problem:
            _fail("설정 또는 토큰 문제가 있습니다. 위 안내를 따라 조치하세요.", EXIT_CONFIG)
        if not ok:
            _fail("일부 점검이 실패했습니다.", EXIT_FAIL)
        _out("모든 점검 통과.")


# ---------------------------------------------------------------------------
# 앱 콜백
# ---------------------------------------------------------------------------


def _version_callback(value: bool) -> None:
    if value:
        _out(f"dsync {__version__}")
        raise typer.Exit(EXIT_OK)


@app.callback()
def _main(
    version: bool = typer.Option(
        False, "--version", callback=_version_callback, is_eager=True,
        help="버전 출력 후 종료",
    ),
) -> None:
    """Dooray Drive 로컬 동기화 CLI."""


if __name__ == "__main__":
    app()
