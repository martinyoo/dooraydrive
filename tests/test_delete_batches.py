"""무인 임계를 넘은 삭제 — 창에서 묻고, '예'면 조금씩 나눠 지운다 (2026-12-30 사용자 요구).

--max-auto-deletes(기본 5건)를 넘은 삭제는 계획에서 삭제만 떼어 두고 끝났다. 화면에는
"사람 실행에서 처리"라고만 찍혀, 같은 9건이 30분마다 밤새 반복됐다(spri2026 실측). 게다가
**원격에서** 지워진 항목은 미루는 순간 잊혔다 — changes 의 deleted 는 한 번만 오는데 커서는
전진하므로, 다음 실행은 무인이든 사람이든 0건으로 봤다(WRITING 9·14·31건이 각각 한 번만
나오고 사라졌다).

지키는 것:
  1. 미룬 원격 삭제는 지울 때까지(또는 원격에서 되살아날 때까지) 매 실행 다시 보인다.
  2. 사람이 본 항목만 지운다. 목록에 없던 것·그 사이 바뀐 것은 언제나 남긴다.
  3. 한 묶음은 무인 임계 이하다. 폴더는 쪼개지 않는다. 묶음 사이에 멈출 수 있다.
  4. 기본값은 '아니오'이고, 묻는 일이 루프를 붙잡지 않는다.
"""
from __future__ import annotations

import contextlib
import dataclasses
import importlib.util
import json
import os
import shutil
import sys
from pathlib import Path

import pytest
import typer

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from dooray_sync import config as cfg                            # noqa: E402
from dooray_sync.api.client import DoorayApiError                # noqa: E402
from dooray_sync.api.models import ChangeItem, Cursor            # noqa: E402
from dooray_sync.auto import keys, notify, runner                # noqa: E402
from dooray_sync.auto.state import AutoState                     # noqa: E402
from dooray_sync.cli import main as cli_main                     # noqa: E402
from dooray_sync.core.remote import RemoteCollector              # noqa: E402
from dooray_sync.store.db import (                           # noqa: E402
    META_LEFT_BEHIND, META_UNDONE_LOCAL_TRASH, Store)
from dooray_sync.util.paths import ext_path                      # noqa: E402
from tests.test_m2 import _FakeDrive                             # noqa: E402

_SH = None


def _sync_here():
    global _SH
    if _SH is None:
        spec = importlib.util.spec_from_file_location(
            "sync_here_batches_under_test", REPO / "tools" / "sync_here.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _SH = mod
    return _SH


# ==========================================================================
# 1) CLI — 델타 실행을 실제로 돌린다(전체 순회만 도는 가짜로는 유실이 안 보인다)
# ==========================================================================
class _DeltaDrive(_FakeDrive):
    """changes 를 흉내 내는 드라이브 — deleted 는 **한 번만**, 커서 뒤의 것만 온다."""

    def __init__(self) -> None:
        super().__init__()
        self.events: list[ChangeItem] = []
        self.rev = 10
        self.listed: list[str] = []
        self.fail_list: set[str] = set()
        self.fail_meta: set[str] = set()

    def _event(self, fid: str, change: str) -> None:
        n = self.nodes[fid]
        self.rev += 1
        if change == "deleted":
            ev = ChangeItem(revision=self.rev, change_type="deleted", file_id=fid,
                            file_type=n["type"])
        else:
            meta = self.get_file_meta("d", fid)
            ev = ChangeItem(revision=self.rev, change_type="updated", file_id=fid,
                            file_type=n["type"], version=n["version"], size=meta.size,
                            name=n["name"], parent_path=meta.parent_path, md5=meta.md5)
        self.events = [e for e in self.events if e.file_id != fid] + [ev]   # net 뷰

    def web_trash(self, fid: str) -> None:
        """다른 PC·웹에서 휴지통으로. 폴더는 하위까지."""
        self.trashed.add(fid)
        self._event(fid, "deleted")
        for n in [n for n in self.nodes.values() if n["parent"] == fid]:
            self.web_trash(n["id"])

    def web_restore(self, fid: str, *, event: bool = False) -> None:
        """웹에서 되살리기. 되살림이 changes 에 오는지는 실측한 적이 없다 — 안 와도 맞아야 한다."""
        self.trashed.discard(fid)
        for n in [n for n in self.nodes.values() if n["parent"] == fid]:
            self.web_restore(n["id"], event=event)
        if event:
            self._event(fid, "updated")

    def iter_changes(self, drive_id, cursor, size=200, max_pages=1000):
        for e in self.events:
            if e.revision > cursor.revision:
                yield e, Cursor(revision=e.revision)

    def advance_to_tip(self, drive_id, cursor):
        return Cursor(revision=self.rev)

    # 목록 응답에는 hash 가 없다(api/models.py 실측) — 가짜가 md5 를 실어 보내면 '크기와 버전만
    # 같은 다른 파일'을 같은 것으로 읽는 결함이 보이지 않는다.
    def iter_children(self, drive_id, parent_id, size=100):
        self.listed.append(parent_id)
        if parent_id in self.fail_list:
            raise DoorayApiError("목록 실패", status=500)
        for rf in super().iter_children(drive_id, parent_id, size):
            yield dataclasses.replace(rf, md5=None)

    def walk(self, drive_id, root_id, base_path=""):
        for rf, full in super().walk(drive_id, root_id, base_path):
            if rf.parent_id in self.fail_list:           # 실제 walk 도 폴더마다 목록을 부른다
                raise DoorayApiError("목록 실패", status=500)
            yield dataclasses.replace(rf, md5=None), full

    def get_file_meta(self, drive_id, file_id):
        if file_id in self.fail_meta:
            raise DoorayApiError("메타 실패", status=503)
        if file_id not in self.nodes:
            raise DoorayApiError("없는 항목", status=404)
        return super().get_file_meta(drive_id, file_id)


class _Env:
    def __init__(self, tmp: Path, drive: _DeltaDrive, run) -> None:
        self.tmp, self.drive, self.run = tmp, drive, run
        self.root = tmp / "local"
        self.ids: dict[str, str] = {}

    def there(self, *names: str) -> list[str]:
        return [n for n in names if (self.root / n).exists()]

    def undone(self) -> list[str]:
        with Store(cfg.db_path("b")) as s:
            return json.loads(s.get_meta(META_UNDONE_LOCAL_TRASH) or "[]")

    def left(self) -> list[list[str]]:
        with Store(cfg.db_path("b")) as s:
            return [x[:2] for x in json.loads(s.get_meta(META_LEFT_BEHIND) or "[]")]


@pytest.fixture()
def env(tmp_path, monkeypatch):
    from dooray_sync.cli import main as cli

    monkeypatch.setenv("DOORAY_API_TOKEN", "테스트토큰" + "x" * 30)
    root = tmp_path / "local"
    os.makedirs(ext_path(root), exist_ok=True)
    trashcan = tmp_path / "recycle"
    os.makedirs(trashcan, exist_ok=True)

    def to_trash(target):
        name = Path(str(target).replace("\\\\?\\", "")).name
        if name in locked:
            raise PermissionError(f"열려 있음: {name}")
        shutil.move(str(target), str(trashcan / f"{len(os.listdir(trashcan))}_{name}"))

    locked: set[str] = set()
    monkeypatch.setattr("dooray_sync.core.executor.send_to_trash", to_trash)

    drive = _DeltaDrive()

    @contextlib.contextmanager
    def fake_api(p, log):
        yield drive

    monkeypatch.setattr(cli, "_drive_api", fake_api)
    cfg.save_config(cfg.Profile(name="b", drive_id="d", local_root=str(root)))
    n = {"i": 0}

    def run(**kw) -> dict:
        n["i"] += 1
        report = tmp_path / f"r{n['i']}.json"
        args = dict(profile="b", dry_run=False, full=False, propagate_deletes=False,
                    allow_bulk_delete=False, md5_probes=200, verbose=False,
                    report_json=str(report), unattended=True)
        args.update(kw)
        rc = 0
        try:
            cli.sync(**args)
        except (SystemExit, typer.Exit) as exc:
            rc = int(getattr(exc, "exit_code", None) or getattr(exc, "code", 0) or 0)
        rep = json.loads(report.read_text(encoding="utf-8")) if report.exists() else {}
        rep["rc"] = rc
        return rep

    e = _Env(tmp_path, drive, run)
    e.locked = locked
    for i in range(8):
        e.ids[f"d{i}.txt"] = drive.put(f"d{i}.txt", "root", f"D{i}".encode())
    folder = e.ids["F"] = drive.put("F", "root", type_="folder")
    for i in range(7):
        e.ids[f"F/f{i}.txt"] = drive.put(f"f{i}.txt", folder, f"F{i}".encode())
    for i in range(40):                      # 대량 삭제(20%)·로컬 붕괴(50%)에 안 걸릴 만큼
        drive.put(f"keep{i}.txt", "root", f"K{i}".encode())
    first = run(unattended=False)
    assert first["rc"] == 0 and first["mode"] == "full"
    return e


GRADE = dict(max_auto_deletes=5, max_auto_delete_mb=50)
SIX = [f"d{i}.txt" for i in range(6)]


def _confirm(tmp: Path, items: list[dict]) -> str:
    path = tmp / "confirmed.json"
    path.write_text(json.dumps({"items": items}, ensure_ascii=False), encoding="utf-8")
    return str(path)


def test_deferred_remote_deletion_is_seen_again_until_done(env):
    """재현된 유실: 원격에서 지운 6건을 한 번 미루면 다음 실행부터 0건이었다."""
    for n in SIX:
        env.drive.web_trash(env.ids[n])
    for _ in range(3):
        rep = env.run(**GRADE)
        assert rep["mode"] == "delta" and rep["deletes"]["deferred"] == 6
    assert env.there(*SIX) == SIX
    rep = env.run(unattended=False)                      # 사람 실행은 임계가 없다
    assert rep["deletes"]["done"] == 6 and env.there(*SIX) == []
    assert env.undone() == []
    assert env.run(**GRADE)["deletes"]["planned"] == 0


def test_deferred_remote_folder_deletion_is_seen_again(env):
    env.drive.web_trash(env.ids["F"])
    assert env.run(**GRADE)["deletes"]["deferred"] == 8
    rep = env.run(**GRADE)
    assert rep["deletes"]["deferred"] == 8               # 폴더 1 + 파일 7
    assert env.there("F", "F/f0.txt") == ["F", "F/f0.txt"]


def test_full_pass_also_remembers_what_it_deferred(env):
    for n in SIX:
        env.drive.web_trash(env.ids[n])
    assert env.run(full=True, **GRADE)["deletes"]["deferred"] == 6
    assert env.run(**GRADE)["deletes"]["deferred"] == 6


@pytest.mark.parametrize("event", [False, True])
def test_restoring_on_the_web_cancels_the_waiting_deletion(env, event):
    """지우지 말라는 가장 자연스러운 답은 두레이 웹에서 되살리는 것이다. 되살림이 changes 에
    오든 안 오든 로컬을 지우면 안 된다."""
    for n in SIX:
        env.drive.web_trash(env.ids[n])
    env.run(**GRADE)
    for n in SIX[:2]:
        env.drive.web_restore(env.ids[n], event=event)
    rep = env.run(unattended=False)
    assert rep["deletes"]["done"] == 4
    assert env.there(*SIX) == SIX[:2]
    assert env.run(**GRADE)["deletes"]["planned"] == 0


def test_restored_folder_takes_its_children_with_it(env):
    env.drive.web_trash(env.ids["F"])
    env.run(**GRADE)
    env.drive.web_restore(env.ids["F"])
    rep = env.run(unattended=False)
    assert rep["deletes"]["planned"] == 0 and env.there("F/f0.txt") == ["F/f0.txt"]


def test_file_trashed_on_its_own_stays_deleted_when_only_the_folder_comes_back(env):
    env.drive.web_trash(env.ids["F/f0.txt"])
    env.drive.web_trash(env.ids["F"])
    env.run(**GRADE)
    env.drive.trashed -= {env.ids[k] for k in env.ids if k.startswith("F") and k != "F/f0.txt"}
    env.run(unattended=False)
    assert env.there("F/f0.txt", "F/f1.txt") == ["F/f1.txt"]


@pytest.mark.parametrize("unattended", [True, False])
def test_unreadable_listing_neither_forgets_nor_deletes(env, unattended):
    """목록을 못 읽은 것은 '되살아났다'의 증거도, 지워도 된다는 증거도 아니다."""
    for n in SIX:
        env.drive.web_trash(env.ids[n])
    env.run(**GRADE)
    for n in SIX[:3]:
        env.drive.web_restore(env.ids[n])                # 되살림이 changes 에 안 온 경우
    env.drive.fail_list.add("root")
    rep = env.run(unattended=unattended)
    assert env.there(*SIX) == SIX and len(env.undone()) == 6 and rep["deletes"]["open"] == 6
    env.drive.fail_list.clear()
    env.run(unattended=False)
    assert env.there(*SIX) == SIX[:3] and env.undone() == []


def test_renaming_the_folder_does_not_forget_the_deletion_inside(env):
    """삭제와 상위 폴더 개명이 겹치면 레코드의 경로가 바뀐다 — id 로 찾아야 잊지 않는다."""
    env.drive.web_trash(env.ids["F/f0.txt"])
    env.drive.nodes[env.ids["F"]]["name"] = "G"
    env.drive._event(env.ids["F"], "updated")
    env.run(unattended=False)
    env.run(unattended=False)
    assert env.there("G/f0.txt", "G/f1.txt") == ["G/f1.txt"] and env.undone() == []


def test_one_failed_read_does_not_forget(env, monkeypatch):
    """백신이 잠깐 잡고 있던 파일 — 그 실행의 판정은 '모름'이지만 삭제는 이미 봤다."""
    from dooray_sync.core.scanner import LocalScanner

    for n in SIX:
        env.drive.web_trash(env.ids[n])
    env.run(**GRADE)
    os.utime(env.root / "d0.txt", (1, 1))                # mtime 만 바뀜 → 해시를 다시 잰다
    real = LocalScanner.fill_md5

    def locked(self, entry):
        if entry.rel_path == "d0.txt":
            raise PermissionError("잠김")
        return real(self, entry)

    monkeypatch.setattr(LocalScanner, "fill_md5", locked)
    env.run(unattended=False)
    assert env.there(*SIX) == ["d0.txt"]
    monkeypatch.setattr(LocalScanner, "fill_md5", real)
    env.run(unattended=False)
    assert env.there(*SIX) == [] and env.undone() == []


def test_init_again_keeps_what_is_waiting(env, monkeypatch):
    from dooray_sync.cli import main as cli
    from typer.testing import CliRunner

    monkeypatch.setattr(cli, "_collect_drives", lambda drive: [
        {"id": "d", "name": "드라이브"}])
    for n in SIX:
        env.drive.web_trash(env.ids[n])
    env.run(**GRADE)
    r = CliRunner().invoke(cli.app, ["init", "-p", "b", "--drive-id", "d", "--local-root",
                                     str(env.root), "--force"])
    assert r.exit_code == 0, r.output
    assert env.run(**GRADE)["deletes"]["deferred"] == 6


def test_local_edit_while_waiting_wins(env):
    """기다리는 동안 로컬에서 고친 파일은 지우지 않고 다시 올린다(보존 승리)."""
    for n in SIX:
        env.drive.web_trash(env.ids[n])
    env.run(**GRADE)
    with open(env.root / "d0.txt", "wb") as f:
        f.write(b"EDITED-LOCALLY")
    rep = env.run(unattended=False)
    assert rep["deletes"]["done"] == 5 and env.there("d0.txt") == ["d0.txt"]
    alive = [n for n in env.drive.alive("root") if n["name"] == "d0.txt"]
    assert alive and alive[0]["content"] == b"EDITED-LOCALLY"


def test_locked_file_is_remembered_too(env):
    """열려 있어 못 지운 파일도 '지우지 못한 원격 삭제'다 — 다음 실행이 다시 시도한다."""
    env.drive.web_trash(env.ids["d0.txt"])
    env.locked.add("d0.txt")
    rep = env.run(**GRADE)
    assert rep["deletes"]["done"] == 0 and rep["deletes"]["failed"] == 1
    env.locked.clear()
    assert env.run(**GRADE)["deletes"]["done"] == 1
    assert env.there("d0.txt") == []


@pytest.mark.parametrize("event", [True, False])
@pytest.mark.parametrize("unattended", [True, False])
def test_uploaded_again_under_the_same_name_is_alive(env, event, unattended):
    """되살리는 대신 다시 올리면 id 가 새것이다. 옛 id 만 견주면 살아 있는 파일을 지운다 —
    커서가 지나가 다시 받지도 않는다(재검토에서 재현, 0.3.6 에는 없던 결함)."""
    for n in SIX:
        env.drive.web_trash(env.ids[n])
    env.run(**GRADE)
    for i, n in enumerate(SIX[:4]):
        new = env.drive.put(n, "root", f"D{i}".encode())
        if event:
            env.drive._event(new, "updated")
    kw = GRADE if unattended else {}
    for _ in range(4):
        env.run(unattended=unattended, **kw)
    assert env.there(*SIX[:4]) == SIX[:4]
    waiting = 2 if unattended else 0                     # 정말 지워진 2건(기준선 1% 임계)
    assert len(env.there(*SIX[4:])) == len(env.undone()) == waiting


def test_uploaded_again_but_the_download_failed_once(env):
    for n in SIX:
        env.drive.web_trash(env.ids[n])
    env.run(**GRADE)
    env.drive._event(env.drive.put("d0.txt", "root", b"NEWER"), "updated")
    env.drive.fail_download_once = True
    assert env.run(unattended=False)["rc"] == 1
    assert (env.root / "d0.txt").exists()
    env.run(unattended=False)
    env.run(unattended=False)
    assert (env.root / "d0.txt").read_bytes() == b"NEWER", "받기가 한 번 실패한 뒤 다시 오지 않는다"


def _again(env, name: str, content: bytes, parent: str = "root") -> str:
    """웹에서 지우고 같은 이름으로 다시 올린다 — 새 id."""
    old = [n["id"] for n in env.drive.alive(parent) if n["name"] == name]
    for fid in old:
        env.drive.web_trash(fid)
    fid = env.drive.put(name, parent, content)
    env.drive._event(fid, "updated")
    return fid


def _rec(env, path: str):
    with Store(cfg.db_path("b")) as s:
        return s.get_by_path("d", path)


@pytest.mark.parametrize("deferred_first", [False, True])
def test_held_conflict_does_not_become_a_silent_overwrite(env, deferred_first):
    """동료가 지우고 다른 내용으로 다시 올린 파일을 이 PC 에서도 고쳤다. 무인 실행은 충돌을
    보류하는데, 그때 새 id 를 '아는 것'으로 적으면 다음 틱이 동료 것을 덮는다."""
    if deferred_first:
        for n in SIX:
            env.drive.web_trash(env.ids[n])
        env.run(**GRADE)
    new = _again(env, "d0.txt", b"COLLEAGUE")
    (env.root / "d0.txt").write_bytes(b"MY EDIT, longer")
    for _ in range(4):
        env.run(**GRADE)
        assert env.drive.nodes[new]["content"] == b"COLLEAGUE", "보류한 충돌을 다음 틱이 덮었다"
    env.run(unattended=False)                            # 사람이 돌리면 양쪽 다 남는다
    alive = {n["content"] for n in env.drive.alive("root")}
    assert {b"COLLEAGUE", b"MY EDIT, longer"} <= alive


def test_download_failed_then_edited_then_meta_failed(env):
    new = _again(env, "d0.txt", b"COLLEAGUE")
    env.drive.fail_download_once = True
    env.run(**GRADE)
    (env.root / "d0.txt").write_bytes(b"MY EDIT")
    env.drive.fail_meta.add(new)
    env.run(**GRADE)
    env.drive.fail_meta.clear()
    env.run(**GRADE)
    assert env.drive.nodes[new]["content"] == b"COLLEAGUE"
    assert (env.root / "d0.txt").read_bytes() == b"MY EDIT"


def test_folder_with_an_unseen_remote_file_waits(env):
    """받기가 실패한 새 파일이 든 폴더를 이 PC 에서 지웠다. 그 파일을 다시 확인하지 못한
    실행이 폴더째 휴지통에 보내면, 아무도 본 적 없는 동료의 파일이 함께 간다."""
    new = _again(env, "f0.txt", b"COLLEAGUE", env.ids["F"])
    env.drive.fail_download_once = True
    env.run(**GRADE)
    shutil.rmtree(env.root / "F")
    env.drive.fail_meta.add(new)
    env.drive.fail_list.add(env.ids["F"])                # 목록으로도 확인하지 못한다
    for kw in (GRADE, dict(unattended=False), dict(dry_run=True)):
        rep = env.run(allow_bulk_delete=True, **{**dict(unattended=True), **kw})
        assert not {new, env.ids["F"]} & env.drive.trashed and rep["deletes"]["open"] > 0
    assert not [i for i in rep["deletes"]["items"] if i["path"] == "F"]     # 묻지도 않는다
    env.drive.fail_meta.clear()
    env.drive.fail_list.clear()
    for _ in range(3):
        env.run(unattended=False, allow_bulk_delete=True)
    assert (env.root / "F" / "f0.txt").read_bytes() == b"COLLEAGUE"          # 보존이 이긴다


def test_same_size_again_in_a_folder_deleted_here(env):
    """목록만 보면 옛 파일과 구별되지 않는다(버전 1·크기 같음·hash 없음). 이 PC 에서 폴더를
    지웠어도 본 적 없는 새 파일이 든 폴더를 휴지통에 보내지 않는다."""
    new = _again(env, "f0.txt", b"X0", env.ids["F"])
    shutil.rmtree(env.root / "F")
    env.run(full=True, unattended=False, allow_bulk_delete=True)
    for _ in range(2):
        env.run(unattended=False, allow_bulk_delete=True)
    assert not {new, env.ids["F"]} & env.drive.trashed
    assert (env.root / "F" / "f0.txt").read_bytes() == b"X0"


def test_same_content_again_needs_no_transfer(env):
    new = _again(env, "d0.txt", b"D0")
    env.run(**GRADE)
    rec = _rec(env, "d0.txt")
    assert (rec.file_id, rec.remote_version, rec.sync_status) == (new, 1, "synced")
    (env.root / "d0.txt").write_bytes(b"MY EDIT")        # 이제 평소의 수정이다 — 올라간다
    env.run(**GRADE)
    assert env.drive.nodes[new]["content"] == b"MY EDIT"


@pytest.mark.parametrize("full", [True, False])
@pytest.mark.parametrize("edit_first", [True, False])
def test_same_size_is_not_the_same_content(env, full, edit_first):
    """폴더째 새로 만들어 이름을 맞추면 목록으로만 보인다(hash 없음) — 버전 1, 크기 2 로
    옛 파일과 똑같지만 내용은 다르다."""
    env.drive.web_trash(env.ids["F"])
    folder = env.drive.put("tmp", "root", type_="folder")
    new = env.drive.put("f0.txt", folder, b"X0")
    env.drive.nodes[folder]["name"] = "F"
    env.drive._event(new, "updated")
    env.drive._event(folder, "updated")
    if edit_first:
        (env.root / "F" / "f0.txt").write_bytes(b"MY EDIT")
    env.run(full=full, **GRADE)
    if not edit_first:
        env.run(**GRADE)
        assert (env.root / "F" / "f0.txt").read_bytes() == b"X0", "새 내용이 오지 않았다"
        return
    for _ in range(3):
        env.run(**GRADE)
    assert env.drive.nodes[new]["content"] == b"X0"
    assert (env.root / "F" / "f0.txt").read_bytes() == b"MY EDIT"


def _delete_f_and_rename_g_to_f(env) -> str:
    """F 와 G 가 기준선에 있을 때 웹에서 F 를 지우고 G 를 F 로 개명한다."""
    g = env.drive.put("G", "root", type_="folder")
    env.drive._event(g, "updated")
    for n in ("f0.txt", "x1.txt", "x2.txt"):
        env.drive._event(env.drive.put(n, g, b"G-" + n.encode()), "updated")
    env.run(unattended=False)
    assert (env.root / "G" / "x1.txt").exists()
    env.drive.web_trash(env.ids["F"])
    env.drive.nodes[g]["name"] = "F"
    env.drive._event(g, "updated")
    return g


def test_renamed_onto_a_deleted_folder_is_never_trashed(env):
    """한 id 를 두 레코드가 가지면, 빈 로컬 F 를 지운 것이 살아 있는 원격 폴더를 지운다."""
    g = _delete_f_and_rename_g_to_f(env)
    for _ in range(3):
        env.run(**GRADE)
    assert _rec(env, "G") is None or _rec(env, "F") is None or \
        _rec(env, "F").file_id != _rec(env, "G").file_id
    shutil.rmtree(env.root / "F", ignore_errors=True)
    for _ in range(3):
        env.run(**GRADE)
    env.run(unattended=False)
    assert g not in env.drive.trashed
    assert {n["name"] for n in env.drive.alive(g)} == {"f0.txt", "x1.txt", "x2.txt"}


def test_renamed_onto_a_deleted_folder_does_not_take_a_local_edit(env):
    g = _delete_f_and_rename_g_to_f(env)
    (env.root / "F" / "f0.txt").write_bytes(b"MY EDIT")
    for _ in range(4):
        env.run(**GRADE)
    kept = [n["content"] for n in env.drive.nodes.values()
            if n["parent"] == g and n["name"] == "f0.txt" and n["id"] not in env.drive.trashed]
    assert kept == [b"G-f0.txt"]


def test_folder_made_again_keeps_the_new_file_and_drops_the_old_ones(env):
    env.drive.web_trash(env.ids["F"])
    env.run(**GRADE)
    again = env.drive.put("F", "root", type_="folder")
    env.drive._event(again, "updated")
    env.drive._event(env.drive.put("f0.txt", again, b"F0"), "updated")
    env.drive._event(env.drive.put("new.txt", again, b"NEW"), "updated")
    for _ in range(2):
        env.run(**GRADE)                                 # 옛것 6건은 임계를 넘어 기다린다
    env.run(unattended=False)
    env.run(unattended=False)
    assert env.there("F/f0.txt", "F/new.txt", "F/f1.txt") == ["F/f0.txt", "F/new.txt"]
    assert env.undone() == []
    (env.root / "F" / "mine.txt").write_bytes(b"M")      # 새 폴더로 올라간다(옛 폴더는 휴지통)
    env.run(unattended=False)
    assert "mine.txt" in [n["name"] for n in env.drive.alive(again)]


def test_restored_under_a_name_this_pc_cannot_hold(env):
    for n in SIX:
        env.drive.web_trash(env.ids[n])
    env.run(**GRADE)
    fid = env.ids["d0.txt"]
    env.drive.web_restore(fid)
    env.drive.nodes[fid].update(name="보고: 최종.txt", parent=env.ids["F"])
    env.drive._event(fid, "updated")
    env.run(unattended=False)
    env.run(unattended=False)
    assert env.there("d0.txt", "d1.txt") == ["d0.txt"], "살아 있는 것을 보고도 지웠다"


def test_moved_out_of_scope_is_not_a_deletion_anymore():
    from types import SimpleNamespace

    from dooray_sync.cli import main as cli
    from dooray_sync.core.remote import RemoteView

    base = {"d0.txt": SimpleNamespace(file_id="N1", sync_status="synced")}
    for view in (RemoteView(moved_out_keys={"d0.txt"}),):
        assert cli._seen_deleted_ids(view, base, do_delete=True, previous=["N1"],
                                     restored=set()) == []
    assert cli._seen_deleted_ids(RemoteView(), base, do_delete=True, previous=["N1"],
                                 restored=set()) == ["N1"]


def test_swapped_names_are_still_a_move_not_a_new_id(env, monkeypatch):
    from dooray_sync.cli import main as cli

    followed, real = [], cli._follow_new_ids
    monkeypatch.setattr(cli, "_follow_new_ids", lambda *a: followed.append(real(*a)) or followed[-1])
    a, b = env.ids["d0.txt"], env.ids["d1.txt"]
    env.drive.nodes[a]["name"], env.drive.nodes[b]["name"] = "d1.txt", "d0.txt"
    for fid in (a, b):
        env.drive.nodes[fid]["version"] += 1
        env.drive._event(fid, "updated")
    env.run(unattended=False)
    env.run(unattended=False)
    assert {(env.root / n).read_bytes() for n in ("d0.txt", "d1.txt")} == {b"D0", b"D1"}
    assert not env.drive.trashed and followed[0] == 0, "옛 id 가 옆자리에 살아 있는데 갈아 끼웠다"


@pytest.mark.parametrize("full", [False, True])
def test_renamed_away_and_replaced_is_a_move_too(env, monkeypatch, full):
    """옛 파일은 새 이름으로 살아 있고 그 자리에 다른 파일이 왔다 — 옛 레코드는 이동의 것이고,
    새 파일은 같은 실행에서 온다(0.3.7 까지는 전체 순회를 두 번 해야 왔다)."""
    from dooray_sync.cli import main as cli

    followed, real = [], cli._follow_new_ids
    monkeypatch.setattr(cli, "_follow_new_ids", lambda *a: followed.append(real(*a)) or followed[-1])
    old = env.ids["d0.txt"]
    env.drive.nodes[old]["name"] = "옮김.txt"
    env.drive._event(old, "updated")
    env.drive._event(env.drive.put("d0.txt", "root", b"NEW"), "updated")
    env.run(unattended=False, full=full)
    assert followed[0] == 0
    assert (env.root / "옮김.txt").read_bytes() == b"D0"
    assert (env.root / "d0.txt").read_bytes() == b"NEW" and not env.drive.trashed
    assert env.run()["outcome"] == "no_changes" and env.left() == []


# --- 본 것을 반영하지 못했으면 커서와 함께 적어 둔다(cli._left_behind) ------------------
def _rename(env, fid: str, name: str) -> None:
    env.drive.nodes[fid]["name"] = name
    env.drive._event(fid, "updated")


def _put(env, name: str, content: bytes = b"", parent: str = "root", type_: str = "file") -> str:
    fid = env.drive.put(name, parent, content, type_)
    env.drive._event(fid, "updated")
    return fid


def _tree(env) -> dict:
    return {p.relative_to(env.root).as_posix(): p.read_bytes() if p.is_file() else None
            for p in env.root.rglob("*") if p.name != ".dooraysync_tmp"}      # 가짜는 안 치운다


def _remote_tree(env) -> dict:
    return {full.strip("/"): env.drive.nodes[rf.id]["content"] if rf.type == "file" else None
            for rf, full in env.drive.walk("d", "root")}


def _converged(env) -> bool:
    """델타만으로 양쪽이 같아졌고, 더 볼 것도 남지 않았다."""
    return _tree(env) == _remote_tree(env) and env.left() == [] and not env.drive.trashed


@pytest.mark.parametrize("local", ["same", "gone", "edited", "edited_both"])
def test_new_file_under_the_old_name_arrives_by_delta(env, local):
    old = env.ids["d0.txt"]
    if local == "gone":
        (env.root / "d0.txt").unlink()
    elif local.startswith("edited"):
        (env.root / "d0.txt").write_bytes(b"MY EDIT")
    if local == "edited_both":
        env.drive.nodes[old].update(content=b"REMOTE EDIT", version=2)
    _rename(env, old, "옮김.txt")
    new = _put(env, "d0.txt", b"NEW")
    for _ in range(4):
        env.run(unattended=False)
        assert env.drive.nodes[new]["content"] == b"NEW", "본 적 없는 원격 파일을 덮었다"
    assert _converged(env)
    kept = {n["content"] for n in env.drive.alive("root")}
    want = {"same": {b"D0"}, "gone": {b"D0"}, "edited": {b"MY EDIT"},
            "edited_both": {b"MY EDIT", b"REMOTE EDIT"}}[local]
    assert want | {b"NEW"} <= kept


@pytest.mark.parametrize("opts", [GRADE, dict(unattended=False)], ids=["loop", "person"])
def test_safe_save_from_another_pc_arrives(env, opts):
    """편집기의 안전 저장: 옛 파일을 비켜 두고 → 그 이름으로 새로 쓰고 → 비켜 둔 것을 지운다.
    deleted 는 id 만 오고 맨 나중이라, 이름으로 풀면 방금 본 새 파일을 지운 것으로 읽었다."""
    old = env.ids["d0.txt"]
    _rename(env, old, "d0.bak")
    _put(env, "d0.txt", b"NEW")
    env.drive.web_trash(old)
    env.run(**opts)
    assert (env.root / "d0.txt").read_bytes() == b"NEW"
    assert env.run(**opts)["outcome"] == "no_changes" and env.left() == env.undone() == []
    assert _tree(env) == _remote_tree(env) and env.drive.trashed == {old}


@pytest.mark.parametrize("comes", ["moved", "folder"])
def test_the_old_one_goes_first_when_the_place_must_be_free(env, comes):
    """비켜 둔 자리에 이 PC 가 아는 파일이 옮겨 왔거나 폴더가 왔다. 옛것을 지운 뒤에야 놓을 수
    있으므로 삭제부터 반영하고, 온 것은 다음 실행에서 놓는다."""
    old = env.ids["d0.txt"]
    _rename(env, old, "d0.bak")
    if comes == "moved":
        _rename(env, env.ids["d1.txt"], "d0.txt")
    else:
        _put(env, "n.txt", b"N", _put(env, "d0.txt", type_="folder"))
    env.drive.web_trash(old)
    for _ in range(2):
        assert not env.run(**GRADE).get("failures")
    assert _tree(env) == _remote_tree(env) and env.left() == env.undone() == []
    assert env.drive.trashed == {old}


def test_folder_replaced_then_the_old_one_deleted(env):
    """폴더도 같다 — 옛 폴더와 그 안의 것이 지워졌다는 말이 새 폴더와 그 안의 것을 가리지 않는다."""
    old = env.ids["F"]
    _rename(env, old, "F-옛")
    new = _put(env, "F", type_="folder")
    name = next(n["name"] for n in env.drive.nodes.values() if n["parent"] == old)
    _put(env, name, b"NEW", new)
    env.drive.web_trash(old)
    for _ in range(3):
        env.run(unattended=False)
    assert (env.root / "F" / name).read_bytes() == b"NEW"
    assert _tree(env) == _remote_tree(env) and env.left() == []


@pytest.mark.parametrize("kw", [dict(unattended=False), GRADE])
def test_folder_renamed_away_and_made_again_arrives(env, kw):
    """폴더가 떠난 자리에 새 폴더 — 그 아래는 이동과 겹쳐 미루므로 다음 실행에 온다."""
    _rename(env, env.ids["F"], "G")
    again = _put(env, "F", type_="folder")
    deep = _put(env, "안", parent=again, type_="folder")
    for parent, name in ((again, "n.txt"), (again, "f0.txt"), (deep, "깊이.txt")):
        _put(env, name, b"NEW-" + name.encode(), parent)
    env.run(**kw)
    assert env.left() == [[again, "F"]], "폴더는 맨 위 하나만 적는다"
    env.run(**kw)
    assert _converged(env) and env.there("G/f0.txt", "F/f0.txt") == ["G/f0.txt", "F/f0.txt"]


@pytest.mark.parametrize("was, now", [("F", "file"), ("d0.txt", "folder")])
def test_replaced_by_the_other_type(env, was, now):
    _rename(env, env.ids[was], "옮김")
    new = _put(env, was, b"NEW" if now == "file" else b"", type_=now)
    if now == "folder":
        _put(env, "n.txt", b"N", new)
    for _ in range(3):
        env.run(unattended=False)
    assert _converged(env)


def test_blocked_move_never_covers_the_old_file(env):
    """옮길 자리에 이 PC 의 파일이 있어 이동이 막혔다 — 옛 자리는 비지 않았으니 새 파일로 덮지
    않고, 자리가 나면 둘 다 온다."""
    (env.root / "옮김.txt").write_bytes(b"LOCAL ONLY")
    _rename(env, env.ids["d0.txt"], "옮김.txt")
    _put(env, "d0.txt", b"NEW")
    for _ in range(3):
        assert env.run(**GRADE)["plan"]["counts"] == {"LOCAL_MOVE": 1}      # 막힐 받기는 안 세운다
        assert (env.root / "d0.txt").read_bytes() == b"D0"
        assert (env.root / "옮김.txt").read_bytes() == b"LOCAL ONLY"
    os.replace(env.root / "옮김.txt", env.root / "내것.txt")
    for _ in range(3):
        env.run(**GRADE)
    assert _converged(env) and (env.root / "d0.txt").read_bytes() == b"NEW"


def test_left_behind_folder_waits_until_the_old_file_is_gone(env):
    """막힌 이동의 옛 자리에 폴더가 왔고, 그 뒤 옛 파일이 지워졌다. 적어 둔 폴더를 먼저 넣으면
    한 번만 오는 deleted 가 덮여, 옛 파일이 남아 폴더를 영영 막는다."""
    (env.root / "옮김.txt").write_bytes(b"LOCAL ONLY")
    _rename(env, env.ids["d0.txt"], "옮김.txt")
    new = _put(env, "d0.txt", b"", type_="folder")
    _put(env, "n.txt", b"N", new)
    env.run(**GRADE)
    assert (env.root / "d0.txt").read_bytes() == b"D0"
    env.drive.web_trash(env.ids["d0.txt"])
    for _ in range(3):
        env.run(unattended=False)
    assert _tree(env) == _remote_tree(env) and env.left() == []
    assert (env.root / "d0.txt" / "n.txt").read_bytes() == b"N"
    assert env.drive.trashed == {env.ids["d0.txt"]}      # 이 PC 가 원격에서 더 지운 것은 없다


def _revisit(env, new, *, probe):
    return RemoteCollector(env.drive, "d", "", "root").delta(
        Cursor(revision=env.drive.rev), known_by_file_id={probe: "d0.txt"},
        probe_file_ids=[probe], revisit=[(new, "d0.txt")])


def test_a_trashed_file_does_not_hide_what_is_there_now(env):
    """휴지통에 든 옛 파일의 메타가 옛 자리를 그대로 말해도, 방금 읽은 목록을 따른다."""
    old = env.ids["d0.txt"]
    env.drive.web_trash(old)
    new = _put(env, "d0.txt", b"NEW")
    view = _revisit(env, new, probe=old)
    assert view.entries["d0.txt"].file_id == new and view.unrevisited == []


def test_two_live_files_of_one_name_wait(env):
    """둘 다 목록에 있으면 어느 쪽도 덮지 않고 다음 실행에서 다시 본다."""
    old = env.ids["d0.txt"]
    new = _put(env, "d0.txt", b"NEW")
    view = _revisit(env, new, probe=old)
    assert view.entries["d0.txt"].file_id == old and view.unrevisited == [(new, "d0.txt")]


def test_chain_of_renames(env):
    _rename(env, env.ids["d1.txt"], "d1-옛.txt")
    _rename(env, env.ids["d0.txt"], "d1.txt")
    _put(env, "d0.txt", b"NEW")
    for _ in range(3):
        env.run(unattended=False)
    assert _converged(env)


def test_download_failed_after_the_move(env):
    _rename(env, env.ids["d0.txt"], "옮김.txt")
    _put(env, "d0.txt", b"NEW")
    env.drive.fail_download_once = True
    assert env.run(unattended=False)["rc"] == 1
    env.run(unattended=False)
    assert _converged(env)


def test_file_moved_out_of_a_renamed_folder(env):
    env.drive.nodes[env.ids["F/f0.txt"]]["parent"] = "root"
    env.drive._event(env.ids["F/f0.txt"], "updated")
    _rename(env, env.ids["F"], "G")
    for _ in range(2):
        env.run(unattended=False)
    assert _converged(env) and env.there("f0.txt", "G/f0.txt") == ["f0.txt"]


def test_renamed_here_and_replaced_there(env):
    """이 PC 에서 개명하는 사이 동료가 지우고 같은 이름으로 다시 올렸다. 휴지통에 든 옛 파일을
    개명하면 새 파일은 가려지고, 이 PC 의 파일은 다음 전체 순회에서 로컬 휴지통에 갔다."""
    os.replace(env.root / "d0.txt", env.root / "내이름.txt")
    _again(env, "d0.txt", b"NEW")
    env.drive.trashed.clear()                            # _converged 가 볼 것은 이 뒤의 삭제다
    env.drive.nodes.pop(env.ids["d0.txt"])
    for full in (False, False, True):
        env.run(unattended=False, full=full)
    assert _converged(env) and (env.root / "내이름.txt").read_bytes() == b"D0"


def test_both_new_conflict_held_unattended_reaches_the_person(env):
    """무인 실행이 '사람 실행에서 처리'라고 미룬 충돌을 사람 실행이 못 봤다."""
    new = _put(env, "X.txt", b"THEIRS")
    (env.root / "X.txt").write_bytes(b"MINE, longer")
    for _ in range(3):
        assert env.run(**GRADE)["conflicts_deferred"] == 1
        assert (env.root / "X.txt").read_bytes() == b"MINE, longer"
        assert env.drive.nodes[new]["content"] == b"THEIRS"
    for _ in range(2):
        env.run(unattended=False)
    assert _converged(env) and {b"THEIRS", b"MINE, longer"} <= set(_tree(env).values())


def test_remote_edit_of_a_file_the_scan_could_not_read(env, monkeypatch):
    from types import SimpleNamespace

    from dooray_sync.core.scanner import LocalScanner

    fid, real = env.ids["d0.txt"], LocalScanner.scan
    env.drive.nodes[fid].update(content=b"V2", version=2)
    env.drive._event(fid, "updated")

    def scan(self):
        out = real(self)
        out.pop("d0.txt")
        self.skipped.append(SimpleNamespace(rel_path="d0.txt", reason="잠김"))
        return out

    monkeypatch.setattr(LocalScanner, "scan", scan)
    env.run(**GRADE)
    monkeypatch.setattr(LocalScanner, "scan", real)
    env.run(**GRADE)
    assert _converged(env) and (env.root / "d0.txt").read_bytes() == b"V2"


def test_unlisted_folder_is_listed_again(env):
    """폴더 이벤트를 받고 하위 목록을 못 읽었다. 폴더만 만들고 잊으면 안의 것이 안 온다."""
    h = env.drive.put("H", "root", type_="folder")
    env.drive.put("h.txt", h, b"H")                      # 하위에는 이벤트가 없다(R8)
    env.drive._event(h, "updated")
    env.drive.fail_list.add(h)
    env.run(**GRADE)
    assert env.there("H", "H/h.txt") == ["H"] and env.left() == [[h, "H"]]
    shutil.rmtree(env.root / "H")                        # 못 본 것이 든 폴더는 원격에서 안 지운다
    env.run(unattended=False)
    assert h not in env.drive.trashed
    env.drive.fail_list.clear()
    for _ in range(3):
        env.run(unattended=False)
    assert h not in env.drive.trashed and (env.root / "H" / "h.txt").read_bytes() == b"H"


# 적어 둔 것이 그 사이 바뀌었을 때 — 지금 상태만 믿는다
def _left_x(env) -> str:
    """이 PC 에 반영하지 못한 새 파일 F/x.txt 하나를 남긴다."""
    x = _put(env, "x.txt", b"X", env.ids["F"])
    (env.root / "F" / "x.txt").write_bytes(b"MINE, longer")
    env.run(**GRADE)
    assert env.left() == [[x, "F/x.txt"]]
    (env.root / "F" / "x.txt").unlink()
    return x


def test_left_behind_then_trashed_does_not_come_back(env):
    env.drive.web_trash(_left_x(env))
    env.run(unattended=False)
    assert env.there("F/x.txt") == [] and env.left() == []


def test_left_behind_then_its_folder_trashed(env):
    """상위 폴더만 deleted 로 오고 안의 새 파일에는 아무 말이 없을 때."""
    x = _left_x(env)
    env.drive.web_trash(env.ids["F"])
    env.drive.events = [e for e in env.drive.events if e.file_id != x]
    for _ in range(2):
        env.run(unattended=False)
    assert env.there("F", "F/x.txt") == [] and env.left() == []


def test_left_behind_then_its_folder_renamed(env):
    _left_x(env)
    _rename(env, env.ids["F"], "G")
    for _ in range(2):
        env.run(unattended=False)
    assert _converged(env) and (env.root / "G" / "x.txt").read_bytes() == b"X"


@pytest.mark.parametrize("which", ["root", "F"])
def test_left_behind_but_the_listing_failed(env, which):
    """확인하지 못한 것은 잊지도 않고, 그것이 든 폴더를 원격 휴지통에 보내지도 않는다."""
    x = _left_x(env)
    shutil.rmtree(env.root / "F")
    env.drive.fail_list.add(env.ids.get(which, which))
    for kw in (GRADE, dict(unattended=False), dict(dry_run=True)):
        env.run(allow_bulk_delete=True, **kw)
        assert env.left() == [[x, "F/x.txt"]] and not env.drive.trashed
    env.drive.fail_list.clear()
    for _ in range(2):
        env.run(unattended=False, allow_bulk_delete=True)
    assert not {x, env.ids["F"]} & env.drive.trashed
    assert (env.root / "F" / "x.txt").read_bytes() == b"X"


def test_trashing_from_here_is_not_left_behind(env):
    """이 PC 가 지운 것을 '반영하지 못했다'고 적으면 다음 실행이 되받을 수 있다."""
    (env.root / "d0.txt").unlink()
    shutil.rmtree(env.root / "F")
    env.run(unattended=False)
    assert {env.ids["d0.txt"], env.ids["F"]} <= env.drive.trashed and env.left() == []


@pytest.mark.parametrize("junk", ["{깨짐", '{"a": 1}', '[1, ["x"], null, ["없는id", "d0.txt"]]'])
def test_dry_run_and_corrupt_left_behind_change_nothing(env, junk):
    with Store(cfg.db_path("b")) as s:
        s.set_meta(META_LEFT_BEHIND, junk)
    env.run(dry_run=True)
    with Store(cfg.db_path("b")) as s:
        assert s.get_meta(META_LEFT_BEHIND) == junk
    assert env.run()["outcome"] == "no_changes" and env.left() == [] and _converged(env)


@pytest.mark.parametrize("unattended", [True, False])
def test_protected_edit_is_not_trashed_with_its_folder(env, unattended):
    """다른 PC 가 파일을 고쳐 밖으로 옮긴 뒤 폴더를 지웠고, 이 PC 도 그 파일을 고쳤다.

    '로컬을 그대로 둔다'고 보고하면서 폴더째 휴지통에 보냈다 — 올린 적 없는 수정본이다."""
    fid = env.ids["F/f0.txt"]
    env.drive.nodes[fid].update(parent="root", name="옮김.txt", content=b"THEIRS", version=2)
    env.drive._event(fid, "updated")
    (env.root / "F" / "f0.txt").write_bytes(b"MINE")
    env.drive.web_trash(env.ids["F"])
    for _ in range(3):
        rep = env.run(unattended=unattended, allow_bulk_delete=True,
                      **(dict(max_auto_deletes=5) if unattended else {}))
        assert rep["rc"] == 0
        assert (env.root / "F" / "f0.txt").read_bytes() == b"MINE"
    assert (env.root / "옮김.txt").read_bytes() == env.drive.nodes[fid]["content"] == b"THEIRS"
    # 나머지는 지워진다. 무인 실행은 임계를 넘은 6건이라 사람에게 묻는다.
    assert env.there("F/f1.txt", "F/f6.txt") == (["F/f1.txt", "F/f6.txt"] if unattended else [])
    assert fid not in env.drive.trashed
    # 올린 적 없던 수정본은 '새 파일'로 원격에도 간다 — 보호로 묶인 채 이 PC 에만 남지 않는다.
    mine = [n for n in env.drive.nodes.values() if n["name"] == "f0.txt" and n["id"] not in env.drive.trashed]
    assert [n["content"] for n in mine] == [b"MINE"]


@pytest.mark.parametrize("name", ["desktop.ini", "Thumbs.db"])
def test_windows_litter_does_not_block_the_folder_forever(env, name):
    (env.root / "F" / name).write_bytes(b"x")
    env.drive.web_trash(env.ids["F"])
    assert env.run(unattended=False)["deletes"]["done"] == 8
    assert env.there("F") == [] and env.undone() == []


def test_open_document_in_the_folder_blocks_it_and_says_why(env, monkeypatch, capsys):
    (env.root / "F" / "~$minutes.docx").write_bytes(b"x")
    env.drive.web_trash(env.ids["F"])
    lp = _Loop(env, monkeypatch)
    lp.cycle()
    lp.press_y()
    out = capsys.readouterr().out
    assert "8건: 지우지 못했습니다" in out and env.there("F") == ["F"]
    assert "동기화하지 않는 파일이 들어 있어" in out and "~$minutes.docx" in out


def test_file_without_a_baseline_does_not_keep_the_refusal_forever(env):
    with Store(cfg.db_path("b")) as s:
        rec = s.get_by_file_id(env.ids["d6.txt"])
        rec.local_md5 = rec.local_mtime_ns = rec.local_size = None
        s.upsert_file(rec)
    env.drive.web_trash(env.ids["d6.txt"])
    rep = env.run(unattended=False)
    assert env.there("d6.txt") == ["d6.txt"] and rep["deletes"]["open"] == 0


def test_bulk_gate_does_not_stop_a_folder_that_deletes_nothing(env):
    for i in range(14):
        os.remove(env.root / f"keep{i}.txt")
    (env.root / "새 글.txt").write_bytes(b"NEW")
    assert env.run(**GRADE)["outcome"] == "aborted_bulk_delete"
    rep = env.run(max_auto_deletes=0, max_auto_delete_mb=50)
    assert rep["outcome"] == "ok" and rep["deletes"]["deferred"] == 14 and not env.drive.trashed
    assert "새 글.txt" in [n["name"] for n in env.drive.alive("root")]
    # 사람이 확인한 목록으로 도는 실행과 사람 실행의 게이트는 그대로다.
    assert env.run(unattended=False, max_auto_deletes=0)["outcome"] == "aborted_bulk_delete"


def test_dry_run_and_corrupt_list_change_nothing(env):
    for n in SIX:
        env.drive.web_trash(env.ids[n])
    env.run(**GRADE)
    before = env.undone()
    env.run(dry_run=True)
    assert env.undone() == before and len(before) == 6
    with Store(cfg.db_path("b")) as s:
        s.set_meta(META_UNDONE_LOCAL_TRASH, "{깨짐")
    assert env.run(**GRADE)["rc"] == 0 and env.there(*SIX) == SIX


def test_new_local_file_inside_a_remotely_deleted_folder_survives(env):
    """원격에서 지운 폴더 안에 로컬 새 파일이 있으면 — 새 파일은 올라가고, 옛 삭제 기록이
    그 폴더를 나중에 지우러 오면 안 된다(폴더가 새 id 로 다시 생긴다)."""
    env.drive.web_trash(env.ids["F"])
    env.run(**GRADE)
    (env.root / "F" / "new.txt").write_bytes(b"NEW")
    for _ in range(3):
        env.run(unattended=False)
        assert (env.root / "F" / "new.txt").read_bytes() == b"NEW"
    assert [n for n in env.drive.nodes.values()
            if n["name"] == "new.txt" and n["id"] not in env.drive.trashed]
    assert env.there("F/f0.txt") == [] and env.undone() == []
    assert env.run(unattended=False)["outcome"] == "no_changes"


# --- 확인한 것만 -----------------------------------------------------------
def _preview(env) -> list[dict]:
    rep = env.run(dry_run=True, preview_asked=True)
    assert rep["outcome"] == "dry_run"
    return rep["deletes"]["items"]


def test_confirmed_run_deletes_only_the_listed_items(env):
    for n in SIX:
        os.remove(env.root / n)                          # 로컬에서 지움 → 원격 휴지통 계획
    items = _preview(env)
    assert [i["side"] for i in items] == ["remote"] * 6 and sum(i["n"] for i in items) == 6
    rep = env.run(confirmed_deletes=_confirm(env.tmp, items[:4]))
    assert rep["deletes"]["done"] == 4 and rep["deletes"]["deferred"] == 2
    assert env.drive.trashed == {env.ids[i["path"]] for i in items[:4]}
    rep = env.run(confirmed_deletes=_confirm(env.tmp, items[4:]))
    assert rep["deletes"]["done"] == 2 and rep["deletes"]["deferred"] == 0


def test_a_deletion_nobody_saw_is_left_alone(env):
    for n in SIX:
        os.remove(env.root / n)
    items = _preview(env)
    os.remove(env.root / "d7.txt")                       # 답하는 사이 하나 더 지워짐
    rep = env.run(confirmed_deletes=_confirm(env.tmp, items))
    assert rep["deletes"]["done"] == 6 and rep["deletes"]["deferred"] == 1
    assert env.ids["d7.txt"] not in env.drive.trashed


def test_replaced_file_is_not_the_confirmed_one(env):
    """같은 이름이라도 그 사이 다른 내용으로 동기화됐으면 본 것이 아니다."""
    os.remove(env.root / "d0.txt")
    items = _preview(env)
    (env.root / "d0.txt").write_bytes(b"BRAND NEW")
    env.run(unattended=False)
    os.remove(env.root / "d0.txt")
    rep = env.run(confirmed_deletes=_confirm(env.tmp, items))
    assert not rep["deletes"].get("done_ids")
    assert rep["deletes"]["deferred"] == 1 and env.ids["d0.txt"] not in env.drive.trashed


@pytest.mark.parametrize("name", ["새 문서.docx", "Report: final.docx", "~$minutes.docx"])
def test_folder_that_received_something_is_not_the_confirmed_one(env, name):
    shutil.rmtree(env.root / "F")
    items = _preview(env)
    assert len(items) == 1 and items[0]["n"] == 8
    fid = env.drive.put(name, env.ids["F"], b"NEW")      # 다른 PC 가 그 폴더에 넣음
    env.drive._event(fid, "updated")
    rep = env.run(confirmed_deletes=_confirm(env.tmp, items))
    assert env.ids["F"] not in env.drive.trashed
    assert fid not in env.drive.trashed and rep["rc"] == 0


def test_folder_stays_confirmed_after_an_earlier_batch_moved_the_cursor(env):
    """앞 묶음이 커서를 전진시키면 폴더 안에서 봤던 변경이 더는 안 보인다 — 줄어든 것은
    동의를 깨지 않는다(같은지가 아니라 포함인지를 본다)."""
    fid = env.drive.put("Report: final.docx", env.ids["F"], b"MAC")
    env.drive._event(fid, "updated")
    shutil.rmtree(env.root / "F")
    os.remove(env.root / "d0.txt")
    items = _preview(env)
    file_, folder = [i for i in items if not i["dir"]], [i for i in items if i["dir"]]
    assert folder[0]["extra"] >= 1 and folder[0]["hood"]
    assert env.run(confirmed_deletes=_confirm(env.tmp, file_))["deletes"]["done"] == 1
    rep = env.run(confirmed_deletes=_confirm(env.tmp, folder))
    assert rep["deletes"]["done_ids"] == [folder[0]["id"]] and not rep["deletes"]["failed_ids"]
    assert env.ids["F"] in env.drive.trashed


def test_unreadable_confirmation_stops_before_doing_anything(env, tmp_path):
    os.remove(env.root / "d0.txt")
    (env.root / "new.txt").write_bytes(b"N")
    rep = env.run(confirmed_deletes=str(tmp_path / "없는파일.json"))
    assert rep["rc"] == 1 and rep["outcome"] == "failed"
    assert not env.drive.trashed
    assert not [n for n in env.drive.alive("root") if n["name"] == "new.txt"]


def test_bulk_gate_still_guards_the_confirmed_run(env):
    """나눠 지우기는 대량 삭제 게이트를 풀지 않는다 — 그 사이 통째로 사라진 사고면 멈춘다."""
    os.remove(env.root / "d0.txt")
    items = _preview(env)
    for i in range(16):
        os.remove(env.root / f"keep{i}.txt")
    rep = env.run(confirmed_deletes=_confirm(env.tmp, items))
    assert rep["outcome"] == "aborted_bulk_delete" and not env.drive.trashed


def test_grade_message_does_not_send_people_elsewhere(env, capsys):
    for n in SIX:
        os.remove(env.root / n)
    env.run(**GRADE)
    err = capsys.readouterr().err
    assert "사람 확인 대기" in err and "사람 실행에서 처리" not in err.split("무인 삭제 보류")[1][:80]


# ==========================================================================
# 2) 묶음과 흐름
# ==========================================================================
def _it(path: str, n: int = 1, mb: float = 0, d: bool = False) -> dict:
    return {"id": path, "path": path, "side": "remote", "dir": d, "n": n,
            "bytes": int(mb * 1048576), "extra": 0, "hood": []}


def test_batches_respect_count_and_size_and_never_split_a_folder():
    sh = _sync_here()
    shape = lambda items, c=5, m=50: [[i["path"] for i in b] for b in
                                      sh.plan_batches(items, max_count=c, max_mb=m)]
    assert shape([_it(str(i)) for i in range(9)]) == [list("01234"), list("5678")]
    assert shape([_it("a"), _it("F", n=30, d=True), _it("b")]) == [["a"], ["F"], ["b"]]
    assert shape([_it("a", mb=30), _it("b", mb=30), _it("c", mb=80), _it("d")]) \
        == [["a"], ["b"], ["c"], ["d"]]
    assert shape([_it("a"), _it("b")], c=0, m=0) == [["a"], ["b"]]
    assert shape([]) == []


class _FakeRun:
    """run(args) 대역 — 확인 목록에 적힌 것만 지운 것으로 보고한다."""

    def __init__(self, items: list[dict], *, preview: dict | None = None,
                 results: list[tuple[int, dict]] | None = None) -> None:
        self.items = list(items)
        self.preview = preview
        self.results = list(results or [])
        self.calls: list[list[str]] = []
        self.batches: list[list[str]] = []

    def __call__(self, args: list[str]) -> int:
        self.calls.append(list(args))
        out = args[args.index("--report-json") + 1]
        rc = 0
        if "--dry-run" in args:
            rep = self.preview or {"outcome": "dry_run", "deletes": {"items": self.items}}
        else:
            with open(args[args.index("--confirmed-deletes") + 1], encoding="utf-8") as f:
                ids = [i["id"] for i in json.load(f)["items"]]
            self.batches.append(ids)
            seen = list(self.items)                       # CLI 는 실행 **전** 계획을 적는다
            self.items = [i for i in self.items if i["id"] not in ids]
            rep = {"outcome": "ok", "fault": "ok",
                   "deletes": {"done_ids": ids, "deferred": len(self.items), "items": seen,
                               "open": len(self.items),
                               "deferred_fp": f"fp{len(self.items)}"}}
            if self.results:
                rc, rep = self.results.pop(0)
        if rep is not None:
            os.makedirs(os.path.dirname(out), exist_ok=True)      # CLI 도 스스로 만든다
            with open(out, "w", encoding="utf-8") as f:
                json.dump(rep, f, ensure_ascii=False)
        return rc


def _flow(run, ask=lambda q: True, **kw):
    kw = {"max_count": 5, "max_mb": 50, "base": ["--unattended"], **kw}
    result, rc, rep, info = _sync_here().gradual_delete_flow("W", run=run, ask=ask, **kw)
    _flow.info = info
    return result, rc, rep


NINE = [_it(f"영수증{i}.pdf", mb=0.5) for i in range(9)]


def test_flow_deletes_nine_in_two_batches(capsys):
    run, asked = _FakeRun(NINE), []
    result, rc, rep = _flow(run, ask=lambda q: asked.append(q) or True)
    out = capsys.readouterr().out
    assert (result, rc) == ("done", 0) and rep["deletes"]["deferred"] == 0
    assert [len(b) for b in run.batches] == [5, 4]
    assert len(asked) == 1 and "9건" in asked[0] and "[y/N]" in asked[0]
    assert "2번에 나눠" in out and "(5/9) 지웠습니다 — 남은 4건" in out and "(9/9)" in out
    assert all(i["path"] in out for i in NINE)                       # 전부 보여 주고 묻는다


def test_flow_keeps_the_unattended_guards_and_never_lifts_the_bulk_gate():
    run = _FakeRun(NINE)
    _flow(run)
    assert all(c[:2] == ["sync", "--unattended"] for c in run.calls)
    assert all("--allow-bulk-delete" not in c for c in run.calls)
    assert all("--max-auto-deletes" not in c for c in run.calls)
    assert "--dry-run" in run.calls[0] and "--dry-run" not in run.calls[1]


def test_flow_declined_deletes_nothing(capsys):
    run = _FakeRun(NINE)
    assert _flow(run, ask=lambda q: False)[0] == "declined"
    assert run.batches == [] and "아무것도 지우지 않았습니다" in capsys.readouterr().out


def test_flow_can_be_stopped_between_batches(capsys):
    run, asked = _FakeRun(NINE), []
    result, _rc, rep = _flow(run, go_on=lambda left: asked.append(left) and False)
    assert result == "stopped" and asked == [4] and len(run.batches) == 1
    assert rep["deletes"]["deferred"] == 4
    assert "지운 것 5건, 지우지 않은 것 4건" in capsys.readouterr().out


@pytest.mark.parametrize("preview,want", [
    ({"outcome": "aborted_bulk_delete"}, "grew"),
    ({"outcome": "dry_run", "deletes": {"items": []}}, "nothing"),
    ({"outcome": "dry_run", "deletes": {}}, "preview_failed"),
    ({"outcome": "dry_run", "deletes": {"items": [], "open": 3}}, "preview_failed"),
    ({"outcome": "failed"}, "preview_failed"),
    ({}, "preview_failed"),
])
def test_flow_never_asks_without_a_usable_list(preview, want):
    run = _FakeRun(NINE, preview=preview)
    if not preview:
        run.preview = {"x": 1}
    assert _flow(run, ask=lambda q: pytest.fail("물으면 안 된다"))[0] == want
    assert run.batches == []


@pytest.mark.parametrize("bad,want", [
    ((1, {"outcome": "failed", "fault": "network_offline"}), "failed"),
    ((3, None), "failed"),                                # 잠금 경합 — 보고가 없다
    ((1, {"outcome": "aborted_bulk_delete"}), "grew"),
])
def test_flow_stops_at_the_first_batch_that_does_not_finish(bad, want, tmp_path, capsys):
    ok = (0, {"outcome": "ok", "deletes": {"done_ids": list("01234"), "deferred": 4}})
    run = _FakeRun([_it(str(i)) for i in range(14)], results=[ok, bad])
    result, _rc, rep = _flow(run, report_path=str(tmp_path / "last.json"))
    assert result == want and len(run.batches) == 2       # 셋째 묶음은 시작하지 않는다
    assert rep == (bad[1] or {}), "앞 묶음의 보고를 이 묶음의 것으로 읽었다"
    out = capsys.readouterr().out
    assert "앞 묶음까지 지운 것 5건 / 14건" in out and _flow.info == {"total": 14, "done": 5,
                                                                        "unseen": False, "aside": 0}
    assert ("시작하지 못했습니다" in out) == (bad[0] == 3)
    assert ("일부는 이미 지워졌을 수" in out) == (bad[1] == {"outcome": "failed",
                                                      "fault": "network_offline"})


def test_flow_tells_what_it_could_not_delete(capsys):
    ids = [i["id"] for i in NINE]
    rep = {"outcome": "partial",
           "deletes": {"done_ids": ids[:6], "failed_ids": ids[6:8], "deferred": 0,
                       "failed_why": {ids[6]: "PermissionError: 열려 있음"}}}
    result, _rc, _ = _flow(_FakeRun(NINE, results=[(1, rep)]), max_count=20)
    out = capsys.readouterr().out
    assert result == "done" and "2건: 지우지 못했습니다" in out and "1건: 되살아났거나" in out
    assert "영수증6.pdf — PermissionError: 열려 있음" in out and not _flow.info["unseen"]
    assert "모두 휴지통으로" not in out


def test_flow_drops_a_later_folder_that_received_something(capsys):
    """뒤 묶음의 폴더에 들어온 것은 **앞 묶음의 실행만** 본다 — 그때 빼지 않으면 함께 간다."""
    folder = {**_it("F", n=5, d=True), "hood": ["a"]}
    items = [_it(str(i)) for i in range(5)] + [folder]
    grown = {**folder, "hood": ["a", "새 파일"]}
    rep = {"outcome": "ok", "deletes": {"done_ids": list("01234"), "deferred": 5, "open": 5,
                                        "items": items[:5] + [grown]}}
    run = _FakeRun(items, results=[(0, rep)])
    result, _rc, _rep = _flow(run)
    out = capsys.readouterr().out
    assert run.batches == [list("01234")], "못 본 것이 든 폴더를 지웠다"
    assert result == "done" and "5건: 그 사이 폴더 안이 바뀌어" in out and "모두" not in out
    assert _flow.info["unseen"], "못 본 것이 남았다는 사실을 부르는 쪽이 모른다"


def test_flow_says_so_when_the_rest_became_one_folder(capsys):
    items = [_it(f"G/{i}") for i in range(12)]
    ids = [i["id"] for i in items]
    first = {"outcome": "ok", "deletes": {"done_ids": ids[:5], "items": items, "deferred": 7}}
    second = {"outcome": "no_changes", "deletes": {"items": [_it("G", n=8, d=True)], "deferred": 8}}
    run = _FakeRun(items, results=[(0, first), (0, second)])
    result, _rc, _rep = _flow(run)
    out = capsys.readouterr().out
    assert len(run.batches) == 2, "헛도는 묶음을 되풀이했다"
    assert "7건: 폴더째 지우는 것으로 합쳐져" in out and "목록에 없던" not in out


def test_flow_leaves_no_temp_files(monkeypatch):
    sh, made = _sync_here(), []
    real = sh._new_report_path
    monkeypatch.setattr(sh, "_new_report_path", lambda: made.append(real()) or made[-1])
    _flow(_FakeRun(NINE))
    assert made and not [p for p in made if os.path.exists(p)]


# ==========================================================================
# 3) 러너 — 보류 세우기/지우기, 묻는 자리, 멈출 틈
# ==========================================================================
NOW = runner._dt.datetime(2026, 12, 30, 9, 24)
AUTO = {"tick_sec": 120, "min_interval_sec": 1800, "day_gap_hours": 4, "work_hours": 9,
        "max_auto_deletes": 5, "max_auto_delete_mb": 50}


def _rep(deferred: int, fp: str = "A", outcome: str = "no_changes") -> dict:
    return {"outcome": outcome, "fault": "ok",
            "deletes": {"deferred": deferred, "deferred_fp": fp, "open": deferred}}


def test_hold_follows_the_reports():
    st = AutoState({})
    assert runner._update_delete_hold(st, "W", _rep(9), NOW, [])["count"] == 9
    assert runner._holds(st, ["A", "W"]) == ["W"]
    assert runner._bulk_holds(st, ["W"]) == [], "멈추지 않는 폴더를 '동기화 멈춤'으로 취급했다"
    runner._update_delete_hold(st, "W", {"outcome": "failed", "fault": "network_offline"}, NOW, [])
    assert runner._holds(st, ["W"]) == ["W"], "세어 보지 못한 실행이 보류를 지웠다"
    runner._update_delete_hold(st, "W", _rep(0), NOW, [])
    assert runner._holds(st, ["W"]) == []


def test_bulk_hold_replaces_the_smaller_one():
    st = AutoState({})
    runner._note_outcome(st, "W", "ok", "", _rep(9), NOW)
    runner._update_delete_hold(st, "W", _rep(9), NOW, [])
    bulk = {"outcome": "aborted_bulk_delete", "bulk_delete": {"why": "60건", "count": 60}}
    runner._update_bulk_hold(st, "W", bulk, NOW, [])
    runner._update_delete_hold(st, "W", bulk, NOW, [])
    assert runner._delete_hold(st, "W") is None and runner._bulk_hold(st, "W")
    assert not [n for n in notify.load() if n["kind"] == "deletes"]


def test_dry_run_loop_sets_no_hold():
    st = AutoState({})
    assert runner._update_delete_hold(st, "W", _rep(9), NOW, ["--dry-run"]) is None


def test_hold_does_not_slow_the_folder_down():
    """이 폴더는 멈춘 것이 아니다 — 주기는 마지막 동기화부터 평소대로 센다."""
    st = AutoState({})
    seen = NOW - runner._dt.timedelta(minutes=5)
    before = runner._due_at(st, "W", seen, 1800, NOW)
    runner._update_delete_hold(st, "W", _rep(9), NOW, [])
    assert runner._due_at(st, "W", seen, 1800, NOW) == before


def test_syncing_elsewhere_settles_the_hold():
    st = AutoState({})
    runner._note_outcome(st, "W", "ok", "", _rep(9), NOW)
    runner._update_delete_hold(st, "W", _rep(9), NOW, [])
    runner._settle_delete_holds(st, {"W": NOW})                  # 보류를 세운 그 실행 자신
    assert runner._holds(st, ["W"]) == ["W"]
    runner._settle_delete_holds(st, {"W": NOW + runner._dt.timedelta(minutes=3)})
    assert runner._holds(st, ["W"]) == []
    assert not [n for n in notify.load() if n["kind"] == "deletes"]


def test_notice_points_to_the_window():
    st = AutoState({})
    runner._note_outcome(st, "W", "ok", "", _rep(9), NOW)
    msg = notify.load()[0]["message"]
    assert "9건" in msg and "y" in msg and "직접 실행하면" not in msg


def _tick_env(monkeypatch, reports: list[dict]):
    """decide 를 바꾸지 않는 틱 환경 — 두 폴더가 함께 돌고, W 가 삭제를 미룬다."""
    clock = {"t": NOW}
    synced = {"A": NOW - runner._dt.timedelta(minutes=10), "W": NOW - runner._dt.timedelta(hours=1)}
    runs: list[str] = []
    monkeypatch.setattr(runner, "load_auto", lambda: dict(AUTO))
    monkeypatch.setattr(runner, "auto_profiles", lambda only=None: ["A", "W"])
    monkeypatch.setattr(runner, "_reconcile", lambda st, names: None)
    monkeypatch.setattr(runner, "_write_status", lambda *a, **k: None)
    monkeypatch.setattr(runner, "_now", lambda: clock["t"])
    monkeypatch.setattr(runner, "_last_sync_map", lambda names: {n: synced[n] for n in names})
    monkeypatch.setattr(runner, "_last_sync_or", lambda name, fb: synced[name])
    monkeypatch.setattr(keys, "drain", lambda backend=None: "")

    def child(name, auto, extra):
        runs.append(name)
        synced[name] = clock["t"]                 # 임계 초과 실행은 성공이다 — 시각을 남긴다
        return 0

    monkeypatch.setattr(runner, "_run_child", child)
    monkeypatch.setattr(runner, "_read_report",
                        lambda name: (reports.pop(0) if len(reports) > 1 else reports[0])
                        if name == "W" else _rep(0))
    st = AutoState({"last_tick": (NOW - runner._dt.timedelta(minutes=2)).isoformat(),
                    "day_start": (NOW - runner._dt.timedelta(hours=1)).isoformat()})
    return st, clock, runs


def _ticks(st, clock, minutes: int) -> None:
    for _ in range(minutes // 2):
        runner._tick(st, [], None)
        runner._end_idle()
        clock["t"] += runner._dt.timedelta(minutes=2)


def test_tick_asks_and_the_idle_line_keeps_the_offer(monkeypatch, capsys):
    st, clock, runs = _tick_env(monkeypatch, [_rep(9)])
    _ticks(st, clock, 10)
    out = capsys.readouterr().out
    assert out.count("지울 목록을 볼까요? [y/N]") == 1 and "삭제 9건" in out
    assert "5건 이하씩 나눠" in out
    assert "| 삭제 보류 1개: y/N" in out
    assert "멈췄습니다" not in out                          # 이 폴더의 동기화는 멈추지 않았다


def test_same_list_is_not_asked_again_after_no_but_a_new_one_is(monkeypatch, capsys):
    st, clock, runs = _tick_env(monkeypatch, [_rep(9, "A"), _rep(9, "A"), _rep(10, "B")])
    _ticks(st, clock, 4)
    runner._note_no(st, "W")
    capsys.readouterr()
    _ticks(st, clock, 34)
    out = capsys.readouterr().out
    assert "볼까요?" not in out and "삭제 9건은 그대로 둡니다" in out
    _ticks(st, clock, 34)
    assert "볼까요? [y/N]" in capsys.readouterr().out, "목록이 바뀌었는데 묻지 않았다"
    assert runs.count("W") == 3 and runs.count("A") >= 2     # 평시 주기 그대로


def _hold(st, count=9, fp="A"):
    runner._update_delete_hold(st, "W", _rep(count, fp), NOW, [])


def _handle(monkeypatch, st, fake, answer="yes", drained=()):
    sh = _sync_here()
    monkeypatch.setattr(runner, "_sync_here", lambda: sh)
    monkeypatch.setattr(runner, "_flow_runner", lambda name: fake)
    monkeypatch.setattr(runner, "_write_status", lambda *a, **k: None)
    monkeypatch.setattr(runner, "_now", lambda: NOW)
    monkeypatch.setattr(runner, "BATCH_PAUSE_SEC", 0)
    feed = list(drained)
    monkeypatch.setattr(keys, "drain", lambda backend=None: feed.pop(0) if feed else "")
    asked = []
    monkeypatch.setattr(keys, "ask", lambda q, **kw: asked.append(q) or answer)
    runner._handle_bulk_holds(st, dict(AUTO), ["W"], [])
    return asked


def test_window_deletes_in_batches_and_releases(monkeypatch, capsys):
    st = AutoState({})
    runner._note_outcome(st, "W", "ok", "", _rep(9), NOW)
    _hold(st)
    fake = _FakeRun(NINE)
    asked = _handle(monkeypatch, st, fake)
    assert [len(b) for b in fake.batches] == [5, 4] and len(asked) == 1
    assert runner._holds(st, ["W"]) == []
    assert not [n for n in notify.load() if n["kind"] == "deletes"]
    assert "멈추려면 n" in capsys.readouterr().out and runner._OFFER_ACTIVE is False


def test_n_between_batches_stops_and_keeps_the_rest(monkeypatch):
    st = AutoState({})
    _hold(st)
    fake = _FakeRun(NINE)
    _handle(monkeypatch, st, fake, drained=["n"])
    assert len(fake.batches) == 1
    hold = runner._delete_hold(st, "W")
    assert hold["count"] == 4 and runner._said_no(st, "W")


def test_declining_is_remembered_but_a_timeout_is_not(monkeypatch):
    for answer, quiet in (("no", True), ("cancel", True), ("timeout", False)):
        st = AutoState({})
        _hold(st)
        st.save()                                # 앞 답은 상태 파일에 남아 있다 — 비운다
        fake = _FakeRun(NINE)
        _handle(monkeypatch, st, fake, answer=answer)
        assert fake.batches == [] and runner._refusing(st, "W") is quiet


def test_after_no_the_loop_does_not_quietly_delete_the_rest():
    """9건 중 5건을 지우고 멈추면 남은 4건은 임계(5) 이하다 — 다음 차례가 묻지 않고 지우면
    '멈춰'가 뒤집힌다. 답이 바뀌거나 지울 것이 없어질 때까지 무인 삭제는 0건이다."""
    st = AutoState({})
    assert runner._child_auto(st, "W", AUTO)["max_auto_deletes"] == 5
    _hold(st, 4)
    assert runner._child_auto(st, "W", AUTO)["max_auto_deletes"] == 5     # 아직 안 물었다
    runner._note_no(st, "W")
    capped = runner._child_auto(st, "W", AUTO)
    assert runner._said_no(st, "W")
    assert capped["max_auto_deletes"] == 0 and AUTO["max_auto_deletes"] == 5
    cmd = runner._child_cmd("W", capped, [])
    assert cmd[cmd.index("--max-auto-deletes") + 1] == "0"
    _hold(st, 5, "B")                                                     # 목록이 바뀌어도
    assert runner._child_auto(st, "W", AUTO)["max_auto_deletes"] == 0
    unsure = {"outcome": "no_changes", "deletes": {"deferred": 0, "open": 2}}
    for rep in (unsure, {"outcome": "aborted_bulk_delete"}, {"outcome": "failed"},
                {"outcome": "no_changes", "deletes": {"deferred": 0}}):
        runner._update_delete_hold(st, "W", rep, NOW, [])                 # 0건의 증거가 아니다
        runner._settle_delete_holds(st, {"W": NOW + runner._dt.timedelta(minutes=3)})
        assert runner._child_auto(st, "W", AUTO)["max_auto_deletes"] == 0, rep
    runner._update_delete_hold(st, "W", _rep(0), NOW, [])                 # 되살려서 0건이 되면
    assert runner._child_auto(st, "W", AUTO)["max_auto_deletes"] == 5


def test_tick_passes_the_lowered_limit(monkeypatch):
    st, clock, runs = _tick_env(monkeypatch, [_rep(4)])
    seen = []
    real = runner._run_child
    monkeypatch.setattr(runner, "_run_child",
                        lambda n, a, x: seen.append((n, a["max_auto_deletes"])) or real(n, a, x))
    _hold(st, 4)
    runner._note_no(st, "W")
    clock["t"] += runner._dt.timedelta(minutes=1)
    st.profile("W")["delete_hold"]["at"] = clock["t"].isoformat()
    _ticks(st, clock, 32)
    assert ("W", 0) in seen and ("A", 5) in seen and ("W", 5) not in seen


def test_zero_limit_defers_even_one(env):
    os.remove(env.root / "d0.txt")
    rep = env.run(max_auto_deletes=0, max_auto_delete_mb=50)
    assert rep["deletes"]["deferred"] == 1 and not env.drive.trashed


def test_failed_batch_does_not_lose_the_hold(monkeypatch):
    """앞 묶음이 찍은 last_sync_at 때문에 다음 틱이 '다른 데서 풀렸다'로 지우면 안 된다."""
    st = AutoState({})
    runner._update_delete_hold(st, "W", _rep(9), NOW - runner._dt.timedelta(minutes=9), [])
    ok = (0, {"outcome": "ok", "deletes": {"done_ids": [i["id"] for i in NINE[:5]],
                                           "deferred": 4}})
    _handle(monkeypatch, st, _FakeRun(NINE, results=[ok, (1, {"outcome": "failed"})]))
    runner._settle_delete_holds(st, {"W": NOW - runner._dt.timedelta(minutes=1)})
    assert runner._holds(st, ["W"]) == ["W"] and not runner._refusing(st, "W")
    assert runner._delete_hold(st, "W")["count"] == 4, "지운 만큼 줄지 않았다"


def test_growing_past_the_bulk_limit_switches_questions(monkeypatch):
    st = AutoState({})
    _hold(st)
    bulk = {"outcome": "aborted_bulk_delete", "fault": "held", "held_reason": "bulk_delete",
            "bulk_delete": {"why": "삭제 대상 60건 ≥ 임계 50건", "count": 60}}
    asked = _handle(monkeypatch, st, _FakeRun(NINE, preview=bulk))
    # 대량 삭제 계획(여기서는 그 미리보기도 멈춘다)을 y 한 번 안에서 이어서 연다.
    assert asked == [] and runner._delete_hold(st, "W") is None
    assert runner._bulk_holds(st, ["W"]) == ["W"]


def test_nothing_left_releases(monkeypatch):
    st = AutoState({})
    _hold(st)
    _handle(monkeypatch, st, _FakeRun([]))
    assert runner._holds(st, ["W"]) == []


def test_batch_caps_follow_the_unattended_limit():
    assert runner._batch_caps(AUTO) == (5, 50)
    assert runner._batch_caps({"max_auto_deletes": 0, "max_auto_delete_mb": -1}) == (5, 50)
    assert runner._batch_caps({"max_auto_deletes": "x"}) == (5, 50)


@pytest.mark.parametrize("typed,want", [("", True), ("\r", True), ("y", True),
                                        ("n", False), ("ㅜ", False), ("\x1b", False)])
def test_keep_going_reads_only_an_explicit_stop(monkeypatch, typed, want):
    monkeypatch.setattr(keys, "drain", lambda backend=None: typed)
    t = {"v": 0.0}
    assert runner._keep_going(4, clock=lambda: t["v"],
                              sleep=lambda s: t.__setitem__("v", t["v"] + s)) is want


def test_idle_n_is_remembered_and_y_opens(monkeypatch):
    st = AutoState({})
    _hold(st)
    opened = []
    monkeypatch.setattr(runner, "auto_profiles", lambda only=None: ["W"])
    monkeypatch.setattr(runner, "load_auto", lambda: dict(AUTO))
    monkeypatch.setattr(runner, "_handle_bulk_holds", lambda *a: opened.append(1))
    feed = ["n", "", "y"]
    monkeypatch.setattr(keys, "drain", lambda backend=None: feed.pop(0) if feed else "")
    runner._idle_wait(st, 10, should_stop=lambda: False, only=None, extra=[],
                      sleep=lambda s: None)
    assert opened == [1] and runner._said_no(st, "W")


def test_ctrl_c_between_batches_stops(monkeypatch):
    monkeypatch.setattr(runner, "_OFFER_CANCEL", True)
    monkeypatch.setattr(keys, "drain", lambda backend=None: "")
    assert runner._keep_going(4) is False


def test_ctrl_c_without_a_handler_goes_the_same_way(monkeypatch):
    """`--auto now` 에는 신호 처리기가 없다 — 자식을 기다리던 자리에서 예외로 온다."""
    monkeypatch.setattr(runner, "_OFFER_CANCEL", False)

    def boom(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(runner.subprocess, "call", boom)
    assert runner._flow_runner("W")(["sync"]) == 1 and runner._OFFER_CANCEL is True
    monkeypatch.setattr(runner, "_OFFER_CANCEL", False)
    assert runner._keep_going(4, sleep=boom) is False


def test_yes_after_no_lifts_the_limit(monkeypatch):
    st = AutoState({})
    _hold(st)
    runner._note_no(st, "W")
    _handle(monkeypatch, st, _FakeRun(NINE))
    assert not runner._refusing(st, "W") and runner._holds(st, ["W"]) == []


def test_enter_typed_during_the_flow_is_not_an_answer(monkeypatch):
    """y 다음에 친 Enter 가 미리보기 실패 뒤 대기 줄에서 '아니오'로 읽혔다."""
    st = AutoState({})
    _hold(st)
    monkeypatch.setattr(keys, "drain", lambda backend=None: buf.pop() if buf else "")
    buf = ["\r"]
    _handle(monkeypatch, st, _FakeRun(NINE, preview={"outcome": "failed"}), drained=["\r"])
    assert keys.drain() == "" and not runner._refusing(st, "W")


@pytest.mark.parametrize("answer", ["no", "cancel"])
def test_refusing_a_bulk_plan_also_holds_the_remainder(monkeypatch, answer):
    """60건에 '아니오'라고 하고 일부를 되살리면 남은 것이 임계 아래로 내려온다."""
    st = AutoState({})
    bulk = {"outcome": "aborted_bulk_delete", "bulk_delete": {"why": "60건", "count": 60}}
    runner._update_bulk_hold(st, "W", bulk, NOW, [])
    preview = {"outcome": "aborted_bulk_delete"}

    class Run:
        batches: list = []

        def __call__(self, args):
            out = args[args.index("--report-json") + 1]
            with open(out, "w", encoding="utf-8") as f:
                json.dump({"outcome": "dry_run", "deletes": {"count": 60, "fp": "x"}}
                          if "--dry-run" in args else preview, f)
            return 0

    _handle(monkeypatch, st, Run(), answer=answer)
    assert runner._refusing(st, "W") and runner._bulk_holds(st, ["W"]) == ["W"]


# ==========================================================================
# 4) 이어 붙여서 — 진짜 CLI(옵션 해석까지) · 진짜 흐름 · 진짜 틱
# ==========================================================================
class _Loop:
    """자동 동기화 창 하나. 자식 프로세스만 같은 프로세스의 CLI 호출로 바꿨다."""

    def __init__(self, env, monkeypatch) -> None:
        from dooray_sync.cli import main as cli
        from typer.testing import CliRunner

        self.env, self.t = env, runner._dt.datetime(2026, 12, 30, 9, 0)
        self.seen = {"b": self.t - runner._dt.timedelta(hours=2)}
        self.limits: list[str] = []
        self.on_child = lambda args: None        # 자식이 돌기 직전에 끼어들 자리
        self.answer = "yes"

        def child(args: list[str]) -> int:
            if self.on_child(args) == "killed":
                return 1
            r = CliRunner().invoke(cli.app, args)
            if r.exit_code == 0 and "--dry-run" not in args:
                self.seen["b"] = self.t
            return r.exit_code

        def tick_child(name, auto, extra):
            self.limits.append(str(auto["max_auto_deletes"]))
            return child(runner._child_cmd(name, auto, extra)[4:])

        # 기준선이 작아 1% 규칙(1건)이 먼저 걸린다 — 건수 임계(5)를 보려고 큰 폴더로 센다.
        grade = cli._apply_delete_grade
        monkeypatch.setattr(cli, "_apply_delete_grade",
                            lambda pl, base, **kw: grade(pl, base, **{**kw, "base_count": 9999}))
        sh = _sync_here()
        for k, v in dict(load_auto=lambda: dict(AUTO), auto_profiles=lambda only=None: ["b"],
                         _reconcile=lambda st, names: None, _write_status=lambda *a, **k: None,
                         _now=lambda: self.t, _last_sync_map=lambda names: dict(self.seen),
                         _last_sync_or=lambda n, fb: self.seen[n], _run_child=tick_child,
                         _flow_runner=lambda n: lambda a: child([a[0], "-p", n, *a[1:]]),
                         _sync_here=lambda: sh, BATCH_PAUSE_SEC=0).items():
            monkeypatch.setattr(runner, k, v)
        self.keys: list[str] = []
        monkeypatch.setattr(keys, "drain",
                            lambda backend=None: self.keys.pop(0) if self.keys else "")
        monkeypatch.setattr(keys, "ask", lambda q, **kw: self.answer)
        self.st = AutoState({"last_tick": (self.t - runner._dt.timedelta(minutes=2)).isoformat(),
                             "day_start": (self.t - runner._dt.timedelta(hours=1)).isoformat()})

    def cycle(self, n: int = 1) -> None:
        """평시 주기 n번(30분씩) — 실패가 이어져 쉬는 일이 없게 넉넉히 건너뛴다."""
        for _ in range(n):
            self.t += runner._dt.timedelta(minutes=31)
            self.st.last_tick = (self.t - runner._dt.timedelta(minutes=2)).isoformat()
            runner._tick(self.st, [], None)
            runner._end_idle()

    def press_y(self) -> None:
        self.t += runner._dt.timedelta(minutes=1)
        runner._handle_bulk_holds(self.st, dict(AUTO), ["b"], [])


NINE_FILES = [f"d{i}.txt" for i in range(8)] + ["keep0.txt"]


@pytest.fixture()
def loop(env, monkeypatch):
    """이 PC 에서 9건을 지워 창이 물은 상태."""
    lp = _Loop(env, monkeypatch)
    for n in NINE_FILES:
        os.remove(env.root / n)
    lp.cycle()
    assert runner._delete_hold(lp.st, "b")["count"] == 9 and not env.drive.trashed
    return lp


def _stop_after_first(lp) -> None:
    """'예' 뒤 첫 묶음이 끝나고 n — 5건은 갔고 4건은 거절했다."""
    n = {"i": 0}

    def hit(args):
        if "--confirmed-deletes" in args:
            n["i"] += 1
            if n["i"] == 1:
                lp.keys = ["n"]

    lp.on_child = hit
    lp.press_y()
    lp.on_child = lambda args: None
    assert len(lp.env.drive.trashed) == 5 and runner._refusing(lp.st, "b")


def test_end_to_end_nine_deletes(loop, capsys):
    loop.press_y()
    assert len(loop.env.drive.trashed) == 9 and "(9/9) 지웠습니다" in capsys.readouterr().out
    loop.cycle(2)
    assert loop.limits[-1] == "5" and runner._holds(loop.st, ["b"]) == []


def test_end_to_end_file_and_folder(env, monkeypatch, capsys):
    """폴더의 표식(hood)이 미리보기 → 창 → 실행으로 온전히 건너가야 폴더가 지워진다."""
    fid = env.drive.put("Report: final.docx", env.ids["F"], b"MAC")
    env.drive._event(fid, "updated")
    shutil.rmtree(env.root / "F")
    os.remove(env.root / "d0.txt")
    lp = _Loop(env, monkeypatch)
    lp.cycle()
    lp.press_y()
    assert {env.ids["F"], env.ids["d0.txt"]} <= env.drive.trashed
    assert "모두 휴지통으로" in capsys.readouterr().out


@pytest.mark.parametrize("name", ["Report: final.docx", "~$minutes.docx", "새 문서.docx"])
def test_end_to_end_folder_that_received_something_survives(env, monkeypatch, capsys, name):
    """목록에 답하는 사이 다른 PC 가 그 폴더에 넣었다 — 폴더 차례는 둘째 묶음이다."""
    shutil.rmtree(env.root / "F")
    os.remove(env.root / "d0.txt")
    lp = _Loop(env, monkeypatch)
    lp.cycle()

    def answer(q, **kw):
        env.drive._event(env.drive.put(name, env.ids["F"], b"NEW"), "updated")
        return "yes"

    monkeypatch.setattr(keys, "ask", answer)
    lp.press_y()
    assert env.ids["d0.txt"] in env.drive.trashed and env.ids["F"] not in env.drive.trashed
    out = capsys.readouterr().out
    assert "8건: 그 사이 폴더 안이 바뀌어" in out and "목록에 없던 새 삭제" not in out


@pytest.mark.parametrize("name", ["Report: final.docx", "~$minutes.docx"])
def test_small_folder_left_out_is_asked_again_not_quietly_deleted(env, monkeypatch, capsys, name):
    """남긴 폴더가 임계 이하(3건)면 다음 차례가 묻지 않고, 못 본 것까지 함께 지웠다."""
    small = env.drive.put("S", "root", type_="folder")
    for i in range(2):
        env.drive.put(f"s{i}.txt", small, b"S")
    env.run(unattended=False, full=True)
    shutil.rmtree(env.root / "S")
    for n in SIX:
        os.remove(env.root / n)
    lp = _Loop(env, monkeypatch)
    lp.cycle()

    def answer(q, **kw):
        env.drive._event(env.drive.put(name, small, b"NEW"), "updated")
        return "yes"

    monkeypatch.setattr(keys, "ask", answer)
    lp.press_y()
    assert "3건: 그 사이 폴더 안이 바뀌어" in capsys.readouterr().out
    lp.cycle(3)
    assert small not in env.drive.trashed and lp.limits[-1] == "0"
    assert "달라진 것이 있어 다시 묻습니다" in capsys.readouterr().out
    monkeypatch.setattr(keys, "ask", lambda q, **kw: "yes")
    lp.press_y()                                 # 새 목록을 보고 '예'
    lp.cycle()
    assert small in env.drive.trashed and lp.limits[-1] == "5"


def _meta_fails(lp, monkeypatch):
    real = lp.env.drive.get_file_meta

    def fail(*a, **k):
        raise DoorayApiError("일시 오류", status=503)

    monkeypatch.setattr(lp.env.drive, "get_file_meta", fail)
    lp.cycle()
    monkeypatch.setattr(lp.env.drive, "get_file_meta", real)


def _bulk_in_between(lp, monkeypatch):
    moved = [f"keep{i}.txt" for i in range(1, 17)]
    for n in moved:
        os.rename(lp.env.root / n, lp.env.tmp / n)
    (lp.env.root / "새 글.txt").write_bytes(b"NEW")
    lp.cycle()
    # 거절한 폴더는 어차피 한 건도 지우지 않는다 — 대량 삭제 기준에 닿아도 나머지는 동기화한다.
    assert runner._bulk_holds(lp.st, ["b"]) == []
    assert runner._delete_hold(lp.st, "b")["count"] == 20
    assert [n for n in lp.env.drive.alive("root") if n["name"] == "새 글.txt"]
    for n in moved:
        os.rename(lp.env.tmp / n, lp.env.root / n)
    lp.cycle(9)


def _auto_now_elsewhere(lp, monkeypatch):
    lp.st.save()
    lp.t += runner._dt.timedelta(minutes=5)
    lp.answer = "timeout"
    runner.run_once()                            # 다른 창 — 같은 상태 파일, 다른 메모리


def _dry_loop(lp, monkeypatch):
    runner._update_delete_hold(lp.st, "b", {"outcome": "aborted_bulk_delete"}, lp.t, ["--dry-run"])


@pytest.mark.parametrize("disturb", [_meta_fails, _bulk_in_between, _auto_now_elsewhere,
                                     _dry_loop])
def test_no_stays_no_whatever_happens_in_between(loop, monkeypatch, disturb):
    """가장 나쁜 결과: 거절한 것을 다음 차례가 묻지 않고 지운다. 넷 다 검토에서 재현됐다."""
    _stop_after_first(loop)
    disturb(loop, monkeypatch)
    loop.cycle(3)
    assert len(loop.env.drive.trashed) == 5, "거절한 삭제를 지웠다"
    assert loop.limits[-1] == "0"
    loop.answer = "yes"
    loop.press_y()                               # 마음을 바꾸면 끝까지 가고 임계도 돌아온다
    assert len(loop.env.drive.trashed) == 9
    loop.cycle()
    assert loop.limits[-1] == "5"


@pytest.mark.parametrize("handler", [True, False])
def test_ctrl_c_in_the_middle_of_a_batch_is_a_no(loop, monkeypatch, capsys, handler):
    """Ctrl+C 는 같은 콘솔의 자식도 죽인다 — 보고 없이 1로 끝나 '멈춤'이 아니라 '실패'로 온다."""
    n = {"i": 0}

    def kill_second(args):
        if "--confirmed-deletes" in args:
            n["i"] += 1
            if n["i"] == 2:
                monkeypatch.setattr(runner, "_OFFER_CANCEL", True)
                return "killed"

    loop.on_child = kill_second
    loop.press_y()
    loop.on_child = lambda args: None
    out = capsys.readouterr().out
    assert "일부는 이미 지워졌을 수" in out and "답이 바뀔 때까지 지우지 않습니다" in out
    loop.cycle(3)
    assert len(loop.env.drive.trashed) == 5 and loop.limits[-1] == "0"


def test_a_no_in_another_window_reaches_the_loop(loop):
    """루프가 도는 동안 `--auto now` 창에서 한 '아니오'는 state.json 에만 있다."""
    loop.st.save()
    other = AutoState()
    runner._note_no(other, "b")
    other.save()
    loop.cycle()
    assert loop.limits[-1] == "0" and AutoState().profile("b").get("deletes_no")


def _bring_back_five(lp) -> None:
    for n in NINE_FILES[:5]:
        node = [x for x in lp.env.drive.nodes.values() if x["name"] == n][0]
        (lp.env.root / n).write_bytes(node["content"])


@pytest.mark.parametrize("answers", [["no"], ["ctrl+c"], ["yes", "ctrl+c"], ["yes", "no"]])
def test_no_in_the_auto_now_window_counts_the_same(loop, monkeypatch, answers):
    """루프 창의 같은 질문과 같은 답이다. 적히지 않으면, 5건을 되살려 임계 이하가 된 4건을
    다음 차례가 묻지 않고 지운다(재검토에서 재현)."""
    loop.st.save()
    left = list(answers)

    def ask(q, **kw):
        a = left.pop(0)
        if a == "ctrl+c":
            raise KeyboardInterrupt          # `--auto now` 에는 신호 처리기가 없다
        return a

    monkeypatch.setattr(keys, "ask", ask)
    loop.t += runner._dt.timedelta(minutes=5)
    runner.run_once()
    assert left == [] and AutoState().profile("b").get("deletes_no")
    _bring_back_five(loop)
    loop.cycle(3)
    assert not loop.env.drive.trashed and loop.limits[-1] == "0"


def _two_folders(monkeypatch, at: str):
    """[A, W] 를 함께 도는 틱. `at` 폴더가 도는 동안 다른 창에서 W 에 '아니오'라고 한다."""
    st, clock, _runs = _tick_env(monkeypatch, [_rep(4)])
    st.data["last_tick"] = (NOW - runner._dt.timedelta(hours=9)).isoformat()      # 기동 스윕
    monkeypatch.setattr(runner, "auto_profiles", lambda only=None: ["W", "A"] if at == "A"
                        else ["A", "W"])
    st.save()
    limits = []
    real = runner._run_child

    def child(name, auto, extra):
        limits.append((name, auto["max_auto_deletes"]))
        if len(limits) == 1 and at == "W" or name == at == "A" and len(limits) == 2:
            other = AutoState()
            _hold(other, 4)
            runner._note_no(other, "W")
            other.save()
        return real(name, auto, extra)

    monkeypatch.setattr(runner, "_run_child", child)
    return st, clock, limits


@pytest.mark.parametrize("once", [False, True])
def test_refusal_made_while_an_earlier_folder_runs(monkeypatch, once):
    """앞 폴더가 도는 몇 분 사이의 '아니오'를, 같은 틱의 다음 차례가 무시하고 지웠다."""
    st, _clock, limits = _two_folders(monkeypatch, at="W")
    monkeypatch.setattr(keys, "ask", lambda q, **kw: "timeout")
    runner.run_once() if once else runner._tick(st, [], None)
    assert limits == [("A", 5), ("W", 0)]
    assert AutoState().profile("W").get("deletes_no")


@pytest.mark.parametrize("once", [False, True])
def test_refusal_made_after_that_folder_ran_is_not_overwritten(monkeypatch, once):
    st, _clock, limits = _two_folders(monkeypatch, at="A")
    monkeypatch.setattr(keys, "ask", lambda q, **kw: "timeout")
    runner.run_once() if once else runner._tick(st, [], None)
    assert [n for n, _ in limits] == ["W", "A"]
    assert AutoState().profile("W").get("deletes_no"), "틱 끝의 저장이 다른 창의 답을 덮었다"


def test_answer_given_elsewhere_while_this_window_asks_is_kept(monkeypatch):
    st = AutoState({})
    _hold(st)
    st.save()

    class Run(_FakeRun):
        def __call__(self, args):
            other = AutoState()
            runner._note_no(other, "OTHER")
            other.save()
            return super().__call__(args)

    _handle(monkeypatch, st, Run(NINE))
    assert AutoState().profile("OTHER").get("deletes_no")
    assert not AutoState().profile("W").get("deletes_no")


def test_lifted_answer_does_not_come_back_from_disk(monkeypatch):
    st = AutoState({})
    _hold(st)
    runner._note_no(st, "W")
    st.save()
    _handle(monkeypatch, st, _FakeRun(NINE))             # 마음을 바꿔 '예'로 끝냈다
    runner._adopt_refusals(st)
    assert not runner._refusing(st, "W") and not AutoState().profile("W").get("deletes_no")


def test_n_during_the_last_batch_still_counts(env, monkeypatch):
    lp = _Loop(env, monkeypatch)
    for i in range(8):
        env.drive.web_trash(env.ids[f"d{i}.txt"])
    lp.cycle()
    env.locked.add("d7.txt")
    n = {"i": 0}

    def hit(args):
        if "--confirmed-deletes" in args:
            n["i"] += 1
            if n["i"] == 2:
                lp.keys = ["n"]

    lp.on_child = hit
    lp.press_y()
    lp.on_child = lambda args: None
    env.locked.clear()
    lp.cycle(2)
    assert env.there("d6.txt", "d7.txt") == ["d7.txt"] and lp.limits[-1] == "0"


def test_y_on_a_refused_pile_goes_straight_to_the_bulk_question(loop, monkeypatch, capsys):
    """거절한 것이 대량 삭제 기준을 넘게 쌓였다 — y 한 번으로 그 계획까지 보여 주고 묻는다."""
    _stop_after_first(loop)
    for i in range(1, 17):
        os.remove(loop.env.root / f"keep{i}.txt")
    loop.cycle()
    assert runner._bulk_holds(loop.st, ["b"]) == []
    capsys.readouterr()
    loop.press_y()
    out = capsys.readouterr().out
    assert "대량 삭제 계획을 이어서" in out and len(loop.env.drive.trashed) == 25
    loop.cycle()
    assert loop.limits[-1] == "5" and runner._holds(loop.st, ["b"]) == []


def test_auto_now_respects_the_refusal(loop):
    _stop_after_first(loop)
    loop.st.save()
    loop.answer = "timeout"
    runner.run_once()
    assert loop.limits[-1] == "0" and len(loop.env.drive.trashed) == 5


def test_restoring_everything_lifts_the_refusal(loop):
    _stop_after_first(loop)
    for i, n in enumerate(NINE_FILES):
        if loop.env.ids.get(n, "") not in loop.env.drive.trashed and not (loop.env.root / n).exists():
            node = [x for x in loop.env.drive.alive("root") if x["name"] == n]
            if node:
                (loop.env.root / n).write_bytes(node[0]["content"])
    loop.cycle(2)
    assert not runner._refusing(loop.st, "b") and len(loop.env.drive.trashed) == 5
    loop.cycle()
    assert loop.limits[-1] == "5"


def test_file_that_was_open_is_named_as_such(env, monkeypatch, capsys):
    """동의한 파일이 열려 있어 못 지웠으면 '목록에 없던 삭제'가 아니다."""
    lp = _Loop(env, monkeypatch)
    for n in SIX:
        env.drive.web_trash(env.ids[n])
    lp.cycle()
    env.locked.add("d0.txt")
    lp.press_y()
    out = capsys.readouterr().out
    assert "(5/6) 지웠습니다" in out and "1건: 지우지 못했습니다" in out and "목록에 없던" not in out
    assert "d0.txt — PermissionError: 열려 있음: d0.txt" in out
    env.locked.clear()
    lp.cycle()
    assert env.there(*SIX) == [], "동의한 1건을 다음 차례가 이어받지 않았다"


# --- 세 번째 검토(2026-12-30)에서 재현한 것 ---------------------------------
TWENTY = [f"keep{i}.txt" for i in range(20)]
ASKED = "지울 목록을 볼까요? [y/N]"


@pytest.fixture()
def bulk(env, monkeypatch):
    """이 PC 에서 20건을 지워 대량 삭제로 멈춘 상태."""
    lp = _Loop(env, monkeypatch)
    for n in TWENTY:
        os.remove(env.root / n)
    lp.cycle()
    assert runner._bulk_holds(lp.st, ["b"]) == ["b"] and not env.drive.trashed
    return lp


def _bring_back(lp, names) -> None:
    for n in names:
        node = [x for x in lp.env.drive.nodes.values() if x["name"] == n][0]
        (lp.env.root / n).write_bytes(node["content"])


@pytest.mark.parametrize("answer", ["no", "cancel"])
def test_esc_on_the_bulk_question_is_a_no_too(bulk, answer):
    """Esc 는 화면에 '아니오로 둡니다'라고 하면서 적히지 않았다 — 일부를 되살리면 남은 4건이
    임계 이하라 다음 차례가 묻지 않고 지웠다."""
    bulk.answer = answer
    bulk.press_y()
    _bring_back(bulk, TWENTY[:16])
    bulk.cycle(3)
    assert not bulk.env.drive.trashed and bulk.limits[-1] == "0"


@pytest.mark.parametrize("idle", [False, True])
def test_refused_bulk_plan_is_not_asked_again_every_cycle(bulk, capsys, idle):
    if idle:
        runner._note_no(bulk.st, "b")                    # 대기 줄에서 n
    else:
        bulk.answer = "no"
        bulk.press_y()
    capsys.readouterr()
    bulk.cycle(4)
    out = capsys.readouterr().out
    assert ASKED not in out and out.count("삭제 20건은 그대로 둡니다") == 4
    os.remove(bulk.env.root / "keep30.txt")              # 목록이 늘면 다시 묻는다
    bulk.cycle()
    assert ASKED in capsys.readouterr().out and not bulk.env.drive.trashed


def test_refused_bulk_plan_whose_list_changed_is_asked(bulk, capsys):
    """건수로 본 것은 첫 보고까지다. 그 뒤로는 목록으로 견준다 — 셋을 되살리고 새로 하나를
    지웠으면 건수는 줄었어도 답하지 않은 삭제가 있다."""
    bulk.answer = "no"
    bulk.press_y()
    bulk.cycle()
    _bring_back(bulk, TWENTY[:3])
    os.remove(bulk.env.root / "keep30.txt")
    capsys.readouterr()
    bulk.cycle()
    assert ASKED in capsys.readouterr().out and not bulk.env.drive.trashed


def test_refused_bulk_plan_that_grew_meanwhile_is_asked(bulk, capsys):
    """'아니오' 뒤 첫 차례 전에 늘어난 것까지 '아니오로 답한 목록'이라고 하지 않는다."""
    bulk.answer = "no"
    bulk.press_y()
    os.remove(bulk.env.root / "keep30.txt")
    capsys.readouterr()
    bulk.cycle()
    assert ASKED in capsys.readouterr().out and bulk.limits[-1] == "0"


def test_ctrl_c_in_a_batch_is_not_asked_again_every_cycle(loop, monkeypatch, capsys):
    n = {"i": 0}

    def kill_second(args):
        if "--confirmed-deletes" in args:
            n["i"] += 1
            if n["i"] == 2:
                monkeypatch.setattr(runner, "_OFFER_CANCEL", True)
                return "killed"

    loop.on_child = kill_second
    loop.press_y()
    loop.on_child = lambda args: None
    capsys.readouterr()
    loop.cycle(3)
    out = capsys.readouterr().out
    assert ASKED not in out and out.count("삭제 4건은 그대로 둡니다") == 3
    assert len(loop.env.drive.trashed) == 5


def test_no_to_a_list_that_shrank_since_the_notice(loop, capsys):
    """알린 뒤 5건을 되살리고, 남은 4건의 목록을 보고 '아니오' — 옛 9건의 지문을 적으면
    답한 목록을 주기마다 다시 묻는다."""
    _bring_back_five(loop)
    loop.answer = "no"
    loop.press_y()
    capsys.readouterr()
    loop.cycle(3)
    out = capsys.readouterr().out
    assert ASKED not in out and out.count("삭제 4건은 그대로 둡니다") == 3
    assert not loop.env.drive.trashed


def test_killed_bulk_run_does_not_read_the_previous_report(loop, monkeypatch, capsys):
    """9건에서 대량으로 불어나 이어 물었을 때, 보고 자리에는 앞 실행의 'ok'가 남아 있다."""
    for i in range(1, 17):
        os.remove(loop.env.root / f"keep{i}.txt")

    def die(args):
        if "--expect-delete-fp" in args:
            monkeypatch.setattr(runner, "_OFFER_CANCEL", True)
            return "killed"

    last = runner.auto_dir() / "last" / "b.json"
    assert json.loads(last.read_text(encoding="utf-8"))["outcome"] in ("ok", "no_changes")
    loop.on_child = die
    loop.press_y()
    loop.on_child = lambda args: None
    out = capsys.readouterr().out
    assert "삭제를 포함해 동기화했습니다" not in out and "끝까지 가지 못했습니다" in out
    assert runner._refusing(loop.st, "b") and not loop.env.drive.trashed


@pytest.mark.parametrize("where", ["window", "idle", "elsewhere"])
def test_no_on_a_long_bulk_hold_resumes_the_rest_soon(bulk, where):
    """'나머지는 다음 차례부터 동기화합니다' — 보류로 x8 까지 늘어난 주기가 남으면 거짓말이다."""
    (bulk.env.root / "새 글.txt").write_bytes(b"NEW")
    for _ in range(8):
        bulk.t += runner._dt.timedelta(hours=4, minutes=5)
        bulk.st.last_tick = (bulk.t - runner._dt.timedelta(minutes=2)).isoformat()
        bulk.st.data["day_start"] = (bulk.t - runner._dt.timedelta(hours=1)).isoformat()
        runner._tick(bulk.st, [], None)
    assert bulk.st.backoff_mult("b") == 8.0
    if where == "window":
        bulk.answer = "no"
        bulk.press_y()
    elif where == "idle":
        runner._note_no(bulk.st, "b")
    else:                                                # 다른 창에서 한 답이 건너왔다
        bulk.st.save()
        other = AutoState()
        runner._note_no(other, "b")
        other.save()
        runner._adopt_refusals(bulk.st)
    bulk.cycle()
    assert "새 글.txt" in [n["name"] for n in bulk.env.drive.alive("root")]
    assert runner._bulk_holds(bulk.st, ["b"]) == [] and not bulk.env.drive.trashed


@pytest.mark.parametrize("which", ["loop", "bulk"])
def test_yes_after_no_that_failed_is_asked_again(request, capsys, which):
    """마지막 답은 '예'였다 — '아니오로 답한 목록'이라며 넘어가지 않는다."""
    lp = request.getfixturevalue(which)
    lp.answer = "no"
    lp.press_y()
    if which == "bulk":
        assert runner._bulk_holds(lp.st, ["b"]) == ["b"]
    lp.answer = "yes"
    lp.on_child = lambda args: "killed" if ("--confirmed-deletes" in args
                                            or "--expect-delete-fp" in args) else None
    lp.press_y()
    lp.on_child = lambda args: None
    capsys.readouterr()
    lp.cycle()
    out = capsys.readouterr().out
    assert ASKED in out and "지난번에 끝까지 지우지 못했거나" in out
    assert lp.limits[-1] == "0" and not lp.env.drive.trashed


def test_stopping_a_bulk_run_says_some_may_be_gone(bulk, monkeypatch, capsys):
    def die(args):
        if "--expect-delete-fp" in args:
            for n in TWENTY[:7]:
                bulk.env.drive.trashed.add(
                    [x["id"] for x in bulk.env.drive.alive("root") if x["name"] == n][0])
            monkeypatch.setattr(runner, "_OFFER_CANCEL", True)
            return "killed"

    bulk.on_child = die
    bulk.press_y()
    bulk.on_child = lambda args: None
    out = capsys.readouterr().out
    assert "일부는 이미 휴지통으로 갔을 수 있습니다" in out and "지우지 않고 둡니다" not in out
    bulk.cycle(2)
    assert len(bulk.env.drive.trashed) == 7 and bulk.limits[-1] == "0"


def test_window_does_not_promise_a_key_it_will_not_read(env, monkeypatch, capsys):
    """마지막 묶음에서 못 지운 1건만 남으면 보류가 없어 대기 줄이 y 를 보지 않는다."""
    lp = _Loop(env, monkeypatch)
    for i in range(8):
        env.drive.web_trash(env.ids[f"d{i}.txt"])
    lp.cycle()
    env.locked.add("d7.txt")
    n = {"i": 0}

    def hit(args):
        if "--confirmed-deletes" in args:
            n["i"] += 1
            if n["i"] == 2:
                lp.keys = ["n"]

    lp.on_child = hit
    lp.press_y()
    lp.on_child = lambda args: None
    out = capsys.readouterr().out
    assert ("이 창에서 y 를 누르면" in out) == bool(runner._holds(lp.st, ["b"]))
    assert "다음 차례가 목록을 다시 만들어 묻습니다" in out
    lp.cycle()
    assert ASKED in capsys.readouterr().out and env.there("d7.txt") == ["d7.txt"]


@pytest.mark.parametrize("junk", ["-", "-x", "-0", "-²"])
def test_unreadable_refusal_still_means_no(junk):
    st = AutoState({})
    st.profile("W")["deletes_no"] = junk
    _hold(st, 4)
    assert runner._refusing(st, "W") and not runner._said_no(st, "W")


# ==========================================================================
# 이 PC 가 받지 못한 동료의 파일이 든 폴더 — 묻고 지운다 (2026-12-31 검토)
# ==========================================================================
@pytest.fixture()
def shared(env, monkeypatch):
    """폴더 S 에 이 PC 의 s.txt 와, 이 PC 가 이름 때문에 받지 못하는 동료의 파일이 있다."""
    env.s = env.drive.put("S", "root", type_="folder")
    env.drive.put("s.txt", env.s, b"S")
    env.lp = _Loop(env, monkeypatch)

    def ready(name: str = "plan?.txt", *, long_ago: bool = True) -> str:
        if long_ago:
            fid = env.drive.put(name, env.s, b"THEIRS")
        env.run(unattended=False, full=True)
        if not long_ago:                             # 이번 변경에서 처음 본다
            fid = env.drive.put(name, env.s, b"THEIRS")
            env.drive._event(fid, "updated")
        return fid
    env.ready = ready
    return env


@pytest.mark.parametrize("long_ago", [True, False])
@pytest.mark.parametrize("moved", [False, True])
def test_folder_with_a_file_this_pc_never_got_is_asked(shared, capsys, long_ago, moved):
    """S 를 여기서 지우거나 비우면 동료의 파일이 아무 말 없이 함께 두레이 휴지통에 갔다(0.3.7 도 같다)."""
    shared.ready(long_ago=long_ago)
    if moved:
        os.rename(shared.root / "S", shared.root / "S2")
    else:
        shutil.rmtree(shared.root / "S")
    shared.lp.cycle(4)
    assert shared.s not in shared.drive.trashed
    assert "이 PC 가 받지 않은 파일이 있거나" in capsys.readouterr().out
    shared.run(**GRADE)
    assert ("'S' 폴더에는 이 PC 가 받지 않은 항목이 1건 있습니다: S/plan?.txt"
            in capsys.readouterr().err)
    if moved:                                        # 옮긴 것은 그대로 옮겨진다
        assert any(n["name"] == "s.txt" and n["parent"] != shared.s
                   for n in shared.drive.nodes.values() if n["id"] not in shared.drive.trashed)
    shared.lp.answer = None                          # '아니오'
    shared.lp.press_y()
    assert "이 PC 에 없는 항목도 1건" in capsys.readouterr().out
    shared.lp.cycle(3)
    assert shared.s not in shared.drive.trashed
    shared.lp.answer = "yes"
    shared.lp.press_y()
    assert shared.s in shared.drive.trashed
    shared.lp.cycle(2)
    assert not runner._refusing(shared.lp.st, "b") and not runner._delete_hold(shared.lp.st, "b")


def test_file_that_came_after_the_yes_is_not_deleted_with_the_folder(shared, monkeypatch, capsys):
    shared.ready()
    shutil.rmtree(shared.root / "S")
    shared.lp.cycle()

    def answer(q, **kw):                             # 소식도 없이 — 목록에만 보인다
        shared.drive.put("또?.txt", shared.s, b"NEW")
        return "yes"
    monkeypatch.setattr(keys, "ask", answer)
    shared.lp.press_y()
    assert shared.s not in shared.drive.trashed
    assert "그 사이 폴더 안이 바뀌어" in capsys.readouterr().out


def test_folder_that_could_not_be_read_waits(shared):
    shared.ready("other.txt")
    shutil.rmtree(shared.root / "S")
    shared.drive.fail_list = {shared.s}
    rep = shared.run(**GRADE)
    assert shared.s not in shared.drive.trashed and rep["rc"] == 0 and rep["deletes"]["open"]
    shared.drive.fail_list = set()
    shared.run(**GRADE)
    assert shared.s in shared.drive.trashed


@pytest.mark.parametrize("what", ["excluded", "gone"])
def test_nothing_to_ask_about(shared, monkeypatch, what):
    """사무용 프로그램의 임시 파일이나, 서버가 이미 없다고 하는 폴더 때문에 묻거나 멈추지 않는다."""
    shared.ready("~$plan.docx")
    shutil.rmtree(shared.root / "S")
    if what == "gone":
        raw = shared.drive.iter_children

        def children(dr, pid, size=100):
            if pid == shared.s:
                raise DoorayApiError("없는 항목", status=404)
            return raw(dr, pid, size)
        monkeypatch.setattr(shared.drive, "iter_children", children)
    rep = shared.run(**GRADE)
    assert shared.s in shared.drive.trashed and not rep["deletes"].get("ask")


def test_file_a_colleague_just_moved_in_is_not_deleted_with_the_folder(shared, monkeypatch, capsys):
    """소식을 읽은 뒤 지우기 직전에 옮겨 왔다. 이 PC 도 아는 파일이라 묻지 않고 함께 지웠다."""
    shared.ready("plan.txt")
    shutil.rmtree(shared.root / "S")
    raw = shared.drive.iter_changes
    fid = next(i for i, n in shared.drive.nodes.items() if n["name"] == "keep0.txt")

    def feed(*a, **k):
        yield from raw(*a, **k)
        if shared.drive.nodes[fid]["parent"] != shared.s:
            shared.drive.nodes[fid]["parent"] = shared.s
            shared.drive._event(fid, "updated")
    monkeypatch.setattr(shared.drive, "iter_changes", feed)
    rep = shared.run(**GRADE)
    assert shared.s not in shared.drive.trashed and rep["deletes"].get("ask")
    assert "받지 않은 항목이 1건" in capsys.readouterr().err
    for _ in range(3):
        shared.run(**GRADE)
    assert (shared.root / "S" / "keep0.txt").exists() and fid not in shared.drive.trashed
    assert [n["name"] for n in shared.drive.alive(shared.s)] == ["keep0.txt"]


def test_file_moved_on_both_sides_stays_when_its_folder_here_was_deleted(shared):
    """S 에 옮겨 넣은 파일을 웹에서도 다른 데로 옮겼고, 웹에서 S 를 지웠다 — 말없이 함께 치웠다."""
    shared.ready("plan.txt")
    os.rename(shared.root / "keep0.txt", shared.root / "S" / "mine.txt")
    fid = next(i for i, n in shared.drive.nodes.items() if n["name"] == "keep0.txt")
    shared.drive.nodes[fid]["name"] = "theirs.txt"
    shared.drive._event(fid, "updated")
    shared.drive.web_trash(shared.s)
    for _ in range(3):
        shared.run(**GRADE)
    assert (shared.root / "S" / "mine.txt").exists() and (shared.root / "theirs.txt").exists()
    assert not (shared.root / "S" / "s.txt").exists()


def test_restored_folder_that_could_not_be_read_holds_an_old_deletion(shared):
    """웹에서 keep0 을 S 로 옮기고 S 를 지웠다가 되살렸다. S 의 목록을 못 읽은 실행이 keep0 을 지웠다."""
    shared.ready("plan.txt")
    fid = next(i for i, n in shared.drive.nodes.items() if n["name"] == "keep0.txt")
    shared.drive.nodes[fid]["parent"] = shared.s
    shared.drive._event(fid, "updated")
    shared.drive.web_trash(shared.s)
    shared.run(max_auto_deletes=0, max_auto_delete_mb=50)    # 지워진 것을 보고 미뤘다
    assert (shared.root / "keep0.txt").exists()
    shared.drive.web_restore(shared.s, event=True)
    shared.drive.fail_list = {shared.s}
    shared.run(**GRADE)
    assert (shared.root / "keep0.txt").exists()
    shared.drive.fail_list = set()
    for _ in range(3):
        shared.run(**GRADE)
    assert (shared.root / "S" / "keep0.txt").exists() and (shared.root / "S" / "s.txt").exists()


def test_noted_file_goes_with_its_folder_even_if_lists_kept_failing(shared):
    """웹에서 keep0 을 S 로 옮긴 뒤 S 를 지웠다. 그 두 실행이 목록을 못 읽으면 keep0 을 영영 잊었다."""
    shared.ready("plan.txt")
    names = {n["name"]: i for i, n in shared.drive.nodes.items()}
    shared.drive.nodes[names["keep0.txt"]]["parent"] = shared.s
    shared.drive._event(names["keep0.txt"], "updated")
    shared.drive._event(shared.s, "updated")                 # S 도 바뀌었다(지웠다가 되살렸다)
    shared.drive.fail_list = {shared.s, "root"}
    shared.run(**GRADE)
    assert (shared.root / "keep0.txt").exists()
    shared.drive.trashed.add(shared.s)                       # 소식이 폴더 하나로만 온다
    shared.drive._event(shared.s, "deleted")
    shared.drive.nodes[names["F"]]["name"] = "F1"            # 다른 폴더의 목록이 막혔다
    shared.drive._event(names["F"], "updated")
    shared.drive.fail_list = {names["F"]}
    shared.run(**GRADE)
    shared.drive.fail_list = set()
    for _ in range(3):
        shared.run(**GRADE)
    assert not (shared.root / "keep0.txt").exists() and not (shared.root / "S").exists()


# ------------------------------------------------ 못 지울 것 때문에 폴더 전체가 멈추지 않는다 (2026-12-31)
@pytest.fixture()
def big(env, monkeypatch):
    """파일 45개와 하위 폴더 in 이 든 폴더 S — 지우면 대량 삭제 게이트(20%)에 걸린다. 더 많으면 로컬 붕괴
    보류(절반)가 먼저 멈춘다."""
    env.s = env.drive.put("S", "root", type_="folder")
    for i in range(45):
        env.drive.put(f"s{i}.txt", env.s, f"S{i}".encode())
    env.drive.put("plan.txt", env.s, b"OURS")
    env.inner = env.drive.put("in", env.s, type_="folder")
    env.drive.put("z.txt", env.inner, b"Z")
    env.run(unattended=False, full=True)
    env.lp = _Loop(env, monkeypatch)
    return env


def _web_edit(env, name: str, content: bytes) -> str:
    fid = next(i for i, n in env.drive.nodes.items() if n["name"] == name and i not in env.drive.trashed)
    n = env.drive.nodes[fid]
    n.update(content=content, version=n["version"] + 1)
    env.drive._event(fid, "updated")
    return fid


def test_unreadable_subfolder_does_not_stop_everything(big, capsys):
    """S/in 의 목록을 늘 못 읽는데 S 를 여기서 지웠다. 틱마다 게이트에 멈추고, y 를 누르면 '지울 것이 없다'며
    묻지도 않았다 — 그 폴더의 동기화 전체가 영영 멈췄다."""
    shutil.rmtree(big.root / "S")
    big.drive.fail_list = {big.inner}
    for k in range(3):
        _web_edit(big, "keep1.txt", b"v%d" % k)
        big.lp.cycle()
        assert (big.root / "keep1.txt").read_bytes() == b"v%d" % k
        assert not runner._bulk_hold(big.lp.st, "b") and big.s not in big.drive.trashed
    capsys.readouterr()
    assert big.run(**GRADE)["rc"] == 0
    assert "미룸: S — 폴더 안에 아직 확인하지 못한 원격 파일이 있음" in capsys.readouterr().err
    big.drive.fail_list = set()
    big.lp.cycle()
    assert runner._bulk_hold(big.lp.st, "b")
    big.lp.press_y()
    assert big.s in big.drive.trashed


def _few_answers(env, monkeypatch, answers: int, status: int = 429, only=lambda fid: True) -> None:
    """두레이가 실행마다 이만큼만 메타를 답한다."""
    meta, left = env.drive.get_file_meta, {}

    def get(dr, fid):
        if only(fid):
            n = left["n"] = left.get("n", answers) - 1
            if n < 0:
                raise DoorayApiError("너무 잦음", status=status)
        return meta(dr, fid)
    monkeypatch.setattr(env.drive, "get_file_meta", get)
    env.lp.on_child = lambda args: left.clear()


@pytest.mark.parametrize("what", ["files", "folder"])
def test_part_of_a_mass_deletion_is_asked_while_lookups_fail(big, monkeypatch, what):
    """파일 45개가 한꺼번에 사라졌는데 두레이가 실행마다 3건만 답했다. 게이트는 답을 들은 3건만 세어, 30분마다
    3건씩 전부 묻지 않고 두레이 휴지통에 보냈다(0.3.7 도 같다)."""
    d = big.drive
    _web_edit(big, "keep1.txt", b"LATER")
    if what == "files":
        for i in range(45):
            os.remove(big.root / "S" / f"s{i}.txt")
        _few_answers(big, monkeypatch, 3)
    else:                                   # 폴더 S 는 확인이 안 되고, 함께 사라진 둘만 확인된다
        shutil.rmtree(big.root / "S")
        os.remove(big.root / "d0.txt")
        os.remove(big.root / "d1.txt")
        _few_answers(big, monkeypatch, 0, only=lambda f: f not in (big.ids["d0.txt"], big.ids["d1.txt"]))
    for _ in range(3):
        big.lp.cycle()
        assert not d.trashed and runner._delete_hold(big.lp.st, "b")
        assert (big.root / "keep1.txt").read_bytes() == b"LATER"       # 나머지 동기화는 이어진다
    big.lp.press_y()
    assert len(d.trashed) == (3 if what == "files" else 2)      # 보여 준 것만


def test_few_or_refused_lookups_do_not_make_a_question(big, monkeypatch):
    """조회가 몇 건 안 되거나, 볼 권한이 없어 영영 답을 못 듣는 것 때문에 평소의 삭제를 묻지는 않는다."""
    shutil.rmtree(big.root / "S")
    os.remove(big.root / "d0.txt")
    _few_answers(big, monkeypatch, 0, status=403, only=lambda f: f != big.ids["d0.txt"])
    big.lp.cycle()
    assert big.drive.trashed == {big.ids["d0.txt"]} and not runner._delete_hold(big.lp.st, "b")


def test_few_failed_lookups_do_not_make_a_question(big, monkeypatch):
    for i in range(4):
        os.remove(big.root / f"d{i}.txt")
    _few_answers(big, monkeypatch, 2)
    big.lp.cycle()
    assert len(big.drive.trashed) == 2 and not runner._delete_hold(big.lp.st, "b")


@pytest.mark.parametrize("gone,answers", [(8, 5), (12, 1), (6, 3)])
def test_auto_limit_counts_what_could_not_be_looked_up(big, monkeypatch, capsys, gone, answers):
    """대량 삭제 기준보다는 적은 파일이 함께 사라졌다. 답을 들은 것만 5건 한도와 견주던 구현은 30분마다 몇 건씩,
    한 번도 묻지 않고 전부 두레이 휴지통에 보냈다(0.3.7 도 같다)."""
    for i in range(gone):
        os.remove(big.root / "S" / f"s{i}.txt")
    _few_answers(big, monkeypatch, answers)
    for _ in range(4):
        big.lp.cycle()
        assert not big.drive.trashed and runner._delete_hold(big.lp.st, "b")["count"] == answers
    big.lp.press_y()
    assert f"확인할 수 없는 {gone - answers}건은 이 목록에 없습니다" in capsys.readouterr().out
    assert len(big.drive.trashed) == answers


def _delete_one_by_one(big, *names: str) -> None:
    """평범한 삭제가 하나씩 온다 — 창에서 묻지 않고 다음 차례에 지워져야 한다."""
    for name in names:
        os.remove(big.root / "S" / name)
        big.lp.cycle()
        assert any(big.drive.nodes[i]["name"] == name for i in big.drive.trashed), name
        assert not runner._holds(big.lp.st, ["b"])


def test_excluded_folder_does_not_hold_deletions(big, monkeypatch):
    """하위 폴더 하나를 제외 규칙에 넣었다. 그 안의 것은 이 PC 에 그대로 있는데 '사라졌는데 못 물어봤다'고 세고,
    한 번에 물어볼 수 있는 몫까지 다 써서, 그 뒤로는 파일 하나를 지울 때마다 창이 물었다."""
    held = big.drive.put("raw", "root", type_="folder")
    for i in range(20):
        big.drive.put(f"r{i}.txt", held, b"R%d" % i)
    big.run(unattended=False, full=True)
    assert (big.root / "raw" / "r0.txt").exists()
    for i in range(3):                  # 기록이 raw 보다 뒤다 — 차례대로 물으면 raw 가 몫을 다 쓴다
        big.drive.put(f"late{i}.txt", big.s, b"L%d" % i)
    big.run(unattended=False, full=True)
    p = cfg.load_config("b")
    p.exclude = ["raw/"]
    cfg.save_config(p)
    monkeypatch.setattr(cli_main, "DEFAULT_PROBE_BUDGET", 12)
    big.lp.cycle()
    _delete_one_by_one(big, "s0.txt", "late0.txt", "late1.txt", "late2.txt")
    assert (big.root / "raw" / "r0.txt").exists() and held not in big.drive.trashed


def test_one_lookup_that_never_answers_does_not_hold_deletions(big, monkeypatch):
    """전에 지운 파일 하나를 두레이가 영영 답하지 않는다(500). 그것까지 '함께 사라진 것'으로 세면 그 뒤의 삭제가
    하나하나 전부 질문이 된다. 하루가 지나면 함께 사라진 것이 아니다."""
    monkeypatch.setattr(cli_main, "REFUSED_RUNS", 3)
    odd = next(i for i, n in big.drive.nodes.items() if n["name"] == "s9.txt")
    _few_answers(big, monkeypatch, 0, status=500, only=lambda fid: fid == odd)
    fits = AUTO["max_auto_deletes"]
    for i in range(fits):
        os.remove(big.root / "S" / f"s{i}.txt")
    os.remove(big.root / "S" / "s9.txt")
    for _ in range(3):
        big.lp.cycle()
        assert runner._delete_hold(big.lp.st, "b")["count"] == fits     # 함께 사라졌다 — 하나 더 세어 묻는다
    big.lp.cycle()
    assert len(big.drive.trashed) == fits and not runner._holds(big.lp.st, ["b"])
    for i in range(fits):
        os.remove(big.root / "S" / f"s{i + 10}.txt")
    big.lp.cycle()
    assert len(big.drive.trashed) == 2 * fits and not runner._holds(big.lp.st, ["b"])
    assert odd not in big.drive.trashed


@pytest.mark.parametrize("later", ["web", "here"])
def test_one_failed_listing_does_not_hold_deletions(big, capsys, later):
    """웹에서 지운 파일 하나를 지울 차례에 그 폴더의 목록을 한 번 못 읽었다. 그것 하나로 창이 '답할 때까지 전부
    묻는' 상태가 되어, 그 파일도 그 뒤의 평범한 삭제도 영영 남았다."""
    d, one, other = big.drive, big.s, big.ids["d1.txt"]
    fid = next(i for i, n in d.nodes.items() if n["name"] == "s0.txt")
    big.locked.add("s0.txt")                        # 열려 있어 바로는 못 지운다
    d.web_trash(fid)
    big.lp.cycle()
    assert (big.root / "S" / "s0.txt").exists()
    big.locked.clear()
    d.fail_list = {one}
    capsys.readouterr()
    big.lp.cycle()
    assert (big.root / "S" / "s0.txt").exists() and runner._delete_hold(big.lp.st, "b")
    assert "아직 살아 있는지 모르거나" in capsys.readouterr().out
    d.fail_list = set()
    big.lp.cycle()
    assert not (big.root / "S" / "s0.txt").exists() and not runner._holds(big.lp.st, ["b"])
    if later == "web":
        d.web_trash(other)
    else:
        os.remove(big.root / "d1.txt")
    big.lp.cycle()
    assert other in d.trashed and not (big.root / "d1.txt").exists()
    assert not runner._holds(big.lp.st, ["b"]) and not runner._refusing(big.lp.st, "b")


def test_no_to_the_rest_is_not_asked_again(big, capsys):
    """S/in 을 못 읽어 S 는 빼고 두 건만 묻고 '아니오'를 들었다. 다음 실행은 S 까지 세어 미루므로 건수가 영영
    맞지 않았고, 같은 질문이 30분마다 돌아왔다."""
    shutil.rmtree(big.root / "S")
    os.remove(big.root / "d0.txt")
    os.remove(big.root / "d1.txt")
    big.drive.fail_list = {big.inner}
    big.lp.cycle()
    big.lp.answer = "no"
    capsys.readouterr()
    big.lp.press_y()
    out = capsys.readouterr().out
    assert "지울 항목 2건" in out and "지금 두레이에서 확인할 수 없는 49건은 이 목록에 없습니다" in out
    for _ in range(3):
        big.lp.cycle()
        out = capsys.readouterr().out
        assert "[y/N]" not in out and "아니오로 답한 목록" in out
    assert not big.drive.trashed


def test_deleting_from_a_huge_folder_does_not_reread_it_each_time(env, monkeypatch):
    """파일이 수천 개인 폴더는 목록 한 번에 10초가 넘게 걸린다. 다 읽고 나면 이미 낡은 것이라, 파일 하나를 지울
    때마다 폴더 전체를 다시 읽었다."""
    from types import SimpleNamespace

    from dooray_sync.core import remote as rm
    clock, d = [0.0], env.drive
    kids, meta = d.iter_children, d.get_file_meta
    monkeypatch.setattr(rm, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    def slow_list(*a, **k):
        clock[0] += 12.0
        yield from kids(*a, **k)

    def slow_meta(*a, **k):
        clock[0] += 2.0
        return meta(*a, **k)
    for i in range(8):
        os.remove(env.root / f"d{i}.txt")
    monkeypatch.setattr(d, "iter_children", slow_list)
    monkeypatch.setattr(d, "get_file_meta", slow_meta)
    d.listed.clear()
    env.run(unattended=False)
    assert len(d.trashed) == 8 and d.listed.count("root") <= 1


def test_preview_that_could_not_read_the_folder_says_so(big, capsys):
    shutil.rmtree(big.root / "S")
    big.lp.cycle()
    big.drive.fail_list = {big.inner}
    big.lp.press_y()
    out = capsys.readouterr().out
    assert "확인하지 못한 항목이 있어 지울 목록을 만들 수 없습니다" in out and "보류를 풉니다" not in out
    assert runner._bulk_hold(big.lp.st, "b") and big.s not in big.drive.trashed


@pytest.mark.parametrize("name, twin", [("plan.txt", "PLAN.TXT"), ("보고.txt", "\u1107\u1169\u1100\u1169.txt")])
@pytest.mark.parametrize("many", [False, True])
def test_name_twin_in_a_renamed_folder_is_asked(shared, capsys, name, twin, many):
    """동료가 S/plan.txt 옆에 S/PLAN.TXT 를 저장하고 S 의 이름을 바꿨다. 이 PC 에는 하나만 담을 수 있어, 그
    폴더를 지우거나 옮기면 '아직 확인하지 못했다'만 되풀이하고 영영 묻지 않았다."""
    for i in range(45 if many else 0):
        shared.drive.put(f"s{i}.txt", shared.s, f"S{i}".encode())
    shared.ready(name)
    other = shared.drive.put(twin, shared.s, b"THEIRS")
    shared.drive._event(other, "updated")
    _rename(shared, shared.s, "R")
    shared.lp.cycle(2)
    assert (shared.root / "R" / "s.txt").exists()
    shutil.rmtree(shared.root / "R")
    shared.lp.cycle(2)
    assert shared.s not in shared.drive.trashed
    shared.lp.answer = "no"                          # 나머지 동기화는 이어진다
    shared.lp.press_y()
    _web_edit(shared, "keep1.txt", b"LATER")
    shared.lp.cycle(2)
    assert (shared.root / "keep1.txt").read_bytes() == b"LATER" and shared.s not in shared.drive.trashed
    capsys.readouterr()
    shared.run(**GRADE)
    assert "'R' 폴더에는 이 PC 가 받지 않은 항목이 1건 있습니다" in capsys.readouterr().err
    shared.lp.answer = "yes"
    shared.lp.press_y()
    assert shared.s in shared.drive.trashed


def test_saved_into_the_folder_while_this_pc_was_uploading(shared, monkeypatch, capsys):
    """S 를 지우고 큰 파일을 넣었다. S 를 확인한 뒤 업로드가 도는 동안 동료가 S 에 저장한 것이 함께 갔다
    (0.3.7 도 같다)."""
    monkeypatch.setattr("dooray_sync.core.remote.LOOK_AGAIN_AFTER", 0, raising=False)
    shared.ready("other.txt")
    shutil.rmtree(shared.root / "S")
    (shared.root / "video.mp4").write_bytes(b"BIG")
    real, news = shared.drive.upload_new, []

    def slow(*a, **k):
        if not news:
            news.append(_web_edit(shared, "s.txt", b"HIS WORK"))
            news.append(shared.drive.put("new.docx", shared.s, b"HIS FILE"))
            shared.drive._event(news[-1], "updated")
        return real(*a, **k)
    monkeypatch.setattr(shared.drive, "upload_new", slow)
    shared.run(**GRADE)
    assert shared.s not in shared.drive.trashed
    text = capsys.readouterr()
    assert "그 사이 두레이의 그 폴더에 새로 저장된 것이 있습니다" in text.out + text.err
    for _ in range(2):
        shared.run(**GRADE)
    assert not set(news) & shared.drive.trashed and shared.s not in shared.drive.trashed
    assert (shared.root / "S" / "s.txt").read_bytes() == b"HIS WORK"
    assert (shared.root / "S" / "new.docx").read_bytes() == b"HIS FILE"


def test_data_under_a_rule_the_person_added_is_asked(shared, capsys):
    """`raw/` 를 제외해 둔 폴더의 이름을 바꾸자, 거기 있던 동료의 자료가 아무 말 없이 휴지통에 갔다
    (0.3.7 도 같다). 말없이 함께 가도 되는 것은 사무용 프로그램의 임시 파일뿐이다."""
    p = cfg.load_config("b")
    p.exclude = [*p.exclude, "raw/"]
    cfg.save_config(p)
    shared.drive.put("r.csv", shared.drive.put("raw", shared.s, type_="folder"), b"THEIRS")
    shared.run(unattended=False, full=True)
    os.rename(shared.root / "S", shared.root / "S2")
    shared.lp.cycle(2)
    assert shared.s not in shared.drive.trashed
    shared.run(**GRADE)
    assert "S/raw/r.csv" in capsys.readouterr().err
    shared.lp.press_y()
    assert shared.s in shared.drive.trashed


@pytest.mark.parametrize("again", [False, True])
def test_the_question_counts_each_thing_once(shared, capsys, again):
    """이 PC 에 담을 수 없는 이름의 파일을 두 번 세거나(3건과 1건), 다시 저장되면 말하지 않았다."""
    fid = shared.ready()
    shutil.rmtree(shared.root / "S")
    shared.lp.cycle()
    if again:
        shared.drive.nodes[fid].update(content=b"THEIRS 2", version=2)
        shared.drive._event(fid, "updated")
    capsys.readouterr()
    shared.lp.press_y()
    out = capsys.readouterr().out
    assert "지울 항목 2건" in out and "이 PC 에 없는 항목도 1건" in out


@pytest.mark.parametrize("what", ["nine", "locked"])
def test_unreadable_folder_elsewhere_does_not_block_deletions(env, monkeypatch, what):
    """권한이 없어 늘 못 읽는 폴더 하나가 다른 원격 삭제를 전부 막았다 — '예'라고 해도 그랬다."""
    d = env.drive
    q = d.put("Q", "root", type_="folder")
    d.put("a.txt", q, b"QA")
    env.run(unattended=False, full=True)
    d.fail_list = {q}
    _rename(env, q, "Q2")
    env.run(**GRADE)
    names = NINE_FILES if what == "nine" else ["d0.txt"]
    ids = {n["name"]: i for i, n in d.nodes.items()}
    for n in names:
        d.web_trash(ids[n])
    lp = _Loop(env, monkeypatch)
    if what == "locked":
        env.locked.add("d0.txt")
    lp.cycle()
    env.locked.clear()
    if what == "nine":
        assert runner._delete_hold(lp.st, "b")
        lp.press_y()
    lp.cycle(2)
    assert not env.there(*names) and not env.undone()


# ------------------------------------------------ 한꺼번에 사라진 것의 일부만 지울 수 있을 때 (2026-12-31)
@pytest.fixture()
def wiped(big):
    """S(49건)와 T(4건)와 d0.txt 가 이 PC 에서 한꺼번에 사라졌는데 S/in 의 목록을 못 읽는다."""
    big.t = big.drive.put("T", "root", type_="folder")
    for i in range(3):
        big.drive.put(f"t{i}.txt", big.t, f"T{i}".encode())
    big.run(unattended=False, full=True)
    shutil.rmtree(big.root / "S")
    shutil.rmtree(big.root / "T")
    os.remove(big.root / "d0.txt")
    big.drive.fail_list = {big.inner}
    return big


def test_the_rest_of_a_mass_deletion_is_not_done_unasked(wiped, capsys):
    """대량 삭제 기준을 넘었는데 S 를 확인할 수 없자, 나머지가 기준 아래라며 묻지도 않고 두레이 휴지통에 갔다."""
    for kw in (GRADE, dict(unattended=False), dict(unattended=False)):
        _web_edit(wiped, "keep1.txt", str(kw).encode())
        rep = wiped.run(**kw)
        assert rep["rc"] == 0 and rep["deletes"]["ask"] and not wiped.drive.trashed
        assert (wiped.root / "keep1.txt").read_bytes() == str(kw).encode()     # 나머지는 이어진다
    err = capsys.readouterr().err
    assert "지울 것으로 나온 항목이 모두 54건입니다" in err and "나머지 5건도 확인하기 전에는" in err


@pytest.mark.parametrize("answer", ["no", "yes", "none"])
def test_the_window_asks_about_the_rest(wiped, capsys, answer):
    lp = wiped.lp
    lp.cycle(3)
    assert runner._delete_hold(lp.st, "b") and not wiped.drive.trashed
    lp.answer = answer
    if answer != "none":
        lp.press_y()
        assert "지울 항목 5건" in capsys.readouterr().out
    lp.cycle(3)
    single = wiped.ids["d0.txt"]
    assert wiped.drive.trashed == ({wiped.t, single} | (wiped.drive.trashed & {
        n["id"] for n in wiped.drive.nodes.values() if n["parent"] == wiped.t})
        if answer == "yes" else set())
    wiped.drive.fail_list = set()                    # 이제 S 를 볼 수 있다
    lp.cycle()
    if answer == "no":                               # 거절한 폴더는 답이 바뀔 때까지 한 건도 지우지 않는다
        assert not wiped.drive.trashed
    else:                                            # 이번에는 전부 센 대량 삭제로 묻는다
        assert wiped.s not in wiped.drive.trashed and runner._holds(lp.st, ["b"]) == ["b"]
    lp.answer = "yes"
    lp.press_y()
    lp.cycle(2)
    assert {wiped.s, wiped.t, single} <= wiped.drive.trashed


@pytest.mark.parametrize("name, twin", [("in", "IN"), ("자료", "\u110c\u1161\u1105\u116d")])
@pytest.mark.parametrize("how", ["deleted", "renamed"])
def test_folder_twin_is_asked(shared, capsys, name, twin, how):
    """동료가 S/자료 옆에 이름이 같은 폴더를 또 만들었다(맥에서 올리면 그렇게 된다). 그 뒤로 S 를 지우거나 이름을
    바꾸면 '아직 확인하지 못했다'만 되풀이하고 영영 묻지 않았다."""
    first = shared.drive.put(name, shared.s, type_="folder")
    shared.drive.put("x.txt", first, b"X")
    shared.ready("plan.txt")
    second = shared.drive.put(twin, shared.s, type_="folder")
    shared.drive._event(second, "updated")
    shared.drive._event(shared.drive.put("y.txt", second, b"Y"), "updated")
    shared.lp.cycle(3)
    assert {p.name for p in (shared.root / "S" / name).glob("*.txt")} == {"x.txt", "y.txt"}
    if how == "deleted":
        shutil.rmtree(shared.root / "S")
    else:
        os.rename(shared.root / "S", shared.root / "S2")
    shared.lp.cycle(2)
    assert shared.s not in shared.drive.trashed and runner._delete_hold(shared.lp.st, "b")
    capsys.readouterr()
    shared.lp.press_y()
    n = 1 if how == "deleted" else 2                 # 옮기면 S 에는 이름이 같은 두 폴더만 남는다
    assert f"이 PC 에 없는 항목도 {n}건" in capsys.readouterr().out
    shared.lp.cycle()
    assert shared.s in shared.drive.trashed
    if how == "renamed":
        assert {p.name for p in (shared.root / "S2" / name).glob("*.txt")} == {"x.txt", "y.txt"}


@pytest.mark.parametrize("what", ["edited", "moved", "renamed", "trashed", "unread", "nothing"])
@pytest.mark.parametrize("listed,own", [(True, False), (False, False), (True, True), (False, True)])
def test_file_changed_while_this_pc_was_uploading(env, monkeypatch, capsys, what, listed, own):
    """파일 하나를 지우고 큰 파일을 넣었다. 업로드가 도는 동안 동료가 고친 것이 묻지 않고 함께 갔다(0.3.7 도 같다).
    own: 바로 앞 실행에서 이 PC 가 올린 파일이다 — 이번 소식에 나오는데 거기에는 담은 폴더가 적혀 있지 않아,
    동료가 옮긴 것을 못 알아봤다."""
    monkeypatch.setattr("dooray_sync.core.remote.LOOK_AGAIN_AFTER", 0, raising=False)
    if listed:                                      # 처음 몇 건은 목록 대신 하나씩 묻는다
        monkeypatch.setattr("dooray_sync.core.remote.ASK_SINGLY", 0, raising=False)
    d, fid = env.drive, env.ids["d0.txt"]
    box = d.put("보관", "root", type_="folder")
    env.run(unattended=False, full=True)
    if own:
        os.remove(env.root / "d0.txt")
        env.run(**GRADE)
        (env.root / "d0.txt").write_bytes(b"D0")
        env.run(**GRADE)
        fid = next(i for i, n in d.nodes.items() if n["name"] == "d0.txt" and i not in d.trashed)
        d._event(fid, "updated")
    os.remove(env.root / "d0.txt")
    (env.root / "video.mp4").write_bytes(b"BIG")
    real, done = d.upload_new, []
    kids, meta = d.iter_children, d.get_file_meta

    def refuse(*a, **k):
        raise DoorayApiError("안 됨", status=500)

    def slow(*a, **k):
        if not done:
            done.append(1)
            if what == "edited":
                _web_edit(env, "d0.txt", b"HIS WORK")
            elif what == "moved":
                d.nodes[fid]["parent"] = box
                d._event(fid, "updated")
            elif what == "renamed":
                _rename(env, fid, "최종.txt")
            elif what == "trashed":
                d.web_trash(fid)
            if what == "unread" or not listed:
                monkeypatch.setattr(d, "iter_children", refuse)
            if what == "unread":
                monkeypatch.setattr(d, "get_file_meta", refuse)
        return real(*a, **k)
    monkeypatch.setattr(d, "upload_new", slow)
    env.run(**GRADE)
    monkeypatch.setattr(d, "iter_children", kids)
    monkeypatch.setattr(d, "get_file_meta", meta)
    if what == "nothing":
        assert fid in d.trashed
        return
    assert what == "trashed" or fid not in d.trashed
    for _ in range(3):
        env.run(**GRADE)
    now = {"edited": "d0.txt", "moved": "보관/d0.txt", "renamed": "최종.txt"}.get(what)
    if now:
        assert fid not in d.trashed and _tree(env)[now] == (b"HIS WORK" if what == "edited" else b"D0")
    else:
        assert fid in d.trashed and "d0.txt" not in _tree(env)
