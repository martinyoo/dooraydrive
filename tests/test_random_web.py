"""웹과 이 PC 에서 무작위로 일하며 돌린다 (2026-12-31).

시험에 적어 둔 순서는 언제나 다 통과했고, 결함은 떠올리지 못한 순서에서 나왔다. 여기 있는 것은 0.3.8 을 만들며
임시로 돌리던 검사를 저장소로 옮긴 것이다. 고정한 씨앗만 돌리므로 결과는 늘 같다. core 의 판정·계획·실행이나
원격 뷰를 고친 뒤에는 씨앗을 늘려 돌린다:

    $env:DSYNC_RANDOM = 300; python -m pytest -q tests/test_random_web.py

웹은 실행과 실행 사이뿐 아니라 **프로그램이 목록을 읽는 도중에도** 바뀐다. 묻는 것:
  1. 사람이 이 PC 에서 아무것도 안 했으면 원격은 그대로다(quiet).
  2. 이 PC 가 덮거나 지우는 원격 내용은 이 PC 에 한 번은 있었다.
  3. 웹에 살아 있는 것을 이 PC 에서 휴지통에 보내지 않는다.
  4. 사람이 여기서 만들고 고친 내용은 사라지지 않는다.
  5. 조용해지면 양쪽이 같아지고 더 할 일이 없다. 끝에는 실패한 실행도 없다.

씨앗을 늘리면 드물게 5에 걸리는 알려진 한계가 둘 있다. 하나(7016): 이 PC 가 폴더를 지우는 몇 초 사이에 웹이 그
안으로 옮겨 넣은 것은 함께 두레이 휴지통에 가고 이 PC 의 것은 옛 자리에 남는다. 실패 글에 '쓸려 간 것'으로
적을 뿐 **봐주지 않는다** — 봐주게 했더니 같은 모양의 진짜 결함(6067)까지 통과했다.
거꾸로 하나(51197): 새 파일을 올리는 그 순간 웹이 폴더를 지우면 휴지통에 든 폴더 안으로 올라가고, 새 파일은
이 PC 에만 남는다. 실제 두레이가 그런 올리기를 받아 주는지는 실측하지 못했다.

"하나로"는 폴더의 삭제·되살림이 폴더 하나의 소식으로만 오기도 하고, 서버가 폴더를 거절하기도 하는 방식이다
(실제로 어느 쪽인지 실측하지 못했다). 이 방식에서 씨앗을 늘리면 20개에 하나쯤 5에 걸린다(42, 48, 90, 272) —
도는 중에 웹이 지운 폴더에 들어 있던 것의 **사본이 이 PC 에 남는다.** 잃는 것은 없고 전체 순회가 치운다.
'이 PC 에만'이 아닌 것이 나오면 새 결함이다.
"""
from __future__ import annotations

import dataclasses
import os
import random
import shutil
from collections import Counter
from pathlib import Path

import pytest

from dooray_sync import config as cfg
from dooray_sync.api.client import DoorayApiError
from dooray_sync.cli import main as cli
from tests.test_blocked_moves import _remote, _tree
from tests.test_delete_batches import env  # noqa: F401
from tests.test_stale_paths import _cut

# 0.3.8 을 만드는 동안의 코드가 실제로 걸린 순서와, 그 밖의 몇 개. 섞는 방법을 바꾸면 같은 씨앗이 다른
# 순서가 되므로, 바꾼 뒤에는 옛 코드에 돌려 다시 고른다.
PICKED = (1, 4, 24, 35, 58, 59, 96, 116, 120, 125, 130, 140, 177, 187, 6067)
# 삭제·되살림의 소식이 폴더 하나로만 오기도 하고, 서버가 폴더를 거절하기도 할 때(news="하나로") 걸린 순서.
PICKED_ONE = (4, 9, 55, 61, 84, 95, 108)
MANY, FIRST = int(os.environ.get("DSYNC_RANDOM", "0")), int(os.environ.get("DSYNC_RANDOM_FROM", "0"))
RUN = dict(unattended=False, allow_bulk_delete=True)
WRITES = ("upload_new", "upload_version", "create_folder_ex", "move", "rename", "move_to_trash")


class _World:
    def __init__(self, e, monkeypatch, seed: int, *, person: bool, asked_path: bool,
                 by_one: bool = False) -> None:
        self.e, self.d, self.mp = e, e.drive, monkeypatch
        self.r, self.person, self.n = random.Random(seed), person, 0
        self.log: list[str] = []                    # 실패했을 때 무엇을 했는지
        self.bad: list[str] = []
        self.strict = seed % 2 == 0
        # 소식이 어떻게 오는지는 따로 뽑는다 — 같은 난수에서 뽑으면 고른 씨앗이 다른 순서가 된다
        self.how = random.Random(f"소식 {seed}") if by_one else None
        self.denied: set[str] = set()               # 이번 실행에서 서버가 보여 주지 않는 폴더
        self.busy = False                           # 도는 중에 웹이 바뀔 차례인가
        self.fresh: set[str] = set()                # 이번 실행 도중에 웹에서 바뀐 항목
        self.past: dict[str, list[str]] = {}        # 웹에서 고친 문서의 옛 내용
        self.had: set[str] = set()                  # 이 PC 에 한 번은 있었던 내용
        self.mine: set[str] = set()                 # 사람이 여기서 만든 내용(누가 지우거나 고치면 뺀다)
        self.dropped: set[str] = set()              # 사람이 여기서 지우거나 고쳐 없앤 내용
        self.swept: set[str] = set()                # 폴더를 지우는 그 실행에 웹이 옮겨 넣은 것의 내용
        d = self.d
        d.nodes = {"root": d.nodes["root"]}
        d.events, d.trashed = [], set()
        for x in cfg.db_path("b").parent.glob(cfg.db_path("b").name + "*"):
            x.unlink()
        shutil.rmtree(e.root)
        e.root.mkdir()
        top = {}
        for path in ("A/a.txt", "A/b.txt", "A/U/c.txt", "A/U/V/d.txt", "B/e.txt", "B/U/f.txt", "t.txt"):
            up = "root"
            *dirs, name = path.split("/")
            for i in range(len(dirs)):
                key = "/".join(dirs[:i + 1])
                up = top[key] = top.get(key) or d.put(dirs[i], up, type_="folder")
            d.put(name, up, self._text(path))
        d.put("keep.txt", "root", b"K")
        for fid in list(d.nodes)[1:]:
            d._event(fid, "updated")
        self._wrap(asked_path)
        assert e.run(**RUN)["rc"] == 0
        self.had = set(_tree(e).values())

    def _text(self, what: str = "") -> bytes:
        self.n += 1
        return f"{what}#{self.n}".encode()

    def say(self, *a) -> None:
        self.log.append(" ".join(map(str, a)))

    # ------------------------------------------------------------ 가짜 두레이
    def _wrap(self, asked_path: bool) -> None:
        d = self.d
        feed, kids, meta = d.iter_changes, d.iter_children, d.get_file_meta

        def _changes(*a, **k):
            rows = list(feed(*a, **k))
            for ev, at in rows:
                if asked_path and not ev.is_deleted:        # 물어본 때의 경로 — 아니면 난 때의 경로
                    ev = dataclasses.replace(ev, name=d.nodes[ev.file_id]["name"],
                                             parent_path=meta("d", ev.file_id).parent_path)
                yield ev, at
            self._meanwhile()

        def _children(dr, pid, size=100):
            if pid in self.denied:
                raise DoorayApiError("거절", status=403)
            rows = list(kids(dr, pid, size))
            self._meanwhile()
            return iter(rows)

        def _meta(dr, fid):
            if self.denied and not self.denied.isdisjoint(self.above(fid)):
                raise DoorayApiError("거절", status=403)
            got = meta(dr, fid)
            self._meanwhile()
            return got
        for name, f in (("iter_changes", _changes), ("iter_children", _children), ("get_file_meta", _meta)):
            self.mp.setattr(d, name, f)
        for name in WRITES:
            self.mp.setattr(d, name, self._write(name, getattr(d, name)))
        bin_ = cli.SyncExecutor.__init__.__globals__["send_to_trash"]

        def _to_bin(target):
            for f in [Path(target), *Path(target).rglob("*")]:
                if f.is_file() and ".dooraysync_tmp" not in f.parts:
                    text = f.read_bytes().decode()
                    # 같은 내용의 문서가 둘일 수 있다 — 하나라도 웹에서 지워졌으면 그것으로 친다
                    same = [i for i, n in d.nodes.items()
                            if text in (n["content"].decode(), *self.past.get(i, ()))]
                    if same and all(self.live(i) and i not in self.fresh for i in same) \
                            and text not in self.dropped:
                        self.bad.append(f"살아 있는데 이 PC 에서 휴지통에: {f.name} {text}")
            bin_(target)
        self.mp.setattr("dooray_sync.core.executor.send_to_trash", _to_bin)

    def _write(self, name: str, real):
        def go(dr, fid, *a, **k):
            if not self.person and name != "create_folder_ex":
                self.bad.append(f"사람이 아무것도 안 했는데 {name} {self.path(fid)} {a}")
            if name in ("move_to_trash", "upload_version"):
                for i in self.below(fid) if name == "move_to_trash" else [fid]:
                    n = self.d.nodes[i]
                    if n["type"] == "file" and self.live(i) and i not in self.fresh \
                            and n["content"].decode() not in self.had | self.mine:
                        self.bad.append(f"본 적 없는 것을 {name}: {self.path(i)} {n['content']}")
            if name == "move_to_trash":
                self.swept |= {self.d.nodes[i]["content"].decode()
                               for x in self.fresh & set(self.below(fid)) - {fid} if self.live(x)
                               for i in self.below(x) if self.d.nodes[i]["type"] == "file"}
            into = a[0] if name == "move" else fid
            if self.strict and name != "move_to_trash" and not self.live(into):
                raise DoorayApiError("없는 항목", status=404)       # 휴지통 안에 쓰면 실패하는 서버
            before = set(self.d.nodes)
            out = real(dr, fid, *a, **k)
            self.mine -= {self.d.nodes[i]["content"].decode()
                          for i in {fid, *self.d.nodes} - before | {fid} if not self.live(i)}
            made = set(self.d.nodes) - before
            if made and not self.person:
                self.bad.append(f"사람이 아무것도 안 했는데 만들었다: {[self.path(i) for i in made]}")
            busy, denied = self.busy, self.denied
            self.busy, self.denied = False, set()   # 소식을 적는 사이에는 바뀌지 않는다
            for i in made or {fid}:
                self.d._event(i, "deleted" if i in self.d.trashed else "updated")
            self.busy, self.denied = busy, denied
            return out
        return go

    def path(self, fid: str) -> str:
        parts = []
        while fid and fid != "root":
            parts.append(self.d.nodes[fid]["name"])
            fid = self.d.nodes[fid]["parent"]
        return "/".join(reversed(parts))

    def above(self, fid: str) -> list[str]:
        out = []
        while fid in self.d.nodes and (fid := self.d.nodes[fid]["parent"]):
            out.append(fid)
        return out

    def _told(self, before: list, fid: str) -> None:
        """폴더의 삭제·되살림을 폴더 하나의 소식으로 줄인다. 어느 쪽인지 실측하지 못했다."""
        if self.how and self.how.random() < .5:
            self.d.events = [e for e in before if e.file_id != fid] + [
                e for e in self.d.events if e.file_id == fid]

    def live(self, fid: str) -> bool:
        while fid and fid != "root":
            if fid in self.d.trashed:
                return False
            fid = self.d.nodes[fid]["parent"]
        return True

    def below(self, fid: str) -> list[str]:
        out = [fid]
        for i in out:
            out += [n["id"] for n in self.d.nodes.values() if n["parent"] == i]
        return out

    # ------------------------------------------------------------ 웹에서 하는 일
    def _meanwhile(self) -> None:
        if self.busy and self.r.random() < .2:
            self.busy = self.r.random() < .6
            self.web("도는 중 ")

    def web(self, when: str = "") -> None:
        busy, denied = self.busy, self.denied
        self.busy, self.denied = False, set()       # 거절은 이 PC 에만 한다 — 가짜 드라이브가 소식을 적을 때도 묻는다
        self._web(when)
        self.busy, self.denied = busy, denied

    def _web(self, when: str) -> None:
        r, d, before = self.r, self.d, set(self.d.nodes)
        items = [i for i in d.nodes if i != "root" and self.live(i)
                 and not d.nodes[i]["name"].startswith("keep")]
        if not items:
            return
        dirs = [i for i in items if d.nodes[i]["type"] == "folder"]
        what = r.choice(["new", "newdir", "rename", "rename", "rename", "move", "move", "move", "move",
                         "edit", "trash", "restore"])

        def _free(parent: str, name: str, me: str = "") -> bool:
            return not any(n["name"].casefold() == name.casefold() and n["id"] != me
                           for n in d.alive(parent))
        fid = r.choice(dirs if dirs and r.random() < .5 else items)     # 까다로운 것은 폴더다
        parent = r.choice(["root", *dirs])
        node = d.nodes[fid]
        name = r.choice("ABUV") if node["type"] == "folder" else f"n{self.n}.txt"
        if what in ("new", "newdir"):
            name = f"w{self.n}.txt" if what == "new" else r.choice(["A", "B", "U", f"N{self.n}"])
            if not _free(parent, name):
                return
            fid = d.put(name, parent, self._text("web") if what == "new" else b"",
                        type_="file" if what == "new" else "folder")
        elif what == "rename" and _free(node["parent"], name, fid):
            node["name"] = name
        elif what == "move" and parent not in self.below(fid) and _free(parent, node["name"], fid):
            node["parent"] = parent
        elif what == "edit" and node["type"] == "file":
            self.mine.discard(old := node["content"].decode())
            self.past.setdefault(fid, []).append(old)
            node.update(content=self._text("edit"), version=node["version"] + 1)
        elif what == "trash" and len(items) > 4:
            self.mine -= {d.nodes[i]["content"].decode() for i in self.below(fid)}
            told = list(d.events)
            d.web_trash(fid)
            self._told(told, fid)
            self.say(when + "웹 trash", self.path(fid))
            return
        elif what == "restore":
            gone = [i for i in d.trashed if self.live(d.nodes[i]["parent"])
                    and _free(d.nodes[i]["parent"], d.nodes[i]["name"])]
            if not gone:
                return
            fid = r.choice(sorted(gone))
            back = {i: d.nodes[i] for i in self.below(fid)}
            names = Counter((n["parent"], n["name"].casefold()) for i, n in d.nodes.items()
                            if i in back or i not in d.trashed)
            if any(names[n["parent"], n["name"].casefold()] > 1 for n in back.values()):
                return                  # 두레이는 한 폴더에 같은 이름을 둘 두지 않는다
            told = list(d.events)
            d.web_restore(fid, event=True)
            self._told(told, fid)
            self.fresh |= set(self.below(fid))
        else:
            return
        d._event(fid, "updated")
        if when:
            self.fresh |= set(self.below(fid)) | (set(d.nodes) - before)
        self.say(when + "웹", what, self.path(fid), fid)

    # ------------------------------------------------------------ 이 PC 에서 하는 일
    def here(self) -> None:
        r, root = self.r, self.e.root
        files = [p for p in root.rglob("*") if p.is_file() and not p.name.startswith("keep")
                 and ".dooraysync_tmp" not in p.parts]
        dirs = [p for p in root.rglob("*") if p.is_dir() and ".dooraysync_tmp" not in p.parts]
        what = r.choice(["new", "edit", "edit", "move", "movedir", "delete", "deletedir"])
        parent = r.choice([root, *dirs])
        p = r.choice(files) if files else None
        if what == "new":
            p = parent / f"p{self.n}.txt"
            p.write_bytes(text := self._text("here"))
            self.mine.add(text.decode())
        elif what == "edit" and p:
            old = p.read_bytes().decode()
            p.write_bytes(text := self._text("here edit"))
            self.mine.add(text.decode())
            self._drop({old})
        elif what == "move" and p:
            q = parent / f"m{self.n}.txt"
            self.n += 1
            p.rename(q)
        elif what == "movedir" and dirs:
            p = r.choice(dirs)
            q = parent / f"P{self.n}"
            self.n += 1
            if p == parent or p in parent.parents:
                return
            p.rename(q)
        elif what == "delete" and p:
            self._drop({p.read_bytes().decode()})
            p.unlink()
        elif what == "deletedir" and dirs and r.random() < .5:
            p = r.choice(dirs)
            self._drop({f.read_bytes().decode() for f in p.rglob("*")
                        if f.is_file() and ".dooraysync_tmp" not in f.parts})
            shutil.rmtree(p)
        else:
            return
        self.say("PC", what, p.relative_to(root).as_posix())

    def _drop(self, texts: set[str]) -> None:
        self.dropped |= texts
        self.mine -= texts

    # ------------------------------------------------------------ 돌리기
    def sync(self, *, busy: bool = False, unread: bool = False) -> dict:
        d = self.d
        folders = [i for i in d.nodes if d.nodes[i]["type"] == "folder"]
        d.fail_list = {i for i in folders if unread and self.r.random() < .3}
        self.denied = {i for i in d.fail_list if self.how and self.how.random() < .5}
        self.fresh, self.busy = set(), busy
        rep = self.e.run(**RUN)
        self.busy, d.fail_list, self.denied = False, set(), set()
        self.had |= set(_tree(self.e).values())
        self.say("실행", rep.get("outcome"), (rep.get("result") or {}).get("done", {}))
        return rep

    def check(self, ok: bool, why: str) -> None:
        if not ok:
            self.bad.append(why)
        assert not self.bad, "\n".join([*self.bad, "--- 한 일", *self.log])


def _play(w: _World) -> None:
    e, r = w.e, w.r
    for _ in range(6):
        for _ in range(r.randint(1, 4)):
            w.web()
        if w.person:
            for _ in range(r.randint(0, 2)):
                w.here()
        mood = r.random()
        with w.mp.context() as m:
            if mood < .25:
                _cut(m, r.randint(1, 5))
            w.sync(busy=r.random() < .6, unread=mood > .75)
        w.check(True, "")
    last = [w.sync() for _ in range(6)]
    here, there = _tree(e), _remote(e)
    w.check(here == there, f"다르다: 이 PC 에만 {sorted(here.items() - there.items())} "
                           f"· 두레이에만 {sorted(there.items() - here.items())} · 쓸려 간 것 {sorted(w.swept)}")
    w.check([x["rc"] for x in last[2:]] == [0] * 4, "조용해진 뒤에도 실패한다")
    w.check(last[-1]["plan"]["actions"] == 0, f"끝나지 않는다: {last[-1]['plan']}")
    lost = w.mine - set(there.values())
    w.check(not lost, f"여기서 만든 것이 사라졌다: {sorted(lost)}")


@pytest.mark.parametrize("path", ["그때", "지금"])
@pytest.mark.parametrize("who", ["quiet", "person"])
@pytest.mark.parametrize("news", ["저마다", "하나로"], ids=["each", "one"])
def test_random_work(env, monkeypatch, news, who, path):  # noqa: F811
    failed = {}
    by_one = news == "하나로"
    for seed in range(FIRST, FIRST + MANY) if MANY else (PICKED_ONE if by_one else PICKED):
        with monkeypatch.context() as m:
            try:
                _play(_World(env, m, seed, person=who == "person", asked_path=path == "지금",
                             by_one=by_one))
            except AssertionError as ex:
                failed[seed] = str(ex)
    assert not failed, f"씨앗 {sorted(failed)}\n\n" + "\n\n".join(
        f"씨앗 {s}: {msg}" for s, msg in list(failed.items())[:3])
