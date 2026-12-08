"""Accès base partagé par les pages du dashboard."""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pandas as pd
import psycopg
import streamlit as st

# racine du dépôt dans le chemin, pour importer services.*
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

DSN = os.getenv("DATABASE_URL", "postgresql://fleet:fleet@localhost:5432/fleet")


@st.cache_resource
def get_conn() -> psycopg.Connection:
    return psycopg.connect(DSN, autocommit=True)


def query(sql: str, params: tuple | dict | None = None) -> pd.DataFrame:
    try:
        cur = get_conn().execute(sql, params)
    except psycopg.OperationalError:
        get_conn.clear()                          # connexion perdue : on la recrée
        cur = get_conn().execute(sql, params)
    cols = [d.name for d in cur.description]
    return pd.DataFrame(cur.fetchall(), columns=cols)


def fleet_now() -> pd.Timestamp | None:
    df = query("SELECT max(ts) AS t FROM telemetry")
    return None if df.empty or pd.isna(df.t[0]) else df.t[0]
