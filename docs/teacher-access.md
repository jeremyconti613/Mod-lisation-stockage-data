# INVOFLOW — accès du binôme et du professeur au serveur Linux

Ce guide complète [`docs/sharing.md`](sharing.md) sans le modifier : il reprend le
déploiement prévu (une seule machine Linux, MySQL sur loopback, tunnel SSH via Tailscale)
et ajoute l'accès révocable du professeur ainsi que la remise hors ligne. Les comptes
séparés, le lancement local de Streamlit et la vérification à deux restent décrits dans
[`docs/sharing.md`](sharing.md).

**Portée documentaire** : ce document est une procédure, pas une action réalisée. Aucune
connexion au serveur, aucune invitation Tailscale, aucune création de compte, aucune
modification SSH, pare-feu, ACL ou MySQL n'a été effectuée. Toute exécution réelle
(invitation, création de clé ou de compte, rechargement de configuration) exige un accord
ultérieur explicite de l'utilisateur ; la section 8 sépare la procédure de vérification de
cette exécution réelle.

## 1. Principes

- **Une seule machine partagée** : le serveur Linux qui héberge MySQL. Ne jamais partager
  le tailnet entier, un autre poste, le compte propriétaire ni un accès administrateur.
- **Identités individuelles** : chaque membre du binôme et le professeur disposent de leur
  propre identité Tailscale, de leur propre clé SSH et de leur propre compte MySQL en
  lecture (`SELECT`). Aucun compte ni secret commun.
- **Seul SSH est accessible** depuis Tailscale : pas d'accès direct à MySQL, Streamlit, ni
  à un autre service. Aucun port n'est ouvert sur Internet (ni redirection de box, ni
  exposition WAN de SSH ou MySQL). MySQL reste publié sur `127.0.0.1:3306` côté serveur.
- **OpenSSH par clé uniquement**, pas Tailscale SSH : les comptes invités n'ont ni shell,
  ni SFTP, ni transfert de fichiers ; ils ne peuvent ouvrir qu'un transfert local vers
  MySQL sur la boucle locale du serveur.
- **Lecture seule** : les comptes MySQL invités n'ont que `SELECT` sur le schéma
  `invoflow`. Aucune écriture n'est tentée sur la base partagée.
- **Aucun secret** dans Git, le chat, ce guide, une ligne de commande, une capture ou un
  export de résultats. Les exemples ci-dessous n'utilisent que des valeurs fictives ou des
  espaces réservés.

## 2. Partage Tailscale limité à la machine Linux

Cette configuration s'applique côté propriétaire du serveur, **après accord explicite** et
sans écraser une politique existante.

1. Ne partager que le nœud du serveur Linux (ou autoriser uniquement ce nœud dans la
   politique du tailnet), jamais l'ensemble du tailnet ni d'autres appareils privés.
   Pour le partage d'appareil avec une identité externe (professeur), le nœud doit être
   **non tagué** (« shareable ») : un nœud tagué ne peut pas être partagé par cette
   fonction. Si le serveur est déjà tagué, ne pas utiliser le partage d'appareil pour le
   professeur ; limiter l'accès par la politique du tailnet aux seules identités
   nommées, et s'arrêter si la politique actuelle ne permet pas d'isoler ces comptes.
2. Autoriser uniquement les identités nommées du binôme et du professeur, une par une
   (adresses e-mail ou identifiants Tailscale individuels), vers le nœud du serveur et le
   seul port TCP `22` (ou le port SSH retenu). Éviter `*`, les groupes non audités et les
   règles trop larges.
3. Exemple indicatif de règle (à adapter à la syntaxe et à la politique réelles du
   tailnet ; aucune valeur n'est à recopier telle quelle). Utiliser un alias d'hôte pour
   l'adresse Tailscale du serveur, pas `tag:invoflow-linux`, en particulier pour un nœud
   partagé avec le professeur :

   ```json
   {
     "hosts": {
       "invoflow-linux": "<adresse_Tailscale_du_serveur>"
     },
     "grants": [
       {
         "src": ["membre1@exemple.test", "membre2@exemple.test", "professeur@exemple.test"],
         "dst": ["invoflow-linux"],
         "ip": ["tcp:22"]
       }
     ]
   }
   ```

4. **Les autorisations Tailscale sont additives** : une règle plus large déjà présente
   continue d'accorder l'accès même si la nouvelle règle est étroite. Avant toute
   modification, relire la politique complète, repérer les règles existantes qui
   couvriraient le serveur, les comptes ou d'autres ports, et ne remplacer que ce qui
   concerne ce partage. Ne jamais écraser des règles sans rapport avec INVOFLOW.
5. Pour une identité externe au tailnet (professeur), n'utiliser que le partage du **seul
   nœud serveur** via la fonction de partage d'appareil Tailscale, sur un nœud non tagué.
   Vérifier ensuite pour chaque compte réellement accepté (test d'accès effectif depuis
   chaque identité nommée) qu'il ne voit que cette machine et que la règle se limite à
   `tcp:22`. Si la politique existante ne permet pas d'isoler les identités acceptées
   (règle trop large, autre serveur accessible, port supplémentaire ouvert), **s'arrêter
   et le signaler** avant toute modification.
6. Garder **OpenSSH** comme mécanisme d'authentification : ne pas activer Tailscale SSH
   pour ce serveur et s'assurer que la politique ne contient pas de règle `ssh` ouvrant un
   shell Tailscale. Le contrôle d'accès doit rester limité au port SSH d'OpenSSH.
7. Aucun port entrant n'est ouvert sur Internet : pas de redirection de port sur le routeur,
   pas de règle WAN pour SSH ou MySQL. Si un pare-feu local est déjà en place, n'ajouter
   que ce qui est nécessaire pour le trafic entrant sur l'interface Tailscale (`tailscale0`)
   vers le port SSH ; ne pas modifier ni réinitialiser les règles existantes sans accord.
   Vérifier en lecture seule que MySQL n'écoute que sur la boucle locale et que le port SSH
   n'est pas joignable depuis Internet.
8. Ne jamais accorder aux invités de privilèges Docker, `sudo`, administrateur ou lecture
   des secrets du serveur. Les commandes ci-dessous ne concernent que le propriétaire du
   serveur.

## 3. Comptes SSH invités sans shell (OpenSSH)

Les invités (membres du binôme et professeur) utilisent des comptes locaux dédiés, par
exemple `invoflow-prof` et `invoflow-membre1`, avec une clé publique par personne. Le
compte propriétaire et les comptes d'administration restent hors de ces comptes invités.

Après accord explicite, côté propriétaire :

1. Créer un compte par identité, sans mot de passe utilisable et sans shell interactif :

   ```bash
   # Exemple indicatif, à exécuter uniquement après accord explicite
   sudo useradd --create-home --shell /usr/sbin/nologin invoflow-prof
   sudo passwd -l invoflow-prof
   sudo install -d -m 0755 -o root -g root /etc/ssh/invoflow-authorized-keys
   for u in invoflow-prof invoflow-membre1 invoflow-membre2; do
     f="/etc/ssh/invoflow-authorized-keys/$u"
     sudo test -e "$f" || sudo install -m 0644 -o root -g root /dev/null "$f"
   done
   ```

   Placer la clé **publique** de chaque invité dans son propre fichier
   `/etc/ssh/invoflow-authorized-keys/<compte>`. Le répertoire doit être traversable par
   les comptes invités (`0755`, propriétaire `root`), et chaque fichier de clés reste
   `0644` appartenu à `root` : un dossier personnel `~/.ssh` en `0700 root` ne serait pas
   traversable par l'UID invité qu'OpenSSH utilise pour lire les clés. Ne pas tronquer un
   fichier de clés existant : créer le fichier seulement s'il est absent, puis y ajouter
   la clé publique. Ne jamais ajouter l'invité aux groupes `sudo`, `docker` ou équivalents.

2. Ajouter le bloc `Match` **scopé uniquement aux comptes invités** à la fin du fichier
   principal `/etc/ssh/sshd_config`, après toutes les directives globales (ne pas le
   placer avant une directive globale ni dans un fichier inclus dont l'ordre n'est pas
   maîtrisé). Exemple indicatif dont le port de destination doit correspondre au port
   MySQL loopback réel de `.env` :

   ```sshconfig
   Match User invoflow-prof,invoflow-membre1,invoflow-membre2
       AuthorizedKeysFile /etc/ssh/invoflow-authorized-keys/%u
       PasswordAuthentication no
       KbdInteractiveAuthentication no
       PubkeyAuthentication yes
       AuthenticationMethods publickey
       AllowAgentForwarding no
       AllowTcpForwarding local
       AllowStreamLocalForwarding no
       GatewayPorts no
       PermitListen none
       PermitOpen 127.0.0.1:3306
       PermitTunnel no
       X11Forwarding no
       PermitTTY no
       PermitUserRC no
       MaxSessions 0
   ```

   - `MaxSessions 0` refuse les demandes de shell, `exec` et sous-système (dont SFTP) tout
     en autorisant le transfert de port demandé par le client.
   - `AllowTcpForwarding local` et `PermitOpen 127.0.0.1:3306` limitent le tunnel à une
     destination loopback du serveur ; `GatewayPorts no` interdit toute écoute distante.
   - `PermitOpen` doit citer le port réel de MySQL sur loopback (`3306` par défaut dans
     `compose.yaml`). Si `MYSQL_PORT` diffère dans `.env`, adapter uniquement cette valeur.
   - Ne pas utiliser `PermitOpen any`, `AllowTcpForwarding yes`, `GatewayPorts yes` ni un
     `ForceCommand`/shell interactif pour ces comptes.

3. Vérifier la syntaxe **avant** tout rechargement, puis contrôler la configuration
   effective pour un compte invité :

   ```bash
   sudo sshd -t
   sudo sshd -T -C user=invoflow-prof,host=<nom_client>,addr=<adresse_Tailscale_du_client> | \
     grep -Ei 'authorizedkeysfile|passwordauthentication|pubkeyauthentication|authenticationmethods|allowtcpforwarding|permitopen|permittunnel|allowagentforwarding|x11forwarding|permittty|maxsessions|gatewayports'
   ```

   Utiliser l'adresse Tailscale **réelle du poste client invité** (pas `127.0.0.1`) pour
   détecter aussi d'éventuelles règles `Match Address` qui s'appliqueraient à ce client.
   Les valeurs doivent refléter le bloc `Match` (clé publique uniquement, transfert local
   seulement, `permitopen 127.0.0.1:3306`, `maxsessions 0`, sans agent ni X11). Conserver
   une session administrateur déjà ouverte pendant le rechargement, recharger le service
   SSH, puis tester immédiatement une **nouvelle connexion par clé seule** depuis le poste
   invité. Certaines politiques de distribution verrouillant les comptes (`passwd -l`,
   expiration PAM/`/etc/shadow`) peuvent refuser la clé publique : dans ce cas, ne pas
   affaiblir l'authentification globale (`UsePAM`, `PermitRootLogin`, authentification par
   mot de passe, etc.) ; corriger seulement la politique du compte invité ou s'arrêter et
   signaler le blocage. En cas d'erreur, restaurer la configuration précédente depuis la
   session conservée. Ne pas fermer la session d'administration avant validation.

4. Remettre à chaque invité l'empreinte de la clé d'hôte du serveur **hors bande** (par
   exemple l'empreinte affichée par le propriétaire sur la console ou dans une session
   d'administration : `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`). Côté invité,
   comparer cette empreinte à celle obtenue par
   `ssh-keyscan -t ed25519 <serveur-tailscale> | ssh-keygen -lf -` avant d'accepter la clé
   dans `known_hosts` (ou comparer l'empreinte affichée lors de la première connexion
   interactive avant de répondre oui). Ne jamais épingler une clé non vérifiée ni
   désactiver la vérification de clé d'hôte (`StrictHostKeyChecking=no`), et ne jamais
   faire confiance à une empreinte reçue par un canal non sûr.

## 4. Comptes MySQL `SELECT` distincts

Un compte MySQL distinct par personne est créé côté propriétaire, après accord explicite,
avec la méthode sans secret sur la ligne de commande de [`docs/sharing.md`](sharing.md)
(section 2.1) : session interactive avec `MYSQL_HISTFILE=/dev/null`, mot de passe généré
par MySQL ou stocké dans un gestionnaire de mots de passe, jamais dans Git, le chat, une
capture ou ce guide.

```sql
-- Exemple indicatif : un compte par identité, jamais partagé
CREATE USER 'invoflow_ro_prof'@'%' IDENTIFIED BY RANDOM PASSWORD;
GRANT SELECT ON invoflow.* TO 'invoflow_ro_prof'@'%';
SHOW GRANTS FOR 'invoflow_ro_prof'@'%';
```

- Répéter pour chaque membre du binôme avec un nom distinct, par exemple
  `invoflow_ro_membre1` et `invoflow_ro_membre2` ; ne pas réutiliser le compte écrivain
  `invoflow` ni `root`.
- `'%'` reste acceptable uniquement parce que MySQL n'écoute que sur la boucle locale du
  serveur et que le compte ne possède que `SELECT` sur `invoflow.*`. Ne jamais accorder de
  privilèges globaux (`*.*`), d'écriture ou d'administration.
- Transmettre le secret par un canal privé et individuel (gestionnaire de mots de passe),
  pas par le chat du projet ni par e-mail en clair. Ne jamais le placer dans une commande.

Côté invité, le `.env` local reste ignoré par Git et protégé (`chmod 600`) ; il pointe vers
le port local du tunnel :

```dotenv
MYSQL_HOST=127.0.0.1
MYSQL_PORT=13306
MYSQL_DATABASE=invoflow
MYSQL_USER=invoflow_ro_prof
MYSQL_PASSWORD=<secret_individuel_recu_par_canal_prive>
```

## 5. Connexion depuis chaque poste : tunnel SSH puis DBeaver

Chaque invité ouvre son propre tunnel dans un terminal local, avec sa propre clé et son
propre compte SSH, une fois Tailscale connecté sur son poste et la clé publique autorisée :

```bash
ssh -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 \
  -o User=invoflow-prof \
  -L 127.0.0.1:13306:127.0.0.1:3306 <serveur-tailscale>
```

- Le tunnel n'écoute que sur `127.0.0.1:13306` du poste invité et passe par OpenSSH sur
  Tailscale jusqu'à `127.0.0.1:3306` du serveur. Ne jamais ajouter `-g` ni d'écoute
  `0.0.0.0`.
- Vérifier côté poste : `ss -ltn | grep ':13306'` doit afficher `127.0.0.1:13306`.
- DBeaver se connecte ensuite **simplement au tunnel local déjà établi** : hôte
  `127.0.0.1`, port `13306`, base `invoflow`, utilisateur propre (par exemple
  `invoflow_ro_prof`), mot de passe saisi dans le gestionnaire de secrets de DBeaver, sans
  tunnel SSH interne à DBeaver. Ces réglages sont ainsi testables identiquement pour le
  binôme et le professeur.
- Ne pas exposer Streamlit ni MySQL : le tableau de bord reste lancé localement sur chaque
  poste selon [`docs/sharing.md`](sharing.md). Le professeur peut se limiter à DBeaver.
- Vérifier la lecture sans tenter d'écriture sur la base partagée :

  ```bash
  mysql --protocol=TCP -h 127.0.0.1 -P 13306 -u invoflow_ro_prof -p invoflow \
    -e "SELECT COUNT(*) AS factures FROM fact_invoice; SHOW GRANTS FOR CURRENT_USER;"
  ```

  Attendu sur le jeu initial : `factures = 5000` et des privilèges limités à `SELECT` sur
  `invoflow.*`. Ne pas essayer `INSERT`, `UPDATE`, `DELETE` ou `DDL` sur `invoflow` : le
  refus réel d'écriture est déjà couvert par le test MySQL sur base jetable
  (`test_read_only_account_can_read_but_never_write`) dans
  [`docs/sharing.md`](sharing.md) ; sur la base partagée, `SHOW GRANTS` suffit.

## 6. Remise hors ligne sans installation

La remise ne doit obliger le professeur à installer ni démarrer MySQL, Python, Docker ou
Tailscale. Le dépôt et ses documents suffisent :

- **Requêtes** : `sql/01_warehouse.sql` (schéma), `sql/02_analytics.sql` (catalogue Q01–Q11
  et paires comparables B01–B06), `sql/03_indexes.sql` et `sql/04_aggregates.sql`.
- **Résultats et rapport de livraison** : [`docs/analysis.md`](analysis.md) contient les
  résultats OLAP, les mesures de benchmark, la synthèse et la recommandation ;
  [`docs/model.md`](model.md) documente le modèle, la qualité et les limites ;
  [`docs/benchmark-results.csv`](benchmark-results.csv) fournit les données mesurées
  lisibles ; le [`README.md`](../README.md) donne le contexte et les commandes de
  reproduction.
- **Partage de code** : remettre une archive du dépôt ou l'accès en lecture au dépôt, sans
  `.env`, sans clé privée, sans fichier de secrets et sans preuves temporaires contenant des
  identifiants.

Si le professeur préfère des **tableaux déjà calculés exportés** plutôt que les documents :

1. Avec son accès en lecture (ou depuis le poste du propriétaire sans modifier la base),
   exécuter la requête concernée dans DBeaver sur `127.0.0.1:13306`, base `invoflow`, en
   session `SELECT` uniquement.
2. Exporter le résultat de la grille DBeaver au format CSV (avec noms de colonnes) ou
   XLSX, sans exporter les métadonnées de connexion, mots de passe ni `.env`.
3. Nommer le fichier par requête et par date (par exemple `Q07_resultats.csv`), vérifier
   qu'il ne contient aucun secret, et le joindre à la remise. Les tableaux déjà présents
   dans `docs/analysis.md` et `docs/benchmark-results.csv` peuvent être envoyés tels quels
   si le professeur ne souhaite aucune manipulation.
4. En cas de doute sur une valeur, se référer à la révision Git indiquée dans la remise et
   rejouer la requête avec le compte `SELECT` ; ne pas modifier la base de travail.

## 7. Vérification à deux/trois

Cette vérification est une **procédure de contrôle** (revue de configuration et tests en
lecture), distincte de l'exécution réelle de la section 8. Elle suppose que l'exécution
réelle a déjà été approuvée et réalisée ; elle ne crée ni ne modifie aucun droit.

### 7.1 Côté propriétaire

1. Relire la politique Tailscale et le pare-feu : seules les identités nommées du binôme
   et du professeur joignent ce serveur, sur le seul port SSH ; aucune règle plus large ne
   les autorise ailleurs ; aucun port WAN n'est ouvert.
2. Vérifier `sshd -t` et la configuration effective (`sshd -T -C user=...,host=<nom_client>,addr=<adresse_Tailscale_du_client>`) pour chaque compte invité, avec l'adresse Tailscale réelle de son poste, ainsi que l'absence de Tailscale SSH pour ce serveur. Vérifier aussi que la politique Tailscale isole effectivement les identités acceptées et ne laisse passer que `tcp:22` vers ce serveur.
3. Vérifier que MySQL n'écoute que sur `127.0.0.1:3306` (`ss -ltnp | grep ':3306'`) et
   qu'aucun port `13306` n'existe côté serveur.
4. Vérifier pour chaque compte invité que `SHOW GRANTS` ne contient que `SELECT` sur
   `invoflow.*`, et que les comptes invités ne sont ni `root`, ni écrivains, ni dans
   `sudo`/`docker`.
5. Ne tester aucune écriture sur `invoflow` ; le refus d'écriture est validé par le test
   sur base jetable tel que décrit dans [`docs/sharing.md`](sharing.md).

### 7.2 Côté binôme et professeur (chacun séparément)

1. Vérifier l'identité Tailscale utilisée et que seule la machine Linux du serveur est
   visible/nécessaire ; comparer l'empreinte de clé d'hôte affichée par
   `ssh-keyscan -t ed25519 <serveur-tailscale> | ssh-keygen -lf -` (ou la fenêtre
   interactive) à celle reçue hors bande avant de l'accepter dans `known_hosts`.
2. Établir le tunnel avec sa propre clé et son propre compte SSH, vérifier
   `127.0.0.1:13306` sur le poste, puis la connexion DBeaver ou `mysql` en lecture
   (`factures = 5000`, `SHOW GRANTS` limité à `SELECT`).
3. Vérifier que le shell, `scp`/SFTP et les autres transferts sont refusés, et que le
   tunnel ne peut viser que MySQL sur loopback du serveur (une destination différente doit
   être refusée par `PermitOpen`).
4. Comparer les résultats avec le propriétaire et l'autre membre : mêmes chiffres, même
   révision Git, mêmes comptes distincts. En cas d'écart, vérifier la révision, le port
   local `13306`, la base `invoflow` et le compte utilisé avant toute autre action.

## 8. Exécution réelle et retrait après la période de remise

### 8.1 Exécution réelle : accord explicite requis

Toute action réelle — partage Tailscale, règle ACL ou pare-feu, création de compte SSH ou
MySQL, recharge de `sshd` — nécessite **l'accord explicite de l'utilisateur** après revue
de la politique existante et de la procédure de retrait ci-dessous. En l'absence de cet
accord, seules la documentation et la vérification sans effet de bord sont autorisées. Ne
pas se connecter au serveur ni envoyer d'invitation dans le cadre de cette tâche
documentaire.

### 8.2 Retirer séparément chaque accès

Les trois accès sont indépendants ; les retirer séparément permet de vérifier que chaque
voie est bien fermée, sans toucher aux accès du binôme encore utiles ni aux règles sans
rapport.

1. **Partage Tailscale** : retirer l'identité invitée de la règle/du partage du nœud serveur
   (ou supprimer le partage d'appareil), sans élargir ni écraser les autres règles.
   Vérifier que l'identité ne voit plus le serveur ni ne peut le joindre en SSH, et que
   les autres machines du tailnet ne sont pas affectées.
2. **Clé SSH** : supprimer la ligne de clé publique de l'invité dans son fichier
   `/etc/ssh/invoflow-authorized-keys/<compte>` (ou verrouiller/supprimer son compte SSH
   s'il n'est plus utilisé), puis vérifier qu'une nouvelle connexion avec cette clé est
   refusée. Une session SSH/tunnel déjà ouverte peut survivre à la suppression de la clé :
   fermer uniquement les sessions actives de cet invité (repérer ses processus `sshd` avec
   `ps -u <compte> -o pid,cmd`, puis arrêter le ou les processus correspondants) sans
   toucher aux tunnels des autres membres. Ne pas supprimer les comptes ni les clés des
   autres membres.
3. **Compte SQL** : supprimer le compte MySQL individuel
   (`DROP USER 'invoflow_ro_prof'@'%';`) ou renouveler son secret si seul le secret est
   compromis. `DROP USER` ne ferme pas les connexions MySQL déjà établies : repérer les
   sessions de ce seul compte (`SELECT ID, USER, HOST, DB, COMMAND FROM
   information_schema.PROCESSLIST WHERE USER = 'invoflow_ro_prof';`) et terminer uniquement
   celles-ci (`KILL <ID>;`) sans toucher aux sessions des autres comptes. Vérifier ensuite
   que `SHOW GRANTS`/la connexion échoue et que les autres comptes `SELECT` restent
   opérationnels. Supprimer aussi le secret du gestionnaire de mots de passe uniquement
   après confirmation de la fin de la remise.

Après retrait, refaire la vérification de la section 7 pour les accès restants et noter la
date, les actions effectuées et les preuves observées. Ne jamais consigner de secret dans
ces notes.
