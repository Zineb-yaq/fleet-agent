"""Affectation des missions (semaine 5) : CP-SAT (OR-Tools) contre une baseline gloutonne.

Modèle :
  x[v, m] = 1 si le véhicule v réalise la mission m (paires compatibles seulement)
  - une mission reçoit au plus un véhicule
  - type identique, capacité >= charge, chariot seulement dans son propre dépôt
  - véhicule ni en panne, ni en entretien, ni à plus de 100 % d'usure, ni à l'atelier ce jour-là
  - pas de chevauchement : par véhicule, les intervalles [début - trajet d'approche, fin] sont disjoints
    (contrainte NoOverlap sur des intervalles optionnels)
  - objectif : d'abord affecter le plus de missions possible, ensuite minimiser les km à vide,
    enfin préférer les véhicules les moins usés

Le conducteur suit son véhicule dans cette version (un conducteur attitré par véhicule).

    python -m services.assignment propose --date 2026-12-08
    python -m services.assignment dispatch          # boucle : envoie les missions validées au simulateur
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

log = logging.getLogger("assignment")

VITESSE_APPROCHE_KMH = 50.0
PENALITE_NON_AFFECTEE = 1_000_000      # en mètres équivalents : affecter passe avant tout
PENALITE_USURE = 5_000                 # mètres équivalents par unité d'usure


@dataclass
class Vehicle:
    id: str
    type: str
    capacite_kg: int
    depot_id: str
    lat: float
    lon: float
    usure: float
    driver_id: str | None = None


@dataclass
class Mission:
    id: int
    type: str
    origine: tuple[float, float]
    destination: tuple[float, float]
    debut: datetime
    duree_min: int
    charge_kg: int
    depot_id: str | None = None        # dépôt d'origine (chariots)


def haversine_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    la1, lo1, la2, lo2 = map(math.radians, (*a, *b))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


def compatible(v: Vehicle, m: Mission) -> bool:
    if v.type != m.type or v.capacite_kg < m.charge_kg:
        return False
    if v.type == "chariot" and m.depot_id != v.depot_id:
        return False
    return True


def approach(v: Vehicle, m: Mission) -> tuple[float, int]:
    """Distance à vide (km) et temps d'approche (min) du véhicule vers l'origine de la mission."""
    km = haversine_km((v.lat, v.lon), m.origine)
    return km, int(math.ceil(km / VITESSE_APPROCHE_KMH * 60))


def window(v: Vehicle, m: Mission, t0: datetime) -> tuple[int, int]:
    """Intervalle occupé en minutes depuis t0 : départ du véhicule, puis fin de mission."""
    _, appr = approach(v, m)
    start = int((m.debut - t0).total_seconds() // 60) - appr
    return start, appr + m.duree_min


# ---------------------------------------------------------------------- solveurs
def solve_greedy(vehicles: list[Vehicle], missions: list[Mission]) -> dict[int, str]:
    """Baseline : missions par heure de début, chacune prend le véhicule libre compatible le plus proche."""
    t0 = min((m.debut for m in missions), default=datetime.now(timezone.utc)) - timedelta(hours=6)
    busy: dict[str, list[tuple[int, int]]] = {v.id: [] for v in vehicles}
    out = {}
    for m in sorted(missions, key=lambda m: m.debut):
        best = None
        for v in vehicles:
            if not compatible(v, m):
                continue
            s, d = window(v, m, t0)
            if any(s < e2 and s2 < s + d for s2, e2 in busy[v.id]):
                continue
            km, _ = approach(v, m)
            if best is None or km < best[0]:
                best = (km, v, s, d)
        if best:
            _, v, s, d = best
            busy[v.id].append((s, s + d))
            out[m.id] = v.id
    return out


def solve_cpsat(vehicles: list[Vehicle], missions: list[Mission], time_limit_s: float = 10.0) -> tuple[dict[int, str], dict]:
    from ortools.sat.python import cp_model

    t0 = min((m.debut for m in missions), default=datetime.now(timezone.utc)) - timedelta(hours=6)
    model = cp_model.CpModel()
    x, intervals = {}, {v.id: [] for v in vehicles}
    cost_terms = []
    for v in vehicles:
        for m in missions:
            if not compatible(v, m):
                continue
            var = model.NewBoolVar(f"x_{v.id}_{m.id}")
            x[v.id, m.id] = var
            s, d = window(v, m, t0)
            intervals[v.id].append(model.NewOptionalFixedSizeIntervalVar(s, d, var, f"i_{v.id}_{m.id}"))
            km, _ = approach(v, m)
            cost_terms.append((int(km * 1000) + int(v.usure * PENALITE_USURE)) * var)
    for vid, ivs in intervals.items():
        if len(ivs) > 1:
            model.AddNoOverlap(ivs)
    unassigned = []
    for m in missions:
        cand = [x[v.id, m.id] for v in vehicles if (v.id, m.id) in x]
        if cand:
            model.Add(sum(cand) <= 1)
            u = model.NewBoolVar(f"u_{m.id}")
            model.Add(sum(cand) + u == 1)
            unassigned.append(u)
        else:
            unassigned.append(1)            # aucune solution possible pour cette mission
    model.Minimize(sum(cost_terms) + PENALITE_NON_AFFECTEE * sum(unassigned))

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = time_limit_s
    solver.parameters.num_workers = 8
    t = time.perf_counter()
    status = solver.Solve(model)
    info = {"statut": solver.StatusName(status), "temps_s": round(time.perf_counter() - t, 3),
            "variables": len(x)}
    out = {}
    if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        for (vid, mid), var in x.items():
            if solver.Value(var):
                out[mid] = vid
    return out, info


def verify(vehicles: list[Vehicle], missions: list[Mission], sol: dict[int, str]) -> list[str]:
    """Renvoie la liste des contraintes violées (vide si la solution est valide)."""
    vmap, mmap = {v.id: v for v in vehicles}, {m.id: m for m in missions}
    t0 = min(m.debut for m in missions) - timedelta(hours=6)
    errors, per_vehicle = [], {}
    for mid, vid in sol.items():
        v, m = vmap[vid], mmap[mid]
        if not compatible(v, m):
            errors.append(f"mission {mid} incompatible avec {vid}")
        per_vehicle.setdefault(vid, []).append(window(v, m, t0))
    for vid, ws in per_vehicle.items():
        ws.sort()
        for (s1, d1), (s2, _) in zip(ws, ws[1:]):
            if s1 + d1 > s2:
                errors.append(f"chevauchement sur {vid}")
    return errors


def evaluate(vehicles: list[Vehicle], missions: list[Mission], sol: dict[int, str]) -> dict:
    vmap, mmap = {v.id: v for v in vehicles}, {m.id: m for m in missions}
    km = sum(approach(vmap[vid], mmap[mid])[0] for mid, vid in sol.items())
    return {"affectees": len(sol), "non_affectees": len(missions) - len(sol), "km_a_vide": round(km, 1)}


# ---------------------------------------------------------------------- base de données
def load_problem(conn, day: date) -> tuple[list[Vehicle], list[Mission]]:
    rows = conn.execute("""
        SELECT v.id, v.type, v.capacite_kg, v.depot_id, p.lat, p.lon,
               CASE WHEN v.type = 'camion' THEN (v.km_total - v.dernier_entretien_km) / v.intervalle_km
                    ELSE (v.heures_moteur - v.dernier_entretien_h) / v.intervalle_h END AS usure,
               (SELECT driver_id FROM telemetry t WHERE t.vehicle_id = v.id ORDER BY ts DESC LIMIT 1) AS driver_id
        FROM vehicles v JOIN v_last_position p ON p.vehicle_id = v.id
        WHERE v.statut NOT IN ('en_panne', 'en_entretien')
          AND NOT EXISTS (SELECT 1 FROM maintenance_orders o WHERE o.vehicle_id = v.id
                          AND o.statut IN ('planifie', 'en_cours') AND o.date_prevue = %s)""", (day,)).fetchall()
    vehicles = [Vehicle(r[0], r[1], r[2], r[3], float(r[4]), float(r[5]), float(r[6]), r[7])
                for r in rows if float(r[6]) < 1.0]
    rows = conn.execute("""
        SELECT id, type_vehicule_requis, ST_Y(origine::geometry), ST_X(origine::geometry),
               ST_Y(destination::geometry), ST_X(destination::geometry), debut_prevu, duree_min, charge_kg, depot_id
        FROM missions WHERE statut = 'a_affecter' AND debut_prevu::date = %s ORDER BY debut_prevu""", (day,)).fetchall()
    missions = [Mission(r[0], r[1], (r[2], r[3]), (r[4], r[5]), r[6], r[7], r[8], r[9]) for r in rows]
    return vehicles, missions


def save_proposal(conn, vehicles: list[Vehicle], missions: list[Mission], sol: dict[int, str]) -> None:
    vmap, mmap = {v.id: v for v in vehicles}, {m.id: m for m in missions}
    with conn.cursor() as cur:
        cur.execute("DELETE FROM assignments WHERE mission_id = ANY(%s) AND valide_le IS NULL", ([m.id for m in missions],))
        for mid, vid in sol.items():
            km, _ = approach(vmap[vid], mmap[mid])
            cur.execute("""INSERT INTO assignments (mission_id, vehicle_id, driver_id, score) VALUES (%s, %s, %s, %s)
                           ON CONFLICT (mission_id) DO UPDATE SET vehicle_id = EXCLUDED.vehicle_id,
                           driver_id = EXCLUDED.driver_id, score = EXCLUDED.score""",
                        (mid, vid, vmap[vid].driver_id, round(km, 2)))
        cur.execute("INSERT INTO agent_log (outil, entree, sortie, valide) VALUES ('assignment.propose', %s, %s, NULL)",
                    (json.dumps({"missions": len(missions)}), json.dumps(evaluate(vehicles, missions, sol))))
    conn.commit()


def validate_proposal(conn, day: date, user: str = "gestionnaire") -> int:
    """Validation humaine : la proposition du jour devient une affectation, les missions passent à 'affectee'."""
    with conn.cursor() as cur:
        cur.execute("""UPDATE assignments a SET valide_par = %s, valide_le = now()
                       FROM missions m WHERE m.id = a.mission_id AND m.debut_prevu::date = %s
                       AND a.valide_le IS NULL RETURNING a.mission_id""", (user, day))
        ids = [r[0] for r in cur.fetchall()]
        cur.execute("UPDATE missions SET statut = 'affectee' WHERE id = ANY(%s)", (ids,))
        cur.execute("INSERT INTO agent_log (outil, entree, sortie, valide) VALUES ('assignment.validate', %s, %s, TRUE)",
                    (json.dumps({"date": str(day), "par": user}), json.dumps({"missions": ids})))
    conn.commit()
    return len(ids)


def dispatch_once(conn) -> dict:
    """Envoie au simulateur les missions validées dont l'heure est arrivée, clôt les missions terminées."""
    from services.maintenance import publish_command
    now = conn.execute("SELECT max(ts) FROM telemetry").fetchone()[0]
    sent = done = 0
    rows = conn.execute("""
        SELECT m.id, a.vehicle_id, ST_Y(m.destination::geometry), ST_X(m.destination::geometry),
               ST_Y(m.origine::geometry), ST_X(m.origine::geometry)
        FROM missions m JOIN assignments a ON a.mission_id = m.id
        WHERE m.statut = 'affectee' AND a.valide_le IS NOT NULL AND m.debut_prevu <= %s""", (now,)).fetchall()
    for mid, vid, dlat, dlon, olat, olon in rows:
        publish_command(vid, "mission", {"mission_id": mid, "origine": [olat, olon], "destination": [dlat, dlon]})
        conn.execute("UPDATE missions SET statut = 'en_cours' WHERE id = %s", (mid,))
        sent += 1
    done = conn.execute("""UPDATE missions SET statut = 'terminee' WHERE statut = 'en_cours'
                           AND debut_prevu + duree_min * interval '1 minute' <= %s""", (now,)).rowcount
    conn.commit()
    return {"envoyees": sent, "terminees": done}


def main() -> None:
    import psycopg
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["propose", "validate", "dispatch"])
    ap.add_argument("--dsn", default="postgresql://fleet:fleet@localhost:5432/fleet")
    ap.add_argument("--date", type=date.fromisoformat, default=None, help="jour des missions (défaut : jour flotte)")
    ap.add_argument("--time-limit", type=float, default=10.0)
    ap.add_argument("--interval-s", type=float, default=5.0)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    with psycopg.connect(args.dsn) as conn:
        day = args.date or conn.execute("SELECT max(ts)::date FROM telemetry").fetchone()[0]
        if args.action == "propose":
            vehicles, missions = load_problem(conn, day)
            if not missions:
                log.warning("Aucune mission à affecter le %s. Lancez scripts.generate_missions.", day)
                return
            sol, info = solve_cpsat(vehicles, missions, args.time_limit)
            greedy = solve_greedy(vehicles, missions)
            save_proposal(conn, vehicles, missions, sol)
            log.info("CP-SAT %s | %s | glouton %s | contraintes violées : %d", info,
                     evaluate(vehicles, missions, sol), evaluate(vehicles, missions, greedy),
                     len(verify(vehicles, missions, sol)))
        elif args.action == "validate":
            log.info("%d affectations validées pour le %s", validate_proposal(conn, day), day)
        else:
            while True:
                s = dispatch_once(conn)
                if s["envoyees"] or s["terminees"]:
                    log.info("Dispatch : %s", s)
                time.sleep(args.interval_s)


if __name__ == "__main__":
    main()
