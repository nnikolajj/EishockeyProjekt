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


def lade_spiele(verbindung):
    """Alle Saison-Tabellen (Name wie '2023/24') als ein DataFrame mit Spalte 'Saison'."""
    saisons = [zeile['tablename'] for zeile in verbindung.execute(
        "SELECT tablename FROM pg_tables "
        "WHERE schemaname = 'public' AND tablename ~ '^[0-9]{4}/[0-9]{2}$' ORDER BY tablename"
    )]
    if not saisons:
        raise RuntimeError("Keine Saison-Tabellen (z.B. '2023/24') in der Datenbank gefunden.")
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
