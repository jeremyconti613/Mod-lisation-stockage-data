# INVOFLOW — stockage et modélisation multidimensionnelle des factures

Entrepôt de données MySQL 8.4 pour les 5 000 factures fictives des quatre applications
(RETAIL, TRANSLOG, DIGISERV, EQUIPRO). Le dépôt contient le modèle en étoile, le loader
transactionnel, les requêtes OLAP, l'index couvrant, la synthèse sélective, le
rafraîchissement incrémental/complet, le tableau de bord Streamlit et le benchmark
reproductible.

## Documentation

- [`docs/model.md`](docs/model.md) — contrat métier, modèle en étoile, qualité, ETL,
  SCD, rafraîchissement et limites.
- [`docs/analysis.md`](docs/analysis.md) — résultats OLAP Q01–Q11, étude des 96 cuboïdes,
  benchmark 5 000 / 500 000 factures, plans représentatifs, recommandation et bibliographie.
- [`docs/benchmark-results.csv`](docs/benchmark-results.csv) — données mesurées lisibles et
  reproductibles (temps, espace, rafraîchissement, 96 cuboïdes × 2 volumes).
- [`docs/sharing.md`](docs/sharing.md) — comptes séparés, tunnel SSH/Tailscale vers MySQL
  sur loopback, lancement Streamlit local et vérification à deux.
- [`docs/teacher-access.md`](docs/teacher-access.md) — guide complémentaire d'accès pour
  l'enseignant (document à venir dans une tâche ultérieure).

## Prérequis

- Python 3.11+ (testé avec Python 3.14) et les dépendances de `requirements.txt`.
- Docker avec Compose (image `mysql:8.4`), ou un MySQL 8.4 local accessible en loopback.
- Pour le benchmark : moteur Docker local via `/var/run/docker.sock` et image `mysql:8.4`
  déjà présente (aucun téléchargement réseau).

## Installation locale

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
test -e .env || cp .env.example .env
chmod 600 .env
```

Si `.env` existe déjà, ne pas l'écraser : l'éditer prudemment pour y renseigner les
secrets avec un éditeur, sans les passer en argument de commande. `.env` n'est jamais
commité (voir `.gitignore`). Pour isoler une instance de test, utiliser un autre
`COMPOSE_PROJECT_NAME`, un autre port et une base `invoflow_verify_<suffixe>`.

## Démarrage local de MySQL

```bash
docker compose up -d --wait
```

Le port est publié uniquement sur la boucle locale (`127.0.0.1:${MYSQL_PORT:-3306}`).
Vérifier l'état avec `docker compose ps` puis appliquer le schéma :

```bash
python -m invoflow.load prepare-db
python -m invoflow.load import --source all
```

Options utiles du loader : `python -m invoflow.load profile --source all` (normalisation sans
base), `python -m invoflow.load import --source retail --path <fichier>` (source isolée) et
`--json` pour une sortie structurée. Un rejeu identique est tracé `DUPLICATE` sans modifier
les faits.

## Index, synthèse et rafraîchissement

```bash
python -m invoflow.load prepare-db --ddl sql/03_indexes.sql
python -m invoflow.refresh apply-ddl
python -m invoflow.refresh full --verify
```

Le rafraîchissement incrémental traite uniquement les groupes marqués dans
`agg_refresh_group` ; le complet recalcule tous les groupes :

```bash
python -m invoflow.refresh incremental --verify
python -m invoflow.refresh full --verify
```

Les corrections contrôlées passent par :

```bash
python -m invoflow.refresh correct --application RETAIL \
  --invoice-number <numero> --new-date 20261115 --new-service Magasins
```

**Avertissement** : la sous-commande `python -m invoflow.refresh delete` est **destructive**
(suppression contrôlée d'une facture et marquage de son groupe). Elle est volontairement
tenue hors des commandes par défaut : ne l'utiliser qu'après validation et sauvegarde
adaptées, jamais sur une base partagée sans accord.

## Tableau de bord Streamlit

Chaque membre du binôme lance Streamlit **localement** sur sa propre machine ; seul MySQL
est joint via le tunnel décrit dans [`docs/sharing.md`](docs/sharing.md). Le port 8501 reste
sur `127.0.0.1` et n'est jamais exposé.

```bash
streamlit run app.py --server.address 127.0.0.1 --server.port 8501
```

Ouvrir ensuite `http://127.0.0.1:8501`. Le tableau de bord lit un instantané cohérent en
lecture seule et affiche le TTC analytique (`net_amount + vat_amount`), les états bruts par
application et les audits des écarts TTC/clients manquants. Les comptes et le tunnel sont
documentés dans `docs/sharing.md`.

## Tests

`python -m pytest -q` exécute les tests disponibles sans MySQL lorsque les variables
`INVOFLOW_TEST_MYSQL_*` ne sont pas configurées ; si elles le sont, il exécute aussi les
tests MySQL réels. Ce n'est pas une commande de catalogue ou de benchmark.

```bash
python -m pytest -q
```

Résultat observé dans cet environnement sans base configurée : `52 passed, 1 skipped` (le
module `tests/test_mysql.py` est ignoré faute de variables `INVOFLOW_TEST_MYSQL_*`).

Décomptes de référence : `python -m pytest -q tests/test_mysql.py` seul compte **11 tests**
(configuration MySQL requise) ; la suite complète `python -m pytest -q` configurée avec
MySQL compte **63 tests**. La campagne de vérification MySQL de référence a exécuté 63 tests
avec succès sur une base neuve marquée. Ces tests MySQL exigent une base **jetable et
neuve** préparée en dehors de pytest, avec un marqueur de propriété aléatoire
(`INVOFLOW_TEST_MYSQL_TOKEN`) et des comptes dédiés. La procédure complète, sûre et sans
secret sur la ligne de commande, est décrite dans l'en-tête de `tests/test_mysql.py`. Ne
jamais viser la base `invoflow` de travail ni un compte `root` comme compte écrivain.

## Benchmark reproductible

Le benchmark crée sa propre instance MySQL locale éphémère, ignore les contextes Docker
distants, ne lit pas `.env` et n'écrase pas un fichier de preuves existant :

```bash
python -m invoflow.benchmark --local --sizes 5000 500000 --repeats 5 \
  --output /tmp/invoflow-benchmark-rejeu/evidence.json --json
```

Le chemin `/tmp/invoflow-benchmark-rejeu/evidence.json` est un **placeholder de nouveau
chemin** : le remplacer par un chemin inexistant distinct des preuves déjà produites. Les
preuves brutes de la campagne livrée sont conservées hors du projet à
`/tmp/invoflow-benchmark-delivery-20261217/evidence.json` ; la synthèse et les tableaux
publiables sont dans `docs/analysis.md` et `docs/benchmark-results.csv`.

## Limites et périmètre

- Les jeux de 5 000 et 500 000 factures sont fictifs/synthétiques : ils mesurent la
  structure et l'effet du volume, pas une activité économique réelle.
- Aucun déploiement, accès externe, changement de droits réel ou invitation n'est effectué
  par le dépôt.
- Les tailles InnoDB du benchmark sont des allocations de pages approximatives, pas des
  tailles logiques exactes.
- Les encaissements ne sont pas modélisés faute de données source ; les montants sont des
  montants facturés en EUR.
