"""자동 동기화 루프 — 창 안에서 도는 본체.

**판정은 여기서, 실행은 CLI가.** 러너는 "지금 무엇을 돌릴까"만 정하고 자식
프로세스(`dsync sync`)를 띄운다. 안전 판정(삭제 등급화·충돌 강등·로컬 붕괴
보류)은 전부 CLI 정본 안에 있고 러너는 그 인자를 **항상** 붙일 뿐이다 —
러너에만 있는 안전장치를 만들면 사람 경로와 무인 경로의 판정이 갈라진다.

틱 판정(설계):
  1. 출근 스윕 — 직전 틱과 day_gap_hours 이상 벌어진 뒤의 첫 틱
     (부팅·절전 복귀를 함께 잡고, 밤샘 가동 PC의 자정 틱 오인을 막는다)
  2. 퇴근 스윕 — 근무일의 기동 + work_hours - 15분, 평일, 근무일마다 1회
     (근무일은 자정이 아니라 기동 시각에서 24시간씩 넘어간다 — day.py)
  3. 평시     — 프로파일당 min_interval_sec 간격, 틱당 가장 오래 밀린 1개.
               연속 3회 실패부터는 간격이 2배씩(최대 x8) 늘고 **마지막 시도부터** 센다
               (_due_at). 처음 두 번의 실패는 틱 간격으로 바로 다시 시도한다.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import os
import signal
import subprocess
import sys
import time
import unicodedata
import uuid
from pathlib import Path

from .. import __version__
from ..config import AUTO_DEFAULTS, config_path, db_path, load_auto
from ..util.paths import ext_path
from . import keys, notify
from .day import current_day, starts_new_day
from .day import parse_iso as _parse
from .day import summary as day_summary
from .state import AutoState, auto_dir, load_state

__all__ = ["run_loop", "run_once", "decide", "Decision"]

_REPO = Path(__file__).resolve().parent.parent.parent


class Decision:
    """이번 틱에 무엇을 할지. (kind, names, why)"""

    def __init__(self, kind: str, names: list[str], why: str = "") -> None:
        self.kind = kind          # 'sweep_start' | 'sweep_eod' | 'due' | 'idle'
        self.names = names
        self.why = why

    def __repr__(self) -> str:    # 테스트 실패 메시지를 읽을 수 있게
        return f"Decision({self.kind!r}, {self.names!r}, {self.why!r})"


def _now() -> _dt.datetime:
    return _dt.datetime.now()


def auto_names() -> list[str] | None:
    """config 에 적힌 자동 대상 이름(config 순서). **config 를 못 읽으면 None.**

    판정(auto_sync=true AND sync_mode='sync')은 여기 한 곳이다. '대상 없음'([])과
    '모름'(None)을 가르는 이유는 통지 거르기(notify.active)다 — 모를 때 다 숨기면
    사람이 봐야 할 말이 사라지므로, 모르면 거르지 않는다.
    """
    import tomllib
    try:
        with open(ext_path(config_path()), "rb") as f:
            doc = tomllib.load(f)
    except (OSError, ValueError):
        return None
    return [
        name for name, body in (doc.get("profile") or {}).items()
        if isinstance(body, dict) and body.get("auto_sync") is True
        and str(body.get("sync_mode") or "sync").strip().lower() == "sync"
    ]


def auto_profiles(only: list[str] | None = None) -> list[str]:
    """자동 대상 프로파일 이름(이름순). only가 있으면 그 교집합.

    조건은 `auto_sync=true` **AND** `sync_mode='sync'`다 — 두 값은 직교한다
    (sync_mode='무엇을 하는가', auto_sync='누가 시키는가'). 마커 정합이
    sync_mode를 껐는데 여기서 안 보면 매 틱 자식이 exit 2로 거부당하고,
    그 거부가 로그를 채워 진짜 신호를 묻는다.

    이름순 고정이 중요하다 — config 파일 순서에 실행 순서를 묶으면 문서상
    마지막 프로파일이 상습적으로 굶는다.
    """
    names = auto_names() or []
    if only is not None:
        allow = {n.casefold() for n in only}
        names = [n for n in names if n.casefold() in allow]
    return sorted(names, key=str.casefold)


def _ro_uri(path: Path) -> str:
    r"""읽기 전용 SQLite URI.

    **ext_path를 쓰면 안 된다.** 확장 길이 접두(\\?\)를 URI에 넣으면 '//?/…'가
    되고, 그 '?'를 퍼센트 인코딩하면 authority가 '%3f'로 잡혀
    `invalid uri authority`로 연결 자체가 실패한다. 2026-08-16 실측: 그 실패를
    None(한 번도 동기화 안 함)으로 읽어 30분 주기가 통째로 무력해졌고 매 틱
    동기화가 돌았다. URI에는 평범한 경로를 쓰고 '?'·'#'만 인코딩한다.
    """
    text = str(path).replace("\\", "/").replace("?", "%3F").replace("#", "%23")
    return f"file:{text}?mode=ro"


def _last_sync_at(name: str) -> _dt.datetime | None:
    """상태 DB의 마지막 sync 시각. **프로세스를 띄우지 않고** 읽기 전용으로 연다.

    일반 connect는 DB가 없을 때 빈 파일을 만든다 — 그러면 편입 게이트의
    '상태 DB 없음' 판정이 다음부터 통과해 버린다. mode=ro로 막는다.

    읽기에 실패하면 **None이 아니라 예외**를 올린다. None은 '한 번도 동기화한
    적 없음'이라는 뜻이고, 그건 '즉시 실행'으로 이어진다 — 조회 실패를 그렇게
    읽으면 고장이 폭주로 바뀐다(위 실측 사고).
    """
    import sqlite3
    path = db_path(name)
    if not os.path.exists(ext_path(path)):
        return None
    conn = sqlite3.connect(_ro_uri(path), uri=True, timeout=2.0)
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key = 'last_sync_at'").fetchone()
    finally:
        conn.close()
    return _parse(row[0]) if row and row[0] else None


def _last_sync_map(names: list[str]) -> dict[str, _dt.datetime | None]:
    """프로파일별 마지막 sync 시각. 조회가 실패한 프로파일은 **이번 틱에서
    제외**한다 — 모른다는 이유로 실행하면 고장이 곧 폭주다(fail-closed)."""
    out: dict[str, _dt.datetime | None] = {}
    for name in names:
        try:
            out[name] = _last_sync_at(name)
        except Exception as exc:      # noqa: BLE001 — sqlite·OS 오류 전부
            print(f"    ({name}: 마지막 동기화 시각을 읽지 못해 이번 틱은 "
                  f"건너뜁니다 — {type(exc).__name__}: {exc})")
    return out


# 연속 몇 회 실패부터 주기를 늘리고, 마지막 동기화가 아니라 **마지막 시도**부터 셀 것인가.
# _apply_backoff(늘리는 쪽)와 _due_at(세는 쪽)이 같은 값을 써야 한다 — 따로 두면
# '주기를 늘립니다'라는 말과 실제 간격이 다시 갈라진다(2026-11-11 의 사고가 정확히 그것이다).
BACKOFF_STREAK = 3


def _due_at(st: AutoState, name: str, seen: _dt.datetime | None, interval: float,
            now: _dt.datetime) -> _dt.datetime | None:
    """그 프로파일이 다음에 평시 차례가 되는 시각. None 이면 지금 바로.

    기준은 마지막 동기화 시각(상태 DB 의 last_sync_at)이다. 그런데 **실패한 실행은 그 값을
    남기지 않는다.** 마지막 동기화만 보면 실패가 이어지는 폴더의 '주기 x8'은 숫자뿐이다 —
    마지막 성공이 x8 주기보다 오래되면 기준점이 언제나 지나 있어 매 틱 다시 돈다.
    2026-11-11 실측: 대량 삭제 보류로 WRITING 이 2분마다 776회 다시 돌았고, 화면이 그 출력으로
    흘러 'y' 를 누를 대기 줄이 한 번도 나오지 않았다. 인증 오류·Dooray 거부·장애·네트워크
    끊김·로컬 붕괴 보류도 같은 구멍이었다(몇 시간 실패하면 그 뒤로는 틱마다). 그래서 둘을
    기준에 더 넣는다.

    - **대량 삭제 보류** — 첫 보류부터 보류 시각. 그 결과는 사람이 손대기 전까지 같다.
    - **연속 실패 BACKOFF_STREAK 회 이상** — 마지막 시도 시각(state.json 의 last_attempt).
      처음 두 번의 실패에는 넣지 않는다 — 잠깐의 네트워크 끊김은 틱 간격으로 다시 시도해
      몇 분 안에 회복해야 한다. 승수가 붙는 것도 3회째부터라(_apply_backoff) 둘이 같이 간다.

    기준은 그중 가장 늦은 것이다. 지금보다 뒤의 시각은 버린다(시계가 뒤로 간 PC) — 미래
    시각에 묶이면 시계가 따라잡을 때까지 그 폴더가 영영 안 돈다. 다음 실행이 지금 시계로
    다시 찍는다. 깨진 시각도 버린다(그러면 마지막 동기화로 떨어져 한 번 더 돌고, 그 실행이
    다시 찍는다).
    """
    marks: list[_dt.datetime] = [] if seen is None else [seen]
    hold = _bulk_hold(st, name)
    if hold:
        marks += _past_mark(str(hold.get("at") or ""), now)
    if st.fail_streak(name) >= BACKOFF_STREAK:
        marks += _past_mark(st.last_attempt(name), now)
    if not marks:
        return None
    return max(marks) + _dt.timedelta(seconds=interval * st.backoff_mult(name))


def _past_mark(iso: str, now: _dt.datetime) -> list[_dt.datetime]:
    """state.json 의 시각 하나를 기준점 후보로. 깨졌거나·미래거나·시간대가 붙은 값은 빈
    목록이다(시간대가 붙으면 루프가 쓰는 시각과 비교 자체가 안 된다 — 손으로 고친 값)."""
    at = _parse(iso)
    if at is None or at.tzinfo is not None or at > now:
        return []
    return [at]


def decide(st: AutoState, auto: dict, names: list[str], *, now: _dt.datetime,
           last_sync: dict[str, _dt.datetime | None],
           resting: frozenset[str] = frozenset()) -> Decision:
    """순수 판정 — 시계·상태·설정만 보고 무엇을 돌릴지 정한다(부작용 없음).

    `resting`은 설정 오류로 쉬는 프로파일이다(_resting — config 파일을 읽으므로 호출측이
    구해 넘긴다). **평시 차례에서는 뺀다.** 고를 수는 있어도 돌릴 수 없는 프로파일을 고르면
    그 틱이 통째로 비는데, 실패한 실행은 last_sync_at 을 남기지 않아 그 프로파일이 '가장
    오래 밀린' 자리를 영영 차지한다 — 다른 폴더는 스윕 때만 돈다. 2026-11-11 재현: 3시간
    동안 다른 폴더 0회, '설정 문제로 쉬는 중' 89줄. 스윕은 그대로 전체다(쉬는 이유를 그때
    한 줄 적는다)."""
    if not names:
        return Decision("idle", [], "자동 대상 프로파일이 없습니다")

    # 기동·근무일·퇴근 스윕의 정의는 day.py 한 곳이다 — 표시(머리글·status.txt·
    # --auto status)가 같은 함수를 본다. 여기서 따로 계산하면 화면이 판정과 갈라진다.
    if starts_new_day(st, auto, now):
        return Decision("sweep_start", list(names),
                        "기동(첫 틱 또는 간격이 벌어짐) — 전체 한 바퀴")

    # '오늘 했나'를 지금의 날짜로 보면 밤새 켜 둔 PC가 자정에 어제의 스윕을 다시
    # 돌리고 오늘 것을 지운다(2026-11-11 실측) — 근무일의 스윕 날짜로 본다.
    day = current_day(st, auto, now)
    if day is not None and day.due(now):
        return Decision("sweep_eod", list(names),
                        f"퇴근 스윕({day.eod:%H:%M}) — 전체 한 바퀴")

    interval = float(auto["min_interval_sec"])
    due: list[tuple[float, str]] = []
    for name in names:
        if name in resting:
            continue
        seen = last_sync.get(name)
        when = _due_at(st, name, seen, interval, now)
        if when is None:
            due.append((0.0, name))
        elif now >= when:
            due.append((seen.timestamp() if seen is not None else 0.0, name))
    if not due:
        return Decision("idle", [], "")
    due.sort()
    return Decision("due", [due[0][1]], "가장 오래 밀린 프로파일")


def advance_day(st: AutoState, d: Decision, auto: dict, now: _dt.datetime) -> None:
    """판정이 남기는 하루 경계 상태 — decide와 짝이다(테스트가 둘을 함께 돌린다).

    퇴근 스윕은 **그 근무일의 스윕 날짜**를 남긴다. 실행한 순간의 날짜를 남기면,
    예정보다 늦게 돈 스윕(절전 복귀 등)이 자정을 넘긴 경우 다음 근무일의 스윕을
    '마쳤다'로 막는다.
    """
    if d.kind == "sweep_start":
        st.day_start = now.isoformat(timespec="seconds")
    elif d.kind == "sweep_eod":
        day = current_day(st, auto, now)
        st.last_eod_date = day.key if day is not None else now.date().isoformat()


def _child_cmd(name: str, auto: dict, extra: list[str]) -> list[str]:
    """자식 명령줄(정본). 무인 인자는 **항상** 붙는다 — 붙이지 않는 경로를
    만들지 않으므로 우회가 구조적으로 불가능하다."""
    report = auto_dir() / "last" / f"{name}.json"
    return [
        sys.executable, "-P", "-m", "dooray_sync.cli.main", "sync", "-p", name,
        "--unattended",
        "--max-auto-deletes", str(auto["max_auto_deletes"]),
        "--max-auto-delete-mb", str(auto["max_auto_delete_mb"]),
        "--report-json", str(report),
        *extra,
    ]


def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    prev = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(_REPO) + (os.pathsep + prev if prev else "")
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _neutral_cwd() -> str:
    """자식의 작업 디렉터리 — **프로그램 폴더가 아니어야 한다**(I-A8).
    Windows에서 어떤 프로세스의 CWD인 폴더는 rename이 안 돼, 설치.bat의
    폴더 통째 교체가 동기화 도중이면 막힌다."""
    target = auto_dir()
    try:
        os.makedirs(ext_path(target), exist_ok=True)
        return str(target)
    except OSError:
        return str(Path.home())


def _run_child(name: str, auto: dict, extra: list[str]) -> int:
    cmd = _child_cmd(name, auto, extra)
    try:
        return subprocess.call(cmd, cwd=_neutral_cwd(), env=_child_env(),
                               stdin=subprocess.DEVNULL)
    except OSError as exc:
        print(f"    [오류] 자식 실행 실패 — {type(exc).__name__}: {exc}")
        return 1


def _classify(rc: int, report: dict) -> tuple[str, str]:
    """(fault, 사람이 읽는 말). **종료코드가 아니라 보고의 fault가 정본이다** —
    exit 1 하나에 와이파이 끊김·Dooray 장애·일부 파일 실패가 전부 들어 있어
    구분이 안 된다. 셋은 사람이 할 일이 완전히 다르다.

    exit 1이 곧 고장은 아니다(I-A11). 보고가 없으면(자식이 쓰기 전에 죽었으면)
    종료코드로 떨어뜨린다.
    """
    from ..api.faults import ADVICE, LABEL, Fault

    fault = str(report.get("fault") or "")
    if not fault:
        fault = {
            0: Fault.OK, 1: Fault.PARTIAL, 2: Fault.CONFIG,
            3: "locked", 4: Fault.HELD,
        }.get(rc, Fault.UNKNOWN)
    if fault == "locked":
        return "locked", "다른 실행이 사용 중 — 다음 틱에"
    label = LABEL.get(fault, fault)
    advice = ADVICE.get(fault, "")
    return fault, f"{label}" + (f" — {advice}" if advice else "")


def _read_report(name: str) -> dict:
    """자식이 남긴 실행 보고. 없거나 깨졌으면 빈 dict — 보고가 없다는 것 자체가
    '자식이 보고를 쓰기 전에 죽었다'는 신호라서 호출측이 그렇게 다룬다."""
    import json
    try:
        with open(ext_path(auto_dir() / "last" / f"{name}.json"), "rb") as f:
            data = json.loads(f.read().decode("utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _apply_backoff(st: AutoState, name: str, kind: str, report: dict, *,
                   at: _dt.datetime, interval: float, seen: _dt.datetime | None,
                   quiet: bool = False) -> None:
    """실행 하나의 결과로 시도 시각·연속 실패·주기 승수를 고친다. 두 가지 입력이 있다.

    - rate limit 관측(429): 서버가 밀어내고 있다 → 즉시 2배.
    - 연속 실패: 원인이 무엇이든 같은 실패를 2분마다 반복하는 것은 서버에도
      로그에도 해롭다 → BACKOFF_STREAK(3)회 연속부터 2배씩(최대 x8), 그리고 그때부터는
      **마지막 시도부터** 센다(_due_at). 실패한 실행은 last_sync_at 을 남기지 않으므로
      시도 시각을 따로 남기지 않으면 승수가 숫자뿐이 된다(2026-11-11 실측).
    깨끗한 실행은 서서히 되돌린다(x0.75, 하한 1.0).

    `at`은 그 실행이 끝난 시각, `seen`은 실행 **뒤의** last_sync_at 이다(성공한 실행은 방금
    새로 남겼다). 둘로 다음 시도 시각을 계산해 화면에 적는다 — 승수만 적으면 기준점을
    모르는 사람에게 사실과 다른 말이 된다. 계산은 decide 와 같은 _due_at 하나다.
    """
    rate = report.get("rate") or {}
    try:
        limited = int(rate.get("rate_limited") or 0)
    except (TypeError, ValueError):
        limited = 0

    from ..api.faults import Fault

    entry = st.profile(name)
    # OK가 아닌 모든 결과가 연속 회수를 올린다 — 원인이 무엇이든 같은 결과를
    # 2분마다 반복하는 것은 서버에도 로그에도 해롭다. locked는 정상 경합이라 뺀다.
    streak = 0 if kind in (Fault.OK, "locked") else st.fail_streak(name) + 1
    entry["fail_streak"] = streak
    if kind != "locked":
        # locked 는 시도조차 못 한 것이다 — '다음 틱에' 다시 해야 하므로 시도로 남기지 않는다.
        st.set_last_attempt(name, at.isoformat(timespec="seconds"))

    cur = st.backoff_mult(name)
    note = ""
    if limited > 0:
        st.set_backoff_mult(name, cur * 2)
        note = f"rate limit {limited}회 관측 — 이 폴더 주기를 {st.backoff_mult(name):g}배로 늘립니다"
    elif streak >= BACKOFF_STREAK:
        st.set_backoff_mult(name, cur * 2)
        new = st.backoff_mult(name)
        grew = f"주기를 {new:g}배로 늘립니다" if new > cur else f"주기 {new:g}배(최대)"
        # 대량 삭제 보류는 알림 블록이 '다시 확인' 시각을 따로 적는다
        note = "" if quiet else f"연속 {streak}회 같은 결과 — {grew}"
    elif kind == "ok" and cur > 1.0:
        st.set_backoff_mult(name, max(1.0, cur * 0.75))
    if note:
        print(f"    ({note} · {_retry_text(_due_at(st, name, seen, interval, at), at)})")


def _clock_text(when: _dt.datetime, ref: _dt.datetime) -> str:
    """시각을 사람에게 — 같은 날이면 HH:MM, 아니면 MM-DD HH:MM."""
    return f"{when:%H:%M}" if when.date() == ref.date() else f"{when:%m-%d %H:%M}"


def _retry_text(when: _dt.datetime | None, ref: _dt.datetime) -> str:
    """_due_at 의 답을 사람 말로. 이미 지났으면 곧(틱마다 가장 오래 밀린 하나씩 돈다)."""
    if when is None or when <= ref:
        return "곧 다시 시도"
    return f"다음 시도 {_clock_text(when, ref)}"


def _last_sync_or(name: str, fallback: _dt.datetime | None) -> _dt.datetime | None:
    """실행 직후의 last_sync_at — 방금 끝난 실행이 새로 남겼을 수 있다. 못 읽으면 fallback.
    표시용이다(다음 시도 시각). 판정은 다음 틱이 다시 읽는다."""
    try:
        return _last_sync_at(name)
    except Exception:      # noqa: BLE001 — 표시가 실행 결과 처리를 막지 않는다
        return fallback


def _config_fingerprint() -> str:
    """config 파일의 내용 지문 — "바뀌었는가"를 판정하는 유일한 근거.

    예전에는 mtime 이었다. 갈아탄 이유는 실측이다(2026-09-14). **내용이 매번
    달라지는 저장 300회 중 mtime 은 변경을 173회(58%) 놓쳤다**(내용 지문은 0회).
    Windows 시스템 시계가 약 15.6ms 단위로 움직이는데 config 저장은 그보다
    훨씬 빨리 끝나기 때문이다. 그래서 "config 가 바뀌면 쉬는 상태가 자동으로
    풀린다"는 약속이 사실상 동전 던지기였고, 같은 이유로 회귀 테스트가 전체
    실행에서 간헐적으로 빨간불이 됐다 — 릴리스 판정('테스트 전건 통과')이
    흔들린다는 뜻이다.

    config 는 작은 파일이라 틱마다 해시해도 비용이 문제되지 않는다. 시간이
    아니라 내용을 보는 것이 애초에 물어야 했던 질문이기도 하다.
    """
    try:
        with open(ext_path(config_path()), "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return ""


def _note_outcome(st: AutoState, name: str, kind: str, msg: str,
                  report: dict, now: _dt.datetime) -> None:
    """실행 결과를 통지로 옮긴다. 원인이 해소되면 스스로 지워진다."""
    ts = now.isoformat(timespec="seconds")
    entry = st.profile(name)

    if kind == "config":
        # 같은 거부를 2분마다 영원히 반복하지 않는다. config가 바뀌거나 사람이
        # 그 폴더에서 실행하기 전까지 이 프로파일의 자동 실행을 쉰다.
        entry["config_error_fp"] = _config_fingerprint()
        notify.add(name, "config", "설정 문제로 자동 실행을 멈췄습니다 - "
                                   "그 폴더에서 synchere.bat을 한 번 실행하세요", ts=ts)
        return
    entry.pop("config_error_fp", None)
    entry.pop("config_error_mtime", None)   # 옛 키 청소(0.2.0 이전 state.json)

    from ..api.faults import ADVICE, LABEL, Fault, is_transient

    if kind == Fault.HELD:
        why = str(report.get("held_reason") or "")
        if why == "bulk_delete":
            # 이 보류는 그 폴더의 동기화를 **통째로** 멈춘다 — 그 사실과, 어디서 풀 수 있는지
            # (명령이 아니라 누를 곳)를 함께 적는다.
            info = report.get("bulk_delete") if isinstance(report.get("bulk_delete"), dict) else {}
            what = str(info.get("why") or "") or "삭제 대상이 임계를 넘음"
            notify.add(name, "held",
                       f"대량 삭제 보류({what}) - 이 폴더는 동기화가 멈춰 있습니다. "
                       f"자동 동기화 창에서 y 를 누르거나 그 폴더의 synchere.bat 을 "
                       f"실행하면 계획을 보고 처리할 수 있습니다", ts=ts)
            return
        detail = {"local_collapse": "로컬 폴더가 비어 보입니다(드라이브·백신 확인)"}.get(
            why, "무인 실행이 보류했습니다")
        notify.add(name, "held", f"{detail} - 폴더에서 직접 실행해 확인하세요", ts=ts)
        return
    notify.clear(name, "held")

    if kind in (Fault.OK, Fault.PARTIAL):
        # 일부 파일 실패는 정상 운용에서 늘 생긴다 — 사람을 부르지 않는다(I-A11).
        notify.clear(name, "error")
    elif is_transient(kind):
        # 와이파이 끊김·Dooray 장애·한도 초과는 기다리면 풀린다. 사람을 부르는
        # 대신 연속 실패 회수를 세고, 오래 이어질 때만 알린다 — 잠깐 끊길 때마다
        # 알림이 뜨면 알림 자체가 무시된다.
        streak = int(entry.get("fail_streak") or 0)
        if streak >= 5:
            notify.add(name, "error",
                       f"{LABEL.get(kind, kind)}이(가) {streak}회 이어집니다 - "
                       f"{ADVICE.get(kind, '')}", ts=ts)
        else:
            notify.clear(name, "error")
        return
    else:
        # auth·service_error·local·unknown — 기다려도 안 풀린다. 즉시 알린다.
        notify.add(name, "error",
                   f"{LABEL.get(kind, kind)} - {ADVICE.get(kind, msg)}", ts=ts)
        return

    deletes = report.get("deletes") or {}
    deferred = int(deletes.get("deferred") or 0)
    if deferred:
        notify.add(name, "deletes",
                   f"삭제 {deferred}건이 확인을 기다립니다 - 자동 동기화 창에서 y 를 누르면 "
                   f"목록을 보고 조금씩 나눠 지울 수 있습니다", ts=ts)
    else:
        notify.clear(name, "deletes")

    conflicts = int(report.get("conflicts_deferred") or 0)
    if conflicts:
        notify.add(name, "conflicts",
                   f"충돌 {conflicts}건이 대기 중입니다 - 무인 실행은 로컬 원본을 "
                   f"개명하지 않습니다", ts=ts)
    else:
        notify.clear(name, "conflicts")


def _skipped_by_config_error(st: AutoState, name: str) -> bool:
    """설정 오류로 쉬는 중인가. config 파일이 바뀌면 자동으로 풀린다."""
    stamp = st.profile(name).get("config_error_fp")
    if not stamp:
        # 옛 키(config_error_mtime)만 있는 state.json 은 여기서 자연히 풀린다 —
        # 한 틱 더 돌아 보고 여전히 설정 문제면 새 지문으로 다시 쉰다(fail-open).
        return False
    fp = _config_fingerprint()
    if not fp:
        return False          # 지문을 못 구하면 쉬게 두지 않는다
    return str(stamp) == fp


def _resting(st: AutoState, names: list[str]) -> frozenset[str]:
    """지금 설정 오류로 쉬는 프로파일들 — decide 의 평시 차례와 대기 줄의 '다음 동기화'에서
    뺀다. config 가 바뀌면 다음 틱에 이 목록에서 빠져 바로 차례가 된다(마지막 동기화가 오래돼)."""
    return frozenset(n for n in names if _skipped_by_config_error(st, n))


def backoff_tag(st: AutoState, name: str, seen: _dt.datetime | None, interval: float,
                now: _dt.datetime) -> str:
    """'주기를 늘린 상태'를 한 줄 꼬리로 — status.txt 와 `--auto status`가 같이 쓴다.

    승수만 적지 않는다. 다음 시도 시각을 decide 와 같은 _due_at 으로 계산해 적는다 —
    2026-11-11 의 status.txt 는 '[주기 x8]'을 적어 둔 채 그 폴더를 매 틱 다시 돌렸다.
    기준점(마지막 동기화냐 마지막 시도냐)을 모르면 승수는 사실을 말하지 못한다."""
    mult = st.backoff_mult(name)
    streak = st.fail_streak(name)
    if mult <= 1.0 and streak < BACKOFF_STREAK:
        return ""
    parts = [f"연속 실패 {streak}회"] if streak >= BACKOFF_STREAK else []
    if mult > 1.0:
        parts.append(f"주기 x{mult:g}")
    parts.append(_retry_text(_due_at(st, name, seen, interval, now), now))
    return "  [" + " · ".join(parts) + "]"


def _write_status(st: AutoState, auto: dict, names: list[str],
                  now: _dt.datetime) -> None:
    """status.txt — **창이 닫혀 있을 때의 유일한 근거.**

    `--auto status`가 이걸 읽어 "마지막으로 무슨 일이 있었나"를 답한다.
    사람이 읽는 평문이고 기계 판독은 보고 JSON이 담당한다(두 역할을 한 파일에
    섞으면 둘 다 어중간해진다).
    """
    lines = [
        f"dsync {__version__} 자동 동기화 상태",
        f"갱신     : {now:%Y-%m-%d %H:%M:%S}",
        f"프로그램 : {_REPO}",
    ]
    if st.day_start or st.last_tick:
        # decide와 같은 함수(day.summary)로 만든다 — 밤새 켜 둔 PC에서 어제의 퇴근
        # 스윕을 오늘 것처럼 '(완료)'로 보이던 자리다(2026-11-11 실측).
        start_text, eod_text = day_summary(st, auto, now)
        lines.append(f"기동     : {start_text}")
        lines.append(f"퇴근 스윕: {eod_text}")
    lines.append("")
    lines.append("프로파일:")
    for name in names:
        rep = _read_report(name)
        try:
            seen = _last_sync_at(name)
        except Exception:      # noqa: BLE001 — 상태 표시가 루프를 죽이지 않는다
            seen = None
        mark = str(rep.get("outcome") or "-")
        if _skipped_by_config_error(st, name):
            extra = "  [설정 오류로 쉬는 중]"
        else:
            extra = backoff_tag(st, name, seen, float(auto["min_interval_sec"]), now)
        if _bulk_hold(st, name):
            extra += "  [대량 삭제 보류 — 동기화 멈춤]"
        elif _delete_hold(st, name):
            extra += f"  [삭제 {_delete_hold(st, name).get('count')}건 확인 대기]"
        when = f"{seen:%m-%d %H:%M}" if seen else "-"
        lines.append(f"  {name:12} 마지막 {when}  결과 {mark}{extra}")
    block = notify.format_block()
    if block:
        lines.append("")
        lines.append(block)
    try:
        dest = auto_dir() / "status.txt"
        os.makedirs(ext_path(dest.parent), exist_ok=True)
        tmp = dest.with_name(f"{dest.name}.{uuid.uuid4().hex}.tmp")
        with open(ext_path(tmp), "w", encoding="utf-8", newline="\n") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(ext_path(tmp), ext_path(dest))
    except OSError:
        pass


# 마커가 연속 몇 틱 안 보여야 '지웠다'로 볼 것인가. 2분 틱 기준 3회 = 6분.
# GDrive 재동기화·백신 격리·복원 진행 중에는 파일이 잠깐 사라진다 — 그 순간을
# 해제 의도로 읽으면 프로파일 정책이 사고로 꺼진다.
MARKER_ABSENT_TICKS = 3
# 한 틱에 자동 해제할 수 있는 최대 개수(I-A4). 넘으면 공통 마운트 장애로 본다.
MAX_AUTO_DISABLE = 1


def _reconcile(st: AutoState, names: list[str]) -> None:
    """마커 정합 — 무인 규칙으로 부른다(히스테리시스 + 재등록 금지 + 해제 상한).

    규칙 구현은 tools/sync_here.py 한 곳뿐이다. 러너가 자기 판정을 새로 만들면
    사람 경로와 무인 경로의 해석이 갈라진다.
    """
    sh = _sync_here()
    if sh is None:
        return

    profiles = {n: i for n, i in sh._load_profiles().items() if n in names}
    if not profiles:
        return

    override: dict[str, bool | None] = {}
    for name, info in profiles.items():
        observed = sh._marker_state(info["root"])
        if observed is None:
            override[name] = None
            st.bump_marker_absent(name, absent=False)
            continue
        streak = st.bump_marker_absent(name, absent=not observed)
        if observed:
            override[name] = True
        else:
            # 아직 확신이 안 서면 '판단 불가'로 넘긴다 — config를 안 바꾸는
            # 기존 경로에 그대로 사상되므로 새 상태를 만들지 않는다.
            override[name] = False if streak >= MARKER_ABSENT_TICKS else None
            if override[name] is None:
                print(f"    (마커 없음 {streak}/{MARKER_ABSENT_TICKS}회 — "
                      f"{name}: 아직 해제하지 않습니다)")

    sh.reconcile_markers(profiles, state_override=override,
                         allow_reenable=False, max_disable=MAX_AUTO_DISABLE)


_idle_open = False


def _display_width(text: str) -> int:
    """콘솔에서 차지하는 칸 수. 한글은 2칸이다 — 글자 수로 채우면 한글 줄이 80칸을
    넘겨 다음 줄로 접히고, 그러면 제자리 갱신(\r)이 매번 새 줄을 쌓는다. 폭이 모호한
    글자('·' 등)도 한국어 콘솔(CP949)에서는 2칸으로 그리므로 2로 센다."""
    return sum(2 if unicodedata.east_asian_width(c) in ("W", "F", "A") else 1 for c in text)


def _print_idle(text: str) -> None:
    """대기 줄을 제자리에서 갱신. 이전 줄이 더 길었을 때 잔상이 남지 않게 채운다."""
    global _idle_open
    sys.stdout.write("\r" + text + " " * max(0, 78 - _display_width(text)))
    sys.stdout.flush()
    _idle_open = True


def _end_idle() -> None:
    """제자리 갱신 중이던 줄을 확정하고 다음 출력을 새 줄에서 시작한다."""
    global _idle_open
    if _idle_open:
        sys.stdout.write("\n")
        sys.stdout.flush()
        _idle_open = False


def _next_event(st: AutoState, auto: dict, names: list[str],
                now: _dt.datetime) -> str:
    """대기 줄에 붙일 '다음에 무슨 일이 언제'. 기다리는 사람에게 필요한 정보다."""
    day = current_day(st, auto, now)
    if day is not None and day.pending(now):
        return (f"  다음 동기화 {_next_due(st, auto, names, now)}"
                f" · 퇴근 스윕 {day.eod:%H:%M}")
    return f"  다음 동기화 {_next_due(st, auto, names, now)}"


def _next_due(st: AutoState, auto: dict, names: list[str],
              now: _dt.datetime) -> str:
    """가장 먼저 차례가 오는 시각(HH:MM). 못 구하면 '-'.

    decide 와 같은 _due_at 으로 계산한다 — 연속 실패·대량 삭제 보류로 마지막 시도부터 세는
    폴더도 decide 가 실제로 돌릴 시각을 적는다(따로 계산하면 대기 줄이 거짓말을 한다).
    날짜는 붙이지 않는다 — 대기 줄은 80칸 안에서 제자리 갱신해야 하고(날짜·퇴근 스윕·보류가
    겹치면 84칸), 기본 주기의 최대 간격(30분 x8)은 하루를 넘지 않는다."""
    interval = float(auto["min_interval_sec"])
    soonest: _dt.datetime | None = None
    for name in names:
        try:
            seen = _last_sync_at(name)
        except Exception:      # noqa: BLE001
            continue
        when = _due_at(st, name, seen, interval, now)
        if when is None:
            return "곧"
        if soonest is None or when < soonest:
            soonest = when
    return f"{soonest:%H:%M}" if soonest else "-"


# --------------------------------------------------------------------------
# 대량 삭제 보류 — 이 창에서 y 로 처리하기 (2026-11-10 사용자 요구)
# --------------------------------------------------------------------------
# 대량 삭제 게이트(core.planner)는 그 프로파일의 동기화를 **통째로** 멈춘다. 예전에는 이
# 창이 "--allow-bulk-delete 를 붙여 다시 실행하세요"로 끝났고, 사람이 그 폴더로 가서 다른
# 창을 열어야 했다 — 그동안 같은 보류가 240틱 넘게 반복됐다(WRITING 실측). 이제 이 창에서
# 처리한다. 지키는 것 넷:
#   1. 루프를 붙잡지 않는다. 묻는 자리는 사람이 y 를 누를 때만 열린다 — 보류를 만나자마자
#      입력을 기다리면 다른 폴더 전부의 자동 동기화가 사람 대기의 인질이 된다(sync_here 의
#      '설계 사유 1'과 같은 이유). 키는 틱 사이 대기 중에만, 보류가 있을 때만 본다.
#   2. 먼저 보여 주고 묻는다. 미리보기(dry-run)로 무엇이 몇 건 사라지는지 보인 뒤 y/N.
#      기본값 '아니오', OFFER_ANSWER_TIMEOUT 안에 답이 없으면 '아니오', Ctrl+C 도 '아니오'.
#   3. 본 계획만 실행한다. 실행은 미리보기의 삭제 지문(--expect-delete-fp)을 들고 가서,
#      그 사이 계획이 바뀌었으면 CLI 가 아무것도 하지 않는다.
#   4. 무인 강등은 그대로다. 미리보기·실행 둘 다 --unattended(충돌 보류·로컬 붕괴 보류)를
#      유지하고, 사람이 본 대량 삭제만 허용한다(--allow-bulk-delete, 무인 등급화 없음).
# 흐름은 사람 창(synchere.bat)과 같은 함수 하나다 — tools/sync_here.py 의 bulk_delete_flow.

OFFER_ANSWER_TIMEOUT = 300     # 계획을 본 뒤 '지울까요?'에 답할 시간(초)
OFFER_OPEN_TIMEOUT = 60        # --auto now 의 '지금 처리할까요?'(대기 중 키를 볼 수 없는 경로)
_OFFER_ACTIVE = False          # 묻는 중 — Ctrl+C 를 '아니오'로 받는다
_OFFER_CANCEL = False
_SH = None


def _sync_here():
    """tools/sync_here.py — 사람 경로의 규칙(마커 정합·대량 삭제 흐름)의 단일 정본.
    러너가 자기 판정을 새로 만들면 사람 경로와 무인 경로의 해석이 갈라진다."""
    global _SH
    if _SH is None:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "_sync_here_for_runner", _REPO / "tools" / "sync_here.py")
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _SH = mod
    return _SH


def _sigint_should_stop() -> bool:
    """Ctrl+C 를 어떻게 받을지. 묻는 중이면 그 질문의 '아니오'(False), 아니면 루프 정지."""
    global _OFFER_CANCEL
    if _OFFER_ACTIVE:
        _OFFER_CANCEL = True
        return False
    return True


def _bulk_hold(st: AutoState, name: str) -> dict | None:
    hold = st.profile(name).get("bulk_hold")
    return hold if isinstance(hold, dict) else None


def _bulk_holds(st: AutoState, names: list[str]) -> list[str]:
    """지금 자동 대상 중 대량 삭제로 멈춰 있는 프로파일(이름순 — names 의 순서)."""
    return [n for n in names if _bulk_hold(st, n)]


# --------------------------------------------------------------------------
# 무인 임계를 넘은 삭제 — 같은 창, 같은 y (2026-12-30 사용자 요구)
# --------------------------------------------------------------------------
# --max-auto-deletes(기본 5건)를 넘은 삭제는 계획에서 삭제만 떼어 두고 나머지는 동기화한다.
# 그 폴더는 멈추지 않으므로 '대량 삭제 보류'와 상태를 섞지 않는다 — 보류 시각부터 주기를
# 세거나(_due_at) 주기를 되돌리는(_release_bulk_hold) 일이 여기에는 없다. 같은 것은 묻는
# 법뿐이다: 알림 → 대기 중 y → 목록 → 한 번 더 y/N → 임계 이하로 나눠 지우기.

def _delete_hold(st: AutoState, name: str) -> dict | None:
    hold = st.profile(name).get("delete_hold")
    return hold if isinstance(hold, dict) else None


def _holds(st: AutoState, names: list[str]) -> list[str]:
    """이 창에서 y 로 처리할 것이 있는 프로파일 — 대량 삭제 보류와 임계 초과 삭제 둘 다."""
    return [n for n in names if _bulk_hold(st, n) or _delete_hold(st, n)]


def _update_delete_hold(st: AutoState, name: str, report: dict, now: _dt.datetime,
                        extra: list[str]) -> dict | None:
    """실행 보고로 '확인 대기 중인 삭제'를 세우거나 지운다. 세웠으면 그 내용.

    끝까지 간 실행만 근거로 삼는다 — 네트워크 끊김·잠금 경합은 삭제를 세어 보지도 못했다.
    대량 삭제로 멈췄으면 그쪽 질문이 이 삭제까지 포함하므로 여기 것은 지운다(한 폴더에
    질문 둘이 겹치지 않게).
    """
    if "--dry-run" in extra:
        return None
    entry = st.profile(name)
    outcome = str(report.get("outcome") or "")
    if outcome == "aborted_bulk_delete":
        if entry.pop("delete_hold", None):
            notify.clear(name, "deletes")
        return None
    if outcome not in _GATE_PASSED:
        return None
    info = report.get("deletes") if isinstance(report.get("deletes"), dict) else {}
    if info.get("open") == 0:
        _lift_no(st, name)                  # 지울 것도, 확인 못 한 것도 없다 — 거절할 것이 없다
    try:
        count = int(info.get("deferred") or 0)
    except (TypeError, ValueError):
        count = 0
    if count <= 0:
        entry.pop("delete_hold", None)
        return None
    # ask: 건수가 임계 이하여도 물어야 하는 까닭이 있었다. **다음 차례의 임계는 바꾸지 않는다** — 그 까닭은
    # 실행마다 다시 보거나 상태 DB 가 기억한다. 여기 '다음에도 물을 것'으로 적었더니, 목록을 한 번 못
    # 읽은 것으로 평범한 삭제 한 건이 답할 때까지 남고 그 뒤의 삭제까지 전부 붙들렸다(2026-12-31 검토에서
    # 재현).
    hold = {"count": count, "fp": str(info.get("deferred_fp") or ""),
            "at": now.isoformat(timespec="seconds"), **({"ask": True} if info.get("ask") else {})}
    entry["delete_hold"] = hold
    if _said_no(st, name):
        # 지문을 모른 채 한 '아니오'였으면 지금 지문으로 굳힌다 — 다음부터는 목록으로 견준다.
        entry["deletes_no"] = hold["fp"] or entry["deletes_no"]
    return hold


# '아니오'(또는 나눠 지우다 멈춤)라는 답은 보류(delete_hold)와 **따로** 적는다(deletes_no).
# 보류는 실행 보고가 세우고 지우는 '지금 몇 건'이고, 답은 사람 것이다. 함께 두었더니 조회가 한 번
# 실패한 실행, 대량 삭제로 한 번 멈춘 실행, 다른 창의 `--auto now` 가 보류를 정리하면서 답까지
# 지웠고, 다음 차례가 방금 지우지 말라고 한 것을 묻지 않고 지웠다(2026-12-30 검토에서 재현).
# 거두는 때는 둘뿐이다: 사람이 '예'로 끝냈을 때, 그리고 끝까지 간 실행이 '끝나지 않은 삭제
# 0건'(보고서 deletes.open)이라고 적었을 때.

def _refusing(st: AutoState, name: str) -> bool:
    return bool(st.profile(name).get("deletes_no"))


def _said_no(st: AutoState, name: str) -> bool:
    """바로 이 목록에 이미 '아니오'라고 했는가. 목록이 달라지면 다시 묻는다.

    '-건수'는 목록의 지문을 모른 채 한 '아니오'다(대량 삭제 계획, 묶음 도중 Ctrl+C, 알림 뒤에
    달라진 목록을 보고 한 답). 그때의 건수를 넘지 않으면 그 목록에서 남은 것으로 본다. 안 그러면
    답한 것을 평시 주기마다 끝없이 다시 묻는다(세 번째 검토에서 재현)."""
    hold = _delete_hold(st, name) or {}
    said = str(st.profile(name).get("deletes_no") or "")
    if said.startswith("-"):
        return bool(hold) and said[1:].isdecimal() and int(hold.get("count") or 0) <= int(said[1:])
    return bool(said and said == hold.get("fp"))


def _note_no(st: AutoState, name: str) -> None:
    """'아니오'를 적는다. 목록의 지문을 모르면(대량 삭제 계획) '-건수'로 적어 두고, 다음 보고가
    지문으로 굳힌다(_update_delete_hold)."""
    hold = _delete_hold(st, name) or _bulk_hold(st, name) or {}
    _write_no(st, name, str(hold.get("fp") or f"-{int(hold.get('count') or 0)}"))


def _write_no(st: AutoState, name: str, said: str) -> None:
    st.profile(name)["deletes_no"] = said
    if _bulk_hold(st, name):
        # 이제 이 폴더는 삭제 없이 게이트를 지난다. 보류로 늘어난 주기(최대 x8)를 두면 '나머지는
        # 다음 차례부터 동기화합니다'라고 해 놓고 몇 시간 뒤에야 돈다(세 번째 검토에서 재현).
        st.profile(name)["fail_streak"] = 0
        st.set_backoff_mult(name, 1.0)


# 거절은 아니지만 다음에는 건수와 관계없이 묻는다 — '예'라고 했는데 사람이 못 본 것이 섞여
# 남겨 두었거나, 전에 거절한 것에 '예'라고 했는데 끝까지 가지 못했다.
_ASK_AGAIN = "?"


def _lift_no(st: AutoState, name: str) -> None:
    said = st.profile(name).pop("deletes_no", None)
    if said:
        st.lifted[name] = str(said)


def _adopt_refusals(st: AutoState) -> None:
    """다른 창(`synchere.bat --auto now`)에서 한 '아니오'를 가져온다.

    자식을 띄우기 **직전마다** 부른다. 틱이 시작할 때 한 번만 읽으면, 앞 폴더가 도는 몇 분
    사이에 한 거절을 같은 틱이 무시하고 지운다(2026-12-30 재검토에서 재현). 이 창이 방금
    거둔 답은 디스크에 아직 남아 있으므로 되가져오지 않는다."""
    disk = load_state().get("profiles")
    for name, body in (disk.items() if isinstance(disk, dict) else ()):
        said = str(body.get("deletes_no") or "") if isinstance(body, dict) else ""
        if said and said != st.lifted.get(name) and not _refusing(st, name):
            _write_no(st, name, said)


def _save(st: AutoState) -> None:
    """상태 저장. 파일을 통째로 다시 쓰므로, 그 사이 다른 창이 적은 거절을 먼저 가져온다."""
    _adopt_refusals(st)
    st.save()
    st.lifted.clear()


def _child_auto(st: AutoState, name: str, auto: dict) -> dict:
    """'아니오'라고 답한 폴더는 답이 바뀔 때까지 무인 삭제를 0건으로.

    임계는 '묻지 않고 지워도 되는 양'이다. 9건 중 5건을 지우고 멈추면 남은 4건은 임계 이하라,
    그대로 돌리면 다음 차례가 **방금 지우지 말라고 한 것을** 조용히 지운다."""
    return {**auto, "max_auto_deletes": 0} if _refusing(st, name) else auto


_GATE_PASSED = frozenset({"ok", "no_changes", "partial"})


def _update_bulk_hold(st: AutoState, name: str, report: dict, now: _dt.datetime,
                      extra: list[str]) -> dict | None:
    """실행 보고로 그 프로파일의 대량 삭제 보류를 세우거나 지운다. 세웠으면 그 내용.

    지우는 것은 **게이트를 지나 실행까지 간** 결과일 때뿐이다(ok·no_changes·partial).
    네트워크 끊김·잠금 경합 같은 실패는 게이트까지 가지 못한 것이라 보류가 풀렸는지
    모른다 — 모르는 것을 '풀렸다'로 읽으면 사람에게 물을 길이 사라진다.
    dry-run 루프는 어차피 아무것도 지우지 않으므로 보류를 세우지 않는다.
    """
    entry = st.profile(name)
    outcome = str(report.get("outcome") or "")
    if outcome == "aborted_bulk_delete" and "--dry-run" not in extra:
        info = report.get("bulk_delete") if isinstance(report.get("bulk_delete"), dict) else {}
        why = str(info.get("why") or "")
        if not why:
            first = str(report.get("error") or "").strip().splitlines()
            why = first[0] if first else "삭제 대상이 임계를 넘음"
        try:
            count = int(info.get("count") or 0)
        except (TypeError, ValueError):
            count = 0
        hold = {"why": why, "count": count, "at": now.isoformat(timespec="seconds")}
        entry["bulk_hold"] = hold
        return hold
    if outcome in _GATE_PASSED and _bulk_hold(st, name):
        # 사람이 원인을 바로잡아(휴지통에서 되살리기 등) 다음 실행이 게이트를 지났다 —
        # 다른 해소 경로와 똑같이 주기를 바로 되돌린다(서서히 줄이면 반나절 드문드문).
        _release_bulk_hold(st, name)
    return None


def _release_bulk_hold(st: AutoState, name: str) -> None:
    """보류가 풀렸다 — 보류 표시·알림을 지우고, 보류로 늘어난 주기를 **바로** 되돌린다.

    보류는 같은 결과를 반복하므로 거의 언제나 주기 x8(최대)까지 늘어 있다. 그대로 두면
    서서히(x0.75씩) 줄어 반나절 넘게 드문드문 동기화한다 — 화면은 '평소대로'라고 하는데.
    """
    entry = st.profile(name)
    entry.pop("bulk_hold", None)
    entry["fail_streak"] = 0
    st.set_backoff_mult(name, 1.0)
    notify.clear(name, "held")


def _settle_bulk_holds(st: AutoState,
                       last_sync: dict[str, _dt.datetime | None]) -> None:
    """다른 곳에서 풀린 보류를 지운다 — 그 폴더의 synchere.bat 에서 동의해 지웠거나,
    사람이 원인을 바로잡아 다음 실행이 게이트를 지났을 때.

    근거는 상태 DB 의 last_sync_at 이다. 대량 삭제로 멈춘 실행은 그 값을 남기지 않고
    (계획 단계에서 멈춘다), 게이트를 지난 실행만 남긴다. 그러니 보류를 세운 뒤에 그 값이
    새로 찍혔으면 보류는 풀린 것이다. 이 루프가 state.json 의 유일한 기록자로 남는다 —
    synchere.bat 이 state.json 을 같이 쓰면 둘이 서로의 갱신을 덮어쓴다.
    """
    for name, seen in last_sync.items():
        hold = _bulk_hold(st, name)
        if not hold or seen is None:
            continue
        at = _parse(str(hold.get("at") or ""))
        if at is not None and seen > at:
            _release_bulk_hold(st, name)


def _settle_delete_holds(st: AutoState,
                         last_sync: dict[str, _dt.datetime | None]) -> None:
    """그 폴더의 synchere.bat 을 실행하면 임계 없이 돌아 남겨 둔 삭제까지 끝난다. 이 루프가
    보류를 적은 **뒤에** last_sync_at 이 새로 찍혔으면 그 목록은 옛것이다 — 지우고, 남은
    것이 있으면 다음 차례가 다시 적는다. '아니오'라는 답은 지우지 않는다 — `--auto now` 처럼
    삭제를 남긴 채 끝난 실행도 시각을 찍으므로, 다 처리됐다는 증거가 아니다."""
    for name, seen in last_sync.items():
        hold = _delete_hold(st, name)
        at = _parse(str(hold.get("at") or "")) if hold else None
        if at is not None and seen is not None and seen > at:
            st.profile(name).pop("delete_hold", None)
            notify.clear(name, "deletes")


def _print_delete_banner(st: AutoState, name: str, auto: dict) -> None:
    """임계를 넘은 삭제를 알리고 묻는다. 이미 '아니오'라고 한 목록이면 한 줄로 줄인다 —
    평시 주기(30분)마다 같은 질문을 다시 띄우면 다음 질문까지 안 읽게 된다."""
    hold, cap_n = _delete_hold(st, name) or {}, _batch_caps(auto)[0]
    count = hold.get("count")
    if _said_no(st, name):
        print(f"    {name}: 삭제 {count}건은 그대로 둡니다(아니오로 답한 목록) — "
              f"y 를 누르면 다시 보여 줍니다.")
        return
    print("    " + "-" * 62)
    if st.profile(name).get("deletes_no") == _ASK_AGAIN:
        print(f"    {name}: 삭제 {count}건을 지우지 않았습니다 — 지난번에 끝까지 지우지 못했거나, 그 "
              "목록과 달라진 것이 있어 다시 묻습니다.")
    elif _refusing(st, name):
        print(f"    {name}: 삭제 {count}건을 지우지 않았습니다 — 전에 '아니오'라고 답한 폴더라 "
              "모두 묻습니다.")
    elif hold.get("ask"):
        print(f"    {name}: 삭제 {count}건을 지우지 않았습니다 — 뒤늦게 찾아냈거나, 두레이의 폴더를 읽지 "
              "못해 아직 살아 있는지 모르거나, 그 폴더에 이 PC 가 받지 않은 파일이 있거나, 한꺼번에 "
              "사라진 것의 일부라 묻습니다.")
    else:
        print(f"    {name}: 삭제 {count}건은 묻지 않고 지울 수 있는 양을 넘어 지우지 않았습니다.")
    print("      나머지 변경은 동기화했습니다.")
    print("    지울 목록을 볼까요? [y/N]")
    print(f"      y — 목록을 보여 주고 한 번 더 묻습니다. '예'면 {cap_n}건 이하씩 나눠 지웁니다"
          "(폴더는 쪼개지 않고 한 번에).")
    print("      답하지 않으면 그대로 두고, 자동 동기화는 계속합니다.")
    print("    " + "-" * 62)
    keys.drain()


def _batch_caps(auto: dict) -> tuple[int, int]:
    """나눠 지울 때 한 묶음의 (건수, MB) — 묻지 않고 지울 수 있는 양과 같다. 0 이하(무인 삭제
    금지)로 둔 PC 에서는 기본값을 쓴다 — 동의한 뒤의 속도 조절일 뿐 허용 범위가 아니다."""
    out = []
    for key in ("max_auto_deletes", "max_auto_delete_mb"):
        try:
            v = int(auto.get(key) or 0)
        except (TypeError, ValueError):
            v = 0
        out.append(v if v > 0 else int(AUTO_DEFAULTS[key]))
    return out[0], out[1]


def _print_bulk_banner(holds: list[tuple[str, dict | None]], *, key_hint: bool = True,
                       recheck: dict[str, _dt.datetime | None] | None = None,
                       now: _dt.datetime | None = None) -> None:
    """보류를 알리는 블록. 알린 뒤에는 그 전에 쌓인 키를 버린다 — 보류를 보기도 전에
    눌린 y 가 '계획 보기'를 열면 안 된다.

    끝은 **질문**이다([y/N]). "y 를 누르면 ~합니다"라는 안내문은 사용자 눈에 질문으로
    읽히지 않았다(2026-11-11 — "Y/N 으로 묻게 해 달라" 요구 뒤에도 "같은 현상"). 답은
    대기 중 아무 때나 받는다 — 묻는 자리가 루프를 붙잡지 않는다는 조건은 그대로다."""
    print("    " + "-" * 62)
    for name, hold in holds:
        why = (hold or {}).get("why") or "삭제 대상이 임계를 넘음"
        print(f"    {name}: 대량 삭제로 판단해 이 폴더의 동기화를 멈췄습니다 — {why}.")
        print(f"      아무것도 지우지 않았습니다.{_recheck_text(recheck, name, now)}")
    if key_hint:
        print("    지울 계획을 보고 처리할까요? [y/N]")
        print("      y — 지울 계획을 먼저 보여 주고, 정말 지울지 한 번 더 묻습니다.")
        print("      답하지 않으면 보류된 채로 두고, 다른 폴더의 자동 동기화는 계속합니다.")
    print("    " + "-" * 62)
    keys.drain()


def _recheck_text(recheck: dict[str, _dt.datetime | None] | None, name: str,
                  now: _dt.datetime | None) -> str:
    """'그대로 두면 HH:MM 에 다시 확인합니다' — 이미 지난 시각은 적지 않는다.

    창을 다음 날 아침에 다시 띄우면 어제 세운 보류의 시각(어제 21:30)이 오늘 밤처럼
    읽혔다(2026-11-11 검토 재현). 지났으면 '곧', 오늘이 아니면 날짜를 붙인다."""
    if recheck is None or name not in recheck:
        return ""
    when = recheck[name]
    if when is None or (now is not None and when <= now):
        return " 곧 다시 확인합니다."
    fmt = "%H:%M" if now is None or when.date() == now.date() else "%m-%d %H:%M"
    return f" 그대로 두면 {when:{fmt}} 에 다시 확인합니다."


_NO_KEYS = frozenset({"n", "N", "ㅜ", "\x1b"})
_NO_WORDS = frozenset({"", "n", "no", "아니", "아니오", "아니요"})


def _first_answer(typed: str, line: str = "") -> tuple[str, str]:
    """대기 중에 눌린 키들에서 [y/N] 답을 고른다 — (답, 아직 Enter 를 기다리는 글자).
    답은 'yes'|'no'|'' 이고 먼저 나온 답이 이긴다.

    - y·Y·ㅛ 는 누르는 즉시 '예'다(Enter 불필요 — 여는 것은 아무것도 바꾸지 않는
      미리보기다). 한글 상태의 ㅛ 는 조합 중이라 Enter 로 확정될 때 함께 들어온다.
    - n·N·ㅜ·Esc 는 즉시 '아니오'.
    - 그 밖의 글자는 모았다가 Enter 에서 한 줄로 읽는다. 「예」「네」「yes」는 '예'
      (지울지 묻는 질문 keys.ask 와 같은 낱말), 빈 줄·「아니오」는 '아니오', 나머지는
      무시한다. 2026-11-11 검토: '네' + Enter 가 이 질문에선 '아니오', 바로 다음 질문에선
      '예'로 읽혔다 — 한 흐름의 두 [y/N] 이 같은 답을 반대로 읽으면 안 된다.
    지울지는 여기서 정하지 않는다 — 그것은 미리보기 뒤 keys.ask 가 따로 묻는다."""
    for c in typed:
        if c in keys.YES_KEYS:
            return "yes", ""
        if c in _NO_KEYS:
            return "no", ""
        if c in ("\r", "\n"):
            word, line = line.strip().casefold(), ""
            if word in keys.YES_WORDS:
                return "yes", ""
            if word in _NO_WORDS:
                return "no", ""
            continue
        if c.isprintable():
            line = (line + c)[-16:]
    return "", line


def _flow_runner(name: str):
    """bulk_delete_flow 가 부를 자식 실행기 — 루프의 자식과 같은 규율(중립 작업 폴더,
    닫힌 stdin, 같은 환경). 콘솔 출력은 그대로 이 창에 나온다(사람이 계획을 본다)."""
    def run(args: list[str]) -> int:
        global _OFFER_CANCEL
        cmd = [sys.executable, "-P", "-m", "dooray_sync.cli.main",
               args[0], "-p", name, *args[1:]]
        try:
            return subprocess.call(cmd, cwd=_neutral_cwd(), env=_child_env(),
                                   stdin=subprocess.DEVNULL)
        except KeyboardInterrupt:
            # `--auto now` 에는 신호 처리기가 없어 여기로 온다. 루프와 같은 길로 보낸다 —
            # '멈춰'라는 답으로 적고, 흐름은 이 실행이 끝까지 못 간 것으로 마무리한다.
            _OFFER_CANCEL = True
            return 1
        except OSError as exc:
            print(f"    [오류] 자식 실행 실패 — {type(exc).__name__}: {exc}")
            return 1
    return run


def _handle_bulk_holds(st: AutoState, auto: dict, names: list[str],
                       extra: list[str]) -> None:
    """멈춰 있는 프로파일마다 계획을 보여 주고 묻는다. 루프를 죽이는 예외를 내지 않는다.

    이 동안에는 다른 폴더의 틱이 잠시 기다린다 — 사람이 직접 연 자리이고, 길어야
    미리보기 + 답할 시간(OFFER_ANSWER_TIMEOUT) + 실행이다. 답이 없거나(시간 초과)
    Ctrl+C 면 남은 보류는 묻지 않는다 — 자리에 없는 사람에게 하나씩 5분씩 쓰지 않게.
    """
    global _OFFER_ACTIVE, _OFFER_CANCEL
    holds = _holds(st, names)
    if not holds:
        return
    _end_idle()
    _adopt_refusals(st)
    try:
        sh = _sync_here()
    except Exception as exc:   # noqa: BLE001 — 불러오기 실패가 루프를 죽이면 안 된다
        print(f"    (대량 삭제 처리 흐름을 불러오지 못했습니다: {type(exc).__name__}: {exc})")
        return
    if sh is None or not hasattr(sh, "bulk_delete_flow"):
        print("    (대량 삭제 처리 흐름을 불러오지 못했습니다 — 그 폴더의 synchere.bat 으로도 "
              "같은 질문이 나옵니다)")
        return
    print()
    print("=" * 66)
    print(f" 삭제 보류 {len(holds)}개 폴더 — 하나씩 지울 목록을 보여 주고 묻습니다.")
    print(" 미리보기는 아무것도 바꾸지 않습니다. 답하는 동안 다른 폴더의 틱은 잠시 기다립니다.")
    print("=" * 66)
    base = ["--unattended", *[a for a in extra if a != "--dry-run"]]
    _OFFER_ACTIVE, _OFFER_CANCEL = True, False
    name = ""
    try:
        for k, name in enumerate(holds, 1):
            if _OFFER_CANCEL:
                break
            hold = _bulk_hold(st, name)
            print()
            what = (hold.get("why") or "") if hold else \
                f"확인을 기다리는 삭제 {(_delete_hold(st, name) or {}).get('count')}건"
            print(f"({k}/{len(holds)}) [{name}] {what}")
            answered = {"r": ""}

            def _ask(question: str, _a=answered) -> bool:
                global _OFFER_CANCEL
                try:
                    r = keys.ask(question, timeout=OFFER_ANSWER_TIMEOUT,
                                 cancelled=lambda: _OFFER_CANCEL)
                except KeyboardInterrupt:       # 신호 처리기가 없는 `--auto now`
                    _OFFER_CANCEL, r = True, "cancel"
                _a["r"] = r
                return r == "yes"

            if not hold:
                grew = _handle_delete_hold(st, auto, name, sh, _ask, base, answered)
                if answered["r"] in ("timeout", "cancel", "unavailable"):
                    break
                if not grew:
                    continue
                # 사람이 이미 이 폴더를 보고 있다 — y 를 한 번 더 누르게 하지 않고 이어서 묻는다.
                print()
                print(f"  [{name}] 대량 삭제 계획을 이어서 보여 드립니다.")
                answered["r"] = ""
            result, rc = sh.bulk_delete_flow(
                name, run=_flow_runner(name), ask=_ask, base=base,
                report_path=str(auto_dir() / "last" / f"{name}.json"))
            now = _now()
            if result == sh.BULK_DONE:
                report = _read_report(name)
                kind, msg = _classify(rc, report)
                _note_outcome(st, name, kind, msg, report, now)
                _release_bulk_hold(st, name)
                _lift_no(st, name)
            elif result == sh.BULK_NOTHING:
                _release_bulk_hold(st, name)
                print("  보류를 풉니다 — 다음 차례에 평소대로 동기화합니다.")
            else:
                if _OFFER_CANCEL or answered["r"] in ("no", "cancel"):
                    # 60건에 '아니오'(n·Enter·Esc·Ctrl+C)라고 하고 일부를 되살리면 남은 것이 임계
                    # 아래로 내려온다. 그것도 거절한 것이다.
                    _note_no(st, name)
                    print(("  멈췄습니다 — 일부는 이미 휴지통으로 갔을 수 있습니다. 남은 것은 답이 바뀔 "
                           "때까지 지우지 않고, " if answered["r"] == "yes" else
                           "  지우지 않고 둡니다 — ")
                          + "나머지 변경은 다음 차례부터 동기화합니다. 이 창에서 y 를 누르면 다시 "
                            "묻습니다.")
                else:
                    if answered["r"] == "yes" and _refusing(st, name):
                        st.profile(name)["deletes_no"] = _ASK_AGAIN     # 마지막 답은 '예'였다
                    print("  보류는 그대로 둡니다 — 이 창에서 y 를 다시 누르면 다시 묻습니다.")
            if answered["r"] in ("timeout", "cancel", "unavailable"):
                break
    except (Exception, KeyboardInterrupt) as exc:   # noqa: BLE001 — 루프는 죽지 않는다
        if name and isinstance(exc, KeyboardInterrupt):
            _note_no(st, name)          # 어느 자리에서 눌렀든 Ctrl+C 는 '그만'이다
        print()
        print(f"    (삭제 보류 처리를 마치지 못했습니다 — 보류는 그대로입니다: "
              f"{type(exc).__name__}: {exc})")
    finally:
        _OFFER_ACTIVE, _OFFER_CANCEL = False, False
        # 처리하는 동안 쌓인 키(y 다음에 친 Enter 등)는 다음 질문의 답이 아니다 — 남기면
        # 대기 줄이 빈 Enter 를 '아니오'로 읽는다.
        keys.drain()
        _save(st)
        try:
            _write_status(st, auto, names, _now())
        except Exception:   # noqa: BLE001 — 상태 표시가 처리 결과를 뒤집지 않는다
            pass
    print()


BATCH_PAUSE_SEC = 3            # 묶음 사이에 멈출 틈


def _keep_going(left: int, *, clock=time.monotonic, sleep=time.sleep) -> bool:
    """묶음 사이 — n·Esc·Ctrl+C 면 멈춘다. 앞 묶음이 도는 동안 누른 n 도 여기서 읽힌다.

    '예'는 이미 받았으므로 답이 없으면 계속한다. Enter 는 멈춤으로 읽지 않는다 — 앞 질문에
    답하며 두 번 친 Enter 가 첫 묶음 뒤에 멈추게 하면 안 된다."""
    print(f"    이어서 지웁니다 — 멈추려면 n 을 누르세요({left}건 남음).")
    end = clock() + BATCH_PAUSE_SEC
    try:
        while True:
            if _OFFER_CANCEL or any(c in _NO_KEYS for c in keys.drain()):
                return False
            if clock() >= end:
                return True
            sleep(0.1)
    except KeyboardInterrupt:       # 신호 처리기가 없는 `--auto now`
        return False


def _handle_delete_hold(st: AutoState, auto: dict, name: str, sh, ask, base: list[str],
                        answered: dict) -> bool:
    """임계를 넘은 삭제 하나를 처리한다 — 목록 → y/N → 나눠 지우기. 보류의 끝은 마지막 실행의
    보고가 정한다(남은 것이 있으면 그 건수로 다시 적힌다). 참을 돌려주면 대량 삭제 기준을 넘은
    것이라, 부르는 쪽이 그쪽 질문을 이어서 연다.

    사람이 멈췄으면(n·Esc·Ctrl+C) 흐름이 어떻게 끝났든 '아니오'로 적는다. Ctrl+C 는 같은
    콘솔의 자식도 함께 죽이므로, 묶음이 도는 중의 멈춤은 '멈춤'이 아니라 '실패'로 돌아온다."""
    cap_n, cap_mb = _batch_caps(auto)
    result, rc, report, info = sh.gradual_delete_flow(
        name, run=_flow_runner(name), ask=ask, base=base, max_count=cap_n, max_mb=cap_mb,
        go_on=_keep_going, report_path=str(auto_dir() / "last" / f"{name}.json"))
    now = _now()
    quit_ = _OFFER_CANCEL or result == sh.BULK_STOPPED or (
        result == sh.BULK_DECLINED and answered.get("r") in ("no", "cancel"))
    partly = result == sh.BULK_DONE and info["done"] < info["total"]
    if (partly or result == sh.BULK_FAILED) and any(c in _NO_KEYS for c in keys.drain()):
        quit_ = True        # 묶음이 도는 동안 n 을 눌렀는데 그 묶음이 실패했거나 마지막이었다
    if result in (sh.BULK_DONE, sh.BULK_STOPPED):
        _lift_no(st, name)                                  # '예'라고 답했다
        _note_outcome(st, name, *_classify(rc, report), report, now)
        _update_delete_hold(st, name, report, now, [])
    elif result == sh.BULK_NOTHING:
        st.profile(name).pop("delete_hold", None)
        _lift_no(st, name)
        notify.clear(name, "deletes")
    elif result == sh.BULK_GREW:
        _update_delete_hold(st, name, report, now, [])
        _update_bulk_hold(st, name, report, now, [])
        _note_outcome(st, name, *_classify(rc, report), report, now)
    elif result == sh.BULK_FAILED and _delete_hold(st, name):
        # 앞 묶음이 끝나 last_sync_at 이 새로 찍혔을 수 있다. 보류 시각을 그대로 두면 다음 틱이
        # '다른 데서 풀렸다'로 읽는다(_settle_delete_holds). 건수도 지운 만큼 줄이고, 지문은
        # 비운다 — 남은 목록의 것이 아니다.
        _delete_hold(st, name).update(at=now.isoformat(timespec="seconds"), fp="",
                                      count=max(1, info["total"] - info["done"]))
    if result == sh.BULK_NOTHING:
        return False
    if result == sh.BULK_DECLINED and quit_ and _delete_hold(st, name):
        # 사람이 답한 것은 알림 때가 아니라 방금 본 목록이다 — 그 사이 되살렸을 수 있다. 확인하지 못해
        # 목록에 없던 것까지 센다. 답한 뒤의 실행은 그것도 함께 미뤄 세므로, 빼면 건수가 영영 맞지 않아
        # 답한 것을 30분마다 다시 물었다(2026-12-31 검토에서 재현).
        _delete_hold(st, name).update(fp="", count=info["total"] + info.get("aside", 0))
    if quit_:
        _note_no(st, name)
        # 보류가 없으면(마지막 묶음에서 못 지운 것만 남음) 대기 줄은 키를 보지 않는다.
        print("  남은 것은 답이 바뀔 때까지 지우지 않습니다 — "
              + ("이 창에서 y 를 누르면 목록을 다시 보여 줍니다." if _holds(st, [name]) else
                 "다음 차례가 목록을 다시 만들어 묻습니다."))
        return False
    if result == sh.BULK_FAILED and _refusing(st, name):
        st.profile(name)["deletes_no"] = _ASK_AGAIN     # 마지막 답은 '예'였다
    if info.get("unseen") and not _refusing(st, name):
        # 못 본 것이 섞여 남겨 둔 것은 몇 건이든 다음에도 묻는다. 임계 이하라고 다음 차례가
        # 조용히 지우면 방금 남겨 둔 까닭이 사라진다.
        st.profile(name)["deletes_no"] = _ASK_AGAIN
        print("  남은 것은 묻지 않고 지우지 않습니다 — 다음 차례가 목록을 다시 만들어 묻습니다.")
    elif partly or result == sh.BULK_FAILED:
        print("  남은 것은 다음 차례가 다시 보고, 많으면 다시 묻습니다.")
    elif result in (sh.BULK_DECLINED, sh.BULK_PREVIEW_FAILED):
        print("  이 창에서 y 를 누르면 목록을 다시 보여 줍니다.")
    return result == sh.BULK_GREW


def _idle_wait(st: AutoState, seconds: int, *, should_stop, only: list[str] | None,
               extra: list[str], clock=time.monotonic, sleep=time.sleep) -> None:
    """틱 사이 대기. 삭제 보류(대량 삭제·임계 초과)가 있을 때만 키를 보고, y 면 그 자리에서
    처리한다.

    보류가 없으면 키를 읽지 않는다(예전 동작 그대로 — 쌓인 키는 건드리지 않는다).
    y 를 처리하고 나면 남은 대기를 버리고 다음 틱으로 간다 — 방금 처리한 결과를
    대기 줄이 곧바로 보여 주게.
    """
    end = clock() + max(0, int(seconds))
    names = auto_profiles(only) if "--dry-run" not in extra else []
    said_no = False
    line = ""
    while not should_stop() and clock() < end:
        if names and _holds(st, names):
            answer, line = _first_answer(keys.drain(), line)
            if answer == "no" and not said_no:
                # [y/N] 로 물었으니 N 에도 대답한다 — 아무 반응이 없으면 눌린 줄 모른다.
                said_no = True
                _adopt_refusals(st)
                for n in _holds(st, names):
                    _note_no(st, n)
                _save(st)
                _end_idle()
                print("    보류된 채로 둡니다(지우지 않고 나머지만 동기화) — 이 창에서 y 를 누르면 "
                      "언제든 다시 묻습니다.")
            if answer == "yes":
                # 설정 파일이 잠깐 잠긴 순간(백신 검사·편집기 저장) y 를 눌러도 루프 전체가
                # 죽으면 안 된다 — 틱과 같은 규율로 감싼다(2026-11-10 검토에서 재현).
                try:
                    _handle_bulk_holds(st, load_auto(), names, extra)
                except Exception as exc:   # noqa: BLE001
                    _end_idle()
                    print(f"    (삭제 보류 처리를 시작하지 못했습니다 — 보류는 그대로입니다: "
                          f"{type(exc).__name__}: {exc})")
                return
            sleep(0.2)
        else:
            sleep(1)


def _tick(st: AutoState, extra: list[str], only: list[str] | None) -> None:
    """틱 1회. 예외를 밖으로 내보내지 않는다 — 루프가 죽으면 안 된다."""
    auto = load_auto()
    names = auto_profiles(only)
    try:
        _reconcile(st, names)
    except Exception as exc:      # noqa: BLE001 — 정합 실패가 동기화를 막지 않는다
        print(f"    (마커 정합 건너뜀 — {type(exc).__name__}: {exc})")
    # 정합이 sync_mode를 껐을 수 있다 — 대상 목록을 다시 읽는다.
    now = _now()
    last_sync = _last_sync_map(names)
    # 조회에 실패한 프로파일은 이번 틱 대상에서 뺀다(fail-closed).
    names = [n for n in names if n in last_sync]
    _adopt_refusals(st)
    _settle_bulk_holds(st, last_sync)
    _settle_delete_holds(st, last_sync)
    resting = _resting(st, names)
    d = decide(st, auto, names, now=now, last_sync=last_sync, resting=resting)

    stamp = f"{now:%H:%M:%S}"
    if d.kind == "idle":
        # 대기 줄은 **제자리에서 갱신**한다(줄바꿈 없이 \r). 2분마다 새 줄을
        # 쌓으면 8시간에 240줄이 흐르고 그 속에서 진짜 사건을 놓친다.
        # 시각이 계속 변하는 것 자체가 '멈춘 창'과 '조용한 창'을 구분하는
        # 신호이므로(QuickEdit 정지가 정확히 이렇게 드러난다) 지우지는 않는다.
        # 쉬는 프로파일은 '다음 동기화'에 넣지 않는다 — 그 차례는 이미 지난 시각이거나
        # '곧'이라, 넣으면 대기 줄이 오지 않을 동기화를 약속한다.
        nxt = _next_event(st, auto, [n for n in names if n not in resting], now)
        held = _holds(st, names) if "--dry-run" not in extra else []
        if held:
            nxt += f" | 삭제 보류 {len(held)}개: y/N"
        _print_idle(f"[{stamp}] 대기 중{nxt}")
    else:
        _end_idle()
        print(f"[{stamp}] {d.why}")

    advance_day(st, d, auto, now)

    for name in d.names:
        if _skipped_by_config_error(st, name):
            print(f"  - {name}: 설정 문제로 쉬는 중(config가 바뀌면 자동 재개)")
            continue
        print(f"  - {name} 동기화 중...")
        _adopt_refusals(st)
        rc = _run_child(name, _child_auto(st, name, auto), extra)
        report = _read_report(name)
        kind, msg = _classify(rc, report)
        # 보류 시각은 그 실행이 **끝난** 때다. 틱 시작 시각을 쓰면, 스윕에서 앞 프로파일이
        # 도는 사이 그 폴더를 손으로 동기화한 기록(last_sync_at)이 '보류 뒤에 풀렸다'로
        # 잘못 읽혀 방금 세운 보류가 다음 틱에 지워진다(검토 재현).
        ended = _now()
        hold = _update_bulk_hold(st, name, report, ended, extra)
        if hold:
            msg = f"보류 — 대량 삭제({hold['why']}). 이 폴더는 처리할 때까지 동기화되지 않습니다"
        print(f"    {name}: {msg}")
        # 주기를 먼저 고친다 — 알림 블록이 적는 '다시 확인' 시각이 고친 주기로 계산돼야 한다.
        interval = float(auto["min_interval_sec"])
        seen = _last_sync_or(name, last_sync.get(name))
        _apply_backoff(st, name, kind, report, at=ended, interval=interval, seen=seen,
                       quiet=bool(hold))
        if hold:
            when = _due_at(st, name, seen, interval, ended)
            _print_bulk_banner([(name, hold)], recheck={name: when}, now=ended)
        _note_outcome(st, name, kind, msg, report, now)
        waiting = _update_delete_hold(st, name, report, ended, extra)
        if waiting:
            _print_delete_banner(st, name, auto)

    st.last_tick = now.isoformat(timespec="seconds")
    _save(st)
    _write_status(st, auto, names, now)


def run_once(*, only: list[str] | None = None, extra: list[str] | None = None) -> int:
    """`--auto now` — 판정을 무시하고 대상 전부를 한 바퀴 돈다(진단용)."""
    from .launcher import disable_quickedit
    disable_quickedit()
    # run_loop과 같은 이유 + 하나 더: 자식이 부모의 stdout 핸들을 물려받으므로,
    # 부모 출력이 버퍼에 남아 있으면 자식 출력이 **먼저** 찍혀 순서가 뒤집힌다
    # (파이프로 캡처할 때 실제로 그렇게 나온다).
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError, OSError):
        pass
    auto = load_auto()
    names = auto_profiles(only)
    if not names:
        print("자동 대상 프로파일이 없습니다 — synchere.bat --auto on 으로 켜세요.")
        return 2
    st = AutoState()
    print(f"== 자동 동기화 1회 (dsync {__version__})")
    print(f"   프로그램 폴더: {_REPO}")
    now = _now()
    for name in names:
        print(f"  - {name} 동기화 중...")
        _adopt_refusals(st)
        rc = _run_child(name, _child_auto(st, name, auto), extra or [])
        report = _read_report(name)
        _kind, msg = _classify(rc, report)
        print(f"    {name}: {msg}")
        ended = _now()
        # 실패도 시도다 — 연속 실패 회수를 올리는 곳에서 시도 시각도 함께 남긴다. 둘이
        # 갈라지면 '연속 3회'인데 기준점은 옛 시도라 주기가 덜 늘어난 것처럼 돈다.
        _apply_backoff(st, name, _kind, report, at=ended,
                       interval=float(auto["min_interval_sec"]),
                       seen=_last_sync_or(name, None))
        _note_outcome(st, name, _kind, msg, report, now)
        _update_bulk_hold(st, name, report, ended, extra or [])
        _update_delete_hold(st, name, report, ended, extra or [])
    # last_tick은 쓰지 않는다 — 이건 틱이 아니라 진단용 1회 실행이다. 여기서
    # 시각을 남기면 루프가 '방금 틱이 있었다'고 보고 기동 스윕을 건너뛴다.
    # 다음 실행 시각 판단은 상태 DB의 last_sync_at(과 연속 실패 중이면 위에서 남긴
    # last_attempt)이 하므로 잃는 정보도 없다.
    _save(st)
    _write_status(st, auto, names, now)
    # 손으로 띄운 1회 실행이라 사람이 화면 앞에 있다. 루프처럼 대기 중에 키를 볼 수
    # 없으니 한 번만 묻는다 — 답이 없으면(예약 실행 등) 시간이 지나 그냥 끝난다.
    held = _holds(st, names)
    if held and "--dry-run" not in (extra or []):
        bulk = [(n, _bulk_hold(st, n)) for n in held if _bulk_hold(st, n)]
        if bulk:
            _print_bulk_banner(bulk, key_hint=False)
        for n in held:
            if not _bulk_hold(st, n):
                print(f"    {n}: 삭제 {_delete_hold(st, n).get('count')}건이 확인을 기다립니다"
                      "(지우지 않았습니다).")
        try:
            said = keys.ask("  지금 계획을 보고 처리할까요? [y/N]: ", timeout=OFFER_OPEN_TIMEOUT)
        except KeyboardInterrupt:
            said = "cancel"
        if said == "yes":
            _handle_bulk_holds(st, auto, names, extra or [])
        elif said in ("no", "cancel"):
            # 루프 창의 같은 질문과 같은 답이다 — 적지 않으면 일부를 되살린 뒤 남은 것이
            # 임계 이하가 됐을 때 다음 차례가 묻지 않고 지운다(재검토에서 재현).
            for n in _holds(st, names):
                _note_no(st, n)
            _save(st)
            print("    지우지 않고 둡니다 — 답이 바뀔 때까지 지우지 않습니다.")
    return 0


def run_loop(*, only: list[str] | None = None, extra: list[str] | None = None) -> int:
    """`--auto loop` — 창 안에서 도는 본체. Ctrl+C 또는 창 닫기로 끝난다."""
    from .launcher import disable_quickedit

    quickedit = disable_quickedit()
    # 매 틱의 시각 출력이 '멈춘 창'을 알아보는 유일한 신호다. 파이프·파일로
    # 리다이렉트하면 기본이 블록 버퍼링이라 몇 KB가 찰 때까지 아무것도 안 보인다 —
    # 진단하려고 리다이렉트한 사람이 정확히 그 신호를 잃는다.
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError, OSError):
        pass
    auto = load_auto()
    tick_sec = max(30, int(auto["tick_sec"]))

    print("=" * 66)
    print(f" Dooray Sync 자동 동기화 (dsync {__version__})")
    print("=" * 66)
    # 어느 폴더로 도는지 반드시 보이게 한다 — 이 PC는 탐색 사슬이 git 작업
    # 트리를 고르므로, 개발 중인 코드가 하루 종일 실계정에 도는 사고가 실재한다.
    print(f" 프로그램 폴더 : {_REPO}")
    print(f" 설정          : {config_path()}")
    print(f" 상태          : {auto_dir()}")
    # 퇴근 스윕은 기동 시각에 따라 매일 달라진다 — 공식이 아니라 **오늘 몇 시인지**를
    # 보여 준다. 사람이 알고 싶은 것은 규칙이 아니라 시각이다. 첫 틱이 곧 돌므로
    # (tick_now) 그 틱이 기동이면 지금 켠 것으로 놓고 미리 보인다 — 상태 파일의 어제
    # 기동 시각을 그대로 보이면 아침마다 어제의 퇴근 시각이 오늘 것처럼 찍혔다.
    start_text, eod_text = day_summary(AutoState(), auto, _now(), tick_now=True)
    print(f" 기동          : {start_text}")
    print(f" 근무시간      : {auto['work_hours']:g}시간 → 퇴근 스윕 {eod_text}")
    print(f" 평시 주기     : {int(auto['min_interval_sec']) // 60}분 · 틱 {tick_sec}초")
    if not quickedit:
        print(" [주의] QuickEdit을 끄지 못했습니다 — 창 안을 클릭하면 동기화가")
        print("        멈출 수 있습니다. 멈추면 아무 키나 누르세요.")
    print(" 이 창을 닫으면 자동 동기화가 멈춥니다. 급한 파일은 폴더의")
    print(" synchere.bat 을 더블클릭하면 즉시 동기화됩니다.")
    print("=" * 66)
    print()

    st = AutoState()
    stop = False
    # 지난 실행이 남긴 대량 삭제 보류 — 창을 새로 띄웠어도 그 폴더는 여전히 멈춰 있다.
    try:
        start_names = auto_profiles(only)
        start_sync = _last_sync_map(start_names)
        _settle_bulk_holds(st, start_sync)
        _settle_delete_holds(st, start_sync)
        held = [n for n in _holds(st, start_names) if "--dry-run" not in (extra or [])]
        at = _now()
        # 첫 틱이 곧바로 다시 돌릴 폴더(기동 스윕·이미 차례)는 여기서 묻지 않는다 — 그
        # 실행이 끝나면 새 알림이 나오고, 그 알림이 앞서 눌린 키를 버린다. 여기서 물으면
        # 사람이 그 사이에 누른 답이 소리 없이 사라진다(2026-11-11 검토 재현).
        listed = [n for n in start_names if n in start_sync]
        first = decide(st, auto, listed, now=at, last_sync=start_sync,
                       resting=_resting(st, listed)) if held else None
        show = [n for n in held if first is not None and n not in first.names]
        bulk = [n for n in show if _bulk_hold(st, n)]
        if bulk:
            _print_bulk_banner(
                [(n, _bulk_hold(st, n)) for n in bulk],
                recheck={n: _due_at(st, n, start_sync.get(n),
                                    float(auto["min_interval_sec"]), at) for n in bulk},
                now=at)
        for n in show:
            if n not in bulk:
                _print_delete_banner(st, n, auto)
    except Exception as exc:   # noqa: BLE001 — 안내 실패가 루프를 막지 않는다
        print(f"    (삭제 보류 안내를 건너뜀 — {type(exc).__name__}: {exc})")

    def _on_signal(_sig, _frm) -> None:
        nonlocal stop
        # 삭제 보류를 묻는 중의 Ctrl+C 는 그 질문에 대한 '아니오'다 — 루프는 계속 돈다.
        if not _sigint_should_stop():
            return
        stop = True

    try:
        signal.signal(signal.SIGINT, _on_signal)
    except (ValueError, OSError):
        pass

    # KeyboardInterrupt는 루프 전체를 감싼다. 대부분의 시간을 대기로 보내므로
    # Ctrl+C는 십중팔구 sleep 중에 들어온다 — 거기서 안 잡으면 창 닫기가
    # 트레이스백으로 끝나고, 비개발자에게는 그것이 곧 '고장'으로 읽힌다.
    # (signal 핸들러가 있으면 그쪽이 먼저 받지만, 등록 실패한 환경도 있다.)
    try:
        while not stop:
            try:
                _tick(st, extra or [], only)
            except Exception as exc:   # noqa: BLE001 — 루프는 어떤 이유로도 죽지 않는다
                print(f"[{_now():%H:%M:%S}] 틱 실패 — {type(exc).__name__}: {exc}")
                print("    (다음 틱에 다시 시도합니다)")
            try:
                _idle_wait(st, tick_sec, should_stop=lambda: stop, only=only,
                           extra=extra or [])
            except Exception as exc:   # noqa: BLE001 — 대기가 실패해도 루프는 산다
                _end_idle()
                print(f"[{_now():%H:%M:%S}] 대기 중 오류 — {type(exc).__name__}: {exc}")
                for _ in range(tick_sec):
                    if stop:
                        break
                    time.sleep(1)
    except KeyboardInterrupt:
        pass

    _end_idle()
    print()
    print("자동 동기화를 멈췄습니다. 다시 켜려면 이 창을 닫고 다음 로그온을")
    print("기다리거나, synchere.bat --auto loop 를 실행하세요.")
    return 0
