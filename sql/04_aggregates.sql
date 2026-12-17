-- INVOFLOW — synthese materialisee retenue (MySQL 8.0+, InnoDB, utf8mb4)
-- Contrat : docs/model.md (sections 4.3, 10 et 12).
--
-- Ce script est un DDL de schema : il ne cree ni ne selectionne de base de
-- donnees. Il s'applique dans la base configuree par l'appelant
-- (MYSQL_DATABASE, `invoflow` par defaut) via :
--   python -m invoflow.refresh apply-ddl --ddl sql/04_aggregates.sql
-- ou via db.prepare_database.
--
-- Choix de materialisation selective
-- ----------------------------------
-- Le grain du fait est la facture (fact_invoice). Les axes metier utiles sont :
--   * le temps (dim_date : annee -> trimestre -> mois -> jour) ;
--   * l'organisation (application -> service) ;
--   * le tiers client (application -> client) ;
--   * le tiers fournisseur (application -> code fournisseur) ;
--   * l'etat brut (application -> libelle brut).
-- Le treillis approuve comporte 96 cuboids :
--   * temps : 4 options dont All ;
--   * activite : 3 options dont All ;
--   * etat brut, client et fournisseur : 2 options chacun (axe present ou All) ;
-- soit 4 x 3 x 2 x 2 x 2 = 96 regroupements.
-- Le comptage 2^5 = 32 ne s'applique qu'a une lecture aplatie en 5 axes
-- binaires (un seul niveau par axe) et ne represente pas le treillis approuve
-- avec les options hierarchiques temps et activite. Le pre-calcul integral
-- dupliquerait donc l'essentiel du fait tout en coutant 96 maintenances a
-- chaque lot.
--
-- Seul le cuboid (date de facture, service) est materialise ici :
--   agg_invoice_date_service, une ligne par groupe (date_key, service_key).
-- C'est exactement l'identite de groupe de agg_refresh_group (docs/model.md,
-- section 12), donc une ligne de file = une ligne de synthese a recalculer.
-- Justification :
--   * il repond aux volumes/montants par jour, mois, annee, application et
--     service, ainsi qu'aux pivots mois x services et aux comparaisons
--     d'activites sur une periode ;
--   * son nombre de groupes reste faible : au plus 30 x 8 = 240 sur le jeu
--     initial, et de l'ordre de 365 x 8 = 2 920 sur une annee de volumetrie
--     etendue, pour 5 mesures additives par ligne ;
--   * il ne contient que des mesures additives (COUNT, SUM) : les roll-ups
--     vers mois/annee/application/services se derivent par SUM/CAST sans
--     moyenne de moyennes ni comptage distinct ;
--   * les axes etat brut, client et fournisseur ne sont pas couverts par ce
--     cuboid. Leurs requetes gardent le detail (fact_invoice) comme chemin de
--     repli explicite, sans inventer de table de synthese non justifiee.
--
-- Les mesures stockees sont les composantes additives du contrat :
--   invoice_count, net_amount, vat_amount, ttc_analytical_amount,
--   ttc_source_amount.
-- `ttc_analytical_amount` est conserve distinct de `net_amount + vat_amount`
-- pour rester strictement comparable aux SUM de fact_invoice ; il est toujours
-- egal a net_amount + vat_amount (contrainte de coherence ci-dessous).
-- Aucune moyenne, aucun ratio et aucune quantite mono-ligne non additive ne
-- sont stockes : un ratio se recalcule a la demande depuis les sommes.
--
-- Aucun trigger, aucun EVENT MySQL ni rafraichissement automatique n'est cree
-- par ce script : le recalcul est toujours declenche explicitement par
-- `python -m invoflow.refresh full|incremental` (ou son API Python).

CREATE TABLE IF NOT EXISTS agg_invoice_date_service (
  date_key               INT UNSIGNED      NOT NULL,
  service_key            SMALLINT UNSIGNED NOT NULL,
  invoice_count          BIGINT UNSIGNED   NOT NULL,
  net_amount             DECIMAL(24,2)     NOT NULL,
  vat_amount             DECIMAL(24,2)     NOT NULL,
  ttc_analytical_amount  DECIMAL(24,2)     NOT NULL,
  ttc_source_amount      DECIMAL(24,2)     NOT NULL,
  refreshed_at           DATETIME(6)       NOT NULL,
  PRIMARY KEY (date_key, service_key),
  KEY idx_agg_invoice_by_service (service_key, date_key),
  CONSTRAINT fk_agg_invoice_date
    FOREIGN KEY (date_key) REFERENCES dim_date (date_key),
  CONSTRAINT fk_agg_invoice_service
    FOREIGN KEY (service_key) REFERENCES dim_service (service_key),
  CONSTRAINT ck_agg_invoice_count CHECK (invoice_count > 0),
  CONSTRAINT ck_agg_invoice_amounts CHECK (
    net_amount >= 0
    AND vat_amount >= 0
    AND ttc_source_amount >= 0
    AND ttc_analytical_amount = net_amount + vat_amount
  )
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
