# INVOFLOW — résultats OLAP, benchmark et recommandation

Ce rapport complète [`docs/model.md`](model.md) et livre les résultats mesurés demandés :
résultats des requêtes analytiques OLAP sur le jeu initial de 5 000 factures, étude des
96 cuboïdes, benchmark reproductible sur 5 000 puis 500 000 factures, plans d'exécution
représentatifs, comparaison des stratégies de matérialisation et recommandation.

Le benchmark complet a été exécuté avec l'outil du dépôt (`invoflow.benchmark`, schéma de
preuves v2) sur une instance MySQL 8.4 locale et éphémère, le 17 décembre 2026. Les preuves
brutes sont conservées **hors du projet** à
`/tmp/invoflow-benchmark-delivery-20261217/evidence.json` et la sortie JSON standard à
`/tmp/invoflow-benchmark-delivery-20261217/stdout.json`. Le CSV lisible et reproductible
`docs/benchmark-results.csv` contient les lignes de mesure, les espaces InnoDB, les
rafraîchissements et les 192 lignes de treillis (96 cuboïdes × 2 volumes). Le jeu de
500 000 factures est synthétique et déterministe : il mesure l'effet du volume et ne doit
pas être interprété comme une tendance économique réelle.

## 1. Synthèse

- **Chargement** : 5 000 factures lues et acceptées (0 rejet, 0 doublon), 59 avertissements
  (35 écarts de TTC source et 24 clients manquants) ; à 500 000 factures, 500 000 acceptées,
  0 rejet, 0 doublon et 5 900 avertissements (3 500 écarts TTC, 2 400 clients manquants).
  Les totaux au grain facture sont exacts : HT `6 962 684,21 €`, TVA `831 261,64 €`,
  TTC analytique `7 793 945,85 €`, TTC source `7 793 980,85 €` (écart cumulé `35,00 €`).
- **OLAP** : les requêtes Q01 à Q11 de `sql/02_analytics.sql` couvrent les cinq opérations
  demandées (drill-down Q01–Q03, roll-up Q04, slice Q05, dice Q06, pivot Q07) et les
  compléments qualité/état/clients/fournisseurs (Q08–Q11). Leurs résultats réels sont en
  section 3.
- **Matérialisation sélective** : le cuboïde `agg_invoice_date_service` (jour × service,
  sans axe binaire, `T3_A2_S0_C0_U0`) est exactement dérivable du fait : 240 groupes sur
  5 000 factures et 3 152 groupes sur 500 000, identiques aux lignes de la table mesurée.
- **Performance** : à 500 000 factures, la synthèse réduit les médianes de B01 de
  `97,266 ms` à `1,498 ms`, B02 de `578,285 ms` à `7,701 ms` et B03 de `540,029 ms` à
  `9,981 ms`. Les replis B04–B06 restent sur le détail (environ `96–127 ms`).
- **Rafraîchissement** : après une insertion et une correction contrôlées (2 groupes sales),
  l'incrémental coûte `3,823 ms` en médiane à 500 000 factures contre `263,501 ms` pour le
  complet ; les deux modes produisent exactement les mêmes agrégats, vérifiés cohérents.
- **Recommandation** : conserver l'index couvrant C1 et la synthèse sélective jour × service,
  rafraîchir explicitement en incrémental après chaque lot/correction (ou au moins une fois
  par jour), garder le repli détail pour état/client/fournisseur, et n'ajouter d'autres
  cuboïdes qu'après mesure d'un besoin réel. Le pré-calcul intégral des 96 cuboïdes est
  écarté (estimation `561,08 Mo` à 500 000 factures, soit plus du double du stockage de
  base hors synthèses).

## 2. Périmètre, chargement et reproductibilité

Le contrat métier et le schéma en étoile sont fixés dans `docs/model.md` ; le présent rapport
s'appuie sur les scripts `sql/01_warehouse.sql` (schéma), `sql/02_analytics.sql` (catalogue
OLAP et paires comparables), `sql/03_indexes.sql` (index couvrant C1) et
`sql/04_aggregates.sql` (synthèse sélective). Aucun accès externe, déploiement ou changement
de droits réel n'a été effectué pour produire ce rapport.

### 2.1 Comptes et totaux chargés

| Volume | Application | Lues | Acceptées | Rejetées | Doublons | Avertissements |
|---|---|---|---|---|---|---|
| 5 000 | RETAIL | 1 500 | 1 500 | 0 | 0 | 17 |
| 5 000 | TRANSLOG | 1 250 | 1 250 | 0 | 0 | 15 |
| 5 000 | DIGISERV | 1 250 | 1 250 | 0 | 0 | 15 |
| 5 000 | EQUIPRO | 1 000 | 1 000 | 0 | 0 | 12 |
| 500 000 | RETAIL | 150 000 | 150 000 | 0 | 0 | 1 700 |
| 500 000 | TRANSLOG | 125 000 | 125 000 | 0 | 0 | 1 500 |
| 500 000 | DIGISERV | 125 000 | 125 000 | 0 | 0 | 1 500 |
| 500 000 | EQUIPRO | 100 000 | 100 000 | 0 | 0 | 1 200 |
| 5 000 | Total | 5 000 | 5 000 | 0 | 0 | 59 |
| 500 000 | Total | 500 000 | 500 000 | 0 | 0 | 5 900 |

| Volume | Factures | HT (EUR) | TVA (EUR) | TTC analytique (EUR) | TTC source (EUR) | Écarts TTC | Clients manquants |
|---|---|---|---|---|---|---|---|
| 5 000 | 5 000 | 6 962 684,21 | 831 261,64 | 7 793 945,85 | 7 793 980,85 | 35 | 24 |
| 500 000 | 500 000 | 696 268 421,00 | 83 126 164,00 | 779 394 585,00 | 779 398 085,00 | 3 500 | 2 400 |

Les 35 écarts TTC du jeu initial sont répartis RETAIL 10, TRANSLOG 9, DIGISERV 9,
EQUIPRO 7 ; les 24 clients manquants sont RETAIL 7, EQUIPRO 5, TRANSLOG 6, DIGISERV 6.
Le jeu de 500 000 est le facteur 100 du jeu initial : les avertissements et totaux sont
multipliés par 100, sans nouvelle anomalie de structure.

### 2.2 Commandes de reproduction

Depuis la racine du dépôt, avec un environnement Python contenant `requirements.txt` et un
MySQL 8.4 local accessible par le `.env` local (jamais commité) :

```bash
python -m invoflow.load prepare-db
python -m invoflow.load import --source all
python -m invoflow.load prepare-db --ddl sql/03_indexes.sql
python -m invoflow.refresh apply-ddl
python -m invoflow.refresh full --verify
```

Le benchmark complet se rejoue sans lire `.env`, sur le moteur Docker local
(`/var/run/docker.sock`) avec l'image `mysql:8.4` déjà présente localement, et **sans
écraser** un fichier de preuves existant. Utiliser un chemin de sortie **neuf**, distinct
des preuves conservées (par exemple `/tmp/invoflow-benchmark-rejeu/evidence.json`) :

```bash
python -m invoflow.benchmark --local --sizes 5000 500000 --repeats 5 \
  --output /tmp/invoflow-benchmark-rejeu/evidence.json --json
```

L'outil isole son instance Compose (`invoflow-bench-<jeton>`), ignore les contextes Docker
distants, vérifie l'identité du serveur (hôte, port loopback, base, utilisateur) puis
supprime son propre projet et son volume. La vérification d'identité et le nettoyage sont
tracés dans les preuves (`verified=true`, `cleanup returncode=0`). Pour les tests, voir
`tests/test_mysql.py` : la suite MySQL exige une base jetable `invoflow_verify_<suffixe>`
préparée **en dehors de pytest** avec le marqueur de propriété aléatoire
`INVOFLOW_TEST_MYSQL_TOKEN`. `tests/test_mysql.py` seul compte **11 tests** (configuration
MySQL requise) ; la suite `python -m pytest -q` complète configurée avec MySQL compte
**63 tests**. Sans base configurée, `pytest -q` donne `52 passed, 1 skipped` (module MySQL
ignoré faute de configuration). La campagne de vérification MySQL de référence, sur base
neuve marquée, a exécuté 63 tests avec succès.

Le protocole mesure trois états par volume : `baseline` (PK, uniques et index de clés
étrangères seuls), `indexed` (après `03_indexes.sql`) et `summary` (après
`04_aggregates.sql` et rafraîchissement `FULL`). Chaque requête subit un préchauffage non
chronométré puis 5 répétitions. **Seuls `execute` et `fetchall` sont chronométrés** ; la
canonicalisation Python, `EXPLAIN ANALYZE`, `ANALYZE TABLE` et les vérifications sont
exécutés hors chronomètre. Les lignes canoniques complètes sont comparées exactement
(colonnes, ordre, valeurs décimales normalisées) : les 12 comparaisons (6 requêtes × 2
volumes) sont toutes égales (`rows_equal`), stables entre répétitions, et les synthèses
B01–B03 sont identiques aux requêtes brutes.

## 3. Exploitation analytique OLAP (jeu initial de 5 000 factures)

Toutes les requêtes sont exécutées sur les 5 000 factures initiales dans une instance MySQL
locale chargée par le loader du dépôt. Le TTC de pilotage est `ttc_analytical_amount = HT +
TVA` ; `ttc_source_amount` n'est montré que pour l'audit. Les résultats ci-dessous sont des
constats sur un jeu **fictif** limité à novembre 2026 : ils ne décrivent pas une activité
économique réelle.

### 3.1 Drill-down année → mois → jour (Q01–Q03)

Q01 — niveau année :

| calendar_year | invoice_count | net_amount | vat_amount | ttc_analytical_amount | ttc_source_amount |
|---|---|---|---|---|---|
| 2026 | 5 000 | 6 962 684,21 | 831 261,64 | 7 793 945,85 | 7 793 980,85 |

Q02 — niveau année → mois :

| calendar_year | calendar_month | month_name | invoice_count | net_amount | vat_amount | ttc_analytical_amount | ttc_source_amount |
|---|---|---|---|---|---|---|---|
| 2026 | 11 | novembre | 5 000 | 6 962 684,21 | 831 261,64 | 7 793 945,85 | 7 793 980,85 |

Q03 — niveau année → mois → jour (les 30 jours de novembre 2026) :

| calendar_year | calendar_month | day_of_month | full_date | invoice_count | net_amount | vat_amount | ttc_analytical_amount | ttc_source_amount |
|---|---|---|---|---|---|---|---|---|
| 2026 | 11 | 1 | 2026-11-01 | 171 | 244 954,56 | 31 733,68 | 276 688,24 | 276 691,24 |
| 2026 | 11 | 2 | 2026-11-02 | 160 | 228 262,58 | 28 150,54 | 256 413,12 | 256 414,12 |
| 2026 | 11 | 3 | 2026-11-03 | 168 | 241 082,94 | 27 706,49 | 268 789,43 | 268 790,43 |
| 2026 | 11 | 4 | 2026-11-04 | 173 | 260 002,23 | 30 146,42 | 290 148,65 | 290 149,65 |
| 2026 | 11 | 5 | 2026-11-05 | 169 | 235 230,83 | 29 413,83 | 264 644,66 | 264 644,66 |
| 2026 | 11 | 6 | 2026-11-06 | 167 | 210 396,46 | 25 766,35 | 236 162,81 | 236 163,81 |
| 2026 | 11 | 7 | 2026-11-07 | 182 | 240 430,47 | 30 513,76 | 270 944,23 | 270 946,23 |
| 2026 | 11 | 8 | 2026-11-08 | 145 | 195 886,88 | 21 844,83 | 217 731,71 | 217 733,71 |
| 2026 | 11 | 9 | 2026-11-09 | 177 | 235 225,02 | 26 179,40 | 261 404,42 | 261 404,42 |
| 2026 | 11 | 10 | 2026-11-10 | 182 | 246 055,53 | 29 366,64 | 275 422,17 | 275 422,17 |
| 2026 | 11 | 11 | 2026-11-11 | 172 | 232 340,48 | 28 997,31 | 261 337,79 | 261 342,79 |
| 2026 | 11 | 12 | 2026-11-12 | 153 | 225 701,04 | 24 638,27 | 250 339,31 | 250 340,31 |
| 2026 | 11 | 13 | 2026-11-13 | 154 | 187 069,59 | 22 943,31 | 210 012,90 | 210 015,90 |
| 2026 | 11 | 14 | 2026-11-14 | 153 | 205 463,03 | 24 628,40 | 230 091,43 | 230 092,43 |
| 2026 | 11 | 15 | 2026-11-15 | 156 | 230 248,09 | 28 422,54 | 258 670,63 | 258 670,63 |
| 2026 | 11 | 16 | 2026-11-16 | 155 | 217 779,55 | 27 997,98 | 245 777,53 | 245 777,53 |
| 2026 | 11 | 17 | 2026-11-17 | 157 | 228 548,33 | 26 289,41 | 254 837,74 | 254 839,74 |
| 2026 | 11 | 18 | 2026-11-18 | 193 | 279 469,57 | 32 206,99 | 311 676,56 | 311 677,56 |
| 2026 | 11 | 19 | 2026-11-19 | 180 | 229 892,69 | 27 714,24 | 257 606,93 | 257 610,93 |
| 2026 | 11 | 20 | 2026-11-20 | 155 | 217 649,64 | 25 801,70 | 243 451,34 | 243 451,34 |
| 2026 | 11 | 21 | 2026-11-21 | 169 | 242 638,75 | 28 881,51 | 271 520,26 | 271 520,26 |
| 2026 | 11 | 22 | 2026-11-22 | 194 | 294 035,08 | 35 396,97 | 329 432,05 | 329 432,05 |
| 2026 | 11 | 23 | 2026-11-23 | 150 | 230 021,42 | 27 222,63 | 257 244,05 | 257 246,05 |
| 2026 | 11 | 24 | 2026-11-24 | 156 | 221 722,31 | 24 503,10 | 246 225,41 | 246 227,41 |
| 2026 | 11 | 25 | 2026-11-25 | 186 | 248 161,35 | 30 638,35 | 278 799,70 | 278 799,70 |
| 2026 | 11 | 26 | 2026-11-26 | 169 | 219 071,99 | 24 594,46 | 243 666,45 | 243 667,45 |
| 2026 | 11 | 27 | 2026-11-27 | 177 | 233 005,30 | 28 358,03 | 261 363,33 | 261 364,33 |
| 2026 | 11 | 28 | 2026-11-28 | 157 | 235 738,74 | 27 250,34 | 262 989,08 | 262 989,08 |
| 2026 | 11 | 29 | 2026-11-29 | 158 | 203 918,28 | 24 340,79 | 228 259,07 | 228 260,07 |
| 2026 | 11 | 30 | 2026-11-30 | 162 | 242 681,48 | 29 613,37 | 272 294,85 | 272 294,85 |

### 3.2 Roll-up service → application → total (Q04)

Q04 — lignes de service, sous-totaux application et total général (`WITH ROLLUP`) :

| application_code | service_name | invoice_count | net_amount | vat_amount | ttc_analytical_amount | ttc_source_amount |
|---|---|---|---|---|---|---|
| DIGISERV | Cloud | 620 | 866 780,04 | 102 279,97 | 969 060,01 | 969 065,01 |
| DIGISERV | Support | 630 | 860 668,07 | 101 426,34 | 962 094,41 | 962 098,41 |
| DIGISERV | *SOUS_TOTAL* | 1 250 | 1 727 448,11 | 203 706,31 | 1 931 154,42 | 1 931 163,42 |
| EQUIPRO | Maintenance | 511 | 714 787,10 | 90 131,57 | 804 918,67 | 804 922,67 |
| EQUIPRO | Vente | 489 | 672 673,48 | 82 455,34 | 755 128,82 | 755 131,82 |
| EQUIPRO | *SOUS_TOTAL* | 1 000 | 1 387 460,58 | 172 586,91 | 1 560 047,49 | 1 560 054,49 |
| RETAIL | E-commerce | 733 | 1 036 484,13 | 121 542,58 | 1 158 026,71 | 1 158 029,71 |
| RETAIL | Magasins | 767 | 1 077 260,65 | 123 855,25 | 1 201 115,90 | 1 201 122,90 |
| RETAIL | *SOUS_TOTAL* | 1 500 | 2 113 744,78 | 245 397,83 | 2 359 142,61 | 2 359 152,61 |
| TRANSLOG | Fret | 623 | 842 786,24 | 100 800,65 | 943 586,89 | 943 589,89 |
| TRANSLOG | Livraison | 627 | 891 244,50 | 108 769,94 | 1 000 014,44 | 1 000 020,44 |
| TRANSLOG | *SOUS_TOTAL* | 1 250 | 1 734 030,74 | 209 570,59 | 1 943 601,33 | 1 943 610,33 |
| TOTAL | TOTAL | 5 000 | 6 962 684,21 | 831 261,64 | 7 793 945,85 | 7 793 980,85 |

### 3.3 Slice sur l'année 2026 (Q05)

Q05 — année fixée à 2026 :

| calendar_year | calendar_month | month_name | invoice_count | net_amount | vat_amount | ttc_analytical_amount | ttc_source_amount |
|---|---|---|---|---|---|---|---|
| 2026 | 11 | novembre | 5 000 | 6 962 684,21 | 831 261,64 | 7 793 945,85 | 7 793 980,85 |

### 3.4 Dice période × applications × services (Q06)

Q06 — du 01/11/2026 au 15/11/2026, applications RETAIL et DIGISERV, services `E-commerce`
et `Cloud` (30 lignes) :

| full_date | calendar_year | calendar_month | application_code | service_name | invoice_count | net_amount | vat_amount | ttc_analytical_amount | ttc_source_amount |
|---|---|---|---|---|---|---|---|---|---|
| 2026-11-01 | 2026 | 11 | DIGISERV | Cloud | 30 | 43 980,88 | 5 669,18 | 49 650,06 | 49 650,06 |
| 2026-11-01 | 2026 | 11 | RETAIL | E-commerce | 29 | 36 199,87 | 5 014,51 | 41 214,38 | 41 214,38 |
| 2026-11-02 | 2026 | 11 | DIGISERV | Cloud | 17 | 17 559,87 | 1 466,74 | 19 026,61 | 19 026,61 |
| 2026-11-02 | 2026 | 11 | RETAIL | E-commerce | 18 | 20 124,30 | 3 164,48 | 23 288,78 | 23 288,78 |
| 2026-11-03 | 2026 | 11 | DIGISERV | Cloud | 24 | 33 616,08 | 4 035,07 | 37 651,15 | 37 651,15 |
| 2026-11-03 | 2026 | 11 | RETAIL | E-commerce | 22 | 33 926,40 | 3 680,88 | 37 607,28 | 37 608,28 |
| 2026-11-04 | 2026 | 11 | DIGISERV | Cloud | 20 | 33 873,59 | 3 153,87 | 37 027,46 | 37 027,46 |
| 2026-11-04 | 2026 | 11 | RETAIL | E-commerce | 21 | 22 763,57 | 2 653,23 | 25 416,80 | 25 416,80 |
| 2026-11-05 | 2026 | 11 | DIGISERV | Cloud | 16 | 29 045,19 | 4 137,70 | 33 182,89 | 33 182,89 |
| 2026-11-05 | 2026 | 11 | RETAIL | E-commerce | 28 | 38 251,77 | 5 122,95 | 43 374,72 | 43 374,72 |
| 2026-11-06 | 2026 | 11 | DIGISERV | Cloud | 23 | 33 059,16 | 4 123,29 | 37 182,45 | 37 182,45 |
| 2026-11-06 | 2026 | 11 | RETAIL | E-commerce | 28 | 42 010,42 | 5 064,58 | 47 075,00 | 47 075,00 |
| 2026-11-07 | 2026 | 11 | DIGISERV | Cloud | 24 | 33 191,50 | 5 018,67 | 38 210,17 | 38 210,17 |
| 2026-11-07 | 2026 | 11 | RETAIL | E-commerce | 29 | 35 011,61 | 3 881,77 | 38 893,38 | 38 893,38 |
| 2026-11-08 | 2026 | 11 | DIGISERV | Cloud | 21 | 20 761,06 | 2 280,31 | 23 041,37 | 23 042,37 |
| 2026-11-08 | 2026 | 11 | RETAIL | E-commerce | 17 | 24 635,20 | 2 887,89 | 27 523,09 | 27 523,09 |
| 2026-11-09 | 2026 | 11 | DIGISERV | Cloud | 20 | 20 395,24 | 2 182,80 | 22 578,04 | 22 578,04 |
| 2026-11-09 | 2026 | 11 | RETAIL | E-commerce | 18 | 22 810,07 | 2 644,18 | 25 454,25 | 25 454,25 |
| 2026-11-10 | 2026 | 11 | DIGISERV | Cloud | 31 | 35 990,07 | 4 228,76 | 40 218,83 | 40 218,83 |
| 2026-11-10 | 2026 | 11 | RETAIL | E-commerce | 20 | 27 599,69 | 3 554,06 | 31 153,75 | 31 153,75 |
| 2026-11-11 | 2026 | 11 | DIGISERV | Cloud | 23 | 40 967,42 | 4 450,11 | 45 417,53 | 45 417,53 |
| 2026-11-11 | 2026 | 11 | RETAIL | E-commerce | 15 | 13 124,20 | 2 069,34 | 15 193,54 | 15 194,54 |
| 2026-11-12 | 2026 | 11 | DIGISERV | Cloud | 19 | 29 027,97 | 2 976,64 | 32 004,61 | 32 004,61 |
| 2026-11-12 | 2026 | 11 | RETAIL | E-commerce | 30 | 43 200,99 | 4 302,05 | 47 503,04 | 47 503,04 |
| 2026-11-13 | 2026 | 11 | DIGISERV | Cloud | 20 | 23 781,44 | 2 475,09 | 26 256,53 | 26 258,53 |
| 2026-11-13 | 2026 | 11 | RETAIL | E-commerce | 22 | 30 952,32 | 4 214,94 | 35 167,26 | 35 167,26 |
| 2026-11-14 | 2026 | 11 | DIGISERV | Cloud | 24 | 37 178,49 | 4 509,30 | 41 687,79 | 41 688,79 |
| 2026-11-14 | 2026 | 11 | RETAIL | E-commerce | 17 | 26 200,01 | 2 206,74 | 28 406,75 | 28 406,75 |
| 2026-11-15 | 2026 | 11 | DIGISERV | Cloud | 13 | 16 025,17 | 2 136,27 | 18 161,44 | 18 161,44 |
| 2026-11-15 | 2026 | 11 | RETAIL | E-commerce | 27 | 45 309,45 | 4 648,35 | 49 957,80 | 49 957,80 |

### 3.5 Pivot mois × services (Q07)

Q07 — tableau croisé des montants HT par service pour novembre 2026 :

| calendar_month | month_name | total_invoice_count | retail_ecommerce_net | retail_magasins_net | translog_fret_net | translog_livraison_net | digiserv_cloud_net | digiserv_support_net | equipro_maintenance_net | equipro_vente_net |
|---|---|---|---|---|---|---|---|---|---|---|
| 11 | novembre | 5 000 | 1 036 484,13 | 1 077 260,65 | 842 786,24 | 891 244,50 | 866 780,04 | 860 668,07 | 714 787,10 | 672 673,48 |

Une seule ligne apparaît car le jeu initial ne couvre qu'un mois ; le pivot conserve les huit
colonnes de services propres aux applications, sans fusion inter-applications.

### 3.6 Répartition par état brut et application (Q08)

Q08 — états bruts conservés tels quels, sans traduction sémantique inter-applications :

| application_code | raw_status | invoice_count | net_amount | vat_amount | ttc_analytical_amount | ttc_source_amount |
|---|---|---|---|---|---|---|
| DIGISERV | 10 | 431 | 591 121,11 | 69 134,27 | 660 255,38 | 660 257,38 |
| DIGISERV | 20 | 399 | 567 946,42 | 68 481,02 | 636 427,44 | 636 429,44 |
| DIGISERV | 30 | 420 | 568 380,58 | 66 091,02 | 634 471,60 | 634 476,60 |
| EQUIPRO | N | 350 | 477 783,99 | 61 797,26 | 539 581,25 | 539 583,25 |
| EQUIPRO | W | 312 | 439 746,83 | 54 690,62 | 494 437,45 | 494 439,45 |
| EQUIPRO | Y | 338 | 469 929,76 | 56 099,03 | 526 028,79 | 526 031,79 |
| RETAIL | EMISE | 491 | 701 970,42 | 77 825,41 | 779 795,83 | 779 798,83 |
| RETAIL | EN_COURS | 495 | 664 215,40 | 79 670,42 | 743 885,82 | 743 888,82 |
| RETAIL | REGLEE | 514 | 747 558,96 | 87 902,00 | 835 460,96 | 835 464,96 |
| TRANSLOG | created | 449 | 621 710,93 | 75 136,99 | 696 847,92 | 696 848,92 |
| TRANSLOG | paid | 411 | 577 997,44 | 69 964,28 | 647 961,72 | 647 965,72 |
| TRANSLOG | processing | 390 | 534 322,37 | 64 469,32 | 598 791,69 | 598 795,69 |

### 3.7 Top 10 clients par application (Q09)

Q09 — classement déterministe sur 2026, dans chaque application :

| application_code | activity_rank | client_name | is_unknown | invoice_count | net_amount | vat_amount | ttc_analytical_amount |
|---|---|---|---|---|---|---|---|
| DIGISERV | 1 | CLIENT-FICTIF-199 | 0 | 11 | 20 980,61 | 2 182,58 | 23 163,19 |
| DIGISERV | 2 | CLIENT-FICTIF-104 | 0 | 10 | 19 867,47 | 2 698,12 | 22 565,59 |
| DIGISERV | 3 | CLIENT-FICTIF-029 | 0 | 10 | 19 783,66 | 2 816,41 | 22 600,07 |
| DIGISERV | 4 | CLIENT-FICTIF-189 | 0 | 6 | 19 190,95 | 1 751,82 | 20 942,77 |
| DIGISERV | 5 | CLIENT-FICTIF-125 | 0 | 8 | 18 996,11 | 2 069,93 | 21 066,04 |
| DIGISERV | 6 | CLIENT-FICTIF-044 | 0 | 8 | 16 980,20 | 1 678,98 | 18 659,18 |
| DIGISERV | 7 | CLIENT-FICTIF-103 | 0 | 5 | 16 656,01 | 2 113,84 | 18 769,85 |
| DIGISERV | 8 | CLIENT-FICTIF-047 | 0 | 8 | 16 266,31 | 2 044,82 | 18 311,13 |
| DIGISERV | 9 | CLIENT-FICTIF-089 | 0 | 10 | 16 140,42 | 1 211,95 | 17 352,37 |
| DIGISERV | 10 | CLIENT-FICTIF-101 | 0 | 7 | 16 035,56 | 1 175,02 | 17 210,58 |
| EQUIPRO | 1 | CLIENT-FICTIF-199 | 0 | 10 | 17 130,36 | 1 936,92 | 19 067,28 |
| EQUIPRO | 2 | CLIENT-FICTIF-051 | 0 | 9 | 15 494,21 | 1 762,81 | 17 257,02 |
| EQUIPRO | 3 | CLIENT-FICTIF-114 | 0 | 7 | 15 415,78 | 1 330,17 | 16 745,95 |
| EQUIPRO | 4 | CLIENT-FICTIF-225 | 0 | 6 | 15 376,21 | 1 367,75 | 16 743,96 |
| EQUIPRO | 5 | CLIENT-FICTIF-221 | 0 | 7 | 14 996,85 | 1 566,65 | 16 563,50 |
| EQUIPRO | 6 | CLIENT-FICTIF-205 | 0 | 12 | 14 794,15 | 1 671,36 | 16 465,51 |
| EQUIPRO | 7 | CLIENT-FICTIF-204 | 0 | 6 | 14 472,65 | 1 629,34 | 16 101,99 |
| EQUIPRO | 8 | CLIENT-FICTIF-091 | 0 | 8 | 14 383,75 | 1 842,88 | 16 226,63 |
| EQUIPRO | 9 | CLIENT-FICTIF-089 | 0 | 8 | 14 138,51 | 1 623,49 | 15 762,00 |
| EQUIPRO | 10 | CLIENT-FICTIF-153 | 0 | 8 | 13 209,65 | 1 900,84 | 15 110,49 |
| RETAIL | 1 | CLIENT-FICTIF-214 | 0 | 11 | 21 401,76 | 3 177,58 | 24 579,34 |
| RETAIL | 2 | CLIENT-FICTIF-024 | 0 | 15 | 20 995,90 | 2 336,81 | 23 332,71 |
| RETAIL | 3 | CLIENT-FICTIF-142 | 0 | 12 | 20 499,15 | 2 809,49 | 23 308,64 |
| RETAIL | 4 | CLIENT-FICTIF-156 | 0 | 12 | 20 101,87 | 1 784,68 | 21 886,55 |
| RETAIL | 5 | CLIENT-FICTIF-187 | 0 | 9 | 17 826,92 | 2 211,21 | 20 038,13 |
| RETAIL | 6 | CLIENT-FICTIF-185 | 0 | 8 | 17 502,75 | 1 871,82 | 19 374,57 |
| RETAIL | 7 | CLIENT-FICTIF-096 | 0 | 8 | 17 352,63 | 1 713,55 | 19 066,18 |
| RETAIL | 8 | CLIENT-FICTIF-248 | 0 | 9 | 16 930,48 | 1 163,17 | 18 093,65 |
| RETAIL | 9 | CLIENT-FICTIF-196 | 0 | 6 | 16 804,06 | 1 309,36 | 18 113,42 |
| RETAIL | 10 | CLIENT-FICTIF-203 | 0 | 8 | 16 678,70 | 2 626,33 | 19 305,03 |
| TRANSLOG | 1 | CLIENT-FICTIF-029 | 0 | 9 | 19 152,45 | 2 176,93 | 21 329,38 |
| TRANSLOG | 2 | CLIENT-FICTIF-202 | 0 | 9 | 18 550,27 | 2 359,19 | 20 909,46 |
| TRANSLOG | 3 | CLIENT-FICTIF-246 | 0 | 7 | 17 251,84 | 1 788,83 | 19 040,67 |
| TRANSLOG | 4 | CLIENT-FICTIF-169 | 0 | 8 | 16 558,34 | 951,21 | 17 509,55 |
| TRANSLOG | 5 | CLIENT-FICTIF-042 | 0 | 9 | 15 941,42 | 1 957,59 | 17 899,01 |
| TRANSLOG | 6 | CLIENT-FICTIF-033 | 0 | 8 | 15 279,85 | 1 424,15 | 16 704,00 |
| TRANSLOG | 7 | CLIENT-FICTIF-216 | 0 | 6 | 15 225,99 | 2 009,91 | 17 235,90 |
| TRANSLOG | 8 | CLIENT-FICTIF-096 | 0 | 8 | 15 091,53 | 1 629,08 | 16 720,61 |
| TRANSLOG | 9 | CLIENT-FICTIF-185 | 0 | 8 | 14 876,43 | 1 777,79 | 16 654,22 |
| TRANSLOG | 10 | CLIENT-FICTIF-122 | 0 | 9 | 14 782,05 | 1 656,61 | 16 438,66 |

### 3.8 Activité fournisseurs par mois (Q10)

Q10 — fournisseurs par application et mois :

| calendar_year | calendar_month | application_code | supplier_code | supplier_name | invoice_count | net_amount | vat_amount | ttc_analytical_amount | ttc_source_amount |
|---|---|---|---|---|---|---|---|---|---|
| 2026 | 11 | DIGISERV | INT-DIGISERV-01 | SOCIETE-FICTIVE-DIGISERV | 318 | 421 617,35 | 52 415,66 | 474 033,01 | 474 036,01 |
| 2026 | 11 | DIGISERV | INT-DIGISERV-02 | SOCIETE-FICTIVE-DIGISERV | 298 | 411 938,13 | 45 973,58 | 457 911,71 | 457 913,71 |
| 2026 | 11 | DIGISERV | INT-DIGISERV-03 | SOCIETE-FICTIVE-DIGISERV | 301 | 398 514,07 | 47 257,13 | 445 771,20 | 445 774,20 |
| 2026 | 11 | DIGISERV | INT-DIGISERV-04 | SOCIETE-FICTIVE-DIGISERV | 333 | 495 378,56 | 58 059,94 | 553 438,50 | 553 439,50 |
| 2026 | 11 | EQUIPRO | INT-EQUIPRO-01 | SOCIETE-FICTIVE-EQUIPRO | 244 | 323 622,18 | 43 405,05 | 367 027,23 | 367 028,23 |
| 2026 | 11 | EQUIPRO | INT-EQUIPRO-02 | SOCIETE-FICTIVE-EQUIPRO | 227 | 330 116,93 | 38 728,93 | 368 845,86 | 368 848,86 |
| 2026 | 11 | EQUIPRO | INT-EQUIPRO-03 | SOCIETE-FICTIVE-EQUIPRO | 266 | 365 387,27 | 45 616,22 | 411 003,49 | 411 005,49 |
| 2026 | 11 | EQUIPRO | INT-EQUIPRO-04 | SOCIETE-FICTIVE-EQUIPRO | 263 | 368 334,20 | 44 836,71 | 413 170,91 | 413 171,91 |
| 2026 | 11 | RETAIL | INT-RETAIL-01 | SOCIETE-FICTIVE-RETAIL | 388 | 553 482,49 | 62 728,80 | 616 211,29 | 616 211,29 |
| 2026 | 11 | RETAIL | INT-RETAIL-02 | SOCIETE-FICTIVE-RETAIL | 361 | 509 163,21 | 62 335,71 | 571 498,92 | 571 498,92 |
| 2026 | 11 | RETAIL | INT-RETAIL-03 | SOCIETE-FICTIVE-RETAIL | 371 | 564 880,38 | 63 735,11 | 628 615,49 | 628 618,49 |
| 2026 | 11 | RETAIL | INT-RETAIL-04 | SOCIETE-FICTIVE-RETAIL | 380 | 486 218,70 | 56 598,21 | 542 816,91 | 542 823,91 |
| 2026 | 11 | TRANSLOG | INT-TRANSLOG-01 | SOCIETE-FICTIVE-TRANSLOG | 298 | 440 833,67 | 53 481,19 | 494 314,86 | 494 316,86 |
| 2026 | 11 | TRANSLOG | INT-TRANSLOG-02 | SOCIETE-FICTIVE-TRANSLOG | 317 | 443 081,51 | 51 983,04 | 495 064,55 | 495 065,55 |
| 2026 | 11 | TRANSLOG | INT-TRANSLOG-03 | SOCIETE-FICTIVE-TRANSLOG | 313 | 443 317,69 | 55 929,82 | 499 247,51 | 499 251,51 |
| 2026 | 11 | TRANSLOG | INT-TRANSLOG-04 | SOCIETE-FICTIVE-TRANSLOG | 322 | 406 797,87 | 48 176,54 | 454 974,41 | 454 976,41 |

### 3.9 Audit des écarts TTC par application (Q11)

Q11 — factures dont `ttc_source_amount <> ttc_analytical_amount` :

| application_code | mismatched_invoice_count | ttc_gap_amount |
|---|---|---|
| DIGISERV | 9 | 9,00 |
| EQUIPRO | 7 | 7,00 |
| RETAIL | 10 | 10,00 |
| TRANSLOG | 9 | 9,00 |

## 4. Résultats du benchmark

### 4.1 Temps de réponse des requêtes B01–B06

Les valeurs sont des médianes de 5 répétitions après préchauffage, avec minimum et maximum
entre parenthèses, en millisecondes. `summary` désigne la variante de synthèse pour B01–B03
et le repli explicite détail (`summary_fallback`) pour B04–B06.

**Régime 5 000 factures**

| Requête | Accès | Lignes | Baseline (médiane, min–max ms) | Indexée (médiane, min–max ms) | Synthèse / repli (médiane, min–max ms) | Synthèse vs baseline |
|---|---|---|---|---|---|---|
| B01 | detail | 8 | 17,695 (11,948–21,115) | 11,741 (10,397–13,754) | 1,492 (1,150–1,771) | −91,6 % |
| B02 | detail | 1 | 6,079 (5,653–6,470) | 4,280 (4,127–4,758) | 0,592 (0,569–0,656) | −90,3 % |
| B03 | detail | 8 | 7,246 (7,039–9,221) | 8,432 (8,118–9,429) | 1,254 (1,035–1,787) | −82,7 % |
| B04 | detail | 12 | 8,959 (8,601–9,083) | 9,335 (9,216–9,838) | 11,671 (11,231–18,620) | +30,3 % |
| B05 | detail | 997 | 30,076 (27,805–36,047) | 32,842 (30,981–48,020) | 33,406 (29,322–43,823) | +11,1 % |
| B06 | detail | 16 | 11,399 (10,763–14,145) | 12,029 (11,504–14,219) | 10,683 (10,402–17,970) | −6,3 % |

**Régime 500 000 factures**

| Requête | Accès | Lignes | Baseline (médiane, min–max ms) | Indexée (médiane, min–max ms) | Synthèse / repli (médiane, min–max ms) | Synthèse vs baseline |
|---|---|---|---|---|---|---|
| B01 | detail | 16 | 97,266 (97,051–101,109) | 47,552 (47,481–48,655) | 1,498 (1,339–1,715) | −98,5 % |
| B02 | detail | 2 | 578,285 (475,095–713,007) | 207,186 (206,975–207,547) | 7,701 (5,982–9,892) | −98,7 % |
| B03 | detail | 8 | 540,029 (539,815–542,800) | 540,552 (540,153–543,123) | 9,981 (9,833–12,271) | −98,2 % |
| B04 | detail | 12 | 92,780 (92,462–93,197) | 94,976 (94,395–95,627) | 96,202 (94,899–96,420) | +3,7 % |
| B05 | detail | 997 | 121,184 (120,725–122,512) | 125,625 (125,373–126,079) | 126,774 (125,542–163,059) | +4,6 % |
| B06 | detail | 16 | 95,055 (94,709–95,622) | 101,632 (99,215–104,296) | 99,537 (99,003–99,620) | +4,7 % |

Observations mesurées :

- L'index couvrant C1 accélère nettement B01 (`17,695 → 11,741 ms` à 5 000 ;
  `97,266 → 47,552 ms` à 500 000) et B02 (`578,285 → 207,186 ms` à 500 000) quand le plan
  passe en *covering index scan/lookup*. B03 ne progresse pas à 500 000 : le plan reste un
  *index lookup* sur la clé étrangère service (`fk_fact_service_application`), ce qui illustre
  qu'un index n'est utile que si l'optimiseur le choisit.
- La synthèse sélective domine B01–B03 : à 500 000 factures, B01 passe de `97,266 ms` à
  `1,498 ms` (`−98,5 %`), B02 de `578,285 ms` à `7,701 ms` (`−98,7 %`), B03 de `540,029 ms`
  à `9,981 ms` (`−98,2 %`).
- Les replis B04–B06 ne bénéficient pas de `agg_invoice_date_service` (axes état, client,
  fournisseur absents) : à 500 000 factures, leurs médianes `summary` (`96,202`, `126,774`,
  `99,537 ms`) restent au niveau du détail indexé (`94,976`, `125,625`, `101,632 ms`) et ne
  doivent pas être présentés comme un gain de matérialisation.
- Précision de périmètre : B01 et les replis B04–B06 filtrent `calendar_year = 2026` ; les
  très faibles latences correspondantes ne valent que pour ce filtre. B02 et B03 agrègent
  toutes périodes (deux années dans le jeu 500 000) et restent néanmoins sous `10 ms` grâce
  à la synthèse.

### 4.2 Rafraîchissement FULL et INCREMENTAL

Après une insertion contrôlée et une correction contrôlée (déplacement de date/service),
l'état pré-rafraîchissement est restauré avant chaque variante : agrégats anciens et file
`agg_refresh_group` de 2 groupes sales. Les durées ci-dessous sont en millisecondes.

| Volume | FULL initial (ms) | INCREMENTAL médiane (min–max ms) | FULL médiane (min–max ms) | Groupes traités | FULL = INCR |
|---|---|---|---|---|---|
| 5 000 | 32,595 | 7,388 (4,937–7,624) | 26,539 (25,470–28,697) | 2 | oui |
| 500 000 | 292,716 | 3,823 (2,037–9,237) | 263,501 (248,397–269,613) | 2 | oui |

Le rafraîchissement initial `FULL` (240 groupes à 5 000 ; 3 152 groupes à 500 000) coûte
`32,595 ms` puis `292,716 ms`. Sur la modification contrôlée, l'incrémental ne traite que
2 groupes et reste très rapide (`7,388 ms` à 5 000 ; `3,823 ms` à 500 000), tandis que le
complet rescane tous les groupes (`26,539 ms` ; `263,501 ms`). Les vérifications
`verify_aggregates` sont cohérentes pour chaque variante (0 groupe incohérent) et les
instantanés logiques FULL/INCREMENTAL sont identiques (`results_equal=true`).

### 4.3 Espace de stockage mesuré (régimes 5 000 et 500 000 factures)

Les tailles sont des **allocations InnoDB approximatives** lues dans
`information_schema.TABLES`/`STATISTICS` après `ANALYZE TABLE` (pages de données et d'index,
pas une taille logique exacte). Le tableau couvre les deux régimes de volume : 5 000 et
500 000 factures.

| Volume | Stratégie | Données (o) | Index (o) | Total (o) | Total (Mo) | Synthèse agg |
|---|---|---|---|---|---|---|
| 5 000 | Baseline (sans index secondaire) | 2 228 224 | 1 884 160 | 4 112 384 | 4,11 | — |
| 5 000 | Indexée (C1 couvrant) | 2 228 224 | 1 982 464 | 4 210 688 | 4,21 | — |
| 5 000 | Indexée + synthèse sélective | 2 277 376 | 1 998 848 | 4 276 224 | 4,28 | 240 lignes / 65 536 o |
| 500 000 | Baseline (sans index secondaire) | 124 076 032 | 153 239 552 | 277 315 584 | 277,32 | — |
| 500 000 | Indexée (C1 couvrant) | 124 076 032 | 163 774 464 | 287 850 496 | 287,85 | — |
| 500 000 | Indexée + synthèse sélective | 124 043 264 | 163 774 464 | 287 817 728 | 287,82 | 3 152 lignes / 393 216 o |

**Régime 500 000 factures** : l'index couvrant ajoute environ `10,53 Mo` d'allocations
d'index (`277,32 → 287,85 Mo`, `+3,8 %`) ; la table de synthèse ne pèse que `393 216 o`
(`0,39 Mo`) pour 3 152 lignes. **Régime 5 000 factures** : la table de synthèse pèse
`65 536 o` (`0,07 Mo`) pour 240 lignes. Les faibles écarts d'allocation entre phases
`indexed` et `summarized` (arrondis de pages) ne changent pas l'ordre de grandeur.

## 5. Plans d'exécution représentatifs

Les extraits ci-dessous sont issus de `EXPLAIN ANALYZE` enregistré dans les preuves, pour le
volume 500 000 factures sauf mention contraire. Ils expliquent les gains et les replis.

### 5.1 B01 (mois × application × service), 500 000 factures

Baseline — parcours des dates 2026 puis recherche par clé étrangère sur le fait, agrégation
temporaire sur 66 399 lignes intermédiaires :

```text
-> Sort: d.calendar_month, a.application_code, s.service_name  (actual time=112..112 rows=16 loops=1)
    -> Table scan on <temporary> ...
        -> Aggregate using temporary table ...
            -> Nested loop inner join ... (actual time=0.115..72.5 rows=66399 loops=1)
                ...
                -> Filter: (d.calendar_year = 2026) ... rows=61 loops=1
                    -> Table scan on d ... rows=424 loops=1
                -> Index lookup on f using fk_fact_invoice_date (invoice_date_key=d.date_key)
                   (actual time=0.0576..0.747 rows=1089 loops=61)
```

Indexée — l'optimiseur choisit l'index couvrant `idx_fact_invoice_date_service_cover` et
pousse 488 recherches couvrantes de service :

```text
-> Sort: ... (actual time=51.3..51.3 rows=16 loops=1)
    ...
            -> Nested loop inner join ... (actual time=0.0379..12.4 rows=66399 loops=1)
                -> Inner hash join ... rows=488 loops=1
                    -> Filter: (d.calendar_year = 2026) ... rows=61 loops=1
                    -> Hash
                        -> Covering index scan on a using uq_application_code
                        -> Covering index lookup on s using uq_service_natural
                -> Covering index lookup on f using idx_fact_invoice_date_service_cover
                   (invoice_date_key=d.date_key, service_key=s.service_key)
                   (actual time=0.0023..0.0211 rows=136 loops=488)
```

Synthèse — seules 488 lignes de la table `agg_invoice_date_service` sont lues par la clé
primaire `(date_key, service_key)`, sans toucher `fact_invoice` :

```text
-> Sort: ... (actual time=1.21..1.21 rows=16 loops=1)
    ...
            -> Nested loop inner join ... (actual time=0.0563..0.601 rows=488 loops=1)
                ...
                -> Single-row index lookup on g using PRIMARY (date_key=d.date_key, service_key=s.service_key)
                   (cost=0.25 rows=1) (actual time=830e-6..854e-6 rows=1 loops=488)
```

À 5 000 factures, la même bascule est visible : B01 baseline termine en `11,2 ms` après
5 000 lignes et 60 recherches de date, la version indexée en `9,96 ms` avec 480 recherches
couvrantes, et la synthèse en `1,04 ms` sur 240 lignes agrégées.

### 5.2 B02 (totaux annuels) et B03 (application × service)

B02 à 500 000 : la baseline fait un `Nested loop inner join` de 500 000 lignes
(`actual time=0.116..346`), l'indexée un `Covering index lookup` sur 424 dates
(`0.00769..0.152` par date, total `79,5 ms` dans le plan), et la synthèse un simple
`Table scan on g` de 3 152 lignes (`actual time=0.124..1.43`) + lookup `dim_date`.

B03 à 500 000 : baseline et indexée partagent le même plan
`Index lookup on f using fk_fact_service_application` (8 services, 500 000 lignes,
`actual time=0.0545..36.6` par service) ; la synthèse lit `g` (3 152 lignes) et joint
`dim_service` puis `dim_application`, d'où `540,029 → 9,981 ms`.

### 5.3 Repli B05–B06 (clients et fournisseurs)

Sous `summary_fallback`, le plan reste celui du détail indexé : filtre `calendar_year=2026`
sur `dim_date` (61 dates), `Index lookup on f using idx_fact_invoice_date_service_cover
(invoice_date_key=d.date_key)` sur 66 399 lignes, puis jointure `dim_client` ou
`dim_supplier` et agrégation temporaire. Exemple B06 à 500 000 :

```text
-> Sort: a.application_code, su.supplier_code  (actual time=116..116 rows=16 loops=1)
    ...
            -> Nested loop inner join ... (actual time=0.116..79.3 rows=66399 loops=1)
                -> Filter: (d.calendar_year = 2026) ... rows=61 loops=1
                -> Index lookup on f using idx_fact_invoice_date_service_cover (invoice_date_key=d.date_key)
                   (actual time=0.0658..0.791 rows=1089 loops=61)
                -> Single-row index lookup on su using PRIMARY (supplier_key=f.supplier_key)
                   (actual time=221e-6..234e-6 rows=1 loops=66399)
```

C'est la justification explicite du repli : aucune table de synthèse ne couvre ces axes, et
les résultats restent exacts sans inventer de cuboïde.

## 6. Comparaison des stratégies et limites

| Stratégie | Temps de réponse mesuré (régime 500 000) | Stockage (allocations InnoDB approx. / estimations) | Rafraîchissement | Verdict |
|---|---|---|---|---|
| À la demande (baseline) | B01–B06 : `92,8–578,3 ms` | `277,32 Mo` (toutes tables, allocations approx.) | Aucun | Simple mais coûteux sur les agrégats annuels et applications |
| Indexation seule (C1) | B01 `47,6 ms`, B02 `207,2 ms`, B03 `540,6 ms`, replis `95,0–125,6 ms` | `287,85 Mo` (`+10,53 Mo`, `+3,8 %`) | Aucun (index maintenu par InnoDB) | Bon compromis pour B01/B02, insuffisant pour B02/B03 à fort volume |
| Pré-calcul sélectif (C1 + `agg_invoice_date_service`) | B01 `1,5 ms`, B02 `7,7 ms`, B03 `10,0 ms` ; replis `96,2–126,8 ms` | `287,82 Mo` (synthèse `0,39 Mo` pour 3 152 lignes) | `FULL` `263,5 ms` ; `INCR` `3,8 ms` (2 groupes) | **Recommandé** : gain majeur ciblé, coût minime, cohérence vérifiée |
| Pré-calcul intégral des 96 cuboïdes (estimations) | Non matérialisé/mesuré | Estimation `561,08 Mo` (données + index seuls), > 2× le stockage de base | Maintenance de 96 agrégats | Écarté : coût disproportionné, 84 cuboïdes dépendent d'axes à faible demande probable |

Limites du benchmark : les tailles InnoDB sont des allocations de pages approximatives ; les
mesures viennent d'une seule machine Linux avec Docker local et MySQL 8.4, sans charge
concurrente contrôlée. Le jeu 500 000 est synthétique (réplication proportionnelle du jeu
initial, dates décalées) : il ne permet pas de conclure à des tendances métier réelles. Les
requêtes B04–B06 sont volontairement des replis détail ; leur coût devra être réévalué si ces
axes deviennent fréquents.

## 7. Recommandation au commanditaire

1. **Conserver le schéma en étoile au grain facture** (`sql/01_warehouse.sql`) et la mesure
   TTC analytique `net_amount + vat_amount` pour le pilotage ; garder `ttc_source_amount` en
   audit des 35 écarts.
2. **Déployer l'index couvrant C1** (`sql/03_indexes.sql`) et **la synthèse sélective jour ×
   service** (`sql/04_aggregates.sql`, `agg_invoice_date_service`), qui couvrent les besoins
   de pilotage par jour/mois/année, application et service pour un surcoût mesuré inférieur à
   5 % du stockage à 500 000 factures.
3. **Marquer les groupes sales dans la transaction d'écriture, puis rafraîchir dans une
   transaction distincte sérialisée** : lors d'un lot ou d'une correction contrôlée, le
   marquage dans `agg_refresh_group` est couplé dans la **même transaction** que l'écriture
   de la facture et de sa trace (`load`/`correct`). Après le commit de cette écriture, lancer
   explicitement `incremental` dans une **transaction de rafraîchissement séparée**,
   sérialisée par le même verrou consultatif que les écritures ; prévoir un `FULL --verify`
   de contrôle périodique (par exemple quotidien ou après chargement massif). Ne pas créer de
   trigger ni d'EVENT : la maîtrise du moment et l'absence de double comptage sont ainsi
   garanties ; le `FULL` reste le filet de sécurité.
4. **Garder le repli détail** pour état brut, client et fournisseur (B04–B06). Si les
   fréquences réelles montrent que ces axes dominent, évaluer par mesure un petit cuboïde
   ciblé (par exemple mois × application × état, estimé à `14 352 o` / 156 groupes, ou mois ×
   application × fournisseur, `19 136 o` / 208 groupes à 500 000) avant toute généralisation.
   Ne pas pré-calculer les 96 cuboïdes.
5. **Ne pas partitionner `fact_invoice` dans cette phase** : le gain n'est pas démontré à
   500 000 factures et le partitionnement entrerait en conflit avec les clés étrangères et
   l'unicité `(application_key, invoice_number)` actuelle. La dénormalisation reste limitée
   aux colonnes additives de la synthèse et à l'index couvrant ; dupliquer des attributs de
   dimensions dans le fait élargirait les lignes et compliquerait les évolutions SCD.

## 8. Treillis d'agrégats et matérialisation sélective

### 8.1 Topologie, couverture et cardinalités des 96 cuboïdes

Le treillis est le produit de deux chaînes hiérarchiques et de trois axes binaires
indépendants :

```text
Temps     : All ── Year ── Month ── Day        (4 niveaux)
Activité  : All ── Application ── Service       (3 niveaux)
Binaires  : État {absent, présent} × Client {absent, présent} × Fournisseur {absent, présent}

Nombre de cuboïdes = 4 × 3 × 2 × 2 × 2 = 96
```

La **relation d'accessibilité (coarsening)** est : un cuboïde `A` peut être dérivé d'un
cuboïde `B` (plus fin) si `A` est au moins aussi grossier que `B` sur la chaîne temps, au
moins aussi grossier sur la chaîne activité, et si l'ensemble des axes binaires présents
dans `A` est inclus dans celui de `B`. Le passage de `B` vers `A` s'effectue par `SUM` des
compteurs et des mesures additives (par exemple `SUM(invoice_count)`, `SUM(net_amount)`), et
non par une moyenne de moyennes. La **couverture immédiate** est plus stricte : `A` couvre
immédiatement `B` si l'on ne descend/remonte que d'**un seul pas sur une seule chaîne**
(par exemple `Month → Year` ou `Service → Application`), ou si l'on ajoute/retire **un seul
axe binaire**, sans cuboïde intermédiaire. Le cuboïde matérialisé `T3_A2_S0_C0_U0` (jour ×
service, sans axe binaire) est le plus fin des 12 cuboïdes sans axe binaire : il couvre (au
sens d'accessibilité) exactement les **12** cuboïdes `temps × activité` sans
état/client/fournisseur (dont lui-même). Les **84** autres cuboïdes comportent au moins un
axe binaire et ne peuvent pas être dérivés de cette synthèse ; ils restent en repli détail
ou nécessiteraient un cuboïde dédié. Le décompte `2^5 = 32` ne s'appliquerait qu'à une
lecture aplatie à un seul niveau par axe et ne représente pas ce treillis hiérarchique.

Les cardinalités exactes des 96 cuboïdes sont comptées sans matérialisation sur les deux
volumes et publiées intégralement dans `docs/benchmark-results.csv` (`record_type=trellis`,
colonnes `volume`, `trellis_id`, `group_count`, `estimated_*`). Vue d'ensemble :

| Volume | Somme des groupes (96 cuboïdes) | Min | Médiane | Max | Estimation totale (octets) | Estimation totale (Mo) |
|---|---|---|---|---|---|---|
| 5 000 | 170 552 | 1 | 997 | 4 984 | 16 754 790 | 16,75 |
| 500 000 | 5 565 769 | 1 | 3 259 | 485 445 | 561 082 354 | 561,08 |

Les 12 cuboïdes sans axe binaire (tous dérivables de la synthèse) :

| ID | Temps | Activité | Groupes 5 000 | Groupes 500 000 | Estimation 500 000 (octets) | Dérivable |
|---|---|---|---|---|---|---|
| T0_A0_S0_C0_U0 | all | all | 1 | 1 | 78 | oui |
| T0_A1_S0_C0_U0 | all | application | 4 | 4 | 328 | oui |
| T0_A2_S0_C0_U0 | all | service | 8 | 8 | 656 | oui |
| T1_A0_S0_C0_U0 | year | all | 1 | 2 | 164 | oui |
| T1_A1_S0_C0_U0 | year | application | 4 | 8 | 688 | oui |
| T1_A2_S0_C0_U0 | year | service | 8 | 16 | 1 376 | oui |
| T2_A0_S0_C0_U0 | month | all | 1 | 13 | 1 092 | oui |
| T2_A1_S0_C0_U0 | month | application | 4 | 52 | 4 576 | oui |
| T2_A2_S0_C0_U0 | month | service | 8 | 104 | 9 152 | oui |
| T3_A0_S0_C0_U0 | day | all | 30 | 394 | 33 884 | oui |
| T3_A1_S0_C0_U0 | day | application | 120 | 1 576 | 141 840 | oui |
| T3_A2_S0_C0_U0 | day | service | 240 | 3 152 | 283 680 | oui |

Sur 5 000 factures, les cardinalités maximales viennent des cuboïdes `jour × service × état
× client × fournisseur` (4 984 groupes, estimation `528 304 o`) ; sur 500 000, le plus gros
atteint 485 445 groupes (`51 457 170 o`). Les lignes
`trellis` du CSV fournissent le détail exact des 96 cuboïdes pour les deux volumes, sans
invention de fréquence d'usage.

### 8.2 Hypothèses de taille et confrontation aux mesures

Hypothèses explicites du calcul (`invoflow/benchmark.py`, section treillis) :

- mesures par ligne : `BIGINT` 8 o + 4 × `DECIMAL(24,2)` ≈ 11 o = **52 o** ;
- surcoût de ligne : **13 o** ; surcoût d'entrée d'index secondaire : **13 o** ;
- clés : jour 4 o, mois 3 o (année 2 + mois 1), année 2 o, application 2 o, service 2 o,
  état 2 o, client 4 o, fournisseur 2 o ;
- données estimées = `group_count × (key_bytes + 52 + 13)` ; index estimé =
  `group_count × (key_bytes + 13)` ; total = somme des deux.

Confrontation au seul cuboïde réellement matérialisé (`T3_A2_S0_C0_U0`) :

- 5 000 factures : 240 groupes observés = 240 lignes mesurées ; estimation `21 600 o`,
  allocation InnoDB mesurée `65 536 o` (données `49 152 o` + index `16 384 o`) ;
- 500 000 factures : 3 152 groupes observés = 3 152 lignes mesurées ; estimation
  `283 680 o`, allocation mesurée `393 216 o` (données `327 680 o` + index `65 536 o`).

L'écart (facteur ≈ 1,4 à 3,0) s'explique par les pages InnoDB et les arrondis d'allocation ;
l'ordre de grandeur et la cardinalité exacte sont confirmés. Les estimations des 96 cuboïdes
servent donc à comparer les ordres de grandeur, pas à remplacer une mesure. Le coût complet
estimé (données + index) est `16 754 790 o` (`16,75 Mo`) à 5 000 factures et
`561 082 354 o` (`561,08 Mo`) à 500 000.

### 8.3 Sélection pondérée par fréquences hypothétiques et budget

Aucune fréquence réelle de requêtes n'est fournie : les pondérations ci-dessous sont des
**hypothèses de travail explicitement fictives**, destinées à illustrer la méthode de
sélection, pas des mesures de trafic. La latence pondérée est la moyenne arithmétique des
médianes mesurées (B01–B06) avec ces poids.

| Scénario hypothétique | Requêtes dominantes | Poids |
|---|---|---|
| W1 — pilotage période/application/service | B01 40 %, B02 20 %, B03 20 %, B04 10 %, B05 5 %, B06 5 % | 80 % couvert par la synthèse |
| W2 — analytique tiers | B04 20 %, B05 50 %, B06 10 %, B01 10 %, B02 5 %, B03 5 % | 80 % en repli détail |

| Scénario | Volume | Baseline (ms) | Indexée (ms) | Synthèse (ms) | Gain synthèse vs baseline |
|---|---|---|---|---|---|
| W1 — pilotage période/application/service | 5 000 | 12,713 | 10,416 | 4,338 | −65,9 % |
| W1 — pilotage période/application/service | 500 000 | 282,659 | 189,429 | 25,071 | −91,1 % |
| W2 — analytique tiers (client/état/fournisseur) | 5 000 | 20,405 | 21,301 | 20,347 | −0,3 % |
| W2 — analytique tiers (client/état/fournisseur) | 500 000 | 154,296 | 134,113 | 93,615 | −39,3 % |

Avec un budget de stockage de **+5 % par rapport à la baseline** en régime 500 000 factures,
calculé sur les allocations InnoDB approximatives (soit environ `+13,87 Mo` au-delà de
`277,32 Mo`), l'index couvrant et la synthèse sélective tiennent dans le budget
(`+10,50 Mo`, `+3,8 %`). Le pré-calcul intégral estimé à `561,08 Mo`
de cuboïdes seuls (plus du double de la baseline) le dépasse largement et est exclu. Sous W1,
la sélection C1 + `agg_invoice_date_service` capte l'essentiel du gain ; sous W2, elle ne
réduit que la part B01–B03 et il faut soit accepter le repli détail, soit évaluer par mesure
un cuboïde supplémentaire ciblé. Les estimations de coût des candidats à 500 000 factures
sont :

| Candidat (non matérialisé) | ID | Groupes | Données est. (o) | Index est. (o) | Total est. (o) | Total (Mo) |
|---|---|---|---|---|---|---|
| mois × application × état | T2_A1_S1_C0_U0 | 156 | 11 232 | 3 120 | 14 352 | 0,01 |
| mois × application × fournisseur | T2_A1_S0_C0_U1 | 208 | 14 976 | 4 160 | 19 136 | 0,02 |
| mois × application × client | T2_A1_S0_C1_U0 | 12 961 | 959 114 | 285 142 | 1 244 256 | 1,24 |
| jour × application × état | T3_A1_S1_C0_U0 | 4 728 | 345 144 | 99 288 | 444 432 | 0,44 |
| jour × application × client | T3_A1_S0_C1_U0 | 274 701 | 20 602 575 | 6 318 123 | 26 920 698 | 26,92 |

Ces candidats sont des pistes d'expérimentation (notamment état et fournisseur, très peu
coûteux) ; aucune latence ne leur est attribuée avant mesure réelle. Le choix final doit
rester guidé par les fréquences observées et un budget de stockage/maintenance explicite,
pas par une couverture exhaustive du treillis.

### 8.4 Repli B04–B06, partitionnement et dénormalisation

- **Repli** : B04 (état), B05 (client) et B06 (fournisseur) portent sur des axes absents de
  `agg_invoice_date_service` ; leurs variantes `summary_fallback` sont volontairement
  identiques aux requêtes brutes sur `fact_invoice`. Les mesures le confirment (pas de gain
  de synthèse), et les résultats restent exacts.
- **Partitionnement** : non implémenté et non mesuré dans cette campagne. À 500 000 factures,
  les requêtes B01–B03 restent sous la seconde en baseline et la synthèse les ramène sous
  `10 ms` ; un partitionnement de `fact_invoice` imposerait en outre de revoir les clés
  étrangères et l'unicité `(application_key, invoice_number)` (MySQL exige que toute clé
  unique inclue la colonne de partitionnement et ne supporte pas les clés étrangères sur une
  table partitionnée). À réévaluer seulement si le volume ou la rétention l'exigent, avec un
  prototype séparé.
- **Dénormalisation** : la seule dénormalisation retenue est contrôlée et additive
  (`agg_invoice_date_service` + index couvrant C1). Dupliquer dans `fact_invoice` des
  attributs de dimensions (libellés, année/mois) n'est pas justifié par les mesures et
  fragiliserait la cohérence des dimensions SCD.

## 9. Bibliographie

- Référentiel fourni : *Format sémantique B2B e-invoicing, flux 1 et 2, v1.0*, onglet
  `Factur-X FR CII D16B EXTENDED`, `Cours/annexes/01_referentiel_FacturX.xlsx`.
- M. El Malki, *Modélisation NoSQL des entrepôts de données multidimensionnelles massives*,
  thèse de doctorat, Université Toulouse - Jean Jaurès, 2016,
  <https://theses.hal.science/tel-02057102>.
- M. Chevalier, M. El Malki, A. Kopliku, O. Teste et R. Tournier, *Entrepôts de données
  multidimensionnelles NoSQL*, EDA 2015, RNTI-B-11, p. 161–176,
  <https://editions-rnti.fr/render_pdf.php?p=1002133>.
- M. Chevalier, M. El Malki, A. Kopliku, O. Teste et R. Tournier, *Implementing
  Multidimensional Data Warehouses into NoSQL*, ICEIS 2015, p. 172–183,
  <https://doi.org/10.5220/0005379801720183>.
- M. Chevalier, M. El Malki, A. Kopliku, O. Teste et R. Tournier, *Document-oriented Models
  for Data Warehouses*, ICEIS 2016, p. 142–149,
  <https://doi.org/10.5220/0005830801420149>.
- M. El Malki, A. Kopliku, E. Sabir et O. Teste, *Benchmarking Big Data OLAP NoSQL
  Databases*, UNet 2018, LNCS 11277, p. 82–94,
  <https://doi.org/10.1007/978-3-030-02849-7_8>.
- Oracle, *MySQL 8.4 Reference Manual* — sections « Partitioning », « InnoDB », « EXPLAIN
  ANALYZE » et « Information Schema TABLES/STATISTICS »,
  <https://dev.mysql.com/doc/refman/8.4/en/>.
- OpenBSD, *ssh(1) — OpenSSH SSH client* (redirection locale `-L`),
  <https://man.openbsd.org/ssh.1>.
- Tailscale, documentation officielle (réseau privé et SSH),
  <https://tailscale.com/kb/>.
