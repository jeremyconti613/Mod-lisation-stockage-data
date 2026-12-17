-- INVOFLOW — catalogue de requetes analytiques OLAP et paires comparables
-- Contrat : docs/model.md (sections 2.1, 4.3, 10 et 12).
--
-- Ce fichier ne contient que des SELECT : il ne modifie ni le schema ni les
-- donnees et ne cree ni base ni table. Il s'execute dans la base configuree
-- par l'appelant (MYSQL_DATABASE, `invoflow` par defaut). Chaque instruction
-- est numerotee et terminee par un point-virgule.
--
-- Format lisible par un outil (lignes de commentaire placees juste avant
-- chaque SELECT, avec les prefixes indiques ci-dessous) :
--   [name] identifiant unique de requete ;
--   [query_id] Q01..Q11 pour les requetes OLAP, B01..B06 pour le benchmark ;
--   [pair] identifiant de paire, uniquement pour les paires comparables ;
--   [variant] raw | summary | summary_fallback ;
--   [accesses] detail | agg_invoice_date_service | detail_fallback.
-- Les marqueurs reels sont les memes mots precedes de deux tirets, suivis de
-- deux-points et de la valeur (voir la premiere requete).
--
-- Regles communes :
--   * devise EUR unique, montants factures (jamais des encaissements) ;
--   * TTC de pilotage = ttc_analytical_amount = net_amount + vat_amount ;
--     ttc_source_amount n'est expose que pour l'audit/rapprochement ;
--   * aucun regroupement semantique inter-applications des etats bruts ;
--   * les quantites mono-ligne ne sont jamais additionnees comme un volume ;
--   * chaque requete a un ORDER BY final deterministe (cles de tri uniques)
--     pour rendre les comparaisons exactes entre variantes reproductibles ;
--   * les variantes `summary` lisent agg_invoice_date_service apres un
--     rafraichissement FULL ou INCREMENTAL commite (sql/04_aggregates.sql,
--     invoflow/refresh.py). Elles sont exactement equivalentes aux variantes
--     `raw` du meme `pair`, colonne par colonne et ligne par ligne ;
--   * les variantes `summary_fallback` portent sur un axe absent de la
--     synthese (etat brut, client, fournisseur) : elles retombent
--     explicitement sur le detail fact_invoice et doivent donc rester
--     equivalentes aux variantes `raw` correspondantes.
--
-- Requetes OLAP significatives (Q01..Q11)
--   Q01-Q03 : drill-down annee -> mois -> jour sur dim_date ;
--   Q04     : roll-up service -> application -> total (WITH ROLLUP) ;
--   Q05     : slice sur un seul axe (annee 2026 fixee) ;
--   Q06     : dice (periode, deux applications, deux services) ;
--   Q07     : pivot mois x services avec mesures additives ;
--   Q08-Q10 : etats bruts par application, top clients, fournisseurs par mois ;
--   Q11     : controle qualite des ecarts TTC source vs analytique.
--
-- Paires comparables pour le benchmark (B01..B06)
--   B01 raw/summary          : mois x application x service ;
--   B02 raw/summary          : totaux annuels ;
--   B03 raw/summary          : totaux application x service ;
--   B04 raw/summary_fallback : etats bruts par application (repli detail) ;
--   B05 raw/summary_fallback : activite clients (repli detail) ;
--   B06 raw/summary_fallback : activite fournisseurs (repli detail).
-- Les mesures stockees etant purement additives, les variantes summary
-- regroupent les lignes de synthese avec SUM/CAST sans moyenne de moyennes ni
-- COUNT(DISTINCT) sur des groupes pre-agreges.

-- ---------------------------------------------------------------------------
-- Q01 — Drill-down, niveau annee
-- ---------------------------------------------------------------------------
-- name: olap_q01_drill_down_year
-- query_id: Q01
-- variant: raw
-- accesses: detail
SELECT
  d.calendar_year,
  CAST(COUNT(*) AS UNSIGNED) AS invoice_count,
  CAST(SUM(f.net_amount) AS DECIMAL(24, 2)) AS net_amount,
  CAST(SUM(f.vat_amount) AS DECIMAL(24, 2)) AS vat_amount,
  CAST(SUM(f.ttc_analytical_amount) AS DECIMAL(24, 2)) AS ttc_analytical_amount,
  CAST(SUM(f.ttc_source_amount) AS DECIMAL(24, 2)) AS ttc_source_amount
FROM fact_invoice AS f
JOIN dim_date AS d ON d.date_key = f.invoice_date_key
GROUP BY d.calendar_year
ORDER BY d.calendar_year;

-- ---------------------------------------------------------------------------
-- Q02 — Drill-down, niveau annee -> mois
-- ---------------------------------------------------------------------------
-- name: olap_q02_drill_down_year_month
-- query_id: Q02
-- variant: raw
-- accesses: detail
SELECT
  d.calendar_year,
  d.calendar_month,
  d.month_name,
  CAST(COUNT(*) AS UNSIGNED) AS invoice_count,
  CAST(SUM(f.net_amount) AS DECIMAL(24, 2)) AS net_amount,
  CAST(SUM(f.vat_amount) AS DECIMAL(24, 2)) AS vat_amount,
  CAST(SUM(f.ttc_analytical_amount) AS DECIMAL(24, 2)) AS ttc_analytical_amount,
  CAST(SUM(f.ttc_source_amount) AS DECIMAL(24, 2)) AS ttc_source_amount
FROM fact_invoice AS f
JOIN dim_date AS d ON d.date_key = f.invoice_date_key
GROUP BY d.calendar_year, d.calendar_month, d.month_name
ORDER BY d.calendar_year, d.calendar_month;

-- ---------------------------------------------------------------------------
-- Q03 — Drill-down, niveau annee -> mois -> jour
-- ---------------------------------------------------------------------------
-- name: olap_q03_drill_down_year_month_day
-- query_id: Q03
-- variant: raw
-- accesses: detail
SELECT
  d.calendar_year,
  d.calendar_month,
  d.day_of_month,
  d.full_date,
  CAST(COUNT(*) AS UNSIGNED) AS invoice_count,
  CAST(SUM(f.net_amount) AS DECIMAL(24, 2)) AS net_amount,
  CAST(SUM(f.vat_amount) AS DECIMAL(24, 2)) AS vat_amount,
  CAST(SUM(f.ttc_analytical_amount) AS DECIMAL(24, 2)) AS ttc_analytical_amount,
  CAST(SUM(f.ttc_source_amount) AS DECIMAL(24, 2)) AS ttc_source_amount
FROM fact_invoice AS f
JOIN dim_date AS d ON d.date_key = f.invoice_date_key
GROUP BY d.calendar_year, d.calendar_month, d.day_of_month, d.full_date
ORDER BY d.calendar_year, d.calendar_month, d.day_of_month, d.full_date;

-- ---------------------------------------------------------------------------
-- Q04 — Roll-up service -> application -> total (lignes de sous-total et total)
-- ---------------------------------------------------------------------------
-- name: olap_q04_roll_up_application_service
-- query_id: Q04
-- variant: raw
-- accesses: detail
WITH rolled AS (
  SELECT
    a.application_code AS raw_application_code,
    s.service_name AS raw_service_name,
    COUNT(*) AS invoice_count,
    SUM(f.net_amount) AS net_amount,
    SUM(f.vat_amount) AS vat_amount,
    SUM(f.ttc_analytical_amount) AS ttc_analytical_amount,
    SUM(f.ttc_source_amount) AS ttc_source_amount
  FROM fact_invoice AS f
  JOIN dim_service AS s ON s.service_key = f.service_key
  JOIN dim_application AS a ON a.application_key = s.application_key
  GROUP BY a.application_code, s.service_name WITH ROLLUP
)
SELECT
  CASE
    WHEN raw_application_code IS NULL THEN 'TOTAL'
    ELSE raw_application_code
  END AS application_code,
  CASE
    WHEN raw_service_name IS NULL AND raw_application_code IS NOT NULL
      THEN '*SOUS_TOTAL*'
    WHEN raw_service_name IS NULL THEN 'TOTAL'
    ELSE raw_service_name
  END AS service_name,
  CAST(invoice_count AS UNSIGNED) AS invoice_count,
  CAST(net_amount AS DECIMAL(24, 2)) AS net_amount,
  CAST(vat_amount AS DECIMAL(24, 2)) AS vat_amount,
  CAST(ttc_analytical_amount AS DECIMAL(24, 2)) AS ttc_analytical_amount,
  CAST(ttc_source_amount AS DECIMAL(24, 2)) AS ttc_source_amount
FROM rolled
ORDER BY
  (raw_application_code IS NULL),
  raw_application_code,
  (raw_service_name IS NULL),
  raw_service_name;

-- ---------------------------------------------------------------------------
-- Q05 — Slice sur un seul axe : annee 2026 fixee
-- ---------------------------------------------------------------------------
-- name: olap_q05_slice_year_2026
-- query_id: Q05
-- variant: raw
-- accesses: detail
-- slice_axis: calendar_year=2026
SELECT
  d.calendar_year,
  d.calendar_month,
  d.month_name,
  CAST(COUNT(*) AS UNSIGNED) AS invoice_count,
  CAST(SUM(f.net_amount) AS DECIMAL(24, 2)) AS net_amount,
  CAST(SUM(f.vat_amount) AS DECIMAL(24, 2)) AS vat_amount,
  CAST(SUM(f.ttc_analytical_amount) AS DECIMAL(24, 2)) AS ttc_analytical_amount,
  CAST(SUM(f.ttc_source_amount) AS DECIMAL(24, 2)) AS ttc_source_amount
FROM fact_invoice AS f
JOIN dim_date AS d ON d.date_key = f.invoice_date_key
WHERE d.calendar_year = 2026
GROUP BY d.calendar_year, d.calendar_month, d.month_name
ORDER BY d.calendar_year, d.calendar_month;

-- ---------------------------------------------------------------------------
-- Q06 — Dice : periode 01..15/11/2026, deux applications, deux services
-- ---------------------------------------------------------------------------
-- name: olap_q06_dice_period_apps_services
-- query_id: Q06
-- variant: raw
-- accesses: detail
SELECT
  d.full_date,
  d.calendar_year,
  d.calendar_month,
  a.application_code,
  s.service_name,
  CAST(COUNT(*) AS UNSIGNED) AS invoice_count,
  CAST(SUM(f.net_amount) AS DECIMAL(24, 2)) AS net_amount,
  CAST(SUM(f.vat_amount) AS DECIMAL(24, 2)) AS vat_amount,
  CAST(SUM(f.ttc_analytical_amount) AS DECIMAL(24, 2)) AS ttc_analytical_amount,
  CAST(SUM(f.ttc_source_amount) AS DECIMAL(24, 2)) AS ttc_source_amount
FROM fact_invoice AS f
JOIN dim_date AS d ON d.date_key = f.invoice_date_key
JOIN dim_service AS s ON s.service_key = f.service_key
JOIN dim_application AS a ON a.application_key = s.application_key
WHERE d.full_date BETWEEN '2026-11-01' AND '2026-11-15'
  AND a.application_code IN ('RETAIL', 'DIGISERV')
  AND s.service_name IN ('E-commerce', 'Cloud')
GROUP BY
  d.full_date,
  d.calendar_year,
  d.calendar_month,
  a.application_code,
  s.service_name
ORDER BY d.full_date, a.application_code, s.service_name;

-- ---------------------------------------------------------------------------
-- Q07 — Pivot mois x services (montants HT additifs et volume)
-- ---------------------------------------------------------------------------
-- name: olap_q07_pivot_month_service
-- query_id: Q07
-- variant: raw
-- accesses: detail
SELECT
  d.calendar_month,
  d.month_name,
  CAST(COUNT(*) AS UNSIGNED) AS total_invoice_count,
  CAST(SUM(CASE
    WHEN a.application_code = 'RETAIL' AND s.service_name = 'E-commerce'
      THEN f.net_amount ELSE 0 END) AS DECIMAL(24, 2)) AS retail_ecommerce_net,
  CAST(SUM(CASE
    WHEN a.application_code = 'RETAIL' AND s.service_name = 'Magasins'
      THEN f.net_amount ELSE 0 END) AS DECIMAL(24, 2)) AS retail_magasins_net,
  CAST(SUM(CASE
    WHEN a.application_code = 'TRANSLOG' AND s.service_name = 'Fret'
      THEN f.net_amount ELSE 0 END) AS DECIMAL(24, 2)) AS translog_fret_net,
  CAST(SUM(CASE
    WHEN a.application_code = 'TRANSLOG' AND s.service_name = 'Livraison'
      THEN f.net_amount ELSE 0 END) AS DECIMAL(24, 2)) AS translog_livraison_net,
  CAST(SUM(CASE
    WHEN a.application_code = 'DIGISERV' AND s.service_name = 'Cloud'
      THEN f.net_amount ELSE 0 END) AS DECIMAL(24, 2)) AS digiserv_cloud_net,
  CAST(SUM(CASE
    WHEN a.application_code = 'DIGISERV' AND s.service_name = 'Support'
      THEN f.net_amount ELSE 0 END) AS DECIMAL(24, 2)) AS digiserv_support_net,
  CAST(SUM(CASE
    WHEN a.application_code = 'EQUIPRO' AND s.service_name = 'Maintenance'
      THEN f.net_amount ELSE 0 END) AS DECIMAL(24, 2)) AS equipro_maintenance_net,
  CAST(SUM(CASE
    WHEN a.application_code = 'EQUIPRO' AND s.service_name = 'Vente'
      THEN f.net_amount ELSE 0 END) AS DECIMAL(24, 2)) AS equipro_vente_net
FROM fact_invoice AS f
JOIN dim_date AS d ON d.date_key = f.invoice_date_key
JOIN dim_service AS s ON s.service_key = f.service_key
JOIN dim_application AS a ON a.application_key = s.application_key
WHERE d.calendar_year = 2026
GROUP BY d.calendar_month, d.month_name
ORDER BY d.calendar_month;

-- ---------------------------------------------------------------------------
-- Q08 — Repartition par etat brut et application (aucune fusion semantique)
-- ---------------------------------------------------------------------------
-- name: olap_q08_status_distribution_by_application
-- query_id: Q08
-- variant: raw
-- accesses: detail
SELECT
  a.application_code,
  st.raw_status,
  CAST(COUNT(*) AS UNSIGNED) AS invoice_count,
  CAST(SUM(f.net_amount) AS DECIMAL(24, 2)) AS net_amount,
  CAST(SUM(f.vat_amount) AS DECIMAL(24, 2)) AS vat_amount,
  CAST(SUM(f.ttc_analytical_amount) AS DECIMAL(24, 2)) AS ttc_analytical_amount,
  CAST(SUM(f.ttc_source_amount) AS DECIMAL(24, 2)) AS ttc_source_amount
FROM fact_invoice AS f
JOIN dim_status AS st ON st.status_key = f.status_key
JOIN dim_application AS a ON a.application_key = f.application_key
GROUP BY a.application_code, st.raw_status
ORDER BY a.application_code, st.raw_status;

-- ---------------------------------------------------------------------------
-- Q09 — Top 10 clients par application (annee 2026, rang deterministe)
-- ---------------------------------------------------------------------------
-- name: olap_q09_top_clients_per_application
-- query_id: Q09
-- variant: raw
-- accesses: detail
WITH client_totals AS (
  SELECT
    a.application_code,
    c.client_name,
    c.is_unknown,
    COUNT(*) AS invoice_count,
    SUM(f.net_amount) AS net_amount,
    SUM(f.vat_amount) AS vat_amount,
    SUM(f.ttc_analytical_amount) AS ttc_analytical_amount
  FROM fact_invoice AS f
  JOIN dim_date AS d ON d.date_key = f.invoice_date_key
  JOIN dim_client AS c ON c.client_key = f.client_key
  JOIN dim_application AS a ON a.application_key = f.application_key
  WHERE d.calendar_year = 2026
  GROUP BY a.application_code, c.client_name, c.is_unknown
),
ranked AS (
  SELECT
    ct.application_code,
    ct.client_name,
    ct.is_unknown,
    ct.invoice_count,
    ct.net_amount,
    ct.vat_amount,
    ct.ttc_analytical_amount,
    DENSE_RANK() OVER (
      PARTITION BY ct.application_code
      ORDER BY ct.net_amount DESC, ct.client_name ASC
    ) AS activity_rank
  FROM client_totals AS ct
)
SELECT
  application_code,
  activity_rank,
  client_name,
  is_unknown,
  CAST(invoice_count AS UNSIGNED) AS invoice_count,
  CAST(net_amount AS DECIMAL(24, 2)) AS net_amount,
  CAST(vat_amount AS DECIMAL(24, 2)) AS vat_amount,
  CAST(ttc_analytical_amount AS DECIMAL(24, 2)) AS ttc_analytical_amount
FROM ranked
WHERE activity_rank <= 10
ORDER BY application_code, activity_rank, client_name;

-- ---------------------------------------------------------------------------
-- Q10 — Evolution mensuelle des fournisseurs par application (2026)
-- ---------------------------------------------------------------------------
-- name: olap_q10_supplier_activity_by_month
-- query_id: Q10
-- variant: raw
-- accesses: detail
SELECT
  d.calendar_year,
  d.calendar_month,
  a.application_code,
  su.supplier_code,
  su.supplier_name,
  CAST(COUNT(*) AS UNSIGNED) AS invoice_count,
  CAST(SUM(f.net_amount) AS DECIMAL(24, 2)) AS net_amount,
  CAST(SUM(f.vat_amount) AS DECIMAL(24, 2)) AS vat_amount,
  CAST(SUM(f.ttc_analytical_amount) AS DECIMAL(24, 2)) AS ttc_analytical_amount,
  CAST(SUM(f.ttc_source_amount) AS DECIMAL(24, 2)) AS ttc_source_amount
FROM fact_invoice AS f
JOIN dim_date AS d ON d.date_key = f.invoice_date_key
JOIN dim_supplier AS su ON su.supplier_key = f.supplier_key
JOIN dim_application AS a ON a.application_key = f.application_key
WHERE d.calendar_year = 2026
GROUP BY
  d.calendar_year,
  d.calendar_month,
  a.application_code,
  su.supplier_code,
  su.supplier_name
ORDER BY
  d.calendar_year,
  d.calendar_month,
  a.application_code,
  su.supplier_code;

-- ---------------------------------------------------------------------------
-- Q11 — Audit qualite : ecarts TTC source vs TTC analytique par application
-- ---------------------------------------------------------------------------
-- name: olap_q11_quality_ttc_gap_by_application
-- query_id: Q11
-- variant: raw
-- accesses: detail
SELECT
  a.application_code,
  CAST(COUNT(*) AS UNSIGNED) AS mismatched_invoice_count,
  CAST(COALESCE(SUM(f.ttc_source_amount - f.ttc_analytical_amount), 0)
    AS DECIMAL(24, 2)) AS ttc_gap_amount
FROM fact_invoice AS f
JOIN dim_application AS a ON a.application_key = f.application_key
WHERE f.ttc_source_amount <> f.ttc_analytical_amount
GROUP BY a.application_code
ORDER BY a.application_code;

-- ===========================================================================
-- Paires comparables raw / summary pour le benchmark
-- ===========================================================================

-- ---------------------------------------------------------------------------
-- B01 — Mois x application x service, annee 2026
-- ---------------------------------------------------------------------------
-- name: bench_b01_month_service_raw
-- query_id: B01
-- pair: bench_b01_month_service
-- variant: raw
-- accesses: detail
SELECT
  d.calendar_year,
  d.calendar_month,
  a.application_code,
  s.service_name,
  CAST(COUNT(*) AS UNSIGNED) AS invoice_count,
  CAST(SUM(f.net_amount) AS DECIMAL(24, 2)) AS net_amount,
  CAST(SUM(f.vat_amount) AS DECIMAL(24, 2)) AS vat_amount,
  CAST(SUM(f.ttc_analytical_amount) AS DECIMAL(24, 2)) AS ttc_analytical_amount,
  CAST(SUM(f.ttc_source_amount) AS DECIMAL(24, 2)) AS ttc_source_amount
FROM fact_invoice AS f
JOIN dim_date AS d ON d.date_key = f.invoice_date_key
JOIN dim_service AS s ON s.service_key = f.service_key
JOIN dim_application AS a ON a.application_key = s.application_key
WHERE d.calendar_year = 2026
GROUP BY d.calendar_year, d.calendar_month, a.application_code, s.service_name
ORDER BY d.calendar_year, d.calendar_month, a.application_code, s.service_name;

-- ---------------------------------------------------------------------------
-- B01 summary — derive de agg_invoice_date_service
-- ---------------------------------------------------------------------------
-- name: bench_b01_month_service_summary
-- query_id: B01
-- pair: bench_b01_month_service
-- variant: summary
-- accesses: agg_invoice_date_service
SELECT
  d.calendar_year,
  d.calendar_month,
  a.application_code,
  s.service_name,
  CAST(SUM(g.invoice_count) AS UNSIGNED) AS invoice_count,
  CAST(SUM(g.net_amount) AS DECIMAL(24, 2)) AS net_amount,
  CAST(SUM(g.vat_amount) AS DECIMAL(24, 2)) AS vat_amount,
  CAST(SUM(g.ttc_analytical_amount) AS DECIMAL(24, 2))
    AS ttc_analytical_amount,
  CAST(SUM(g.ttc_source_amount) AS DECIMAL(24, 2)) AS ttc_source_amount
FROM agg_invoice_date_service AS g
JOIN dim_date AS d ON d.date_key = g.date_key
JOIN dim_service AS s ON s.service_key = g.service_key
JOIN dim_application AS a ON a.application_key = s.application_key
WHERE d.calendar_year = 2026
GROUP BY d.calendar_year, d.calendar_month, a.application_code, s.service_name
ORDER BY d.calendar_year, d.calendar_month, a.application_code, s.service_name;

-- ---------------------------------------------------------------------------
-- B02 — Totaux annuels
-- ---------------------------------------------------------------------------
-- name: bench_b02_year_totals_raw
-- query_id: B02
-- pair: bench_b02_year_totals
-- variant: raw
-- accesses: detail
SELECT
  d.calendar_year,
  CAST(COUNT(*) AS UNSIGNED) AS invoice_count,
  CAST(SUM(f.net_amount) AS DECIMAL(24, 2)) AS net_amount,
  CAST(SUM(f.vat_amount) AS DECIMAL(24, 2)) AS vat_amount,
  CAST(SUM(f.ttc_analytical_amount) AS DECIMAL(24, 2)) AS ttc_analytical_amount,
  CAST(SUM(f.ttc_source_amount) AS DECIMAL(24, 2)) AS ttc_source_amount
FROM fact_invoice AS f
JOIN dim_date AS d ON d.date_key = f.invoice_date_key
GROUP BY d.calendar_year
ORDER BY d.calendar_year;

-- ---------------------------------------------------------------------------
-- B02 summary — derive de agg_invoice_date_service
-- ---------------------------------------------------------------------------
-- name: bench_b02_year_totals_summary
-- query_id: B02
-- pair: bench_b02_year_totals
-- variant: summary
-- accesses: agg_invoice_date_service
SELECT
  d.calendar_year,
  CAST(SUM(g.invoice_count) AS UNSIGNED) AS invoice_count,
  CAST(SUM(g.net_amount) AS DECIMAL(24, 2)) AS net_amount,
  CAST(SUM(g.vat_amount) AS DECIMAL(24, 2)) AS vat_amount,
  CAST(SUM(g.ttc_analytical_amount) AS DECIMAL(24, 2))
    AS ttc_analytical_amount,
  CAST(SUM(g.ttc_source_amount) AS DECIMAL(24, 2)) AS ttc_source_amount
FROM agg_invoice_date_service AS g
JOIN dim_date AS d ON d.date_key = g.date_key
GROUP BY d.calendar_year
ORDER BY d.calendar_year;

-- ---------------------------------------------------------------------------
-- B03 — Totaux application x service (toutes periodes)
-- ---------------------------------------------------------------------------
-- name: bench_b03_application_service_raw
-- query_id: B03
-- pair: bench_b03_application_service
-- variant: raw
-- accesses: detail
SELECT
  a.application_code,
  s.service_name,
  CAST(COUNT(*) AS UNSIGNED) AS invoice_count,
  CAST(SUM(f.net_amount) AS DECIMAL(24, 2)) AS net_amount,
  CAST(SUM(f.vat_amount) AS DECIMAL(24, 2)) AS vat_amount,
  CAST(SUM(f.ttc_analytical_amount) AS DECIMAL(24, 2)) AS ttc_analytical_amount,
  CAST(SUM(f.ttc_source_amount) AS DECIMAL(24, 2)) AS ttc_source_amount
FROM fact_invoice AS f
JOIN dim_service AS s ON s.service_key = f.service_key
JOIN dim_application AS a ON a.application_key = s.application_key
GROUP BY a.application_code, s.service_name
ORDER BY a.application_code, s.service_name;

-- ---------------------------------------------------------------------------
-- B03 summary — derive de agg_invoice_date_service
-- ---------------------------------------------------------------------------
-- name: bench_b03_application_service_summary
-- query_id: B03
-- pair: bench_b03_application_service
-- variant: summary
-- accesses: agg_invoice_date_service
SELECT
  a.application_code,
  s.service_name,
  CAST(SUM(g.invoice_count) AS UNSIGNED) AS invoice_count,
  CAST(SUM(g.net_amount) AS DECIMAL(24, 2)) AS net_amount,
  CAST(SUM(g.vat_amount) AS DECIMAL(24, 2)) AS vat_amount,
  CAST(SUM(g.ttc_analytical_amount) AS DECIMAL(24, 2))
    AS ttc_analytical_amount,
  CAST(SUM(g.ttc_source_amount) AS DECIMAL(24, 2)) AS ttc_source_amount
FROM agg_invoice_date_service AS g
JOIN dim_service AS s ON s.service_key = g.service_key
JOIN dim_application AS a ON a.application_key = s.application_key
GROUP BY a.application_code, s.service_name
ORDER BY a.application_code, s.service_name;

-- ---------------------------------------------------------------------------
-- B04 — Etats bruts par application (2026) : repli detail explicite
--       Aucun cuboid materialise ne porte l'axe etat brut.
-- ---------------------------------------------------------------------------
-- name: bench_b04_status_raw
-- query_id: B04
-- pair: bench_b04_status
-- variant: raw
-- accesses: detail
SELECT
  a.application_code,
  st.raw_status,
  CAST(COUNT(*) AS UNSIGNED) AS invoice_count,
  CAST(SUM(f.net_amount) AS DECIMAL(24, 2)) AS net_amount,
  CAST(SUM(f.vat_amount) AS DECIMAL(24, 2)) AS vat_amount,
  CAST(SUM(f.ttc_analytical_amount) AS DECIMAL(24, 2)) AS ttc_analytical_amount,
  CAST(SUM(f.ttc_source_amount) AS DECIMAL(24, 2)) AS ttc_source_amount
FROM fact_invoice AS f
JOIN dim_date AS d ON d.date_key = f.invoice_date_key
JOIN dim_status AS st ON st.status_key = f.status_key
JOIN dim_application AS a ON a.application_key = f.application_key
WHERE d.calendar_year = 2026
GROUP BY a.application_code, st.raw_status
ORDER BY a.application_code, st.raw_status;

-- ---------------------------------------------------------------------------
-- B04 summary_fallback — identique a B04 raw (repli detail impose)
-- ---------------------------------------------------------------------------
-- name: bench_b04_status_summary_fallback
-- query_id: B04
-- pair: bench_b04_status
-- variant: summary_fallback
-- accesses: detail_fallback
SELECT
  a.application_code,
  st.raw_status,
  CAST(COUNT(*) AS UNSIGNED) AS invoice_count,
  CAST(SUM(f.net_amount) AS DECIMAL(24, 2)) AS net_amount,
  CAST(SUM(f.vat_amount) AS DECIMAL(24, 2)) AS vat_amount,
  CAST(SUM(f.ttc_analytical_amount) AS DECIMAL(24, 2)) AS ttc_analytical_amount,
  CAST(SUM(f.ttc_source_amount) AS DECIMAL(24, 2)) AS ttc_source_amount
FROM fact_invoice AS f
JOIN dim_date AS d ON d.date_key = f.invoice_date_key
JOIN dim_status AS st ON st.status_key = f.status_key
JOIN dim_application AS a ON a.application_key = f.application_key
WHERE d.calendar_year = 2026
GROUP BY a.application_code, st.raw_status
ORDER BY a.application_code, st.raw_status;

-- ---------------------------------------------------------------------------
-- B05 — Activite clients par application (2026) : repli detail explicite
--       Aucun cuboid materialise ne porte l'axe client.
-- ---------------------------------------------------------------------------
-- name: bench_b05_client_raw
-- query_id: B05
-- pair: bench_b05_client
-- variant: raw
-- accesses: detail
SELECT
  a.application_code,
  c.client_name,
  c.is_unknown,
  CAST(COUNT(*) AS UNSIGNED) AS invoice_count,
  CAST(SUM(f.net_amount) AS DECIMAL(24, 2)) AS net_amount,
  CAST(SUM(f.vat_amount) AS DECIMAL(24, 2)) AS vat_amount,
  CAST(SUM(f.ttc_analytical_amount) AS DECIMAL(24, 2)) AS ttc_analytical_amount,
  CAST(SUM(f.ttc_source_amount) AS DECIMAL(24, 2)) AS ttc_source_amount
FROM fact_invoice AS f
JOIN dim_date AS d ON d.date_key = f.invoice_date_key
JOIN dim_client AS c ON c.client_key = f.client_key
JOIN dim_application AS a ON a.application_key = f.application_key
WHERE d.calendar_year = 2026
GROUP BY a.application_code, c.client_name, c.is_unknown
ORDER BY a.application_code, c.client_name, c.is_unknown;

-- ---------------------------------------------------------------------------
-- B05 summary_fallback — identique a B05 raw (repli detail impose)
-- ---------------------------------------------------------------------------
-- name: bench_b05_client_summary_fallback
-- query_id: B05
-- pair: bench_b05_client
-- variant: summary_fallback
-- accesses: detail_fallback
SELECT
  a.application_code,
  c.client_name,
  c.is_unknown,
  CAST(COUNT(*) AS UNSIGNED) AS invoice_count,
  CAST(SUM(f.net_amount) AS DECIMAL(24, 2)) AS net_amount,
  CAST(SUM(f.vat_amount) AS DECIMAL(24, 2)) AS vat_amount,
  CAST(SUM(f.ttc_analytical_amount) AS DECIMAL(24, 2)) AS ttc_analytical_amount,
  CAST(SUM(f.ttc_source_amount) AS DECIMAL(24, 2)) AS ttc_source_amount
FROM fact_invoice AS f
JOIN dim_date AS d ON d.date_key = f.invoice_date_key
JOIN dim_client AS c ON c.client_key = f.client_key
JOIN dim_application AS a ON a.application_key = f.application_key
WHERE d.calendar_year = 2026
GROUP BY a.application_code, c.client_name, c.is_unknown
ORDER BY a.application_code, c.client_name, c.is_unknown;

-- ---------------------------------------------------------------------------
-- B06 — Activite fournisseurs par application (2026) : repli detail explicite
--       Aucun cuboid materialise ne porte l'axe fournisseur.
-- ---------------------------------------------------------------------------
-- name: bench_b06_supplier_raw
-- query_id: B06
-- pair: bench_b06_supplier
-- variant: raw
-- accesses: detail
SELECT
  a.application_code,
  su.supplier_code,
  CAST(COUNT(*) AS UNSIGNED) AS invoice_count,
  CAST(SUM(f.net_amount) AS DECIMAL(24, 2)) AS net_amount,
  CAST(SUM(f.vat_amount) AS DECIMAL(24, 2)) AS vat_amount,
  CAST(SUM(f.ttc_analytical_amount) AS DECIMAL(24, 2)) AS ttc_analytical_amount,
  CAST(SUM(f.ttc_source_amount) AS DECIMAL(24, 2)) AS ttc_source_amount
FROM fact_invoice AS f
JOIN dim_date AS d ON d.date_key = f.invoice_date_key
JOIN dim_supplier AS su ON su.supplier_key = f.supplier_key
JOIN dim_application AS a ON a.application_key = f.application_key
WHERE d.calendar_year = 2026
GROUP BY a.application_code, su.supplier_code
ORDER BY a.application_code, su.supplier_code;

-- ---------------------------------------------------------------------------
-- B06 summary_fallback — identique a B06 raw (repli detail impose)
-- ---------------------------------------------------------------------------
-- name: bench_b06_supplier_summary_fallback
-- query_id: B06
-- pair: bench_b06_supplier
-- variant: summary_fallback
-- accesses: detail_fallback
SELECT
  a.application_code,
  su.supplier_code,
  CAST(COUNT(*) AS UNSIGNED) AS invoice_count,
  CAST(SUM(f.net_amount) AS DECIMAL(24, 2)) AS net_amount,
  CAST(SUM(f.vat_amount) AS DECIMAL(24, 2)) AS vat_amount,
  CAST(SUM(f.ttc_analytical_amount) AS DECIMAL(24, 2)) AS ttc_analytical_amount,
  CAST(SUM(f.ttc_source_amount) AS DECIMAL(24, 2)) AS ttc_source_amount
FROM fact_invoice AS f
JOIN dim_date AS d ON d.date_key = f.invoice_date_key
JOIN dim_supplier AS su ON su.supplier_key = f.supplier_key
JOIN dim_application AS a ON a.application_key = f.application_key
WHERE d.calendar_year = 2026
GROUP BY a.application_code, su.supplier_code
ORDER BY a.application_code, su.supplier_code;
