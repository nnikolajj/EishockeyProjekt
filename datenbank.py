"""Laedt die Projektdaten aus der Supabase-Datenbank (Postgres), nur lesend.

Die Zugangsdaten stehen in der Umgebungsvariable SUPABASE_DB_URL oder in einer
lokalen .env-Datei (Vorlage: .env.example).
"""
import os

import pandas as pd
import psycopg
from dotenv import load_dotenv
from psycopg import sql
from psycopg.rows import dict_row

SPIEL_SPALTEN = ['Heimmannschaft', 'Auswärtsmannschaft', 'Heim Score', 'Auswärts Score']


def verbinde():
    load_dotenv()
    url = os.environ.get('SUPABASE_DB_URL')
    if not url:
        raise RuntimeError('SUPABASE_DB_URL fehlt. Bitte .env.example nach .env kopieren und ausfuellen.')
    verbindung = psycopg.connect(url, row_factory=dict_row, prepare_threshold=None)
    verbindung.read_only = True
    return verbindung


def lade_saisons(verbindung):
    """Namen aller Saison-Tabellen (z.B. '2023/24'), aufsteigend sortiert."""
    saisons = [zeile['tablename'] for zeile in verbindung.execute(
        "SELECT tablename FROM pg_tables "
        "WHERE schemaname = 'public' AND tablename ~ '^[0-9]{4}/[0-9]{2}$' ORDER BY tablename"
    )]
    if not saisons:
        raise RuntimeError("Keine Saison-Tabellen (z.B. '2023/24') in der Datenbank gefunden.")
    return saisons


def lade_spiele(verbindung):
    """Alle Saison-Tabellen (Name wie '2023/24') als ein DataFrame mit Spalte 'Saison'."""
    saisons = lade_saisons(verbindung)
    spalten = sql.SQL(', ').join(map(sql.Identifier, SPIEL_SPALTEN))
    tabellen = []
    for saison in saisons:
        zeilen = verbindung.execute(
            sql.SQL('SELECT {} FROM {}').format(spalten, sql.Identifier('public', saison))
        ).fetchall()
        if not zeilen:
            raise RuntimeError(f"Saison-Tabelle '{saison}' ist leer.")
        tabellen.append(pd.DataFrame(zeilen, columns=SPIEL_SPALTEN).assign(Saison=saison))
    return pd.concat(tabellen, ignore_index=True)


def lade_koordinaten(verbindung):
    """{team: {'lat', 'lon', 'name', 'stadt', 'osm_typ'}}"""
    zeilen = verbindung.execute(
        'SELECT team, lat, lon, name, stadt, osm_typ FROM public.photon_coordinates'
    )
    return {zeile.pop('team'): zeile for zeile in zeilen}


def lade_routen_sekunden(verbindung):
    """{start_team: {ziel_team: Fahrzeit in Sekunden}}"""
    # Der Tabellenname ist in der Datenbank so geschrieben ("tarvle").
    zeilen = verbindung.execute('SELECT * FROM public.osrm_tarvle_time')
    return {
        zeile['team']: {ziel: dauer for ziel, dauer in zeile.items() if ziel not in ('team', 'id')}
        for zeile in zeilen
    }


# --- SQL-Auswertungen: JOINs und Aggregationen laufen direkt in PostgreSQL ---

# Macht aus der breiten Fahrzeiten-Matrix (eine Spalte pro Zielteam) Zeilen
# (start, ziel, minuten), damit sie sich mit den Spielen joinen laesst.
FAHRZEITEN_CTE = """
fahrzeiten AS (
    SELECT o.team AS start, z.ziel, z.sekunden::float8 / 60 AS minuten
    FROM public.osrm_tarvle_time AS o
    CROSS JOIN LATERAL jsonb_each_text(to_jsonb(o) - 'team' - 'id') AS z(ziel, sekunden)
)"""

# Auswaertsbilanz pro Team: Spiele + Fahrzeiten + Hallenstandort.
SQL_AUSWAERTSBILANZ = """
SELECT s.auswaerts AS team,
       k.stadt,
       COUNT(*) AS spiele,
       ROUND(AVG(f.minuten)::numeric, 1)::float8 AS fahrzeit_min,
       ROUND(AVG(s.auswaerts_tore), 2)::float8 AS tore_pro_spiel,
       ROUND(100 * AVG((s.auswaerts_tore > s.heim_tore)::int), 1)::float8 AS siegquote_prozent
FROM spiele AS s
JOIN fahrzeiten AS f ON f.start = s.auswaerts AND f.ziel = s.heim
JOIN public.photon_coordinates AS k ON k.team = s.auswaerts
GROUP BY s.auswaerts, k.stadt
ORDER BY siegquote_prozent DESC
"""

# Auswaertssiegquote pro Fahrzeit-Kategorie.
SQL_FAHRZEIT_KATEGORIEN = """
SELECT CASE WHEN f.minuten <= 60 THEN '< 1h'
            WHEN f.minuten <= 120 THEN '1-2h'
            WHEN f.minuten <= 180 THEN '2-3h'
            ELSE '> 3h' END AS kategorie,
       COUNT(*) AS spiele,
       SUM((s.auswaerts_tore > s.heim_tore)::int) AS auswaertssiege,
       ROUND(100 * AVG((s.auswaerts_tore > s.heim_tore)::int), 1)::float8 AS siegquote_prozent
FROM spiele AS s
JOIN fahrzeiten AS f ON f.start = s.auswaerts AND f.ziel = s.heim
GROUP BY kategorie
ORDER BY MIN(f.minuten)
"""

# Pro Team: Quote bei kurzer (bis 2h) und langer Anreise (ueber 2h) im Vergleich.
# HAVING schliesst Teams mit weniger als 20 Spielen in einer der Gruppen aus.
SQL_KURZ_GEGEN_LANG = """
SELECT s.auswaerts AS team,
       COUNT(*) FILTER (WHERE f.minuten <= 120) AS spiele_kurz,
       COUNT(*) FILTER (WHERE f.minuten > 120) AS spiele_lang,
       ROUND(100 * AVG((s.auswaerts_tore > s.heim_tore)::int)
             FILTER (WHERE f.minuten <= 120), 1)::float8 AS quote_kurz,
       ROUND(100 * AVG((s.auswaerts_tore > s.heim_tore)::int)
             FILTER (WHERE f.minuten > 120), 1)::float8 AS quote_lang
FROM spiele AS s
JOIN fahrzeiten AS f ON f.start = s.auswaerts AND f.ziel = s.heim
GROUP BY s.auswaerts
HAVING COUNT(*) FILTER (WHERE f.minuten <= 120) >= 20
   AND COUNT(*) FILTER (WHERE f.minuten > 120) >= 20
ORDER BY s.auswaerts
"""


def sql_auswertung(verbindung, abfrage):
    """Fuehrt eine der SQL_-Abfragen aus. Stellt 'spiele' (alle Saisons) und 'fahrzeiten' bereit."""
    spiele = sql.SQL(' UNION ALL ').join(
        sql.SQL(
            'SELECT {} AS saison, "Heimmannschaft" AS heim, "Auswärtsmannschaft" AS auswaerts, '
            '"Heim Score" AS heim_tore, "Auswärts Score" AS auswaerts_tore FROM {}'
        ).format(sql.Literal(saison), sql.Identifier('public', saison))
        for saison in lade_saisons(verbindung)
    )
    anweisung = sql.SQL('WITH spiele AS ({}), {} {}').format(
        spiele, sql.SQL(FAHRZEITEN_CTE), sql.SQL(abfrage)
    )
    return pd.DataFrame(verbindung.execute(anweisung).fetchall())
