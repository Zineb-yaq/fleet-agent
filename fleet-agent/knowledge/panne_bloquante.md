# Panne bloquante : procédure
categorie: procedure
codes:
signaux:

## Définition
Une panne bloquante immobilise le véhicule : statut en_panne, moteur coupé, vitesse nulle. Dans la flotte simulée, elle survient quand la température atteint 118 °C ou quand la tension tombe sous 75 % du nominal. Le modèle prédictif estime la probabilité qu'elle survienne dans les 24 heures.

## Que faire quand le risque est élevé
Au-dessus de 50 % de risque, le service prédictif crée un ordre de maintenance de type predictif, au statut propose. Le responsable atelier le valide dans l'onglet Maintenance, puis le démarre : le véhicule est immobilisé et retiré des missions. Entre 30 et 50 %, surveiller le véhicule et éviter de lui affecter une mission longue. Sous 30 %, aucune action.

## Que faire après une panne
- Sécuriser le véhicule et prévenir le dépôt.
- Organiser le remorquage ou l'intervention sur place.
- Le service maintenance crée automatiquement un ordre correctif.
- Réaffecter les missions du véhicule (onglet Missions, relancer l'affectation).
- Clôturer l'ordre une fois la réparation faite pour libérer le véhicule.

## Coût d'une panne non anticipée
Remorquage, 3 à 6 heures d'immobilisation, missions perdues ou retardées, et souvent des dégâts plus graves que si la cause avait été traitée tôt. Une fausse alerte coûte seulement un contrôle d'atelier : c'est pourquoi le seuil de 50 % privilégie le rappel.
