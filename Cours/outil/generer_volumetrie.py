#!/usr/bin/env python3
"""Jeu synthétique reproductible : 5 000 x facteur factures, structures inchangées.

L'outil crée des identifiants de facture distincts à partir des sources, et
décale les dates valides de manière déterministe. Il conserve les montants,
les autres attributs et les anomalies originales. Ce n'est pas un corrigé
d'intégration ni un générateur de nouvelles pratiques métier.
"""
import argparse
import copy
import csv
import json
from datetime import datetime, timedelta
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
def date_decalee(valeur, fmt, jours):
    if not isinstance(valeur, str) or not valeur:
        return valeur
    try:
        return (datetime.strptime(valeur, fmt) + timedelta(days=jours)).strftime(fmt)
    except ValueError:
        return valeur  # conserver les anomalies de format éventuelles

def nouveau_id(valeur, cycle):
    return f"{valeur}-V{cycle:04d}" if valeur else valeur

def dates(obj, champs, fmt, jours):
    for champ in champs:
        if champ in obj:
            obj[champ] = date_decalee(obj[champ], fmt, jours)

def csv_source(nom, sep, identifiant, champs_dates, fmt, facteur, destination):
    with (BASE / "donnees" / nom).open(encoding="utf-8-sig", newline="") as entree:
        lecteur = csv.DictReader(entree, delimiter=sep)
        champs = lecteur.fieldnames
        donnees = list(lecteur)
    with (destination / nom).open("w", encoding="utf-8-sig", newline="") as sortie:
        ecrivain = csv.DictWriter(sortie, fieldnames=champs, delimiter=sep)
        ecrivain.writeheader()
        for cycle in range(facteur):
            for original in donnees:
                r = original.copy()
                r[identifiant] = nouveau_id(r[identifiant], cycle)
                dates(r, champs_dates, fmt, (cycle * 7) % 365)
                ecrivain.writerow(r)
    return len(donnees) * facteur

def json_source(nom, facteur, destination):
    donnees = json.loads((BASE / "donnees" / nom).read_text(encoding="utf-8-sig"))
    with (destination / nom).open("w", encoding="utf-8") as sortie:
        sortie.write("[\n")
        premier = True
        for cycle in range(facteur):
            jours = (cycle * 7) % 365
            for original in donnees:
                r = copy.deepcopy(original)
                if nom == "translog.json":
                    if "invoiceId" in r:
                        r["invoiceId"] = nouveau_id(r["invoiceId"], cycle)
                    dates(r, ["issuedAt"], "%Y-%m-%d", jours)
                    if isinstance(r.get("payment"), dict):
                        dates(r["payment"], ["dueDate"], "%Y-%m-%d", jours)
                    if r.get("shipmentReference"):
                        r["shipmentReference"] = nouveau_id(r["shipmentReference"], cycle)
                else:
                    if isinstance(r.get("document"), dict):
                        if "reference" in r["document"]:
                            r["document"]["reference"] = nouveau_id(r["document"]["reference"], cycle)
                        dates(r["document"], ["issued"], "%Y%m%d", jours)
                    dates(r, ["deadline"], "%Y%m%d", jours)
                if not premier:
                    sortie.write(",\n")
                json.dump(r, sortie, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                premier = False
        sortie.write("\n]\n")
    return len(donnees) * facteur

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--facteur", type=int, default=100, help="100 = 500 000 factures")
    parser.add_argument("--sortie", type=Path, default=BASE / "donnees_volumetrie")
    args = parser.parse_args()
    if not 1 <= args.facteur <= 100:
        parser.error("Le facteur doit être compris entre 1 et 100.")
    destination = args.sortie.resolve()
    try:
        destination.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        parser.error("Choisissez un nouveau dossier de sortie (aucun fichier n'est écrasé).")
    resultats = {
        "retail.csv": csv_source("retail.csv", ";", "numero", ["date_facture", "echeance"], "%d/%m/%Y", args.facteur, destination),
        "equipro.csv": csv_source("equipro.csv", ",", "ref", ["jour", "due"], "%m-%d-%Y", args.facteur, destination),
        "translog.json": json_source("translog.json", args.facteur, destination),
        "digiserv.json": json_source("digiserv.json", args.facteur, destination),
    }
    for nom, nb in resultats.items():
        print(f"{nom}: {nb:,}")
    print(f"Total : {sum(resultats.values()):,} factures")
if __name__ == "__main__":
    main()
