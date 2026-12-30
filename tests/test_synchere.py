"""tools/sync_here.py 마커↔config 정합 회귀 테스트 (2026-08-07 사용자 요구).

로컬 마커(프로파일 루트의 synchere.bat)는 등록/해제 스위치다:
  - sync 프로파일의 마커가 지워지면 자동 해제(off + 태그, soft-delete)
  - 태그 off 프로파일의 마커가 되살아나면 자동 재등록(sync 복귀)
  - push/pull/태그 없는 off(사람의 결정)는 절대 자동 전환하지 않는다
"""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from dooray_sync import config as cfg   # noqa: E402

_SH = None


def _sync_here():
    """tools/는 패키지가 아니라 파일 경로로 1회 로드해 캐시한다."""
    global _SH
    if _SH is None:
        spec = importlib.util.spec_from_file_location(
            "sync_here_under_test", REPO / "tools" / "sync_here.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _SH = mod
    return _SH


@pytest.fixture()
def cfgdir(tmp_path, monkeypatch):
    monkeypatch.setenv(cfg.ENV_CONFIG_DIR, str(tmp_path / "cfgdir"))
    return tmp_path


def _mk_profile(name: str, root: Path, mode: str, note: str = "") -> None:
    cfg.save_config(cfg.Profile(name=name, drive_id="d", local_root=str(root),
                                remote_path=f"WORK/{name}",
                                sync_mode=mode, sync_note=note))


def _root(tmp_path: Path, name: str, *, marker: bool) -> Path:
    root = tmp_path / name
    root.mkdir()
    if marker:
        (root / "synchere.bat").write_bytes(b"@echo off")
    return root


def test_sync_without_marker_is_auto_deregistered(cfgdir):
    """마커 삭제 = 동기화 대상 해제. 단 soft-delete다 — 프로파일과 기준선은 남고
    sync_mode=off + 태그 노트로 기록된다(일시 부재·재등록 대비)."""
    sh = _sync_here()
    root = _root(cfgdir, "folder", marker=False)
    _mk_profile("a", root, "sync")

    profiles = sh._load_profiles()
    changed, failed = sh.reconcile_markers(profiles)

    assert ("a", "off") in changed and not failed
    assert profiles["a"]["mode"] == "off"          # 이번 실행에서도 즉시 제외
    saved = cfg.load_config("a")
    assert saved.sync_mode == "off"
    assert saved.sync_note.startswith(sh.AUTO_OFF_PREFIX)
    assert cfg.config_exists("a")                  # 항목 삭제가 아니라 off


def test_sync_with_marker_is_untouched(cfgdir):
    sh = _sync_here()
    root = _root(cfgdir, "folder", marker=True)
    _mk_profile("a", root, "sync")

    profiles = sh._load_profiles()
    changed, failed = sh.reconcile_markers(profiles)

    assert changed == [] and failed == []
    assert cfg.load_config("a").sync_mode == "sync"


def test_dry_run_reports_but_never_writes_config(cfgdir):
    """dry-run은 config를 쓰지 않는다. 해제는 미리보기 일관성을 위해 메모리에서만
    제외하고, 재등록은 메모리에서도 하지 않는다(기록 없인 CLI 게이트가 거부하므로)."""
    sh = _sync_here()
    gone = _root(cfgdir, "gone", marker=False)
    back = _root(cfgdir, "back", marker=True)
    _mk_profile("g", gone, "sync")
    _mk_profile("b", back, "off", note=f"{sh.AUTO_OFF_PREFIX} 자동 해제")

    profiles = sh._load_profiles()
    changed, failed = sh.reconcile_markers(profiles, dry_run=True)

    assert ("g", "off") in changed and failed == []
    assert profiles["g"]["mode"] == "off"          # 메모리 제외만
    assert profiles["b"]["mode"] == "off"          # 재등록은 예고만
    assert cfg.load_config("g").sync_mode == "sync"    # 기록은 그대로
    assert cfg.load_config("b").sync_mode == "off"


def test_tagged_off_with_marker_is_reenabled(cfgdir):
    """자동 해제된 프로파일에 마커를 다시 복사하고 실행하면 sync로 복귀한다."""
    sh = _sync_here()
    root = _root(cfgdir, "folder", marker=True)
    _mk_profile("a", root, "off", note=f"{sh.AUTO_OFF_PREFIX} 2026-08-07 자동 해제")

    profiles = sh._load_profiles()
    changed, failed = sh.reconcile_markers(profiles)

    assert ("a", "sync") in changed and failed == []
    assert profiles["a"]["mode"] == "sync"
    assert cfg.load_config("a").sync_mode == "sync"


def test_manual_modes_are_never_auto_flipped(cfgdir):
    """push/pull/태그 없는 off는 사람의 결정 — 마커가 있든 없든 손대지 않는다.
    (workenv의 1GB 수신 회피·writing의 안전 보류가 더블클릭 한 번에 뒤집히면 안 됨)"""
    sh = _sync_here()
    cases = [
        ("push_nomark", "push", False),
        ("push_marked", "push", True),
        ("pull_nomark", "pull", False),
        ("off_nomark", "off", False),
        ("off_marked", "off", True),   # 태그 없는 off + 마커: 수동 결정이 이긴다
    ]
    for name, mode, marker in cases:
        _mk_profile(name, _root(cfgdir, name, marker=marker), mode, note="사람의 결정")

    profiles = sh._load_profiles()
    changed, failed = sh.reconcile_markers(profiles)

    assert changed == [] and failed == []
    for name, mode, _marker in cases:
        assert cfg.load_config(name).sync_mode == mode


def test_tagged_off_without_marker_stays_off(cfgdir):
    """자동 해제 상태에서 마커가 여전히 없으면 아무것도 바꾸지 않는다(멱등)."""
    sh = _sync_here()
    root = _root(cfgdir, "folder", marker=False)
    _mk_profile("a", root, "off", note=f"{sh.AUTO_OFF_PREFIX} 자동 해제")

    profiles = sh._load_profiles()
    changed, failed = sh.reconcile_markers(profiles)

    assert changed == [] and failed == []
    assert cfg.load_config("a").sync_mode == "off"


def test_missing_root_folder_counts_as_no_marker(cfgdir):
    """루트 폴더 자체가 사라진 경우도 마커 없음 = 해제. 존재하지 않는 폴더를
    계속 동기화 대상으로 두는 것이 더 위험하다(오프라인 드라이브 등도 soft라 복구 가능)."""
    sh = _sync_here()
    _mk_profile("a", cfgdir / "never_made", "sync")

    profiles = sh._load_profiles()
    changed, _failed = sh.reconcile_markers(profiles)

    assert ("a", "off") in changed
    assert cfg.load_config("a").sync_mode == "off"


def test_unknown_marker_state_changes_nothing(cfgdir, monkeypatch):
    """권한·잠금으로 마커 상태를 판정할 수 없으면 config를 바꾸지 않는다 —
    os.path.exists가 오류를 False로 뭉개 '백신 잠금 순간'을 삭제로 오독하던
    함정(config.py _read_doc과 같은 교훈)의 회귀 방지."""
    sh = _sync_here()
    root = _root(cfgdir, "folder", marker=True)
    _mk_profile("a", root, "sync")

    def _denied(_p):
        raise PermissionError(13, "잠김")
    monkeypatch.setattr(sh, "ext_path", _denied)

    profiles = sh._load_profiles()
    changed, failed = sh.reconcile_markers(profiles)

    assert changed == [] and failed == []
    assert profiles["a"]["mode"] == "sync"          # 메모리도 유지 — 이번 실행 계속
    assert cfg.load_config("a").sync_mode == "sync"


def test_persist_failure_is_reported_in_failed_and_stays_excluded(cfgdir, monkeypatch):
    """config 기록 실패는 failed로 보고돼야 한다(SYNC.ps1이 의존하는 유일한
    프로세스 경계 fail-closed 장치). 메모리 제외는 유지된다."""
    sh = _sync_here()
    root = _root(cfgdir, "folder", marker=False)
    _mk_profile("a", root, "sync")
    monkeypatch.setattr(cfg, "save_config",
                        lambda p: (_ for _ in ()).throw(RuntimeError("잠김")))

    profiles = sh._load_profiles()
    changed, failed = sh.reconcile_markers(profiles)

    assert failed == ["a"] and changed == []
    assert profiles["a"]["mode"] == "off"           # fail-closed: 이번 실행 제외
    # 기록은 안 됐다 — undo()는 픽스처의 ENV_CONFIG_DIR까지 되돌리므로 파일을 직접 읽는다
    import tomllib
    with open(cfg.config_path(), "rb") as f:
        assert tomllib.load(f)["profile"]["a"]["sync_mode"] == "sync"


# ---------------------------------------------------------------------------
# main() 결선 — reconcile 호출이 빠지는 mutation을 잡는 통합 테스트
# (적대 검증 지적: 단위 테스트만으로는 320행 호출을 지워도 전부 통과했다)
# ---------------------------------------------------------------------------

def test_main_deregisters_and_does_not_run_sync(cfgdir, monkeypatch):
    """마커 지운 프로파일 루트에서 실행: config에 off 기록, sync는 돌지 않고 rc 2."""
    sh = _sync_here()
    root = _root(cfgdir, "folder", marker=False)
    _mk_profile("a", root, "sync")
    calls: list[str] = []
    monkeypatch.setattr(sh, "_run_sync", lambda n, r, e: calls.append(n) or 0)

    rc = sh.main(["--root", str(root)])

    assert rc == 2 and calls == []
    saved = cfg.load_config("a")
    assert saved.sync_mode == "off"
    assert saved.sync_note.startswith(sh.AUTO_OFF_PREFIX)


def test_main_reenables_and_runs_sync(cfgdir, monkeypatch):
    """태그 off + 마커 재복사 후 실행: config sync 복귀 + 실제로 동기화가 돈다."""
    sh = _sync_here()
    root = _root(cfgdir, "folder", marker=True)
    _mk_profile("a", root, "off", note=f"{sh.AUTO_OFF_PREFIX} 자동 해제")
    calls: list[str] = []
    monkeypatch.setattr(sh, "_run_sync", lambda n, r, e: calls.append(n) or 0)

    rc = sh.main(["--root", str(root)])

    assert rc == 0 and calls == ["a"]
    assert cfg.load_config("a").sync_mode == "sync"


def test_main_dry_run_reenable_exits_zero_without_writing(cfgdir, monkeypatch):
    """재등록 예정뿐인 dry-run은 rc 0(실제 실행이 성공할 것이므로) + config 무기록."""
    sh = _sync_here()
    root = _root(cfgdir, "folder", marker=True)
    _mk_profile("a", root, "off", note=f"{sh.AUTO_OFF_PREFIX} 자동 해제")
    calls: list[str] = []
    monkeypatch.setattr(sh, "_run_sync", lambda n, r, e: calls.append(n) or 0)

    rc = sh.main(["--root", str(root), "--dry-run"])

    assert rc == 0 and calls == []
    assert cfg.load_config("a").sync_mode == "off"


def test_check_markers_exit_codes_and_emit_modes(cfgdir, monkeypatch, tmp_path):
    """--check-markers: 정상 0 / 기록 실패 1 (SYNC.ps1 중단 계약).
    --emit-modes는 유효 mode와 재등록 예정 플래그를 탭 구분으로 쓴다."""
    sh = _sync_here()
    gone = _root(cfgdir, "gone", marker=False)
    back = _root(cfgdir, "back", marker=True)
    _mk_profile("g", gone, "sync")
    _mk_profile("b", back, "off", note=f"{sh.AUTO_OFF_PREFIX} 자동 해제")

    emit = tmp_path / "modes.tsv"
    rc = sh.main(["--check-markers", "--dry-run", "--emit-modes", str(emit)])
    assert rc == 0
    rows = {ln.split("\t")[0]: ln.split("\t")[1:] for ln in
            emit.read_text(encoding="utf-8").splitlines()}
    assert rows["g"] == ["off", "0"]                # 해제 예정 → 유효 mode off
    assert rows["b"] == ["off", "1"]                # 재등록 예정 플래그
    assert cfg.load_config("g").sync_mode == "sync"  # dry-run: 기록 없음

    monkeypatch.setattr(cfg, "save_config",
                        lambda p: (_ for _ in ()).throw(RuntimeError("잠김")))
    assert sh.main(["--check-markers"]) == 1


def test_ensure_local_marker_places_and_is_idempotent(cfgdir):
    sh = _sync_here()
    root = _root(cfgdir, "folder", marker=False)
    sh._ensure_local_marker(str(root))
    assert (root / "synchere.bat").exists()
    sh._ensure_local_marker(str(root))              # 두 번째는 무해
    assert (root / "synchere.bat").read_bytes() == \
        (REPO / "synchere.bat").read_bytes()


def test_main_dry_run_reports_dereg_once_without_past_tense(cfgdir, monkeypatch, capsys):
    """dry-run 출력 자기모순 방지: '[해제 예정](기록 안 함)' 직후 과거형
    '[제외] ... 자동 해제됨'이 다시 찍히면 안 된다 — main()의 _reconcile_reported
    가드를 지우는 mutation이 2차 검증에서 침묵 생존했던 것의 회귀 테스트."""
    sh = _sync_here()
    root = _root(cfgdir, "folder", marker=False)
    _mk_profile("a", root, "sync")
    monkeypatch.setattr(sh, "_run_sync", lambda n, r, e: 0)

    sh.main(["--root", str(root), "--dry-run"])

    out = capsys.readouterr().out
    assert "[해제 예정]" in out
    assert "자동 해제됨" not in out        # _explain_skip의 과거형 중복 보고 금지


def test_main_returns_1_when_marker_persist_fails(cfgdir, monkeypatch):
    """기록 실패는 진입점과 무관하게 rc=1이어야 한다(배치 ANY-KEY 재시도 루프의
    조건). runnable이 비는 단일 대상 경로에서 rc=2로 새던 결함(2차 검증)과,
    main 끝의 rc=1 집계를 지우는 mutation이 생존하던 공백의 회귀 테스트."""
    sh = _sync_here()
    parent = cfgdir / "parent"
    parent.mkdir()
    gone = parent / "gone"
    gone.mkdir()
    ok = parent / "ok"
    ok.mkdir()
    (ok / "synchere.bat").write_bytes(b"@echo off")
    _mk_profile("gone", gone, "sync")
    _mk_profile("ok", ok, "sync")
    monkeypatch.setattr(sh, "_run_sync", lambda n, r, e: 0)
    monkeypatch.setattr(cfg, "save_config",
                        lambda p: (_ for _ in ()).throw(RuntimeError("잠김")))

    # 단일 대상(runnable 공집합) — 예전엔 2로 새서 재시도 루프가 무력화됐다
    assert sh.main(["--root", str(gone)]) == 1
    # 다른 프로파일이 성공해도 기록 실패는 1로 남는다
    assert sh.main(["--root", str(parent)]) == 1


def test_sibling_registration_places_marker(cfgdir, monkeypatch):
    """형제 유도 자동 등록 직후 루트에 마커가 놓여야 한다('등록 = 마커 ON' 불변식).
    호출 지점(main 결선)을 지우는 mutation이 생존하던 공백의 회귀 테스트."""
    import types
    sh = _sync_here()
    parent = cfgdir / "parent"
    parent.mkdir()
    sib = parent / "sib"
    sib.mkdir()
    _mk_profile("sib", sib, "sync")          # remote_path='WORK/sib' → 유도 근거
    new = parent / "newfolder"
    new.mkdir()
    monkeypatch.setattr(sh, "subprocess",
                        types.SimpleNamespace(call=lambda *a, **k: 0))
    monkeypatch.setattr(sh, "_run_sync", lambda n, r, e: 0)

    rc = sh.main(["--root", str(new)])

    assert rc == 0
    assert (new / "synchere.bat").exists()   # 없으면 다음 정합이 도로 해제한다


# ---------------------------------------------------------------------------
# set_sync_mode 연동 — 안내되는 공식 전환 경로가 마커 규칙과 어긋나지 않아야 한다
# ---------------------------------------------------------------------------

_SSM = None


def _set_sync_mode_mod():
    global _SSM
    if _SSM is None:
        spec = importlib.util.spec_from_file_location(
            "set_sync_mode_under_test", REPO / "tools" / "set_sync_mode.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _SSM = mod
    return _SSM


def test_set_sync_mode_sync_places_marker(cfgdir, monkeypatch):
    """set_sync_mode X sync를 따르면 마커가 놓여야 한다 — 없으면 다음 정합이
    방금 켠 sync를 도로 꺼서 안내 경로가 왕복 루프가 된다(적대 검증 지적)."""
    ssm = _set_sync_mode_mod()
    root = _root(cfgdir, "folder", marker=False)
    _mk_profile("a", root, "off", note="사람의 결정")
    monkeypatch.setattr(sys, "argv", ["set_sync_mode.py", "a", "sync"])

    assert ssm.main() == 0
    assert cfg.load_config("a").sync_mode == "sync"
    assert (root / "synchere.bat").exists()          # 등록 = 마커 ON 불변식


def test_set_sync_mode_explicit_set_clears_auto_tag(cfgdir, monkeypatch):
    """자동 해제 후 사람이 off를 명시하면 태그가 걷혀야 한다 — 태그가 남으면
    GDrive 복원 등으로 마커가 되살아난 순간 자동 재등록이 결정을 뒤집는다."""
    sh = _sync_here()
    ssm = _set_sync_mode_mod()
    root = _root(cfgdir, "folder", marker=False)
    _mk_profile("a", root, "off", note=f"{sh.AUTO_OFF_PREFIX} 자동 해제")
    monkeypatch.setattr(sys, "argv", ["set_sync_mode.py", "a", "off"])

    assert ssm.main() == 0
    saved = cfg.load_config("a")
    assert saved.sync_mode == "off"
    assert not saved.sync_note.startswith(sh.AUTO_OFF_PREFIX)

    # 이제 마커가 되살아나도 자동 재등록되지 않는다
    (root / "synchere.bat").write_bytes(b"@echo off")
    profiles = sh._load_profiles()
    changed, _failed = sh.reconcile_markers(profiles)
    assert changed == []
    assert cfg.load_config("a").sync_mode == "off"


def test_leaving_sync_clears_that_folders_auto_notices(cfgdir, monkeypatch):
    """sync 가 아니게 되면 자동 루프가 그 폴더를 다시 돌지 않는다 — 통지를 지울 성공
    실행이 오지 않으므로 바꾸는 순간 지운다. 마커 정합(_set_mode)과 set_sync_mode 둘 다."""
    from dooray_sync.auto import notify

    sh = _sync_here()
    ssm = _set_sync_mode_mod()
    _mk_profile("a", _root(cfgdir, "a", marker=False), "sync")
    _mk_profile("b", _root(cfgdir, "b", marker=True), "sync")
    _mk_profile("c", _root(cfgdir, "c", marker=True), "sync")

    notify.add("a", "conflicts", "충돌")
    notify.add("b", "held", "보류")
    notify.add("c", "error", "오류")

    sh.reconcile_markers(sh._load_profiles())         # a: 마커 없음 → 자동 해제(off)
    monkeypatch.setattr(sys, "argv", ["set_sync_mode.py", "b", "push"])
    assert ssm.main() == 0
    monkeypatch.setattr(sys, "argv", ["set_sync_mode.py", "c", "sync"])
    assert ssm.main() == 0                            # sync 로 두는 것은 지우지 않는다

    assert [i["profile"] for i in notify.load()] == ["c"]


# ---------------------------------------------------------------------------
# 자동 등록 유도 사슬 (2026-08-10 사용자 요구: 설치 때 폴더를 미리 정하지 않는다)
# ---------------------------------------------------------------------------


class _FakeChild:
    """iter_children이 돌려주는 RemoteFile의 최소 대역."""

    def __init__(self, name: str, is_dir: bool, cid: str = "") -> None:
        self.name = name
        self.is_dir = is_dir
        self.id = cid or name


class _FakeAPI:
    """개인 드라이브 한 개 + 폴더 트리. children은 {folder_id: [_FakeChild]}.

    listed에 조회한 폴더 id를 기록한다 — 조회 폭발(성능 회귀)을 테스트가 잡는다.
    """

    def __init__(self, children, drives=None):
        self._children = children
        self._drives = drives if drives is not None else [{"id": "d1", "name": "내 드라이브"}]
        self.listed: list[str] = []

    def list_drives(self, *a, **k):
        return self._drives

    def find_root_folder(self, drive_id):
        return "root"

    def iter_children(self, drive_id, fid):
        self.listed.append(fid)
        return iter(self._children.get(fid, []))

    def find_child_by_name(self, drive_id, parent_id, name):
        # 실제 DriveAPI와 같이 iter_children을 거친다 — 조회 비용이 listed에 잡혀야
        # 성능 회귀 테스트가 의미를 갖는다.
        for c in self.iter_children(drive_id, parent_id):
            if c.name == name:
                return c
        return None


def _patch_drive(monkeypatch, sh, api):
    """_derive_from_drive가 쓰는 세 진입점(클라이언트·API·토큰)을 대역으로."""
    import contextlib
    import types

    @contextlib.contextmanager
    def _client(_base, _token):
        yield object()

    monkeypatch.setitem(sys.modules, "dooray_sync.api.client",
                        types.SimpleNamespace(DoorayClient=_client))
    monkeypatch.setitem(sys.modules, "dooray_sync.api.drive",
                        types.SimpleNamespace(DriveAPI=lambda _c: api))
    monkeypatch.setitem(sys.modules, "dooray_sync.auth",
                        types.SimpleNamespace(get_token=lambda: "t",
                                              TokenNotFound=RuntimeError))


def _capture_init(monkeypatch, sh):
    """init 서브프로세스 인자를 잡아 둔다(실제 등록은 하지 않는다)."""
    import types
    seen: list[list[str]] = []

    def _call(cmd, **k):
        seen.append(list(cmd))
        return 0

    monkeypatch.setattr(sh, "subprocess", types.SimpleNamespace(call=_call))
    monkeypatch.setattr(sh, "_run_sync", lambda n, r, e: 0)
    return seen


def test_remote_marker_match_binds_without_create(cfgdir, monkeypatch):
    """다른 PC가 동기화하던 동명 원격 폴더(마커 있음)에 결합 — 새로 만들지 않는다.
    --create-remote가 붙으면 빈 폴더가 새로 생겨 pull이 0건을 받고 정상처럼 보인다."""
    sh = _sync_here()
    api = _FakeAPI({
        "root": [_FakeChild("WORK", True, "work")],
        "work": [_FakeChild("보고서", True, "rep")],
        "rep": [_FakeChild("synchere.bat", False)],
    })
    _patch_drive(monkeypatch, sh, api)
    seen = _capture_init(monkeypatch, sh)
    target = cfgdir / "보고서"
    target.mkdir()

    assert sh.main(["--root", str(target)]) == 0
    assert "--remote-path" in seen[0]
    assert seen[0][seen[0].index("--remote-path") + 1] == "WORK/보고서"
    assert "--create-remote" not in seen[0]


def test_toplevel_same_name_binds_without_create(cfgdir, monkeypatch):
    """마커는 없지만 최상위에 동명 폴더가 있으면 결합(웹에서 만들어 둔 폴더)."""
    sh = _sync_here()
    api = _FakeAPI({"root": [_FakeChild("근무환경", True, "we")], "we": []})
    _patch_drive(monkeypatch, sh, api)
    seen = _capture_init(monkeypatch, sh)
    target = cfgdir / "근무환경"
    target.mkdir()

    assert sh.main(["--root", str(target)]) == 0
    assert seen[0][seen[0].index("--remote-path") + 1] == "근무환경"
    assert "--create-remote" not in seen[0]


def test_no_match_creates_new_remote_folder(cfgdir, monkeypatch):
    """원격에 같은 이름이 없으면 최상위에 새로 만든다 — 여기서만 --create-remote."""
    sh = _sync_here()
    api = _FakeAPI({"root": [_FakeChild("다른폴더", True, "x")], "x": []})
    _patch_drive(monkeypatch, sh, api)
    seen = _capture_init(monkeypatch, sh)
    target = cfgdir / "새폴더"
    target.mkdir()

    assert sh.main(["--root", str(target)]) == 0
    assert seen[0][seen[0].index("--remote-path") + 1] == "새폴더"
    assert "--create-remote" in seen[0]


def test_ambiguous_remote_markers_refuse_to_bind(cfgdir, monkeypatch):
    """동명 마커 폴더가 여럿이면 자동 결합하지 않는다 — 오결합이 조용히 굳는다."""
    sh = _sync_here()
    api = _FakeAPI({
        "root": [_FakeChild("A", True, "a"), _FakeChild("B", True, "b")],
        "a": [_FakeChild("공유", True, "a1")],
        "b": [_FakeChild("공유", True, "b1")],
        "a1": [_FakeChild("synchere.bat", False)],
        "b1": [_FakeChild("synchere.bat", False)],
    })
    _patch_drive(monkeypatch, sh, api)
    seen = _capture_init(monkeypatch, sh)
    target = cfgdir / "공유"
    target.mkdir()

    assert sh.main(["--root", str(target)]) == 2
    assert seen == []          # 등록이 일어나면 안 된다


def test_sibling_derivation_wins_over_drive_lookup(cfgdir, monkeypatch):
    """형제 유도가 있으면 원격 조회를 하지 않는다 — 이미 확정된 결합이 더 정확하고,
    수천 폴더 BFS(폴더당 ~0.4초)를 매번 도는 것도 피해야 한다."""
    sh = _sync_here()

    def _boom(*a, **k):
        raise AssertionError("형제 유도가 있으면 드라이브 조회를 하면 안 된다")

    monkeypatch.setattr(sh, "_derive_from_drive", _boom)
    seen = _capture_init(monkeypatch, sh)
    parent = cfgdir / "parent"
    parent.mkdir()
    sib = parent / "sib"
    sib.mkdir()
    _mk_profile("sib", sib, "sync")          # remote_path='WORK/sib'
    target = parent / "새폴더"
    target.mkdir()

    assert sh.main(["--root", str(target)]) == 0
    assert seen[0][seen[0].index("--remote-path") + 1] == "WORK/새폴더"


def test_repo_copy_refuses_to_register(cfgdir, monkeypatch):
    """프로그램 폴더 안의 원본을 그 자리에서 실행하면 등록하지 않는다 —
    등록되면 프로그램 폴더 전체(.git 포함)가 원격으로 올라간다."""
    sh = _sync_here()
    seen = _capture_init(monkeypatch, sh)
    monkeypatch.setattr(sh, "_derive_from_drive",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("조회 금지")))

    assert sh.main(["--root", str(REPO / "tools")]) == 2
    assert seen == []


def test_drive_root_refuses_to_register(cfgdir, monkeypatch):
    """드라이브 루트(D 드라이브 최상위)는 등록 대상이 아니다 — 디스크 전체가 대상이 된다."""
    sh = _sync_here()
    seen = _capture_init(monkeypatch, sh)
    drive_root = os.path.splitdrive(str(cfgdir))[0] + os.sep

    assert sh.main(["--root", drive_root]) == 2
    assert seen == []


def test_no_config_still_registers(cfgdir, monkeypatch):
    """설정이 아직 없는 새 PC에서도 첫 등록이 되어야 한다 — 예전 코드는 여기서
    '설정 파일이 없습니다'로 끝나 새 방식의 첫 폴더를 영원히 등록하지 못했다."""
    sh = _sync_here()
    api = _FakeAPI({"root": []})
    _patch_drive(monkeypatch, sh, api)
    seen = _capture_init(monkeypatch, sh)
    target = cfgdir / "첫폴더"
    target.mkdir()

    assert sh._load_profiles() == {}      # 설정 없음이 전제
    assert sh.main(["--root", str(target)]) == 0
    assert seen[0][seen[0].index("--remote-path") + 1] == "첫폴더"


def test_dry_run_registers_nothing(cfgdir, monkeypatch):
    """--dry-run은 등록도 동기화도 하지 않는다(기존 계약 유지)."""
    sh = _sync_here()
    api = _FakeAPI({"root": []})
    _patch_drive(monkeypatch, sh, api)
    seen = _capture_init(monkeypatch, sh)
    target = cfgdir / "폴더"
    target.mkdir()

    assert sh.main(["--root", str(target), "--dry-run"]) == 0
    assert seen == []
    assert not (target / "synchere.bat").exists()


def test_lookup_does_not_list_every_folder(cfgdir, monkeypatch):
    """이름이 다른 폴더의 내용은 조회하지 않는다 — 마커를 순회 중에 확인하던
    예전 구현은 조회 수가 폴더 수와 같아져, 실제 드라이브(깊이 2에 124폴더)에서
    더블클릭이 5분을 넘겨도 끝나지 않았다(2026-08-10 실측). 성능 회귀 방지."""
    sh = _sync_here()
    # 최상위에 폴더 30개. 그중 'WORK' 안에만 목표 이름이 있다.
    children = {"root": [_FakeChild(f"top{i}", True, f"t{i}") for i in range(30)]}
    children["root"].append(_FakeChild("WORK", True, "work"))
    for i in range(30):
        children[f"t{i}"] = [_FakeChild(f"sub{i}", True, f"s{i}")]
    children["work"] = [_FakeChild("목표", True, "goal")]
    children["goal"] = [_FakeChild("synchere.bat", False)]
    api = _FakeAPI(children)
    _patch_drive(monkeypatch, sh, api)
    seen = _capture_init(monkeypatch, sh)
    target = cfgdir / "목표"
    target.mkdir()

    assert sh.main(["--root", str(target)]) == 0
    assert seen[0][seen[0].index("--remote-path") + 1] == "WORK/목표"
    # 이름 탐색은 깊이 0~1(=root + 최상위 31개)만, 마커 확인은 후보 1개만.
    assert "s0" not in api.listed          # 깊이 2 폴더는 열지 않는다
    assert api.listed.count("goal") == 1   # 후보만 한 번 더 조회


def test_profile_name_is_ascii_safe_for_korean_folders(cfgdir):
    """한국어 폴더명에서도 config가 받는 이름이 나와야 한다. isalnum()은 한글에
    True라 'SW통계'가 그대로 통과했고, init이 ValueError로 죽었다(2026-08-10 실측).
    한국어 폴더가 기본인 환경이라 이 경로가 사실상 항상 걸린다."""
    import re
    sh = _sync_here()
    ok = re.compile(r"^[A-Za-z0-9._-]+$")   # config._PROFILE_NAME_RE 와 동일

    for leaf in ("SW통계", "근무환경", "spri 2025", "보고서", "..", "___"):
        name = sh._new_profile_name(leaf, {})
        assert ok.match(name), f"{leaf!r} -> {name!r} 는 config가 거부한다"
        cfg._check_profile_name(name)       # 실제 검증기를 그대로 통과해야 한다

    assert sh._new_profile_name("SW통계", {}) == "SW"       # ASCII가 남으면 살린다
    assert sh._new_profile_name("근무환경", {}) == "folder"  # 남는 게 없으면 폴백


def test_profile_name_avoids_existing_profiles(cfgdir):
    """이름이 겹치면 숫자를 붙인다 — 겹치면 init이 '이미 있습니다'로 거부한다."""
    sh = _sync_here()
    _mk_profile("folder", cfgdir / "a", "sync")

    assert sh._new_profile_name("근무환경", sh._load_profiles()) == "folder2"


def test_korean_folder_registers_end_to_end(cfgdir, monkeypatch):
    """한국어 폴더 자동 등록이 init까지 도달하고, 넘기는 -p 값이 유효해야 한다."""
    sh = _sync_here()
    api = _FakeAPI({"root": [_FakeChild("근무환경", True, "we")], "we": []})
    _patch_drive(monkeypatch, sh, api)
    seen = _capture_init(monkeypatch, sh)
    target = cfgdir / "근무환경"
    target.mkdir()

    assert sh.main(["--root", str(target)]) == 0
    cfg._check_profile_name(seen[0][seen[0].index("-p") + 1])
    assert seen[0][seen[0].index("--remote-path") + 1] == "근무환경"


# ---------------------------------------------------------------------------
# 미해결 충돌 안내 · 대화식 resolve 결선
#
# 이 절이 없으면 호출 지점(_run_sync 안의 _note_conflicts, main·_register_and_sync
# 안의 _offer_resolve)을 지우는 mutation이 그대로 생존한다 — 이 저장소가 반복해
# 겪은 '결선 공백' 유형이다(test_sibling_registration_places_marker와 같은 사유).
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _clear_pending():
    """_PENDING_CONFLICTS는 모듈 전역이다 — 테스트 간에 새면 판정이 섞인다."""
    sh = _sync_here()
    sh._PENDING_CONFLICTS.clear()
    yield
    sh._PENDING_CONFLICTS.clear()


def _mk_state_db(name: str, unresolved: int, *, resolved: int = 0) -> Path:
    """conflicts 테이블만 가진 최소 상태 DB — _unresolved_count의 질의만 검증한다."""
    import sqlite3

    path = Path(cfg.db_path(name))
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE conflicts (id INTEGER PRIMARY KEY, resolved INTEGER)")
        conn.executemany("INSERT INTO conflicts (resolved) VALUES (?)",
                         [(0,)] * unresolved + [(1,)] * resolved)
        conn.commit()
    finally:
        conn.close()
    return path


def test_unresolved_count_missing_db_is_zero_and_creates_nothing(cfgdir):
    """DB가 없으면 0. **파일을 만들면 안 된다** — 빈 DB가 생기면 무인 편입 게이트의
    '상태 DB 없음' 판정(auto/gate.py)이 다음부터 통과해 버린다."""
    sh = _sync_here()
    assert sh._unresolved_count("nodb") == 0
    assert not Path(cfg.db_path("nodb")).exists()


def test_unresolved_count_counts_only_unresolved(cfgdir):
    sh = _sync_here()
    _mk_state_db("a", 3, resolved=2)
    assert sh._unresolved_count("a") == 3


def test_unresolved_count_swallows_any_failure(cfgdir):
    """손상된 DB든 스키마 불일치든 0으로 떨어져야 한다 — 안내는 부수 기능이고,
    여기서 예외가 나면 성공한 동기화가 rc 1이 되어 배치의 30회 재시도 루프가
    성공한 실행에 대해 돈다."""
    sh = _sync_here()
    path = Path(cfg.db_path("broken"))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"this is not a sqlite file")
    assert sh._unresolved_count("broken") == 0


def test_note_conflicts_records_only_when_positive(cfgdir):
    sh = _sync_here()
    _mk_state_db("zero", 0)
    _mk_state_db("some", 2)
    sh._note_conflicts("zero", "C:\\zero")
    assert sh._PENDING_CONFLICTS == []
    sh._note_conflicts("some", "C:\\some")
    assert sh._PENDING_CONFLICTS == [("some", "C:\\some", 2)]


@pytest.mark.parametrize("answer,expected", [
    ("y", True), ("Y", True), ("yes", True), ("YES", True),
    ("n", False), ("", False), ("아니오", False), ("both", False),
])
def test_ask_yes_no_only_yes_means_yes(monkeypatch, answer, expected):
    sh = _sync_here()
    monkeypatch.setattr("builtins.input", lambda *a, **k: answer)
    assert sh._ask_yes_no("? ") is expected


@pytest.mark.parametrize("exc", [EOFError, KeyboardInterrupt, OSError, ValueError])
def test_ask_yes_no_treats_every_failure_as_no(monkeypatch, exc):
    """EOF·Ctrl+C는 '아니오'다. 여기서 예외가 새면 성공한 동기화가 뒤집힌다."""
    sh = _sync_here()

    def _boom(*a, **k):
        raise exc()

    monkeypatch.setattr("builtins.input", _boom)
    assert sh._ask_yes_no("? ") is False


def test_ask_yes_no_survives_none_streams(monkeypatch):
    """pythonw(콘솔 없음)에서는 sys.stdin/stdout이 None이다 — 맨몸 isatty()는
    AttributeError로 죽는다(이 파일이 stdout/stderr를 방어하는 것과 같은 사유)."""
    sh = _sync_here()
    monkeypatch.setattr(sys, "stdin", None)
    assert sh._ask_yes_no("? ") is False


def test_offer_resolve_is_noop_when_nothing_pending(monkeypatch):
    sh = _sync_here()
    asked = []
    monkeypatch.setattr(sh, "_ask_yes_no", lambda q: asked.append(q) or False)
    sh._offer_resolve([])
    assert asked == []


@pytest.mark.parametrize("flag", ["--dry-run", "--unattended"])
def test_offer_resolve_reports_without_asking_when_not_interactive(monkeypatch, capsys, flag):
    """dry-run은 아무것도 바꾸지 않고, --unattended는 사람이 없다 — 둘 다 묻지 않는다."""
    sh = _sync_here()
    asked, ran = [], []
    monkeypatch.setattr(sh, "_ask_yes_no", lambda q: asked.append(q) or True)
    monkeypatch.setattr(sh, "_run_resolve", lambda n: ran.append(n) or 0)
    sh._PENDING_CONFLICTS.append(("a", "C:\\a", 2))

    sh._offer_resolve([flag])

    assert asked == [] and ran == []
    assert "미해결 충돌 2건" in capsys.readouterr().out


def test_offer_resolve_answer_no_does_not_launch(monkeypatch, capsys):
    sh = _sync_here()
    ran = []
    monkeypatch.setattr(sh, "_ask_yes_no", lambda q: False)
    monkeypatch.setattr(sh, "_run_resolve", lambda n: ran.append(n) or 0)
    sh._PENDING_CONFLICTS.append(("a", "C:\\a", 1))

    sh._offer_resolve([])

    assert ran == []
    assert "dsync resolve -p a" in capsys.readouterr().out


def test_offer_resolve_answer_yes_launches_and_reports_remaining(monkeypatch, capsys):
    """resolve의 종료코드는 수렴의 증거가 아니다 — **다시 센 건수**로 말해야 한다."""
    sh = _sync_here()
    ran = []
    monkeypatch.setattr(sh, "_ask_yes_no", lambda q: True)
    monkeypatch.setattr(sh, "_run_resolve", lambda n: ran.append(n) or 0)
    monkeypatch.setattr(sh, "_unresolved_count", lambda n: 1)   # 처리 후에도 남았다
    sh._PENDING_CONFLICTS.append(("a", "C:\\a", 3))

    sh._offer_resolve([])

    assert ran == ["a"]
    assert "남은 충돌 1건" in capsys.readouterr().out


def test_offer_resolve_never_raises(monkeypatch, capsys):
    """자식이 어떤 식으로 죽어도 종료코드를 오염시키지 않는다."""
    sh = _sync_here()

    def _boom(_name):
        raise RuntimeError("자식 폭발")

    monkeypatch.setattr(sh, "_ask_yes_no", lambda q: True)
    monkeypatch.setattr(sh, "_run_resolve", _boom)
    sh._PENDING_CONFLICTS.append(("a", "C:\\a", 1))

    sh._offer_resolve([])     # 예외가 새면 이 줄에서 테스트가 깨진다

    assert "영향 없음" in capsys.readouterr().out


def test_offer_resolve_drains_pending(monkeypatch):
    """두 번 불러도 두 번 묻지 않는다 — _register_and_sync와 main이 둘 다 부른다."""
    sh = _sync_here()
    asked = []
    monkeypatch.setattr(sh, "_ask_yes_no", lambda q: asked.append(q) or False)
    sh._PENDING_CONFLICTS.append(("a", "C:\\a", 1))

    sh._offer_resolve([])
    sh._offer_resolve([])

    assert len(asked) == 1


@pytest.mark.parametrize("rc,extra,expected", [
    (0, [], ["a"]),                 # 성공 → 센다
    (1, [], []),                    # 실패한 sync 뒤에는 아무 안내도 하지 않는다
    (0, ["--dry-run"], []),         # dry-run은 세지도 않는다
])
def test_run_sync_notes_conflicts_only_on_real_success(monkeypatch, rc, extra, expected):
    """결선: _run_sync 안의 _note_conflicts 호출을 지우면 이 테스트가 깨진다."""
    import types
    sh = _sync_here()
    noted = []
    monkeypatch.setattr(sh, "subprocess",
                        types.SimpleNamespace(call=lambda *a, **k: rc))
    monkeypatch.setattr(sh, "_ensure_marker", lambda n: None)
    monkeypatch.setattr(sh, "_note_conflicts", lambda n, r: noted.append(n))

    assert sh._run_sync("a", "C:\\a", list(extra)) == rc
    assert noted == expected


def test_main_offers_resolve_after_the_loop(cfgdir, monkeypatch):
    """결선: main()의 _offer_resolve 호출을 지우면 이 테스트가 깨진다."""
    sh = _sync_here()
    root = _root(cfgdir, "folder", marker=True)
    _mk_profile("a", root, "sync")
    offered = []
    monkeypatch.setattr(sh, "_run_sync", lambda n, r, e: 0)
    monkeypatch.setattr(sh, "_offer_resolve", lambda e: offered.append(tuple(e)))

    assert sh.main(["--root", str(root)]) == 0
    assert offered == [()]


def test_resolve_flag_resolves_without_syncing(cfgdir, monkeypatch, capsys):
    """`synchere.bat --resolve` — 동기화는 하지 않고 충돌만 처리한다."""
    sh = _sync_here()
    root = _root(cfgdir, "folder", marker=True)
    _mk_profile("a", root, "sync")
    synced, resolved = [], []
    monkeypatch.setattr(sh, "_run_sync", lambda n, r, e: synced.append(n) or 0)
    monkeypatch.setattr(sh, "_run_resolve", lambda n: resolved.append(n) or 0)
    monkeypatch.setattr(sh, "_unresolved_count", lambda n: 2)

    assert sh.main(["--root", str(root), "--resolve"]) == 0
    assert synced == [] and resolved == ["a"]
    assert "미해결 충돌 2건" in capsys.readouterr().out


def test_resolve_flag_says_nothing_to_do_when_clean(cfgdir, monkeypatch, capsys):
    sh = _sync_here()
    root = _root(cfgdir, "folder", marker=True)
    _mk_profile("a", root, "sync")
    resolved = []
    monkeypatch.setattr(sh, "_run_resolve", lambda n: resolved.append(n) or 0)
    monkeypatch.setattr(sh, "_unresolved_count", lambda n: 0)

    assert sh.main(["--root", str(root), "--resolve"]) == 0
    assert resolved == []
    assert "처리할 충돌이 없습니다" in capsys.readouterr().out


# --------------------------------------------------------------------------
# 새 버전 알림 (배포 전략 항목 C)
# --------------------------------------------------------------------------
# 이 기능의 나쁜 실패는 '알림이 안 뜨는 것'이 아니라 **동기화를 망가뜨리는 것**이다.
# synchere.bat 은 0/2 만 정상 종료로 보고 나머지를 30회 ANY-KEY 재시도 루프로
# 돌리므로, 힌트 하나가 예외를 흘리면 성공한 동기화가 [FAILED] 로 보인다.
# 그래서 여기서 제일 중요한 것은 '알림이 뜬다'가 아니라 '무슨 일이 있어도 rc=0'이다.


@pytest.fixture()
def fake_httpx(monkeypatch):
    """httpx 를 대역으로 갈아끼운다 — 실제 소켓을 여는 테스트는 만들지 않는다.

    치환 전에 진짜 `dooray_sync.api.client` 를 먼저 로드한다. 그 모듈이 대역 httpx
    로 재실행되면 안 되기 때문이다(그리고 그 import 가 곧 truststore 주입이다).
    """
    import types

    import dooray_sync.api.client  # noqa: F401

    def _install(status: int = 200, content: bytes = b""):
        calls: list[dict] = []

        def get(url, **kw):
            calls.append({"url": url, **kw})
            return types.SimpleNamespace(status_code=status, content=content)

        monkeypatch.setitem(sys.modules, "httpx",
                            types.SimpleNamespace(get=get, Timeout=lambda **kw: kw))
        return calls

    return _install


# 실제 파일과 같은 모양 — 한국어 주석과 em dash 를 포함한다(cp949 로 디코딩 불가).
VERSION_FILE = (
    '"""dooray_sync — Dooray Drive 로컬 동기화 CLI."""\n'
    "# 릴리스마다 올릴 것 — 이 값이 멈춰 있으면 무엇이 깔렸는지 알 수 없다\n"
    '__version__ = "9.9.9"\n'
).encode("utf-8")


def test_fetch_parses_the_version_from_a_utf8_korean_file(fake_httpx):
    """대상 파일은 한국어 주석 때문에 cp949 로 디코딩되지 않는다(실측).
    로케일 코덱에 맡기면 UnicodeDecodeError 로 죽는 자리다."""
    sh = _sync_here()
    fake_httpx(200, VERSION_FILE)
    assert sh._fetch_remote_version() == "9.9.9"


def test_fetch_sends_no_authorization_header(fake_httpx):
    """DoorayClient 를 재사용하면 기본 헤더의 Dooray 토큰이 GitHub 로 나간다.
    이 테스트가 그 재사용을 막는 결선이다."""
    sh = _sync_here()
    calls = fake_httpx(200, VERSION_FILE)
    sh._fetch_remote_version()
    assert calls, "요청이 나가지 않았다"
    assert "headers" not in calls[0], f"헤더가 실렸다: {calls[0]}"


def test_fetch_rejects_a_proxy_login_page(fake_httpx):
    """프록시 로그인 페이지는 200 으로 HTML 을 돌려준다. 기대 페이로드가 509바이트라
    설치.bat 의 '하한' 수법을 못 쓰고 상한으로 거른다."""
    sh = _sync_here()
    fake_httpx(200, b"<html>" + b"x" * 5000 + b"</html>")
    assert sh._fetch_remote_version() is None


def test_fetch_rejects_non_200(fake_httpx):
    sh = _sync_here()
    fake_httpx(404, VERSION_FILE)
    assert sh._fetch_remote_version() is None


def test_fetch_ignores_a_body_without_the_anchor(fake_httpx):
    """느슨한 패턴이면 본문 어딘가의 문자열을 '새 버전'으로 발표하게 된다."""
    sh = _sync_here()
    fake_httpx(200, b'print("__version__ = 1.2.3")\n')
    assert sh._fetch_remote_version() is None


def test_version_tuple_orders_numerically_not_lexically():
    """문자열 비교를 쓰면 '0.10.0' < '0.9.0' 이 된다."""
    sh = _sync_here()
    assert sh._version_tuple("0.10.0") > sh._version_tuple("0.9.0")
    assert sh._version_tuple("0.2.0rc1") is None      # 판정 포기 = 침묵


def _notice_root(cfgdir, monkeypatch, sh) -> Path:
    root = _root(cfgdir, "folder", marker=True)
    _mk_profile("a", root, "sync")
    monkeypatch.setattr(sh, "_run_sync", lambda n, r, e: 0)
    return root


def test_notice_prints_when_remote_is_newer(cfgdir, monkeypatch, capsys):
    sh = _sync_here()
    root = _notice_root(cfgdir, monkeypatch, sh)
    monkeypatch.setattr(sh, "_fetch_remote_version", lambda: "99.0.0")

    assert sh.main(["--root", str(root)]) == 0
    assert "새 버전" in capsys.readouterr().out


def test_notice_is_silent_when_remote_is_not_newer(cfgdir, monkeypatch, capsys):
    """개발 PC 의 체크아웃은 main 보다 앞설 수 있고, 일부러 롤백해 둔 PC 도 있다.
    '다르면 알림'이면 그 둘에 상시 오탐이 되고, 상시 오탐은 아무도 안 보는 줄이 된다."""
    sh = _sync_here()
    root = _notice_root(cfgdir, monkeypatch, sh)
    monkeypatch.setattr(sh, "_fetch_remote_version", lambda: "0.0.1")

    assert sh.main(["--root", str(root)]) == 0
    assert "새 버전" not in capsys.readouterr().out


def test_notice_failure_never_changes_the_exit_code(cfgdir, monkeypatch, capsys):
    """가장 중요한 성질 — 조회가 터져도 성공한 동기화는 0 으로 끝나야 한다."""
    sh = _sync_here()
    root = _notice_root(cfgdir, monkeypatch, sh)

    def boom():
        raise RuntimeError("끊김")

    monkeypatch.setattr(sh, "_fetch_remote_version", boom)
    assert sh.main(["--root", str(root)]) == 0
    assert "새 버전" not in capsys.readouterr().out


def test_notice_survives_keyboard_interrupt(cfgdir, monkeypatch):
    """실행의 맨 끝은 사람이 Ctrl+C 를 누르는 자리다. KeyboardInterrupt 는
    Exception 이 아니라서 `except Exception` 만으로는 새어 나간다."""
    sh = _sync_here()
    root = _notice_root(cfgdir, monkeypatch, sh)

    def interrupted():
        raise KeyboardInterrupt

    monkeypatch.setattr(sh, "_fetch_remote_version", interrupted)
    assert sh.main(["--root", str(root)]) == 0


def test_notice_is_skipped_on_dry_run(cfgdir, monkeypatch):
    """--dry-run 은 아무것도 바꾸지 않는 실행이다. 네트워크를 탈 이유가 없다."""
    sh = _sync_here()
    root = _notice_root(cfgdir, monkeypatch, sh)
    called: list[int] = []
    monkeypatch.setattr(sh, "_fetch_remote_version",
                        lambda: called.append(1) or "99.0.0")

    assert sh.main(["--root", str(root), "--dry-run"]) == 0
    assert called == []


def test_main_checks_the_version_after_the_loop(cfgdir, monkeypatch):
    """결선: main()의 _print_version_notice 호출을 지우면 이 테스트가 깨진다."""
    sh = _sync_here()
    root = _notice_root(cfgdir, monkeypatch, sh)
    seen: list[tuple] = []
    monkeypatch.setattr(sh, "_print_version_notice", lambda e: seen.append(tuple(e)))

    assert sh.main(["--root", str(root)]) == 0
    assert seen == [()]
