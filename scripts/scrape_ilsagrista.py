#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Stase Toscana - scraper per Il Sagrista (https://www.ilsagrista.it), sola Toscana.

Copia SOLO: titolo, date, luogo, coordinate, provincia.
NON copia: descrizioni, immagini, programmi (la scheda non espone nemmeno
un'immagine nel JSON-LD, quindi non c'e' niente da scartare).

Come funziona:
la pagina /regione/toscana contiene un elenco accessibile (sezione "sr-only")
con TUTTE le prossime sagre della regione in una lista di voci del tipo

  <li><a href="/sagra/slug">Nome</a>, Comune (PR), dal 14 novembre 2026 al
      27 dicembre 2026 — Natale</li>

Da li' si ricavano nome, comune, sigla della provincia, date e i "tag" del
sito (Cinghiale, Olio, Tartufo...), che sono un'ottima traccia per la
categoria e per le foto per tema. Le coordinate non sono nell'elenco: si
leggono dal JSON-LD schema.org/Event della singola scheda (una richiesta per
evento, ~30 al giorno, con pausa di 1,5 s).

Note:
- robots.txt e' aperto (Allow: /) e c'e' una sitemap: nessuna restrizione.
- l'elenco copre le prossime settimane, non tutto l'anno: e' una fonte
  complementare, non un sostituto degli altri scraper.
- MAX_GIORNI qui e' 60 e non 40 come negli altri: il catalogo di questa fonte
  e' fatto in buona parte di mercatini e villaggi di Natale, che durano 5-7
  settimane. Con la soglia a 40 giorni si perdevano Arezzo, Empoli,
  Montecatini, Montepulciano, Pietrasanta e Pistoia, cioe' un quinto degli
  eventi elencati.
- come per le altre fonti, restiamo sui fatti e citiamo sempre la scheda
  originale con il link.

Uso:
  python scripts/scrape_ilsagrista.py --dry-run
  python scripts/scrape_ilsagrista.py
"""
import argparse
import json
import os
import re
import sys
import time
import unicodedata
from datetime import date, datetime, timezone
from urllib.parse import quote
from urllib.robotparser import RobotFileParser

import requests

BASE = "https://www.ilsagrista.it"
LISTA = BASE + "/regione/toscana"
UA = "StaseToscanaBot/1.0 (+https://stasetoscana.it)"
PAUSA = 1.5          # secondi tra due richieste
MIN_RICONOSCIUTI = 0.9   # quota minima di voci dell'elenco che il regex deve riconoscere
MIN_CON_COORDINATE = 0.5  # sotto questa quota di schede con coordinate, avvisa (non blocca)
MAX_GIORNI = 60      # scarta eventi piu' lunghi di cosi' (rassegne, stagioni intere)
F_OUT = "eventi_ilsagrista.json"

MESI = ["gen", "feb", "mar", "apr", "mag", "giu", "lug", "ago", "set", "ott", "nov", "dic"]
MESI_NUM = {"gennaio": 1, "febbraio": 2, "marzo": 3, "aprile": 4, "maggio": 5, "giugno": 6,
            "luglio": 7, "agosto": 8, "settembre": 9, "ottobre": 10, "novembre": 11, "dicembre": 12}

PROVINCE = {
    "AR": "Arezzo", "FI": "Firenze", "GR": "Grosseto", "LI": "Livorno", "LU": "Lucca",
    "MS": "Massa-Carrara", "PI": "Pisa", "PT": "Pistoia", "PO": "Prato", "SI": "Siena",
}

# Categorie: stesse regole degli altri scraper, cosi' la tassonomia resta una sola.
_CIBO = r"castagn|tartuf|polenta|\bvino\b|\bolio\b|fung|cinghial|pesce|fritt|tortell|bistecc|salsicc|formagg|miele|zucca|marron"
REGOLE_CATEGORIA = [
    ("Rievocazione storica/Palio", r"\bpalio|rievocazion|medioev|medieval|giostra|calcio storico|disfida|corteo storico|gioco del ponte"),
    ("Evento sportivo", r"maratona|\bcorsa\b|\btrail\b|trekking|camminata|cicloturis|ciclostoric|\bbike\b|torneo|\bgara\b|campionato|regata|triathlon|pedalata|podistic"),
    ("Sagra", r"\bsagr[ae]\b|\b(festa|fiera|mostra[- ]mercato)\b.*(" + _CIBO + ")"),
    ("Mercato", r"\bmercat|antiquari|\bantiqua\b|hobbismo|collezionismo|brocante"),
    ("Fiera", r"\bfiere?\b|\bsalone\b|\bexpo\b"),
    ("Evento gastronomico", r"cantin|degusta|\bvini\b|\bvino\b|enogastron|\bgusto\b|\bcena\b|\bpranzo\b|aperitivo|street food|assaggi|gastronom|" + _CIBO),
    ("Concerto", r"concert|sinfonic|orchestra|\bcoro\b|\bmusica\b|\bmusic\b|\bjazz\b|\bblues\b|\brock\b|recital|cantautor|\bband\b"),
    ("Festival", r"festival"),
    ("Spettacolo teatrale", r"teatr|\bprosa\b|commedia|spettacol|\bdanza\b|balletto|opera lirica|musical|cinema|cortometraggi|\bfilm\b|cabaret"),
    ("Mostra/Esposizione", r"\bmostr|esposizion|\bmuse[oi]\b|galleria|pinacoteca"),
    ("Serata/Discoteca", r"discotec|\bdj\b|\bparty\b|\bserata\b"),
    ("Festa paesana", r"\bfest[ae]\b|natale|presepi|befana|carnevale|halloween|capodanno"),
]
_REGOLE_COMPILATE = [(c, re.compile(r)) for c, r in REGOLE_CATEGORIA]

# <li><a href="/sagra/slug">Nome</a>, Comune (PR), dal 14 novembre 2026 al 27 dicembre 2026 — Natale, Olio
RE_VOCE = re.compile(r'<li><a href="/sagra/([^"]+)">(.*?)</a>([^<]*)</li>', re.S)
RE_RESTO = re.compile(
    r'^\s*,\s*(?P<comune>.+?)\s*\((?P<sigla>[A-Z]{2})\),\s*'
    r'(?:dal|il)\s+(?P<g1>\d{1,2})\s+(?P<m1>[a-z\u00e0-\u00ff]+)\s+(?P<a1>\d{4})'
    r'(?:\s+al\s+(?P<g2>\d{1,2})\s+(?P<m2>[a-z\u00e0-\u00ff]+)\s+(?P<a2>\d{4}))?'
    r'(?:\s*\u2014\s*(?P<tag>.+))?',
    re.S,
)
RE_LD = re.compile(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', re.S)


# ----------------------------------------------------------------------------- rete

S = requests.Session()
S.headers["User-Agent"] = UA
ROBOTS = RobotFileParser()
_ultimo = 0.0


def get(url, **kw):
    """GET educata: una richiesta ogni PAUSA secondi, user-agent riconoscibile."""
    global _ultimo
    attesa = PAUSA - (time.time() - _ultimo)
    if attesa > 0:
        time.sleep(attesa)
    try:
        r = S.get(url, timeout=30, **kw)
    finally:
        _ultimo = time.time()
    r.raise_for_status()
    return r


def carica_robots():
    try:
        testo = get(BASE + "/robots.txt").text
    except Exception as e:
        print(f"! robots.txt non leggibile ({e}): procedo con prudenza")
        ROBOTS.parse([])
        return
    ROBOTS.parse(testo.splitlines())


# ------------------------------------------------------------------------ parsing

def _pulisci_html(s):
    s = re.sub(r"<[^>]+>", "", s or "")
    s = s.replace("&amp;", "&").replace("&#39;", "'").replace("&quot;", '"').replace("&nbsp;", " ")
    return re.sub(r"\s+", " ", s).strip()


def data_da_testo(g, mese, anno):
    num = MESI_NUM.get((mese or "").lower())
    if not num:
        return None
    try:
        return date(int(anno), num, int(g))
    except ValueError:
        return None


def iso_da_jsonld(valore):
    """'2026-11-14' o '2026-11-14T10:00' -> date(2026, 11, 14)."""
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", str(valore or ""))
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def leggi_evento_jsonld(html):
    """Estrae il blocco schema.org/Event dalla scheda: date vere e coordinate."""
    for blocco in RE_LD.findall(html):
        try:
            dati = json.loads(blocco.strip())
        except Exception:
            continue
        candidati = dati if isinstance(dati, list) else [dati]
        for d in candidati:
            if not isinstance(d, dict) or d.get("@type") != "Event":
                continue
            luogo = d.get("location") or {}
            if isinstance(luogo, list):
                luogo = luogo[0] if luogo else {}
            geo = (luogo.get("geo") or {}) if isinstance(luogo, dict) else {}
            try:
                lat = float(geo.get("latitude"))
                lon = float(geo.get("longitude"))
            except (TypeError, ValueError):
                lat = lon = None
            return {
                "inizio": iso_da_jsonld(d.get("startDate")),
                "fine": iso_da_jsonld(d.get("endDate")),
                "lat": lat, "lon": lon,
            }
    return None


def categoria(testo):
    t = "".join(c for c in unicodedata.normalize("NFD", testo.lower())
                if unicodedata.category(c) != "Mn")
    for nome, regola in _REGOLE_COMPILATE:
        if regola.search(t):
            return nome
    return "Sagra"          # il catalogo e' di sagre: e' il ripiego naturale


def fmt_periodo(dal, al):
    if dal == al:
        return f"{dal.day} {MESI[dal.month - 1]} {dal.year}"
    if (dal.year, dal.month) == (al.year, al.month):
        return f"{dal.day}\u2013{al.day} {MESI[al.month - 1]} {al.year}"
    return f"{dal.day} {MESI[dal.month - 1]} \u2013 {al.day} {MESI[al.month - 1]} {al.year}"


def voci_elenco(html):
    """Tutte le voci della lista accessibile: (slug, nome, comune, sigla, inizio, fine, tag)."""
    out = []
    for slug, nome, resto in RE_VOCE.findall(html):
        m = RE_RESTO.match(resto)
        if not m:
            continue
        inizio = data_da_testo(m.group("g1"), m.group("m1"), m.group("a1"))
        if not inizio:
            continue
        fine = inizio
        if m.group("g2"):
            seconda = data_da_testo(m.group("g2"), m.group("m2"), m.group("a2"))
            if seconda and seconda >= inizio:
                fine = seconda
        out.append({
            "slug": slug.strip(),
            "nome": _pulisci_html(nome),
            "comune": _pulisci_html(m.group("comune")),
            "sigla": m.group("sigla").upper(),
            "inizio": inizio, "fine": fine,
            "tag": _pulisci_html(m.group("tag") or ""),
        })
    return out


# ---------------------------------------------------------------------------- main

def salva_json(path, dati):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(dati, f, ensure_ascii=False, indent=1, sort_keys=True)


def main():
    sys.stdout.reconfigure(line_buffering=True)
    t0 = time.time()
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="non scrive nessun file")
    args = ap.parse_args()
    oggi = date.today()

    carica_robots()
    if not ROBOTS.can_fetch(UA, LISTA):
        print(f"robots.txt vieta {LISTA}: non procedo.")
        return 1

    print(f"Leggo l'elenco Toscana da {LISTA}")
    try:
        html = get(LISTA).text
    except Exception as e:
        print(f"! elenco non leggibile: {e}")
        return 1

    voci = voci_elenco(html)
    print(f"Voci nell'elenco: {len(voci)}")
    if not voci:
        print("Nessuna voce riconosciuta: la pagina potrebbe essere cambiata. Non aggiorno nulla.")
        return 1
    # il regex pretende un ordine preciso dei campi: se la pagina contiene piu'
    # link alle schede di quelli riconosciuti, alcune voci stanno venendo scartate
    presenti = html.count('href="/sagra/')
    if presenti and len(voci) < presenti * MIN_RICONOSCIUTI:
        print(f"! riconosciute solo {len(voci)} voci su {presenti} link presenti nella pagina "
              f"(<{MIN_RICONOSCIUTI:.0%}): il formato potrebbe essere cambiato. Non aggiorno nulla.")
        return 1

    eventi, scartati_finiti, scartati_lunghi, scartati_provincia, senza_coord, visti = [], 0, 0, 0, 0, set()
    for v in voci:
        provincia = PROVINCE.get(v["sigla"])
        if not provincia:
            scartati_provincia += 1
            continue
        if v["fine"] < oggi:
            scartati_finiti += 1
            continue
        if (v["fine"] - v["inizio"]).days > MAX_GIORNI:
            scartati_lunghi += 1
            continue

        chiave = (v["nome"].lower(), v["inizio"].isoformat(), v["comune"].lower())
        if chiave in visti:
            continue
        visti.add(chiave)

        permalink = f"{BASE}/sagra/{v['slug']}"
        inizio, fine, lat, lon = v["inizio"], v["fine"], None, None
        try:
            dettaglio = leggi_evento_jsonld(get(permalink).text)
        except Exception as e:
            dettaglio = None
            print(f"  ! scheda non leggibile ({v['nome'][:40]}): {e}")
        if dettaglio:
            # la scheda e' la fonte piu' precisa: vince sull'elenco
            inizio = dettaglio["inizio"] or inizio
            fine = dettaglio["fine"] or fine
            lat, lon = dettaglio["lat"], dettaglio["lon"]
        if lat is None or lon is None:
            senza_coord += 1

        eventi.append({
            "id": f"is-{v['slug']}",
            "nome": v["nome"], "locandina": "", "categoria": categoria(v["nome"] + " " + v["tag"]),
            "descrizione": "",
            "provincia": provincia, "comune": v["comune"], "indirizzo": v["comune"],
            "riepilogoDate": fmt_periodo(inizio, fine),
            "dataSort": inizio.isoformat(), "dataFine": fine.isoformat(),
            "mapsUrl": (f"https://www.google.com/maps/search/?api=1&query={lat},{lon}"
                        if lat is not None else
                        "https://www.google.com/maps/search/?api=1&query="
                        + quote(v["comune"] + ", " + provincia)),
            "lat": lat, "lon": lon, "coordApprossimate": False,
            "instagram": "", "inEvidenza": False,
            "fonte": "ilsagrista",
            "url": permalink,                     # scheda originale: la citazione con link
            "dateDaVerificare": False,
            "telefono": "", "email": "", "sitoWeb": "",
        })

    eventi.sort(key=lambda e: (e["dataSort"], e["nome"]))
    print(f"Eventi pronti: {len(eventi)} | finiti: {scartati_finiti} | oltre {MAX_GIORNI} giorni: {scartati_lunghi} "
          f"| fuori provincia toscana: {scartati_provincia} | senza coordinate: {senza_coord}")
    for e in eventi[:8 if args.dry_run else 3]:
        print(f"  {e['riepilogoDate']:<22} {e['nome'][:44]} ({e['comune']}, {e['provincia']}) - {e['categoria']}")

    # se quasi nessuna scheda risponde, i pin sulla mappa spariscono: meglio saperlo
    if eventi and senza_coord > len(eventi) * (1 - MIN_CON_COORDINATE):
        print(f"! solo {len(eventi) - senza_coord} eventi su {len(eventi)} con coordinate: "
              f"le schede potrebbero non essere leggibili.")

    if args.dry_run:
        print("\n(dry-run: nessun file scritto)")
        return 0
    # paracadute: se la pagina cambia e non riconosciamo piu' niente, non svuotare il file
    if not eventi and os.path.exists(F_OUT):
        print("Nessun evento prodotto: lascio invariato il file esistente.")
        return 0
    salva_json(F_OUT, {
        "aggiornato": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "fonte": "Il Sagrista",
        "attribuzione": "Titolo, date e luogo: Il Sagrista (ilsagrista.it)",
        "eventi": eventi,
    })
    print(f"Salvato {F_OUT} ({int(time.time() - t0)}s totali)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
