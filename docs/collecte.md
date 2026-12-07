# Collecte quotidienne : documentation technique

Ce document décrit `src/kadastre/collect.py`, le collecteur de Kadastre (P0, question 2), et sa planification. Le code a été écrit par Claude le 2026-12-07, à la demande d'Aj ; les choix de conception sont résumés dans l'ADR-002 de `docs/DECISIONS.md`.

État : testé hors réseau (6 tests avec de fausses réponses des sources). Le premier lancement réel sert de vérification : voir « Ce qui n'est pas encore vérifié », à la fin.

## En un coup d'œil

```mermaid
flowchart LR
    L[launchd, 12 h 30] --> R[run]
    R --> G[gleif_targets : adresses calculées]
    R --> F[firds_docs : index Solr ESMA] --> T[firds_targets : filtre]
    G --> B{Déjà sur le disque ?}
    T --> B
    B -- oui --> S[ignoré]
    B -- non --> D[_download_once : .part, SHA-256, contrôle zip, renommage]
    D --> M[manifest.csv]
    D --> Z[(data/raw/...)]
```

À chaque lancement, le script :

1. construit la liste des fichiers attendus sur la fenêtre (7 jours par défaut) ;
2. écarte ceux qui sont déjà sur le disque ;
3. télécharge les autres un par un, avec une pause d'une seconde entre deux ;
4. écrit un bilan et sort avec le code 0 (tout va bien) ou 1 (au moins une erreur).

## Ce qui est collecté

| Source | Type (dossier) | Fréquence | Adresse demandée |
|---|---|---|---|
| GLEIF | `lei2_lastday`, `rr_lastday` | chaque jour de la fenêtre | `…/publishes/{lei2\|rr}/AAAAMMJJ-0800.csv?delta=LastDay` |
| GLEIF | `lei2_full`, `rr_full` | le dernier dimanche | `…/publishes/{lei2\|rr}/AAAAMMJJ-0800.csv` |
| FIRDS | `dltins`, `fulcan` | chaque jour de la fenêtre | le `download_link` donné par l'index |
| FIRDS | `fulins` | la publication complète la plus récente de la fenêtre, catégories E et D seulement | le `download_link` donné par l'index |

`…` vaut `https://goldencopy.gleif.org/api/v2/golden-copies/publishes`.

Chaque fichier est rangé ainsi, sous son nom d'origine :

```
data/raw/
├── manifest.csv
├── gleif/
│   ├── lei2_lastday/publication_date=2026-12-07/20261207-0800-gleif-goldencopy-lei2-….csv.zip
│   ├── rr_lastday/…
│   ├── lei2_full/publication_date=2026-12-06/…
│   └── rr_full/…
└── firds/
    ├── dltins/publication_date=2026-12-07/DLTINS_20261207_01of01.zip
    ├── fulcan/…
    └── fulins/publication_date=2026-12-06/FULINS_E_20261206_01of01.zip
```

Le dossier `publication_date=…` suit la convention « Hive » : DuckDB, Spark et Athena savent en faire une colonne de partition.

## Comment le script trouve les fichiers

### GLEIF : des adresses calculées

GLEIF publie trois fois par jour. Chaque publication a un identifiant `AAAAMMJJ-HHMM`, où `HHMM` vaut `0000`, `0800` ou `1600` (spécification v2.3, § 2.2.2). Le script vise toujours celle de `0800` : elle est téléchargeable vers 10:00 UTC.

Pourquoi toujours la même heure ? Le delta `LastDay` d'une publication contient tout ce qui a changé dans les 24 heures qui la précèdent. Les `LastDay` de `20261206-0800` et de `20261207-0800` se suivent donc sans trou ni chevauchement : ensemble, ils couvrent chaque minute.

Comme l'identifiant se déduit de la date, le script n'a pas besoin de lister les publications : `gleif_targets()` fabrique directement les adresses.

L'API ne renvoie pas le fichier : elle répond par une redirection (code 302) vers l'adresse réelle, sous `/storage/…`. `httpx` suit la redirection (`follow_redirects=True`), et le script prend le nom du fichier dans l'adresse finale (`response.url`). C'est pour ça que le nom d'un fichier GLEIF n'est connu qu'au moment du téléchargement.

Le complet du dimanche : `(today.weekday() + 1) % 7` donne le nombre de jours écoulés depuis le dernier dimanche (0 un dimanche, 1 un lundi…).

### FIRDS : l'index Solr

L'ESMA ne donne pas d'adresse calculable : on interroge son index des fichiers (ESMA65-8-5014, § 18 à 23).

```
GET https://registers.esma.europa.eu/solr/esma_registers_firds_files/select
    ?q=*
    &fq=publication_date:[2026-12-01T00:00:00Z TO 2026-12-07T23:59:59Z]
    &wt=json&start=0&rows=500&sort=file_name asc
```

`firds_docs()` lit la réponse page par page (`start` avance de 500 en 500) jusqu'à `numFound`. Chaque document décrit un fichier : `file_name`, `file_type` (`FULINS`, `DLTINS`, `FULCAN`), `publication_date` et `download_link`.

`firds_targets()` garde ensuite :

- tous les `DLTINS` et `FULCAN` ;
- parmi les `FULINS`, ceux des catégories E et D (la lettre après `FULINS_` dans le nom), et seulement ceux de la date de publication la plus récente. Sans cette règle, une fenêtre de 30 jours téléchargerait quatre semaines de fichiers complets.

## La fenêtre de rattrapage

Chaque lancement regarde les 7 derniers jours, pas seulement aujourd'hui. Exemple : le Mac est éteint du 10 au 12 décembre. Le 13, la fenêtre couvre du 7 au 13 ; les fichiers du 7 au 9 sont déjà là et sont ignorés, ceux du 10 au 12 sont rattrapés.

Limite : les deltas `LastDay` de GLEIF ne sont gardés que 31 jours par GLEIF. Après une absence plus longue qu'une semaine, relance à la main avec `--days N`, jusqu'à 31.

## Le parcours d'un fichier

`_download_once()` applique, dans l'ordre :

1. **Déjà là ?** (`Target.already_there`) Pour FIRDS, on connaît le nom : on teste le fichier. Pour GLEIF, on teste si le dossier du jour contient déjà un fichier (hors `.part`). Si oui, aucune requête n'est envoyée.
2. **Requête en flux** (`client.stream`) : le fichier est lu par morceaux de 1 Mo, jamais en entier en mémoire.
3. **Écriture dans un `.part`** : tant que le téléchargement n'est pas fini, le fichier s'appelle `….zip.part`. Si le script est tué au milieu, le `.part` est supprimé (bloc `except BaseException`) ; au pire, il est ignoré par l'étape 1 et écrasé au lancement suivant.
4. **Empreinte SHA-256** calculée pendant l'écriture, sans relire le fichier.
5. **Contrôle de l'archive** : `zipfile.ZipFile(...).testzip()` vérifie la somme de contrôle de chaque fichier de l'archive. Un zip tronqué ou une page d'erreur reçue à la place du fichier sont rejetés, et le `.part` est supprimé.
6. **Renommage atomique** : `os.replace` donne au `.part` son nom définitif. Sur un même disque, c'est une opération indivisible : le fichier final est soit absent, soit complet.
7. **Manifeste** : une ligne ajoutée à `data/raw/manifest.csv`.

C'est ce qui rend la collecte **idempotente** (guide, M2, notion 1) : la relancer dix fois donne le même résultat qu'une seule fois.

## Les erreurs

| Situation | Classée comme | Ce que fait le script |
|---|---|---|
| Réponse 404 de GLEIF | `NotYetPublished` | « pas encore publié » ; ce n'est pas une erreur, le lancement suivant réessaie |
| Réponse 429, 500, 502, 503, 504 | `Transient` | jusqu'à 4 tentatives, avec des pauses de 5, 10 puis 20 s |
| Délai dépassé, connexion coupée | `httpx.TransportError` | même chose |
| Autre code HTTP (403, 410…) | erreur | ligne « ERREUR », le lot continue |
| Archive illisible ou corrompue | `BadFile` | ligne « ERREUR », rien n'est gardé |
| Index FIRDS injoignable | erreur | la partie GLEIF tourne quand même |

S'il y a eu au moins une erreur, le script sort avec le code 1 : `launchctl list` l'affiche, et la ligne « ERREUR » dit laquelle.

Les pauses de 5, 10 puis 20 secondes doublent à chaque essai (*exponential backoff*, guide M2, notion 3). Il n'y a pas encore de hasard (*jitter*) ni de lecture de l'en-tête `Retry-After` : c'est la question 3 de M2, à toi de les ajouter.

## Le manifeste

`data/raw/manifest.csv`, une ligne par fichier téléchargé :

| Colonne | Contenu |
|---|---|
| `source` | `gleif` ou `firds` |
| `type` | le dossier : `lei2_lastday`, `dltins`, `fulins`… |
| `publication_date` | la date de publication (AAAA-MM-JJ) |
| `file_name` | le nom d'origine |
| `size_bytes` | la taille |
| `sha256` | l'empreinte |
| `url` | l'adresse demandée |
| `downloaded_at` | la date et l'heure du téléchargement, en UTC |

Pour l'interroger :

```bash
duckdb -c "SELECT source, type, count(*) AS fichiers, round(sum(size_bytes) / 1e9, 2) AS go
           FROM 'data/raw/manifest.csv' GROUP BY ALL ORDER BY ALL"
```

## Les options

| Commande | Effet |
|---|---|
| `uv run python -m kadastre.collect` | la collecte, fenêtre de 7 jours |
| `--days 30` | une fenêtre de 30 jours (premier lancement, rattrapage) |
| `--dry-run` | liste ce qui serait téléchargé, avec la taille quand le serveur la donne ; n'écrit rien |
| `--no-full` | ignore les fichiers complets hebdomadaires |
| `--root autre/dossier` | une autre zone brute que `data/raw` |

## La planification launchd

`ops/launchd/ch.kadastre.collect.plist` est un modèle : `CHEMIN_DE_UV`, `CHEMIN_DU_DEPOT` et `DOSSIER_PERSO` sont remplacés par la commande `sed` au moment de l'installer dans `~/Library/LaunchAgents/`. Les chemins de ta machine restent ainsi hors du dépôt public.

- **Heure :** 12 h 30, heure du Mac, soit 11:30 UTC l'hiver et 10:30 UTC l'été : toujours après 10:00 UTC.
- **Mac en veille à 12 h 30 :** launchd lance le job au réveil.
- **Journal :** `~/Library/Logs/kadastre-collect.log` (tout ce que le script affiche).

Commandes utiles :

```bash
launchctl list | grep kadastre                                   # le job est-il chargé ? 2e colonne : dernier code de sortie
tail -50 ~/Library/Logs/kadastre-collect.log                     # le dernier lancement
launchctl kickstart gui/$(id -u)/ch.kadastre.collect             # le lancer tout de suite
launchctl bootout gui/$(id -u)/ch.kadastre.collect               # l'arrêter (pour le recharger après une modification)
```

## Les tests

`tests/test_collect.py` remplace le réseau par `httpx.MockTransport` : une classe `FakeSources` répond comme GLEIF (une redirection 302, puis un zip) et comme l'ESMA (une réponse Solr, puis des zips). Aucun test ne touche Internet ; ils tournent en moins d'une seconde.

| Test | Ce qu'il prouve |
|---|---|
| `test_premier_passage_puis_relance_sans_rien_retelecharger` | les 13 fichiers attendus sont rangés au bon endroit ; un second lancement n'envoie aucune requête de téléchargement et n'ajoute rien au manifeste |
| `test_fulins_ne_garde_que_e_et_d_du_dernier_complet` | le filtre des FULINS (catégories et date) |
| `test_publication_gleif_pas_encore_disponible_n_est_pas_une_erreur` | un 404 ne fait pas échouer le lancement, et le lendemain le fichier est rattrapé |
| `test_archive_corrompue_rejetee_sans_fichier_partiel` | un faux zip est refusé, sans `.part` laissé derrière, et le code de sortie vaut 1 |
| `test_le_complet_gleif_vise_le_dernier_dimanche` | le calcul du dimanche, un dimanche, un lundi et un samedi |
| `test_simulation_n_ecrit_rien` | `--dry-run` n'écrit aucun fichier |

`run()` reçoit le client HTTP, la date du jour et la fonction d'attente en paramètres (*injection de dépendances*) : c'est ce qui permet de tester sans réseau, à une date fixe, et sans attendre les pauses (guide M2, notion 10).

## Les fonctions, une par une

| Fonction | Rôle |
|---|---|
| `Target` | un fichier attendu : source, type, date, adresse, nom s'il est connu ; sait où il se range et s'il est déjà là |
| `gleif_targets()` | fabrique les adresses GLEIF de la fenêtre |
| `firds_docs()` | interroge l'index Solr, page par page |
| `firds_targets()` | garde les fichiers FIRDS utiles |
| `_with_retries()` | réessaie une action après une erreur passagère |
| `_download_once()` | télécharge un fichier : `.part`, empreinte, contrôle, renommage |
| `_append_manifest()` | ajoute une ligne au manifeste |
| `_size()` | la taille annoncée par le serveur (pour `--dry-run`) |
| `run()` | enchaîne le tout et fait le bilan |
| `main()` | lit les options de la ligne de commande |

## Ce qui n'est pas encore vérifié

Le code suit la documentation des deux sources, mais n'a pas encore parlé aux vrais serveurs. Le premier lancement le confirme ou non :

- **GLEIF renvoie bien un 404 pour une publication qui n'existe pas encore.** S'il renvoie autre chose (un 200 avec un message d'erreur, par exemple), la ligne sera « ERREUR … archive illisible » au lieu de « pas encore publié ». Sans gravité, mais à corriger.
- **Le `file_type` des annulations s'appelle bien `FULCAN`** dans l'index. Sinon, ces fichiers ne sont simplement pas collectés : regarde les `file_type` d'une réponse Solr.
- **Le volume.** Il n'est pas encore mesuré : c'est la question 4 de P0. `--dry-run` donne une première estimation, `manifest.csv` la vraie.
- **Pas de comparaison avec une empreinte publiée par la source** : l'index FIRDS en donne peut-être une, à vérifier.
- **Deux lancements simultanés** (un à la main pendant celui de launchd) pourraient écrire le même `.part`. Rare ; un verrou de fichier réglerait le cas.

## Pour aller plus loin

- Guide, M2 (décembre) : idempotence, limitation de débit, réessais, intégrité, zones de données. Les questions de M2 font évoluer ce script : table d'état à la place du manifeste, détection des trous au-delà de la fenêtre, jitter et `Retry-After`, puis le parseur bronze.
- [GLEIF · Golden Copy and Delta Files, spécification v2.3](https://www.gleif.org/lei-data/gleif-golden-copy/2026-11-03_gleif-golden-copy-and-delta-files_v2.3_final.pdf), § 2.2.
- [ESMA65-8-5014 · FIRDS, instructions de téléchargement](https://www.esma.europa.eu/sites/default/files/library/esma65-8-5014_firds_-_instructions_for_download_of_full_and_delta_reference_files.pdf), § 7-8, 12-14 et 18-23.
- [HTTPX · Streaming responses](https://www.python-httpx.org/quickstart/#streaming-responses) et [Transports (MockTransport)](https://www.python-httpx.org/advanced/transports/).
- [Apple · Scheduling timed jobs](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/ScheduledJobs.html).
