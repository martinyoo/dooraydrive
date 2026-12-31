"""웹에서 되살린 폴더와, 서버가 보여 주지 않는 폴더 (2026-12-31).

폴더를 되살리면 소식은 **폴더 하나뿐**일 수 있다(실측하지 못했다 — 삭제는 저마다, 되살림은 하나로 오는 섞인
경우까지 다 본다). 그 목록을 못 읽으면 안에 무엇이 돌아왔는지 모른다.

지키는 것:
  1. 소식을 다 받은 뒤에 읽은 목록에 보이면 살아 있다 — 그 전의 '지워졌다'보다 나중이다.
  2. 되살린 폴더를 못 읽는 동안, 거기 있을지 모르는 것은 지우지 않고, 고친 것을 새 문서로 올리지도 않는다.
  3. 서버의 거절(403)은 '없다'가 아니다.
  4. 그러면서도 정말 지워진 것을 영영 붙들지 않는다. 확인할 수 없으면 말없이 미루지 않고 묻는다.
  5. 못 읽는 폴더 하나가 그 옆의 것과, 상관없는 것을 막지 않는다.
"""
from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import shutil

import pytest

from dooray_sync import config as cfg
from dooray_sync.api.client import DoorayApiError
from dooray_sync.cli import main as cli
from dooray_sync.core import remote as rm
from dooray_sync.store.db import META_RECHECK_FULL, Store
from tests.test_blocked_moves import (  # noqa: F401
    HUMAN, _locked, _remote, _rename, _trash, _trashed_here, _tree, scoped)
from tests.test_delete_batches import GRADE, _confirm, _Loop, env  # noqa: F401
from tests.test_moved_out import _can_write, _exclude, _ids, _work
from tests.test_stale_paths import _new, _path_of, _same, both_paths

ONE_BY_ONE = {**GRADE, "max_auto_deletes": 0}               # 지울 것을 보고 미룬다
each_or_one = pytest.mark.parametrize("gone,back", [
    ("each", "one"), ("one", "one"), ("each", "each"), ("one", "each")])


def _restore(e, fid: str, how: str) -> None:
    e.drive.web_restore(fid, event=how == "each")
    if how == "one":
        e.drive._event(fid, "updated")


def _shut(e, monkeypatch, status: int = 403) -> set[str]:
    """돌려준 집합에 든 폴더의 목록과, 그 안의 것의 메타를 서버가 주지 않는다."""
    d, shut = e.drive, set()
    kids, meta = d.iter_children, d.get_file_meta
    d.asked = []

    def children(dr, pid, size=100):
        if pid in shut:
            raise DoorayApiError("거절", status=status)
        return kids(dr, pid, size)

    def get(dr, fid):
        d.asked.append(fid)
        up = d.nodes[fid]["parent"] if fid in d.nodes else None
        while up in d.nodes:
            if up in shut:
                raise DoorayApiError("거절", status=status)
            up = d.nodes[up]["parent"]
        return meta(dr, fid)
    monkeypatch.setattr(d, "iter_children", children)
    monkeypatch.setattr(d, "get_file_meta", get)
    return shut


@contextlib.contextmanager
def _on_the_web(shut: set[str]):
    """거절은 이 PC 에만 한다 — 웹에서 일하는 동안은 연다(가짜 드라이브가 소식을 적을 때도 메타를 묻는다)."""
    held = set(shut)
    shut.clear()
    yield
    shut |= held


def _docs(e, text: str) -> list[str]:
    return sorted(k for k, v in _remote(e).items() if v == text)


@both_paths
@each_or_one
@pytest.mark.parametrize("kw", [GRADE, HUMAN])
def test_folder_deleted_and_restored_between_two_runs(scoped, monkeypatch, kw, gone, back, path):  # noqa: F811
    """삭제는 파일마다, 되살림은 폴더 하나로 왔다. 같은 실행의 목록에 살아 있는 것이 보이는데도 파일을 전부 이
    PC 의 휴지통에 보냈고, 커서가 지나가 다시 오지 않았다. 0.3.7 은 그러지 않았다."""
    _path_of(scoped, monkeypatch, path)
    before = _tree(scoped)
    _trash(scoped, scoped.ids["F"], one_event=gone == "one")
    _restore(scoped, scoped.ids["F"], back)
    for _ in range(3):
        assert scoped.run(**kw)["rc"] == 0
        assert _tree(scoped) == before and not _trashed_here(scoped)
    _same(scoped)


@pytest.mark.parametrize("status", [500, 403])
@pytest.mark.parametrize("runs", [1, 2])
@each_or_one
def test_restored_folder_that_cannot_be_read(scoped, monkeypatch, gone, back, runs, status):  # noqa: F811
    """되살린 폴더의 목록을 그 실행이 못 읽었다 — 0.3.7 도 살아 있는 파일을 휴지통에 보냈다."""
    before, shut = _tree(scoped), _shut(scoped, monkeypatch, status)
    _trash(scoped, scoped.ids["F"], one_event=gone == "one")
    _restore(scoped, scoped.ids["F"], back)
    shut.add(scoped.ids["F"])
    for _ in range(runs):
        scoped.run(**GRADE)
        assert _tree(scoped) == before and not _trashed_here(scoped)
    shut.clear()
    for _ in range(3):
        scoped.run(**GRADE)
    assert _tree(scoped) == before and not _trashed_here(scoped)
    _same(scoped)


@both_paths
@pytest.mark.parametrize("edited", [False, True])
@pytest.mark.parametrize("status", [500, 403])
@pytest.mark.parametrize("runs", [1, 2, 4])
@each_or_one
def test_file_moved_in_before_the_folder_was_deleted_and_restored(
        scoped, monkeypatch, gone, back, runs, status, edited, path):  # noqa: F811
    """d0 을 F 로 옮긴 뒤 F 를 지웠고, 사람이 답하기 전에 F 를 되살렸다. F 를 못 읽는 동안 d0 의 기록에 적힌
    폴더(WORK)만 보고 묻지도 않고 지웠다. 여기서 고쳤으면 새 문서로 올려 둘이 됐다."""
    _path_of(scoped, monkeypatch, path)
    shut, d0 = _shut(scoped, monkeypatch, status), scoped.ids["d0.txt"]
    text = _tree(scoped)["d0.txt"]
    _rename(scoped, d0, "d0.txt", scoped.ids["F"])
    _trash(scoped, scoped.ids["F"], one_event=gone == "one")
    scoped.run(**ONE_BY_ONE)
    assert "d0.txt" in _tree(scoped)
    if edited:
        text = "MY EDIT"
        (scoped.root / "d0.txt").write_bytes(text.encode())
        _can_write(scoped)
    _restore(scoped, scoped.ids["F"], back)
    shut.add(scoped.ids["F"])
    for _ in range(runs):
        scoped.run(**GRADE)
        assert _tree(scoped)["d0.txt"] == text and not _trashed_here(scoped)
        assert _docs(scoped, "MY EDIT") == []
    shut.clear()
    for _ in range(4):
        scoped.run(**GRADE)
    assert _tree(scoped)["F/d0.txt"] == text and "d0.txt" not in _tree(scoped)
    assert not _trashed_here(scoped) and scoped.drive.nodes[d0]["content"] == text.encode()
    _same(scoped)
    assert not _ids("undone_local_trash")


def _yes(e, items: list[dict] | None = None) -> dict:
    """창이 보여 준 목록에 '예' 라고 했다."""
    if items is None:
        items = _shown(e)
    return e.run(unattended=True, confirmed_deletes=_confirm(e.tmp, items))


def _shown(e) -> list[dict]:
    return e.run(unattended=True, dry_run=True, preview_asked=True)["deletes"]["items"]


def _unreadable(e, monkeypatch, status: int, what: str) -> set[str]:
    """d0 이 웹에서 지워진 뒤에, 상관없는 폴더의 소식이 왔는데 그 목록을 영영 못 읽는다."""
    shut = _shut(e, monkeypatch, status)
    if what == "never seen":
        n = _new(e, "N", _work(e))              # 처음부터 볼 권한이 없던 폴더다
        shut.add(n)
        e.run(**GRADE)
        _rename(e, n, "N2")
    e.drive.web_trash(e.ids["d0.txt"])
    if what == "same":
        n = e.ids["G"]
        e.drive._event(n, "updated")
    elif what == "renamed":
        n = e.ids["G"]
        _rename(e, n, "G2")
    elif what != "never seen":
        n = _new(e, "N", _work(e))
        _new(e, "n.txt", n, b"N")
        if what == "excluded":
            _exclude("N/")
    shut.add(n)
    return shut


@pytest.mark.parametrize("status,what", [
    (500, "new"), (500, "renamed"), (500, "excluded"), (500, "same"), (403, "same"), (403, "renamed")])
def test_unrelated_deletion_is_asked_not_held(scoped, monkeypatch, status, what):  # noqa: F811
    """늘 못 읽는 폴더 하나가 상관없는 삭제를 영영 막았다. 말없이 미루기만 해서 창은 묻지 않았고, '예' 라고 해도
    지우지 않았다. 이제 묻고, '예' 면 지운다."""
    _unreadable(scoped, monkeypatch, status, what)
    for _ in range(3):
        rep = scoped.run(**GRADE)
        assert "d0.txt" in _tree(scoped)
        assert rep["deletes"]["ask"] and rep["deletes"]["deferred"] == 1
    _yes(scoped)
    assert "d0.txt" not in _tree(scoped) and _trashed_here(scoped) == ["d0.txt"]
    assert not _ids("undone_local_trash") and not _ids("maybe_in")
    # 그 뒤에 지워진 것은 기다리지도 묻지도 않는다
    scoped.drive.web_trash(scoped.ids["d1.txt"])
    scoped.run(**GRADE)
    assert "d1.txt" not in _tree(scoped)


@pytest.mark.parametrize("what", ["new", "never seen"])
def test_folder_this_pc_may_not_see_holds_nothing(scoped, monkeypatch, what):  # noqa: F811
    """볼 권한이 없는 폴더가 생기거나 이름이 바뀐 것은 되살린 것이 아니다. 그때마다 묻지 않는다. 전에 읽던 폴더가
    갑자기 거절하는 것은 다르다 — 지웠다가 되살리며 이름을 바꾼 것일 수 있어 묻는다(위)."""
    _unreadable(scoped, monkeypatch, 403, what)
    rep = scoped.run(**GRADE)
    assert "d0.txt" not in _tree(scoped) and not rep["deletes"].get("ask")


@both_paths
@pytest.mark.parametrize("status", [403, 500])
@pytest.mark.parametrize("where", ["here", "subfolder", "moved in"])
@pytest.mark.parametrize("runs", ["one", "two", "full"])
def test_restored_under_another_name(scoped, monkeypatch, runs, where, status, path):  # noqa: F811
    """F 를 지우고 새 F 를 만든 뒤 옛 F 를 되살렸더니 이름이 겹쳐 F2 가 되었다. 이 PC 의 F 기록은 새것으로 바뀌어
    옛 F 는 '모르는 폴더'다. 볼 권한이 없으면 되살린 것인 줄 몰라, 살아 있는 파일을 묻지 않고 지웠다."""
    _path_of(scoped, monkeypatch, path)
    name = "F/f0.txt"
    if where == "subfolder":
        _with_subfolders(scoped, "Q")
        name = "F/Q/q.txt"
    shut, old = _shut(scoped, monkeypatch, status), scoped.ids["F"]
    if where == "moved in":
        name = "d0.txt"
        _rename(scoped, scoped.ids["d0.txt"], "d0.txt", old)
    _trash(scoped, old, one_event=where != "moved in")
    again = _new(scoped, "F", _work(scoped))
    if where == "subfolder":
        _new(scoped, "Q", again)
    if runs != "one":
        scoped.run(**{**ONE_BY_ONE, "full": runs == "full"})
        assert name in _tree(scoped)
    _restore(scoped, old, "one")
    _rename(scoped, old, "F2")
    shut.add(old)
    there = "F2/" + name.removeprefix("F/")
    for _ in range(3):
        scoped.run(**GRADE)
        assert {name, there} & _tree(scoped).keys() and not _trashed_here(scoped)
    shut.clear()
    for _ in range(3):
        scoped.run(**GRADE)
    assert there in _tree(scoped) and not _trashed_here(scoped)
    _same(scoped)


@pytest.mark.parametrize("status", [403, 404])
@pytest.mark.parametrize("how", ["renamed", "moved"])
@pytest.mark.parametrize("runs", [1, 2])
def test_folder_this_pc_could_read_refuses_after_it_came_back(  # noqa: F811
        scoped, monkeypatch, runs, how, status):
    """d0 을 F 로 옮기고 F 를 지웠다가 되살리며 이름이나 자리를 바꿨다 — 두 실행 사이에 전부. 소식에는 F 의
    마지막 것만 남아 지웠던 것이 보이지 않는다. 그때 F 가 거절하면 '원래 볼 수 없던 폴더의 이름이 바뀐
    것'으로 읽어, 살아 있는 d0 을 묻지 않고 지웠다."""
    shut, f = _shut(scoped, monkeypatch, status), scoped.ids["F"]
    _rename(scoped, scoped.ids["d0.txt"], "d0.txt", f)
    _trash(scoped, f)
    _restore(scoped, f, "one")
    _rename(scoped, f, "F2", scoped.ids["G"] if how == "moved" else None)
    shut.add(f)
    for _ in range(runs):
        rep = scoped.run(**GRADE)
        assert "d0.txt" in _tree(scoped) and rep["deletes"]["ask"]
    shut.clear()
    for _ in range(3):
        scoped.run(**GRADE)
    assert ("G/F2/" if how == "moved" else "F2/") + "d0.txt" in _tree(scoped)
    assert not _trashed_here(scoped)
    _same(scoped)


@pytest.mark.parametrize("kw", [GRADE, HUMAN, {**HUMAN, "full": True}], ids=["auto", "human", "full"])
@pytest.mark.parametrize("when", ["same gap", "folder already out", "file already out", "unreadable once"])
@pytest.mark.parametrize("gone", ["each", "one"])
def test_restored_outside_the_synced_range(scoped, gone, when, kw):  # noqa: F811
    """동기화하지 않는 폴더에서 지웠다가 되살렸거나, 지웠다가 되살려 그리로 옮겼다. 삭제는 저마다, 되살림은
    폴더 하나로 오면 안의 것은 '지워졌다'가 마지막 소식이다. 살아 있는데 이 PC 의 사본을 휴지통에 보냈다."""
    before, box = _tree(scoped), scoped.ids["F"]
    if when == "file already out":
        box = scoped.drive.put("묶음", scoped.out, type_="folder")
        _rename(scoped, scoped.ids["d0.txt"], "d0.txt", box)
    elif when == "folder already out":
        _rename(scoped, box, "F", scoped.out)
    if "already" in when:
        scoped.run(**kw)
    _trash(scoped, box, one_event=gone == "one")
    _restore(scoped, box, "one")
    if "already" not in when:
        _rename(scoped, box, "F", scoped.out)
    if when == "unreadable once":
        scoped.drive.fail_list = {box}
    for _ in range(3):
        scoped.run(**kw)
        scoped.drive.fail_list = set()
        assert _tree(scoped) == before and not _trashed_here(scoped)


@pytest.mark.parametrize("kw", [GRADE, HUMAN, {**HUMAN, "full": True}], ids=["auto", "human", "full"])
@pytest.mark.parametrize("what", ["before it left", "outside", "with its folder", "nothing knows it", "no folder",
                                  "listing failed once", "meta failed once", "trash is a folder", "folder in the trash"])
def test_really_deleted_outside_the_synced_range(scoped, monkeypatch, what, kw):  # noqa: F811
    """거꾸로, 정말 지워진 것까지 밖에 살아 있다고 치면 이 PC 에 영영 남는다. 서버가 그것을, 또는 담은 폴더를
    '없다'(404)고 해도 지워진 것이다. 그때 한 번 못 물어봤으면 다음 실행이 다시 묻는다 — 소식은 한 번뿐이다.
    휴지통도 폴더라, 거기 든 것의 메타가 휴지통을 담은 폴더로 말하고 휴지통의 목록에 있을 수 있다."""
    fid, d = scoped.ids["F/f0.txt"], scoped.drive
    if what == "before it left":
        scoped.drive.web_trash(fid)
        _rename(scoped, scoped.ids["F"], "F", scoped.out)
    else:
        box = scoped.drive.put("묶음", scoped.out, type_="folder")
        _rename(scoped, fid, "f0.txt", box)
        scoped.run(**kw)
        assert _tree(scoped)["F/f0.txt"] == "F0"
        _trash(scoped, box if what in ("with its folder", "nothing knows it", "no folder", "folder in the trash")
               else fid)
        if what == "listing failed once":
            d.fail_list = {box}
        elif what == "meta failed once":
            d.fail_meta = {fid}
        elif "trash" in what:
            _trash_is_a_folder(d, monkeypatch, box if what == "folder in the trash" else fid)
        if what == "nothing knows it":
            del scoped.drive.nodes[fid]
        elif what == "no folder":
            kids = scoped.drive.iter_children

            def children(dr, pid, size=100):
                if pid == box:
                    raise DoorayApiError("없음", status=404)
                return kids(dr, pid, size)
            monkeypatch.setattr(scoped.drive, "iter_children", children)
    for n in range(3):
        scoped.run(**kw)
        if n == 0 and "once" in what:       # 모르는 동안에는 지우지 않는다
            assert not _trashed_here(scoped) and _meta("outside_told")
        d.fail_list, d.fail_meta = set(), set()
    assert _trashed_here(scoped) == ["f0.txt"] and "F/f1.txt" in _tree(scoped)
    assert not _meta("outside_told") and fid not in _ids("moved_out_remote")


def _meta(key: str):
    with Store(cfg.db_path("b")) as s:
        return json.loads(s.get_meta(key) or "null")


def _trash_is_a_folder(d, monkeypatch, *inside: str) -> None:
    """담은 폴더 없이 물으면 root 와 trash 가 온다(실측). 휴지통에 든 것의 메타와 휴지통의 목록은 짐작이다."""
    kids, meta = d.iter_children, d.get_file_meta

    def top(kind):
        return dataclasses.replace(d._rf(next(iter(d.nodes.values()))), id=kind, name=kind, sub_type=kind,
                                   parent_id="", type="folder")

    def children(dr, pid, size=100):
        if pid == "":
            yield from (top("root"), top("trash"))
        elif pid == "trash":
            yield from (dataclasses.replace(d._rf(d.nodes[i]), parent_id="trash") for i in inside)
        elif pid in inside:
            yield from (d._rf(n) for n in list(d.nodes.values()) if n["parent"] == pid)
        else:
            yield from kids(dr, pid, size)

    def get(dr, fid):
        rf = meta(dr, fid)
        return dataclasses.replace(rf, parent_id="trash", parent_path="/trash") if fid in inside else rf
    monkeypatch.setattr(d, "iter_children", children)
    monkeypatch.setattr(d, "get_file_meta", get)


@pytest.mark.parametrize("kw", [HUMAN, {**HUMAN, "full": True}], ids=["delta", "full"])
def test_many_deleted_outside_at_once(scoped, monkeypatch, kw):  # noqa: F811
    """한 실행이 물어볼 수 있는 것보다 많이 지워졌다 — 나머지의 사본이 영영 남았다."""
    names = [f"m{n}.txt" for n in range(6)]
    ids = [_new(scoped, n, _work(scoped), n.encode()) for n in names]
    scoped.run(**HUMAN)
    for fid, n in zip(ids, names, strict=True):
        _rename(scoped, fid, n, scoped.out)
    scoped.run(**GRADE)
    assert set(names) <= _tree(scoped).keys()
    monkeypatch.setattr(rm, "DEFAULT_PROBE_BUDGET", 3)
    monkeypatch.setattr(cli, "DEFAULT_PROBE_BUDGET", 3)
    for fid in ids:
        _trash(scoped, fid)
    for _ in range(4):
        scoped.run(**kw)
    assert sorted(_trashed_here(scoped)) == names and not _meta("outside_told")


def test_folder_outside_that_never_answers(scoped, monkeypatch):  # noqa: F811
    """영영 볼 수 없는 폴더면 언제까지나 묻지는 않는다. 사본은 그대로 둔다."""
    monkeypatch.setattr(rm, "REFUSED_RUNS", 2)
    fid, d = scoped.ids["F/f0.txt"], scoped.drive
    _rename(scoped, fid, "f0.txt", scoped.out)
    scoped.run(**GRADE)
    _trash(scoped, fid)
    d.fail_list = {scoped.out}
    asked = []
    for _ in range(4):
        d.listed.clear()
        scoped.run(**GRADE)
        asked.append(scoped.out in d.listed)
        assert "F/f0.txt" in _tree(scoped) and not _trashed_here(scoped)
    assert asked == [True, True, True, False] and fid in _ids("moved_out_remote")


@pytest.mark.parametrize("news", ["moved again", "came back"])
def test_told_then_heard_again(scoped, news):  # noqa: F811
    """확인하지 못해 적어 둔 뒤에 다시 소식이 왔다 — 옛 소식을 다시 들은 것으로 치지 않는다."""
    fid, d = scoped.ids["F/f0.txt"], scoped.drive
    _rename(scoped, fid, "f0.txt", scoped.out)
    scoped.run(**GRADE)
    _trash(scoped, fid)
    d.fail_meta = {fid}
    scoped.run(**GRADE)
    assert list(_meta("outside_told")) == [fid]
    d.fail_meta = set()
    d.web_restore(fid)
    _rename(scoped, fid, "f0.txt", scoped.out if news == "moved again" else scoped.ids["F"])
    d.fail_list = {scoped.out}
    for _ in range(3):
        scoped.run(**GRADE)
        assert "F/f0.txt" in _tree(scoped) and not _trashed_here(scoped)
    assert not _meta("outside_told") and (fid in _ids("moved_out_remote")) == (news == "moved again")


@both_paths
@pytest.mark.parametrize("gap", [False, True])
@pytest.mark.parametrize("renamed", ["", "P", "Q", "B"])
@pytest.mark.parametrize("status", [403, 500])
def test_holder_renamed_while_it_waits(scoped, monkeypatch, status, renamed, gap, path):  # noqa: F811
    """볼 수 없는 폴더 P/Q/B 로 옮긴 폴더가 기다리는 동안, 그 위쪽 폴더의 이름이 바뀌었고 B 는 밖으로 나갔다.
    적어 둔 옛 자리로는 B 와 함께 나간 줄 몰라, P 가 지워지자 살아 있는 파일을 묻지 않고 지웠다."""
    _path_of(scoped, monkeypatch, path)
    f = {"P": scoped.ids["F"]}
    f["Q"] = _new(scoped, "Q", f["P"])
    f["B"] = _new(scoped, "B", f["Q"])
    _new(scoped, "b.txt", f["B"], b"B")
    box = _new(scoped, "D", _work(scoped))
    _new(scoped, "in.txt", box, b"IN")
    scoped.run(**HUMAN)
    shut = _shut(scoped, monkeypatch, status)
    _rename(scoped, box, "D", f["B"])
    shut |= {f["B"], box}
    scoped.run(**GRADE)
    if renamed:
        _rename(scoped, f[renamed], renamed + "2")
        if not gap:
            scoped.run(**GRADE)
    _rename(scoped, f["B"], "B", scoped.out)
    scoped.run(**GRADE)
    _trash(scoped, f["P"])
    for kw in (GRADE, HUMAN, HUMAN):
        scoped.run(**kw)
    shut.clear()
    for _ in range(2):
        scoped.run(**HUMAN)
        assert "IN" in _tree(scoped).values() and "in.txt" not in _trashed_here(scoped)


@both_paths
@pytest.mark.parametrize("end", ["old folder deleted", "full"])
@pytest.mark.parametrize("first", ["bad name", "excluded", "in range"])
@pytest.mark.parametrize("status", [403, 404, 500])
def test_folder_it_waits_in_moves_twice(scoped, monkeypatch, status, first, end, path):  # noqa: F811
    """볼 수 없는 폴더 B 로 옮긴 파일이 기다리는데, B 가 이 PC 가 받지 않는 데로 갔다가 다시 밖으로 나갔다. 그
    중간 자리는 기록에 없어 따라가지 못했고, 옛 폴더가 지워지자(또는 --full 에) 살아 있는 파일을 지웠다."""
    _exclude("X/")
    x, bad = _new(scoped, "X", _work(scoped)), _new(scoped, "bad?", _work(scoped))
    b = _new(scoped, "B", scoped.ids["G"])
    _new(scoped, "b.txt", b, b"B")
    scoped.run(**HUMAN)
    shut, fid = _shut(scoped, monkeypatch, status), scoped.ids["F/f0.txt"]
    _path_of(scoped, monkeypatch, path)
    _rename(scoped, fid, "f0.txt", b)
    _rename(scoped, b, "B", {"bad name": bad, "excluded": x}.get(first, _work(scoped)))
    shut.add(b)
    scoped.run(**GRADE)
    _rename(scoped, b, "B", scoped.out)
    for _ in range(2):
        scoped.run(**GRADE)
    if end != "full":
        _trash(scoped, scoped.ids["F"])
    for _ in range(2):
        scoped.run(**HUMAN, full=end == "full")
        assert "F/f0.txt" in _tree(scoped) and "f0.txt" not in _trashed_here(scoped)


@pytest.mark.parametrize("last", [False, True])
@pytest.mark.parametrize("before", [False, True])
def test_ordinary_deletions_beside_a_folder_this_pc_may_not_see(scoped, monkeypatch, before, last):  # noqa: F811
    """안의 것을 지우면 담고 있던 폴더의 소식도 온다(실측). 볼 권한이 없는 하위 폴더가 있으면 그 옆에서 지운
    것을 하나하나 전부 물었다. 갑자기 볼 수 없게 됐을 때 한 번만 묻는다."""
    f, shut = scoped.ids["F"], _shut(scoped, monkeypatch)
    q, old = _new(scoped, "Q", f), [_new(scoped, f"x{n}", f) for n in range(3)]
    files = [_new(scoped, "x.txt", fid, fid.encode()) for fid in old]
    if before:
        _new(scoped, "q.txt", q, b"Q")
    else:
        shut.add(q)
    scoped.run(**HUMAN)
    shut.add(q)
    for n, (box, fid) in enumerate(zip(old, files, strict=True)):
        scoped.drive.trashed |= {box, fid}
        for x, what in ((fid, "deleted"), *([(box, "deleted")] if last else []), (f, "updated"),
                        *([] if last else [(box, "deleted")])):
            scoped.drive._event(x, what)
        asks = scoped.run(**HUMAN)["deletes"].get("ask", False)
        assert asks == (before and n == 0) == (f"F/x{n}/x.txt" in _tree(scoped))
        if asks:
            _yes(scoped)
        assert f"F/x{n}/x.txt" not in _tree(scoped)


@pytest.mark.parametrize("gone", ["each", "one"])
@pytest.mark.parametrize("dest", ["out", "excluded", "bad name", "in range"])
@pytest.mark.parametrize("what", ["file", "folder"])
@pytest.mark.parametrize("status", [403, 404])
def test_folder_holding_what_waits_left_before_its_parent_went(  # noqa: F811
        scoped, monkeypatch, status, what, dest, gone):
    """볼 수 없는 하위 폴더 F/Q 로 옮긴 것이 기다리는 동안, Q 는 다른 데로 가고 F 가 지워졌다. 적어 둔 옛 자리만
    보고 F 와 함께 지워졌다고 읽어, Q 안에 살아 있는 것을 이 PC 에서 지웠다."""
    q, shut = _with_subfolders(scoped, "Q")["Q"], _shut(scoped, monkeypatch, status)
    name, fid = "d0.txt", scoped.ids["d0.txt"]
    if what == "folder":
        fid = _new(scoped, "D", _work(scoped))
        _new(scoped, "in.txt", fid, b"IN")
        scoped.run(**HUMAN)
        name = "D/in.txt"
    if dest == "excluded":
        _exclude("G/")
        scoped.run(**HUMAN)
    _rename(scoped, fid, name.partition("/")[0], q)
    scoped.drive._event(q, "updated")
    shut.add(q)
    for _ in range(2):
        scoped.run(**GRADE)
        assert name in _tree(scoped)
    to = {"out": scoped.out, "excluded": scoped.ids["G"]}.get(dest, _work(scoped))
    _rename(scoped, q, "Q?" if dest == "bad name" else "Q", to)
    _trash(scoped, scoped.ids["F"], one_event=gone == "one")
    for kw in (GRADE, GRADE, HUMAN, HUMAN):
        scoped.run(**kw)
        assert name in _tree(scoped) and "d0.txt" not in _trashed_here(scoped)
    if dest == "in range":
        shut.clear()
        for _ in range(3):
            scoped.run(**HUMAN)
        assert "Q/" + name in _tree(scoped) and name not in _tree(scoped)
        _same(scoped)


@both_paths
@pytest.mark.parametrize("gap", [0, 1])
@each_or_one
def test_restored_inside_a_folder_that_was_renamed(scoped, monkeypatch, gone, back, gap, path):  # noqa: F811
    """d0 을 F/Q 로 옮기고 Q 를 지웠다가 되살린 뒤 F 의 이름을 바꿨다. Q 는 볼 권한이 없다. 바깥 폴더의 소식만
    보고 '이름이 바뀐 것'이라 치면 Q 가 되살아난 것을 놓친다."""
    _path_of(scoped, monkeypatch, path)
    q, shut = _with_subfolders(scoped, "Q")["Q"], _shut(scoped, monkeypatch)
    _rename(scoped, scoped.ids["d0.txt"], "d0.txt", q)
    _trash(scoped, q, one_event=gone == "one")
    if gap:
        scoped.run(**ONE_BY_ONE)
    _restore(scoped, q, back)
    _rename(scoped, scoped.ids["F"], "F2")
    shut.add(q)
    for _ in range(3):
        scoped.run(**GRADE)
        assert "d0.txt" in _tree(scoped) and not _trashed_here(scoped)
    shut.clear()
    for _ in range(3):
        scoped.run(**GRADE)
    assert _tree(scoped)["F2/Q/d0.txt"] == "D0" and "d0.txt" not in _tree(scoped)
    _same(scoped)


@both_paths
@pytest.mark.parametrize("runs", [(False,), (True,), (False, False, False), (False, True, False)])
def test_restored_folder_this_pc_never_saw(scoped, monkeypatch, runs, path):  # noqa: F811
    """d0 을 새 폴더에 넣고 그 폴더를 지웠다 — 이 PC 는 그 폴더를 본 적이 없다. 뒤에 되살렸는데 볼 권한이 없다."""
    _path_of(scoped, monkeypatch, path)
    shut, new = _shut(scoped, monkeypatch), _new(scoped, "N", _work(scoped))
    _rename(scoped, scoped.ids["d0.txt"], "d0.txt", new)
    _trash(scoped, new)
    for full in runs:
        scoped.run(**{**ONE_BY_ONE, "full": full})
    _restore(scoped, new, "one")
    shut.add(new)
    for _ in range(3):
        scoped.run(**GRADE)
        assert "d0.txt" in _tree(scoped) and not _trashed_here(scoped)
    # 되살아난 폴더로는 더 적어 두지 않는다 — 어느 폴더를 기다리는지는 짝이 말한다
    assert new not in _ids("gone_folders") and _ids("maybe_in")
    shut.clear()
    for _ in range(3):
        scoped.run(**GRADE)
    assert _tree(scoped)["N/d0.txt"] == "D0" and "d0.txt" not in _tree(scoped)
    assert not _ids("gone_folders") and not _ids("maybe_in")
    _same(scoped)


@pytest.mark.parametrize("status", [500, 403])
def test_yes_does_not_cover_what_was_restored_later(scoped, monkeypatch, status):  # noqa: F811
    """목록을 보고 '예' 라고 한 뒤에, 그 파일이 들어 있을 수 있는 폴더를 웹에서 되살렸다. 그 '예' 는 그것을 모르고
    한 답이다."""
    shut = _shut(scoped, monkeypatch, status)
    _rename(scoped, scoped.ids["d0.txt"], "d0.txt", scoped.ids["F"])
    _trash(scoped, scoped.ids["F"])
    scoped.run(**ONE_BY_ONE)
    items = [i for i in _shown(scoped) if i["path"] == "d0.txt"]
    assert len(items) == 1
    _restore(scoped, scoped.ids["F"], "one")
    shut.add(scoped.ids["F"])
    _yes(scoped, items)
    assert "d0.txt" in _tree(scoped) and not _trashed_here(scoped)
    shut.clear()
    for _ in range(3):
        scoped.run(**GRADE)
    assert "F/d0.txt" in _tree(scoped) and not _trashed_here(scoped)
    _same(scoped)


def test_the_question_does_not_go_away(env, monkeypatch):  # noqa: F811
    """창이 웹에서 지운 8건을 묻고 있는데 못 읽는 새 폴더의 소식이 왔다. 질문이 사라지고 y 를 눌러도 아무 말이
    없었다."""
    from dooray_sync.auto import runner
    lp = _Loop(env, monkeypatch)
    eight = [f"d{i}.txt" for i in range(8)]
    for n in eight:
        env.drive.web_trash(env.ids[n])
    lp.cycle()
    assert runner._delete_hold(lp.st, "b")["count"] == 8
    env.drive.fail_list.add(_new(env, "N", "root"))
    lp.cycle(2)
    assert runner._delete_hold(lp.st, "b")["count"] == 8 and env.there(*eight) == eight
    lp.press_y()
    assert not env.there(*eight) and not runner._delete_hold(lp.st, "b")


def test_edit_waits_only_so_long(scoped, monkeypatch):  # noqa: F811
    """확인을 기다리는 파일을 여기서 고쳤다. 되살아나 있을 수 있어 새 문서로 올리지 않는데, 폴더를 영영 못 읽으면
    고친 것도 영영 올라가지 않았다."""
    monkeypatch.setattr(rm, "REFUSED_RUNS", 3)
    _unreadable(scoped, monkeypatch, 500, "new")
    (scoped.root / "d0.txt").write_bytes(b"MY EDIT")
    _can_write(scoped)
    for _ in range(3):
        scoped.run(**GRADE)
        assert not _docs(scoped, "MY EDIT")
    scoped.run(**GRADE)
    assert _docs(scoped, "MY EDIT") == ["WORK/d0.txt"] and _tree(scoped)["d0.txt"] == "MY EDIT"


def _with_subfolders(e, *names: str, at: str = "F") -> dict[str, str]:
    """그 폴더에 하위 폴더를 만들고 파일을 하나씩 넣는다."""
    out = {}
    for n in names:
        out[n] = _new(e, n, e.ids[at])
        _new(e, f"{n}.txt".lower(), out[n], n.encode())
    e.run(**HUMAN)
    return out


@both_paths
@pytest.mark.parametrize("edited", [False, True])
@pytest.mark.parametrize("status", [403, 404, 500])
@each_or_one
def test_unreadable_subfolder_does_not_hide_its_neighbours(
        scoped, monkeypatch, gone, back, status, edited, path):  # noqa: F811
    """F/Q 를 볼 수 없고 F/Z 는 볼 수 있다. d0 을 F/Z 로 옮기고 F 를 지웠다가 되살렸다. 목록을 Q 에서 멈춰 d0 이
    살아 있는 것을 못 보고 이 PC 에서 지웠다 — 고쳤으면 새 문서로 올렸다."""
    _path_of(scoped, monkeypatch, path)
    subs, text = _with_subfolders(scoped, "Q", "Z"), "D0"
    shut = _shut(scoped, monkeypatch, status)
    if edited:
        text = "MY EDIT"
        (scoped.root / "d0.txt").write_bytes(b"MY EDIT")
        _can_write(scoped)
    _rename(scoped, scoped.ids["d0.txt"], "d0.txt", subs["Z"])
    _trash(scoped, scoped.ids["F"], one_event=gone == "one")
    _restore(scoped, scoped.ids["F"], back)
    shut.add(subs["Q"])
    for _ in range(3):
        scoped.run(**GRADE)
        assert not _trashed_here(scoped)
    assert _tree(scoped)["F/Z/d0.txt"] == text and "d0.txt" not in _tree(scoped)
    assert scoped.drive.nodes[scoped.ids["d0.txt"]]["content"] == text.encode()
    assert len(_docs(scoped, "MY EDIT")) == edited


@both_paths
@pytest.mark.parametrize("status", [403, 404, 500])
@each_or_one
def test_restored_inside_a_subfolder_this_pc_may_not_see(scoped, monkeypatch, gone, back, status, path):  # noqa: F811
    """d0 을 F/Q 로 옮기고 F 를 지웠다가 되살렸는데 F 는 볼 수 있고 F/Q 는 볼 수 없다. F 를 읽었으니 d0 은 지워진
    것이라고 치지 않는다 — 묻는다."""
    _path_of(scoped, monkeypatch, path)
    subs = _with_subfolders(scoped, "Q")
    shut = _shut(scoped, monkeypatch, status)
    _rename(scoped, scoped.ids["d0.txt"], "d0.txt", subs["Q"])
    _trash(scoped, scoped.ids["F"], one_event=gone == "one")
    _restore(scoped, scoped.ids["F"], back)
    shut.add(subs["Q"])
    for _ in range(3):
        scoped.run(**GRADE)
        assert "d0.txt" in _tree(scoped) and not _trashed_here(scoped)
    shut.clear()
    for _ in range(3):
        scoped.run(**GRADE)
    assert _tree(scoped)["F/Q/d0.txt"] == "D0" and "d0.txt" not in _tree(scoped)
    _same(scoped)


@pytest.mark.parametrize("status", [403, 500])
def test_readable_part_of_a_new_folder_arrives(scoped, monkeypatch, status):  # noqa: F811
    """볼 수 없는 하위 폴더 하나 때문에, 새로 온 폴더의 나머지가 영영 오지 않았다. 볼 수 있게 되면 그것도 온다."""
    shut, top = _shut(scoped, monkeypatch, status), _new(scoped, "T", scoped.out)
    kids = {n: _new(scoped, n, top) for n in ("Q", "Z")}
    deep = _new(scoped, "Y", kids["Z"])
    for n, up in (("q", kids["Q"]), ("z", kids["Z"]), ("y", deep), ("t", top)):
        _new(scoped, f"{n}.txt", up, n.encode())
    scoped.run(**GRADE)
    _rename(scoped, top, "T", _work(scoped))
    shut.add(kids["Q"])
    for _ in range(2):
        scoped.run(**GRADE)
    here = _tree(scoped)
    assert {k for k in here if k.startswith("T/")} == {"T/Z/z.txt", "T/Z/Y/y.txt", "T/t.txt"}
    shut.clear()
    scoped.run(**GRADE)
    assert _tree(scoped)["T/Q/q.txt"] == "q"
    _same(scoped)


def test_gives_up_when_the_server_stops_answering(scoped, monkeypatch):  # noqa: F811
    """하위 폴더가 많은 폴더의 목록이 잇달아 실패한다. 하나하나 끝까지 기다리면 한 번의 장애에 몇 시간이 걸린다."""
    top = _new(scoped, "T", scoped.out)
    many = {_new(scoped, f"s{i}", top) for i in range(30)}
    scoped.run(**GRADE)
    _rename(scoped, top, "T", _work(scoped))
    scoped.drive.fail_list |= many
    for _ in range(2):
        scoped.drive.listed.clear()
        scoped.run(**GRADE)
        assert len([x for x in scoped.drive.listed if x in many]) <= 2 * rm.GIVE_UP_AFTER
    scoped.drive.fail_list.clear()
    scoped.run(**GRADE)
    assert all((scoped.root / "T" / f"s{i}").is_dir() for i in range(30))


@both_paths
@pytest.mark.parametrize("status", [403, 404])
@pytest.mark.parametrize("runs", [1, 3])
@pytest.mark.parametrize("edited", [False, True])
def test_refused_for_a_while_after_the_restore(scoped, monkeypatch, edited, runs, status, path):  # noqa: F811
    """d0 을 F 로 옮기고 F 를 지웠다가 되살린 것이 모두 두 실행 사이의 일이고, F 의 목록이 몇 번 거절됐다. 둘째
    실행이 d0 을 이 PC 에서 지웠다."""
    _path_of(scoped, monkeypatch, path)
    shut, text = _shut(scoped, monkeypatch, status), "D0"
    if edited:
        text = "MY EDIT"
        (scoped.root / "d0.txt").write_bytes(b"MY EDIT")
        _can_write(scoped)
    _rename(scoped, scoped.ids["d0.txt"], "d0.txt", scoped.ids["F"])
    _trash(scoped, scoped.ids["F"])
    _restore(scoped, scoped.ids["F"], "one")
    shut.add(scoped.ids["F"])
    for _ in range(runs):
        scoped.run(**GRADE)
        assert _tree(scoped)["d0.txt"] == text and not _trashed_here(scoped)
        assert not _docs(scoped, "MY EDIT")
    shut.clear()
    for _ in range(3):
        scoped.run(**GRADE)
    assert _tree(scoped)["F/d0.txt"] == text and not _trashed_here(scoped)
    assert len(_docs(scoped, "MY EDIT")) == edited
    _same(scoped)


@both_paths
@pytest.mark.parametrize("own", [False, True])
@pytest.mark.parametrize("edited", [False, True])
@pytest.mark.parametrize("runs", [0, 2])
def test_full_pass_remembers_what_may_be_alive(scoped, monkeypatch, runs, edited, own, path):  # noqa: F811
    """d0 이 든 F 를 되살린 뒤 동기화 범위 밖으로 옮겼다. 평소의 실행은 d0 을 그대로 두었는데 전체 순회(사람이
    시킨 것이든 스스로 한 것이든)가 묻지 않고 지웠다 — 두레이에는 살아 있다."""
    _path_of(scoped, monkeypatch, path)
    shut, text = _shut(scoped, monkeypatch, 500), "D0"
    if edited:
        text = "MY EDIT"
        (scoped.root / "d0.txt").write_bytes(b"MY EDIT")
        _can_write(scoped)
    _rename(scoped, scoped.ids["d0.txt"], "d0.txt", scoped.ids["F"])
    _trash(scoped, scoped.ids["F"])
    _restore(scoped, scoped.ids["F"], "one")
    shut.add(scoped.ids["F"])
    scoped.run(**GRADE)
    shut.clear()
    _rename(scoped, scoped.ids["F"], "F", scoped.out)
    for _ in range(runs):
        scoped.run(**GRADE)
    if own:
        with Store(cfg.db_path("b")) as st:
            st.set_meta(META_RECHECK_FULL, "1")
    for kw in (GRADE if own else {**HUMAN, "full": True}, GRADE, {**HUMAN, "full": True}):
        scoped.run(**kw)
        assert _tree(scoped)["d0.txt"] == text and not _trashed_here(scoped)
        # 밖으로 간 것의 사본을 고쳤으면 새 문서다 — 원본은 그대로 있다
        assert _remote(scoped)["보관/F/d0.txt"] == "D0" and len(_docs(scoped, "MY EDIT")) <= edited


def test_found_in_an_excluded_folder(scoped, monkeypatch):  # noqa: F811
    """기다리던 것이 이 PC 가 받지 않는 폴더에 살아 있었다. 실행마다 그 폴더를 통째로 다시 읽으면서, 삭제도 영영
    끝나지 않았다."""
    _exclude("X/")
    top = _new(scoped, "X", _work(scoped))
    deep = [_new(scoped, f"s{i}", top) for i in range(12)]
    scoped.run(**GRADE)
    _rename(scoped, scoped.ids["d0.txt"], "d0.txt", deep[-1])
    _trash(scoped, top)
    _restore(scoped, top, "one")
    scoped.drive.fail_list.add(top)
    scoped.run(**GRADE)
    assert "d0.txt" in _tree(scoped)
    scoped.drive.fail_list.clear()
    scoped.run(**GRADE)
    for _ in range(2):
        scoped.drive.listed.clear()
        rep = scoped.run(**GRADE)
        assert not set(scoped.drive.listed) & {top, *deep}
        assert rep["deletes"]["open"] == 0 and not rep["deletes"].get("ask")
    assert "d0.txt" in _tree(scoped) and not _trashed_here(scoped)


@pytest.mark.parametrize("held", ["over", "no"])
@pytest.mark.parametrize("act", ["name", "move", "subfolder", "swap", "whole", "whole but one"])
@each_or_one
def test_renamed_here_after_the_restore(scoped, monkeypatch, gone, back, act, held):  # noqa: F811
    """지울 것으로 미뤄 둔 F 를 웹에서 되살렸고, 다음 실행 전에 이 PC 에서 그 안의 것의 이름을 바꿨다. 치운 것으로
    읽어 옛 이름을 다시 받고 새 이름은 새 문서로 올렸다 — 같은 문서가 둘이 됐다. 0.3.7 은 이름을 바꿨다."""
    _with_subfolders(scoped, "U")
    before = sorted(_remote(scoped).values())
    _trash(scoped, scoped.ids["F"], one_event=gone == "one")
    scoped.run(**(GRADE if held == "over" else ONE_BY_ONE))
    assert "F/f0.txt" in _tree(scoped)
    _restore(scoped, scoped.ids["F"], back)
    f = scoped.root / "F"
    _can_write(scoped)
    if act == "name":
        (f / "f0.txt").rename(f / "f0 최종.txt")
    elif act == "move":
        (f / "f0.txt").rename(scoped.root / "G" / "f0.txt")
    elif act == "subfolder":
        (f / "U").rename(f / "U2")
    elif act.startswith("whole"):
        f.rename(scoped.root / "F 최종")
        if act != "whole":                  # 이름을 바꾼 폴더에서 하나만 치웠다
            os.remove(scoped.root / "F 최종" / "f1.txt")
    else:                                   # 하나는 옮기고, 같은 크기의 다른 하나는 치웠다
        (f / "f0.txt").rename(f / "f0 최종.txt")
        os.remove(f / "f1.txt")
    for _ in range(4):
        scoped.run(**HUMAN)
    assert sorted(_remote(scoped).values()) == before
    here = _tree(scoped)
    assert ("F/f0.txt" in here) == (act == "subfolder") and "F/U/u.txt" not in here or act != "subfolder"
    if act.startswith("whole"):
        assert {"F 최종/f0.txt", "F 최종/U/u.txt"} <= here.keys() and "F/f0.txt" not in here
        assert ("F/f1.txt" in here) == (act != "whole")
        # 다 옮겼으면 폴더도 옮긴 것이다 — 빈 F 를 다시 만들지 않는다
        assert (scoped.root / "F").exists() == (act != "whole")
    if act in ("swap", "whole but one"):
        assert here["F/f1.txt"] == "F1"     # 치운 것은 다시 받는다 — 원본을 지우라는 뜻이 아니다
    _same(scoped)


@pytest.mark.parametrize("new", ["two copies", "one copy", "empty", "all but one", "everywhere", "form copies",
                                 "form and same size", "whole twice", "whole and part", "only empties"])
@each_or_one
def test_cleared_here_then_restored_on_the_web(scoped, monkeypatch, gone, back, new):  # noqa: F811
    """지울 것으로 미뤄 둔 F 를 사람이 직접 치웠고, 그 뒤 동료가 웹에서 되살렸다. F 에 있던 양식과 내용이 같은 새
    파일이 다른 폴더에 있다는 것만으로 '이름을 바꿨다'고 읽어, 되살린 원본을 묻지도 않고 휴지통에 보냈다."""
    f = scoped.root / "F"
    for name, text in (("빈1.txt", b""), ("빈2.txt", b"")):
        _new(scoped, name, scoped.ids["F"], text)
    kept = {"form": {"f0.txt"}, "only": {"빈1.txt", "빈2.txt"}}.get(new.split()[0])
    if kept:                            # F 에는 양식 하나뿐이다(빈 파일뿐이다) — 그것을 두 폴더에 베껴 두었다
        extra = [i for i, n in scoped.drive.nodes.items()
                 if n["parent"] == scoped.ids["F"] and n["name"] not in kept]
        for i in extra:
            scoped.drive.web_trash(i)
    scoped.run(**HUMAN)
    if kept:
        for i in extra:                 # 휴지통에서도 비웠다 — F 를 되살려도 돌아오지 않는다
            del scoped.drive.nodes[i]
        scoped.drive.trashed.clear()
    inside = {p.name: p.read_bytes() for p in f.iterdir() if p.is_file()}
    assert (kept == inside.keys()) if kept else {"f0.txt", "f1.txt", "빈1.txt"} <= inside.keys()
    _trash(scoped, scoped.ids["F"], one_event=gone == "one")
    scoped.run(**ONE_BY_ONE)
    _can_write(scoped)
    # 통째로 두 군데 베꼈으면 옮긴 것이 아니다. 빈 파일만으로는 알 수 없다(__init__.py 뿐인 새 묶음)
    for to in {"whole twice": ["묶음1", "묶음2"], "whole and part": ["묶음1", "묶음2"],
               "only empties": ["묶음1"]}.get(new, []):
        shutil.copytree(f, scoped.root / to)
        (scoped.root / to / "새것.txt").write_text(to * 9, encoding="utf-8")
        if new == "whole and part" and to == "묶음2":
            (scoped.root / to / "f1.txt").unlink()
    shutil.rmtree(f)
    copies = {"two copies": ["f0.txt"] * 2, "form copies": ["f0.txt"] * 2, "one copy": ["f0.txt"],
              "form and same size": ["f0.txt", "다른 것"],      # 크기가 같은 새 파일이 또 있으면 짝짓지 못한다
              "empty": ["빈1.txt", "빈2.txt"], "all but one": sorted(inside)[:len(inside) // 2],
              "everywhere": sorted(inside)}.get(new, [])
    for n, name in enumerate(copies):
        (scoped.root / "G" / f"새 {n}.txt").write_bytes(inside.get(name, b"ZZ"))
        if new == "everywhere":                     # 두레이에도 이미 있는 파일은 옮겨 간 자리가 아니다
            _new(scoped, f"새 {n}.txt", scoped.ids["G"], inside[name])
    _restore(scoped, scoped.ids["F"], back)
    for _ in range(3):
        scoped.run(**GRADE)
        assert not scoped.drive.trashed
    here = _tree(scoped)
    assert {k.removeprefix("F/") for k in here if k.startswith("F/")} == inside.keys()
    assert sum(k.startswith("G/새 ") for k in here) == len(copies)
    _same(scoped)


@pytest.mark.parametrize("back", ["each", "one"])
@pytest.mark.parametrize("act", ["cleared", "renamed"])
def test_only_one_file_of_the_folder_came_back(scoped, act, back):  # noqa: F811
    """동료가 F 와 그 안의 양식 하나만 되살렸다. 되살아난 것만 세면 '하나 가운데 하나'라, F 를 치우고 그 양식
    하나를 다른 폴더에 둔 것까지 이름을 바꾼 것으로 읽었다. 정말 바꾼 것은 여전히 바꾼 것이다."""
    d, f = scoped.drive, scoped.root / "F"
    form = _new(scoped, "양식.txt", scoped.ids["F"], b"THE FORM")
    scoped.run(**HUMAN)
    held = {p.name for p in f.iterdir() if p.is_file()}
    _trash(scoped, scoped.ids["F"])
    scoped.run(**ONE_BY_ONE)
    _can_write(scoped)
    if act == "renamed":
        f.rename(scoped.root / "H")
    else:
        shutil.rmtree(f)
        (scoped.root / "G" / "새 양식.txt").write_bytes(b"THE FORM")
    for i in (scoped.ids["F"], form):
        d.trashed.discard(i)
        if back == "each" or i == scoped.ids["F"]:
            d._event(i, "updated")
    gone = set(d.trashed)
    for _ in range(3):
        scoped.run(**HUMAN)
        assert act == "renamed" or d.trashed == gone
    here = _tree(scoped)
    if act == "renamed":
        assert {k for k in here if k[:2] in ("F/", "H/")} == {f"H/{n}" for n in held}
    else:
        assert {k for k in here if k.startswith("F/")} == {"F/양식.txt"} and here["G/새 양식.txt"] == "THE FORM"
    _same(scoped)


@pytest.mark.parametrize("what", ["empty", "another removed"])
def test_one_file_cleared_here_then_restored(scoped, what):  # noqa: F811
    """파일 하나를 치웠고 웹에서 되살아났다. 같은 내용의 새 파일이 하나 있어도, 빈 파일이거나 크기가 같은 다른
    것을 함께 지웠으면 어느 것이 옮긴 것인지 모른다 — 되살린 원본을 옮기지도 휴지통에 보내지도 않는다."""
    d, name, text = scoped.drive, "f0.txt", b"F0"
    fid = scoped.ids["F/f0.txt"]
    if what == "empty":
        name, text = "빈.txt", b""
        fid = _new(scoped, name, scoped.ids["F"], text)
        scoped.run(**HUMAN)
    _trash(scoped, fid)
    scoped.run(**ONE_BY_ONE)
    _can_write(scoped)
    os.remove(scoped.root / "F" / name)
    (scoped.root / "G" / "새것.txt").write_bytes(text)
    if what != "empty":
        os.remove(scoped.root / "F" / "f2.txt")
    _restore(scoped, fid, "each")
    for _ in range(3):
        scoped.run(**HUMAN)
        assert d.trashed == (set() if what == "empty" else {scoped.ids["F/f2.txt"]})
    here = _tree(scoped)
    assert here["F/" + name] == here["G/새것.txt"] == text.decode()
    assert ("F/f2.txt" in here) == (what == "empty")
    assert d.nodes[fid]["parent"] == scoped.ids["F"]
    _same(scoped)


def test_new_file_held_open_while_a_restored_one_is_missing(scoped):  # noqa: F811
    """되살아난 것이 이 PC 에 없으면 같은 크기의 새 파일을 읽어 본다. 그 파일을 다른 프로그램이 배타적으로 열어
    두었어도 실행이 거기서 죽지 않고, 되살린 원본은 그대로다."""
    _trash(scoped, scoped.ids["F/f0.txt"])
    scoped.run(**ONE_BY_ONE)
    _can_write(scoped)
    os.remove(scoped.root / "F" / "f0.txt")
    held = scoped.root / "G" / "작성 중.txt"
    held.write_bytes(b"ZZ")
    _restore(scoped, scoped.ids["F/f0.txt"], "each")
    with _locked(held):
        scoped.run(**HUMAN)
    for _ in range(2):
        scoped.run(**HUMAN)
        assert not scoped.drive.trashed
    here = _tree(scoped)
    assert here["F/f0.txt"] == "F0" and here["G/작성 중.txt"] == "ZZ"
    _same(scoped)


@pytest.mark.parametrize("status", [403, 404])
@pytest.mark.parametrize("edited", [False, True])
@pytest.mark.parametrize("again", [False, True])
@pytest.mark.parametrize("what", ["file", "folder"])
def test_moved_into_a_folder_this_pc_may_not_see(scoped, monkeypatch, what, again, edited, status):  # noqa: F811
    """F/f0 을 볼 권한이 없는 새 폴더로 옮기고 F 를 지웠다(다시 만들기도 했다). 첫 실행은 자리를 모른다고 두었는데,
    둘째 실행이 잊고 F 와 함께 이 PC 의 휴지통에 보냈다. 고쳤으면 새 문서로 올렸다."""
    f, gone = scoped.ids["F"], "f0.txt"
    fid, at, text = scoped.ids["F/f0.txt"], "F/f0.txt", "F0"
    if what == "folder":
        gone = "U"
        fid, at, text = _new(scoped, "U", f), "F/U/u.txt", "UU"
        _new(scoped, "u.txt", fid, b"UU")
        scoped.run(**HUMAN)
    shut = _shut(scoped, monkeypatch, status)
    if edited:
        text = "MY EDIT"
        (scoped.root / at).write_bytes(b"MY EDIT")
        _can_write(scoped)
    host = _new(scoped, "N", _work(scoped))
    _rename(scoped, fid, gone, host)
    _trash(scoped, f)
    if again:
        _new(scoped, "새것.txt", _new(scoped, "F", _work(scoped)), b"NEW")
    shut.add(host)
    for _ in range(5):
        scoped.run(**GRADE)
        assert _tree(scoped)[at] == text and _docs(scoped, "MY EDIT") == []
    shut.clear()
    for _ in range(4):
        scoped.run(**HUMAN)
    assert _tree(scoped)["N/" + at.partition("/")[2]] == text and at not in _tree(scoped)
    assert scoped.ids["F/f1.txt"] in scoped.drive.trashed and "F/f1.txt" not in _tree(scoped)
    _same(scoped)


def _new_folder_left_for_later(e) -> str:
    """F 를 F2 로 바꾸고 F 를 새로 만들었다 — 이번 실행은 이름만 바꾸고 새 F 는 다음으로 미룬다."""
    _rename(e, e.ids["F"], "F2")
    again = _new(e, "F", _work(e))
    _new(e, "새것.txt", again, b"NEW")
    e.run(**GRADE)
    assert [x for x in _ids("left_behind_remote") if x[0] == again]
    return again


def test_refused_once(scoped, monkeypatch):  # noqa: F811
    """새 폴더를 다음 실행으로 미뤘는데 그 실행에서 한 번 거절되자 영영 오지 않았다."""
    _new_folder_left_for_later(scoped)
    shut = _shut(scoped, monkeypatch)
    shut.add(_work(scoped))
    scoped.run(**GRADE)
    shut.clear()
    for _ in range(2):
        scoped.run(**GRADE)
    assert _tree(scoped)["F/새것.txt"] == "NEW" and not _ids("refusals")
    _same(scoped)


def test_refused_for_ever(scoped, monkeypatch):  # noqa: F811
    """볼 수 없는 새것은 하루쯤 뒤에 놓는다. 그동안에도 하나하나 다시 묻지 않는다."""
    monkeypatch.setattr(rm, "REFUSED_RUNS", 3)
    again = _new_folder_left_for_later(scoped)
    shut = _shut(scoped, monkeypatch)
    shut.add(_work(scoped))
    scoped.run(**GRADE)
    assert again in scoped.drive.asked
    scoped.drive.asked.clear()
    for _ in range(2):
        scoped.run(**GRADE)
        assert _ids("left_behind_remote")
    scoped.run(**GRADE)
    assert not _ids("left_behind_remote") and again not in scoped.drive.asked
    assert "F2/f0.txt" in _tree(scoped)


def test_deleted_again_while_it_could_not_be_read(scoped, monkeypatch):  # noqa: F811
    """되살린 폴더를 못 읽어 기다리던 것이, 그 폴더가 다시 지워지면 함께 지워진 것이다 — 영영 남기지 않는다."""
    shut = _shut(scoped, monkeypatch, 500)
    _rename(scoped, scoped.ids["d0.txt"], "d0.txt", scoped.ids["F"])
    _trash(scoped, scoped.ids["F"], one_event=True)
    scoped.run(**ONE_BY_ONE)
    _restore(scoped, scoped.ids["F"], "one")
    shut.add(scoped.ids["F"])
    for _ in range(2):
        scoped.run(**GRADE)
    assert "d0.txt" in _tree(scoped)
    _trash(scoped, scoped.ids["F"], one_event=True)
    for _ in range(3):
        scoped.run(**HUMAN)
    assert "d0.txt" not in _tree(scoped) and not os.path.exists(scoped.root / "F")
    _same(scoped)


@both_paths
@pytest.mark.parametrize("status", [403, 500])
@pytest.mark.parametrize("shuts", ["once", "always"])
def test_folder_and_the_one_inside_it_both_made_again(scoped, monkeypatch, status, shuts, path):  # noqa: F811
    """웹에서 F 와 그 안의 U 를 새 폴더로 갈아 끼웠다(안의 것은 그대로 옮겼다). 새 F 를 못 읽으면 그 안의
    U 가 어디 있는지 모르지만, u.txt 가 새 U 에 살아 있는 것은 봤다 — 옛 U 와 함께 휴지통에 보내면 안 된다."""
    u = _new(scoped, "U", scoped.ids["F"])
    mid = _new(scoped, "M", scoped.ids["F"])
    _rename(scoped, u, "U", mid)
    doc = _new(scoped, "u.txt", u, b"U")
    scoped.run(**HUMAN)
    _path_of(scoped, monkeypatch, path)
    d, old = scoped.drive, scoped.ids["F"]
    again = _new(scoped, "F2", _work(scoped))
    for n in list(d.alive(old)):
        _rename(scoped, n["id"], n["name"], again)
    _trash(scoped, old)
    _rename(scoped, again, "F")
    inner = _new(scoped, "U2", mid)
    _rename(scoped, doc, "u.txt", inner)
    _trash(scoped, u)
    _rename(scoped, inner, "U")
    shut = _shut(scoped, monkeypatch, status)
    shut.add(again)
    scoped.run(**HUMAN)
    assert _trashed_here(scoped) == [] and _tree(scoped)["F/M/U/u.txt"] == "U"
    if shuts == "always":
        for _ in range(3):
            scoped.run(**HUMAN)
        assert _trashed_here(scoped) == []
        return
    shut.clear()
    for _ in range(4):
        scoped.run(**HUMAN)
    assert _tree(scoped)["F/M/U/u.txt"] == "U" and _tree(scoped)["F/f0.txt"] == "F0"
    _same(scoped)


@both_paths
@pytest.mark.parametrize("did", ["moved", "deleted"])
def test_taken_out_here_while_the_folder_was_made_again(scoped, monkeypatch, did, path):  # noqa: F811
    """웹에서 F 를 새 폴더로 갈아 끼웠는데(안의 U 는 그대로 옮겼다) 새 F 를 한 번 못 읽었다. 그사이 이 PC 에서
    U 안의 파일을 옮기거나 지웠다. U 의 목록에는 그 파일이 살아 있다 — 옛 F 와 함께 지워진 것으로 읽으면
    옮긴 것은 새 문서로 하나 더 올라가고, 지운 것은 도로 내려온다."""
    u = _new(scoped, "U", scoped.ids["F"])
    doc = _new(scoped, "u.txt", u, b"U")
    scoped.run(**HUMAN)
    _path_of(scoped, monkeypatch, path)
    _can_write(scoped)
    d, old = scoped.drive, scoped.ids["F"]
    again = _new(scoped, "F2", _work(scoped))
    for n in list(d.alive(old)):
        _rename(scoped, n["id"], n["name"], again)
    _trash(scoped, old)
    _rename(scoped, again, "F")
    if did == "moved":
        (scoped.root / "F/U/u.txt").rename(scoped.root / "G/u.txt")
    else:
        (scoped.root / "F/U/u.txt").unlink()
    d.fail_list = {again}
    scoped.run(**HUMAN)
    d.fail_list = set()
    for _ in range(4):
        scoped.run(**HUMAN)
    assert _docs(scoped, "U") == (["WORK/G/u.txt"] if did == "moved" else [])
    assert (doc in d.trashed) == (did == "deleted")
    _same(scoped)


# ------------------------------------------------ 못 읽는 폴더와 밖으로 간 폴더의 자리 (2026-12-31 검토)
@both_paths
@pytest.mark.parametrize("status", [403, 404])
@pytest.mark.parametrize("end", ["old one deleted", "holder deleted", "full"])
def test_new_folder_under_the_old_name_in_a_folder_it_cannot_see(  # noqa: F811
        scoped, monkeypatch, end, status, path):
    """볼 수 없게 된 F 에서 U 를 밖으로 빼고, 그 이름으로 새 폴더를 만들어 G 의 파일을 옮겨 넣었다. 그 파일을
    **옛** U 에 있다고 적자, 옛 U 가 지워질 때나 F 가 범위 밖으로 갈 때 살아 있는 파일을 지웠다."""
    d = scoped.drive
    u = _new(scoped, "U", scoped.ids["F"])
    _new(scoped, "u.txt", u, b"U")
    away, doc = _new(scoped, "H", _work(scoped)), _new(scoped, "g.txt", scoped.ids["G"], b"DOC")
    _new(scoped, "h.txt", away, b"H")
    scoped.run(**HUMAN)
    _path_of(scoped, monkeypatch, path)
    shut = _shut(scoped, monkeypatch, status)
    shut.add(scoped.ids["F"])
    with _on_the_web(shut):
        _rename(scoped, scoped.ids["F"], "F2")
    scoped.run(**HUMAN)
    with _on_the_web(shut):
        _rename(scoped, u, "U", away)
        again = _new(scoped, "U", scoped.ids["F"])
        _rename(scoped, doc, "g.txt", again)
    scoped.run(**HUMAN)
    if end == "old one deleted":
        _trash(scoped, u)
    else:
        with _on_the_web(shut):
            _rename(scoped, scoped.ids["F"], "F2", scoped.out)
        scoped.run(**HUMAN)
        if end == "holder deleted":
            _trash(scoped, scoped.ids["G"])
    scoped.run(**{**HUMAN, "full": end == "full"})
    scoped.run(**HUMAN)
    assert "g.txt" not in _trashed_here(scoped) and "DOC" in _tree(scoped).values()
    assert doc not in d.trashed


@pytest.mark.parametrize("back", ["restored", "deleted"])
@pytest.mark.parametrize("first", ["holder deleted", "holder stays"])
def test_deleted_outside_after_its_old_holder_was_deleted(scoped, first, back):  # noqa: F811
    """F/U 를 밖으로 옮기고(사본은 이 PC 에 남는다) F 를 지웠다. 그 뒤 밖의 U 를 지웠다가 되살렸는데, 사본이
    '지워진 F 안에 있다'는 것만 보고 살아 있는지 확인하지 않은 채 휴지통에 보냈다."""
    u = _new(scoped, "U", scoped.ids["F"])
    v = _new(scoped, "V", u)
    for name, up in (("u.txt", u), ("v.txt", v)):
        _new(scoped, name, up, name.encode())
    scoped.run(**HUMAN)
    _rename(scoped, u, "U", scoped.out)
    for _ in range(2):
        scoped.run(**HUMAN)
    if first == "holder deleted":
        _trash(scoped, scoped.ids["F"])
        for _ in range(2):
            scoped.run(**HUMAN)
    before = set(_trashed_here(scoped))
    _trash(scoped, u)
    if back == "restored":
        _restore(scoped, u, "one")
    for _ in range(3):
        scoped.run(**HUMAN)
    here = {k: v for k, v in _tree(scoped).items() if k.startswith("F/U/")}
    if back == "restored":
        assert set(_trashed_here(scoped)) == before
        assert here == {"F/U/u.txt": "u.txt", "F/U/V/v.txt": "v.txt"}
    else:
        assert not here                         # 정말 지워진 것은 치운다


@pytest.mark.parametrize("same", ["empty", "form", "empty elsewhere"])
def test_renamed_here_with_the_same_file_at_two_depths(scoped, same):  # noqa: F811
    """F 와 F/sub 에 이름도 내용도 같은 파일이 있다(__init__.py). F 의 이름을 바꾸자 안쪽 폴더까지 '옮겨 간
    자리'로 세어 두 군데에 베낀 것으로 읽었고, 모든 문서가 둘이 됐다. 상관없는 새 폴더에 있는 빈 파일 하나도
    베낀 증거가 아니다."""
    f = scoped.ids["F"]
    sub = _new(scoped, "sub", f)
    text = b"THE FORM" if same == "form" else b""
    for up in (f, sub):
        _new(scoped, "__init__.py", up, text)
    _new(scoped, "s.txt", sub, b"S")
    scoped.run(**HUMAN)
    count = len(_remote(scoped))
    _trash(scoped, f)
    scoped.run(**ONE_BY_ONE)
    _can_write(scoped)
    (scoped.root / "F").rename(scoped.root / "F 최종")
    if same == "empty elsewhere":
        (scoped.root / "새 묶음").mkdir()
        (scoped.root / "새 묶음" / "__init__.py").write_bytes(b"")
        count += 1
    _restore(scoped, f, "each")
    for _ in range(4):
        scoped.run(**HUMAN)
    here = _tree(scoped)
    assert here["F 최종/sub/s.txt"] == "S" and not any(k.startswith("F/") for k in here)
    assert len(_remote(scoped)) == count and "WORK/F 최종/sub/s.txt" in _remote(scoped)
    _same(scoped)


@both_paths
@pytest.mark.parametrize("status", [403, 500])
@pytest.mark.parametrize("dead", [False, True])
def test_full_pass_after_what_it_could_not_see_left(scoped, monkeypatch, status, dead, path):  # noqa: F811
    """볼 수 없는 F 로 옮긴 파일을 적어 두고 기다리는데, F 의 이름을 다른 폴더가 쓰고 F 는 밖으로 나갔다. 사람이
    시킨 전체 순회가 그 파일을 물었다가 거절당하자, '목록에 없다'며 살아 있는 것을 묻지 않고 지웠다."""
    d, doc = scoped.drive, _new(scoped, "g.txt", scoped.ids["G"], b"DOC")
    scoped.run(**HUMAN)
    _path_of(scoped, monkeypatch, path)
    shut = _shut(scoped, monkeypatch, status)
    shut.add(scoped.ids["F"])
    with _on_the_web(shut):
        _rename(scoped, doc, "g.txt", scoped.ids["F"])
        _rename(scoped, scoped.ids["F"], "F2")
        _new(scoped, "F", _work(scoped))
    scoped.run(**HUMAN)
    if dead:
        _trash(scoped, scoped.ids["F"])
    else:
        with _on_the_web(shut):
            _rename(scoped, scoped.ids["F"], "F2", scoped.out)
    scoped.run(**HUMAN)
    scoped.run(**{**HUMAN, "full": True})
    if dead:                                    # 정말 지워졌으면 붙들지 않는다
        scoped.run(**HUMAN)
        assert "DOC" not in _tree(scoped).values()
    else:
        assert "g.txt" not in _trashed_here(scoped) and "DOC" in _tree(scoped).values()
        assert doc not in d.trashed


@pytest.mark.parametrize("who", ["person", "program"])
@pytest.mark.parametrize("read_before", [False, True])
@pytest.mark.parametrize("into", ["made again", "new and gone", "known and gone", "new and made again"])
def test_full_pass_cannot_tell_deleted_from_moved_out(  # noqa: F811
        scoped, monkeypatch, into, read_before, who):
    """웹에서 G 의 파일을 K 로 옮기고 K 를 지웠다(소식은 폴더 하나, 휴지통의 것은 404). 볼 수 없는 데로 나간 것과
    구별이 안 된다고 '밖에 있다'로 적자 정말 지워진 것의 사본이 영영 남았다. 모르면 묻는다. 삭제는 앞 실행이
    이미 읽었을 수도 있다(read_before) — 그러면 다시 오지 않는다."""
    d, g = scoped.drive, scoped.ids["G"]
    doc = _new(scoped, "g.txt", g, b"DOC")
    k = _new(scoped, "K", _work(scoped)) if not into.startswith("new") else ""
    scoped.run(**HUMAN)
    _can_write(scoped)
    k = k or _new(scoped, "K", _work(scoped))
    _rename(scoped, doc, "g.txt", k)
    _trash(scoped, k, one_event=True)
    if into.endswith("made again"):
        _new(scoped, "k2.txt", _new(scoped, "K", _work(scoped)), b"K2")
    raw = d.get_file_meta

    def _meta(drive_id, file_id):
        if file_id == doc:
            raise DoorayApiError("없음", status=404)
        return raw(drive_id, file_id)
    monkeypatch.setattr(d, "get_file_meta", _meta)
    if read_before:
        scoped.run(**GRADE)
    if who == "program":
        with Store(cfg.db_path("b")) as s:
            s.set_meta(META_RECHECK_FULL, "1")
    rep = scoped.run(**{**GRADE, "full": who == "person"})
    if "DOC" in _tree(scoped).values():             # 지우지 않았으면 물을 것으로 남아 있어야 한다
        assert rep["deletes"]["deferred"] and "g.txt" not in _trashed_here(scoped)
        _yes(scoped)
    assert "DOC" not in _tree(scoped).values()
    _same(scoped)


@pytest.mark.parametrize("new", [
    ("N/form.txt", "N/1Q/form.txt"), ("N/form.txt", "N/1Q/form.txt", "N/2Q/form.txt"),
    ("N/__init__.py", "N/util.txt", "M/__init__.py", "M/t/__init__.py")])
def test_new_folder_with_only_the_forms_is_not_a_rename(scoped, new):  # noqa: F811
    """F 를 정말 치우고 빈 양식만 새 폴더에 만들었다. 같은 양식이 여러 깊이에 있거나 빈 파일이 많자 '절반 넘게
    옮겨졌다'로 세어, 동료가 되살린 것을 두레이 휴지통에 다시 보냈다."""
    d = scoped.drive
    text = {"form.txt": b"THE FORM", "util.txt": b"UTIL", "__init__.py": b"", "note.txt": b"NOTE"}
    f = _new(scoped, "묶음", _work(scoped))
    had = ["form.txt", "1Q/form.txt", "2Q/form.txt", "note.txt"] if "N/form.txt" in new else [
        "__init__.py", "util.txt", "t/__init__.py"]
    ups = {"": f}
    for name in had:
        up, _, leaf = name.rpartition("/")
        if up not in ups:
            ups[up] = _new(scoped, up, f)
        _new(scoped, leaf, ups[up], text[leaf])
    scoped.run(**HUMAN)
    _trash(scoped, f)
    scoped.run(**ONE_BY_ONE)
    _can_write(scoped)
    shutil.rmtree(scoped.root / "묶음")
    for name in new:
        (scoped.root / name).parent.mkdir(parents=True, exist_ok=True)
        (scoped.root / name).write_bytes(text[name.rpartition("/")[2]])
    _restore(scoped, f, "each")
    for _ in range(3):
        scoped.run(**GRADE)
        assert not d.trashed
    here = _tree(scoped)
    assert {f"묶음/{n}" for n in had} | set(new) <= here.keys()
    _same(scoped)


@both_paths
def test_folder_that_left_a_deleted_one_is_noted_once(scoped, monkeypatch, path):  # noqa: F811
    """F/U 를 G2 로 옮기고 F 를 지우고 G2 를 밖으로 옮겼다. U 안의 것을 하나하나 '밖에 있다'고 적자, 나중에 밖의
    U 를 지웠을 때(소식은 폴더 하나) 안의 사본이 영영 남았다."""
    u, to = _new(scoped, "U", scoped.ids["F"]), _new(scoped, "G2", _work(scoped))
    _new(scoped, "v.txt", _new(scoped, "V", u), b"V")
    _new(scoped, "u.txt", u, b"U")
    scoped.run(**HUMAN)
    _path_of(scoped, monkeypatch, path)
    _rename(scoped, u, "U", to)
    _trash(scoped, scoped.ids["F"])
    _rename(scoped, to, "G2", scoped.out)
    for _ in range(3):
        scoped.run(**HUMAN)
    assert "U" in _tree(scoped).values() and "V" in _tree(scoped).values()
    _trash(scoped, u, one_event=True)
    for _ in range(3):
        scoped.run(**HUMAN)
    assert not {"U", "V"} & set(_tree(scoped).values())


@both_paths
@pytest.mark.parametrize("status", [403, 500])
@pytest.mark.parametrize("holder", ["known inside", "new inside", "another of the name"])
def test_full_pass_looks_at_the_nearest_holder(scoped, monkeypatch, holder, status, path):  # noqa: F811
    """G 의 파일을 K/U 로 옮기고 U 를 밖으로 옮긴 뒤 K 를 지웠다. 위쪽 K 가 지워졌다는 것만으로, 밖에 살아 있는
    파일을 사람이 시킨 전체 순회가 묻지 않고 휴지통에 보냈다(0.3.7 도 같다)."""
    d, work = scoped.drive, _work(scoped)
    doc, k = _new(scoped, "g.txt", scoped.ids["G"], b"DOC"), _new(scoped, "K", work)
    u = _new(scoped, "U", k) if holder == "known inside" else ""
    scoped.run(**HUMAN)
    _path_of(scoped, monkeypatch, path)
    if holder == "another of the name":
        _trash(scoped, k)
        u = _new(scoped, "K", work)
    u = u or _new(scoped, "U", k)
    _rename(scoped, doc, "g.txt", u)
    _rename(scoped, u, d.nodes[u]["name"], scoped.out)
    if holder != "another of the name":
        _trash(scoped, k)
    raw = d.get_file_meta

    def _meta(drive_id, file_id):
        if file_id == doc:
            raise DoorayApiError("거절", status=status)
        return raw(drive_id, file_id)
    monkeypatch.setattr(d, "get_file_meta", _meta)
    scoped.run(**{**HUMAN, "full": True})
    for _ in range(2):
        scoped.run(**GRADE)
    assert "g.txt" not in _trashed_here(scoped) and "DOC" in _tree(scoped).values()
    assert doc not in d.trashed


@both_paths
def test_full_pass_with_more_to_ask_about_than_it_may(scoped, monkeypatch, path):  # noqa: F811
    """파일을 여럿 옮겨 넣은 폴더가 밖으로 나갔다. 한 번에 물어볼 수 있는 수를 넘은 것은 물어보지도 않고 지웠다."""
    k = _new(scoped, "K", _work(scoped))
    docs = [_new(scoped, f"문서{i}.txt", scoped.ids["G"], b"DOC%d" % i) for i in range(6)]
    scoped.run(**HUMAN)
    _path_of(scoped, monkeypatch, path)
    for i, doc in enumerate(docs):
        _rename(scoped, doc, f"문서{i}.txt", k)
    _rename(scoped, k, "K", scoped.out)
    monkeypatch.setattr(rm, "DEFAULT_PROBE_BUDGET", 2)
    scoped.run(**{**HUMAN, "full": True})
    scoped.run(**GRADE)
    assert {f"DOC{i}" for i in range(6)} <= set(_tree(scoped).values()) and not _trashed_here(scoped)
