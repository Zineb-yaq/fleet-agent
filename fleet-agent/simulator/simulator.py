"""Simulateur de télémétrie pour une flotte industrielle mixte.

Chaque tick, chaque véhicule produit un message de télémétrie (position, vitesse, régime,
carburant, température, tension, accélération). Le simulateur injecte des anomalies
(surchauffe, batterie faible, ratés d'allumage, fuite de carburant, perte GPS, sortie de zone)
et écrit leur vérité terrain dans un CSV séparé, pour évaluer la détection plus tard.

Exemples :
    python -m simulator.simulator --output stdout --vehicles 5 --duration-min 10 --no-sleep
    python -m simulator.simulator --output mqtt --speed-factor 10
    python -m simulator.simulator --output csv --duration-min 10080 --no-sleep   # 7 jours d'historique
"""
from __future__ import annotations

import argparse
import csv
import json
import queue
import math
import random
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from common.fleet import (CHANTIERS, DEPOTS, DESTINATIONS, HORS_ZONE, PROFILS, DriverSpec, VehicleSpec,
                          generate_fleet)

M_PER_DEG_LAT = 111_320.0

# Codes défaut OBD-II / J1939 simplifiés
DTC = {
    "P0217": ("Surchauffe moteur", "critique"),
    "P0562": ("Tension système basse", "warning"),
    "P0300": ("Ratés d'allumage aléatoires", "warning"),
    "P0087": ("Pression rampe carburant basse", "warning"),
    "U0100": ("Perte de communication ECU", "info"),
}

# Probabilité d'apparition par véhicule et par heure simulée (multipliée par --anomaly-rate)
FAULT_RATES_PER_H = {"surchauffe": 0.004, "batterie": 0.003, "rates": 0.003, "fuite": 0.002, "perte_gps": 0.02}
P_DETOUR_PER_MISSION = 0.03          # sortie de zone d'un camion
P_SPURIOUS_DTC_PER_H = 0.01          # code info sans panne réelle (bruit)
P_GLITCH_PER_H = 0.05                # pic isolé sur un capteur (1 message), sans panne réelle


@dataclass
class Vehicle:
    spec: VehicleSpec
    driver: DriverSpec
    lat: float
    lon: float
    home: tuple[float, float]
    speed: float = 0.0                 # km/h
    odo: float = 0.0
    hours: float = 0.0
    fuel_pct: float = 80.0
    temp: float = 25.0
    volt: float = 0.0
    engine_on: bool = False
    statut: str = "disponible"
    route: list[tuple[float, float]] = field(default_factory=list)
    dwell_until: datetime | None = None
    repair_until: datetime | None = None
    faults: dict[str, float] = field(default_factory=dict)   # nom -> intensité cumulée
    dtc_sent: set[str] = field(default_factory=set)
    gps_off_until: datetime | None = None
    prev_speed: float = 0.0
    pending: list = field(default_factory=list)         # missions reçues, pas encore commencées

    @property
    def tank_l(self) -> float:
        return {"camion": 400.0, "chariot": 60.0, "engin": 300.0}[self.spec.type]

    @property
    def nominal_v(self) -> tuple[float, float]:
        # (moteur arrêté, moteur en marche)
        return (24.6, 27.8) if self.spec.type == "camion" else (12.6, 13.9)


def offset(lat: float, lon: float, dx_m: float, dy_m: float) -> tuple[float, float]:
    return lat + dy_m / M_PER_DEG_LAT, lon + dx_m / (M_PER_DEG_LAT * math.cos(math.radians(lat)))


def distance_m(a: tuple[float, float], b: tuple[float, float]) -> float:
    dy = (b[0] - a[0]) * M_PER_DEG_LAT
    dx = (b[1] - a[1]) * M_PER_DEG_LAT * math.cos(math.radians(a[0]))
    return math.hypot(dx, dy)


class Simulator:
    def __init__(self, n_vehicles: int, seed: int, tick_s: float, start: datetime, anomaly_rate: float,
                 truth_path: Path, random_missions: bool = True):
        self.random_missions = random_missions
        self.rng = random.Random(seed)
        self.tick_s = tick_s
        self.now = start
        self.anomaly_rate = anomaly_rate
        specs, drivers = generate_fleet(n_vehicles, seed)
        chantiers = list(CHANTIERS.values())
        self.vehicles: list[Vehicle] = []
        for spec, drv in zip(specs, drivers):
            d = DEPOTS[spec.depot_id]
            home = (d["lat"], d["lon"])
            if spec.type == "engin":
                home = chantiers[len(self.vehicles) % len(chantiers)]
            lat, lon = offset(*home, self.rng.uniform(-100, 100), self.rng.uniform(-100, 100))
            v = Vehicle(spec=spec, driver=drv, lat=lat, lon=lon, home=home, odo=spec.km_initial,
                        hours=spec.heures_initiales, fuel_pct=self.rng.uniform(40, 100))
            v.volt = v.nominal_v[0]
            self.vehicles.append(v)
        self.commands: queue.Queue[tuple[str, dict]] = queue.Queue()
        self.truth_file = truth_path.open("w", newline="", encoding="utf-8")
        self.truth = csv.writer(self.truth_file)
        self.truth.writerow(["ts_debut", "vehicle_id", "anomalie", "detail"])

    # ------------------------------------------------------------------ helpers
    def local_hour(self) -> int:
        return (self.now + timedelta(hours=1)).hour   # Maroc ~ UTC+1 hors ramadan

    def log_truth(self, v: Vehicle, kind: str, detail: str = "") -> None:
        self.truth.writerow([self.now.isoformat(), v.spec.id, kind, detail])

    def p_tick(self, rate_per_h: float) -> float:
        return rate_per_h * self.anomaly_rate * self.tick_s / 3600

    def dtc(self, v: Vehicle, code: str) -> dict | None:
        if code in v.dtc_sent:
            return None
        v.dtc_sent.add(code)
        desc, sev = DTC[code]
        return {"ts": self.now.isoformat(), "vehicle_id": v.spec.id, "code_dtc": code,
                "description": desc, "severite": sev}

    # ------------------------------------------------------------------ comportement
    def plan(self, v: Vehicle) -> None:
        """Décide de l'activité du véhicule selon son type et l'heure."""
        h = self.local_hour()
        if v.statut in ("en_panne", "en_entretien"):
            return
        if v.spec.type == "camion":
            if v.route or (v.dwell_until and self.now < v.dwell_until):
                return
            if v.statut == "en_mission":          # retour au dépôt terminé
                v.statut, v.engine_on = "disponible", False
                v.dwell_until = self.now + timedelta(minutes=self.rng.uniform(20, 90))
                if v.fuel_pct < 25:
                    v.fuel_pct = 100.0             # plein au dépôt
                return
            if v.pending:                          # mission envoyée par le dispatch (semaine 5)
                m = v.pending.pop(0)
                v.route = [tuple(m["origine"]), tuple(m["destination"]), tuple(m["origine"]), v.home]
                v.statut, v.engine_on = "en_mission", True
                return
            if self.random_missions and 6 <= h < 21 and self.rng.random() < self.tick_s / 1800:
                dest_name = self.rng.choice(list(DESTINATIONS))
                dest = DESTINATIONS[dest_name]
                if self.rng.random() < P_DETOUR_PER_MISSION * self.anomaly_rate:
                    dest_name = self.rng.choice(list(HORS_ZONE))
                    dest = HORS_ZONE[dest_name]
                    self.log_truth(v, "sortie_zone", dest_name)
                v.route = [dest, v.home]
                v.statut, v.engine_on = "en_mission", True
        else:
            debut, fin = (7, 19) if v.spec.type == "chariot" else (7, 17)
            working = debut <= h < fin
            v.statut = "en_mission" if working else "disponible"
            v.engine_on = working and self.rng.random() > 0.05   # quelques pauses moteur coupé

    def move(self, v: Vehicle) -> float:
        """Déplace le véhicule, renvoie le pic d'accélération longitudinale (m/s²)."""
        p = PROFILS[v.spec.type]
        agg = v.driver.agressivite
        harsh = 0.0
        if v.statut == "en_panne" or not v.engine_on:
            target = 0.0
        elif v.spec.type == "camion":
            if v.dwell_until and self.now < v.dwell_until:
                target = 0.0                       # déchargement chez le client
            else:
                target = p["vmax"] * self.rng.uniform(0.75, 0.95) * (1 + 0.15 * agg)
        elif v.spec.type == "chariot":
            target = self.rng.uniform(0, p["vmax"] * (1 + 0.2 * agg))
        else:
            target = self.rng.uniform(0, 8)

        if target == 0.0:
            new_speed = v.speed * 0.4 if v.speed > 1 else 0.0     # arrêt franc, pas de bruit
        else:
            new_speed = max(0.0, v.speed + (target - v.speed) * 0.4 + self.rng.gauss(0, 2))
        # freinage ou accélération brusque : plus fréquent chez un conducteur agressif
        if new_speed > 20 and self.rng.random() < 0.003 + 0.03 * agg:
            if self.rng.random() < 0.6:
                harsh = -self.rng.uniform(3.5, 6.5)
                new_speed = max(0.0, new_speed - self.rng.uniform(15, 35))
            else:
                harsh = self.rng.uniform(2.5, 4.0)
        v.prev_speed, v.speed = v.speed, new_speed
        accel = harsh or ((v.speed - v.prev_speed) / 3.6 / self.tick_s + self.rng.gauss(0, 0.05))

        step_m = v.speed / 3.6 * self.tick_s
        if step_m > 0:
            if v.spec.type == "camion" and v.route:
                tgt = v.route[0]
                d = distance_m((v.lat, v.lon), tgt)
                if d <= step_m:
                    v.lat, v.lon = tgt
                    v.route.pop(0)
                    if v.route:                     # arrivé chez le client : arrêt de 20 à 45 min
                        v.dwell_until = self.now + timedelta(minutes=self.rng.uniform(20, 45))
                else:
                    f = step_m / d
                    v.lat += (tgt[0] - v.lat) * f
                    v.lon += (tgt[1] - v.lon) * f
            else:
                # marche aléatoire bornée autour du dépôt ou du chantier
                ang = self.rng.uniform(0, 2 * math.pi)
                nlat, nlon = offset(v.lat, v.lon, step_m * math.cos(ang), step_m * math.sin(ang))
                if distance_m((nlat, nlon), v.home) < 300:
                    v.lat, v.lon = nlat, nlon
            v.odo += step_m / 1000
        return accel

    def physics(self, v: Vehicle) -> tuple[float, float]:
        """Met à jour moteur, carburant, température, tension. Renvoie (régime, conso L/h)."""
        p = PROFILS[v.spec.type]
        agg = v.driver.agressivite
        dt_h = self.tick_s / 3600
        off_v, on_v = v.nominal_v
        if not v.engine_on or v.statut == "en_panne":
            v.temp += (25 - v.temp) * 0.01
            v.volt += (off_v - v.volt) * 0.2
            rpm, conso = 0.0, 0.0
        else:
            v.hours += dt_h
            if v.spec.type == "camion":
                rpm = 650 + v.speed * 16 + self.rng.gauss(0, 40)
                conso = p["conso_l100"] * (1 + 0.25 * agg) * v.speed / 100 if v.speed > 3 else 2.5
            else:
                rpm = 900 + v.speed * 60 + self.rng.uniform(0, 900 if v.spec.type == "engin" else 300)
                conso = p["conso_lh"] * self.rng.uniform(0.6, 1.2) * (1 + 0.15 * agg)
            v.temp += (88 + 4 * rpm / 2000 - v.temp) * 0.05 + self.rng.gauss(0, 0.2)
            v.volt += (on_v - v.volt) * 0.3 + self.rng.gauss(0, 0.03)
        # effets des pannes actives
        if "surchauffe" in v.faults and v.engine_on:
            v.faults["surchauffe"] += 0.04 * self.tick_s / 5
            v.temp += v.faults["surchauffe"] * 0.05
        if "batterie" in v.faults:
            v.faults["batterie"] += 0.004 * self.tick_s / 5
            v.volt -= v.faults["batterie"] * 0.05
        if "rates" in v.faults and v.engine_on:
            rpm += self.rng.gauss(0, 180)
            conso *= 1.10
        fuite_lh = 8.0 if "fuite" in v.faults else 0.0
        v.fuel_pct = max(0.0, v.fuel_pct - (conso + fuite_lh) * dt_h / v.tank_l * 100)
        if v.fuel_pct < 3 and v.spec.type != "camion":
            v.fuel_pct = 100.0                     # ravitaillement sur site
        return max(rpm, 0.0), conso

    def faults_step(self, v: Vehicle) -> list[dict]:
        events: list[dict] = []
        for kind, rate in FAULT_RATES_PER_H.items():
            if kind == "perte_gps":
                if v.gps_off_until is None and self.rng.random() < self.p_tick(rate):
                    minutes = self.rng.uniform(1, 10)
                    v.gps_off_until = self.now + timedelta(minutes=minutes)
                    self.log_truth(v, "perte_gps", f"{minutes:.1f} min")
                continue
            if kind not in v.faults and v.statut not in ("en_panne", "en_entretien") and self.rng.random() < self.p_tick(rate):
                v.faults[kind] = 0.0
                self.log_truth(v, kind)
                if kind == "rates":
                    events.append(self.dtc(v, "P0300"))
        if v.gps_off_until and self.now >= v.gps_off_until:
            v.gps_off_until = None
        # seuils de codes défaut
        if v.temp >= 110:
            events.append(self.dtc(v, "P0217"))
        if v.volt < v.nominal_v[0] * 0.9:
            events.append(self.dtc(v, "P0562"))
        if "fuite" in v.faults:
            v.faults["fuite_age"] = v.faults.get("fuite_age", 0) + self.tick_s
            if v.faults["fuite_age"] > 1800:        # code pression basse après 30 min
                events.append(self.dtc(v, "P0087"))
        if self.rng.random() < self.p_tick(P_SPURIOUS_DTC_PER_H):
            v.dtc_sent.discard("U0100")
            events.append(self.dtc(v, "U0100"))
        # panne bloquante
        if v.statut not in ("en_panne", "en_entretien") and (v.temp >= 118 or v.volt < v.nominal_v[0] * 0.75):
            v.statut, v.engine_on, v.speed = "en_panne", False, 0.0
            v.repair_until = self.now + timedelta(hours=self.rng.uniform(3, 6))
            self.log_truth(v, "panne_bloquante", f"temp={v.temp:.0f} volt={v.volt:.1f}")
        if v.statut == "en_panne" and v.repair_until and self.now >= v.repair_until:
            v.faults.clear()
            v.dtc_sent.clear()
            v.temp, v.volt = 40.0, v.nominal_v[0]
            v.statut, v.repair_until = ("en_mission" if v.route else "disponible"), None
            v.engine_on = bool(v.route)
        return [e for e in events if e]

    # ------------------------------------------------------------------ commandes
    def apply_command(self, vehicle_id: str, cmd: dict) -> None:
        """Commandes reçues sur fleet/commands/<id> : immobiliser, liberer."""
        v = next((x for x in self.vehicles if x.spec.id == vehicle_id), None)
        if v is None:
            return
        action = cmd.get("action")
        if action == "immobiliser":
            # limite assumée : le véhicule est ramené à sa base sans trajet simulé
            v.statut, v.engine_on, v.speed, v.route, v.dwell_until = "en_entretien", False, 0.0, [], None
            v.lat, v.lon = v.home
            v.repair_until = None
        elif action == "mission":
            if v.spec.type == "camion":
                v.pending.append(cmd)
            elif v.statut == "disponible":
                v.statut, v.engine_on = "en_mission", True   # chariots et engins : travail sur place
        elif action == "liberer" and v.statut == "en_entretien":
            v.faults.clear()
            v.dtc_sent.clear()
            v.temp, v.volt = 30.0, v.nominal_v[0]
            v.statut = "disponible"
        print(f"commande {action} appliquée à {vehicle_id} ({self.now:%Y-%m-%d %H:%M})", file=sys.stderr)

    # ------------------------------------------------------------------ boucle
    def step(self) -> tuple[list[dict], list[dict]]:
        while not self.commands.empty():
            self.apply_command(*self.commands.get_nowait())
        telemetry, dtcs = [], []
        for v in self.vehicles:
            self.plan(v)
            accel = self.move(v)
            rpm, conso = self.physics(v)
            dtcs.extend(self.faults_step(v))
            if v.gps_off_until:                    # perte GPS : aucun message ce tick
                continue
            lat, lon = offset(v.lat, v.lon, self.rng.gauss(0, 5), self.rng.gauss(0, 5))
            temp_mesure, volt_mesure = v.temp, v.volt
            if self.rng.random() < self.p_tick(P_GLITCH_PER_H):     # mesure aberrante, état réel inchangé
                if self.rng.random() < 0.5:
                    temp_mesure += self.rng.uniform(15, 30)
                    self.log_truth(v, "bruit_capteur", "temperature")
                else:
                    volt_mesure -= self.rng.uniform(2, 4)
                    self.log_truth(v, "bruit_capteur", "tension")
            telemetry.append({
                "ts": self.now.isoformat(), "vehicle_id": v.spec.id, "driver_id": v.driver.id,
                "lat": round(lat, 6), "lon": round(lon, 6),
                "vitesse_kmh": round(v.speed, 1), "regime_rpm": round(rpm),
                "carburant_pct": round(v.fuel_pct, 2), "conso_lh": round(conso, 2),
                "temp_moteur_c": round(temp_mesure, 1), "tension_v": round(volt_mesure, 2),
                "accel_ms2": round(accel, 2), "odometre_km": round(v.odo, 3),
                "heures_moteur": round(v.hours, 3), "statut": v.statut,
            })
        self.now += timedelta(seconds=self.tick_s)
        return telemetry, dtcs

    def close(self) -> None:
        self.truth_file.close()


# ---------------------------------------------------------------------- sorties
class StdoutSink:
    def send(self, kind: str, msg: dict) -> None:
        sys.stdout.write(json.dumps({"kind": kind, **msg}, ensure_ascii=False) + "\n")

    def close(self) -> None:
        sys.stdout.flush()


class CsvSink:
    def __init__(self, out_dir: Path):
        out_dir.mkdir(parents=True, exist_ok=True)
        self.files, self.writers = {}, {}
        self.out_dir = out_dir

    def send(self, kind: str, msg: dict) -> None:
        if kind not in self.writers:
            f = (self.out_dir / f"{kind}.csv").open("w", newline="", encoding="utf-8")
            w = csv.DictWriter(f, fieldnames=list(msg))
            w.writeheader()
            self.files[kind], self.writers[kind] = f, w
        self.writers[kind].writerow(msg)

    def close(self) -> None:
        for f in self.files.values():
            f.close()


class MqttSink:
    def __init__(self, host: str, port: int, commands: queue.Queue | None = None):
        import paho.mqtt.client as mqtt
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="fleet-simulator")
        if commands is not None:
            def on_connect(client, userdata, flags, reason_code, properties):
                client.subscribe("fleet/commands/+", qos=1)

            def on_message(client, userdata, msg):
                try:
                    commands.put((msg.topic.split("/")[-1], json.loads(msg.payload)))
                except json.JSONDecodeError:
                    pass
            self.client.on_connect, self.client.on_message = on_connect, on_message
        self.client.connect(host, port)
        self.client.loop_start()

    def send(self, kind: str, msg: dict) -> None:
        self.client.publish(f"fleet/{kind}/{msg['vehicle_id']}", json.dumps(msg, ensure_ascii=False), qos=1)

    def close(self) -> None:
        self.client.loop_stop()
        self.client.disconnect()


def main() -> None:
    ap = argparse.ArgumentParser(description="Simulateur de télémétrie de flotte")
    ap.add_argument("--vehicles", type=int, default=30)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--tick", type=float, default=5.0, help="pas de simulation en secondes")
    ap.add_argument("--speed-factor", type=float, default=1.0, help="10 = le temps simulé passe 10 fois plus vite")
    ap.add_argument("--duration-min", type=float, default=None, help="durée simulée, infinie par défaut")
    ap.add_argument("--start", type=str, default=None, help="date ISO de départ, maintenant par défaut")
    ap.add_argument("--no-sleep", action="store_true", help="génère sans attendre (historique)")
    ap.add_argument("--anomaly-rate", type=float, default=1.0, help="multiplicateur des taux d'anomalies")
    ap.add_argument("--output", choices=["mqtt", "stdout", "csv"], default="mqtt")
    ap.add_argument("--missions-from-db", action="store_true",
                    help="les camions n'inventent plus de trajets : ils exécutent les missions reçues")
    ap.add_argument("--out-dir", type=Path, default=Path("data/sim"))
    ap.add_argument("--mqtt-host", default="localhost")
    ap.add_argument("--mqtt-port", type=int, default=1883)
    args = ap.parse_args()

    start = datetime.fromisoformat(args.start) if args.start else datetime.now(timezone.utc).replace(microsecond=0)
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    sim = Simulator(args.vehicles, args.seed, args.tick, start, args.anomaly_rate,
                    args.out_dir / "anomalies_truth.csv", random_missions=not args.missions_from_db)
    sink = {"stdout": StdoutSink, "csv": lambda: CsvSink(args.out_dir),
            "mqtt": lambda: MqttSink(args.mqtt_host, args.mqtt_port, sim.commands)}[args.output]()

    n_ticks = None if args.duration_min is None else int(args.duration_min * 60 / args.tick)
    i = 0
    try:
        while n_ticks is None or i < n_ticks:
            t0 = time.monotonic()
            telemetry, dtcs = sim.step()
            for m in telemetry:
                sink.send("telemetry", m)
            for m in dtcs:
                sink.send("dtc", m)
            i += 1
            if not args.no_sleep:
                time.sleep(max(0.0, args.tick / args.speed_factor - (time.monotonic() - t0)))
    except (KeyboardInterrupt, BrokenPipeError):
        pass
    finally:
        sink.close()
        sim.close()
        print(f"{i} ticks simulés, fin à {sim.now.isoformat()}", file=sys.stderr)


if __name__ == "__main__":
    main()
