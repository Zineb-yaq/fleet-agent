"""Service d'alertes par règles (semaine 2).

Chaque passage traite une fenêtre ]t0, t1] de données simulées :
  1. évalue 6 règles et crée les alertes (une seule alerte ouverte par véhicule et par clé),
  2. escalade la sévérité si la situation s'aggrave,
  3. résout automatiquement les alertes dont la condition a disparu.

L'horloge de référence est le dernier horodatage reçu (temps simulé), pas l'horloge murale.
Le même code tourne en direct ou en rejeu d'historique.

    python -m services.alerts                      # temps réel
    python -m services.alerts --replay --reset     # rejoue tout l'historique en base
"""
from __future__ import annotations

import argparse
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import psycopg
from psycopg.rows import dict_row

log = logging.getLogger("alerts")

SEVERITE_RANG = {"info": 0, "warning": 1, "critique": 2}
RESERVOIR_L = {"camion": 400.0, "chariot": 60.0, "engin": 300.0}

# Seuils (justifiés dans DECISIONS.md, D7)
TEMP_WARNING_C = 103.0       # régime normal observé : 85 à 93 °C
TEMP_CRITIQUE_C = 110.0
TEMP_RESOLU_C = 95.0
SIGNAL_PERDU_APRES = timedelta(minutes=2)
FUITE_FENETRE = timedelta(minutes=60)
TENSION_HYSTERESIS_V = 0.3   # marge avant de fermer une alerte tension (évite le clignotement)
FUITE_SEUIL_L = 5.0          # litres perdus sans être consommés sur la fenêtre

# tension minimale : (moteur arrêté, moteur en marche), circuit 24 V camions, 12 V autres
TENSION_SQL = """CASE WHEN v.type = 'camion'
                      THEN CASE WHEN t.regime_rpm > 0 THEN 26.5 ELSE 23.4 END
                      ELSE CASE WHEN t.regime_rpm > 0 THEN 13.2 ELSE 12.0 END END"""


@dataclass
class Candidate:
    vehicle_id: str
    ts: datetime
    type: str
    cle: str
    severite: str
    message: str
    details: dict = field(default_factory=dict)


# ---------------------------------------------------------------------- règles
def rule_codes_defaut(cur, t0, t1) -> list[Candidate]:
    cur.execute("""SELECT vehicle_id, ts, code_dtc, description, severite FROM fault_codes
                   WHERE ts > %s AND ts <= %s AND severite IN ('warning', 'critique') ORDER BY ts""", (t0, t1))
    return [Candidate(r["vehicle_id"], r["ts"], "code_defaut", f"code_defaut:{r['code_dtc']}", r["severite"],
                      f"{r['code_dtc']} {r['description']}", {"code": r["code_dtc"]}) for r in cur.fetchall()]


def rule_surchauffe(cur, t0, t1) -> list[Candidate]:
    # 3 messages consécutifs au-dessus du seuil, pour ignorer un pic isolé
    cur.execute("""
        SELECT vehicle_id, ts, m AS temp_min, temp_moteur_c FROM (
            SELECT vehicle_id, ts, temp_moteur_c, min(temp_moteur_c) OVER w AS m, count(*) OVER w AS n
            FROM telemetry WHERE ts > %s - interval '10 minutes' AND ts <= %s
            WINDOW w AS (PARTITION BY vehicle_id ORDER BY ts ROWS BETWEEN 2 PRECEDING AND CURRENT ROW)) s
        WHERE n = 3 AND m >= %s AND ts > %s ORDER BY ts""", (t0, t1, TEMP_WARNING_C, t0))
    out = []
    for r in cur.fetchall():
        sev = "critique" if r["temp_min"] >= TEMP_CRITIQUE_C else "warning"
        out.append(Candidate(r["vehicle_id"], r["ts"], "surchauffe", "surchauffe", sev,
                             f"Température moteur {r['temp_moteur_c']:.0f} °C", {"temp_c": r["temp_moteur_c"]}))
    return out


def rule_tension(cur, t0, t1) -> list[Candidate]:
    cur.execute(f"""
        SELECT vehicle_id, ts, tension_v, seuil FROM (
            SELECT t.vehicle_id, t.ts, t.tension_v, {TENSION_SQL} AS seuil,
                   max(t.tension_v - {TENSION_SQL}) OVER w AS ecart_max, count(*) OVER w AS n
            FROM telemetry t JOIN vehicles v ON v.id = t.vehicle_id
            WHERE t.ts > %s - interval '10 minutes' AND t.ts <= %s
            WINDOW w AS (PARTITION BY t.vehicle_id ORDER BY t.ts ROWS BETWEEN 2 PRECEDING AND CURRENT ROW)) s
        WHERE n = 3 AND ecart_max < 0 AND ts > %s ORDER BY ts""", (t0, t1, t0))
    return [Candidate(r["vehicle_id"], r["ts"], "tension_basse", "tension_basse", "warning",
                      f"Tension {r['tension_v']:.1f} V (seuil {r['seuil']:.1f} V)", {"tension_v": r["tension_v"]})
            for r in cur.fetchall()]


def rule_sortie_zone(cur, t0, t1) -> list[Candidate]:
    cur.execute("""
        SELECT DISTINCT ON (t.vehicle_id) t.vehicle_id, t.ts,
               ST_Y(t.geom::geometry) AS lat, ST_X(t.geom::geometry) AS lon
        FROM telemetry t, zones z
        WHERE z.id = 'ZONE-EXPL' AND t.ts > %s AND t.ts <= %s AND NOT ST_Intersects(t.geom, z.geom)
        ORDER BY t.vehicle_id, t.ts""", (t0, t1))
    return [Candidate(r["vehicle_id"], r["ts"], "sortie_zone", "sortie_zone", "warning",
                      f"Hors zone d'exploitation ({r['lat']:.3f}, {r['lon']:.3f})",
                      {"lat": r["lat"], "lon": r["lon"]}) for r in cur.fetchall()]


def rule_perte_signal(cur, t0, t1) -> list[Candidate]:
    # 1. silence en cours à t1
    cur.execute("""
        SELECT vehicle_id, max(ts) AS dernier FROM telemetry
        WHERE ts > %s - interval '30 minutes' AND ts <= %s
        GROUP BY vehicle_id HAVING max(ts) < %s""", (t1, t1, t1 - SIGNAL_PERDU_APRES))
    rows = cur.fetchall()
    # 2. silence déjà terminé dans la fenêtre (utile en rejeu, où les fenêtres durent plusieurs minutes)
    cur.execute("""
        SELECT vehicle_id, prev AS dernier FROM (
            SELECT vehicle_id, ts, lag(ts) OVER (PARTITION BY vehicle_id ORDER BY ts) AS prev
            FROM telemetry WHERE ts > %(t0)s - interval '30 minutes' AND ts <= %(t1)s) s
        WHERE ts - prev >= %(seuil)s AND prev + %(seuil)s > %(t0)s AND prev + %(seuil)s <= %(t1)s""",
                {"t0": t0, "t1": t1, "seuil": SIGNAL_PERDU_APRES})
    rows += cur.fetchall()
    return [Candidate(r["vehicle_id"], r["dernier"] + SIGNAL_PERDU_APRES, "perte_signal", "perte_signal", "warning",
                      f"Aucun message depuis {r['dernier']:%H:%M:%S}", {"dernier_message": r["dernier"].isoformat()})
            for r in rows]


def rule_fuite(cur, t0, t1) -> list[Candidate]:
    # baisse réelle du réservoir comparée à la consommation déclarée par le moteur
    cur.execute("""
        WITH w AS (
            SELECT t.vehicle_id, v.type, t.ts, t.carburant_pct, t.conso_lh,
                   lag(t.carburant_pct) OVER p AS prev_c,
                   extract(epoch FROM t.ts - lag(t.ts) OVER p) / 3600 AS dt_h
            FROM telemetry t JOIN vehicles v ON v.id = t.vehicle_id
            WHERE t.ts > %s AND t.ts <= %s
            WINDOW p AS (PARTITION BY t.vehicle_id ORDER BY t.ts))
        SELECT vehicle_id, type, max(ts) AS ts, sum(prev_c - carburant_pct) AS baisse_pct,
               sum(conso_lh * dt_h) AS conso_l, sum(dt_h) AS duree_h, max(carburant_pct - prev_c) AS hausse_max
        FROM w WHERE prev_c IS NOT NULL GROUP BY vehicle_id, type""", (t1 - FUITE_FENETRE, t1))
    out = []
    for r in cur.fetchall():
        if r["duree_h"] is None or r["duree_h"] < 0.75 or r["hausse_max"] > 0.5:   # fenêtre courte ou plein fait
            continue
        perte = float(r["baisse_pct"]) * RESERVOIR_L[r["type"]] / 100 - float(r["conso_l"])
        if perte > FUITE_SEUIL_L:
            out.append(Candidate(r["vehicle_id"], r["ts"], "fuite_carburant", "fuite_carburant", "warning",
                                 f"{perte:.1f} L disparus en 1 h sans consommation moteur", {"perte_l": round(perte, 1)}))
    return out


RULES = [rule_codes_defaut, rule_surchauffe, rule_tension, rule_sortie_zone, rule_perte_signal, rule_fuite]


# ---------------------------------------------------------------------- écriture
def upsert(cur, c: Candidate) -> str:
    cur.execute("SELECT id, severite FROM alerts WHERE vehicle_id = %s AND cle = %s AND resolue_le IS NULL",
                (c.vehicle_id, c.cle))
    row = cur.fetchone()
    if row is None:
        cur.execute("""INSERT INTO alerts (ts, vehicle_id, type, cle, severite, message, details)
                       VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                    (c.ts, c.vehicle_id, c.type, c.cle, c.severite, c.message, json.dumps(c.details)))
        return "creee"
    if SEVERITE_RANG[c.severite] > SEVERITE_RANG[row["severite"]]:
        cur.execute("UPDATE alerts SET severite = %s, message = %s, details = %s WHERE id = %s",
                    (c.severite, c.message, json.dumps(c.details), row["id"]))
        return "escaladee"
    return "doublon"


def resolve(cur, t1) -> int:
    """Ferme les alertes d'état dont la condition a disparu au dernier message connu."""
    cur.execute(f"""
        WITH last AS (
            SELECT DISTINCT ON (t.vehicle_id) t.vehicle_id, t.ts, t.temp_moteur_c, t.tension_v, t.geom,
                   t.tension_v >= {TENSION_SQL} + %(hyst)s AS tension_ok
            FROM telemetry t JOIN vehicles v ON v.id = t.vehicle_id
            WHERE t.ts > %(t1)s - interval '30 minutes' AND t.ts <= %(t1)s
            ORDER BY t.vehicle_id, t.ts DESC)
        UPDATE alerts a SET resolue_le = l.ts
        FROM last l, zones z
        WHERE a.vehicle_id = l.vehicle_id AND a.resolue_le IS NULL AND z.id = 'ZONE-EXPL' AND l.ts > a.ts AND (
              (a.type = 'perte_signal')
           OR (a.type = 'surchauffe' AND l.temp_moteur_c < %(temp)s)
           OR (a.type = 'tension_basse' AND l.tension_ok)
           OR (a.type = 'sortie_zone' AND ST_Intersects(l.geom, z.geom)))""",
                {"t1": t1, "temp": TEMP_RESOLU_C, "hyst": TENSION_HYSTERESIS_V})
    return cur.rowcount


def process_window(conn, t0: datetime, t1: datetime) -> dict:
    stats = {"creee": 0, "escaladee": 0, "doublon": 0, "resolue": 0}
    with conn.cursor(row_factory=dict_row) as cur:
        candidates = [c for rule in RULES for c in rule(cur, t0, t1)]
        for c in sorted(candidates, key=lambda c: c.ts):
            stats[upsert(cur, c)] += 1
        stats["resolue"] = resolve(cur, t1)
        cur.execute("""INSERT INTO service_state (service, dernier_ts) VALUES ('alerts', %s)
                       ON CONFLICT (service) DO UPDATE SET dernier_ts = EXCLUDED.dernier_ts""", (t1,))
    conn.commit()
    return stats


def time_bounds(conn) -> tuple[datetime | None, datetime | None, datetime | None]:
    with conn.cursor() as cur:
        cur.execute("SELECT min(ts), max(ts) FROM telemetry")
        lo, hi = cur.fetchone()
        cur.execute("SELECT dernier_ts FROM service_state WHERE service = 'alerts'")
        row = cur.fetchone()
    return lo, hi, (row[0] if row else None)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dsn", default="postgresql://fleet:fleet@localhost:5432/fleet")
    ap.add_argument("--interval-s", type=float, default=5.0, help="pause entre deux passages (mode direct)")
    ap.add_argument("--replay", action="store_true", help="rejoue tout l'historique puis s'arrête")
    ap.add_argument("--step-min", type=float, default=5.0, help="taille des fenêtres en rejeu")
    ap.add_argument("--reset", action="store_true", help="efface les alertes et le point de reprise")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    with psycopg.connect(args.dsn) as conn:
        if args.reset:
            conn.execute("TRUNCATE alerts RESTART IDENTITY")
            conn.execute("DELETE FROM service_state WHERE service = 'alerts'")
            conn.commit()
        lo, hi, checkpoint = time_bounds(conn)
        if lo is None:
            log.warning("Table telemetry vide : lancez le simulateur et l'ingestion d'abord.")
        if args.replay:
            t0 = checkpoint or (lo - timedelta(seconds=1))
            total = {"creee": 0, "escaladee": 0, "doublon": 0, "resolue": 0}
            step = timedelta(minutes=args.step_min)
            while t0 < hi:
                t1 = min(t0 + step, hi)
                for k, v in process_window(conn, t0, t1).items():
                    total[k] += v
                t0 = t1
            log.info("Rejeu terminé jusqu'à %s : %s", hi, total)
            return
        t0 = checkpoint or hi or datetime.min
        while True:
            _, hi, _ = time_bounds(conn)
            if hi and hi > t0:
                s = process_window(conn, t0, hi)
                if s["creee"] or s["escaladee"] or s["resolue"]:
                    log.info("Fenêtre jusqu'à %s : %s", hi, s)
                t0 = hi
            time.sleep(args.interval_s)


if __name__ == "__main__":
    main()
