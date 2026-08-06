# Maamora Supplier Discovery — Contexte du projet

> 📘 Pour la documentation **technique détaillée du code** (chaque module, chaque fonction, les pièges, le troubleshooting), voir [`CODE.md`](CODE.md). Ce fichier-ci couvre le contexte projet : sources, décisions, état des données, tâches restantes.

**Équipe :** Adam (lead) & Abdelhamid
**Statut :** Pipeline complet, 2 sources actives, dockerisé + CI en DAG + orchestration Airflow + monitoring Grafana
**Dernière mise à jour :** 2026-07-31

---

## 1. Objectif

Construire un pipeline qui trouve, enrichit, classe et exporte des fournisseurs B2B au Maroc pour produire une liste triée qu'un humain peut exploiter pour de la prospection commerciale.

**Demande initiale :** passer de ~50 à ~2000 fournisseurs, avec emails, un indicateur de gamme de prix (`price_signal`), et des avis clients (`reviews`) en plus des champs existants.

**Constat en cours de route :** B2BMap seul ne contient qu'une centaine de fournisseurs Morocco. Kerix.net (~30k profils, sitemap officiel) a été ajouté pour combler l'écart. `review_count` a été abandonné après vérification DOM — Google Maps ne le sert pas dans le panneau au moment du scrape (confirmé sur Marjane, qui a des milliers d'avis).

---

## 2. Sources de données

| Source | Statut | Volume | Notes |
|---|---|---|---|
| **b2bmap.com** | ✅ Actif | ~60 fournisseurs uniques (Morocco) | robots.txt permissif. Liste générale 3 pages + 22 pages catégorie (16/23 renvoient des cartes, 7/23 genuinely empty — vérifié 2026-07). |
| **kerix.net** | ✅ Actif | 30 000+ (site entier), CI limitée à 150 | robots.txt vérifié permissif hors patterns explicites. Énumération via sitemap (`site_map_kerix_01.txt`, `_02.txt`), pas de pagination devinée. |
| **europages.fr** | ❌ Rejeté | ~724 (Morocco) | `Disallow: /` pour `User-agent: *` — ne pas scraper. |

**B2BMap masking :** vérifié 2026-07 en fetch anonyme, B2BMap masque `phone`/`whatsapp` en `+212xxx*xxxxx` et `email` en `*` pour les utilisateurs non connectés. Le parser `contact_info_collect.parse_contact_info()` filtre ces valeurs (fonction `_looks_masked`) — le DB ne stocke plus les téléphones bidons. Address, contact_person, city, state, country, zip **ne sont pas masqués** et remontent normalement.

---

## 3. Pipeline

```
lint-and-test
     │
     ▼
collect  (b2bmap + kerix + price_signal)
     │
     ▼
contact-info  (B2BMap /contact-info -- pas Kerix)
     │
     ▼
enrich  (Google Maps via Playwright)
     │
     ▼
finalize  (dedup + rank + export)
```

Tout écrit dans **PostgreSQL** (docker). Le seul livrable-fichier est `data/ranked/*.csv` produit à la fin par `export.py`.

### Scripts et rôle

| Fichier | Rôle | Points d'attention |
|---|---|---|
| `db.py` | Schéma + connexion. Vue `ranked_suppliers` (JOIN suppliers+contacts, ORDER BY score DESC NULLS LAST). Migrations additives `ADD COLUMN IF NOT EXISTS`, safe à re-appliquer. | `review_count` a été supprimé (DROP COLUMN IF EXISTS) — la vue est recréée à chaque `init_schema()` parce que Postgres refuse `CREATE OR REPLACE VIEW` qui enlève une colonne. |
| `collect.py` | Scrape B2BMap : liste générale (3 pages) + 22 pages catégorie. | 7/23 catégories renvoient 200 OK avec zéro card (`li.member-item`) — même infra HTML, catégorie genuinely vide sur B2BMap Morocco. Pas un bug de sélecteur. Alias `parse = parse_general` conservé pour compat avec `tests/test_collect.py`. |
| `kerix_collect.py` | Scrape Kerix via sitemap. Parser basé sur labels ("Effectif", "Chiffre D'affaires", "Capital", "Rc", "Creation", "Ice", "DIRIGEANTS", "ACTIVITES"). | `resume=True` par défaut : skip les `external_url` déjà en base. `limit=1950` en local, `limit=150` en CI (env `KERIX_CI_LIMIT`). Location reconstruite en joignant les lignes entre le 2e nom d'entreprise et un marqueur de fin ("Asking for a Quote"/"Verified"/"Unverified"). |
| `contact_info_collect.py` | GET `<b2bmap_url>/contact-info`, parse label→valeur (layout-agnostic : table, dl, divs). Upsert dans `contacts`. **B2BMap uniquement** (filtre `b2bmap_url IS NOT NULL`). | Filtre les valeurs masquées (`xxxxx`, `*`). Fallback email : `mailto:` puis regex sur le texte visible. `resume=True` par défaut. Délai aléatoire 1–2s. |
| `enrich.py` | Cherche chaque fournisseur sur Google Maps (Playwright headless), extrait score, website, contact (téléphone). | `review_count` abandonné (données absentes du DOM au load). `resume=True` skip les rows qui ont déjà un `score`. Try/except par lookup — un CAPTCHA sur une row ne kill pas le run. Délai aléatoire 2.5–4.5s. |
| `price_signal.py` | Remplit `price_signal` (low/mid/high). Priorité au chiffre d'affaires Kerix (parsé de `description`), fallback keywords (B2BMap). | Recalcule toujours tout (rapide, local). C'est une **heuristique**, pas de la donnée prix réelle — à préciser à l'encadrant. |
| `dedup.py` | Marque les fournisseurs présents sur les deux sources via `suppliers.duplicate_of_id`. Non-destructif — les lignes restent en base, `export.py` les exclut. | Règle : normalisation du nom (accents, suffixes légaux, ponctuation), match exact cross-source auto-marqué. Match fuzzy (≥0.88) juste imprimé pour revue manuelle. Row conservée = plus complète (départage : préférer kerix.net pour ses champs financiers). |
| `rank.py` | Assure que la vue `ranked_suppliers` existe (via `init_schema`) et imprime top-10 global + top-3 par catégorie. | Aucune écriture — c'est un check + résumé humain-lisible. |
| `export.py` | Écrit `data/ranked/all.csv` + un CSV par catégorie, avec un `outreach_draft` par supplier. C'est le livrable "Definition of Done" du brief. | Exclut `duplicate_of_id IS NOT NULL`. |
| `run_all.py` | Orchestre le pipeline en local (une commande). Sur CI c'est le workflow YAML qui appelle chaque script individuellement. | `kerix limit=1950` par défaut ici. `email_enrich` retiré du sequence auto (trop lent : 7 requests/supplier). |
| `email_enrich.py` | (Standalone, hors pipeline auto) — visite `website` de chaque supplier + qques pages contact/mentions pour trouver un email. | À lancer à la main : `python email_enrich.py`. Volontairement shallow (pas un crawl). |

### Utilitaires de diagnostic (créés en cours de route)

| Fichier | Usage |
|---|---|
| `delete_by_source.py <source>` | Supprime tous les fournisseurs d'une source (ex. avant re-scrape après fix parser). |
| `list_by_source.py <source>` | Liste quelques suppliers d'une source avec champs clés, pour vérif manuelle. |
| `count_suppliers.py` | Décompte par source. |
| `debug_kerix_page.py <url>` | Dump ligne par ligne du texte brut d'une page Kerix (avec `repr()`). |
| `debug_maps_place.py "<nom>" "<lieu>"` | Dump du HTML autour du bloc note/avis Google Maps. |

---

## 4. Schéma DB (Postgres 16)

**Table `suppliers`** — une ligne par supplier, populée par collect, mise à jour en place par price_signal / enrich / dedup.

| Colonne | Type | Remplie par |
|---|---|---|
| `id` | SERIAL PK | (auto) |
| `name` | TEXT NOT NULL | collect |
| `category` | TEXT | collect |
| `location` | TEXT | collect |
| `website` | TEXT | enrich (Google Maps) |
| `contact` | TEXT | enrich (Google Maps) |
| `price_signal` | TEXT | price_signal |
| `source` | TEXT | collect (`b2bmap.com` / `kerix.net`) |
| `score` | TEXT | enrich (Google Maps rating) |
| `b2bmap_url` | TEXT UNIQUE | collect (B2BMap) — clé naturelle pour idempotence |
| `description` | TEXT | collect (Kerix — utilisée par `price_signal`) |
| `external_url` | TEXT UNIQUE | collect (Kerix) — clé naturelle générique |
| `duplicate_of_id` | INTEGER FK suppliers(id) | dedup |

**Table `contacts`** — 0 ou 1 ligne par supplier, FK `supplier_id` UNIQUE, `ON DELETE CASCADE`.

| Colonne | Remplie par |
|---|---|
| `contact_person`, `phone`, `whatsapp`, `address`, `zip_code`, `state`, `city`, `country` | contact_info_collect (B2BMap uniquement) |
| `email` | contact_info_collect (mailto/regex fallback) ou email_enrich |

**Vue `ranked_suppliers`** — `suppliers LEFT JOIN contacts` sur `supplier_id`, `ORDER BY NULLIF(s.score,'')::float DESC NULLS LAST`. Exclut rien — le filtre `duplicate_of_id IS NULL` est appliqué au niveau `export.py`.

---

## 5. Docker & développement local

Trois modes de lancement, choisir selon le besoin :

**One-shot (par défaut)** — DB + app qui exécute `run_all.py` puis sort :
```bash
docker compose up --build
```

**Airflow orchestré** — DB + airflow-db + airflow (webserver+scheduler dans un seul container), UI sur http://localhost:8080 (admin / admin), le DAG `supplier_pipeline` est chargé automatiquement (paused=false) :
```bash
docker compose --profile airflow up --build
```

**Monitoring Grafana** — DB + grafana, UI sur http://localhost:3000 (admin / admin) :
```bash
docker compose --profile monitoring up --build              # db + grafana
docker compose --profile airflow --profile monitoring up    # tout
```

**Local contre un Postgres existant** :
```bash
pip install -r requirements.txt
python -m playwright install chromium
export DATABASE_URL=postgresql://postgres:postgres@localhost:5432/suppliers
python run_all.py                    # ou lancer script par script
```

Postgres et Chromium sont installés via le `Dockerfile` (image `mcr.microsoft.com/playwright/python:v1.48.0-jammy`).

### Orchestration Airflow (`airflow/`)

Le DAG `supplier_pipeline` (`airflow/dags/supplier_pipeline.py`) rejoue exactement ce que fait `run_all.py`, mais géré par Airflow : retries par tâche, logs par tâche, historique d'exécutions, trigger manuel depuis l'UI.

Structure du DAG :

```
collect_b2bmap ─┐
                ├──▶ price_signal ──▶ contact_info ──▶ enrich ──▶ dedup ──▶ rank ──▶ export
collect_kerix  ─┘
```

Les deux `collect_*` tournent **en parallèle** — ils écrivent sur des clés naturelles disjointes (`b2bmap_url` vs `external_url`) protégées par `ON CONFLICT DO NOTHING`, donc les inserts concurrents sont safe. Le reste est séquentiel.

Points d'attention :
- `schedule=None` — trigger manuel uniquement. La pipeline hit des sites réels et prend 1–2h à plein volume ; on ne veut pas qu'elle tourne sur un cron sans que quelqu'un l'ait décidé. Passer à `'@weekly'` ou similaire si voulu.
- `max_active_runs=1` — pas de runs concurrents, sinon deux enrichs se marcheraient dessus sur Google Maps (CAPTCHA quasi garanti).
- L'image Airflow (`airflow/Dockerfile`) étend `apache/airflow:2.10.4-python3.12` avec Playwright + Chromium + le code du projet copié dans `/opt/airflow/project` (sur `PYTHONPATH`).
- Metadata Airflow dans un service Postgres séparé (`airflow-db`) — les données pipeline restent dans le `db` d'origine.
- Le service `app` n'est **pas** démarré dans le mode airflow ; il serait redondant.

### Monitoring Grafana (`grafana/`)

Grafana lit directement le `db` du pipeline (datasource Postgres native, pas de plugin). Tout est auto-provisionné au boot depuis `./grafana` :

| Fichier | Rôle |
|---|---|
| `grafana/provisioning/datasources/postgres.yml` | Datasource `Suppliers` (uid `suppliers-pg`) → `db:5432/suppliers` |
| `grafana/provisioning/dashboards/dashboards.yml` | Provider qui charge tout JSON de `/var/lib/grafana/dashboards` |
| `grafana/dashboards/supplier-pipeline.json` | Le dashboard (12 panels), aussi défini comme home dashboard |

Le dashboard répond à « est-ce que la donnée est bonne ? », pas « est-ce que le service est up » — c'est un pipeline batch, donc ce qui compte c'est la **couverture** et la **composition** :

- **4 stat tiles** — total dédupliqué, split par source, nombre de doublons cross-source marqués par `dedup.py`.
- **4 gauges** — couverture website / email / phone / score, seuils rouge→ambre→vert à 40% et 70%.
- **2 bar gauges** — suppliers par catégorie (top 15), distribution des notes Google Maps.
- **2 tables** — couverture par source (c'est là qu'on voit **quelle** source plombe un taux), et top 25 des mieux notés depuis la vue `ranked_suppliers`.

Tous les panels excluent `duplicate_of_id IS NOT NULL` sauf la tuile doublons, pour que les chiffres correspondent à ce qui sort réellement dans l'export.

**Couleurs (à ne pas casser par accident) :** les deux couleurs de source sont des slots catégoriels (bleu `#3987e5`, orange `#d95926`) choisis pour la séparation daltonienne — validés à ΔE 26.8 en protanopie contre la surface sombre de Grafana. Les seuils de gauge utilisent la palette de statut réservée (`#d03b3b` / `#fab219` / `#0ca30c`), toutes ≥ 3:1 de contraste. Les panels mono-série utilisent une seule teinte, jamais un arc-en-ciel. Si tu ajoutes un panel : garder la correspondance source→couleur stable, sinon un filtre repeint les séries restantes et la lecture devient fausse.

---

## 6. CI (`.github/workflows/ci.yml`)

Ancien design : un seul job `pipeline` avec timeout 20 min → timeout garanti dès qu'enrich dépasse (ce qui est le cas normal). **Nouveau design : DAG, un job par stage**, DB chaînée via `pg_dump` en artefact restauré au job suivant via `psql -f`.

```
airflow-dag-check   (indépendant, en parallèle)
lint-and-test       (rapide, gate)
     ▼
collect         (b2bmap + kerix + price_signal)         timeout 60 min
     ▼
contact-info                                            timeout 20 min
     ▼
enrich          (Playwright, le stage lourd)            timeout 120 min
     ▼
finalize        (dedup + rank + export)                 timeout 15 min
```

- `airflow-dag-check` installe Airflow (avec son constraints file officiel) et fait un vrai `DagBag` parse de `airflow/dags/` — échoue sur toute `import_error` ou si aucun DAG n'est trouvé. Volontairement **indépendant** : un DAG cassé ne doit pas bloquer le pipeline, et inversement. Airflow n'est installé que dans ce job (~200 Mo de wheels) pour garder `lint-and-test` rapide.
- `lint-and-test` fait aussi une **validation structurelle** de `docker-compose.yml` et du provisioning Grafana : services attendus présents, YAML parsables, chaque dashboard JSON a des panels titrés, parenthèses SQL équilibrées, et chaque panel référence un uid de datasource qui existe. Aucune dépendance supplémentaire.
- Chaque job a son propre service Postgres (postgres:16-alpine).
- Chaque job dump la DB à la fin (`if: always()` — même si le stage plante, l'état partiel est uploadable pour debug).
- `KERIX_CI_LIMIT=150` en CI pour éviter les 30 min de scrape Kerix sur chaque PR.
- Artefact final = `pipeline-output` : `suppliers-final.sql` + `data/` (les CSV d'export).
- Les jobs sont **sérialisés** (pas fan-out) parce que contact-info et enrich mutent la même DB sur des tables différentes — deux `pg_dump` divergents ne se merge pas proprement.

### Tests (`tests/`)

| Fichier | Couvre |
|---|---|
| `tests/test_collect.py` | `parse()` (alias de `parse_general`) sur HTML synthétique — schéma, cards sans nom skippées, fallback location, `b2bmap_url` absolutisation. |
| `tests/test_contact_info_collect.py` | `parse_contact_info()` (`<table>` et `<dl>`), fallback email mailto/regex, drop des valeurs masquées B2BMap, `fetch_contact_info` sur HTTP error / URL vide. |

Pas de tests DB ni Playwright — c'est le job CI `pipeline` (bout-en-bout, vraie DB, vrai réseau) qui les exerce.

---

## 7. État actuel des données

- **~255+ fournisseurs** en base (~60 B2BMap + ~200 Kerix, `limit=500` alors), extensible.
- Fiables : `name`, `category`, `location` (après derniers fixes Kerix), `contact`, `website`, `price_signal`.
- Partiels / à surveiller : `email` (Kerix ne l'expose pas ; B2BMap le masque en anon ; `email_enrich.py` disponible en manuel).
- Abandonné : `review_count` — la donnée n'est pas dans le DOM Google Maps au load.
- Sujet à re-scrape : les rows Kerix scrapés **avant** les correctifs `location` ont encore `location = "Morocco"` → `delete_by_source.py kerix.net` puis relance.

---

## 8. Tâches restantes

### 🟡 Rapide
- [ ] Fix `export.py` en CI (dernière run finalisée : `export` step failed, cause à investiguer via l'artefact `pipeline-output`).
- [ ] Bumper `KERIX_CI_LIMIT` si on veut vérifier le comportement à plus haut volume sur PR.

### 🟠 Moyen
- [ ] Décider de scinder `collect` en `collect-b2bmap` + `collect-kerix` en CI pour parallélisme (attention : conflit `SERIAL id` sur restore de deux dumps divergents — nécessite un merge côté SQL ou passage à des IDs générés côté app).
- [ ] Revoir la règle de dédoublonnage sur les cas fuzzy imprimés par `dedup.py`.

### 🔴 Selon temps
- [ ] Documenter la sortie `email_enrich.py` (couverture, faux positifs) si on décide de le lancer sur le batch.
- [ ] Reviews (texte complet) — abandonné, risque CAPTCHA sur scraping plus profond.

---

## 9. Points de vigilance (pour ne pas refaire les mêmes erreurs)

- **robots.txt à vérifier avant TOUTE nouvelle source** — Europages écarté pour ça, Kerix validé pour ça.
- **Ne jamais déduire la structure HTML d'un rendu navigateur copié** — utiliser les `debug_*.py` pour voir le DOM brut réel avant d'écrire un sélecteur.
- **`ON CONFLICT (url) DO NOTHING`** protège des doublons techniques (même URL) mais pas métiers (même entreprise, deux sources) — d'où `dedup.py`.
- **Postgres `CREATE OR REPLACE VIEW` ne peut pas retirer une colonne** d'une vue existante — d'où le `DROP VIEW ... ALTER TABLE DROP COLUMN ... CREATE VIEW` dans `db.py` pour le retrait de `review_count`.
- **B2BMap masque les contacts pour les anon** — ne pas s'en apercevoir en base parce que la string ressemble à un vrai numéro (`+212661xxxxx`). Le filtre `_looks_masked` existe pour ça.
- **PowerShell + apostrophes** : les noms de branche/mots de passe contenant `'` cassent les commandes si non entourés de guillemets doubles.
- **Un job GH Actions par Postgres service** — pour chaîner l'état, `pg_dump` en artefact et `psql -f` au job suivant. Pas de service partagé entre jobs.
