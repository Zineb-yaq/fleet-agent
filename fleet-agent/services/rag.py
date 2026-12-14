"""Assistant de diagnostic des pannes : mini RAG local (semaine 7).

Il part de la prédiction du modèle de risque (semaine 6) et répond à trois questions :
  1. Pourquoi ce véhicule est-il à risque ?   explication par perturbation des groupes d'indicateurs
  2. Quelle panne est probable ?               recherche dans la base de connaissances (knowledge/*.md)
  3. Que faut-il faire ?                       actions, délai et conduite à tenir tirés des fiches, citées en source

Tout est calculé localement, sans API externe :
  - récupération : TF-IDF hybride (mots + n-grammes de caractères), scikit-learn ;
  - génération : extractive (phrases des fiches) et gabarits. Un LLM local Ollama est optionnel
    (variables RAG_LLM_MODEL et RAG_LLM_URL) pour reformuler les réponses, toujours à partir des passages retrouvés.

    python -m services.rag demo                                   # sans base : cas synthétiques
    python -m services.rag ask "que faire si la tension baisse ?"
    python -m services.rag top --n 5                              # véhicules les plus à risque, avec diagnostic
    python -m services.rag explain --vehicle CAM-003
    python -m services.rag eval                                   # récupération, sans base
    python -m services.rag eval --truth data/sim10d/anomalies_truth.csv   # + diagnostic contre la vérité terrain
"""
from __future__ import annotations

import argparse
import json
import os
import re
import unicodedata
import urllib.request
from dataclasses import dataclass, field
from datetime import timedelta
from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd
from scipy.sparse import hstack
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.preprocessing import normalize

ROOT = Path(__file__).resolve().parent.parent
KB_DIR = ROOT / "knowledge"

SEUIL_ELEVE = 0.5          # même seuil que l'ordre prédictif (services/predictive.py)
SEUIL_SURVEILLER = 0.3

# Groupes d'indicateurs du modèle : on les perturbe ensemble, car ils mesurent le même organe
GROUPES = {
    "temperature": ("Température moteur", ["temp_p90", "temp_pente_3h"]),
    "tension": ("Tension électrique", ["tension_on_ecart", "tension_off_ecart",
                                       "tension_on_pente_3h", "tension_off_pente_3h"]),
    "codes": ("Codes défaut récents", ["dtc_24h"]),
    "usage": ("Usage moteur", ["moteur_on"]),
}
# Valeurs « normales » si la flotte ne suffit pas à calculer une médiane
REF_DEFAUT = {"temp_p90": 90.0, "temp_pente_3h": 0.0, "tension_on_ecart": 0.0, "tension_off_ecart": 0.0,
              "tension_on_pente_3h": 0.0, "tension_off_pente_3h": 0.0, "dtc_24h": 0.0, "moteur_on": 0.5}

STOP_FR = """a au aux avec ce ces cette dans de des du elle en est et eux il ils je la le les leur lui ma mais me
même mes moi mon ne nos notre nous on ou par pas pour qu que qui sa se ses son sur ta te tes toi ton tu un une
vos votre vous c d j l à m n s t y été être avoir ai as avons avez ont fait faire faut quoi quel quelle quels
quelles comment pourquoi quand si plus moins très peut sont""".split()
STOP_FR = sorted({unicodedata.normalize("NFKD", w).encode("ascii", "ignore").decode() for w in STOP_FR})


# ---------------------------------------------------------------------------
# Base de connaissances
# ---------------------------------------------------------------------------
@dataclass
class Chunk:
    doc_id: str
    titre: str
    categorie: str
    section: str
    texte: str
    codes: list[str] = field(default_factory=list)

    @property
    def source(self) -> str:
        return f"{self.doc_id}#{self.section}"


def load_kb(kb_dir: Path = KB_DIR) -> list[Chunk]:
    """Une fiche markdown = un titre (#), des métadonnées « clé: valeur », puis des sections (##)."""
    chunks: list[Chunk] = []
    for path in sorted(kb_dir.glob("*.md")):
        lines = path.read_text(encoding="utf-8").splitlines()
        titre, meta, sections, cur = path.stem, {}, [], None
        for ln in lines:
            if ln.startswith("# "):
                titre = ln[2:].strip()
            elif ln.startswith("## "):
                cur = [ln[3:].strip(), []]
                sections.append(cur)
            elif cur is None and re.match(r"^\w+:", ln):
                k, _, v = ln.partition(":")
                meta[k.strip()] = v.strip()
            elif cur is not None:
                cur[1].append(ln)
        codes = [c.strip().upper() for c in meta.get("codes", "").split(",") if c.strip()]
        for name, body in sections:
            texte = "\n".join(body).strip()
            if texte:
                chunks.append(Chunk(path.stem, titre, meta.get("categorie", ""), name, texte, codes))
    if not chunks:
        raise SystemExit(f"Base de connaissances vide : {kb_dir}")
    return chunks


class Retriever:
    """TF-IDF hybride. Les mots captent le vocabulaire exact (P0217, alternateur), les n-grammes de
    caractères résistent aux variantes (surchauffe / surchauffé, batteries / batterie) et aux fautes."""

    def __init__(self, chunks: list[Chunk], mode: str = "hybride"):
        self.chunks, self.mode = chunks, mode
        docs = [f"{c.titre}. {c.section}. {c.texte} {' '.join(c.codes)}" for c in chunks]
        self.vecs = []
        if mode in ("hybride", "mots"):
            self.vecs.append(TfidfVectorizer(strip_accents="unicode", lowercase=True, ngram_range=(1, 2),
                                             sublinear_tf=True, stop_words=STOP_FR).fit(docs))
        if mode in ("hybride", "caracteres"):
            self.vecs.append(TfidfVectorizer(strip_accents="unicode", lowercase=True, analyzer="char_wb",
                                             ngram_range=(3, 5), sublinear_tf=True).fit(docs))
        self.matrix = self.encode(docs)

    def encode(self, texts: list[str]):
        return normalize(hstack([v.transform(texts) for v in self.vecs]).tocsr())

    def search(self, query: str, k: int = 4, categories: tuple[str, ...] | None = None) -> list[tuple[float, Chunk]]:
        scores = (self.matrix @ self.encode([query]).T).toarray().ravel()
        # un code défaut cité dans la question désigne directement sa fiche
        for code in set(re.findall(r"\b[PUBC]\d{4}\b", query.upper())):
            scores += np.array([0.15 if code in c.codes else 0.0 for c in self.chunks])
        order = np.argsort(-scores)
        out = [(float(scores[i]), self.chunks[i]) for i in order
               if categories is None or self.chunks[i].categorie in categories]
        return [o for o in out[:k] if o[0] > 0]

    def section(self, doc_id: str, section: str) -> Chunk | None:
        return next((c for c in self.chunks if c.doc_id == doc_id and c.section.lower().startswith(section.lower())), None)


@lru_cache(maxsize=4)
def get_retriever(mode: str = "hybride") -> Retriever:
    return Retriever(load_kb(), mode)


# ---------------------------------------------------------------------------
# Explication de la prédiction
# ---------------------------------------------------------------------------
def reference(fleet: pd.DataFrame | None, row: pd.Series, feats: list[str]) -> pd.Series:
    """Valeur normale de chaque indicateur : médiane des véhicules du même type (camion ou non)."""
    ref = pd.Series(REF_DEFAUT, dtype=float).reindex(feats)
    if fleet is not None and len(fleet) >= 5 and "camion" in fleet:
        same = fleet[fleet.camion == row.get("camion", 0)]
        if len(same) >= 3:
            ref = same[feats].median(numeric_only=True).fillna(ref)
    ref["camion"] = row.get("camion", 0)
    return ref.fillna(0.0)


def explain(model, feats: list[str], row: pd.Series, ref: pd.Series) -> tuple[float, list[dict]]:
    """Baisse du risque quand on remet un groupe d'indicateurs à sa valeur normale (méthode par perturbation)."""
    x = row[feats].astype(float).to_frame().T
    base = float(model.predict_proba(x)[0, 1])
    variants, keys = [], []
    for key, (_, cols) in GROUPES.items():
        cols = [c for c in cols if c in feats]
        if cols:
            v = x.copy()
            v[cols] = ref[cols].to_numpy(dtype=float)
            variants.append(v)
            keys.append((key, cols))
    probs = model.predict_proba(pd.concat(variants, ignore_index=True))[:, 1]
    out = []
    for (key, cols), p in zip(keys, probs):
        out.append({"groupe": key, "libelle": GROUPES[key][0], "contribution": round(base - float(p), 3),
                    "valeurs": {c: _r(row[c]) for c in cols}, "normal": {c: _r(ref[c]) for c in cols}})
    out.sort(key=lambda d: -d["contribution"])
    return base, out


def _r(v) -> float | None:
    return None if pd.isna(v) else round(float(v), 2)


def symptoms(row: pd.Series, ref: pd.Series, dtc: list[dict]) -> tuple[list[str], str]:
    """Constats lisibles et requête de recherche, tirés des valeurs mesurées (pas du modèle)."""
    obs, terms = [], []
    t, tr = row.get("temp_p90"), ref.get("temp_p90", 90)
    tp = row.get("temp_pente_3h")
    if pd.notna(t) and (t > tr + 4 or (pd.notna(tp) and tp > 2)):
        obs.append(f"Température moteur élevée : {t:.0f} °C (normal {tr:.0f} °C)"
                   + (f", en hausse de {tp:+.1f} °C sur 3 h" if pd.notna(tp) and tp > 0 else ""))
        terms += ["surchauffe température moteur élevée hausse refroidissement radiateur"]
    on, off = row.get("tension_on_ecart"), row.get("tension_off_ecart")
    pon, poff = row.get("tension_on_pente_3h"), row.get("tension_off_pente_3h")
    bas_on = pd.notna(on) and on < ref.get("tension_on_ecart", 0) - 0.4
    bas_off = pd.notna(off) and off < ref.get("tension_off_ecart", 0) - 0.4
    baisse = any(pd.notna(p) and p < -0.15 for p in (pon, poff))
    if bas_on or bas_off or baisse:
        parts = []
        if bas_on:
            parts.append(f"moteur en marche {on:+.1f} V sous le nominal")
            terms += ["tension basse moteur en marche alternateur courroie"]
        if bas_off:
            parts.append(f"à l'arrêt {off:+.1f} V sous le nominal")
            terms += ["tension basse à l'arrêt batterie fin de vie cosses"]
        if baisse:
            parts.append("en baisse sur 3 h")
            terms += ["baisse de tension batterie"]
        obs.append("Tension électrique basse : " + ", ".join(parts))
    for d in dtc:
        obs.append(f"Code défaut {d['code']} ({d['description']}) : {d['n']} fois en 24 h")
        terms += [d["code"], d["description"] or ""]
    return obs, " ".join(terms)


# ---------------------------------------------------------------------------
# Diagnostic et rapport
# ---------------------------------------------------------------------------
def niveau(risque: float) -> str:
    return "élevé" if risque >= SEUIL_ELEVE else "à surveiller" if risque >= SEUIL_SURVEILLER else "faible"


def bullets(chunk: Chunk | None) -> list[str]:
    return [ln[2:].strip() for ln in chunk.texte.splitlines() if ln.startswith("- ")] if chunk else []


def diagnose(retr: Retriever, query: str, k: int = 6) -> list[dict]:
    """Classement des pannes probables : somme des scores des sections retrouvées, par fiche de panne."""
    if not query.strip():
        return []
    agg: dict[str, float] = {}
    for s, c in retr.search(query, k=k, categories=("panne",)):
        agg[c.doc_id] = agg.get(c.doc_id, 0.0) + s
    tot = sum(agg.values()) or 1.0
    titres = {c.doc_id: c.titre for c in retr.chunks}
    return [{"doc_id": d, "titre": titres[d], "confiance": round(s / tot, 2)}
            for d, s in sorted(agg.items(), key=lambda kv: -kv[1])]


def build_report(vehicle_id: str, vtype: str, row: pd.Series, model, feats: list[str],
                 fleet: pd.DataFrame | None = None, dtc: list[dict] | None = None,
                 antecedents: list[str] | None = None, retr: Retriever | None = None) -> dict:
    retr = retr or get_retriever()
    ref = reference(fleet, row, feats)
    risque, facteurs = explain(model, feats, row, ref)
    obs, query = symptoms(row, ref, dtc or [])
    pistes = diagnose(retr, f"{query} {vtype}") if query else []
    rep = {"vehicle_id": vehicle_id, "type": vtype, "risque": round(risque, 3), "niveau": niveau(risque),
           "facteurs": facteurs, "constats": obs, "antecedents": antecedents or [], "pistes": pistes,
           "diagnostic": None, "causes": "", "actions": [], "delai": "", "conduite": "", "sources": []}
    if pistes:
        d = pistes[0]["doc_id"]
        rep["diagnostic"] = pistes[0]
        for key, sec in [("causes", "Causes"), ("delai", "Évolution")]:
            c = retr.section(d, sec)
            if c:
                rep[key] = c.texte
                rep["sources"].append(c.source)
        c = retr.section(d, "Actions")
        rep["actions"] = bullets(c)
        if c:
            rep["sources"].append(c.source)
    elif risque >= SEUIL_SURVEILLER:
        rep["causes"] = ("Aucun signal isolé ne domine : le risque vient d'une combinaison d'indicateurs. "
                         "Contrôle général conseillé (niveaux, tension, codes défaut).")
    c = retr.section("panne_bloquante", "Que faire quand")
    if c and risque >= SEUIL_SURVEILLER:
        rep["conduite"] = c.texte
        rep["sources"].append(c.source)
    return rep


def report_markdown(rep: dict) -> str:
    L = [f"### {rep['vehicle_id']} ({rep['type']}) : risque de panne 24 h {rep['risque']:.0%}, {rep['niveau']}"]
    top = [f for f in rep["facteurs"] if f["contribution"] >= 0.02]
    if top:
        L.append("**Pourquoi** : " + " ; ".join(f"{f['libelle']} (+{f['contribution']:.0%})" for f in top))
    if rep["constats"]:
        L += ["**Constats**"] + [f"- {o}" for o in rep["constats"]]
    if rep["diagnostic"]:
        d = rep["diagnostic"]
        autres = ", ".join(f"{p['titre']} ({p['confiance']:.0%})" for p in rep["pistes"][1:3])
        L.append(f"**Diagnostic probable** : {d['titre']} (confiance {d['confiance']:.0%})"
                 + (f". Autres pistes : {autres}" if autres else ""))
    if rep["causes"]:
        L += ["**Causes possibles**", rep["causes"]]
    if rep["actions"]:
        L += ["**Actions recommandées**"] + [f"- {a}" for a in rep["actions"]]
    if rep["delai"]:
        L += ["**Délai**", rep["delai"]]
    if rep["conduite"]:
        L += ["**Conduite à tenir**", rep["conduite"]]
    if rep["antecedents"]:
        L += ["**Antécédents (30 jours)**"] + [f"- {a}" for a in rep["antecedents"]]
    if rep["sources"]:
        L.append("_Sources : " + ", ".join(rep["sources"]) + "_")
    return "\n\n".join(L)


# ---------------------------------------------------------------------------
# Questions libres
# ---------------------------------------------------------------------------
def _sentences(text: str) -> list[str]:
    out = []
    for ln in text.splitlines():
        ln = ln.strip()
        if ln.startswith("- "):
            out.append(ln[2:])
        elif ln:
            out += [s for s in re.split(r"(?<=[.!?])\s+", ln) if len(s) > 15]
    return out


# question sur l'état actuel de la flotte (pas sur la base de connaissances)
QUESTION_FLOTTE = re.compile(r"(?i)\b(quels|quelles|lesquels|combien de|liste)\b.*\b(v[ée]hicules|camions|chariots|engins)\b"
                             r".*\b(risque|panne|surveiller|tomber|probl[èe]me)|[ée]tat de la flotte|plus [àa] risque")


def ask(question: str, contexte: str = "", k: int = 3, retr: Retriever | None = None,
        donnees: str = "", historique: list[dict] | None = None) -> dict:
    """Réponse extractive : les phrases des passages retrouvés les plus proches de la question.
    donnees : état de la flotte (risques, diagnostics) donné au LLM seulement, pas à la recherche."""
    retr = retr or get_retriever()
    hits = retr.search(f"{question} {contexte}", k=k)
    if not hits:
        return {"reponse": "Je ne trouve rien sur ce sujet dans la base de connaissances.", "sources": [], "passages": []}
    cands = [(s, c, sent) for s, c in hits for sent in _sentences(c.texte)]
    sims = (retr.encode([x[2] for x in cands]) @ retr.encode([question]).T).toarray().ravel()
    # score = proximité de la phrase à la question, pondérée par la pertinence de son passage
    ranked = sorted(zip(sims * 0.6 + np.array([x[0] for x in cands]) * 0.4, cands), key=lambda t: -t[0])
    picked, seen = [], set()
    for sc, (_, c, sent) in ranked:
        if sent not in seen and len(picked) < 4:
            picked.append((c, sent))
            seen.add(sent)
    reponse = "\n".join(f"- {sent} [{c.source}]" for c, sent in picked)
    passages = [{"source": c.source, "titre": c.titre, "score": round(s, 3), "texte": c.texte} for s, c in hits]
    if donnees and QUESTION_FLOTTE.search(question):
        # chiffres de la flotte : on les donne tels quels, un petit LLM les déforme (test du 14/12)
        c = retr.section("panne_bloquante", "Que faire quand")
        return {"reponse": f"{donnees}\n\n**Conduite à tenir** [{c.source}]\n\n{c.texte}",
                "sources": [c.source], "generateur": "donnees",
                "passages": [{"source": c.source, "titre": c.titre, "score": 1.0, "texte": c.texte}]}
    llm = llm_answer(question, contexte, passages, donnees, historique)
    if llm:   # le petit modèle oublie parfois de citer : les sources utilisées restent affichées
        llm += "\n\n_Sources consultées : " + ", ".join(p["source"] for p in passages) + "_"
    return {"reponse": llm or reponse, "sources": sorted({c.source for c, _ in picked}),
            "passages": passages, "generateur": "llm" if llm else "extractif"}


def llm_answer(question: str, contexte: str, passages: list[dict], donnees: str = "",
               historique: list[dict] | None = None) -> str | None:
    """Reformulation optionnelle par un modèle Ollama local. Retourne None si non configuré ou en erreur."""
    model = os.getenv("RAG_LLM_MODEL")
    if not model:
        return None
    ctx = "\n\n".join(f"[{p['source']}] {p['texte'][:600]}" for p in passages)
    conv = "\n".join(f"{m['role']} : {m['content']}" for m in (historique or [])[-4:])
    prompt = ("Tu es l'assistant maintenance d'une flotte de 30 véhicules (camions, chariots, engins). "
              "Réponds en français, en 5 phrases au plus, uniquement à partir des passages et des données ci-dessous. "
              "Recopie les seuils et les chiffres exactement comme dans les passages, sans les interpréter. "
              "Cite la source entre crochets après chaque information tirée d'un passage. "
              "N'invente aucun chiffre ; si l'information manque, dis-le.\n\n"
              f"Passages :\n{ctx}\n\nDonnées de la flotte (temps réel) :\n{donnees or 'non disponibles'}\n\n"
              f"Contexte véhicule : {contexte or 'aucun'}\n\nConversation récente :\n{conv or 'aucune'}\n\n"
              f"Question : {question}\nRéponse :")
    url = os.getenv("RAG_LLM_URL", "http://localhost:11434").rstrip("/") + "/api/generate"
    try:
        req = urllib.request.Request(url, data=json.dumps({"model": model, "prompt": prompt, "stream": False,
                                                       "keep_alive": "30m",
                                                       "options": {"temperature": 0.2, "num_predict": 220,
                                                                   "num_ctx": 2048}}).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=int(os.getenv("RAG_LLM_TIMEOUT", "180"))) as r:
            return json.loads(r.read())["response"].strip() or None
    except Exception:                         # LLM absent ou lent : on garde la réponse extractive
        return None


# ---------------------------------------------------------------------------
# Accès base (flotte réelle du projet)
# ---------------------------------------------------------------------------
def load_model() -> dict | None:
    import joblib
    from services.predictive import MODEL_PATH
    return joblib.load(MODEL_PATH) if MODEL_PATH.exists() else None


def fleet_rows(conn) -> tuple[pd.DataFrame, pd.Timestamp]:
    """Dernière heure de chaque véhicule, avec les indicateurs du modèle."""
    from services.predictive import hourly_features
    t1 = conn.execute("SELECT max(ts) FROM telemetry").fetchone()[0]
    df = hourly_features(conn, t1 - timedelta(hours=30), t1)
    return df.groupby("vehicle_id").tail(1).reset_index(drop=True), t1


def recent_dtc(conn, vehicle_id: str, t1, hours: int = 24) -> list[dict]:
    cur = conn.execute("""SELECT code_dtc, max(description), count(*) FROM fault_codes
                          WHERE vehicle_id = %s AND ts > %s AND ts <= %s GROUP BY 1 ORDER BY 3 DESC""",
                       (vehicle_id, t1 - timedelta(hours=hours), t1))
    return [{"code": c, "description": d, "n": n} for c, d, n in cur.fetchall()]


def history(conn, vehicle_id: str, t1, days: int = 30) -> list[str]:
    t0 = t1 - timedelta(days=days)
    out = []
    for typ, n, last in conn.execute("""SELECT type, count(*), max(ts) FROM alerts
                                        WHERE vehicle_id = %s AND ts > %s GROUP BY 1 ORDER BY 2 DESC""",
                                     (vehicle_id, t0)).fetchall():
        out.append(f"{n} alerte(s) {typ.replace('_', ' ')}, dernière le {last:%d/%m %Hh}")
    for typ, motif, d in conn.execute("""SELECT type, motif, coalesce(cloture_le::date, date_prevue) FROM maintenance_orders
                                         WHERE vehicle_id = %s AND cree_le > %s AND statut = 'termine'
                                         ORDER BY 3 DESC LIMIT 3""", (vehicle_id, t0)).fetchall():
        out.append(f"Ordre {typ} terminé le {d:%d/%m} : {motif or ''}".rstrip(" :"))
    return out


def vehicle_report(conn, vehicle_id: str, bundle: dict | None = None, rows=None, log: bool = False) -> dict:
    bundle = bundle or load_model()
    if bundle is None:
        raise SystemExit("Modèle absent : python -m services.predictive train --truth ...")
    rows, t1 = rows if rows is not None else fleet_rows(conn)
    r = rows[rows.vehicle_id == vehicle_id]
    if r.empty:
        raise SystemExit(f"Pas de télémétrie récente pour {vehicle_id}")
    row = r.iloc[0]
    rep = build_report(vehicle_id, row.type, row, bundle["model"], bundle["feats"], rows,
                       recent_dtc(conn, vehicle_id, t1), history(conn, vehicle_id, t1))
    rep["heure"] = str(t1)
    if log:
        conn.execute("INSERT INTO agent_log (outil, entree, sortie) VALUES ('rag_diagnostic', %s, %s)",
                     (json.dumps({"vehicle_id": vehicle_id, "heure": str(t1)}),
                      json.dumps({k: rep[k] for k in ("risque", "diagnostic", "actions", "sources")}, default=str)))
        conn.commit()
    return rep


def fleet_summary(reps: list[dict]) -> str:
    """État de la flotte en texte, calculé sans LLM."""
    eleve = [r for r in reps if r["risque"] >= SEUIL_ELEVE]
    surv = [r for r in reps if SEUIL_SURVEILLER <= r["risque"] < SEUIL_ELEVE]
    L = [f"**{len(reps)} véhicules : {len(eleve)} à risque élevé (≥ 50 %), {len(surv)} à surveiller (30 à 50 %).**"]
    for r in eleve:
        L.append(f"- **{r['vehicle_id']}** ({r['type']}) : risque {r['risque']:.0%}"
                 + (f", diagnostic probable : {r['diagnostic']['titre']}" if r["diagnostic"] else "")
                 + (f". {'; '.join(r['constats'])}" if r["constats"] else ""))
    groupes: dict[str, list[str]] = {}
    for r in surv:
        groupes.setdefault(f"{r['risque']:.0%}", []).append(r["vehicle_id"])
    for risque, ids in groupes.items():
        L.append(f"- À surveiller, risque {risque} : {', '.join(ids)}")
    if not eleve and not surv:
        L.append("Aucun véhicule ne dépasse 30 % de risque.")
    return "\n".join(L)


def fleet_reports(conn, bundle: dict | None = None) -> list[dict]:
    bundle = bundle or load_model()
    rows = fleet_rows(conn)
    reps = [vehicle_report(conn, vid, bundle, rows) for vid in rows[0].vehicle_id]
    return sorted(reps, key=lambda r: -r["risque"])


def diagnostic_court(conn, vehicle_id: str, bundle: dict, rows) -> str:
    """Résumé d'une ligne pour le motif des ordres prédictifs."""
    rep = vehicle_report(conn, vehicle_id, bundle, rows)
    if not rep["diagnostic"]:
        return ""
    act = rep["actions"][0] if rep["actions"] else ""
    return f"diagnostic probable : {rep['diagnostic']['titre']}" + (f". {act}" if act else "")


# ---------------------------------------------------------------------------
# Évaluation
# ---------------------------------------------------------------------------
# Questions écrites sans regarder les scores, avec la fiche attendue en tête
QUESTIONS_TEST = [
    ("le moteur chauffe beaucoup, que faire ?", "surchauffe"),
    ("la température du liquide de refroidissement dépasse 105 degrés", "surchauffe"),
    ("radiateur bouché sur un engin de chantier", "surchauffe"),
    ("code P0217", "surchauffe"),
    ("la batterie se décharge la nuit", "batterie_tension"),
    ("l'alternateur ne charge plus", "batterie_tension"),
    ("tension à 23 volts sur un camion à l'arrêt", "batterie_tension"),
    ("P0562 qu'est-ce que ça veut dire", "batterie_tension"),
    ("le moteur tourne de façon irrégulière au ralenti", "rates_allumage"),
    ("injecteur encrassé et consommation en hausse", "rates_allumage"),
    ("le niveau de gasoil baisse anormalement vite", "fuite_carburant"),
    ("odeur de carburant sous le camion", "fuite_carburant"),
    ("pression rampe basse", "fuite_carburant"),
    ("le camion est arrêté et ne redémarre plus, que faire ?", "panne_bloquante"),
    ("combien coûte une panne non anticipée", "panne_bloquante"),
    ("U0100 perte de communication", "codes_dtc"),
    ("comment valider un ordre de travail", "atelier_gmao"),
    ("combien de véhicules l'atelier peut prendre par jour", "atelier_gmao"),
    ("tous les combien entretenir un chariot élévateur", "atelier_gmao"),
    ("le modèle se trompe-t-il souvent ?", "modele_predictif"),
    ("quels indicateurs utilise la prédiction", "modele_predictif"),
    ("quel est le risque principal des engins", "types_vehicules"),
]


def eval_retrieval() -> None:
    print("=== Récupération : fiche attendue parmi les résultats (22 questions) ===")
    print(f"{'Méthode':<28}{'Top-1':>8}{'Top-3':>8}{'MRR':>8}")
    for mode in ("mots", "caracteres", "hybride"):
        retr = Retriever(load_kb(), mode)
        h1 = h3 = mrr = 0.0
        for q, attendu in QUESTIONS_TEST:
            docs = list(dict.fromkeys(c.doc_id for _, c in retr.search(q, k=12)))
            rang = docs.index(attendu) + 1 if attendu in docs else None
            h1 += rang == 1
            h3 += rang is not None and rang <= 3
            mrr += 1 / rang if rang else 0
        n = len(QUESTIONS_TEST)
        print(f"{'TF-IDF ' + mode:<28}{h1 / n:>8.2f}{h3 / n:>8.2f}{mrr / n:>8.2f}")


def eval_diagnostic(conn, truth_path: Path, horizon_h: int = 24) -> None:
    """Pour chaque heure à risque (modèle ≥ 50 %) qui précède vraiment une panne, le diagnostic retrouve-t-il
    sa cause ? La cause vient de la vérité terrain : température ≥ 118 °C = surchauffe, sinon tension."""
    from services.predictive import hourly_features, label
    bundle = load_model()
    truth = pd.read_csv(truth_path, parse_dates=["ts_debut"])
    t0, t1 = conn.execute("SELECT min(ts), max(ts) FROM telemetry").fetchone()
    df = label(hourly_features(conn, t0, t1), truth, horizon_h)
    df = df[(df.en_panne == 0) & (df.en_entretien == 0)].copy()
    feats, model = bundle["feats"], bundle["model"]
    df["proba"] = model.predict_proba(df[feats])[:, 1]
    cut = df.heure.min() + (df.heure.max() - df.heure.min()) * 0.7
    ref_pool = df[(df.heure < cut) & (df.y == 0)]               # « normal » appris hors période de test
    test = df[(df.heure >= cut) & (df.y == 1) & (df.proba >= SEUIL_ELEVE)]

    pannes = truth[truth.anomalie == "panne_bloquante"].copy()
    pannes["temp"] = pannes.detail.str.extract(r"temp=(\d+)").astype(float)
    pannes["cause"] = np.where(pannes.temp >= 118, "surchauffe", "batterie_tension")
    dtc = pd.DataFrame(conn.execute("SELECT vehicle_id, ts, code_dtc, description FROM fault_codes").fetchall(),
                       columns=["vehicle_id", "ts", "code", "description"])
    retr = get_retriever()
    ok = n = 0
    causes = []
    for r in test.itertuples(index=False):
        row = pd.Series(r._asdict())
        nxt = pannes[(pannes.vehicle_id == row.vehicle_id) & (pannes.ts_debut > row.fin_heure)].sort_values("ts_debut")
        if nxt.empty:
            continue
        cause = nxt.cause.iloc[0]
        ref = reference(ref_pool, row, feats)
        w = dtc[(dtc.vehicle_id == row.vehicle_id) & (dtc.ts <= row.fin_heure) & (dtc.ts > row.fin_heure - timedelta(hours=24))]
        d = [{"code": c, "description": g.description.iloc[0], "n": len(g)} for c, g in w.groupby("code")]
        _, query = symptoms(row, ref, d)
        pistes = diagnose(retr, query)
        n += 1
        ok += bool(pistes) and pistes[0]["doc_id"] == cause
        causes.append(cause)
    if not n:
        print("Aucune heure à risque avant une panne dans la période de test.")
        return
    maj = pd.Series(causes).value_counts()
    print(f"\n=== Diagnostic sur {n} heures à risque avant une panne (période de test) ===")
    print(f"Causes réelles : {maj.to_dict()}")
    print(f"{'Baseline : toujours ' + maj.index[0]:<44}{maj.iloc[0] / n:>8.2f}")
    print(f"{'Mini RAG (constats + recherche)':<44}{ok / n:>8.2f}")


# ---------------------------------------------------------------------------
# Démo sans base
# ---------------------------------------------------------------------------
def demo() -> None:
    bundle = load_model()
    if bundle is None:
        raise SystemExit("Modèle absent : models/risque_panne.joblib")
    base = dict(temp_p90=91.0, temp_pente_3h=0.2, tension_on_ecart=0.0, tension_off_ecart=-0.1,
                tension_on_pente_3h=0.0, tension_off_pente_3h=0.0, dtc_24h=0, moteur_on=0.6, camion=1)
    rng = np.random.default_rng(0)
    fleet = pd.DataFrame([{**base, "temp_p90": 90 + rng.normal(0, 1.5), "camion": int(i < 15)} for i in range(30)])
    cas = [
        ("CAM-004", "camion", {"temp_p90": 107.0, "temp_pente_3h": 9.0, "dtc_24h": 0}, []),
        ("CHA-002", "chariot", {"camion": 0, "tension_on_ecart": -1.6, "tension_off_ecart": -1.4,
                                "tension_on_pente_3h": -0.4, "tension_off_pente_3h": -0.3, "dtc_24h": 2},
         [{"code": "P0562", "description": "Tension système basse", "n": 2}]),
        ("CAM-011", "camion", {}, []),
    ]
    for vid, vtype, upd, dtc in cas:
        row = pd.Series({**base, **upd})
        print(report_markdown(build_report(vid, vtype, row, bundle["model"], bundle["feats"], fleet, dtc)))
        print("\n" + "-" * 80 + "\n")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", choices=["demo", "ask", "explain", "top", "eval"])
    ap.add_argument("question", nargs="?", default="")
    ap.add_argument("--vehicle")
    ap.add_argument("--n", type=int, default=5)
    ap.add_argument("--truth", type=Path)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--dsn", default=os.getenv("DATABASE_URL", "postgresql://fleet:fleet@localhost:5432/fleet"))
    a = ap.parse_args()

    if a.action == "demo":
        return demo()
    if a.action == "eval":
        eval_retrieval()
        if a.truth:
            import psycopg
            with psycopg.connect(a.dsn) as conn:
                eval_diagnostic(conn, a.truth)
        return
    if a.action == "ask" and not a.vehicle:
        res = ask(a.question)
        print(json.dumps(res, ensure_ascii=False, indent=2) if a.json else res["reponse"])
        return

    import psycopg
    with psycopg.connect(a.dsn) as conn:
        if a.action == "ask":
            rep = vehicle_report(conn, a.vehicle)
            ctx = f"{rep['type']} {' '.join(rep['constats'])} {(rep['diagnostic'] or {}).get('titre', '')}"
            print(ask(a.question, ctx)["reponse"])
        elif a.action == "explain":
            rep = vehicle_report(conn, a.vehicle, log=True)
            print(json.dumps(rep, ensure_ascii=False, indent=2, default=str) if a.json else report_markdown(rep))
        else:
            for rep in fleet_reports(conn)[:a.n]:
                print(report_markdown(rep) + "\n\n" + "-" * 80 + "\n")


if __name__ == "__main__":
    main()
