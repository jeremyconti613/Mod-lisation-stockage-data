"""Tableau de bord Streamlit de consultation INVOFLOW.

Chaque membre du binôme lance Streamlit localement sur sa propre machine,
avec une écoute limitée à la boucle locale :

    streamlit run app.py --server.address 127.0.0.1 --server.port 8501

Seul MySQL est joint au travers du tunnel SSH/Tailscale : Streamlit et son port
8501 restent locaux et ne sont jamais exposés. La connexion MySQL suit le
contrat ``invoflow.db`` (``DatabaseConfig.from_env`` / ``connect``) et les
indicateurs sont lus dans une transaction cohérente en lecture seule.
"""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Sequence

import streamlit as st

from invoflow import dashboard

CONNECTION_UNAVAILABLE_MESSAGE = (
    "Connexion à la base de données indisponible. Vérifiez la configuration "
    "MySQL (variables MYSQL_* ou fichier .env) et que le service est démarré, "
    "puis rechargez la page."
)
DATA_UNAVAILABLE_MESSAGE = (
    "Impossible de charger les données du tableau de bord pour le moment. "
    "Réessayez lorsque la base de données sera disponible."
)


def _to_decimal(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def format_eur(value: Decimal | None) -> str:
    if value is None:
        return "—"
    rounded = _to_decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    text = f"{rounded:,.2f}".replace(",", " ").replace(".", ",")
    return f"{text} €"


def format_signed_eur(value: Decimal | None) -> str:
    if value is None:
        return "—"
    rounded = _to_decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    text = f"{abs(rounded):,.2f}".replace(",", " ").replace(".", ",")
    if rounded > 0:
        return f"+{text} €"
    if rounded < 0:
        return f"-{text} €"
    return f"{text} €"


def format_int(value: int | None) -> str:
    if value is None:
        return "—"
    return f"{int(value):,}".replace(",", " ")


def format_rate(value: Decimal | None) -> str:
    if value is None:
        return "—"
    percent = (_to_decimal(value) * Decimal("100")).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    text = f"{percent:.2f}".replace(".", ",")
    return f"{text} %"


def _format_date(value: Any) -> str:
    if value is None:
        return ""
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _render_filters(options: dashboard.FilterOptions) -> dashboard.DashboardFilters:
    st.sidebar.header("Filtres")
    st.sidebar.caption(
        "Périmètre sur la date de facture, devise EUR. Un filtre vide "
        "n'applique aucune restriction."
    )

    start_date = options.min_date
    end_date = options.max_date
    if options.min_date is not None and options.max_date is not None:
        start_date = st.sidebar.date_input(
            "Date de début",
            value=options.min_date,
            min_value=options.min_date,
            max_value=options.max_date,
            key="filter_start_date",
        )
        end_date = st.sidebar.date_input(
            "Date de fin",
            value=options.max_date,
            min_value=options.min_date,
            max_value=options.max_date,
            key="filter_end_date",
        )
        if start_date > end_date:
            st.sidebar.warning(
                "Période inversée : la date de début est postérieure à la "
                "date de fin, aucune facture ne correspond."
            )
    else:
        st.sidebar.caption("Aucune facture disponible pour définir une période.")

    application_labels = {
        option.code: f"{option.code} — {option.activity_label}"
        for option in options.applications
    }
    selected_applications = st.sidebar.multiselect(
        "Applications",
        options=[option.code for option in options.applications],
        format_func=lambda code: application_labels.get(str(code), str(code)),
        key="filter_applications",
    )

    service_labels = {option.key: option.display_label for option in options.services}
    selected_services = st.sidebar.multiselect(
        "Services",
        options=[option.key for option in options.services],
        format_func=lambda key: service_labels.get(int(key), str(key)),
        key="filter_services",
    )

    client_labels = {option.key: option.display_label for option in options.clients}
    selected_clients = st.sidebar.multiselect(
        "Clients",
        options=[option.key for option in options.clients],
        format_func=lambda key: client_labels.get(int(key), str(key)),
        key="filter_clients",
    )

    supplier_labels = {
        option.key: option.display_label for option in options.suppliers
    }
    selected_suppliers = st.sidebar.multiselect(
        "Fournisseurs",
        options=[option.key for option in options.suppliers],
        format_func=lambda key: supplier_labels.get(int(key), str(key)),
        key="filter_suppliers",
    )

    status_labels = {option.key: option.display_label for option in options.statuses}
    selected_statuses = st.sidebar.multiselect(
        "États bruts (par application)",
        options=[option.key for option in options.statuses],
        format_func=lambda key: status_labels.get(int(key), str(key)),
        key="filter_statuses",
    )
    st.sidebar.caption(
        "Les états bruts sont propres à chaque application, sans fusion "
        "sémantique inter-applications."
    )

    return dashboard.DashboardFilters(
        start_date=start_date,
        end_date=end_date,
        application_codes=tuple(str(code) for code in selected_applications),
        service_keys=tuple(int(key) for key in selected_services),
        client_keys=tuple(int(key) for key in selected_clients),
        supplier_keys=tuple(int(key) for key in selected_suppliers),
        status_keys=tuple(int(key) for key in selected_statuses),
    )


def _show_table(
    records: Sequence[dict[str, Any]], columns: Sequence[str]
) -> None:
    import pandas as pd

    frame = pd.DataFrame(list(records), columns=list(columns))
    st.dataframe(frame, use_container_width=True, hide_index=True)


def _render_kpis(kpis: dashboard.Kpis) -> None:
    row1 = st.columns(3)
    row1[0].metric("Volume facturé", format_int(kpis.invoice_count))
    row1[1].metric("Montant HT", format_eur(kpis.net_amount))
    row1[2].metric("Montant TVA", format_eur(kpis.vat_amount))
    row2 = st.columns(3)
    row2[0].metric(
        "Montant TTC analytique", format_eur(kpis.ttc_analytical_amount)
    )
    row2[1].metric("Panier moyen", format_eur(kpis.average_basket))
    row2[2].metric("Taux de TVA moyen", format_rate(kpis.average_vat_rate))
    st.caption(
        "Le TTC affiché est le TTC analytique (HT + TVA), mesure de pilotage. "
        "Le TTC source reste réservé à l'audit."
    )


def _render_synthesis(snapshot: dashboard.DashboardSnapshot) -> None:
    _render_kpis(snapshot.kpis)
    if snapshot.kpis.invoice_count == 0:
        st.info("Aucune facture ne correspond aux filtres sélectionnés.")

    import pandas as pd

    st.subheader("TTC analytique par mois")
    if snapshot.time_series:
        frame = pd.DataFrame(
            [
                {
                    "Mois": f"{row.calendar_year}-{row.calendar_month:02d}",
                    "TTC analytique": float(row.ttc_analytical_amount),
                }
                for row in snapshot.time_series
            ]
        )
        # Une seule série évite tout empilement HT + TVA + TTC ; les barres
        # rendent aussi lisible un mois unique (jeu initial).
        st.bar_chart(frame, x="Mois", y="TTC analytique")
    else:
        st.info("Aucune donnée mensuelle à afficher.")

    st.subheader("Montant TTC analytique par application")
    if snapshot.by_application:
        frame = pd.DataFrame(
            [
                {
                    "Application": row.application_code,
                    "TTC analytique": float(row.ttc_analytical_amount),
                }
                for row in snapshot.by_application
            ]
        )
        st.bar_chart(frame, x="Application", y="TTC analytique")
    else:
        st.info("Aucune donnée par application à afficher.")


def _show_breakdown(
    rows: Sequence[Any], label_header: str, label_for: Any
) -> None:
    records = [
        {
            "Application": row.application_code,
            label_header: label_for(row),
            "Factures": format_int(row.invoice_count),
            "Montant HT": format_eur(row.net_amount),
            "Montant TVA": format_eur(row.vat_amount),
            "TTC analytique": format_eur(row.ttc_analytical_amount),
        }
        for row in rows
    ]
    _show_table(
        records,
        [
            "Application",
            label_header,
            "Factures",
            "Montant HT",
            "Montant TVA",
            "TTC analytique",
        ],
    )


def _render_breakdowns(snapshot: dashboard.DashboardSnapshot) -> None:
    st.subheader("Par application")
    _show_breakdown(
        snapshot.by_application,
        "Activité",
        lambda row: row.activity_label,
    )

    st.subheader("Par service")
    _show_breakdown(
        snapshot.by_service,
        "Service",
        lambda row: row.service_name,
    )

    st.subheader("États bruts par application")
    st.caption(
        "Libellés bruts conservés par application, sans correspondance "
        "sémantique entre applications."
    )
    _show_breakdown(
        snapshot.by_status,
        "État brut",
        lambda row: row.raw_status,
    )

    st.subheader("Clients par application")
    st.caption(
        "Comparaisons à lire dans une même application ; aucune consolidation "
        "inter-applications n'est autorisée par le modèle."
    )
    _show_breakdown(
        snapshot.by_client,
        "Client",
        lambda row: row.client_name,
    )

    st.subheader("Fournisseurs par application")
    _show_breakdown(
        snapshot.by_supplier,
        "Fournisseur (code — nom)",
        lambda row: f"{row.supplier_code} — {row.supplier_name}",
    )


def _render_audit(snapshot: dashboard.DashboardSnapshot) -> None:
    kpis = snapshot.kpis
    st.subheader("Rapprochement TTC source / TTC analytique")
    if kpis.ttc_mismatch_count > 0:
        st.warning(
            f"{format_int(kpis.ttc_mismatch_count)} facture(s) présentent un "
            "écart entre le TTC source et le TTC analytique (HT + TVA), pour "
            "un écart cumulé de "
            f"{format_signed_eur(kpis.ttc_mismatch_gap)} "
            "(TTC source - TTC analytique)."
        )
    else:
        st.success(
            "Aucun écart entre le TTC source et le TTC analytique sur le "
            "périmètre filtré."
        )
    columns = st.columns(3)
    columns[0].metric("TTC source (audit)", format_eur(kpis.ttc_source_amount))
    columns[1].metric(
        "Factures avec écart TTC", format_int(kpis.ttc_mismatch_count)
    )
    columns[2].metric(
        "Écart cumulé TTC", format_signed_eur(kpis.ttc_mismatch_gap)
    )
    st.caption(
        "Le TTC source est conservé pour l'audit et la réconciliation ; il "
        "n'est pas utilisé comme mesure de pilotage."
    )

    st.subheader("Clients manquants")
    st.metric(
        "Factures rattachées au membre __UNKNOWN__",
        format_int(kpis.unknown_client_invoice_count),
    )

    st.subheader("Messages qualité agrégés")
    _show_table(
        [
            {
                "Sévérité": row.severity,
                "Règle": row.rule_code,
                "Résolution": row.resolution,
                "Messages": format_int(row.issue_count),
            }
            for row in snapshot.quality_issues
        ],
        ["Sévérité", "Règle", "Résolution", "Messages"],
    )
    st.caption(
        "Messages rattachés aux factures du périmètre filtré, agrégés par "
        "sévérité, règle et résolution."
    )


def _render_detail(snapshot: dashboard.DashboardSnapshot) -> None:
    st.subheader("Détail des factures")
    st.caption(
        f"Affichage borné aux {dashboard.MAX_DETAIL_ROWS} premières factures "
        "du périmètre, triées par date de facture décroissante."
    )
    _show_table(
        [
            {
                "Application": row.application_code,
                "N° facture": row.invoice_number,
                "Date facture": _format_date(row.invoice_date),
                "Échéance": _format_date(row.due_date),
                "Service": row.service_name,
                "Client": row.client_name,
                "Code fournisseur": row.supplier_code,
                "Fournisseur": row.supplier_name,
                "État brut": row.raw_status,
                "Devise": row.currency_code,
                "Type document": row.document_type_code,
                "Montant HT": format_eur(row.net_amount),
                "Montant TVA": format_eur(row.vat_amount),
                "TTC analytique": format_eur(row.ttc_analytical_amount),
                "TTC source (audit)": format_eur(row.ttc_source_amount),
                "Écart TTC": format_signed_eur(row.ttc_mismatch_amount),
                "Article (mono-ligne)": row.single_line_label or "",
            }
            for row in snapshot.detail
        ],
        [
            "Application",
            "N° facture",
            "Date facture",
            "Échéance",
            "Service",
            "Client",
            "Code fournisseur",
            "Fournisseur",
            "État brut",
            "Devise",
            "Type document",
            "Montant HT",
            "Montant TVA",
            "TTC analytique",
            "TTC source (audit)",
            "Écart TTC",
            "Article (mono-ligne)",
        ],
    )


def _render_dashboard(snapshot: dashboard.DashboardSnapshot) -> None:
    synthesis_tab, breakdown_tab, audit_tab, detail_tab = st.tabs(
        ["Synthèse", "Répartitions", "Audit qualité", "Détail factures"]
    )
    with synthesis_tab:
        _render_synthesis(snapshot)
    with breakdown_tab:
        _render_breakdowns(snapshot)
    with audit_tab:
        _render_audit(snapshot)
    with detail_tab:
        _render_detail(snapshot)


def main() -> None:
    st.set_page_config(
        page_title="INVOFLOW — Tableau de bord",
        layout="wide",
    )
    st.title("INVOFLOW — Tableau de bord de facturation")
    st.caption(
        "Consultation en lecture seule. Montants en EUR ; les états bruts "
        "sont lus par application."
    )

    try:
        connection = dashboard.open_connection()
    except Exception:
        st.error(CONNECTION_UNAVAILABLE_MESSAGE)
        return

    try:
        # Un seul instantané cohérent (KPI + répartitions) pendant un import,
        # puis rollback et fermeture avant le rendu des tableaux volumineux.
        with dashboard.read_snapshot(connection):
            options = dashboard.fetch_filter_options(connection)
            filters = _render_filters(options)
            snapshot = dashboard.fetch_snapshot(connection, filters)
    except Exception:
        st.error(DATA_UNAVAILABLE_MESSAGE)
        return
    finally:
        dashboard.close_connection(connection)

    _render_dashboard(snapshot)


if __name__ == "__main__":
    main()
