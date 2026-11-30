#!/usr/bin/env python3
"""
Cinetel Box Office daily scraper.

Scarica la pagina pubblica https://cinetel.it/homepage (box office giornaliero
del mercato cinematografico italiano), estrae la classifica e salva SOLO i
primi TOP_N film (di default 10, la "top ten") — gli eventuali film oltre la
decima posizione vengono scartati:

  - data/raw/<data-riferimento>.json   -> snapshot grezzo del giorno
  - data/cinetel_boxoffice.csv         -> storico cumulativo (append, senza duplicati)

Il sito è una single-page app che renderizza i dati via JavaScript, quindi
uso Playwright (browser headless reale) invece di una semplice richiesta HTTP.

La tabella reale (verificata su una run effettiva) ha, per ogni film, queste
colonne in quest'ordine: Pos., Titolo, Prima Programmazione, Nazione,
Distribuzione, Incasso (del giorno), Presenze (del giorno), Incasso al
<data> (cumulato dall'uscita in sala), Presenze al <data> (cumulato).
L'estrazione legge il testo della pagina riga per riga e riconosce un nuovo
film quando trova: numero di posizione, poi titolo, poi una data
gg/mm/aaaa (prima programmazione) oppure un trattino "-" quando Cinetel non
ha la data, poi un codice nazione in maiuscolo, ecc.
Questo è più robusto delle classi CSS (che framework come Angular possono
rigenerare) perché si basa sul formato e sull'ordine dei dati, che Cinetel
mantiene stabile.
"""

import csv
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from playwright.sync_api import sync_playwright

URL = "https://cinetel.it/homepage"
TOP_N = 10  # teniamo solo i primi 10 film in classifica (top ten), non l'intera lista
ROOT = Path(__file__).resolve().parent.parent
RAW_DIR = ROOT / "data" / "raw"
CSV_PATH = ROOT / "data" / "cinetel_boxoffice.csv"

FIELDS = [
    "data_riferimento",
    "pos",
    "titolo",
    "prima_programmazione",
    "nazione",
    "distribuzione",
    "incasso_eur",
    "presenze",
    "incasso_totale_eur",
    "presenze_totale",
    "scraped_at_utc",
]


def parse_euro(value: str) -> float:
    """'€ 885.276' (formato italiano, punto = migliaia) -> 885276.0"""
    cleaned = value.replace("€", "").strip()
    cleaned = cleaned.replace(".", "").replace(",", ".")
    try:
        return float(cleaned)
    except ValueError:
        return None


def parse_int_it(value: str):
    cleaned = value.replace(".", "").strip()
    try:
        return int(cleaned)
    except ValueError:
        return None


def extract_rows(page_text: str):
    """
    Il testo della pagina contiene una riga di intestazione seguita da
    blocchi ripetuti, uno per film, del tipo:

        1
        OCEANIA (MOANA)
        19/08/2026
        USA
        WALT DISNEY S.M.P. ITALIA
        € 885.276        <- (oppure prima le presenze: l'ordine delle colonne
        109.188             Incasso/Presenze puo' cambiare, vedi sotto)
        € 5.091.982
        650.830

    cioe': Pos., Titolo, Prima Programmazione (gg/mm/aaaa, oppure "-" se
    Cinetel non ha la data), Nazione, Distribuzione, e poi QUATTRO numeri.

    L'ORDINE dei quattro numeri non e' fisso: in origine era Incasso,
    Presenze, Incasso al <data>, Presenze al <data>; da fine novembre 2026
    Cinetel li mostra come Presenze, Incasso, Presenze al <data>, Incasso al
    <data>. Per non dipendere dall'ordine li riconosco dal simbolo: gli
    importi hanno il "€", le presenze no. In entrambi i layout il valore
    "del giorno" viene sempre prima di quello "dall'uscita in sala", quindi
    il primo importo e' l'incasso del giorno e il secondo l'incasso totale;
    la prima presenza e' quella del giorno e la seconda quella totale.
    """
    num = r"(€?[ \t]*[\d.,]+)"
    pattern = re.compile(
        r"^(\d+)\r?\n"                                      # pos
        r"(.+?)\r?\n"                                       # titolo
        r"(\d{2}/\d{2}/\d{4}|[-–—]|N\.?D\.?)\r?\n"          # prima programmazione ("-" se manca la data)
        r"([A-Za-z]{2,4})\r?\n"                             # nazione (codice)
        r"(.+?)\r?\n"                                       # distribuzione
        + num + r"\r?\n" + num + r"\r?\n" + num + r"\r?\n" + num + r"(?=\r?\n|$)",
        re.MULTILINE,
    )
    rows = []
    for m in pattern.finditer(page_text):
        pos, titolo, prima_progr, nazione, distribuzione = m.groups()[:5]
        valori = [v.strip() for v in m.groups()[5:]]
        importi = [v for v in valori if v.startswith("€")]
        presenze = [v for v in valori if not v.startswith("€")]
        if len(importi) != 2 or len(presenze) != 2:
            continue  # non sono 2 importi + 2 presenze: non e' una riga valida
        rows.append(
            {
                "pos": int(pos),
                "titolo": titolo.strip(),
                "prima_programmazione": prima_progr.strip(),
                "nazione": nazione.strip(),
                "distribuzione": distribuzione.strip(),
                "incasso_eur": parse_euro(importi[0]),
                "presenze": parse_int_it(presenze[0]),
                "incasso_totale_eur": parse_euro(importi[1]),
                "presenze_totale": parse_int_it(presenze[1]),
            }
        )
    return rows


def take_first_table(rows):
    """
    La pagina contiene più tabelle sovrapposte con la stessa identica
    struttura (verificato su una run reale: giornaliera, e altre con dati
    diversi — probabilmente settimanale/weekend/da inizio anno — tutte con
    posizioni che ripartono da 1). extract_rows() le cattura tutte insieme
    perché scansiona l'intero testo della pagina.

    Qui teniamo solo la PRIMA tabella: quella con le posizioni che si
    susseguono in ordine 1, 2, 3, ... senza interruzioni. Appena la
    sequenza si interrompe (tipicamente perché si ricomincia da 1, cioè
    inizia una tabella diversa), ci fermiamo. Questo è il modo più robusto
    per isolare la tabella "Box Office" giornaliera da tutto il resto.
    """
    first_table = []
    expected = 1
    for r in rows:
        if r["pos"] != expected:
            break
        first_table.append(r)
        expected += 1
    return first_table


def extract_reference_date(page_text: str):
    """Cerca 'Box Office al 23/08/2026' e ritorna '2026-08-23'."""
    m = re.search(r"Box Office al (\d{2})/(\d{2})/(\d{4})", page_text)
    if not m:
        return None
    dd, mm, yyyy = m.groups()
    return f"{yyyy}-{mm}-{dd}"


def fetch_page_text(tentativi: int = 3) -> str:
    """
    Apre la pagina e ritorna il testo visibile.

    NOTA: non uso wait_until="networkidle". Cinetel e' una pagina "in tempo
    reale" che continua a fare richieste in background, quindi la rete non
    diventa mai "idle" e il caricamento andava in timeout (visto su una run
    reale: Page.goto Timeout 60000ms). Basta aspettare il caricamento base
    (domcontentloaded) e poi che compaia la scritta "Box Office al", segno
    che la tabella e' stata disegnata. Se un tentativo fallisce (sito lento
    o irraggiungibile per un momento) riprovo, fino a `tentativi` volte.
    """
    ultimo_errore = None
    for n in range(1, tentativi + 1):
        try:
            with sync_playwright() as p:
                browser = p.chromium.launch()
                try:
                    page = browser.new_page()
                    page.goto(URL, wait_until="domcontentloaded", timeout=60000)
                    page.wait_for_selector("text=Box Office al", timeout=60000)
                    page.wait_for_timeout(3000)  # margine per il rendering completo delle righe
                    return page.inner_text("body")
                finally:
                    browser.close()
        except Exception as e:  # timeout, errori di rete, ecc.
            ultimo_errore = e
            print(f"Tentativo {n}/{tentativi} fallito: {e}", file=sys.stderr)
            if n < tentativi:
                time.sleep(20)
    raise ultimo_errore


def append_csv(rows, reference_date, scraped_at):
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    CSV_PATH.parent.mkdir(parents=True, exist_ok=True)

    existing_keys = set()
    file_exists = CSV_PATH.exists()
    if file_exists:
        with CSV_PATH.open("r", newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                existing_keys.add((row["data_riferimento"], row["pos"]))

    with CSV_PATH.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        if not file_exists:
            writer.writeheader()
        added = 0
        for r in rows:
            key = (reference_date, str(r["pos"]))
            if key in existing_keys:
                continue  # già salvato in un run precedente, evita duplicati
            writer.writerow(
                {
                    "data_riferimento": reference_date,
                    "pos": r["pos"],
                    "titolo": r["titolo"],
                    "prima_programmazione": r["prima_programmazione"],
                    "nazione": r["nazione"],
                    "distribuzione": r["distribuzione"],
                    "incasso_eur": r["incasso_eur"],
                    "presenze": r["presenze"],
                    "incasso_totale_eur": r["incasso_totale_eur"],
                    "presenze_totale": r["presenze_totale"],
                    "scraped_at_utc": scraped_at,
                }
            )
            added += 1
    return added


def validate_rows(rows):
    """
    Scarta righe con numeri impossibili, sintomo di un parsing andato storto
    (es. un cambio di struttura della pagina che disallinea i campi).

    Regola di buon senso: l'incasso/le presenze DI UN GIORNO non possono mai
    superare l'incasso/le presenze TOTALI dall'uscita in sala dello stesso
    film (il totale include anche quel giorno, quindi dev'essere sempre >=).
    Se capita, la riga viene scartata e segnalata su stderr invece di finire
    silenziosamente nel CSV.
    """
    valid = []
    for r in rows:
        incasso_tot = r.get("incasso_totale_eur")
        presenze_tot = r.get("presenze_totale")
        problemi = []
        if incasso_tot is not None and r["incasso_eur"] is not None and r["incasso_eur"] > incasso_tot:
            problemi.append(f"incasso giorno ({r['incasso_eur']}) > incasso totale ({incasso_tot})")
        if presenze_tot is not None and r["presenze"] is not None and r["presenze"] > presenze_tot:
            problemi.append(f"presenze giorno ({r['presenze']}) > presenze totali ({presenze_tot})")
        if problemi:
            print(
                f"ATTENZIONE: scarto la riga di '{r['titolo']}' (pos {r['pos']}) — dati incoerenti: "
                + "; ".join(problemi),
                file=sys.stderr,
            )
            continue
        valid.append(r)
    return valid


def main():
    scraped_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    text = fetch_page_text()

    reference_date = extract_reference_date(text)
    rows = extract_rows(text)
    rows = take_first_table(rows)  # scarta le tabelle successive (settimanale/weekend/YTD ecc.)
    rows = [r for r in rows if r["pos"] <= TOP_N]  # solo la top ten, non la lista completa
    rows = validate_rows(rows)  # scarta righe con numeri impossibili (parsing corrotto)

    if not reference_date or not rows:
        print("ERRORE: non sono riuscito a trovare dati nella pagina.", file=sys.stderr)
        print("--- primi 2000 caratteri del testo estratto (debug) ---", file=sys.stderr)
        print(text[:2000], file=sys.stderr)
        sys.exit(1)

    RAW_DIR.mkdir(parents=True, exist_ok=True)
    raw_path = RAW_DIR / f"{reference_date}.json"
    raw_path.write_text(
        json.dumps(
            {"data_riferimento": reference_date, "scraped_at_utc": scraped_at, "film": rows},
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    added = append_csv(rows, reference_date, scraped_at)

    print(f"Data di riferimento: {reference_date}")
    print(f"Film trovati: {len(rows)}")
    print(f"Nuove righe aggiunte al CSV: {added}")
    print(f"Snapshot salvato in: {raw_path}")


if __name__ == "__main__":
    main()
