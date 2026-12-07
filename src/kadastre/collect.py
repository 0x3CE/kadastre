"""Collecte quotidienne minimale de Kadastre (P0, question 2).

Télécharge, sans jamais rien écraser :

- GLEIF : le delta ``LastDay`` de ``lei2`` et de ``rr`` de la publication de 08:00 UTC
  de chaque jour de la fenêtre, et le complet de la publication du dernier dimanche ;
- ESMA FIRDS : tous les DLTINS et FULCAN publiés dans la fenêtre, et les FULINS
  des catégories E et D de la publication complète la plus récente de la fenêtre.

Chaque fichier va dans
``<racine>/<source>/<type>/publication_date=AAAA-MM-JJ/<nom d'origine>``,
et une ligne s'ajoute à ``<racine>/manifest.csv``. La fenêtre (7 jours par défaut) rattrape
les jours où le Mac était éteint ; un fichier déjà présent n'est jamais retéléchargé.

Usage :
    uv run python -m kadastre.collect --dry-run    # liste sans rien télécharger ni écrire
    uv run python -m kadastre.collect --days 30    # premier lancement : un mois d'historique
    uv run python -m kadastre.collect              # lancement quotidien, fenêtre de 7 jours
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import os
import sys
import time
import zipfile
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

import httpx

GLEIF_API = "https://goldencopy.gleif.org/api/v2/golden-copies/publishes"
FIRDS_SOLR = "https://registers.esma.europa.eu/solr/esma_registers_firds_files/select"
GLEIF_TYPES = ("lei2", "rr")
GLEIF_SLOT = "0800"  # publication de 08:00 UTC, téléchargeable vers 10:00 UTC
FIRDS_DAILY_TYPES = ("DLTINS", "FULCAN")
FULINS_CATEGORIES = ("E", "D")
MANIFEST_FIELDS = [
    "source",
    "type",
    "publication_date",
    "file_name",
    "size_bytes",
    "sha256",
    "url",
    "downloaded_at",
]
RETRY_STATUS = {429, 500, 502, 503, 504}
ATTEMPTS = 4
BACKOFF_S = 5.0
USER_AGENT = "kadastre-collect/0.1 (projet portfolio, collecte quotidienne)"


@dataclass(frozen=True)
class Target:
    source: str  # "gleif" ou "firds"
    kind: str  # nom du dossier : lei2_lastday, rr_full, dltins, fulins…
    publication_date: date
    url: str
    file_name: str | None = None  # connu d'avance pour FIRDS ; pour GLEIF, lu dans la redirection

    def folder(self, root: Path) -> Path:
        return root / self.source / self.kind / f"publication_date={self.publication_date}"

    def already_there(self, root: Path) -> bool:
        folder = self.folder(root)
        if self.file_name:
            return (folder / self.file_name).exists()
        return folder.exists() and any(not p.name.endswith(".part") for p in folder.iterdir())


class NotYetPublished(Exception):
    """La source ne publie pas (encore) ce fichier : on réessaiera au prochain lancement."""


class Transient(Exception):
    """Erreur passagère : on réessaie après une pause."""


class BadFile(Exception):
    """Fichier reçu mais inutilisable (archive invalide) : rien n'est gardé."""


def log(message: str) -> None:
    print(f"{datetime.now(UTC):%Y-%m-%dT%H:%M:%SZ} {message}", flush=True)


# ---------------------------------------------------------------- ce qu'il faut collecter


def gleif_targets(today: date, days: int, with_full: bool = True) -> list[Target]:
    targets = []
    for i in range(days):
        day = today - timedelta(days=i)
        publish = f"{day:%Y%m%d}-{GLEIF_SLOT}"
        for file_type in GLEIF_TYPES:
            url = f"{GLEIF_API}/{file_type}/{publish}.csv?delta=LastDay"
            targets.append(Target("gleif", f"{file_type}_lastday", day, url))
    if with_full:
        sunday = today - timedelta(days=(today.weekday() + 1) % 7)
        publish = f"{sunday:%Y%m%d}-{GLEIF_SLOT}"
        for file_type in GLEIF_TYPES:
            url = f"{GLEIF_API}/{file_type}/{publish}.csv"
            targets.append(Target("gleif", f"{file_type}_full", sunday, url))
    return targets


def firds_targets(docs: list[dict], with_full: bool = True) -> list[Target]:
    def published(doc: dict) -> date:
        return date.fromisoformat(doc["publication_date"][:10])

    targets = [
        Target(
            "firds",
            doc["file_type"].lower(),
            published(doc),
            doc["download_link"],
            doc["file_name"],
        )
        for doc in docs
        if doc.get("file_type") in FIRDS_DAILY_TYPES
    ]
    if with_full:
        fulins = [
            doc
            for doc in docs
            if doc.get("file_type") == "FULINS"
            and doc["file_name"].split("_")[1] in FULINS_CATEGORIES
        ]
        if fulins:
            latest = max(published(doc) for doc in fulins)
            targets += [
                Target("firds", "fulins", latest, doc["download_link"], doc["file_name"])
                for doc in fulins
                if published(doc) == latest
            ]
    return targets


def firds_docs(client: httpx.Client, start: date, end: date, sleep: Callable) -> list[dict]:
    docs: list[dict] = []
    offset = 0
    while True:
        params = {
            "q": "*",
            "fq": f"publication_date:[{start}T00:00:00Z TO {end}T23:59:59Z]",
            "wt": "json",
            "start": offset,
            "rows": 500,
            "sort": "file_name asc",
        }
        response = _with_retries(lambda p=params: _get_json(client, p), sleep)["response"]
        docs += response["docs"]
        offset += len(response["docs"])
        if not response["docs"] or offset >= response["numFound"]:
            return docs


def _get_json(client: httpx.Client, params: dict) -> dict:
    response = client.get(FIRDS_SOLR, params=params)
    if response.status_code in RETRY_STATUS:
        raise Transient(f"HTTP {response.status_code}")
    response.raise_for_status()
    return response.json()


# ---------------------------------------------------------------- téléchargement


def _with_retries(action: Callable, sleep: Callable):
    for attempt in range(1, ATTEMPTS + 1):
        try:
            return action()
        except (Transient, httpx.TransportError) as exc:
            if attempt == ATTEMPTS:
                raise
            wait = BACKOFF_S * 2 ** (attempt - 1)
            log(f"  erreur passagère ({exc}), nouvel essai dans {wait:.0f} s")
            sleep(wait)


def _download_once(client: httpx.Client, target: Target, root: Path) -> tuple[Path, int, str]:
    folder = target.folder(root)
    folder.mkdir(parents=True, exist_ok=True)
    with client.stream("GET", target.url, follow_redirects=True) as response:
        if response.status_code == 404:
            raise NotYetPublished(target.url)
        if response.status_code in RETRY_STATUS:
            raise Transient(f"HTTP {response.status_code}")
        response.raise_for_status()
        name = target.file_name or Path(urlparse(str(response.url)).path).name
        if not name.endswith(".zip"):
            name = f"{target.publication_date:%Y%m%d}-{GLEIF_SLOT}-{target.kind}.csv.zip"
        dest = folder / name
        tmp = dest.with_name(dest.name + ".part")
        digest, size = hashlib.sha256(), 0
        try:
            with open(tmp, "wb") as out:
                for chunk in response.iter_bytes(1 << 20):
                    out.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
        except BaseException:
            tmp.unlink(missing_ok=True)  # jamais de fichier partiel laissé derrière
            raise
    try:
        with zipfile.ZipFile(tmp) as archive:
            bad = archive.testzip()
    except zipfile.BadZipFile as exc:
        tmp.unlink()
        raise BadFile(f"{name} : archive illisible") from exc
    if bad is not None:
        tmp.unlink()
        raise BadFile(f"{name} : {bad} corrompu dans l'archive")
    os.replace(tmp, dest)
    return dest, size, digest.hexdigest()


def _append_manifest(root: Path, target: Target, dest: Path, size: int, sha256: str) -> None:
    manifest = root / "manifest.csv"
    new = not manifest.exists()
    with open(manifest, "a", newline="", encoding="utf-8") as out:
        writer = csv.DictWriter(out, fieldnames=MANIFEST_FIELDS)
        if new:
            writer.writeheader()
        writer.writerow(
            {
                "source": target.source,
                "type": target.kind,
                "publication_date": target.publication_date.isoformat(),
                "file_name": dest.name,
                "size_bytes": size,
                "sha256": sha256,
                "url": target.url,
                "downloaded_at": datetime.now(UTC).isoformat(timespec="seconds"),
            }
        )


def _size(client: httpx.Client, url: str) -> int | None:
    try:
        response = client.head(url, follow_redirects=True)
        return int(response.headers["content-length"]) if response.status_code == 200 else None
    except (httpx.HTTPError, KeyError, ValueError):
        return None


# ---------------------------------------------------------------- lancement


def run(
    root: Path,
    days: int = 7,
    *,
    dry_run: bool = False,
    with_full: bool = True,
    today: date | None = None,
    client: httpx.Client | None = None,
    pause_s: float = 1.0,
    sleep: Callable = time.sleep,
) -> int:
    today = today or datetime.now(UTC).date()
    start = today - timedelta(days=days - 1)
    own_client = client is None
    client = client or httpx.Client(
        timeout=httpx.Timeout(60.0, read=300.0), headers={"User-Agent": USER_AGENT}
    )
    counts: Counter = Counter()
    log(f"Collecte du {start} au {today}{' (simulation)' if dry_run else ''}, dans {root}")
    try:
        targets = gleif_targets(today, days, with_full)
        try:
            targets += firds_targets(firds_docs(client, start, today, sleep), with_full)
        except Exception as exc:  # l'index FIRDS en panne n'empêche pas la collecte GLEIF
            log(f"ERREUR index FIRDS : {exc}")
            counts["erreur"] += 1
        known_bytes = 0
        for target in targets:
            label = f"{target.source}/{target.kind} {target.publication_date}"
            if target.already_there(root):
                counts["deja_la"] += 1
                continue
            if dry_run:
                size = _size(client, target.url)
                known_bytes += size or 0
                shown = f"{size / 1e6:.1f} Mo" if size else "taille inconnue"
                log(f"à télécharger : {label} ({shown}) {target.url}")
                counts["a_telecharger"] += 1
                continue
            try:
                dest, size, sha256 = _with_retries(
                    lambda t=target: _download_once(client, t, root), sleep
                )
            except NotYetPublished:
                log(f"pas encore publié : {label}")
                counts["pas_publie"] += 1
                continue
            except Exception as exc:
                log(f"ERREUR {label} : {exc}")
                counts["erreur"] += 1
                continue
            _append_manifest(root, target, dest, size, sha256)
            log(f"téléchargé : {label} → {dest.name} ({size / 1e6:.1f} Mo)")
            counts["telecharge"] += 1
            sleep(pause_s)
        if dry_run:
            log(f"Total connu à télécharger : {known_bytes / 1e9:.2f} Go")
    finally:
        if own_client:
            client.close()
    log("Bilan : " + ", ".join(f"{key} {value}" for key, value in sorted(counts.items())))
    return 1 if counts["erreur"] else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Collecte quotidienne GLEIF et ESMA FIRDS.")
    parser.add_argument(
        "--days", type=int, default=7, help="taille de la fenêtre, en jours (défaut 7)"
    )
    parser.add_argument(
        "--root", type=Path, default=Path("data/raw"), help="zone brute (défaut data/raw)"
    )
    parser.add_argument("--dry-run", action="store_true", help="liste sans télécharger")
    parser.add_argument(
        "--no-full", action="store_true", help="ignore les fichiers complets hebdomadaires"
    )
    args = parser.parse_args(argv)
    return run(args.root, args.days, dry_run=args.dry_run, with_full=not args.no_full)


if __name__ == "__main__":
    sys.exit(main())
