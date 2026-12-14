# Atelier et ordres de travail
categorie: procedure
codes:
signaux:

## Cycle d'un ordre
Un ordre suit le cycle propose, planifie, en_cours, termine. Valider le fait passer de propose à planifie. Démarrer l'immobilise : le véhicule passe en entretien dans le simulateur. Clôturer le libère. Annuler l'abandonne.

## Types d'ordres
Préventif : proposé dès 80 % d'usure de l'intervalle d'entretien. Correctif : créé sur panne ou alerte critique. Prédictif : créé par le modèle de risque au-dessus de 50 %.

## Priorités et capacité
L'atelier traite 3 véhicules par jour. Les correctifs passent en premier, puis les ordres par échéance la plus proche. Un ordre prédictif sur un véhicule déjà planifié en préventif n'est pas dupliqué : profiter du passage pour traiter la cause signalée.

## Intervalles d'entretien
Camions : 30 000 km. Chariots élévateurs : 500 heures moteur. Engins de chantier : 250 heures moteur. Un véhicule dont l'usure dépasse 100 % est en retard et doit être pris en priorité.
