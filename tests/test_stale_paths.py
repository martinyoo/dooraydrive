"""변경 소식에 실린 경로가 낡은 경우 (2026-12-31).

새 폴더에 옮겨 담고 그 폴더의 이름을 바꾸면, 안의 것의 소식에는 바꾸기 **전** 경로가 실려 있을 수 있다.
실제 두레이가 소식이 난 때의 경로를 주는지 물어본 때의 경로를 주는지는 실측하지 못했으므로 둘 다 본다.
읽는 도중에 이름이 바뀌면 어느 쪽이든 같은 모양이 된다.

지키는 것:
  1. 웹에 살아 있는 것은 이 PC 에서 휴지통에 가지 않는다 — 자리를 모르면 다음 실행이 다시 본다.
  2. 새로 온 것은 지금 자리에 온다. 이제 없는 폴더를 이 PC 에도 원격에도 만들지 않는다.
  3. 모르는 채로 영영 붙들지 않는다.

`scoped` 는 이 PC 가 원격을 바꾸면 그 자리에서 실패한다.
"""
from __future__ import annotations

import dataclasses
import os
import shutil

import pytest

from dooray_sync import config as cfg
from dooray_sync.api.client import DoorayApiError
from dooray_sync.core import remote as rm
from tests.test_blocked_moves import (  # noqa: F401
    HUMAN, _remote, _rename, _trash, _trashed_here, _tree, scoped)
from tests.test_delete_batches import GRADE, env  # noqa: F401
from tests.test_m2 import _FakeDrive
from tests.test_moved_out import _can_write, _ids, _work

both_paths = pytest.mark.parametrize("path", ["그때", "지금"])


def _path_of(e, monkeypatch, path: str) -> None:
    """가짜 드라이브의 소식은 난 때의 경로다. '지금'이면 물어본 때의 경로로 바꾼다."""
    if path == "지금":
        d, raw = e.drive, e.drive.iter_changes
        monkeypatch.setattr(d, "iter_changes", lambda *a, **k: (
            (x if x.is_deleted else dataclasses.replace(
                x, name=d.nodes[x.file_id]["name"],
                parent_path=_FakeDrive.get_file_meta(d, "d", x.file_id).parent_path), at)
            for x, at in raw(*a, **k)))


def _new(e, name: str, parent: str, content: bytes | None = None) -> str:
    fid = e.drive.put(name, parent, content or b"", type_="folder" if content is None else "file")
    e.drive._event(fid, "updated")
    return fid


def _dirs(e) -> set[str]:
    return {p.relative_to(e.root).as_posix() for p in e.root.rglob("*")
            if p.is_dir() and ".dooraysync_tmp" not in p.parts}


def _web_dirs(e) -> set[str]:
    out: set[str] = set()

    def walk(pid: str, pre: str) -> None:
        for n in e.drive.alive(pid):
            if n["type"] == "folder":
                out.add(pre + n["name"])
                walk(n["id"], pre + n["name"] + "/")
    walk(_work(e), "")
    return out


def _same(e) -> None:
    assert {f"WORK/{k}": v for k, v in _tree(e).items()} == {
        k: v for k, v in _remote(e).items() if k.startswith("WORK/")}
    assert _dirs(e) == _web_dirs(e) and _ids("left_behind_remote") == []


def _cut(monkeypatch, n: int) -> None:
    real = rm.RemoteCollector.delta
    monkeypatch.setattr(rm.RemoteCollector, "delta",
                        lambda self, cur, **k: real(self, cur, **{**k, "max_items": n}))


@both_paths
@pytest.mark.parametrize("first", ["새 폴더", "P?"])
@pytest.mark.parametrize("what", ["new", "known"])
def test_file_in_a_new_folder_inside_a_new_folder(scoped, monkeypatch, path, first, what):  # noqa: F811
    """웹에서 폴더를 만들고, 그 안에 또 만들어 파일을 넣고, 이름을 정했다. 파일이 영영 오지 않았고, 비어
    보이는 폴더를 지우자 본 적 없는 그 파일까지 두레이 휴지통에 갔다."""
    _path_of(scoped, monkeypatch, path)
    top = _new(scoped, "N", _work(scoped))
    inner = _new(scoped, first, top)
    if what == "new":
        _new(scoped, "x.txt", inner, b"X")
    else:
        _rename(scoped, scoped.ids["d0.txt"], "x.txt", inner)
    _rename(scoped, inner, "P")
    scoped.run(**GRADE)
    assert _tree(scoped)["N/P/x.txt"] == ("X" if what == "new" else "D0")
    _same(scoped)
    assert not _trashed_here(scoped)


@both_paths
@pytest.mark.parametrize("one_event", [False, True])
@pytest.mark.parametrize("then", ["renamed", "unread", "unread 3", "out", "away again"])
def test_moved_into_a_new_folder_and_the_old_one_deleted(scoped, monkeypatch, path, one_event, then):  # noqa: F811
    """F 의 것을 전부 새 폴더에 옮겨 담고 F 를 지운 뒤, 새 폴더의 이름을 바꾸거나(renamed) 밖으로 옮겼다
    (out). 살아 있는 것을 '지운 폴더에 들어 있던 것'으로 읽어 묻지 않고 휴지통에 보냈다."""
    d = scoped.drive
    _path_of(scoped, monkeypatch, path)
    top = _new(scoped, "N", _work(scoped))
    new = _new(scoped, "새 폴더", top)
    for i in range(7):
        _rename(scoped, scoped.ids[f"F/f{i}.txt"], f"f{i}.txt", new)
    _trash(scoped, scoped.ids["F"], one_event=one_event)
    if then in ("out", "away again"):
        _rename(scoped, new, "W", scoped.out)
    else:
        _rename(scoped, new, "W")
    for n in range(5):
        d.fail_list = {new} if n < {"unread": 1, "unread 3": 3}.get(then, 0) else set()
        scoped.run(**GRADE)
        assert not [x for x in _trashed_here(scoped) if x != "F"]
        assert {f"F{i}" for i in range(7)} <= set(_tree(scoped).values())
    if then == "out":
        assert {f"F/f{i}.txt" for i in range(7)} <= set(_tree(scoped))      # 밖으로 간 것은 그대로 둔다
        return
    if then == "away again":
        _rename(scoped, new, "W", top)
    for _ in range(3):
        scoped.run(**HUMAN)
    assert _tree(scoped)["N/W/f0.txt"] == "F0"
    _same(scoped)


@pytest.mark.parametrize("then", ["comes", "deleted", "late"])
def test_folder_whose_news_has_not_come_yet(scoped, monkeypatch, then):  # noqa: F811
    """파일의 소식만 읽고 끊겼다. 목록에서 찾아 새 이름의 자리에 놓았더니 기록 없는 폴더가 이 PC 에 생겼고,
    그 폴더가 지워지자 '이 PC 에 새로 생긴 폴더'로 읽어 두레이에 되살렸다."""
    n = scoped.drive.put("새 폴더", _work(scoped), type_="folder")
    a = _new(scoped, "a.txt", n, b"A")
    _rename(scoped, n, "U")
    with monkeypatch.context() as m:
        _cut(m, 1)
        scoped.run(**GRADE)
        assert "U" not in _dirs(scoped) and [x[0] for x in _ids("left_behind_remote")] == [a]
        if then == "late":                      # 앞에 다른 소식이 끼어 폴더의 차례가 또 밀렸다
            scoped.drive.events.sort(key=lambda x: x.file_id == n)
            z = _new(scoped, "z.txt", _work(scoped), b"Z")
            ev = {x.file_id: x for x in scoped.drive.events}
            ev[n], ev[z] = (dataclasses.replace(ev[n], revision=ev[z].revision),
                            dataclasses.replace(ev[z], revision=ev[n].revision))
            scoped.drive.events = sorted(ev.values(), key=lambda x: x.revision)
            scoped.run(**GRADE)
            assert _tree(scoped)["U/a.txt"] == "A" and _tree(scoped)["z.txt"] == "Z"
    if then == "deleted":
        _trash(scoped, n, one_event=True)
    for _ in range(3):
        scoped.run(**HUMAN)
    assert ("U/a.txt" in _tree(scoped)) == (then != "deleted")
    _same(scoped)


def test_what_moved_into_a_folder_that_must_wait(scoped, monkeypatch):  # noqa: F811
    """옮겨 담은 폴더를 다음 실행으로 미루면서 그 안으로 **옮겨 온 것**은 적지 않았다. 바로 그 실행에서 옛
    폴더의 삭제를 읽어, 살아 있는 파일을 함께 휴지통에 보냈다."""
    d = scoped.drive
    p = d.put("새 폴더", _work(scoped), type_="folder")
    x = d.put("X", p, type_="folder")
    for i in range(7):
        _rename(scoped, scoped.ids[f"F/f{i}.txt"], f"f{i}.txt", x)
    d._event(x, "updated")
    _trash(scoped, scoped.ids["F"], one_event=True)
    _rename(scoped, p, "P")
    with monkeypatch.context() as m:
        _cut(m, 9)
        scoped.run(**HUMAN)
        assert not _trashed_here(scoped)
    for _ in range(3):
        scoped.run(**HUMAN)
    assert _tree(scoped)["P/X/f0.txt"] == "F0" and _trashed_here(scoped) == ["F"]
    _same(scoped)


@pytest.mark.parametrize("renamed", [False, True])
def test_moved_then_deleted_with_its_new_folder(scoped, renamed):  # noqa: F811
    """새 폴더의 목록을 못 읽어 적어 두었는데, 그 폴더가 이름이 바뀐 뒤 지워졌다. 어디에도 없는 것을 '아직
    모름'으로 붙들어 옛 폴더가 이 PC 에서 영영 지워지지 않았다."""
    d = scoped.drive
    new = _new(scoped, "X", _work(scoped))
    for i in range(7):
        _rename(scoped, scoped.ids[f"F/f{i}.txt"], f"f{i}.txt", new)
    d.fail_list = {new}
    scoped.run(**GRADE)
    d.fail_list = set()
    if renamed:
        _rename(scoped, new, "Y")
    _trash(scoped, new, one_event=True)
    _trash(scoped, scoped.ids["F"], one_event=True)
    for _ in range(4):
        scoped.run(**HUMAN)
    assert not [k for k in _tree(scoped) if k.startswith("F/")]
    _same(scoped)


def test_folder_name_taken_by_a_file_here(scoped):  # noqa: F811
    """옮겨 갈 폴더의 이름을 이 PC 의 파일이 쓰고 있다. 실행마다 실패로 끝났다."""
    (scoped.root / "P").write_bytes(b"HERE")
    p = _new(scoped, "P", _work(scoped))
    _rename(scoped, scoped.ids["d0.txt"], "d0.txt", p)
    for _ in range(2):
        rep = scoped.run(**HUMAN)
        assert rep["rc"] == 0 and rep["outcome"] in ("ok", "no_changes")
        assert _tree(scoped)["P"] == "HERE" and _tree(scoped)["d0.txt"] == "D0"
    (scoped.root / "P").unlink()
    for _ in range(3):
        scoped.run(**HUMAN)
    assert _tree(scoped)["P/d0.txt"] == "D0"
    _same(scoped)


@pytest.mark.parametrize("kind", ["file", "folder"])
def test_a_kept_copy_in_the_way_is_announced(scoped, capsys, kind):  # noqa: F811
    """밖으로 옮긴 폴더의 사본이 이 PC 에 남아 있는데 같은 이름의 파일이 새로 왔다(또는 그 반대). 받지 못하는
    까닭을 아무 데도 말하지 않았다."""
    old, name = ("G", "G") if kind == "file" else ("d0.txt", "d0.txt")
    _rename(scoped, scoped.ids[old], name, scoped.out)
    if kind == "file":
        _new(scoped, name, _work(scoped), b"NEW")
    else:
        _new(scoped, "in.txt", _new(scoped, name, _work(scoped)), b"NEW")
    for _ in range(2):
        capsys.readouterr()
        scoped.run(**GRADE)
        said = "".join(capsys.readouterr())
        assert f"다른 {'파일이' if kind == 'file' else '폴더가'} 와 있습니다" in said
    (scoped.root / name).rename(scoped.root.parent / "치움")
    for _ in range(3):
        scoped.run(**HUMAN)
    assert "NEW" in _tree(scoped).values() and not _trashed_here(scoped)
    _same(scoped)


def test_what_needs_no_listing_is_not_listed(scoped):  # noqa: F811
    """아는 폴더의 파일이 바뀐 것과 제외한 폴더 안의 일로 목록을 읽지 않는다 — 읽으면 바쁜 드라이브에서
    델타가 전체 순회만큼 비싸진다."""
    p = cfg.load_config("b")
    p.exclude = [*p.exclude, "skip/"]
    cfg.save_config(p)
    skip = _new(scoped, "skip", _work(scoped))
    for _ in range(2):
        scoped.run(**HUMAN)
    f0 = scoped.ids["F/f0.txt"]
    scoped.drive.nodes[f0].update(content=b"WEB", version=2)
    scoped.drive._event(f0, "updated")
    _new(scoped, "in.txt", skip, b"S")
    scoped.drive.listed.clear()
    scoped.run(**GRADE)
    assert _tree(scoped)["F/f0.txt"] == "WEB" and scoped.drive.listed == []


@pytest.mark.parametrize("fails", [1, 3])
def test_edited_here_while_its_new_place_is_unknown(scoped, fails):  # noqa: F811
    """웹에서 옮긴 파일을 이 PC 에서도 고쳤는데, 옮겨 간 폴더의 목록을 못 읽었다. 옛 자리에 새 파일로 올려
    같은 문서가 둘이 됐다. 자리를 확인한 뒤에 그 문서에 올린다."""
    d, new = scoped.drive, _new(scoped, "N", _work(scoped))
    _rename(scoped, scoped.ids["d0.txt"], "d0.txt", new)
    _rename(scoped, new, "W")
    for name in ("upload_version", "upload_new"):       # scoped 가 막아 둔 것 — 여기서는 올려야 한다
        d.__dict__.pop(name, None)
    (scoped.root / "d0.txt").write_bytes(b"EDITED")
    for _ in range(fails):
        d.fail_list = {new}
        scoped.run(**GRADE)
        assert _tree(scoped)["d0.txt"] == "EDITED" and "D0" in _remote(scoped).values()
    d.fail_list = set()
    for _ in range(4):
        scoped.run(**HUMAN)
    assert _tree(scoped)["W/d0.txt"] == "EDITED" and "d0.txt" not in _tree(scoped)
    assert d.nodes[scoped.ids["d0.txt"]]["content"] == b"EDITED"
    _same(scoped)


@both_paths
def test_outer_listing_stops_before_the_inner_one(scoped, monkeypatch, path):  # noqa: F811
    """새 폴더 V 에 F 의 것을 옮겨 담고 F 를 지웠고, V 를 담은 T 의 이름도 바뀌었다. V 의 목록은 읽었는데
    T 의 목록이 옆 폴더에서 끊기자, 읽어 둔 V 의 것까지 버리고 살아 있는 파일을 휴지통에 보냈다."""
    d = scoped.drive
    _path_of(scoped, monkeypatch, path)
    top = _new(scoped, "T", _work(scoped))
    side = _new(scoped, "a", top)
    _new(scoped, "s.txt", side, b"S")
    scoped.run(**HUMAN)
    _rename(scoped, top, "T2")
    new = _new(scoped, "V", top)
    for i in range(7):
        _rename(scoped, scoped.ids[f"F/f{i}.txt"], f"f{i}.txt", new)
    _trash(scoped, scoped.ids["F"], one_event=True)
    d._event(new, "updated")
    d.fail_list = {side}
    scoped.run(**HUMAN)
    assert not [x for x in _trashed_here(scoped) if x != "F"]
    assert {f"F{i}" for i in range(7)} <= set(_tree(scoped).values())
    d.fail_list = set()
    for _ in range(3):
        scoped.run(**HUMAN)
    assert _tree(scoped)["T2/V/f0.txt"] == "F0"
    _same(scoped)


@both_paths
@pytest.mark.parametrize("later", [False, True])
def test_moved_within_a_folder_that_could_not_be_listed(scoped, monkeypatch, path, later):  # noqa: F811
    """T/V 의 것을 T/U 로 옮기고 T 의 이름을 바꿨는데 목록을 못 읽었다. 폴더 T 하나만 적어 두고 그 안에서
    자리를 옮긴 것은 잊어, V 가 지워지자 살아 있는 파일을 함께 휴지통에 보냈다."""
    d = scoped.drive
    _path_of(scoped, monkeypatch, path)
    top = _new(scoped, "T", _work(scoped))
    old, new = _new(scoped, "V", top), _new(scoped, "U", top)
    for i in range(7):
        _rename(scoped, scoped.ids[f"F/f{i}.txt"], f"f{i}.txt", old)
    scoped.run(**HUMAN)
    for i in range(7):
        _rename(scoped, scoped.ids[f"F/f{i}.txt"], f"f{i}.txt", new)
    _rename(scoped, top, "T2")
    d.fail_list = {new}
    if later:
        scoped.run(**HUMAN)
        d.fail_list = {top, new}
    _trash(scoped, old, one_event=True)
    scoped.run(**HUMAN)
    assert not _trashed_here(scoped)
    d.fail_list = set()
    for _ in range(4):
        scoped.run(**HUMAN)
    assert _tree(scoped)["T2/U/f0.txt"] == "F0" and _trashed_here(scoped) == ["V"]
    _same(scoped)


def test_folder_renamed_between_the_feed_and_the_listing(scoped, monkeypatch):  # noqa: F811
    """변경을 읽은 뒤 목록을 보기 전에 F 의 이름이 바뀌었다. 파일은 옛 이름 밑에, 폴더는 새 이름에 놓아
    이 PC 에 F 가 하나 더 생기고, 다음 실행이 그것을 두레이에 올렸다."""
    d = scoped.drive
    sub = _new(scoped, "sub", scoped.ids["F"])
    scoped.run(**HUMAN)
    late = _new(scoped, "L", sub)
    d.fail_list = {sub, late}
    _rename(scoped, sub, "sub2")                    # 적어 둔 것이 생기게 한다
    scoped.run(**GRADE)
    d.fail_list = set()
    _rename(scoped, scoped.ids["d0.txt"], "d0.txt", scoped.ids["F"])
    raw = d.iter_changes

    def read_then_rename(*a, **k):
        yield from list(raw(*a, **k))
        if d.nodes[scoped.ids["F"]]["name"] == "F":
            _rename(scoped, scoped.ids["F"], "F2")
    monkeypatch.setattr(d, "iter_changes", read_then_rename)
    for _ in range(4):
        scoped.run(**HUMAN)
        assert not ({"F", "F2"} <= _dirs(scoped))
    assert _tree(scoped)["F2/d0.txt"] == "D0" and "F2/sub2/L" in _dirs(scoped)
    _same(scoped)


def test_folder_deleted_before_the_news_was_read_to_the_end(scoped, monkeypatch):  # noqa: F811
    """폴더의 삭제까지만 읽고 끊겼는데, 안의 것을 다른 데로 옮긴 소식이 그 뒤에 있었다."""
    _trash(scoped, scoped.ids["F"], one_event=True)
    x = _new(scoped, "X", _work(scoped))
    for i in range(7):
        fid = scoped.ids[f"F/f{i}.txt"]
        scoped.drive.trashed.discard(fid)
        _rename(scoped, fid, f"f{i}.txt", x)
    with monkeypatch.context() as m:
        _cut(m, 1)
        scoped.run(**HUMAN)
        assert not _trashed_here(scoped)
    for _ in range(3):
        scoped.run(**HUMAN)
    assert _tree(scoped)["X/f0.txt"] == "F0" and _trashed_here(scoped) == ["F"]
    _same(scoped)


def test_restored_and_moved_before_the_news_was_read_to_the_end(scoped, monkeypatch):  # noqa: F811
    """지우기를 미뤄 둔 파일을 웹에서 되살려 다른 데로 옮겼는데, 그 소식을 읽기 전에 끊겼다."""
    d0 = scoped.ids["d0.txt"]
    _trash(scoped, d0)
    scoped.run(**{**GRADE, "max_auto_deletes": 0})
    assert "d0.txt" in _tree(scoped)
    for i in range(3):
        _new(scoped, f"n{i}.txt", _work(scoped), b"N")
    scoped.drive.trashed.discard(d0)
    _rename(scoped, d0, "d0.txt", scoped.ids["F"])
    with monkeypatch.context() as m:
        _cut(m, 2)
        scoped.run(**HUMAN)
        assert not _trashed_here(scoped)
    for _ in range(3):
        scoped.run(**HUMAN)
    assert _tree(scoped)["F/d0.txt"] == "D0" and not _trashed_here(scoped)
    _same(scoped)


@pytest.mark.parametrize("gone", [False, True])
def test_metadata_names_a_folder_we_never_saw(scoped, gone):  # noqa: F811
    """이 PC 에서 사라진 파일을 메타로 확인하니 본 적 없는 폴더에 있다고 한다. 그 폴더가 이미 휴지통에
    있어도 메타는 그렇게 말할 수 있다 — 믿고 받으면 지워진 폴더가 이 PC 와 두레이에 되살아난다."""
    d, new = scoped.drive, scoped.drive.put("Z", _work(scoped), type_="folder")
    d.nodes[scoped.ids["d0.txt"]]["parent"] = new               # 소식 없이 — 지난날 놓친 것
    if gone:
        d.trashed.add(new)
    (scoped.root / "d0.txt").unlink()
    for _ in range(4):
        scoped.run(**HUMAN)
        assert not (gone and "Z" in _dirs(scoped))
    assert gone or _tree(scoped)["Z/d0.txt"] == "D0"


def test_file_moves_into_a_folder_of_its_own_name(scoped):  # noqa: F811
    """파일 d0.txt 자리에 같은 이름의 폴더를 만들어 그 안으로 옮겼다. 옮기며 만든 폴더를 기록하지 않아,
    그 사이 웹에서 폴더의 이름이 바뀌자 옛 이름의 폴더를 두레이에 새로 만들었다."""
    d0 = scoped.ids["d0.txt"]
    new = scoped.drive.put("잠시", _work(scoped), type_="folder")
    _rename(scoped, d0, "a.txt", new)
    _rename(scoped, new, "d0.txt")
    scoped.run(**HUMAN)
    assert _tree(scoped)["d0.txt/a.txt"] == "D0"
    _rename(scoped, new, "D")
    for _ in range(3):
        scoped.run(**HUMAN)
    assert _tree(scoped)["D/a.txt"] == "D0"
    _same(scoped)


# ------------------------------------------------ 이 PC 에서도 사람이 일하고 있을 때 (2026-12-31 검토)
@both_paths
@pytest.mark.parametrize("deep", [False, True])
@pytest.mark.parametrize("what", ["edit", "new file", "new folder", "moved in"])
def test_worked_in_a_folder_whose_place_is_unknown(scoped, monkeypatch, path, deep, what):  # noqa: F811
    """F 가 새 폴더 안으로 옮겨졌는데 그 목록을 못 읽었다. 그동안 F 안에서 한 일을 옛 자리에 올려, 두레이에
    F 가 하나 더 생기고 같은 문서가 둘이 됐다. 0.3.7 에는 없던 결함이다."""
    d, f = scoped.drive, scoped.ids["F"]
    _path_of(scoped, monkeypatch, path)
    n = _new(scoped, "N", _work(scoped))
    if deep:
        n = _new(scoped, "N2", n)
    _rename(scoped, f, "F", n)
    d.fail_list = {n}
    _can_write(scoped)
    old = scoped.root / "F"
    if what == "edit":
        (old / "f0.txt").write_bytes(b"MY EDIT")
    elif what == "new file":
        (old / "mine.txt").write_bytes(b"MINE")
    elif what == "new folder":
        (old / "sub").mkdir()
        (old / "sub/mine.txt").write_bytes(b"MINE")
    else:
        (scoped.root / "G/g1.txt").rename(old / "g1.txt")
        shutil.rmtree(scoped.root / "G")
    before = {i for i in d.nodes if d.nodes[i]["type"] == "folder"}
    rep = scoped.run(**GRADE)
    assert rep["rc"] == 0 and {i for i in d.nodes if d.nodes[i]["type"] == "folder"} == before
    assert scoped.ids["G"] not in d.trashed or what != "moved in"
    d.fail_list = set()
    for _ in range(4):
        scoped.run(**HUMAN)
    at = "N/N2/F/" if deep else "N/F/"
    assert sum(x["name"] == "F" for x in d.nodes.values()) == 1
    want = {"edit": ("f0.txt", "MY EDIT"), "new file": ("mine.txt", "MINE"),
            "new folder": ("sub/mine.txt", "MINE"), "moved in": ("g1.txt", "G1")}[what]
    assert _tree(scoped)[at + want[0]] == want[1]
    if what == "edit":                                      # 새 문서가 아니라 그 문서의 새 버전이다
        assert d.nodes[scoped.ids["F/f0.txt"]]["content"] == b"MY EDIT"
    _same(scoped)


def _writes_into_the_trash_fail(e, monkeypatch) -> None:
    d = e.drive

    def _alive(fid):
        while fid and fid != "root":
            if fid in d.trashed:
                raise DoorayApiError("없는 항목", status=404)
            fid = d.nodes[fid]["parent"]
    for name in ("upload_new", "upload_version", "create_folder_ex", "move", "rename"):
        real = getattr(type(d), name)
        monkeypatch.setattr(d, name, lambda dr, fid, *a, _r=real, **k: (_alive(fid), _r(d, dr, fid, *a, **k))[1])


@both_paths
def test_moved_here_while_the_web_deleted_its_folder(scoped, monkeypatch, path):  # noqa: F811
    """F/f0.txt 를 이 PC 에서 F/Sub 로 옮겼는데, 도는 사이에 웹이 F 를 지웠다. 이 PC 가 F 를 새로 만들어
    이름이 같아졌고, 지워진 f0.txt 를 살아 있다고 읽어 옮기려다 실행마다 실패했다(0.3.7 도 같다)."""
    _path_of(scoped, monkeypatch, path)
    _writes_into_the_trash_fail(scoped, monkeypatch)
    (scoped.root / "F/Sub").mkdir()
    (scoped.root / "F/f0.txt").rename(scoped.root / "F/Sub/f0.txt")
    d, raw = scoped.drive, scoped.drive.iter_changes

    def read_then_delete(*a, **k):
        yield from list(raw(*a, **k))
        if scoped.ids["F"] not in d.trashed:
            _trash(scoped, scoped.ids["F"], one_event=True)
    monkeypatch.setattr(d, "iter_changes", read_then_delete)
    reps = [scoped.run(**HUMAN) for _ in range(5)]
    assert [r["rc"] for r in reps[2:]] == [0, 0, 0] and reps[-1]["outcome"] == "no_changes"
    assert _tree(scoped)["F/Sub/f0.txt"] == _remote(scoped)["WORK/F/Sub/f0.txt"] == "F0"


@both_paths
def test_moved_into_a_folder_that_was_then_deleted(scoped, monkeypatch, path):  # noqa: F811
    """파일과 폴더를 G 로 옮긴 뒤 G 를 지웠는데 소식은 G 하나였다. 이 PC 에는 옛 자리에 아무 말 없이 남았다."""
    _path_of(scoped, monkeypatch, path)
    _rename(scoped, scoped.ids["d0.txt"], "d0.txt", scoped.ids["G"])
    _rename(scoped, scoped.ids["F"], "F", scoped.ids["G"])
    _trash(scoped, scoped.ids["G"], one_event=True)
    for _ in range(2):
        scoped.run(**HUMAN)
    assert not {"d0.txt", "F/f0.txt", "G/g1.txt"} & _tree(scoped).keys()
    _same(scoped)


def test_new_folder_of_that_name_is_not_the_deleted_one(scoped):  # noqa: F811
    """G 를 지우고 새 G 를 만들어 d0.txt 를 넣은 뒤 새 G 의 이름을 바꿨다 — d0.txt 는 살아 있다."""
    _trash(scoped, scoped.ids["G"], one_event=True)
    again = _new(scoped, "G", _work(scoped))
    _rename(scoped, scoped.ids["d0.txt"], "d0.txt", again)
    scoped.drive.nodes[again]["name"] = "H"                 # 이 소식은 다음 실행에나 온다
    scoped.run(**HUMAN)
    assert "0_d0.txt" not in os.listdir(scoped.tmp / "recycle")
    scoped.drive._event(again, "updated")
    for _ in range(3):
        scoped.run(**HUMAN)
    assert _tree(scoped)["H/d0.txt"] == "D0"
    _same(scoped)


def test_file_moved_while_its_folder_was_being_read(scoped, monkeypatch):  # noqa: F811
    """폴더 목록에서 본 파일이 읽는 사이 다른 데로 옮겨졌다. 두 자리에 다 받아, 하나는 두레이에 없는 채로
    남았다."""
    d, f0 = scoped.drive, scoped.ids["F/f0.txt"]
    _rename(scoped, scoped.ids["F"], "Q")
    (scoped.root / "F/f0.txt").unlink()
    raw = d.iter_children

    def list_then_move(dr, pid, size=100):
        rows = list(raw(dr, pid, size))
        if pid == scoped.ids["F"] and d.nodes[f0]["parent"] == pid:
            _rename(scoped, f0, "f0.txt", scoped.ids["G"])
        return iter(rows)
    monkeypatch.setattr(d, "iter_children", list_then_move)
    for _ in range(4):
        scoped.run(**HUMAN)
        assert not {"Q/f0.txt", "G/f0.txt"} <= _tree(scoped).keys()
    _same(scoped)


@both_paths
@pytest.mark.parametrize("deep", [False, True])
def test_edited_on_both_sides_and_moved_into_a_folder_of_its_name(scoped, monkeypatch, capsys, path, deep):  # noqa: F811
    """d0.txt 를 양쪽에서 고쳤고 웹에서는 d0.txt 라는 폴더 안으로 옮겼다. 실행마다 Windows 오류로 끝났고
    무엇을 하라는 말이 없었다(0.3.7 도 같다)."""
    _path_of(scoped, monkeypatch, path)
    (scoped.root / "d0.txt").write_bytes(b"MINE")
    top = inner = _new(scoped, "잠시", _work(scoped))
    if deep:
        inner = _new(scoped, "k", top)
    _rename(scoped, scoped.ids["d0.txt"], "a.txt", inner)
    _rename(scoped, top, "d0.txt")
    scoped.drive.nodes[scoped.ids["d0.txt"]].update(content=b"THEIRS", version=2)
    scoped.drive._event(scoped.ids["d0.txt"], "updated")
    for kw in (GRADE, GRADE, {**HUMAN, "full": True}):
        rep = scoped.run(**kw)
        assert rep["rc"] == 0 and _tree(scoped)["d0.txt"] == "MINE"
    assert "그 파일을 다른 이름으로 바꾸면 받습니다" in capsys.readouterr().err
    _can_write(scoped)
    (scoped.root / "d0.txt").rename(scoped.root / "내 것.txt")
    for _ in range(3):
        scoped.run(**HUMAN)
    at = "d0.txt/k/a.txt" if deep else "d0.txt/a.txt"
    assert _tree(scoped)[at] == "THEIRS" and _tree(scoped)["내 것.txt"] == "MINE"
    _same(scoped)


def test_file_here_on_the_name_of_a_replaced_subfolder(scoped):  # noqa: F811
    """폴더 T 를 지우고 같은 이름의 파일을 만들었는데, 웹은 T 안의 U 를 새것으로 바꿨다. 새 U 를 만들려다
    실행마다 실패했다(0.3.7 도 같다)."""
    t = _new(scoped, "T", _work(scoped))
    u = _new(scoped, "U", t)
    _new(scoped, "u.txt", u, b"U")
    _new(scoped, "t.txt", t, b"T")
    scoped.run(**HUMAN)
    _can_write(scoped)                                      # 여기서 지운 t.txt 는 두레이에서도 지운다
    shutil.rmtree(scoped.root / "T")
    (scoped.root / "T").write_bytes(b"HERE")
    _trash(scoped, u)
    _new(scoped, "new.txt", _new(scoped, "U", t), b"NEW")
    for _ in range(3):
        assert scoped.run(**HUMAN)["rc"] == 0
    assert _tree(scoped)["T"] == "HERE" and _remote(scoped)["WORK/T/U/new.txt"] == "NEW"


# ------------------------------------------------ 지우고 다시 만든 폴더에서 나간 것 (2026-12-31 검토)
def _make_again(e, name: str) -> str:
    """폴더를 지우고 같은 이름으로 새로 만들어 새 파일을 넣었다."""
    _trash(e, e.ids[name])
    again = _new(e, name, _work(e))
    _new(e, "새것.txt", again, b"NEW")
    return again


@both_paths
@pytest.mark.parametrize("where", ["새 폴더", "아는 폴더"])
@pytest.mark.parametrize("what", ["file", "folder", "edited"])
def test_moved_out_of_a_folder_that_was_made_again(scoped, monkeypatch, path, where, what):  # noqa: F811
    """F 의 것을 다른 폴더로 옮기고, F 를 지우고, F 를 다시 만들었다. 옮겨 간 폴더의 목록을 한 번 못 읽자
    살아 있는 그것을 이 PC 의 휴지통에 보내거나, 여기서 고친 것을 새 문서로 올렸다."""
    _path_of(scoped, monkeypatch, path)
    if what == "folder":
        u = scoped.ids["U"] = _new(scoped, "U", scoped.ids["F"])
        _new(scoped, "u.txt", u, b"U")
        scoped.run(**HUMAN)
    if where == "새 폴더":
        host = _new(scoped, "N", _work(scoped))
    else:
        host = scoped.ids["G"]
    moved = scoped.ids["U" if what == "folder" else "F/f0.txt"]
    _rename(scoped, moved, scoped.drive.nodes[moved]["name"], host)
    _make_again(scoped, "F")
    if where != "새 폴더":
        _rename(scoped, host, "N")
    if what == "edited":
        _can_write(scoped)
        (scoped.root / "F/f0.txt").write_bytes(b"MINE")
    scoped.drive.fail_list = {host}
    for _ in range(2):
        scoped.run(**HUMAN)
        assert not {"f0.txt", "U", "u.txt"} & {
            n.split("_", 1)[1] for n in os.listdir(scoped.tmp / "recycle")} - (
                {"f0.txt"} if what == "folder" else set())
    scoped.drive.fail_list = set()
    for _ in range(3):
        scoped.run(**HUMAN)
    at = "N/U/u.txt" if what == "folder" else "N/f0.txt"
    assert _tree(scoped)[at] == {"file": "F0", "folder": "U", "edited": "MINE"}[what]
    assert "F/f1.txt" not in _tree(scoped) and _tree(scoped)["F/새것.txt"] == "NEW"
    _same(scoped)


@pytest.mark.parametrize("deleted", [False, True])
def test_folder_made_again_before_the_news_was_read_to_the_end(scoped, monkeypatch, deleted):  # noqa: F811
    """소식이 많아 끊겼고, 옮긴 f0.txt 의 소식은 끊긴 뒤에 있다. 아직 모르는 것이지 지워진 것이 아니다."""
    f0 = scoped.ids["F/f0.txt"]
    if not deleted:
        _rename(scoped, f0, "f0.txt", scoped.ids["G"])
    _trash(scoped, scoped.ids["F"], one_event=True)
    again = _new(scoped, "F", _work(scoped))
    _new(scoped, "새것.txt", again, b"NEW")
    for i in range(6):
        scoped.drive._event(scoped.ids[f"d{i}.txt"], "updated")
    if not deleted:
        scoped.drive._event(f0, "updated")
    _cut(monkeypatch, 4)
    scoped.run(**HUMAN)
    assert "0_f0.txt" not in os.listdir(scoped.tmp / "recycle") and "F/f0.txt" in _tree(scoped)
    for _ in range(6):
        scoped.run(**HUMAN)
    assert _tree(scoped).get("G/f0.txt") == (None if deleted else "F0")
    assert not {"F/f0.txt", "F/f1.txt"} & _tree(scoped).keys()      # 정말 지워진 것은 잊지 않는다
    _same(scoped)


def test_moved_here_out_of_a_leftover_subfolder(scoped, monkeypatch):  # noqa: F811
    """F 를 지우고 다시 만든 실행이 새 F 를 못 읽어, 옛 F/U 가 이 PC 에 남았다. 거기서 파일을 옮기면 지워진
    것을 원격에서 옮기려다 실행마다 실패했다(0.3.7 도 같다)."""
    u = _new(scoped, "U", scoped.ids["F"])
    _new(scoped, "u.txt", u, b"U")
    scoped.run(**HUMAN)
    _can_write(scoped)
    _writes_into_the_trash_fail(scoped, monkeypatch)
    _trash(scoped, scoped.ids["F"], one_event=True)
    again = _new(scoped, "F", _work(scoped))
    scoped.drive.fail_list = {again}
    scoped.run(**GRADE)
    scoped.drive.fail_list = set()
    for _ in range(2):
        scoped.run(**GRADE)
    assert (scoped.root / "F/U/u.txt").exists()
    (scoped.root / "F/U/u.txt").rename(scoped.root / "G/u.txt")
    reps = [scoped.run(**HUMAN) for _ in range(4)]
    assert [r["rc"] for r in reps] == [0] * 4 and _remote(scoped)["WORK/G/u.txt"] == "U"


@pytest.mark.parametrize("ends", ["deleted", "found", "never"])
def test_folder_made_again_while_the_old_one_was_not_found(scoped, ends):  # noqa: F811
    """F 를 새 폴더로 옮기고 F 를 새로 만들었는데, 옮겨 간 자리를 못 읽었다. 새 F 의 id 를 바로 기록에 옮겨
    적자, 옛 F 가 지워진 것을 알고도 거기 있던 것이 이 PC 에 영영 남았다(무작위 검사에서 재현)."""
    host = _new(scoped, "N", _work(scoped))
    _rename(scoped, scoped.ids["F"], "F", host)
    again = _new(scoped, "F", _work(scoped))
    _new(scoped, "새것.txt", again, b"NEW")
    scoped.drive.fail_list = {host}
    scoped.run(**HUMAN)
    assert "F/f0.txt" in _tree(scoped)
    if ends == "never":                                     # 늘 못 읽는 데로 갔다 — 새 F 의 일은 이어진다
        _can_write(scoped)
        (scoped.root / "F/내 것.txt").write_bytes(b"MINE")
        for _ in range(3):
            scoped.run(**HUMAN)
        assert _remote(scoped)["WORK/F/내 것.txt"] == "MINE" and _tree(scoped)["F/새것.txt"] == "NEW"
        return
    scoped.drive.fail_list = set()
    if ends == "deleted":
        _trash(scoped, scoped.ids["F"], one_event=True)
    for _ in range(4):
        scoped.run(**HUMAN)
    assert _tree(scoped).get("N/F/f0.txt") == (None if ends == "deleted" else "F0")
    _same(scoped)
