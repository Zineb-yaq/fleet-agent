# Fleet Agent : agent IA de gestion de flotte industrielle

Supervision temps réel, maintenance, analyse de conduite et affectation d'une flotte mixte (camions, chariots, engins).

**État : semaine 6.** Simulateur, ingestion MQTT, alertes par règles, maintenance à l'usure et mini GMAO, score de conduite, modèle de consommation, affectation OR-Tools, maintenance prédictive, dashboard temps réel.

Dashboard : http://localhost:8501 après `docker compose up --build`.

## Démarrage rapide (Docker)

```bash
docker compose up --build
```

Services lancés : PostgreSQL (TimescaleDB + PostGIS), Mosquitto, seed du référentiel, ingestion, simulateur (30 véhicules, temps accéléré x10).

Variables utiles :

```bash
VEHICLES=50 SPEED_FACTOR=20 docker compose up --build
```

## Démarrage sans Docker

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# base PostgreSQL + PostGIS locale, broker Mosquitto local
python -m scripts.seed_db --dsn postgresql://fleet:fleet@localhost:5432/fleet
python -m ingestion.ingest &
python -m simulator.simulator --output mqtt --speed-factor 10
```

## Générer un historique

```bash
# 7 jours simulés en CSV, puis chargement en base
python -m simulator.simulator --output csv --duration-min 10080 --tick 30 --no-sleep \
       --start 2026-12-07T00:00:00+00:00 --out-dir data/sim7d
python -m ingestion.ingest --csv-dir data/sim7d
```

Avec `--tick 5`, 7 jours et 30 véhicules produisent environ 3,6 millions de lignes (450 Mo de CSV). `--tick 30` divise ce volume par 6.

`data/sim*/anomalies_truth.csv` contient la vérité terrain des anomalies injectées. Ne la chargez pas en base : elle sert uniquement à évaluer la détection.

## Alertes (semaine 2)

6 règles : code défaut, surchauffe, tension basse, sortie de zone, perte de signal, fuite de carburant.

```bash
python -m services.alerts                     # temps réel
python -m services.alerts --replay --reset    # rejoue l'historique en base
python -m scripts.eval_alerts --truth data/sim7d/anomalies_truth.csv
```

Résultats sur 3 jours simulés (30 véhicules, `--tick 10 --anomaly-rate 3`) :

| Règle | Alertes | Précision |
|---|---|---|
| code_defaut | 48 | 1,00 |
| perte_signal | 107 | 1,00 |
| tension_basse | 27 | 0,96 |
| surchauffe | 16 | 1,00 |
| sortie_zone | 11 | 1,00 |
| fuite_carburant | 10 | 1,00 |

Rappel global 0,94. La règle surchauffe précède le code P0217 de 14,5 min (médiane). La règle tension précède P0562 de 115 min. Ces chiffres viennent d'un simulateur. Ils mesurent la cohérence des règles, pas leur valeur sur une vraie flotte.

## Maintenance (semaine 3)

Usure = part de l'intervalle d'entretien consommée (30 000 km camions, 500 h chariots, 250 h engins). Ordre préventif proposé dès 80 %, correctif sur panne ou alerte critique, planning sous capacité d'atelier. Onglet **Maintenance** du dashboard : Valider, Démarrer (immobilise le véhicule via MQTT), Clôturer (le libère).

```bash
python -m services.maintenance --once
python -m scripts.eval_maintenance --days 180 --runs 20
```

Comparaison sur 180 jours, 20 tirages, capacité 3 véhicules par jour (historique de 3 jours simulés) :

| Indicateur | Calendrier par type | À l'usure (seuil 0,9) |
|---|---|---|
| Entretiens | 105 | 116 |
| Entretiens trop tôt (usure < 70 %) | 3 | 0 |
| Véhicule-jours au-delà de 100 % | 222 | 0 |
| Usure moyenne à l'entretien | 0,98 | 0,91 |

Le calendrier par type utilise la période intervalle / usage moyen du type (78 jours camions, 48 chariots, 28 engins). La politique à l'usure supprime les retards au prix de 10 % d'entretiens en plus. L'écart vient de la dispersion d'usage entre véhicules, faible dans le simulateur (8 à 15 %). Sur une vraie flotte, elle est souvent plus forte.

## Conduite et consommation (semaine 4)

```bash
python -m services.driving --once --validate
python -m scripts.ved_model --ved-dir data/ved --max-files 4
```

**Score de conduite** (3 jours simulés, 30 conducteurs). Corrélation de Spearman avec l'agressivité cachée du simulateur (négative attendue) :

| Type | Conducteurs | Score | Meilleur indicateur seul |
|---|---|---|---|
| Camion | 15 | -0,99 | excès de vitesse (0,99) |
| Chariot | 10 | -0,69 | excès de vitesse (0,84) |
| Engin | 5 | -0,80 | surconsommation (0,80) |
| Tous | 30 | -0,69 | surconsommation (0,65) |

Baseline : nombre de freinages brusques seul, 0,55. Le -0,99 des camions reflète la régularité du simulateur, pas une performance réelle. Les poids n'ont pas été réglés sur la vérité cachée, pour ne pas tricher.

**Consommation sur VED** (données réelles, 4 semaines, 169 véhicules thermiques, test sur 34 véhicules jamais vus) :

| Modèle | MAE (L/h) | Erreur médiane par trajet |
|---|---|---|
| Linéaire sur la vitesse | 2,59 | 21,4 % |
| Gradient boosting (vitesse, accélération, régime, cylindrée, poids) | 1,29 | 8,1 % |

Pour VED, téléchargez `Data/VED_DynamicData_Part1.7z` et `Data/VED_Static_Data_ICE&HEV.xlsx` depuis https://github.com/gsoh/VED, puis extrayez l'archive dans `data/ved/` avec 7-Zip.

## Affectation des missions (semaine 5)

```bash
python -m scripts.generate_missions --date 2026-12-08 --n 30
python -m services.assignment propose --date 2026-12-08
python -m services.assignment validate --date 2026-12-08
python -m scripts.eval_assignment --vehicles 30 50 --missions 10 30 60 --seeds 10
```

Pour que les camions exécutent les missions validées au lieu d'inventer leurs trajets :

```bash
SIM_FLAGS=--missions-from-db docker compose up --build -d
```

Sous PowerShell : `$env:SIM_FLAGS="--missions-from-db"; docker compose up --build -d`

Comparaison sur instances générées (10 tirages par ligne) :

| Véhicules | Missions | Non affectées glouton | Non affectées CP-SAT | Km à vide / mission glouton | Km à vide / mission CP-SAT | Temps max CP-SAT |
|---|---|---|---|---|---|---|
| 30 | 10 | 0,5 | 0,4 | 0,87 | 0,53 | 0,02 s |
| 30 | 30 | 2,8 | 2,1 | 1,41 | 1,26 | 0,19 s |
| 30 | 60 | 8,9 | 6,6 | 2,05 | 1,89 | 1,48 s |
| 50 | 30 | 1,3 | 1,3 | 0,64 | 0,59 | 0,24 s |
| 50 | 60 | 3,1 | 2,6 | 0,98 | 0,78 | 1,26 s |

CP-SAT trouve l'optimum sur toutes les instances, sans contrainte violée. Son avantage grandit quand les véhicules manquent. Quand ils abondent, les deux méthodes se valent. Les km à vide restent faibles parce que les 3 dépôts sont proches (moins de 25 km) et que les distances sont à vol d'oiseau.

## Maintenance prédictive (semaine 6)

**Volet A, SCANIA Component X (données réelles).** Téléchargez le jeu depuis le catalogue SND (DOI 10.5878/jvb5-d390), placez les CSV dans `data/scania/`, puis :

```bash
python -m scripts.scania_model --data-dir data/scania           # validation
python -m scripts.scania_model --data-dir data/scania --test    # une seule fois, à la fin
```

Baselines en validation : toujours prédire 0 coûte 57 400, toujours prédire 4 coûte 49 566. Le script compare la classe la plus probable et la décision à coût minimal (probabilités x matrice de coûts). Il n'a pas été testé sur les vraies données (site inaccessible depuis l'environnement de développement), seulement sur un faux jeu au même format : `python -m scripts.fake_scania`.

**Volet B, flotte simulée.** Cible : panne bloquante dans les N heures.

```bash
python -m services.predictive train --truth data/sim10d/anomalies_truth.csv --horizon 24
python -m services.predictive score --once
```

10 jours simulés (`--tick 10 --anomaly-rate 3`), entraînement sur 7 jours, test sur les 3 suivants :

| Horizon | Méthode | AUC-PR | Précision | Rappel | Pannes anticipées | Avance médiane |
|---|---|---|---|---|---|---|
| 24 h | Règles semaine 2 | 0,49 | 0,96 | 0,16 | 89 % | 4,0 h |
| 24 h | Modèle | 0,56 | 0,44 | 0,51 | 100 % | 21,2 h |
| 6 h | Règles semaine 2 | 0,47 | 0,88 | 0,46 | 79 % | 2,6 h |
| 6 h | Modèle | 0,57 | 0,54 | 0,50 | 93 % | 2,6 h |

Le modèle anticipe plus de pannes que les règles, au prix de plus de fausses alertes. Les règles restent très précises. Avec `--anomaly-rate 3`, les pannes sont fréquentes (133 en 10 jours pour 30 véhicules), d'où une part de positifs élevée (39,5 % à 24 h). Au-dessus de 50 % de risque, le service crée un ordre `predictif` à valider dans l'onglet Maintenance.

## Requêtes de contrôle

```sql
SELECT count(*) FROM telemetry;
SELECT * FROM v_last_position;
SELECT vehicle_id, code_dtc, severite, ts FROM fault_codes ORDER BY ts DESC LIMIT 20;

-- messages hors de la zone d'exploitation
SELECT t.vehicle_id, count(*)
FROM telemetry t, zones z
WHERE NOT ST_Intersects(t.geom, z.geom)
GROUP BY 1;
```

## Structure

```text
common/fleet.py          définition déterministe de la flotte (partagée)
simulator/simulator.py   génération de télémétrie + injection d'anomalies
ingestion/ingest.py      MQTT ou CSV vers PostgreSQL
scripts/seed_db.py       schéma + référentiel
scripts/eval_alerts.py   précision, rappel et délai des alertes
services/alerts.py       moteur de règles d'alerte
services/maintenance.py  usure, ordres de travail, planning atelier
services/driving.py      score de conduite, surconsommation
scripts/ved_model.py     modèle de consommation sur VED
services/assignment.py   affectation CP-SAT et glouton, validation, dispatch
scripts/generate_missions.py  missions d'une journée
scripts/eval_assignment.py    CP-SAT contre glouton
services/predictive.py   risque de panne, ordres prédictifs
scripts/scania_model.py  SCANIA Component X, décision à coût minimal
scripts/fake_scania.py   faux jeu SCANIA pour tester le pipeline
scripts/eval_maintenance.py  calendrier contre usure
dashboard/app.py         dashboard Streamlit
db/schema.sql            schéma complet
infra/mosquitto.conf     configuration du broker
DECISIONS.md             choix techniques justifiés
```

## Données

Toutes les données sont simulées. Les coordonnées (Casablanca, Mohammedia) sont approximatives. Les jeux publics VED et SCANIA Component X serviront à partir des semaines 4 et 6.
