"""자동 루프의 런타임 상태 — %LOCALAPPDATA%\\dooray-sync\\auto\\.

프로그램 폴더 밖이라 폴더 통째 교체(설치.bat 갱신)에 영향받지 않는다.
config(정책)와 분리한다 — 이쪽은 '지금 어디까지 했나'라서 사람이 편집할 일이 없다.
"""
from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Any

from ..config import _state_root  # noqa: PLC2701 — 상태 루트의 단일 정본
from ..util.paths import ext_path

__all__ = ["auto_dir", "state_path", "load_state", "save_state", "AutoState"]


def auto_dir() -> Path:
    """루프의 상태·로그 폴더. 만들지 않는다(호출측이 정한다)."""
    return _state_root() / "auto"


def state_path() -> Path:
    return auto_dir() / "state.json"


def load_state() -> dict[str, Any]:
    """없거나 깨졌으면 빈 상태. 상태 파일 하나 때문에 루프가 안 도는 일은 없다 —
    잃는 것은 '오늘 출근 시각' 정도이고 다음 틱이 다시 세운다."""
    try:
        with open(ext_path(state_path()), "rb") as f:
            data = json.loads(f.read().decode("utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_state(data: dict[str, Any]) -> None:
    """임시파일 → os.replace 원자 교체. 실패는 삼킨다(관측 수단이지 실행이 아니다)."""
    dest = state_path()
    try:
        os.makedirs(ext_path(dest.parent), exist_ok=True)
        tmp = dest.with_name(f"{dest.name}.{uuid.uuid4().hex}.tmp")
        with open(ext_path(tmp), "w", encoding="utf-8", newline="\n") as f:
            json.dump(data, f, ensure_ascii=False, indent=1, default=str)
            f.flush()
            os.fsync(f.fileno())
        os.replace(ext_path(tmp), ext_path(dest))
    except OSError:
        pass


class AutoState:
    """state.json의 얇은 래퍼. 키를 문자열로 흩뿌리지 않기 위한 것뿐이다."""

    def __init__(self, data: dict[str, Any] | None = None) -> None:
        # `data`가 진짜 없을 때만(=None) 디스크를 읽는다. `if data`(진리값)로
        # 판정하면 빈 dict({})가 falsy라 "명시적으로 빈 상태로 시작"과
        # "인자 생략 = 디스크에서 읽어라"를 구분하지 못한다. 실측 2026-08-18:
        # 테스트가 AutoState({})로 빈 상태를 요청했는데 이 PC에서 실제로 도는
        # 루프의 진짜 state.json을 몰래 읽어, 날짜가 지나며 값이 쌓이자
        # 결정론적이어야 할 판정 테스트가 실제 기기 상태에 따라 흔들렸다.
        self.data: dict[str, Any] = load_state() if data is None else dict(data)
        # 이 창이 거둔 '아니오' {프로파일: 거둔 값}. 저장하지 않는다 — 다른 창이 디스크에
        # 적어 둔 답을 가져올 때, 방금 거둔 것과 새로 적힌 것을 가르는 데만 쓴다.
        self.lifted: dict[str, str] = {}

    # ---------- 하루 경계 ----------
    @property
    def last_tick(self) -> str:
        return str(self.data.get("last_tick") or "")

    @last_tick.setter
    def last_tick(self, value: str) -> None:
        self.data["last_tick"] = value

    @property
    def day_start(self) -> str:
        """마지막으로 '출근'(기동)으로 판정된 시각(ISO). 퇴근 스윕 시각의 기준.

        **오늘이 아닐 수 있다.** 밤새 켜 둔 PC에는 기동 틱이 없어 며칠 전 값이 남는다 —
        근무일은 여기서 24시간씩 넘어간다(day.py). 이 값을 그대로 '오늘'로 읽지 말 것.
        """
        return str(self.data.get("day_start") or "")

    @day_start.setter
    def day_start(self, value: str) -> None:
        self.data["day_start"] = value

    @property
    def last_eod_date(self) -> str:
        """마지막으로 마친 퇴근 스윕의 **예정 시각이 속한 날짜**(YYYY-MM-DD).

        근무일마다 1회를 보장한다. 실행한 순간의 날짜가 아니다 — 그렇게 판정하면
        밤새 켜 둔 PC가 자정에 어제의 스윕을 다시 돌린다(2026-11-11 실측, day.py).
        """
        return str(self.data.get("last_eod_date") or "")

    @last_eod_date.setter
    def last_eod_date(self, value: str) -> None:
        self.data["last_eod_date"] = value

    # ---------- 프로파일별 ----------
    def profile(self, name: str) -> dict[str, Any]:
        profiles = self.data.setdefault("profiles", {})
        if not isinstance(profiles, dict):
            profiles = {}
            self.data["profiles"] = profiles
        entry = profiles.setdefault(name, {})
        return entry if isinstance(entry, dict) else profiles.setdefault(name, {})

    def marker_absent_streak(self, name: str) -> int:
        """마커가 연속으로 안 보인 틱 수. 히스테리시스의 상태 전부."""
        try:
            return int(self.profile(name).get("marker_absent", 0))
        except (TypeError, ValueError):
            return 0

    def bump_marker_absent(self, name: str, absent: bool) -> int:
        entry = self.profile(name)
        streak = self.marker_absent_streak(name) + 1 if absent else 0
        entry["marker_absent"] = streak
        return streak

    def fail_streak(self, name: str) -> int:
        """연속 실패 횟수(OK 아닌 결과가 이어진 횟수). 깨진 값은 0 — 틱 판정이 이 값을
        읽으므로, 손으로 고친 state.json 하나 때문에 틱이 매번 죽으면 안 된다."""
        try:
            return max(0, int(self.profile(name).get("fail_streak") or 0))
        except (TypeError, ValueError):
            return 0

    def last_attempt(self, name: str) -> str:
        """자동 루프가 그 프로파일을 마지막으로 실행한 시각(ISO, 실행이 끝난 때).

        실패한 실행은 상태 DB 에 last_sync_at 을 남기지 않는다. 그래서 연속 실패의 주기는
        이 값부터 센다(runner._due_at). **기록자는 자동 루프(runner)뿐이다** — synchere.bat
        이나 CLI 자식이 함께 쓰면 서로의 갱신을 덮어쓴다."""
        return str(self.profile(name).get("last_attempt") or "")

    def set_last_attempt(self, name: str, value: str) -> None:
        self.profile(name)["last_attempt"] = value

    def backoff_mult(self, name: str) -> float:
        try:
            return max(1.0, min(8.0, float(self.profile(name).get("backoff_mult", 1.0))))
        except (TypeError, ValueError):
            return 1.0

    def set_backoff_mult(self, name: str, value: float) -> None:
        self.profile(name)["backoff_mult"] = max(1.0, min(8.0, float(value)))

    def save(self) -> None:
        save_state(self.data)
