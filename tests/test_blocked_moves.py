"""이름이 바뀐 항목이 옮겨 올 자리에 옛것이 남아 있는 경우 (2026-12-30 사용자 요구).

웹에서 폴더 G 를 지우고 F 를 G 로 바꾸면, 이 PC 에서는 "옮길 자리에 이미 파일이 있습니다"
만 반복하고 개명이 **영영** 막혔다 — 전체 순회를 해도 같았다. 옮겨 올 자리는 판정에서 통째로
건너뛰어, 거기 남은 옛 G 를 아무도 치우지 않았기 때문이다.

지키는 것:
  1. 옛것은 '원격에서 지워진 것' 그대로 다룬다 — 삭제 관문을 똑같이 거친다.
  2. 이 PC 에서 고친 것·이 PC 에만 있는 것은 덮지도 지우지도 않는다.
  3. 폴더를 합칠 때 하나라도 겹치면 아무것도 옮기지 않는다.
  4. 어디서 끊겨도 다음 실행이 잇는다.
"""
from __future__ import annotations

import contextlib
import ctypes
import os
import shutil
import sqlite3
import stat
import unicodedata
from pathlib import Path

import pytest

from dooray_sync import config as cfg
from dooray_sync.auto import runner
from dooray_sync.core import executor as ex
from dooray_sync.store.db import (
    META_LAST_FULL_SCAN, META_LEFT_BEHIND, META_MOVED_OUT, META_RECHECK_FULL,
    META_UNDONE_LOCAL_TRASH, Store)
from tests.test_delete_batches import GRADE, _confirm, _Loop, env  # noqa: F401

HUMAN = dict(unattended=False, allow_bulk_delete=True)


def _tree(env) -> dict[str, str]:
    return {p.relative_to(env.root).as_posix(): p.read_bytes().decode()
            for p in env.root.rglob("*")
            if p.is_file() and not p.name.startswith("keep") and ".dooraysync_tmp" not in p.parts}


def _remote(env) -> dict[str, str]:
    out: dict[str, str] = {}

    def walk(pid: str, pre: str) -> None:
        for n in env.drive.alive(pid):
            if n["type"] == "folder":
                walk(n["id"], pre + n["name"] + "/")
            elif not n["name"].startswith("keep"):
                out[pre + n["name"]] = n["content"].decode()
    walk("root", "")
    return out


def _trashed_here(env) -> list[str]:
    return sorted(n.split("_", 1)[1] for n in os.listdir(env.tmp / "recycle"))


def _rename(env, fid: str, name: str, parent: str | None = None) -> None:
    env.drive.nodes[fid]["name"] = name
    if parent is not None:
        env.drive.nodes[fid]["parent"] = parent
    env.drive._event(fid, "updated")


def _trash(env, fid: str, *, one_event: bool = False) -> None:
    """one_event: 폴더 삭제가 폴더 하나의 사건으로만 오는 경우 — 실측하지 않았으므로 둘 다 본다."""
    before = list(env.drive.events)
    env.drive.web_trash(fid)
    if one_event:
        env.drive.events = [e for e in before if e.file_id != fid] + [
            e for e in env.drive.events if e.file_id == fid]


def _settled(env, **kw) -> None:
    """양쪽이 같고, 더 돌려도 할 일이 없다."""
    assert _tree(env) == _remote(env)
    for full in (False, True):
        rep = env.run(**{**HUMAN, **kw, "full": full})
        assert rep["plan"]["actions"] == 0 and rep["plan"]["protected"] == 0, rep["plan"]
    assert _tree(env) == _remote(env)


@pytest.fixture()
def two(env):  # noqa: F811
    """G/{f0,g1}.txt 를 더한다 — F 와 이름이 겹치는 것 하나, 안 겹치는 것 하나."""
    g = env.ids["G"] = env.drive.put("G", "root", type_="folder")
    env.drive._event(g, "updated")
    for n in ("f0.txt", "g1.txt"):
        env.ids[f"G/{n}"] = env.drive.put(n, g, f"old {n}".encode())
        env.drive._event(env.ids[f"G/{n}"], "updated")
    env.run(**HUMAN)
    assert _tree(env) == _remote(env)
    return env


@pytest.mark.parametrize("one_event", [False, True])
@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("unattended", [False, True])
def test_folder_renamed_onto_a_deleted_one(two, one_event, full, unattended):
    _trash(two, two.ids["G"], one_event=one_event)
    _rename(two, two.ids["F"], "G")
    kw = dict(unattended=True, max_auto_deletes=100, allow_bulk_delete=True) if unattended else HUMAN
    if unattended:                      # 1% 임계까지 풀어 주는 설정은 없다 — 확인한 것으로 돌린다
        items = two.run(**{**kw, "dry_run": True, "full": full})["deletes"]["items"]
        assert sorted(i["path"] for i in items) == ["G/f0.txt", "G/g1.txt"]
        kw = dict(unattended=True, confirmed_deletes=_confirm(two.tmp, items))
    rep = two.run(**kw, full=full)
    assert rep["rc"] == 0 and rep["result"]["protected"] == 0
    assert not (two.root / "F").exists()
    assert _tree(two)["G/f0.txt"] == "F0" and "G/g1.txt" not in _tree(two)
    assert _trashed_here(two) == ["f0.txt", "g1.txt"]       # 옛 G 의 것만, 휴지통으로
    _settled(two)


@pytest.mark.parametrize("full", [False, True])
def test_file_renamed_onto_a_deleted_one(env, full):  # noqa: F811
    env.drive.web_trash(env.ids["d1.txt"])
    _rename(env, env.ids["d0.txt"], "d1.txt")
    rep = env.run(**GRADE, full=full)                   # 1건 — 무인 임계 안이라 묻지 않는다
    assert rep["result"]["protected"] == 0 and rep["result"]["done"]["LOCAL_MOVE"] == 1
    assert _tree(env)["d1.txt"] == "D0" and "d0.txt" not in _tree(env)
    _settled(env)


@pytest.mark.parametrize("full", [False, True])
def test_waiting_for_an_answer_moves_nothing_and_forgets_nothing(two, full):
    """삭제를 묻는 동안(또는 '아니오'라고 한 동안) 두 폴더 다 그대로다. 몇 번을 돌아도 잊지 않는다."""
    _trash(two, two.ids["G"])
    _rename(two, two.ids["F"], "G")
    before = _tree(two)
    for i in range(4):
        rep = two.run(max_auto_deletes=0, max_auto_delete_mb=50, full=full and i == 1)
        assert rep["deletes"]["deferred"] == 2 and _tree(two) == before
        with Store(cfg.db_path("b")) as s:
            assert not s.get_meta(META_RECHECK_FULL)        # 이미 아는 것이라 전체 순회는 필요 없다
    two.run(**HUMAN)
    assert _tree(two)["G/f0.txt"] == "F0"
    _settled(two)


def test_batches_end_with_the_rename(two):
    """창의 '예' 흐름 — 묶음마다 확인한 것만 지우고, 겹치는 것이 없어지는 대로 이름이 바뀐다."""
    _trash(two, two.ids["G"])
    _rename(two, two.ids["F"], "G")
    items = two.run(**GRADE, dry_run=True)["deletes"]["items"]
    assert len(items) == 2
    for i, it in enumerate(items):
        rep = two.run(confirmed_deletes=_confirm(two.tmp, [it]))
        assert rep["deletes"]["done"] == 1, rep["deletes"]
        assert {x["id"] for x in rep["deletes"]["items"]} == {x["id"] for x in items[i:]}
    assert not (two.root / "F").exists() and _tree(two)["G/f0.txt"] == "F0"
    _settled(two)


def test_nothing_moves_until_every_collision_is_gone(two):
    """겹치는 것이 둘인데 하나만 확인했다 — 반쯤 옮긴 폴더를 만들지 않는다."""
    extra = two.drive.put("f1.txt", two.ids["G"], b"old f1.txt")
    two.drive._event(extra, "updated")
    two.run(**HUMAN)
    _trash(two, two.ids["G"])
    _rename(two, two.ids["F"], "G")
    items = {i["path"]: i for i in two.run(**GRADE, dry_run=True)["deletes"]["items"]}
    rep = two.run(confirmed_deletes=_confirm(two.tmp, [items["G/f0.txt"]]))
    assert rep["deletes"]["done"] == 1 and rep["deletes"]["done_ids"] == [items["G/f0.txt"]["id"]]
    t = _tree(two)
    assert all(t[f"F/f{i}.txt"] == f"F{i}" for i in range(7)) and "G/f0.txt" not in t
    rep = two.run(confirmed_deletes=_confirm(two.tmp, [items["G/f1.txt"]]))
    assert rep["deletes"]["done"] == 1 and not rep["deletes"]["failed"]
    assert _tree(two)["G/f1.txt"] == "F1" and not (two.root / "F").exists()
    two.run(**HUMAN)
    _settled(two)


def test_unsynced_files_travel_with_the_folder(two):
    """옮겨 가는 폴더에 아직 안 올린 파일이 있으면 함께 간다. 옛 G 의 내 파일도 남는다."""
    (two.root / "F" / "mine.txt").write_bytes(b"NEW IN F")
    (two.root / "G" / "also.txt").write_bytes(b"NEW IN G")
    (two.root / "G" / "g1.txt").write_bytes(b"EDITED")      # 겹치지 않는 수정본 — 보존이 이긴다
    _trash(two, two.ids["G"])
    _rename(two, two.ids["F"], "G")
    for _ in range(3):
        two.run(**HUMAN)
    t = _tree(two)
    assert (t["G/mine.txt"], t["G/also.txt"], t["G/g1.txt"], t["G/f0.txt"]) == (
        "NEW IN F", "NEW IN G", "EDITED", "F0")
    _settled(two)


@pytest.mark.parametrize("full", [False, True])
def test_edited_file_in_the_way_becomes_a_conflict_copy(two, full):
    """옛 G 의 파일을 이 PC 에서 고쳤고, 같은 이름의 새것이 온다 — 무인은 손대지 않고, 사람
    실행은 둘 다 남긴다."""
    (two.root / "G" / "f0.txt").write_bytes(b"MY EDIT")
    _trash(two, two.ids["G"])
    _rename(two, two.ids["F"], "G")
    rep = two.run(max_auto_deletes=100, full=full)
    assert rep["conflicts_deferred"] == 1
    assert _tree(two)["G/f0.txt"] == "MY EDIT" and _tree(two)["F/f0.txt"] == "F0"
    for _ in range(3):
        two.run(**HUMAN, full=full)
    t = _tree(two)
    copies = [k for k in t if "충돌" in k]
    assert len(copies) == 1 and t[copies[0]] == "MY EDIT" and t["G/f0.txt"] == "F0"
    _settled(two)


@pytest.mark.parametrize("name", ["d1.txt", "new.txt"])
def test_my_own_file_in_the_way_of_a_renamed_file(env, name):  # noqa: F811
    """고친 파일(d1)이든 이 PC 에만 있는 파일(new)이든 덮지 않는다."""
    if name in env.ids:
        env.drive.web_trash(env.ids[name])
    (env.root / name).write_bytes(b"MINE")
    _rename(env, env.ids["d0.txt"], name)
    for _ in range(2):
        rep = env.run(**GRADE)
        assert rep["conflicts_deferred"] == 1 and _tree(env)[name] == "MINE"
    for _ in range(2):
        env.run(**HUMAN)
    t = _tree(env)
    assert t[name] == "D0" and sorted(t.values()).count("MINE") == 1
    _settled(env)


@pytest.mark.parametrize("full", [False, True])
def test_names_swapped_between_two_files(env, full):  # noqa: F811
    a, b = env.ids["d0.txt"], env.ids["d1.txt"]
    _rename(env, a, "tmp"); _rename(env, b, "d0.txt"); _rename(env, a, "d1.txt")
    rep = env.run(**GRADE, full=full)
    assert rep["result"]["done"] == {"LOCAL_MOVE": 2} and rep["deletes"]["planned"] == 0
    assert (_tree(env)["d0.txt"], _tree(env)["d1.txt"]) == ("D1", "D0")
    _settled(env)


def test_names_swapped_between_two_folders_and_a_chain(two):
    env = two
    h = env.ids["H"] = env.drive.put("H", "root", type_="folder")
    env.drive._event(h, "updated")
    env.drive._event(env.drive.put("h.txt", h, b"H"), "updated")
    env.run(**HUMAN)
    _rename(env, env.ids["F"], "t"); _rename(env, env.ids["G"], "F"); _rename(env, env.ids["F"], "G")
    env.run(**GRADE)
    assert _tree(env)["G/f1.txt"] == "F1" and _tree(env)["F/g1.txt"] == "old g1.txt"
    # H → Z, 옛 F(지금 G) → H, 옛 G(지금 F) → G : 이름순으로는 되지 않는 순서다
    _rename(env, h, "Z"); _rename(env, env.ids["F"], "H"); _rename(env, env.ids["G"], "G")
    env.run(**GRADE)
    t = _tree(env)
    assert t["Z/h.txt"] == "H" and t["H/f1.txt"] == "F1" and t["G/g1.txt"] == "old g1.txt"
    _settled(env)


def test_folder_moved_into_a_new_folder_of_its_own_name(env):  # noqa: F811
    """F 를 새로 만들고 옛 F 를 그 안에 넣었다 — 자기 안으로 들어가는 이동이다."""
    old = env.ids["F"]
    _rename(env, old, "inner")
    new = env.drive.put("F", "root", type_="folder")
    env.drive._event(new, "updated")
    _rename(env, old, "inner", parent=new)
    for _ in range(3):
        env.run(**GRADE)
    assert _tree(env)["F/inner/f0.txt"] == "F0"
    _settled(env)


def test_stopping_halfway_through_a_swap_loses_nothing(env, monkeypatch):  # noqa: F811
    """임시 이름에 비켜 둔 채 죽어도 '로컬에서 지웠다'로 읽지 않는다."""
    a, b = env.ids["d0.txt"], env.ids["d1.txt"]
    _rename(env, a, "tmp"); _rename(env, b, "d0.txt"); _rename(env, a, "d1.txt")
    real, n = os.rename, {"i": 0}

    def stop(s, t):
        n["i"] += 1
        if n["i"] == 2:
            raise KeyboardInterrupt
        return real(s, t)

    monkeypatch.setattr(ex.os, "rename", stop)
    env.run(**GRADE)
    monkeypatch.setattr(ex.os, "rename", real)
    assert sorted(v for k, v in _tree(env).items() if v in ("D0", "D1")) == ["D0", "D1"]
    for _ in range(2):
        env.run(**GRADE)
    assert (_tree(env)["d0.txt"], _tree(env)["d1.txt"]) == ("D1", "D0")
    assert not {a, b} & env.drive.trashed
    _settled(env)


@pytest.mark.parametrize("at", [1, 3, 6])
@pytest.mark.parametrize("why", [KeyboardInterrupt, PermissionError])
def test_stopping_halfway_through_a_merge(two, monkeypatch, at, why):
    """합치는 도중에 끊기거나(Ctrl+C) 한 파일이 열려 있어도 다음 실행이 잇는다."""
    (two.root / "G" / "also.txt").write_bytes(b"NEW IN G")          # 비지 않아 합치게 된다
    _trash(two, two.ids["G"])
    _rename(two, two.ids["F"], "G")
    real, n = os.rename, {"i": 0}

    def stop(s, t):
        n["i"] += 1
        if n["i"] == at:
            raise why("열려 있음")
        return real(s, t)

    monkeypatch.setattr(ex.os, "rename", stop)
    two.run(**HUMAN)
    monkeypatch.setattr(ex.os, "rename", real)
    seen = {v for v in _tree(two).values()}
    assert {f"F{i}" for i in range(7)} | {"NEW IN G"} <= seen
    for _ in range(3):
        two.run(**HUMAN)
    assert not (two.root / "F").exists()
    _settled(two)


def test_folder_in_use_then_a_new_file_arrives_inside(env, monkeypatch):  # noqa: F811
    """F 안의 파일이 열려 있어 개명이 한 번 실패한 사이, 새 이름의 폴더에 새 파일이 먼저 왔다
    (0.3.7 이 남긴 상태 — 이제는 먼저 받지 않는다). 다음 실행이 둘을 합친다."""
    _rename(env, env.ids["F"], "G")
    env.drive._event(env.drive.put("later.txt", env.ids["F"], b"LATER"), "updated")
    sub = env.drive.put("sub", env.ids["F"], type_="folder")
    env.drive._event(sub, "updated")
    real = os.rename

    def busy(s, t):
        raise PermissionError("열려 있음")

    monkeypatch.setattr(ex.os, "rename", busy)
    note = ex.SyncExecutor._note_stuck
    monkeypatch.setattr(ex.SyncExecutor, "_note_stuck", lambda *a: None)
    env.run(**GRADE)
    monkeypatch.setattr(ex.SyncExecutor, "_note_stuck", note)
    assert (env.root / "G").exists() and (env.root / "F" / "f0.txt").exists()
    monkeypatch.setattr(ex.os, "rename", real)
    for _ in range(3):
        env.run(**GRADE)
    assert not (env.root / "F").exists() and _tree(env)["G/later.txt"] == "LATER"
    assert (env.root / "G" / "sub").is_dir()
    _settled(env)


def test_a_folder_that_only_moved_elsewhere_is_not_merged_into(two, monkeypatch):
    """G 가 지워진 것이 아니라 Z 로 이름이 바뀌었는데 그 개명이 실패하면(파일이 열려 있음),
    F 를 아직 남의 것인 G 에 섞지 않는다."""
    (two.root / "G" / "f0.txt").rename(two.root / "G" / "f9.txt")       # 겹치는 이름을 없앤다
    two.run(**HUMAN)
    two.run(**HUMAN)
    _rename(two, two.ids["G"], "Z")
    _rename(two, two.ids["F"], "G")
    real = os.rename

    def busy(s, t):
        if str(s).endswith("\\G"):
            raise PermissionError("열려 있음")
        return real(s, t)

    monkeypatch.setattr(ex.os, "rename", busy)
    two.run(**GRADE)
    assert _tree(two)["G/g1.txt"] == "old g1.txt" and _tree(two)["F/f0.txt"] == "F0"
    monkeypatch.setattr(ex.os, "rename", real)
    two.run(**GRADE)
    assert _tree(two)["Z/g1.txt"] == "old g1.txt" and _tree(two)["G/f0.txt"] == "F0"
    _settled(two)


def test_already_stuck_from_an_older_version(two):
    """0.3.7 이 옛 G 의 삭제를 잊은 채 막혀 있던 PC — 한 번 전체 순회로 확인하고 스스로 풀린다."""
    _trash(two, two.ids["G"])
    _rename(two, two.ids["F"], "G")
    two.run(max_auto_deletes=0)
    with Store(cfg.db_path("b")) as s:
        for k in (META_UNDONE_LOCAL_TRASH, META_LEFT_BEHIND):
            s.set_meta(k, "")
        s.set_meta(META_LAST_FULL_SCAN, "2026-12-01T00:00:00")
    before = _tree(two)
    rep = two.run(**HUMAN)
    assert rep["mode"] == "delta" and rep["deletes"]["planned"] == 0 and _tree(two) == before
    rep = two.run(**HUMAN)
    assert rep["mode"] == "full" and "이름이 바뀐" in rep["why_full"]
    assert _tree(two)["G/f0.txt"] == "F0"
    assert two.run(**HUMAN)["mode"] == "delta"
    _settled(two)


def test_recheck_is_at_most_once_a_day_and_not_without_propagation(two):
    _trash(two, two.ids["G"])
    _rename(two, two.ids["F"], "G")
    two.run(max_auto_deletes=0)
    with Store(cfg.db_path("b")) as s:
        s.set_meta(META_UNDONE_LOCAL_TRASH, "")             # 마지막 전체 순회는 방금이다
    for _ in range(2):
        assert two.run(**HUMAN)["mode"] == "delta"


def test_restored_folder_is_not_cleared(two):
    """지웠던 G 를 다른 이름으로 되살렸으면 지울 것이 아니라 옮길 것이다."""
    _trash(two, two.ids["G"])
    _rename(two, two.ids["F"], "G")
    two.run(max_auto_deletes=0)
    for k in ("G", "G/f0.txt", "G/g1.txt"):
        two.drive.trashed.discard(two.ids[k])
    _rename(two, two.ids["G"], "G2")
    two.run(**HUMAN)
    two.run(**HUMAN)
    assert _tree(two)["G2/g1.txt"] == "old g1.txt" and _tree(two)["G/f0.txt"] == "F0"
    assert _trashed_here(two) == []
    _settled(two)


@pytest.mark.parametrize("failing", ["list", "meta"])
def test_not_sure_means_nothing_is_cleared(two, failing):
    """옮겨 온 폴더의 안을 못 읽었으면, 거기 없다고 해서 지워졌다고 하지 않는다."""
    _trash(two, two.ids["G"], one_event=True)
    _rename(two, two.ids["F"], "G")
    if failing == "list":
        two.drive.fail_list.add(two.ids["F"])
    else:
        two.run(max_auto_deletes=0)
        two.drive.fail_meta.add(two.ids["F"])
        two.drive.fail_list.add("root")
    before = _tree(two)
    two.run(**HUMAN)
    assert _tree(two) == before and _trashed_here(two) == []
    two.drive.fail_list.clear()
    two.drive.fail_meta.clear()
    two.run(**HUMAN)
    two.run(**HUMAN)
    assert _tree(two)["G/f0.txt"] == "F0"
    _settled(two)


def test_old_folder_already_gone_here_too(two):
    """이 PC 에서도 G 를 지웠다 — 디스크는 비었고 기록만 남은 자리다."""
    shutil.rmtree(two.root / "G")
    _trash(two, two.ids["G"])
    _rename(two, two.ids["F"], "G")
    rep = two.run(**GRADE)
    assert rep["rc"] == 0 and _tree(two)["G/f0.txt"] == "F0" and not (two.root / "F").exists()
    _settled(two)


def test_empty_leftovers_do_not_block(two):
    """옛 G 에 desktop.ini 만 남았거나 빈 폴더만 남은 경우."""
    for d in ("F", "G"):
        (two.root / d / "desktop.ini").write_bytes(d.encode())
    _trash(two, two.ids["G"])
    _rename(two, two.ids["F"], "G")
    two.run(**HUMAN)
    two.run(**HUMAN)
    assert not (two.root / "F").exists() and _tree(two)["G/f0.txt"] == "F0"


@pytest.mark.parametrize("what", ["file", "swap", "merge", "folder"])
@pytest.mark.parametrize("at", [1, 2, 3])
def test_killed_right_after_the_disk_moved(two, monkeypatch, what, at):
    """디스크는 옮겼는데 기록하기 전에 죽은 경우 — '지웠다'도 '새 파일'도 아니다."""
    env = two
    a, b = env.ids["d0.txt"], env.ids["d1.txt"]
    if what == "file":
        _trash(env, b); _rename(env, a, "d1.txt")
    elif what == "swap":
        _rename(env, a, "tmp"); _rename(env, b, "d0.txt"); _rename(env, a, "d1.txt")
    else:
        if what == "merge":
            (env.root / "G" / "also.txt").write_bytes(b"NEW IN G")
            (env.root / "F" / "mine.txt").write_bytes(b"NEW IN F")
        _trash(env, env.ids["G"]); _rename(env, env.ids["F"], "G")
    alive = {n["id"] for n in env.drive.nodes.values()} - env.drive.trashed
    real, n = os.rename, {"i": 0}

    def stop(s, t):
        real(s, t)
        n["i"] += 1
        if n["i"] == at:
            raise KeyboardInterrupt

    monkeypatch.setattr(ex.os, "rename", stop)
    env.run(**HUMAN)
    monkeypatch.setattr(ex.os, "rename", real)
    for _ in range(4):
        env.run(**HUMAN)
    assert not alive & env.drive.trashed, "원격에서 살아 있던 것을 지웠다"
    if what == "merge":
        assert {"NEW IN F", "NEW IN G"} <= set(_tree(env).values())
    _settled(env)


def test_refusal_keeps_holding_and_the_edit_is_not_lost(env):  # noqa: F811
    """옛 a 를 비켜 두고 b 를 a 로 바꾼 뒤 옛 a 를 지웠다. '아니오'인 동안은 몇 번을 돌아도 그
    삭제를 잊지 않고, 그 사이 b 를 고친 것은 옮긴 뒤 올라간다(검토에서 재현 — 잊은 뒤로는
    개명도 수정도 영영 막혔다)."""
    a, b = env.ids["d0.txt"], env.ids["d1.txt"]
    _rename(env, a, "aside.txt"); _rename(env, b, "d0.txt"); env.drive.web_trash(a)
    for i in range(3):
        rep = env.run(max_auto_deletes=0)
        assert rep["deletes"]["deferred"] == 1 and env.undone() == [a]
        if i == 1:
            (env.root / "d1.txt").write_bytes(b"MY EDIT")
    for _ in range(2):
        env.run(**HUMAN)
    assert _remote(env)["d0.txt"] == "MY EDIT" and _trashed_here(env) == ["d0.txt"]
    _settled(env)


def test_waiting_conflict_is_not_downloaded_again_every_time(env, monkeypatch):  # noqa: F811
    """양쪽에 같은 크기의 다른 파일이 새로 생겼다. 보류하는 동안 매번 받아서 재지 않는다."""
    (env.root / "both.txt").write_bytes(b"HERE")
    env.drive._event(env.drive.put("both.txt", "root", b"WEB!"), "updated")
    asked = []
    real = env.drive.remote_md5
    monkeypatch.setattr(env.drive, "remote_md5", lambda *a, **k: asked.append(a) or real(*a, **k))
    for _ in range(4):
        assert env.run(**GRADE)["conflicts_deferred"] == 1
    assert len(asked) <= 1
    env.drive.nodes[env.left()[0][0]].update(content=b"NEW!", version=2)    # 판이 바뀌면 다시 본다
    env.run(**HUMAN)
    assert _tree(env)["both.txt"] == "NEW!" and "HERE" in _tree(env).values()


@pytest.mark.parametrize("retry", [False, True])
def test_folder_is_not_trashed_while_changes_are_cut_short(env, monkeypatch, retry):  # noqa: F811
    """변경이 너무 많아 다 읽지 못한 실행은, 그 폴더에 방금 무엇이 들어왔는지 모른다."""
    from dooray_sync.core.remote import RemoteCollector
    shutil.rmtree(env.root / "F")
    if retry:
        real = env.drive.move_to_trash

        def once(*a):
            monkeypatch.setattr(env.drive, "move_to_trash", real)
            raise ex.DoorayApiError("일시 오류", status=503)

        monkeypatch.setattr(env.drive, "move_to_trash", once)
        env.run(**HUMAN)
    monkeypatch.setitem(RemoteCollector.delta.__kwdefaults__, "max_items", 3)
    for i in range(3):
        env.drive._event(env.ids[f"d{i}.txt"], "updated")
    env.drive._event(env.drive.put("theirs.txt", env.ids["F"], b"NEVER SEEN"), "updated")
    rep = env.run(**HUMAN)
    assert rep["remote"]["truncated"] and env.ids["F"] not in env.drive.trashed
    env.run(**HUMAN)
    assert _tree(env)["F/theirs.txt"] == "NEVER SEEN" and "F/f0.txt" not in _tree(env)


def test_interrupted_delete_does_not_follow_the_path_to_another_folder(env):  # noqa: F811
    """F 의 원격 삭제가 끊긴 뒤 그 자리의 기록이 다른 폴더의 것이 됐다(다른 시작 폴더로 다시
    init). 경로만 보고 '지우다 멈췄다'고 표시하면 온 적 없는 폴더를 원격 휴지통에 보낸다."""
    from dooray_sync.core.journal import recover
    with Store(cfg.db_path("b")) as s:
        s.journal_begin("t", "REMOTE_TRASH", rel_path="F", file_id="다른-id", detail={"is_dir": True})
        recover(s, "d", env.root)
        assert s.get_by_path("d", "F").sync_status == "synced"
        assert not list(s.iter_incomplete())
        s.journal_begin("t", "REMOTE_TRASH", rel_path="F", file_id=env.ids["F"], detail={"is_dir": True})
        recover(s, "d", env.root)
        assert s.get_by_path("d", "F").sync_status == "pending_upload"
    env.run(**GRADE)                                    # 폴더가 양쪽에 있다 — 표시를 거둔다
    with Store(cfg.db_path("b")) as s:
        assert s.get_by_path("d", "F").sync_status == "synced"


def test_deleted_folder_recreated_on_the_web_does_not_wait_forever(env):  # noqa: F811
    """이 PC 에서 F 를 지웠는데 웹에서도 지우고 같은 이름의 빈 폴더를 새로 만들었다."""
    shutil.rmtree(env.root / "F")
    env.drive.web_trash(env.ids["F"])
    env.drive._event(env.drive.put("F", "root", type_="folder"), "updated")
    for _ in range(4):
        env.run(**HUMAN)
    assert (env.root / "F").is_dir() and env.left() == []
    assert env.run(**HUMAN)["outcome"] == "no_changes"


def test_folder_in_place_of_a_file_whose_delete_failed(env, monkeypatch):  # noqa: F811
    """파일의 원격 삭제가 한 번 실패한 사이, 그 이름이 폴더가 됐다 — '지운 폴더'가 아니다."""
    real = env.drive.move_to_trash

    def once(*a):
        monkeypatch.setattr(env.drive, "move_to_trash", real)
        raise ex.DoorayApiError("일시 오류", status=503)

    monkeypatch.setattr(env.drive, "move_to_trash", once)
    (env.root / "d0.txt").unlink()
    env.run(**HUMAN)
    env.drive.web_trash(env.ids["d0.txt"])
    f = env.drive.put("d0.txt", "root", type_="folder")
    env.drive._event(f, "updated")
    env.drive._event(env.drive.put("in.txt", f, b"IN"), "updated")
    for _ in range(3):
        env.run(**HUMAN)
    assert _tree(env)["d0.txt/in.txt"] == "IN"
    _settled(env)
    shutil.rmtree(env.root / "d0.txt")
    for _ in range(3):
        env.run(**HUMAN)
    assert f in env.drive.trashed and not (env.root / "d0.txt").exists()


@pytest.fixture()
def crowded(two):
    """F 를 G 로 바꿨는데 이 PC 의 G 에 새 원격 파일이 먼저 와 있어(합쳐야 한다) 이름이 겹친다."""
    env = two
    _trash(env, env.ids["G"])
    env.run(**HUMAN)                                # 옛 G 는 이 PC 에서도 치워졌다
    (env.root / "G").mkdir()
    (env.root / "G" / "f0.txt").write_bytes(b"MINE IN G")
    env.drive.nodes[env.ids["F"]]["name"] = "G"
    return env


@pytest.mark.parametrize("kind", ["gone", "gone-edited", "local-only", "moved-inside"])
@pytest.mark.parametrize("full", [False, True])
def test_colliding_item_in_the_folder_that_moves(crowded, kind, full):
    """겹치는 것이 **떠날 폴더 쪽**에 있으면, 그것을 먼저 치워야 폴더가 옮겨진다. 폴더 이동을
    기다리게 하면 서로 기다려 영영 풀리지 않았다(무작위 비교에서 재현)."""
    env = crowded
    f0 = env.ids["F/f0.txt"]
    if kind == "local-only":
        (env.root / "F" / "new.txt").write_bytes(b"MINE IN F")
        (env.root / "G" / "f0.txt").rename(env.root / "G" / "new.txt")
    elif kind == "moved-inside":
        _rename(env, f0, "f0-renamed.txt")
    else:
        if kind == "gone-edited":
            (env.root / "F" / "f0.txt").write_bytes(b"EDIT IN F")
        env.drive.web_trash(f0)
    env.drive._event(env.ids["F"], "updated")
    for i in range(4):
        env.run(**HUMAN, full=full and i == 0)
    values = list(_tree(env).values())
    assert not (env.root / "F").exists() and "MINE IN G" in values
    assert ("F0" in values) == (kind in ("local-only", "moved-inside"))
    if kind in ("gone-edited", "local-only"):
        assert ("EDIT IN F" if kind == "gone-edited" else "MINE IN F") in values
    _settled(env)


@pytest.mark.parametrize("full", [False, True])
def test_swapped_names_with_both_sides_edited(env, full):  # noqa: F811
    """a 와 b 의 이름이 맞바뀌었는데 a 는 양쪽에서 각각 고쳤다 — 무인은 그대로, 사람은 다 남긴다."""
    a, b = env.ids["d0.txt"], env.ids["d1.txt"]
    env.drive.nodes[a].update(content=b"WEB EDIT", version=2)
    _rename(env, a, "tmp"); _rename(env, b, "d0.txt"); _rename(env, a, "d1.txt")
    (env.root / "d0.txt").write_bytes(b"MY EDIT")
    env.run(**GRADE, full=full)
    assert _tree(env)["d0.txt"] == "MY EDIT" and _tree(env)["d1.txt"] == "D1"
    for i in range(3):
        env.run(**HUMAN, full=full and i == 0)
    t = _tree(env)
    assert (t["d0.txt"], t["d1.txt"]) == ("D1", "WEB EDIT") and "MY EDIT" in t.values()
    _settled(env)


@pytest.mark.parametrize("same_name", [False, True])
def test_deletion_inside_a_renamed_folder_is_not_forgotten(env, same_name):  # noqa: F811
    """F 를 G 로 바꾸고 그 안의 f0 을 지웠다(같은 이름으로 다시 올리기도 한다). F 자리에는 같은
    이름의 파일이 든 새 폴더가 왔다. '아니오'인 동안 그 삭제를 잊지 않는다 — 새 F 의 f0 이나
    G 의 새 f0 을 보고 '되살아났다'고 하지 않는다."""
    old, f0 = env.ids["F"], env.ids["F/f0.txt"]
    env.drive.web_trash(f0)
    _rename(env, old, "G")
    if same_name:
        env.drive._event(env.drive.put("f0.txt", old, b"AGAIN"), "updated")
    new = env.drive.put("F", "root", type_="folder")
    env.drive._event(new, "updated")
    env.drive._event(env.drive.put("f0.txt", new, b"OTHER"), "updated")
    (env.root / "G").mkdir()                            # 합쳐야 하고, f0 이 겹친다
    (env.root / "G" / "f0.txt").write_bytes(b"MINE")
    for _ in range(3):
        env.run(max_auto_deletes=0)
        assert env.undone() == [f0] and _tree(env)["F/f0.txt"] == "F0"
    for _ in range(4):
        env.run(**HUMAN)
    t = _tree(env)
    assert t["F/f0.txt"] == "OTHER" and t["G/f1.txt"] == "F1" and "MINE" in t.values()
    assert ("AGAIN" in t.values()) == same_name and "F0" not in t.values()
    _settled(env)


def test_record_without_an_id_does_not_break_the_run(env):  # noqa: F811
    """중단된 실행은 id 없는 기록을 남길 수 있다. 그 자리로 옮겨 오는 것이 있어도 멈추지 않는다."""
    from dooray_sync.store.db import FileRecord
    with Store(cfg.db_path("b")) as s:
        s.upsert_file(FileRecord(drive_id="d", rel_path="new.txt", sync_status="pending_download"))
        s.upsert_file(FileRecord(drive_id="d", rel_path="G", is_dir=True, sync_status="error"))
    _rename(env, env.ids["d0.txt"], "new.txt")
    _rename(env, env.ids["F"], "G")
    assert env.run(**GRADE)["rc"] == 0
    assert _tree(env)["new.txt"] == "D0" and _tree(env)["G/f0.txt"] == "F0"
    _settled(env)


@pytest.mark.parametrize("edited", [False, True])
@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("to", ["folder", "file"])
def test_the_name_changed_kind(env, to, full, edited):  # noqa: F811
    """파일을 지우고 같은 이름의 폴더를 만들었다(또는 그 반대). 삭제를 묻는 동안 잊지 않고,
    매번 실패로 끝나지도 않는다 — 치우고 나면 새것이 온다."""
    name = "d0.txt" if to == "folder" else "F"
    if edited:
        (env.root / ("d0.txt" if to == "folder" else "F/f0.txt")).write_bytes(b"MY EDIT")
    old = env.ids[name]
    env.drive.web_trash(old)
    new = env.drive.put(name, "root", b"NEW FILE", type_=to)
    env.drive._event(new, "updated")
    if to == "folder":
        env.drive._event(env.drive.put("in.txt", new, b"IN"), "updated")
    before = _tree(env)
    for i in range(3):
        rep = env.run(max_auto_deletes=0, full=full and i == 1)
        assert rep["rc"] == 0 and _tree(env) == before, (i, rep["plan"])
        if not edited:
            assert rep["deletes"]["deferred"] == (1 if to == "folder" else 8)
    for i in range(4):
        rep = env.run(**HUMAN, full=full and i == 0)
        assert rep["rc"] == 0
    t = _tree(env)
    if to == "folder":
        assert t["d0.txt/in.txt"] == "IN" and ("MY EDIT" in t.values()) == edited
        _settled(env)
    elif not edited:
        assert t["F"] == "NEW FILE"
        _settled(env)
    else:                       # 고친 파일이 든 폴더는 치우지 않는다 — 보존이 이긴다
        assert t["F/f0.txt"] == "MY EDIT" and env.drive.nodes[new].get("content") == b"NEW FILE"
        os.rename(env.root / "F", env.root / "F2")      # 사람이 옮기면 둘 다 제자리를 찾는다
        for _ in range(3):
            assert env.run(**HUMAN)["rc"] == 0
        assert _tree(env)["F"] == "NEW FILE" and _tree(env)["F2/f0.txt"] == "MY EDIT"
        _settled(env)


def test_a_new_remote_folder_where_this_pc_has_its_own_file(env):  # noqa: F811
    """이 PC 에만 있는 파일의 이름으로 원격에 폴더가 생겼다. 안의 것을 받으려다 매 실행이
    실패로 끝나지 않는다 — 그대로 두고 알리고, 사람이 비키면 받는다."""
    (env.root / "mine").write_bytes(b"MINE")
    new = env.drive.put("mine", "root", type_="folder")
    env.drive._event(new, "updated")
    env.drive._event(env.drive.put("in.txt", new, b"IN"), "updated")
    for i in range(4):
        rep = env.run(**(HUMAN if i % 2 else {}))
        assert rep["rc"] == 0 and rep["plan"]["protected"] == 1 and _tree(env)["mine"] == "MINE"
    os.rename(env.root / "mine", env.root / "mine2")
    for _ in range(3):
        env.run(**HUMAN)
    assert _tree(env)["mine/in.txt"] == "IN" and _tree(env)["mine2"] == "MINE"
    _settled(env)


@pytest.mark.parametrize("remote", ["still", "deleted", "same_kind"])
@pytest.mark.parametrize("to", ["file", "folder"])
def test_the_user_changed_the_kind(env, to, remote):  # noqa: F811
    """이 PC 에서 폴더를 지우고 같은 이름의 파일을 만들었다(또는 그 반대). 새것은 기록된 그
    항목이 아니다 — 원격에서 옛것이 지워졌다고 새것을 휴지통에 보내지 않고, 원격에 같은 종류의
    다른 것이 와 있으면 '변경 없음'으로 지나치지 않는다."""
    name = "F" if to == "file" else "d0.txt"
    path = env.root / name
    shutil.rmtree(path) if to == "file" else path.unlink()
    if to == "file":
        path.write_bytes(b"MINE")
    else:
        path.mkdir()
        (path / "in.txt").write_bytes(b"MINE")
    if remote != "still":
        env.drive.web_trash(env.ids[name])
    if remote == "same_kind":
        new = env.drive.put(name, "root", b"THEIRS", type_=to)
        env.drive._event(new, "updated")
        if to == "folder":
            env.drive._event(env.drive.put("in.txt", new, b"THEIRS"), "updated")
    for i in range(6):
        rep = env.run(**(HUMAN if i > 1 else GRADE), full=i == 4)
        assert rep["rc"] == 0, (i, rep["plan"])
        assert "MINE" in _tree(env).values(), f"{i}: 이 PC 에서 만든 것이 사라졌다"
        assert i < 2 or remote == "still" or rep["plan"]["protected"] == 0
    if remote == "still":       # 어느 쪽을 남길지 모른다 — 알리고 그대로 둔다
        assert rep["plan"]["protected"] >= 1
        return
    values = list(_tree(env).values())
    assert ("THEIRS" in values) == (remote == "same_kind")
    _settled(env)


# ---------------------------------------------------------------- 두 번째 검토에서 나온 것
def _hands_off(env) -> None:
    """이 뒤로 이 PC 가 원격을 바꾸면 실패한다."""
    for name in ("upload_version", "upload_new", "create_folder_ex", "move_to_trash",
                 "rename", "move"):
        def no(*a, _n=name, **k):
            raise AssertionError(f"사람이 아무것도 안 했는데 원격을 건드렸다: {_n} {a[1:3]}")
        setattr(env.drive, name, no)


@pytest.mark.parametrize("kw", [HUMAN, GRADE])
def test_both_pcs_renamed_the_same_way(env, kw):  # noqa: F811
    """웹에서도, 이 PC 에서도 사람이 똑같이 바꿔 두었다. 같은 내용의 충돌 사본을 만들지 않는다."""
    _rename(env, env.ids["d0.txt"], "report.txt")
    _rename(env, env.ids["F"], "G")
    os.rename(env.root / "d0.txt", env.root / "report.txt")
    os.rename(env.root / "F", env.root / "G")
    before = _tree(env)
    _hands_off(env)
    assert env.run(**kw)["rc"] == 0
    assert _tree(env) == before
    _settled(env)


@pytest.mark.parametrize("stop", ["fail", "close"])
def test_failed_download_after_a_merge_is_not_a_deletion(two, stop):
    """폴더를 합치는데 그중 하나는 이 PC 에 없다(다른 내용의 내 파일이 그 이름을 쓴다). 받기가
    한 번 실패하면, 다음 실행이 '사람이 지웠다'고 읽어 원격을 휴지통에 보냈다."""
    two.drive.web_trash(two.ids["G"])
    _rename(two, two.ids["F"], "G")
    (two.root / "F" / "f1.txt").unlink()
    (two.root / "G" / "f1.txt").write_bytes(b"MY OWN")
    real = two.drive.download
    if stop == "fail":
        two.drive.fail_download_once = True
        two.run(**HUMAN)
    else:
        def cut(*a, **k):
            raise KeyboardInterrupt
        two.drive.download = cut
        two.run(**HUMAN)
        two.drive.download = real
    two.drive.fail_download_once = False
    two.drive.move_to_trash = lambda *a: pytest.fail("지운 적 없는 원격 파일을 휴지통에 보냈다")
    for kw in (GRADE, HUMAN, HUMAN):
        two.run(**kw)
    t = _tree(two)
    assert t["G/f1.txt"] == "F1" and "MY OWN" in t.values()
    _settled(two)


def test_stale_record_does_not_trash_the_renamed_folder(env):  # noqa: F811
    """F→G 를 받다가 끊겨 같은 id 의 기록이 두 자리에 남았고, 원격에는 새 F 가 있다. 이 PC 에 F 가
    없다고 그 기록의 id 를 지우면 이름이 바뀐 폴더가 통째로 휴지통에 간다."""
    _rename(env, env.ids["F"], "G")
    new = env.drive.put("F", "root", type_="folder")
    env.drive._event(new, "updated")
    shutil.rmtree(env.root / "F")
    real = env.drive.download

    def cut(*a, **k):
        raise KeyboardInterrupt
    env.drive.download = cut
    env.run(**HUMAN)
    env.drive.download = real
    _hands_off(env)
    for kw in (HUMAN, GRADE, HUMAN):
        env.run(**kw)
    assert _tree(env)["G/f0.txt"] == "F0" and (env.root / "F").is_dir()
    _settled(env)


def test_item_leaving_a_parked_folder(env):  # noqa: F811
    """X 를 지우고 F→X, H→F, 새 H 를 만들어 옛 F 의 a 를 거기로. F 를 비켜 둔 뒤 그 안의 a 를 옛
    경로로 옮기면, 그 자리에 새로 온 **다른** a 를 옮기고 원격을 그 내용으로 덮었다."""
    ids = {}
    for d in ("X", "H", "B"):
        ids[d] = env.drive.put(d, "root", type_="folder")
        env.drive._event(ids[d], "updated")
        for n in ("a.txt", f"{d}.txt"):
            ids[f"{d}/{n}"] = env.drive.put(n, ids[d], f"{d}-{n}".encode())
            env.drive._event(ids[f"{d}/{n}"], "updated")
    env.run(**HUMAN)
    env.drive.web_trash(ids["X"])
    _rename(env, ids["B"], "X")
    _rename(env, ids["H"], "B")
    new = env.drive.put("H", "root", type_="folder")
    env.drive._event(new, "updated")
    _rename(env, ids["B/a.txt"], "a.txt", new)
    want = _remote(env)
    assert want["H/a.txt"] == "B-a.txt" and want["B/a.txt"] == "H-a.txt"
    _hands_off(env)
    for _ in range(3):
        env.run(**HUMAN)
    assert _tree(env) == want == _remote(env)
    _settled(env)


def test_moved_out_of_a_renamed_folder_and_edited(env):  # noqa: F811
    """폴더 이름을 바꾸고, 안의 f0 을 밖으로 옮기고 고쳤다. 새 자리에 새 내용만 받고 옛 자리의
    파일을 남겨 두지 않는다."""
    _rename(env, env.ids["F"], "G")
    n = env.drive.nodes[env.ids["F/f0.txt"]]
    n["content"], n["version"] = b"NEWER", n["version"] + 1
    _rename(env, env.ids["F/f0.txt"], "f0.txt", "root")
    _hands_off(env)
    for _ in range(3):
        env.run(**GRADE)
    t = _tree(env)
    assert t["f0.txt"] == "NEWER" and "G/f0.txt" not in t
    _settled(env)


@pytest.mark.parametrize("what", ["F", "d0.txt"])
def test_cut_after_the_rename_and_renamed_again(env, monkeypatch, what):  # noqa: F811
    """디스크에서는 옮겼는데 기록 전에 끊겼고, 그 사이 웹에서 또 바꿨다. 옮겨 둔 것을 '새로
    만든 것'으로 올려 둘이 되지 않는다."""
    _rename(env, env.ids[what], "G")
    real = os.rename

    def cut(a, b, **k):
        real(a, b, **k)
        monkeypatch.setattr(os, "rename", real)
        raise KeyboardInterrupt
    monkeypatch.setattr(os, "rename", cut)
    env.run(**HUMAN)
    assert (env.root / "G").exists()
    _rename(env, env.ids[what], "H")
    _hands_off(env)
    env.run(**HUMAN)
    assert (env.root / "H").exists() and not (env.root / "G").exists()
    _settled(env)


# ------------------------------------------------ 맥에서 온 이름 — 디스크에는 자모가 풀려(NFD) 있다
def _nfd(s: str) -> str:
    return unicodedata.normalize("NFD", s)


def _nfc_tree(env) -> dict[str, str]:
    """디스크의 내용을 NFC 이름으로. 표기만 다른 같은 이름이 둘 있으면 실패한다."""
    raw = _tree(env)
    out = {unicodedata.normalize("NFC", k): v for k, v in raw.items()}
    assert len(out) == len(raw), f"같은 이름이 둘이다: {sorted(raw)}"
    return out


@pytest.fixture()
def mac(env):  # noqa: F811
    """보고서.txt 와 자료/{표.txt,x.txt} 가 이 PC 에 NFD 로 있고, 양쪽이 같다."""
    (env.root / _nfd("보고서.txt")).write_bytes(b"OLD REPORT")
    (env.root / _nfd("자료")).mkdir()
    for n in ("표.txt", "x.txt"):
        (env.root / _nfd("자료") / _nfd(n)).write_bytes(f"OLD {n}".encode())
    env.run(**HUMAN)
    assert _nfc_tree(env) == _remote(env)
    env.of = {n["name"]: i for i, n in env.drive.nodes.items()}
    _hands_off(env)
    return env


@pytest.mark.parametrize("kw", [GRADE, HUMAN])
@pytest.mark.parametrize("what", ["file", "folder"])
def test_renamed_onto_a_deleted_mac_name(mac, what, kw):
    """지웠다고 적고 실제로는 남아, 다음 실행이 옛것을 '고친 것'으로 읽어 팀의 최신본을 덮었다."""
    if what == "file":
        mac.drive.web_trash(mac.of["보고서.txt"])
        _rename(mac, mac.ids["d0.txt"], "보고서.txt")
    else:
        mac.drive.web_trash(mac.of["자료"])
        _rename(mac, mac.ids["F"], "자료")
        _rename(mac, mac.ids["F/f0.txt"], "표.txt")
    for _ in range(3):
        mac.run(**(kw if what == "file" else HUMAN))
    assert _nfc_tree(mac) == _remote(mac)


def test_plain_changes_to_mac_names(mac):
    """이름이 바뀌지 않아도 같다 — 웹에서 고친 것은 그 파일에, 새것은 그 폴더에, 지운 것은 지운다."""
    n = mac.drive.nodes[mac.of["보고서.txt"]]
    n["content"], n["version"] = b"TEAM EDIT", n["version"] + 1
    mac.drive._event(mac.of["보고서.txt"], "updated")
    mac.drive.web_trash(mac.of["표.txt"])
    mac.drive._event(mac.drive.put("새.txt", mac.of["자료"], b"NEW"), "updated")
    mac.drive._event(mac.drive.put("하위", mac.of["자료"], type_="folder"), "updated")
    for _ in range(3):
        assert mac.run(**GRADE)["rc"] == 0
    t = _nfc_tree(mac)
    assert t == _remote(mac) and t["보고서.txt"] == "TEAM EDIT" and t["자료/새.txt"] == "NEW"
    assert [p.name for p in mac.root.iterdir() if p.is_dir() and p.name[0] not in "F."] == [_nfd("자료")]


def test_my_mac_file_in_the_folder_being_merged(two):
    """합칠 폴더에 이 PC 에만 있는 같은 이름(NFD)이 있다 — 겹치는 것이다. 덮지도 올리지도 않는다."""
    _rename(two, two.ids["F/f1.txt"], "표.txt")
    two.run(**HUMAN)
    (two.root / "G" / _nfd("표.txt")).write_bytes(b"MY OWN")
    two.drive.upload_version = lambda *a: pytest.fail(f"팀의 파일을 덮었다: {a[2]}")
    two.drive.web_trash(two.ids["G"])
    _rename(two, two.ids["F"], "G")
    for _ in range(3):
        two.run(**{**HUMAN, "unattended": True})
        assert "MY OWN" in _tree(two).values() and _remote(two)["G/표.txt"] == "F1"


def test_conflict_copy_in_a_mac_folder(mac):
    """비켜 둔 사본이 새로 만든 '자료' 가 아니라 원래 그 폴더에 있다."""
    (mac.root / _nfd("자료") / "x.txt").write_bytes(b"MY EDIT")
    n = mac.drive.nodes[mac.of["x.txt"]]
    n["content"], n["version"] = b"TEAM EDIT!", n["version"] + 1
    mac.drive._event(mac.of["x.txt"], "updated")
    del mac.drive.upload_new                             # 사본은 올린다
    for _ in range(2):
        mac.run(**HUMAN)
    t = _nfc_tree(mac)
    assert t == _remote(mac) and t["자료/x.txt"] == "TEAM EDIT!" and "MY EDIT" in t.values()
    assert sum(p.is_dir() for p in mac.root.iterdir() if p.name[0] not in "F.") == 1


# ------------------------------------------------ 동기화 범위 밖으로 옮긴 것은 지운 것이 아니다
@pytest.fixture()
def scoped(env):  # noqa: F811
    """드라이브의 WORK 폴더만 동기화한다. 밖에 '보관' 이 있다."""
    work = env.drive.put("WORK", "root", type_="folder")
    env.out = env.drive.put("보관", "root", type_="folder")
    for fid, n in env.drive.nodes.items():
        if n["parent"] == "root" and fid not in (work, env.out, "root"):
            n["parent"] = work
    g = env.ids["G"] = env.drive.put("G", work, type_="folder")
    env.ids["G/g1.txt"] = env.drive.put("g1.txt", g, b"G1")
    p = cfg.load_config("b")
    p.remote_path = "WORK"
    cfg.save_config(p)
    for x in cfg.db_path("b").parent.glob(cfg.db_path("b").name + "*"):
        x.unlink()
    env.run(**HUMAN)
    assert _tree(env)["G/g1.txt"] == "G1"
    _hands_off(env)
    return env


def test_edited_file_moved_out_does_not_go_with_its_folder(scoped):
    """화면에는 '그대로 둡니다' 라고 적고 폴더와 함께 휴지통에 보냈다."""
    (scoped.root / "F" / "f0.txt").write_bytes(b"MY EDIT")
    _rename(scoped, scoped.ids["F/f0.txt"], "f0.txt", scoped.out)
    scoped.drive.web_trash(scoped.ids["F"])
    del scoped.drive.upload_version             # 범위 밖이어도 고친 것은 올린다(전과 같다)
    for kw in (HUMAN, GRADE, {**HUMAN, "full": True}, HUMAN):
        scoped.run(**kw)
        assert "F/f0.txt" in _tree(scoped) and "F/f1.txt" not in _tree(scoped)


@pytest.mark.parametrize("what", ["folder", "file"])
def test_full_pass_leaves_what_was_moved_out(scoped, what):
    """옛 G 는 밖으로 옮겨졌고 F 가 그 이름을 쓴다. 전체 순회가 G 를 '목록에 없으니 지워졌다'로
    읽어 휴지통에 보냈다. 막힌 채로 알리고 둔다 — 이 PC 의 G 를 비키면 그때 옮긴다."""
    old, new = ("G", "F") if what == "folder" else ("d1.txt", "d0.txt")
    _rename(scoped, scoped.ids[old], "옛것", scoped.out)
    _rename(scoped, scoped.ids[new], old)
    before = _tree(scoped)
    _last_full_was_long_ago()
    for kw in (GRADE, GRADE, {**HUMAN, "full": True}, HUMAN):
        scoped.run(**kw)
        assert _tree(scoped) == before and not _trashed_here(scoped)
        with Store(cfg.db_path("b")) as s:
            assert s.get_meta(META_RECHECK_FULL) != "1"     # 어떻게 됐는지 안다
    if what == "folder":
        shutil.move(str(scoped.root / "G"), str(scoped.tmp / "aside"))
    else:
        (scoped.root / "d1.txt").unlink()
    scoped.run(**HUMAN)
    assert _tree(scoped)["G/f0.txt" if what == "folder" else "d1.txt"] in ("F0", "D0")
    assert not (scoped.root / new).exists()


# ------------------------------------------------ 전체 순회를 스스로 하는 것은 한 번뿐이다
def _last_full_was_long_ago() -> None:
    with Store(cfg.db_path("b")) as s:
        s.set_meta(META_LAST_FULL_SCAN, "2020-01-01T00:00:00")


def _forget_old_g(two) -> None:
    """0.3.7 처럼 — 옛 G 가 지워진 것을 잊은 채 F→G 가 막혀 있다."""
    two.drive.web_trash(two.ids["G"])
    two.drive.events = [e for e in two.drive.events if e.change_type != "deleted"]
    _rename(two, two.ids["F"], "G")
    _last_full_was_long_ago()


def test_full_pass_that_fails_is_not_repeated(two):
    """목록을 못 읽는 폴더가 하나 있으면 전체 순회는 실패한다. 표시가 남아 실행마다 그러면 그
    폴더의 동기화가 통째로 멈춘다."""
    bad = two.drive.put("X", "root", type_="folder")
    two.drive._event(bad, "updated")
    two.drive._event(two.drive.put("x.txt", bad, b"X"), "updated")
    _forget_old_g(two)
    two.run(**GRADE)
    two.drive.fail_list.add(bad)
    assert two.run(**GRADE)["rc"] == 1
    two.drive._event(two.drive.put("새것.txt", "root", b"NEW"), "updated")
    (two.root / "내것.txt").write_bytes(b"MINE")
    for _ in range(3):
        rep = two.run(**GRADE)
        assert rep["rc"] == 0 and rep["mode"] == "delta"
    assert _tree(two)["새것.txt"] == "NEW" and _remote(two)["내것.txt"] == "MINE"


def test_full_pass_held_by_the_bulk_gate_is_not_repeated(two):
    """전체 순회가 잊었던 삭제를 많이 찾아 멈췄다. 답할 때까지 실행마다 전체를 다시 훑지 않고,
    찾은 것은 기억한다."""
    extra = [two.drive.put(f"x{i}.txt", two.ids["G"], b"x%d" % i) for i in range(45)]
    for fid in extra:
        two.drive._event(fid, "updated")
    two.run(**HUMAN)
    _forget_old_g(two)
    assert two.run(**GRADE)["rc"] == 0
    whole, real = [], two.drive.walk
    two.drive.walk = lambda d, r, *a, **k: whole.append(r) or real(d, r, *a, **k)
    for _ in range(3):
        assert two.run(**GRADE)["held_reason"] == "bulk_delete"
    assert whole.count("root") == 1
    two.run(**HUMAN)
    assert _tree(two)["G/f0.txt"] == "F0"
    _settled(two)


# ------------------------------------------------ 0.3.7 이 남긴 기록
@pytest.mark.parametrize("tidied", [None, "F", "G"])
def test_two_records_with_the_renamed_folder_id(two, tidied):
    """0.3.7 은 막힌 새 자리에 파일을 저장하면 G 의 기록에 F 의 id 를 적었다. 그 뒤로 '변경 없음'
    이라 하며 영영 어긋나 있었고, 사람이 옛 G 를 지워 정리하면 원격의 G 가 휴지통에 갔다."""
    _forget_old_g(two)
    two.run(**GRADE)
    with Store(cfg.db_path("b")) as s:
        rec = s.get_by_path("d", "G")
        rec.file_id = two.ids["F"]
        s.upsert_file(rec)
        rec = s.get_by_path("d", "F")
        rec.sync_status = "pending_download"
        s.upsert_file(rec)
        s.set_meta(META_LEFT_BEHIND, "")
        s.set_meta(META_RECHECK_FULL, "")
    _last_full_was_long_ago()
    if tidied:
        shutil.rmtree(two.root / tidied)
    _hands_off(two)
    two.drive.move_to_trash = lambda d, fid: None if fid in two.drive.trashed else pytest.fail(
        f"살아 있는 것을 휴지통에 보냈다: {two.drive.nodes[fid]['name']}")
    for _ in range(3):
        two.run(**HUMAN)
    assert _tree(two)["G/f0.txt"] == "F0" and not (two.root / "F").exists()
    _settled(two)


@pytest.mark.parametrize("fid, edited", [("", False), ("", True), ("휴지통에 든 것", True)])
def test_record_without_a_valid_id_is_compared_again(env, fid, edited):  # noqa: F811
    """0.3.7 에서 두 PC 가 같은 이름으로 바꾸면 기록에 맞는 id 가 없었다. 올리려다 '이미 있습니다'
    만 반복하고, 뒤에 고친 것도 영영 올라가지 않았다."""
    if fid:
        fid = env.drive.put("d0.txt", "root", b"D0")
        env.drive.trashed.add(fid)
    with Store(cfg.db_path("b")) as s:
        rec = s.get_by_path("d", "d0.txt")
        rec.file_id, rec.sync_status = fid or None, "pending_upload"
        if not fid:
            rec.local_md5 = rec.remote_md5 = rec.remote_version = None
        s.upsert_file(rec)
    if edited:
        (env.root / "d0.txt").write_bytes(b"MY EDIT")
    for _ in range(3):
        env.run(**GRADE)
    env.run(**HUMAN)
    env.run(**HUMAN)
    t = _tree(env)
    assert "D0" in t.values() and ("MY EDIT" in t.values()) == edited
    _settled(env)


# ------------------------------------------------ 이름만 같은 다른 폴더, 옮기는 순서
def test_folder_moved_into_a_folder_deleted_here(two):
    """이 PC 에서 G 를 지웠는데, 웹에서는 F 를 그 안으로 옮겼다. F 는 아무도 지우지 않았다."""
    shutil.rmtree(two.root / "G")
    _rename(two, two.ids["F"], "F", two.ids["G"])
    for _ in range(3):
        two.run(**HUMAN)
    assert not {two.ids["F"], two.ids["F/f0.txt"]} & two.drive.trashed
    assert _tree(two)["G/F/f0.txt"] == "F0" and "G/g1.txt" not in _tree(two)
    _settled(two)


@pytest.mark.parametrize("stuck", [False, True])
def test_same_named_subfolder_that_went_elsewhere(two, monkeypatch, stuck):
    """G/img 를 '보관' 으로 빼고 G 를 지우고 F 를 G 로. F/img 는 이름만 같은 다른 폴더다 — 섞으면
    아직 안 올린 이 PC 의 파일이 '보관' 에 올라간다."""
    ids = {}
    for d in ("F", "G"):
        ids[d] = two.drive.put("img", two.ids[d], type_="folder")
        two.drive._event(ids[d], "updated")
        two.drive._event(two.drive.put(f"{d}.jpg", ids[d], d.encode()), "updated")
    two.run(**HUMAN)
    (two.root / "F" / "img" / "mine.txt").write_bytes(b"MINE")
    _rename(two, ids["G"], "보관", "root")
    two.drive.web_trash(two.ids["G"])
    _rename(two, two.ids["F"], "G")
    if stuck:                               # 빼낼 폴더의 파일이 열려 있어 이번에는 못 옮긴다
        real = os.rename

        def locked(a, b, **k):
            if str(a).endswith("G\\img"):
                raise PermissionError(5, "열려 있음")
            return real(a, b, **k)
        monkeypatch.setattr(os, "rename", locked)
        two.run(**HUMAN)
        assert _tree(two)["F/img/mine.txt"] == "MINE"
        monkeypatch.setattr(os, "rename", real)
    for _ in range(3):
        two.run(**HUMAN)
    assert _remote(two)["G/img/mine.txt"] == "MINE" and _remote(two)["보관/G.jpg"] == "G"
    _settled(two)


def test_folder_arrives_before_what_goes_inside(env):  # noqa: F811
    """A→B, Z→A, Z/sub→A/old, E→A/sub. E 를 먼저 옮기면 아직 없는 A 를 만들어 Z 가 막히고, 하위
    폴더의 기록이 뒤바뀌어 그 안에서 고친 것이 올라가지 않았다."""
    ids = {}
    for path in ("A", "Z", "Z/sub", "E"):
        head, _, name = path.rpartition("/")
        ids[path] = env.drive.put(name, ids.get(head, "root"), type_="folder")
        env.drive._event(ids[path], "updated")
        env.drive._event(env.drive.put("s.txt", ids[path], f"S-{path}".encode()), "updated")
    env.run(**HUMAN)
    _rename(env, ids["A"], "B")
    _rename(env, ids["Z"], "A")
    _rename(env, ids["Z/sub"], "old")
    _rename(env, ids["E"], "sub", ids["Z"])
    for _ in range(3):
        env.run(**HUMAN)
    with Store(cfg.db_path("b")) as s:
        assert s.get_by_path("d", "A/sub").file_id == ids["E"]
    (env.root / "A" / "sub" / "s.txt").write_bytes(b"MY EDIT")
    env.run(**HUMAN)
    assert _remote(env)["A/sub/s.txt"] == "MY EDIT" and _remote(env)["A/old/s.txt"] == "S-Z/sub"
    _settled(env)


@pytest.mark.parametrize("merge", [False, True])
def test_conflict_record_follows_the_folder(two, merge):
    """충돌 사본이 폴더와 함께 옮겨 가면 기록도 따라간다 — 아니면 resolve 가 사본을 찾지 못해
    무엇을 골라도 '둘 다 유지'로 끝난다."""
    (two.root / "F" / "f1.txt").write_bytes(b"MY EDIT")
    n = two.drive.nodes[two.ids["F/f1.txt"]]
    n["content"], n["version"] = b"TEAM EDIT", n["version"] + 1
    two.drive._event(two.ids["F/f1.txt"], "updated")
    two.run(**HUMAN)
    if merge:
        two.drive.web_trash(two.ids["G"])
        (two.root / "G" / "mine.txt").write_bytes(b"MINE")
    _rename(two, two.ids["F"], "G" if merge else "H")
    for _ in range(2):
        two.run(**HUMAN)
    to = "G" if merge else "H"
    with Store(cfg.db_path("b")) as s:
        row, = s.iter_unresolved()
    assert row["rel_path"] == f"{to}/f1.txt"
    assert os.path.dirname(row["local_copy_path"]).endswith(to)
    with open(row["local_copy_path"], "rb") as f:
        assert f.read() == b"MY EDIT"


@pytest.mark.parametrize("was", ["folder", "file"])
def test_kind_changed_while_running(env, was):  # noqa: F811
    """지울 차례를 기다리는 동안 사람이 폴더를 지우고 같은 이름의 파일을 만들었다(또는 반대)."""
    name = "F" if was == "folder" else "d1.txt"
    env.drive.web_trash(env.ids[name])
    env.drive._event(env.drive.put("먼저.txt", "root", b"1"), "updated")
    real = env.drive.download

    def swap(*a, **k):
        if was == "folder":
            shutil.rmtree(env.root / "F")
            (env.root / "F").write_bytes(b"MINE")
        else:
            (env.root / "d1.txt").unlink()
            (env.root / "d1.txt").mkdir()
            (env.root / "d1.txt" / "in.txt").write_bytes(b"MINE")
        return real(*a, **k)
    env.drive.download = swap
    env.run(**HUMAN)
    env.drive.download = real
    assert "MINE" in _tree(env).values()
    env.run(**HUMAN)
    env.run(**HUMAN)
    assert "MINE" in _remote(env).values()
    _settled(env)


# ------------------------------------------------ 무작위 검사가 찾은 것 (맥 이름·범위 밖을 섞어서)
def test_nothing_lands_where_the_folder_could_not_go(env, monkeypatch):  # noqa: F811
    """파일이 열려 있어 F→H 를 못 했는데 H 의 새 파일은 받았다. 다음 실행이 그 H 를 '이 PC 에서
    만든 폴더'로 읽어, 그 사이 웹에서 지운 폴더를 원격에 되살렸다."""
    env.drive._event(env.drive.put("새것.txt", env.ids["F"], b"NEW"), "updated")
    sub = env.drive.put("하위", env.ids["F"], type_="folder")
    env.drive._event(sub, "updated")
    _rename(env, env.ids["d0.txt"], "in.txt", sub)
    _rename(env, env.ids["F"], "H")
    _hands_off(env)
    real = os.rename

    def busy(a, b, **k):
        if str(a).endswith("\\F"):
            raise PermissionError(5, "열려 있음")
        return real(a, b, **k)
    monkeypatch.setattr(os, "rename", busy)
    assert env.run(**HUMAN)["rc"] == 1
    assert not (env.root / "H").exists() and _tree(env)["d0.txt"] == "D0"
    monkeypatch.setattr(os, "rename", real)
    for _ in range(2):
        env.run(**HUMAN)
    assert _tree(env)["H/새것.txt"] == "NEW" and _tree(env)["H/하위/in.txt"] == "D0"
    _settled(env)


def test_reuploaded_after_deleted_here_comes_back(env):  # noqa: F811
    """이 PC 에서 지운 사이 웹에서도 지우고 같은 내용으로 다시 올렸다. 지운 그 파일이 아니다 —
    '원격을 휴지통으로'를 매 실행 계획하고 매번 막혔다."""
    (env.root / "d0.txt").unlink()
    env.drive.web_trash(env.ids["d0.txt"])
    env.drive._event(env.drive.put("d0.txt", "root", b"D0"), "updated")
    _hands_off(env)
    for _ in range(2):
        env.run(**GRADE)
    assert _tree(env)["d0.txt"] == "D0"
    _settled(env)


def test_folder_that_went_out_and_came_back(scoped):
    """밖에 있는 동안 그 안의 f0 을 지우고 f1 을 그 이름으로 바꿨다. 돌아온 뒤에도 옛 f0 을
    '밖에 있다'로 기억해, 전체 순회로도 이름이 풀리지 않았다."""
    _rename(scoped, scoped.ids["F"], "F", scoped.out)
    scoped.run(**HUMAN)
    scoped.drive.web_trash(scoped.ids["F/f0.txt"])
    _rename(scoped, scoped.ids["F/f1.txt"], "f0.txt")
    scoped.run(**HUMAN, full=True)
    assert _trashed_here(scoped) == ["f0.txt"] and _tree(scoped)["F/f1.txt"] == "F1"
    _rename(scoped, scoped.ids["F"], "F", scoped.ids["G"])
    for full in (False, True, False, False):
        scoped.run(**HUMAN, full=full)
    assert _tree(scoped)["G/F/f0.txt"] == "F1" and "G/F/f1.txt" not in _tree(scoped)
    assert scoped.run(**HUMAN)["plan"]["actions"] == 0
    assert _tree(scoped) == {k[5:]: v for k, v in _remote(scoped).items() if k.startswith("WORK/")}


@pytest.mark.parametrize("known", [True, False])
def test_edit_after_an_interrupted_move_goes_to_its_own_folder(two, monkeypatch, known):
    """F→H 를 옮긴 직후 꺼졌고, 웹에서는 G 가 F 라는 이름을 물려받았다. 기록에 남은 옛 서버
    이름으로 찾아, H 에서 고친 파일을 그 F 에 올렸다."""
    _rename(two, two.ids["F"], "H")
    _rename(two, two.ids["G"], "F")
    real = os.rename

    def cut(a, b, **k):
        real(a, b, **k)
        raise KeyboardInterrupt
    monkeypatch.setattr(os, "rename", cut)
    with contextlib.suppress(KeyboardInterrupt):
        two.run(**HUMAN)
    monkeypatch.setattr(os, "rename", real)
    assert (two.root / "H").is_dir() and not (two.root / "F").exists()
    if not known:                           # 서버 이름을 적지 않은 판이 남긴 저널
        with sqlite3.connect(cfg.db_path("b")) as con:
            con.execute("UPDATE journal SET detail = json_remove(detail, '$.server_name') "
                        "WHERE detail LIKE '%server_name%'")
        con.close()
    (two.root / "H" / "f2.txt").write_bytes(b"MY EDIT")
    for _ in range(3):
        two.run(**HUMAN)
    n = two.drive.nodes[two.ids["F/f2.txt"]]
    assert n["content"] == b"MY EDIT" and n["parent"] == two.ids["F"]
    _settled(two)


@pytest.mark.parametrize("one_event", [False, True])
@pytest.mark.parametrize("trash", [False, True])
def test_records_of_the_old_folder_do_not_stay_under_the_new_one(two, trash, one_event):
    """이 PC 에서 G 를 지운 뒤 웹에서 G 를 H 로 바꾸고(지우기도 하고) F 를 G 로 바꿨다. 옛 G 의
    기록(파일은 없다)이 새 G 아래에 남으면, 아직 안 올린 새 파일 g1.txt 가 그 기록의 것으로 읽혀
    H 에 있는 남의 g1.txt 를 덮는다."""
    shutil.rmtree(two.root / "G")
    (two.root / "F" / "g1.txt").write_bytes(b"MY NEW")
    _rename(two, two.ids["G"], "H")
    if trash:
        _trash(two, two.ids["G"], one_event=one_event)
    _rename(two, two.ids["F"], "G")
    two.run(unattended=True, max_auto_deletes=0)
    assert _tree(two)["G/f0.txt"] == "F0" and not (two.root / "F").exists()
    with Store(cfg.db_path("b")) as st:
        for r in st.iter_files("d"):
            if r.rel_path.startswith("G/"):
                assert two.drive.nodes[r.file_id]["parent"] == two.ids["F"], r.rel_path
    for _ in range(3):
        two.run(**HUMAN)
    assert _tree(two)["G/g1.txt"] == "MY NEW" == _remote(two)["G/g1.txt"]
    assert two.drive.nodes[two.ids["G/g1.txt"]]["content"] == b"old g1.txt"
    _settled(two)


def test_replacing_a_place_clears_everything_recorded_under_it(tmp_path):
    from dooray_sync.store.db import FileRecord
    with Store(tmp_path / "s.db") as st:
        for i, (rel, is_dir) in enumerate([("F", True), ("F/a.txt", False), ("G", True),
                                           ("G/a.txt", False), ("G/sub", True), ("G/sub/x.txt", False),
                                           ("Gx/a.txt", False)]):
            st.upsert_file(FileRecord(drive_id="d", rel_path=rel, file_id=f"N{i}", is_dir=is_dir))
        assert st.move_subtree("d", "F", "G", replace=True) == 2
        assert {r.rel_path: r.file_id for r in st.iter_files("d")} == {
            "G": "N0", "G/a.txt": "N1", "Gx/a.txt": "N6"}
        with pytest.raises(ValueError):
            st.move_subtree("d", "G", "Gx")                 # replace 가 아니면 멈춘다


# ------------------------------------------------ 2026-12-30 마지막 검토에서 재현된 것
def _edit(env, fid: str, content: bytes) -> None:
    n = env.drive.nodes[fid]
    n["content"], n["version"] = content, n["version"] + 1
    env.drive._event(fid, "updated")


@contextlib.contextmanager
def _busy(monkeypatch, *names):
    """그 이름의 것은 열려 있어 옮길 수 없다."""
    real = os.rename

    def rename(a, b, **k):
        if str(a).rpartition("\\")[2] in names:
            raise PermissionError(5, "열려 있음")
        return real(a, b, **k)
    monkeypatch.setattr(os, "rename", rename)
    yield
    monkeypatch.setattr(os, "rename", real)


@pytest.mark.parametrize("deleted", [False, True])
def test_an_update_waits_for_its_folder(env, monkeypatch, deleted):  # noqa: F811
    """F→H 를 못 했는데, H 안으로 옮기고 고친 파일은 받아 H 가 생겼다. 그 사이 웹에서 H 를
    지우면 이 PC 가 그 폴더를 되살렸고, 안 지우면 옛 파일이 옛 이름으로 남았다."""
    _rename(env, env.ids["F"], "H")
    _rename(env, env.ids["d0.txt"], "in.txt", env.ids["F"])
    _edit(env, env.ids["d0.txt"], b"TEAM EDIT")
    _hands_off(env)
    with _busy(monkeypatch, "F"):
        assert env.run(**HUMAN)["rc"] == 1
    assert not (env.root / "H").exists() and _tree(env)["d0.txt"] == "D0"
    if deleted:
        env.drive.web_trash(env.ids["F"])
    for _ in range(2):
        env.run(**HUMAN)
    assert "d0.txt" not in _tree(env) and (env.root / "H").exists() is not deleted
    _settled(env)


def test_open_file_renamed_and_edited(env, monkeypatch):  # noqa: F811
    """열려 있어 이름을 못 바꾼 파일의 새 내용만 새 이름으로 받아, 옛 이름의 것이 낡은 채 남았다."""
    _rename(env, env.ids["d0.txt"], "새이름.txt")
    _edit(env, env.ids["d0.txt"], b"TEAM EDIT")
    _hands_off(env)
    with _busy(monkeypatch, "d0.txt"):
        env.run(**HUMAN)
    assert "새이름.txt" not in _tree(env)
    env.run(**HUMAN)
    assert "d0.txt" not in _tree(env) and _tree(env)["새이름.txt"] == "TEAM EDIT"
    _settled(env)


def test_nothing_lands_inside_a_folder_whose_move_was_postponed(env):  # noqa: F811
    """F→H 와 F/s→H/t 가 함께 왔다. 안쪽 이동은 다음 실행으로 미루는데 H/t 의 새 파일은 먼저
    받아, 기록에 없는 H/t 가 생기고 안쪽 이동은 그 자리에 막혔다."""
    sub = env.drive.put("s", env.ids["F"], type_="folder")
    env.drive._event(env.drive.put("old.txt", sub, b"OLD"), "updated")
    env.drive._event(sub, "updated")
    env.run(**HUMAN)
    _hands_off(env)
    _rename(env, env.ids["F"], "H")
    _rename(env, sub, "t")
    env.drive._event(env.drive.put("new.txt", sub, b"NEW"), "updated")
    deep = env.drive.put("deep", sub, type_="folder")
    env.drive._event(deep, "updated")
    _rename(env, env.ids["d1.txt"], "d1.txt", deep)
    env.run(**HUMAN)
    assert (env.root / "H" / "s").exists() and not (env.root / "H" / "t").exists()
    env.run(**HUMAN)
    assert _tree(env)["H/t/new.txt"] == "NEW" and _tree(env)["H/t/deep/d1.txt"] == "D1"
    env.run(**HUMAN)
    _settled(env)


def test_two_spellings_the_scanned_one_is_updated(mac):
    """같은 이름이 두 표기로 나란히 있다(내용·시각도 같다). 스캔은 기록의 그 파일(NFD)을 읽었는데
    받기는 다른 쪽(NFC)에 해서, 다음 무인 실행이 옛 내용으로 팀의 최신본을 덮었다."""
    old = mac.root / _nfd("보고서.txt")
    twin = mac.root / "보고서.txt"
    shutil.copy2(old, twin)
    _edit(mac, mac.of["보고서.txt"], b"TEAM EDIT")
    for _ in range(3):
        mac.run(**GRADE)
    assert _remote(mac)["보고서.txt"] == "TEAM EDIT"
    assert old.read_bytes() == b"TEAM EDIT" and twin.read_bytes() == b"OLD REPORT"


def test_two_spellings_in_a_conflict_lose_nothing(env):  # noqa: F811
    """한쪽을 충돌 사본으로 비켜 둔 뒤 '비어 있는 자리'에 받으면서, 거기 있던 다른 표기의 파일(이 PC
    에서 고친 것)을 사본도 없이 덮었다."""
    fid = env.drive.put("보고서.txt", "root", b"V1")
    env.drive._event(fid, "updated")
    env.run(**HUMAN)
    (env.root / "보고서.txt").write_bytes(b"MY EDIT")
    (env.root / _nfd("보고서.txt")).write_bytes(b"FROM MAC")
    _edit(env, fid, b"TEAM EDIT")
    for _ in range(3):
        env.run(**HUMAN)
    here = sorted(v for k, v in _tree(env).items() if "보고서" in unicodedata.normalize("NFC", k))
    assert here == ["FROM MAC", "MY EDIT", "TEAM EDIT"]
    assert _remote(env)["보고서.txt"] == "TEAM EDIT"


@pytest.mark.parametrize("when", ["before", "during"])
def test_other_spelling_appears_while_running(env, monkeypatch, when):  # noqa: F811
    """스캔 때는 없던 NFD 이름이 도는 사이에 들어왔다. NFC 로만 찾아 못 보고 그 옆에 받아, 다음
    실행이 옛것을 '고친 것'으로 읽어 덮었다."""
    env.drive._event(env.drive.put("가먼저.txt", "root", b"1"), "updated")
    env.drive._event(env.drive.put("보고서.txt", "root", b"TEAM REPORT"), "updated")
    real = env.drive.download

    def drop(drive_id, fid, dest, **k):
        name = env.drive.nodes[fid]["name"]
        if name == ("가먼저.txt" if when == "before" else "보고서.txt"):
            (env.root / _nfd("보고서.txt")).write_bytes(b"MY NOTES")
        return real(drive_id, fid, dest, **k)
    monkeypatch.setattr(env.drive, "download", drop)
    env.run(**GRADE)
    monkeypatch.setattr(env.drive, "download", real)
    for _ in range(2):
        env.run(**GRADE)
    assert _remote(env)["보고서.txt"] == "TEAM REPORT"
    assert (env.root / _nfd("보고서.txt")).read_bytes() == b"MY NOTES"


@pytest.mark.parametrize("how", ["swap", "merge"])
@pytest.mark.parametrize("nth", [1, 2, 3])
def test_a_move_that_could_not_be_recorded_is_undone(two, monkeypatch, how, nth):
    """디스크만 옮기고 기록에 실패했다(DB 잠김·디스크 가득). 임시 이름의 폴더가 새 폴더로 팀
    드라이브에 올라갔다."""
    if how == "swap":
        _rename(two, two.ids["F"], "임시")
        _rename(two, two.ids["G"], "F")
        _rename(two, two.ids["F"], "G")
    else:
        two.drive.web_trash(two.ids["G"])
        (two.root / "G" / "mine.txt").write_bytes(b"MINE")
        _rename(two, two.ids["F"], "G")
    left = [nth]
    real = Store.move_subtree

    def fail(self, *a, **k):
        left[0] -= 1
        if left[0] == 0:
            raise sqlite3.OperationalError("database is locked")
        return real(self, *a, **k)
    monkeypatch.setattr(Store, "move_subtree", fail)
    two.run(**HUMAN)
    monkeypatch.setattr(Store, "move_subtree", real)
    for _ in range(3):
        two.run(**HUMAN)
    assert not [n for n in two.drive.nodes.values() if "옮기는 중" in n["name"]]
    if how == "merge":
        assert _remote(two)["G/mine.txt"] == "MINE"
    _settled(two)


@pytest.mark.parametrize("how", ["swapped", "new", "deleted"])
def test_conflict_is_recorded_where_the_document_went(env, how):  # noqa: F811
    """d0.txt 를 양쪽에서 고쳤고 웹에서 이름도 바뀌었는데, 그 이름을 다른 문서가 쓴다. 충돌을 옛
    이름으로 적으면 resolve 의 '로컬'이 그 다른 문서를 내 문서로 덮는다."""
    (env.root / "d0.txt").write_bytes(b"MY EDIT")
    if how == "deleted":
        env.drive.web_trash(env.ids["d0.txt"])
    else:
        _rename(env, env.ids["d0.txt"], "옛문서.txt")
        _edit(env, env.ids["d0.txt"], b"TEAM EDIT")
    if how == "new":
        env.drive._event(env.drive.put("d0.txt", "root", b"OTHER"), "updated")
    else:
        _rename(env, env.ids["d1.txt"], "d0.txt")
    for _ in range(3):
        env.run(**HUMAN)
    assert _tree(env)["d0.txt"] == ("OTHER" if how == "new" else "D1")
    with Store(cfg.db_path("b")) as s:
        rows = [r["rel_path"] for r in s.iter_unresolved()]
    assert rows == ([] if how == "deleted" else ["옛문서.txt"])
    assert "MY EDIT" in _remote(env).values()                   # 사본은 어느 경우에도 올라간다
    _settled(env)


def test_leftover_record_does_not_adopt_an_unrecorded_file(two):
    """F/f1.txt 는 여기서 지웠고, G/f1.txt 는 내가 새로 만들어 아직 안 올렸다. 합치면서 지운 파일의
    기록이 내 파일의 것이 되어, 다음 무인 실행이 팀의 f1.txt 를 말없이 덮었다."""
    two.drive.web_trash(two.ids["G/f0.txt"])
    two.run(**HUMAN)
    (two.root / "F" / "f1.txt").unlink()
    (two.root / "G" / "f1.txt").write_bytes(b"MINE")
    two.drive.web_trash(two.ids["G"])
    _rename(two, two.ids["F"], "G")
    two.drive.fail_list, two.drive.fail_meta = {"root", *two.drive.nodes}, set(two.drive.nodes)
    items = two.run(unattended=True, max_auto_deletes=100, dry_run=True)["deletes"]["items"]
    two.run(unattended=True, confirmed_deletes=_confirm(two.tmp, items))
    two.drive.fail_list, two.drive.fail_meta = set(), set()
    for _ in range(3):
        two.run(**GRADE)
    assert two.drive.nodes[two.ids["F/f1.txt"]]["content"] == b"F1"
    assert _tree(two)["G/f1.txt"] == "MINE"


def test_merging_out_of_a_read_only_folder(two):
    """아이콘을 바꾼 폴더에는 읽기 전용 표시가 있어, 다 옮기고도 빈 폴더를 못 지워 매 실행이
    실패로 끝났다."""
    os.chmod(two.root / "F", stat.S_IREAD)
    two.drive.web_trash(two.ids["G"])
    (two.root / "G" / "mine.txt").write_bytes(b"MINE")
    _rename(two, two.ids["F"], "G")
    assert two.run(**HUMAN)["rc"] == 0
    assert not (two.root / "F").exists()
    two.run(**HUMAN)
    _settled(two)


def test_new_remote_file_in_a_folder_replaced_here_by_a_file(env):  # noqa: F811
    """폴더 F 를 지우고 같은 이름의 파일을 만들었는데 동료가 F 에 새 파일을 올렸다. 파일 아래에
    받으려다 매 실행이 실패로 끝났다."""
    shutil.rmtree(env.root / "F")
    (env.root / "F").write_bytes(b"MINE")
    env.run(**HUMAN)
    env.drive._event(env.drive.put("new.txt", env.ids["F"], b"NEW"), "updated")
    for _ in range(3):
        assert env.run(**HUMAN)["rc"] == 0
    assert (env.root / "F").read_bytes() == b"MINE"
    (env.root / "F").rename(env.root / "내것")             # 자리를 비우면 받는다
    env.run(**HUMAN)
    assert _tree(env)["F/new.txt"] == "NEW"


@contextlib.contextmanager
def _locked(path: Path):
    """다른 프로그램이 배타적으로 열어 두어 읽을 수도, 옮길 수도 없다."""
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateFileW.restype = ctypes.c_void_p
    h = k.CreateFileW(str(path), 0xC0000000, 0, None, 3, 0, None)
    assert h not in (None, ctypes.c_void_p(-1).value)
    try:
        yield
    finally:
        k.CloseHandle(ctypes.c_void_p(h))


@pytest.mark.parametrize("kept", [False, True])
@pytest.mark.parametrize("into", ["", "F"])
def test_new_version_put_over_the_old_name_on_both_pcs(env, into, kept):  # noqa: F811
    """웹: 최종→최종_옛, 새것→최종. 이 PC: 새것을 최종 위에 덮어 옮겼다. 하나뿐인 파일을 두 기록이
    나눠 가져, 그것을 최종_옛으로 옮기고는 '최종을 사람이 지웠다'며 동료의 최종을 휴지통에 보내고
    최종_옛의 내용까지 덮었다."""
    if kept:
        shutil.copyfile(env.root / "d1.txt", env.root / "d0.txt")
        (env.root / "d1.txt").write_bytes(b"NEXT DRAFT")
    else:
        os.replace(env.root / "d1.txt", env.root / "d0.txt")
    _rename(env, env.ids["d0.txt"], "d0_old.txt", env.ids["F"] if into else None)
    _rename(env, env.ids["d1.txt"], "d0.txt")
    for _ in range(4):
        env.run(**GRADE)
    old = f"{into}/d0_old.txt" if into else "d0_old.txt"
    assert _remote(env)["d0.txt"] == "D1" and _remote(env)[old] == "D0"
    assert _tree(env).get("d1.txt") == ("NEXT DRAFT" if kept else None)
    _settled(env)


@pytest.fixture()
def forms(env):  # noqa: F811
    """내용이 똑같은 두 파일(양식) a.txt · b.txt. 웹에서 b→c, a→b 로 바꾼다."""
    for n in ("a.txt", "b.txt"):
        env.ids[n] = env.drive.put(n, "root", b"FORM")
        env.drive._event(env.ids[n], "updated")
    env.run(**HUMAN)

    def shift() -> None:
        _rename(env, env.ids["b.txt"], "c.txt")
        _rename(env, env.ids["a.txt"], "b.txt")
    env.shift = shift
    return env


def test_an_open_file_has_not_left_its_place(forms):
    """a.txt 가 열려 있어 못 읽은 것을 '이미 떠났다'로 읽어, 동료가 바꾼 이름을 되돌렸다."""
    forms.shift()
    _hands_off(forms)
    with _locked(forms.root / "a.txt"):
        forms.run(**GRADE)
    for _ in range(3):
        forms.run(**GRADE)
    _settled(forms)


def test_same_content_is_not_the_same_file(forms):
    """a.txt 를 고쳐 두었다. b.txt 는 내용이 같을 뿐 원래 거기 있던 다른 파일이다."""
    (forms.root / "a.txt").write_bytes(b"MY EDIT OF A")
    forms.shift()
    for _ in range(3):
        forms.run(**GRADE)
    assert forms.drive.nodes[forms.ids["a.txt"]]["content"] == b"MY EDIT OF A"
    assert _remote(forms)["b.txt"] == "MY EDIT OF A" and _remote(forms)["c.txt"] == "FORM"
    _settled(forms)


@pytest.mark.parametrize("edited", [False, True])
def test_file_taken_out_of_a_folder_renamed_in_the_same_run(two, edited):
    """웹에서 매달 하는 정리: 옛 G 를 지우고 F 를 G 로, 새 F 를 만들어 f0(옛 G 에도 같은 이름이 있다)만 그리로 가져온다.
    기록 없이 옮겨, 여기서 고친 것을 '이미 올린 것'으로 적었고 다음 동료의 수정이 말없이 덮었다.
    고치지 않았으면 그 뒤로 양쪽의 수정이 서로 오가지 않았다."""
    if edited:
        (two.root / "F" / "f0.txt").write_bytes(b"MY EDIT")
    fid = two.ids["F/f0.txt"]
    _trash(two, two.ids["G"])
    _rename(two, two.ids["F"], "G")
    new = two.drive.put("F", "root", type_="folder")
    two.drive._event(new, "updated")
    _rename(two, fid, "f0_next.txt", new)
    for _ in range(3):
        two.run(**HUMAN)
    if edited:
        assert two.drive.nodes[fid]["content"] == b"MY EDIT"
    _settled(two)
    (two.root / "F" / "f0_next.txt").write_bytes(b"LATER HERE")
    two.run(**HUMAN)
    assert two.drive.nodes[fid]["content"] == b"LATER HERE"
    _edit(two, fid, b"LATER WEB")
    two.run(**HUMAN)
    assert _tree(two)["F/f0_next.txt"] == "LATER WEB"
    _settled(two)


def test_folder_that_came_to_a_place_another_one_leaves(two):
    """이 PC 에서 F 를 지운 사이 웹에서 F 와 G 의 이름을 맞바꿨다. 떠날 G 가 있는 자리에 새 G 를
    먼저 '만들어' 이동이 막히고, 새 G 는 '받는 중'으로 남아 나중에 지워도 빈 폴더가 되살아났다."""
    shutil.rmtree(two.root / "F")
    _rename(two, two.ids["F"], "G")
    _rename(two, two.ids["G"], "F")
    assert two.run(**HUMAN)["result"]["protected"] == 0
    for _ in range(2):
        two.run(**HUMAN)
    _settled(two)
    shutil.rmtree(two.root / "G")
    for _ in range(2):
        two.run(**HUMAN)
    assert not (two.root / "G").exists()
    assert two.drive.nodes[two.ids["F"]].get("trashed") or "G" not in [
        n["name"] for n in two.drive.alive("root")]
    _settled(two)


def _recheck_next() -> None:
    """다음 실행이 스스로 전체 순회를 한다(막힌 이동을 만난 뒤)."""
    with Store(cfg.db_path("b")) as s:
        s.set_meta(META_RECHECK_FULL, "1")


def test_moved_out_between_the_run_that_asked_and_the_full_pass(scoped):
    """전체 순회는 커서를 끝으로 옮겨, 그 사이 밖으로 옮긴 것을 '목록에 없으니 지워졌다'로 읽었다."""
    before = _tree(scoped)
    _recheck_next()
    _rename(scoped, scoped.ids["G"], "G", scoped.out)
    for kw in (GRADE, GRADE, {**GRADE, "full": True}, HUMAN):
        scoped.run(**kw)
    assert _tree(scoped) == before and not _trashed_here(scoped)


def test_what_the_automatic_full_pass_finds_late_is_asked(scoped, monkeypatch):
    """옛 버전 때 밖으로 옮겨진 것은 적어 둔 곳이 없어 지워진 것과 구별되지 않는다. 시키지도 않은
    전체 순회가 5건 이하라고 묻지 않고 지웠다. 막힌 자리를 비우는 것도 같다 — 거기 있던 것이 밖으로
    갔을 수 있다. 보고 '예'라고 하면 지우고, 막힌 이름도 그때 풀린다."""
    _rename(scoped, scoped.ids["G"], "G", scoped.out)
    scoped.run(**GRADE)
    with Store(cfg.db_path("b")) as s:
        s.set_meta(META_MOVED_OUT, "")                  # 0.3.7 은 적지 않았다
    scoped.drive.web_trash(scoped.ids["d1.txt"])
    scoped.drive.events = [e for e in scoped.drive.events if e.file_id != scoped.ids["d1.txt"]]
    _rename(scoped, scoped.ids["d0.txt"], "d1.txt")
    _recheck_next()
    lp = _Loop(scoped, monkeypatch)
    lp.cycle(3)
    assert _tree(scoped)["d1.txt"] == "D1" and _tree(scoped)["G/g1.txt"] == "G1"
    assert _trashed_here(scoped) == [] and runner._delete_hold(lp.st, "b")["ask"]
    lp.press_y()
    lp.cycle()
    assert _tree(scoped)["d1.txt"] == "D0" and "G/g1.txt" not in _tree(scoped)
    assert lp.limits[-1] == "5"


@pytest.mark.parametrize("where", ["whole drive", "known"])
def test_automatic_full_pass_does_not_ask_what_it_need_not(request, where):
    """드라이브 전체를 동기화하면 '범위 밖'이 없어 목록에 없는 것은 지워진 것이고, 이미 보고 미뤄
    둔 것은 '뒤늦게 찾아낸' 것이 아니다. 그것까지 물으면 평범한 삭제도 매번 질문이 된다."""
    e = request.getfixturevalue("env" if where == "whole drive" else "scoped")
    e.drive.web_trash(e.ids["d2.txt"])
    if where == "whole drive":
        e.drive.events = [v for v in e.drive.events if v.file_id != e.ids["d2.txt"]]   # 잊었다
    else:
        e.run(**{**GRADE, "max_auto_deletes": 0})       # 보고 미뤄 두었다
    _recheck_next()
    rep = e.run(**GRADE)
    assert rep["mode"] == "full" and not rep["deletes"].get("ask") and "d2.txt" not in _tree(e)


def test_a_refused_delete_did_not_move_out_with_its_folder(scoped):
    """F 의 4건을 지우지 말라고 했는데 동료가 F 를 밖으로 옮겼다. 전체 순회가 4건도 함께 옮겨 간
    것으로 읽어 '지울 것 0건' — 거절까지 거두고, 나중에 F 가 지워지자 묻지 않고 지웠다."""
    no = dict(GRADE, max_auto_deletes=0)
    for i in range(4):
        scoped.drive.web_trash(scoped.ids[f"F/f{i}.txt"])
    assert scoped.run(**no)["deletes"]["open"] == 4
    _rename(scoped, scoped.ids["F"], "F", scoped.out)
    for full in (False, True, False):
        assert scoped.run(**no, full=full)["deletes"]["open"] == 4
    scoped.drive.web_trash(scoped.ids["F"])
    assert scoped.run(**no)["deletes"]["open"] >= 4
    assert {f"F/f{i}.txt" for i in range(4)} <= set(_tree(scoped))


@pytest.mark.parametrize("how", ["new folder", "edited here"])
def test_moved_out_is_remembered_when_its_name_is_reused(scoped, how):
    """G 는 밖에 있다. 그 이름으로 새 폴더가 오거나 여기서 안의 것을 고쳐 올리면 폴더의 기록이 새
    id 로 바뀌고, 안에 남은 것이 밖에 있다는 것을 잊어 다음 전체 순회가 지웠다."""
    scoped.drive._event(scoped.drive.put("g2.txt", scoped.ids["G"], b"G2"), "updated")
    scoped.run(**HUMAN)
    _rename(scoped, scoped.ids["G"], "G", scoped.out)
    scoped.run(**GRADE)
    if how == "new folder":
        new = scoped.drive.put("G", scoped.drive.nodes[scoped.ids["F"]]["parent"], type_="folder")
        scoped.drive._event(new, "updated")
        scoped.drive._event(scoped.drive.put("n.txt", new, b"N"), "updated")
    else:
        for name in ("upload_new", "create_folder_ex"):
            delattr(scoped.drive, name)
        (scoped.root / "G" / "g1.txt").write_bytes(b"MY EDIT")
    for full in (False, True, True, False, True):
        scoped.run(**HUMAN, full=full)
    assert _tree(scoped)["G/g2.txt"] == "G2" and "G/g1.txt" in _tree(scoped)
    assert not _trashed_here(scoped)


@pytest.mark.parametrize("what", ["G", "d0.txt"])
def test_clearing_the_kept_copy_does_not_trash_the_original_later(scoped, what):
    """밖으로 옮겨진 것의 이 PC 사본을 치웠다. 동료가 되돌려 놓자 '사람이 지운 것'이라며 원격을
    휴지통에 보냈다."""
    _rename(scoped, scoped.ids[what], what, scoped.out)
    scoped.run(**GRADE)
    p = scoped.root / what
    shutil.rmtree(p) if p.is_dir() else p.unlink()
    scoped.run(**GRADE)
    _rename(scoped, scoped.ids[what], what, scoped.drive.nodes[scoped.ids["F"]]["parent"])
    for _ in range(2):
        scoped.run(**GRADE)
    assert p.exists() and scoped.ids[what] not in scoped.drive.trashed


@pytest.mark.parametrize("what", ["G", "d0.txt"])
def test_renaming_the_kept_copy_leaves_the_original_alone(scoped, what):
    """화면이 '다른 이름으로 바꾸면 옮겨 옵니다' 라고 해서 바꿨더니, 보관함에 있는 원본을 도로
    끌어와 보관함을 비웠다."""
    _rename(scoped, scoped.ids[what], what, scoped.out)
    scoped.run(**GRADE)
    for name in ("upload_new", "create_folder_ex", "rename", "move"):   # 새것으로 올린다
        delattr(scoped.drive, name)
    os.rename(scoped.root / what, scoped.root / f"내 {what}")
    for _ in range(2):
        scoped.run(**GRADE)
    assert scoped.drive.nodes[scoped.ids[what]]["parent"] == scoped.out
    assert scoped.drive.nodes[scoped.ids["G/g1.txt"]]["parent"] == scoped.ids["G"]
    assert "G1" in _tree(scoped).values() and "D0" in _tree(scoped).values()


def test_automatic_full_pass_cut_off_after_the_move(two, monkeypatch):
    """막힌 이동만 끝내고 창이 닫혔다. 다시 전체를 볼 까닭이 없어져, 함께 찾아낸 삭제를 잊고 옛
    G 의 파일이 새 G 에 섞여 남았다."""
    _trash(two, two.ids["G"])
    _rename(two, two.ids["F"], "G")
    two.drive.events = [e for e in two.drive.events
                        if e.change_type != "deleted"]          # 옛 버전이 읽고 잊었다
    _recheck_next()
    real = ex.SyncExecutor.local_move

    def cut(self, action):
        real(self, action)
        raise KeyboardInterrupt

    monkeypatch.setattr(ex.SyncExecutor, "local_move", cut)
    with contextlib.suppress(KeyboardInterrupt):
        two.run(**HUMAN)
    monkeypatch.setattr(ex.SyncExecutor, "local_move", real)
    for _ in range(3):
        two.run(**HUMAN)
    assert _tree(two) == _remote(two) and "G/g1.txt" not in _tree(two)


@pytest.mark.parametrize("full", [False, True])
def test_waiting_item_left_with_the_folder_it_was_moved_into(scoped, full):
    """d0 을 G 안으로 옮겼는데 그 자리가 막혀 이 PC 에서는 아직 옛 자리에 있다. 그 사이 G 가 밖으로
    갔다. 전체 순회와 폴더 재열람이 d0 을 '목록에 없으니 지워졌다'로 읽었다."""
    _rename(scoped, scoped.ids["G/g1.txt"], "g1.txt", scoped.out)
    _rename(scoped, scoped.ids["F/f0.txt"], "g1.txt", scoped.ids["G"])
    scoped.run(**GRADE)
    before = _tree(scoped)
    assert "F/f0.txt" in before and before["G/g1.txt"] == "G1"
    _rename(scoped, scoped.ids["G"], "G", scoped.out)
    scoped.run(**GRADE, full=full)
    _rename(scoped, scoped.ids["F"], "K")               # 폴더 개명 — 그 안을 다시 읽는다
    for f in (False, full, False):
        scoped.run(**HUMAN, full=f)
    assert not _trashed_here(scoped) and _tree(scoped)["K/f0.txt"] == "F0"


def test_trashed_outside_just_before_a_full_pass(scoped):
    """밖으로 옮긴 것이 거기서 지워졌는데, 마침 전체 순회라 그 소식을 건너뛰어 영영 남았다."""
    _rename(scoped, scoped.ids["d0.txt"], "d0.txt", scoped.out)
    scoped.run(**GRADE)
    assert "d0.txt" in _tree(scoped)
    scoped.drive.web_trash(scoped.ids["d0.txt"])
    scoped.run(**HUMAN, full=True)
    assert "d0.txt" not in _tree(scoped) and _trashed_here(scoped) == ["d0.txt"]


def test_new_folder_with_the_name_of_one_that_moved_out_is_trashed(scoped):
    """F 가 밖으로 가고(그 안의 sub 로 옮기던 G/g1 도 함께) 같은 이름의 새 F 가 생겼다가 지워졌다.
    상위 폴더를 자리 이름으로 거슬러 올라가다 g1 까지 '지워진 F 안의 것'으로 읽었다."""
    d = scoped.drive
    work = d.nodes[scoped.ids["F"]]["parent"]
    sub = d.put("sub", scoped.ids["F"], type_="folder")
    s1 = d.put("s.txt", sub, b"S")
    d._event(sub, "updated")
    scoped.run(**HUMAN)
    _rename(scoped, s1, "s.txt", scoped.out)
    _rename(scoped, scoped.ids["G/g1.txt"], "s.txt", sub)
    scoped.run(**GRADE)                                 # 자리가 막혀 g1 은 아직 G 에 있다
    _rename(scoped, scoped.ids["F"], "F", scoped.out)
    new = d.put("F", work, type_="folder")
    d._event(new, "updated")
    scoped.run(**GRADE)
    d.web_trash(new)
    with Store(cfg.db_path("b")) as s:                  # 다시 확인할 것으로 남아 있다
        rec = next(r for r in s.iter_files("d") if r.file_id == scoped.ids["G/g1.txt"])
        rec.sync_status = "pending_download"
        s.upsert_file(rec)
    scoped.run(**HUMAN)
    assert _tree(scoped)["G/g1.txt"] == "G1" and not _trashed_here(scoped)


@pytest.mark.parametrize("full", [False, True])
def test_waiting_folder_left_with_the_folder_it_was_moved_into(scoped, full):
    """F 를 G/sub 로 옮겼는데 그 자리가 막혀 이 PC 에서는 아직 F 다. 그 사이 G 가 밖으로 갔다. F 는
    함께 간 것으로 보면서 그 안의 것은 '목록에 없으니 지워졌다'로 읽었다."""
    d = scoped.drive
    sub = d.put("sub", scoped.ids["G"], type_="folder")
    d.put("s.txt", sub, b"S")
    d._event(sub, "updated")
    scoped.run(**HUMAN)
    assert _tree(scoped)["G/sub/s.txt"] == "S"
    _rename(scoped, sub, "sub", scoped.out)
    _rename(scoped, scoped.ids["F"], "sub", scoped.ids["G"])
    scoped.run(**GRADE)
    before = _tree(scoped)
    assert before["F/f0.txt"] == "F0" and before["G/sub/s.txt"] == "S"
    _rename(scoped, scoped.ids["G"], "G", scoped.out)
    for f in (full, False, True, False):
        scoped.run(**HUMAN, full=f)
    assert not _trashed_here(scoped) and _tree(scoped) == before


def test_waiting_folder_is_still_here_when_only_the_old_one_left(scoped):
    """위와 같지만 G 는 그대로 있다. 자리 이름이 밖으로 간 옛 sub 와 같을 뿐 F 는 밖에 있지 않다 —
    웹에서 지운 것은 지워지고, 사본을 비키면 옮겨 간다."""
    d = scoped.drive
    sub = d.put("sub", scoped.ids["G"], type_="folder")
    d.put("s.txt", sub, b"S")
    d._event(sub, "updated")
    scoped.run(**HUMAN)
    _rename(scoped, sub, "sub", scoped.out)
    _rename(scoped, scoped.ids["F"], "sub", scoped.ids["G"])
    scoped.run(**GRADE)
    d.web_trash(scoped.ids["F/f1.txt"])
    scoped.run(**HUMAN, full=True)
    here = _tree(scoped)
    assert here["F/f0.txt"] == "F0" and here["G/sub/s.txt"] == "S"
    (scoped.root / "G" / "sub").rename(scoped.root.parent / "비켜 둠")
    for f in (False, True, False):
        scoped.run(**HUMAN, full=f)
    here = _tree(scoped)
    assert here["G/sub/f0.txt"] == "F0" and "G/sub/f1.txt" not in here
    assert not any(k == "F" or k.startswith("F/") for k in here)


@pytest.mark.parametrize("full", [False, True])
def test_what_was_trashed_outside_goes_the_same_way_either_way(scoped, full):
    """밖으로 옮긴 폴더 안에서 하나를 지웠다. 평시 실행이 하던 것을 전체 순회도 똑같이 한다 — 그것만
    지우고 나머지 사본은 그대로 둔다."""
    _rename(scoped, scoped.ids["F"], "F", scoped.out)
    scoped.run(**HUMAN)
    before = _tree(scoped)
    scoped.drive.web_trash(scoped.ids["F/f0.txt"])
    scoped.run(**HUMAN, full=full)
    assert before.pop("F/f0.txt") == "F0"
    assert _tree(scoped) == before and _trashed_here(scoped) == ["f0.txt"]


def test_trashed_file_does_not_hide_the_new_one_in_its_place(env):  # noqa: F811
    """f0 을 지우고 같은 이름으로 다시 올렸는데 받기가 한 번 실패했다. 그 사이 폴더 이름이 바뀌었고,
    휴지통에 든 옛 f0 의 메타가 '그 자리에 있다'고 와서 방금 목록에서 본 새 f0 을 덮었다."""
    env.drive.web_trash(env.ids["F/f0.txt"])
    env.drive._event(env.drive.put("f0.txt", env.ids["F"], b"BRAND NEW"), "updated")
    (env.root / "F" / "f0.txt").unlink()
    env.drive.fail_download_once = True
    env.run(**GRADE)
    env.drive.fail_download_once = False
    assert "F/f0.txt" not in _tree(env)
    _rename(env, env.ids["F"], "K")
    _hands_off(env)
    for _ in range(3):
        env.run(**GRADE)
    assert _tree(env)["K/f0.txt"] == "BRAND NEW"
    _settled(env)


@pytest.mark.parametrize("what", ["folder", "file"])
def test_edit_left_under_the_parked_name_does_not_go_into_another_item(two, monkeypatch, what):
    """이름을 맞바꾸던 중 끊겨 하나가 임시 이름으로 남았는데, 웹에서는 그것을 지웠고 이 PC 에서는
    고쳤다. 기록의 서버 이름을 지금은 다른 항목이 쓰고 있다 — 고친 것이 그 폴더로 올라가거나
    영영 올라가지 않았다."""
    a, b = ("F", "G") if what == "folder" else ("F/f0.txt", "F/f1.txt")
    na, nb = a.rpartition("/")[2], b.rpartition("/")[2]
    _rename(two, two.ids[a], "임시")
    _rename(two, two.ids[b], na)
    _rename(two, two.ids[a], nb)
    real, left = os.rename, [2]

    def cut(x, y, **k):
        left[0] -= 1
        if left[0] == 0:
            raise KeyboardInterrupt
        real(x, y, **k)
    monkeypatch.setattr(os, "rename", cut)
    two.run(**HUMAN)
    monkeypatch.setattr(os, "rename", real)
    parked = [p for p in two.root.rglob("*") if "옮기는 중" in p.name]
    assert len(parked) == 1
    gone = next(two.ids[k] for k in (a, b) if f" {two.ids[k]})" in parked[0].name)
    other = next(two.ids[k] for k in (a, b) if two.ids[k] != gone)
    (parked[0] / "f0.txt" if parked[0].is_dir() else parked[0]).write_bytes(b"MY EDIT")
    name = two.drive.nodes[gone]["name"]
    two.drive.web_trash(gone)
    _rename(two, other, name)                           # 지운 것의 이름을 남은 것이 쓴다
    want = _remote(two)
    for _ in range(3):
        two.run(**HUMAN)
    now = _remote(two)
    assert {k: v for k, v in now.items() if k in want} == want      # 남의 것은 그대로
    assert [v for k, v in now.items() if k not in want] == ["MY EDIT"]
    assert _tree(two) == now
    _settled(two)


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("what", ["d0.txt", "f0 of F"])
def test_item_moved_into_a_waiting_folder_left_with_it(scoped, full, what):
    """막혀서 기다리는 폴더(F → G/sub) 안으로 다른 것을 옮겼거나 그 안에서 이름을 바꿨다. 기다리는
    폴더만 적어 두어, G 가 밖으로 가자 옮겨 넣은 것은 '목록에 없으니 지워졌다'로 읽었다."""
    d = scoped.drive
    sub = d.put("sub", scoped.ids["G"], type_="folder")
    d.put("s.txt", sub, b"S")
    d._event(sub, "updated")
    scoped.run(**HUMAN)
    _rename(scoped, sub, "sub", scoped.out)
    _rename(scoped, scoped.ids["F"], "sub", scoped.ids["G"])
    if what == "d0.txt":
        _rename(scoped, scoped.ids["d0.txt"], "d0.txt", scoped.ids["F"])
    else:
        _rename(scoped, scoped.ids["F/f0.txt"], "zz.txt")
    scoped.run(**GRADE)
    scoped.run(**GRADE)
    before = _tree(scoped)
    assert sorted(before.values()).count("D0") == 1 and "F0" in before.values()
    _rename(scoped, scoped.ids["G"], "G", scoped.out)
    for f in (full, False, True, False):
        scoped.run(**HUMAN, full=f)
    assert not _trashed_here(scoped) and _tree(scoped) == before


@pytest.mark.parametrize("full", [False, True])
def test_waiting_item_whose_folder_waits_where_a_deleted_one_is(scoped, full):
    """옛 G/sub 는 지워졌는데 여기서 지우지 말라고 했다. 그 이름을 받은 F 와, 그 안으로 옮긴 d0 이
    모두 기다린다. G 가 밖으로 가면 둘 다 함께 간 것이다 — d0 의 폴더를 '지워진 옛 sub'로 읽지 않는다."""
    d, no = scoped.drive, {**GRADE, "max_auto_deletes": 0}
    sub = d.put("sub", scoped.ids["G"], type_="folder")
    d.put("s.txt", sub, b"S")
    d.put("f0.txt", sub, b"OLD")                        # F 와 겹쳐 합칠 수 없다
    d._event(sub, "updated")
    scoped.run(**HUMAN)
    d.web_trash(sub)
    _rename(scoped, scoped.ids["F"], "sub", scoped.ids["G"])
    _rename(scoped, scoped.ids["d0.txt"], "s.txt", scoped.ids["F"])
    scoped.run(**no)
    scoped.run(**no)
    before = _tree(scoped)
    assert before["d0.txt"] == "D0" and before["G/sub/s.txt"] == "S" and before["F/f0.txt"] == "F0"
    _rename(scoped, scoped.ids["G"], "G", scoped.out)
    for f in (full, False, True, False):
        scoped.run(**HUMAN, full=f)
    here = _tree(scoped)
    assert here["d0.txt"] == "D0" and here["F/f0.txt"] == "F0" and here["G/g1.txt"] == "G1"
    assert set(_trashed_here(scoped)) <= {"s.txt", "f0.txt", "sub"}


def test_an_open_file_next_to_its_copy(env):  # noqa: F811
    """사람이 d0 을 n.txt 로 **복사**해 두고 원본을 열어 놓았다. 웹에서 d0 을 n.txt 로 바꿨다. 원본을
    못 읽었다고 '이미 옮겼다'로 적으면, 남은 원본이 새 파일로 올라가 팀에 두 벌이 된다."""
    shutil.copyfile(env.root / "d0.txt", env.root / "n.txt")
    os.utime(env.root / "d0.txt", (1, 1))               # 시각이 달라 읽어 봐야 안다
    _rename(env, env.ids["d0.txt"], "n.txt")
    with _locked(env.root / "d0.txt"):
        env.run(**GRADE)
    for _ in range(3):
        env.run(**GRADE)
    assert list(_remote(env).values()).count("D0") == 1


@pytest.mark.parametrize("into", ["G", "new"])
@pytest.mark.parametrize("waits", [False, True])
def test_moved_into_a_folder_that_then_went_out(scoped, waits, into):
    """d0 을 G(또는 새 폴더)로 옮기고, 그 폴더를 밖으로 옮겼다. 폴더의 소식에는 d0 이 없어, 전체
    순회는 d0 만 '목록에 없으니 지워졌다'로 읽었다. waits: 이 PC 에서 d0 이 열려 있어 못 옮긴 채다."""
    d = scoped.drive
    work = d.nodes[scoped.ids["F"]]["parent"]
    to = scoped.ids["G"] if into == "G" else d.put("N", work, type_="folder")
    d._event(to, "updated")
    _rename(scoped, scoped.ids["d0.txt"], "d0.txt", to)
    if waits:
        with _locked(scoped.root / "d0.txt"):
            scoped.run(**GRADE)
        assert "d0.txt" in _tree(scoped)
    _rename(scoped, to, d.nodes[to]["name"], scoped.out)
    for f in (True, False, True):
        scoped.run(**HUMAN, full=f)
    assert _tree(scoped)["d0.txt"] == "D0" and not _trashed_here(scoped)


def test_moved_into_a_folder_that_was_then_trashed(scoped):
    """위와 같지만 폴더가 밖으로 간 것이 아니라 지워졌다 — 물어봐도 밖에 있지 않으니 함께 지운다."""
    d = scoped.drive
    _rename(scoped, scoped.ids["d0.txt"], "d0.txt", scoped.ids["G"])
    _trash(scoped, scoped.ids["G"], one_event=True)
    for f in (True, False):
        scoped.run(**HUMAN, full=f)
    assert "d0.txt" not in _tree(scoped) and "G/g1.txt" not in _tree(scoped)
    assert d.nodes[scoped.ids["d1.txt"]]["content"] == b"D1"


@pytest.mark.parametrize("name", ["보고", _nfd("보고")])
@pytest.mark.parametrize("here", ["", "x.txt", "a.txt", "sub"])
@pytest.mark.parametrize("within", ["sub", "안"])
def test_child_takes_the_name_of_its_deleted_parent(env, name, here, within):
    """보고/sub 를 밖으로 꺼내고 보고를 지운 뒤 sub 를 보고로 바꿨다. sub 는 비워야 할 폴더 **안에** 있고,
    그 안에 또 sub 가 있으면(within) 비켜 두고 합친다. 겹치는 것(here)이나 답을 기다리는 삭제가 있어 못
    합치면 실행마다 또 비켜 두어, 이 PC 의 폴더 이름이 자동 동기화 때마다 한 토막씩 길어졌다. 맥에서 온
    이름(NFD)이면 비켜 둔 것을 찾지 못해 영영 막혔다."""
    d = env.drive
    top = d.put("보고", "root", type_="folder")
    sub = d.put("sub", top, type_="folder")
    inner = d.put(within, sub, type_="folder")
    for fid in (top, sub, inner, d.put("a.txt", sub, b"A"), d.put("x.txt", sub, b"X"),
                d.put("i.txt", inner, b"I"), d.put("x.txt", top, b"OLD X"), d.put("y.txt", top, b"Y")):
        d._event(fid, "updated")
    env.run(**HUMAN)
    if name != "보고":
        os.rename(env.root / "보고", env.root / "잠시")
        os.rename(env.root / "잠시", env.root / name)
        env.run(**HUMAN)
    if here.endswith(".txt"):
        (env.root / name / here).write_bytes(b"MINE")   # x: 고친 것, a: 여기서 새로 만든 것
    elif here:
        (env.root / name / "sub" / "새것.txt").write_bytes(b"MINE")
    _rename(env, sub, "sub", "root")
    _trash(env, top)
    _rename(env, sub, "보고")

    seen = []
    for _ in range(5):
        env.run(**GRADE)
        seen.append(sorted(p.name for p in env.root.rglob("*옮기는 중*")))
    assert seen[0] == seen[-1] and len(seen[0]) == (within == "sub")    # 삭제의 답을 기다린다
    assert ("MINE" in _tree(env).values()) == bool(here)
    for _ in range(4):
        env.run(**HUMAN)
    tree = {unicodedata.normalize("NFC", k): v for k, v in _tree(env).items()}
    assert tree == _remote(env) and not list(env.root.rglob("*옮기는 중*"))
    assert (tree["보고/a.txt"], tree["보고/x.txt"], tree[f"보고/{within}/i.txt"]) == ("A", "X", "I")
    assert "보고/y.txt" not in tree and ("MINE" in tree.values()) == bool(here)


def test_swapped_inside_a_mac_named_folder(mac):
    """맥에서 온 이름의 폴더 안에서 두 이름을 맞바꿨다. 비켜 둔 파일을 우리가 쓰는 표기로 찾아 '없다'가
    되면, 사람의 파일이 임시 이름인 채로 남는다. 한 번에 끝나야 한다."""
    _rename(mac, mac.of["표.txt"], "잠시")
    _rename(mac, mac.of["x.txt"], "표.txt")
    _rename(mac, mac.of["표.txt"], "x.txt")
    assert mac.run(**GRADE)["rc"] == 0
    tree = _nfc_tree(mac)
    assert tree == _remote(mac) and tree["자료/x.txt"] == "OLD 표.txt"
