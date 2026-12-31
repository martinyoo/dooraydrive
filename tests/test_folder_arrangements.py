"""웹에서 폴더들을 **어떻게 다시 배치해도** 이 PC 가 따라가는가 (2026-12-31).

안쪽 폴더를 밖으로 꺼내고 바깥 폴더를 그 안에 넣으면(X/U → U, X → U/X) 둘이 서로를 기다리며 영영 옮겨지지
않았다. 시험에 적어 둔 모양은 모두 통과하고 있었다 — 그래서 모양을 고르지 않고 **전부** 해 본다.
폴더 셋(X, X/U, Y)의 자리와 이름을 바꾸는 96가지를 한 번에, 서로 다른 폴더 안에서 돌린다.
"""
from __future__ import annotations

import itertools
import random

import pytest

from tests.test_blocked_moves import HUMAN, _remote, _trashed_here, _tree
from tests.test_delete_batches import GRADE, env  # noqa: F401

NAMES = ("X", "U", "Y")


def _arrangements() -> list[tuple[tuple[int | None, ...], tuple[str, ...]]]:
    """(각 폴더를 담는 것, 각 폴더의 이름) — 서로를 담는 것은 뺀다."""
    out = []
    for up in itertools.product((None, 0, 1, 2), repeat=3):
        for i in range(3):
            seen, j = set(), i
            while j is not None and j not in seen:
                seen.add(j)
                j = up[j]
            if j is not None:
                break
        else:
            out += [(up, names) for names in itertools.permutations(NAMES)]
    return out


def _differ(a: dict[str, str], b: dict[str, str]) -> list[str]:
    """다른 자리 몇 개만 — 큰 목록 둘을 그대로 비교하면 pytest 가 차이를 그리느라 몇 분씩 멈춘다."""
    return sorted(k for k in a.keys() | b.keys() if a.get(k) != b.get(k))[:8]


@pytest.mark.parametrize("extra", ["", "local", "same names", "edited", "web new"])
@pytest.mark.parametrize("path", ["그때", "지금"])
def test_every_arrangement_of_three_folders(env, extra, path):  # noqa: F811
    d, rnd = env.drive, random.Random(7)
    cases = _arrangements()
    assert len(cases) == 96
    ids: list[list[str]] = []
    for n in range(len(cases)):
        top = d.put(f"c{n:02}", "root", type_="folder")
        x = d.put("X", top, type_="folder")
        ids.append([top, x, d.put("U", x, type_="folder"), d.put("Y", top, type_="folder")])
        for i, fid in enumerate(ids[-1][1:]):
            d.put("t.txt" if extra == "same names" else f"f{i}.txt", fid, f"{n}-{i}".encode())
        d._event(top, "updated")
    env.run(**HUMAN)
    assert not _differ(_tree(env), _remote(env)) and (env.root / "c00/X/U").is_dir()

    for n, (up, names) in enumerate(cases):
        top, *own = ids[n]
        here = env.root / f"c{n:02}"
        homes = (here / "X", here / "X/U", here / "Y")
        for i, home in enumerate(homes):
            if extra == "local":
                (home / f"new{i}.txt").write_bytes(f"L{n}-{i}".encode())
            elif extra == "edited" and i == n % 3:
                (home / f"f{i}.txt").write_bytes(f"E{n}-{i}".encode())
        was = ((None, "X"), (0, "U"), (None, "Y"))
        order = [i for i in range(3) if was[i] != (up[i], names[i])]
        rnd.shuffle(order)
        goal = {i: dict(name=names[i], parent=top if up[i] is None else own[up[i]]) for i in order}
        if path == "그때":          # 하나씩 옮긴다 — 안의 것의 소식에는 옛 경로가 남는다
            for i in order:
                d.nodes[own[i]].update(name=f"tmp{i}", parent=top)
            rnd.shuffle(order)
            for i in order:
                d.nodes[own[i]].update(goal[i])
                d._event(own[i], "updated")
        else:                       # 자리를 다 정한 뒤에 소식이 난다(가는 길에 서로를 담지 않게)
            for i in order:
                d.nodes[own[i]].update(goal[i])
            for i in order:
                d._event(own[i], "updated")
        if extra == "web new":
            for i in range(3):
                d._event(d.put(f"w{i}.txt", own[i], b"W"), "updated")
    want = _remote(env)
    for _ in range(4):
        rep = env.run(**GRADE)
        assert rep["rc"] == 0 and not rep.get("result", {}).get("protected")
    assert rep["plan"]["actions"] == 0 and not _trashed_here(env)
    now = _remote(env)
    assert not _differ(_tree(env), now)
    if extra not in ("local", "edited"):
        assert not _differ(now, want)           # 이 PC 에서 아무것도 안 했으면 원격은 그대로다
    else:                                       # 여기서 넣은 것·고친 것은 그 폴더를 따라간다
        assert not want.keys() - now.keys() and len(now) == len(want) + 288 * (extra == "local")
        for k, v in now.items():
            if v[:1] in "LE":
                mate = next(x for p, x in now.items() if p.rpartition("/")[0] == k.rpartition("/")[0]
                            and p.rpartition("/")[2].startswith("f")) if v[0] == "L" else v[1:]
                assert v[1:] == mate, k
