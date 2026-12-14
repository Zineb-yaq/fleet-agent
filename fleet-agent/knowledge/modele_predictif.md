# Le modèle de risque de panne
categorie: modele
codes:
signaux: temp_p90, temp_pente_3h, tension_on_ecart, tension_off_ecart, dtc_24h, moteur_on

## Ce que le modèle prédit
La probabilité d'une panne bloquante dans les 24 heures pour chaque véhicule, recalculée toutes les 5 minutes par le service predictive. Il s'agit d'un gradient boosting (scikit-learn) entraîné sur 7 jours simulés et testé sur les 3 jours suivants.

## Les indicateurs utilisés
Température moteur (90e centile sur l'heure, moteur en marche) et sa pente sur 3 heures. Écart de tension au nominal, moteur en marche et à l'arrêt, et leurs pentes sur 3 heures. Nombre de codes défaut warning ou critique sur 24 heures. Part du temps moteur en marche. Type camion ou non.

## Fiabilité
Sur la période de test, le modèle anticipe 100 % des pannes à 24 heures avec une avance médiane de 21 heures, mais sa précision est de 0,44 : plus d'une alerte sur deux est une fausse alerte. Les règles de la semaine 2 sont plus précises (0,96) mais préviennent beaucoup plus tard (4 heures). Le risque affiché est une aide à la décision, pas un diagnostic certain.

## Comment lire l'explication
Pour chaque groupe d'indicateurs, l'assistant remplace la valeur du véhicule par la valeur médiane de la flotte du même type et mesure la baisse du risque. Un groupe qui fait baisser fortement le risque est celui qui explique l'alerte. Le diagnostic et les actions viennent des fiches de cette base de connaissances, citées en source.
