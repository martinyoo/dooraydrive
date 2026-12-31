"""SQLite 상태 저장소 — files / journal / conflicts / meta (모듈규약 §9).

`files`는 3-way diff의 base(마지막 동기화 시점 상태)이고, `journal`은 크래시 복구 근거다.
executor는 "저널 committed 기록"과 "files 갱신"을 **하나의 트랜잭션**으로 묶어야 하므로
(구현계획서 §3.1 core/journal.py), 모든 쓰기 메서드는 `transaction()`을 경유하며
중첩 호출은 SAVEPOINT로 바깥 트랜잭션에 합류한다.
"""
from __future__ import annotations

import datetime as _dt
import json
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Sequence

from ..api.models import Cursor
from ..util.paths import ext_path, path_key, to_nfc

SYNC_STATUSES = ('synced', 'pending_upload', 'pending_download', 'conflict',
                 'unsyncable', 'error', 'ignored')
JOURNAL_PHASES = ('planned', 'started', 'transferred', 'verified', 'committed', 'failed')

# 저널 항목이 "완료"로 간주되는 phase. 이외의 마지막 phase는 복구 대상이다.
TERMINAL_PHASES = ('committed', 'failed')

# meta 테이블 키 (구현계획서 §3.2)
META_CURSOR_REVISION = "revision_cursor"
META_CURSOR_FILE_ID = "cursor_file_id"
META_LAST_FULL_SCAN = "last_full_scan_at"
META_HASH_ALGO = "hash_algo"
META_REMOTE_ROOT_ID = "remote_root_id"   # 동기화 루트 폴더의 앵커(원격 개명·이동 추종용)
# 원격에서 지워진 것을 봤지만 로컬을 아직 지우지 못한 항목의 file_id 목록(JSON).
# changes 의 deleted 는 한 번만 온다 — 커서가 지나가면 다시 볼 길이 없어 따로 적어 둔다.
META_UNDONE_LOCAL_TRASH = "undone_local_trash"
# 원격에서 봤지만 이 PC 에 아직 반영하지 못한 항목의 [file_id, 경로] 목록(JSON). 위와 같은
# 이유다 — changes 는 같은 변경을 두 번 말하지 않는다.
META_LEFT_BEHIND = "left_behind_remote"
# 원격에서 동기화 범위 **밖으로** 옮겨진 것을 본 항목의 file_id 목록(JSON). 지운 것이 아니라 로컬은
# 그대로 두는데, 이것도 한 번만 온다 — 잊으면 전체 순회가 '목록에 없으니 지워졌다'로 읽는다.
META_MOVED_OUT = "moved_out_remote"
# 그 가운데 지워졌다고 들었는데 정말인지 확인하지 못한 것 — {file_id: [종류, 물어본 실행 수]}(JSON). 다시 묻지 않으면
# 정말 지워진 것의 사본이 이 PC 에 영영 남아 그 이름을 막는다.
META_OUTSIDE_TOLD = "outside_told"
# '1' 이면 다음 sync 를 전체 순회로 한 번 돌린다 — 이름이 바뀐 항목이 옮겨 올 자리를 막고 있는
# 것이 원격에서 지워졌는지 델타로는 알 수 없을 때(삭제를 잊던 0.3.7 이전의 기록) 적는다.
META_RECHECK_FULL = "recheck_full"
# 사람에게 **반드시 묻고** 지울 항목의 file_id 목록(JSON) — 시키지 않은 전체 순회가 '목록에 없다'는
# 것만으로 찾아낸 삭제다. 실행 보고에만 적으면 창이 닫히거나 폴더 이동에 함께 미뤄진 순간 잊어,
# 다음 실행이 평범한 삭제로 읽고 묻지 않고 지운다(2026-12-30 검토에서 재현).
META_ASK_FIRST = "ask_first"
# 동기화 범위 밖에 있던(또는 있었을 수 있는) 것이 돌아왔는데 아직 이 PC 와 맞춰 보지 못한 항목의
# file_id 목록(JSON). 밖에 있는 동안 사람이 이 PC 의 사본을 치웠으면 다시 받아야 하는데, 폴더가 돌아온
# 것만 보고 '밖에 있다'는 표시를 거두면 안의 것은 '이 PC 에서 지웠다'로 읽혀 원격 휴지통에 갔다.
META_CAME_BACK = "came_back"
# 지워진 줄 아는 항목이 되살아나 있을지 모르는 폴더 — {file_id: {폴더 file_id: 기다린 횟수}}(JSON). 되살린 폴더의
# 소식은 폴더 하나로 한 번만 온다. 그때 목록을 못 읽었으면, 읽을 때까지 그 삭제를 믿지 않는다.
META_MAYBE_IN = "maybe_in"
# 지워진 폴더 가운데 기록이 이미 없는 것의 file_id 목록(JSON) — 그 자리에 새 폴더가 와서 기록이 바뀌었다.
# 안에 있던 것의 삭제가 남아 있는 동안만 적는다. 잊으면 그 폴더를 다른 이름으로 되살렸을 때 '모르는 폴더'라,
# 살아 있는 파일을 묻지 않고 이 PC 의 휴지통에 보낸다.
META_GONE_FOLDERS = "gone_folders"
# 이 PC 에서 사라졌는데 두레이가 몇 번째 답하지 않는가 — {file_id: 횟수}(JSON). 함께 사라진 것을 셀 때만 쓴다.
# 영영 답이 없는 옛 항목 하나가 평범한 삭제를 언제까지나 질문으로 만들지 않게 한다.
META_UNASKED = "unasked_runs"
# 서버가 보여 주지 않겠다고 한 항목이 지금까지 몇 번 거절됐는가 — {file_id: 횟수}(JSON).
META_REFUSALS = "refusals"

# journal.detail 안에 심는 예약 키 — phase 행이 어느 begin 항목에 속하는지 역참조용.
# 스키마에 링크 컬럼을 추가할 수 없어(규약 §9 DDL 고정) detail JSON에 보관한다.
_ENTRY_KEY = "_entry"

_SCHEMA_FILE = "schema.sql"
_ITER_CHUNK = 1000

# DB 스키마 버전(PRAGMA user_version). 컬럼·테이블을 바꾸는 릴리스마다 올리고
# _MIGRATIONS에 그 버전으로 가는 마이그레이션을 등록한다.
# 도입 전(user_version=0) DB는 스키마가 지금과 동일하므로 1로 승격만 한다 —
# schema.sql이 CREATE IF NOT EXISTS 멱등이라 별도 변환이 없다.
# 이것이 없으면 컬럼을 추가하는 릴리스가 기존 PC에서 "no such column"으로
# 조용히 깨진다(배포 전략 항목 D). 무인 상시 실행(M3)은 그 사고를 상시화한다.
SCHEMA_VERSION = 1
_MIGRATIONS: dict[int, tuple[str, ...]] = {
    # 예: 2: ("ALTER TABLE files ADD COLUMN ...",),
}


class SchemaVersionError(RuntimeError):
    """DB가 코드보다 새 스키마다 — 구버전 코드로 열면 오해석하므로 fail-stop."""

_FILE_COLUMNS = (
    "drive_id", "file_id", "parent_id", "rel_path", "rel_path_key", "server_name",
    "is_dir", "local_mtime_ns", "local_size", "local_md5", "remote_revision",
    "remote_version", "remote_md5", "remote_size", "sync_status", "last_synced_at",
    "error_msg",
)
_SELECT_FILE = "SELECT id, " + ", ".join(_FILE_COLUMNS) + " FROM files"


def now_iso() -> str:
    return _dt.datetime.now().isoformat(timespec="seconds")


def _dumps(detail: dict | None) -> str | None:
    """detail은 항상 JSON 또는 NULL — iter_incomplete의 json_extract가 이를 전제한다."""
    if detail is None:
        return None
    return json.dumps(detail, ensure_ascii=False, default=str)


def _loads(raw: Any) -> dict:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return {"raw": raw}
    return parsed if isinstance(parsed, dict) else {"value": parsed}


def _like_prefix(key: str) -> str:
    r"""LIKE 접두 패턴용 이스케이프. 경로에 '%'나 '_'가 들어가면 와일드카드로 해석돼
    엉뚱한 서브트리를 함께 옮기게 된다(쿼리에 ESCAPE '\' 를 함께 지정할 것)."""
    return key.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _read_schema() -> str:
    try:
        from importlib import resources

        return resources.files(__package__).joinpath(_SCHEMA_FILE).read_text(encoding="utf-8")
    except Exception:
        # zip 등 비파일 배포가 아닌 일반 설치/개발 트리 폴백
        return (Path(__file__).resolve().parent / _SCHEMA_FILE).read_text(encoding="utf-8")


@dataclass
class FileRecord:
    drive_id: str
    rel_path: str
    rel_path_key: str = ""
    id: int | None = None
    file_id: str | None = None
    parent_id: str | None = None
    server_name: str | None = None
    is_dir: bool = False
    local_mtime_ns: int | None = None
    local_size: int | None = None
    local_md5: str | None = None
    remote_revision: int | None = None
    remote_version: int | None = None
    remote_md5: str | None = None
    remote_size: int | None = None
    sync_status: str = "synced"
    last_synced_at: str | None = None
    error_msg: str | None = None

    def __post_init__(self) -> None:
        # rel_path와 key의 정규화 형태가 어긋나면 UNIQUE 키가 중복 행을 만든다.
        # 둘 다 여기서 한 번에 확정한다.
        self.rel_path = to_nfc(self.rel_path)
        if not self.rel_path_key:
            self.rel_path_key = path_key(self.rel_path)


def _row_to_record(row: sqlite3.Row) -> FileRecord:
    return FileRecord(
        id=row["id"],
        drive_id=row["drive_id"],
        file_id=row["file_id"],
        parent_id=row["parent_id"],
        rel_path=row["rel_path"],
        rel_path_key=row["rel_path_key"],
        server_name=row["server_name"],
        is_dir=bool(row["is_dir"]),
        local_mtime_ns=row["local_mtime_ns"],
        local_size=row["local_size"],
        local_md5=row["local_md5"],
        remote_revision=row["remote_revision"],
        remote_version=row["remote_version"],
        remote_md5=row["remote_md5"],
        remote_size=row["remote_size"],
        sync_status=row["sync_status"],
        last_synced_at=row["last_synced_at"],
        error_msg=row["error_msg"],
    )


class Store:
    """상태 DB 핸들. 하나의 sqlite3 연결을 락으로 직렬화해 공유한다.

    watch(폴링 스레드) 대비로 `check_same_thread=False`를 쓰되, 연결을 스레드 간
    무보호 공유하면 커서가 섞이므로 모든 접근을 RLock으로 감싼다.
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self._depth = 0  # transaction() 중첩 깊이
        parent = self.db_path.parent
        if str(parent):
            # 규약 §0.2: 로컬 FS 접근은 ext_path 경유
            Path(ext_path(parent)).mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            ext_path(self.db_path),
            check_same_thread=False,
            isolation_level=None,  # 트랜잭션 경계를 이 클래스가 직접 통제
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.execute("PRAGMA foreign_keys = ON")
        # WAL이라도 쓰기끼리는 배타적 — CLI와 데몬이 겹칠 때 즉시 SQLITE_BUSY로 죽지 않게.
        self._conn.execute("PRAGMA busy_timeout = 5000")
        self.init_schema()

    # ---------- 수명주기 ----------
    def init_schema(self) -> None:
        """스키마 생성/승격(멱등). schema.sql은 패키지 데이터로 읽는다.

        user_version 규약:
          0                = 버전 도입 전 DB 또는 신규 — 멱등 생성 후 현재 버전 스탬프
          < SCHEMA_VERSION = 구버전 — _MIGRATIONS를 순서대로 적용해 승격
          = SCHEMA_VERSION = 현재 — 멱등 생성만(비용 무시 가능)
          > SCHEMA_VERSION = **코드보다 새 DB** — 즉시 중단. 구버전 코드가 새
                             스키마를 오해석해 기준선을 망가뜨리는 쪽이 훨씬 나쁘다
                             (갱신 실패로 프로그램만 롤백된 PC에서 실제로 가능한 상태).
        """
        with self._lock:
            found = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
            if found > SCHEMA_VERSION:
                raise SchemaVersionError(
                    f"상태 DB의 스키마(v{found})가 이 프로그램(v{SCHEMA_VERSION})보다 "
                    f"새 버전입니다: {self.db_path}\n"
                    f"  프로그램을 최신으로 갱신한 뒤 다시 실행하세요(설치.bat 재실행)."
                )
            self._conn.executescript(_read_schema())
            if found < SCHEMA_VERSION:
                with self.transaction():
                    for target in range(found + 1, SCHEMA_VERSION + 1):
                        for stmt in _MIGRATIONS.get(target, ()):
                            self._conn.execute(stmt)
                    # PRAGMA는 파라미터 바인딩이 안 된다 — 정수 상수라 안전.
                    self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION:d}")

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None  # type: ignore[assignment]

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ---------- 트랜잭션 ----------
    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """예외 시 롤백. 중첩되면 SAVEPOINT로 바깥 트랜잭션에 합류한다 —
        journal 'committed'와 files 갱신을 한 커밋으로 묶기 위한 전제(M2)."""
        with self._lock:
            if self._depth == 0:
                # 나중에 쓰기로 승격하다 SQLITE_BUSY로 데드락 나는 것을 피해 처음부터 IMMEDIATE
                self._conn.execute("BEGIN IMMEDIATE")
                self._depth = 1
                try:
                    yield self._conn
                except BaseException:
                    self._depth = 0
                    self._conn.rollback()
                    raise
                self._depth = 0
                self._conn.commit()
            else:
                self._depth += 1
                sp = f"dsync_sp{self._depth}"
                self._conn.execute(f"SAVEPOINT {sp}")
                try:
                    yield self._conn
                except BaseException:
                    self._depth -= 1
                    try:
                        self._conn.execute(f"ROLLBACK TO {sp}")
                        self._conn.execute(f"RELEASE {sp}")
                    except sqlite3.OperationalError:
                        # 오류로 트랜잭션 전체가 이미 자동 롤백된 경우 — 원래 예외를 우선한다.
                        pass
                    raise
                self._depth -= 1
                self._conn.execute(f"RELEASE {sp}")

    # ---------- meta ----------
    def get_meta(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return default if row is None else row["value"]

    def set_meta(self, key: str, value: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def get_cursor(self) -> Cursor:
        raw_rev = self.get_meta(META_CURSOR_REVISION)
        try:
            revision = int(raw_rev) if raw_rev else 0
        except ValueError:
            revision = 0
        file_id = self.get_meta(META_CURSOR_FILE_ID) or None
        return Cursor(revision=revision, file_id=file_id)

    def set_cursor(self, cursor: Cursor) -> None:
        # 두 키가 따로 커밋되면 (revision, fileId) 복합 커서가 찢어진다(B2) — 한 트랜잭션으로.
        with self.transaction():
            self.set_meta(META_CURSOR_REVISION, str(cursor.revision))
            self.set_meta(META_CURSOR_FILE_ID, cursor.file_id or "")

    # ---------- files ----------
    def upsert_file(self, rec: FileRecord) -> None:
        """(drive_id, rel_path_key) UNIQUE 기준 삽입/갱신. rec은 전체 상태를 뜻하므로
        None 필드도 그대로 반영한다(부분 갱신 아님)."""
        if rec.sync_status not in SYNC_STATUSES:
            raise ValueError(f"알 수 없는 sync_status: {rec.sync_status!r}")
        if not rec.rel_path_key:
            rec.rel_path_key = path_key(rec.rel_path)

        values = (
            rec.drive_id, rec.file_id, rec.parent_id, rec.rel_path, rec.rel_path_key,
            rec.server_name, int(bool(rec.is_dir)), rec.local_mtime_ns, rec.local_size,
            rec.local_md5, rec.remote_revision, rec.remote_version, rec.remote_md5,
            rec.remote_size, rec.sync_status, rec.last_synced_at, rec.error_msg,
        )
        updatable = [c for c in _FILE_COLUMNS if c not in ("drive_id", "rel_path_key")]
        sql = (
            "INSERT INTO files (" + ", ".join(_FILE_COLUMNS) + ") "
            "VALUES (" + ", ".join("?" * len(_FILE_COLUMNS)) + ") "
            "ON CONFLICT(drive_id, rel_path_key) DO UPDATE SET "
            + ", ".join(f"{c} = excluded.{c}" for c in updatable)
        )
        with self.transaction() as conn:
            conn.execute(sql, values)
            row = conn.execute(
                "SELECT id FROM files WHERE drive_id = ? AND rel_path_key = ?",
                (rec.drive_id, rec.rel_path_key),
            ).fetchone()
        if row is not None:
            rec.id = row["id"]

    def get_by_path(self, drive_id: str, rel_path: str) -> FileRecord | None:
        key = path_key(rel_path)
        with self._lock:
            row = self._conn.execute(
                _SELECT_FILE + " WHERE drive_id = ? AND rel_path_key = ?", (drive_id, key)
            ).fetchone()
        return None if row is None else _row_to_record(row)

    def get_by_file_id(self, file_id: str) -> FileRecord | None:
        with self._lock:
            row = self._conn.execute(
                _SELECT_FILE + " WHERE file_id = ? ORDER BY id LIMIT 1", (file_id,)
            ).fetchone()
        return None if row is None else _row_to_record(row)

    def iter_files(self, drive_id: str) -> Iterator[FileRecord]:
        """id 키셋 페이징으로 청크 단위 스트리밍 — 호출측이 순회 도중 같은 연결로
        upsert/delete를 해도 행이 누락되거나 중복되지 않는다."""
        last_id = 0
        while True:
            with self._lock:
                rows = self._conn.execute(
                    _SELECT_FILE + " WHERE drive_id = ? AND id > ? ORDER BY id LIMIT ?",
                    (drive_id, last_id, _ITER_CHUNK),
                ).fetchall()
            if not rows:
                return
            for row in rows:
                yield _row_to_record(row)
            last_id = rows[-1]["id"]

    def all_by_key(self, drive_id: str) -> dict[str, FileRecord]:
        return {rec.rel_path_key: rec for rec in self.iter_files(drive_id)}

    def delete_by_key(self, drive_id: str, rel_path_key: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                "DELETE FROM files WHERE drive_id = ? AND rel_path_key = ?",
                (drive_id, rel_path_key),
            )

    def iter_by_status(self, drive_id: str, statuses: Sequence[str]) -> Iterator[FileRecord]:
        """지정한 sync_status의 레코드만 순회(규약_M2 §7)."""
        wanted = tuple(statuses or ())
        if not wanted:
            return
        placeholders = ", ".join("?" * len(wanted))
        with self._lock:
            rows = self._conn.execute(
                _SELECT_FILE + f" WHERE drive_id = ? AND sync_status IN ({placeholders}) ORDER BY id",
                (drive_id, *wanted),
            ).fetchall()
        for row in rows:
            yield _row_to_record(row)

    def dirty_file_ids(self, drive_id: str) -> list[str]:
        """'확실히 동기화된 상태'가 아닌 레코드의 file_id (규약_M2 I6).

        델타 모드는 changes에 안 나온 항목을 '변경 없음'으로 취급하는데, 지난 실행에서
        전송이 실패했거나 크래시로 중단된 항목은 그렇게 두면 영원히 뒤처진다.
        이 목록만 원격 메타를 직접 확인해 그 구멍을 막는다.
        'unsyncable'/'ignored'는 매 실행 재조회해도 결론이 같으므로 제외한다.
        """
        skip = ("synced", "unsyncable", "ignored")
        placeholders = ", ".join("?" * len(skip))
        with self._lock:
            # **가장 오래 확인 안 된 것부터** 돌린다. 고정 순서로 뽑으면 호출측 예산이
            # 매 실행 앞부분만 다시 확인하고 뒤쪽은 영원히 차례가 오지 않는다(기아).
            # init 직후에는 이 목록이 수천 건이라 그 차이가 그대로 미수렴으로 남는다.
            rows = self._conn.execute(
                "SELECT file_id, MIN(COALESCE(last_synced_at, '')) AS seen FROM files "
                f"WHERE drive_id = ? AND file_id IS NOT NULL AND file_id != '' "
                f"AND sync_status NOT IN ({placeholders}) "
                "GROUP BY file_id ORDER BY seen ASC, file_id ASC",
                (drive_id, *skip),
            ).fetchall()
        return [str(r["file_id"]) for r in rows]

    def touch_seen(self, drive_id: str, file_ids: Sequence[str]) -> int:
        """'이 시각에 원격 상태를 확인했다'만 기록한다(다른 컬럼은 건드리지 않는다).

        dirty 목록을 '가장 오래 확인 안 된 것부터' 도는 회전이 실제로 돌게 하는 장치다.
        이것이 없으면 확인해도 순서가 바뀌지 않아 예산 안쪽 앞부분만 매번 다시 확인하고
        뒤쪽은 영원히 차례가 오지 않는다.
        """
        ids = [str(f) for f in file_ids if f]
        if not ids:
            return 0
        stamp = now_iso()
        total = 0
        with self.transaction() as conn:
            for i in range(0, len(ids), 500):     # SQLite 변수 상한 회피
                chunk = ids[i:i + 500]
                placeholders = ", ".join("?" * len(chunk))
                cur = conn.execute(
                    f"UPDATE files SET last_synced_at = ? WHERE drive_id = ? "
                    f"AND file_id IN ({placeholders})",
                    (stamp, drive_id, *chunk),
                )
                total += int(cur.rowcount or 0)
        return total

    def move_record(self, drive_id: str, old_key: str, new_rel_path: str, *,
                    replace: bool = False) -> None:
        """레코드 하나의 경로를 옮긴다(이동/개명 반영).

        대상 키가 이미 다른 레코드에 잡혀 있으면 ValueError — UNIQUE 위반을 조용한
        데이터 손실(덮어쓰기)로 바꾸지 않는다. `replace=True` 면 그 레코드를 지우고 옮긴다 —
        **디스크에서 그 자리가 비어 있던 것을 확인한 이동만** 쓴다(파일 없는 기록만 남은 것).
        """
        new_rel = to_nfc(new_rel_path)
        new_key = path_key(new_rel)
        with self.transaction() as conn:
            if new_key != old_key:
                clash = conn.execute(
                    "SELECT id FROM files WHERE drive_id = ? AND rel_path_key = ?",
                    (drive_id, new_key),
                ).fetchone()
                if clash is not None:
                    if not replace:
                        raise ValueError(f"이동 대상 경로에 이미 레코드가 있습니다: {new_rel}")
                    conn.execute("DELETE FROM files WHERE id = ?", (clash["id"],))
            cur = conn.execute(
                "UPDATE files SET rel_path = ?, rel_path_key = ? "
                "WHERE drive_id = ? AND rel_path_key = ?",
                (new_rel, new_key, drive_id, old_key),
            )
            if cur.rowcount == 0:
                raise KeyError(f"옮길 레코드가 없습니다: {old_key}")

    def move_subtree(self, drive_id: str, old_rel_prefix: str, new_rel_prefix: str, *,
                     replace: bool = False) -> int:
        """폴더 이동/개명 시 **하위 전체**의 경로를 한 트랜잭션으로 옮긴다. 반환: 옮긴 건수.

        폴더만 옮기고 자손 레코드를 옛 경로에 남겨 두면, 다음 스캔에서 자손이 통째로
        '로컬 삭제 + 로컬 신규'로 보인다 — 삭제 전파가 켜져 있으면 그대로 대량 오삭제다.
        그래서 이 갱신은 폴더 이동과 같은 트랜잭션 안에서 일어나야 한다.

        `replace` 는 move_record 와 같다 — 목적지에 파일 없이 기록만 남은 것을 지우고 옮긴다.
        폴더째 비어 있던 자리이므로 **그 아래 기록 전부**다. 이름이 겹치는 것만 지우면, 떠난 옛
        폴더의 기록이 옮겨 온 폴더의 파일과 짝지어진다(2026-12-30 무작위 검사에서 재현).
        """
        old_prefix = to_nfc(old_rel_prefix).strip("/")
        new_prefix = to_nfc(new_rel_prefix).strip("/")
        if not old_prefix or not new_prefix or old_prefix == new_prefix:
            return 0
        old_key = path_key(old_prefix)
        depth = len([c for c in old_prefix.split("/") if c])
        new_parts = [c for c in new_prefix.split("/") if c]

        moved = 0
        with self.transaction() as conn:
            rows = conn.execute(
                "SELECT id, rel_path FROM files WHERE drive_id = ? "
                "AND (rel_path_key = ? OR rel_path_key LIKE ? ESCAPE '\\') ORDER BY id",
                (drive_id, old_key, _like_prefix(old_key) + "/%"),
            ).fetchall()
            moving_ids = {int(r["id"]) for r in rows}
            if replace:
                new_key = path_key(new_prefix)
                for stale in conn.execute(
                        "SELECT id FROM files WHERE drive_id = ? "
                        "AND (rel_path_key = ? OR rel_path_key LIKE ? ESCAPE '\\')",
                        (drive_id, new_key, _like_prefix(new_key) + "/%")).fetchall():
                    if int(stale["id"]) not in moving_ids:
                        conn.execute("DELETE FROM files WHERE id = ?", (stale["id"],))
            if not rows:
                return 0

            # 옮길 대상 집합 밖에 목적지 키가 이미 있으면 중단한다(부분 이동 금지).
            plan: list[tuple[int, str, str]] = []
            for row in rows:
                parts = [c for c in to_nfc(row["rel_path"]).split("/") if c]
                target = "/".join(new_parts + parts[depth:])
                plan.append((int(row["id"]), target, path_key(target)))
            for _id, target, key in plan:
                clash = conn.execute(
                    "SELECT id FROM files WHERE drive_id = ? AND rel_path_key = ?",
                    (drive_id, key),
                ).fetchone()
                if clash is not None and int(clash["id"]) not in moving_ids:
                    raise ValueError(f"이동 대상 경로에 이미 레코드가 있습니다: {target}")

            # 깊은 쪽부터 갱신해 이동 도중 자기 하위와 키가 겹치는 상황을 피한다.
            for _id, target, key in sorted(plan, key=lambda t: -t[1].count("/")):
                conn.execute(
                    "UPDATE files SET rel_path = ?, rel_path_key = ? WHERE id = ?",
                    (target, key, _id),
                )
                moved += 1
        return moved

    def absorb_subtree(self, drive_id: str, old_rel: str, new_rel: str, *,
                       taken: Callable[[str], bool] = lambda rel: False) -> None:
        """합쳐서 없어진 폴더(old)의 **남은 기록**을 새 폴더(new) 밑으로 옮긴다.

        디스크의 것은 하나씩 이미 옮겼고, 여기 남은 것은 폴더 자신과 파일 없이 기록만 있던
        것이다. 폴더 자신은 새 자리의 기록을 대신하고, 나머지는 새 자리에 이미 기록이 있으면
        (그 자리의 파일은 그 기록의 것이다) 양보하고 사라진다 — 기록만 남은 쪽이 실제 파일의
        기준선을 덮으면, 그 파일이 '로컬에서 수정됨'으로 읽혀 원격을 덮는다. **기록이 없는 파일이
        있어도 같다**(taken — 디스크에 있는가): 사람이 새로 만들어 아직 안 올린 파일이다.
        """
        old_prefix, new_prefix = to_nfc(old_rel).strip("/"), to_nfc(new_rel).strip("/")
        old_key = path_key(old_prefix)
        depth = len(old_prefix.split("/"))
        with self.transaction() as conn:
            rows = conn.execute(
                "SELECT id, rel_path, rel_path_key, is_dir FROM files WHERE drive_id = ? "
                "AND (rel_path_key = ? OR rel_path_key LIKE ? ESCAPE '\\') ORDER BY id",
                (drive_id, old_key, _like_prefix(old_key) + "/%"),
            ).fetchall()
            for row in rows:
                tail = to_nfc(row["rel_path"]).split("/")[depth:]
                target = "/".join([new_prefix, *tail])
                there = conn.execute(
                    "SELECT id FROM files WHERE drive_id = ? AND rel_path_key = ?",
                    (drive_id, path_key(target)),
                ).fetchone()
                if there is not None:
                    loser = there["id"] if row["rel_path_key"] == old_key else row["id"]
                    conn.execute("DELETE FROM files WHERE id = ?", (loser,))
                    if loser == row["id"]:
                        continue
                elif not row["is_dir"] and taken(target):
                    conn.execute("DELETE FROM files WHERE id = ?", (row["id"],))
                    continue
                conn.execute("UPDATE files SET rel_path = ?, rel_path_key = ? WHERE id = ?",
                             (target, path_key(target), row["id"]))

    def delete_subtree(self, drive_id: str, rel_path_key: str) -> int:
        """키 자신과 그 하위 레코드를 전부 지운다. 반환: 지운 건수.

        폴더를 휴지통으로 보내면 하위에 재귀 적용되므로(C5) 기록도 함께 정리해야 한다.
        남겨 두면 다음 패스에서 '원격에만 있던 것이 사라졌다'로 다시 판정된다.
        """
        if not rel_path_key:
            return 0
        with self.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM files WHERE drive_id = ? "
                "AND (rel_path_key = ? OR rel_path_key LIKE ? ESCAPE '\\')",
                (drive_id, rel_path_key, _like_prefix(rel_path_key) + "/%"),
            )
            return int(cur.rowcount or 0)

    def count_files(self, drive_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM files WHERE drive_id = ?", (drive_id,)
            ).fetchone()
        return int(row["n"])

    def count_by_status(self, drive_id: str) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT sync_status, COUNT(*) AS n FROM files WHERE drive_id = ? "
                "GROUP BY sync_status ORDER BY sync_status",
                (drive_id,),
            ).fetchall()
        return {row["sync_status"]: int(row["n"]) for row in rows}

    # ---------- journal ----------
    def journal_begin(self, session: str, op: str, *, file_id: str | None = None,
                      rel_path: str | None = None, detail: dict | None = None) -> int:
        """'planned' 행을 남기고 entry_id 반환. 이후 진행은 journal_phase로 덧붙인다."""
        with self.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO journal (ts, session, op, phase, file_id, rel_path, detail) "
                "VALUES (?, ?, ?, 'planned', ?, ?, ?)",
                (now_iso(), session, op, file_id, rel_path, _dumps(detail)),
            )
            return int(cur.lastrowid)

    def journal_phase(self, entry_id: int, phase: str, detail: dict | None = None) -> None:
        """phase 전이를 **추가 행으로** 기록한다(덮어쓰지 않음) — 크래시 시점의
        진행 이력 자체가 복구 판단 근거이므로 이전 phase를 지우면 안 된다."""
        if phase not in JOURNAL_PHASES:
            raise ValueError(f"알 수 없는 journal phase: {phase!r}")
        with self.transaction() as conn:
            origin = conn.execute(
                "SELECT session, op, file_id, rel_path, "
                f"COALESCE(json_extract(detail, '$.{_ENTRY_KEY}'), id) AS entry "
                "FROM journal WHERE id = ?",
                (entry_id,),
            ).fetchone()
            if origin is None:
                raise KeyError(f"journal entry 없음: {entry_id}")
            payload = dict(detail or {})
            payload[_ENTRY_KEY] = int(origin["entry"])
            conn.execute(
                "INSERT INTO journal (ts, session, op, phase, file_id, rel_path, detail) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (now_iso(), origin["session"], origin["op"], phase,
                 origin["file_id"], origin["rel_path"], _dumps(payload)),
            )

    def iter_incomplete(self) -> Iterator[dict]:
        """항목별 **마지막** phase가 committed/failed가 아닌 저널 항목.

        항목 = journal_begin이 만든 행 + 그에 딸린 phase 행들. 마지막 phase는
        항목 내 최대 id 행이다(추가 순서 = 진행 순서).
        """
        sql = (
            "WITH ent AS ("
            "  SELECT id, ts, session, op, phase, file_id, rel_path, detail,"
            f"         COALESCE(json_extract(detail, '$.{_ENTRY_KEY}'), id) AS entry_id"
            "    FROM journal"
            "), tip AS ("
            "  SELECT entry_id, MAX(id) AS last_id FROM ent GROUP BY entry_id"
            ") "
            "SELECT e.* FROM ent e JOIN tip t ON e.id = t.last_id "
            "WHERE e.phase NOT IN (" + ", ".join("?" * len(TERMINAL_PHASES)) + ") "
            "ORDER BY e.entry_id"
        )
        with self._lock:
            rows = self._conn.execute(sql, TERMINAL_PHASES).fetchall()
            if not rows:
                return
            # 항목의 detail은 **begin 행부터 병합**해야 한다. journal_phase는 이전 detail을
            # 물려주지 않으므로, 마지막 phase 행만 보면 begin이 남긴 임시파일 경로·충돌
            # 사본 경로가 통째로 사라진다 — 복구가 정리할 대상을 모르게 된다.
            ids = [int(r["entry_id"]) for r in rows]
            placeholders = ", ".join("?" * len(ids))
            group = self._conn.execute(
                "SELECT id, detail, "
                f"COALESCE(json_extract(detail, '$.{_ENTRY_KEY}'), id) AS entry_id "
                f"FROM journal WHERE COALESCE(json_extract(detail, '$.{_ENTRY_KEY}'), id) "
                f"IN ({placeholders}) ORDER BY id",
                ids,
            ).fetchall()

        merged: dict[int, dict] = {}
        for g in group:
            d = _loads(g["detail"])
            d.pop(_ENTRY_KEY, None)
            merged.setdefault(int(g["entry_id"]), {}).update(d)

        for row in rows:
            entry_id = int(row["entry_id"])
            yield {
                "entry_id": entry_id,
                "id": row["id"],
                "ts": row["ts"],
                "session": row["session"],
                "op": row["op"],
                "phase": row["phase"],
                "file_id": row["file_id"],
                "rel_path": row["rel_path"],
                "detail": merged.get(entry_id, {}),
            }

    # ---------- conflicts ----------
    def add_conflict(self, rel_path: str, kind: str,
                     local_copy_path: str | None = None) -> int:
        """충돌 기록을 남기고 id를 반환한다(M1 호출측은 반환값을 무시해도 무방)."""
        with self.transaction() as conn:
            cur = conn.execute(
                "INSERT INTO conflicts (ts, rel_path, kind, local_copy_path, resolved) "
                "VALUES (?, ?, ?, ?, 0)",
                (now_iso(), to_nfc(rel_path), kind, local_copy_path),
            )
            return int(cur.lastrowid)

    def move_conflicts(self, old_rel: str, new_rel: str, old_path: str, new_path: str) -> None:
        """로컬에서 옮긴 것(old → new)과 함께, 아직 풀지 않은 충돌의 원래 자리와 사본 위치도 옮긴다.

        사본은 폴더와 함께 옮겨 간다. 기록이 옛 자리를 가리키면 resolve 가 사본을 찾지 못해
        사람이 무엇을 골라도 '둘 다 유지'로 끝난다."""
        def _moved(value: str, old: str, new: str, sep: str) -> str:
            parts, n = value.split(sep), len(old.split(sep))
            hit = len(parts) >= n and path_key(sep.join(parts[:n])) == path_key(old)
            return sep.join([new, *parts[n:]]) if hit else value

        with self.transaction() as conn:
            for row in list(self.iter_unresolved()):
                rel = _moved(row["rel_path"], to_nfc(old_rel), to_nfc(new_rel), "/")
                copy = row["local_copy_path"] and _moved(
                    row["local_copy_path"], old_path, new_path, "\\")
                if (rel, copy) != (row["rel_path"], row["local_copy_path"]):
                    conn.execute("UPDATE conflicts SET rel_path = ?, local_copy_path = ? "
                                 "WHERE id = ?", (rel, copy, row["id"]))

    def set_conflict_path(self, conflict_id: int, rel_path: str) -> None:
        """충돌의 원래 문서가 지금 있는 자리로 고쳐 적는다."""
        with self.transaction() as conn:
            conn.execute("UPDATE conflicts SET rel_path = ? WHERE id = ?",
                         (to_nfc(rel_path), conflict_id))

    def get_conflict(self, conflict_id: int) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, ts, rel_path, kind, local_copy_path, resolved "
                "FROM conflicts WHERE id = ?", (conflict_id,)
            ).fetchone()
        return None if row is None else dict(row)

    def resolve_conflict(self, conflict_id: int) -> None:
        """해결 표시. 행을 지우지 않는다 — 무엇이 있었는지가 사후 검증의 근거다."""
        with self.transaction() as conn:
            conn.execute("UPDATE conflicts SET resolved = 1 WHERE id = ?", (conflict_id,))

    def iter_unresolved(self) -> Iterator[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, ts, rel_path, kind, local_copy_path, resolved "
                "FROM conflicts WHERE resolved = 0 ORDER BY id"
            ).fetchall()
        for row in rows:
            yield dict(row)
