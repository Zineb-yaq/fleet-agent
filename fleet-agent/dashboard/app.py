"""Dashboard de supervision (semaine 2) : carte temps réel, KPI, alertes, détail véhicule.

    streamlit run dashboard/app.py
"""
from __future__ import annotations

import os
from datetime import timedelta

import pandas as pd
import psycopg
import pydeck as pdk
import streamlit as st

DSN = os.getenv("DATABASE_URL", "postgresql://fleet:fleet@localhost:5432/fleet")
REFRESH = os.getenv("REFRESH_S", "5s")

STATUT_COULEUR = {  # RGB
    "en_mission": [37, 99, 235], "disponible": [22, 163, 74],
    "en_panne": [220, 38, 38], "en_entretien": [234, 179, 8],
}
STATUT_LIBELLE = {"en_mission": "En mission", "disponible": "Disponible",
                  "en_panne": "En panne", "en_entretien": "En entretien"}

st.set_page_config(page_title="Fleet Agent", layout="wide")


from fleetdb import fleet_now, get_conn, query  # noqa: E402


# ---------------------------------------------------------------------- en-tête
st.title("Fleet Agent : supervision de flotte")


@st.fragment(run_every=REFRESH)
def live_panel() -> None:
    now = fleet_now()
    if now is None:
        st.warning("Aucune télémétrie en base. Lancez le simulateur et l'ingestion.")
        return
    st.caption(f"Horloge flotte (dernier message reçu) : {now:%Y-%m-%d %H:%M:%S} UTC")

    pos = query("""SELECT p.vehicle_id, p.type, p.statut, p.lat, p.lon, p.vitesse_kmh, p.carburant_pct,
                          p.temp_moteur_c, p.ts, v.modele
                   FROM v_last_position p JOIN vehicles v ON v.id = p.vehicle_id""")
    alerts = query("""SELECT a.id, a.ts, a.vehicle_id, a.type, a.severite, a.message
                      FROM alerts a WHERE a.resolue_le IS NULL AND NOT a.acquittee
                      ORDER BY CASE a.severite WHEN 'critique' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END, a.ts DESC""")

    # KPI
    total = len(pos)
    counts = pos.statut.value_counts()
    dispo = (counts.get("disponible", 0) + counts.get("en_mission", 0)) / total if total else 0
    silencieux = int((pos.ts < now - timedelta(minutes=2)).sum())
    c = st.columns(6)
    c[0].metric("Véhicules", total)
    c[1].metric("En mission", int(counts.get("en_mission", 0)))
    c[2].metric("En panne", int(counts.get("en_panne", 0)))
    c[3].metric("Disponibilité", f"{dispo:.0%}")
    c[4].metric("Alertes critiques", int((alerts.severite == "critique").sum()))
    c[5].metric("Sans signal > 2 min", silencieux)

    # Carte
    left, right = st.columns([3, 2])
    with left:
        pos["couleur"] = pos.statut.map(STATUT_COULEUR).apply(lambda x: x if isinstance(x, list) else [120, 120, 120])
        pos["libelle"] = pos.statut.map(STATUT_LIBELLE)
        pos["alerte"] = pos.vehicle_id.isin(alerts.vehicle_id)
        pos["ts_txt"] = pos.ts.dt.strftime("%H:%M:%S")
        depots = query("SELECT nom, ST_Y(geom::geometry) AS lat, ST_X(geom::geometry) AS lon, rayon_m FROM depots")
        layers = [
            pdk.Layer("ScatterplotLayer", depots, get_position="[lon, lat]", get_radius="rayon_m",
                      get_fill_color=[100, 116, 139, 40], get_line_color=[100, 116, 139], stroked=True,
                      line_width_min_pixels=1),
            pdk.Layer("ScatterplotLayer", pos[pos.alerte], get_position="[lon, lat]", get_radius=900,
                      get_fill_color=[220, 38, 38, 50], radius_min_pixels=14),
            pdk.Layer("ScatterplotLayer", pos, get_position="[lon, lat]", get_fill_color="couleur",
                      get_radius=250, radius_min_pixels=5, pickable=True),
        ]
        st.pydeck_chart(pdk.Deck(
            layers=layers,
            initial_view_state=pdk.ViewState(latitude=33.55, longitude=-7.55, zoom=9.2),
            tooltip={"text": "{vehicle_id} ({modele})\n{libelle}\n{vitesse_kmh} km/h, carburant {carburant_pct} %\n"
                             "Moteur {temp_moteur_c} °C\nDernier message {ts_txt}"},
        ), height=520)
        st.caption("Bleu : en mission. Vert : disponible. Rouge : en panne. Halo rouge : alerte ouverte.")

    with right:
        st.subheader(f"Alertes ouvertes ({len(alerts)})")
        if alerts.empty:
            st.success("Aucune alerte ouverte.")
        else:
            view = alerts.assign(heure=alerts.ts.dt.strftime("%d/%m %H:%M"))[
                ["id", "heure", "vehicle_id", "severite", "message"]]
            st.dataframe(view, hide_index=True, height=440, width="stretch",
                         column_config={"id": st.column_config.NumberColumn("ID", width="small"),
                                        "vehicle_id": "Véhicule", "severite": "Sévérité"})


live_panel()

# ---------------------------------------------------------------------- acquittement
st.divider()
col_a, col_b = st.columns(2)
with col_a:
    st.subheader("Acquitter des alertes")
    ids = st.text_input("ID des alertes, séparés par des virgules", placeholder="12, 15")
    user = st.text_input("Votre nom", value="gestionnaire")
    if st.button("Acquitter", type="primary") and ids.strip():
        try:
            id_list = [int(x) for x in ids.replace(" ", "").split(",") if x]
        except ValueError:
            st.error("Format attendu : des nombres séparés par des virgules.")
        else:
            # un code défaut n'a pas de condition qui disparaît seule : l'acquitter le clôt
            get_conn().execute("""
                UPDATE alerts SET acquittee = TRUE, acquittee_par = %s, acquittee_le = now(),
                       resolue_le = CASE WHEN type = 'code_defaut' THEN now() ELSE resolue_le END
                WHERE id = ANY(%s)""", (user, id_list))
            st.success(f"{len(id_list)} alerte(s) acquittée(s).")

# ---------------------------------------------------------------------- détail véhicule
with col_b:
    st.subheader("Détail d'un véhicule")
    vehicles = query("SELECT id FROM vehicles ORDER BY id").id.tolist()
    vid = st.selectbox("Véhicule", vehicles) if vehicles else None
    hours = st.slider("Fenêtre (heures)", 1, 24, 3)

if vid:
    now = fleet_now()
    if now is not None:
        hist = query("""SELECT ts, vitesse_kmh, temp_moteur_c, carburant_pct, tension_v FROM telemetry
                        WHERE vehicle_id = %s AND ts > %s ORDER BY ts""", (vid, now - timedelta(hours=hours)))
        info = query("""SELECT type, modele, statut, round(km_total) AS km, round(heures_moteur) AS heures,
                               depot_id FROM vehicles WHERE id = %s""", (vid,))
        if not info.empty:
            r = info.iloc[0]
            m = st.columns(5)
            m[0].metric("Type", f"{r.type} ({r.modele})")
            m[1].metric("Statut", STATUT_LIBELLE.get(r.statut, r.statut))
            m[2].metric("Kilométrage", f"{int(r.km):,} km".replace(",", " "))
            m[3].metric("Heures moteur", f"{int(r.heures):,} h".replace(",", " "))
            m[4].metric("Dépôt", r.depot_id)
        if not hist.empty:
            hist = hist.set_index("ts")
            g = st.columns(4)
            g[0].caption("Vitesse (km/h)"); g[0].line_chart(hist.vitesse_kmh, height=180)
            g[1].caption("Température moteur (°C)"); g[1].line_chart(hist.temp_moteur_c, height=180)
            g[2].caption("Carburant (%)"); g[2].line_chart(hist.carburant_pct, height=180)
            g[3].caption("Tension (V)"); g[3].line_chart(hist.tension_v, height=180)
        hist_alerts = query("""SELECT ts, type, severite, message, resolue_le, acquittee FROM alerts
                               WHERE vehicle_id = %s ORDER BY ts DESC LIMIT 20""", (vid,))
        st.caption("20 dernières alertes du véhicule")
        st.dataframe(hist_alerts, hide_index=True, width="stretch")
