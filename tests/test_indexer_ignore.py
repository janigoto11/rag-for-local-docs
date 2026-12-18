"""Hakemistojen ja tiedostojen ohitus indeksoinnissa (ei vaadi tietokantaa)."""

from pathlib import Path

import pytest

from localrag.indexer import IGNORE_FILE, iter_files


def _touch(root: Path, rel: str, content: str = "x") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _found(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in iter_files(root))


def test_hidden_and_known_dirs_are_skipped(tmp_path):
    _touch(tmp_path, "ohje.md")
    _touch(tmp_path, ".git/config")
    _touch(tmp_path, "node_modules/lib/index.js")
    _touch(tmp_path, "lib/python3.12/site-packages/numpy/version.py")
    _touch(tmp_path, ".piilo.md")
    assert _found(tmp_path) == ["ohje.md"]


@pytest.mark.parametrize(
    "marker",
    ["pyvenv.cfg", "conda-meta/history", "CACHEDIR.TAG"],
    ids=["virtualenv", "conda", "cachedir"],
)
def test_dirs_are_recognised_by_content(tmp_path, marker):
    """Virtuaaliympäristö ohitetaan nimestä riippumatta."""
    _touch(tmp_path, "projekti/README.md")
    _touch(tmp_path, f"projekti/localrag/{marker}")
    _touch(tmp_path, "projekti/localrag/lib/numpy/multiarray.py")
    assert _found(tmp_path) == ["projekti/README.md"]


def test_marker_in_root_does_not_skip_root(tmp_path):
    """Jos käyttäjä indeksoi itse hakemiston, jossa on merkki, sitä ei ohiteta."""
    _touch(tmp_path, "CACHEDIR.TAG")
    _touch(tmp_path, "muistio.txt")
    assert _found(tmp_path) == ["CACHEDIR.TAG", "muistio.txt"]


def test_localragignore_patterns(tmp_path):
    _touch(
        tmp_path,
        IGNORE_FILE,
        "# kommentti\n\n*.log\narkisto\nluonnokset/\nvanhat/2019/*\n/juuri.txt\n",
    )
    for rel in [
        "ohje.md",
        "ajo.log",  # *.log millä tahansa tasolla
        "alikansio/ajo.log",
        "arkisto/a.md",  # nimi ilman kauttaviivaa koskee hakemistoakin
        "alikansio/arkisto",  # ...ja tiedostoa
        "luonnokset/b.md",  # loppukauttaviiva: vain hakemistot
        "alikansio/luonnokset/c.md",
        "vanhat/2019/d.md",  # polku juuresta
        "vanhat/2020/e.md",
        "juuri.txt",  # alun kauttaviiva poistetaan
        "alikansio/juuri.txt",
    ]:
        _touch(tmp_path, rel)
    # "luonnokset/" koskee vain hakemistoja, joten samanniminen tiedosto jää mukaan
    _touch(tmp_path, "luonnokset.md")

    assert _found(tmp_path) == [
        "alikansio/juuri.txt",
        "luonnokset.md",
        "ohje.md",
        "vanhat/2020/e.md",
    ]


def test_without_ignore_file_everything_regular_is_found(tmp_path):
    _touch(tmp_path, "a.md")
    _touch(tmp_path, "b/c.md")
    assert _found(tmp_path) == ["a.md", "b/c.md"]
