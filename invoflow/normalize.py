"""Adaptateurs et normalisation exacte des quatre sources de facturation.

Les montants et quantités sont manipulés avec `decimal.Decimal`, jamais avec
`float`. Les règles de qualité appliquées ici sont celles de `docs/model.md` :
date stricte par application, montants positifs, devise EUR, type document 380,
calcul de ligne en `ROUND_HALF_UP`, écart TTC recalculé, client absent mappé sur
`__UNKNOWN__`, statut brut conservé tel quel.
"""
from __future__ import annotations

import csv
import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Iterator, Mapping

UNKNOWN_CLIENT_NAME = "__UNKNOWN__"
SUPPORTED_CURRENCY = "EUR"
SUPPORTED_DOCUMENT_TYPE = "380"

_Q2 = Decimal("0.01")
_Q3 = Decimal("0.001")
_Q4 = Decimal("0.0001")
_CENT = Decimal("0.01")
_HUNDRED = Decimal("100")

_MONTH_NAMES_FR = (
    "",
    "janvier",
    "février",
    "mars",
    "avril",
    "mai",
    "juin",
    "juillet",
    "août",
    "septembre",
    "octobre",
    "novembre",
    "décembre",
)
_DAY_NAMES_FR = (
    "",
    "lundi",
    "mardi",
    "mercredi",
    "jeudi",
    "vendredi",
    "samedi",
    "dimanche",
)


class SourceFormatError(ValueError):
    """Erreur bloquante de lecture d'un fichier source."""


@dataclass(frozen=True)
class ApplicationDefinition:
    code: str
    source_key: str
    filename: str
    source_format: str
    activity_label: str
    date_format: str
    date_pattern: re.Pattern[str]
    service_field: str
    status_field: str
    separator: str | None = None


APPLICATION_DEFINITIONS: dict[str, ApplicationDefinition] = {
    "RETAIL": ApplicationDefinition(
        code="RETAIL",
        source_key="retail",
        filename="retail.csv",
        source_format="CSV",
        activity_label="Vente au détail",
        date_format="%d/%m/%Y",
        date_pattern=re.compile(r"^\d{2}/\d{2}/\d{4}$"),
        service_field="service",
        status_field="etat",
        separator=";",
    ),
    "TRANSLOG": ApplicationDefinition(
        code="TRANSLOG",
        source_key="translog",
        filename="translog.json",
        source_format="JSON",
        activity_label="Transport et logistique",
        date_format="%Y-%m-%d",
        date_pattern=re.compile(r"^\d{4}-\d{2}-\d{2}$"),
        service_field="department",
        status_field="status",
    ),
    "DIGISERV": ApplicationDefinition(
        code="DIGISERV",
        source_key="digiserv",
        filename="digiserv.json",
        source_format="JSON",
        activity_label="Services numériques",
        date_format="%Y%m%d",
        date_pattern=re.compile(r"^\d{8}$"),
        service_field="businessUnit",
        status_field="paymentState",
    ),
    "EQUIPRO": ApplicationDefinition(
        code="EQUIPRO",
        source_key="equipro",
        filename="equipro.csv",
        source_format="CSV",
        activity_label="Équipements et maintenance",
        date_format="%m-%d-%Y",
        date_pattern=re.compile(r"^\d{2}-\d{2}-\d{4}$"),
        service_field="division",
        status_field="reglement",
        separator=",",
    ),
}
SOURCE_CHOICES = tuple(spec.source_key for spec in APPLICATION_DEFINITIONS.values())


def get_application(source: str) -> ApplicationDefinition:
    """Résout un code ou une clé de source (insensible à la casse)."""
    key = str(source).strip().upper()
    if key in APPLICATION_DEFINITIONS:
        return APPLICATION_DEFINITIONS[key]
    lowered = str(source).strip().lower()
    for spec in APPLICATION_DEFINITIONS.values():
        if spec.source_key == lowered:
            return spec
    raise ValueError(f"Source inconnue: {source!r}")


@dataclass(frozen=True)
class QualityIssue:
    rule_code: str
    severity: str
    field_name: str
    source_value: str | None
    expected_value: str | None
    message: str
    resolution: str


@dataclass(frozen=True)
class NormalizedInvoice:
    application_code: str
    invoice_number: str
    invoice_date: date
    invoice_date_key: int
    due_date: date | None
    due_date_key: int | None
    document_type_code: str
    currency_code: str
    supplier_code: str
    supplier_name: str
    client_name: str
    service_name: str
    raw_status: str
    single_line_label: str | None
    single_line_quantity: Decimal | None
    single_line_unit_price: Decimal | None
    single_line_vat_rate: Decimal | None
    net_amount: Decimal
    vat_amount: Decimal
    ttc_source_amount: Decimal
    issues: tuple[QualityIssue, ...] = ()


@dataclass(frozen=True)
class NormalizationOutcome:
    application_code: str
    invoice: NormalizedInvoice | None
    issues: tuple[QualityIssue, ...]
    reason_code: str | None
    # Référence lisible et sûre pour la trace, y compris en cas de rejet.
    invoice_number: str | None = None

    @property
    def accepted(self) -> bool:
        return self.invoice is not None


@dataclass(frozen=True)
class MalformedRecord:
    message: str


def _clip(value: Any, limit: int) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _skip_ws(text: str, index: int) -> int:
    while index < len(text) and text[index] in " \t\r\n":
        index += 1
    return index


def iter_json_array(path: str | Path) -> Iterator[Any]:
    """Lit un tableau JSON objet par objet sans charger tout le fichier.

    `parse_float=Decimal` empêche toute conversion binaire des nombres JSON.
    """
    decoder = json.JSONDecoder(parse_float=Decimal)
    with Path(path).open(encoding="utf-8-sig") as handle:
        buffer = ""
        eof = False

        def read_more() -> bool:
            nonlocal buffer, eof
            if eof:
                return False
            chunk = handle.read(65536)
            if not chunk:
                eof = True
                return False
            buffer += chunk
            return True

        while True:
            index = _skip_ws(buffer, 0)
            if index < len(buffer):
                buffer = buffer[index:]
                if buffer[0] != "[":
                    raise SourceFormatError("Tableau JSON attendu à la racine.")
                buffer = buffer[1:]
                break
            buffer = ""
            if not read_more():
                raise SourceFormatError("Fichier JSON vide ou incomplet.")

        first = True
        while True:
            while True:
                index = _skip_ws(buffer, 0)
                buffer = buffer[index:]
                if buffer:
                    break
                if not read_more():
                    raise SourceFormatError("Tableau JSON non fermé.")

            if buffer[0] == "]":
                buffer = buffer[1:]
                while True:
                    index = _skip_ws(buffer, 0)
                    buffer = buffer[index:]
                    if buffer:
                        raise SourceFormatError("Contenu inattendu après le tableau JSON.")
                    if not read_more():
                        return
            if not first:
                if buffer[0] != ",":
                    raise SourceFormatError("Virgule attendue dans le tableau JSON.")
                buffer = buffer[1:]
                while True:
                    index = _skip_ws(buffer, 0)
                    buffer = buffer[index:]
                    if buffer:
                        break
                    if not read_more():
                        raise SourceFormatError("Tableau JSON non fermé.")
                if buffer[0] == "]":
                    raise SourceFormatError("Virgule finale interdite dans le tableau JSON.")

            while True:
                try:
                    obj, end = decoder.raw_decode(buffer)
                except json.JSONDecodeError as exc:
                    if read_more():
                        continue
                    raise SourceFormatError(f"JSON invalide: {exc.msg}") from exc
                # Un scalaire en fin de tampon peut se prolonger dans le chunk
                # suivant (ex. "12" puis "345") : relire avant d'accepter.
                if end == len(buffer) and not eof:
                    if read_more():
                        continue
                if end < len(buffer) and buffer[end] not in " \t\r\n,]":
                    raise SourceFormatError(
                        "Délimiteur JSON attendu après une valeur."
                    )
                buffer = buffer[end:]
                break
            yield obj
            first = False


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _list_of_objects(value: Any, field_name: str) -> list[Mapping[str, Any]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"Champ {field_name} non tabulaire.")
    objects: list[Mapping[str, Any]] = []
    for item in value:
        if not isinstance(item, Mapping):
            raise ValueError(f"Élément non objet dans {field_name}.")
        objects.append(item)
    return objects


def _scale_cents(value: Any) -> Any:
    """Convertit des centimes exacts en unité monétaire sans passer par float."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        return value  # refusé ensuite par parse_decimal
    if isinstance(value, Decimal):
        return value * _CENT
    if isinstance(value, int):
        return Decimal(value) * _CENT
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return Decimal(text.replace(",", ".")) * _CENT
        except InvalidOperation:
            return value  # laissé à la validation INVALID_NUMBER
    return value


def _extract_csv(spec: ApplicationDefinition, row: Mapping[str, Any]) -> dict[str, Any]:
    if spec.code == "RETAIL":
        return {
            "invoice_number": row.get("numero"),
            "invoice_date": row.get("date_facture"),
            "due_date": row.get("echeance"),
            "document_type_code": row.get("type_document"),
            "currency_code": row.get("devise"),
            "supplier_code": row.get("code_vendeur"),
            "supplier_name": row.get("vendeur"),
            "client_name": row.get("client"),
            "service_name": row.get("service"),
            "status_raw": row.get("etat"),
            "line_count": 1,
            "single_line_label": row.get("article"),
            "single_line_quantity": row.get("quantite"),
            "single_line_unit_price": row.get("prix_unitaire"),
            "single_line_vat_rate": row.get("taux_tva"),
            "net_amount": row.get("ht"),
            "vat_amount": row.get("tva"),
            "ttc_source_amount": row.get("ttc"),
        }
    if spec.code == "EQUIPRO":
        return {
            "invoice_number": row.get("ref"),
            "invoice_date": row.get("jour"),
            "due_date": row.get("due"),
            "document_type_code": row.get("doc_code"),
            "currency_code": row.get("currency"),
            "supplier_code": row.get("identifiant"),
            "supplier_name": row.get("societe"),
            "client_name": row.get("acheteur"),
            "service_name": row.get("division"),
            "status_raw": row.get("reglement"),
            "line_count": 1,
            "single_line_label": row.get("designation"),
            "single_line_quantity": row.get("units"),
            "single_line_unit_price": row.get("unit_cost"),
            "single_line_vat_rate": row.get("vat_rate"),
            "net_amount": row.get("montant_net"),
            "vat_amount": row.get("taxe"),
            "ttc_source_amount": row.get("montant_brut"),
        }
    raise SourceFormatError(f"Format CSV inattendu pour {spec.code}.")


def _extract_json(spec: ApplicationDefinition, obj: Any) -> dict[str, Any]:
    if not isinstance(obj, Mapping):
        raise ValueError("Enregistrement JSON non objet.")
    if spec.code == "TRANSLOG":
        supplier = _mapping(obj.get("supplier"))
        customer = _mapping(obj.get("customer"))
        amounts = _mapping(obj.get("amounts"))
        payment = _mapping(obj.get("payment"))
        lines = _list_of_objects(obj.get("lines"), "lines")
        line = lines[0] if len(lines) == 1 else {}
        return {
            "invoice_number": obj.get("invoiceId"),
            "invoice_date": obj.get("issuedAt"),
            "due_date": payment.get("dueDate"),
            "document_type_code": obj.get("documentType"),
            "currency_code": amounts.get("currency"),
            "supplier_code": supplier.get("internalId"),
            "supplier_name": supplier.get("name"),
            "client_name": customer.get("name"),
            "service_name": obj.get("department"),
            "status_raw": obj.get("status"),
            "line_count": len(lines),
            "single_line_label": line.get("label"),
            "single_line_quantity": line.get("qty"),
            "single_line_unit_price": _scale_cents(line.get("unitCents")),
            "single_line_vat_rate": line.get("vatPercent"),
            "net_amount": _scale_cents(amounts.get("netCents")),
            "vat_amount": _scale_cents(amounts.get("taxCents")),
            "ttc_source_amount": _scale_cents(amounts.get("grossCents")),
        }
    if spec.code == "DIGISERV":
        document = _mapping(obj.get("document"))
        parties = _list_of_objects(obj.get("parties"), "parties")
        billing = _mapping(obj.get("billing"))
        items = _list_of_objects(obj.get("items"), "items")
        seller = next(
            (party for party in parties if party.get("role") == "SELLER"), {}
        )
        buyer = next(
            (party for party in parties if party.get("role") == "BUYER"), {}
        )
        item = items[0] if len(items) == 1 else {}
        return {
            "invoice_number": document.get("reference"),
            "invoice_date": document.get("issued"),
            "due_date": obj.get("deadline"),
            "document_type_code": document.get("kind"),
            "currency_code": billing.get("currencyCode"),
            "supplier_code": seller.get("code"),
            "supplier_name": seller.get("label"),
            "client_name": buyer.get("label"),
            "service_name": obj.get("businessUnit"),
            "status_raw": obj.get("paymentState"),
            "line_count": len(items),
            "single_line_label": item.get("description"),
            "single_line_quantity": item.get("quantity"),
            "single_line_unit_price": item.get("price"),
            "single_line_vat_rate": item.get("taxRate"),
            "net_amount": billing.get("excludingTax"),
            "vat_amount": billing.get("vat"),
            "ttc_source_amount": billing.get("includingTax"),
        }
    raise SourceFormatError(f"Format JSON inattendu pour {spec.code}.")


def iter_source_records(
    application_code: str, path: str | Path
) -> Iterator[tuple[int, Mapping[str, Any] | MalformedRecord]]:
    """Itère les enregistrements bruts canoniques avec leur numéro 1-based."""
    spec = get_application(application_code)
    source_path = Path(path)
    if spec.source_format == "CSV":
        with source_path.open(encoding="utf-8-sig", newline="") as handle:
            reader = csv.DictReader(handle, delimiter=spec.separator or ";")
            if reader.fieldnames is None:
                raise SourceFormatError(f"En-tête CSV absent: {source_path}")
            for row_number, row in enumerate(reader, 1):
                try:
                    raw: Mapping[str, Any] | MalformedRecord = _extract_csv(spec, row)
                except Exception as exc:  # ligne illisible isolée
                    raw = MalformedRecord(_clip(str(exc) or type(exc).__name__, 512) or "")
                yield row_number, raw
        return
    for row_number, obj in enumerate(iter_json_array(source_path), 1):
        try:
            raw = _extract_json(spec, obj)
        except Exception as exc:
            raw = MalformedRecord(_clip(str(exc) or type(exc).__name__, 512) or "")
        yield row_number, raw


def parse_decimal(value: Any) -> Decimal:
    """Convertit une valeur source en Decimal exact ; refuse float et NaN/Inf."""
    if value is None:
        raise ValueError("valeur absente")
    if isinstance(value, bool):
        raise ValueError("booléen refusé")
    if isinstance(value, float):
        raise ValueError("float interdit pour un montant ou une quantité")
    if isinstance(value, Decimal):
        decimal_value = value
    elif isinstance(value, int):
        decimal_value = Decimal(value)
    elif isinstance(value, str):
        text = (
            value.strip()
            .replace("\u00a0", "")
            .replace("\u202f", "")
            .replace(" ", "")
        )
        if not text:
            raise ValueError("valeur vide")
        if "," in text:
            if text.count(",") > 1:
                raise ValueError("séparateur décimal ambigu")
            text = text.replace(",", ".")
        if text.count(".") > 1:
            raise ValueError("séparateur décimal ambigu")
        decimal_value = Decimal(text)
    else:
        raise ValueError(f"type numérique non pris en charge: {type(value).__name__}")
    if not decimal_value.is_finite():
        raise ValueError("nombre non fini")
    return decimal_value


def _as_text(value: Any) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, int):
        return str(value)
    if isinstance(value, Decimal):
        return format(value, "f")
    return None


def _parse_date_strict(value: Any, spec: ApplicationDefinition) -> date:
    if not isinstance(value, str):
        raise ValueError("date textuelle attendue")
    text = value.strip()
    if not spec.date_pattern.fullmatch(text):
        raise ValueError(f"format attendu {spec.date_format}")
    parsed = datetime.strptime(text, spec.date_format).date()
    if parsed.strftime(spec.date_format) != text:
        raise ValueError(f"format attendu {spec.date_format}")
    return parsed


def _rejected(
    application_code: str,
    issues: list[QualityIssue],
    invoice_number: str | None = None,
) -> NormalizationOutcome:
    unique: list[QualityIssue] = []
    seen: set[tuple[str, str]] = set()
    for issue in issues:
        key = (issue.rule_code, issue.field_name)
        if key not in seen:
            seen.add(key)
            unique.append(issue)
    reason = unique[0].rule_code if unique else "REJECTED"
    return NormalizationOutcome(
        application_code=application_code,
        invoice=None,
        issues=tuple(unique),
        reason_code=_clip(reason, 48) or "REJECTED",
        invoice_number=invoice_number,
    )


def _exceeds_scale(value: Decimal, scale: int) -> bool:
    """Vrai si la valeur porte une précision non nulle au-delà de `scale`."""
    sign, digits, exponent = value.as_tuple()
    if not isinstance(exponent, int):  # non fini
        return True
    if exponent >= -scale:
        return False
    cut = -scale - exponent
    return any(digit != 0 for digit in digits[-cut:])


def normalize_record(
    application_code: str, raw: Mapping[str, Any] | MalformedRecord
) -> NormalizationOutcome:
    """Valide et normalise un enregistrement source canonique."""
    spec = get_application(application_code)
    app_code = spec.code
    if isinstance(raw, MalformedRecord):
        return _rejected(
            app_code,
            [
                QualityIssue(
                    rule_code="MALFORMED_ROW",
                    severity="ERROR",
                    field_name="",
                    source_value=None,
                    expected_value=None,
                    message=_clip(raw.message or "Enregistrement illisible.", 512) or "",
                    resolution="REJECTED",
                )
            ],
        )
    if not isinstance(raw, Mapping):
        return _rejected(
            app_code,
            [
                QualityIssue(
                    rule_code="MALFORMED_ROW",
                    severity="ERROR",
                    field_name="",
                    source_value=None,
                    expected_value=None,
                    message="Enregistrement source non exploitable.",
                    resolution="REJECTED",
                )
            ],
        )

    errors: list[QualityIssue] = []

    def add_error(
        rule_code: str,
        field_name: str,
        source_value: Any,
        expected_value: Any,
        message: str,
    ) -> None:
        errors.append(
            QualityIssue(
                rule_code=rule_code,
                severity="ERROR",
                field_name=_clip(field_name, 64) or "",
                source_value=_clip(source_value, 255),
                expected_value=_clip(expected_value, 255),
                message=_clip(message, 512) or "",
                resolution="REJECTED",
            )
        )

    # Numéro de facture : texte conservé sans réécriture. La comparaison de
    # clé alignée sur utf8mb4_unicode_ci est limitée à l'ASCII imprimable sans
    # espace ; tout identifiant ambigu (espace, contrôle, non-ASCII) est rejeté.
    raw_number = raw.get("invoice_number")
    invoice_number: str | None = None
    if isinstance(raw_number, str) and raw_number == "":
        add_error(
            "MISSING_INVOICE_NUMBER",
            "invoice_number",
            raw_number,
            "texte non vide",
            "Numéro de facture absent ou illisible.",
        )
    elif raw_number is None:
        add_error(
            "MISSING_INVOICE_NUMBER",
            "invoice_number",
            raw_number,
            "texte non vide",
            "Numéro de facture absent ou illisible.",
        )
    elif not isinstance(raw_number, str):
        add_error(
            "UNSUPPORTED_INVOICE_NUMBER",
            "invoice_number",
            raw_number,
            "texte ASCII imprimable sans espace",
            "Numéro de facture non textuel ou non pris en charge.",
        )
    elif len(raw_number) > 64:
        add_error(
            "FIELD_TOO_LONG",
            "invoice_number",
            raw_number,
            "64 caractères maximum",
            "Numéro de facture trop long pour VARCHAR(64).",
        )
    elif any(not (0x21 <= ord(char) <= 0x7E) for char in raw_number):
        add_error(
            "UNSUPPORTED_INVOICE_NUMBER",
            "invoice_number",
            raw_number,
            "ASCII imprimable sans espace, 1..64 caractères",
            "Numéro de facture ambigu (espace, contrôle ou non-ASCII) "
            "non pris en charge par le contrat de clé.",
        )
    else:
        invoice_number = raw_number

    def required_text(
        raw_field: str, field_name: str, max_len: int
    ) -> str | None:
        text = _as_text(raw.get(raw_field))
        if text is None or not text.strip():
            add_error(
                "MISSING_FIELD",
                field_name,
                raw.get(raw_field),
                "texte non vide",
                f"Champ obligatoire absent: {field_name}.",
            )
            return None
        text = text.strip()
        if len(text) > max_len:
            add_error(
                "FIELD_TOO_LONG",
                field_name,
                text,
                f"{max_len} caractères maximum",
                f"Champ {field_name} trop long pour VARCHAR({max_len}).",
            )
            return None
        return text

    supplier_code = required_text("supplier_code", "supplier_code", 64)
    supplier_name = required_text("supplier_name", "supplier_name", 128)
    service_name = required_text("service_name", "service_name", 64)
    raw_status = required_text("status_raw", "raw_status", 32)

    client_raw_text = _as_text(raw.get("client_name"))
    client_name: str | None = None
    client_missing = False
    if client_raw_text is None or not client_raw_text.strip():
        client_missing = True
        client_name = UNKNOWN_CLIENT_NAME
    else:
        client_name = client_raw_text.strip()
        if len(client_name) > 128:
            add_error(
                "FIELD_TOO_LONG",
                "client_name",
                client_name,
                "128 caractères maximum",
                "Nom client trop long pour VARCHAR(128).",
            )
            client_name = None

    document_value = _as_text(raw.get("document_type_code"))
    document_type_code: str | None = None
    if document_value is None or not document_value.strip():
        add_error(
            "MISSING_FIELD",
            "document_type_code",
            raw.get("document_type_code"),
            SUPPORTED_DOCUMENT_TYPE,
            "Type de document absent.",
        )
    else:
        candidate = document_value.strip()
        if candidate != SUPPORTED_DOCUMENT_TYPE:
            add_error(
                "UNSUPPORTED_DOCUMENT_TYPE",
                "document_type_code",
                candidate,
                SUPPORTED_DOCUMENT_TYPE,
                "Type de document non pris en charge ; seul 380 est accepté.",
            )
        else:
            document_type_code = candidate

    currency_value = _as_text(raw.get("currency_code"))
    currency_code: str | None = None
    if currency_value is None or not currency_value.strip():
        add_error(
            "MISSING_FIELD",
            "currency_code",
            raw.get("currency_code"),
            SUPPORTED_CURRENCY,
            "Devise absente.",
        )
    else:
        candidate = currency_value.strip().upper()
        if candidate != SUPPORTED_CURRENCY:
            add_error(
                "UNSUPPORTED_CURRENCY",
                "currency_code",
                candidate,
                SUPPORTED_CURRENCY,
                "Devise non prise en charge ; seule EUR est acceptée.",
            )
        else:
            currency_code = candidate

    invoice_date: date | None = None
    invoice_date_key: int | None = None
    try:
        invoice_date = _parse_date_strict(raw.get("invoice_date"), spec)
        invoice_date_key = int(invoice_date.strftime("%Y%m%d"))
    except (ValueError, OverflowError) as exc:
        add_error(
            "INVALID_DATE",
            "invoice_date_key",
            raw.get("invoice_date"),
            spec.date_format,
            f"Date de facture invalide pour {app_code}: {exc}.",
        )

    due_date: date | None = None
    due_date_key: int | None = None
    raw_due = raw.get("due_date")
    if raw_due is not None and not (
        isinstance(raw_due, str) and not raw_due.strip()
    ):
        try:
            due_date = _parse_date_strict(raw_due, spec)
            due_date_key = int(due_date.strftime("%Y%m%d"))
        except (ValueError, OverflowError) as exc:
            add_error(
                "INVALID_DATE",
                "due_date_key",
                raw_due,
                spec.date_format,
                f"Date d'échéance invalide pour {app_code}: {exc}.",
            )

    def decimal_field(
        raw_field: str,
        field_name: str,
        quantum: Decimal,
        scale: int,
        max_abs: Decimal,
    ) -> Decimal | None:
        value = raw.get(raw_field)
        if value is None or (isinstance(value, str) and not value.strip()):
            add_error(
                "INVALID_NUMBER",
                field_name,
                value,
                "nombre décimal exact",
                f"Valeur numérique absente pour {field_name}.",
            )
            return None
        try:
            parsed = parse_decimal(value)
        except (ValueError, InvalidOperation, OverflowError) as exc:
            add_error(
                "INVALID_NUMBER",
                field_name,
                value,
                "nombre décimal exact",
                f"Valeur numérique invalide pour {field_name}: {exc}.",
            )
            return None
        if _exceeds_scale(parsed, scale):
            add_error(
                "EXCESS_PRECISION",
                field_name,
                value,
                f"au plus {scale} décimales",
                f"Précision non nulle au-delà de {scale} décimales "
                f"pour {field_name} : arrondi silencieux refusé.",
            )
            return None
        if abs(parsed) > max_abs:
            add_error(
                "NUMBER_OUT_OF_RANGE",
                field_name,
                value,
                f"|valeur| <= {max_abs}",
                f"Valeur numérique hors capacité DECIMAL pour {field_name}.",
            )
            return None
        try:
            return parsed.quantize(quantum)
        except (InvalidOperation, OverflowError) as exc:
            add_error(
                "INVALID_NUMBER",
                field_name,
                value,
                "nombre décimal exact",
                f"Valeur numérique invalide pour {field_name}: {exc}.",
            )
            return None

    max_amount = Decimal("9999999999999.99")
    net_amount = decimal_field("net_amount", "net_amount", _Q2, 2, max_amount)
    vat_amount = decimal_field("vat_amount", "vat_amount", _Q2, 2, max_amount)
    ttc_source_amount = decimal_field(
        "ttc_source_amount", "ttc_source_amount", _Q2, 2, max_amount
    )

    for field_name, amount in (
        ("net_amount", net_amount),
        ("vat_amount", vat_amount),
        ("ttc_source_amount", ttc_source_amount),
    ):
        if amount is not None and amount < 0:
            add_error(
                "NEGATIVE_AMOUNT",
                field_name,
                amount,
                ">= 0",
                f"Montant négatif interdit pour {field_name}.",
            )

    if (
        net_amount is not None
        and vat_amount is not None
        and net_amount >= 0
        and vat_amount >= 0
        and net_amount + vat_amount > max_amount
    ):
        add_error(
            "TTC_ANALYTICAL_OUT_OF_RANGE",
            "ttc_analytical_amount",
            net_amount + vat_amount,
            f"<= {max_amount}",
            "TTC analytique HT + TVA hors capacité DECIMAL(15,2).",
        )

    line_count = raw.get("line_count", 0)
    try:
        line_count_int = int(line_count)
    except (TypeError, ValueError):
        line_count_int = -1
    if line_count_int < 0:
        add_error(
            "MALFORMED_ROW",
            "line_count",
            line_count,
            "entier >= 0",
            "Nombre de lignes source illisible.",
        )
        line_count_int = 0

    single_line_label: str | None = None
    single_line_quantity: Decimal | None = None
    single_line_unit_price: Decimal | None = None
    single_line_vat_rate: Decimal | None = None

    if line_count_int == 1:
        label_text = _as_text(raw.get("single_line_label"))
        if label_text is not None and label_text.strip():
            single_line_label = label_text.strip()
            if len(single_line_label) > 255:
                add_error(
                    "FIELD_TOO_LONG",
                    "single_line_label",
                    single_line_label,
                    "255 caractères maximum",
                    "Libellé de ligne trop long pour VARCHAR(255).",
                )
                single_line_label = None
        single_line_quantity = decimal_field(
            "single_line_quantity",
            "single_line_quantity",
            _Q3,
            3,
            Decimal("999999999.999"),
        )
        single_line_unit_price = decimal_field(
            "single_line_unit_price",
            "single_line_unit_price",
            _Q4,
            4,
            Decimal("99999999999.9999"),
        )
        single_line_vat_rate = decimal_field(
            "single_line_vat_rate",
            "single_line_vat_rate",
            _Q2,
            2,
            Decimal("999.99"),
        )
        if single_line_quantity is not None and single_line_quantity < 0:
            add_error(
                "NEGATIVE_AMOUNT",
                "single_line_quantity",
                single_line_quantity,
                ">= 0",
                "Quantité négative interdite.",
            )
        if single_line_unit_price is not None and single_line_unit_price < 0:
            add_error(
                "NEGATIVE_AMOUNT",
                "single_line_unit_price",
                single_line_unit_price,
                ">= 0",
                "Prix unitaire négatif interdit.",
            )
        if single_line_vat_rate is not None and not (
            0 <= single_line_vat_rate <= 100
        ):
            add_error(
                "VAT_RATE_OUT_OF_RANGE",
                "single_line_vat_rate",
                single_line_vat_rate,
                "entre 0 et 100",
                "Taux de TVA hors de l'intervalle 0..100.",
            )

        quantities_ok = (
            single_line_quantity is not None
            and single_line_unit_price is not None
            and single_line_quantity >= 0
            and single_line_unit_price >= 0
        )
        if quantities_ok and net_amount is not None:
            line_net = (single_line_quantity * single_line_unit_price).quantize(
                _Q2, rounding=ROUND_HALF_UP
            )
            if line_net != net_amount:
                add_error(
                    "LINE_NET_MISMATCH",
                    "net_amount",
                    net_amount,
                    line_net,
                    "Net de ligne (quantité x prix unitaire, ROUND_HALF_UP) "
                    "différent du net d'en-tête.",
                )
        if (
            quantities_ok
            and single_line_vat_rate is not None
            and 0 <= single_line_vat_rate <= 100
            and vat_amount is not None
        ):
            line_net = (single_line_quantity * single_line_unit_price).quantize(
                _Q2, rounding=ROUND_HALF_UP
            )
            line_vat = (line_net * single_line_vat_rate / _HUNDRED).quantize(
                _Q2, rounding=ROUND_HALF_UP
            )
            if line_vat != vat_amount:
                add_error(
                    "LINE_VAT_MISMATCH",
                    "vat_amount",
                    vat_amount,
                    line_vat,
                    "TVA de ligne (net x taux / 100, ROUND_HALF_UP) "
                    "différente de la TVA d'en-tête.",
                )

    if errors:
        return _rejected(app_code, errors, invoice_number)

    # Toutes les valeurs requises sont valides ici.
    assert invoice_number is not None
    assert invoice_date is not None and invoice_date_key is not None
    assert document_type_code is not None
    assert currency_code is not None
    assert supplier_code is not None and supplier_name is not None
    assert client_name is not None
    assert service_name is not None and raw_status is not None
    assert net_amount is not None and vat_amount is not None
    assert ttc_source_amount is not None

    warnings: list[QualityIssue] = []
    if client_missing:
        warnings.append(
            QualityIssue(
                rule_code="BUYER_MISSING_UNKNOWN",
                severity="WARNING",
                field_name="client_name",
                source_value=_clip(raw.get("client_name"), 255),
                expected_value=UNKNOWN_CLIENT_NAME,
                message=(
                    "Nom client vide ou absent : facture rattachée au membre "
                    f"inconnu {UNKNOWN_CLIENT_NAME} de l'application."
                ),
                resolution="UNKNOWN_MEMBER",
            )
        )

    analytical_ttc = net_amount + vat_amount
    if ttc_source_amount != analytical_ttc:
        warnings.append(
            QualityIssue(
                rule_code="TTC_MISMATCH_RECALC",
                severity="WARNING",
                field_name="ttc_source_amount",
                source_value=str(ttc_source_amount),
                expected_value=str(analytical_ttc),
                message=(
                    "TTC source différent de HT + TVA ; le TTC analytique est "
                    "recalculé et le TTC source conservé pour audit."
                ),
                resolution="RECALCULATED",
            )
        )

    invoice = NormalizedInvoice(
        application_code=app_code,
        invoice_number=invoice_number,
        invoice_date=invoice_date,
        invoice_date_key=invoice_date_key,
        due_date=due_date,
        due_date_key=due_date_key,
        document_type_code=document_type_code,
        currency_code=currency_code,
        supplier_code=supplier_code,
        supplier_name=supplier_name,
        client_name=client_name,
        service_name=service_name,
        raw_status=raw_status,
        single_line_label=single_line_label,
        single_line_quantity=single_line_quantity,
        single_line_unit_price=single_line_unit_price,
        single_line_vat_rate=single_line_vat_rate,
        net_amount=net_amount,
        vat_amount=vat_amount,
        ttc_source_amount=ttc_source_amount,
        issues=tuple(warnings),
    )
    return NormalizationOutcome(
        application_code=app_code,
        invoice=invoice,
        issues=tuple(warnings),
        reason_code=None,
        invoice_number=invoice.invoice_number,
    )


def iter_normalized(
    application_code: str, path: str | Path
) -> Iterator[tuple[int, NormalizationOutcome]]:
    """Itère les résultats de normalisation dans l'ordre du fichier."""
    for row_number, raw in iter_source_records(application_code, path):
        yield row_number, normalize_record(application_code, raw)


def date_dimension_row(day: date) -> tuple[Any, ...]:
    """Ligne complète de `dim_date` pour une date donnée."""
    iso = day.isocalendar()
    return (
        int(day.strftime("%Y%m%d")),
        day,
        day.year,
        (day.month - 1) // 3 + 1,
        day.month,
        _MONTH_NAMES_FR[day.month],
        day.day,
        int(iso.week),
        day.isoweekday(),
        _DAY_NAMES_FR[day.isoweekday()],
        1 if day.isoweekday() >= 6 else 0,
    )


def invoice_signature(invoice: NormalizedInvoice) -> bytes:
    """Empreinte de la charge utile fact_invoice (profilage).

    Le numéro est la clé de comparaison, et `supplier_name` est un libellé SCD1
    de `dim_supplier` hors charge utile `fact_invoice` : une variation de libellé
    seul n'est pas un conflit de doublon, conformément au loader.
    """
    payload = (
        invoice.invoice_date_key,
        invoice.due_date_key,
        invoice.document_type_code,
        invoice.currency_code,
        invoice.supplier_code,
        invoice.client_name,
        invoice.service_name,
        invoice.raw_status,
        invoice.single_line_label,
        None if invoice.single_line_quantity is None else str(invoice.single_line_quantity),
        None if invoice.single_line_unit_price is None else str(invoice.single_line_unit_price),
        None if invoice.single_line_vat_rate is None else str(invoice.single_line_vat_rate),
        str(invoice.net_amount),
        str(invoice.vat_amount),
        str(invoice.ttc_source_amount),
    )
    return hashlib.blake2b(repr(payload).encode("utf-8"), digest_size=16).digest()


@dataclass
class ProfileSummary:
    application_code: str
    source_file: str
    rows_read: int = 0
    rows_accepted: int = 0
    rows_rejected: int = 0
    rows_duplicate_identical: int = 0
    rows_duplicate_conflicting: int = 0
    warning_count: int = 0
    total_net: Decimal = Decimal("0")
    total_vat: Decimal = Decimal("0")
    total_ttc_source: Decimal = Decimal("0")
    total_ttc_analytical: Decimal = Decimal("0")
    warnings_by_rule: Counter[str] = field(default_factory=Counter)
    rejections_by_rule: Counter[str] = field(default_factory=Counter)

    @property
    def rows_duplicate(self) -> int:
        return self.rows_duplicate_identical + self.rows_duplicate_conflicting

    @property
    def consistent_counts(self) -> bool:
        return self.rows_read == (
            self.rows_accepted + self.rows_rejected + self.rows_duplicate
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "application_code": self.application_code,
            "source_file": self.source_file,
            "rows_read": self.rows_read,
            "rows_accepted": self.rows_accepted,
            "rows_rejected": self.rows_rejected,
            "rows_duplicate": self.rows_duplicate,
            "rows_duplicate_identical": self.rows_duplicate_identical,
            "rows_duplicate_conflicting": self.rows_duplicate_conflicting,
            "warning_count": self.warning_count,
            "total_net": str(self.total_net),
            "total_vat": str(self.total_vat),
            "total_ttc_source": str(self.total_ttc_source),
            "total_ttc_analytical": str(self.total_ttc_analytical),
            "warnings_by_rule": dict(sorted(self.warnings_by_rule.items())),
            "rejections_by_rule": dict(sorted(self.rejections_by_rule.items())),
        }


def profile_source(application_code: str, path: str | Path) -> ProfileSummary:
    """Normalise un fichier source sans base et réconcilie les compteurs.

    Les doublons internes au fichier sont détectés par empreinte de charge utile
    afin de rester économe en mémoire sur les volumétries étendues.
    """
    spec = get_application(application_code)
    summary = ProfileSummary(application_code=spec.code, source_file=str(path))
    seen: dict[str, bytes] = {}
    for _row_number, outcome in iter_normalized(spec.code, path):
        summary.rows_read += 1
        if not outcome.accepted:
            summary.rows_rejected += 1
            for issue in outcome.issues:
                summary.rejections_by_rule[issue.rule_code] += 1
            continue
        invoice = outcome.invoice
        assert invoice is not None
        key = invoice.invoice_number.casefold()
        signature = invoice_signature(invoice)
        previous = seen.get(key)
        if previous is not None:
            if previous == signature:
                summary.rows_duplicate_identical += 1
            else:
                summary.rows_duplicate_conflicting += 1
            continue
        seen[key] = signature
        summary.rows_accepted += 1
        summary.total_net += invoice.net_amount
        summary.total_vat += invoice.vat_amount
        summary.total_ttc_source += invoice.ttc_source_amount
        summary.total_ttc_analytical += invoice.net_amount + invoice.vat_amount
        for issue in outcome.issues:
            summary.warning_count += 1
            summary.warnings_by_rule[issue.rule_code] += 1
    return summary
