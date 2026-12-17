-- INVOFLOW — schema en etoile (MySQL 8.0+, InnoDB, utf8mb4)
-- Contrat detaille : docs/model.md
--
-- Ce script est un DDL de schema : il ne cree ni ne selectionne de base de
-- donnees. Le loader ou la validation isolee l'execute dans la base choisie
-- par l'appelant (MYSQL_DATABASE=invoflow par defaut) avec des privileges
-- limites a cette base.
--
-- Perimetre de cette phase :
--   * dimensions et fait facture au grain facture ;
--   * trace par enregistrement source, lots et messages de qualite ;
--   * file minimale des groupes affectes (jour x service) et metadonnees
--     des rafraichissements commits.
-- Les index secondaires d'experimentation, le partitionnement et les tables
-- d'agregats materialises sont volontairement reserves a une phase distincte.
-- Seules les cles primaires, cles naturelles uniques et cles etrangeres sont
-- declarees ici.

-- ---------------------------------------------------------------------------
-- Dimensions
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS dim_application (
  application_key   SMALLINT UNSIGNED NOT NULL AUTO_INCREMENT,
  application_code  VARCHAR(16)       NOT NULL,
  activity_label    VARCHAR(64)       NOT NULL,
  source_format     ENUM('CSV', 'JSON') NOT NULL,
  PRIMARY KEY (application_key),
  UNIQUE KEY uq_application_code (application_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS dim_date (
  date_key         INT UNSIGNED      NOT NULL,
  full_date        DATE              NOT NULL,
  calendar_year    SMALLINT UNSIGNED NOT NULL,
  calendar_quarter TINYINT UNSIGNED  NOT NULL,
  calendar_month   TINYINT UNSIGNED  NOT NULL,
  month_name       VARCHAR(16)       NOT NULL,
  day_of_month     TINYINT UNSIGNED  NOT NULL,
  iso_week         TINYINT UNSIGNED  NOT NULL,
  day_of_week      TINYINT UNSIGNED  NOT NULL COMMENT '1 = lundi, 7 = dimanche',
  day_name         VARCHAR(16)       NOT NULL,
  is_weekend       TINYINT(1)        NOT NULL,
  PRIMARY KEY (date_key),
  UNIQUE KEY uq_dim_date_full_date (full_date),
  CONSTRAINT ck_dim_date_is_weekend CHECK (is_weekend IN (0, 1))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS dim_currency (
  currency_code  CHAR(3)     NOT NULL,
  currency_label VARCHAR(32) NOT NULL,
  PRIMARY KEY (currency_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS dim_service (
  service_key     SMALLINT UNSIGNED NOT NULL AUTO_INCREMENT,
  application_key SMALLINT UNSIGNED NOT NULL,
  service_name    VARCHAR(64)       NOT NULL,
  source_field    VARCHAR(32)       NOT NULL,
  PRIMARY KEY (service_key),
  UNIQUE KEY uq_service_natural (application_key, service_name),
  UNIQUE KEY uq_service_application (service_key, application_key),
  CONSTRAINT fk_service_application
    FOREIGN KEY (application_key) REFERENCES dim_application (application_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS dim_client (
  client_key      INT UNSIGNED      NOT NULL AUTO_INCREMENT,
  application_key SMALLINT UNSIGNED NOT NULL,
  client_name     VARCHAR(128)      NOT NULL,
  is_unknown      TINYINT(1)        NOT NULL DEFAULT 0,
  PRIMARY KEY (client_key),
  UNIQUE KEY uq_client_natural (application_key, client_name),
  UNIQUE KEY uq_client_application (client_key, application_key),
  CONSTRAINT ck_client_is_unknown CHECK (is_unknown IN (0, 1)),
  CONSTRAINT fk_client_application
    FOREIGN KEY (application_key) REFERENCES dim_application (application_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS dim_supplier (
  supplier_key    SMALLINT UNSIGNED NOT NULL AUTO_INCREMENT,
  application_key SMALLINT UNSIGNED NOT NULL,
  supplier_code   VARCHAR(64)       NOT NULL,
  supplier_name   VARCHAR(128)      NOT NULL,
  PRIMARY KEY (supplier_key),
  UNIQUE KEY uq_supplier_natural (application_key, supplier_code),
  UNIQUE KEY uq_supplier_application (supplier_key, application_key),
  CONSTRAINT fk_supplier_application
    FOREIGN KEY (application_key) REFERENCES dim_application (application_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS dim_status (
  status_key      SMALLINT UNSIGNED NOT NULL AUTO_INCREMENT,
  application_key SMALLINT UNSIGNED NOT NULL,
  raw_status      VARCHAR(32)       NOT NULL,
  source_field    VARCHAR(32)       NOT NULL,
  PRIMARY KEY (status_key),
  UNIQUE KEY uq_status_natural (application_key, raw_status),
  UNIQUE KEY uq_status_application (status_key, application_key),
  CONSTRAINT fk_status_application
    FOREIGN KEY (application_key) REFERENCES dim_application (application_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ---------------------------------------------------------------------------
-- Lots et trace par enregistrement source
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS etl_load_batch (
  load_batch_id   BIGINT UNSIGNED  NOT NULL AUTO_INCREMENT,
  dataset_name    VARCHAR(64)      NOT NULL COMMENT 'identifiant logique du jeu charge',
  source_file     VARCHAR(255)     NOT NULL,
  application_key SMALLINT UNSIGNED NOT NULL,
  load_mode       ENUM('LOAD', 'CORRECTION') NOT NULL DEFAULT 'LOAD',
  file_sha256     CHAR(64)         NULL,
  started_at      DATETIME(6)      NOT NULL,
  finished_at     DATETIME(6)      NULL,
  status          ENUM('RUNNING', 'SUCCEEDED', 'FAILED') NOT NULL DEFAULT 'RUNNING',
  rows_read       INT UNSIGNED     NOT NULL DEFAULT 0,
  rows_accepted   INT UNSIGNED     NOT NULL DEFAULT 0,
  rows_rejected   INT UNSIGNED     NOT NULL DEFAULT 0,
  rows_duplicate  INT UNSIGNED     NOT NULL DEFAULT 0,
  PRIMARY KEY (load_batch_id),
  CONSTRAINT fk_batch_application
    FOREIGN KEY (application_key) REFERENCES dim_application (application_key),
  CONSTRAINT ck_batch_row_counts CHECK (
    rows_read = rows_accepted + rows_rejected + rows_duplicate
  )
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ---------------------------------------------------------------------------
-- Table de faits : une ligne par facture
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS fact_invoice (
  invoice_key            BIGINT UNSIGNED   NOT NULL AUTO_INCREMENT,
  application_key        SMALLINT UNSIGNED NOT NULL,
  invoice_number         VARCHAR(64)       NOT NULL,
  invoice_date_key       INT UNSIGNED      NOT NULL,
  due_date_key           INT UNSIGNED      NULL,
  service_key            SMALLINT UNSIGNED NOT NULL,
  client_key             INT UNSIGNED      NOT NULL,
  supplier_key           SMALLINT UNSIGNED NOT NULL,
  status_key             SMALLINT UNSIGNED NOT NULL,
  currency_code          CHAR(3)           NOT NULL,
  document_type_code     CHAR(3)           NOT NULL,
  vat_category_code      CHAR(1)           NULL COMMENT 'BT-151 ; absent des sources 5000, NULL',
  -- Attributs de la ligne unique du jeu source actuel uniquement.
  -- NULL pour une facture multi-lignes ou chargee au seul niveau en-tete.
  single_line_label      VARCHAR(255)      NULL,
  single_line_quantity   DECIMAL(12,3)     NULL,
  single_line_unit_price DECIMAL(15,4)     NULL,
  single_line_vat_rate   DECIMAL(5,2)      NULL,
  net_amount             DECIMAL(15,2)     NOT NULL,
  vat_amount             DECIMAL(15,2)     NOT NULL,
  ttc_source_amount      DECIMAL(15,2)     NOT NULL COMMENT 'TTC brut de la source, conserve pour audit',
  ttc_analytical_amount  DECIMAL(15,2)
    GENERATED ALWAYS AS (net_amount + vat_amount) STORED
    COMMENT 'TTC analytique = HT + TVA valides',
  last_load_batch_id     BIGINT UNSIGNED   NOT NULL,
  created_at             TIMESTAMP         NOT NULL DEFAULT CURRENT_TIMESTAMP,
  updated_at             TIMESTAMP         NOT NULL DEFAULT CURRENT_TIMESTAMP
                                             ON UPDATE CURRENT_TIMESTAMP,
  PRIMARY KEY (invoice_key),
  UNIQUE KEY uq_fact_invoice (application_key, invoice_number),
  CONSTRAINT fk_fact_application
    FOREIGN KEY (application_key) REFERENCES dim_application (application_key),
  CONSTRAINT fk_fact_service_application
    FOREIGN KEY (service_key, application_key)
    REFERENCES dim_service (service_key, application_key),
  CONSTRAINT fk_fact_client_application
    FOREIGN KEY (client_key, application_key)
    REFERENCES dim_client (client_key, application_key),
  CONSTRAINT fk_fact_supplier_application
    FOREIGN KEY (supplier_key, application_key)
    REFERENCES dim_supplier (supplier_key, application_key),
  CONSTRAINT fk_fact_status_application
    FOREIGN KEY (status_key, application_key)
    REFERENCES dim_status (status_key, application_key),
  CONSTRAINT fk_fact_invoice_date
    FOREIGN KEY (invoice_date_key) REFERENCES dim_date (date_key),
  CONSTRAINT fk_fact_due_date
    FOREIGN KEY (due_date_key) REFERENCES dim_date (date_key),
  CONSTRAINT fk_fact_currency
    FOREIGN KEY (currency_code) REFERENCES dim_currency (currency_code),
  CONSTRAINT fk_fact_batch
    FOREIGN KEY (last_load_batch_id) REFERENCES etl_load_batch (load_batch_id),
  CONSTRAINT ck_fact_single_line_quantity
    CHECK (single_line_quantity IS NULL OR single_line_quantity >= 0),
  CONSTRAINT ck_fact_single_line_unit_price
    CHECK (single_line_unit_price IS NULL OR single_line_unit_price >= 0),
  CONSTRAINT ck_fact_single_line_vat_rate
    CHECK (single_line_vat_rate IS NULL OR (single_line_vat_rate >= 0 AND single_line_vat_rate <= 100)),
  CONSTRAINT ck_fact_amounts CHECK (
    net_amount >= 0 AND vat_amount >= 0 AND ttc_source_amount >= 0
  )
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Une ligne par enregistrement d'entree, keye par lot et position source.
-- invoice_key et invoice_number restent NULL pour une ligne malformee.
CREATE TABLE IF NOT EXISTS etl_source_record (
  load_batch_id     BIGINT UNSIGNED  NOT NULL,
  source_row_number BIGINT UNSIGNED  NOT NULL COMMENT 'position 1-based dans le fichier source',
  invoice_key       BIGINT UNSIGNED  NULL,
  invoice_number    VARCHAR(64)      NULL,
  disposition       ENUM('ACCEPTED', 'REJECTED', 'DUPLICATE') NOT NULL,
  reason_code       VARCHAR(48)      NULL,
  recorded_at       DATETIME(6)      NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  PRIMARY KEY (load_batch_id, source_row_number),
  CONSTRAINT fk_source_record_batch
    FOREIGN KEY (load_batch_id) REFERENCES etl_load_batch (load_batch_id),
  CONSTRAINT fk_source_record_invoice
    FOREIGN KEY (invoice_key) REFERENCES fact_invoice (invoice_key)
    ON DELETE SET NULL,
  CONSTRAINT ck_source_record_row_number CHECK (source_row_number >= 1),
  CONSTRAINT ck_source_record_reason
    CHECK (disposition = 'ACCEPTED' OR reason_code IS NOT NULL)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ---------------------------------------------------------------------------
-- Messages de qualite, rattaches a la trace de l'enregistrement source
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS quality_issue (
  issue_id         BIGINT UNSIGNED  NOT NULL AUTO_INCREMENT,
  load_batch_id    BIGINT UNSIGNED  NOT NULL,
  source_row_number BIGINT UNSIGNED NOT NULL,
  rule_code        VARCHAR(48)      NOT NULL,
  severity         ENUM('INFO', 'WARNING', 'ERROR') NOT NULL,
  field_name       VARCHAR(64)      NOT NULL DEFAULT '',
  source_value     VARCHAR(255)     NULL,
  expected_value   VARCHAR(255)     NULL,
  message          VARCHAR(512)     NOT NULL,
  resolution       ENUM('RETAINED', 'RECALCULATED', 'UNKNOWN_MEMBER', 'REJECTED', 'NOT_APPLIED') NOT NULL,
  detected_at      DATETIME(6)      NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  PRIMARY KEY (issue_id),
  UNIQUE KEY uq_quality_issue_dedupe (
    load_batch_id, source_row_number, rule_code, field_name
  ),
  CONSTRAINT fk_quality_source_record
    FOREIGN KEY (load_batch_id, source_row_number)
    REFERENCES etl_source_record (load_batch_id, source_row_number)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ---------------------------------------------------------------------------
-- File minimale des groupes affectes et metadonnees des rafraichissements
-- ---------------------------------------------------------------------------

-- Metadonnees des rafraichissements effectivement commits. Une ligne n'est
-- ecrite que dans la transaction de rafraichissement qui la valide.
CREATE TABLE IF NOT EXISTS agg_refresh_run (
  refresh_run_id        BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
  refresh_mode          ENUM('FULL', 'INCREMENTAL') NOT NULL,
  started_at            DATETIME(6)     NOT NULL,
  committed_at          DATETIME(6)     NOT NULL,
  processed_group_count INT UNSIGNED    NOT NULL,
  PRIMARY KEY (refresh_run_id),
  CONSTRAINT ck_refresh_run_committed CHECK (committed_at >= started_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- Presence d'une ligne = groupe (date de facture x service) a rafraichir.
-- La file est alimentee dans la meme transaction que les ecritures de faits.
CREATE TABLE IF NOT EXISTS agg_refresh_group (
  date_key        INT UNSIGNED      NOT NULL,
  service_key     SMALLINT UNSIGNED NOT NULL,
  first_marked_at DATETIME(6)       NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  last_marked_at  DATETIME(6)       NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
  PRIMARY KEY (date_key, service_key),
  CONSTRAINT fk_refresh_group_date
    FOREIGN KEY (date_key) REFERENCES dim_date (date_key),
  CONSTRAINT fk_refresh_group_service
    FOREIGN KEY (service_key) REFERENCES dim_service (service_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
