-- INVOFLOW — index secondaires candidats et strategie retenue (MySQL 8.0+)
-- Contrat : docs/model.md (sections 4 et 13).
--
-- Ce script est un DDL de schema : il ne cree ni ne selectionne de base de
-- donnees. Il s'applique dans la base configuree par l'appelant
-- (MYSQL_DATABASE) via db.prepare_database ou mysql, une fois le schema
-- sql/01_warehouse.sql en place. Les creations sont idempotentes : une
-- verification dans information_schema.statistics (limitee a DATABASE())
-- evite une erreur si l'index existe deja.
--
-- Role isole dans l'experience
-- ----------------------------
-- Ce fichier est la phase « indexation » : il s'applique apres les mesures
-- « a la demande sans index secondaire » (baseline = PK, uniques et index de
-- cles etrangeres crees par sql/01_warehouse.sql) et avant l'application de
-- sql/04_aggregates.sql (phase « pre-calcul selectif »). Les requetes
-- analytiques et les paires brutes/synthese equivalentes sont dans
-- sql/02_analytics.sql ; le recalcul est dans invoflow/refresh.py.
--
-- Aucune mesure de temps, de plan ou de stockage n'est revendiquee dans ce
-- script. Les formulations « doit », « attendu » ou « hypothese » ci-dessous
-- sont des hypotheses a confronter aux EXPLAIN, aux temps d'execution et aux
-- octets mesures sur 5 000 puis 500 000 factures.
--
-- Candidats examines
-- ------------------
-- C1  (invoice_date_key, service_key, net_amount, vat_amount,
--      ttc_analytical_amount, ttc_source_amount) — RETENU.
--      Hypothese : index couvrant des requetes brutes jour x service et des
--      roll-ups mois/annee/services/applications (paires bench_b01, bench_b02,
--      bench_b03). Le filtre de periode sur dim_date doit fournir une plage
--      sur invoice_date_key, et les mesures devraient etre lues dans l'index
--      sans retour a la table si l'optimiseur retient ce plan. Le meme prefixe
--      (invoice_date_key, service_key) doit aussi servir le rafraichissement
--      incremental cible.
--      Cout attendu : large sur 500 000 factures (plusieurs colonnes de
--      mesures dupliquees dans l'index) mais il evite plusieurs index etroits
--      sur le meme axe. Le cout exact en octets sera releve via
--      information_schema.TABLES/STATISTICS lors de la campagne 500 000 ;
--      aucun chiffre n'est avance ici sans mesure.
-- C2  (invoice_date_key, service_key) — REJETE.
--      Prefixe strict de C1 : index etroit redondant par construction une fois
--      C1 retenu.
-- C3  (application_key, status_key, invoice_date_key) — REJETE.
--      Hypothese : trois etats bruts par application donnent une faible
--      selectivite ; les requetes de repartition par etat (repli detail,
--      bench_b04) lisent tout le fait et ont besoin des mesures, absentes de
--      cet index. Le gain attendu est juge marginal face au cout d'ecriture
--      supplementaire, a confirmer par mesure.
-- C4  (application_key, client_key, invoice_date_key) — REJETE.
--      L'index de cle etrangere existant (client_key, application_key)
--      repond deja aux recherches d'un client precis. Hypothese : l'evolution
--      de l'activite de tous les clients (repli detail, bench_b05) reste un
--      balayage global dont les mesures ne sont pas couvertes, donc le gain
--      attendu de cet index est faible.
-- C5  (application_key, supplier_key, invoice_date_key) — REJETE.
--      16 couples (application, fournisseur) seulement : selectivite tres
--      faible attendue, et mesures non couvertes pour bench_b06.
-- C6  index sur due_date_key, currency_code, last_load_batch_id — REJETE.
--      Ils existent deja comme index de cles etrangeres dans sql/01_warehouse.sql
--      et ne servent pas les filtres analytiques (l'echeance n'est jamais
--      confondue avec la date de facture).
--
-- La synthese retenue est agg_invoice_date_service (sql/04_aggregates.sql) :
-- pour l'axe date x service, l'hypothese est qu'elle remplace un balayage du
-- fait par la lecture de quelques centaines/milliers de lignes additives,
-- sans index couvrant geant, et se rafraichit par groupes. Les axes etat,
-- client et fournisseur restent volontairement en repli detail (paires
-- *_summary_fallback dans sql/02_analytics.sql) tant qu'un cuboid dedie n'est
-- pas justifie par les mesures.

SET @invoflow_c1_exists = (
  SELECT COUNT(*)
  FROM information_schema.statistics
  WHERE table_schema = DATABASE()
    AND table_name = 'fact_invoice'
    AND index_name = 'idx_fact_invoice_date_service_cover'
);

SET @invoflow_c1_sql = IF(
  @invoflow_c1_exists = 0,
  'ALTER TABLE fact_invoice ADD INDEX idx_fact_invoice_date_service_cover '
  '(invoice_date_key, service_key, net_amount, vat_amount, '
  'ttc_analytical_amount, ttc_source_amount)',
  'DO 0'
);

PREPARE invoflow_c1_stmt FROM @invoflow_c1_sql;
EXECUTE invoflow_c1_stmt;
DEALLOCATE PREPARE invoflow_c1_stmt;

-- Note d'experimentation : pour rejouer la baseline sans index secondaire sur
-- une base jetable, executer manuellement
--   DROP INDEX idx_fact_invoice_date_service_cover ON fact_invoice;
-- puis reappliquer ce script. Ne jamais l'executer sur la base de production.
