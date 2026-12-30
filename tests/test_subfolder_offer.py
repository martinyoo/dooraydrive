"""꺼진 프로파일 안의 하위 폴더 — synchere.bat 이 그 자리에서 "이 폴더만 따로 등록할까요?"를
묻는다(2026-11-19).

계기: WORK 전체 동기화를 끄고(synchere.bat 삭제) 하위 폴더 spri 2026·2027 만 켜려던
사용자가 하위 폴더의 synchere.bat 을 눌렀더니, 바깥 WORK 의 [제외] 안내 — "재등록:
WORK 에 synchere.bat 복사 후 실행" — 만 나왔다. 원하는 것과 **정반대** 안내였고, 남은 길은
`dsync init` 을 직접 치는 것뿐이었다(AGENTS.md §화면이 명령을 시키면).

여기서 고정하는 것:
  - 묻는 조건: 바깥이 꺼져(off) 있고, 실행한 폴더가 그 아래이며, 그 아래에 다른 프로파일이
    없을 때만. push/pull·sync 바깥, 바깥 루트 자신, 무인 실행에서는 묻지 않는다.
  - 기본값 '아니오' — 빈 입력·EOF 는 아무것도 바꾸지 않는다.
  - 원격 경로는 바깥 결합에서 유도한다(바깥 원격 + 로컬 상대 경로).
  - 등록 뒤 같은 창에서 이어서 동기화한다(두 번 누르게 하지 않는다).
  - 바깥이 [synchere-off] 면 사람의 off 로 굳힌다(마커가 돌아와 바깥이 다시 켜지면 겹친다).
"""
from __future__ import annotations

import builtins
import importlib.util
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from dooray_sync import config as cfg   # noqa: E402

_SH = None


def _sync_here():
    global _SH
    if _SH is None:
        spec = importlib.util.spec_from_file_location(
            "sync_here_subfolder_under_test", REPO / "tools" / "sync_here.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _SH = mod
    return _SH


HUMAN_OFF = "2026-11-19 수동 off 설정"


def _make_work(tmp_path: Path, *, mode: str = "off", note: str = HUMAN_OFF,
          work_marker: bool = False) -> tuple[Path, Path]:
    work = tmp_path / "WORK"
    sub = work / "spri 2026"
    sub.mkdir(parents=True)
    (sub / "synchere.bat").write_bytes(b"@echo off")
    if work_marker:
        (work / "synchere.bat").write_bytes(b"@echo off")
    cfg.save_config(cfg.Profile(name="WORK", drive_id="D1", local_root=str(work),
                                remote_path="WORK", sync_mode=mode, sync_note=note))
    return work, sub


class _Env:
    """main() 의 바깥 세계 — init 자식·동기화 자식·자동 동기화 질문·버전 조회."""

    def __init__(self, monkeypatch, sh, *, answer="y", init_rc=0) -> None:
        self.inits: list[list[str]] = []
        self.synced: list[str] = []
        self.auto_offers: list[list[str]] = []
        self.asked: list[str] = []

        def fake_call(cmd, **_kw):
            self.inits.append(list(cmd))
            if init_rc == 0:
                def arg(flag):
                    return cmd[cmd.index(flag) + 1]
                # 진짜 init 이 하는 일 중 이 흐름이 보는 것 — 프로파일이 config 에 생긴다.
                cfg.save_config(cfg.Profile(name=arg("-p"), drive_id=arg("--drive-id"),
                                            local_root=arg("--local-root"),
                                            remote_path=arg("--remote-path")))
            return init_rc

        def fake_input(prompt=""):
            self.asked.append(prompt)
            if isinstance(answer, BaseException):
                raise answer
            return answer

        monkeypatch.setattr(sh, "subprocess", types.SimpleNamespace(call=fake_call))
        monkeypatch.setattr(sh, "_run_sync", lambda n, r, e: self.synced.append(n) or 0)
        monkeypatch.setattr(sh, "_offer_auto",
                            lambda targets, *a, **k: self.auto_offers.append(
                                [n for n, _ in targets]))
        monkeypatch.setattr(sh, "_print_version_notice", lambda extra: None)
        monkeypatch.setattr(builtins, "input", fake_input)


# ---------------------------------------------------------------------------
# 묻고, 받아들이면 등록하고 이어서 동기화한다
# ---------------------------------------------------------------------------

def test_yes_registers_only_this_folder_and_syncs_it_in_the_same_window(
        tmp_path, monkeypatch, capsys):
    sh = _sync_here()
    work, sub = _make_work(tmp_path)
    env = _Env(monkeypatch, sh, answer="y")

    rc = sh.main(["--root", str(sub)])

    out = capsys.readouterr().out
    assert rc == 0
    assert env.asked == ["이 폴더만 따로 등록할까요? [y/N]: "]
    p = cfg.load_config("spri2026")
    assert p.remote_path == "WORK/spri 2026"          # 바깥 결합에서 유도
    assert p.drive_id == "D1"
    assert Path(p.local_root) == sub
    cmd = env.inits[0]
    assert "--create-remote" in cmd                    # 원격에 아직 없으면 만든다
    assert env.synced == ["spri2026"]                  # 같은 창에서 이어서 동기화
    assert env.auto_offers == [["spri2026"]]           # 자동 동기화 질문도 이어서 받는다
    assert cfg.load_config("WORK").sync_mode == "off"  # 바깥은 꺼진 채로
    assert "복사 후 실행" not in out                   # 정반대 안내를 다시 찍지 않는다
    assert "WORK/spri 2026" in out and "spri2026" in out   # 무엇을 하는지 먼저 보였다


def test_the_question_names_what_and_where_before_asking(tmp_path, monkeypatch, capsys):
    """동의는 무엇을 어디에 묶는지 본 뒤여야 한다 — 로컬·원격·프로파일 이름이 질문보다 먼저."""
    sh = _sync_here()
    _w, sub = _make_work(tmp_path)
    shown: list[str] = []
    env = _Env(monkeypatch, sh, answer="")
    monkeypatch.setattr(builtins, "input",
                        lambda prompt="": shown.append(capsys.readouterr().out) or "")

    sh.main(["--root", str(sub)])

    assert shown, "묻지 않았다"
    before = shown[0]
    assert str(sub) in before
    assert "WORK/spri 2026" in before
    assert "'spri2026'" in before
    assert env.inits == []


# ---------------------------------------------------------------------------
# 기본값은 '아니오'
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("answer", ["", "n", "아니", EOFError(), KeyboardInterrupt()])
def test_anything_but_yes_changes_nothing(tmp_path, monkeypatch, capsys, answer):
    sh = _sync_here()
    _w, sub = _make_work(tmp_path)
    env = _Env(monkeypatch, sh, answer=answer)

    rc = sh.main(["--root", str(sub)])

    out = capsys.readouterr().out
    assert rc == 2                                     # 예전과 같은 '안내 후 종료'
    assert env.inits == [] and env.synced == []
    assert not cfg.config_exists("spri2026")
    assert "다시 묻습니다" in out
    assert "복사 후 실행" not in out


# ---------------------------------------------------------------------------
# 자동 해제([synchere-off])된 바깥은 사람의 off 로 굳힌다
# ---------------------------------------------------------------------------

def _tagged(sh) -> str:
    """reconcile_markers 가 실제로 남기는 노트 그대로 — 그 안에 정반대 안내가 들어 있다."""
    return (f"{sh.AUTO_OFF_PREFIX} 2026-11-19 로컬 synchere.bat 없음 - "
            f"재등록: 폴더에 synchere.bat 복사 후 실행")


def test_tagged_container_is_pinned_off_when_a_subfolder_is_registered(
        tmp_path, monkeypatch, capsys):
    sh = _sync_here()
    work, sub = _make_work(tmp_path, note=_tagged(sh))
    _Env(monkeypatch, sh, answer="y")

    assert sh.main(["--root", str(sub)]) == 0

    saved = cfg.load_config("WORK")
    assert saved.sync_mode == "off"
    assert not saved.sync_note.startswith(sh.AUTO_OFF_PREFIX)
    out = capsys.readouterr().out
    assert "영구 해제" in out                          # 바꾼다는 것을 묻기 전에 적었다
    assert "복사 후 실행" not in out                   # 노트 원문의 정반대 안내도 찍지 않는다

    # 바깥 폴더에 마커가 되살아나도 바깥은 다시 켜지지 않는다 — 켜지면 겹친다.
    (work / "synchere.bat").write_bytes(b"@echo off")
    changed, _failed = sh.reconcile_markers(sh._load_profiles())
    assert ("WORK", "sync") not in changed
    assert cfg.load_config("WORK").sync_mode == "off"


def test_declining_leaves_a_tagged_container_as_it_was(tmp_path, monkeypatch, capsys):
    sh = _sync_here()
    _w, sub = _make_work(tmp_path, note=_tagged(sh))
    _Env(monkeypatch, sh, answer="")

    sh.main(["--root", str(sub)])

    assert cfg.load_config("WORK").sync_note == _tagged(sh)
    assert "복사 후 실행" not in capsys.readouterr().out


# ---------------------------------------------------------------------------
# 묻지 않는 자리
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("mode", ["push", "pull"])
def test_not_offered_when_the_container_still_touches_the_folder(
        tmp_path, monkeypatch, capsys, mode):
    """push/pull 바깥은 아직 그 파일을 만진다 — 하위를 따로 등록하면 두 프로파일이 겹친다."""
    sh = _sync_here()
    _w, sub = _make_work(tmp_path, mode=mode, note="사람의 결정")
    env = _Env(monkeypatch, sh)

    rc = sh.main(["--root", str(sub)])

    assert rc == 2 and env.asked == [] and env.inits == []
    assert f"sync_mode={mode}" in capsys.readouterr().out     # 예전 [제외] 안내 그대로


def test_not_offered_when_the_container_syncs(tmp_path, monkeypatch):
    sh = _sync_here()
    _w, sub = _make_work(tmp_path, mode="sync", note="", work_marker=True)
    env = _Env(monkeypatch, sh)

    assert sh.main(["--root", str(sub)]) == 0
    assert env.asked == [] and env.inits == []
    assert env.synced == ["WORK"]                     # 예전대로 바깥을 동기화


def test_not_offered_from_the_container_root_itself(tmp_path, monkeypatch, capsys):
    sh = _sync_here()
    work, _sub = _make_work(tmp_path)
    env = _Env(monkeypatch, sh)

    rc = sh.main(["--root", str(work)])

    assert rc == 2 and env.asked == [] and env.inits == []
    assert "[제외]" in capsys.readouterr().out


def test_not_offered_when_another_profile_sits_below_this_folder(tmp_path, monkeypatch):
    """새 등록이 이미 있는 프로파일을 품으면 같은 파일을 둘이 동기화한다."""
    sh = _sync_here()
    _w, sub = _make_work(tmp_path)
    inner = sub / "inner"
    inner.mkdir()
    (inner / "synchere.bat").write_bytes(b"@echo off")
    cfg.save_config(cfg.Profile(name="inner", drive_id="D1", local_root=str(inner),
                                remote_path="WORK/spri 2026/inner"))
    env = _Env(monkeypatch, sh)

    assert sh.main(["--root", str(sub)]) == 2
    assert env.asked == [] and env.inits == []


def test_dry_run_shows_the_plan_without_asking_or_writing(tmp_path, monkeypatch, capsys):
    sh = _sync_here()
    _w, sub = _make_work(tmp_path)
    env = _Env(monkeypatch, sh)

    rc = sh.main(["--root", str(sub), "--dry-run"])

    out = capsys.readouterr().out
    assert rc == 2 and env.asked == [] and env.inits == []
    assert "WORK/spri 2026" in out and "dry-run" in out
    assert not cfg.config_exists("spri2026")


def test_unattended_never_offers(tmp_path, monkeypatch):
    sh = _sync_here()
    _w, sub = _make_work(tmp_path)
    env = _Env(monkeypatch, sh)

    sh.main(["--root", str(sub), "--unattended"])

    assert env.asked == [] and env.inits == []


def test_not_offered_when_the_container_off_was_not_recorded(tmp_path, monkeypatch):
    """화면은 '꺼짐'이어도 config 가 아직 sync 면(기록 실패) 하위를 등록하면 겹친다."""
    sh = _sync_here()
    _w, sub = _make_work(tmp_path, mode="sync", note="", work_marker=False)
    env = _Env(monkeypatch, sh)
    monkeypatch.setattr(cfg, "save_config",
                        lambda p: (_ for _ in ()).throw(RuntimeError("잠김")))

    assert sh.main(["--root", str(sub)]) == 1          # 기록 실패는 재시도 계약대로 1
    assert env.asked == [] and env.inits == []


# ---------------------------------------------------------------------------
# 등록 실패
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("init_rc,expected", [(2, 2), (3, 1), (1, 1)])
def test_init_failure_keeps_the_batch_retry_contract(tmp_path, monkeypatch, init_rc, expected):
    sh = _sync_here()
    _w, sub = _make_work(tmp_path)
    env = _Env(monkeypatch, sh, answer="y", init_rc=init_rc)

    assert sh.main(["--root", str(sub)]) == expected
    assert env.synced == []
