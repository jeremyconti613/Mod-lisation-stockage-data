# INVOFLOW — partage avec le binôme et vérification à deux

Ce guide documente le partage entre les deux membres du binôme et le déploiement local
commun : chacun lance **Streamlit sur sa propre machine**, tandis que **seul MySQL** est
joint par un tunnel SSH au travers de **Tailscale**, réseau privé retenu, vers l'instance
MySQL du serveur Linux, laquelle n'écoute que sur la boucle locale.

**Portée documentaire** : ce document est une procédure, pas une action réalisée. Aucune
invitation Tailscale, configuration SSH/Tailscale, création réelle de compte, modification
de droits ou déploiement n'a été effectué ni approuvé dans le cadre de cette tâche ; toute
invitation ou configuration réelle suppose un accord ultérieur explicite. Le binôme reçoit
uniquement un accès MySQL en lecture à travers le tunnel, **sans accès shell ni
administrateur au serveur**. L'accès spécifique de l'enseignant est traité dans le guide
complémentaire [`docs/teacher-access.md`](teacher-access.md), à venir dans une tâche
ultérieure.

## 1. Architecture de partage

```text
Poste du binôme (client)                       Serveur Linux (maison)
┌────────────────────────────────┐  SSH via     ┌──────────────────────────────────┐
│ Streamlit 127.0.0.1:8501       │  Tailscale   │ sshd                             │
│ .env → 127.0.0.1:13306         │ ───────────▶ │ destination : 127.0.0.1:3306     │
│ client SSH : écoute 13306      │   (tunnel)   │ Docker Compose MySQL 8.4         │
│ (boucle locale du poste seul)  │              │ publication 127.0.0.1:3306       │
└────────────────────────────────┘              └──────────────────────────────────┘
```

- Le port `13306` n'existe **que sur le poste client** : c'est l'écoute locale du client
  SSH. Le serveur `sshd` transmet directement vers `127.0.0.1:3306` sur le serveur, sans
  écoute intermédiaire `13306` côté serveur.
- **Aucun port MySQL ni Streamlit n'est exposé au réseau** : Compose publie MySQL sur
  `127.0.0.1:${MYSQL_PORT:-3306}:3306` et Streamlit écoute sur `127.0.0.1:8501`.
- Tailscale est la voie privée convenue pour joindre le serveur en SSH ; MySQL reste sur
  loopback côté serveur et le tunnel est limité à `127.0.0.1:13306` côté client.
- Les deux membres utilisent des **comptes distincts** et ne partagent jamais le compte
  écrivain ni un mot de passe dans le chat, un ticket, un historique de commande ou une
  capture d'écran.

## 2. Comptes séparés

| Rôle | Compte | Portée | Usage |
|---|---|---|---|
| Écrivain / exploitation | compte `MYSQL_USER` de `.env` (par défaut `invoflow`) | DDL, chargement, rafraîchissement sur `invoflow` | Réservé au propriétaire du serveur ; jamais partagé avec le binôme |
| Lecture binôme / tableau de bord | compte dédié, par exemple `invoflow_ro_<binome>` | `SELECT` uniquement sur `invoflow.*` | Utilisé dans le `.env` local du poste binôme à travers le tunnel |
| Test MySQL jetable | compte écrivain dédié non `root` de la base `invoflow_verify_<suffixe>` | base jetable uniquement | Créé avec l'instance de test, jamais utilisé sur `invoflow` |
| Administrateur local | `root` MySQL de l'instance | instance locale | Réservé à la création du compte lecteur et au seul test `test_read_only_account_can_read_but_never_write` |

### 2.1 Créer le compte lecteur (côté propriétaire du serveur, après approbation)

Ne jamais saisir le mot de passe en argument de commande (`mysql -p<secret>`,
`MYSQL_PASSWORD=...` visible, etc.). Ouvrir une session interactive avec l'historique du
client MySQL désactivé, afin qu'aucun secret saisi dans `CREATE USER` ne soit écrit dans
l'historique :

```bash
docker compose exec -e MYSQL_HISTFILE=/dev/null mysql mysql -u root -p
```

Dans la session MySQL, générer le secret par MySQL et le copier immédiatement dans un
gestionnaire de mots de passe (le mot de passe généré est affiché dans le résultat de
`CREATE USER`, pas dans la ligne de commande) :

```sql
CREATE USER 'invoflow_ro_binome'@'%' IDENTIFIED BY RANDOM PASSWORD;
GRANT SELECT ON invoflow.* TO 'invoflow_ro_binome'@'%';
SHOW GRANTS FOR 'invoflow_ro_binome'@'%';
```

Si un mot de passe généré localement est préféré, le conserver dans le gestionnaire de
mots de passe puis le saisir dans la session MySQL dont l'historique est désactivé
(`MYSQL_HISTFILE=/dev/null`) ; ne jamais le placer en argument de commande ni dans un
fichier versionné.

`'%'` est acceptable ici uniquement parce que MySQL n'est publié que sur la boucle locale du
serveur et que le compte ne possède que `SELECT`. Vérifier que `SHOW GRANTS` ne contient ni
`INSERT`, ni `UPDATE`, ni `DELETE`, ni `DDL`. Ne pas accorder de privilèges globaux ni
administratifs au binôme. Le compte lecteur peut être supprimé ou son secret renouvelé par
le propriétaire à tout moment.

Le `.env` du poste binôme reste local, ignoré par Git et protégé. Ne pas écraser un `.env`
existant :

```bash
test -e .env || cp .env.example .env
chmod 600 .env
```

Contenu attendu pour le binôme (aucune valeur réelle dans ce guide) :

```dotenv
MYSQL_HOST=127.0.0.1
MYSQL_PORT=13306
MYSQL_DATABASE=invoflow
MYSQL_USER=invoflow_ro_binome
MYSQL_PASSWORD=<secret_recu_par_canal_prive>
```

Le port `13306` est le port local du tunnel sur le poste client, pas le port MySQL du
serveur.

## 3. Tunnel SSH / Tailscale vers MySQL sur loopback

### 3.1 Côté serveur

1. Le service MySQL tourne et son port est lié à la boucle locale uniquement :

   ```bash
   docker compose up -d --wait
   docker compose ps
   ss -ltnp | grep ':3306'
   ```

   On doit voir `127.0.0.1:3306` (ou le port défini dans `.env`), jamais `0.0.0.0:3306` ni
   `[::]:3306`. Aucun port `13306` ne doit exister côté serveur. Ne pas modifier
   `compose.yaml` pour exposer MySQL autrement.

2. Tailscale est la voie privée retenue : il doit être connecté sur le serveur et sur le
   poste du binôme. Vérifier les noms MagicDNS avec `tailscale status` de chaque côté, et
   s'assurer que le serveur SSH local (OpenSSH) est actif pour le compte SSH du binôme.

### 3.2 Côté poste binôme

Lancer le tunnel dans un terminal dédié (le garder ouvert pendant la session Streamlit) :

```bash
ssh -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 \
  -L 127.0.0.1:13306:127.0.0.1:3306 <utilisateur_ssh>@<serveur-tailscale>
```

- `-L 127.0.0.1:13306:127.0.0.1:3306` fait écouter le port `13306` **uniquement sur la
  boucle locale du poste client** ; le client SSH transmet via Tailscale jusqu'au `sshd` du
  serveur, qui ouvre la connexion vers `127.0.0.1:3306` du serveur (MySQL publié par
  Compose sur loopback).
- Ne jamais ajouter `-g`, `GatewayPorts yes` ou une écoute `0.0.0.0` : le tunnel ne doit pas
  être visible par le réseau local du poste.
- Le serveur est joint par son nom Tailscale (`<serveur-tailscale>`) ; aucune alternative
  réseau local (LAN) n'est prévue par ce guide.
- Vérifier l'écoute locale dans un autre terminal :

  ```bash
  ss -ltn | grep ':13306'
  ```

  Résultat attendu : `127.0.0.1:13306`. Toute autre adresse (`0.0.0.0`, `*`) impose d'arrêter
  le tunnel et de vérifier l'option `-L` et la configuration SSH.

### 3.3 Vérifier la connexion MySQL à travers le tunnel

Le client `mysql` ou l'application Python demande le mot de passe de façon interactive ;
ne pas le mettre dans la commande :

```bash
mysql --protocol=TCP -h 127.0.0.1 -P 13306 -u invoflow_ro_binome -p invoflow \
  -e "SELECT COUNT(*) AS factures FROM fact_invoice; SHOW GRANTS FOR CURRENT_USER;"
```

Résultat attendu sur le jeu initial : `factures = 5000`, et des privilèges limités à
`SELECT` sur `invoflow.*`. Sur une base nouvellement chargée sans index/agrégats, la table
`fact_invoice` existe dès le chargement ; sur une base vide, vérifier d'abord le chargement
décrit dans le `README.md`.

Ne pas tester l'interdiction d'écriture sur la base partagée `invoflow` (une erreur de
configuration pourrait modifier des données). Le refus d'écriture est couvert par le test
MySQL dédié sur une base jetable (`test_read_only_account_can_read_but_never_write`), ou se
vérifie par `SHOW GRANTS` qui ne doit contenir que `SELECT`.

## 4. Lancement local de Streamlit

Sur le poste binôme, avec le tunnel actif et le `.env` local rempli :

```bash
streamlit run app.py --server.address 127.0.0.1 --server.port 8501
```

Ouvrir `http://127.0.0.1:8501` dans le navigateur local. Streamlit reste sur la boucle locale
du poste : il n'est ni exposé sur le LAN ni partagé par tunnel. Le tableau de bord ouvre un
instantané cohérent en lecture seule (`START TRANSACTION WITH CONSISTENT SNAPSHOT, READ
ONLY`), affiche le TTC analytique et signale les écarts TTC/clients manquants dans l'audit.
Arrêter Streamlit avec `Ctrl-C`, puis le tunnel avec `Ctrl-C` dans son terminal.

### 4.1 Client graphique DBeaver (optionnel)

Pour explorer la base en lecture, DBeaver peut se connecter au **même tunnel local** :
hôte `127.0.0.1`, port `13306`, base `invoflow`, utilisateur `invoflow_ro_binome`, mot de
passe saisi dans le gestionnaire de secrets de DBeaver (jamais dans une URL, un script ou
une ligne de commande). Ne pas configurer de tunnel SSH interne à DBeaver : le tunnel
externe de la section 3 suffit et garde le port `13306` sur la boucle locale. Pour l'accès
de l'enseignant, se référer au guide complémentaire
[`docs/teacher-access.md`](teacher-access.md) (à venir).

## 5. Procédure de vérification à deux

Cette procédure vérifie la reproductibilité sans modifier la base de travail. Les secrets
ne sont jamais affichés ni transmis par commande ; chaque membre note la date, la révision
Git (`git rev-parse --short HEAD`), les commandes et les résultats observés.

### 5.1 Rôle propriétaire du serveur

1. Vérifier l'état du service et l'écoute strictement limitée à la boucle locale (`docker
   compose ps`, `ss -ltnp | grep ':3306'`), ainsi que le compte lecteur (`SHOW GRANTS`).
2. Exécuter la suite sans variables MySQL configurées : `python -m pytest -q` → attendu
   `52 passed, 1 skipped` (le module `tests/test_mysql.py` est alors ignoré).
3. Pour la suite MySQL réelle, préparer une **base jetable neuve** avec un marqueur de
   propriété aléatoire **en dehors de pytest**, exactement comme décrit dans l'en-tête de
   `tests/test_mysql.py` : projet Compose unique, port dédié, base `invoflow_verify_<suffixe>`,
   compte écrivain dédié non `root`, table `invoflow_test_marker` contenant
   `INVOFLOW_TEST_MYSQL_TOKEN`. Avec les variables `INVOFLOW_TEST_MYSQL_*` positionnées
   dans l'environnement (fichier local protégé ou gestionnaire de secrets) :
   - `python -m pytest -q tests/test_mysql.py` seul correspond à **11 tests** ;
   - `python -m pytest -q` complet configuré avec MySQL correspond à **63 tests**.
   La campagne de vérification MySQL de référence a exécuté **63 tests avec succès** sur
   base neuve marquée. Ne jamais réutiliser cette base pour une autre exécution (le fixture
   refuse une base déjà peuplée) et ne jamais viser `invoflow`.
4. Nettoyer uniquement l'instance de test jetable à la fin ; ne pas lancer `down -v` sur
   l'instance de travail (cela supprimerait son volume).

### 5.2 Rôle binôme sur son poste

1. Démarrer le tunnel de la section 3, vérifier `127.0.0.1:13306` sur le poste client et
   l'absence de `13306` côté serveur, puis la connexion MySQL en lecture (`factures = 5000`)
   et les privilèges `SELECT` uniquement.
2. Lancer Streamlit localement et vérifier les indicateurs du jeu initial :
   - volume facturé : `5 000` factures ;
   - montant HT : `6 962 684,21 €` ; TVA : `831 261,64 €` ;
   - TTC analytique : `7 793 945,85 €` (ne pas utiliser le TTC source pour le pilotage) ;
   - audit : `35` factures avec écart TTC source, pour `35,00 €` cumulés ;
   - `24` factures avec client manquant rattaché au membre inconnu.
3. Tester les filtres (période, application, service, état brut) et vérifier que les états
   sont affichés par application et libellé brut, sans fusion inter-applications.
4. Exécuter `python -m pytest -q` sur le poste sans configuration MySQL : attendu
   `52 passed, 1 skipped`. Ne pas lancer `tests/test_mysql.py` contre la base partagée ;
   cette suite exige sa propre base jetable marquée.
5. Comparer les chiffres avec le propriétaire : les deux membres doivent obtenir les mêmes
   totaux, les mêmes nombres d'écarts et les mêmes résultats de tests sans base. En cas
   d'écart, vérifier la révision Git, le port local du tunnel (`13306`), la base ciblée
   (`invoflow`) et le compte (`invoflow_ro_*`) avant toute autre action.

### 5.3 Ce qui n'est pas autorisé dans cette procédure

- Aucune invitation Tailscale, configuration réelle `sshd`/Tailscale, création réelle de
  compte, adaptation de droits ou de pare-feu, aucun déploiement public n'est effectué ou
  approuvé par cette tâche ; toute action réelle nécessite un accord ultérieur explicite.
- Le binôme ne dispose d'aucun accès shell ni administrateur au serveur ; son seul accès
  est MySQL en lecture à travers le tunnel.
- Aucun secret dans une commande, un fichier versionné, un message ou une capture.
- Aucune écriture, correction ou suppression sur la base `invoflow` via le compte lecteur ou
  pendant la vérification à deux ; les scénarios d'écriture se déroulent uniquement sur une
  base jetable dédiée aux tests.
- Aucune exposition de Streamlit (`8501`) ou de MySQL (`3306`) au-delà de la boucle locale.
