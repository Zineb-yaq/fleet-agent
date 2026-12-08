"""Ingestion : MQTT (ou CSV) vers PostgreSQL.

Mode temps réel : s'abonne à fleet/telemetry/+ et fleet/dtc/+, écrit en base par lots.
Mode historique : charge les CSV produits par le simulateur (--csv-dir).

    python -m ingestion.ingest --dsn postgresql://fleet:fleet@localhost:5432/fleet
    python -m ingestion.ingest --csv-dir data/sim
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import queue
import time
from pathlib import Path

import psycopg

log = logging.getLogger("ingest")

TELEMETRY_SQL = """
INSERT INTO telemetry (ts, vehicle_id, driver_id, geom, vitesse_kmh, regime_rpm, carburant_pct, conso_lh,
                       temp_moteur_c, tension_v, accel_ms2, odometre_km, heures_moteur, statut)
VALUES (%(ts)s, %(vehicle_id)s, %(driver_id)s, ST_MakePoint(%(lon)s, %(lat)s)::geography, %(vitesse_kmh)s,
        %(regime_rpm)s, %(carburant_pct)s, %(conso_lh)s, %(temp_moteur_c)s, %(tension_v)s, %(accel_ms2)s,
        %(odometre_km)s, %(heures_moteur)s, %(statut)s)
"""
DTC_SQL = """
INSERT INTO fault_codes (ts, vehicle_id, code_dtc, description, severite)
VALUES (%(ts)s, %(vehicle_id)s, %(code_dtc)s, %(description)s, %(severite)s)
"""
# met à jour l'état courant du véhicule avec son dernier message
VEHICLE_SQL = """
UPDATE vehicles SET statut = %(statut)s, km_total = %(odometre_km)s, heures_moteur = %(heures_moteur)s,
                    mis_a_jour_le = %(ts)s
WHERE id = %(vehicle_id)s AND (mis_a_jour_le IS NULL OR mis_a_jour_le <= %(ts)s)
"""


def flush(conn: psycopg.Connection, telemetry: list[dict], dtcs: list[dict]) -> None:
    if not telemetry and not dtcs:
        return
    with conn.cursor() as cur:
        if telemetry:
            cur.executemany(TELEMETRY_SQL, telemetry)
            latest: dict[str, dict] = {}
            for m in telemetry:
                if m["vehicle_id"] not in latest or m["ts"] > latest[m["vehicle_id"]]["ts"]:
                    latest[m["vehicle_id"]] = m
            cur.executemany(VEHICLE_SQL, list(latest.values()))
        if dtcs:
            cur.executemany(DTC_SQL, dtcs)
    conn.commit()


def run_mqtt(conn: psycopg.Connection, host: str, port: int, batch_s: float) -> None:
    import paho.mqtt.client as mqtt

    q: queue.Queue[tuple[str, dict]] = queue.Queue()

    def on_connect(client, userdata, flags, reason_code, properties):
        log.info("Connecté au broker MQTT (%s)", reason_code)
        client.subscribe([("fleet/telemetry/+", 1), ("fleet/dtc/+", 1)])

    def on_message(client, userdata, msg):
        try:
            q.put((msg.topic.split("/")[1], json.loads(msg.payload)))
        except json.JSONDecodeError:
            log.warning("Message illisible ignoré sur %s", msg.topic)

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="fleet-ingestion")
    client.on_connect, client.on_message = on_connect, on_message
    client.connect(host, port)
    client.loop_start()
    total = 0
    try:
        while True:
            time.sleep(batch_s)
            telemetry, dtcs = [], []
            while not q.empty():
                kind, m = q.get_nowait()
                (telemetry if kind == "telemetry" else dtcs).append(m)
            try:
                flush(conn, telemetry, dtcs)
            except psycopg.Error as e:          # un lot invalide ne doit pas arrêter le flux
                conn.rollback()
                log.error("Lot rejeté (%d messages) : %s", len(telemetry) + len(dtcs), e)
                continue
            total += len(telemetry)
            if telemetry:
                log.info("+%d télémétries, +%d codes défaut (total %d)", len(telemetry), len(dtcs), total)
    except KeyboardInterrupt:
        pass
    finally:
        client.loop_stop()


def run_csv(conn: psycopg.Connection, csv_dir: Path, batch: int = 5000) -> None:
    for kind, sql_flush in (("telemetry", lambda rows: flush(conn, rows, [])),
                            ("dtc", lambda rows: flush(conn, [], rows))):
        path = csv_dir / f"{kind}.csv"
        if not path.exists():
            continue
        n, rows = 0, []
        with path.open(encoding="utf-8") as f:
            for row in csv.DictReader(f):
                rows.append(row)
                if len(rows) >= batch:
                    sql_flush(rows)
                    n += len(rows)
                    rows = []
        sql_flush(rows)
        n += len(rows)
        log.info("%s : %d lignes chargées", path.name, n)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dsn", default="postgresql://fleet:fleet@localhost:5432/fleet")
    ap.add_argument("--mqtt-host", default="localhost")
    ap.add_argument("--mqtt-port", type=int, default=1883)
    ap.add_argument("--batch-s", type=float, default=1.0, help="intervalle d'écriture en base")
    ap.add_argument("--csv-dir", type=Path, default=None, help="charge un historique CSV au lieu de MQTT")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    with psycopg.connect(args.dsn) as conn:
        if args.csv_dir:
            run_csv(conn, args.csv_dir)
        else:
            run_mqtt(conn, args.mqtt_host, args.mqtt_port, args.batch_s)


if __name__ == "__main__":
    main()
