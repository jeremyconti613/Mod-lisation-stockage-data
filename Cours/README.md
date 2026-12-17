# INVOFLOW — Stockage et modélisation multidimensionnelle

Cahier des charges d'une mission de réalisation, module M1 DATA. Aucun modèle décisionnel corrigé n'est fourni. Le sujet inclut une étude du treillis d'agrégats, de la matérialisation sélective et du rafraîchissement, des exemples d'opérations OLAP et une bibliographie scientifique de Mohammed El Malki et ses co-auteurs.

## Contenu

- `INVOFLOW_Stockage_Modelisation_Multidimensionnelle.pdf` : cahier des charges de la mission.
- `latex/` : sources LaTeX (choisir `sujet.tex` comme document principal dans Overleaf).
- `donnees/` : 5 000 factures fictives, formats CSV et JSON, structures applicatives d'origine.
- `annexes/` : référentiel Excel B2B e-invoicing transmis avec le premier projet et deux XML CII pédagogiques. Les XML ne font pas partie des 5 000 factures et ne constituent pas des fichiers PDF/A-3 Factur-X certifiés conformes.
- `outil/generer_volumetrie.py` : extension synthétique déterministe, sans dépendance Python externe.

## Jeu de données initial

| Application | Fichier | Nombre |
|---|---|---:|
| RETAIL | retail.csv (séparateur point-virgule) | 1 500 |
| TRANSLOG | translog.json (tableau JSON) | 1 250 |
| DIGISERV | digiserv.json (tableau JSON) | 1 250 |
| EQUIPRO | equipro.csv (séparateur virgule) | 1 000 |
| Total | | 5 000 |

Période initiale : novembre 2026 ; devise EUR. Une seule ligne métier par facture dans ce jeu simplifié. Les identifiants et les entités sont fictifs. Des écarts de format, de sémantique, de complétude et de montants existent dans les données sources.

## Jeu de volumétrie

Depuis la racine du dossier, lancer :

```bash
python3 outil/generer_volumetrie.py --facteur 100
```

Le dossier `donnees_volumetrie/` contient alors 500 000 factures : 150 000 RETAIL, 125 000 TRANSLOG, 125 000 DIGISERV, 100 000 EQUIPRO. Pour une phase intermédiaire, utiliser `--facteur 10 --sortie donnees_50000`. Le script refuse d'écraser un dossier existant.

Les structures et vocabulaires des sources sont conservés. Les identifiants de factures sont différenciés et les dates valides décalées. Les montants, valeurs métier et anomalies des originaux sont reproduits. Ce jeu n'est donc pas statistiquement indépendant : il est conçu pour tester la montée en volume, sans modéliser de nouveaux comportements économiques. Ne pas additionner le jeu de 5 000 et celui de 500 000 lors de la comparaison.

## Compilation

Depuis `latex/` : deux passages de `pdflatex sujet.tex` ou `latexmk -pdf sujet.tex` avec une distribution LaTeX complète.
