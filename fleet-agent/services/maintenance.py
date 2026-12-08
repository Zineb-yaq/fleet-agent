"""Maintenance par règles et mini GMAO (semaine 3).

- Indice d'usure : part de l'intervalle d'entretien consommée depuis le dernier entretien
  (km pour les camions, heures moteur pour les chariots et engins).
- Ordres préventifs proposés dès 0,8 d'usure, ordres correctifs sur panne ou alerte critique.
- Planning sous capacité atelier : correctifs d'abord, puis échéance la plus proche (EDF).
- Cycle de vie : propose -> planifie -> en_cours -> termine, avec commandes MQTT au simulateur.

    python -m services.maintenance           # boucle, un passage par minute
    python -m services.maintenance --once
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import time
from datetime import date, datetime, timedelta

import psycopg
from psycopg.rows import dict_row

log = logging.getLogger("maintenance")

SEUIL_PROPOSITION = 0.8
SEUIL_RETARD = 1.0
CAPACITE_ATELIER_JOUR = int(os.getenv("CAPACITE_ATELIER_JOUR", "3"))
ORDRES_OUVERTS = ("propose", "planifie", "en_cours")

USURE_SQL = """
SELECT v.id, v.type, v.modele, v.statut, v.depot_id, v.km_total, v.heures_moteur, v.risque_panne,
       v.intervalle_km, v.intervalle_h, v.dernier_entretien_km, v.dernier_entretien_h,
       CASE WHEN v.type = 'camion' THEN (v.km_total - v.dernier_entretien_km) / v.intervalle_km
            ELSE (v.heures_moteur - v.dernier_entretien_h) / v.intervalle_h END AS usure
FROM vehicles v
"""

# usage moyen par jour sur les 7 derniers jours simulés (km pour les camions, heures sinon)
USAGE_SQL = """
WITH j AS (
    SELECT vehicle_id, date_trunc('day', ts) AS jour,
           max(odometre_km) - min(odometre_km) AS km, max(heures_moteur) - min(heures_moteur) AS h
    FROM telemetry WHERE ts > %(now)s - interval '7 days' AND ts <= %(now)s
    GROUP BY 1, 2)
SELECT vehicle_id, avg(km) AS km_jour, avg(h) AS h_jour, count(*) AS jours FROM j GROUP BY 1
"""


def fleet_now(cur) -> datetime | None:
    cur.execute("SELECT max(ts) AS t FROM telemetry")
    return cur.fetchone()["t"]


def wear_table(cur, now: datetime) -> list[dict]:
    """Usure, usage journalier et date d'échéance estimée pour chaque véhicule."""
    cur.execute(USURE_SQL)
    vehicles = cur.fetchall()
    cur.execute(USAGE_SQL, {"now": now})
    usage = {r["vehicle_id"]: r for r in cur.fetchall()}
    out = []
    for v in vehicles:
        u = usage.get(v["id"], {})
        per_day = float((u.get("km_jour") if v["type"] == "camion" else u.get("h_jour")) or 0)
        interval = v["intervalle_km"] if v["type"] == "camion" else v["intervalle_h"]
        usure = float(v["usure"])
        if per_day > 0:
            jours_restants = max(0.0, (1 - usure) * interval / per_day)
            echeance = (now + timedelta(days=jours_restants)).date()
        else:
            jours_restants, echeance = None, None
        etat = "en_retard" if usure >= SEUIL_RETARD else "a_planifier" if usure >= SEUIL_PROPOSITION else "ok"
        out.append({**v, "usure": usure, "usage_jour": per_day, "jours_restants": jours_restants,
                    "echeance": echeance, "etat": etat})
    return out


def create_orders(cur, now: datetime, wear: list[dict]) -> dict:
    stats = {"preventif": 0, "correctif": 0}
    cur.execute(f"SELECT vehicle_id, type FROM maintenance_orders WHERE statut IN {ORDRES_OUVERTS}")
    ouverts = {(r["vehicle_id"], r["type"]) for r in cur.fetchall()}
    today = now.date()
    for w in wear:
        if w["usure"] >= SEUIL_PROPOSITION and (w["id"], "preventif") not in ouverts:
            unite = "km" if w["type"] == "camion" else "h"
            cur.execute("""INSERT INTO maintenance_orders (vehicle_id, type, motif, date_prevue, statut)
                           VALUES (%s, 'preventif', %s, %s, 'propose')""",
                        (w["id"], f"Usure {w['usure']:.0%} de l'intervalle ({unite})", w["echeance"] or today))
            stats["preventif"] += 1
    # correctif : véhicule en panne, ou alerte critique ouverte
    cur.execute("""
        SELECT DISTINCT ON (v.id) v.id, COALESCE(a.message, 'Véhicule en panne') AS motif
        FROM vehicles v
        LEFT JOIN alerts a ON a.vehicle_id = v.id AND a.resolue_le IS NULL AND a.severite = 'critique'
        WHERE v.statut = 'en_panne' OR a.id IS NOT NULL
        ORDER BY v.id, a.ts DESC""")
    for r in cur.fetchall():
        if (r["id"], "correctif") not in ouverts:
            cur.execute("""INSERT INTO maintenance_orders (vehicle_id, type, motif, date_prevue, statut)
                           VALUES (%s, 'correctif', %s, %s, 'propose')""", (r["id"], r["motif"], today))
            stats["correctif"] += 1
    return stats


def schedule(cur, now: datetime, capacity: int = CAPACITE_ATELIER_JOUR) -> int:
    """Répartit les ordres non démarrés sur les jours à venir, sans dépasser la capacité de l'atelier."""
    today = now.date()
    cur.execute("SELECT date_prevue, count(*) AS n FROM maintenance_orders WHERE statut = 'en_cours' GROUP BY 1")
    load: dict[date, int] = {today: sum(r["n"] for r in cur.fetchall())}
    cur.execute("""SELECT id, type, date_prevue FROM maintenance_orders WHERE statut IN ('propose', 'planifie')
                   ORDER BY CASE type WHEN 'correctif' THEN 0 WHEN 'predictif' THEN 1 ELSE 2 END, date_prevue, id""")
    moved = 0
    for o in cur.fetchall():
        # un préventif se fait au plus tôt 7 jours avant l'échéance, un correctif tout de suite
        target = today if o["type"] == "correctif" else max(today, o["date_prevue"] - timedelta(days=7))
        if o["type"] != "correctif" and o["date_prevue"] < today:
            target = today
        d = target
        while load.get(d, 0) >= capacity:
            d += timedelta(days=1)
        load[d] = load.get(d, 0) + 1
        if d != o["date_prevue"]:
            cur.execute("UPDATE maintenance_orders SET date_prevue = %s WHERE id = %s", (d, o["id"]))
            moved += 1
    return moved


def run_once(conn) -> dict:
    with conn.cursor(row_factory=dict_row) as cur:
        now = fleet_now(cur)
        if now is None:
            return {}
        wear = wear_table(cur, now)
        stats = create_orders(cur, now, wear)
        stats["replanifies"] = schedule(cur, now)
        stats["en_retard"] = sum(w["etat"] == "en_retard" for w in wear)
    conn.commit()
    return stats


# ---------------------------------------------------------------------- cycle de vie (appelé par le dashboard)
def publish_command(vehicle_id: str, action: str, extra: dict | None = None) -> bool:
    try:
        import paho.mqtt.client as mqtt
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        client.connect(os.getenv("MQTT_HOST", "localhost"), int(os.getenv("MQTT_PORT", "1883")))
        client.loop_start()
        info = client.publish(f"fleet/commands/{vehicle_id}", json.dumps({"action": action, **(extra or {})}), qos=1)
        info.wait_for_publish(timeout=5)
        client.loop_stop()
        client.disconnect()
        return info.is_published()
    except Exception as e:                       # le broker peut être absent en mode rejeu
        log.warning("Commande %s non envoyée à %s : %s", action, vehicle_id, e)
        return False


def transition(conn, order_id: int, action: str, user: str = "gestionnaire") -> str:
    """action : valider | demarrer | cloturer | annuler. Renvoie un message lisible."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT * FROM maintenance_orders WHERE id = %s", (order_id,))
        o = cur.fetchone()
        if o is None:
            return f"Ordre {order_id} introuvable."
        now = fleet_now(cur)
        allowed = {"valider": ("propose",), "demarrer": ("planifie",), "cloturer": ("en_cours",),
                   "annuler": ("propose", "planifie")}
        if o["statut"] not in allowed[action]:
            return f"Ordre {order_id} au statut {o['statut']} : action {action} impossible."
        if action == "valider":
            cur.execute("UPDATE maintenance_orders SET statut = 'planifie' WHERE id = %s", (order_id,))
        elif action == "annuler":
            cur.execute("UPDATE maintenance_orders SET statut = 'annule' WHERE id = %s", (order_id,))
        elif action == "demarrer":
            cur.execute("UPDATE maintenance_orders SET statut = 'en_cours' WHERE id = %s", (order_id,))
            cur.execute("UPDATE vehicles SET statut = 'en_entretien' WHERE id = %s", (o["vehicle_id"],))
            publish_command(o["vehicle_id"], "immobiliser")
        elif action == "cloturer":
            cur.execute("UPDATE maintenance_orders SET statut = 'termine', cloture_le = %s WHERE id = %s",
                        (now, order_id))
            cur.execute("""UPDATE vehicles SET statut = 'disponible', dernier_entretien_km = km_total,
                                  dernier_entretien_h = heures_moteur WHERE id = %s""", (o["vehicle_id"],))
            # le véhicule est réparé : ses alertes ouvertes sont closes
            cur.execute("UPDATE alerts SET resolue_le = %s WHERE vehicle_id = %s AND resolue_le IS NULL",
                        (now, o["vehicle_id"]))
            cur.execute("""UPDATE maintenance_orders SET statut = 'termine', cloture_le = %s
                           WHERE vehicle_id = %s AND statut IN ('propose', 'planifie') AND id <> %s""",
                        (now, o["vehicle_id"], order_id))
            publish_command(o["vehicle_id"], "liberer")
        cur.execute("INSERT INTO agent_log (outil, entree, sortie, valide) VALUES (%s, %s, %s, TRUE)",
                    (f"maintenance.{action}", json.dumps({"ordre": order_id, "par": user}),
                     json.dumps({"vehicle_id": o["vehicle_id"]})))
    conn.commit()
    return f"Ordre {order_id} ({o['vehicle_id']}) : {action} effectué."


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dsn", default="postgresql://fleet:fleet@localhost:5432/fleet")
    ap.add_argument("--interval-s", type=float, default=60.0)
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    with psycopg.connect(args.dsn) as conn:
        while True:
            log.info("Passage maintenance : %s", run_once(conn))
            if args.once:
                return
            time.sleep(args.interval_s)


if __name__ == "__main__":
    main()
