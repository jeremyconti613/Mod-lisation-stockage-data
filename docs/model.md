# INVOFLOW — modèle en étoile et contrat métier

Ce document fixe le contrat du schéma MySQL livré dans `sql/01_warehouse.sql`. Le script est un **DDL de schéma** : il ne contient ni `CREATE DATABASE` ni `USE`. Le loader ou la validation isolée l'exécute dans la base choisie par l'appelant (`MYSQL_DATABASE=invoflow` par défaut), avec des privilèges limités à cette base.

Le document couvre les sources, le mapping vers le référentiel B2B, le grain, les clés, les hiérarchies, l'additivité, la qualité, les encaissements, les factures multilignes, les SCD, la trace par enregistrement source et le rafraîchissement. Le DDL ne contient ni données ni index d'expérimentation.

## 1. Périmètre métier

Le processus étudié est la **facturation** : une facture émise par une application du groupe. Les besoins couverts sont le suivi des volumes et montants facturés par jour/mois/année, par application et service, par client et fournisseur, ainsi que la répartition par état brut de traitement. Les encaissements ne sont pas un processus alimenté par les sources fournies (voir section 9).

Toutes les analyses portent sur les montants **facturés**, en **EUR**, sans conversion de devise. Le jeu initial comporte une seule ligne métier par facture ; le fait reste néanmoins au **grain facture** (section 8).

## 2. Sources et structures observées

| Application | Fichier | Format | Volume initial | Période de facturation | Échéances |
|---|---|---|---:|---|---|
| RETAIL | `Cours/donnees/retail.csv` | CSV, séparateur `;` | 1 500 | 01/11/2026–30/11/2026 | 01/12/2026–30/12/2026 |
| TRANSLOG | `Cours/donnees/translog.json` | JSON, tableau d'objets | 1 250 | 01/11/2026–30/11/2026 | 01/12/2026–30/12/2026 |
| DIGISERV | `Cours/donnees/digiserv.json` | JSON, tableau d'objets | 1 250 | 01/11/2026–30/11/2026 | 01/12/2026–30/12/2026 |
| EQUIPRO | `Cours/donnees/equipro.csv` | CSV, séparateur `,` | 1 000 | 01/11/2026–30/11/2026 | 01/12/2026–30/12/2026 |
| **Total** | | | **5 000 factures** | | |

Constats de référence sur le jeu initial (5 000 factures, 5 000 lignes source) :

- 0 doublon de facture, 0 date invalide, 100 % en EUR, 100 % de type document `380`, 1 ligne valide par facture.
- Aucune clé de tiers documentée entre applications : les clients sont donc rattachés à l'application source (section 5).
- 250 noms de clients distincts au total, mais 993 couples `(application, nom)` distincts : un même nom n'est pas une identité inter-applications fiable. On observe aussi 4 codes fournisseurs par application (16 couples), 2 services par application (8 couples) et 3 états bruts par application (12 couples).
- Le jeu de volumétrie conserve les structures, vocabulaires et anomalies ; il ne change pas le contrat de chargement.

### 2.1 Mapping des champs sources

Les colonnes `single_line_*` de `fact_invoice` ne sont renseignées que pour une facture **mono-ligne** comme celles des sources actuelles. Elles restent `NULL` pour une facture multi-lignes ou chargée au seul niveau en-tête (section 8).

| Champ du modèle | RETAIL | TRANSLOG | DIGISERV | EQUIPRO | Transformation / règle |
|---|---|---|---|---|---|
| `invoice_number` | `numero` | `invoiceId` | `document.reference` | `ref` | texte, sans réécriture |
| `invoice_date_key` | `date_facture` | `issuedAt` | `document.issued` | `jour` | `DD/MM/YYYY`, `YYYY-MM-DD`, `YYYYMMDD`, `MM-DD-YYYY` → `YYYYMMDD` |
| `document_type_code` | `type_document` | `documentType` | `document.kind` | `doc_code` | texte sur 3 caractères ; `380` uniquement dans le jeu |
| `currency_code` | `devise` | `amounts.currency` | `billing.currencyCode` | `currency` | `EUR` uniquement dans le jeu |
| `supplier_code` | `code_vendeur` | `supplier.internalId` | `parties[role=SELLER].code` | `identifiant` | code interne du fournisseur |
| `supplier_name` | `vendeur` | `supplier.name` | `parties[role=SELLER].label` | `societe` | libellé fournisseur |
| `client_name` | `client` | `customer.name` | `parties[role=BUYER].label` | `acheteur` | vide/absent → membre inconnu (section 6) |
| `service_name` | `service` | `department` | `businessUnit` | `division` | dimension service, portée par l'application |
| `status raw` | `etat` | `status` | `paymentState` | `reglement` | conservé brut, sans traduction inter-applications |
| `due_date_key` | `echeance` | `payment.dueDate` | `deadline` | `due` | date d'échéance, pas une date de paiement |
| `single_line_label` | `article` | `lines[0].label` | `items[0].description` | `designation` | seulement si la facture a exactement 1 ligne |
| `single_line_quantity` | `quantite` | `lines[0].qty` | `items[0].quantity` | `units` | seulement si mono-ligne ; numérique exact |
| `single_line_unit_price` | `prix_unitaire` | `lines[0].unitCents / 100` | `items[0].price` | `unit_cost` | seulement si mono-ligne ; décimal exact |
| `single_line_vat_rate` | `taux_tva` | `lines[0].vatPercent` | `items[0].taxRate` | `vat_rate` | seulement si mono-ligne ; entre 0 et 100 |
| `net_amount` | `ht` | `amounts.netCents / 100` | `billing.excludingTax` | `montant_net` | total facture HT, virgule/chaîne → `DECIMAL(15,2)` |
| `vat_amount` | `tva` | `amounts.taxCents / 100` | `billing.vat` | `taxe` | total facture TVA |
| `ttc_source_amount` | `ttc` | `amounts.grossCents / 100` | `billing.includingTax` | `montant_brut` | TTC brut source conservé pour l'audit |
| `vat_category_code` | absent | absent | absent | absent | BT-151 non fourni ; `NULL` (section 3) |

Champs sources **non retenus** dans le schéma en étoile de cette phase, car ils ne répondent à aucun besoin métier validé et ne sont pas comparables entre applications : `code_agence` (RETAIL), `warehouse` (EQUIPRO), `shipmentReference` (TRANSLOG), `contractTier` (DIGISERV). Ils ne sont ni fusionnés ni inventés comme dimensions ; une extension ultérieure pourra les modéliser séparément. Les montants en centimes de TRANSLOG sont divisés par 100 avec un type décimal exact ; aucun calcul en flottant n'est autorisé.

## 3. Mapping référentiel Excel et XML CII

Le référentiel `Cours/annexes/01_referentiel_FacturX.xlsx` (onglet `Factur-X FR CII D16B EXTENDED`) donne les identifiants de données métier (BT) suivants. L'onglet `Notice` indique une **version de travail 0.1**, alors que le cahier des charges cite la version **v1.0** : l'écart est signalé et le mapping s'appuie sur les définitions de l'onglet Factur-X fourni.

| BT / besoin | Élément CII observé dans les exemples | Modèle INVOFLOW | Disponibilité dans les 5 000 factures |
|---|---|---|---|
| BT-1 | `ExchangedDocument/ID` | `fact_invoice.invoice_number` | disponible (formats variables selon application) |
| BT-2 | `ExchangedDocument/IssueDateTime` | `invoice_date_key` → `dim_date` | disponible (4 formats de date) |
| BT-3 | `ExchangedDocument/TypeCode` | `document_type_code` | disponible, `380` partout |
| BT-5 | `InvoiceCurrencyCode` | `currency_code` → `dim_currency` | disponible, `EUR` partout |
| BT-9 | `DueDateDateTime` | `due_date_key` → `dim_date` (rôle échéance) | disponible |
| BT-27 | `SellerTradeParty/Name` | `dim_supplier.supplier_name` | disponible |
| BT-29 | identifiant vendeur (`SellerTradeParty` / code interne source) | `dim_supplier.supplier_code` | disponible sous forme de code applicatif |
| BT-44 | `BuyerTradeParty/Name` | `dim_client.client_name` | disponible sauf 24 lignes → membre inconnu |
| BT-46 / BT-48 | identifiants acheteur (identifiant et identifiant TVA) | non modélisés | **absents des sources** ; aucune clé acheteur inter-applications n'est inventée |
| BT-109 | `TaxBasisTotalAmount` (total HT) | `fact_invoice.net_amount` | disponible et contrôlé |
| BT-110 | `TaxTotalAmount` (total TVA) | `fact_invoice.vat_amount` | disponible et contrôlé |
| BT-112 | `GrandTotalAmount` (total TTC) | `ttc_source_amount` et `ttc_analytical_amount` | disponible ; 35 écarts TTC source conservés et tracés |
| BT-129 | `BilledQuantity` | `single_line_quantity` (mono-ligne) ; futur fait de ligne | disponible |
| BT-131 | `LineTotalAmount` | contrôle du net de ligne ; total en-tête `net_amount` | disponible après contrôle du calcul de ligne |
| BT-146 | `ChargeAmount` (prix net unitaire) | `single_line_unit_price` (mono-ligne) | disponible |
| BT-152 | `RateApplicablePercent` | `single_line_vat_rate` (mono-ligne) | disponible |
| BT-153 | `SpecifiedTradeProduct/Name` | `single_line_label` (mono-ligne) | disponible |
| BT-151 | `ApplicableTradeTax/CategoryCode` | `vat_category_code` (`NULL`) | **absent des 5 000 factures** ; présent dans les XML d'exemple mais non importé |

Les XML `DEMO-2026-001.xml` (1 ligne) et `DEMO-2026-002.xml` (2 lignes) servent uniquement à vérifier la structure CII et le cas multiligne. Ils ne font pas partie des 5 000 factures et ne sont **pas importés** dans l'entrepôt. Les identifiants d'adresse/ville des XML ne sont pas repris dans le modèle, faute de données correspondantes dans le jeu initial.

## 4. Modèle en étoile et grain

Schéma physique : `sql/01_warehouse.sql`, MySQL 8.0+, InnoDB, `utf8mb4`, appliqué dans la base sélectionnée par l'appelant.

- **Fait** : `fact_invoice`.
- **Grain** : une facture, identifiée de façon stable par `(application_key, invoice_number)` et par la clé technique `invoice_key`.
- **Dimensions** : `dim_date` (deux rôles : date de facture et date d'échéance), `dim_application`, `dim_service`, `dim_client`, `dim_supplier`, `dim_status`, `dim_currency`.
- **Traces** : `etl_load_batch` (lot, fichier, application, compteurs), `etl_source_record` (une ligne par enregistrement source), `quality_issue` (messages rattachés à une trace).
- **Rafraîchissement** : `agg_refresh_group` (file minimale des groupes affectés `date_key × service_key`) et `agg_refresh_run` (métadonnées des rafraîchissements commits).

Le grain facture est le grain retenu par le modèle approuvé : chaque facture est comptée une fois et les montants d'en-tête ne sont jamais dupliqués. Les attributs de la ligne unique du jeu actuel sont conservés dans `single_line_*` à titre descriptif ; un fait de ligne séparé est décrit en section 8.

### 4.1 Clés, unicité et cardinalités

| Table | Clé technique | Clé métier / unicité | Relation et cardinalité |
|---|---|---|---|
| `fact_invoice` | `invoice_key` | `UNIQUE(application_key, invoice_number)` | porte les clés étrangères des dimensions |
| `dim_date` | `date_key` (`YYYYMMDD`) | `UNIQUE(full_date)` | 1 date → N factures facturées ; 1 date → N factures échues |
| `dim_application` | `application_key` | `UNIQUE(application_code)` | 1 application → N factures |
| `dim_service` | `service_key` | `UNIQUE(application_key, service_name)` | 1 service → N factures ; service rattaché à une seule application |
| `dim_client` | `client_key` | `UNIQUE(application_key, client_name)` | 1 client → N factures ; pas de consolidation inter-applications |
| `dim_supplier` | `supplier_key` | `UNIQUE(application_key, supplier_code)` | 1 fournisseur → N factures |
| `dim_status` | `status_key` | `UNIQUE(application_key, raw_status)` | 1 état brut applicatif → N factures |
| `dim_currency` | `currency_code` | clé primaire | 1 devise → N factures (`EUR` dans le jeu) |
| `etl_load_batch` | `load_batch_id` | identifie le jeu, le fichier et l'application | 1 lot → N traces source |
| `etl_source_record` | `(load_batch_id, source_row_number)` | position source unique dans le lot | 1 trace → N messages qualité ; `invoice_key` nullable |
| `quality_issue` | `issue_id` | unicité `(load_batch_id, source_row_number, rule_code, field_name)` | rattaché à une trace source |
| `agg_refresh_group` | `(date_key, service_key)` | présence = groupe sale | file des groupes à rafraîchir |
| `agg_refresh_run` | `refresh_run_id` | métadonnées du rafraîchissement commité | journal des rafraîchissements |

Les clés étrangères composites `(service_key, application_key)`, `(client_key, application_key)`, `(supplier_key, application_key)` et `(status_key, application_key)` garantissent qu'une facture ne référence jamais un membre d'une autre application. Les clés techniques sont sans signification métier ; les analyses s'appuient sur les clés naturelles conservées dans les dimensions.

Cardinalités observées sur le jeu initial : 1 application à 2 services, 1 application à 4 codes fournisseurs, 1 application à 3 états bruts. `dim_client` reçoit les 993 couples `(application, nom)` observés plus un membre inconnu par application.

### 4.2 Hiérarchies

- **Temps** : `dim_date` : année → trimestre → mois → jour ; semaine ISO et jour de la semaine disponibles pour les analyses calendaires. L'échéance utilise la même dimension dans un second rôle, jamais confondu avec la date de facture.
- **Organisation applicative** : application → service. C'est la seule hiérarchie organisationnelle fiable car les vocabulaires de service sont propres à chaque application.
- **Tiers** : application → client (nom) et application → fournisseur (code). Aucune hiérarchie géographique ou groupe de clients n'est ajoutée faute de données source.
- **État** : application → état brut. Aucun regroupement sémantique inter-applications n'est créé (section 7).

### 4.3 Mesures et additivité

| Mesure | Type | Additivité | Règle de calcul |
|---|---|---|---|
| `net_amount` | `DECIMAL(15,2)` | additive | total facture HT en EUR |
| `vat_amount` | `DECIMAL(15,2)` | additive | total facture TVA en EUR |
| `ttc_analytical_amount` | `DECIMAL(15,2)` généré | additive | `net_amount + vat_amount` ; **montant TTC de référence pour les analyses** |
| `ttc_source_amount` | `DECIMAL(15,2)` | additive mais non fiable pour le pilotage | TTC brut source conservé pour audit et rapprochement |
| volume de factures | dérivé | additif | `COUNT(*)` sur `fact_invoice`, une ligne par facture |
| `single_line_quantity` | `DECIMAL(12,3)` nullable | **non additive** sans qualification | quantité de l'unique ligne source ; des unités/articles hétérogènes ne s'additionnent pas comme des factures. Toute somme doit être limitée à un même article/une même unité ou rester indicative |
| `single_line_unit_price`, `single_line_vat_rate` | mesures non additives | non additives | attributs descriptifs mono-ligne ; ne jamais sommer ni moyenner directement sans repondération |
| nombres de clients / fournisseurs distincts | dérivé | non additif | `COUNT(DISTINCT ...)` sur le périmètre demandé |

Un ratio (panier moyen, taux de TVA moyen, prix moyen) se recalcule toujours à partir des composantes additives (`net / COUNT(*)`, `vat / net`, etc.) et non par moyenne de moyennes. Une moyenne pré-calculée, si elle est un jour matérialisée, devra conserver somme et effectif.

## 5. Contrat de qualité des données

Règles de chargement :

1. Lire les montants et quantités avec un type décimal exact (jamais `float`/`double`). Convertir virgule décimale et centimes vers `DECIMAL`.
2. Parser les dates selon le format strict de l'application ; une date invalide est rejetée (`disposition = REJECTED`, `resolution = REJECTED`) et tracée. Aucune date invalide observée.
3. Valider `net_amount >= 0`, `vat_amount >= 0`, `ttc_source_amount >= 0`, `vat_rate` entre 0 et 100, devise `EUR`, type document `380`. Un contrôle en échec rejette la facture et crée une trace `ERROR` ; aucune anomalie de ce type sur les 5 000 factures.
4. **Arrondi** : pour la ligne unique source, `net` de ligne = `quantity × unit_price` arrondi à 2 décimales en `ROUND_HALF_UP` ; `vat` = `net × vat_rate / 100` arrondi en `ROUND_HALF_UP`. Toutes les lignes du jeu satisfont le calcul de `net` et de `vat` avec `ROUND_HALF_UP`. 83 lignes divergeraient avec `ROUND_HALF_EVEN` : la règle métier retenue est explicitement `ROUND_HALF_UP`.
5. **Écart TTC** : lorsque `net` et `vat` sont validés, le TTC analytique vaut `net + vat`. Si le TTC source diffère, la facture est **conservée**, le TTC source brut reste dans `ttc_source_amount`, le TTC analytique est calculé par colonne générée et une trace `WARNING` est créée (`rule_code = TTC_MISMATCH_RECALC`, `resolution = RECALCULATED`).
6. **Client manquant** : une facture dont le nom client est vide ou absent est conservée et reliée au membre inconnu de l'application (`client_name = '__UNKNOWN__'`, `is_unknown = 1`), avec une trace `WARNING` (`rule_code = BUYER_MISSING_UNKNOWN`, `resolution = UNKNOWN_MEMBER`). Aucun client n'est supprimé ni remplacé par un autre nom.
7. **État brut** : la valeur source est conservée telle quelle dans `dim_status.raw_status`, avec `source_field` indiquant le champ d'origine. Aucune traduction n'est inventée, notamment pour EQUIPRO (`N`, `Y`, `W`) et DIGISERV (`10`, `20`, `30`), dont la sémantique de traitement n'est pas définie par le référentiel Excel.
8. **Chaîne de trace** : chaque enregistrement d'entrée possède une ligne `etl_source_record` keyée par `(load_batch_id, source_row_number)`. Le lot `etl_load_batch` identifie le jeu (`dataset_name`), le fichier (`source_file`), l'application (`application_key`) et le mode (`LOAD` ou `CORRECTION`). Pour une ligne malformée, `invoice_key` et `invoice_number` sont `NULL`. Chaque message `quality_issue` est rattaché à cette trace par clé étrangère composite.
9. **Dispositions et compteurs** : chaque trace porte `disposition ∈ {ACCEPTED, REJECTED, DUPLICATE}` et un `reason_code` pour les rejets et doublons. Le lot enregistre `rows_read`, `rows_accepted`, `rows_rejected`, `rows_duplicate`, avec contrôle `rows_read = rows_accepted + rows_rejected + rows_duplicate`.
10. **Rejeu et doublons** : une facture déjà présente avec une charge utile **identique** est tracée `DUPLICATE` (`IDENTICAL_REPLAY`) ; elle **ne touche pas** `fact_invoice` et **ne marque pas** de groupe sale. Un doublon de clé avec une charge utile **différente** est tracé `DUPLICATE` (`CONFLICTING_DUPLICATE`) avec un message `ERROR` (`resolution = NOT_APPLIED`) et **n'écrase jamais** la facture existante. Les corrections intentionnelles passent par le chemin contrôlé `load_mode = CORRECTION` décrit en section 6 et 12.

### 5.1 Bilan des contrôles sur le jeu initial

| Contrôle | Résultat |
|---|---:|
| Enregistrements lus / acceptés | 5 000 / 5 000 |
| Doublons de clé facture | 0 |
| Dates invalides | 0 |
| Devises autres que EUR | 0 |
| Types document autres que 380 | 0 |
| Lignes valides par facture | 1 (toutes) |
| Total HT validé | 6 962 684,21 EUR |
| Total TVA validé | 831 261,64 EUR |
| TTC source brut | 7 793 980,85 EUR |
| TTC analytique (`HT + TVA`) | 7 793 945,85 EUR |
| Écarts TTC source vs analytique | 35 factures, +1,00 EUR chacune, soit 35,00 EUR d'écart cumulé |
| Répartition des 35 écarts | RETAIL 10, TRANSLOG 9, DIGISERV 9, EQUIPRO 7 |
| Clients manquants rattachés au membre inconnu | 24 factures : RETAIL 7, EQUIPRO 5, TRANSLOG 6, DIGISERV 6 |
| Lignes où TVA diffère sous `ROUND_HALF_EVEN` | 83 (toutes conformes à `ROUND_HALF_UP`) |

Les tableaux de bord doivent utiliser `ttc_analytical_amount`, dont le total est cohérent avec `net + vat`. `ttc_source_amount` reste exposé pour l'audit et la réconciliation des 35 factures signalées ; il ne doit pas être utilisé comme mesure de pilotage par défaut.

## 6. Contrat ETL, insertions, rejeu et corrections

Toutes les écritures sont **sérialisées** : un seul écrivain et un seul rafraîchissement à la fois (verrou d'orchestration ou ordonnancement mono-worker). Aucun scénario concurrent n'est promis par ce contrat.

Séquence d'un lot `LOAD`, dans une transaction (ou une transaction par facture si le volume l'exige, en conservant toujours le couplage fact + trace + file de groupes dans la même transaction) :

1. Résoudre les référentiels `dim_application`, `dim_currency`, `dim_date` (couvrir au minimum toutes les dates de facture et d'échéance présentes ; pour le jeu initial : 01/11/2026 à 30/12/2026), puis `dim_service`, `dim_client`, `dim_supplier`, `dim_status`. Créer le membre `__UNKNOWN__` de chaque application avant de résoudre les factures sans client.
2. Créer `etl_load_batch` (`RUNNING`) avec `dataset_name`, `source_file`, `application_key`, `load_mode = 'LOAD'`.
3. Pour chaque enregistrement source, dans l'ordre du fichier (`source_row_number` 1..n) :
   - contrôler et normaliser la facture ;
   - rechercher la clé `(application_key, invoice_number)` dans `fact_invoice` ;
   - si absente : insérer la facture, marquer le groupe `(invoice_date_key, service_key)` dans `agg_refresh_group` **dans la même transaction**, tracer `ACCEPTED` avec `invoice_key` ;
   - si présente et charge utile identique : ne pas modifier la facture, ne pas marquer de groupe, tracer `DUPLICATE` / `IDENTICAL_REPLAY` avec `invoice_key` existant ;
   - si présente et charge utile différente : ne pas modifier la facture, ne pas marquer de groupe, tracer `DUPLICATE` / `CONFLICTING_DUPLICATE`, créer un `quality_issue` `ERROR` (`resolution = NOT_APPLIED`) ;
   - si l'enregistrement est malformé (date invalide, clé absente, etc.) : ne pas écrire de fait, tracer `REJECTED` avec `invoice_key = NULL` et `invoice_number = NULL` si illisible, créer un `quality_issue` `ERROR` (`resolution = REJECTED`).
4. Créer les `quality_issue` `WARNING` des factures acceptées (écart TTC, client inconnu), rattachés à la trace source.
5. Clôturer le lot (`SUCCEEDED`, `finished_at`, compteurs) ou `FAILED` en cas d'erreur bloquante ; les lignes rejetées sont comptées sans faire échouer les lignes valides.

Chemin **correction contrôlée** (`load_mode = 'CORRECTION'`), distinct du rejeu normal :

- La correction est explicitement autorisée et ne passe pas par la règle « doublon = pas d'écrasement ».
- Dans une même transaction : lire l'ancienne date et l'ancien service de la facture, mettre à jour `fact_invoice` (y compris `last_load_batch_id`), tracer `ACCEPTED` avec `reason_code = 'CONTROLLED_CORRECTION'`, puis marquer dans `agg_refresh_group` le **nouveau** groupe et, s'il diffère, l'**ancien** groupe.
- Une suppression contrôlée marque l'ancien groupe et supprime la facture dans la même transaction ; le groupe ancien sera recalculé à vide lors du rafraîchissement.

Contrôles de fin de lot : nombre de lignes chargées, unicité de la clé naturelle, intégrité référentielle, cohérence des totaux `net`, `vat`, `ttc_analytical` et `ttc_source`, et égalité des compteurs de lot. Les valeurs `code_agence`, `warehouse`, `shipmentReference` et `contractTier` sont hors périmètre de ce chargement.

## 7. États bruts et absence de mapping inter-applications

Les vocabulaires d'état observés sont conservés dans `dim_status` :

| Application | Champ source | Valeurs brutes observées |
|---|---|---|
| RETAIL | `etat` | `REGLEE`, `EMISE`, `EN_COURS` |
| TRANSLOG | `status` | `created`, `paid`, `processing` |
| DIGISERV | `paymentState` | `10`, `20`, `30` |
| EQUIPRO | `reglement` | `N`, `Y`, `W` |

Le référentiel Excel ne définit pas ces statuts de traitement applicatifs. Aucune correspondance n'est supposée entre `paid`, `REGLEE`, `Y` ou `30` : une analyse de répartition par état doit toujours être lue par application et avec le libellé brut. Toute normalisation future devrait être validée par le métier et documentée comme nouveau mapping.

## 8. Factures multilignes et fait de ligne futur

Le schéma actuel est au **grain facture** (`fact_invoice`, unicité `(application_key, invoice_number)`). Les sources du jeu initial étant mono-lignes, leurs attributs de ligne sont conservés dans des colonnes nullable `single_line_label`, `single_line_quantity`, `single_line_unit_price` et `single_line_vat_rate`. Ces colonnes sont **descriptives et non additives** pour la quantité dès que des articles ou unités diffèrent ; elles ne remplacent pas un fait de ligne.

Pour une facture multi-lignes :

- Les totaux d'en-tête restent dans `fact_invoice` (`net_amount`, `vat_amount`, `ttc_source_amount`, `ttc_analytical_amount`). Le nombre de factures reste `COUNT(*)` sur `fact_invoice`.
- Les colonnes `single_line_*` sont laissées `NULL` (le loader ne recopie jamais un total d'en-tête sur plusieurs lignes).
- Un **fait de ligne séparé** `fact_invoice_line` sera introduit dans une phase ultérieure, avec sa propre clé `invoice_line_key`, une clé étrangère `invoice_key` vers `fact_invoice`, ses propres dimensions de ligne (article/libellé, service de ligne si différent) et ses mesures de ligne (`quantity`, `unit_price`, `vat_rate`, `net_amount`, `vat_amount`). Les totaux d'en-tête ne seront **pas** copiés dans ce fait de ligne : ils resteront dans `fact_invoice` pour éviter tout double comptage. Les analyses de lignes utiliseront ce fait dédié, et les analyses de factures resteront sur `fact_invoice`.
- Les XML `DEMO-2026-001` (1 ligne) et `DEMO-2026-002` (2 lignes) illustrent ce cas, sans être importés.

## 9. Encaissements et distinction avec les montants facturés

Les sources ne fournissent **aucune transaction d'encaissement** : ni date de paiement, ni montant reçu, ni moyen de paiement, ni lettre de règlement. En particulier :

- `paymentState`, `status`, `etat` et `reglement` sont des **états bruts de facture** conservés dans `dim_status` ; ils ne permettent pas de calculer un montant encaissé et ne doivent pas être interprétés comme un paiement effectif (notamment `EQUIPRO N/Y/W` et `DIGISERV 10/20/30`).
- `due_date_key` est une **échéance contractuelle**, pas une date de règlement.
- Les montants de `fact_invoice` mesurent le **facturé**, pas l'encaissé.

Si des données de paiement sont fournies ultérieurement, elles devront alimenter un fait séparé (`fact_payment`), au grain du paiement ou de l'événement d'encaissement, avec sa propre date et son propre montant, relié le cas échéant à la facture par un identifiant fourni. Il ne faudra jamais additionner encaissements et montants facturés dans un même indicateur, ni déduire un encaissement d'un simple changement de statut.

## 10. Contrat d'analyse et de tableau de bord

Indicateurs de référence (périmètre = factures filtrées, devise EUR, période définie sur la date de facture sauf mention contraire) :

| Indicateur | Définition | Fenêtre / filtre |
|---|---|---|
| Volume facturé | `COUNT(*)` | par date, application, service, client, fournisseur, état brut |
| Montant HT | `SUM(net_amount)` | même périmètre |
| Montant TVA | `SUM(vat_amount)` | même périmètre |
| Montant TTC analytique | `SUM(ttc_analytical_amount)` | mesure de pilotage |
| TTC source | `SUM(ttc_source_amount)` | audit uniquement ; écart avec le TTC analytique à signaler |
| Panier moyen | `SUM(net_amount) / COUNT(*)` | recalculé, non moyenné |
| Taux de TVA moyen | `SUM(vat_amount) / SUM(net_amount)` | recalculé sur les composantes |
| Quantité mono-ligne | `SUM(single_line_quantity)` sous réserve de filtrer un même article/une même unité | descriptive, jamais assimilée à un volume de factures ; non additive sans qualification |

Règles de lecture du tableau de bord :

- Toujours utiliser `ttc_analytical_amount` pour les montants TTC affichés ; afficher l'avertissement des 35 écarts source (35,00 EUR au total) dans la couche qualité/audit.
- Afficher les états par application et libellé brut, sans fusion sémantique.
- Les comparaisons clients/fournisseurs se font dans une même application ; aucun rapprochement inter-applications n'est autorisé par le modèle.
- Les analyses calendaires suivent la hiérarchie `année → trimestre → mois → jour` ; les échéances utilisent un rôle de date distinct de la date de facture.
- Les cinq opérations OLAP se transposent ainsi : drill-down `année → mois → jour` sur `dim_date` ; roll-up inverse ; slice en fixant `application_code` ou `calendar_year` ; dice en combinant période, applications et services ; pivot mois × services (ou applications) avec les mesures additives.

## 11. SCD (dimensions à évolution lente)

Choix retenu pour cette phase : **SCD type 1** pour toutes les dimensions, avec mise à jour par clé naturelle lors du chargement.

Justification : les sources ne fournissent ni date d'effet, ni instantané historique, ni attribut d'adresse ou de catégorie à historiser ; les seuls attributs descriptifs disponibles sont des noms et codes stables. Un type 2 ne pourrait pas être alimenté fidèlement sans inventer des périodes de validité. Les analyses historiques des **faits** restent justes car chaque facture conserve ses clés et ses mesures ; seule l'évolution future d'un libellé de dimension écraserait l'ancienne valeur.

Évolution cible si un historique de référentiel devient disponible : appliquer le **SCD type 2** en priorité à `dim_client` et `dim_supplier` (et à `dim_service` si le périmètre de service évolue), avec clé technique distincte par version, `valid_from`, `valid_to`, `is_current` et résolution de la clé à la date de la facture. `dim_date` est immuable ; `dim_application`, `dim_currency` et les vocabulaires bruts restent en type 1 ou référentiel. Le DDL actuel ne comporte pas ces colonnes historiques, conformément au périmètre (aucun historique source disponible).

## 12. Groupes affectés et rafraîchissement sérialisé

L'identité d'un groupe affecté est le couple **`(date_key de facture, service_key)`**, matérialisé par la clé primaire de `agg_refresh_group`. Ce groupe correspondra 1:1 à une ligne de l'agrégat futur `date × service` ; il ne dépend pas de la date d'échéance ni de l'application (le service est déjà rattaché à une application).

Choix de conception : **file minimale** où la présence d'une ligne signifie « groupe sale », avec `first_marked_at` et `last_marked_at`, et **journal des rafraîchissements commits** `agg_refresh_run`. Les écrivains et les rafraîchissements sont sérialisés : aucun rafraîchissement concurrent, aucune promesse de cohérence fondée sur une comparaison de versions. Les marquages et les recalculs sont couplés par transaction.

### 12.1 Protocole d'écriture (insertion et correction)

- **Insertion acceptée** : dans la même transaction que l'`INSERT INTO fact_invoice` et de la trace `ACCEPTED`, exécuter :
  `INSERT INTO agg_refresh_group (date_key, service_key, first_marked_at, last_marked_at) VALUES (?, ?, NOW(6), NOW(6)) ON DUPLICATE KEY UPDATE last_marked_at = NOW(6);`
- **Rejeu identique** : aucune écriture dans `fact_invoice` et aucun marquage dans `agg_refresh_group`.
- **Doublon conflictuel** : aucune écriture dans `fact_invoice` et aucun marquage ; trace `DUPLICATE` + `quality_issue` `ERROR`.
- **Correction contrôlée** (`load_mode = CORRECTION`) : dans une même transaction, lire l'ancien `(invoice_date_key, service_key)`, mettre à jour `fact_invoice`, marquer le nouveau groupe et, s'il diffère, l'ancien groupe avec le même `INSERT ... ON DUPLICATE KEY UPDATE`. Tracer `ACCEPTED` avec `reason_code = 'CONTROLLED_CORRECTION'`.
- **Suppression contrôlée** : dans une même transaction, marquer l'ancien groupe puis supprimer la facture.

Ainsi, une correction qui déplace une facture d'un jour ou d'un service vers un autre laisse **les deux groupes** dans la file : l'ancien devient potentiellement vide et devra voir sa ligne de synthèse supprimée, le nouveau devra être recalculé.

### 12.2 Protocole de rafraîchissement

Toutes les opérations ci-dessous s'exécutent dans la transaction de rafraîchissement, sous le verrou de sérialisation :

- **Incrémental** : lire les groupes présents dans `agg_refresh_group`, recalculer pour chacun l'agrégat cible depuis `fact_invoice` ; si le groupe n'a plus aucune facture, **supprimer** sa ligne d'agrégat ; sinon mettre à jour/insérer la ligne d'agrégat. Supprimer les lignes de file traitées, puis insérer la ligne `agg_refresh_run` (`refresh_mode = 'INCREMENTAL'`, `started_at`, `committed_at = NOW(6)`, `processed_group_count`) dans la même transaction.
- **Complet** : recalculer tous les groupes depuis `fact_invoice`, supprimer les lignes d'agrégat devenues vides, vider la file des groupes inclus dans ce recalcul, puis insérer `agg_refresh_run` (`refresh_mode = 'FULL'`) dans la même transaction.
- Un échec ou un rollback laisse la file intacte et ne laisse aucune métadonnée de rafraîchissement commitée : `agg_refresh_run` ne contient que des rafraîchissements réellement validés.

Les tables d'agrégats matérialisés, les index secondaires et le partitionnement ne sont pas créés dans cette phase ; ils relèvent de la phase de matérialisation et d'expérimentation.

## 13. Limites et hors-périmètre

- Pas de fait d'encaissement (données absentes) ; pas de conversion de devise.
- Pas de clé acheteur inter-applications (BT-46/48 absents) ; les 250 noms ne sont pas fusionnés.
- Pas de code catégorie TVA BT-151 dans les 5 000 factures ; colonne réservée à `NULL`.
- Pas de fait de ligne dans cette phase : les attributs mono-ligne sont nullable dans `fact_invoice` ; un fait `fact_invoice_line` séparé, relié par `invoice_key`, est prévu ultérieurement sans recopie des totaux d'en-tête.
- Pas d'import des deux XML d'exemple ; ils documentent uniquement le cas multiligne.
- Pas d'historisation SCD type 2 tant qu'aucun historique source n'est fourni.
- Pas de rafraîchissement concurrent : écrivains et rafraîchissements sont sérialisés.
- Pas d'index d'expérimentation, de partitionnement ni de tables d'agrégats matérialisés dans ce DDL : seules les contraintes d'intégrité (PK, clés naturelles, FK) sont déclarées ; les index de performance seront évalués dans une phase distincte.
