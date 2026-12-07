# Décisions

Une décision par section, au format ADR : contexte, options, décision, conséquences, et un chiffre mesuré quand il y en a un.

| N° | Décision | Phase | État |
|---|---|---|---|
| ADR-000 | Changer de projet : de px4-fleet-health à Kadastre | — | acceptée |
| ADR-001 | Sources, accès machine et historique | P0, Q1 | à compléter (mesures) |
| ADR-002 | Collecte quotidienne : fenêtre de rattrapage et fichiers complets | P0, Q2 | acceptée |

## ADR-000 · Changer de projet : de px4-fleet-health à Kadastre

*2026-11-16*

**Contexte.** Le dépôt portait une plateforme de logs de vol PX4. La finance pèse lourd en Suisse (Genève, Zurich, Vaud), et ces employeurs sont visés en plus des grandes boîtes tech.

**Décision.** Le dépôt est repris pour Kadastre, une plateforme de données de référence financières (GLEIF et ESMA FIRDS). La robotique reste pour plus tard.

**Conséquences.** Le travail PX4 de novembre est gardé dans `docs/archive-px4/`. Le paquet `px4fh` devient `kadastre`.

## ADR-001 · Sources : accès machine et profondeur d'historique

*2026-11-17*

**Contexte.** Kadastre collecte GLEIF et FIRDS chaque jour. Avant d'écrire la collecte, il faut savoir comment lister les fichiers par programme, et si un jour non collecté peut être rattrapé plus tard.

### GLEIF Golden Copy

- **Liste des publications :** `https://goldencopy.gleif.org/api/v2/golden-copies/publishes` (paginée, tous types).
  Par type : `.../publishes/lei2`, `.../publishes/rr` ; dernière : `.../publishes/lei2/latest`.
- **Un fichier :** `.../publishes/{lei2|rr}/{AAAAMMJJ-HHMM}.csv`, delta : `?delta=LastDay` (ou `IntraDay`, `LastWeek`, `LastMonth`).
  `HHMM` vaut `0000`, `0800` ou `1600` : l'heure de coupure. Les fichiers sont disponibles vers 02:00, 10:00 et 18:00 UTC.
  L'API répond par une redirection 302 vers `/storage/...` : `curl -L` obligatoire.
- **Historique :**
  - Complets : la spécification (§ 2.1) dit que toutes les versions précédentes restent téléchargeables. Plus ancienne publication listée : ⟨à mesurer⟩.
  - Deltas `LastDay`, `LastWeek`, `LastMonth` : gardés 31 jours (§ 2.2.2).
  - Deltas `IntraDay` : gardés plus longtemps, durée non publiée ⟨à mesurer⟩.
- **Source :** GLEIF Golden Copy and Delta Files, spécification v2.3, § 2.1 et 2.2.2.
- **Mesure :**
  `curl -sL "https://goldencopy.gleif.org/api/v2/golden-copies/publishes/lei2" | jq 'keys'`
  puis suivre la pagination jusqu'à la dernière page et noter la date la plus ancienne.

### ESMA FIRDS

- **Liste des fichiers d'une période :**
  `https://registers.esma.europa.eu/solr/esma_registers_firds_files/select?q=*&fq=publication_date:[2026-11-09T00:00:00Z TO 2026-11-17T23:59:59Z]&wt=json&start=0&rows=100`
  Pagination : `start=100`, `200`… Lien de chaque fichier : champ `download_link`.
- **Fichiers :**
  - `FULINS_<lettre CFI>_<AAAAMMJJ>_<n>of<m>.zip` : complet, chaque dimanche avant 09:00 CET ;
  - `DLTINS_<AAAAMMJJ>_<n>of<m>.zip` : delta, chaque jour avant 09:00 CET ;
  - `FULCAN_...` : annulations, chaque jour.
- **Historique :** l'ESMA ne publie aucune durée de conservation. Plus ancien fichier encore listé et téléchargeable : ⟨à mesurer⟩.
- **Source :** ESMA65-8-5014, *FIRDS – Instructions for download of full and delta reference files*, § 7-8, 12-14 et 18-23.
- **Mesure :** même requête sur une semaine de 2018, puis `curl -sIL <download_link>` sur un des fichiers.

### Décision

- Une collecte quotidienne minimale dès le 21–22 novembre : le delta `LastDay` de `lei2` et `rr`, les DLTINS du jour ; chaque dimanche, les complets `lei2`, `rr`, et les FULINS E et D.
- Si les mesures montrent que l'historique remonte loin : un rattrapage (backfill) des semaines passées devient possible, et l'historique de Kadastre peut commencer avant novembre.

### Conséquences : un jour non collecté est-il perdu ?

- **GLEIF :** pas l'état, tant que l'archive des complets remonte : on peut retélécharger le complet de n'importe quelle publication passée, au prix de plusieurs centaines de Mo par fichier. Ce qui disparaît après 31 jours, ce sont les deltas `LastDay`, `LastWeek` et `LastMonth`. On peut les recalculer en comparant deux complets, ou les remplacer par les `IntraDay` s'ils sont gardés plus longtemps.
- **FIRDS :** rien n'est perdu si l'index renvoie encore des fichiers anciens téléchargeables.
- **Donc** la collecte quotidienne ne protège pas de la perte de données. Elle évite de retélécharger de gros complets, et elle ne dépend pas d'archives dont aucun document ne garantit la durée. Ce qui serait vraiment perdu : les deltas de plus de 31 jours, si les complets n'étaient pas gardés.

## ADR-002 · Collecte quotidienne : fenêtre de rattrapage et fichiers complets

*2026-12-07 · rédigée par Claude, qui a écrit le collecteur à ma demande*

**Contexte.** La collecte doit tourner chaque jour sur le Mac, qui peut être éteint ou en veille. Les deltas `LastDay` de GLEIF ne sont gardés que 31 jours.

**Options.**
1. Télécharger seulement « le dernier fichier » à chaque lancement : simple, mais un jour éteint fait un trou.
2. Viser des publications précises, calculées à partir des dates, sur une fenêtre glissante : chaque lancement comble les trous de la fenêtre.

**Décision.** Option 2.
- GLEIF : pour chaque jour de la fenêtre, le delta `LastDay` de la publication `AAAAMMJJ-0800` de `lei2` et `rr`. Des `LastDay` consécutifs d'une même heure de publication couvrent chaque 24 h sans trou. Le complet de la publication du dimanche, une fois par semaine.
- FIRDS : l'index Solr sur la fenêtre ; tous les DLTINS et FULCAN, et les FULINS E et D de la publication complète la plus récente.
- Fenêtre de 7 jours par défaut ; `--days 30` au premier lancement, pour rattraper le mois que GLEIF garde encore.
- Un fichier présent n'est jamais retéléchargé ; écriture dans un `.part`, contrôle de l'archive zip, puis renommage ; une ligne au manifeste par fichier.

**Conséquences.** Un Mac éteint moins de 7 jours ne crée aucun trou. Au-delà, relancer avec `--days N` (jusqu'à 31 pour GLEIF). Une publication pas encore disponible n'est pas une erreur : le lancement suivant la récupère. Le volume par semaine est à mesurer (`--dry-run`) et à noter dans `docs/sources.md`.
