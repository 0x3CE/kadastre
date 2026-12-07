"""Tests du collecteur, sans réseau : un faux transport httpx joue GLEIF et l'ESMA."""

import csv
import io
import zipfile
from datetime import date

import httpx

from kadastre import collect

MONDAY = date(2026, 12, 7)


def zip_bytes(name: str = "data.csv", content: str = "a,b\n1,2\n") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(name, content)
    return buffer.getvalue()


def solr_doc(file_name: str, file_type: str, day: str) -> dict:
    return {
        "file_name": file_name,
        "file_type": file_type,
        "publication_date": f"{day}T00:00:00Z",
        "download_link": f"http://firds.esma.europa.eu/firds/{file_name}",
    }


DOCS = [
    solr_doc("DLTINS_20261206_01of02.zip", "DLTINS", "2026-12-06"),
    solr_doc("DLTINS_20261206_02of02.zip", "DLTINS", "2026-12-06"),
    solr_doc("DLTINS_20261207_01of01.zip", "DLTINS", "2026-12-07"),
    solr_doc("FULCAN_20261207_01of01.zip", "FULCAN", "2026-12-07"),
    solr_doc("FULINS_C_20261206_01of01.zip", "FULINS", "2026-12-06"),
    solr_doc("FULINS_D_20261206_01of02.zip", "FULINS", "2026-12-06"),
    solr_doc("FULINS_D_20261206_02of02.zip", "FULINS", "2026-12-06"),
    solr_doc("FULINS_E_20261206_01of01.zip", "FULINS", "2026-12-06"),
]


class FakeSources:
    """Répond comme GLEIF (302 vers /storage) et comme l'ESMA (Solr puis fichiers)."""

    def __init__(self, missing_gleif: set[str] = frozenset(), broken: set[str] = frozenset()):
        self.missing_gleif = missing_gleif
        self.broken = broken
        self.file_requests: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.host == "registers.esma.europa.eu":
            return httpx.Response(200, json={"response": {"numFound": len(DOCS), "docs": DOCS}})
        if url.path.startswith("/api/v2/golden-copies/publishes/"):
            _, file_type, publish = url.path.rsplit("/", 2)
            publish = publish.removesuffix(".csv")
            if publish in self.missing_gleif:
                return httpx.Response(404)
            kind = "last-day" if url.params.get("delta") == "LastDay" else "golden-copy"
            name = f"{publish}-gleif-goldencopy-{file_type}-{kind}.csv.zip"
            return httpx.Response(
                302, headers={"Location": f"https://goldencopy.gleif.org/storage/x/{name}"}
            )
        self.file_requests.append(str(url))
        name = url.path.rsplit("/", 1)[1]
        body = b"pas un zip" if name in self.broken else zip_bytes()
        return httpx.Response(200, content=body)


def run(tmp_path, sources, days=2):
    client = httpx.Client(transport=httpx.MockTransport(sources))
    return collect.run(tmp_path, days, today=MONDAY, client=client, pause_s=0, sleep=lambda s: None)


def manifest_rows(root):
    with open(root / "manifest.csv", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def test_premier_passage_puis_relance_sans_rien_retelecharger(tmp_path):
    sources = FakeSources()
    assert run(tmp_path, sources) == 0
    # GLEIF : 2 jours × (lei2, rr) en LastDay, plus les complets du dimanche 6.
    # FIRDS : 3 DLTINS, 1 FULCAN, 3 FULINS E et D.
    assert len(manifest_rows(tmp_path)) == 4 + 2 + 3 + 1 + 3
    assert (
        tmp_path
        / "gleif/lei2_lastday/publication_date=2026-12-07"
        / "20261207-0800-gleif-goldencopy-lei2-last-day.csv.zip"
    ).exists()
    assert (tmp_path / "gleif/rr_full/publication_date=2026-12-06").is_dir()
    assert (
        tmp_path / "firds/fulins/publication_date=2026-12-06/FULINS_E_20261206_01of01.zip"
    ).exists()
    assert not list(tmp_path.rglob("*.part"))

    sources.file_requests.clear()
    assert run(tmp_path, sources) == 0
    assert sources.file_requests == []
    assert len(manifest_rows(tmp_path)) == 13


def test_fulins_ne_garde_que_e_et_d_du_dernier_complet():
    docs = DOCS + [solr_doc("FULINS_E_20261129_01of01.zip", "FULINS", "2026-11-29")]
    names = {t.file_name for t in collect.firds_targets(docs) if t.kind == "fulins"}
    assert names == {
        "FULINS_D_20261206_01of02.zip",
        "FULINS_D_20261206_02of02.zip",
        "FULINS_E_20261206_01of01.zip",
    }


def test_publication_gleif_pas_encore_disponible_n_est_pas_une_erreur(tmp_path):
    sources = FakeSources(missing_gleif={"20261207-0800"})
    assert run(tmp_path, sources) == 0
    assert not (tmp_path / "gleif/lei2_lastday/publication_date=2026-12-07").exists() or not any(
        (tmp_path / "gleif/lei2_lastday/publication_date=2026-12-07").iterdir()
    )
    # le lendemain, la fenêtre le rattrape
    sources.missing_gleif = set()
    assert run(tmp_path, sources) == 0
    assert any((tmp_path / "gleif/lei2_lastday/publication_date=2026-12-07").iterdir())


def test_archive_corrompue_rejetee_sans_fichier_partiel(tmp_path):
    sources = FakeSources(broken={"DLTINS_20261207_01of01.zip"})
    assert run(tmp_path, sources) == 1
    assert not (
        tmp_path / "firds/dltins/publication_date=2026-12-07/DLTINS_20261207_01of01.zip"
    ).exists()
    assert not list(tmp_path.rglob("*.part"))


def test_le_complet_gleif_vise_le_dernier_dimanche():
    sunday = date(2026, 12, 6)
    for today in (sunday, MONDAY, date(2026, 12, 12)):
        fulls = [t for t in collect.gleif_targets(today, 1) if t.kind.endswith("_full")]
        assert {t.publication_date for t in fulls} == {sunday}


def test_simulation_n_ecrit_rien(tmp_path):
    client = httpx.Client(transport=httpx.MockTransport(FakeSources()))
    assert (
        collect.run(tmp_path, 2, dry_run=True, today=MONDAY, client=client, sleep=lambda s: None)
        == 0
    )
    assert not any(tmp_path.iterdir())
