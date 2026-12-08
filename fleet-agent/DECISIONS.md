# Journal des décisions

Format : date, décision, alternatives écartées, raison. Ce fichier alimente le rapport et la soutenance.

## Semaine 1

### D1. Données simulées pour le temps réel
- **Décision** : simulateur Python maison.
- **Écarté** : jeu public rejoué (aucun jeu public ne couvre camions, chariots et engins avec codes défaut).
- **Raison** : contrôle total des anomalies injectées, donc vérité terrain disponible pour mesurer la détection.

### D2. MQTT (Mosquitto) entre véhicules et serveur
- **Écarté** : HTTP REST, Kafka.
- **Raison** : MQTT est le protocole standard des boîtiers télématiques IoT, léger, avec QoS. Kafka est surdimensionné pour 50 véhicules.

### D3. PostgreSQL + PostGIS + TimescaleDB
- **Écarté** : InfluxDB, MongoDB.
- **Raison** : une seule base pour les séries temporelles (TimescaleDB), le géospatial (PostGIS) et les données métier relationnelles (missions, ordres de travail). Requêtes SQL standard.

### D4. Flotte déterministe (graine fixe)
- **Raison** : mêmes identifiants et mêmes résultats à chaque exécution, donc expériences reproductibles.

### D5. Agressivité du conducteur cachée
- **Décision** : chaque conducteur reçoit un paramètre d'agressivité (loi Beta(2, 5)) qui n'est pas stocké en base.
- **Raison** : le score de conduite de la semaine 4 sera validé contre cette vérité terrain. Contrôle semaine 1 : corrélation de 0,55 entre agressivité et nombre de freinages brusques sur 7 jours simulés.

### D6. Limites assumées du simulateur
- Trajets en ligne droite (pas de réseau routier). Piste d'amélioration : OSMnx ou OSRM.
- Fuseau horaire fixé à UTC+1 pour les horaires de travail.
- `accel_ms2` représente le pic d'accélération sur l'intervalle, comme le rapportent les boîtiers réels, et non la dérivée de la vitesse moyenne.

## Semaine 2

### D7. Alertes par règles avant le ML
- **Raison** : les règles servent de baseline explicable. Les modèles des semaines 4 et 6 devront faire mieux.
- **Seuils** : surchauffe à 103 °C (régime normal observé de 85 à 93 °C), critique à 110 °C. Tension minimale 26,5 V moteur en marche et 23,4 V moteur arrêté pour les camions (13,2 V et 12,0 V pour les autres). Perte de signal après 2 min. Fuite au-delà de 5 L perdus en 1 h sans consommation moteur.

### D8. 3 mesures consécutives exigées
- **Raison** : ignorer un pic isolé de capteur. Test : 296 pics parasites injectés sur 3 jours, 1 seule fausse alerte.

### D9. Hystérésis à la fermeture
- **Décision** : une alerte surchauffe se ferme sous 95 °C, une alerte tension 0,3 V au-dessus du seuil.
- **Raison** : sans marge, les alertes batterie clignotaient (38 alertes pour 18 pannes). Avec marge : 27 alertes pour 22 pannes.

### D10. Horloge flotte plutôt qu'horloge murale
- **Décision** : le temps de référence est le dernier horodatage reçu.
- **Raison** : le même code tourne en direct, en accéléré et en rejeu d'historique.

### D11. Une alerte ouverte par véhicule et par clé
- **Limite connue** : un code défaut reste ouvert jusqu'à son acquittement. Une deuxième panne du même type sur le même véhicule n'est pas signalée tant que la première n'est pas acquittée. Cela explique une partie des ratés (rappel 0,88 sur les ratés d'allumage).

## Semaine 3

### D12. Canal de commandes MQTT vers le simulateur
- **Décision** : topic `fleet/commands/<id>`, actions `immobiliser` et `liberer`.
- **Raison** : un entretien doit avoir un effet réel sur la flotte simulée, sinon la GMAO n'est qu'un tableau.
- **Limite** : à l'immobilisation, le véhicule est replacé à sa base sans trajet de retour simulé.

### D13. Baseline : calendrier par type, pas calendrier unique
- **Écarté** : un entretien tous les 90 jours pour tous. Tous les engins (28 jours d'autonomie d'intervalle) seraient en retard, la comparaison serait truquée.
- **Décision** : période = intervalle / usage moyen du type, comme un plan constructeur calé sur une flotte moyenne.

### D14. Seuils 0,8 (proposition) et 0,9 (évaluation)
- 0,8 laisse le temps de planifier sous contrainte de capacité. 0,9 dans l'évaluation représente le moment où l'atelier prend effectivement le véhicule.

### D15. Correctifs prioritaires, puis échéance la plus proche (EDF)
- **Raison** : règle simple, optimale pour minimiser le retard maximal sur une machine, facile à expliquer.

## Semaine 4

### D16. Score relatif par type (rangs centiles)
- **Raison** : un camion et un chariot n'ont pas les mêmes ordres de grandeur. Le rang centile rend les indicateurs comparables et robustes aux valeurs extrêmes.
- **Limite** : le score classe les conducteurs entre eux. Il ne dit pas si toute l'équipe conduit bien.

### D17. Poids fixés a priori
- Freinages 35 %, accélérations 15 %, excès de vitesse 25 %, surconsommation 25 %. Choisis avant de regarder la vérité cachée, et jamais réglés dessus. Avec 30 conducteurs, un réglage sur la vérité surapprendrait.

### D18. Ralenti affiché mais hors score
- Le simulateur ne relie pas le ralenti au conducteur. L'inclure ajouterait du bruit. Sur une vraie flotte, il faudrait l'intégrer.

### D19. Consommation attendue entraînée sur tous les conducteurs, prédiction croisée par véhicule
- **Écarté** : entraîner sur les conducteurs « souples ». Les choisir demande déjà un score, le raisonnement devient circulaire.
- **Décision** : modèle par type entraîné sur tous, chaque véhicule prédit par un modèle qui ne l'a pas vu (GroupKFold). Le résidu mesure l'écart à la moyenne du type.

### D20. VED : carburant recalculé depuis le MAF
- Fuel Rate n'est renseigné que pour environ 0,3 % des données thermiques (article VED, tableau II). On applique l'algorithme 1 de l'article : MAF corrigé des fuel trims, rapport stœchiométrique 14,08. Masse volumique de l'essence : 745 g/L (hypothèse).
- Découpage train / test par véhicule (GroupShuffleSplit). Un découpage par ligne ferait fuir l'information entre mesures voisines.

## Semaine 5

### D21. CP-SAT avec intervalles optionnels et NoOverlap
- **Écarté** : une contrainte par paire de missions qui se chevauchent (nombre de contraintes quadratique).
- **Décision** : un intervalle optionnel par paire véhicule-mission, présent si x = 1, et NoOverlap par véhicule. Formulation standard d'OR-Tools pour l'ordonnancement.

### D22. Objectif lexicographique par pondération
- Une mission non affectée coûte 1 000 km équivalents, plus que n'importe quel trajet à vide. L'optimiseur affecte donc d'abord le maximum de missions, puis réduit les km à vide, puis préfère les véhicules les moins usés (5 km équivalents par unité d'usure).

### D23. Métrique : km à vide par mission affectée
- Le total de km à vide pénalise la méthode qui affecte le plus de missions. Le ratio par mission compare à charge égale.

### D24. Simplifications assumées
- Distances à vol d'oiseau, vitesse d'approche de 50 km/h.
- Le conducteur suit son véhicule (un conducteur attitré).
- Après une mission, le véhicule est supposé revenu à son point de départ pour la mission suivante.
- Chariots limités aux missions de leur propre dépôt.

### D25. Le dispatch déclenche les missions à leur heure
- Une mission validée part vers le simulateur quand l'horloge flotte atteint son heure de début. Elle passe à « terminée » après sa durée prévue.

## Semaine 6

### D26. SCANIA : décision à coût minimal plutôt que classe la plus probable
- Une panne ratée coûte 20 à 70 fois plus qu'une fausse alarme. La classe retenue minimise le coût attendu (probabilités x matrice de coûts).

### D27. SCANIA : étiquetage des camions censurés
- Un camion non réparé pendant l'étude ne dit pas quand il tombera en panne. Seuls ses relevés à plus de 48 pas de la fin d'étude reçoivent la classe 0. Les autres sont écartés.

### D28. Volet B : baseline limitée aux alertes d'état
- Première version : toutes les alertes liées. Les codes défaut restaient ouverts sans acquittement, la baseline « prédisait » une panne en permanence (rappel 0,95 sans valeur). Correction : seules les alertes surchauffe et tension, qui se ferment seules, comptent.

### D29. Volet B : horizon de 24 h et de 6 h
- Dans le simulateur, une surchauffe mène à la panne en environ une heure. Une batterie se dégrade sur une vingtaine d'heures. Les deux horizons sont rapportés. Le modèle déployé utilise 24 h pour laisser le temps de planifier.

### D30. Découpage temporel strict
- Entraînement sur les 7 premiers jours, test sur les 3 suivants. Un découpage aléatoire mélangerait les heures d'une même panne entre train et test.
