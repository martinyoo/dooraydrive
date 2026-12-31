"""폴더 안 `synchere.bat`의 본체 — 배치파일이 놓인 폴더를 동기화한다.

배치파일은 자기 위치(%~dp0)를 `--root`로 넘긴다. 위치 해석은 두 방향이다:

  상향 — 이 폴더를 **품는** 프로파일이 있으면(local_root 자신 또는 그 하위)
         그 프로파일 하나를 동기화한다. 최장 접두 일치로 구현했다.
  하향 — 품는 프로파일이 없으면 이 폴더 **아래에 있는** 프로파일 전부를 차례로
         동기화한다(WORK처럼 여러 동기화 폴더를 거느린 상위 폴더용).

둘 다 아니면 **자동 등록**한다(2026-08-10 사용자 요구: 대상 폴더를 미리 정하지
않는다 — synchere.bat 실행이 곧 등록이다). 원격 경로는 추정하지 않고 유도한다:

  1) 형제 유도 — 같은 부모 아래 등록된 형제가 있으면 부모의 로컬↔원격 결합에서
     유도(예: 'WORK/spri 2025'가 등록돼 있으면 그 형제 폴더는 'WORK/…'로 붙는다).
  2) 원격 마커 발견 — 개인 드라이브를 깊이 제한 BFS로 훑어, 마커(synchere.bat)가
     있고 이름이 같은 원격 폴더에 결합(다른 PC에서 이미 동기화하던 폴더를 이어받기).
     동명이 여럿이면 자동 결합하지 않고 목록을 보여 준다(오결합 방지).
  3) 최상위 동명 폴더 — 마커는 없지만 드라이브 최상위에 이름이 같은 폴더가 있으면
     결합(웹에서 만들어 둔 폴더를 처음 내려받는 경우).
  4) 신규 — 드라이브 최상위에 같은 이름의 원격 폴더를 새로 만든다.

프로그램 폴더 안의 원본(템플릿)과 드라이브 루트는 등록을 거부한다. 설정 파일이
아직 없는 새 PC에서도 그대로 동작한다(첫 등록이 설정을 만든다).

sync 실행 여부는 config.toml의 **sync_mode**가 정한다(단일 정본 — 예전의 하드코딩
제외 표는 폐지). 'sync'만 실행하고, 나머지(push/pull/off/미설정)는 사유와 대안을
안내한다. 변경은 `python tools\\set_sync_mode.py`로.

**로컬 마커(프로파일 루트의 synchere.bat)는 등록/해제 스위치다**(2026-08-07 사용자
요구: 복사해 실행하면 등록, 지우면 동기화 대상에서 해제). 정본은 여전히 config다 —
마커는 실행 시점의 판단 근거가 아니라, 관찰될 때 config를 고쳐 쓰는 입력이다.
규칙은 `reconcile_markers` 한 곳에 있다(SYNC.ps1 -Sync도 --check-markers로 호출):

  - sync_mode='sync'인데 루트에 마커 없음 → 자동 해제(off + [synchere-off] 태그).
    프로파일·기준선 DB는 남긴다(soft-delete) — 일시적 부재(GDrive 재동기화·백신
    격리)가 등록 정보를 파괴하지 못하게 하고, 재등록을 더블클릭 한 번으로 만든다.
  - off + [synchere-off] 태그인데 마커 있음(재복사 후 실행) → 자동 재등록(sync 복귀).
  - push/pull/태그 없는 off는 **사람의 결정이므로 절대 자동 전환하지 않는다**
    (더블클릭 한 번이 workenv의 1GB 수신 회피나 writing의 안전 보류를 뒤집으면 안 됨).

성공적으로 동기화한 프로파일의 원격 루트에는 **마커(synchere.bat)를 자동 유지**한다
— 원격 마커는 발견(discovery) 힌트일 뿐이며 sync 엔진에는 보이지 않는다(양축
ALWAYS_EXCLUDE). 해제 시에도 원격 마커는 지우지 않는다(삭제 무전파 + 다른 PC의
발견 힌트 — 정리는 tools/trash_toolfile.py 수동). dry-run에서는 아무것도 쓰지 않는다.

동기화가 충돌을 남기면 그 자리에서 이어 처리할 수 있다 — 프로파일 루프가 전부
끝난 뒤 건수를 모아 보여 주고, **동의할 때만**(기본값 아니오) 같은 창에서
`dsync resolve`를 띄운다. 자세한 사유는 `_offer_resolve` 위 주석 참조.

실행:  python tools\\sync_here.py [--root <폴더>] [dsync sync 추가 인자...]
       python tools\\sync_here.py --check-markers [--dry-run]   (정합만, sync 없음)
       python tools\\sync_here.py --resolve                     (충돌 해결만, sync 없음)
"""
from __future__ import annotations

import datetime
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path

# pythonw(콘솔 없음)에서는 sys.stdout/stderr가 None이라 맨 reconfigure가
# AttributeError로 죽는다(2026-08-16 실측) — cli/main.py:30-34와 같은 방어.
# 무인 러너(M3)가 이 모듈의 함수를 임포트해 쓰므로 임포트 시점에 죽으면 안 된다.
for _stream_name in ("stdout", "stderr"):
    try:
        getattr(sys, _stream_name).reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError, OSError):
        pass
REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from dooray_sync.config import config_path      # noqa: E402
from dooray_sync.util.paths import ext_path, to_nfc   # noqa: E402

MARKER = "synchere.bat"
# 자동 해제를 사람의 결정(off)과 구분하는 태그 — sync_note 맨 앞에 붙는다.
# 재등록 자동 복귀는 이 태그가 있는 off에만 적용된다.
AUTO_OFF_PREFIX = "[synchere-off]"


def _child_env() -> dict[str, str]:
    """자식(python -m dooray_sync...)이 패키지를 찾도록 PYTHONPATH로 주입한다.

    예전에는 cwd=REPO로 해결했는데, Windows에서 어떤 프로세스의 CWD인 폴더는
    rename이 안 된다 — 설치.bat 갱신 모드(fca71ed)의 폴더 통째 교체가 동기화
    도중이면 :refresh_locked로 막힌다(2026-08-16 실측, 설계 I-A8). CWD는 부모
    것(사용자 폴더)을 물려받고 모듈 탐색만 환경변수로 해결한다. 자식 명령의
    -P(sys.path[0] 미주입, Python 3.11+)와 짝이다 — 사용자 데이터 폴더에 우연히
    있는 동명 모듈이 CWD 경유로 끼어드는 것을 막는다.
    """
    env = dict(os.environ)
    prev = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(REPO) + (os.pathsep + prev if prev else "")
    return env


def _norm(p: str | Path) -> str:
    """비교용 절대경로 키: 절대화 + NFC + casefold. 끝 구분자 제거."""
    s = os.path.abspath(str(p))
    return to_nfc(s).casefold().rstrip("\\/")


def _under(child: str, parent: str) -> bool:
    return child == parent or child.startswith(parent + "\\") or child.startswith(parent + "/")


def _load_profiles() -> dict[str, dict]:
    """{프로파일명: {root, mode(None=미설정), note}}. 설정이 없으면 빈 dict."""
    cp = config_path()
    if not os.path.exists(cp):
        return {}
    with open(cp, "rb") as f:
        doc = tomllib.load(f)
    out: dict[str, dict] = {}
    for name, body in (doc.get("profile") or {}).items():
        body = body or {}
        root = str(body.get("local_root") or "").strip()
        if not root:
            continue
        # 키 없음 = 기본 'sync' — load_config의 기본값과 정렬(2026-08-07 사용자 피드백:
        # sync_mode 도입 전에 만들어진 config에서 전부 '미설정 제외'가 떠 혼란).
        # 정책은 PC별 config 소관이므로 기본 sync가 각 PC에서 올바른 해석이다.
        mode = str(body.get("sync_mode") or "sync").strip().lower()
        out[name] = {
            "root": root,
            "mode": mode,
            "note": str(body.get("sync_note") or "").strip(),
            "remote": str(body.get("remote_path") or "").strip(),
            "drive_id": str(body.get("drive_id") or "").strip(),
            "base_url": str(body.get("base_url") or "").strip(),
        }
    return out


def _marker_state(root: str) -> bool | None:
    """루트의 로컬 마커 상태: True(있음) / False(없음) / None(판단 불가).

    os.path.exists는 권한 거부·잠금(백신 스캔 순간)도 False로 뭉갠다 — config.py
    _read_doc이 실측으로 배운 것과 같은 함정이라, 판정 불가를 '삭제 의도'로
    기록하지 않도록 3상으로 구분한다. 루트 폴더 자체가 없으면 False다(존재하지
    않는 폴더를 동기화 대상으로 계속 두는 쪽이 더 위험 — 회귀 테스트 근거)."""
    try:
        os.stat(ext_path(os.path.join(os.path.abspath(str(root)), MARKER)))
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return None


def _ensure_local_marker(root: str) -> None:
    """등록 직후 루트에 로컬 마커를 놓는다 — '등록 = 마커 ON'이 불변식이라,
    --root 직접 호출처럼 마커 없이 등록된 경우 다음 정합이 도로 해제해 버린다.
    실패해도 경고만(등록·동기화 결과에 영향 금지)."""
    try:
        dst = ext_path(os.path.join(os.path.abspath(str(root)), MARKER))
        if not os.path.exists(dst):
            import shutil
            shutil.copyfile(ext_path(REPO / MARKER), dst)
            print(f"       (로컬 마커 배치: {os.path.join(str(root), MARKER)})")
    except OSError as exc:
        print(f"       (로컬 마커 배치 실패 — 무시함: {type(exc).__name__}: {exc})")


def _set_mode(name: str, mode: str, note: str) -> bool:
    """config에 sync_mode/sync_note 기록 — set_sync_mode.py와 같은 왕복(단일 작성자).
    실패는 삼키고 보고만 한다(호출측이 fail-closed 처리)."""
    try:
        from dooray_sync.config import load_config, save_config
        p = load_config(name)
        p.sync_mode = mode
        p.sync_note = note
        save_config(p)
    except Exception as exc:  # noqa: BLE001 — 정합은 sync 본체를 죽이면 안 된다
        print(f"       (config 기록 실패 — {type(exc).__name__}: {exc})")
        return False
    if mode != "sync":
        # sync 가 아니면 자동 루프가 돌지 않는다 — 그 폴더의 통지를 지울 성공 실행이
        # 다시 오지 않으므로 지금 지운다(dooray_sync/auto/notify.py docstring).
        _clear_auto_notices(name)
    return True


def reconcile_markers(
    profiles: dict[str, dict], *, dry_run: bool = False,
    state_override: dict[str, bool | None] | None = None,
    allow_reenable: bool = True,
    max_disable: int | None = None,
) -> tuple[list[tuple[str, str]], list[str]]:
    """로컬 마커 ↔ config 정합. 마커 = 등록/해제 스위치(모듈 docstring의 규칙).

    profiles의 mode/note를 제자리 갱신하고 (변경 목록[(이름, 새 mode)], 기록 실패
    이름 목록)을 돌려준다. dry_run이면 config를 쓰지 않는다 — 해제는 미리보기의
    일관성을 위해 메모리에서만 제외하고, 재등록은 하지 않는다(기록 없이 sync를
    돌리면 CLI 게이트가 off를 보고 거부하므로 예고만 한다).

    무인 실행(M3)이 쓰는 세 파라미터 — 사람 경로의 기본값은 오늘과 동일하다:

    state_override
        마커 관측 결과를 호출측이 주입한다. 러너는 여기에 히스테리시스를 건다 —
        연속 부재가 누적되기 전에는 None(판단 불가)을 넣어, GDrive 재동기화나
        백신 격리로 마커가 잠깐 사라진 것을 '해제 의도'로 읽지 않게 한다.
        판단 불가는 이미 config를 안 바꾸는 경로라 새 상태를 만들지 않는다.
    allow_reenable
        False면 자동 재등록을 하지 않는다(I-A3: 무인은 sync_mode를 올리지 않는다).
        재등록 분기는 직전 모드를 복원하지 않고 **무조건 sync로** 보내므로, 사람이
        내린 결정을 무인 실행이 뒤집는 경로가 된다.
    max_disable
        한 번에 해제할 수 있는 최대 개수(I-A4). 2개 이상이 동시에 조건을 만족하면
        개별 삭제가 아니라 **공통 상위(드라이브 마운트)의 장애**로 보는 편이 맞다 —
        GDrive 장애 한 번에 프로파일 정책이 통째로 소실되는 것을 막는다.
    """
    today = datetime.date.today().isoformat()
    changed: list[tuple[str, str]] = []
    failed: list[str] = []
    overrides = state_override or {}

    if max_disable is not None:
        pending = [
            n for n, i in profiles.items()
            if i["mode"] == "sync"
            and (overrides[n] if n in overrides else _marker_state(i["root"])) is False
        ]
        if len(pending) > max_disable:
            print(f"[보류] 마커가 사라진 프로파일이 {len(pending)}개입니다 "
                  f"({', '.join(pending)}) — 개별 해제가 아니라 상위 폴더·드라이브 "
                  f"장애일 가능성이 큽니다. 아무것도 해제하지 않습니다.")
            return changed, failed

    for name, info in profiles.items():
        state = overrides[name] if name in overrides else _marker_state(info["root"])
        if state is None:
            # 판단 불가(권한·잠금)는 해제 근거가 아니다 — config를 바꾸지 않는다.
            print(f"[보류] '{name}' — 마커 상태를 확인할 수 없습니다(권한·잠금). "
                  f"config를 바꾸지 않습니다: {info['root']}")
            continue
        if info["mode"] == "sync" and not state:
            # 주의: 이 note는 SYNC.ps1이 cp949 파이프로 되읽는다 — em dash(—) 등
            # cp949 비인코딩 문자를 넣지 말 것(전역 CLAUDE.md 인코딩 교훈).
            note = (f"{AUTO_OFF_PREFIX} {today} 로컬 {MARKER} 없음 - "
                    f"재등록: 폴더에 {MARKER} 복사 후 실행")
            if dry_run:
                print(f"[해제 예정] '{name}' — 루트에 {MARKER} 없음 "
                      f"(dry-run: 기록 안 함, 이번 미리보기에서도 제외)")
                print(f"       {info['root']}")
                changed.append((name, "off"))
            else:
                print(f"[해제] '{name}' — 루트에 {MARKER} 없음")
                print(f"       {info['root']}")
                if _set_mode(name, "off", note):
                    print(f"       sync_mode=off 기록됨. 재등록: 위 폴더에 {MARKER} "
                          f"복사 후 실행 (기준선 DB는 보존됨)")
                    print(f"       영구 해제로 굳히려면: python tools\\set_sync_mode.py "
                          f"{name} off  (마커가 되살아나도 재등록 안 됨)")
                    changed.append((name, "off"))
                else:
                    print("       기록 실패 — 이번 실행에서는 제외하지만 config에는 "
                          "아직 sync로 남아 있습니다. 다시 실행하면 재시도됩니다.")
                    failed.append(name)
            # 기록 실패·dry-run이어도 이번 실행에서는 제외한다(fail-closed).
            info["mode"], info["note"] = "off", note
            info["_reconcile_reported"] = True
        elif (info["mode"] == "off" and state
              and info["note"].startswith(AUTO_OFF_PREFIX)):
            if not allow_reenable:
                # 무인 경로(I-A3). 재등록은 사람이 그 폴더에서 실행할 때만 —
                # 이 분기는 직전 모드를 복원하지 않고 무조건 sync로 보낸다.
                print(f"[대기] '{name}' — {MARKER}가 돌아왔지만 자동 재등록은 하지 "
                      f"않습니다. 그 폴더에서 synchere.bat을 한 번 실행하세요.")
                info["_reconcile_reported"] = True
                continue
            if dry_run:
                print(f"[재등록 예정] '{name}' — {MARKER} 재확인 (dry-run: 기록 안 함. "
                      f"--dry-run 없이 실행하면 sync가 재개됩니다)")
                info["_pending_reenable"] = True
                info["_reconcile_reported"] = True
                continue
            if _set_mode(name, "sync", f"{today} {MARKER} 재확인으로 자동 재등록"):
                print(f"[재등록] '{name}' — {MARKER} 재확인 → sync_mode=sync")
                info["mode"], info["note"] = "sync", ""
                changed.append((name, "sync"))
            else:
                print(f"[재등록 실패] '{name}' — config 기록 불가, off 유지")
                info["_reconcile_reported"] = True
                failed.append(name)
        # 그 외(push/pull/태그 없는 off, sync+마커 있음)는 사람의 결정 — 손대지 않음
    return changed, failed


# 원격에서 동명 폴더를 찾는 최대 깊이. 실제 동기화 루트는 깊이 1~2다
# ('WORK/SW통계'=2, '근무환경'=1). 3으로 올리면 안 된다 — 아래 비용 구조 때문이다.
#
# 이름은 부모를 조회해야 보이므로, 깊이 N까지 찾으려면 깊이 0~N-1의 폴더를 전부
# 조회해야 한다. 실측(2026-08-10, 이 계정): 깊이 0=1건, 깊이 1=6건(~6초),
# 깊이 2=124건(~60~120초). 즉 N=2는 ~7회 호출로 끝나지만 N=3은 분 단위가 되어
# 더블클릭 한 번의 대기로는 쓸 수 없다(실측: 5분 초과로 중단).
#
# 마커 확인은 **이름이 일치하는 후보만** 추가 조회한다. 예전 구현은 순회하는 모든
# 폴더의 마커를 확인해 조회 수가 폴더 수와 같아졌다 — 그것이 위 폭발의 원인이었다.
DISCOVER_DEPTH = 2


def _new_profile_name(leaf: str, profiles: dict[str, dict]) -> str:
    """폴더 이름에서 프로파일명 생성. config의 _PROFILE_NAME_RE(`[A-Za-z0-9._-]+`)를
    반드시 만족해야 한다 — 어기면 init이 ValueError로 죽는다.

    **str.isalnum()을 쓰면 안 된다**: 한글도 True라 'SW통계'가 그대로 통과해
    등록이 실패했다(2026-08-10 실측). 한국어 폴더명이 기본인 환경이라 이 경로가
    사실상 항상 걸린다. ASCII만 남기고, 남는 게 없으면 'folder'로 떨어진다.
    """
    pname = "".join(
        c for c in leaf
        if (c.isascii() and c.isalnum()) or c in "._-"
    ).strip("._-")
    if not pname or pname in (".", ".."):
        pname = "folder"
    # config_exists도 본다 — _load_profiles는 local_root 없는 항목을 걸러내므로
    # 그런 항목과 이름이 겹치면 init이 '이미 있습니다'로 거부한다.
    from dooray_sync.config import config_exists
    base_name, n = pname, 1
    while pname in profiles or config_exists(pname):
        n += 1
        pname = f"{base_name}{n}"
    return pname


def _derive_from_sibling(abs_root: str, profiles: dict[str, dict]) -> tuple | None:
    """형제 유도: 같은 부모 아래 등록된 형제가 있으면 (drive_id, 원격경로, create=True).

    부모의 로컬↔원격 결합이 이미 확정돼 있으므로 이 폴더의 원격 경로는 추정이
    아니라 유도다. 없으면 None(다음 단계인 드라이브 유도로 넘어간다).
    """
    parent_key = _norm(os.path.dirname(abs_root))
    leaf = to_nfc(os.path.basename(abs_root))
    for _n, info in profiles.items():
        if info["remote"] and _norm(os.path.dirname(info["root"])) == parent_key:
            remote_parent = info["remote"].replace("\\", "/").rstrip("/").rpartition("/")[0]
            candidate = f"{remote_parent}/{leaf}" if remote_parent else leaf
            return (info["drive_id"], candidate, True)
    return None


def _derive_from_drive(leaf: str, profiles: dict[str, dict]) -> tuple[tuple | None, str, list[str]]:
    """드라이브 유도: (binding, how, why). binding=(drive_id, 원격경로, create여부).

    binding이 None이면 why에 사용자 안내 줄들이 온다(호출측이 출력 후 2로 종료).
    토큰 없음·통신 오류는 예외로 던진다 — 호출측이 구분해 처리한다.
    """
    from dooray_sync.api.client import DoorayClient
    from dooray_sync.api.drive import DriveAPI
    from dooray_sync.auth import get_token
    from dooray_sync.config import Profile
    from dooray_sync.util.paths import path_key

    base_url = next(
        (p["base_url"] for p in profiles.values() if p.get("base_url")),
        Profile().base_url)
    want = path_key(leaf)

    with DoorayClient(base_url, get_token()) as client:
        api = DriveAPI(client)
        drives = api.list_drives()  # type=private — 개인 드라이브만 자동 결합 대상
        if not drives:
            return None, "", [
                "접근 가능한 개인 드라이브가 없습니다. 토큰 권한과 IP ACL 설정을 확인하세요."]
        if len(drives) > 1:
            return None, "", [
                "개인 드라이브가 여러 개라 자동 결합하지 않습니다. 직접 지정하세요:",
                '  dsync init -p <이름> --drive-id <드라이브id> '
                '--local-root "<로컬>" --remote-path "<원격/경로>"']
        drive_id = str(drives[0].get("id") or "")
        root_id = api.find_root_folder(drive_id)

        # 1단계: 이름 탐색. 깊이 0~DISCOVER_DEPTH-1의 폴더만 조회한다(자식 이름은
        # 부모 조회로 얻는다). 여기서 마커를 확인하지 않는 것이 핵심이다 — 확인하면
        # 조회 수가 폴더 수와 같아져 분 단위가 된다(상수 주석의 실측).
        print("원격에서 같은 이름의 폴더를 찾는 중입니다...")
        cand: list[tuple[str, str]] = []   # 이름이 일치하는 (folder_id, 원격경로)
        root_names: dict[str, str] = {}    # path_key → 실제 표기 (최상위 폴더)
        queue: list[tuple[str, str, int]] = [(root_id, "", 0)]
        while queue:
            fid, path, d = queue.pop(0)
            for c in api.iter_children(drive_id, fid):
                if not c.is_dir:
                    continue
                cname = to_nfc(c.name)
                cpath = f"{path}/{cname}" if path else cname
                if d == 0:
                    root_names.setdefault(path_key(cname), cname)
                if path_key(cname) == want:
                    cand.append((c.id, cpath))
                if d + 1 < DISCOVER_DEPTH:
                    queue.append((c.id, cpath, d + 1))

        # 2단계: 후보에서만 마커를 확인한다(보통 0~2건).
        matches = [
            cpath for cid, cpath in cand
            if api.find_child_by_name(drive_id, cid, MARKER) is not None
        ]

    if len(matches) == 1:
        return (drive_id, matches[0], False), "원격 마커 발견 — 기존 동기화 폴더를 이어받습니다", []
    if len(matches) > 1:
        return None, "", (
            ["같은 이름의 동기화 폴더(마커)가 원격에 여러 개 있어 자동 결합하지 않습니다:"]
            + [f"  {m}" for m in matches]
            + ["원격 경로를 직접 지정하세요:",
               f'  dsync init -p <이름> --drive-id {drive_id} '
               '--local-root "<로컬>" --remote-path "<원격/경로>"'])
    hit = root_names.get(want)
    if hit is not None:
        return (drive_id, hit, False), "드라이브 최상위의 같은 이름 폴더에 결합합니다", []
    return (drive_id, leaf, True), "원격에 같은 이름이 없어 드라이브 최상위에 새로 만듭니다", []


def _register_and_sync(abs_root: str, profiles: dict[str, dict],
                       drive_id: str, remote: str, create: bool,
                       how: str, extra: list[str]) -> int:
    """유도된 결합으로 등록(dsync init)하고 이어서 동기화한다. 공통 마무리 경로."""
    leaf = to_nfc(os.path.basename(abs_root))
    pname = _new_profile_name(leaf, profiles)
    print("미등록 폴더입니다 — 동기화 대상으로 등록합니다:")
    print(f"  로컬  {abs_root}")
    print(f"  원격  {remote}   (프로파일 '{pname}')")
    print(f"  근거  {how}")
    print()
    if "--dry-run" in extra:
        print("dry-run — 등록·동기화 없이 계획만 보였습니다. 실행하면 위대로 등록 후 동기화합니다.")
        return 0
    cmd = [sys.executable, "-P", "-m", "dooray_sync.cli.main", "init", "-p", pname,
           "--drive-id", drive_id, "--local-root", abs_root, "--remote-path", remote]
    if create:
        cmd.append("--create-remote")
    rc = subprocess.call(cmd, env=_child_env())
    if rc != 0:
        print(f"등록 실패(종료코드 {rc}) — 직접 확인이 필요합니다.")
        # 자식의 원시 종료코드를 그대로 흘리면 배치(synchere.bat:72-83)의 재시도
        # 규약(1=키 입력 재시도, 2=안내 후 종료)이 깨진다 — 2만 보존, 나머지는 1.
        return 2 if rc == 2 else 1
    _ensure_local_marker(abs_root)
    print()
    rc = _run_sync(pname, abs_root, extra)
    # 자동 등록 직후의 첫 동기화가 바로 대량 충돌이 나는 지점이다 — main()의
    # 결선만으로는 이 경로가 빠지므로 여기서도 부른다.
    _offer_resolve(extra)
    return rc


def _explain_skip(name: str, info: dict) -> None:
    mode, note = info["mode"], info["note"]
    if mode == "off" and note.startswith(AUTO_OFF_PREFIX):
        print(f"[제외] 프로파일 '{name}' — {MARKER} 삭제로 자동 해제됨 ({note})")
        print(f"       재등록: {info['root']} 에 {MARKER} 복사 후 실행")
        print(f"       영구 해제로 굳히려면: python tools\\set_sync_mode.py {name} off")
        return
    print(f"[제외] 프로파일 '{name}' — sync_mode={mode}"
          + (f" ({note})" if note else ""))
    if mode in ("push", "pull"):
        print(f"       수동 실행: dsync {mode} -p {name}")
    else:
        print(f"       수동 운용: dsync push -p {name} / dsync pull -p {name}")
    print(f"       전환: python tools\\set_sync_mode.py {name} sync")


def _offer_subfolder(root: str | Path, targets: list[tuple[str, dict]],
                     profiles: dict[str, dict], extra: list[str]) -> str | int | None:
    """꺼진 프로파일 안의 하위 폴더에서 실행했으면, 이 폴더만 따로 등록할지 묻는다.

    예전에는 바깥 프로파일의 [제외] 안내 — "재등록: <바깥 폴더>에 synchere.bat 복사
    후 실행" — 만 찍고 끝났다. 하위 폴더만 동기화하려고 바깥을 끈 사람에게는
    **정반대** 안내였고, 남은 길은 `dsync init` 을 직접 치는 것뿐이었다(2026-11-19,
    WORK 를 끄고 spri 2026·2027 만 켜려던 사용자. AGENTS.md §화면이 명령을 시키면).

    반환: None — 해당 없음이거나 거절(호출측은 예전 흐름대로 간다)
          str  — 새로 등록한 프로파일 이름(호출측이 설정을 다시 읽어 이어서 동기화한다)
          int  — 등록 실패 종료코드

    묻는 조건 — 하나라도 어기면 묻지 않고 예전 흐름이다:
      - 바깥 프로파일이 하나이고 sync_mode='off'. push/pull 은 아직 그 폴더를 만지고
        있어서, 하위를 따로 등록하면 같은 파일을 두 프로파일이 만진다.
      - 실행한 폴더가 바깥 루트 자신이 아니라 그 **아래**다.
      - 실행한 폴더 아래에 다른 프로파일이 없다(새 등록이 그것을 품어 겹친다).
      - 바깥에 drive_id 가 있다. 원격 경로는 추정이 아니라 바깥의 결합에서 유도한다
        (형제 유도와 같은 근거) — 바깥 원격 경로 + 로컬 상대 경로.

    지키는 것: 기본값 '아니오'(빈 입력·EOF·Ctrl+C·죽은 스트림), 묻기 직전에 쌓인 키는
    버린다, --dry-run 은 계획만 보이고 묻지 않는다, --unattended 는 아예 끼지 않는다.
    등록 자체는 파일을 바꾸지 않고(이어지는 동기화는 양쪽에 다 있는 파일을 덮어쓰지
    않는다 — 기준선 없음은 보호), 되돌리기는 그 폴더의 synchere.bat 을 지우는 것이다.

    바깥이 [synchere-off](마커가 돌아오면 자동 재등록)이면 **사람의 off 로 굳힌다** —
    그대로 두면 바깥 폴더에 synchere.bat 이 되살아나는 순간 바깥이 다시 켜져 같은
    파일을 두 프로파일이 동기화한다. 이 변경도 질문 화면에 적고 동의를 받는다.
    """
    if len(targets) != 1 or "--unattended" in extra:
        return None
    cname, cinfo = targets[0]
    if cinfo.get("mode") != "off" or not cinfo.get("drive_id"):
        return None
    abs_root = os.path.abspath(str(root))
    base, ckey = _norm(abs_root), _norm(cinfo["root"])
    if base == ckey or not _under(base, ckey) or _under(base, _norm(REPO)):
        return None
    if any(n != cname and _under(_norm(i["root"]), base) for n, i in profiles.items()):
        return None

    rel = to_nfc(os.path.relpath(abs_root, cinfo["root"])).replace("\\", "/").strip("/")
    cremote = str(cinfo.get("remote") or "").replace("\\", "/").strip("/")
    remote = f"{cremote}/{rel}" if cremote else rel
    pname = _new_profile_name(to_nfc(os.path.basename(abs_root)), profiles)
    note = str(cinfo.get("note") or "")
    tagged = note.startswith(AUTO_OFF_PREFIX)

    # 바깥의 [제외] 안내("바깥에 synchere.bat 복사 후 실행")를 이 화면이 대신한다.
    cinfo["_explained"] = True
    if not cinfo.get("_reconcile_reported"):
        # 자동 해제 노트는 원문을 찍지 않는다 — 그 안에 "재등록: 폴더에 synchere.bat
        # 복사 후 실행"이 들어 있어, 이 화면이 없애려는 정반대 안내가 되살아난다.
        why = f"{MARKER} 삭제로 자동 해제됨" if tagged else note
        print(f"[제외] 프로파일 '{cname}' — 동기화가 꺼져 있습니다"
              + (f" ({why})" if why else ""))
    print(f"이 폴더는 '{cname}' 안의 하위 폴더입니다 — 이 폴더만 따로 동기화할 수 있습니다:")
    print(f"  로컬  {abs_root}")
    print(f"  원격  {remote}   (프로파일 '{pname}' — '{cname}'의 결합에서 유도)")
    if tagged:
        print(f"  '{cname}'은(는) 꺼진 채로 두고, 다시 켜지지 않게 영구 해제로 바꿉니다.")
        print(f"  (지금은 '{cname}' 폴더에 {MARKER}가 돌아오면 자동으로 다시 켜집니다 — "
              f"그러면 두 프로파일이 같은 파일을 동기화합니다)")
    else:
        print(f"  '{cname}'은(는) 꺼진 채로 둡니다.")
    print("  등록하면 이어서 이 폴더를 동기화합니다. 양쪽에 다 있는 파일은 덮어쓰지 않습니다.")
    if "--dry-run" in extra:
        print("  (dry-run — 등록하지 않습니다. --dry-run 없이 실행하면 등록할지 묻습니다)")
        return None
    if not _ask_fresh("이 폴더만 따로 등록할까요? [y/N]: "):
        print(f"등록하지 않았습니다. 다음에 이 폴더의 {MARKER} 을 실행하면 다시 묻습니다.")
        return None

    print()
    if tagged:
        today = datetime.date.today().isoformat()
        # cp949 로 되읽히는 노트다(reconcile_markers 주석) — em dash 금지.
        if not _set_mode(cname, "off",
                         f"{today} 하위 폴더 {pname} 를 따로 등록 - 겹치지 않게 수동 off"):
            print(f"'{cname}'을(를) 영구 해제로 바꾸지 못해 등록하지 않았습니다. "
                  f"다시 실행하면 재시도됩니다.")
            return 1
        print(f"[{cname}] 영구 해제로 바꿨습니다(sync_mode=off).")
    cmd = [sys.executable, "-P", "-m", "dooray_sync.cli.main", "init", "-p", pname,
           "--drive-id", str(cinfo["drive_id"]), "--local-root", abs_root,
           "--remote-path", remote, "--create-remote"]
    if cinfo.get("base_url"):
        cmd += ["--base-url", str(cinfo["base_url"])]
    rc = subprocess.call(cmd, env=_child_env())
    if rc != 0:
        print(f"등록 실패(종료코드 {rc}) — 직접 확인이 필요합니다.")
        # _register_and_sync 와 같은 규약 — 배치의 재시도 계약상 2만 보존, 나머지는 1.
        return 2 if rc == 2 else 1
    _ensure_local_marker(abs_root)
    print()
    return pname


def _ensure_marker(name: str) -> None:
    """성공한 sync 뒤 원격 루트에 마커가 없으면 올린다 — 실패해도 경고만."""
    try:
        from dooray_sync.api.client import DoorayClient
        from dooray_sync.api.drive import DriveAPI
        from dooray_sync.auth import get_token
        from dooray_sync.config import load_config
        from dooray_sync.core.remote import resolve_remote_root

        p = load_config(name)
        with DoorayClient(p.base_url, get_token()) as client:
            api = DriveAPI(client)
            root_id, _ = resolve_remote_root(api, p.drive_id, p.remote_path)
            if api.find_child_by_name(p.drive_id, root_id, MARKER) is None:
                api.upload_new(p.drive_id, root_id, MARKER, REPO / MARKER)
                print(f"       (원격 마커 복구: {p.remote_path}/{MARKER})")
    except Exception as exc:  # noqa: BLE001 — 마커는 힌트일 뿐, sync 결과에 영향 금지
        print(f"       (원격 마커 확인 실패 — 무시함: {type(exc).__name__}: {exc})")


def _run_sync(name: str, root: str, extra: list[str]) -> int:
    print(f"[프로파일 '{name}'] {root}")
    # 실패 사유를 화면에서 읽지 않고 --report-json의 outcome으로 판정한다.
    # 사용자가 직접 --report-json을 준 경우에는 건드리지 않는다(그쪽이 정본).
    report = ""
    if "--report-json" not in extra:
        try:
            import tempfile
            fd, report = tempfile.mkstemp(prefix="dsync-report-", suffix=".json")
            os.close(fd)
        except Exception:   # noqa: BLE001 — 보고서는 부수 기능이다
            report = ""
    tail = ["--report-json", report] if report else []
    cmd = [sys.executable, "-P", "-m", "dooray_sync.cli.main",
           "sync", "-p", name, *extra, *tail]
    rc = subprocess.call(cmd, env=_child_env())
    if rc == 0 and "--dry-run" not in extra:
        _ensure_marker(name)
        # 묻는 것은 여기가 아니다 — 건수만 적어 둔다(아래 _offer_resolve 주석 참조).
        _note_conflicts(name, root)
        _note_baseline(name, root)
    if rc != 0 and report and "--dry-run" not in extra:
        _note_bulk_delete(name, root, report)
    if report and "--dry-run" not in extra:
        _note_late_deletes(name, root, report)
    if report:
        try:
            os.unlink(report)
        except OSError:
            pass
    return rc


# --------------------------------------------------------------------------
# 미해결 충돌 — 같은 터미널에서 이어서 처리하기
# --------------------------------------------------------------------------
# sync가 만든 충돌은 `dsync resolve`로만 풀린다. 예전에는 배치 창이 닫히기 전에
# 사용자가 그 안내문을 읽고 따로 명령을 쳐야 했다. 이제 성공한 동기화 뒤에
# 건수를 모아 보여 주고, **사람이 명시적으로 동의할 때만** 같은 창에서 띄운다.
#
# 왜 '자동으로 바로 띄우기'가 아닌가 — 적대 검증(2026-08-21)이 잡아낸 것들:
#  1. resolve는 충돌 1건마다 프롬프트를 띄우고 중도 이탈 수단이 없다. 프로파일
#     루프 **안에서** 띄우면, 하향 실행(WORK 등 상위 폴더)의 뒤쪽 프로파일이
#     사람이 답할 때까지 통째로 멈춘다 — 오늘 되던 일이 안 되는 순수 회귀다.
#     그래서 루프가 **전부 끝난 뒤** 한 번만 묻는다.
#  2. 프롬프트에서 Ctrl+C를 누르면 Windows 콘솔은 같은 콘솔의 부모까지 죽인다.
#     그러면 성공한 동기화가 비정상 종료코드로 끝나 synchere.bat의 30회 재시도
#     루프를 깨운다. 그래서 '아니오'라는 답을 먼저 주고(기본값), 모든 경로를
#     KeyboardInterrupt까지 삼킨다.
#  3. resolve는 사람이 답하는 내내 프로파일 인스턴스 락을 쥔다 — 그동안 그
#     프로파일의 자동 동기화가 막힌다. 묻기 전에 그 사실을 알린다.
#  4. **Windows에서 NUL은 문자 장치라 stdin=DEVNULL에서도 isatty()가 True다**
#     (2026-08-21 실측). isatty만으로는 '사람이 보고 있다'를 판정할 수 없다.
#     그래서 판정을 isatty에 걸지 않고, 기본값이 '아니오'인 질문 하나로 거른다 —
#     EOF·None 스트림·잘못된 입력은 전부 '아니오'로 읽힌다.
#
# 이 절의 어떤 것도 종료코드를 바꾸지 않는다. 동기화는 이미 끝났고, 여기서
# 무슨 일이 일어나도 그 결과를 뒤집지 않는다.

# (프로파일, 로컬 루트, 건수) — _run_sync가 적고 _offer_resolve가 비운다.
_PENDING_CONFLICTS: list[tuple[str, str, int]] = []

# (프로파일, 로컬 루트, 중단 사유) — 대량 삭제 게이트가 sync를 통째로 막은 경우.
# 감지는 --report-json의 outcome이다(화면 파싱 금지 — 문구가 바뀌면 조용히 깨진다).
_PENDING_DELETES: list[tuple[str, str, str]] = []
_PENDING_LATE: list[tuple[str, str, int]] = []      # 묻기 전에는 지우지 않는 삭제 (이름, 폴더, 건수)

# (프로파일, 로컬 루트, 건수) — 원격에는 있는데 로컬 기준선이 없어 sync가 '보호'로
# 건너뛴 것들. reconcile로만 풀린다.
_PENDING_BASELINE: list[tuple[str, str, int]] = []


def _read_only_conn(name: str):
    """프로파일 DB의 읽기 전용 연결. 없으면 None.

    Store를 쓰지 않는 이유는 _unresolved_count와 같다 — Store는 없는 DB를 새로
    만들어 무인 편입 게이트의 '상태 DB 없음' 판정을 무력화한다.
    """
    import sqlite3

    from dooray_sync.config import db_path

    path = db_path(name)
    if not os.path.exists(ext_path(path)):
        return None
    text = str(path).replace("\\", "/").replace("?", "%3F").replace("#", "%23")
    return sqlite3.connect(f"file:{text}?mode=ro", uri=True, timeout=2.0)


def _baseline_missing_count(name: str) -> int:
    """기준선 없는 파일 수. 술어는 differ._has_baseline과 같다(폴더 제외, local_md5 없음).

    **읽기 전용이며 어떤 실패도 0으로 떨어뜨린다** — 안내는 부수 기능이라
    종료코드를 건드리면 안 된다.
    """
    try:
        conn = _read_only_conn(name)
        if conn is None:
            return 0
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM files WHERE is_dir = 0 "
                "AND file_id IS NOT NULL AND file_id <> '' "
                "AND (local_md5 IS NULL OR local_md5 = '')").fetchone()
        finally:
            conn.close()
        return int(row[0]) if row else 0
    except Exception:   # noqa: BLE001
        return 0


def _note_baseline(name: str, root: str) -> None:
    n = _baseline_missing_count(name)
    if n > 0:
        _PENDING_BASELINE.append((name, root, n))


def _note_bulk_delete(name: str, root: str, report_path: str) -> None:
    """실패한 sync가 '대량 삭제 게이트' 때문이었는지 보고서로 판정한다."""
    try:
        import json

        with open(report_path, encoding="utf-8") as f:
            rep = json.load(f)
        if str(rep.get("outcome") or "") != "aborted_bulk_delete":
            return
        why = str(rep.get("error") or "").strip().splitlines()
        _PENDING_DELETES.append((name, root, why[0] if why else "대량 삭제로 판단해 중단"))
    except Exception:   # noqa: BLE001
        return


def _note_late_deletes(name: str, root: str, report_path: str) -> None:
    """이 실행이 '물어보고 지울 것'을 남겼는지(보고서 deletes.ask) 적어 둔다."""
    try:
        import json

        with open(report_path, encoding="utf-8") as f:
            info = json.load(f).get("deletes") or {}
        if info.get("ask") and int(info.get("deferred") or 0) > 0:
            _PENDING_LATE.append((name, root, int(info["deferred"])))
    except Exception:   # noqa: BLE001
        return


def _unresolved_count(name: str) -> int:
    """미해결 충돌 건수. **읽기 전용**이며 어떤 실패도 삼킨다(0으로 떨어뜨린다).

    Store를 쓰지 않는다 — Store는 없는 DB를 **새로 만들고** 스키마를 올린다.
    빈 DB가 생기면 무인 편입 게이트의 '상태 DB 없음' 판정(auto/gate.py:61-63)이
    다음부터 통과해 버린다. runner._last_sync_at과 같은 mode=ro URI로 연다.
    """
    try:
        import sqlite3

        from dooray_sync.config import db_path

        path = db_path(name)
        if not os.path.exists(ext_path(path)):
            return 0
        text = str(path).replace("\\", "/").replace("?", "%3F").replace("#", "%23")
        conn = sqlite3.connect(f"file:{text}?mode=ro", uri=True, timeout=2.0)
        try:
            row = conn.execute(
                "SELECT COUNT(*) FROM conflicts WHERE resolved = 0").fetchone()
        finally:
            conn.close()
        return int(row[0]) if row else 0
    except Exception:   # noqa: BLE001 — 안내는 부수 기능이다. 종료코드를 건드리면 안 된다.
        return 0


def _note_conflicts(name: str, root: str) -> None:
    """성공한 sync 뒤 호출 — 건수만 적어 둔다. 여기서 묻지 않는다(위 사유 1)."""
    n = _unresolved_count(name)
    if n > 0:
        _PENDING_CONFLICTS.append((name, root, n))


def _ask_yes_no(question: str) -> bool:
    """기본값 '아니오'인 단일 질문. EOF·Ctrl+C·None 스트림은 전부 '아니오'.

    배치 UI가 사용자에게 ANY-KEY를 훈련시켜 두었으므로, 타입어헤드가 그대로
    답이 되어도 안전한 쪽(아무것도 하지 않음)으로 떨어지게 만든다.
    """
    if sys.stdin is None or sys.stdout is None:
        return False
    try:
        ans = input(question).strip().lower()
    except (EOFError, KeyboardInterrupt, OSError, ValueError):
        print()
        return False
    return ans in ("y", "yes")


def _run_resolve(name: str) -> int:
    """`dsync resolve -p <name>`를 같은 콘솔에서 띄운다(대화식)."""
    print(f"[프로파일 '{name}'] 충돌 해결")
    cmd = [sys.executable, "-P", "-m", "dooray_sync.cli.main", "resolve", "-p", name]
    try:
        return subprocess.call(cmd, env=_child_env())
    except KeyboardInterrupt:
        # 같은 콘솔의 Ctrl+C는 부모에게도 온다 — 여기서 삼켜야 종료코드 계약이 산다.
        print()
        print("  중단했습니다 — 해결하지 않은 충돌은 그대로 남습니다.")
        return 1


def _offer_resolve(extra: list[str]) -> None:
    """모아 둔 미해결 충돌을 알리고, 동의하면 이어서 처리한다. rc에 영향 없음."""
    pending = list(_PENDING_CONFLICTS)
    _PENDING_CONFLICTS.clear()
    if not pending:
        return
    try:
        total = sum(n for _, _, n in pending)
        print()
        print("=" * 70)
        print(f"미해결 충돌 {total}건 — 양쪽이 다르게 바뀌어 로컬 원본을 사본으로 보존했습니다.")
        for name, root, n in pending:
            # 프로파일 이름이 아니라 **로컬 루트**를 함께 찍는다 — 자동 등록이 만든
            # 이름은 한글 폴더에서 folder/folder2가 되어 어느 폴더인지 알 수 없다.
            print(f"  [{name}] {n}건   {root}")
            print(f"          dsync resolve -p {name}")
        if "--dry-run" in extra or "--unattended" in extra:
            return
        print()
        print("지금 처리하면 충돌마다 어느 쪽을 살릴지 하나씩 묻습니다.")
        print("처리하는 동안 그 프로파일의 자동 동기화는 대기합니다(잠금을 쥡니다).")
        if not _ask_yes_no("지금 처리하시겠습니까? [y/N]: "):
            print("나중에 하려면 위 명령 또는 `synchere.bat --resolve` 를 실행하세요.")
            return
        for name, _root, _n in pending:
            print()
            rc = _run_resolve(name)
            left = _unresolved_count(name)
            if left:
                # resolve의 exit 0은 수렴의 증거가 아니다(토큰 실패 시 강등되고,
                # 락 경합은 3으로 끝난다). 종료코드가 아니라 **다시 센 건수**로 말한다.
                print(f"  [{name}] 남은 충돌 {left}건 (resolve 종료코드 {rc}) — "
                      f"다시 하려면: dsync resolve -p {name}")
            else:
                print(f"  [{name}] 충돌을 모두 처리했습니다. 다음 동기화에 반영됩니다.")
    except (Exception, KeyboardInterrupt) as exc:   # noqa: BLE001
        print()
        print(f"(충돌 안내를 마치지 못했습니다 — 동기화 결과에는 영향 없음: "
              f"{type(exc).__name__}: {exc})")


def _run_child(name: str, verb: str, *args: str) -> int:
    """dsync 하위 명령을 같은 콘솔에서 띄운다. Ctrl+C는 삼킨다(종료코드 계약)."""
    cmd = [sys.executable, "-P", "-m", "dooray_sync.cli.main", verb, "-p", name, *args]
    try:
        return subprocess.call(cmd, env=_child_env())
    except KeyboardInterrupt:
        print()
        return 1


# --------------------------------------------------------------------------
# 대량 삭제 — 본 계획만, 동의한 때만 (사람 창과 자동 동기화 창이 함께 쓰는 흐름)
# --------------------------------------------------------------------------
# 결과 이름. 흐름은 무엇이 일어났는지만 돌려주고, 뒷말(언제 다시 묻는지)은 호출측이 한다 —
# 사람 창은 "다음에 synchere.bat 을 실행하면", 자동 동기화 창은 "이 창에서 y 를 다시".
BULK_DONE = "done"                  # 삭제를 포함해 동기화했다(일부 파일 실패 포함)
BULK_DECLINED = "declined"          # 물었고 '아니오'(시간 초과·Ctrl+C 포함)
BULK_NOTHING = "nothing"            # 미리보기에 지울 것이 없다 — 이미 풀렸다
BULK_PREVIEW_FAILED = "preview_failed"
BULK_CHANGED = "changed"            # 동의한 뒤 실행 직전에 계획이 바뀌어 CLI 가 거부했다
BULK_FAILED = "failed"

# 실행 보고의 outcome 중 '대량 삭제 게이트를 지나 실제로 실행까지 간 것'.
_GATE_PASSED = frozenset({"ok", "no_changes", "partial"})


def _read_json(path: str) -> dict:
    """실행 보고 JSON. 없거나 깨졌으면 빈 dict — 판정은 '모른다 = 진행하지 않음'."""
    try:
        import json

        with open(ext_path(path), encoding="utf-8") as f:
            data = json.load(f)
    except Exception:   # noqa: BLE001
        return {}
    return data if isinstance(data, dict) else {}


def _new_report_path() -> str:
    import tempfile
    fd, path = tempfile.mkstemp(prefix="dsync-bulk-", suffix=".json")
    os.close(fd)
    return path


def bulk_delete_flow(name: str, *, run, ask, base=(), report_path: str = "") -> tuple[str, int]:
    """대량 삭제 게이트로 멈춘 프로파일 하나를 **사람이 본 계획대로만** 진행한다.

    1) 미리보기 — `sync --dry-run --allow-bulk-delete`. 아무것도 바꾸지 않는다. 보고서에서
       이번에 실행될 삭제의 건수와 지문(deletes.count / deletes.fp)을 읽는다.
    2) 묻기 — 무엇을 몇 건 지우는지 적고 묻는다. 기본값 '아니오'(ask 가 정한다).
    3) 실행 — `sync --allow-bulk-delete --expect-delete-fp <지문>`. 묻고 답하는 사이에 삭제
       계획이 바뀌었으면 CLI 가 아무것도 하지 않고 멈춘다(aborted_plan_changed).

    run(args) -> 종료코드. args 는 ['sync', ...]이고 프로세스는 호출측이 띄운다 — 사람 창은
    콘솔을 그대로 물려주고, 자동 동기화 창은 중립 작업 폴더·닫힌 stdin 으로 띄운다.
    base 는 두 단계에 똑같이 붙는 인자다(자동 동기화 창은 --unattended — 충돌 보류·로컬
    붕괴 보류는 사람이 동의한 뒤에도 그대로 둔다). 미리보기와 실행의 인자가 --dry-run 과
    지문 말고는 같아야 '본 계획 = 실행 계획'이 성립한다.
    report_path: 실행 단계 보고를 남길 곳(없으면 임시 파일). 반환: (결과, 마지막 종료코드).
    """
    base = list(base)
    preview = _new_report_path()
    try:
        rc = run(["sync", *base, "--dry-run", "--preview-asked", "--allow-bulk-delete",
                  "--report-json", preview])
        rep = _read_json(preview)
    finally:
        try:
            os.unlink(preview)
        except OSError:
            pass
    deletes = rep.get("deletes") if isinstance(rep.get("deletes"), dict) else {}
    fp = str(deletes.get("fp") or "")
    try:
        count = int(deletes.get("count") or 0)
        extra = int(deletes.get("extra_remote") or 0)
    except (TypeError, ValueError):
        count, extra = 0, 0
    if rc != 0 or str(rep.get("outcome") or "") != "dry_run" or not fp:
        print(f"  미리보기를 만들지 못했습니다(종료코드 {rc}) — 아무것도 지우지 않았습니다.")
        return BULK_PREVIEW_FAILED, rc
    if count <= 0 and deletes.get("open"):
        print("  지금은 원격이나 로컬을 확인하지 못한 항목이 있어 지울 목록을 만들 수 없습니다 — "
              "아무것도 지우지 않았습니다. 다음 차례에 다시 봅니다.")
        return BULK_PREVIEW_FAILED, rc
    if count <= 0:
        print("  지금 계획에는 지울 것이 없습니다 — 아무것도 하지 않았습니다.")
        return BULK_NOTHING, rc

    print()
    print(f"  위 계획대로 진행하면 실제로 사라질 항목은 {count}건입니다"
          "(로컬은 휴지통, 원격은 Dooray 휴지통으로 보냅니다).")
    if extra:
        # 지울 원격 폴더 안에 이 PC 에 없는 것(담을 수 없는 이름, 옮겨 들어온 것)이 보인다.
        # 폴더째 휴지통에 가므로 함께 간다 — 건수를 밝히지 않으면 동의가 아니다.
        print(f"  그 원격 폴더 안에는 이 PC 에 없는 항목도 {extra}건 보입니다 — 폴더와 함께 "
              "Dooray 휴지통으로 갑니다.")
    print("  한쪽 폴더가 통째로 사라진 사고라면 '아니오'를 고르세요.")
    if not ask(f"  정말 이 {count}건을 지울까요? [y/N]: "):
        print("  아무것도 지우지 않았습니다.")
        return BULK_DECLINED, 0

    own = not report_path
    out = report_path or _new_report_path()
    # 자동 동기화 창의 보고 자리에는 앞 실행의 보고가 남아 있다. 자식이 보고를 못 남기고 죽으면
    # (Ctrl+C) 그것을 읽어 '삭제를 포함해 동기화했습니다'라고 한다(2026-12-30 재현).
    _unlink_quiet(out)
    try:
        rc = run(["sync", *base, "--allow-bulk-delete", "--expect-delete-fp", fp,
                  "--report-json", out])
        rep = _read_json(out)
    finally:
        if own:
            try:
                os.unlink(out)
            except OSError:
                pass
    outcome = str(rep.get("outcome") or "")
    if outcome == "aborted_plan_changed":
        print("  미리보기 뒤에 삭제 계획이 바뀌어 **아무것도 지우지 않았습니다** — "
              "다시 보고 결정해야 합니다.")
        return BULK_CHANGED, rc
    if outcome in _GATE_PASSED:
        if outcome == "partial":
            print(f"  [{name}] 동기화했지만 일부 항목은 실패했습니다 — 지워지지 않은 것이 남으면 "
                  "다음 동기화가 다시 보류하고 묻습니다.")
        else:
            print(f"  [{name}] 삭제를 포함해 동기화했습니다.")
        return BULK_DONE, rc
    print(f"  [{name}] 끝까지 가지 못했습니다(종료코드 {rc}) — 위 메시지를 보세요.")
    return BULK_FAILED, rc


# --------------------------------------------------------------------------
# 무인 임계를 넘은 삭제 — 목록을 보여 주고, 동의하면 조금씩 지운다
# --------------------------------------------------------------------------
# 대량 삭제 게이트(위)와 다른 관문이다. 저쪽은 그 폴더의 동기화를 통째로 멈추고, 이쪽
# (--max-auto-deletes, 기본 5건·50MB)은 **삭제만** 떼어 두고 나머지는 동기화한다. 예전에는
# "사람 실행에서 처리"라고만 찍어 같은 9건이 30분마다 밤새 반복됐다(2026-12-30 spri2026).
BULK_STOPPED = "stopped"            # 나눠 지우다 사람이 멈췄다 — 지운 것까지는 지워졌다
BULK_GREW = "grew"                  # 그 사이 늘어 대량 삭제 기준을 넘었다 — 거기서 멈춘다
EXIT_LOCK = 3                       # dsync: 다른 동기화가 도는 중(cli.main.EXIT_LOCK)

_SIDE = {"local": "로컬 휴지통", "remote": "원격 휴지통"}


def _mb(n: int) -> str:
    n = max(0, int(n or 0))
    if n >= 104858:
        return f"{n / 1048576:.1f}MB"
    return f"{max(1, round(n / 1024))}KB" if n else "0KB"


def plan_batches(items: list[dict], *, max_count: int, max_mb: int) -> list[list[dict]]:
    """삭제 목록을 묶음으로. 한 묶음은 건수(하위 포함)와 용량이 상한 이하다.

    혼자서 상한을 넘는 항목(폴더째 삭제, 큰 파일)은 쪼개지 않고 혼자 한 묶음이 된다 —
    폴더를 파일로 풀어 지우면 휴지통에서 폴더째 되살릴 수 없게 된다."""
    cap_n, cap_b = max(1, int(max_count)), max(1, int(max_mb)) * 1048576
    out: list[list[dict]] = []
    n = size = 0
    for it in items:
        k, b = max(1, int(it.get("n") or 1)), max(0, int(it.get("bytes") or 0))
        if not out or n + k > cap_n or size + b > cap_b:
            out.append([])
            n = size = 0
        out[-1].append(it)
        n, size = n + k, size + b
    return out


def _items_total(items: list[dict]) -> int:
    return sum(max(1, int(i.get("n") or 1)) for i in items)


def _standing(todo: list[dict], now) -> tuple[list[dict], list[dict]]:
    """아직 안 지운 확인 항목을 방금 실행의 계획(now)과 견준다 — (그대로인 것, 빠질 것).

    폴더는 안에서 본 것이 늘지 않았을 때만 그대로다. 이것을 **묶음마다** 보는 이유: 뒤 묶음의
    폴더에 새로 들어온 항목은 지금 실행이 보고 지나가며, 그 폴더 차례가 되면 커서가 이미
    지나 다시 보이지 않는다(2026-12-30 검토: 둘째 묶음부터 못 본 것까지 함께 갔다)."""
    if not isinstance(now, list):
        return todo, []
    cur = {i.get("id"): i for i in now}
    keep, out = [], []
    for it in todo:
        c = cur.get(it.get("id"))
        same = c is not None and set(c.get("hood") or ()) <= set(it.get("hood") or ())
        (keep if same else out).append(it)
    return keep, out


def _in_folder(it: dict, folder: dict) -> bool:
    return str(it.get("path")).startswith(str(folder.get("path")) + "/")


def _why_left(it: dict, now) -> str:
    """확인했지만 지우지 않은 까닭 — changed | merged | gone."""
    now = now if isinstance(now, list) else []
    if any(i.get("id") == it.get("id") for i in now):
        return "changed"
    # 폴더 안에 새 파일이 들어오면 폴더째 지우기가 풀리고 안의 것이 낱개로 올라온다.
    if it.get("dir") and any(i.get("side") == it.get("side") and _in_folder(i, it) for i in now):
        return "changed"
    inside = [i for i in now if i.get("dir") and i.get("side") == it.get("side") and _in_folder(it, i)]
    return "merged" if inside else "gone"


_LEFT_TEXT = {
    "failed": "지우지 못했습니다",
    "changed": "그 사이 폴더 안이 바뀌어 지우지 않았습니다",
    "merged": "폴더째 지우는 것으로 합쳐져 지우지 않았습니다",
    "gone": "되살아났거나 지금은 확인할 수 없어 지우지 않았습니다",
}


def gradual_delete_flow(name: str, *, run, ask, max_count: int, max_mb: int, base=(),
                        go_on=lambda left: True,
                        report_path: str = "") -> tuple[str, int, dict, dict]:
    """무인 임계로 미뤄 둔 삭제를 **사람이 본 목록대로, 조금씩** 지운다.

    1) 미리보기 — `sync --dry-run`(임계 없이). 지울 항목을 한 건씩 보고서에서 읽는다
       (deletes.items — 항목마다 신원 id 와, 폴더면 그 안에서 관측된 것들의 표식 hood).
    2) 묻기 — 무엇을 몇 건, 몇 번에 나눠 지우는지 보이고 한 번 묻는다(기본값 '아니오').
    3) 묶음마다 실행 — `sync --confirmed-deletes <그 묶음의 목록>`. 목록에 없는 삭제나 그 사이
       바뀐 항목은 CLI 가 남겨 둔다. 묶음 사이마다 go_on(남은 건수)을 물어 멈출 수 있다.

    --allow-bulk-delete 는 **붙이지 않는다**. 그 사이 삭제가 대량 삭제 기준을 넘게 불어났으면
    CLI 가 통째로 멈추고(BULK_GREW), 그쪽 질문이 따로 열린다.
    건수는 모두 **사람이 본 항목**으로 센다 — 실행이 센 수를 쓰면 폴더 안 건수가 달라질 때
    "(10/9) 지웠습니다"가 나온다.
    run/ask/base/report_path 는 bulk_delete_flow 와 같다.
    반환: (결과, 종료코드, 마지막 보고, {"total", "done", "unseen", "aside"}). aside 는 두레이의 폴더를 읽지
    못해 **목록에 넣지 못한** 건수, unseen 은 **사람이 못 본
    것이 섞여 남겨 둔 것이 있다**는 뜻이다 — 부르는 쪽은 그 폴더의 다음 삭제를 건수와
    관계없이 다시 물어야 한다. 남은 것이 임계 이하라고 다음 차례가 묻지 않고 지우면, 여기서
    남겨 둔 까닭이 사라진다(2026-12-30 재검토에서 재현).
    """
    base = list(base)
    info = {"total": 0, "done": 0, "unseen": False, "aside": 0}
    preview = _new_report_path()
    try:
        rc = run(["sync", *base, "--dry-run", "--preview-asked", "--report-json", preview])
        rep = _read_json(preview)
    finally:
        _unlink_quiet(preview)
    if str(rep.get("outcome") or "") == "aborted_bulk_delete":
        print("  지울 것이 대량 삭제 기준을 넘습니다 — 아직 아무것도 지우지 않았습니다.")
        return BULK_GREW, rc, rep, info
    deletes = rep.get("deletes") if isinstance(rep.get("deletes"), dict) else {}
    items = deletes.get("items")
    if rc != 0 or str(rep.get("outcome") or "") != "dry_run" or not isinstance(items, list):
        print(f"  미리보기를 만들지 못했습니다(종료코드 {rc}) — 아무것도 지우지 않았습니다.")
        return BULK_PREVIEW_FAILED, rc, rep, info
    if not items and deletes.get("open"):
        print("  지금은 원격이나 로컬을 확인하지 못한 항목이 있어 목록을 만들 수 없습니다 — "
              "아무것도 지우지 않았습니다.")
        return BULK_PREVIEW_FAILED, rc, rep, info
    if not items:
        print("  지금 계획에는 지울 것이 없습니다 — 아무것도 하지 않았습니다.")
        return BULK_NOTHING, rc, rep, info

    batches = plan_batches(items, max_count=max_count, max_mb=max_mb)
    total = info["total"] = _items_total(items)
    print()
    print(f"  지울 항목 {total}건" + (f" — {len(batches)}번에 나눠 지웁니다" if len(batches) > 1 else ""))
    for k, batch in enumerate(batches, 1):
        if len(batches) > 1:
            print(f"   {k}번째 묶음 ({_items_total(batch)}건)")
        for it in batch:
            tail = f"폴더째 {it.get('n')}건, " if it.get("dir") else ""
            print(f"     - [{_SIDE.get(it.get('side'), '휴지통')}] {it.get('path')}  "
                  f"({tail}{_mb(it.get('bytes'))})")
    extra = sum(int(i.get("extra") or 0) for i in items)
    if extra:
        print(f"  지울 원격 폴더 안에는 이 PC 에 없는 항목도 {extra}건 보입니다 — 폴더와 함께 "
              "Dooray 휴지통으로 갑니다.")
    info["aside"] = int(deletes.get("aside") or 0)
    if info["aside"]:
        print(f"  지울 것으로 나왔지만 지금 두레이에서 확인할 수 없는 {info['aside']}건은 이 목록에 없습니다 — "
              "그대로 둡니다.")
    print("  로컬은 휴지통으로, 원격은 Dooray 휴지통으로 보냅니다. 업로드·받기 같은 다른 변경도 "
          "평소대로 함께 동기화합니다.")
    if not ask(f"  이 {total}건을 지울까요? [y/N]: "):
        print("  아무것도 지우지 않았습니다.")
        return BULK_DECLINED, 0, rep, info

    todo, left_why, reasons = list(items), {}, []
    k, stopped, now = 0, False, None
    while todo:
        k += 1
        batch = plan_batches(todo, max_count=max_count, max_mb=max_mb)[0]
        rc, rep = _run_batch(run, base, batch, report_path)
        outcome = str(rep.get("outcome") or "")
        if outcome not in _GATE_PASSED:
            if outcome == "aborted_bulk_delete":
                print("  그 사이 지울 것이 늘어 대량 삭제 기준을 넘었습니다 — 여기서 멈춥니다.")
            elif rc == EXIT_LOCK:
                print(f"  [{name}] 다른 동기화가 도는 중이라 {k}번째 묶음을 시작하지 못했습니다.")
            else:
                # 보고 없이 죽은 실행이 몇 건까지 지웠는지는 모른다 — 모른다고 말한다.
                print(f"  [{name}] {k}번째 묶음을 끝까지 하지 못했습니다(종료코드 {rc}) — 그 묶음의 "
                      "일부는 이미 지워졌을 수 있습니다.")
            print(f"  앞 묶음까지 지운 것 {info['done']}건 / {total}건.")
            return (BULK_GREW if outcome == "aborted_bulk_delete" else BULK_FAILED), rc, rep, info
        got = rep.get("deletes") if isinstance(rep.get("deletes"), dict) else {}
        ok, bad, now = set(got.get("done_ids") or ()), set(got.get("failed_ids") or ()), got.get("items")
        info["done"] += _items_total([i for i in batch if i.get("id") in ok])
        todo, dropped = _standing(todo[len(batch):], now)
        said = got.get("failed_why") if isinstance(got.get("failed_why"), dict) else {}
        for it in batch + dropped:
            if it.get("id") not in ok:
                why = "failed" if it.get("id") in bad else _why_left(it, now)
                left_why[why] = left_why.get(why, 0) + _items_total([it])
                info["unseen"] |= why in ("changed", "merged")
                if why == "failed" and said.get(it.get("id")):
                    reasons.append(f"{it.get('path')} — {said[it.get('id')]}")
        left = _items_total(todo) if todo else 0
        print()
        print(f"  ({info['done']}/{total}) 지웠습니다" + (f" — 남은 {left}건" if left else ""))
        if left and not go_on(left):
            stopped = True
            break
    if stopped:
        print(f"  여기서 멈췄습니다 — 지운 것 {info['done']}건, 지우지 않은 것 "
              f"{total - info['done']}건은 그대로 있습니다.")
    for why, n in left_why.items():
        print(f"  - {n}건: {_LEFT_TEXT[why]}.")
        if why == "failed":
            for line in reasons[:5]:
                print(f"      {line.splitlines()[0][:200]}")
            if len(reasons) > 5:
                print(f"      … 외 {len(reasons) - 5}개")
    known = {i.get("id") for i in items}
    fresh = [i for i in (now if isinstance(now, list) else []) if i.get("id") not in known
             and not any(_in_folder(o, i) or (o.get("dir") and _in_folder(i, o)) for o in items)]
    if fresh:
        info["unseen"] = True
        print(f"  - 목록에 없던 새 삭제 {_items_total(fresh)}건은 지우지 않았습니다.")
    if stopped:
        return BULK_STOPPED, rc, rep, info
    if info["done"] == total:
        print(f"  [{name}] {total}건을 모두 휴지통으로 보냈습니다.")
    return BULK_DONE, rc, rep, info


def _run_batch(run, base: list[str], batch: list[dict], report_path: str) -> tuple[int, dict]:
    """묶음 하나 — 확인한 항목의 목록을 임시 파일로 건네고 실행한다."""
    import json

    listing = _new_report_path()
    out = report_path or _new_report_path()
    try:
        with open(ext_path(listing), "w", encoding="utf-8", newline="\n") as f:
            json.dump({"items": [{"id": i.get("id"), "hood": i.get("hood") or []}
                                 for i in batch]}, f, ensure_ascii=False)
        _unlink_quiet(out)      # 자식이 보고를 못 남기고 죽으면 앞 묶음의 보고를 다시 읽지 않게
        rc = run(["sync", *base, "--confirmed-deletes", listing, "--report-json", out])
        return rc, _read_json(out)
    finally:
        _unlink_quiet(listing)
        if not report_path:
            _unlink_quiet(out)


def _unlink_quiet(path: str) -> None:
    try:
        os.unlink(ext_path(path))
    except OSError:
        pass


def _ask_fresh(question: str) -> bool:
    """묻기 직전에 쌓인 키를 버리고 묻는다(기본값 '아니오').

    미리보기 자식은 입력을 읽지 않으므로, 그동안 눌린 y·Enter 는 콘솔에 그대로 남아
    있다가 input() 이 질문을 띄우자마자 답으로 읽혔다 — 건수를 보기도 전에 지우기로
    했다(2026-11-10 검토에서 실제 콘솔로 재현). 자동 동기화 창의 질문과 같은 규칙이다.
    """
    try:
        from dooray_sync.auto import keys
        keys.discard()
    except Exception:   # noqa: BLE001 — 못 버려도 묻는 것 자체는 한다
        pass
    return _ask_yes_no(question)


def _offer_bulk_delete(extra: list[str]) -> set[str]:
    """대량 삭제 게이트로 멈춘 프로파일을 알리고, 동의하면 이어서 지운다.

    이 게이트는 '원격이나 로컬이 통째로 사라진 사고'를 잡으라고 있는 것이다.
    그래서 기본값은 **아니오**이고, 무엇이 지워지는지 먼저 보여 준 뒤 묻는다.
    흐름은 자동 동기화 창과 같은 bulk_delete_flow 하나다.
    반환: 이번에 삭제를 포함해 끝까지 깨끗하게 동기화된 프로파일 이름.
    """
    resolved: set[str] = set()
    pending = list(_PENDING_DELETES)
    _PENDING_DELETES.clear()
    if not pending:
        return resolved
    try:
        print()
        print("=" * 70)
        print(f"대량 삭제로 판단해 중단된 프로파일 {len(pending)}개 — 아무것도 지우지 않았습니다.")
        for name, root, why in pending:
            print(f"  [{name}] {why}   {root}")
        if "--dry-run" in extra or "--unattended" in extra:
            return resolved
        print()
        print("지울 계획을 먼저 보여 드리고(미리보기는 아무것도 바꾸지 않습니다) 진행할지 묻습니다.")
        for k, (name, root, _why) in enumerate(pending, 1):
            print()
            step = f"  ({k}/{len(pending)})" if len(pending) > 1 else ""
            print(f"[프로파일 '{name}'] {root}{step}")
            result, rc = bulk_delete_flow(
                name, ask=_ask_fresh,
                run=lambda args, _n=name: _run_child(_n, args[0], *args[1:]))
            if result == BULK_DONE and rc == 0:
                # 끝까지 깨끗하게 동기화됐다 — 실패 목록에서 뺀다. 일부 실패(partial, rc 1)는
                # 실패로 남겨 배치의 재시도가 그대로 돌게 하고, '지울 것 없음'은 이번 실행에서
                # 동기화가 한 번도 안 됐으므로 역시 실패로 남긴다(재시도가 첫 동기화가 된다).
                _clear_auto_notices(name)
                resolved.add(name)
            elif result != BULK_DONE:
                print("  다음에 이 폴더의 synchere.bat 을 실행하면 다시 묻습니다.")
    except (Exception, KeyboardInterrupt) as exc:   # noqa: BLE001
        print()
        print(f"(삭제 안내를 마치지 못했습니다 — 동기화 결과에는 영향 없음: "
              f"{type(exc).__name__}: {exc})")
    return resolved


def _offer_late_deletes(extra: list[str]) -> None:
    """물어보고 지울 것을 목록으로 보여 주고, 동의하면 지운다(기본값 '아니오').

    둘이다. '원격 목록에 없다'는 것만으로 찾아낸 것 — 지워진 것인지 동기화하지 않는 폴더로 옮겨진
    것인지 알 수 없다. 그리고 두레이의 그 폴더에 이 PC 가 받지 않은 파일이 든 것 — 함께 지워진다. 자동 동기화 창과 같은 gradual_delete_flow 하나를 쓴다."""
    pending = list(_PENDING_LATE)
    _PENDING_LATE.clear()
    if not pending:
        return
    try:
        from dooray_sync.config import load_auto

        auto = load_auto()
        print()
        print("=" * 70)
        print("물어보고 지울 것이 있습니다 — 아직 아무것도 지우지 않았습니다.")
        print("  원격 목록에서 보이지 않는 것(웹에서 지워졌거나, 동기화하지 않는 폴더로 옮겨진 것)이거나,")
        print("  두레이의 그 폴더 안에 이 PC 가 받지 않은 파일이 있는 것입니다.")
        for name, root, n in pending:
            print(f"  [{name}] {n}건   {root}")
        if "--dry-run" in extra or "--unattended" in extra:
            return
        for name, root, _n in pending:
            print()
            print(f"[프로파일 '{name}'] {root}")
            def run(args, _n=name):
                return _run_child(_n, args[0], *args[1:])

            result, *_rest = gradual_delete_flow(
                name, ask=_ask_fresh, run=run,
                max_count=max(1, int(auto["max_auto_deletes"])),
                max_mb=max(1, int(auto["max_auto_delete_mb"])))
            if result == BULK_GREW:         # 나눠 지울 수 없을 만큼 많다 — 그쪽 질문으로 잇는다
                result, _rc = bulk_delete_flow(name, ask=_ask_fresh, run=run)
            if result != BULK_DONE:
                print("  이 PC 의 것은 그대로 둡니다. 다음에 다시 묻습니다.")
    except (Exception, KeyboardInterrupt) as exc:   # noqa: BLE001
        print()
        print(f"(삭제 안내를 마치지 못했습니다 — 동기화 결과에는 영향 없음: "
              f"{type(exc).__name__}: {exc})")


def _offer_reconcile(extra: list[str]) -> None:
    """기준선이 없어 '보호'로 건너뛴 파일을 알리고, 동의하면 reconcile을 돌린다."""
    pending = list(_PENDING_BASELINE)
    _PENDING_BASELINE.clear()
    if not pending:
        return
    try:
        total = sum(n for _, _, n in pending)
        print()
        print("=" * 70)
        print(f"기준선 없는 파일 {total}건 — 어느 쪽이 최신인지 몰라 건드리지 않고 두었습니다.")
        for name, root, n in pending:
            print(f"  [{name}] {n}건   {root}")
        if "--dry-run" in extra or "--unattended" in extra:
            return
        print()
        print("reconcile은 원격 사본을 받아 내용을 대조해 기준선만 기록합니다.")
        print("**로컬 파일은 어떤 경우에도 건드리지 않습니다** — 내용이 다르면 그대로 남깁니다.")
        if not _ask_yes_no("지금 대조하시겠습니까? [y/N]: "):
            print("나중에 하려면: dsync reconcile -p <이름>")
            return
        for name, _root, _n in pending:
            print()
            print(f"[프로파일 '{name}'] 기준선 대조")
            rc = _run_child(name, "reconcile")
            left = _baseline_missing_count(name)
            if left:
                print(f"  [{name}] 남은 기준선 없음 {left}건 (종료코드 {rc}) — "
                      f"내용이 실제로 다른 파일은 사람이 정해야 합니다.")
            else:
                print(f"  [{name}] 기준선을 모두 세웠습니다.")
    except (Exception, KeyboardInterrupt) as exc:   # noqa: BLE001
        print()
        print(f"(대조 안내를 마치지 못했습니다 — 동기화 결과에는 영향 없음: "
              f"{type(exc).__name__}: {exc})")


def _print_auto_notices() -> None:
    """무인 실행이 남긴 통지를 맨 앞에 찍는다(있을 때만). 실패해도 무시한다 —
    통지 때문에 동기화가 안 되면 본말전도다."""
    try:
        from dooray_sync.auto import notify
        block = notify.format_block()
    except Exception:  # noqa: BLE001 — 자동 동기화를 안 쓰는 PC도 있다
        return
    if block:
        print(block)
        print()


def _clear_auto_notices(name: str) -> None:
    """사람이 그 폴더를 직접 성공적으로 돌렸으면 통지를 지운다 — '확인' 버튼을
    누르게 하면 아무도 안 눌러서 목록이 노이즈가 된다. 원인 해소가 곧 확인이다."""
    try:
        from dooray_sync.auto import notify
        notify.clear(name)
    except Exception:  # noqa: BLE001
        pass


# 자동 루프가 지금 돌고 있다고 볼 마지막 틱의 최대 나이. 틱은 기본 60초이고
# 사람이 답하는 동안 몇 분 멈출 수 있어 넉넉히 잡는다.
_LOOP_ALIVE_SEC = 600


def _loop_running() -> bool:
    """자동 동기화 창이 지금 돌고 있는가 — state.json 의 마지막 틱 시각으로 본다.

    프로세스 목록을 뒤지지 않는다. 다른 실행 환경에서 띄운 루프는 같은 이름으로
    보여도 **다른 설정을 읽는다**(2026-11-18 실측: 대상 0개로 2분마다 빈 틱만 돌았다).
    틱이 실제로 기록되는지가 '돌고 있다'의 정의다.
    """
    try:
        from dooray_sync.auto.state import AutoState
        last = AutoState().last_tick
        if not last:
            return False
        age = (datetime.datetime.now() - datetime.datetime.fromisoformat(last))
        return 0 <= age.total_seconds() <= _LOOP_ALIVE_SEC
    except Exception:  # noqa: BLE001 — 판정 실패는 '모름'이고, 모르면 안 돈다고 본다
        return False


def _offer_auto(targets: list[tuple[str, dict]], profiles: dict[str, dict],
                extra: list[str], failed: list[str]) -> None:
    """끝에 자동 동기화 상태를 알리고, 꺼져 있으면 **그 자리에서** 켤지 묻는다.

    예전에는 "켜려면 synchere.bat --auto on"을 찍고 끝났다. 시키기만 하는 기능은
    없는 기능이다(AGENTS.md §화면이 명령을 시키면) — 2026-11-19 사용자 요구로
    다섯 번째 사례를 고친다. 새 폴더(spri 2027)를 만들어 두고 자동에 넣지 않아
    데스크톱으로 넘어가지 않은 일이 계기였다.

    켜는 일은 `--auto on`과 **같은 함수**(auto.cli.dispatch)로 한다. 편입 게이트·
    근무시간 확인·시작프로그램 등록이 두 경로에서 갈라지면 안 된다.

    지키는 것(AGENTS.md 규약):
      - 기본값은 '아니오'. 빈 입력·EOF·Ctrl+C·죽은 스트림 전부 아무것도 하지 않는다.
      - `--dry-run`·`--unattended`에서는 묻지 않는다 — 옛 한 줄 안내로 대신한다.
      - 이번에 **실패한** 프로파일은 묻지 않는다. 켜 봐야 2분마다 같은 실패를 반복한다.
      - 이 함수의 어떤 실패도 종료코드를 바꾸지 않는다. 동기화는 이미 끝났다.
      - 되돌릴 수 있다 — 끄는 것은 `--auto off` 한 번이고 파일은 건드리지 않는다.
    """
    try:
        from dooray_sync.config import load_config
        names = [n for n, _ in targets]
        if not names:
            return
        on = [n for n in names if getattr(load_config(n), "auto_sync", False)]
        off = [n for n in names if n not in on]
        print()
        if on:
            print(f"자동 동기화: 켜짐 ({', '.join(on)}) — 끄려면 synchere.bat --auto off")
        if not off:
            return
        ask = [n for n in off if n not in failed]
        if not ask or "--dry-run" in extra or "--unattended" in extra:
            print(f"자동 동기화: 꺼짐 ({', '.join(off)}) — 켜려면 synchere.bat --auto on")
            return

        roots = {n: str(info.get("root") or "") for n, info in targets}
        print("자동 동기화: 꺼짐 — 이 PC가 켜져 있는 동안 알아서 동기화하지 않습니다.")
        if len(ask) == 1:
            print(f"  [{ask[0]}] {roots.get(ask[0], '')}")
            question = "이 폴더를 자동 동기화에 넣을까요? [y/N]: "
        else:
            for n in ask:
                print(f"  [{n}] {roots.get(n, '')}")
            question = f"위 {len(ask)}개 폴더를 모두 자동 동기화에 넣을까요? [y/N]: "
        print("  (켜도 파일은 건드리지 않습니다. 끄려면 이 폴더에서 synchere.bat --auto off)")
        if not _ask_yes_no(question):
            print("켜지 않았습니다. 다음에 이 폴더를 동기화할 때 다시 묻습니다.")
            return

        from dooray_sync.auto.cli import dispatch
        print()
        rc = dispatch("on", profiles=profiles,
                      targets=[(n, i) for n, i in targets if n in ask],
                      all_=False, extra=[])
        if rc == 0 and _loop_running():
            print()
            print("지금 도는 자동 동기화 창이 다음 차례에 이 폴더를 이어받습니다 — "
                  "따로 띄울 필요 없습니다.")
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 — 종료코드 불변
        print()
        print(f"(자동 동기화 설정을 마치지 못했습니다 — 동기화 결과는 그대로입니다: "
              f"{type(exc).__name__}: {exc})")


# --------------------------------------------------------------------------
# 새 버전 알림 (배포 전략 항목 C) — 알리기만 한다. 절대 자동으로 갱신하지 않는다.
# --------------------------------------------------------------------------
# 동료가 매일 실행하는 유일한 지점이 이 파일이다. 로그 첫 줄에 버전이 찍히지만
# 그건 '물어봐야 아는' 것이고, 여기서는 '말해 주는' 것이 목적이다.
#
# 저장소가 public 이라 인증이 필요 없다(설치.bat 이 같은 호스트에서 zip 을 자격
# 증명 없이 받는다). 기준은 main 의 __version__ 이고, 그 파일 주석이 "릴리스마다
# 올릴 것"을 규약으로 못박아 두었기에 main 을 봐도 릴리스 표시로 읽을 수 있다.
_VERSION_URL = ("https://raw.githubusercontent.com/martinyoo/dooraydrive"
                "/main/dooray_sync/__init__.py")
# 정상 응답은 509바이트다(2026-09-15 실측). 프록시 로그인 페이지는 200 으로 HTML 을
# 돌려주므로 크기로 먼저 거른다 — 설치.bat:186 이 zip 에 쓰는 것과 같은 수법인데,
# 기대 페이로드가 작아서 여기서는 하한이 아니라 **상한**이 판정선이다.
_VERSION_MAX_BYTES = 4096
# 앵커된 엄격한 패턴. 본문 어딘가의 문자열을 느슨하게 긁으면 엉뚱한 값을 '새 버전'
# 이라고 발표하게 된다. exec/eval 은 쓰지 않는다 — 원격 텍스트는 신뢰 대상이 아니다.
_VERSION_RE = re.compile(r'^__version__\s*=\s*["\']([0-9][0-9A-Za-z.+-]{0,31})["\']',
                         re.MULTILINE)


def _fetch_remote_version() -> str | None:
    """main 의 `__version__`. 못 구하면 None — 실패는 전부 조용하다.

    **truststore 를 이 프로세스에서 직접 보장한다.** 주입은 `api/client.py` 의
    import 부수효과 한 곳뿐이고(그 파일 주석이 "HTTP 단일 관문"이라고 자리를
    정해 두었다), sync_here 는 실제 sync 를 자식 프로세스로 돌리므로 **이미 등록된
    폴더를 도는 정상 경로에서는 api/client 를 한 번도 import 하지 않는다** — 즉 이
    프로세스는 미주입 상태다. 그대로 httpx 를 쓰면 SSL 검사망(동료 회사 PC)에서
    매번 CERTIFICATE_VERIFY_FAILED 이고, 실패를 무시하는 설계 탓에 **겨냥한 바로
    그 PC 에서만 기능이 영원히 무음**이 된다. 개발 PC 에서는 재현되지 않는다.
    """
    try:
        # import 자체가 주입이다. verify=False 는 쓰지 않는다 — 검사망을 뚫는 게
        # 아니라 OS 인증서 저장소를 쓰게 하는 것이 처방이다.
        from dooray_sync.api import client as _gateway   # noqa: F401
        import httpx

        # DoorayClient 를 재사용하지 않는다: 그 클라이언트는 기본 헤더에 Dooray
        # 토큰을 달고 있고 절대 URL 을 그대로 통과시키므로, 재사용하면 토큰이
        # githubusercontent.com 으로 나간다. 헤더 없는 새 요청을 쓴다.
        r = httpx.get(_VERSION_URL,
                      timeout=httpx.Timeout(connect=4.0, read=4.0,
                                            write=4.0, pool=4.0))
        if r.status_code != 200:
            return None
        body = r.content[:_VERSION_MAX_BYTES + 1]
        if len(body) > _VERSION_MAX_BYTES:
            return None
        # 대상 파일은 한국어 주석을 담고 있어 cp949 로 디코딩되지 않는다(실측).
        # 로케일 코덱에 맡기지 않고 UTF-8 로 못박는다.
        m = _VERSION_RE.search(body.decode("utf-8", errors="replace"))
        return m.group(1) if m else None
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 — 힌트는 결과에 영향 금지
        return None


def _version_tuple(v: str) -> tuple[int, ...] | None:
    """'0.2.0' → (0, 2, 0). 숫자 마디가 아니면 None = 비교 포기.

    문자열 비교를 쓰면 안 된다 — '0.10.0' < '0.9.0' 이 된다.
    """
    out: list[int] = []
    for part in v.split("."):
        if not part.isdigit():
            return None
        out.append(int(part))
    return tuple(out) if out else None


def _print_version_notice(extra: list[str]) -> None:
    """원격이 **더 높을 때만** 한 줄. 실패·동률·판정 불가는 전부 침묵한다.

    '다르면'이 아니라 '더 높으면'인 이유: 개발 PC 의 체크아웃은 main 보다 앞설 수
    있고, 일부러 롤백해 둔 PC 도 있다. '다르면 알림'은 그 둘에 상시 오탐이 되고,
    상시 오탐은 곧 아무도 안 보는 줄이 된다.

    **아무것도 반환하지 않는다** — 종료코드에 개입할 수 없어야 한다. synchere.bat 은
    0/2 만 정상 종료로 보고 나머지를 30회 ANY-KEY 재시도 루프로 돌리므로, 여기서
    예외가 새면 성공한 동기화가 '실패'로 보인다. KeyboardInterrupt 까지 삼키는
    이유는 이 자리가 실행의 맨 끝, 즉 사람이 Ctrl+C 를 누르는 자리이기 때문이다.
    """
    try:
        if "--dry-run" in extra or "--unattended" in extra:
            return
        from dooray_sync import __version__ as mine

        remote = _fetch_remote_version()
        if not remote or remote == mine:
            return
        here, there = _version_tuple(mine), _version_tuple(remote)
        if here is None or there is None or there <= here:
            return
        print()
        print(f"새 버전이 있습니다: {mine} → {remote}")
        print("  갱신: 프로그램 폴더의 설치.bat 을 더블클릭하고 1(갱신)을 고르세요.")
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 — 힌트는 결과에 영향 금지
        return


def resolve_targets(root: str | Path, profiles: dict[str, dict]) -> list[tuple[str, dict]]:
    """--root가 가리키는 실행 대상 집합(모듈 docstring의 상향/하향 규칙).

    상향(품는 프로파일)이 있으면 최장 접두 일치 하나, 없으면 이 폴더 아래의
    프로파일 전부. 하향 집합은 **이름순으로 정렬**한다 — dict 순서(=config 파일
    순서)에 실행 순서를 묶으면 문서상 마지막 프로파일이 상습적으로 늦고, M3
    러너와 사람 경로가 같은 입력에서 다른 순서로 돌게 된다(설계 §2.6).
    """
    base = _norm(root)
    containing: tuple[str, dict] | None = None
    for name, info in profiles.items():
        lkey = _norm(info["root"])
        if _under(base, lkey):
            if containing is None or len(lkey) > len(_norm(containing[1]["root"])):
                containing = (name, info)
    if containing is not None:
        return [containing]
    down = [(n, i) for n, i in profiles.items() if _under(_norm(i["root"]), base)]
    return sorted(down, key=lambda t: t[0].casefold())


def main(argv: list[str]) -> int:
    args = list(argv)
    root = os.getcwd()
    if "--root" in args:
        i = args.index("--root")
        if i + 1 >= len(args):
            print("사용법: sync_here.py [--root <폴더>] [추가 인자...]")
            return 2
        root = args[i + 1]
        del args[i:i + 2]
    extra = args

    # --auto <동사>는 이 파일(단일 접점)이 소비한다 — 자식(dsync sync)까지 흘러가면
    # typer가 알 수 없는 인자로 죽고, 그 원시 종료코드가 배치의 30회 재시도 루프를
    # 깨울 수 있다(설계 §2.5).
    # 종료코드 계약(§2.4): --auto 경로는 0 또는 2만 — 1(재시도 유도)을 절대 내지 않는다.
    auto_verb: str | None = None
    auto_all = False
    if "--auto" in extra:
        i = extra.index("--auto")
        if i + 1 >= len(extra):
            print("사용법: synchere.bat --auto <on|off|status|now|loop> [--all]")
            return 2
        auto_verb = extra[i + 1]
        del extra[i:i + 2]
        if "--all" in extra:
            auto_all = True
            extra.remove("--all")

    # 설정이 아직 없어도 계속 간다 — 새 PC의 첫 등록이 설정을 만든다(자동 등록 경로).
    profiles = _load_profiles()

    if auto_verb is not None:
        from dooray_sync.auto.cli import dispatch
        # 대상 해석은 사람 경로와 **같은 함수**를 쓴다 — 상향/하향 규칙이 갈라지면
        # "이 폴더에서 켰는데 다른 게 켜졌다"가 된다.
        targets = resolve_targets(root, profiles)
        try:
            return dispatch(auto_verb, profiles=profiles, targets=targets,
                            all_=auto_all, extra=extra)
        except KeyboardInterrupt:
            print()
            print("중단했습니다.")
            return 0

    # 충돌 해결 전용 모드 — `synchere.bat --resolve`. 동기화는 하지 않는다.
    # 동기화 뒤 물음에 '아니오'로 답했거나, 창을 닫았다가 나중에 처리하려는 경우의
    # 명시적 입구다. --auto와 같은 이유로 이 파일이 인자를 소비한다(자식까지
    # 흘러가면 typer가 알 수 없는 인자로 죽는다).
    if "--resolve" in extra:
        extra.remove("--resolve")
        targets = resolve_targets(root, profiles)
        if not targets:
            print(f"이 폴더에 등록된 동기화 대상이 없습니다: {root}")
            return 2
        any_left = False
        for name, info in targets:
            n = _unresolved_count(name)
            if n == 0:
                print(f"[{name}] 미해결 충돌 없음")
                continue
            any_left = True
            print(f"[{name}] 미해결 충돌 {n}건   {info['root']}")
            _run_resolve(name)
            left = _unresolved_count(name)
            print(f"  → 남은 충돌 {left}건")
            print()
        if not any_left:
            print("처리할 충돌이 없습니다.")
        return 0

    # 정합 전용 모드 — SYNC.ps1 -Sync가 실행 전에 호출한다(규칙 구현은 이 파일 한 곳).
    # --emit-modes <파일>: 정합 후의 유효 mode를 "이름\t모드\t재등록예정(0|1)" 줄로
    # UTF-8 기록 — dry-run은 config를 안 쓰므로, SYNC.ps1 -DryRun이 미리보기를
    # 실제 실행과 같은 대상 집합으로 맞추는 유일한 통로다(콘솔 캡처는 cp949 문제).
    if "--check-markers" in extra:
        extra.remove("--check-markers")
        emit = None
        if "--emit-modes" in extra:
            i = extra.index("--emit-modes")
            if i + 1 >= len(extra):
                print("사용법: sync_here.py --check-markers [--dry-run] [--emit-modes <파일>]")
                return 2
            emit = extra[i + 1]
            del extra[i:i + 2]
        _changed, failed = reconcile_markers(profiles, dry_run="--dry-run" in extra)
        if emit:
            with open(emit, "w", encoding="utf-8", newline="\n") as f:
                for n, info in profiles.items():
                    pend = "1" if info.get("_pending_reenable") else "0"
                    f.write(f"{n}\t{info['mode']}\t{pend}\n")
        # 기록 실패 = config와 실제 마커 상태가 어긋난 채 남음 → 호출측이 중단하도록 1.
        return 1 if failed else 0

    # 통지 0단계 — **사람이 이미 보는 화면**에 무인 실행이 남긴 말을 먼저 찍는다.
    # 새 UI를 만들지 않는 것이 요점이다. 자동 실행이 보류한 것을 아는 유일한
    # 순간이 사람이 이 파일을 실행할 때이므로, 아무것도 하기 전에 꺼내 보인다.
    _print_auto_notices()

    targets = resolve_targets(root, profiles)

    if not targets:
        # 미등록 폴더 — 자동 등록한다(모듈 docstring의 유도 사슬 1→4).
        # 2026-08-10 사용자 요구: 대상 폴더를 설치 때 미리 정하지 않는다.
        # synchere.bat를 폴더에 복사해 실행하는 것이 곧 등록이다.
        abs_root = os.path.abspath(str(root))
        leaf = to_nfc(os.path.basename(abs_root))

        # 등록 금지 두 곳 — 프로그램 폴더 안의 원본(템플릿)과 드라이브 루트.
        # 원본을 그 자리에서 더블클릭하면 프로그램 폴더 전체가 원격에 올라간다.
        if _under(_norm(abs_root), _norm(REPO)):
            print("이 synchere.bat 는 프로그램 폴더 안의 원본입니다 — 여기는 동기화 대상이 아닙니다.")
            print("동기화할 폴더에 이 파일을 복사한 뒤, 복사본을 더블클릭하세요.")
            return 2
        if not leaf or os.path.dirname(abs_root) == abs_root:
            print(f"드라이브 최상위({abs_root})는 동기화 대상으로 등록할 수 없습니다.")
            print("하위 폴더에 synchere.bat 를 복사해 실행하세요.")
            return 2

        binding = _derive_from_sibling(abs_root, profiles)
        how = "형제 프로파일의 결합에서 유도"
        if binding is None:
            try:
                binding, how, why = _derive_from_drive(leaf, profiles)
            except Exception as exc:  # noqa: BLE001 — 토큰 없음·통신 오류 모두 여기로
                from dooray_sync.auth import TokenNotFound
                if isinstance(exc, TokenNotFound):
                    print("API 토큰이 등록되어 있지 않습니다. 먼저 설치(설치.bat)를 마쳐 주세요.")
                    print(str(exc))
                    return 2
                print(f"원격 조회 실패 — {type(exc).__name__}: {exc}")
                print("네트워크 문제일 수 있습니다. 잠시 후 다시 실행해 보세요.")
                return 1
            if binding is None:
                print(f"이 폴더를 자동 등록하지 못했습니다: {abs_root}")
                for line in why:
                    print(line)
                return 2
        drive_id, remote, create = binding
        return _register_and_sync(abs_root, profiles, drive_id, remote, create, how, extra)

    # 실행 전 마커↔config 정합 — 마커가 지워진 대상은 여기서 해제되어 빠지고,
    # 마커를 되살린(태그 off) 대상은 sync로 복귀해 아래 runnable에 잡힌다.
    _changed, marker_failed = reconcile_markers(dict(targets), dry_run="--dry-run" in extra)

    # 꺼진 프로파일 안의 하위 폴더에서 실행했으면 이 폴더만 따로 등록할지 묻는다.
    # 정합 기록이 실패했으면 묻지 않는다 — 화면은 '꺼짐'이어도 config 는 아직 sync 라,
    # 여기서 하위를 등록하면 같은 파일을 두 프로파일이 동기화하게 된다.
    if not marker_failed:
        reg = _offer_subfolder(root, targets, profiles, extra)
        if isinstance(reg, int):
            return reg
        if reg:
            # 등록이 끝났으면 처음부터 그 폴더에서 실행한 것처럼 이어 간다 — 같은 창에서
            # 동기화·기준선 대조·자동 동기화 질문까지 받는다(두 번 누르게 하지 않는다).
            profiles = _load_profiles()
            targets = resolve_targets(root, profiles)
            if [n for n, _ in targets] != [reg]:
                print(f"등록은 끝났지만 설정에서 '{reg}'을(를) 찾지 못했습니다 — "
                      f"이 {MARKER} 을 다시 실행하세요.")
                return 1

    runnable = [(n, i) for n, i in targets if i["mode"] == "sync"]
    for name, info in targets:
        # 정합이 방금 보고한 프로파일은 다시 설명하지 않는다 — dry-run에서
        # '해제 예정' 직후 과거형 '해제됨'이 찍히는 자기모순 방지(적대 검증 지적).
        # 하위 폴더 등록 질문이 대신 설명한 바깥 프로파일도 다시 설명하지 않는다 —
        # [제외]의 "바깥에 synchere.bat 복사" 안내는 그 질문과 정반대다.
        if (info["mode"] != "sync" and not info.get("_reconcile_reported")
                and not info.get("_explained")):
            _explain_skip(name, info)

    if not runnable:
        # 기록 실패는 여기서도 1로 끝낸다 — 2(안내성 오류)로 끝내면 배치의
        # ANY-KEY 재시도 루프가 뜨지 않아, 일시적 config 잠금이라는 재시도가
        # 정확히 유효한 상황에서 재시도가 차단된다(2차 적대 검증 지적).
        if marker_failed:
            print(f"마커 정합 기록 실패: {', '.join(marker_failed)} — config가 잠겨 "
                  f"있었을 수 있습니다. 다시 실행하면 재시도됩니다.")
            return 1
        # dry-run에서 재등록 예정뿐인 경우: 실제 실행은 sync가 재개되므로
        # 안내성 오류(2)가 아니라 0으로 끝낸다(dry-run과 실제의 종료 의미 정렬).
        if any(i.get("_pending_reenable") for _, i in targets):
            return 0
        return 2

    if len(runnable) > 1:
        print(f"이 폴더 아래 동기화 대상 {len(runnable)}개를 차례로 동기화합니다: "
              + ", ".join(n for n, _ in runnable))
        print()

    failed: list[str] = []
    for name, info in runnable:
        rc = _run_sync(name, info["root"], extra)
        if rc != 0:
            failed.append(name)
        else:
            # 사람이 직접 돌려 성공했으면 그 프로파일의 자동 통지는 해소된 것으로
            # 본다 — 보류·충돌은 방금 이 실행이 계획을 보여 주고 처리했다.
            _clear_auto_notices(name)
        print()

    # 프로파일 루프가 **전부 끝난 뒤** 한 번만 묻는다 — 루프 안에서 물으면
    # 하향 실행의 뒤쪽 프로파일이 사람 대기에 인질이 된다(설계 사유 1).
    # 순서: 삭제(sync를 통째로 막은 것) → 충돌 → 기준선. 앞의 것을 풀어야 뒤의
    # 것이 제대로 보이는 의존이 있다(삭제로 중단되면 충돌·기준선은 세지도 못한다).
    # 대량 삭제로 실패했던 프로파일이 여기서 풀렸으면 실패가 아니다 — 남겨 두면 배치가
    # [FAILED] 와 재시도를 띄운다(다시 실행하면 같은 프로파일을 또 동기화한다).
    resolved = _offer_bulk_delete(extra) or set()
    failed = [n for n in failed if n not in resolved]
    _offer_late_deletes(extra)
    _offer_resolve(extra)
    _offer_reconcile(extra)

    _offer_auto(targets, profiles, extra, failed)

    if failed:
        print(f"실패한 프로파일: {', '.join(failed)} — 다시 실행하면 실패분만 재시도됩니다.")
        return 1
    if marker_failed:
        # 화면·메모리는 '해제'인데 config는 sync로 남은 상태 — 성공(0)으로 닫으면
        # 어긋남이 조용히 굳는다. rc=1이면 배치의 재시도 루프가 일시적 잠금에 대응.
        print(f"마커 정합 기록 실패: {', '.join(marker_failed)} — config가 잠겨 "
              f"있었을 수 있습니다. 다시 실행하면 재시도됩니다.")
        return 1

    # 성공 경로에서만 조회한다. rc=1 이면 배치가 같은 창에서 최대 30회 재실행하므로
    # 여기가 아니라 위쪽에 두면 GitHub 조회도 30번 일어난다. 그리고 실패한 실행의
    # 화면에는 이미 더 급한 메시지가 있다.
    _print_version_notice(extra)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
