"""Onglet Assistant (semaine 7) : prédiction des pannes expliquée + chatbot (mini RAG, Ollama optionnel)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pandas as pd
import psycopg
import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # dossier dashboard/
from fleetdb import DSN, fleet_now
from services import rag

st.set_page_config(page_title="Fleet Agent : assistant", layout="wide")
st.title("Prédiction des pannes et assistant")

llm = os.getenv("RAG_LLM_MODEL")
st.caption(f"Générateur : {'Ollama, modèle ' + llm if llm else 'extractif local (définir RAG_LLM_MODEL pour Ollama)'}. "
           "Les réponses s'appuient sur la base de connaissances knowledge/ et sur l'état de la flotte.")

now = fleet_now()
bundle = rag.load_model()
if now is None or bundle is None:
    st.warning("Télémétrie ou modèle absent (python -m services.predictive train ...). Le chat reste disponible.")
    reps = []
else:
    @st.cache_data(ttl=60, show_spinner="Analyse de la flotte...")
    def analyse(_now) -> list[dict]:
        with psycopg.connect(DSN) as conn:
            return rag.fleet_reports(conn, bundle)
    reps = analyse(now)

tab_pred, tab_chat = st.tabs(["Prédictions expliquées", "Chatbot"])

with tab_pred:
    if reps:
        c = st.columns(3)
        c[0].metric("Risque élevé (≥ 50 %)", sum(r["risque"] >= rag.SEUIL_ELEVE for r in reps))
        c[1].metric("À surveiller (30 à 50 %)", sum(rag.SEUIL_SURVEILLER <= r["risque"] < rag.SEUIL_ELEVE for r in reps))
        c[2].metric("Risque maximal", f"{reps[0]['risque']:.0%}")
        table = pd.DataFrame([{"Véhicule": r["vehicle_id"], "Type": r["type"], "Risque": r["risque"],
                               "Niveau": r["niveau"],
                               "Diagnostic probable": r["diagnostic"]["titre"] if r["diagnostic"] else "",
                               "Facteur principal": r["facteurs"][0]["libelle"] if r["facteurs"]
                               and r["facteurs"][0]["contribution"] > 0.02 else ""} for r in reps])
        st.dataframe(table, hide_index=True, width="stretch", column_config={
            "Risque": st.column_config.ProgressColumn("Risque 24 h", min_value=0.0, max_value=1.0, format="percent")})
        vid = st.selectbox("Détail d'un véhicule", [r["vehicle_id"] for r in reps])
        rep = next(r for r in reps if r["vehicle_id"] == vid)
        left, right = st.columns([3, 2])
        with left:
            st.markdown(rag.report_markdown(rep))
        with right:
            st.markdown("**Contribution au risque** (baisse du risque si le groupe redevient normal)")
            st.bar_chart(pd.DataFrame({"groupe": [f["libelle"] for f in rep["facteurs"]],
                                       "contribution": [f["contribution"] for f in rep["facteurs"]]}),
                         x="groupe", y="contribution", horizontal=True)
    else:
        st.info("Aucune prédiction à afficher.")

with tab_chat:
    vehicule = st.selectbox("Question sur un véhicule (optionnel)", ["(toute la flotte)"] + [r["vehicle_id"] for r in reps])
    if "chat" not in st.session_state:
        st.session_state.chat = []
    for m in st.session_state.chat:
        with st.chat_message(m["role"]):
            st.markdown(m["content"])
    if q := st.chat_input("Ex. : quels véhicules risquent de tomber en panne ? que faire si la tension baisse ?"):
        st.session_state.chat.append({"role": "user", "content": q})
        with st.chat_message("user"):
            st.markdown(q)
        contexte = ""
        if vehicule != "(toute la flotte)":
            r = next(r for r in reps if r["vehicle_id"] == vehicule)
            contexte = (f"{r['vehicle_id']} {r['type']}, risque {r['risque']:.0%}. {' '.join(r['constats'])} "
                        f"{r['diagnostic']['titre'] if r['diagnostic'] else ''}")
        with st.chat_message("assistant"), st.spinner("Recherche..."):
            res = rag.ask(q, contexte, donnees=rag.fleet_summary(reps) if reps else "",
                          historique=st.session_state.chat[:-1])
            st.markdown(res["reponse"])
            with st.expander(f"Sources ({res.get('generateur', 'extractif')})"):
                for p in res["passages"]:
                    st.markdown(f"**{p['source']}** (score {p['score']:.2f})\n\n{p['texte']}")
        st.session_state.chat.append({"role": "assistant", "content": res["reponse"]})
    if st.button("Effacer la conversation"):
        st.session_state.chat = []
        st.rerun()
