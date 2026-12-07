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
