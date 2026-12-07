"""Définition déterministe de la flotte simulée.

Le simulateur et le script de seed lisent la même source, donc les identifiants
de véhicules, de conducteurs et de dépôts sont toujours cohérents entre eux.
Coordonnées approximatives (zone Casablanca et Mohammedia), suffisantes pour une simulation.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field

DEPOTS = {
    "DEP-PORT": {"nom": "Port de Casablanca", "lat": 33.6050, "lon": -7.6130, "rayon_m": 400},
    "DEP-AINSEBAA": {"nom": "Zone industrielle Ain Sebaa", "lat": 33.6060, "lon": -7.5420, "rayon_m": 400},
    "DEP-MOH": {"nom": "Zone industrielle Mohammedia", "lat": 33.6900, "lon": -7.3950, "rayon_m": 400},
}

# Destinations des camions (clients, plateformes logistiques)
DESTINATIONS = {
    "Berrechid": (33.2650, -7.5870),
    "Bouskoura": (33.4500, -7.6500),
    "Nouaceur": (33.3700, -7.5800),
    "Had Soualem": (33.4200, -7.8500),
    "Benslimane": (33.6180, -7.1200),
    "Sidi Maarouf": (33.5300, -7.6450),
}

# Chantiers des engins
CHANTIERS = {
    "Chantier Tit Mellil": (33.5550, -7.4850),
    "Chantier Zenata": (33.6350, -7.4700),
}

# Zone d'exploitation autorisée : rectangle simple (lon_min, lat_min, lon_max, lat_max)
ZONE_BBOX = (-7.95, 33.20, -7.05, 33.75)

# Hors zone, utilisé pour injecter une sortie de geofence
HORS_ZONE = {"El Jadida": (33.2550, -8.5050), "Rabat": (34.0200, -6.8400)}

PROFILS = {
    # type: modele, capacite_kg, vitesse max km/h, conso de base, intervalle entretien
    "camion": {"modeles": ["Volvo FH 460", "Renault T 480", "Scania R 450"], "capacite": (12000, 26000),
               "vmax": 90, "conso_l100": 30.0, "intervalle_km": 30000, "intervalle_h": None},
    "chariot": {"modeles": ["Toyota 8FD25", "Linde H30D"], "capacite": (2500, 3000),
                "vmax": 14, "conso_lh": 2.8, "intervalle_km": None, "intervalle_h": 500},
    "engin": {"modeles": ["CAT 320 GC", "Volvo L90H", "JCB 3CX"], "capacite": (5000, 9000),
              "vmax": 30, "conso_lh": 14.0, "intervalle_km": None, "intervalle_h": 250},
}

PERMIS = {"camion": ["C", "CE"], "chariot": ["CACES3"], "engin": ["CACES R482"]}

PRENOMS = ["Youssef", "Hamza", "Omar", "Mehdi", "Anas", "Ayoub", "Karim", "Rachid", "Hicham", "Said",
           "Imane", "Khadija", "Nabil", "Adil", "Zakaria", "Amine", "Ilyas", "Soufiane", "Tarik", "Reda"]
NOMS = ["Alaoui", "Bennani", "Berrada", "Chraibi", "El Idrissi", "Fassi", "Lahlou", "Naciri", "Tazi", "Ziani"]


@dataclass
class VehicleSpec:
    id: str
    type: str
    modele: str
    capacite_kg: int
    depot_id: str
    km_initial: float
    heures_initiales: float
    intervalle_km: int | None
    intervalle_h: int | None
    dernier_entretien_km: float
    dernier_entretien_h: float


@dataclass
class DriverSpec:
    id: str
    nom: str
    permis: list[str]
    depot_id: str
    agressivite: float = field(default=0.0)  # vérité terrain cachée, 0 = souple, 1 = très agressif


def generate_fleet(n_vehicles: int = 30, seed: int = 42) -> tuple[list[VehicleSpec], list[DriverSpec]]:
    """Génère une flotte reproductible : 50 % camions, 33 % chariots, le reste en engins."""
    rng = random.Random(seed)
    n_camions = round(n_vehicles * 0.5)
    n_chariots = round(n_vehicles * 0.33)
    n_engins = n_vehicles - n_camions - n_chariots
    depot_ids = list(DEPOTS)

    vehicles: list[VehicleSpec] = []
    drivers: list[DriverSpec] = []
    for vtype, count, prefix in (("camion", n_camions, "CAM"), ("chariot", n_chariots, "CHA"), ("engin", n_engins, "ENG")):
        p = PROFILS[vtype]
        for i in range(1, count + 1):
            vid = f"{prefix}-{i:03d}"
            depot = rng.choice(depot_ids)
            if vtype == "camion":
                km = rng.uniform(40_000, 450_000)
                heures = km / 45
                # dernier entretien entre 0 et 1,1 intervalle : certains véhicules sont déjà en retard
                dern_km = km - rng.uniform(0, 1.1) * p["intervalle_km"]
                dern_h = 0.0
            else:
                km = rng.uniform(500, 8_000)
                heures = rng.uniform(1_000, 12_000)
                dern_km = 0.0
                dern_h = heures - rng.uniform(0, 1.1) * p["intervalle_h"]
            vehicles.append(VehicleSpec(
                id=vid, type=vtype, modele=rng.choice(p["modeles"]),
                capacite_kg=rng.randrange(*p["capacite"], 500), depot_id=depot,
                km_initial=round(km, 1), heures_initiales=round(heures, 1),
                intervalle_km=p["intervalle_km"], intervalle_h=p["intervalle_h"],
                dernier_entretien_km=round(max(dern_km, 0), 1), dernier_entretien_h=round(max(dern_h, 0), 1),
            ))
            # un conducteur attitré par véhicule en semaine 1 (l'affectation dynamique arrive en semaine 5)
            drivers.append(DriverSpec(
                id=f"DRV-{len(drivers) + 1:03d}",
                nom=f"{rng.choice(PRENOMS)} {rng.choice(NOMS)}",
                permis=PERMIS[vtype], depot_id=depot,
                agressivite=round(rng.betavariate(2, 5), 2),
            ))
    return vehicles, drivers
