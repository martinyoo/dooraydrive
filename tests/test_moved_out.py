"""동기화 범위 밖으로 옮긴 것, 그리고 전체 순회가 뒤늦게 찾아낸 삭제 — 릴리스 전 검토에서 재현한 것들.

'원격 목록에 없다'는 지워졌다는 뜻만은 아니다. 동기화하지 않는 폴더로 옮긴 것도 그렇게 보인다.
그래서 옮긴 것은 id 로 기억하고(META_MOVED_OUT), 어느 쪽인지 알 길이 없는 것은 답을 들을 때까지
지우지 않는다(META_ASK_FIRST). 여기 시험은 전부 그 둘을 **잊게 만드는** 순서다.
"""

from __future__ import annotations

import dataclasses
import contextlib
import json
import os
import shutil
import sys
from pathlib import Path

import pytest

from dooray_sync import config as cfg
from dooray_sync.auto import runner
from dooray_sync.api.client import DoorayApiError
from dooray_sync.cli import main as cli
from dooray_sync.core import executor as ex
from dooray_sync.store.db import (
    META_ASK_FIRST, META_CAME_BACK, META_LAST_FULL_SCAN, META_LEFT_BEHIND, META_MOVED_OUT,
    META_RECHECK_FULL, META_UNDONE_LOCAL_TRASH, Store)
from tests.test_blocked_moves import (  # noqa: F401
    HUMAN, _remote, _rename, _trash, _trashed_here, _tree, scoped)
from tests.test_delete_batches import GRADE, _Loop, env  # noqa: F401

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import sync_here as sh  # noqa: E402

NO = {**GRADE, "max_auto_deletes": 0}


def _meta(key: str, value: str | None = None):
    with Store(cfg.db_path("b")) as s:
        if value is None:
            return s.get_meta(key)
        s.set_meta(key, value)


def _ids(key: str) -> list:
    return json.loads(_meta(key) or "[]")


def _work(e) -> str:
    return next((i for i, n in e.drive.nodes.items()
                 if n["name"] == "WORK" and n["parent"] == "root"), "root")


def _can_write(e) -> None:
    """scoped 는 이 PC 가 원격을 바꾸면 실패하게 해 둔다(_hands_off). 사람이 여기서 고치는 시험은 푼다."""
    for name in ("upload_version", "upload_new", "create_folder_ex", "move_to_trash", "rename", "move"):
        e.drive.__dict__.pop(name, None)


def _old_era_move_out(e, *names: str) -> None:
    """0.3.7 때 밖으로 옮겨졌다 — 그 버전은 적어 두지 않았다."""
    for n in names:
        _rename(e, e.ids[n], n.rpartition("/")[2], e.out)
    e.run(**GRADE)
    _meta(META_MOVED_OUT, "")


def _blocked(e, old: str, new: str) -> None:
    """old 의 삭제는 0.3.7 이 읽고 잊었고, new 가 그 이름이 되어 막혀 있다. 곧 스스로 전체를 훑는다."""
    e.drive.web_trash(e.ids[old])
    e.drive.events = [v for v in e.drive.events if v.change_type != "deleted"]
    _rename(e, e.ids[new], old)
    _meta(META_LAST_FULL_SCAN, "2026-12-01T00:00:00")


# ------------------------------------------------ 물어보고 지울 것을 잊지 않는다
def test_late_deletes_inside_a_folder_that_moves_are_still_asked(scoped, monkeypatch):  # noqa: F811
    """뒤늦게 찾은 F/f0 이 그 실행에서 폴더 이동에 함께 미뤄졌다. 보고에 안 잡혀 다음 차례가
    평범한 삭제로 읽고 묻지 않고 지웠다."""
    _old_era_move_out(scoped, "F/f0.txt", "F/f1.txt")
    _blocked(scoped, "G", "F")
    lp = _Loop(scoped, monkeypatch)
    lp.cycle(6)
    assert _trashed_here(scoped) == [] and runner._delete_hold(lp.st, "b")["ask"]
    here = _tree(scoped)
    assert "F0" in here.values() and "F1" in here.values()
    lp.press_y()
    lp.cycle()
    assert {"f0.txt", "f1.txt"} <= set(_trashed_here(scoped))


@pytest.mark.parametrize("how", ["killed", "state lost"])
def test_late_deletes_are_asked_after_the_window_was_closed(scoped, monkeypatch, how):  # noqa: F811
    """전체 순회가 도는 중에(또는 끝난 직후 상태 파일을 쓰기 전에) 창이 닫혔다. '물어야 한다'는
    표시가 창에만 있어서, 다시 켜면 묻지 않고 지웠다."""
    from dooray_sync.auto.state import AutoState

    _old_era_move_out(scoped, "d2.txt", "d3.txt")
    _blocked(scoped, "d1.txt", "d0.txt")
    lp = _Loop(scoped, monkeypatch)
    lp.cycle()
    if how == "killed":
        scoped.drive._event(scoped.drive.put("new.txt", _work(scoped), b"NEW"), "updated")
        real = ex.SyncExecutor.download

        def cut(self, action):
            raise KeyboardInterrupt
        monkeypatch.setattr(ex.SyncExecutor, "download", cut)
        with contextlib.suppress(KeyboardInterrupt):
            lp.cycle()
        monkeypatch.setattr(ex.SyncExecutor, "download", real)
    else:
        save = runner._save
        monkeypatch.setattr(runner, "_save", lambda st: None)
        lp.cycle()
        monkeypatch.setattr(runner, "_save", save)
        lp.st = AutoState()
        lp.st.data.setdefault("last_tick", lp.t.isoformat())
    lp.cycle(4)
    assert _trashed_here(scoped) == [] and _tree(scoped)["d2.txt"] == "D2"
    assert set(_ids(META_ASK_FIRST)) >= {scoped.ids["d2.txt"], scoped.ids["d3.txt"]}


def test_late_deletes_are_asked_after_the_bulk_gate_opened(scoped, monkeypatch):  # noqa: F811
    """전체 순회가 대량 삭제로 멈췄다가, 동료가 되살려 기준 아래로 내려왔다. 함께 찾은 것까지
    '이미 아는 삭제'가 되어 묻지 않고 지웠다."""
    _old_era_move_out(scoped, "d2.txt", "d3.txt")
    _blocked(scoped, "d1.txt", "d0.txt")
    lp = _Loop(scoped, monkeypatch)
    lp.cycle()
    many = [n["id"] for n in scoped.drive.nodes.values() if n["name"].startswith("keep")][:15]
    for fid in many:
        scoped.drive.web_trash(fid)
    lp.cycle(2)
    for fid in many:
        scoped.drive.web_restore(fid, event=True)
    lp.cycle(4)
    assert _trashed_here(scoped) == [] and _tree(scoped)["d2.txt"] == "D2"


def test_double_click_does_not_delete_late_finds_either(scoped):  # noqa: F811
    """synchere.bat 을 두 번 누르면 두 번째가 스스로 전체를 훑고, 밖에 살아 있는 7개를 지웠다."""
    names = ("d2.txt", "d3.txt", "d4.txt", "d5.txt", "F/f0.txt", "F/f1.txt", "F/f2.txt")
    _old_era_move_out(scoped, *names)
    _blocked(scoped, "d1.txt", "d0.txt")
    reps = [scoped.run(**HUMAN) for _ in range(3)]
    assert reps[1]["mode"] == "full" and all(r["deletes"]["ask"] for r in reps[1:])
    assert _trashed_here(scoped) == [] and set(names) <= set(_tree(scoped))


def test_the_double_click_window_asks(monkeypatch, tmp_path, capsys):
    """미뤄 두고 끝내면 그 삭제는 처리할 길이 없다. 같은 창에서 목록을 보이고 묻는다."""
    rep = tmp_path / "r.json"
    rep.write_text(json.dumps({"outcome": "ok", "deletes": {"ask": True, "deferred": 3}}), "utf-8")
    asked = []
    monkeypatch.setattr(sh, "gradual_delete_flow",
                        lambda name, **kw: asked.append((name, kw["max_count"])) or ("declined", 0, {}, {}))
    sh._PENDING_LATE.clear()
    sh._note_late_deletes("W", r"D:\w", str(rep))
    sh._offer_late_deletes(["--unattended"])
    assert not asked
    sh._note_late_deletes("W", r"D:\w", str(rep))
    sh._offer_late_deletes([])
    assert asked == [("W", 5)] and not sh._PENDING_LATE
    assert "3건" in capsys.readouterr().out
    rep.write_text(json.dumps({"outcome": "ok", "deletes": {"deferred": 3}}), "utf-8")
    sh._note_late_deletes("W", r"D:\w", str(rep))
    assert not sh._PENDING_LATE                         # 평범한 미룸은 자동 동기화 창의 몫이다


@pytest.mark.parametrize("waits", [False, True])
def test_changes_unreadable_before_a_full_pass(scoped, monkeypatch, waits):  # noqa: F811
    """전체 순회 전의 변경을 못 읽으면 '밖으로 옮겼다'와 '지웠다'를 구별할 수 없다. 그대로 지웠다.
    지우지 않고 묻는다. 사람이 시킨 순회(--full)는 못 읽은 변경을 넘어간다 — 영영 못 읽는
    변경이면 그것이 그 폴더를 다시 돌게 하는 하나뿐인 길이다."""
    _rename(scoped, scoped.ids["G"], "G", scoped.out)
    if waits:
        _rename(scoped, scoped.ids["F"], "G")
    real = scoped.drive.iter_changes

    def bad(*a, **k):
        raise DoorayApiError("changes", status=503)
        yield
    monkeypatch.setattr(scoped.drive, "iter_changes", bad)
    scoped.run(**HUMAN, full=True)
    assert _tree(scoped)["G/g1.txt"] == "G1" and not _trashed_here(scoped)
    monkeypatch.setattr(scoped.drive, "iter_changes", real)
    for full in (False, False, True, False):
        rep = scoped.run(**HUMAN, full=full)
    assert _tree(scoped)["G/g1.txt"] == "G1" and not _trashed_here(scoped)
    assert rep["deletes"].get("ask") and _ids(META_ASK_FIRST)


def test_whole_drive_does_not_read_old_changes(env, monkeypatch):  # noqa: F811
    """드라이브 전체를 동기화하면 '범위 밖'이 없다. 오래 꺼져 있던 PC 가 --full 에서 변경을 몇 분씩
    읽을 까닭이 없다."""
    read = []
    real = env.drive.iter_changes
    monkeypatch.setattr(env.drive, "iter_changes",
                        lambda *a, **k: read.append(1) or real(*a, **k))
    env.run(**HUMAN, full=True)
    assert not read


# ------------------------------------------------ 밖으로 옮긴 것을 잊지 않는다
def test_new_subfolder_over_a_kept_one_does_not_forget_the_rest(scoped):  # noqa: F811
    """밖으로 간 G 의 사본에서 sub/x 를 고쳤다. 새 G 에 sub 가 새로 생겨 그 기록이 살아 있는 폴더가
    되자, 같은 sub 의 y 는 '위 어딘가가 밖에 있으니 됐다'며 따로 적지 않아 다음 전체 순회가 지웠다."""
    d = scoped.drive
    sub = d.put("sub", scoped.ids["G"], type_="folder")
    for n in ("x.txt", "y.txt"):
        d.put(n, sub, n.encode())
    d._event(sub, "updated")
    scoped.run(**HUMAN)
    _rename(scoped, scoped.ids["G"], "G", scoped.out)
    _rename(scoped, scoped.ids["F"], "G")
    scoped.run(**GRADE)
    _can_write(scoped)
    (scoped.root / "G" / "sub" / "x.txt").write_bytes(b"MINE")
    for full in (False, True, False, True):
        scoped.run(**HUMAN, full=full)
    assert _tree(scoped)["G/sub/y.txt"] == "y.txt" and not _trashed_here(scoped)


@pytest.mark.parametrize("full", [False, True])
def test_trashed_file_in_a_folder_that_moved_out_stays_deleted(scoped, full):  # noqa: F811
    """아래의 반대. 폴더만 되살려 옮겼고 안의 파일은 휴지통에 그대로다 — 되살아난 것으로 읽으면
    지울 것이 0건이 되어 사람의 '아니오'까지 거둔다."""
    scoped.drive.web_trash(scoped.ids["G"])
    scoped.run(**NO)
    scoped.drive.trashed.discard(scoped.ids["G"])
    _rename(scoped, scoped.ids["G"], "G", scoped.out)
    assert scoped.run(**NO, full=full)["deletes"]["open"] == 1
    assert _tree(scoped)["G/g1.txt"] == "G1"
    assert _ids(META_UNDONE_LOCAL_TRASH) == [scoped.ids["G/g1.txt"]]


@pytest.mark.parametrize("full", [False, True])
def test_restored_then_moved_out_is_not_a_deletion(scoped, full):  # noqa: F811
    """지워진 G 를 여기서는 아직 안 지웠는데, 동료가 되살려 밖으로 옮겼다. '이미 지워진 것' 목록에
    있다는 까닭으로 밖에 있다는 것을 적지 않아, 나중에 지웠다."""
    scoped.drive.web_trash(scoped.ids["G"])
    assert scoped.run(**NO)["deletes"]["open"] >= 2
    for k in ("G", "G/g1.txt"):
        scoped.drive.trashed.discard(scoped.ids[k])
    _rename(scoped, scoped.ids["G"], "G", scoped.out)
    assert scoped.run(**NO, full=full)["deletes"]["open"] == 0
    assert _ids(META_MOVED_OUT) == [scoped.ids["G"]] and not _ids(META_UNDONE_LOCAL_TRASH)
    for f in (True, False, True):
        scoped.run(**HUMAN, full=f)
    assert _tree(scoped)["G/g1.txt"] == "G1" and not _trashed_here(scoped)


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("taken", [False, True])
def test_restored_and_moved_out_before_anyone_answered(scoped, full, taken):  # noqa: F811
    """위와 같은데 다음이 사람 실행이다. 그 사이 F 가 G 가 되었어도 밖의 G 는 지워진 것이 아니다."""
    scoped.drive.web_trash(scoped.ids["G"])
    scoped.run(**NO)
    for k in ("G", "G/g1.txt"):
        scoped.drive.trashed.discard(scoped.ids[k])
    _rename(scoped, scoped.ids["G"], "G", scoped.out)
    if taken:
        _rename(scoped, scoped.ids["F"], "G")
    for f in (full, False, True, False):
        rep = scoped.run(**HUMAN, full=f)
        assert _tree(scoped)["G/g1.txt"] == "G1" and not _trashed_here(scoped)
        assert not rep["deletes"].get("open") and _ids(META_MOVED_OUT) == [scoped.ids["G"]]
    assert _tree(scoped)["F/f0.txt" if taken else "G/g1.txt"]


def test_failed_download_in_a_folder_that_left_a_trashed_one(scoped, monkeypatch):  # noqa: F811
    """F/P/p 의 받기가 한 번 실패했다. P 가 밖으로 가고 F 가 지워진 것을 **한 번에** 읽자, p 만 F 와
    함께 지워진 것으로 봤다."""
    d = scoped.drive
    sub = d.put("P", scoped.ids["F"], type_="folder")
    p = d.put("p.txt", sub, b"P1")
    d.put("q.txt", sub, b"Q")
    d._event(sub, "updated")
    scoped.run(**HUMAN)
    d.nodes[p]["content"], d.nodes[p]["version"] = b"P2", 2
    d._event(p, "updated")
    real = ex.SyncExecutor.download

    def fail(self, action):
        raise OSError("받기 실패")
    monkeypatch.setattr(ex.SyncExecutor, "download", fail)
    scoped.run(**GRADE)
    monkeypatch.setattr(ex.SyncExecutor, "download", real)
    _rename(scoped, sub, "P", scoped.out)
    d.web_trash(scoped.ids["F"])
    scoped.run(**HUMAN)
    assert _tree(scoped)["F/P/p.txt"] == "P1" and _tree(scoped)["F/P/q.txt"] == "Q"
    assert "p.txt" not in _trashed_here(scoped)


def test_kept_copy_cleared_and_the_original_came_back(scoped):  # noqa: F811
    """밖에 있는 G 와 d0 의 사본을 사람이 치웠다. 다음 실행 전에 동료가 제자리로 되돌리자, '이 PC 에서
    지웠다'로 읽어 돌아온 원본을 원격 휴지통에 보냈다."""
    for k in ("G", "d0.txt"):
        _rename(scoped, scoped.ids[k], k, scoped.out)
    scoped.run(**GRADE)
    shutil.rmtree(scoped.root / "G")
    (scoped.root / "d0.txt").unlink()
    for k in ("G", "d0.txt"):
        _rename(scoped, scoped.ids[k], k, _work(scoped))
    for full in (False, False, True):                   # 원격을 건드리면 _hands_off 가 실패시킨다
        assert scoped.run(**HUMAN, full=full)["rc"] == 0
    assert _tree(scoped)["G/g1.txt"] == "G1" and _tree(scoped)["d0.txt"] == "D0"
    assert scoped.ids["G"] not in scoped.drive.trashed


def test_killed_while_the_folder_record_changes_hands(scoped, monkeypatch):  # noqa: F811
    """G 가 밖으로 가고 새 G 가 왔다. 폴더의 기록만 새 G 로 바꾸고 꺼지자, 옛 G 안의 것이 밖에
    있다는 것을 잊어 다음 전체 순회가 지웠다."""
    _rename(scoped, scoped.ids["G"], "G", scoped.out)
    scoped.run(**GRADE)
    new = scoped.drive.put("G", _work(scoped), type_="folder")
    scoped.drive._event(new, "updated")
    scoped.drive._event(scoped.drive.put("n.txt", new, b"N"), "updated")
    real = ex.SyncExecutor.download

    def cut(self, action):
        raise KeyboardInterrupt
    monkeypatch.setattr(ex.SyncExecutor, "download", cut)
    with contextlib.suppress(KeyboardInterrupt):
        scoped.run(**GRADE)
    monkeypatch.setattr(ex.SyncExecutor, "download", real)
    for full in (False, True):
        scoped.run(**HUMAN, full=full)
    assert _tree(scoped)["G/g1.txt"] == "G1" and _tree(scoped)["G/n.txt"] == "N"


def test_full_pass_receives_the_new_file_under_the_name(scoped):  # noqa: F811
    """d0 이 밖으로 가고 같은 이름의 새 파일이 왔다. --full 이 '밖으로 이동됨'이라며 받지 않았다."""
    _rename(scoped, scoped.ids["d0.txt"], "d0.txt", scoped.out)
    scoped.drive._event(scoped.drive.put("d0.txt", _work(scoped), b"NEW"), "updated")
    scoped.run(**HUMAN, full=True)
    assert _tree(scoped)["d0.txt"] == "NEW"


# ------------------------------------------------ 사본이 막고 있는 이름
@pytest.mark.parametrize("cleared", ["taken away", "renamed"])
def test_new_files_do_not_go_into_the_kept_copy(scoped, cleared):  # noqa: F811
    """G 가 밖으로 가 사본만 남았고, F 가 G 가 되어 기다린다. 그 새 G 에 동료가 올린 n 과 옮겨 넣은
    d0 을 **사본 안에** 받아 두었다. 안내대로 사본을 치우자 둘 다 이 PC 에서 지운 것이 되어 원격
    휴지통에 갔다(0.3.7 도 그랬다)."""
    _rename(scoped, scoped.ids["G"], "G", scoped.out)
    scoped.run(**GRADE)
    _rename(scoped, scoped.ids["F"], "G")
    scoped.run(**GRADE)
    n = scoped.drive.put("n.txt", scoped.ids["F"], b"TEAM")
    scoped.drive._event(n, "updated")
    _rename(scoped, scoped.ids["d0.txt"], "d0.txt", scoped.ids["F"])
    scoped.run(**GRADE)
    assert {k for k in _tree(scoped) if k.startswith("G/")} == {"G/g1.txt"}
    assert _tree(scoped)["d0.txt"] == "D0"
    if cleared == "taken away":
        shutil.move(str(scoped.root / "G"), str(scoped.tmp / "aside"))
    else:
        _can_write(scoped)
        os.rename(scoped.root / "G", scoped.root / "G old")
    for _ in range(3):
        assert scoped.run(**GRADE)["rc"] == 0
    here = _tree(scoped)
    assert here["G/n.txt"] == "TEAM" and here["G/d0.txt"] == "D0" and here["G/f0.txt"] == "F0"
    assert not {n, scoped.ids["d0.txt"]} & scoped.drive.trashed
    assert scoped.drive.nodes[n]["parent"] == scoped.ids["F"]


def test_waiting_file_does_not_go_with_a_trashed_folder(scoped):  # noqa: F811
    """F/f0 을 G/g1 이름으로 옮겼는데 그 자리를 사본이 막아 아직 F 에 있다. F 가 지워진 날 G 의 목록을
    못 읽자, 살아 있는 f0 이 F 와 함께 휴지통에 갔다."""
    _rename(scoped, scoped.ids["G/g1.txt"], "g1.txt", scoped.out)
    _rename(scoped, scoped.ids["F/f0.txt"], "g1.txt", scoped.ids["G"])
    scoped.run(**GRADE)
    assert _tree(scoped)["F/f0.txt"] == "F0" and _ids(META_LEFT_BEHIND)
    scoped.drive.web_trash(scoped.ids["F"])
    scoped.drive.fail_list.add(scoped.ids["G"])
    scoped.drive.fail_meta.add(scoped.ids["F/f0.txt"])
    scoped.run(**HUMAN)
    assert _tree(scoped)["F/f0.txt"] == "F0"
    scoped.drive.fail_list.clear()
    scoped.drive.fail_meta.clear()
    scoped.run(**HUMAN)
    assert "F0" in _tree(scoped).values() and "F/f1.txt" not in _tree(scoped)


# ------------------------------------------------ 이 PC 와 웹이 한꺼번에
@pytest.mark.parametrize("kw", [HUMAN, GRADE])
@pytest.mark.parametrize("stuck", [False, True])
def test_moved_here_into_a_folder_renamed_there(env, monkeypatch, kw, stuck):  # noqa: F811
    """여기서 d0 을 F 로 옮기고, 동료는 F 를 M 으로 바꿨다. 옛 이름 F 를 원격에 새로 만들어 넣었고,
    그 뒤 고치면 새 문서로 올라가며 원본(과 그 판 기록)은 휴지통에 갔다."""
    os.rename(env.root / "d0.txt", env.root / "F" / "d0.txt")
    _rename(env, env.ids["F"], "M")
    if stuck:                                           # F 가 열려 있어 이번에는 못 옮긴다
        real = os.rename

        hit = []

        def busy(a, b):
            if str(a).endswith("\\F"):
                hit.append(b)
                raise PermissionError("열려 있음")
            return real(a, b)
        monkeypatch.setattr(ex.os, "rename", busy)
        env.run(**kw)
        monkeypatch.setattr(ex.os, "rename", real)
        assert hit and _tree(env)["F/d0.txt"] == "D0"
        with Store(cfg.db_path("b")) as s:              # 원격만 먼저 옮기면 기록과 디스크가 어긋난다
            assert s.get_by_path(cfg.load_config("b").drive_id, "d0.txt") is not None
    env.run(**kw)
    assert env.ids["d0.txt"] not in env.drive.trashed and not env.drive.trashed
    assert _remote(env)["M/d0.txt"] == "D0" and "F" not in {n["name"] for n in env.drive.alive("root")}
    (env.root / "M" / "d0.txt").write_bytes(b"EDITED")
    env.run(**kw)
    env.run(**kw)
    assert env.drive.nodes[env.ids["d0.txt"]]["content"] == b"EDITED"
    assert _tree(env) == _remote(env)


@pytest.mark.parametrize("kw", [NO, HUMAN])
@pytest.mark.parametrize("known", [False, True])
def test_moved_here_into_a_folder_whose_new_name_is_taken(env, kw, known):  # noqa: F811
    """동료가 G 를 지우고 F 를 G 로 바꿨는데 여기서는 G/x 를 아직 못 지웠다. 사람이 E/x 를 F 로 옮겼다.
    원격에서 G/x 로 옮기고 옛 G/x 의 기록에 그 id 를 붙여, 다음 실행이 옛 G/x 를 덮었다 — 사람이
    지우지 말라고 했어도, 휴지통에도 남기지 않고."""
    d = env.drive
    for folder in ("G", "E"):
        env.ids[folder] = d.put(folder, "root", type_="folder")
        d._event(env.ids[folder], "updated")
        for n in ("x.txt", f"{folder}1.txt"):
            env.ids[f"{folder}/{n}"] = d.put(n, env.ids[folder], f"{folder} {n}".encode())
            d._event(env.ids[f"{folder}/{n}"], "updated")
    env.run(**HUMAN)
    d.web_trash(env.ids["G"])
    if known:
        env.run(**NO)
    _rename(env, env.ids["F"], "G")
    os.rename(env.root / "E" / "x.txt", env.root / "F" / "x.txt")
    for _ in range(4):
        assert env.run(**kw)["rc"] == 0
    if kw is NO:
        assert _tree(env)["G/x.txt"] == "G x.txt" and _tree(env)["F/x.txt"] == "E x.txt"
        assert _trashed_here(env) == []
        for _ in range(3):
            env.run(**HUMAN)
    assert _tree(env)["G/x.txt"] == "E x.txt" and _tree(env) == _remote(env)
    assert env.ids["E/x.txt"] not in d.trashed


@pytest.mark.parametrize("full", [False, True])
def test_moved_here_out_of_a_folder_whose_name_was_taken(env, full):  # noqa: F811
    """동료가 E 를 지우고 F 를 E 로 바꿨는데, 사람은 E/x 를 F 로 옮겨 두었다. 휴지통에 든 문서를 옮긴
    것으로 적어, 다음 실행이 사람의 파일까지 휴지통에 보냈다."""
    d = env.drive
    e = d.put("E", "root", type_="folder")
    d._event(e, "updated")
    for n in ("x.txt", "e.txt"):
        d._event(d.put(n, e, n.encode()), "updated")
    env.run(**HUMAN)
    d.web_trash(e)
    _rename(env, env.ids["F"], "E")
    os.rename(env.root / "E" / "x.txt", env.root / "F" / "x.txt")
    for f in (full, False, False):
        assert env.run(**HUMAN, full=f)["rc"] == 0
    assert _tree(env)["E/x.txt"] == "x.txt" and _tree(env) == _remote(env)


@pytest.mark.parametrize("one_event", [False, True])
@pytest.mark.parametrize("kw", [HUMAN, GRADE])
def test_moved_here_into_a_folder_deleted_there(env, kw, one_event):  # noqa: F811
    """동료가 F 를 지웠는데 여기서는 d1 을 F 로 옮겼다. 옮긴 것은 남기고 F 의 옛것은 지운다. 폴더의
    소식이 하나로만 오면, F 를 다시 만든 뒤 안의 것이 지워졌다는 것을 잊었다."""
    _trash(env, env.ids["F"], one_event=one_event)
    os.rename(env.root / "d1.txt", env.root / "F" / "d1.txt")
    lots = {**kw, "max_auto_deletes": 100} if kw is GRADE else kw
    for _ in range(4):
        env.run(**lots)
    if kw is GRADE:                                     # 1% 규칙에 걸린다 — 잊지 않고 묻는다
        assert len(_ids(META_UNDONE_LOCAL_TRASH)) >= 7
        env.run(**HUMAN)
    assert _tree(env)["F/d1.txt"] == "D1" and _tree(env) == _remote(env)
    assert "F/f0.txt" not in _tree(env)


# ------------------------------------------------ 밖에 있다가 돌아온 것
@pytest.mark.parametrize("what", ["deleted", "moved", "renamed"])
def test_own_file_in_a_kept_copy_was_never_outside(scoped, what):  # noqa: F811
    """G 는 밖으로 갔고 F 가 G 가 되려고 기다린다. 사람이 G 에 새로 저장한 것은 새 G 에 올라갔다. 그것을
    지우거나 옮기자 '밖에 있던 것이 돌아왔다'로 읽어, 지운 것이 원격에 남거나 둘이 됐다."""
    _rename(scoped, scoped.ids["G"], "G", scoped.out)
    _rename(scoped, scoped.ids["F"], "G")
    _can_write(scoped)
    scoped.run(**GRADE)
    own = scoped.root / "G" / "own.txt"
    own.write_bytes(b"OWN")
    scoped.run(**GRADE)
    assert _remote(scoped)["WORK/G/own.txt"] == "OWN"
    if what == "deleted":
        own.unlink()
    else:
        os.rename(own, scoped.root / ("own.txt" if what == "moved" else "G/own 2.txt"))
    for _ in range(3):
        scoped.run(**GRADE)
    there = [k for k, v in _remote(scoped).items() if v == "OWN"]
    assert there == {"deleted": [], "moved": ["WORK/own.txt"], "renamed": ["WORK/G/own 2.txt"]}[what]


@pytest.mark.parametrize("why", ["listing", "scan", "bulk", "killed", "scan, killed"])
def test_came_back_in_a_run_that_could_not_finish(scoped, monkeypatch, why):  # noqa: F811
    """돌아온 G 를 본 실행이 안의 것을 다 맞춰 보지 못했다. '밖에 있었다'는 표시를 그때 거둬, 다음
    실행이 돌아온 파일을 '이 PC 에서 지웠다'로 읽고 원격 휴지통에 보냈다."""
    from types import SimpleNamespace

    from dooray_sync.core.scanner import LocalScanner

    _rename(scoped, scoped.ids["G"], "G", scoped.out)
    scoped.run(**GRADE)
    if why.startswith("scan"):
        (scoped.root / "G" / "g1.txt").unlink()
    else:
        shutil.rmtree(scoped.root / "G")
    _rename(scoped, scoped.ids["G"], "G", _work(scoped))
    real, download = LocalScanner.scan, ex.SyncExecutor.download

    def scan(self):
        out = {k: v for k, v in real(self).items() if k != "g" and not k.startswith("g/")}
        self.skipped.append(SimpleNamespace(rel_path="G", reason="잠김"))
        return out

    def cut(self, action):
        raise KeyboardInterrupt
    if why == "listing":
        scoped.drive.fail_list.add(scoped.ids["G"])
        scoped.drive.fail_meta.add(scoped.ids["G/g1.txt"])
    elif why.startswith("scan"):
        monkeypatch.setattr(LocalScanner, "scan", scan)
        if "killed" in why:                             # 다른 것을 받다가 꺼졌다
            scoped.drive._event(scoped.drive.put("new.txt", _work(scoped), b"NEW"), "updated")
            monkeypatch.setattr(ex.SyncExecutor, "download", cut)
    elif why == "bulk":
        for n in [n for n in scoped.drive.nodes.values() if n["name"].startswith("keep")][:20]:
            scoped.drive.web_trash(n["id"])
        _meta(META_RECHECK_FULL, "1")
    else:
        monkeypatch.setattr(ex.SyncExecutor, "download", cut)
    with contextlib.suppress(KeyboardInterrupt):
        rep = scoped.run(**GRADE)
        assert "killed" not in why or rep["rc"] != 0
        assert why != "bulk" or rep["outcome"] == "aborted_bulk_delete"
    scoped.drive.fail_list.clear()
    scoped.drive.fail_meta.clear()
    monkeypatch.setattr(LocalScanner, "scan", real)
    monkeypatch.setattr(ex.SyncExecutor, "download", download)
    for _ in range(3):                                  # 원격을 건드리면 _hands_off 가 실패시킨다
        scoped.run(**GRADE, allow_bulk_delete=True)
    assert _tree(scoped)["G/g1.txt"] == "G1" and scoped.ids["G/g1.txt"] not in scoped.drive.trashed
    assert _ids(META_CAME_BACK) == []


def test_deleting_what_came_back_is_a_deletion(scoped):  # noqa: F811
    """위의 반대. 돌아온 것을 받고 나서 사람이 지웠으면 지운 것이다 — 표시가 남아 있으면 되살아난다."""
    _rename(scoped, scoped.ids["d0.txt"], "d0.txt", scoped.out)
    scoped.run(**GRADE)
    (scoped.root / "d0.txt").unlink()
    _rename(scoped, scoped.ids["d0.txt"], "d0.txt", _work(scoped))
    scoped.run(**GRADE)
    assert _tree(scoped)["d0.txt"] == "D0" and _ids(META_CAME_BACK) == []
    _can_write(scoped)
    (scoped.root / "d0.txt").unlink()
    scoped.run(**GRADE)
    assert scoped.ids["d0.txt"] in scoped.drive.trashed and "d0.txt" not in _tree(scoped)


@pytest.mark.parametrize("event", [False, True])
@pytest.mark.parametrize("told", [False, True])
def test_refused_then_cleared_here_then_put_back(scoped, told, event):  # noqa: F811
    """'지울까요'에 아니오라고 하고 사람이 손으로 치웠는데, 그 사이 원격에서 제자리로 돌아왔다.
    치운 것은 이미 없어진 것의 사본이었다. 돌아온 원본을 휴지통에 보냈다."""
    ids = (scoped.ids["d2.txt"], scoped.ids["G"])
    if told:
        for fid in ids:
            scoped.drive.web_trash(fid)
        scoped.run(**NO)
    else:
        _old_era_move_out(scoped, "d2.txt", "G")
        _blocked(scoped, "d1.txt", "d0.txt")
        for _ in range(3):
            scoped.run(**NO)
        assert set(ids) <= set(_ids(META_ASK_FIRST))
    (scoped.root / "d2.txt").unlink()
    shutil.rmtree(scoped.root / "G")
    for fid in ids:
        if told:
            scoped.drive.web_restore(fid, event=event)
        else:
            _rename(scoped, fid, scoped.drive.nodes[fid]["name"], _work(scoped))
    for _ in range(4):                                  # 원격을 건드리면 _hands_off 가 실패시킨다
        assert scoped.run(**HUMAN)["rc"] == 0
    assert not set(ids) & scoped.drive.trashed and _ids(META_CAME_BACK) == []
    scoped.run(**HUMAN, full=True)
    assert _tree(scoped)["d2.txt"] == "D2" and _tree(scoped)["G/g1.txt"] == "G1"


# ------------------------------------------------ 스스로 한 전체 순회가 지나치게 읽지 않는다
@pytest.mark.parametrize("how", ["name", "excluded"])
@pytest.mark.parametrize("where", ["scoped", "env"])
def test_alive_under_a_name_this_pc_cannot_hold(request, how, where):
    """이름이 'G?' 가 되었거나 제외한 폴더로 옮겨졌다. 목록에서 보이는데 뷰에는 없다는 까닭으로,
    스스로 한 전체 순회가 묻지도 않고 이 PC 의 것을 휴지통에 보냈다."""
    e = request.getfixturevalue(where)
    d = e.drive
    root = d.nodes[e.ids["F"]]["parent"]
    skip = d.put("skip", root, type_="folder")
    d._event(skip, "updated")
    p = cfg.load_config("b")
    p.exclude = [*p.exclude, "skip"]
    cfg.save_config(p)
    e.run(**HUMAN)
    for k in ("F", "d3.txt"):
        name = d.nodes[e.ids[k]]["name"]
        _rename(e, e.ids[k], name + "?" if how == "name" else name, None if how == "name" else skip)
    before = _tree(e)
    for kw in (GRADE, GRADE, HUMAN, HUMAN, {**HUMAN, "full": True}, HUMAN):
        if kw is GRADE or kw is HUMAN:
            _meta(META_RECHECK_FULL, "1")
        assert e.run(**kw)["rc"] == 0
    assert _tree(e) == before and _trashed_here(e) == []
    shutil.rmtree(e.root / "F")                         # 치운 것도 원격을 지우라는 뜻이 아니다
    for full in (True, False):
        e.run(**HUMAN, full=full)
    assert e.ids["F"] not in d.trashed and "F/f0.txt" not in _tree(e)


def test_edit_inside_a_folder_this_pc_cannot_hold(env):  # noqa: F811
    """'Plan?' 안의 파일을 고쳤다. 델타에는 그 파일만 오는데 담은 폴더의 이름을 보지 않아, 받을 수
    없는 것을 받으려다 그 뒤로 실행마다 실패했다."""
    d = env.drive
    plan = d.put("Plan?", "root", type_="folder")
    d._event(plan, "updated")
    sub = d.put("sub", plan, type_="folder")
    fid = d.put("p.txt", sub, b"1")
    env.run(**HUMAN)
    d.nodes[fid].update(content=b"22", version=2)
    d._event(fid, "updated")
    d._event(d.put("new.txt", plan, b"n"), "updated")
    for kw in (GRADE, HUMAN, GRADE):
        rep = env.run(**kw)
        assert rep["rc"] == 0 and not (rep.get("result") or {}).get("failures")
    assert not _ids(META_LEFT_BEHIND) and not [n for n in os.listdir(env.root) if "Plan" in n]


def test_late_finds_do_not_stop_the_folder(scoped, monkeypatch, capsys):  # noqa: F811
    """0.3.7 때 밖으로 옮긴 것이 대량 삭제 기준을 넘게 많았다. 묻기 전에는 지우지 않을 것인데도 그것
    때문에 실행마다 폴더 전체가 멈췄다. 두 번 누르기 창에서 '아니오'라고 해도 그대로였다."""
    d = scoped.drive
    fids = [d.put(f"m{i}.txt", scoped.ids["G"], f"M{i}".encode()) for i in range(20)]
    for fid in fids:
        d._event(fid, "updated")
    scoped.run(**HUMAN)
    _old_era_move_out(scoped, "G")
    _blocked(scoped, "d1.txt", "d0.txt")
    for kw in (GRADE, dict(unattended=False), GRADE, dict(unattended=False)):
        rep = scoped.run(**kw)
        assert rep["rc"] == 0
    assert rep["deletes"]["ask"] and rep["deletes"]["deferred"] >= 21 and not _trashed_here(scoped)
    d._event(d.put("new.txt", _work(scoped), b"NEW"), "updated")
    assert scoped.run(unattended=False)["rc"] == 0 and _tree(scoped)["new.txt"] == "NEW"
    for n in [n for n in d.nodes.values() if n["name"].startswith("keep")][:20]:
        d.web_trash(n["id"])                            # 정말 지워진 것은 그대로 멈춘다
    assert scoped.run(unattended=False)["outcome"] == "aborted_bulk_delete"


def test_too_many_late_finds_go_on_to_the_bulk_question(monkeypatch, tmp_path):
    """나눠 지울 수 없을 만큼 많으면 '기준을 넘었다'만 적고 끝났다 — 그 창에서는 지울 길이 없었다."""
    rep = tmp_path / "r.json"
    rep.write_text(json.dumps({"outcome": "ok", "deletes": {"ask": True, "deferred": 60}}), "utf-8")
    asked = []
    monkeypatch.setattr(sh, "gradual_delete_flow", lambda name, **kw: (sh.BULK_GREW, 1, {}, {}))
    monkeypatch.setattr(sh, "bulk_delete_flow",
                        lambda name, **kw: asked.append(name) or (sh.BULK_DECLINED, 0))
    sh._PENDING_LATE.clear()
    sh._note_late_deletes("W", r"D:\w", str(rep))
    sh._offer_late_deletes([])
    assert asked == ["W"]


def test_full_pass_for_a_backlog_asks_too(scoped, monkeypatch):  # noqa: F811
    """받을 것이 밀려 스스로 한 전체 순회도 시키지 않은 것이다. 처음 찾아낸 것을 묻지 않고 지웠다."""
    from dooray_sync.cli import main as cli

    _old_era_move_out(scoped, "d2.txt", "G")
    monkeypatch.setattr(cli, "_decide_full_pass", lambda **k: (True, "미완료 레코드가 많습니다"))
    rep = scoped.run(**GRADE)
    assert rep["mode"] == "full" and rep["deletes"]["ask"] and _trashed_here(scoped) == []


def test_full_pass_by_hand_gets_past_changes_that_cannot_be_read(scoped, monkeypatch):  # noqa: F811
    """서버가 옛 변경을 영영 못 준다. --full 이 커서를 그대로 두어, 그 뒤의 평시 실행이 전부 실패했다."""
    d = scoped.drive
    d._event(d.put("n0.txt", _work(scoped), b"N0"), "updated")
    below, real = d.rev, d.iter_changes

    def old_ones_are_lost(drive_id, cursor, *a, **k):
        if cursor.revision < below:
            raise DoorayApiError("changes", status=500)
        yield from real(drive_id, cursor, *a, **k)
    monkeypatch.setattr(d, "iter_changes", old_ones_are_lost)
    assert scoped.run(**GRADE)["rc"] != 0
    assert scoped.run(**HUMAN, full=True)["rc"] == 0
    d._event(d.put("n1.txt", _work(scoped), b"N1"), "updated")
    assert scoped.run(**GRADE)["rc"] == 0
    assert _tree(scoped)["n0.txt"] == "N0" and _tree(scoped)["n1.txt"] == "N1"


@pytest.mark.parametrize("name", ["가" * 251 + ".txt", "짧은 이름.txt", "나" * 255, "a" * 240 + ".tar.gz",
                                  "1." + "다" * 246])
def test_parked_name_fits(name):
    """이름을 서로 바꿀 때 잠깐 비켜 두는 이름이 255자를 넘어, 긴 이름끼리는 실행마다 실패했다."""
    from dooray_sync.core.planner import _parked_name

    head, _, new = _parked_name(f"x/{name}", "ABCDEF123456").rpartition("/")
    assert head == "x" and len(new) <= 255 and "옮기는 중 123456" in new
    assert _parked_name(f"{head}/{new}", "123456") == f"{head}/{new}"        # 두 번 붙이지 않는다
    assert Path(new).suffix == Path(name).suffix or name.startswith("1.")


def test_receiving_does_not_list_the_folder_for_every_file(env, monkeypatch):  # noqa: F811
    """한글 이름의 새 파일을 하나 받을 때마다 폴더 목록을 읽어, 파일이 많을수록 느려졌다."""
    from dooray_sync.util import paths

    for i in range(12):
        env.drive._event(env.drive.put(f"보고서{i}.txt", "root", b"R"), "updated")
    seen, real = [], os.listdir
    monkeypatch.setattr(paths.os, "listdir", lambda *a: seen.append(a) or real(*a))
    env.run(**HUMAN)
    assert len([k for k in _tree(env) if k.startswith("보고서")]) == 12
    assert len(seen) < 12


@pytest.mark.parametrize("now", ["that file", "another file", "taken", "its own place", "gone", "waiting"])
def test_where_a_moved_file_is_now(tmp_path, now):
    """폴더를 따라 새 이름 아래로 갔다고 믿기 전에, 거기 있는 것이 그 파일인지 본다. 하나라도 아니면
    이번에는 원격을 옮기지 않는다 — 남의 기록에 이 문서의 id 를 붙이게 된다."""
    from types import SimpleNamespace as NS

    there = tmp_path / "M" / "x.txt"
    there.parent.mkdir()
    if now != "gone":
        there.write_bytes(b"MINE")
        st = os.stat(there)
        size, when = st.st_size, st.st_mtime_ns
    else:
        size, when = 4, 1
    if now == "another file":
        there.write_bytes(b"SOMETHING ELSE")
    me = NS(root=tmp_path, drive_id="d", _dirs_moved=[("F", "M")],
            _dirs_waiting={"m"} if now == "waiting" else set(), _at=lambda rel: tmp_path / rel,
            store=NS(get_by_path=lambda d, rel: "기록" if now == "taken" else None))
    act = NS(new_rel_path="F/x.txt", key="m/x.txt" if now == "its own place" else "e/x.txt",
             decision=NS(local=NS(size=size, mtime_ns=when)))
    assert ex.SyncExecutor._lands_at(me, act) == ("M/x.txt" if now == "that file" else "")
    me._dirs_moved, act.new_rel_path = [], "M/x.txt"    # 폴더는 그대로다 — 그 자리에 있기만 하면 된다
    assert ex.SyncExecutor._lands_at(me, act) == ("" if now in ("gone", "waiting") else "M/x.txt")


@pytest.mark.parametrize("apart", [False, True])
def test_real_path_without_listing(tmp_path, apart):
    """파일마다 부르는 자리는 목록을 읽지 않는다. 맥에서 온 이름(자모가 다 풀린 것)은 그래도 찾아야 한다 —
    못 찾으면 그 옆에 같은 이름을 하나 더 만든다."""
    from unicodedata import normalize

    from dooray_sync.util.paths import real_path

    name = normalize("NFD" if apart else "NFC", "보고서")
    (tmp_path / name).mkdir()
    (tmp_path / name / "표.txt").write_bytes(b"1")
    got = real_path(tmp_path, "보고서/표.txt", listing=False)
    assert got.exists() and got.parent.name == name


def test_what_a_deleted_folder_held():
    """폴더가 지워졌다는 소식 하나로 안의 것까지 적되, 거기서 떠난 것과 그 자리에 새로 온 것은 뺀다."""
    from types import SimpleNamespace as NS

    from dooray_sync.cli.main import _seen_deleted_ids
    from dooray_sync.core.remote import RemoteView

    base = {k: NS(rel_path=k, file_id=i, is_dir=d, sync_status="synced", parent_id=None)
            for k, i, d in [("g", "G", True), ("g/a", "A", False), ("g/out", "O", False),
                            ("g/unread", "U", False), ("g/again", "N", False), ("h", "H", True)]}
    view = RemoteView(deleted_keys={"g"}, gone_ids={"G"}, away_ids={"O"})
    view.unrevisited = [("U", "g/unread")]
    view.entries["g/again"] = NS(file_id="N2", is_dir=False)
    assert set(_seen_deleted_ids(view, base, do_delete=True, previous=[], restored=set())) == {"G", "A"}


@pytest.mark.parametrize("folder", [False, True])
def test_renamed_here_what_was_deleted_there(scoped, folder):  # noqa: F811
    """웹에서 지워진 줄 모르는 파일의 이름을 이 PC 에서 바꿨다. 전체 순회가 그것을 '이동'으로 읽으면
    사람의 파일이 휴지통에 든 문서의 것으로 적혀, 다음 실행이 이 PC 의 것까지 치운다. 새 파일로 올린다."""
    old = "G/g1.txt" if folder else "d0.txt"
    body = (scoped.root / old).read_bytes()
    scoped.drive.web_trash(scoped.ids["G" if folder else old])
    scoped.drive.events = [v for v in scoped.drive.events if v.change_type != "deleted"]
    _can_write(scoped)
    os.rename(scoped.root / old, scoped.root / "mine.txt")
    scoped.run(**GRADE, full=True)
    for _ in range(2):
        scoped.run(**GRADE)
    assert (scoped.root / "mine.txt").read_bytes() == body
    assert "mine.txt" in " ".join(_remote(scoped)) and scoped.ids[old] in scoped.drive.trashed


# ------------------------------------------------ 이 PC 가 받지 않는 자리로 간 것도 '밖'이다
def _unheld(e, how: str, name: str) -> tuple[str, str, str | None]:
    """name 을 이 PC 가 받지 않는 자리로 보낸다. 되돌릴 때 쓸 (id, 이름, 부모)를 돌려준다."""
    fid = e.ids[name]
    was = (fid, name.rpartition("/")[2], e.drive.nodes[fid]["parent"])
    if how == "name":
        _rename(e, fid, "무엇?")
    elif how == "above":                                # 담고 있는 폴더의 이름이 바뀌었다
        up = e.ids[name.rpartition("/")[0]]
        was = (up, e.drive.nodes[up]["name"], e.drive.nodes[up]["parent"])
        _rename(e, up, "무엇?")
    else:
        _rename(e, fid, was[1], next(k for k, n in e.drive.nodes.items() if n["name"] == how))
    return was


def _with_places(e) -> None:
    for name in ("담을 수 없는 폴더?", "skip"):
        e.drive._event(e.drive.put(name, _work(e), type_="folder"), "updated")
    p = cfg.load_config("b")
    p.exclude = [*p.exclude, "skip"]
    cfg.save_config(p)
    e.run(**HUMAN)


@pytest.mark.parametrize("how,name", [
    ("name", "G"), ("name", "d0.txt"), ("above", "G/g1.txt"), ("담을 수 없는 폴더?", "G"),
    ("담을 수 없는 폴더?", "G/g1.txt"), ("skip", "G"), ("skip", "d0.txt")])
@pytest.mark.parametrize("between", ["nothing", "delta", "full"])
@pytest.mark.parametrize("where", ["scoped", "env"])
def test_back_from_where_this_pc_cannot_hold_it(request, how, name, between, where):
    """웹에서 담을 수 없는 이름이 되거나 제외한 폴더로 간 것의 사본을 사람이 치웠다. 제자리로 돌아왔을
    때 '이 PC 에서 지웠다'로 읽고 원격 휴지통에 보냈다. 밖에 있던 것과 같다 — 다시 받는다."""
    e = request.getfixturevalue(where)
    if where == "env":
        e.ids["G"] = e.drive.put("G", "root", type_="folder")
        e.ids["G/g1.txt"] = e.drive.put("g1.txt", e.ids["G"], b"G1")
        for k in ("G", "G/g1.txt"):
            e.drive._event(e.ids[k], "updated")
    _with_places(e)
    was = _unheld(e, how, name)
    e.run(**GRADE)
    there = e.root / name
    shutil.rmtree(there) if there.is_dir() else there.unlink()
    if between != "nothing":
        e.run(**GRADE, full=between == "full")
    _rename(e, *was)
    for _ in range(3):
        e.run(**GRADE)
    assert there.exists() and not e.drive.trashed and _tree(e) == {
        k.removeprefix("WORK/"): v for k, v in _remote(e).items()
        if not k.endswith(("WORK", "보관")) and "?" not in k and "skip" not in k}
    assert _ids(META_MOVED_OUT) == _ids(META_CAME_BACK) == []


@pytest.mark.parametrize("how", ["담을 수 없는 폴더?", "skip"])
@pytest.mark.parametrize("name", ["d0.txt", "G/g1.txt"])
def test_moving_the_copy_leaves_the_original_there(scoped, how, name):  # noqa: F811
    """이 PC 가 받지 않는 폴더로 간 파일의 사본을 여기서 옮겼다. 동료가 넣어 둔 원본을 도로 꺼내 왔다."""
    _with_places(scoped)
    _unheld(scoped, how, name)
    scoped.run(**GRADE)
    _can_write(scoped)
    shutil.move(scoped.root / name, scoped.root / "F" / "옮김.txt")
    for full in (False, False, True, False):
        scoped.run(**GRADE, full=full)
    there = _remote(scoped)
    assert f"WORK/{how}/{name.rpartition('/')[2]}" in there and "WORK/F/옮김.txt" in there
    assert "F/옮김.txt" in _tree(scoped) and not scoped.drive.trashed


@pytest.mark.parametrize("where", ["scoped", "env"])
@pytest.mark.parametrize("full", [False, True])
def test_deleted_while_this_pc_could_not_hold_it(request, where, full):
    """그 사이 웹에서 정말 지웠으면 지운 것이다 — '밖에 있다'로 적힌 채 이 PC 에 영영 남으면 안 된다.
    전체 순회는 지워졌다는 소식을 못 들을 수 있다."""
    e = request.getfixturevalue(where)
    for name in ("F", "d3.txt"):
        _rename(e, e.ids[name], "무엇?" if name == "F" else "무엇?.txt")
    e.run(**GRADE)
    before = _tree(e)
    assert "F/f0.txt" in before and len(_ids(META_MOVED_OUT)) == 2      # 폴더 하나로 적는다
    for name in ("F", "d3.txt"):
        e.drive.web_trash(e.ids[name])
    if full and where == "env":
        e.drive.events = [v for v in e.drive.events if v.change_type != "deleted"]
    e.run(**HUMAN, full=full)
    e.run(**HUMAN)
    assert not {"F/f0.txt", "d3.txt"} & set(_tree(e)) and _ids(META_MOVED_OUT) == []


@pytest.mark.parametrize("how", ["folder uploaded again", "moved in from another folder"])
def test_folder_back_with_what_was_not_always_in_it(scoped, how):  # noqa: F811
    """기록에 적힌 폴더 id 가 옛것인 파일은 '폴더와 함께 나갔다'로 알아보지 못했다. 폴더가 돌아오자
    사람이 치운 사본을 '지웠다'로 읽고 원격 휴지통에 보냈다."""
    d = scoped.drive
    if how == "folder uploaded again":
        d.web_trash(scoped.ids["G"])
        g = d.put("G", _work(scoped), type_="folder")
        fid = d.put("g1.txt", g, b"G1")
        d._event(g, "updated")
        d._event(fid, "updated")
        name = "G/g1.txt"
    else:
        g, fid, name = scoped.ids["G"], scoped.ids["d0.txt"], "G/d0.txt"
        _rename(scoped, fid, "d0.txt", g)
    scoped.run(**GRADE)
    scoped.run(**GRADE)
    assert name in _tree(scoped)
    _rename(scoped, g, "G", scoped.out)
    scoped.run(**GRADE)
    shutil.rmtree(scoped.root / "G")
    _rename(scoped, g, "G", _work(scoped))
    for _ in range(3):
        scoped.run(**GRADE)
    assert name in _tree(scoped) and fid not in d.trashed


@pytest.mark.parametrize("what", ["delete", "rename"])
@pytest.mark.parametrize("name", ["d0.txt", "G"])
def test_came_back_under_another_name_then_changed_here(scoped, what, name):  # noqa: F811
    """다른 이름으로 돌아와 이미 맞춰진 것을 '아직 못 맞춘 것'으로 적어 두어, 그 뒤 사람이 지우면
    되살아나고 이름을 바꾸면 둘이 됐다."""
    fid = scoped.ids[name]
    _rename(scoped, fid, name, scoped.out)
    scoped.run(**GRADE)
    _rename(scoped, fid, "돌아옴.txt", _work(scoped))
    scoped.run(**GRADE)
    assert _ids(META_CAME_BACK) == []
    _can_write(scoped)
    here = scoped.root / "돌아옴.txt"
    assert here.exists()
    if what == "rename":
        os.rename(here, scoped.root / "또 바꿈.txt")
    else:
        shutil.rmtree(here) if here.is_dir() else here.unlink()
    for _ in range(3):
        scoped.run(**HUMAN)                               # 폴더째 지운 것은 무인 임계를 넘는다
    left = [k for k in _tree(scoped) if "돌아옴" in k or "또 바꿈" in k]
    if what == "delete":
        assert not left and fid in scoped.drive.trashed
    else:
        assert left and not any("돌아옴" in k for k in left)
        assert not any("돌아옴" in k for k in _remote(scoped))


def test_moved_here_into_a_folder_renamed_with_its_parent(env):  # noqa: F811
    """담은 폴더와 그 위 폴더의 이름이 함께 바뀌었다. 위 폴더만 옮겨진 실행에서 옛 이름의 폴더를
    원격에 새로 만들어 넣었다."""
    d = env.drive
    sub = d.put("sub", env.ids["F"], type_="folder")
    d._event(d.put("s.txt", sub, b"S"), "updated")
    d._event(sub, "updated")
    env.run(**HUMAN)
    os.rename(env.root / "d0.txt", env.root / "F" / "sub" / "d0.txt")
    _rename(env, sub, "sub2")
    _rename(env, env.ids["F"], "M")
    for _ in range(4):
        env.run(**GRADE)
    assert _remote(env)["M/sub2/d0.txt"] == "D0" and not any("M/sub/" in k for k in _remote(env))
    assert _tree(env) == _remote(env) and not d.trashed


def test_dry_run_says_what_the_run_will_do(scoped):  # noqa: F811
    """뒤늦게 찾은 삭제가 많을 때 '--dry-run' 은 대량 삭제로 멈춘다고 하고 실제 실행은 이어졌다."""
    d = scoped.drive
    for i in range(20):
        d._event(d.put(f"m{i}.txt", scoped.ids["G"], b"M"), "updated")
    scoped.run(**HUMAN)
    _old_era_move_out(scoped, "G")
    _blocked(scoped, "d1.txt", "d0.txt")
    for _ in range(2):
        scoped.run(unattended=False)
    dry = scoped.run(unattended=False, dry_run=True)
    assert (dry["rc"], dry["outcome"]) == (0, "dry_run") and dry["deletes"]["ask"]
    assert not dry["deletes"]["items"]
    asked = scoped.run(unattended=False, dry_run=True, preview_asked=True, allow_bulk_delete=True)
    assert len(asked["deletes"]["items"]) and asked["deletes"]["count"] >= 21
    assert scoped.run(unattended=False)["rc"] == 0 and not _trashed_here(scoped)


@pytest.mark.parametrize("why", ["", "just put there", "no metadata"])
@pytest.mark.parametrize("one_event", [False, True])
def test_moved_here_out_of_a_folder_deleted_there(env, one_event, why):  # noqa: F811
    """이 PC 에서 F 의 파일을 꺼냈고 웹에서는 F 를 지웠다. 소식이 폴더 하나로만 오면 그 파일이 살아 있는
    줄 알고 휴지통에 든 원본을 옮겨, 사람의 파일이 지워진 문서의 것으로 적혔다."""
    name = "F/f0.txt"
    if why == "just put there":                         # 넣은 것이 '바뀌었다'는 소식이 먼저 온다
        name = "F/d0.txt"
        os.rename(env.root / "d0.txt", env.root / "F" / "d0.txt")
        env.run(**GRADE)
        assert "F/d0.txt" in _remote(env)
        env.drive._event(env.ids["d0.txt"], "updated")
    os.rename(env.root / name, env.root / "꺼냄.txt")
    body = (env.root / "꺼냄.txt").read_bytes().decode()
    _trash(env, env.ids["F"], one_event=one_event)
    if why == "no metadata":
        env.drive.fail_meta.add(env.ids[name])
    for _ in range(3):
        env.run(**HUMAN)
    assert _tree(env)["꺼냄.txt"] == _remote(env)["꺼냄.txt"] == body
    assert _tree(env) == _remote(env) and not any(k.startswith("F/") for k in _tree(env))


@pytest.mark.parametrize("one_event", [False, True])
@pytest.mark.parametrize("kw", [GRADE, HUMAN])
def test_old_folder_deleted_after_its_files_went_to_the_new_one(env, monkeypatch, one_event, kw):  # noqa: F811
    """F 를 '옛 F' 로 바꾸고 새 F 를 만들었는데 이 PC 의 F 가 열려 있어 못 옮겼다. 그 뒤 파일을 새 F 로
    옮기고 '옛 F' 를 지웠다. 기록의 F 가 지워졌다고 새 F 에 온 것까지 지워진 것으로 보면 안 된다."""
    d, real = env.drive, os.rename
    _rename(env, env.ids["F"], "옛 F")
    new = d.put("F", "root", type_="folder")
    d._event(new, "updated")
    d._event(d.put("n.txt", new, b"N"), "updated")

    def busy(a, b):
        if str(a).endswith("\\F"):
            raise PermissionError("열려 있음")
        return real(a, b)
    monkeypatch.setattr(ex.os, "rename", busy)
    env.run(**kw)
    monkeypatch.setattr(ex.os, "rename", real)
    assert not (env.root / "옛 F").exists()
    for name in ("d0.txt", "F/f0.txt"):
        _rename(env, env.ids[name], name.rpartition("/")[2], new)
    d._event(d.put("n2.txt", new, b"N2"), "updated")
    _trash(env, env.ids["F"], one_event=one_event)
    env.run(**kw)
    assert not any("d0" in t or "f0" in t for t in _trashed_here(env))
    for _ in range(3):
        env.run(**HUMAN)
    want = {"F/n.txt": "N", "F/n2.txt": "N2", "F/d0.txt": "D0", "F/f0.txt": _tree(env).get("F/f0.txt")}
    assert {k: v for k, v in _tree(env).items() if "/" in k} == want
    assert _tree(env) == _remote(env)


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("event", [False, True])
def test_restored_under_a_name_this_pc_cannot_hold(env, event, full):  # noqa: F811
    """미뤄 둔 원격 삭제를 웹에서 되살리면서 담을 수 없는 이름으로 바꿨다 — 지워진 것이 아니다."""
    _trash(env, env.ids["d0.txt"])
    env.run(**{**GRADE, "max_auto_deletes": 0})
    assert "d0.txt" in _tree(env)
    env.drive.web_restore(env.ids["d0.txt"], event=event)
    _rename(env, env.ids["d0.txt"], "무엇?.txt")
    for kw in ({**HUMAN, "full": full}, HUMAN, GRADE, {**HUMAN, "full": True}, HUMAN):
        env.run(**kw)
        assert "d0.txt" in _tree(env) and _ids(META_MOVED_OUT) == [env.ids["d0.txt"]]
    (env.root / "d0.txt").unlink()
    _rename(env, env.ids["d0.txt"], "d0.txt")
    env.run(**HUMAN)
    env.run(**HUMAN)
    assert _tree(env)["d0.txt"] == "D0" and not env.drive.trashed


@pytest.mark.parametrize("full", [False, True])
def test_folder_and_its_file_go_to_different_places(scoped, full):  # noqa: F811
    """F 는 담을 수 없는 이름이 되었고 그 안의 f0 은 제외한 폴더로 갔다. F 만 적어 두면, F 가 돌아왔을 때
    f0 도 함께 돌아온 줄 안다."""
    _with_places(scoped)
    _unheld(scoped, "skip", "F/f0.txt")
    was = _unheld(scoped, "name", "F")
    scoped.run(**GRADE, full=full)
    assert set(_ids(META_MOVED_OUT)) == {scoped.ids["F"], scoped.ids["F/f0.txt"]}
    shutil.rmtree(scoped.root / "F")
    _rename(scoped, *was)
    for _ in range(3):
        scoped.run(**GRADE)
    here = {k for k in _tree(scoped) if k.startswith("F/")}
    assert "F/f1.txt" in here and "F/f0.txt" not in here
    assert "WORK/skip/f0.txt" in _remote(scoped) and _ids(META_CAME_BACK) == []


def test_never_held_is_not_remembered(scoped):  # noqa: F811
    """처음부터 이 PC 에 없던 것은 '밖으로 갔다'고 적을 것이 없다."""
    d = scoped.drive
    d._event(d.put("처음부터?.txt", _work(scoped), b"X"), "updated")
    for full in (False, True, False):
        scoped.run(**HUMAN, full=full)
        assert _ids(META_MOVED_OUT) == []


def test_bulk_preview_shows_what_waits_for_an_answer():
    """대량 삭제를 묻는 미리보기에 답을 기다리는 삭제가 빠지면, 보여 준 것과 지우는 것이 다르다."""
    calls = []
    sh.bulk_delete_flow("W", run=lambda a: calls.append(a) or 1, ask=lambda *a, **k: False)
    assert {"--dry-run", "--preview-asked", "--allow-bulk-delete"} <= set(calls[0])


# ------------------------------------------------ 제외 규칙을 넣었다가 뺐다
def _exclude(*patterns: str) -> None:
    p = cfg.load_config("b")
    p.exclude = [*patterns]
    cfg.save_config(p)


@pytest.mark.parametrize("where", ["scoped", "env"])
@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("edit", [False, True])
def test_excluded_for_a_while(request, monkeypatch, where, full, edit):
    """동기화하던 폴더를 잠깐 제외했다가 되돌렸다. 스캔에 없는 것을 '이 PC 에 없다'로 읽고 기록을 지워,
    아무도 손대지 않은 파일이 전부 '양쪽 신규'가 되고 충돌 사본이 생겼다."""
    e = request.getfixturevalue(where)
    _can_write(e)
    calls = []
    for name in ("move_to_trash", "move", "rename", "upload_new"):
        monkeypatch.setattr(e.drive, name, lambda *a, _n=name, **k: calls.append(_n))
    before = _tree(e)
    _exclude("F/")
    for kw in ({**HUMAN, "full": full}, GRADE):
        assert e.run(**kw)["plan"]["actions"] == 0
    if edit:
        (e.root / "F" / "f0.txt").write_bytes(b"EDITED")
        e.run(**GRADE)
    _exclude()
    for kw in (GRADE, HUMAN, {**HUMAN, "full": True}):
        assert e.run(**kw)["rc"] == 0
    assert not calls and _ids(META_MOVED_OUT) == []
    assert _tree(e) == {**before, **({"F/f0.txt": "EDITED"} if edit else {})}
    assert e.drive.nodes[e.ids["F/f0.txt"]]["content"].decode() == _tree(e)["F/f0.txt"]


@pytest.mark.parametrize("name", ["F", "F/f0.txt"])
def test_cleared_while_excluded(scoped, name):  # noqa: F811
    """제외해 둔 폴더의 사본을 이 PC 에서 치웠다. 제외를 풀자 원본이 원격 휴지통에 갔다(0.3.7 도 같다)."""
    _exclude("F/")
    scoped.run(**GRADE)
    there = scoped.root / name
    shutil.rmtree(there) if there.is_dir() else there.unlink()
    scoped.run(**GRADE)
    _exclude()
    for kw in (GRADE, HUMAN, {**HUMAN, "full": True}):
        scoped.run(**kw)
    assert there.exists() and not scoped.drive.trashed


def test_cleared_while_many_others_are_excluded(scoped, monkeypatch):  # noqa: F811
    """제외한 것이 이 PC 에 잔뜩 남아 있으면, 그 사이 치운 몇 개를 알아보지 못했다 — 남아 있는 것부터 묻느라 한
    실행이 물어볼 수 있는 수를 다 썼다. 제외를 풀자 원본이 원격 휴지통에 갔다(0.3.7 도 같다)."""
    for n in range(8):
        scoped.drive._event(scoped.drive.put(f"a{n}.dat", _work(scoped), b"%d" % n), "updated")
    z = [scoped.drive.put(f"z{n}.dat", _work(scoped), b"z%d" % n) for n in range(2)]
    for fid in z:
        scoped.drive._event(fid, "updated")
    scoped.run(**HUMAN)
    _exclude("*.dat")
    monkeypatch.setattr(cli, "DEFAULT_PROBE_BUDGET", 4)
    scoped.run(**GRADE)
    for n in range(2):
        (scoped.root / f"z{n}.dat").unlink()
    for _ in range(2):
        scoped.run(**GRADE)
    _exclude()
    for kw in (GRADE, HUMAN, {**HUMAN, "full": True}):
        scoped.run(**kw)
    assert not scoped.drive.trashed.intersection(z) and (scoped.root / "z0.dat").exists()


def test_copied_out_of_an_excluded_folder(scoped):  # noqa: F811
    """제외한 폴더의 파일을 다른 데로 복사했을 뿐이다 — 옮긴 것으로 읽고 원본을 옮기면 안 된다."""
    scoped.drive.nodes[scoped.ids["F/f0.txt"]].update(content=b"ONLY ONE", version=2)
    scoped.drive._event(scoped.ids["F/f0.txt"], "updated")
    scoped.run(**HUMAN)
    _exclude("F/")
    scoped.run(**GRADE)
    _can_write(scoped)
    shutil.copy2(scoped.root / "F" / "f0.txt", scoped.root / "G" / "복사.txt")
    for full in (False, True, False):
        scoped.run(**GRADE, full=full)
    there = _remote(scoped)
    assert "WORK/F/f0.txt" in there and "WORK/G/복사.txt" in there


@pytest.mark.parametrize("to", ["밖", "담을 수 없는 폴더?", "skip"])
@pytest.mark.parametrize("between", [False, True])
def test_a_file_takes_the_name_of_the_emptied_folder(scoped, to, between):  # noqa: F811
    """G 의 파일을 밖으로 옮기고, 빈 G 를 지우고, 파일 d0 을 G 로 바꿨다. 첫 실행은 사본을 '그대로 둔다'고
    적고, 다음 실행이 옛 폴더째 휴지통에 보냈다."""
    _with_places(scoped)
    if to == "밖":
        _rename(scoped, scoped.ids["G/g1.txt"], "g1.txt", scoped.out)
    else:
        _unheld(scoped, to, "G/g1.txt")
    if between:
        scoped.run(**GRADE)
    _trash(scoped, scoped.ids["G"])
    _rename(scoped, scoped.ids["d0.txt"], "G")
    for kw in (GRADE, GRADE, HUMAN, GRADE):
        scoped.run(**kw)
        assert _tree(scoped)["G/g1.txt"] == "G1" and not _trashed_here(scoped)


@pytest.mark.parametrize("one_event", [False, True])
@pytest.mark.parametrize("edit", [False, True])
def test_moved_into_a_folder_inside_the_new_one(scoped, one_event, edit):  # noqa: F811
    """F 를 G 로 바꾸고(밖으로 간 옛 G 의 사본에 막혔다) 새 F 와 그 안에 새 sub 를 만들었다. d0 을 새
    F/sub 로 옮기고 옛 F 를 지웠다. 적어 둔 것은 새 F 하나라, 옛 F/sub 가 지워졌다는 말을 새 sub 의
    것으로 읽고 멀쩡한 d0 을 휴지통에 보냈다."""
    d = scoped.drive
    sub = d.put("sub", scoped.ids["F"], type_="folder")
    d._event(sub, "updated")
    d._event(d.put("s.txt", sub, b"S"), "updated")
    stays = d.put("t.txt", sub, b"T")                   # 이름도 자리도 그대로인 채 새 sub 로 간다
    d._event(stays, "updated")
    scoped.run(**HUMAN)
    _rename(scoped, scoped.ids["G"], "G", scoped.out)
    _rename(scoped, scoped.ids["F"], "G")
    new = d.put("F", _work(scoped), type_="folder")
    new_sub = d.put("sub", new, type_="folder")
    for fid in (new, new_sub, d.put("n.txt", new_sub, b"N")):
        d._event(fid, "updated")
    scoped.run(**GRADE)
    _can_write(scoped)
    if edit:
        (scoped.root / "d0.txt").write_bytes(b"EDITED")
    _rename(scoped, scoped.ids["d0.txt"], "d0.txt", new_sub)
    _rename(scoped, stays, "t.txt", new_sub)
    before = list(d.events)
    d.web_trash(scoped.ids["F"])
    if one_event:                                       # 폴더마다 하나씩은 온다
        d.events = [e for e in d.events if e in before or e.file_id in (scoped.ids["F"], sub)]
    scoped.run(**GRADE)
    assert not any("d0" in t or "t.txt" in t for t in _trashed_here(scoped))
    for _ in range(4):
        scoped.run(**HUMAN)
    want = "EDITED" if edit else "D0"
    assert _tree(scoped)["F/sub/t.txt"] == _remote(scoped)["WORK/F/sub/t.txt"] == "T"
    assert _tree(scoped)["F/sub/d0.txt"] == _remote(scoped)["WORK/F/sub/d0.txt"] == want
    assert d.nodes[scoped.ids["d0.txt"]]["content"].decode() == want and scoped.ids["d0.txt"] not in d.trashed


def test_moved_here_into_a_folder_that_waits_for_another(env):  # noqa: F811
    """P 를 Q 로, P/N 을 맨 위로, F 를 그 N 안으로 옮겼다. F 의 이동은 N 을 기다리느라 두 번째로 미뤄졌는데
    그것을 몰라, 여기서 F 에 넣은 파일을 위해 옛 이름의 F 를 원격에 새로 만들었다."""
    d = env.drive
    p = d.put("P", "root", type_="folder")
    n = d.put("N", p, type_="folder")
    for fid in (p, n, d.put("n.txt", n, b"N"), d.put("p.txt", p, b"P")):
        d._event(fid, "updated")
    env.run(**HUMAN)
    os.rename(env.root / "d0.txt", env.root / "F" / "d0.txt")
    _rename(env, p, "Q")
    _rename(env, n, "N", "root")
    _rename(env, env.ids["F"], "F", n)
    for _ in range(4):
        env.run(**GRADE)
        assert not any(k.startswith("F/") for k in _remote(env))
        assert not any(x["name"] == "F" for x in d.alive("root"))
    assert _remote(env)["N/F/d0.txt"] == "D0" and _tree(env) == _remote(env) and not d.trashed


def test_deleted_for_real_after_the_exclude_is_gone(scoped):  # noqa: F811
    """제외했다가 되돌린 뒤에 지운 것은 정말 지운 것이다 — '밖에 있다'로 적혀 있으면 되살아난다."""
    _exclude("F/")
    scoped.run(**GRADE)
    assert _ids(META_MOVED_OUT) == []
    _exclude()
    scoped.run(**GRADE)
    _can_write(scoped)
    (scoped.root / "F" / "f0.txt").unlink()
    for _ in range(3):
        scoped.run(**GRADE)
    assert "F/f0.txt" not in _tree(scoped) and scoped.ids["F/f0.txt"] in scoped.drive.trashed


@pytest.mark.parametrize("full", [False, True])
def test_deleted_there_while_excluded(scoped, full):  # noqa: F811
    """제외해 둔 동안 웹에서 지웠다. 이 PC 의 사본은 제외한 동안 건드리지 않고, 기록은 정리한다."""
    _exclude("F/")
    scoped.run(**GRADE)
    _trash(scoped, scoped.ids["F/f0.txt"])
    scoped.run(**HUMAN, full=full)
    assert "F/f0.txt" in _tree(scoped) and not _trashed_here(scoped)
    with Store(cfg.db_path("b")) as s:
        assert "F/f0.txt" not in {r.rel_path for r in s.iter_files(cfg.load_config("b").drive_id)}


# ------------------------------------------------ 폴더와 함께 지워졌다는 것은 짐작이다
def _rebuild(e, *, one_event: bool) -> str:
    """웹에서 새 폴더를 만들어 F 의 것을 전부 옮겨 담고, 빈 F 를 지우고, 그 이름을 되돌렸다."""
    d = e.drive
    new = d.put("X", _work(e), type_="folder")
    d._event(new, "updated")
    for n in [n for n in d.nodes.values() if n["parent"] == e.ids["F"]]:
        _rename(e, n["id"], n["name"], new)
    _trash(e, e.ids["F"], one_event=one_event)
    _rename(e, new, "F")
    return new


@pytest.mark.parametrize("one_event", [False, True])
@pytest.mark.parametrize("kw", [GRADE, HUMAN])
@pytest.mark.parametrize("fails", [0, 1, 3])
@pytest.mark.parametrize("path", ["그때", "지금"])
def test_rebuilt_under_its_old_name(scoped, monkeypatch, one_event, kw, fails, path):  # noqa: F811
    """새 폴더의 목록을 한 번 못 읽었다. 옮겨 담은 것은 기록의 자리에 그대로 있는데, '지운 옛 폴더에 들어
    있던 것'으로 읽어 이 PC 에서 휴지통에 보냈다.

    path: 안의 것의 소식에 실린 경로가 폴더 이름을 되돌리기 전의 것(X/f0.txt)인지 지금의 것인지. 실측하지
    못해 둘 다 본다 — 앞의 것이면 이제 없는 X 를 이 PC 에 만들고 원격에도 올렸다."""
    d = scoped.drive
    if path == "지금":
        raw = d.iter_changes
        monkeypatch.setattr(d, "iter_changes", lambda *a, **k: (
            (e if e.is_deleted else dataclasses.replace(
                e, parent_path=d.get_file_meta("d", e.file_id).parent_path), at)
            for e, at in raw(*a, **k)))
    sub = d.put("sub", scoped.ids["F"], type_="folder")
    for fid in (sub, d.put("s.txt", sub, b"S")):
        d._event(fid, "updated")
    scoped.run(**HUMAN)
    before = _tree(scoped)
    new = _rebuild(scoped, one_event=one_event)
    for n in range(5):
        d.fail_list = {new} if n < fails else set()
        scoped.run(**kw)
        assert _tree(scoped) == before and not _trashed_here(scoped)
    assert _remote(scoped) == {f"WORK/{k}": v for k, v in before.items()}


@pytest.mark.parametrize("then", ["gone", "rebuilt", "file", "back", "out", "again"])
def test_seen_alive_just_before_its_folder_was_deleted(scoped, then):  # noqa: F811
    """f0 을 고친 뒤 F 를 지웠고 소식은 폴더 하나로 왔다. f0 도 함께 갔다 — F 자리에 새것이 와 있어도(rebuilt,
    file) 그렇다. 그 뒤에 f0 을 따로 되살렸거나(back) 밖으로 옮겼으면(out) 아니다."""
    d = scoped.drive
    f0 = scoped.ids["F/f0.txt"]
    d.nodes[f0].update(content=b"WEB", version=2)
    d._event(f0, "updated")
    _trash(scoped, scoped.ids["F"], one_event=True)
    if then == "rebuilt":
        new = d.put("F", _work(scoped), type_="folder")
        d._event(new, "updated")
        d._event(d.put("n.txt", new, b"N"), "updated")
    elif then == "file":
        _rename(scoped, scoped.ids["d0.txt"], "F")
    elif then in ("back", "out"):
        d.trashed.discard(f0)
        _rename(scoped, f0, "f0.txt", _work(scoped) if then == "back" else scoped.out)
    elif then == "again":
        new = d.put("F", _work(scoped), type_="folder")
        d._event(new, "updated")
        d._event(d.put("f0.txt", new, b"AGAIN"), "updated")
    for kw in (HUMAN, HUMAN, {**HUMAN, "full": True}):
        scoped.run(**kw)
    tree = _tree(scoped)
    if then == "out":
        assert tree["F/f0.txt"] == "F0" and _ids(META_MOVED_OUT) == [f0]
    else:
        want = {"rebuilt": {"F/n.txt": "N"}, "file": {"F": "D0"}, "back": {"f0.txt": "WEB"},
                "again": {"F/f0.txt": "AGAIN"}}.get(then, {})
        assert {k: v for k, v in tree.items() if k[0] in "Ff"} == want
        assert _remote(scoped) == {f"WORK/{k}": v for k, v in tree.items()}


@pytest.mark.parametrize("pattern", ["F/sub", "*/sub", "f/SUB", "F/sub/", "F/s*"])
@pytest.mark.parametrize("full", [False, True])
def test_excluded_by_a_path_without_a_slash(scoped, monkeypatch, pattern, full):  # noqa: F811
    """'F/sub' 를 제외했다(끝에 / 없이). 스캔은 그 폴더에 들어가지 않는데 안의 파일은 '제외 아님'이라, 사람이
    지운 것으로 읽고 두레이 휴지통에 보냈다(0.3.7 도 같다)."""
    d = scoped.drive
    sub = d.put("sub", scoped.ids["F"], type_="folder")
    deep = d.put("deep", sub, type_="folder")
    for fid in (sub, deep, d.put("s.txt", sub, b"S"), d.put("t.txt", deep, b"T")):
        d._event(fid, "updated")
    scoped.run(**HUMAN)
    before = _tree(scoped)
    _exclude(pattern)
    for kw in (GRADE, {**HUMAN, "full": full}, GRADE):
        assert scoped.run(**kw)["plan"]["actions"] == 0
    d._event(d.put("new.txt", deep, b"NEW"), "updated")     # 제외한 폴더에 온 것은 받지 않는다
    scoped.run(**GRADE)
    assert _tree(scoped) == before and not d.trashed
    _exclude()
    for kw in (GRADE, {**HUMAN, "full": True}):
        assert scoped.run(**kw)["rc"] == 0
    assert _tree(scoped) == {**before, "F/sub/deep/new.txt": "NEW"} and not d.trashed
