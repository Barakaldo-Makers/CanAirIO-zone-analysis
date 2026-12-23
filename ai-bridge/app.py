# SPDX-License-Identifier: GPL-3.0-or-later
#
# CanAirIO-zone-analysis — statistical analysis engine for CanAirIO air-quality zones
# Copyright (C) 2026 Barakaldo Makers
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""
ai-bridge v2 — Análisis riguroso de calidad del aire CanAirIO por zona (geo3)
==============================================================================
Flujo por zona:
  InfluxDB (agregado por hora) -> limpieza (rangos físicos + outliers MAD +
  interpolación limitada) -> estadística (Mann-Kendall/Theil-Sen, correlaciones
  Spearman, IC de la media) -> clima Open-Meteo (viento, lluvia, T) ->
  LLM (Ollama) redacta avisos/tendencia/predicción en JSON.

Diseño para 8 GB RAM:
  - Solo numpy + scipy (sin pandas/statsmodels): series pequeñas ya agregadas.
  - InfluxDB hace la agregación pesada (GROUP BY time(1h)).
  - El LLM recibe estadística calculada, no datos crudos (prompts cortos).

Endpoints:
  GET /health                  estado del servicio
  GET /zones                   zonas geo3 activas con nº de puntos recientes
  GET /stats/<geo3>?hours=48   estadística pura de una zona (sin LLM)
  GET /weather/<geo3>          clima actual+forecast de la zona
  GET /analysis/<geo3>?hours=48  análisis completo de una zona (con LLM)
  GET /analysis/all?hours=48   análisis de las N zonas más activas (con LLM)
"""
import os
import json
import copy
import math
import re
import time
import datetime as _dt
import logging
import threading
import contextlib
import functools
import hmac
import collections
import urllib.parse
import requests
import numpy as np
from scipy import stats as sps
from flask import Flask, jsonify, request
from influxdb import InfluxDBClient
from apscheduler.schedulers.background import BackgroundScheduler
import publisher
import euskadi
import openaq
import eea
import geoscf
import acustica
import narrador

app = Flask(__name__)

# ── Acciones que cuestan o publican: token de administración ────────────────
# El puerto 5000 no tiene autenticación. Las rutas que lanzan trabajo caro o
# publican (refresco de la NASA, ciclo, publicación) piden la cabecera
# X-Admin-Token con el valor de ADMIN_TOKEN (en .env, nunca en el repo).
# - ?refrescar=1 de /aerosoles-debug: cerrado si no hay token (es nuevo).
# - /run-cycle, /publish, /telegram/test y /summary/daily: si hay token, lo
#   exigen; si no, siguen abiertos como hasta ahora (se avisa al arrancar)
#   para no romper el uso actual.
# - Diagnósticos que llaman a fuentes externas o leen mucho (1.10.4):
#   /geoscf-debug (NASA), /eea-debug, /openaq-debug (gasta la cuota de la
#   clave), /euskadi-debug, /punto-debug, /lag-scan y /official-sources.
#   Mismo criterio: si hay token, lo exigen.
# Además, ?hours= de cualquier ruta se acota a [1, API_MAX_HOURS] (720 h =
# 30 días por defecto): una sola petición no puede pedir años de datos.
# "CHANGE_ME" (el de .env.example) cuenta como no definido.
ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "").strip()


def _admin_activo():
    return bool(ADMIN_TOKEN) and ADMIN_TOKEN != "CHANGE_ME"


def _admin_ok():
    if not _admin_activo():
        return False
    dado = request.headers.get("X-Admin-Token", "")
    return hmac.compare_digest(dado.encode("utf-8"), ADMIN_TOKEN.encode("utf-8"))


def _admin_denegado(que):
    motivo = ("falta la cabecera X-Admin-Token o no coincide"
              if _admin_activo() else
              "desactivado: define ADMIN_TOKEN en .env y pásalo en la "
              "cabecera X-Admin-Token")
    return jsonify({"error": "%s: %s" % (que, motivo)}), 403




def _protegida(que):
    """Decorador: si hay ADMIN_TOKEN, la ruta lo exige (X-Admin-Token)."""
    def deco(f):
        @functools.wraps(f)
        def envuelta(*a, **k):
            if _admin_activo() and not _admin_ok():
                return _admin_denegado(que)
            return f(*a, **k)
        return envuelta
    return deco


API_MAX_HOURS = int(os.getenv("API_MAX_HOURS", "720"))


def _horas_arg(defecto):
    """?hours= acotado a [1, API_MAX_HOURS]; si no es un número, el defecto."""
    crudo = request.args.get("hours")
    try:
        h = int(crudo) if crudo is not None else int(defecto)
    except (TypeError, ValueError):
        h = int(defecto)
    return max(1, min(h, API_MAX_HOURS))


logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("ai-bridge")

# ── Configuración ────────────────────────────────────────────────────────────
INFLUX_HOST = os.getenv("INFLUXDB_HOST", "influxdb")
INFLUX_PORT = int(os.getenv("INFLUXDB_PORT", "8086"))
INFLUX_USER = os.getenv("INFLUXDB_USER", "admin")
INFLUX_PASS = os.getenv("INFLUXDB_PASSWORD", "")
INFLUX_DB   = os.getenv("INFLUXDB_DB", "canairio")
MEASUREMENT = os.getenv("MEASUREMENT", "fixed_stations_01")

OLLAMA_URL   = os.getenv("OLLAMA_URL", "http://ollama:11434")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "phi4-mini")
OLLAMA_TIMEOUT = int(os.getenv("OLLAMA_TIMEOUT", "600"))
OLLAMA_NUM_PREDICT = int(os.getenv("OLLAMA_NUM_PREDICT", "350"))
# Modo de redaccion del informe:
#   "rules" = sin LLM, resumen determinista (recomendado en CPU antigua)
#   "llm"   = solo LLM
#   "auto"  = intenta LLM y si falla cae a reglas
ANALYSIS_MODE = os.getenv("ANALYSIS_MODE", "auto").lower()

# Historico de analisis: base de datos InfluxDB SEPARADA de canairio
# (sobrevive a reimportaciones/drops de la base de datos de datos crudos).
ANALYSIS_DB = os.getenv("ANALYSIS_DB", "analysis")
ANALYSIS_MEAS = os.getenv("ANALYSIS_MEAS", "zone_analysis")
# Ventana para considerar una estación "activa" en el listado de sensores web.
SENSORS_ACTIVE_HOURS = int(os.getenv("SENSORS_ACTIVE_HOURS", "48"))
SENSORS_MAX = int(os.getenv("SENSORS_MAX", "2000"))
# horas de ventana para el análisis por sensor en la publicación web
PUBLISH_HOURS = int(os.getenv("PUBLISH_HOURS", "48"))

# Telegram (opcional): si faltan token o chat_id, simplemente no se envia.
# CHAT_ID puede ser un usuario (positivo) o un grupo (negativo, p.ej. -100...).
# THREAD_ID (opcional): id del tema/topic dentro de un grupo con temas.
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
TELEGRAM_THREAD_ID = os.getenv("TELEGRAM_THREAD_ID", "")
DAILY_SUMMARY_HOUR = int(os.getenv("DAILY_SUMMARY_HOUR", "8"))  # hora local

ANALYSIS_INTERVAL = int(os.getenv("ANALYSIS_INTERVAL", "1800"))   # s (30 min)
# Minutos de cada hora a los que corre el ciclo (sintaxis cron: "5,35",
# "*/30"...). Por defecto :05 y :35, cinco minutos después de que
# canairio-sync importe los datos de los nodos (:00 y :30). Vacío: lo de
# antes, cada ANALYSIS_INTERVAL segundos contados desde el arranque, con lo
# que la hora del ciclo dependía de cuándo se reiniciaba el contenedor.
ANALYSIS_MINUTES  = os.getenv("ANALYSIS_MINUTES", "5,35").strip()
# Al arrancar se lanza un ciclo enseguida solo si el siguiente programado
# queda a más de esto: así nunca coinciden dos (el más largo medido, 193 s).
ARRANQUE_MARGEN_S = 600
MAX_ZONES         = int(os.getenv("MAX_ZONES", "0"))    # 0 = sin límite (tiers)
DEFAULT_HOURS     = int(os.getenv("DEFAULT_HOURS", "48"))
ACTIVE_WINDOW_H   = int(os.getenv("ACTIVE_WINDOW_H", "24"))  # ventana para "zona activa"

# ── Estratificación de zonas por actividad (P2.4) ────────────────────────────
# Permite analizar todas las zonas del mundo sin saturar la CPU:
# cada tier determina con qué frecuencia se analiza y qué análisis se hace.
TIER1_HOURS = int(os.getenv("TIER1_HOURS", "2"))     # activa: análisis completo
TIER2_HOURS = int(os.getenv("TIER2_HOURS", "24"))    # reciente: análisis completo
TIER3_HOURS = int(os.getenv("TIER3_HOURS", "168"))   # dormida: solo estadística
# >TIER3_HOURS: histórica: se calcula una vez al día, sin meteo ni rosa
TIER3_NO_WEATHER = os.getenv("TIER3_NO_WEATHER", "1") == "1"
MAX_GAP_HOURS     = float(os.getenv("MAX_GAP_HOURS", "2"))
MAD_FACTOR        = float(os.getenv("MAD_FACTOR", "5.0"))

# ── ESOD-WH: ventana deslizante + repositorio histórico ──────────────────────
# Allka, X. (UPC, 2025), "Enhancing Data Quality in IoT Monitoring Sensor
# Networks", cap. 6. El filtrado con SOLO la ventana actual (ESOD-W) marca como
# atípico un punto que es extremo en esa ventana aunque sea perfectamente normal
# en la distribución histórica. Consecuencia medida aquí: con la mediana real de
# la zona ezt (5,4 µg/m³) el MAD pone el techo en ~13,5 µg/m³, por debajo del
# umbral de episodio de PM2.5 (25) y muy por debajo del crítico (75). Es decir,
# clean_series borraba TODOS los episodios de PM antes de que detect_episodes()
# y detect_alerts() los vieran. Nunca pudieron dispararse.
#
# ESOD-WH añade un segundo repositorio (el histórico) y solo descarta el punto
# si es atípico en AMBOS. Aquí se implementan dos rescates:
#   fH  - el valor cabe en la distribución histórica de su hora del día.
#   run - el valor forma parte de una excursión sostenida (>= ESOD_RUN_H horas
#         seguidas). Un fallo puntual de lectura no dura horas; un episodio sí.
# El rescate por racha funciona desde el primer ciclo; el histórico necesita
# acumular datos, así que al principio trabaja solo el primero.
ESOD_ENABLE       = os.getenv("ESOD_ENABLE", "1") not in ("0", "false", "no")
ESOD_RUN_H        = int(os.getenv("ESOD_RUN_H", "2"))        # horas seguidas
ESOD_STUCK_H      = int(os.getenv("ESOD_STUCK_H", "6"))      # clavado = avería
ESOD_HIST_DAYS    = int(os.getenv("ESOD_HIST_DAYS", "90"))   # ventana histórica
ESOD_HIST_MIN_N   = int(os.getenv("ESOD_HIST_MIN_N", "14"))  # muestras/hora mín.
ESOD_HIST_K       = float(os.getenv("ESOD_HIST_K", "1.5"))   # margen sobre p99
ESOD_HIST_WRITE_H = int(os.getenv("ESOD_HIST_WRITE_H", "48"))  # horas a grabar

# ── W-UDDR: detección de deriva sobre el historial de factores ───────────────
# Allka, X. (UPC, 2025), cap. 4. La tesis declara deriva cuando α muestras de
# una ventana W superan un umbral, en vez de reaccionar a una sola muestra. Su
# recalibración exige re-coubicar el sensor junto a una cabina; aquí eso no hace
# falta, porque la referencia oficial llega por API y el factor se recalcula en
# cada ciclo. Lo que faltaba era la señal de "esto ha cambiado": escribíamos
# pm_factor_history en dos sitios y NO LO LEÍA NADIE. Teníamos el registro de la
# deriva y ningún detector.
#
# Se agrega por día (no por ciclo) porque el envejecimiento de un sensor pasa en
# semanas: con ciclos de 30 min, una ventana de 6 muestras serían 3 horas y no
# diría nada. La banda se calcula sobre el historial ANTERIOR a la ventana
# reciente, con un suelo relativo: si el factor lleva doce días clavado, el MAD
# es 0 y sin suelo cualquier variación sería "deriva".
DRIFT_ENABLE       = os.getenv("DRIFT_ENABLE", "1") not in ("0", "false", "no")
DRIFT_W            = int(os.getenv("DRIFT_W", "6"))          # días recientes
DRIFT_ALPHA        = int(os.getenv("DRIFT_ALPHA", "4"))      # cuántos fuera (α)
DRIFT_MIN_DAYS     = int(os.getenv("DRIFT_MIN_DAYS", "12"))  # historial mínimo
DRIFT_K            = float(os.getenv("DRIFT_K", "3.0"))      # anchura en sigmas
DRIFT_BAND_MIN_PCT = float(os.getenv("DRIFT_BAND_MIN_PCT", "10"))
DRIFT_HIST_DAYS    = int(os.getenv("DRIFT_HIST_DAYS", "120"))
# Cobertura minima (horas emparejadas) para que un dia cuente. A 0 no filtra:
# no se activa hasta que el propio detector demuestre que el ruido del factor
# se concentra en los dias de poca cobertura. Ese contraste lo publica en
# 'cobertura' de cada metrica, con el rho de Spearman entre horas emparejadas
# y desviacion respecto a la base.
DRIFT_MIN_PAIRS    = int(os.getenv("DRIFT_MIN_PAIRS", "0"))
# Dias minimos para que el contraste de cobertura emita veredicto. Medido por
# simulacion con el ruido real: a 28 dias acierta el 62 % de las veces, a 40 el
# 82 % y a 60 el 92 %, con 1-3 % de falsos positivos. Por debajo de 40 se
# publica el rho pero NO un veredicto, porque un 'no ayudaria' sin potencia es
# indistinguible de un 'no hay datos'.
DRIFT_COB_MIN_DIAS = int(os.getenv("DRIFT_COB_MIN_DIAS", "40"))

# ── Repositorio de referencia oficial (requisito previo de TPB-D) ────────────
# Allka, X. (UPC, 2025), cap. 3: TPB-D construye un subespacio con los perfiles
# DIARIOS de cabinas y proyecta sobre él el día del sensor. El §3.2.4 demuestra
# que NO necesita instrumento co-ubicado —basta con estaciones cercanas—, que es
# exactamente nuestro caso (O3 MOX: RMSE 15,24 -> 13,1; R² 0,57 -> 0,68).
# Lo que sí necesita es historial: el umbral de κ de Gavish-Donoho usa β = D/M
# con D = 24 h, así que hacen falta M >= 24 días y en la práctica 40-60. Pedimos
# 168 h de cabina en cada ciclo y las tirábamos. Esto las guarda. TPB-D no se
# implementa aquí: se podrá valorar cuando /ref-history diga que hay historial.
REF_HIST_ENABLE = os.getenv("REF_HIST_ENABLE", "1") not in ("0", "false", "no")
REF_HIST_DAYS   = int(os.getenv("REF_HIST_DAYS", "180"))

# P1.1: Historical Forecast API (inicializada con observaciones reales, más
# precisa que el pronóstico simple). Cobertura global, sin API key.
OPEN_METEO_URL      = "https://api.open-meteo.com/v1/forecast"
OPEN_METEO_HIST_URL = os.getenv(
    "OPEN_METEO_HIST_URL",
    "https://historical-forecast-api.open-meteo.com/v1/forecast")
OPEN_METEO_AQ_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"
WEATHER_CACHE_TTL = int(os.getenv("WEATHER_CACHE_TTL", "1800"))  # s
# Comparacion con referencia regional CAMS (Copernicus, satelite+estaciones).
SATCOMP_ENABLED = os.getenv("SATCOMP_ENABLED", "1") == "1"
SATCOMP_CACHE_TTL = int(os.getenv("SATCOMP_CACHE_TTL", "3600"))

# Campos del schema CanAirIO fixed_stations_01 que analizamos.
# Los gases llegan en ppm del sensor y se CONVIERTEN a µg/m³ (CO a mg/m³)
# usando la T y P medidas por la propia estacion. Rangos en unidad final.
METRICS = {
    "pm25": {"label": "PM2.5 (µg/m³)", "range": (0, 500)},
    "pm10": {"label": "PM10 (µg/m³)",  "range": (0, 1000)},
    "pm1":  {"label": "PM1 (µg/m³)",   "range": (0, 500)},
    # PM4: el SPS30 lo mide; es la fracción grasa fina y permite diagnosticar
    # por qué PM10 colapsa sobre PM2.5 (issue #17).
    "pm4":  {"label": "PM4 (µg/m³)",    "range": (0, 1000)},
    "co2":  {"label": "CO2 (ppm)",     "range": (300, 5000)},
    "co":   {"label": "CO (mg/m³)",    "range": (0, 120)},
    # SO2: contaminante obligatorio de la Directiva 2008/50/CE y del RD 102/2011,
    # y la red vasca lo mide. Faltaba por completo del modelo (issue #10).
    "so2":  {"label": "SO2 (µg/m³)",   "range": (0, 500)},
    "no2":  {"label": "NO2 (µg/m³)",   "range": (0, 1000)},
    "o3":   {"label": "O3 (µg/m³)",    "range": (0, 500)},
    "nh3":  {"label": "NH3 (µg/m³)",   "range": (0, 400)},
    "tmp":  {"label": "Temperatura (°C)", "range": (-40, 60)},
    "hum":  {"label": "Humedad (%)",   "range": (0, 100)},
    "prs":  {"label": "Presión (hPa)", "range": (800, 1100)},
    "db":   {"label": "Ruido (dB)",    "range": (0, 140)},
}

# ── Textos en inglés para la web (1.11.0) ───────────────────────────────────
# La web tiene botón ES/EN. Cada frase que el motor publica en state.json
# lleva al lado su versión inglesa en un campo «<campo>_en»; si falta (un
# state.json anterior, o el informe del LLM), la web cae al español. Las
# frases se redactan aquí, en el motor, con los mismos números: la web no
# traduce frases del motor. Telegram y los registros siguen en español.
_LABEL_EN = {"tmp": "Temperature (°C)", "hum": "Humidity (%)",
             "prs": "Pressure (hPa)", "db": "Noise (dB)"}
for _m, _en in _LABEL_EN.items():
    METRICS[_m]["label_en"] = _en


def _etq(m, en=False):
    """Etiqueta de la métrica (con unidades) en español o en inglés."""
    info = METRICS.get(m, {})
    if en:
        return info.get("label_en") or info.get("label", m)
    return info.get("label", m)


_TENDENCIA_EN = {"creciente": "increasing", "decreciente": "decreasing",
                 "estable": "stable"}
_NIVEL_EN = {"warning": "warning", "critical": "critical"}


def rumbo_en(txt):
    """Rumbo de la rosa de 16 en inglés: la O (oeste) pasa a W."""
    return txt.translate(str.maketrans("O", "W")) if txt else txt

# Masas molares (g/mol) de los gases que el sensor reporta en ppm.
# factor_unidad: 1000 -> µg/m³ ; 1 -> mg/m³ (para CO).
GAS_CONVERSION = {
    "no2": {"molar_mass": 46.01, "to": "µg/m³", "factor": 1000.0},
    "o3":  {"molar_mass": 48.00, "to": "µg/m³", "factor": 1000.0},
    "nh3": {"molar_mass": 17.03, "to": "µg/m³", "factor": 1000.0},
    "co":  {"molar_mass": 28.01, "to": "mg/m³", "factor": 1.0},
}

# Umbrales de aviso en la UNIDAD FINAL (gases ya convertidos).
# no2/o3/nh3 en µg/m³; co en mg/m³ (OMS 8h ≈ 10 mg/m³).
THRESHOLDS = {
    "pm25": {"warn": 25,   "critical": 75},
    "pm10": {"warn": 50,   "critical": 150},
    "co2":  {"warn": 1000, "critical": 2000},
    "co":   {"warn": 10,   "critical": 35},
    "so2":  {"warn": 125,  "critical": 350},
    "no2":  {"warn": 40,   "critical": 200},
    "nh3":  {"warn": 25,   "critical": 50},
    "o3":   {"warn": 100,  "critical": 180},
    "tmp":  {"warn": 35,   "critical": 40},
    "hum":  {"warn": 80,   "critical": 95},
    "db":   {"warn": 65,   "critical": 85},
}

# ── Geohash -> lat/lon (decodificador mínimo, sin dependencias) ─────────────
_GH32 = "0123456789bcdefghjkmnpqrstuvwxyz"

def geohash_center(gh):
    """Devuelve (lat, lon) del centro de la celda geohash (case-insensitive)."""
    lat_lo, lat_hi = -90.0, 90.0
    lon_lo, lon_hi = -180.0, 180.0
    even = True
    for ch in gh.lower():
        idx = _GH32.find(ch)
        if idx < 0:
            raise ValueError(f"geohash inválido: {gh!r}")
        for bit in (16, 8, 4, 2, 1):
            if even:
                mid = (lon_lo + lon_hi) / 2
                if idx & bit: lon_lo = mid
                else:         lon_hi = mid
            else:
                mid = (lat_lo + lat_hi) / 2
                if idx & bit: lat_lo = mid
                else:         lat_hi = mid
            even = not even
    return (lat_lo + lat_hi) / 2, (lon_lo + lon_hi) / 2

# ── Métricas de ejecución (1.8.0) ────────────────────────────────────────────
# Para medir antes de optimizar: cada ejecución (ciclo programado, resumen
# diario, publicación o ciclo manual) acumula tiempos y consultas y los
# escribe en UNA línea de log al terminar, con el prefijo "[métricas]".
# Los contadores son locales al hilo: lo que hace una petición manual no se
# mezcla con el ciclo que corre a la vez, y fuera de esas ejecuciones (los
# endpoints de consulta) no se cuenta nada. No cambia ningún resultado.
#   influx   consultas y escrituras a InfluxDB, por categoría
#   externos peticiones HTTP a cualquier otro sitio (Open-Meteo, CAMS, ...)
#   git/json fases de publisher
#   resto    lo demás: cálculo local
_metr = threading.local()
_ciclos_omitidos = {"n": 0}


def _metr_suma(grupo, clave, n=1):
    d = getattr(_metr, "d", None)
    if d is not None:
        d[grupo][clave] += n


@contextlib.contextmanager
def _metricas(nombre):
    """Abre la contabilidad de una ejecución y la vuelca al terminar, también
    si falla. Si ya hay una abierta en este hilo (publish_site dentro del
    ciclo), no abre otra: devuelve la misma."""
    d = getattr(_metr, "d", None)
    if d is not None:
        yield d
        return
    d = {"nombre": nombre, "consultas": collections.Counter(),
         "escrituras": collections.Counter(), "clientes": collections.Counter(),
         "externos": collections.Counter(), "incidencias": collections.Counter(),
         "fases": collections.defaultdict(float), "n": collections.Counter()}
    _metr.d = d
    t0 = time.perf_counter()
    try:
        yield d
    finally:
        _metr.d = None
        try:
            log.info(_metricas_linea(d, time.perf_counter() - t0))
        except Exception as e:                      # la medida nunca tumba nada
            log.warning("[métricas] no se pudo resumir %s: %s", nombre, e)


@contextlib.contextmanager
def _fase(nombre):
    """Suma el tiempo de un bloque a la fase 'nombre' de la ejecución abierta."""
    d = getattr(_metr, "d", None)
    t = time.perf_counter()
    try:
        yield
    finally:
        if d is not None:
            d["fases"][nombre] += time.perf_counter() - t
            d["n"][nombre] += 1


def _metricas_linea(d, total):
    f, c = d["fases"], d["consultas"]
    medido = f["influx"] + f["externos"] + f["git"] + f["json"]
    cats = ", ".join(f"{k} {v}" for k, v in c.most_common())
    linea = (f"[métricas] {d['nombre']}: {total:.1f} s"
             f" | influx {f['influx']:.1f} s, {sum(c.values())} consultas"
             f" ({cats or 'ninguna'}), {d['clientes']['creados']} clientes,"
             f" {d['escrituras']['llamadas']} escrituras"
             f" ({d['escrituras']['puntos']} puntos"
             + (f", {d['escrituras']['puntos_sin_cambios']} sin cambios"
                if d['escrituras']['puntos_sin_cambios'] else "")
             + (f"; {d['escrituras']['omitidas_fuera_del_ciclo']} fuera del ciclo"
                if d['escrituras']['omitidas_fuera_del_ciclo'] else "")
             + ")"
             f" | externos {f['externos']:.1f} s, {d['externos']['peticiones']} peticiones"
             f" | git {f['git']:.1f} s | json {f['json']:.1f} s"
             f" | resto {max(0.0, total - medido):.1f} s")
    if d["n"]["validacion"]:
        linea += (f" | validaciones cruzadas {d['n']['validacion']}"
                  f" ({f['validacion']:.1f} s)")
    for k in ("zonas", "publicacion"):
        if d["n"][k]:
            linea += f" | {k} {f[k]:.1f} s"
    if d["n"]["stats_reutilizadas"]:
        linea += (f" | estadísticas de zona reutilizadas al publicar "
                  f"{d['n']['stats_reutilizadas']}")
    if d["incidencias"]:
        linea += " | incidencias: " + ", ".join(
            f"{k} {v}" for k, v in sorted(d["incidencias"].items()))
    linea += f" | ciclos omitidos desde el arranque {_ciclos_omitidos['n']}"
    return linea


def _categoria_consulta(q, bd):
    ql = q.lower()
    if "show databases" in ql:
        return "show_databases"
    if bd == ANALYSIS_DB:
        return "bd_analisis"
    if 'last("geo")' in ql:
        return "posicion"
    if 'last("name_1")' in ql:
        return "nombres"
    if 'group by time(1h), "mac"' in ql:
        return "series_sensor"
    if "group by time(" in ql:
        return "series"
    if "last(" in ql:
        return "ultimas"
    return "otras"


class _ClienteContado(InfluxDBClient):
    """InfluxDBClient que apunta consultas, escrituras y tiempo en las
    métricas de la ejecución abierta. Sin ejecución abierta, es el normal."""

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        _metr_suma("clientes", "creados")

    def query(self, query, *a, **k):
        _metr_suma("consultas", _categoria_consulta(str(query), self._database))
        with _fase("influx"):
            return super().query(query, *a, **k)

    def write_points(self, points, *a, **k):
        _metr_suma("escrituras", "llamadas")
        try:
            _metr_suma("escrituras", "puntos", len(points))
        except TypeError:
            pass
        with _fase("influx"):
            return super().write_points(points, *a, **k)


# ── Quién escribe (1.9.0) ───────────────────────────────────────────────────
# zone_statistics() calcula y además escribía historia científica (histórico
# ESOD, factores de PM, referencia oficial) y el estado de las alertas, la
# llamara quien la llamara: el ciclo, la publicación y nueve endpoints de
# consulta (/stats, /analysis, /compare, /narrativa...). Una consulta a mano
# cambiaba la histéresis de las alertas y añadía puntos al historial de
# factores. Ahora esas escrituras pasan por _persistir(): dentro del ciclo de
# análisis (el programado o /run-cycle, publicación incluida) se hacen; fuera
# se calcula igual, pero no se escribe nada.
_ciclo_ctx = threading.local()


@contextlib.contextmanager
def _contexto_ciclo():
    """El ciclo de análisis: único sitio donde el análisis escribe historia.
    También guarda las estadísticas de zona del ciclo para reutilizarlas al
    publicar (ver _stats_del_ciclo). Anidado no abre otro."""
    if getattr(_ciclo_ctx, "activo", False):
        yield
        return
    _ciclo_ctx.activo = True
    _ciclo_ctx.stats = {}
    try:
        yield
    finally:
        _ciclo_ctx.activo = False
        _ciclo_ctx.stats = {}


def _en_ciclo():
    return getattr(_ciclo_ctx, "activo", False)


def _guarda_stats_ciclo(geo3, mac, hours, zs):
    """Dentro del ciclo, guarda una COPIA de la estadística de zona/sensor para
    que la publicación no la recalcule (ver _stats_del_ciclo)."""
    if _en_ciclo() and zs is not None:
        _ciclo_ctx.stats[(geo3, mac, int(hours))] = copy.deepcopy(zs)


def _stats_del_ciclo(geo3, mac, hours):
    """
    La estadística que el análisis de ESTE ciclo ya calculó para la misma zona
    (o sensor) y la misma ventana, en copia: quien la reciba puede modificarla
    sin tocar la guardada. None si no la hay (publicación manual, zona que no
    tocaba en este ciclo por su tier, ventana distinta): entonces se calcula.

    Antes la publicación recalculaba zone_statistics() de cada zona aunque el
    análisis lo acabara de hacer con la misma ventana (DEFAULT_HOURS y
    PUBLISH_HOURS valen 48): validación cruzada, CAMS, cabina, rosa... dos
    veces por ciclo, y dos puntos de factor de PM en vez de uno.
    """
    if not _en_ciclo():
        return None
    zs = _ciclo_ctx.stats.get((geo3, mac, int(hours)))
    if zs is None:
        return None
    _metr_suma("n", "stats_reutilizadas")
    return copy.deepcopy(zs)


def _persistir(fn, *a, **k):
    """Hace la escritura 'fn' solo dentro del ciclo; fuera la omite y la cuenta."""
    if _en_ciclo():
        return fn(*a, **k)
    _metr_suma("escrituras", "omitidas_fuera_del_ciclo")
    return None


# Peticiones HTTP a terceros: se mide envolviendo requests.Session.request,
# que es por donde pasan requests.get/post y los módulos de referencias. Las
# de InfluxDB pasan también por ahí, pero ya se cuentan arriba: se excluyen.
_request_original = requests.Session.request


def _request_medido(self, method, url, *a, **k):
    if getattr(_metr, "d", None) is None:
        return _request_original(self, method, url, *a, **k)
    try:
        u = urllib.parse.urlsplit(str(url))
        es_influx = (u.hostname == INFLUX_HOST and (u.port or 80) == int(INFLUX_PORT))
    except Exception:
        es_influx = False
    if es_influx:
        return _request_original(self, method, url, *a, **k)
    _metr_suma("externos", "peticiones")
    with _fase("externos"):
        return _request_original(self, method, url, *a, **k)


requests.Session.request = _request_medido


# ── InfluxDB ─────────────────────────────────────────────────────────────────
def influx_client():
    return _ClienteContado(host=INFLUX_HOST, port=INFLUX_PORT,
                           username=INFLUX_USER, password=INFLUX_PASS or None,
                           database=INFLUX_DB)

def active_zones(hours=None):
    """Zonas geo3 con datos en la ventana reciente, ordenadas por nº de puntos."""
    hours = hours or ACTIVE_WINDOW_H
    c = influx_client()
    try:
        q = (f'SELECT count("pm25") FROM "{MEASUREMENT}" '
             f'WHERE time > now() - {hours}h GROUP BY "geo3"')
        res = c.query(q)
        zones = []
        for (meas, tags), pts in res.items():
            n = next(iter(pts), {}).get("count", 0)
            if tags and tags.get("geo3") and n:
                zones.append({"geo3": tags["geo3"], "points": n})
        zones.sort(key=lambda z: -z["points"])
        return zones
    finally:
        c.close()


def all_zones_tiered():
    """
    P2.4: Devuelve TODAS las zonas con datos, clasificadas por tier según la
    antigüedad de su último dato. Sin límite de zonas (análisis global).
    Tier 1 activa  < TIER1_HOURS  -> análisis completo cada ciclo
    Tier 2 reciente < TIER2_HOURS  -> análisis completo cada 2 ciclos
    Tier 3 dormida  < TIER3_HOURS  -> solo estadística (sin meteo/rosa)
    Tier 4 histórica >= TIER3_HOURS -> una vez al día, solo estadística
    """
    c = influx_client()
    try:
        # última lectura por zona (pm25 o cualquier campo presente)
        q = (f'SELECT last("pm25") FROM "{MEASUREMENT}" '
             f'GROUP BY "geo3"')
        res = c.query(q, epoch="s")
        zones = []
        now = time.time()
        for (meas, tags), pts in res.items():
            geo3 = (tags or {}).get("geo3")
            if not geo3:
                continue
            p = next(iter(pts), {})
            last_t = p.get("time") or 0
            age_h = (now - last_t) / 3600 if last_t else 9999
            if age_h < TIER1_HOURS:
                tier = 1
            elif age_h < TIER2_HOURS:
                tier = 2
            elif age_h < TIER3_HOURS:
                tier = 3
            else:
                tier = 4
            zones.append({"geo3": geo3, "tier": tier,
                          "age_h": round(age_h, 1)})
        zones.sort(key=lambda z: (z["tier"], z["age_h"]))
        return zones
    finally:
        c.close()

# Detección de valor congelado: métricas donde una hora entera con el MISMO
# valor exacto (stddev=0) es físicamente imposible -> se descarta como
# no-medición (cuelgue de la tarea de audio observado en nodos XIAO).
# P1.5: detección de valor congelado ampliada a variables continuas que jamás
# son exactamente constantes una hora entera si el sensor funciona correctamente.
# tmp y hum cubren la congelación total del nodo XIAO (todas las métricas a 0).
FREEZE_DETECT_METRICS = set(
    x.strip() for x in os.getenv(
        "FREEZE_DETECT_METRICS", "db,tmp,hum").split(",")
    if x.strip())

def zone_sensors(geo3, hours=None):
    """Lista los sensores (mac + nombre) activos de una zona geo3."""
    hours = hours or ACTIVE_WINDOW_H
    c = influx_client()
    try:
        q = (f'SELECT count("pm25") FROM "{MEASUREMENT}" '
             f"WHERE \"geo3\" = '{geo3}' AND time > now() - {hours}h "
             f'GROUP BY "mac"')
        res = c.query(q)
        macs = []
        for (meas, tags), pts in res.items():
            n = next(iter(pts), {}).get("count", 0)
            if tags and tags.get("mac") and n:
                macs.append({"mac": tags["mac"], "points": n})
        macs.sort(key=lambda s: -s["points"])
        return macs
    finally:
        c.close()


# Combinación entre sensores dentro de una zona: "median" o "mean".
# La mediana aguanta que un sensor esté descalibrado; la media no.
ZONE_AGG = os.getenv("ZONE_AGG", "median")
# Un nodo sin sensor para una métrica publica 0 en todas sus lecturas (el
# firmware de CanAirIO rellena el campo en vez de omitirlo). Si TODAS las
# lecturas de un sensor en la ventana son exactamente 0, ese sensor no mide esa
# métrica y hay que EXCLUIRLO, no promediarlo: los nodos de ruido y de gases
# hundían el PM de la zona (0,33 µg/m³ con 93% de los puntos a cero).
ZERO_MEANS_ABSENT = os.getenv("ZERO_MEANS_ABSENT", "1") == "1"


def fetch_zone_series(geo3, hours, mac=None, info=None):
    """
    Serie horaria de cada métrica para la zona.

    Con `mac` analiza ese sensor solo. Sin `mac` agrega la zona, y lo hace en
    DOS pasos: primero la media horaria de CADA sensor, después la mediana
    entre sensores. Antes se hacía un único mean() sobre todos los puntos, lo
    que ponderaba por frecuencia de publicación: un nodo que publica cada 30 s
    pesaba diez veces más que uno de cada 5 min.

    `info`, si se pasa, se rellena con el detalle de la agregación
    (sensores usados y excluidos por métrica).

    Devuelve dict: { metric: (times_epoch_s ndarray, values ndarray) }
    """
    sel = ", ".join(f'mean("{m}") AS "{m}"' for m in METRICS)
    extra = ", ".join(f'stddev("{m}") AS "{m}__sd"'
                      for m in FREEZE_DETECT_METRICS if m in METRICS)
    if extra:
        sel = sel + ", " + extra
    where = f"\"geo3\" = '{geo3}' AND time > now() - {hours}h"
    if mac:
        where = f"\"mac\" = '{mac}' AND " + where
    q = (f'SELECT {sel} FROM "{MEASUREMENT}" '
         f"WHERE {where} "
         f'GROUP BY "mac", time(1h) fill(none)')
    c = influx_client()
    try:
        res = c.query(q, epoch="s")
        # por_mac[mac][metric] = {hora: valor}
        por_mac = {}
        for (_meas, tags), pts in res.items():
            mk = (tags or {}).get("mac") or mac or "?"
            dest = por_mac.setdefault(mk, {})
            for p in pts:
                t = p["time"]
                for m in METRICS:
                    v = p.get(m)
                    if v is None:
                        continue
                    # hora congelada (mismo valor exacto toda la hora).
                    # stddev es None con un solo punto: sin evidencia, se mantiene.
                    if m in FREEZE_DETECT_METRICS and p.get(f"{m}__sd") == 0:
                        continue
                    dest.setdefault(m, {})[t] = float(v)
    finally:
        c.close()

    usados, excluidos = {}, {}
    # 1) descarta la métrica en los sensores que no la miden (todo a cero)
    for mk, metrics in por_mac.items():
        for m in list(metrics):
            vals = metrics[m]
            if ZERO_MEANS_ABSENT and vals and all(v == 0.0 for v in vals.values()):
                excluidos.setdefault(m, []).append(mk)
                del metrics[m]
            elif vals:
                usados.setdefault(m, []).append(mk)

    # 2) combina entre sensores, hora a hora
    series = {}
    for m in METRICS:
        por_hora = {}
        for metrics in por_mac.values():
            for t, v in (metrics.get(m) or {}).items():
                por_hora.setdefault(t, []).append(v)
        if len(por_hora) < 3:
            continue
        ts = sorted(por_hora)
        if ZONE_AGG == "mean":
            vs = [float(np.mean(por_hora[t])) for t in ts]
        else:
            vs = [float(np.median(por_hora[t])) for t in ts]
        series[m] = (np.asarray(ts, dtype=np.float64),
                     np.asarray(vs, dtype=np.float64))

    if info is not None:
        info["agg"] = ZONE_AGG
        info["sensors_seen"] = len(por_mac)
        info["sensors_used"] = {m: sorted(v) for m, v in usados.items()}
        info["sensors_excluded_all_zero"] = {m: sorted(v)
                                             for m, v in excluidos.items()}
    if excluidos:
        log.info("zona %s: excluidos por leer siempre 0 -> %s", geo3,
                 "; ".join(f"{m}: {len(v)}" for m, v in excluidos.items()))
    return series

# ── ESOD-WH: repositorio histórico (fH) ──────────────────────────────────────
_ESOD_HIST_CACHE = {}   # (geo3, mac) -> (epoch_carga, hist)
_ESOD_DB_LISTA = [False]

def _esod_hist_key(mac):
    return mac or "_zone"

def _esod_db():
    """Cliente sobre ANALYSIS_DB, creándola la primera vez si no existe."""
    if not _ESOD_DB_LISTA[0]:
        analysis_db_client().close()      # crea la BD si falta
        _ESOD_DB_LISTA[0] = True
    c = influx_client()
    c.switch_database(ANALYSIS_DB)
    return c

# ── Escribir solo lo que cambia (1.9.0) ─────────────────────────────────────
# esod_history y ref_history llevan la hora como timestamp: reescribir una
# hora es idempotente. Pero cada ciclo reescribía las 48 h enteras de cada
# zona, cada sensor y cada métrica: unos 10.400 puntos cada 30 min (medido el
# 17/18-dic) en un disco mecánico, casi todos iguales a los ya guardados. Se
# recuerda en memoria lo escrito y solo se manda lo nuevo o lo que cambió: la
# hora en curso, las que llegan tarde y las que la fuente corrige. Al
# arrancar no hay memoria y el primer ciclo lo escribe todo, como antes.
#
# Solo hace falta recordar las horas que el ciclo puede volver a escribir: la
# ventana más larga más un día de margen (3 días con los valores por defecto,
# unas 16.000 entradas y ~10 MB con la red de dic-2026). Al pasar el tope se
# olvida lo anterior a eso; el tope está para que una red que crezca no se
# coma la memoria del contenedor (512 MB): 50.000 entradas son ~32 MB.
_YA_ESCRITO = {}                 # (measurement, tags, time_ns) -> fields
_YA_ESCRITO_TOPE = 50000         # entradas; al pasarlo se olvida lo viejo
_YA_ESCRITO_DIAS = max(DEFAULT_HOURS, PUBLISH_HOURS, ESOD_HIST_WRITE_H) / 24.0 + 1
# El ciclo programado y /run-cycle pueden coincidir: sin el cerrojo, la poda
# de un hilo mientras el otro anota da «dictionary changed size during
# iteration» (reproducido con 4 hilos en las pruebas).
_YA_ESCRITO_LOCK = threading.Lock()


def _sin_repetidos(puntos):
    """Los puntos que no se han escrito ya con los mismos campos, y las marcas
    para recordarlos cuando la escritura salga bien."""
    nuevos, marcas = [], []
    with _YA_ESCRITO_LOCK:
        for p in puntos:
            k = (p["measurement"], tuple(sorted(p["tags"].items())), p["time"])
            if _YA_ESCRITO.get(k) == p["fields"]:
                continue
            nuevos.append(p)
            marcas.append((k, dict(p["fields"])))
    if len(puntos) > len(nuevos):
        _metr_suma("escrituras", "puntos_sin_cambios", len(puntos) - len(nuevos))
    return nuevos, marcas


def _recuerda_escritos(marcas):
    with _YA_ESCRITO_LOCK:
        for k, v in marcas:
            _YA_ESCRITO[k] = v
        if len(_YA_ESCRITO) > _YA_ESCRITO_TOPE:
            corte = (time.time() - _YA_ESCRITO_DIAS * 86400) * 1e9
            for k in [k for k in _YA_ESCRITO if k[2] < corte]:
                del _YA_ESCRITO[k]
            if len(_YA_ESCRITO) > _YA_ESCRITO_TOPE:     # nunca debería pasar
                _YA_ESCRITO.clear()


def _esod_hist_save(geo3, mac, metric, t, v):
    """
    Graba en la BD de análisis los valores horarios que han pasado el rango
    físico (ANTES del MAD: el histórico debe contener los episodios reales, no
    solo lo que el filtro dejó pasar). Se escribe con el timestamp de la hora,
    así que reescribir la misma hora en ciclos sucesivos es idempotente:
    InfluxDB sobreescribe si coinciden measurement + tags + tiempo.
    """
    if not ESOD_ENABLE or len(v) == 0:
        return
    corte = time.time() - ESOD_HIST_WRITE_H * 3600.0
    puntos = []
    for ti, vi in zip(t, v):
        if ti < corte:
            continue
        hod = int((ti % 86400) // 3600)
        puntos.append({
            "measurement": "esod_history",
            "tags": {"geo3": geo3, "mac": _esod_hist_key(mac),
                     "metric": metric, "hod": str(hod)},
            "time": int(ti) * 1000000000,
            "fields": {"v": float(vi)},
        })
    puntos, marcas = _sin_repetidos(puntos)
    if not puntos:
        return
    try:
        c = _esod_db()
        c.write_points(puntos)
        c.close()
        _recuerda_escritos(marcas)       # solo si se escribió de verdad
    except Exception as e:
        log.debug("esod: no pude grabar histórico %s/%s: %s", geo3, metric, e)

def _esod_hist_load(geo3, mac):
    """
    Devuelve {metric: {hod: {"p95": float, "n": int}}} de los últimos
    ESOD_HIST_DAYS días. Dos consultas de una sola función cada una: InfluxQL 1.x
    no admite mezclar selectores (PERCENTILE) con agregados (COUNT) en el mismo
    SELECT. Cacheado por ciclo.
    """
    if not ESOD_ENABLE:
        return {}
    clave = (geo3, _esod_hist_key(mac))
    ahora = time.time()
    hit = _ESOD_HIST_CACHE.get(clave)
    if hit and (ahora - hit[0]) < 900:
        return hit[1]
    hist = {}
    try:
        c = _esod_db()
        base = (f"FROM \"esod_history\" WHERE \"geo3\"='{geo3}' "
                f"AND \"mac\"='{_esod_hist_key(mac)}' "
                f"AND time > now() - {ESOD_HIST_DAYS}d "
                f"GROUP BY \"metric\",\"hod\"")
        for campo, q in (("p95", f'SELECT PERCENTILE("v",95) AS p95 {base}'),
                         ("n",   f'SELECT COUNT("v") AS n {base}')):
            res = c.query(q)
            for (_, tags), pts in res.items():
                m = (tags or {}).get("metric"); hod = (tags or {}).get("hod")
                if not m or hod is None:
                    continue
                fila = next(iter(pts), None)
                if not fila or fila.get(campo) is None:
                    continue
                hist.setdefault(m, {}).setdefault(int(hod), {})[campo] = \
                    float(fila[campo])
        c.close()
    except Exception as e:
        log.debug("esod: no pude leer histórico %s: %s", geo3, e)
        hist = {}
    # descarta horas sin muestras suficientes para fiarse
    limpio = {}
    for m, horas in hist.items():
        ok = {h: d for h, d in horas.items()
              if d.get("n", 0) >= ESOD_HIST_MIN_N and d.get("p95") is not None}
        if ok:
            limpio[m] = ok
    _ESOD_HIST_CACHE[clave] = (ahora, limpio)
    return limpio

def _esod_rescata(t, v, cand, hist_m):
    """
    Dado el vector de candidatos a atípico (cand, booleano), decide a cuáles se
    les perdona la vida. Devuelve (rescatado_hist, rescatado_run), booleanos.

      fH  -> el valor cabe en la distribución histórica de su hora del día
             (<= p95 * ESOD_HIST_K).
      run -> el candidato pertenece a una racha de >= ESOD_RUN_H candidatos
             consecutivos. Si la racha llega a ESOD_STUCK_H horas con TODOS los
             valores idénticos, es un sensor atascado y no se rescata. El
             margen existe porque CanAirIO publica con poca resolución y un
             episodio real corto puede dar valores repetidos de forma legítima;
             seis horas clavadas en la misma cifra, no.
    """
    n = len(v)
    r_hist = np.zeros(n, dtype=bool)
    r_run = np.zeros(n, dtype=bool)
    if hist_m:
        for i in np.nonzero(cand)[0]:
            d = hist_m.get(int((t[i] % 86400) // 3600))
            if d and float(v[i]) <= d["p95"] * ESOD_HIST_K:
                r_hist[i] = True
    if ESOD_RUN_H > 1:
        i = 0
        while i < n:
            if not cand[i]:
                i += 1; continue
            j = i
            while j < n and cand[j]:
                j += 1
            tramo = v[i:j]
            largo = j - i
            atascado = (largo >= ESOD_STUCK_H
                        and float(np.std(tramo)) <= 1e-9)
            if largo >= ESOD_RUN_H and not atascado:
                r_run[i:j] = True
            i = j
    return r_hist, r_run

# ── Repositorio de referencia oficial (fuente futura de TPB-D) ───────────────
def _ref_hist_save(geo3, provider, series, mac=None):
    """
    Guarda la serie horaria de la cabina oficial en la BD de análisis. Idempotente
    por timestamp, igual que esod_history. series = {metrica: {epoch_hora: valor}}.

    Tag 'mac' (1.9.0): solo en la referencia buscada para UN sensor. El análisis
    de cada sensor busca cabinas alrededor de ESE sensor, y hasta la 1.8.2 lo
    guardaba con los mismos tags que la zona: InfluxDB sobrescribía la serie de
    la zona y en cada hora quedaba la del último sensor analizado (en ezt,
    Barakaldo o Galdakao según el orden). La serie de zona no lleva 'mac', como
    siempre, y quien la lee filtra con "mac" = ''.
    """
    if not REF_HIST_ENABLE or not series:
        return
    puntos = []
    for m, mapa in (series or {}).items():
        for th, val in (mapa or {}).items():
            if val is None:
                continue
            try:
                tags = {"geo3": geo3, "provider": provider or "oficial",
                        "metric": m}
                if mac:
                    tags["mac"] = mac
                puntos.append({
                    "measurement": "ref_history",
                    "tags": tags,
                    "time": int(th) * 1000000000,
                    "fields": {"v": float(val)},
                })
            except (TypeError, ValueError):
                continue
    puntos, marcas = _sin_repetidos(puntos)
    if not puntos:
        return
    try:
        c = _esod_db()
        c.write_points(puntos, batch_size=5000)
        c.close()
        _recuerda_escritos(marcas)       # solo si se escribió de verdad
    except Exception as e:
        log.debug("ref_history: no pude grabar %s: %s", geo3, e)

def _gavish_w(beta):
    """
    Umbral de valores singulares de Gavish & Donoho (2014), tal como lo usa la
    tesis en (3.12): w(β) ≈ 0.56β³ − 0.95β² + 1.82β + 1.43, con β = D/M.
    Solo tiene sentido con β <= 1, es decir M >= D: de ahí el mínimo de 24 días.
    """
    return 0.56 * beta**3 - 0.95 * beta**2 + 1.82 * beta + 1.43

def ref_history_state(geo3=None):
    """
    Cuántos días completos de cabina hay acumulados por métrica, y si eso basta
    para plantearse TPB-D (que necesita M >= 24 días de perfiles diarios).
    """
    out = {}
    try:
        c = _esod_db()
        # solo la serie de ZONA: las de cada sensor (tag mac, 1.9.0)
        # multiplicarían las horas y darían por completos días que no lo son
        w = f"WHERE time > now() - {REF_HIST_DAYS}d AND \"mac\" = ''"
        if geo3:
            w += f" AND \"geo3\"='{geo3}'"
        res = c.query(f'SELECT COUNT("v") AS n FROM "ref_history" {w} '
                      f'GROUP BY "geo3","metric",time(1d) fill(none)')
        c.close()
        for (_, tags), pts in res.items():
            g = (tags or {}).get("geo3"); mm = (tags or {}).get("metric")
            if not g or not mm:
                continue
            # ResultSet.items() devuelve GENERADORES, no listas: recorrer 'pts'
            # dos veces dejaba el segundo cómputo a 0 y salía "1 día, 0 horas".
            filas = list(pts)
            # un día cuenta si tiene al menos 20 de las 24 horas: TPB-D trabaja
            # con vectores diarios de dimensión 24 y un día a medias no sirve
            dias = sum(1 for p in filas if (p.get("n") or 0) >= 20)
            horas = sum(int(p.get("n") or 0) for p in filas)
            if dias or horas:
                out.setdefault(g, {})[mm] = {"complete_days": dias,
                                             "hours": horas}
    except Exception as e:
        log.debug("ref_history_state: %s", e)
        return {}
    for g, metricas in out.items():
        for mm, d in metricas.items():
            M = d["complete_days"]
            d["tpbd_min_days"] = 24
            d["tpbd_ready"] = bool(M >= 24)
            if M >= 24:
                beta = 24.0 / M
                d["beta"] = round(beta, 3)
                d["gavish_w"] = round(_gavish_w(beta), 3)
                d["note"] = (f"{M} días completos: suficiente para estimar κ "
                             f"(β={beta:.2f}). Entre 40 y 60 días sería cómodo.")
            else:
                d["note"] = (f"{M} de 24 días completos. TPB-D necesita M >= 24 "
                             f"porque β = 24/M debe ser <= 1.")
    return out

def _mediana_simple(xs):
    s = sorted(xs); k = len(s)
    if not k:
        return None
    return s[k // 2] if k % 2 else (s[k // 2 - 1] + s[k // 2]) / 2.0

# ── W-UDDR: deriva del factor de corrección (regla α-de-W) ───────────────────
# Lectura del historial de factores compartida por el analisis de zona y los
# de cada sensor del mismo ciclo de publicacion: una consulta por zona y no
# una por sensor. El historial es diario; 10 minutos de cache no cambian nada.
_DRIFT_CACHE = {}
DRIFT_CACHE_TTL = int(os.getenv("DRIFT_CACHE_TTL", "600"))


def _drift_lee(geo3):
    """
    Lee pm_factor_history de la zona agrupado por DIA, BASE y SENSOR:
    {"quiero": [metricas], "por_mac": {mac: {base: [puntos diarios]}}}.
    'zona' es el analisis de zona; los puntos sin etiqueta de sensor
    (anteriores a la 1.6.0: zona y sensores mezclados) van a 'sin_etiqueta'
    y no se juzgan nunca. None si no hay detector, campos o base de datos.
    """
    if not DRIFT_ENABLE:
        return None
    try:
        c = _esod_db()
        # que campos existen de verdad en el measurement
        campos = set()
        try:
            for (_, _tags), pts in c.query(
                    'SHOW FIELD KEYS FROM "pm_factor_history"').items():
                for p in pts:
                    k = p.get("fieldKey")
                    if k:
                        campos.add(k)
        except Exception:
            pass
        quiero = [m for m in sorted(PM_CORRECTION_METRICS)
                  if not campos or f"pm_factor_{m}" in campos]
        if not quiero:
            c.close()
            return None
        # la cobertura solo se pide si el campo existe: es nuevo y el
        # historial viejo no lo tiene
        hay_pairs = {m for m in quiero
                     if not campos or f"pm_pairs_{m}" in campos}
        # el estimador nuevo (mediana de cocientes horarios) vive en su propio
        # campo: el historial de pm_factor_<m> esta escrito con el cociente de
        # medias y cambiarle la definicion habria mezclado dos estimadores en
        # una serie, igual que antes se mezclaban dos bases
        hay_med = {m for m in quiero
                   if not campos or f"pm_factor_med_{m}" in campos}
        trozos = [f'MEDIAN("pm_factor_{m}") AS "{m}"' for m in quiero]
        trozos += [f'MEDIAN("pm_pairs_{m}") AS "{m}__pairs"'
                   for m in sorted(hay_pairs)]
        trozos += [f'MEDIAN("pm_factor_med_{m}") AS "{m}__med"'
                   for m in sorted(hay_med)]
        sel = ", ".join(trozos)
        # GROUP BY "basis": sin separar por base, la mediana diaria mezclaba el
        # factor derivado de CAMS con el derivado de la cabina y no significaba
        # nada. Los puntos antiguos no llevan el tag y quedan como mezcla.
        # Y "mac" (1.6.0): el ciclo de publicacion analiza sensor a sensor y
        # cada analisis guardaba su factor en la serie de la ZONA; la mediana
        # diaria era la del "sensor tipico de ese dia" y una deriva de un
        # sensor se diluia entre los demas.
        res = c.query(f'SELECT {sel} FROM "pm_factor_history" '
                      f'WHERE "geo3"=\'{geo3}\' '
                      f'AND time > now() - {DRIFT_HIST_DAYS}d '
                      f'GROUP BY "basis","mac",time(1d) fill(none)')
        c.close()
    except Exception as e:
        log.debug("drift: no pude leer pm_factor_history de %s: %s", geo3, e)
        return None

    por_mac = {}
    for (_, tags), pts in res.items():
        t = tags or {}
        b = (t.get("basis") or "").strip() or "mezcla_antigua"
        mk = (t.get("mac") or "").strip() or "sin_etiqueta"
        por_mac.setdefault(mk, {}).setdefault(b, []).extend(list(pts))
    return {"quiero": quiero, "por_mac": por_mac}


def _drift_lee_cacheado(geo3):
    ahora = time.time()
    hit = _DRIFT_CACHE.get(geo3)
    if hit and ahora - hit[0] < DRIFT_CACHE_TTL:
        return hit[1]
    leido = _drift_lee(geo3)
    _DRIFT_CACHE[geo3] = (ahora, leido)
    return leido


def detect_factor_drift(geo3, mac=None, _leido=None):
    """
    Lee pm_factor_history (que hasta ahora solo se escribía), agrega por día y
    aplica la regla α-de-W de la tesis: hay deriva si al menos DRIFT_ALPHA de los
    DRIFT_W días recientes caen fuera de la banda del historial anterior.

    factor = referencia / sensor. Si el factor SUBE, el sensor lee cada vez más
    bajo respecto a la cabina: óptica sucia o sensor envejecido. Si BAJA, lee
    cada vez más alto.

    Sin 'mac', la serie de la ZONA; con 'mac', la de ESE sensor (1.6.0: antes
    las dos iban mezcladas en una). '_leido' reutiliza una lectura ya hecha
    (_drift_lee), para juzgar varios sensores con una sola consulta.
    """
    if not DRIFT_ENABLE:
        return None
    leido = _leido if _leido is not None else _drift_lee(geo3)
    if not leido:
        return None
    clave = mac or "zona"
    por_base = (leido.get("por_mac") or {}).get(clave) or {}
    viejos = max((len(v) for v in ((leido.get("por_mac") or {})
                                    .get("sin_etiqueta") or {}).values()),
                 default=0)
    if not por_base:
        if viejos and mac is None:
            return {"basis": None, "mac": clave, "metrics": {},
                    "sin_etiqueta_sensor_dias": viejos,
                    "note": ("los %d días de historial anteriores a la 1.6.0 "
                             "mezclan el factor de la zona con el de cada "
                             "sensor y no se juzgan. La serie de la zona y la "
                             "de cada sensor van separadas desde ahora; el "
                             "primer veredicto llega con %d días."
                             % (viejos, DRIFT_MIN_DAYS))}
        return None
    r = _drift_evalua(por_base, leido["quiero"])
    if r is not None:
        r["mac"] = clave
        if viejos and mac is None:
            r["sin_etiqueta_sensor_dias"] = viejos
    return r


def _drift_evalua(por_base, quiero):
    """Regla alfa-de-W sobre las series diarias de UNA zona o UN sensor."""
    if not por_base:
        return None
    # se juzga la base oficial si existe; CAMS solo como respaldo. Nunca la
    # mezcla antigua (anterior al tag): esos puntos no se pueden atribuir.
    # Desde la 1.6.0 hay DOS bases de modelo: 'cams' (pedido en el centro de
    # la celda geo3, hasta 62 km de los sensores) y 'cams_sensores' (pedido
    # donde estan). Son referencias distintas y no se mezclan, igual que no
    # se mezclan CAMS y cabina (caso 8b): se juzga la nueva en cuanto tiene
    # DRIFT_MIN_DAYS dias, y hasta entonces la antigua, avisandolo.
    modelos = [b for b in por_base if b.startswith("cams")]
    oficiales = [b for b in por_base
                 if b not in modelos and b != "mezcla_antigua"]
    nota_base = ""
    if oficiales:
        base_usada = sorted(oficiales, key=lambda b: -len(por_base[b]))[0]
    elif modelos:
        nuevos = len(por_base.get("cams_sensores") or [])
        if nuevos >= DRIFT_MIN_DAYS or "cams" not in por_base:
            base_usada = "cams_sensores" if nuevos else modelos[0]
        else:
            base_usada = "cams"
            if nuevos:
                nota_base = (" Juzga todavia CAMS pedido en el centro de la "
                             "celda geo3: la serie pedida en los sensores "
                             "lleva %d de %d dias y no se mezclan."
                             % (nuevos, DRIFT_MIN_DAYS))
    else:
        return {"basis": "mezcla_antigua",
                "bases_available": {k: len(v) for k, v in por_base.items()},
                "metrics": {},
                "note": ("todo el historial de factores es anterior a la "
                         "separación por base de referencia, así que mezcla "
                         "CAMS con cabina y no se puede interpretar. El "
                         "historial nuevo ya va etiquetado; vuelve en unos "
                         "días.")}
    filas = por_base[base_usada]
    if not filas:
        return None
    out = {}
    for m in quiero:
        # dos series por metrica: la antigua (cociente de medias) y la nueva
        # (mediana de cocientes horarios), NUNCA mezcladas: cambiar de
        # estimador dentro de una misma serie seria repetir el error de la
        # mezcla de bases. Se juzga la nueva en cuanto acumula historial
        # suficiente; hasta entonces se sigue juzgando la antigua.
        crudo_old = [(float(p[m]),
                      float(p.get(f"{m}__pairs") or 0) or None)
                     for p in filas
                     if p.get(m) is not None and p[m] == p[m]]
        kmed = f"{m}__med"
        crudo_med = [(float(p[kmed]),
                      float(p.get(f"{m}__pairs") or 0) or None)
                     for p in filas
                     if p.get(kmed) is not None and p[kmed] == p[kmed]]
        if len(crudo_med) >= DRIFT_MIN_DAYS:
            crudo = crudo_med
            estimador = "mediana_ratios_horarios"
            nota_estimador = None
        else:
            crudo = crudo_old
            estimador = "cociente_de_medias"
            nota_estimador = (
                (" El estimador nuevo (mediana de cocientes horarios) lleva "
                 "%d de %d días; cuando llegue, el detector se pasará a él y "
                 "la banda dejará de medir el ruido del cociente de medias."
                 % (len(crudo_med), DRIFT_MIN_DAYS))
                if crudo_med else None)
        cobertura = {}
        con_pairs = [(f, pr) for f, pr in crudo if pr]
        if con_pairs:
            prs = sorted(pr for _f, pr in con_pairs)
            med_f = _mediana_simple([f for f, _pr in con_pairs])
            cobertura = {
                "dias_con_dato": len(con_pairs),
                "horas_emparejadas_mediana": round(_mediana_simple(prs), 1),
                "horas_emparejadas_min": round(min(prs), 1),
                "horas_emparejadas_max": round(max(prs), 1),
            }
            # LA HIPOTESIS, medida: si el ruido del factor se concentra en los
            # dias de poca cobertura, el rho entre horas emparejadas y
            # desviacion respecto a la mediana sale NEGATIVO y significativo.
            # Solo entonces tiene sentido activar DRIFT_MIN_PAIRS; mientras,
            # filtrar seria tirar datos por una intuicion sin comprobar.
            if len(con_pairs) >= 10:
                desv = [abs(f - med_f) for f, _pr in con_pairs]
                hrs = [pr for _f, pr in con_pairs]
                rho_c, p_c = sps.spearmanr(hrs, desv)
                if rho_c == rho_c:
                    cobertura["rho_horas_vs_desviacion"] = round(float(rho_c), 3)
                    cobertura["p_value"] = round(float(p_c), 4)
                    if len(con_pairs) < DRIFT_COB_MIN_DIAS:
                        cobertura["veredicto"] = "sin_potencia_suficiente"
                        cobertura["nota"] = (
                            f"rho {rho_c:+.2f} (p={p_c:.4f}) con "
                            f"{len(con_pairs)} dias. Con menos de "
                            f"{DRIFT_COB_MIN_DIAS} dias este contraste acierta "
                            f"poco mas de la mitad de las veces, asi que no "
                            f"emito veredicto: un 'no ayudaria' sin potencia no "
                            f"se distingue de un 'no hay datos'.")
                    elif rho_c < -0.3 and p_c < 0.05:
                        cobertura["veredicto"] = "filtrar_ayudaria"
                        cobertura["nota"] = (
                            f"los dias de poca cobertura son los mas ruidosos "
                            f"(rho {rho_c:+.2f}, p={p_c:.4f}): activar "
                            f"DRIFT_MIN_PAIRS reduciria el ruido del factor.")
                    else:
                        cobertura["veredicto"] = "filtrar_no_ayudaria"
                        cobertura["nota"] = (
                            f"la cobertura no explica el ruido del factor "
                            f"(rho {rho_c:+.2f}, p={p_c:.4f}): filtrar por "
                            f"horas solo tiraria datos sin reducir la varianza.")
            else:
                cobertura["nota"] = (
                    f"hacen falta 10 dias con cobertura guardada para "
                    f"contrastar la hipotesis; hay {len(con_pairs)}.")
        if DRIFT_MIN_PAIRS > 0 and con_pairs:
            serie = [f for f, pr in crudo if pr and pr >= DRIFT_MIN_PAIRS]
            cobertura["filtrado_con"] = DRIFT_MIN_PAIRS
            cobertura["dias_tras_filtrar"] = len(serie)
        else:
            serie = [f for f, _pr in crudo]
        n = len(serie)
        if n < DRIFT_MIN_DAYS:
            out[m] = {"status": "sin_historial_suficiente", "days": n,
                      "days_needed": DRIFT_MIN_DAYS,
                      "estimador": estimador,
                      **({"cobertura": cobertura} if cobertura else {}),
                      "note": (f"{n} de {DRIFT_MIN_DAYS} días de historial de "
                               f"factor. Aún no se puede hablar de deriva."
                               + (nota_estimador or ""))}
            continue
        base = np.array(serie[:-DRIFT_W], dtype=float)
        rec = np.array(serie[-DRIFT_W:], dtype=float)
        if len(base) < 3:
            out[m] = {"status": "sin_historial_suficiente", "days": n,
                      "days_needed": DRIFT_W + 3,
                      "estimador": estimador,
                      "note": "el historial no cubre base y ventana reciente."}
            continue
        med = float(np.median(base))
        mad = float(np.median(np.abs(base - med)))
        # suelo relativo: sin él, un factor muy estable da banda de anchura 0
        half = max(DRIFT_K * mad / 0.6745,
                   abs(med) * DRIFT_BAND_MIN_PCT / 100.0)
        lo, hi = med - half, med + half
        fuera = int(np.sum((rec < lo) | (rec > hi)))
        rec_med = float(np.median(rec))
        detectada = fuera >= DRIFT_ALPHA
        cambio = ((rec_med - med) / med * 100.0) if med else None
        d = {
            "status": "deriva" if detectada else "estable",
            "detected": detectada,
            "estimador": estimador,
            "days": n,
            "baseline_days": int(len(base)),
            "baseline_factor": round(med, 3),
            "recent_factor": round(rec_med, 3),
            "band": [round(lo, 3), round(hi, 3)],
            "window": DRIFT_W,
            "alpha": DRIFT_ALPHA,
            "days_out_of_band": fuera,
            "change_pct": round(cambio, 1) if cambio is not None else None,
        }
        if detectada:
            if rec_med > med:
                d["direction"] = "sensor_lee_mas_bajo"
                d["note"] = (
                    f"el factor ha pasado de x{med:.3f} a x{rec_med:.3f} "
                    f"({cambio:+.1f} %): el sensor lee cada vez más bajo frente a "
                    f"la cabina. Típico de óptica sucia o sensor envejecido. "
                    f"{fuera} de los últimos {DRIFT_W} días fuera de banda.")
            else:
                d["direction"] = "sensor_lee_mas_alto"
                d["note"] = (
                    f"el factor ha pasado de x{med:.3f} a x{rec_med:.3f} "
                    f"({cambio:+.1f} %): el sensor lee cada vez más alto frente a "
                    f"la cabina. Revisa si cambió la estación de referencia antes "
                    f"de culpar al sensor. {fuera} de los últimos {DRIFT_W} días "
                    f"fuera de banda.")
        else:
            if cambio is not None and abs(cambio) >= 10.0:
                # no llamar "estable" a un 17 %: lo que pasa es que el factor
                # varia tanto de un dia a otro que la banda se lo traga
                d["note"] = (
                    f"el factor ha pasado de x{med:.3f} a x{rec_med:.3f} "
                    f"({cambio:+.1f} %), pero varía tanto de un día a otro que la "
                    f"banda normal es [{lo:.3f}, {hi:.3f}]: con {fuera} de los "
                    f"últimos {DRIFT_W} días fuera (hacen falta {DRIFT_ALPHA}) "
                    f"todavía no es deriva, es ruido.")
                d["status"] = "sin_concluir"
            else:
                d["note"] = (f"factor estable en x{rec_med:.3f}; {fuera} de los "
                             f"últimos {DRIFT_W} días fuera de banda (hacen "
                             f"falta {DRIFT_ALPHA}).")
        if nota_estimador:
            d["note"] = d.get("note", "") + nota_estimador
        if cobertura:
            d["cobertura"] = cobertura
        out[m] = d
    if not out:
        return None
    return {
        "basis": base_usada,
        "bases_available": {k: len(v) for k, v in sorted(por_base.items())},
        "metrics": out,
        "note": ("factores derivados de "
                 + ("el modelo CAMS (esta zona no tiene cabina a menos de "
                    "25 km), así que mide la deriva frente a un modelo, no "
                    "frente a una medida"
                    + (", pedido donde están los sensores"
                       if base_usada == "cams_sensores" else
                       ", pedido en el centro de la celda geo3")
                    if base_usada.startswith("cams")
                    else f"la referencia oficial ({base_usada})")
                 + nota_base),
    }



def drift_sensores(geo3, _leido=None):
    """
    Deriva de cada sensor de la zona con historial propio, con una sola
    lectura. Resumen compacto por sensor y metrica; el detalle completo,
    en /drift/<geo3>?mac=<mac>.
    """
    leido = _leido if _leido is not None else _drift_lee(geo3)
    if not leido:
        return {}
    out = {}
    for mk in sorted(leido.get("por_mac") or {}):
        if mk in ("zona", "sin_etiqueta"):
            continue
        d = detect_factor_drift(geo3, mac=mk, _leido=leido)
        if not d:
            continue
        out[mk] = {"basis": d.get("basis"),
                   "metrics": {m: {k: v.get(k) for k in
                                   ("status", "days", "baseline_factor",
                                    "recent_factor", "change_pct",
                                    "direction") if v.get(k) is not None}
                               for m, v in (d.get("metrics") or {}).items()}}
    return out


# alertas del ciclo anterior, por zona/sensor: es la fuente de prev_alerts
# que la histeresis necesitaba y que no existia en ningun sitio
_last_alerts = {}

# ── Limpieza ─────────────────────────────────────────────────────────────────
def clean_series(t, v, metric, hist=None):
    """
    1) Rango físico válido.
    2) Atípicos por MAD sobre la ventana (ESOD-W) y rescate por histórico o por
       racha sostenida (ESOD-WH). Ver el bloque ESOD_* arriba.
    3) Interpolación lineal solo de huecos <= MAX_GAP_HOURS.
    Devuelve (t, v, info_dict).
    """
    lo, hi = METRICS[metric]["range"]
    mask = (v >= lo) & (v <= hi)
    n_range = int((~mask).sum())
    t, v = t[mask], v[mask]
    n_out = 0; n_rh = 0; n_rr = 0
    if len(v) >= 5:
        med = np.median(v)
        mad = np.median(np.abs(v - med))
        if mad > 0:
            z = 0.6745 * (v - med) / mad
            keep = np.abs(z) <= MAD_FACTOR
            if ESOD_ENABLE:
                cand = ~keep
                # solo se rescatan excursiones por ARRIBA: un valor
                # anormalmente bajo en un sensor de contaminación es avería
                # (óptica sucia, sensor ausente), no un episodio.
                cand &= v > med
                r_hist, r_run = _esod_rescata(t, v, cand,
                                              (hist or {}).get(metric))
                n_rh = int((r_hist & ~r_run).sum())
                n_rr = int(r_run.sum())
                keep = keep | r_hist | r_run
            n_out = int((~keep).sum())
            t, v = t[keep], v[keep]
    n_interp = 0
    if len(v) >= 3:
        # interpola huecos horarios pequeños sobre una rejilla por hora
        t0, t1 = t[0], t[-1]
        grid = np.arange(t0, t1 + 1, 3600.0)
        vi = np.interp(grid, t, v)
        # invalida tramos cuyo hueco original supera MAX_GAP_HOURS
        gap_ok = np.ones_like(grid, dtype=bool)
        max_gap = MAX_GAP_HOURS * 3600.0
        for i in range(len(t) - 1):
            if (t[i + 1] - t[i]) > max_gap:
                bad = (grid > t[i]) & (grid < t[i + 1])
                gap_ok &= ~bad
        n_interp = int(gap_ok.sum() - len(t)) if gap_ok.sum() > len(t) else 0
        t, v = grid[gap_ok], vi[gap_ok]
    info = {"dropped_range": n_range, "dropped_outlier": n_out,
            "interpolated": max(n_interp, 0)}
    if ESOD_ENABLE and (n_rh or n_rr):
        # horas que el filtro de ventana habría borrado y ESOD-WH ha salvado
        info["rescued_history"] = n_rh
        info["rescued_run"] = n_rr
        info["rescue_note"] = (
            f"{n_rh + n_rr} h marcadas como atípicas por la ventana se han "
            f"conservado: {n_rr} por ser excursión sostenida (>= {ESOD_RUN_H} h) "
            f"y {n_rh} por caber en la distribución histórica de su hora."
        )
    return t, v, info

# ── Estadística ──────────────────────────────────────────────────────────────
def analyze_series(t, v):
    """
    Tendencia: Mann-Kendall (tau de Kendall vs tiempo) + pendiente Theil-Sen.
    Incertidumbre: IC95% de la media (t de Student sobre el error estándar).
    """
    n = len(v)
    mean = float(np.mean(v)); std = float(np.std(v, ddof=1)) if n > 1 else 0.0
    sem = std / math.sqrt(n) if n > 1 else 0.0
    tcrit = sps.t.ppf(0.975, n - 1) if n > 1 else 0.0
    th = t / 3600.0  # horas, para pendiente en unidades/hora
    tau, p_mk = sps.kendalltau(th, v)
    slope, intercept, slo, shi = sps.theilslopes(v, th, 0.95)
    if p_mk is None or np.isnan(p_mk):
        trend = "indeterminada"
    elif p_mk >= 0.05:
        trend = "estable"
    else:
        trend = "creciente" if slope > 0 else "decreciente"
    return {
        "n": n,
        "mean": round(mean, 2),
        "std": round(std, 2),
        "min": round(float(np.min(v)), 2),
        "max": round(float(np.max(v)), 2),
        "p95": round(float(np.percentile(v, 95)), 2),
        "ci95_mean": [round(mean - tcrit * sem, 2), round(mean + tcrit * sem, 2)],
        "trend": trend,
        "kendall_tau": round(float(tau), 3) if tau == tau else None,
        "p_value": round(float(p_mk), 4) if p_mk == p_mk else None,
        "slope_per_hour": round(float(slope), 4),
        "slope_ci95": [round(float(slo), 4), round(float(shi), 4)],
        "last_value": round(float(v[-1]), 2),
    }

def correlations(series_clean):
    """Spearman entre pares de contaminantes con suficientes puntos comunes."""
    keys = [k for k in ("pm25", "pm10", "no2", "o3", "co2", "db", "tmp", "hum")
            if k in series_clean]
    out = []
    for i in range(len(keys)):
        for j in range(i + 1, len(keys)):
            a, b = keys[i], keys[j]
            ta, va = series_clean[a]; tb, vb = series_clean[b]
            common, ia, ib = np.intersect1d(ta, tb, return_indices=True)
            if len(common) < 12:
                continue
            rho, p = sps.spearmanr(va[ia], vb[ib])
            if p == p and p < 0.05 and abs(rho) >= 0.4:
                out.append({"pair": f"{a}~{b}", "spearman_rho": round(float(rho), 2),
                            "p_value": round(float(p), 4), "n": int(len(common))})
    return out

def detect_alerts(stats_by_metric, confidence=None, prev_alerts=None,
                  series_recent=None):
    """
    P1.3 — Persistencia e histéresis:
    - Persistencia: la alerta requiere que al menos ALERT_PERSIST_H horas
      consecutivas recientes superen el umbral (no solo el último dato).
      Si series_recent no está disponible, actúa igual que antes (compatible).
    - Histéresis: una alerta activa (prev_alerts) se mantiene hasta que el
      valor baje por debajo de umbral × (1 - HYSTERESIS).
    """
    HYSTERESIS = float(os.getenv("ALERT_HYSTERESIS", "0.10"))
    PERSIST_H  = int(os.getenv("ALERT_PERSIST_H", "2"))
    confidence = confidence or {}
    prev_set = {a["parameter"]: a.get("level") for a in (prev_alerts or [])}
    alerts = []
    for m, s in stats_by_metric.items():
        th = THRESHOLDS.get(m)
        if not th:
            continue
        conf = confidence.get(m, {}).get("label")
        if conf == "no_fiable":
            continue
        val = s.get("last_value")
        if val is None:
            continue
        was_active = prev_set.get(m)
        level = None; thr = None
        for lvl, umb in [("critical", th["critical"]), ("warning", th["warn"])]:
            if val < umb:
                continue
            # persistencia: si tenemos series recientes, verificar N horas
            if series_recent and m in series_recent and PERSIST_H > 1:
                _, v_rec = series_recent[m]
                # contar cuántos de los últimos PERSIST_H valores superan el umbral
                recent_vals = v_rec[-PERSIST_H:] if len(v_rec) >= PERSIST_H else v_rec
                n_over = int(np.sum(recent_vals >= umb))
                if n_over < min(PERSIST_H, len(recent_vals)):
                    continue   # no persistente aún
            level = lvl; thr = umb; break
        # histéresis: mantener alerta activa hasta bajar HYSTERESIS%
        por_histeresis = False
        if level is None and was_active:
            for lvl, umb in [("critical", th["critical"]), ("warning", th["warn"])]:
                if was_active == lvl and val >= umb * (1 - HYSTERESIS):
                    level = lvl; thr = umb; por_histeresis = True; break
        if level:
            a = {"parameter": m, "value": val, "level": level,
                 "threshold": thr, "confidence": conf or "sin_referencia"}
            if por_histeresis:
                # el valor ya está por debajo del umbral: la alerta sigue
                # porque aún no ha bajado de umbral × (1 - HYSTERESIS)
                a["hysteresis"] = True
                a["exit_below"] = round(thr * (1 - HYSTERESIS), 2)
            alerts.append(a)
    return alerts

# ── Clima Open-Meteo (con caché en memoria) ─────────────────────────────────
_weather_cache = {}

def fetch_weather(geo3, lat=None, lon=None):
    # Sin lat/lon, el centro de la celda geo3, como siempre. Con ellos, ese
    # punto: /punto-debug compara los dos (ver fetch_reference).
    now = time.time()
    if lat is None or lon is None:
        lat, lon = geohash_center(geo3)
    ck = (geo3, round(lat, 3), round(lon, 3))
    hit = _weather_cache.get(ck)
    if hit and now - hit[0] < WEATHER_CACHE_TTL:
        return hit[1]
    params = {
        "latitude": round(lat, 4), "longitude": round(lon, 4),
        "hourly": ("temperature_2m,relative_humidity_2m,precipitation,"
                   "wind_speed_10m,wind_direction_10m,surface_pressure,"
                   "weathercode,cloud_cover,visibility,uv_index,"
                   "snowfall,precipitation_probability"),
        "past_hours": 24, "forecast_hours": 12,
        "wind_speed_unit": "kmh", "timezone": "UTC",
    }
    r = requests.get(OPEN_METEO_URL, params=params, timeout=30)
    r.raise_for_status()
    h = r.json().get("hourly", {})
    times = h.get("time", [])
    if not times:
        return None
    k = min(24, len(times) - 1)
    def at(name, idx):
        arr = h.get(name) or []
        return arr[idx] if idx < len(arr) and arr[idx] is not None else None
    def seg(name, a, b):
        arr = [x for x in (h.get(name) or [])[a:b] if x is not None]
        return arr
    wind_now  = at("wind_speed_10m", k)
    wdir_now  = at("wind_direction_10m", k)
    wcode_now = at("weathercode", k)
    fc_wind   = seg("wind_speed_10m", k, k + 12)
    fc_prec   = seg("precipitation", k, k + 12)
    fc_snow   = seg("snowfall", k, k + 12)
    fc_prob   = seg("precipitation_probability", k, k + 12)
    past_wind = seg("wind_speed_10m", max(0, k - 24), k)
    w = {
        "lat": round(lat, 3), "lon": round(lon, 3),
        "now": {
            "temperature_c":  at("temperature_2m", k),
            "humidity_pct":   at("relative_humidity_2m", k),
            "wind_kmh":       wind_now,
            "wind_dir_deg":   wdir_now,
            "wind_dir_txt":   wind_dir_text(wdir_now),
            "pressure_hpa":   at("surface_pressure", k),
            "cloud_cover_pct": at("cloud_cover", k),
            "visibility_km":  round(at("visibility", k) / 1000, 1)
                              if at("visibility", k) is not None else None,
            "uv_index":       at("uv_index", k),
            "weathercode":    wcode_now,
            "weather_desc":   weathercode_desc(wcode_now),
            "weather_icon":   weathercode_icon(wcode_now),
        },
        "past24h": {
            "wind_mean_kmh":  round(float(np.mean(past_wind)), 1) if past_wind else None,
            "precip_total_mm": round(float(np.sum(seg("precipitation", max(0, k-24), k))), 1),
        },
        "next12h": {
            "wind_mean_kmh":  round(float(np.mean(fc_wind)), 1) if fc_wind else None,
            "wind_max_kmh":   round(float(np.max(fc_wind)), 1) if fc_wind else None,
            "precip_total_mm": round(float(np.sum(fc_prec)), 1) if fc_prec else None,
            "snow_total_cm":  round(float(np.sum(fc_snow)), 1) if fc_snow else None,
            "precip_prob_max_pct": int(max(fc_prob)) if fc_prob else None,
        },
    }
    _weather_cache[ck] = (now, w)
    return w

def wind_dir_text(deg):
    if deg is None:
        return None
    dirs = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
            "S", "SSO", "SO", "OSO", "O", "ONO", "NO", "NNO"]
    return dirs[int((deg + 11.25) // 22.5) % 16]


# Códigos WMO (weathercode) de Open-Meteo → descripción en español e icono emoji
_WMO = {
    0:  ("Despejado",               "☀️"),
    1:  ("Mayormente despejado",     "🌤️"),
    2:  ("Parcialmente nublado",     "⛅"),
    3:  ("Nublado",                  "☁️"),
    45: ("Niebla",                   "🌫️"),
    48: ("Niebla con escarcha",      "🌫️"),
    51: ("Llovizna ligera",          "🌦️"),
    53: ("Llovizna moderada",        "🌦️"),
    55: ("Llovizna intensa",         "🌧️"),
    61: ("Lluvia ligera",            "🌧️"),
    63: ("Lluvia moderada",          "🌧️"),
    65: ("Lluvia intensa",           "🌧️"),
    66: ("Lluvia helada ligera",     "🌨️"),
    67: ("Lluvia helada intensa",    "🌨️"),
    71: ("Nevada ligera",            "❄️"),
    73: ("Nevada moderada",          "❄️"),
    75: ("Nevada intensa",           "❄️"),
    77: ("Granizo",                  "🌨️"),
    80: ("Chubascos ligeros",        "🌦️"),
    81: ("Chubascos moderados",      "🌧️"),
    82: ("Chubascos violentos",      "⛈️"),
    85: ("Chubascos de nieve",       "❄️"),
    86: ("Chubascos de nieve fuerte","❄️"),
    95: ("Tormenta",                 "⛈️"),
    96: ("Tormenta con granizo",     "⛈️"),
    99: ("Tormenta con granizo fuerte","⛈️"),
}

_WMO_EN = {
    0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Depositing rime fog",
    51: "Light drizzle", 53: "Moderate drizzle", 55: "Dense drizzle",
    61: "Light rain", 63: "Moderate rain", 65: "Heavy rain",
    66: "Light freezing rain", 67: "Heavy freezing rain",
    71: "Light snowfall", 73: "Moderate snowfall", 75: "Heavy snowfall",
    77: "Snow grains", 80: "Light showers", 81: "Moderate showers",
    82: "Violent showers", 85: "Snow showers", 86: "Heavy snow showers",
    95: "Thunderstorm", 96: "Thunderstorm with hail",
    99: "Thunderstorm with heavy hail",
}
# la BD guarda la descripción en español: al publicar se busca su código
_WMO_ES_EN = {es: _WMO_EN[c] for c, (es, _i) in _WMO.items()}
_WMO_ES_EN["Desconocido"] = "Unknown"


def weather_desc_en(desc_es):
    """Descripción del tiempo en inglés a partir de la española guardada."""
    if not desc_es:
        return None
    return _WMO_ES_EN.get(desc_es)


def weathercode_desc(code):
    if code is None:
        return None
    return _WMO.get(int(code), ("Desconocido", "🌡️"))[0]

def weathercode_icon(code):
    if code is None:
        return None
    return _WMO.get(int(code), ("Desconocido", "🌡️"))[1]

# ── Comparación con referencia regional CAMS (Copernicus) ───────────────────
# Mapeo metrica del sensor -> variable equivalente en la API de Open-Meteo AQ.
SAT_VARS = {"pm25": "pm2_5", "pm10": "pm10", "so2": "sulphur_dioxide",
            "no2": "nitrogen_dioxide", "o3": "ozone"}
_sat_cache = {}

# ── Dónde se piden CAMS, la meteo y el viento ───────────────────────────────
# Hasta la 1.6.0, en el centro de la celda geo3: la celda mide ~156 km y su
# centro caía a 62 km de Barakaldo (al otro lado de la divisoria), a 43 de
# Bogotá y a 18 de Cali. Medido con /punto-debug el 24-nov-2026: en ezt,
# CAMS en los sensores casa con las cabinas (NO2 x1,00, PM2.5 x1,03) y en el
# centro no (x0,12 y x0,47); el sesgo del sensor contra CAMS salía con el
# signo cambiado (+109 % en vez de -24 %) y la rosa usaba otro viento (sector
# dominante O en vez de SE). Ahora se piden donde está la cadena oficial: en
# el centroide de los sensores, o en el propio sensor al analizar uno.
#   REF_POINT_MODE=celda  vuelve al comportamiento anterior (para comparar).
#   REF_POINT_GRID_DEG    redondea el punto a una rejilla (0,05° ~ 5 km): los
#                         sensores cercanos comparten caché y el ciclo de
#                         publicación, que analiza sensor a sensor, no
#                         multiplica las llamadas a Open-Meteo. CAMS Europa
#                         tiene 0,1°: medio paso no cambia la celda útil.
REF_POINT_MODE = os.getenv("REF_POINT_MODE", "sensores").strip().lower()
REF_POINT_GRID_DEG = float(os.getenv("REF_POINT_GRID_DEG", "0.05"))


def _cams_basis():
    """
    Base con la que se guarda el factor de PM contra CAMS: distinta para cada
    punto, para que el detector de deriva no mezcle las dos referencias. Es
    función y no constante: se mira el modo vigente, no el del arranque.
    """
    return "cams" if REF_POINT_MODE == "celda" else "cams_sensores"


def _punto_ref(geo3, mac=None):
    """
    (lat, lon) donde pedir CAMS, la meteo y el viento para esta zona, o
    para el sensor 'mac'. Con REF_POINT_MODE=celda, el centro de la celda
    geo3 como antes. Sin posición publicada, también el centro de la celda.
    """
    if REF_POINT_MODE == "celda":
        return geohash_center(geo3)
    lat, lon, _n = zone_sensor_center(geo3, mac=mac)
    if lat is None or lon is None:
        return geohash_center(geo3)
    g = REF_POINT_GRID_DEG
    if g > 0:
        lat = round(round(lat / g) * g, 4)
        lon = round(round(lon / g) * g, 4)
    return lat, lon


def fetch_reference(geo3, hours, lat=None, lon=None):
    """
    Serie horaria de referencia CAMS (modelo europeo 11 km, satelite+estaciones)
    en el centro del geohash. Incluye AOD (espesor optico de aerosoles).
    Devuelve dict: { var_sensor: {epoch_s: valor} , "aod": {...} }.

    Con lat/lon se pide en ESE punto; sin ellos, en el centro de la celda
    geo3. El analisis le pasa _punto_ref() (los sensores, desde la 1.6.0).
    """
    now = time.time()
    if lat is None or lon is None:
        lat, lon = geohash_center(geo3)
    key = (geo3, hours, round(lat, 3), round(lon, 3))
    hit = _sat_cache.get(key)
    if hit and now - hit[0] < SATCOMP_CACHE_TTL:
        return hit[1]
    past_days = max(1, min(92, (hours // 24) + 1))
    variables = list(SAT_VARS.values()) + ["aerosol_optical_depth"]
    if not _CAMS_POLVO["rechazado"]:
        variables.append("dust")
    params = {"latitude": round(lat, 4), "longitude": round(lon, 4),
              "hourly": ",".join(variables), "past_days": past_days,
              "forecast_days": 1, "timezone": "UTC"}
    r = requests.get(OPEN_METEO_AQ_URL, params=params, timeout=30)
    if getattr(r, "status_code", 200) == 400 and "dust" in variables:
        # si la API rechazara 'dust', la referencia CAMS no puede caer por
        # un dato de contexto: se repite sin él y no se vuelve a pedir
        log.warning("CAMS: Open-Meteo rechaza 'dust' (%s); se deja de pedir",
                    r.text[:200])
        _CAMS_POLVO["rechazado"] = True
        params["hourly"] = ",".join(v for v in variables if v != "dust")
        r = requests.get(OPEN_METEO_AQ_URL, params=params, timeout=30)
    r.raise_for_status()
    j = r.json()
    h = j.get("hourly", {})
    times = h.get("time", [])
    def to_epoch(s):
        return int(time.mktime(time.strptime(s, "%Y-%m-%dT%H:%M"))) \
               - time.timezone
    idx = {}
    for i, t in enumerate(times):
        idx[i] = to_epoch(t)
    out = {}
    for sensor_key, api_key in SAT_VARS.items():
        arr = h.get(api_key) or []
        out[sensor_key] = {idx[i]: arr[i] for i in range(len(arr))
                           if i in idx and arr[i] is not None}
    aod = h.get("aerosol_optical_depth") or []
    out["aod"] = {idx[i]: aod[i] for i in range(len(aod))
                  if i in idx and aod[i] is not None}
    _guarda_polvo_cams(lat, lon, h, idx,
                       (j.get("hourly_units") or {}).get("dust"), now)
    _sat_cache[key] = (now, out)
    return out


# ── Polvo cerca del suelo (CAMS vía Open-Meteo): contexto, no análisis ──────
# Llega en la misma petición que la referencia CAMS, pero se guarda APARTE:
# el dict de referencia lo recorren la comparación y el cotejo, y el polvo
# no es una métrica de los sensores. Un nulo o un campo ausente NUNCA se
# convierte en 0: se publica 'unavailable'.
_CAMS_POLVO = {"rechazado": False}
_cams_polvo = {}      # (lat, lon redondeados) -> serie y metadatos
CAMS_POLVO_VIEJO_H = float(os.getenv("CAMS_POLVO_VIEJO_H", "6"))


def _clave_punto(lat, lon):
    return (round(float(lat), 3), round(float(lon), 3))


def _guarda_polvo_cams(lat, lon, hourly, idx, unidad, ahora):
    presente = "dust" in (hourly or {})
    arr = (hourly or {}).get("dust") or []
    serie = {}
    for i, x in enumerate(arr):
        if i in idx and x is not None:
            try:
                serie[idx[i]] = float(x)
            except (TypeError, ValueError):
                pass
    _cams_polvo[_clave_punto(lat, lon)] = {
        "presente": presente, "unidad": unidad, "serie": serie,
        "nulos": sum(1 for x in arr if x is None), "recibido": ahora}


def polvo_cams_bloque(lat, lon, ahora=None):
    """Bloque 'cams_dust_surface' de la tarjeta: la última hora modelada que
    no es futura (la respuesta trae también la previsión de hoy)."""
    ahora = time.time() if ahora is None else ahora
    base = {"model": "CAMS via Open-Meteo", "quantity": "dust",
            "level": "near surface (10 m)", "unit": "µg/m³"}
    e = _cams_polvo.get(_clave_punto(lat, lon))
    if _CAMS_POLVO["rechazado"]:
        return dict(base, status="unavailable",
                    reason="Open-Meteo rechazó la variable dust")
    if not e:
        return dict(base, status="unavailable",
                    reason="todavía no hay consulta CAMS en este punto")
    if e.get("unidad"):
        base["unit"] = e["unidad"]
    base["retrieved_at"] = _iso_utc(e["recibido"])
    if not e["presente"]:
        return dict(base, status="unavailable",
                    reason="la respuesta no trae la variable dust")
    pasadas = [t for t in e["serie"] if t <= ahora]
    if not pasadas:
        return dict(base, status="unavailable",
                    reason="sin valores hasta ahora: todos nulos")
    t = max(pasadas)
    b = dict(base, status="ok", value=round(e["serie"][t], 1),
             valid_at=_iso_utc(t))
    if ahora - t > CAMS_POLVO_VIEJO_H * 3600:
        b["status"] = "stale"
    return b

def compare_with_reference(series_clean, reference):
    """
    Correlaciona (Spearman) cada metrica del sensor con la referencia CAMS,
    alineando por hora. Calcula tambien el sesgo medio sensor-referencia.
    series_clean: { metric: (t_ndarray, v_ndarray) } ya limpio.
    """
    results = {}
    for m, ref_map in reference.items():
        if m == "aod" or m not in series_clean or not ref_map:
            continue
        t, v = series_clean[m]
        # alinea por hora redondeando el timestamp del sensor a la hora CAMS
        pairs = []
        for ti, vi in zip(t, v):
            hour = int(ti // 3600) * 3600
            if hour in ref_map:
                pairs.append((vi, ref_map[hour]))
        if len(pairs) < 12:
            continue
        sv = np.array([p[0] for p in pairs])
        rv = np.array([p[1] for p in pairs])
        rho, p = sps.spearmanr(sv, rv)
        bias = float(np.mean(sv - rv))
        rel = (100.0 * bias / np.mean(rv)) if np.mean(rv) != 0 else None
        results[m] = {
            "n": len(pairs),
            "spearman_rho": round(float(rho), 2) if rho == rho else None,
            "p_value": round(float(p), 4) if p == p else None,
            "sensor_mean": round(float(np.mean(sv)), 2),
            "reference_mean": round(float(np.mean(rv)), 2),
            "bias": round(bias, 2),
            "bias_pct": round(rel, 1) if rel is not None else None,
        }
        # Factor robusto para las metricas de PM: mediana de los cocientes
        # horarios referencia/sensor, con IC 95 % por estadisticos de orden.
        # Se calcula AQUI porque es el unico sitio donde las parejas estan a
        # mano: pm_corrections() solo recibe este resumen, y el cociente de
        # medias que usaba tiraba las ~46 parejas para quedarse con dos
        # numeros. Solo horas con sensor > 0: un cociente con denominador 0
        # no es un dato, y la mediana no se inmuta por excluirlas.
        if m in PM_CORRECTION_METRICS:
            ok = (sv > 0) & (rv >= 0)
            ratios = np.sort(rv[ok] / sv[ok])
            nr = int(ratios.size)
            results[m]["ratios_n"] = nr
            results[m]["ratios_descartados"] = int(len(pairs) - nr)
            if nr >= PM_FACTOR_MIN_RATIOS:
                fmed = float(np.median(ratios))
                # IC 95 % de una mediana, libre de distribucion: rangos
                # n/2 -+ 1.96*sqrt(n)/2 de la muestra ordenada
                k = max(int((nr - 1.96 * math.sqrt(nr)) // 2), 0)
                results[m]["factor_mediana"] = round(fmed, 3)
                results[m]["factor_ci95"] = [round(float(ratios[k]), 3),
                                             round(float(ratios[nr - 1 - k]), 3)]
    # AOD no tiene equivalente directo en el sensor; lo reportamos como contexto
    if reference.get("aod"):
        vals = list(reference["aod"].values())
        results["_aod_reference"] = {"mean": round(float(np.mean(vals)), 3),
                                     "max": round(float(np.max(vals)), 3),
                                     "note": "espesor optico de aerosoles (columna)"}
    return results

def interpret_comparison(comp, reference="CAMS"):
    """Resumen legible del cotejo sensor vs referencia (CAMS u oficial)."""
    notes = []
    for m, c in comp.items():
        if m.startswith("_") or c.get("spearman_rho") is None:
            continue
        label = METRICS.get(m, {}).get("label", m)
        rho = c["spearman_rho"]; bias = c["bias_pct"]
        corr = ("alta" if rho >= 0.7 else "media" if rho >= 0.4
                else "baja")
        txt = f"{label}: correlacion {corr} (rho={rho})"
        if bias is not None and abs(bias) >= 25:
            signo = "sobreestima" if bias > 0 else "subestima"
            txt += f"; el sensor {signo} ~{abs(bias):.0f}% vs {reference}"
        notes.append(txt)
    return notes

# ── Etiqueta de confianza por métrica ───────────────────────────────────────
# Umbrales (ajustables por entorno) para clasificar la fiabilidad de cada
# metrica comparando el sensor con la referencia CAMS.
CONF_RHO_GOOD   = float(os.getenv("CONF_RHO_GOOD", "0.6"))   # rho >= -> bien
CONF_RHO_FAIR   = float(os.getenv("CONF_RHO_FAIR", "0.3"))   # rho >= -> dudoso
CONF_BIAS_FAIR  = float(os.getenv("CONF_BIAS_FAIR", "50"))   # |sesgo%| <= -> ok
# 50 y no 100: con 100, el O3 con -85% de sesgo salia 'fiable' solo porque
# correlacionaba (rho 0,70). Un sensor que lee el 15% del valor real no es
# fiable por bien que siga la forma de la curva. Con 50, un sesgo mayor baja a
# 'dudoso': sigue sirviendo para tendencias y alertas, pero su valor absoluto
# necesita el factor de correccion antes de darlo por bueno.
CONF_BIAS_BAD   = float(os.getenv("CONF_BIAS_BAD", "300"))   # |sesgo%| > -> malo
# Sobrelectura: un factor > 5 significa que el sensor lee menos del 20% de lo
# real (sesgo < -80%). Antes la regla solo castigaba sesgo > +300%, así que un
# nodo que leía 1/18 de lo real pasaba como "dudoso" y entraba en alertas.
# Issue #3.
SOBRELECTURA_FACTOR = float(os.getenv("SOBRELECTURA_FACTOR", "5.0"))
CONF_MIN_N      = int(os.getenv("CONF_MIN_N", "12"))         # pares minimos

# Correccion de PM: los sensores opticos baratos subestiman de forma
# consistente frente a CAMS. Si se activa, se calcula un factor por metrica
# (reference_mean / sensor_mean) y se expone el valor corregido junto al crudo.
# No modifica los datos crudos; solo informa el valor ajustado.
PM_CORRECTION_ENABLED = os.getenv("PM_CORRECTION_ENABLED", "1") == "1"
PM_CORRECTION_METRICS = set(
    x.strip() for x in os.getenv("PM_CORRECTION_METRICS", "pm25,pm10,pm1").split(",")
    if x.strip())
# solo corrige si la correlacion es al menos razonable (si no, no tiene sentido)
PM_CORRECTION_MIN_RHO = float(os.getenv("PM_CORRECTION_MIN_RHO", "0.5"))

# Estimador del factor (desde 1.4.0): mediana de los cocientes horarios
# referencia/sensor, en vez del cociente de las dos medias. El cociente de
# medias usaba ~46 parejas horarias para calcular dos numeros y dividirlos, y
# un cociente de dos medias pequenas tiene una varianza relativa enorme: en el
# despliegue real el factor diario de pm10 paso de +23,5 % a -17,5 % en cuatro
# dias sin que cambiara nada fisico, y la banda del detector de deriva salia
# 42 veces mas ancha que el propio factor. La mediana de cocientes usa cada
# hora emparejada y trae su incertidumbre de serie (IC 95 % por estadisticos
# de orden, sin supuestos de distribucion).
PM_FACTOR_MIN_RATIOS = int(os.getenv("PM_FACTOR_MIN_RATIOS", "12"))
# si IC95_sup / IC95_inf supera esto, el factor del dia se marca 'incierto'
PM_FACTOR_CI_MAX = float(os.getenv("PM_FACTOR_CI_MAX", "1.5"))

# Zonas con referencia oficial. Vacío (por defecto) = AUTOMÁTICO: se intenta en
# todas las zonas y cada fuente decide si cubre esa posición.
#   - euskadi.py  -> ¿hay estación de la red vasca dentro de EUSKADI_RADIUS_KM?
#   - openaq.py   -> ¿hay estación oficial dentro de OPENAQ_RADIUS_KM?
# Si ninguna cubre la zona, queda solo CAMS, como antes.
# Rellenarlo sigue sirviendo para limitar el gasto de red a unas zonas concretas.
ZONE_HAS_OFFICIAL = set(
    z.strip() for z in os.getenv("ZONE_HAS_OFFICIAL", "").split(",")
    if z.strip())

# Centro de zona cacheado: la celda geo3 mide ~156 km de lado, así que su
# centro geométrico puede caer a 100 km de los sensores reales. Para buscar
# estaciones oficiales en un radio de 25 km hay que usar el centroide de los
# sensores que de verdad están emitiendo.
_zone_center_cache = {}
ZONE_CENTER_TTL = int(os.getenv("ZONE_CENTER_TTL", "86400"))


def zone_sensor_center(geo3, hours=168, mac=None):
    """
    Posición de referencia de la zona: centroide (lat, lon) de los sensores
    activos, decodificado del geohash fino de 7 caracteres.

    Con 'mac' devuelve la posición de ESE sensor, no el centroide. Importa:
    el centroide de una zona metropolitana puede quedar a varios km de cada
    sensor (en Bilbao/Barakaldo cae entre los dos), así que al analizar un
    sensor concreto hay que cotejarlo con las estaciones que tiene al lado,
    no con la media de toda el área.

    Si no hay posición publicada cae al centro de la celda geo3.
    Devuelve (lat, lon, n_sensores).
    """
    now = time.time()
    ck = (geo3, mac)
    hit = _zone_center_cache.get(ck)
    if hit and now - hit[0] < ZONE_CENTER_TTL:
        return hit[1]
    lats, lons = [], []
    try:
        c = influx_client()
        try:
            where = f"\"geo3\" = '{geo3}' AND time > now() - {int(hours)}h"
            if mac:
                where += f" AND \"mac\" = '{mac}'"
            q = (f'SELECT last("geo") AS geo FROM "{MEASUREMENT}" '
                 f'WHERE {where} GROUP BY "mac"')
            for _key, pts in c.query(q).items():
                g = (next(iter(pts), {}) or {}).get("geo")
                if not g:
                    continue
                try:
                    la, lo = geohash_center(g)
                except Exception:
                    continue
                lats.append(la)
                lons.append(lo)
        finally:
            c.close()
    except Exception as e:
        log.debug("zone_sensor_center(%s, mac=%s) sin posiciones: %s",
                  geo3, mac, e)
    if lats:
        out = (sum(lats) / len(lats), sum(lons) / len(lons), len(lats))
    elif mac:
        # el sensor no publica geo: usa el centroide de la zona
        out = zone_sensor_center(geo3, hours=hours)
    else:
        try:
            la, lo = geohash_center(geo3)
            out = (la, lo, 0)
        except Exception:
            out = (None, None, 0)
    _zone_center_cache[ck] = (now, out)
    return out


def fetch_official_any(geo3, hours, t_c=None, p_hpa=None, mac=None):
    """
    Cadena de referencia oficial: red local (Euskadi) -> OpenAQ global.
    Con 'mac' la referencia se busca alrededor de ESE sensor.
    Devuelve (series, source_by_metric, meta) donde meta describe qué fuente
    respondió. ({}, {}, meta) si ninguna cubre la zona.
    """
    lat, lon, nsens = zone_sensor_center(geo3, mac=mac)
    meta = {"lat": round(lat, 4) if lat is not None else None,
            "lon": round(lon, 4) if lon is not None else None,
            "sensors_located": nsens, "provider": None, "stations": [],
            "centered_on": ("sensor" if mac else "zona"), "mac": mac}
    if lat is None:
        return {}, {}, meta

    # 1) red oficial local: mejor referencia (mismo aire, histórico largo)
    if euskadi.EUSKADI_ENABLED:
        try:
            near = euskadi.resolve_stations(lat=lat, lon=lon)
            if near:
                off, src = euskadi.fetch_official_series(
                    hours, lat=lat, lon=lon)
                if off:
                    meta["provider"] = "euskadi"
                    meta["stations"] = [
                        {"name": s.get("name"), "dist_km": s.get("dist_km")}
                        for s in near if isinstance(s, dict)]
                    return off, src, meta
        except Exception as e:
            log.warning("referencia Euskadi fallo en %s: %s", geo3, e)

    # 2) OpenAQ: redes oficiales del resto del mundo
    if openaq.OPENAQ_ENABLED and openaq.OPENAQ_API_KEY:
        try:
            off, src = openaq.fetch_official_series(
                hours, lat=lat, lon=lon, t_c=t_c, p_hpa=p_hpa)
            if off:
                meta["provider"] = "openaq"
                meta["stations"] = [
                    {"name": l["name"], "country": l["country"]}
                    for l in openaq.find_locations(lat, lon)]
                return off, src, meta
        except Exception as e:
            log.warning("referencia OpenAQ fallo en %s: %s", geo3, e)

    # 3) EEA: descarga directa de la red oficial europea. Va DETRÁS de OpenAQ
    #    a propósito: para Europa sirven las mismas estaciones y la vía OpenAQ
    #    ya está probada en produccion, así que esta es la redundancia (y el
    #    respaldo automático de euskadi.py si Open Data Euskadi se cae).
    if eea.EEA_ENABLED:
        try:
            cerca = eea.nearest_stations(lat, lon)
            if cerca:
                off, src = eea.fetch_official_series(
                    hours, lat=lat, lon=lon, stations=cerca)
                if off:
                    meta["provider"] = "eea"
                    meta["stations"] = [
                        {"name": s["eoi"], "dist_km": s["dist_km"],
                         "country": s["pais"]} for s in cerca]
                    return off, src, meta
        except Exception as e:
            log.warning("referencia EEA fallo en %s: %s", geo3, e)

    return {}, {}, meta

def confidence_label(c):
    """
    Devuelve 'fiable' | 'dudoso' | 'no_fiable' | 'sin_referencia' para una
    metrica, a partir de su comparacion con CAMS (rho + sesgo + nº de pares).
    Reglas:
      - correlacion negativa fuerte (rho <= -CONF_RHO_FAIR) -> no_fiable
        (el sensor se mueve al reves que la referencia: sintoma claro de fallo)
      - rho alto y sesgo contenido -> fiable
      - rho bajo o sesgo enorme -> no_fiable
      - intermedio -> dudoso
    """
    if not c or c.get("spearman_rho") is None or c.get("n", 0) < CONF_MIN_N:
        return "sin_referencia"
    rho = c["spearman_rho"]
    bias = abs(c["bias_pct"]) if c.get("bias_pct") is not None else 0.0
    if rho <= -CONF_RHO_FAIR:
        return "no_fiable"
    if rho >= CONF_RHO_GOOD and bias <= CONF_BIAS_FAIR:
        return "fiable"
    if rho < CONF_RHO_FAIR or bias > CONF_BIAS_BAD:
        return "no_fiable"
    return "dudoso"

def build_confidence(comp):
    """Mapa metrica -> {label, rho, bias_pct} a partir de la comparacion."""
    out = {}
    if not comp:
        return out
    for m, c in comp.items():
        if m.startswith("_"):
            continue
        out[m] = {"label": confidence_label(c),
                  "spearman_rho": c.get("spearman_rho"),
                  "bias_pct": c.get("bias_pct"),
                  "n": c.get("n")}
    return out

def merge_confidence(cams_conf, official_conf, official_source="oficial"):
    """
    Combina la confianza de CAMS y de la estacion oficial tomando, por metrica,
    la MEJOR correlacion de las dos (la referencia mas favorable). Asi un sensor
    no se penaliza por no captar picos locales de la cabina si sigue la tendencia
    regional (CAMS), ni al reves. Anota que referencia se uso: 'cams', 'euskadi'
    u 'openaq'.
    """
    # Se compara por CALIDAD DEL VEREDICTO y solo se desempata por rho.
    # Antes se elegia por rho a secas, y eso daba veredictos peores: con PM2.5,
    # las estaciones oficiales decian 'fiable' (rho 0,64, sesgo -19%) pero
    # ganaba CAMS con 'dudoso' por tener un rho algo mayor y un sesgo mucho
    # peor. En empate gana la oficial: es una cabina real del mismo aire.
    _rango = {"fiable": 3, "dudoso": 2, "no_fiable": 1, "sin_referencia": 0}
    out = dict(cams_conf or {})
    for m, oc in (official_conf or {}).items():
        cc = out.get(m)
        o_rho = abs(oc.get("spearman_rho") or 0)
        c_rho = abs(cc.get("spearman_rho") or 0) if cc else -1
        o_r = _rango.get(oc.get("label"), 0)
        c_r = _rango.get(cc.get("label"), 0) if cc else -1
        if cc is None or (o_r, o_rho) >= (c_r, c_rho):
            out[m] = dict(oc)
            out[m]["source"] = official_source
        else:
            out[m] = dict(cc)
            out[m]["source"] = "cams"
    # marca las que solo tenian CAMS
    for m, cc in out.items():
        cc.setdefault("source", "cams")
    return out

def pm_corrections(comp, basis="CAMS"):
    """
    Factor de correccion por metrica de PM (acerca el sensor a la referencia).
    Solo para metricas configuradas y con correlacion suficiente.

    Estimador (desde 1.4.0): la MEDIANA de los cocientes horarios ref/sensor
    que calcula compare_with_reference(), con su IC 95 %. El estimador antiguo
    —reference_mean / sensor_mean— usaba las ~46 parejas horarias para
    calcular dos numeros y dividirlos, y con niveles de PM de ~5 ug/m3 ese
    cociente de medias oscilaba sin que cambiara nada fisico: +23,5 % un dia,
    -17,5 % cuatro dias despues, y la banda del detector de deriva salia 42
    veces mas ancha que el factor. Se sigue publicando como 'factor_medias'
    para poder comparar y para no romper la serie historica.

    'basis' dice contra que referencia se calculo. Importa: con CAMS salia
    factor 0,664 para PM2.5 (reduciendo un sensor que YA subestima un 19%),
    mientras que contra las cabinas oficiales sale ~1,23. Cuando hay estacion
    oficial, el factor se recalcula con ella.
    """
    out = {}
    if not (PM_CORRECTION_ENABLED and comp):
        return out
    for m in PM_CORRECTION_METRICS:
        c = comp.get(m)
        if not c or c.get("spearman_rho") is None:
            continue
        if c["spearman_rho"] < PM_CORRECTION_MIN_RHO:
            continue
        sm = c.get("sensor_mean"); rm = c.get("reference_mean")
        f_medias = round(rm / sm, 3) if (sm and rm and sm > 0) else None
        f_med = c.get("factor_mediana")
        if f_med is None and f_medias is None:
            continue
        if f_med is not None:
            entry = {"factor": f_med,
                     "metodo": "mediana_ratios_horarios",
                     "ci95": c.get("factor_ci95"),
                     # el estimador antiguo, para comparar los dos y para que
                     # la serie historica pm_factor_<m> no cambie de definicion
                     "factor_medias": f_medias,
                     # horas emparejadas con que se calculo: un dia con 6
                     # horas no deberia pesar igual que uno con 24, y hay que
                     # guardarlo para poder COMPROBAR si el ruido del factor
                     # se concentra en los dias de poca cobertura
                     "pairs": int(c.get("n") or 0),
                     "ratios_n": c.get("ratios_n"),
                     "basis": f"mediana(ref/sensor por hora) vs {basis}"}
            ci = c.get("factor_ci95") or []
            if (len(ci) == 2 and ci[0] and ci[0] > 0
                    and ci[1] / ci[0] > PM_FACTOR_CI_MAX):
                entry["incierto"] = True
                entry["nota"] = (
                    "IC95 [%s, %s]: el factor de esta ventana se conoce mal "
                    "(anchura x%.2f, umbral x%g). Se publica y se aplica "
                    "igual, pero no apoyes decisiones en el valor corregido "
                    "de hoy." % (ci[0], ci[1], ci[1] / ci[0],
                                 PM_FACTOR_CI_MAX))
            out[m] = entry
        else:
            out[m] = {"factor": f_medias,
                      "metodo": "cociente_de_medias",
                      "factor_medias": f_medias,
                      "pairs": int(c.get("n") or 0),
                      "nota": ("menos de %d cocientes horarios validos: se usa "
                               "el estimador antiguo (cociente de medias), que "
                               "con pocos datos es aun menos fiable."
                               % PM_FACTOR_MIN_RATIOS),
                      "basis": f"reference_mean/sensor_mean vs {basis}"}
    return out

# ── Mejora 2: corrección de PM dependiente de la humedad ────────────────────
# Los sensores ópticos inflan la lectura con humedad alta (las partículas
# absorben agua). Ajustamos por mínimos cuadrados: ref ≈ a·PM + b·HR + c,
# y comparamos contra el modelo simple de factor para quedarnos con el mejor.
def humidity_pm_model(series_clean, ref_map, metric):
    if metric not in series_clean or "hum" not in series_clean or not ref_map:
        return None
    t_pm, v_pm = series_clean[metric]
    hum_map = {int(t // 3600) * 3600: v
               for t, v in zip(*series_clean["hum"])}
    rows = []
    for ti, vi in zip(t_pm, v_pm):
        h = int(ti // 3600) * 3600
        if h in hum_map and h in ref_map:
            rows.append((float(vi), float(hum_map[h]), float(ref_map[h])))
    if len(rows) < 24:      # exige al menos un día de horas comunes
        return None
    A = np.array([[r[0], r[1], 1.0] for r in rows])
    y = np.array([r[2] for r in rows])
    try:
        coef, *_ = np.linalg.lstsq(A, y, rcond=None)
    except np.linalg.LinAlgError:
        return None
    a, b, c = (float(x) for x in coef)
    if a <= 0:              # sin sentido físico: descarta
        return None
    pred = A @ coef
    rmse_rh = float(np.sqrt(np.mean((pred - y) ** 2)))
    # modelo simple (factor) sobre las MISMAS horas, para comparar en igualdad
    mean_pm = float(np.mean(A[:, 0]))
    f = float(np.mean(y) / mean_pm) if mean_pm > 0 else None
    rmse_lin = (float(np.sqrt(np.mean((A[:, 0] * f - y) ** 2)))
                if f else None)
    better = rmse_lin is not None and rmse_rh < rmse_lin * 0.95  # mejora >5%
    return {
        "coef": {"a_pm": round(a, 3), "b_rh": round(b, 3), "c": round(c, 2)},
        "n": len(rows),
        "rmse_rh_model": round(rmse_rh, 2),
        "rmse_factor_model": round(rmse_lin, 2) if rmse_lin else None,
        "better_than_factor": bool(better),
    }


def apply_humidity_correction(model, pm_last, rh_last):
    """Último valor corregido con el modelo lineal de humedad (nunca negativo)."""
    if not model or pm_last is None or rh_last is None:
        return None
    co = model["coef"]
    v = co["a_pm"] * pm_last + co["b_rh"] * rh_last + co["c"]
    return round(max(0.0, v), 2)


def apply_malm_correction(pm_val, rh_pct):
    """
    P1.2: Corrección de PM por humedad con la fórmula EPA/Malm & Hand,
    usada por la red PurpleAir y recomendada por EPA para sensores ópticos.
    La relación es superlineal cerca del punto de delicuescencia (~80% HR),
    especialmente relevante en climas húmedos como el Cantábrico.
    PM_corr = PM / (1 + k * HR/(100-HR))
    k=0.24 para HR < 80%,  k=0.52 para HR >= 80%
    """
    if pm_val is None or rh_pct is None or rh_pct >= 100:
        return None
    k = 0.52 if rh_pct >= 80 else 0.24
    denom = 1.0 + k * rh_pct / (100.0 - rh_pct)
    return round(max(0.0, pm_val / denom), 2)


# ── Mejora 1: validación cruzada entre sensores (consenso de vecinos) ───────
# Cada sensor se coteja contra la MEDIANA de los demás sensores de su zona.
# Detecta averías sin referencia externa y valida métricas que ninguna
# referencia cubre (ruido, CO2). Una sola consulta InfluxDB (GROUP BY mac).
def fetch_series_by_sensor(geo3, hours):
    """{ mac: { metric: {hora_epoch: valor} } }, con rango físico aplicado."""
    sel = ", ".join(f'mean("{m}") AS "{m}"' for m in METRICS)
    q = (f'SELECT {sel} FROM "{MEASUREMENT}" '
         f"WHERE \"geo3\" = '{geo3}' AND time > now() - {hours}h "
         f'GROUP BY time(1h), "mac" fill(none)')
    c = influx_client()
    out = {}
    try:
        res = c.query(q, epoch="s")
        for (meas, tags), pts in res.items():
            mac = (tags or {}).get("mac")
            if not mac:
                continue
            d = out.setdefault(mac, {})
            for p in pts:
                t = int(p["time"])
                for m in METRICS:
                    v = p.get(m)
                    if v is None:
                        continue
                    rng = METRICS[m].get("range")
                    if rng and not (rng[0] <= v <= rng[1]):
                        continue
                    d.setdefault(m, {})[t] = float(v)
    finally:
        c.close()
    return out


# metricas en escala logaritmica: el sesgo se mide en dB, no en porcentaje
LOG_METRICS = set(m.strip() for m in os.getenv("LOG_METRICS", "db").split(",")
                  if m.strip())
CROSS_MIN_SENSORS = int(os.getenv("CROSS_MIN_SENSORS", "3"))
CROSS_MIN_N = int(os.getenv("CROSS_MIN_N", "12"))
# Distancia máxima entre sensores para el consenso local (issue #9).
# geo3 = 3 chars ≈ 156 km; nodos a 20 km no miden el mismo aire.
CROSS_MAX_KM = float(os.getenv("CROSS_MAX_KM", "5.0"))

class ValidacionNoDisponible(RuntimeError):
    """La validación cruzada no se puede hacer: falla la consulta de
    posiciones. No es lo mismo que «no hay pares» (eso es una respuesta)."""


def _distancia_km(p1, p2):
    """Haversine entre dos (lat, lon) en grados, R = 6371 km. Misma expresión
    que tenía _sensor_distance(): da los mismos valores, bit a bit."""
    (la1, lo1), (la2, lo2) = p1, p2
    R = 6371.0
    dla, dlo = math.radians(la2 - la1), math.radians(lo2 - lo1)
    a = math.sin(dla/2)**2 + math.cos(math.radians(la1)) * math.cos(math.radians(la2)) * math.sin(dlo/2)**2
    return 2 * R * math.asin(math.sqrt(a))


_POS_LOTE = 50      # MAC por consulta de posiciones (una zona tiene ~10)


def _posiciones_sensores(macs):
    """
    Última posición de cada MAC: last("geo") de las últimas 48 h, agrupado por
    "mac". Es la misma selección que hacía la consulta individual por sensor
    (1.7.0 y anteriores): ventana de 48 h sea cual sea la del análisis, y SIN
    filtrar por zona, así que si un sensor cambió de zona cuenta su última
    posición global. Una consulta por cada _POS_LOTE MAC, no una por pareja.

    Devuelve (posiciones {mac: (lat, lon)}, malas {mac: motivo}), con motivo
    "sin_posicion" (ningún geo en 48 h) o "geohash_invalido".
    Si la consulta falla, lanza ValidacionNoDisponible.
    """
    macs = list(dict.fromkeys(macs))
    pos, malas = {}, {}
    c = None
    try:
        c = influx_client()
        for i in range(0, len(macs), _POS_LOTE):
            lote = macs[i:i + _POS_LOTE]
            cond = " OR ".join(
                "\"mac\" = '%s'" % str(m).replace("\\", "\\\\").replace("'", "\\'")
                for m in lote)
            q = (f'SELECT last("geo") AS geo FROM "{MEASUREMENT}" '
                 f'WHERE ({cond}) AND time > now() - 48h GROUP BY "mac"')
            for (_m, tags), pts in c.query(q).items():
                mac = (tags or {}).get("mac")
                if mac not in lote:
                    continue
                g = next(iter(pts), {}).get("geo")
                if not g:
                    continue
                try:
                    pos[mac] = geohash_center(g)
                except Exception:
                    malas[mac] = "geohash_invalido"
    except Exception as e:
        raise ValidacionNoDisponible(
            f"consulta de posiciones fallida: {type(e).__name__}: {e}") from e
    finally:
        if c is not None:
            try:
                c.close()
            except Exception:
                pass
    for m in macs:
        if m not in pos and m not in malas:
            malas[m] = "sin_posicion"
    return pos, malas


def _vecinos(pos, macs):
    """Vecinos de cada MAC a <= CROSS_MAX_KM. Una distancia por pareja no
    ordenada y relación simétrica; un sensor sin posición no tiene vecinos
    ni es vecino de nadie."""
    vec = {m: set() for m in macs}
    con_pos = [m for m in macs if m in pos]
    for i, a in enumerate(con_pos):
        for b in con_pos[i + 1:]:
            if _distancia_km(pos[a], pos[b]) <= CROSS_MAX_KM:
                vec[a].add(b)
                vec[b].add(a)
    return vec


def cross_sensor_validation(geo3, hours):
    """
    Para cada métrica medida por >= CROSS_MIN_SENSORS sensores, coteja cada
    sensor contra la mediana de los DEMÁS (consenso), hora a hora.
    Etiquetas: coherente / dudoso / divergente / sin_pares.
    """
    data = fetch_series_by_sensor(geo3, hours)
    if len(data) < CROSS_MIN_SENSORS:
        return None
    names = _sensor_names()
    # métricas con suficientes sensores y varianza real
    metric_sensors = {}
    for mac, mm in data.items():
        for m, pts in mm.items():
            if len(pts) >= CROSS_MIN_N and np.std(list(pts.values())) > 1e-9:
                metric_sensors.setdefault(m, []).append(mac)
    evaluated = [m for m, macs in metric_sensors.items()
                 if len(macs) >= CROSS_MIN_SENSORS]
    if not evaluated:
        return None
    # Posiciones y vecinos UNA vez por validación (P0, 1.8.0). Antes se
    # consultaban dos posiciones por pareja, hora y métrica: ~43.000 consultas
    # por validación en una zona de 10 sensores, para 45 distancias fijas.
    participantes = list(dict.fromkeys(
        mac for m in evaluated for mac in metric_sensors[m]))
    pos, sin_pos = _posiciones_sensores(participantes)
    if sin_pos:
        for motivo in sin_pos.values():
            _metr_suma("incidencias", motivo)
        log.info("validacion cruzada %s: %d sensor(es) sin posicion valida, "
                 "fuera de las parejas: %s", geo3, len(sin_pos),
                 ", ".join(f"{names.get(k, k[-6:])} ({v})"
                           for k, v in sin_pos.items()))
    vecinos = _vecinos(pos, participantes)
    sensors_out = {}
    notes = []
    notes_en = []
    for m in evaluated:
        macs = metric_sensors[m]
        for mac in macs:
            mine = data[mac][m]
            pairs = []
            for h, v in mine.items():
                others = [data[o][m][h] for o in macs
                          if o != mac and h in data[o][m]
                          and o in vecinos[mac]]
                if len(others) >= 2:      # consenso necesita >=2 vecinos
                    pairs.append((v, float(np.median(others))))
            if len(pairs) < CROSS_MIN_N:
                label, det = "sin_pares", {"n": len(pairs)}
            else:
                sv = np.array([p[0] for p in pairs])
                cv = np.array([p[1] for p in pairs])
                rho, _p = sps.spearmanr(sv, cv)
                rho = float(rho) if rho == rho else 0.0
                cm = float(np.mean(cv))
                dif_db = float(np.mean(sv - cv))
                if m in LOG_METRICS:
                    # El ruido va en dB: una escala logaritmica con cero
                    # arbitrario. Medir el sesgo como porcentaje del nivel medio
                    # no significa nada, y con los umbrales de concentracion
                    # (150/300 %) un nodo de ruido no podia salir divergente
                    # NUNCA: con un consenso de 40 dB, el 300 % exige una
                    # diferencia de 120 dB, o sea leer 160 dB, por encima del
                    # rango fisico. Ademas la rho de Spearman es ciega a un
                    # desplazamiento constante (el mismo patron desplazado
                    # 42 dB da rho = 1,000), que es justo el fallo tipico de un
                    # microfono. Asi que aqui manda la diferencia en dB.
                    a = abs(dif_db)
                    if a > acustica.ACU_DIV_DB or rho < 0.2:
                        label = "divergente"
                    elif a <= acustica.ACU_COH_DB and rho >= 0.5:
                        label = "coherente"
                    else:
                        label = "dudoso"
                    det = {"rho_consenso": round(rho, 2),
                           "dif_db": round(dif_db, 1),
                           "umbral_coherente_db": acustica.ACU_COH_DB,
                           "umbral_divergente_db": acustica.ACU_DIV_DB,
                           "n": len(pairs)}
                else:
                    bias_pct = (round(100.0 * dif_db / cm, 1)
                                if cm > 0 else None)
                    if rho >= 0.5 and (bias_pct is None or abs(bias_pct) <= 150):
                        label = "coherente"
                    elif rho < 0.2 or (bias_pct is not None
                                       and abs(bias_pct) > 300):
                        label = "divergente"
                    else:
                        label = "dudoso"
                    det = {"rho_consenso": round(rho, 2), "bias_pct": bias_pct,
                           "n": len(pairs)}
            s = sensors_out.setdefault(mac, {"name": names.get(mac, mac[-6:]),
                                             "labels": {}, "detail": {}})
            s["labels"][m] = label
            s["detail"][m] = det
            if label == "divergente":
                lbl = METRICS.get(m, {}).get("label", m)
                lbl_en = _etq(m, en=True)
                if m in LOG_METRICS:
                    notes.append(f"{s['name']}: {lbl} divergente del consenso "
                                 f"local ({det.get('dif_db'):+} dB, "
                                 f"rho={det.get('rho_consenso')})")
                    notes_en.append(f"{s['name']}: {lbl_en} diverges from the "
                                    f"local consensus ({det.get('dif_db'):+} dB, "
                                    f"rho={det.get('rho_consenso')})")
                else:
                    notes.append(f"{s['name']}: {lbl} divergente del consenso "
                                 f"local (rho={det.get('rho_consenso')}, "
                                 f"sesgo {det.get('bias_pct')}%)")
                    notes_en.append(f"{s['name']}: {lbl_en} diverges from the "
                                    f"local consensus (rho={det.get('rho_consenso')}, "
                                    f"bias {det.get('bias_pct')}%)")
    out = {"metrics_evaluated": evaluated, "min_sensors": CROSS_MIN_SENSORS,
           "sensors": sensors_out, "notes": notes or None,
           "notes_en": notes_en or None,
           "excluded": _cross_excluded(data, sensors_out, names) or None}
    if sin_pos:
        # solo si hay alguno: con todas las posiciones bien, la salida es la
        # de siempre
        out["positions_missing"] = {
            k: {"name": names.get(k, k[-6:]), "reason": v}
            for k, v in sin_pos.items()}
    return out


def _cross_excluded(data, sensors_out, names):
    """Sensores presentes pero no evaluables, con el motivo (diagnóstico)."""
    out = {}
    for mac, mm in data.items():
        if mac in sensors_out:
            continue
        has_signal = any(
            len(p) >= CROSS_MIN_N and np.std(list(p.values())) > 1e-9
            for p in mm.values())
        if not has_signal:
            reason = ("sin variacion o sin datos validos en la ventana "
                      "(valores constantes/fuera de rango: posible averia)")
        else:
            reason = "sus metricas no las comparten >=3 sensores"
        out[mac] = {"name": names.get(mac, mac[-6:]), "reason": reason}
    return out


# ── Mejora 3: rosa de contaminación (concentración según dirección viento) ──
import calendar as _calendar
_wind_cache = {}
ROSE_SECTORS = ["N", "NE", "E", "SE", "S", "SO", "O", "NO"]
ROSE_CALM_KMH = float(os.getenv("ROSE_CALM_KMH", "5"))

def fetch_wind_series(geo3, hours, lat=None, lon=None):
    """
    P1.1: Viento horario pasado usando la Historical Forecast API de Open-Meteo
    (inicializada con observaciones reales, más precisa que el pronóstico simple).
    También recoge precipitación y presión para correlación PM (P2.5).
    Devuelve {hora_epoch: (vel_kmh, dir_deg, precip_mm, pres_hpa)}.
    Sin lat/lon, en el centro de la celda geo3 (como siempre); con ellos, en
    ese punto (/punto-debug).
    """
    if lat is None or lon is None:
        lat, lon = geohash_center(geo3)
    key = (geo3, int(hours), round(lat, 3), round(lon, 3))
    now_t = time.time()
    hit = _wind_cache.get(key)
    if hit and now_t - hit[0] < WEATHER_CACHE_TTL:
        return hit[1]
    params = {
        "latitude": round(lat, 4), "longitude": round(lon, 4),
        "hourly": "wind_speed_10m,wind_direction_10m,precipitation,surface_pressure",
        "wind_speed_unit": "kmh", "timezone": "UTC"
    }
    if hours <= 7 * 24:
        params.update({"past_days": min(7, max(2, int(hours / 24) + 1)),
                       "forecast_days": 1})
    else:
        # Mas de una semana (las rosas de 30 dias): por fechas. La API es la
        # misma que la de prevision y admite start_date/end_date; hoy incluido
        hoy = _dt.datetime.now(_dt.timezone.utc).date()
        desde = hoy - _dt.timedelta(days=int(hours / 24) + 1)
        params.update({"start_date": desde.isoformat(),
                       "end_date": hoy.isoformat()})
    # P1.1: Historical Forecast API (datos casi idénticos a observaciones reales)
    r = requests.get(OPEN_METEO_HIST_URL, params=params, timeout=30)
    r.raise_for_status()
    hly = r.json().get("hourly", {})
    out = {}
    for s, spd, deg, prec, pres in zip(
            hly.get("time", []),
            hly.get("wind_speed_10m", []),
            hly.get("wind_direction_10m", []),
            hly.get("precipitation", []) or [None] * 9999,
            hly.get("surface_pressure", []) or [None] * 9999):
        if spd is None or deg is None:
            continue
        try:
            ep = _calendar.timegm(time.strptime(s, "%Y-%m-%dT%H:%M"))
        except ValueError:
            continue
        out[ep] = (float(spd), float(deg),
                   float(prec) if prec is not None else None,
                   float(pres) if pres is not None else None)
    _wind_cache[key] = (now_t, out)
    return out


def pollution_rose(geo3, hours, series_clean, metrics=("pm25", "pm10"),
                   lat=None, lon=None):
    """
    Media de concentración por sector de viento (8 sectores + calma).
    Señala de dónde viene la contaminación. Solo métricas con confianza
    razonable (PM); los gases no fiables no se incluyen. lat/lon: dónde se
    pide el viento (por defecto, el centro de la celda geo3).
    """
    try:
        wind = fetch_wind_series(geo3, hours, lat=lat, lon=lon)
    except requests.RequestException as e:
        log.warning("viento histórico no disponible para %s: %s", geo3, e)
        return None
    if not wind:
        return None
    rose = {}
    note = None
    note_en = None
    for m in metrics:
        if m not in series_clean:
            continue
        t, v = series_clean[m]
        acc, calm = {}, []
        for ti, vi in zip(t, v):
            h = int(ti // 3600) * 3600
            w = wind.get(h)
            if not w:
                continue
            spd, deg = w[0], w[1]   # (vel, dir, precip, pres) -> solo vel+dir
            if spd < ROSE_CALM_KMH:
                calm.append(float(vi))
                continue
            sector = ROSE_SECTORS[int((deg + 22.5) // 45) % 8]
            acc.setdefault(sector, []).append(float(vi))
        entry = {s: {"mean": round(float(np.mean(vals)), 1), "n": len(vals)}
                 for s, vals in acc.items()}
        if calm:
            entry["calma"] = {"mean": round(float(np.mean(calm)), 1),
                              "n": len(calm)}
        if entry:
            rose[m] = entry
    if not rose:
        return None
    # nota interpretativa sobre PM2.5 (la métrica fiable)
    pm = rose.get("pm25") or rose.get("pm10")
    if pm:
        sectors = {s: d for s, d in pm.items() if s != "calma" and d["n"] >= 3}
        if len(sectors) >= 2:
            allv = [d["mean"] for d in sectors.values()]
            top = max(sectors.items(), key=lambda kv: kv[1]["mean"])
            overall = float(np.mean(allv))
            # exige ratio 1.5x Y diferencia absoluta relevante (>=2 µg/m³),
            # para no generar notas absurdas con concentraciones ínfimas
            if (overall > 0 and top[1]["mean"] >= 1.5 * overall
                    and top[1]["mean"] - overall >= 2.0):
                mkey = "pm25" if "pm25" in rose else "pm10"
                lbl = METRICS.get(mkey, {}).get("label", mkey)
                note = (f"{lbl} notablemente más alto con viento del "
                        f"{top[0]} ({top[1]['mean']} de media en "
                        f"{top[1]['n']} h, frente a {round(overall,1)} "
                        f"del conjunto): posible fuente en esa dirección.")
                note_en = (f"{_etq(mkey, en=True)} notably higher with wind "
                           f"from the {rumbo_en(top[0])} ({top[1]['mean']} "
                           f"on average over {top[1]['n']} h, against "
                           f"{round(overall,1)} overall): possible source in "
                           f"that direction.")
    return {"sectors": rose, "calm_threshold_kmh": ROSE_CALM_KMH,
            "note": note, "note_en": note_en}


# ── Rosas de frecuencia para la web ─────────────────────────────────────────
# pollution_rose() da la concentracion MEDIA por sector (8 + calma) y alimenta
# la nota de texto. La web dibuja ademas las rosas clasicas de las plataformas
# de redes de calidad del aire (las de openair: pollutionRose y windRose):
#   - rosa de contaminacion: cada petalo es el % de horas con viento de ese
#     sector, pintado por tramos del ICA segun el PM medido en esas horas;
#   - rosa de vientos: lo mismo, con tramos de velocidad (escala Beaufort).
# 16 sectores de 22,5 grados; la calma (por debajo de ROSA_CALMA_MS) va en el
# centro. Todo en % del total de horas, calma incluida: los petalos y la calma
# suman 100.
ROSA16 = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
          "S", "SSO", "SO", "OSO", "O", "ONO", "NO", "NNO"]
ROSA_CALMA_MS = float(os.getenv("ROSA_CALMA_MS", "0.5"))
ROSA_VENTANAS_H = tuple(int(x) for x in
                        os.getenv("ROSA_VENTANAS_H", "168,720").split(",")
                        if x.strip())
ROSA_TTL = int(os.getenv("ROSA_TTL", "10800"))     # se recalculan cada 3 h
# Indice Nacional de Calidad del Aire (Orden TEC/351/2019, metodologia de la
# Resolucion de 2 de septiembre de 2020): limite superior de cada categoria,
# en µg/m3. El ICA oficial usa la media movil de 24 h de PM; aqui se clasifica
# cada HORA, que es lo que se puede asociar a un viento. Por encima del ultimo
# limite el ICA considera el dato erroneo: se cuenta aparte y no se pinta.
ICA_CATEGORIAS = ["buena", "razonablemente_buena", "regular",
                  "desfavorable", "muy_desfavorable",
                  "extremadamente_desfavorable"]
ICA_LIMITES = {"pm25": [10, 20, 25, 50, 75, 800],
               "pm10": [20, 40, 50, 100, 150, 1200]}
# Escala Beaufort en m/s (OMM), con los nombres que usa AEMET
BEAUFORT = [(0.5, 1.6, "ventolina"), (1.6, 3.4, "flojito"),
            (3.4, 5.5, "flojo"), (5.5, 8.0, "bonancible"),
            (8.0, 10.8, "fresquito"), (10.8, None, "fresco_o_mas")]
_rosas_cache = {}


def _sector16(deg):
    """Sector de 22,5 grados centrado en su rumbo: N = 348,75..11,25."""
    return int(((float(deg) % 360.0) + 11.25) // 22.5) % 16


def _tramo(v, limites):
    """Indice del tramo (limites superiores, inclusive); None si se pasa."""
    for i, lim in enumerate(limites):
        if v <= lim:
            return i
    return None


def rosas_frecuencia(series_clean, wind, desde=None, metricas=("pm25", "pm10")):
    """
    Rosa de vientos y rosas de contaminacion de UNA ventana, en % de horas.
    wind = {epoch_hora: (vel_kmh, dir_grados, ...)}; series_clean = {m: (t, v)};
    'desde' recorta la ventana (la corta se saca de la larga). Por rosa:
    horas, calma_pct, pct[16 sectores][tramos]; las de PM, ademas, el reparto
    de la calma por tramo y las horas fuera de la escala del ICA.
    """
    calma_kmh = ROSA_CALMA_MS * 3.6
    horas = {h: w for h, w in wind.items()
             if (desde is None or h >= desde)
             and w[0] is not None and w[1] is not None}
    r2 = lambda x, n: round(100.0 * x / n, 2)
    out = {}
    if horas:
        mat = [[0] * len(BEAUFORT) for _ in range(16)]
        calma = 0
        for w in horas.values():
            if w[0] < calma_kmh:
                calma += 1
                continue
            ms = w[0] / 3.6
            c = next(i for i, (_lo, hi, _n) in enumerate(BEAUFORT)
                     if hi is None or ms < hi)
            mat[_sector16(w[1])][c] += 1
        n = len(horas)
        out["viento"] = {"horas": n, "calma_pct": r2(calma, n),
                         "pct": [[r2(x, n) for x in fila] for fila in mat]}
    for m in metricas:
        if m not in series_clean or m not in ICA_LIMITES:
            continue
        lim = ICA_LIMITES[m]
        por_hora = {}
        t, v = series_clean[m]
        for ti, vi in zip(t, v):
            h = int(ti // 3600) * 3600
            if h in horas:
                por_hora.setdefault(h, []).append(float(vi))
        mat = [[0] * len(lim) for _ in range(16)]
        calma = [0] * len(lim)
        fuera = n = 0
        for h, vals in por_hora.items():
            c = _tramo(sum(vals) / len(vals), lim)
            if c is None:
                fuera += 1
                continue
            n += 1
            w = horas[h]
            if w[0] < calma_kmh:
                calma[c] += 1
            else:
                mat[_sector16(w[1])][c] += 1
        if n:
            out[m] = {"horas": n, "calma_pct": r2(sum(calma), n),
                      "calma_pct_por_tramo": [r2(x, n) for x in calma],
                      "pct": [[r2(x, n) for x in fila] for fila in mat],
                      "horas_fuera_de_escala": fuera}
    return out


def rosas_publicables(geo3, fresco=False):
    """
    Rosas de la zona para la web, en cada ventana de ROSA_VENTANAS_H (7 y 30
    dias), con el viento en _punto_ref (los sensores). SOLO LECTURA: limpia
    las series como el analisis pero sin grabar en el historico ESOD. Una
    consulta y una peticion de viento por zona cada ROSA_TTL: la ventana corta
    sale de la larga. Si la peticion larga de viento falla, publica al menos
    la semana.
    """
    ahora = time.time()
    hit = _rosas_cache.get(geo3)
    if hit and not fresco and ahora - hit[0] < ROSA_TTL:
        return hit[1]
    if not ROSA_VENTANAS_H:
        return None
    hmax = max(ROSA_VENTANAS_H)
    plat, plon = _punto_ref(geo3)
    wind, h_viento = None, hmax
    try:
        wind = fetch_wind_series(geo3, hmax, lat=plat, lon=plon)
    except Exception as e:
        log.warning("rosas: viento de %d h no disponible en %s: %s",
                    hmax, geo3, e)
    if not wind and hmax > 168:
        try:
            wind = fetch_wind_series(geo3, 168, lat=plat, lon=plon)
            h_viento = 168
        except Exception as e:
            log.warning("rosas: tampoco la semana en %s: %s", geo3, e)
    # la API devuelve tambien la prevision de hoy: solo horas ya pasadas
    hora = int(ahora // 3600) * 3600
    wind = {h: w for h, w in (wind or {}).items() if h <= hora}
    if not wind:
        _rosas_cache[geo3] = (ahora, None)
        return None
    try:
        series = _series_limpias_lectura(geo3, min(hmax, h_viento))
    except Exception as e:
        log.warning("rosas: series no disponibles en %s: %s", geo3, e)
        series = {}
    ventanas = {}
    for hv in sorted(ROSA_VENTANAS_H):
        if hv > h_viento:
            continue
        # exactamente hv horas, la actual incluida
        r = rosas_frecuencia(series, wind, desde=hora - (hv - 1) * 3600)
        if r:
            clave = f"{hv // 24}d" if hv % 24 == 0 else f"{hv}h"
            ventanas[clave] = r
    res = None
    if ventanas:
        res = {"punto": {"lat": round(plat, 4), "lon": round(plon, 4)},
               "sectores": ROSA16, "calma_ms": ROSA_CALMA_MS,
               "ica": {"categorias": ICA_CATEGORIAS, "limites": ICA_LIMITES},
               "beaufort": [{"desde": lo, "hasta": hi, "nombre": nm}
                            for lo, hi, nm in BEAUFORT],
               "ventanas": ventanas,
               "hasta": _dt.datetime.fromtimestamp(
                   hora, _dt.timezone.utc).strftime("%Y-%m-%dT%H:00Z")}
    _rosas_cache[geo3] = (ahora, res)
    return res


# ── Conversión de gases ppm -> µg/m³ (o mg/m³) ──────────────────────────────
def _zone_t_p(raw):
    """Media de T (°C) y P (hPa) medidas por la zona; estandar si faltan."""
    t_c = float(np.mean(raw["tmp"][1])) if "tmp" in raw and len(raw["tmp"][1]) else 25.0
    p_hpa = float(np.mean(raw["prs"][1])) if "prs" in raw and len(raw["prs"][1]) else 1013.25
    # sanea valores absurdos
    if not (-40 <= t_c <= 60): t_c = 25.0
    if not (800 <= p_hpa <= 1100): p_hpa = 1013.25
    return t_c, p_hpa

def convert_gases(raw):
    """
    Convierte in-place las series de gases de ppm a µg/m³ (CO a mg/m³):
      conc = ppm * factor * M / Vm,  con Vm = 22.414 * (T/273.15K) * (1013.25/P)
    Usa la T y P medias medidas por la propia zona (rigor: corrige por
    condiciones reales, no estandar). Devuelve dict con los factores usados.
    """
    t_c, p_hpa = _zone_t_p(raw)
    vm = 22.414 * ((t_c + 273.15) / 273.15) * (1013.25 / p_hpa)  # L/mol
    applied = {"t_c": round(t_c, 1), "p_hpa": round(p_hpa, 1),
               "molar_volume_l": round(vm, 3), "factors": {}}
    for gas, info in GAS_CONVERSION.items():
        if gas in raw:
            f = info["factor"] * info["molar_mass"] / vm
            t, v = raw[gas]
            raw[gas] = (t, v * f)
            applied["factors"][gas] = {"ppm_to": info["to"],
                                       "multiplier": round(f, 3)}
    return applied

# ── Análisis de zona (estadística + clima) ──────────────────────────────────
# ── P2.2: Índice europeo CAQI ─────────────────────────────────────────────────
# Common Air Quality Index (UE): usa medias de 24h de PM2.5 y PM10.
# Umbrales en µg/m³ (PM2.5): muy bajo <10, bajo 10-20, medio 20-25,
# alto 25-50, muy alto >50.  (PM10: ×2 aprox.)
CAQI_LEVELS = [
    (0,  10,  "muy bajo",  "#79BC6A"),
    (10, 20,  "bajo",      "#BBCF4C"),
    (20, 25,  "medio",     "#EEC20B"),
    (25, 50,  "alto",      "#F29305"),
    (50, 800, "muy alto",  "#E8416F"),
]

CAQI_EN = {"muy bajo": "very low", "bajo": "low", "medio": "medium",
           "alto": "high", "muy alto": "very high"}


def _caqi_label(val_pm25):
    for lo, hi, label, color in CAQI_LEVELS:
        if lo <= val_pm25 < hi:
            return {"value": round(val_pm25, 1), "label": label,
                    "label_en": CAQI_EN[label], "color": color}
    return {"value": round(val_pm25, 1), "label": "muy alto",
            "label_en": CAQI_EN["muy alto"], "color": "#E8416F"}

def compute_caqi(stats_by_metric):
    """P2.2: CAQI basado en la media de 24h de PM2.5 (y PM10 como referencia)."""
    pm25 = (stats_by_metric.get("pm25") or {}).get("mean")
    pm10 = (stats_by_metric.get("pm10") or {}).get("mean")
    if pm25 is None:
        return None
    out = {"pm25": _caqi_label(pm25)}
    if pm10 is not None:
        out["pm10"] = _caqi_label(pm10 / 2.0)  # normaliza al índice de PM2.5
    return out


# ── P2.3: Detección de episodios sostenidos ─────────────────────────────────
EPISODE_MIN_HOURS = int(os.getenv("EPISODE_MIN_HOURS", "2"))  # min duración
# Métricas que pueden formar un "episodio". Solo contaminantes y ruido: la
# humedad tiene umbral 80% y en Bilbao eso es un día normal, así que salían
# "episodios sostenidos de humedad" que no dicen nada de la calidad del aire.
# La temperatura queda fuera por el mismo motivo (es contexto, no episodio).
EPISODE_METRICS = set(m.strip() for m in os.getenv(
    "EPISODE_METRICS", "pm25,pm10,pm4,so2,no2,o3,nh3,co,co2,db").split(",")
    if m.strip())

def detect_episodes(series_clean, confidence=None):
    """
    P2.3: Detecta períodos sostenidos de alta concentración.
    Excluye métricas marcadas como no_fiable (misma lógica que las alertas).
    """
    confidence = confidence or {}
    episodes = []
    for m, (t, v) in series_clean.items():
        if m not in EPISODE_METRICS:
            continue
        if confidence.get(m, {}).get("label") == "no_fiable":
            continue
        th = THRESHOLDS.get(m)
        if not th or len(t) < EPISODE_MIN_HOURS:
            continue
        warn = th["warn"]
        # detectar rachas continuas sobre umbral
        in_ep = False; ep_start = None; ep_max = None; ep_vals = []
        for i in range(len(t)):
            over = float(v[i]) >= warn
            if over and not in_ep:
                in_ep = True; ep_start = int(t[i]); ep_vals = [float(v[i])]
                ep_max = float(v[i])
            elif over and in_ep:
                ep_vals.append(float(v[i]))
                ep_max = max(ep_max, float(v[i]))
            elif not over and in_ep:
                if len(ep_vals) >= EPISODE_MIN_HOURS:
                    episodes.append({
                        "metric": m,
                        "start_epoch": ep_start,
                        "duration_h": len(ep_vals),
                        "peak": round(ep_max, 2),
                        "mean": round(float(np.mean(ep_vals)), 2),
                        "threshold": warn,
                    })
                in_ep = False; ep_vals = []
        if in_ep and len(ep_vals) >= EPISODE_MIN_HOURS:
            episodes.append({
                "metric": m,
                "start_epoch": ep_start,
                "duration_h": len(ep_vals),
                "peak": round(ep_max, 2),
                "mean": round(float(np.mean(ep_vals)), 2),
                "threshold": warn,
            })
    return episodes or None


# ── P2.1: Perfil horario (media energética por hora del día) ─────────────────
def hourly_profile(series_clean):
    """
    P2.1: Para cada métrica, media por hora del día (0-23) sobre la ventana
    de análisis. Permite detectar patrones diurnos y calcular anomalías.
    """
    profile = {}
    for m, (t, v) in series_clean.items():
        buckets = {}
        for ti, vi in zip(t, v):
            h = int((ti % 86400) / 3600)
            buckets.setdefault(h, []).append(float(vi))
        if not buckets:
            continue
        profile[m] = {
            str(h): round(float(np.mean(vals)), 2)
            for h, vals in sorted(buckets.items())
        }
    return profile or None


# ── P2.5: Correlación PM con lluvia y presión ─────────────────────────────────
def env_correlations(series_clean, wind_data):
    """
    P2.5: Correlación de Spearman PM2.5 con:
    - Precipitación (lluvia lava partículas: correlación negativa esperada).
    - Tendencia de presión (presión subiendo = acumulación: correlación positiva).
    """
    if not wind_data or "pm25" not in series_clean:
        return None
    t_pm, v_pm = series_clean["pm25"]
    rain_pairs = []; pres_pairs = []
    p_vals = []
    for i, ti in enumerate(t_pm):
        h = int(ti // 3600) * 3600
        w = wind_data.get(h)
        if not w or len(w) < 3:
            continue
        _, _, prec, pres = w
        if prec is not None:
            rain_pairs.append((float(v_pm[i]), prec))
        if pres is not None:
            p_vals.append((int(ti), float(v_pm[i]), pres))
    out = {}
    if len(rain_pairs) >= 12:
        pm_r = np.array([x[0] for x in rain_pairs])
        rain = np.array([x[1] for x in rain_pairs])
        rho, p = sps.spearmanr(pm_r, rain)
        if rho == rho:
            out["pm25_vs_rain"] = {
                "spearman_rho": round(float(rho), 2),
                "p_value": round(float(p), 4),
                "n": len(rain_pairs),
                "note": ("lluvia lava PM (normal)" if rho < -0.2
                         else "sin efecto de lavado claro"),
                "note_en": ("rain washes out PM (normal)" if rho < -0.2
                            else "no clear washout effect"),
            }
    if len(p_vals) >= 12:
        # tendencia de presión: diferencia entre hora actual y 3h antes
        pres_trend = []
        for i in range(3, len(p_vals)):
            t0, pm0, ps0 = p_vals[i]
            _, _, ps_ant = p_vals[i - 3]
            pres_trend.append((pm0, ps0 - ps_ant))
        if len(pres_trend) >= 12:
            pm_p = np.array([x[0] for x in pres_trend])
            dp = np.array([x[1] for x in pres_trend])
            rho2, p2 = sps.spearmanr(pm_p, dp)
            if rho2 == rho2:
                out["pm25_vs_pressure_trend"] = {
                    "spearman_rho": round(float(rho2), 2),
                    "p_value": round(float(p2), 4),
                    "n": len(pres_trend),
                    "note": ("presion subiendo acumula PM" if rho2 > 0.2
                             else "sin efecto claro de presion"),
                    "note_en": ("rising pressure accumulates PM" if rho2 > 0.2
                                else "no clear pressure effect"),
                }
    return out or None


# ── P1.4: guardar factor PM en histórico semanalmente ─────────────────────────
def _save_pm_factor_history(geo3, pm_corrections_data, basis="desconocida",
                            mac=None):
    """
    P1.4: guarda el factor de corrección PM en la BD de análisis.

    'basis' dice CONTRA QUÉ se calculó el factor, y es imprescindible: esta
    función se llama DOS veces por ciclo, una con el factor derivado de CAMS y
    otra con el derivado de la cabina oficial, con los mismos tags. Sin
    distinguirlas, la mediana diaria mezclaba las dos bases —para pm25 de la
    zona ezt, ~0,664 de CAMS con ~1,233 de la cabina— y el resultado no
    significaba nada: ni el valor ni su variabilidad.

    Campos (desde 1.4.0, la misma lección aplicada al ESTIMADOR):
      pm_factor_<m>      cociente de medias, SIEMPRE. Es la definición con la
                         que se escribió todo el historial, así que cambiarla
                         en el mismo campo habría mezclado dos estimadores en
                         una serie, igual que antes se mezclaban dos bases.
      pm_factor_med_<m>  mediana de cocientes horarios (el estimador nuevo).
                         El detector de deriva se pasa a esta serie cuando
                         acumula DRIFT_MIN_DAYS días; hasta entonces sigue
                         juzgando la antigua.
      pm_fci_lo/hi_<m>   IC 95 % del estimador nuevo.
      pm_pairs_<m>       horas emparejadas de la ventana.

    Tag 'mac' (1.6.0): 'zona' para el analisis de zona y la mac del sensor
    para el de un sensor. El ciclo de publicacion analiza sensor a sensor y
    todos escribian con los mismos tags que la zona: la mediana diaria era
    la del sensor tipico del dia, cambiaba sola cuando un sensor se apagaba
    y la deriva de UN sensor se diluia entre los demas.
    """
    if not pm_corrections_data:
        return
    try:
        c = influx_client()
        c.switch_database(ANALYSIS_DB)
        fields = {}
        for m, info in pm_corrections_data.items():
            info = info or {}
            # la serie antigua conserva su definicion: cociente de medias
            f_old = info.get("factor_medias")
            if f_old is None and info.get("metodo") != "mediana_ratios_horarios":
                f_old = info.get("factor")
            if f_old is not None:
                fields[f"pm_factor_{m}"] = float(f_old)
            if info.get("metodo") == "mediana_ratios_horarios":
                fields[f"pm_factor_med_{m}"] = float(info["factor"])
                ci = info.get("ci95") or []
                if len(ci) == 2 and ci[0] is not None and ci[1] is not None:
                    fields[f"pm_fci_lo_{m}"] = float(ci[0])
                    fields[f"pm_fci_hi_{m}"] = float(ci[1])
            if f_old is not None or f"pm_factor_med_{m}" in fields:
                # cobertura del dia, para poder ponderar o filtrar despues
                pr = info.get("pairs")
                if pr:
                    fields[f"pm_pairs_{m}"] = float(pr)
        if fields:
            fields["geo3_tag"] = geo3
            c.write_points([{
                "measurement": "pm_factor_history",
                "tags": {"geo3": geo3, "basis": basis or "desconocida",
                         "mac": mac or "zona"},
                "fields": fields,
            }])
        c.close()
    except Exception as e:
        log.debug("no pude guardar factor PM para %s: %s", geo3, e)


def zone_statistics(geo3, hours, mac=None):
    agg_info = {}
    raw = fetch_zone_series(geo3, hours, mac=mac, info=agg_info)
    if not raw:
        return None
    conversion = convert_gases(raw)  # ppm -> µg/m³ (CO -> mg/m³) con T,P reales
    # CAMS, viento y rosa se piden aqui: en los sensores (ver _punto_ref)
    plat, plon = _punto_ref(geo3, mac=mac)
    series_clean = {}
    cleaning = {}
    stats_by_metric = {}
    skipped = []
    discarded = {}
    # ESOD-WH: repositorio histórico (fH) de esta zona/sensor. Una sola lectura
    # por ciclo, cacheada; si está vacío el rescate se apoya solo en la racha.
    hist = _esod_hist_load(geo3, mac)
    for m, (t, v) in raw.items():
        # el histórico se alimenta con lo que pasa el rango físico, antes del
        # MAD, para que contenga los episodios reales y no solo lo que el
        # filtro dejó pasar
        try:
            lo_m, hi_m = METRICS[m]["range"]
            ok_m = (v >= lo_m) & (v <= hi_m)
            _persistir(_esod_hist_save, geo3, mac, m, t[ok_m], v[ok_m])
        except Exception as e:
            log.debug("esod: histórico %s/%s no grabado: %s", geo3, m, e)
        tc, vc, info = clean_series(t, v, m, hist=hist)
        if len(vc) < 6:
            # Antes esto era un 'continue' mudo y la métrica se esfumaba sin
            # explicación. Caso real: el nodo de gases leía NH3 ~1518 µg/m³, el
            # filtro de rango (0-400) tiraba TODOS los puntos y el NH3
            # desaparecía del análisis sin que nada lo dijera.
            lo, hi = METRICS[m]["range"]
            n_raw = int(len(v))
            por_rango = info.get("dropped_range", 0)
            det = {
                "raw_points": n_raw,
                "kept": int(len(vc)),
                "dropped_range": por_rango,
                "dropped_outlier": info.get("dropped_outlier", 0),
                "valid_range": [lo, hi],
            }
            if n_raw:
                med = float(np.median(v))
                det["raw_median"] = round(med, 2)
                det["raw_min"] = round(float(np.min(v)), 2)
                det["raw_max"] = round(float(np.max(v)), 2)
                if por_rango >= max(1, int(n_raw * 0.9)):
                    det["reason"] = "fuera_de_rango_fisico"
                    lado = "por encima" if med > hi else "por debajo"
                    det["note"] = (
                        f"el sensor lee ~{med:g} {METRICS[m]['label']}, {lado} "
                        f"del rango físico {lo}-{hi}: se descarta todo. "
                        f"Revisa calibración o conversión de unidades.")
                    det["note_en"] = (
                        f"the sensor reads ~{med:g} {_etq(m, en=True)}, "
                        f"{'above' if med > hi else 'below'} the physical range "
                        f"{lo}-{hi}: all of it is discarded. Check the "
                        f"calibration or the unit conversion.")
                else:
                    det["reason"] = "pocos_datos_tras_limpieza"
                    det["note"] = (
                        f"solo {len(vc)} puntos válidos de {n_raw}: hacen falta "
                        f"6 para analizar.")
                    det["note_en"] = (
                        f"only {len(vc)} valid points out of {n_raw}: 6 are "
                        f"needed for the analysis.")
            else:
                det["reason"] = "sin_datos"
            discarded[m] = det
            log.info("zona %s: %s descartada (%s)", geo3, m, det.get("reason"))
            continue
        # descarta metricas sin senal real: varianza nula = sensor no mide
        if float(np.std(vc)) < 1e-9:
            skipped.append(m)
            continue
        series_clean[m] = (tc, vc)
        cleaning[m] = info
        stats_by_metric[m] = analyze_series(tc, vc)
    if not stats_by_metric:
        return None
    result = {
        "geo3": geo3,
        "hours": hours,
        "units": {m: METRICS[m]["label"] for m in stats_by_metric},
        "gas_conversion": conversion,
        "metrics": stats_by_metric,
        "correlations": correlations(series_clean),
        "cleaning": cleaning,
        "skipped_no_signal": skipped,
        # métricas que no llegaron al análisis, con el motivo
        "discarded_metrics": discarded,
        # cómo se combinaron los sensores y a quién se excluyó por leer 0
        "aggregation": agg_info,
    }
    # P2.2: Índice europeo CAQI (basado en medias de 24h de PM2.5/PM10) ──────
    result["caqi"] = compute_caqi(stats_by_metric)
    # P2.1: perfil horario (media energética por hora del día) ────────────────
    if mac is None:
        result["hourly_profile"] = hourly_profile(series_clean)
    # P2.5: correlación con lluvia y presión
    try:
        wind_data = fetch_wind_series(geo3, hours, lat=plat, lon=plon)
        result["env_correlations"] = env_correlations(series_clean, wind_data)
    except Exception as e:
        log.debug("env_correlations no disponible para %s: %s", geo3, e)
    # cotejo con referencia regional CAMS (satelite+estaciones, Copernicus)
    confidence = {}
    cams_ref = None
    off_ref = None
    result["reference_point"] = {"lat": round(plat, 4), "lon": round(plon, 4),
                                 "mode": REF_POINT_MODE}
    if SATCOMP_ENABLED:
        try:
            ref = fetch_reference(geo3, hours, lat=plat, lon=plon)
            comp = compare_with_reference(series_clean, ref)
            if comp:
                cams_ref = ref
                result["reference_comparison"] = comp
                result["reference_notes"] = interpret_comparison(comp)
                confidence = build_confidence(comp)
                result["confidence"] = confidence
                # factores de correccion de PM y valor corregido del ultimo dato
                corr = pm_corrections(comp)
                if corr:
                    for m, info in corr.items():
                        info["source"] = "cams"
                        if m in stats_by_metric:
                            lv = stats_by_metric[m]["last_value"]
                            info["corrected_last"] = round(lv * info["factor"], 2)
                            info["raw_last"] = lv
                    result["pm_corrections"] = corr
                    _persistir(_save_pm_factor_history, geo3, corr,
                               basis=_cams_basis(), mac=mac)
        except Exception as e:
            log.warning("comparacion CAMS no disponible para %s: %s", geo3, e)
    # comparación con estaciones OFICIALES como 2ª referencia. Cadena:
    #   red local (Euskadi, elegida por cercanía y cobertura de métricas)
    #   -> OpenAQ (redes oficiales del resto del mundo)
    # Ya no hace falta una lista de zonas: cada fuente decide si cubre la
    # posición real de los sensores. ZONE_HAS_OFFICIAL, si se rellena, solo
    # limita en qué zonas se gasta red.
    if not ZONE_HAS_OFFICIAL or geo3 in ZONE_HAS_OFFICIAL:
        try:
            # T y P reales de la zona: OpenAQ puede devolver gases en ppm/ppb y
            # la conversión a µg/m³ depende del volumen molar.
            t_c = (stats_by_metric.get("tmp") or {}).get("last_value")
            p_hpa = (stats_by_metric.get("prs") or {}).get("last_value")
            off, off_src, off_meta = fetch_official_any(
                geo3, hours, t_c=t_c, p_hpa=p_hpa, mac=mac)
            result["official_meta"] = off_meta
            if off:
                # guarda la serie horaria de cabina: es el material del que
                # TPB-D construye su subespacio, y hasta ahora se tiraba
                try:
                    _persistir(_ref_hist_save, geo3,
                               off_meta.get("provider"), off, mac=mac)
                except Exception as e:
                    log.debug("ref_history no grabado para %s: %s", geo3, e)
                off_comp = compare_with_reference(series_clean, off)
                if off_comp:
                    off_ref = off
                    prov = off_meta.get("provider") or "oficial"
                    result["official_provider"] = prov
                    result["official_stations"] = [
                        s.get("name") for s in off_meta.get("stations") or []]
                    result["official_sources"] = off_src
                    result["official_comparison"] = off_comp
                    result["official_notes"] = interpret_comparison(
                        off_comp, reference=(
                            "estaciones oficiales (red vasca)"
                            if prov == "euskadi"
                            else "estaciones oficiales (OpenAQ)"))
                    off_conf = build_confidence(off_comp)
                    result["official_confidence"] = off_conf
                    # confianza final = la MEJOR correlación entre CAMS y oficial,
                    # por métrica (no se penaliza por picos locales no captados)
                    confidence = merge_confidence(confidence, off_conf,
                                                  official_source=prov)
                    result["confidence"] = confidence
                    # El factor de correccion de PM se rehace contra la cabina
                    # oficial: es aire real del mismo sitio, no un modelo de
                    # 11 km. Con CAMS salia 0,664 para PM2.5 (empeoraba la
                    # lectura); contra la cabina sale ~1,23.
                    corr_off = pm_corrections(
                        off_comp, basis=f"estaciones oficiales ({prov})")
                    if corr_off:
                        dest = result.setdefault("pm_corrections", {})
                        for m, info in corr_off.items():
                            entry = dest.setdefault(m, {})
                            info["source"] = prov
                            entry.update(info)
                            lv = (stats_by_metric.get(m) or {}).get("last_value")
                            if lv is not None:
                                entry["corrected_last"] = round(
                                    lv * info["factor"], 2)
                                entry["raw_last"] = lv
                        _persistir(_save_pm_factor_history, geo3, corr_off,
                                   basis=prov, mac=mac)
        except Exception as e:
            log.warning("comparacion oficial no disponible para %s: %s", geo3, e)
    # P1.2: corrección de PM por humedad — modelo lineal + fórmula Malm/EPA
    try:
        rh_last = (stats_by_metric.get("hum") or {}).get("last_value")
        for m in ("pm25", "pm10"):
            ref_map = ((off_ref or {}).get(m)) or ((cams_ref or {}).get(m))
            pm_last = (stats_by_metric.get(m) or {}).get("last_value")
            entry = result.setdefault("pm_corrections", {}).setdefault(m, {})
            # fórmula Malm/EPA (siempre disponible si hay HR)
            malm_corr = apply_malm_correction(pm_last, rh_last)
            if malm_corr is not None:
                entry["malm_corrected_last"] = malm_corr
                entry["malm_rh"] = rh_last
                entry["malm_note"] = (
                    "formula EPA (k=0.52, HR>=80%)" if (rh_last or 0) >= 80
                    else "formula EPA (k=0.24, HR<80%)")
                entry["malm_note_en"] = (
                    "EPA formula (k=0.52, RH>=80%)" if (rh_last or 0) >= 80
                    else "EPA formula (k=0.24, RH<80%)")
            # modelo lineal ajustado contra referencia (si hay datos suficientes)
            model = humidity_pm_model(series_clean, ref_map, m)
            if model:
                model["reference"] = ("estaciones oficiales" if
                                      (off_ref or {}).get(m) else "CAMS")
                cl = apply_humidity_correction(model, pm_last, rh_last)
                if cl is not None:
                    model["corrected_last"] = cl
                    model["raw_last"] = pm_last
                entry["rh_model"] = model
    except Exception as e:
        log.warning("modelo de humedad no disponible para %s: %s", geo3, e)

    # ── Jerarquía de corrección de PM: una sola cifra aplicada ───────────
    # Antes se publicaban dos correcciones contradictorias a la vez. Medido en
    # ezt: el factor contra cabina daba x1,233 (5,47 -> 6,74) y Malm daba
    # 5,47 -> 3,47, es decir uno multiplicando por 1,23 y el otro dividiendo
    # por 1,58. La web mostraba las dos sin decir cuál creer.
    #
    #   1. factor contra cabina oficial  -> es la que se aplica
    #   2. fórmula Malm/EPA por humedad  -> solo si NO hay cabina
    #   3. factor contra CAMS            -> informativo, nunca se aplica
    #
    # Por qué CAMS no se aplica: es un modelo de 11 km y su media puede estar
    # sesgada. Medido aquí: daba factor 0,664 para un sensor que YA subestima
    # un 19% frente a la cabina, o sea empeoraba la lectura.
    #
    # Por qué Malm cede ante la cabina: la fórmula asume que el óptico
    # SOBREESTIMA con humedad alta (las partículas absorben agua). Contra la
    # cabina estos sensores SUBESTIMAN, así que la hipótesis de la fórmula ya
    # está desmentida por los datos. Se conserva como información: que el signo
    # no cuadre dice que la humedad no explica el sesgo de estos equipos.
    for m, entry in (result.get("pm_corrections") or {}).items():
        raw = (stats_by_metric.get(m) or {}).get("last_value")
        src = entry.get("source")
        factor = entry.get("factor")
        malm = entry.get("malm_corrected_last")
        entry["raw_last"] = entry.get("raw_last", raw)
        if factor is not None and src and src != "cams":
            entry["applied"] = "factor_referencia"
            entry["applied_factor"] = factor
            entry["applied_value"] = entry.get("corrected_last")
            entry["applied_source"] = src
            entry["applied_note"] = f"factor x{factor} contra cabina oficial ({src})"
            entry["applied_note_en"] = (
                f"factor x{factor} against the official station ({src})")
        elif malm is not None:
            entry["applied"] = "malm_humedad"
            entry["applied_factor"] = None
            entry["applied_value"] = malm
            entry["applied_source"] = "formula EPA/Malm"
            entry["applied_note"] = (
                f"sin cabina oficial cerca: {entry.get('malm_note','formula EPA')}")
            entry["applied_note_en"] = (
                f"no official station nearby: "
                f"{entry.get('malm_note_en', 'EPA formula')}")
        else:
            entry["applied"] = None
            entry["applied_value"] = None
            entry["applied_note"] = "sin correccion disponible"
            entry["applied_note_en"] = "no correction available"
        # ¿coincide Malm en el sentido con lo que dice la cabina?
        if malm is not None and raw:
            entry["malm_applied"] = (entry["applied"] == "malm_humedad")
            if factor is not None and src and src != "cams":
                sube_ref = factor > 1.0
                sube_malm = malm > raw
                entry["malm_consistent"] = (sube_ref == sube_malm)
                if not entry["malm_consistent"]:
                    entry["malm_conflict_note"] = (
                        "la formula de humedad apunta al lado contrario que la "
                        "cabina: la humedad no explica el sesgo de este sensor")
                    entry["malm_conflict_note_en"] = (
                        "the humidity formula points the opposite way to the "
                        "official station: humidity does not explain this "
                        "sensor's bias")
    # recalcula alertas descartando metricas marcadas como no fiables.
    # series_recent y prev_alerts NO se pasaban, asi que la persistencia y la
    # histeresis de P1.3 eran codigo muerto: el 'if series_recent and ...' nunca
    # entraba y prev_set salia siempre vacio. Ahora si.
    _clave_al = f"{geo3}|{mac or ''}"
    result["alerts"] = detect_alerts(
        stats_by_metric, confidence,
        prev_alerts=_last_alerts.get(_clave_al),
        series_recent=series_clean)
    # el estado de las alertas (persistencia/histéresis) es del ciclo: una
    # consulta lo lee, pero no lo cambia
    _persistir(_last_alerts.__setitem__, _clave_al, result["alerts"])
    # P2.3: episodios sostenidos — excluye métricas no_fiable (misma lógica
    # que las alertas, confidence ya calculada aquí)
    result["episodes"] = detect_episodes(series_clean, confidence)
    # W-UDDR: deriva del factor de correccion sobre el historial diario. De
    # la zona sin 'mac' y de ESE sensor con 'mac' (1.6.0), con la lectura
    # compartida por todo el ciclo: una consulta por zona, no por sensor.
    try:
        dr = detect_factor_drift(geo3, mac=mac,
                                 _leido=_drift_lee_cacheado(geo3))
        if dr:
            result["factor_drift"] = dr
    except Exception as e:
        log.debug("deriva de factor no disponible para %s: %s", geo3, e)
    # Mejoras 1 y 3 (solo a nivel de ZONA, no por sensor individual)
    if mac is None:
        try:
            with _fase("validacion"):
                cross = cross_sensor_validation(geo3, hours)
            if cross:
                result["cross_sensor"] = cross
        except ValidacionNoDisponible as e:
            _metr_suma("incidencias", "validacion_no_disponible")
            log.warning("validacion cruzada no disponible para %s: %s", geo3, e)
        except Exception as e:
            # un fallo de programación no debe pasar por falta de datos
            _metr_suma("incidencias", "validacion_error")
            log.error("validacion cruzada de %s: error inesperado: %s",
                      geo3, e, exc_info=True)
        try:
            rose = pollution_rose(geo3, hours, series_clean,
                                  lat=plat, lon=plon)
            if rose:
                result["pollution_rose"] = rose
        except Exception as e:
            log.warning("rosa de contaminacion no disponible para %s: %s",
                        geo3, e)
    return result

# ── LLM ──────────────────────────────────────────────────────────────────────
def build_prompt(zs, weather):
    compact = {
        "zona_geo3": zs["geo3"],
        "ventana_horas": zs["hours"],
        "unidades": zs.get("units"),
        "estadistica": {m: {k: s[k] for k in
                            ("mean", "ci95_mean", "trend", "slope_per_hour",
                             "p_value", "last_value", "p95")}
                        for m, s in zs["metrics"].items()},
        "correlaciones_significativas": zs["correlations"],
        "comparacion_referencia_regional_CAMS": zs.get("reference_notes"),
        "fiabilidad_sensores": zs.get("confidence"),
        "alertas_por_umbral": zs["alerts"],
        "clima": weather,
    }
    return f"""Eres un experto en calidad del aire. Te doy estadística YA CALCULADA
(con tests rigurosos Mann-Kendall y Theil-Sen) de los sensores de una zona,
más el clima actual y previsto (viento clave para dispersión de contaminantes).

NO inventes números: usa solo los proporcionados.
Considera la fiabilidad de cada sensor (campo fiabilidad_sensores): si una
metrica es "no_fiable" o "dudoso" frente a la referencia CAMS, no bases
alertas en ella y menciona la limitacion. El viento fuerte dispersa
contaminantes (mejora PM/NO2); calma y estabilidad los acumulan; la lluvia
lava particulas (mejora PM).

DATOS:
{json.dumps(compact, ensure_ascii=False)}

Responde SOLO JSON válido:
{{
  "status": "ok|warning|critical",
  "alerts": [{{"parameter": "x", "value": 0, "level": "warning|critical", "message": "texto breve"}}],
  "trend": "resumen de tendencias significativas (1-2 frases)",
  "prediction_6h": "predicción razonada con el viento/lluvia previstos (1-2 frases)",
  "recommendations": ["acción 1", "acción 2"],
  "air_quality_index": 0
}}"""

def call_ollama(prompt):
    r = requests.post(f"{OLLAMA_URL}/api/generate",
                      json={"model": OLLAMA_MODEL, "prompt": prompt,
                            "stream": False,
                            "options": {"temperature": 0.2,
                                        "num_predict": OLLAMA_NUM_PREDICT}},
                      timeout=OLLAMA_TIMEOUT)
    r.raise_for_status()
    raw = r.json().get("response", "")
    a, b = raw.find("{"), raw.rfind("}") + 1
    if a < 0 or b <= a:
        return {"error": "LLM no devolvió JSON", "raw": raw[:300]}
    try:
        return json.loads(raw[a:b])
    except json.JSONDecodeError:
        return {"error": "JSON inválido del LLM", "raw": raw[a:b][:300]}

def rules_summary(zs, weather):
    """
    Informe determinista sin LLM: redacta estado, tendencias, prediccion
    cualitativa (con viento/lluvia) y recomendaciones desde la estadistica.
    """
    conf = zs.get("confidence") or {}
    alerts = []
    for a in zs["alerts"]:
        m = a["parameter"]
        label = METRICS.get(m, {}).get("label", m)
        label_en = _etq(m, en=True)
        nivel_en = _NIVEL_EN.get(a["level"], a["level"])
        if a.get("hysteresis"):
            # Sin esto el mensaje decía «72,16 supera el umbral (80)»: el
            # estado era correcto (histéresis), pero la frase, falsa.
            msg = (f"{label} en {a['value']}: ya está por debajo del umbral "
                   f"{a['level']} ({a['threshold']}), pero el aviso sigue "
                   f"activo hasta que baje de {a['exit_below']} (histéresis).")
            msg_en = (f"{label_en} at {a['value']}: already below the "
                      f"{nivel_en} threshold ({a['threshold']}), but the alert "
                      f"stays active until it drops below {a['exit_below']} "
                      f"(hysteresis).")
        else:
            msg = (f"{label} en {a['value']} supera el umbral "
                   f"{a['level']} ({a['threshold']}).")
            msg_en = (f"{label_en} at {a['value']} exceeds the {nivel_en} "
                      f"threshold ({a['threshold']}).")
        alerts.append({
            "parameter": m, "value": a["value"], "level": a["level"],
            "confidence": a.get("confidence", "sin_referencia"),
            "message": msg, "message_en": msg_en})
    status = ("critical" if any(a["level"] == "critical" for a in alerts)
              else "warning" if alerts else "ok")
    # nota sobre fiabilidad: distingue no_fiable (excluidos) de dudoso (cautela)
    not_reliable = [METRICS.get(m, {}).get("label", m)
                    for m, c in conf.items() if c.get("label") == "no_fiable"]
    doubtful = [METRICS.get(m, {}).get("label", m)
                for m, c in conf.items() if c.get("label") == "dudoso"]
    not_reliable_en = [_etq(m, en=True) for m, c in conf.items()
                       if c.get("label") == "no_fiable"]
    doubtful_en = [_etq(m, en=True) for m, c in conf.items()
                   if c.get("label") == "dudoso"]

    sig = [(m, s) for m, s in zs["metrics"].items()
           if s.get("p_value") is not None and s["p_value"] < 0.05
           and s["trend"] in ("creciente", "decreciente")]
    if sig:
        partes = [f"{METRICS.get(m, {}).get('label', m)} {s['trend']} "
                  f"({s['slope_per_hour']:+.3f}/h, p={s['p_value']})"
                  for m, s in sig]
        trend_txt = "Tendencias significativas: " + "; ".join(partes) + "."
        partes_en = [f"{_etq(m, en=True)} {_TENDENCIA_EN.get(s['trend'], s['trend'])} "
                     f"({s['slope_per_hour']:+.3f}/h, p={s['p_value']})"
                     for m, s in sig]
        trend_en = "Significant trends: " + "; ".join(partes_en) + "."
    else:
        trend_txt = "Sin tendencias estadisticamente significativas en la ventana."
        trend_en = "No statistically significant trends in the window."

    pred = []
    pred_en = []
    pm = zs["metrics"].get("pm25") or zs["metrics"].get("pm10")
    w12 = (weather or {}).get("next12h") or {}
    wind12 = w12.get("wind_mean_kmh")
    rain12 = w12.get("precip_total_mm")
    if pm and pm["trend"] == "creciente":
        pred.append("las particulas vienen subiendo")
        pred_en.append("particles have been rising")
    if wind12 is not None:
        if wind12 >= 15:
            pred.append(f"viento medio previsto {wind12} km/h favorece la dispersion")
            pred_en.append(f"forecast mean wind of {wind12} km/h favours dispersion")
        elif wind12 <= 6:
            pred.append(f"viento flojo previsto ({wind12} km/h) favorece la acumulacion")
            pred_en.append(f"light wind forecast ({wind12} km/h) favours accumulation")
        else:
            pred.append(f"viento moderado previsto ({wind12} km/h)")
            pred_en.append(f"moderate wind forecast ({wind12} km/h)")
    if rain12 is not None and rain12 > 0.5:
        pred.append(f"lluvia prevista ({rain12} mm) ayudara a lavar particulas")
        pred_en.append(f"forecast rain ({rain12} mm) will help wash out particles")
    prediction = ("Proximas horas: " + "; ".join(pred) + ".") if pred else \
                 "Sin datos meteorologicos para predecir."
    prediction_en = ("Next hours: " + "; ".join(pred_en) + ".") if pred_en else \
                    "No weather data to make a forecast."

    recs = []
    if status == "critical":
        recs = ["Evitar actividad fisica intensa al aire libre.",
                "Personas sensibles: permanecer en interiores."]
        recs_en = ["Avoid intense outdoor physical activity.",
                   "Sensitive people: stay indoors."]
    elif status == "warning":
        recs = ["Grupos sensibles: limitar esfuerzos prolongados al aire libre.",
                "Vigilar la evolucion en las proximas horas."]
        recs_en = ["Sensitive groups: limit prolonged outdoor exertion.",
                   "Keep an eye on how it evolves over the next hours."]
    else:
        recs = ["Sin restricciones: calidad del aire dentro de umbrales."]
        recs_en = ["No restrictions: air quality within thresholds."]

    pm25 = zs["metrics"].get("pm25", {}).get("last_value")
    aqi = None
    if pm25 is not None:
        # indice simplificado tipo EPA por tramos de PM2.5
        bps = [(12, 0, 50), (35.4, 51, 100), (55.4, 101, 150),
               (150.4, 151, 200), (250.4, 201, 300), (500, 301, 500)]
        lo_c = 0.0
        for hi_c, i_lo, i_hi in bps:
            if pm25 <= hi_c:
                aqi = round(i_lo + (i_hi - i_lo) * (pm25 - lo_c) / (hi_c - lo_c))
                break
            lo_c = hi_c
        if aqi is None:
            aqi = 500
    notes_parts = []
    notes_en = []
    if not_reliable:
        notes_parts.append(
            "No fiables, excluidos de alertas (validado vs referencias): "
            + ", ".join(not_reliable))
        notes_en.append(
            "Unreliable, excluded from alerts (validated against references): "
            + ", ".join(not_reliable_en))
    if doubtful:
        notes_parts.append(
            "Fiabilidad dudosa, usar con cautela: " + ", ".join(doubtful))
        notes_en.append(
            "Doubtful reliability, use with caution: " + ", ".join(doubtful_en))
    return {"status": status, "alerts": alerts, "trend": trend_txt,
            "trend_en": trend_en,
            "prediction_6h": prediction, "prediction_6h_en": prediction_en,
            "recommendations": recs, "recommendations_en": recs_en,
            "air_quality_index": aqi, "generator": "rules",
            "data_quality_note": ". ".join(notes_parts) if notes_parts else None,
            "data_quality_note_en": ". ".join(notes_en) if notes_en else None}


# ── Historico de analisis (BD separada) ─────────────────────────────────────
_STATUS_CODE = {"ok": 0.0, "warning": 1.0, "critical": 2.0}

def analysis_db_client():
    c = _ClienteContado(host=INFLUX_HOST, port=INFLUX_PORT,
                        username=INFLUX_USER, password=INFLUX_PASS or None,
                        database=ANALYSIS_DB)
    if ANALYSIS_DB not in [d["name"] for d in c.get_list_database()]:
        log.info("Creando base de datos de historico '%s'", ANALYSIS_DB)
        c.create_database(ANALYSIS_DB)
    return c

def store_analysis(result):
    """Guarda un punto por analisis de zona: numerico para Grafana + textos."""
    try:
        fields = {
            "status_code": _STATUS_CODE.get(result.get("status"), -1.0),
            "aqi": float(result.get("air_quality_index") or 0),
            "n_alerts": float(len(result.get("alerts") or [])),
            "trend_txt": str(result.get("trend", ""))[:500],
            "prediction_txt": str(result.get("prediction_6h", ""))[:500],
            "alerts_txt": "; ".join(a.get("message", a.get("parameter", ""))
                                    for a in (result.get("alerts") or []))[:500],
        }
        # versión inglesa para la web (1.11.0); solo la escribe el informe
        # por reglas (el del LLM no la trae y la web cae al español)
        if result.get("trend_en") is not None:
            fields["trend_txt_en"] = str(result.get("trend_en", ""))[:500]
            fields["prediction_txt_en"] = str(
                result.get("prediction_6h_en", ""))[:500]
            fields["alerts_txt_en"] = "; ".join(
                a.get("message_en") or a.get("message", a.get("parameter", ""))
                for a in (result.get("alerts") or []))[:500]
        for m, s in (result.get("statistics") or {}).items():
            fields[f"{m}_last"] = float(s["last_value"])
            if s.get("p_value") is not None and s["p_value"] < 0.05:
                fields[f"{m}_slope"] = float(s["slope_per_hour"])
        # confianza por metrica (codificada: fiable=2, dudoso=1, no_fiable=0)
        conf_code = {"fiable": 2.0, "dudoso": 1.0, "no_fiable": 0.0}
        for m, c in (result.get("confidence") or {}).items():
            lab = c.get("label")
            if lab in conf_code:
                fields[f"{m}_conf"] = conf_code[lab]
            if c.get("spearman_rho") is not None:
                fields[f"{m}_rho"] = float(c["spearman_rho"])
            # sesgo y nº de horas emparejadas de la misma comparación que dio
            # el rho: _read_metrics_conf() ya los buscaba y nunca estaban
            if c.get("bias_pct") is not None:
                fields[f"{m}_bias"] = float(c["bias_pct"])
            if c.get("n") is not None:
                fields[f"{m}_n"] = float(c["n"])
        for m, info in (result.get("pm_corrections") or {}).items():
            if info.get("factor") is not None:
                fields[f"{m}_corr_factor"] = float(info["factor"])
            rhm = info.get("rh_model") or {}
            if rhm.get("corrected_last") is not None:
                fields[f"{m}_corr_rh"] = float(rhm["corrected_last"])
        # qué referencia oficial respondió: euskadi | openaq | (ninguna -> cams)
        prov = result.get("official_provider")
        if prov:
            fields["ref_source"] = str(prov)
            sts = result.get("official_stations") or []
            if sts:
                fields["ref_stations"] = ", ".join(str(s) for s in sts if s)[:300]
        w = (result.get("weather") or {}).get("now") or {}
        if w.get("wind_kmh") is not None:
            fields["wind_kmh"] = float(w["wind_kmh"])
        if w.get("wind_dir_txt"):
            fields["wind_dir_txt"] = str(w["wind_dir_txt"])
        if w.get("wind_dir_deg") is not None:
            fields["wind_dir_deg"] = float(w["wind_dir_deg"])
        if w.get("weather_desc"):
            fields["weather_desc"] = str(w["weather_desc"])
        if w.get("weather_icon"):
            fields["weather_icon"] = str(w["weather_icon"])
        if w.get("temperature_c") is not None:
            fields["temp_c"] = float(w["temperature_c"])
        if w.get("cloud_cover_pct") is not None:
            fields["cloud_pct"] = float(w["cloud_cover_pct"])
        if w.get("visibility_km") is not None:
            fields["vis_km"] = float(w["visibility_km"])
        if w.get("uv_index") is not None:
            fields["uv"] = float(w["uv_index"])
        nxt = (result.get("weather") or {}).get("next12h") or {}
        if nxt.get("snow_total_cm") is not None:
            fields["snow_12h"] = float(nxt["snow_total_cm"])
        c = analysis_db_client()
        c.write_points([{"measurement": ANALYSIS_MEAS,
                         "tags": {"geo3": result["geo3"],
                                  "status": result.get("status", "?")},
                         "fields": fields}])
        c.close()
    except Exception as e:
        log.error("no pude guardar historico de %s: %s", result.get("geo3"), e)

# ── Telegram ─────────────────────────────────────────────────────────────────
def telegram_send(text):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        log.info("Telegram no configurado; mensaje omitido")
        return False
    try:
        payload = {"chat_id": TELEGRAM_CHAT_ID, "text": text,
                   "parse_mode": "HTML", "disable_web_page_preview": True}
        if TELEGRAM_THREAD_ID:
            payload["message_thread_id"] = int(TELEGRAM_THREAD_ID)
        r = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage",
            json=payload, timeout=30)
        r.raise_for_status()
        return True
    except requests.RequestException as e:
        log.error("Telegram fallo: %s", e)
        return False

_last_status = {}  # geo3 -> status anterior (aviso solo en transiciones)

# URL pública de la web, para enlazarla en los mensajes de Telegram.
# Vacía por defecto: cada despliegue pone la suya en WEB_URL.
WEB_URL = os.getenv("WEB_URL", "").strip()

_CONF_ICON = {"fiable": "\u2705", "dudoso": "\u26A0\uFE0F",
              "no_fiable": "\u274C", "sin_referencia": "\u2753"}

def _fmt_weather(result):
    """Línea compacta del estado del tiempo."""
    w = (result.get("weather") or {}).get("now") or {}
    parts = []
    if w.get("weather_icon") and w.get("weather_desc"):
        parts.append(f"{w['weather_icon']} {w['weather_desc']}")
    if w.get("temperature_c") is not None:
        parts.append(f"{w['temperature_c']}\u00b0C")
    if w.get("humidity_pct") is not None:
        parts.append(f"{int(w['humidity_pct'])}% HR")
    if w.get("wind_kmh") is not None:
        d = f" {w.get('wind_dir_txt')}" if w.get("wind_dir_txt") else ""
        parts.append(f"\U0001F4A8 {w['wind_kmh']} km/h{d}")
    return " \u00b7 ".join(parts)

def _fmt_caqi(result):
    """Índice europeo CAQI con su etiqueta."""
    cq = (result.get("caqi") or {}).get("pm25")
    if not cq:
        return None
    return f"\U0001F30D CAQI: <b>{cq['label']}</b> (PM2.5 media {cq['value']} \u00b5g/m\u00b3)"

def _fmt_episodes(result):
    """Episodios sostenidos de contaminación."""
    eps = result.get("episodes") or []
    if not eps:
        return None
    labels = {"db": "Ruido", "pm25": "PM2.5", "pm10": "PM10",
              "no2": "NO2", "o3": "O3", "nh3": "NH3", "co": "CO"}
    out = []
    for e in eps[:3]:
        lbl = labels.get(e["metric"], e["metric"])
        out.append(f"  \U0001F534 {lbl}: {e['duration_h']}h sostenido "
                   f"(pico {e['peak']}, media {e['mean']})")
    return "\n".join(out)

def _fmt_confidence(result):
    """Resumen de fiabilidad de los sensores por métrica."""
    conf = result.get("confidence") or {}
    if not conf:
        return None
    no_fiables = [m.upper() for m, c in conf.items()
                  if c.get("label") == "no_fiable"]
    if not no_fiables:
        return None
    return (f"  \u274C No fiables (excluidos de alertas): "
            f"{', '.join(no_fiables)}")

def _fmt_sensor_health(result):
    """Avisos de salud de los sensores (consenso local)."""
    cross = result.get("cross_sensor") or {}
    notes = cross.get("notes") or []
    if not notes:
        return None
    return "\n".join(f"  \U0001F527 {n}" for n in notes[:3])

def maybe_alert_critical(result):
    """Aviso al entrar/salir de estado crítico, con contexto completo."""
    g = result["geo3"]
    st = result.get("status")
    prev = _last_status.get(g)
    _last_status[g] = st

    if st == "critical" and prev != "critical":
        lines = [f"\U0001F6A8 <b>CRITICO en zona {g.upper()}</b>"]
        # alertas activas con su nivel de confianza
        for a in (result.get("alerts") or []):
            ic = _CONF_ICON.get(a.get("confidence", ""), "")
            msg = a.get("message") or a.get("parameter", "")
            lines.append(f"\u2022 {msg} {ic}")
        # episodios sostenidos
        eps = _fmt_episodes(result)
        if eps:
            lines.append("\n<b>Episodios sostenidos:</b>")
            lines.append(eps)
        # contexto meteorológico
        wx = _fmt_weather(result)
        if wx:
            lines.append(f"\n{wx}")
        # rosa de contaminación (de dónde viene)
        rose = (result.get("pollution_rose") or {}).get("note")
        if rose:
            lines.append(f"\U0001F9ED {rose}")
        # predicción
        if result.get("prediction_6h"):
            lines.append(f"\n{result['prediction_6h']}")
        # CAQI
        caqi = _fmt_caqi(result)
        if caqi:
            lines.append(caqi)
        # recomendaciones
        recs = result.get("recommendations") or []
        if recs:
            lines.append("\n<b>Recomendaciones:</b>")
            for r in recs[:3]:
                lines.append(f"  \u2022 {r}")
        if WEB_URL:
            lines.append(f"\n<a href=\"{WEB_URL}\">Ver detalle en la web</a>")
        telegram_send("\n".join(lines))

    elif prev == "critical" and st != "critical":
        st_txt = {"ok": "normal", "warning": "atenci\u00f3n"}.get(st, st)
        wx = _fmt_weather(result)
        msg = [f"\u2705 <b>Zona {g.upper()}</b> vuelve a estado <b>{st_txt}</b>."]
        if wx:
            msg.append(wx)
        if result.get("prediction_6h"):
            msg.append(result["prediction_6h"])
        telegram_send("\n".join(msg))


def daily_summary():
    """Resumen diario, con su propia línea de métricas (ver _metricas)."""
    with _metricas("resumen diario"):
        return _daily_summary()


def _daily_summary():
    """
    Resumen diario ampliado: estado por zona, CAQI, tiempo, episodios,
    fiabilidad de sensores, tendencias vs ayer y cobertura global.
    """
    try:
        # ── datos del histórico ───────────────────────────────────────────
        c = analysis_db_client()
        res = c.query(
            f'SELECT last("status_code") AS sc, last("aqi") AS aqi, '
            f'last("alerts_txt") AS al, last("prediction_txt") AS pred, '
            f'last("weather_desc") AS wdesc, last("weather_icon") AS wicon, '
            f'last("temp_c") AS temp, last("wind_kmh") AS wind, '
            f'last("wind_dir_txt") AS wdir, last("pm25_last") AS pm25, '
            f'last("db_last") AS db '
            f'FROM "{ANALYSIS_MEAS}" WHERE time > now() - 24h GROUP BY "geo3"')
        comp = c.query(
            f'SELECT mean("aqi") AS aqi24, mean("db_last") AS db24, '
            f'mean("pm25_last") AS pm25_24 '
            f'FROM "{ANALYSIS_MEAS}" WHERE time > now() - 24h GROUP BY "geo3"')
        prev = c.query(
            f'SELECT mean("aqi") AS aqi48, mean("db_last") AS db48, '
            f'mean("pm25_last") AS pm25_48 FROM "{ANALYSIS_MEAS}" '
            f'WHERE time > now() - 48h AND time <= now() - 24h GROUP BY "geo3"')
        c.close()

        comp_map = {t.get("geo3"): next(iter(p), {})
                    for (mname, t), p in comp.items() if t}
        prev_map = {t.get("geo3"): next(iter(p), {})
                    for (mname, t), p in prev.items() if t}
        emoji = {0: "\u2705", 1: "\u26A0\uFE0F", 2: "\U0001F6A8"}

        # cabecera con cobertura global
        try:
            tiers = all_zones_tiered()
            n_act = sum(1 for z in tiers if z["tier"] == 1)
            header = (f"\U0001F4CA <b>Resumen diario \u00b7 Calidad del aire</b>\n"
                      f"<i>{n_act} zonas activas de {len(tiers)} monitorizadas "
                      f"en el mundo</i>")
        except Exception:
            header = "\U0001F4CA <b>Resumen diario \u00b7 Calidad del aire</b>"
        lines = [header]

        any_zone = False
        for (mname, tags), pts in res.items():
            if not tags:
                continue
            g = tags.get("geo3")
            p = next(iter(pts), {})
            any_zone = True
            sc = int(p.get("sc") or 0)
            aqi = int(p.get("aqi") or 0)
            lines.append(f"\n{emoji.get(sc, '?')} <b>{g.upper()}</b> \u2014 AQI {aqi}")

            # métricas clave
            met = []
            if p.get("pm25") is not None:
                met.append(f"PM2.5 {p['pm25']} \u00b5g/m\u00b3")
            if p.get("db") is not None:
                met.append(f"ruido {p['db']} dB")
            if met:
                lines.append("  " + " \u00b7 ".join(met))

            # tiempo actual
            wx = []
            if p.get("wicon") and p.get("wdesc"):
                wx.append(f"{p['wicon']} {p['wdesc']}")
            if p.get("temp") is not None:
                wx.append(f"{p['temp']}\u00b0C")
            if p.get("wind") is not None:
                d = f" {p['wdir']}" if p.get("wdir") else ""
                wx.append(f"\U0001F4A8 {p['wind']} km/h{d}")
            if wx:
                lines.append("  " + " \u00b7 ".join(wx))

            # alertas
            if p.get("al"):
                lines.append(f"  \u26A0\uFE0F {p['al']}")

            # comparación con ayer
            cm, pm = comp_map.get(g, {}), prev_map.get(g, {})
            difs = []
            for key, label in (("pm25", "PM2.5"), ("db", "ruido"), ("aqi", "AQI")):
                a = cm.get(f"{key}24" if key != "aqi" else "aqi24")
                b = pm.get(f"{key}48" if key != "aqi" else "aqi48")
                if a is not None and b is not None and b != 0:
                    pct = 100.0 * (a - b) / abs(b)
                    if abs(pct) >= 5:
                        arrow = "\u2197\uFE0F" if pct > 0 else "\u2198\uFE0F"
                        difs.append(f"{label} {arrow}{abs(pct):.0f}%")
            if difs:
                lines.append("  vs ayer: " + ", ".join(difs))

            # predicción
            if p.get("pred"):
                lines.append(f"  \U0001F52E {p['pred']}")

        if not any_zone:
            lines.append("\nSin an\u00e1lisis registrados en las \u00faltimas 24h.")

        # ── salud de la red de sensores (una vez, no por zona) ────────────
        try:
            health = []
            for z in (all_zones_tiered() or [])[:6]:
                if z["tier"] != 1:
                    continue
                try:
                    cross = cross_sensor_validation(z["geo3"], 24)
                except Exception as e:
                    log.warning("resumen: validacion cruzada de %s no "
                                "disponible: %s", z["geo3"], e)
                    continue
                for n in ((cross or {}).get("notes") or [])[:2]:
                    health.append(f"  \U0001F527 {n}")
            if health:
                lines.append("\n<b>\u2699\uFE0F Salud de la red</b>")
                lines.extend(health[:5])
        except Exception as e:
            log.debug("salud de red no disponible: %s", e)

        if WEB_URL:
            lines.append(f"\n<a href=\"{WEB_URL}\">Ver an\u00e1lisis completo</a>")
        telegram_send("\n".join(lines))
        log.info("[Telegram] resumen diario enviado")
    except Exception as e:
        log.error("resumen diario fallo: %s", e)


def _sensor_names():
    """Mapa mac -> nombre legible (field name_1), para etiquetar sensores."""
    c = influx_client()
    names = {}
    try:
        q = (f'SELECT last("name_1") AS sname FROM "{MEASUREMENT}" '
             f'WHERE time > now() - {SENSORS_ACTIVE_HOURS}h GROUP BY "mac"')
        res = c.query(q)
        for (meas, tags), pts in res.items():
            if tags and tags.get("mac"):
                sn = next(iter(pts), {}).get("sname")
                if sn:
                    names[tags["mac"]] = sn
    except Exception as e:
        log.warning("no pude leer nombres de sensores: %s", e)
    finally:
        c.close()
    return names


def _ultimas_lecturas(c=None):
    """
    {mac: instante} de la última lectura de cada sensor en las últimas
    SENSORS_ACTIVE_HOURS h, tal como lo da InfluxDB (RFC 3339, UTC, con «Z»).

    Criterio, el de la tabla de sensores (sensors.json) desde siempre: la
    última lectura de PM2.5 y, si el sensor no tiene PM2.5 en la ventana, la
    de ruido (db). NO es el máximo de cualquier campo: un sensor con PM2.5 y
    ruido da la hora de su último PM2.5 aunque el ruido sea más reciente.
    Cambiar eso sería otra decisión.

    Dos consultas agrupadas por "mac", no una por sensor. Usa el cliente 'c'
    si se le pasa (y no lo cierra). Si falla, devuelve lo que tenga (o {}) y
    avisa: nadie se queda sin publicar por esto.
    """
    propio = c is None
    out = {}
    try:
        if propio:
            c = influx_client()
        for campo in ("pm25", "db"):
            q = (f'SELECT last("{campo}") FROM "{MEASUREMENT}" '
                 f'WHERE time > now() - {SENSORS_ACTIVE_HOURS}h '
                 f'GROUP BY "mac"')
            for (mn, tg), pts in c.query(q, epoch=None).items():
                p0 = next(iter(pts), {})
                if tg and tg.get("mac") and p0.get("time") \
                        and tg["mac"] not in out:
                    out[tg["mac"]] = p0["time"]
    except Exception as e:
        _metr_suma("incidencias", "ultimas_lecturas_fallidas")
        log.warning("no pude obtener last_time por sensor: %s", e)
    finally:
        if propio and c is not None:
            try:
                c.close()
            except Exception:
                pass
    return out


def collect_sensors(last_times=None):
    """
    Lista todas las estaciones CanAirIO con datos en las últimas
    SENSORS_ACTIVE_HOURS horas: última lectura de PM2.5, PM10, NO2 y posición
    (decodificada del geohash). Agrupa por estación única (mac+geo3+name).
    'last_times': el mapa de _ultimas_lecturas() si ya se ha leído en este
    ciclo (publish_site), para no repetir la consulta.
    """
    c = influx_client()
    rows = []
    try:
        # agrupamos por los tags que identifican una estación física.
        # 'name' NO es tag (va como field), así que lo traemos con last().
        # Traemos también gases (ppm) y ruido (dB) para la tabla.
        # Además del último valor pedimos la media de la ventana: un nodo que
        # no lleva ese sensor publica 0 en TODAS sus lecturas, y 0 está dentro
        # del rango físico de pm*, no2, o3, nh3, co y db, así que pasaba como
        # dato bueno y la tabla mostraba ceros falsos. media == 0 => no lo mide.
        _tabla = ("pm25", "pm10", "no2", "o3", "nh3", "co", "db")
        medias = ", ".join(f'mean("{m}") AS "{m}__m"' for m in _tabla)
        q = (f'SELECT last("pm25") AS pm25, last("pm10") AS pm10, '
             f'last("no2") AS no2, last("o3") AS o3, last("nh3") AS nh3, '
             f'last("co") AS co, last("db") AS db, '
             f'last("geo") AS geo, last("name_1") AS sname, {medias} '
             f'FROM "{MEASUREMENT}" '
             f'WHERE time > now() - {SENSORS_ACTIVE_HOURS}h '
             f'GROUP BY "mac", "geo3"')
        res = c.query(q)
        # Timestamp real de la última lectura por sensor. Se pide aparte
        # porque combinar varios last() en una query mezcla timestamps.
        if last_times is None:
            last_times = _ultimas_lecturas(c)
        # volumen molar estándar (25°C, 1 atm) para conversión ppm->µg/m³ ligera
        VM_STD = 24.45
        def gas_ug(val, molar_mass):
            if val is None:
                return None
            return round(val * 1000.0 * molar_mass / VM_STD, 1)
        def in_range(metric, val):
            """Descarta lecturas fuera del rango físico válido (mismo que el
            análisis). Devuelve el valor si es plausible, None si es imposible."""
            if val is None:
                return None
            rng = METRICS.get(metric, {}).get("range")
            if rng and not (rng[0] <= val <= rng[1]):
                return None
            return val
        def ranged(metric, val, punto=None):
            """
            Devuelve (valor, fuera_de_rango). Marca en vez de descartar.
            Si la media de la ventana es exactamente 0, el nodo no lleva ese
            sensor: devuelve None para que la tabla lo deje en blanco en vez
            de mostrar un 0 que parece una medida.
            """
            if val is None:
                return None, False
            if ZERO_MEANS_ABSENT and punto is not None:
                media = punto.get(f"{metric}__m")
                if media is not None and media == 0:
                    return None, False
            rng = METRICS.get(metric, {}).get("range")
            out = bool(rng and not (rng[0] <= val <= rng[1]))
            return val, out
        for (mname, tags), pts in res.items():
            if not tags:
                continue
            p = next(iter(pts), {})
            geo = p.get("geo")  # geohash de 7 chars (posición fina)
            lat = lon = None
            if geo:
                try:
                    lat, lon = geohash_center(geo)
                except Exception:
                    lat = lon = None
            elif tags.get("geo3"):
                try:
                    lat, lon = geohash_center(tags["geo3"])
                except Exception:
                    lat = lon = None
            pm25, pm25o = ranged("pm25", _r(p.get("pm25")), p)
            pm10, pm10o = ranged("pm10", _r(p.get("pm10")), p)
            no2, no2o   = ranged("no2", gas_ug(p.get("no2"), 46.01), p)
            o3, o3o     = ranged("o3", gas_ug(p.get("o3"), 48.00), p)
            nh3, nh3o   = ranged("nh3", gas_ug(p.get("nh3"), 17.03), p)
            co, coo     = ranged("co", _r(p.get("co")), p)  # ya viene en mg/m³
            db, dbo     = ranged("db", _r(p.get("db")), p)
            rows.append({
                "name": p.get("sname") or (tags.get("mac") or "")[:8],
                "mac": tags.get("mac"),
                "geo3": tags.get("geo3"),
                "lat": round(lat, 4) if lat is not None else None,
                "lon": round(lon, 4) if lon is not None else None,
                "pm25": pm25, "pm10": pm10, "no2": no2, "o3": o3,
                "nh3": nh3, "co": co, "db": db,
                "flags": {k: True for k, v in
                          {"pm25": pm25o, "pm10": pm10o, "no2": no2o, "o3": o3o,
                           "nh3": nh3o, "co": coo, "db": dbo}.items() if v},
                "last_time": last_times.get(tags.get("mac")) or p.get("time"),
            })
            if len(rows) >= SENSORS_MAX:
                break
    finally:
        c.close()
    # orden por zona y nombre para una tabla estable
    rows.sort(key=lambda r: (r.get("geo3") or "", r.get("name") or ""))
    return rows


def _read_metrics_conf(p):
    """{metrica: {rho, bias_pct, n}} desde la BD de análisis."""
    try:
        c = analysis_db_client()
        q = (f'SELECT last("pm25_rho") AS rho25, last("pm10_rho") AS rho10, '
             f'last("no2_rho") AS rho_no2, last("o3_rho") AS rho_o3, '
             f'last("pm25_bias") AS b25, last("pm10_bias") AS b10, '
             f'last("no2_bias") AS b_no2, last("o3_bias") AS b_o3, '
             f'last("pm25_n") AS n25, last("pm10_n") AS n10, '
             f'last("no2_n") AS n_no2, last("o3_n") AS n_o3 '
             f'FROM "{ANALYSIS_MEAS}" WHERE time > now() - 6h '
             f'GROUP BY "geo3"')
        out = {}
        for (_m, tags), pts in c.query(q).items():
            if not tags or not tags.get("geo3"):
                continue
            g = tags["geo3"]
            p0 = next(iter(pts), {})
            entry = {}
            for metric, rkc, bkc, nkc in (
                ("pm25", "rho25", "b25", "n25"),
                ("pm10", "rho10", "b10", "n10"),
                ("no2", "rho_no2", "b_no2", "n_no2"),
                ("o3", "rho_o3", "b_o3", "n_o3"),
            ):
                rho = p0.get(rkc); bias = p0.get(bkc); nn = p0.get(nkc)
                if rho is not None or bias is not None or nn is not None:
                    entry[metric] = {"rho": rho, "bias_pct": bias, "n": nn}
            if entry:
                out[g] = entry
        c.close()
        return out
    except Exception as e:
        log.warning("metrics_conf no disponible: %s", e)
        return {}


# Orden de la cadena de referencia oficial de fetch_official_any(): red
# vasca -> OpenAQ -> EEA. Se reutiliza para elegir valor si en una misma zona
# y hora hay dato de más de un proveedor (no es una regla científica nueva:
# es la preferencia que ya aplica la cadena al elegir referencia).
_ORDEN_PROVEEDOR_REF = ("euskadi", "openaq", "eea")


def _hora_utc(t):
    """
    Clave horaria común para cruzar series: segundos Unix de la hora UTC en
    punto. Acepta RFC 3339 con «Z», «+00:00» u otro desplazamiento (con o sin
    fracción de segundo, que InfluxDB da hasta en nanosegundos) y epoch en
    segundos (int o texto de dígitos). Devuelve None si no se puede
    interpretar, o si la fecha no lleva zona horaria (ambigua).
    """
    if t is None or isinstance(t, bool):
        return None
    try:
        if isinstance(t, (int, float)):
            v = int(t)
        else:
            txt = str(t).strip()
            if re.fullmatch(r"-?\d{1,11}", txt):
                v = int(txt)
            else:
                if txt.endswith(("Z", "z")):
                    txt = txt[:-1] + "+00:00"
                txt = re.sub(r"(\.\d{6})\d+", r"\1", txt)   # ns -> µs
                d = _dt.datetime.fromisoformat(txt)
                if d.tzinfo is None:
                    return None
                v = int(d.timestamp())
    except (TypeError, ValueError, OverflowError):
        return None
    return v - (v % 3600)


CAMS_HISTORIAL_BUDGET_S = float(os.getenv("CAMS_HISTORIAL_BUDGET_S", "60"))


def _cams_para_historial(zonas, dias, ahora=None, diag=None):
    """
    PM2.5 del modelo CAMS (Open-Meteo) por zona y hora UTC, para la gráfica y
    el CSV de history.json: {geo3: {hora_utc: µg/m³}}.

    Hasta la 1.10.4 la gráfica solo tenía la referencia OFICIAL (ref_history:
    red vasca, OpenAQ, EEA). Una zona sin estación a menos de 25 km, como
    Cali (d29), se valida contra CAMS pero no veía ninguna línea de
    referencia. CAMS es MODELO: va en su propia serie, nunca mezclado con la
    oficial.

    Mismo punto que el análisis (_punto_ref) y la misma función que este
    (fetch_reference), con la ventana del histórico. Open-Meteo da hasta 92
    días hacia atrás, así que la serie sale completa desde el primer día. Se
    guarda en caché SATCOMP_CACHE_TTL (1 h): como mucho, una petición por
    zona y hora. No escribe nada en la BD. Solo horas que no son futuras.

    Tope de tiempo CAMS_HISTORIAL_BUDGET_S (60 s): si Open-Meteo va lento o
    no responde, las zonas que no caben se dejan para la siguiente
    publicación (las ya pedidas salen de la caché al instante) y la web se
    publica igual, sin la línea de CAMS en esas zonas.
    """
    out = {}
    diag = {} if diag is None else diag
    diag.update(pedidas=0, fallidas=0, aplazadas=0, segundos=0.0)
    if not SATCOMP_ENABLED:
        return out
    ahora = time.time() if ahora is None else ahora
    horas = max(24, int(dias) * 24)
    t0 = time.monotonic()
    for g in dict.fromkeys(z for z in zonas if z):
        if time.monotonic() - t0 > CAMS_HISTORIAL_BUDGET_S:
            diag["aplazadas"] += 1
            continue
        diag["pedidas"] += 1
        try:
            lat, lon = _punto_ref(g)
            ref = fetch_reference(g, horas, lat=lat, lon=lon) or {}
        except Exception as e:
            log.warning("CAMS para el histórico de %s no disponible: %s", g, e)
            diag["fallidas"] += 1
            continue
        serie = {}
        for t, v in (ref.get("pm25") or {}).items():
            k = _hora_utc(t)
            if k is None or v is None or k > ahora:
                continue
            try:
                serie[k] = round(float(v), 1)
            except (TypeError, ValueError):
                continue
        out[g] = serie
    diag["segundos"] = round(time.monotonic() - t0, 1)
    return out


def _load_ref_history(days, diag=None):
    """
    Serie horaria de la referencia oficial de PM2.5 por zona, desde la medida
    "ref_history" de la BD de análisis:

        {geo3: {hora_utc: {"pm25": µg/m³ (2 decimales), "source": proveedor,
                           "n": proveedores con dato esa hora}}}

    'hora_utc' es la clave de _hora_utc(): la misma que publish_site() calcula
    para cada punto del histórico de análisis, así que el cruce no depende de
    cómo venga escrita la fecha. (Hasta la 1.8.0 aquí se hacía int() sobre una
    fecha RFC 3339: la excepción vaciaba la serie entera y ningún punto de
    history.json llevó nunca referencia.)

    Media horaria de "v" por zona y proveedor, como antes. Los ceros cuentan;
    los nulos no. Una fecha que no se puede leer se descarta sin abortar el
    resto. Si en una zona y hora hay más de un proveedor, se publica el primero
    según _ORDEN_PROVEEDOR_REF (los demás, por orden alfabético) y "n" dice
    cuántos tenían dato: no se promedian.

    Devuelve None si la consulta falla (distinto de {}: respuesta vacía).
    'diag', si se pasa, recibe: estado (ok | vacia | error), horas_validas,
    fechas_descartadas, valores_nulos y error.
    """
    d = diag if diag is not None else {}
    d.update(estado="error", horas_validas=0, fechas_descartadas=0,
             valores_nulos=0, error=None)
    por_hora = {}
    c = None
    try:
        c = _esod_db()
        # solo la serie de zona: sin tag "mac" (las de sensor lo llevan, 1.9.0)
        w = (f'WHERE time > now() - {days}d AND "metric" = \'pm25\' '
             f'AND "mac" = \'\'')
        res = c.query(f'SELECT mean("v") AS v FROM "ref_history" {w} '
                      f'GROUP BY "geo3", "provider", time(1h) fill(none)')
        for (_m, tags), pts in res.items():
            if not tags or not tags.get("geo3"):
                continue
            g = tags["geo3"]
            prov = tags.get("provider") or "oficial"
            for p in pts:
                v = p.get("v")
                if v is None:
                    d["valores_nulos"] += 1
                    continue
                k = _hora_utc(p.get("time"))
                if k is None:
                    d["fechas_descartadas"] += 1
                    continue
                try:
                    por_hora.setdefault(g, {}).setdefault(k, {})[prov] = float(v)
                except (TypeError, ValueError):
                    d["valores_nulos"] += 1
    except Exception as e:
        d.update(estado="error", error=f"{type(e).__name__}: {e}")
        _metr_suma("incidencias", "ref_history_error")
        log.warning("ref_history no disponible: %s", e)
        return None
    finally:
        if c is not None:
            try:
                c.close()
            except Exception:
                pass

    def _orden(prov):
        return ((_ORDEN_PROVEEDOR_REF.index(prov), "")
                if prov in _ORDEN_PROVEEDOR_REF
                else (len(_ORDEN_PROVEEDOR_REF), prov))

    out = {}
    for g, horas in por_hora.items():
        for k, provs in horas.items():
            elegido = min(provs, key=_orden)
            out.setdefault(g, {})[k] = {"pm25": round(provs[elegido], 2),
                                        "source": elegido, "n": len(provs)}
    d["horas_validas"] = sum(len(h) for h in out.values())
    d["estado"] = "ok" if out else "vacia"
    return out


def _diagnostico_ref(diag, ref_hist, claves_analisis, points, t_invalidas=0):
    """
    Una línea por publicación sobre el cruce del histórico con la referencia:
    horas de referencia válidas, fechas descartadas, coincidencias por zona,
    referencias sin punto de análisis y errores. Avisa (WARNING) si había
    coincidencias esperadas y no se exportó ninguna, o si hay referencia pero
    ninguna hora coincide (lo que pasaba hasta la 1.8.0). Devuelve el resumen.
    """
    claves_ref = {(g, k) for g, horas in (ref_hist or {}).items() for k in horas}
    esperadas = claves_ref & claves_analisis
    por_zona = collections.Counter(p["geo3"] for p in points
                                   if p.get("ref_pm25") is not None)
    exportadas = sum(por_zona.values())
    resumen = {
        "estado": diag.get("estado"), "error": diag.get("error"),
        "horas_validas": diag.get("horas_validas", 0),
        "fechas_descartadas": diag.get("fechas_descartadas", 0),
        "esperadas": len(esperadas), "exportadas": exportadas,
        "por_zona": dict(sorted(por_zona.items())),
        "ref_sin_punto": len(claves_ref - claves_analisis),
        "t_analisis_invalidas": t_invalidas,
    }
    zonas = ", ".join(f"{g} {n}" for g, n in resumen["por_zona"].items()) or "ninguna"
    log.info("[ref_history] %s: %d horas de referencia válidas, %d fechas "
             "descartadas | cruzadas %d de %d esperadas (%s) | referencia sin "
             "punto de análisis %d | horas de análisis ilegibles %d%s",
             resumen["estado"], resumen["horas_validas"],
             resumen["fechas_descartadas"], exportadas, len(esperadas), zonas,
             resumen["ref_sin_punto"], t_invalidas,
             f" | error: {resumen['error']}" if resumen["error"] else "")
    if esperadas and not exportadas:
        log.warning("[ref_history] había %d horas de referencia que cruzar y "
                    "no se exportó ninguna", len(esperadas))
    elif claves_ref and claves_analisis and not esperadas:
        log.warning("[ref_history] hay %d horas de referencia y %d de análisis "
                    "pero ninguna coincide: ¿claves o ventanas distintas?",
                    len(claves_ref), len(claves_analisis))
    return resumen


# ── Aerosoles: contexto de MODELO para la tarjeta de zona (brief 20-dic) ─────
# Reparto del AOD a 550 nm por componente según NASA GEOS-CF (flujo de
# análisis, con retraso) y polvo cerca del suelo según CAMS. NO entra en el
# análisis: ni en el AQI, ni en las lecturas, ni en la referencia oficial, ni
# en factores, confianza o alertas. La NASA se consulta solo desde una tarea
# aparte (:20 por defecto), nunca desde el ciclo ni la publicación, que leen
# el último resultado guardado.
AEROSOLES_ENABLED = os.getenv("AEROSOLES_ENABLED", "1") == "1"
AEROSOLES_MINUTE = os.getenv("AEROSOLES_MINUTE", "20").strip()
# Presupuesto de TODA la ejecución (todas las celdas). Cada celda gasta como
# mucho GEOSCF_BUDGET_S y cada petición HTTP GEOSCF_HTTP_TIMEOUT (60 s).
AEROSOLES_BUDGET_S = float(os.getenv("AEROSOLES_BUDGET_S", "240"))
# horas que se piden: 48 para que quepan 24 comunes aunque falte alguna
AEROSOLES_PEDIR_H = int(os.getenv("AEROSOLES_PEDIR_H", "48"))
_aerosoles = {"zonas": {}, "cargado": False}
_aerosoles_lock = threading.Lock()          # estado en memoria y fichero
_aerosoles_en_marcha = threading.Lock()     # un refresco a la vez
_zonas_publicadas = []
_ESTADOS_ORDEN = ("unavailable", "stale", "partial", "low_signal", "ok")


def _iso_utc(t):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _estado_por_flags(flags):
    for e in _ESTADOS_ORDEN:
        if e in flags:
            return e
    return "ok"


def _ruta_aerosoles():
    try:
        d = geoscf.dir_cache()
    except OSError:
        d = geoscf.GEOSCF_CACHE_DIR
    return os.path.join(d, "aerosoles.json")


def _carga_aerosoles(forzar=False):
    """Último resultado guardado en disco (sobrevive a reinicios si
    GEOSCF_CACHE_DIR es un volumen)."""
    with _aerosoles_lock:
        if _aerosoles["cargado"] and not forzar:
            return
        try:
            with open(_ruta_aerosoles(), encoding="utf-8") as f:
                d = json.load(f)
            _aerosoles["zonas"] = dict(d.get("zonas") or {})
        except FileNotFoundError:
            pass
        except Exception as e:
            log.warning("[aerosoles] no se pudo leer %s: %s",
                        _ruta_aerosoles(), e)
        _aerosoles["cargado"] = True


def _guarda_aerosoles():
    """Escritura atómica: quien lea el fichero ve el anterior o el nuevo,
    nunca uno a medias."""
    with _aerosoles_lock:
        datos = json.dumps({"version": 1, "zonas": _aerosoles["zonas"]},
                           ensure_ascii=False)
    ruta = _ruta_aerosoles()
    tmp = "%s.%d.tmp" % (ruta, os.getpid())
    try:
        os.makedirs(os.path.dirname(ruta), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(datos)
        os.replace(tmp, ruta)
    except Exception as e:
        log.warning("[aerosoles] no se pudo guardar %s: %s", ruta, e)


def _zonas_para_aerosoles():
    if _zonas_publicadas:
        return list(_zonas_publicadas)
    with _aerosoles_lock:
        guardadas = list(_aerosoles["zonas"])
    if guardadas:
        return guardadas
    return [z["geo3"] for z in all_zones_tiered() if z.get("tier") == 1]


def _bloque_geos_vacio(motivo, ahora):
    return {"model": "NASA GEOS-CF v2", "quantity": "AOD550", "unit": "1",
            "status": "unavailable", "flags": ["unavailable"],
            "reason": motivo, "checked_at": _iso_utc(ahora)}


def _bloque_geos(res, celda, ahora):
    b = {"model": "NASA GEOS-CF v2", "stream": geoscf.GEOSCF_STREAM,
         "collection": geoscf.GEOSCF_XGC, "quantity": "AOD550", "unit": "1",
         "window_hours": res["window_hours"],
         "valid_from": _iso_utc(res["valid_from"]),
         "valid_until": _iso_utc(res["valid_until"]),
         "retrieved_at": _iso_utc(ahora), "checked_at": _iso_utc(ahora),
         "aod_total": res["aod_total"], "aod": res["aod"],
         "fractions": res["fractions"], "dominant": res["dominant"],
         "common_hours": res["common_hours"],
         "min_common_hours": res["min_common_hours"],
         "coverage": res["coverage"],
         "signal_threshold": res["signal_threshold"],
         "flags": [f for f in res["flags"] if f != "ok"],
         "cell": {k: celda.get(k) for k in ("lat", "lon", "dist_km")}}
    b["status"] = _estado_por_flags(b["flags"])
    return b


def refresca_aerosoles(zonas=None, ahora=None):
    """Tarea de fondo (:20): refresca el reparto de AOD de cada zona. Nunca
    dos a la vez: si ya hay una en marcha, esta no hace nada."""
    if not (AEROSOLES_ENABLED and geoscf.GEOSCF_ENABLED):
        return {"omitido": "apagado"}
    if not _aerosoles_en_marcha.acquire(blocking=False):
        log.warning("[aerosoles] ya hay un refresco en marcha: este se omite")
        return {"omitido": "otro refresco en marcha"}
    try:
        _carga_aerosoles()
        with _metricas("aerosoles"):
            return _refresca_aerosoles(zonas, ahora)
    finally:
        _aerosoles_en_marcha.release()


def _refresca_aerosoles(zonas, ahora):
    t0 = time.time()
    ahora = time.time() if ahora is None else ahora
    zonas = list(zonas or _zonas_para_aerosoles())
    nuevos = {}                        # geo3 -> (bloque | None, motivo)
    grupos = {}                        # celda GEOS-CF -> zonas que caen en ella
    try:
        ej = geoscf.eje(geoscf.GEOSCF_XGC)
    except Exception as e:
        ej = None
        for g in zonas:
            nuevos[g] = (None, "eje de la NASA no disponible: %s" % e)
    # fin de la última hora que la NASA dice tener en XGC: si el resumen
    # acaba ahí, el dato es tan nuevo como puede ser
    fin_eje = (geoscf._cubo(ej, ej["n_tiempo"] - 1) + 3600) if ej else None
    if ej:
        for g in zonas:
            try:
                lat, lon = _punto_ref(g)
            except Exception as e:
                nuevos[g] = (None, "sin punto de referencia: %s" % e)
                continue
            c = geoscf.celda(lat, lon, ej)
            gr = grupos.setdefault((c["iy"], c["ix"]),
                                   {"lat": lat, "lon": lon, "celda": c,
                                    "zonas": []})
            gr["zonas"].append(g)
    for gr in grupos.values():
        restante = AEROSOLES_BUDGET_S - (time.time() - t0)
        if restante < 5:
            for g in gr["zonas"]:
                nuevos[g] = (None, "presupuesto de %gs agotado"
                             % AEROSOLES_BUDGET_S)
            continue
        try:
            comp = geoscf.fetch_components(
                AEROSOLES_PEDIR_H, lat=gr["lat"], lon=gr["lon"],
                presupuesto=min(geoscf.GEOSCF_BUDGET_S, restante))
            traza = dict(geoscf._ultima.get(geoscf.GEOSCF_XGC) or {})
            res = geoscf.resumen_aod(comp)
        except Exception as e:
            for g in gr["zonas"]:
                nuevos[g] = (None, "error: %s" % e)
            continue
        if res["status"] == "unavailable":
            motivo = res.get("reason") or "sin datos"
            if traza.get("parcial"):
                motivo += " (%s)" % traza["parcial"]
            for g in gr["zonas"]:
                nuevos[g] = (None, motivo)
            continue
        # hora de descarga real de esta celda (la tarea puede durar minutos)
        b = _bloque_geos(res, gr["celda"], ahora + (time.time() - t0))
        b["checked_at"] = _iso_utc(ahora)
        if traza.get("parcial"):
            # El llenado va de lo más nuevo a lo más antiguo: si se corta,
            # lo que falta suele ser lo VIEJO. Solo es 'stale' si además el
            # resumen no llega a la última hora que tiene la NASA (en
            # producción, el 20-dic, d2g salía 'stale' por no haber traído
            # las 24 h más antiguas de las 48 pedidas, con el dato al día).
            if fin_eje is not None and res["valid_until"] < fin_eje:
                b["flags"].append("stale")
                b["stale_reason"] = traza["parcial"]
                b["newer_until"] = _iso_utc(fin_eje)
                b["status"] = _estado_por_flags(b["flags"])
            else:
                b["fill_note"] = traza["parcial"]
        for g in gr["zonas"]:
            nuevos[g] = (b, None)
    with _aerosoles_lock:
        previo = copy.deepcopy(_aerosoles["zonas"])
    resultado = {}
    for g in zonas:
        b, motivo = nuevos.get(g, (None, "sin procesar"))
        if b is not None:
            resultado[g] = copy.deepcopy(b)
            continue
        v = previo.get(g)
        if v and v.get("valid_until") and v.get("status") != "unavailable":
            # se reutiliza el último bueno TAL CUAL: conserva valid_from,
            # valid_until y retrieved_at; solo se marca como viejo
            v = copy.deepcopy(v)
            v["flags"] = [f for f in v.get("flags", []) if f != "stale"]
            v["flags"].append("stale")
            v["status"] = _estado_por_flags(v["flags"])
            v["stale_reason"] = motivo
            v["checked_at"] = _iso_utc(ahora)
            resultado[g] = v
        else:
            resultado[g] = _bloque_geos_vacio(motivo, ahora)
    with _aerosoles_lock:
        _aerosoles["zonas"].update(resultado)
    _guarda_aerosoles()
    seg = time.time() - t0
    partes = []
    for g in zonas:
        b = resultado[g]
        if b.get("valid_until"):
            fin = _dt.datetime.strptime(b["valid_until"], "%Y-%m-%dT%H:%M:%SZ")
            edad = (ahora - _calendar.timegm(fin.timetuple())) / 3600.0
            partes.append("%s %s hasta %s (hace %.1f h), AOD %.3f, %s/%s h, "
                          "descargado %s" % (
                              g, b["status"], b["valid_until"], edad,
                              b.get("aod_total") or 0.0, b.get("common_hours"),
                              b.get("window_hours"), b.get("retrieved_at")))
        else:
            partes.append("%s %s (%s)" % (g, b["status"], b.get("reason")))
    log.info("[aerosoles] %d zonas en %d celdas, %.1f s (presupuesto %g s) | %s",
             len(zonas), len(grupos), seg, AEROSOLES_BUDGET_S,
             " | ".join(partes))
    return {"zonas": resultado, "celdas": len(grupos),
            "segundos": round(seg, 1)}


# Motivos de «sin datos» de los aerosoles, en inglés para la web. Los que no
# están (el texto de una excepción) se publican tal cual.
_MOTIVOS_EN = {
    "Open-Meteo rechazó la variable dust": "Open-Meteo rejected the dust variable",
    "todavía no hay consulta CAMS en este punto": "no CAMS query at this point yet",
    "la respuesta no trae la variable dust": "the response has no dust variable",
    "sin valores hasta ahora: todos nulos": "no values so far: all null",
    "todavía no se ha refrescado": "not refreshed yet",
    "sin datos": "no data",
    "sin procesar": "not processed",
    "los componentes no tienen ninguna hora en común":
        "the components have no hour in common",
}


def _motivo_en(txt):
    if not txt:
        return txt
    if txt in _MOTIVOS_EN:
        return _MOTIVOS_EN[txt]
    if txt.startswith("sin datos de: "):
        return "no data for: " + txt[len("sin datos de: "):]
    return txt


def _bloque_aerosoles_zona(g, ahora=None):
    """Lo que publica la tarjeta. Solo LEE: no llama a la NASA ni a CAMS."""
    if not AEROSOLES_ENABLED:
        return None
    ahora = time.time() if ahora is None else ahora
    _carga_aerosoles()
    with _aerosoles_lock:
        geos = copy.deepcopy(_aerosoles["zonas"].get(g))
    if geos is None:
        geos = _bloque_geos_vacio("todavía no se ha refrescado", ahora)
        geos.pop("checked_at", None)
    try:
        lat, lon = _punto_ref(g)
        polvo = polvo_cams_bloque(lat, lon, ahora)
    except Exception as e:
        polvo = {"model": "CAMS via Open-Meteo", "quantity": "dust",
                 "status": "unavailable", "reason": str(e)}
    for b in (geos, polvo):
        if isinstance(b, dict) and b.get("reason"):
            b["reason_en"] = _motivo_en(b["reason"])
    return {"geos_cf_aod": geos, "cams_dust_surface": polvo}


def _programa_aerosoles(sch):
    """Tarea de los aerosoles: a su minuto, sin solapes y sin acumular."""
    if not (AEROSOLES_ENABLED and geoscf.GEOSCF_ENABLED):
        return "apagados"
    from apscheduler.triggers.cron import CronTrigger
    try:
        disparo = CronTrigger(minute=AEROSOLES_MINUTE, timezone=sch.timezone)
    except ValueError as e:
        log.error("AEROSOLES_MINUTE=%r no vale (%s): aerosoles apagados",
                  AEROSOLES_MINUTE, e)
        return "apagados (AEROSOLES_MINUTE no vale)"
    sch.add_job(refresca_aerosoles, disparo, id="aerosoles",
                max_instances=1, coalesce=True, misfire_grace_time=600)
    return "minuto %s" % AEROSOLES_MINUTE


def publish_site():
    """Recopila estado actual + histórico de la BD analysis y publica a Pages."""
    try:
        c = analysis_db_client()
        # estado actual: ultimo punto por zona
        last = c.query(
            f'SELECT last("status_code") AS sc, last("aqi") AS aqi, '
            f'last("alerts_txt") AS al, last("trend_txt") AS tr, '
            f'last("prediction_txt") AS pred, last("pm25_last") AS pm25, '
            f'last("alerts_txt_en") AS al_en, last("trend_txt_en") AS tr_en, '
            f'last("prediction_txt_en") AS pred_en, '
            f'last("db_last") AS db, last("no2_last") AS no2, '
            f'last("wind_kmh") AS wind, last("wind_dir_txt") AS wdir, '
            f'last("wind_dir_deg") AS wdeg, '
            f'last("weather_desc") AS weather_desc, last("weather_icon") AS weather_icon, '
            f'last("temp_c") AS temp_c, last("cloud_pct") AS cloud_pct, '
            f'last("vis_km") AS vis_km, last("uv") AS uv, last("snow_12h") AS snow_12h, '
            f'last("pm25_conf") AS pm25c, '
            f'last("pm10_conf") AS pm10c, last("no2_conf") AS no2c, '
            f'last("o3_conf") AS o3c, last("pm25_corr_factor") AS pm25f, '
            f'last("ref_source") AS refsrc, last("ref_stations") AS refsts '
            f'FROM "{ANALYSIS_MEAS}" '
            f'WHERE time > now() - 6h GROUP BY "geo3"')
        st_name = {0: "ok", 1: "warning", 2: "critical"}
        conf_name = {2: "fiable", 1: "dudoso", 0: "no_fiable"}
        # rho / sesgo / n de todas las zonas en una consulta; cada zona publica
        # el suyo (antes cada zona llevaba el diccionario de TODAS)
        mc_todas = _read_metrics_conf(None)
        zones = []
        for (mname, tags), pts in last.items():
            if not tags:
                continue
            p = next(iter(pts), {})
            def cf(key):
                v = p.get(key)
                return conf_name.get(int(v)) if v is not None else None
            zones.append({
                "geo3": tags.get("geo3"),
                "status": st_name.get(int(p.get("sc") or 0), "?"),
                "aqi": p.get("aqi"),   # None si no hay dato: 0 es "aire óptimo" (issue #2)
                "pm25": p.get("pm25"), "noise_db": p.get("db"),
                "no2": p.get("no2"), "wind_kmh": p.get("wind"),
                "wind_dir_txt": p.get("wdir"),
                "wind_dir_txt_en": rumbo_en(p.get("wdir")),
                "wind_dir_deg": p.get("wdeg"),
                "weather_now": {
                    "weather_desc":    p.get("weather_desc"),
                    "weather_desc_en": weather_desc_en(p.get("weather_desc")),
                    "weather_icon":    p.get("weather_icon"),
                    "temperature_c":   p.get("temp_c"),
                    "cloud_cover_pct": p.get("cloud_pct"),
                    "visibility_km":   p.get("vis_km"),
                    "uv_index":        p.get("uv"),
                    "snow_next12h":    p.get("snow_12h"),
                },
                "alerts": p.get("al") or "",
                "trend": p.get("tr") or "",
                "prediction": p.get("pred") or "",
                # inglés: None si el punto es de antes de la 1.11.0 o del LLM
                "alerts_en": p.get("al_en"),
                "trend_en": p.get("tr_en"),
                "prediction_en": p.get("pred_en"),
                "confidence": {"pm25": cf("pm25c"), "pm10": cf("pm10c"),
                               "no2": cf("no2c"), "o3": cf("o3c")},
                # rho / sesgo / n por métrica frente a la referencia de la
                # zona (issues #4 y #5): {metrica: {rho, bias_pct, n}}
                "metrics_conf": mc_todas.get(tags.get("geo3")) or {},
                "pm25_corr_factor": p.get("pm25f"),
                # referencia usada para validar: euskadi | openaq | cams
                "ref_source": p.get("refsrc") or "cams",
                "ref_stations": p.get("refsts") or "",
                # Declarar qué ventana representa cada número (issue #6)
                "windows": {
                    "pm25": "último punto de la BD (1h)",
                    "caqi_pm25": "media 24h (CAQI)",
                    "noise_db": "último punto de la BD (1h)",
                },
            })
        # histórico para timeline/gráficas: series por hora por zona
        hist = c.query(
            f'SELECT mean("aqi") AS aqi, mean("pm25_last") AS pm25, '
            f'mean("db_last") AS noise_db, mean("status_code") AS status '
            f'FROM "{ANALYSIS_MEAS}" WHERE time > now() - {publisher.HISTORY_DAYS}d '
            f'GROUP BY "geo3", time(1h) fill(none)')
        # Serie de referencia oficial por zona (issue #4). Se cruza por
        # (zona, hora UTC) con _hora_utc() en los dos lados; "t" se publica
        # tal como viene de InfluxDB, sin cambiar su formato.
        ref_diag = {}
        ref_hist = _load_ref_history(publisher.HISTORY_DAYS, diag=ref_diag)
        # PM2.5 del modelo CAMS por zona y hora: serie aparte de la oficial
        cams_diag = {}
        cams_hist = _cams_para_historial([z.get("geo3") for z in zones],
                                         publisher.HISTORY_DAYS, diag=cams_diag)
        cams_cruzadas = {}
        points = []
        claves_analisis = set()
        t_invalidas = 0
        for (mname, tags), pts in hist.items():
            if not tags:
                continue
            g = tags.get("geo3")
            for p in pts:
                pt = {"geo3": g, "t": p["time"],
                      "aqi": _r(p.get("aqi")), "pm25": _r(p.get("pm25")),
                      "noise_db": _r(p.get("noise_db")),
                      "status": _r(p.get("status"))}
                # Añadir referencia si existe para esta zona y hora
                k = _hora_utc(p.get("time"))
                if k is None:
                    t_invalidas += 1
                else:
                    claves_analisis.add((g, k))
                    ref_entry = (ref_hist or {}).get(g, {}).get(k)
                    if ref_entry:
                        pt["ref_pm25"] = ref_entry.get("pm25")
                        pt["ref_source"] = ref_entry.get("source", "oficial")
                        pt["ref_n"] = ref_entry.get("n", 0)
                    cams_v = cams_hist.get(g, {}).get(k)
                    if cams_v is not None:
                        pt["cams_pm25"] = cams_v
                        cams_cruzadas[g] = cams_cruzadas.get(g, 0) + 1
                points.append(pt)
        c.close()
        _diagnostico_ref(ref_diag, ref_hist, claves_analisis, points, t_invalidas)
        if SATCOMP_ENABLED:
            log.info("[cams_historial] %s · %s s%s%s", " | ".join(
                "%s %d h del modelo, %d cruzadas" % (
                    g, len(cams_hist.get(g) or {}), cams_cruzadas.get(g, 0))
                for g in sorted(cams_hist)) or "ninguna zona",
                cams_diag.get("segundos", 0),
                " · %d con error" % cams_diag["fallidas"] if cams_diag.get("fallidas") else "",
                " · %d aplazadas (tope %g s)" % (cams_diag["aplazadas"], CAMS_HISTORIAL_BUDGET_S)
                if cams_diag.get("aplazadas") else "")
        # análisis individual por sensor dentro de cada zona
        nombres = _sensor_names()
        # última lectura de cada sensor: UNA lectura para todo (fichas de
        # state.json y tabla de sensors.json), por MAC. Un sensor que no esté
        # en el mapa sale con last_time null: ni se inventa ni se usa la hora
        # de publicación.
        ultimas = _ultimas_lecturas()
        for z in zones:
            g = z.get("geo3")
            sens_list = []
            for s in zone_sensors(g):
                r = analyze_zone_full(g, PUBLISH_HOURS, mac=s["mac"])
                if not r:
                    continue
                conf = r.get("confidence") or {}
                stt = r.get("statistics") or {}
                units = r.get("units") or {}
                # todas las métricas que ESTE sensor envía (las que tienen stats)
                metrics = {}
                for mkey, mstats in stt.items():
                    if not mstats:
                        continue
                    metrics[mkey] = {
                        "value": mstats.get("last_value"),
                        "label": units.get(mkey, METRICS.get(mkey, {}).get("label", mkey)),
                        "label_en": _etq(mkey, en=True),
                        "trend": mstats.get("trend"),
                        "confidence": conf.get(mkey, {}).get("label"),
                    }
                sens_list.append({
                    "mac": s["mac"],
                    "name": nombres.get(s["mac"], s["mac"][-6:]),
                    "status": r.get("status", "ok"),
                    "aqi": r.get("air_quality_index"),
                    "metrics": metrics,
                    "alerts": "; ".join(a.get("message", "") for a in r.get("alerts", [])),
                    "trend": r.get("trend", ""),
                    "prediction": r.get("prediction_6h", ""),
                    "data_quality_note": r.get("data_quality_note"),
                    "alerts_en": ("; ".join(a.get("message_en") or a.get("message", "")
                                            for a in r.get("alerts", []))
                                  if r.get("trend_en") is not None else None),
                    "trend_en": r.get("trend_en"),
                    "prediction_en": r.get("prediction_6h_en"),
                    "data_quality_note_en": r.get("data_quality_note_en"),
                    "pm_corrections": r.get("pm_corrections"),
                    # métricas que el sensor envía pero no se pueden analizar
                    # (ej. NH3 leyendo 1520 µg/m³, fuera del rango 0-400)
                    "discarded_metrics": r.get("discarded_metrics"),
                    "points": s["points"],
                    "last_time": ultimas.get(s["mac"]),
                })
            z["sensors"] = sens_list
            # notas de zona: consenso entre sensores, rosa, CAQI, episodios y corr. ambiental
            try:
                # la del análisis de este ciclo si la hay (misma zona y
                # ventana); si no, se calcula como antes
                zst = _stats_del_ciclo(g, None, PUBLISH_HOURS)
                if zst is None:
                    zst = zone_statistics(g, PUBLISH_HOURS)
                if zst:
                    cross = zst.get("cross_sensor") or {}
                    if cross.get("notes"):
                        z["peer_notes"] = " · ".join(cross["notes"])
                        if cross.get("notes_en"):
                            z["peer_notes_en"] = " · ".join(cross["notes_en"])
                    peer_by_mac = cross.get("sensors") or {}
                    for se in sens_list:
                        pk = peer_by_mac.get(se["mac"])
                        if pk and pk.get("labels"):
                            se["peer_check"] = pk["labels"]
                    rose = zst.get("pollution_rose") or {}
                    if rose.get("note"):
                        z["rose_note"] = rose["note"]
                        if rose.get("note_en"):
                            z["rose_note_en"] = rose["note_en"]
                    # nuevos campos P2.2, P2.3, P2.5
                    if zst.get("caqi"):
                        z["caqi"] = zst["caqi"]
                    if zst.get("episodes"):
                        z["episodes"] = zst["episodes"]
                    if zst.get("env_correlations"):
                        z["env_correlations"] = zst["env_correlations"]
            except Exception as e:
                log.warning("notas de zona no disponibles para %s: %s", g, e)
            # rosas de contaminacion y de vientos (7 y 30 dias) para la web
            try:
                ro = rosas_publicables(g)
                if ro:
                    z["rosas"] = ro
            except Exception as e:
                log.warning("rosas no disponibles para %s: %s", g, e)
            # aerosoles: contexto de modelo, del último refresco guardado
            try:
                aer = _bloque_aerosoles_zona(g)
                if aer:
                    z["aerosoles"] = aer
            except Exception as e:
                log.warning("aerosoles no disponibles para %s: %s", g, e)
        _zonas_publicadas[:] = [z["geo3"] for z in zones if z.get("geo3")]
        with _fase("json"):
            publisher.export_json(zones, points,
                                  meta={"measurement": MEASUREMENT, "source": "CanAirIO"})
        # listado completo de sensores CanAirIO activos
        try:
            sensors = collect_sensors(last_times=ultimas)
            with _fase("json"):
                publisher.export_sensors(
                    sensors,
                    ranges={m: list(i["range"]) for m, i in METRICS.items()
                            if i.get("range")})
        except Exception as e:
            log.warning("no pude exportar sensors.json: %s", e)
        with _fase("git"):
            publisher.git_publish()
        return len(zones), len(points)
    except Exception as e:
        log.error("publish_site fallo: %s", e)
        return 0, 0


def _r(v):
    return round(float(v), 2) if v is not None else None


def analyze_zone_full(geo3, hours, mac=None, skip_weather=False):
    zs = zone_statistics(geo3, hours, mac=mac)
    if not zs:
        return None
    _guarda_stats_ciclo(geo3, mac, hours, zs)
    weather = None
    if not skip_weather:
        try:
            weather = fetch_weather(geo3, *_punto_ref(geo3, mac=mac))
        except Exception as e:
            log.warning("clima no disponible para %s: %s", geo3, e)
    if ANALYSIS_MODE == "rules":
        result = rules_summary(zs, weather)
    else:
        try:
            result = call_ollama(build_prompt(zs, weather))
            if "error" in result and ANALYSIS_MODE == "auto":
                log.warning("LLM devolvio error en %s; uso reglas", geo3)
                result = rules_summary(zs, weather)
            else:
                result.setdefault("generator", "llm")
        except requests.RequestException as e:
            log.error("Ollama fallo para %s: %s", geo3, e)
            if ANALYSIS_MODE == "auto":
                result = rules_summary(zs, weather)
            else:
                result = {"error": f"LLM no disponible: {e}",
                          "hint": ("Revisa 'docker logs ollama'. En CPU "
                                   "antigua usa ANALYSIS_MODE=rules.")}
    result["geo3"] = geo3
    if mac:
        result["mac"] = mac
    result["units"] = zs.get("units")
    result["gas_conversion"] = zs.get("gas_conversion")
    result["statistics"] = zs["metrics"]
    result["correlations"] = zs["correlations"]
    result["threshold_alerts"] = zs["alerts"]
    result["reference_comparison"] = zs.get("reference_comparison")
    result["reference_notes"] = zs.get("reference_notes")
    result["confidence"] = zs.get("confidence")
    result["pm_corrections"] = zs.get("pm_corrections")
    result["cross_sensor"] = zs.get("cross_sensor")
    result["pollution_rose"] = zs.get("pollution_rose")
    result["caqi"] = zs.get("caqi")
    result["episodes"] = zs.get("episodes")
    result["hourly_profile"] = zs.get("hourly_profile")
    result["env_correlations"] = zs.get("env_correlations")
    result["official_stations"] = zs.get("official_stations")
    result["official_sources"] = zs.get("official_sources")
    result["official_comparison"] = zs.get("official_comparison")
    result["official_notes"] = zs.get("official_notes")
    result["official_provider"] = zs.get("official_provider")
    result["official_meta"] = zs.get("official_meta")
    result["aggregation"] = zs.get("aggregation")
    result["cleaning"] = zs.get("cleaning")
    result["skipped_no_signal"] = zs.get("skipped_no_signal")
    result["discarded_metrics"] = zs.get("discarded_metrics")
    result["weather"] = weather
    # Lden / Ld / Le / Ln: los nodos ya los publican, aqui solo se leen y se
    # contrastan con el RD 1367/2007 y con la guia de la OMS
    if mac is None:
        try:
            c = influx_client()
            try:
                result["acustica"] = acustica.informe(
                    c, MEASUREMENT, geo3, hours, nombres=_sensor_names())
            finally:
                c.close()
        except Exception as e:
            log.debug("informe acustico no disponible para %s: %s", geo3, e)
    return result

# ── Endpoints ────────────────────────────────────────────────────────────────
@app.route("/health")
def health():
    return jsonify({"status": "ok", "service": "ai-bridge-v2",
                    "db": INFLUX_DB, "measurement": MEASUREMENT,
                    "model": OLLAMA_MODEL})

@app.route("/zones")
def zones():
    hours = _horas_arg(ACTIVE_WINDOW_H)
    return jsonify({"zones": active_zones(hours), "window_hours": hours})

@app.route("/zones/all")
def zones_all():
    """Todas las zonas con datos, clasificadas por tier. Para diagnóstico global."""
    zs = all_zones_tiered()
    by_tier = {1: [], 2: [], 3: [], 4: []}
    for z in zs:
        by_tier[z["tier"]].append(z)
    return jsonify({
        "total": len(zs),
        "tier1_active": by_tier[1],
        "tier2_recent": by_tier[2],
        "tier3_dormant": by_tier[3],
        "tier4_historic": by_tier[4],
        "thresholds_h": {"tier1": TIER1_HOURS, "tier2": TIER2_HOURS,
                         "tier3": TIER3_HOURS},
    })

@app.route("/stats/<geo3>")
def stats_endpoint(geo3):
    hours = _horas_arg(DEFAULT_HOURS)
    zs = zone_statistics(geo3, hours)
    if not zs:
        return jsonify({"error": f"sin datos suficientes para {geo3}"}), 404
    return jsonify(zs)

@app.route("/weather/<geo3>")
def weather_endpoint(geo3):
    try:
        w = fetch_weather(geo3, *_punto_ref(geo3))
        if not w:
            return jsonify({"error": "open-meteo sin datos"}), 502
        return jsonify(w)
    except ValueError:
        return jsonify({"error": f"geohash inválido: {geo3}"}), 400

@app.route("/analysis/<geo3>")
def analysis_zone(geo3):
    hours = _horas_arg(DEFAULT_HOURS)
    res = analyze_zone_full(geo3, hours)
    if not res:
        return jsonify({"error": f"sin datos suficientes para {geo3}"}), 404
    return jsonify(res)

@app.route("/analysis/all")
def analysis_all():
    hours = _horas_arg(DEFAULT_HOURS)
    zs = active_zones()[:MAX_ZONES]
    results = []
    for z in zs:
        r = analyze_zone_full(z["geo3"], hours)
        if r:
            results.append(r)
    return jsonify({"zones_analyzed": len(results), "results": results})

@app.route("/zone-sensors/<geo3>")
def zone_sensors_endpoint(geo3):
    return jsonify({"geo3": geo3, "sensors": zone_sensors(geo3)})

@app.route("/cross-validation/<geo3>")
def cross_validation_endpoint(geo3):
    """Validación cruzada: cada sensor vs el consenso de sus vecinos."""
    hours = _horas_arg(DEFAULT_HOURS)
    try:
        out = cross_sensor_validation(geo3, hours)
        if not out:
            return jsonify({"error": f"menos de {CROSS_MIN_SENSORS} sensores "
                            f"comparables en {geo3}"}), 404
        return jsonify({"geo3": geo3, "hours": hours, **out})
    except ValidacionNoDisponible as e:
        return jsonify({"error": str(e)}), 503
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/pollution-rose/<geo3>")
def pollution_rose_endpoint(geo3):
    """Concentración media por sector de dirección del viento."""
    hours = _horas_arg(DEFAULT_HOURS)
    zs = zone_statistics(geo3, hours)
    if not zs:
        return jsonify({"error": f"sin datos suficientes para {geo3}"}), 404
    rose = zs.get("pollution_rose")
    if not rose:
        return jsonify({"error": "rosa no disponible (sin viento o sin PM)"}), 404
    return jsonify({"geo3": geo3, "hours": hours, **rose})

@app.route("/rosas/<geo3>")
def rosas_endpoint(geo3):
    """
    Las rosas que publica la web para la zona: de contaminacion (PM2.5 y PM10
    por tramos del ICA) y de vientos (Beaufort), en % de horas, 16 sectores,
    para cada ventana de ROSA_VENTANAS_H. ?fresco=1 ignora la cache.
    """
    ro = rosas_publicables(geo3, fresco=request.args.get("fresco") == "1")
    if not ro:
        return jsonify({"error": f"rosas no disponibles para {geo3}"}), 404
    return jsonify({"geo3": geo3, **ro})


@app.route("/analysis-sensor/<geo3>/<path:mac>")
def analysis_sensor(geo3, mac):
    """Análisis completo de UN sensor concreto (mac) dentro de una zona."""
    hours = _horas_arg(DEFAULT_HOURS)
    res = analyze_zone_full(geo3, hours, mac=mac)
    if not res:
        return jsonify({"error": f"sin datos para {mac} en {geo3}"}), 404
    return jsonify(res)

@app.route("/analysis-sensors/<geo3>")
def analysis_sensors_zone(geo3):
    """Análisis individual de TODOS los sensores de una zona."""
    hours = _horas_arg(DEFAULT_HOURS)
    out = []
    for s in zone_sensors(geo3):
        r = analyze_zone_full(geo3, hours, mac=s["mac"])
        if r:
            r["points"] = s["points"]
            out.append(r)
    return jsonify({"geo3": geo3, "sensors_analyzed": len(out), "results": out})

@app.route("/sensors")
def sensors_endpoint():
    try:
        rows = collect_sensors()
        return jsonify({"count": len(rows), "sensors": rows})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

def _primera_zona_activa():
    """
    geo3 de la zona con el dato más reciente. Los endpoints de diagnóstico la
    usan cuando no se les pasa ninguna, para que el proyecto no dependa de una
    zona concreta del despliegue original.
    """
    try:
        zs = all_zones_tiered()
        return zs[0]["geo3"] if zs else None
    except Exception:
        return None


@app.route("/ref-history")
@app.route("/ref-history/<geo3>")
def ref_history_endpoint(geo3=None):
    """
    Historial de cabina acumulado, por zona y métrica, y si ya da para TPB-D.
    """
    try:
        st = ref_history_state(geo3)
        listas = sorted({f"{g}/{m}" for g, mm in st.items()
                         for m, d in mm.items() if d.get("tpbd_ready")})
        return jsonify({
            "enabled": REF_HIST_ENABLE,
            "keep_days": REF_HIST_DAYS,
            "tpbd_min_days": 24,
            "tpbd_ready": listas,
            "note": ("TPB-D (Allka 2025, cap. 3) necesita M >= 24 días completos "
                     "de perfiles diarios de cabina porque β = 24/M debe ser <= 1. "
                     "Con 40-60 días el margen es cómodo. Un día cuenta si trae "
                     "al menos 20 de sus 24 horas."),
            "zones": st,
        })
    except Exception as e:
        log.exception("ref-history")
        return jsonify({"error": str(e)}), 500

@app.route("/acustica")
@app.route("/acustica/<geo3>")
def acustica_endpoint(geo3=None):
    """
    Indicadores acusticos de largo plazo y los dos veredictos. Sin zona,
    recorre las activas.
    """
    try:
        hours = _horas_arg(TIER3_HOURS)
        if geo3:
            zonas = [geo3]
        else:
            zonas = [z["geo3"] if isinstance(z, dict) else z
                     for z in (active_zones() or [])]
        out = {}
        c = influx_client()
        try:
            nombres = _sensor_names()
            for g in zonas:
                inf = acustica.informe(c, MEASUREMENT, g, hours, nombres=nombres)
                if inf:
                    out[g] = inf
        finally:
            c.close()
        return jsonify({
            "enabled": acustica.ACU_ENABLE,
            "hours": hours,
            "area_por_defecto": acustica.ACU_AREA_DEFAULT,
            "fuente_oms": acustica.ACU_FUENTE,
            "umbrales_cotejo_db": {"coherente": acustica.ACU_COH_DB,
                                   "divergente": acustica.ACU_DIV_DB},
            "recorrido_max_zona_db": acustica.ACU_MAX_SPREAD_DB,
            "normativa": {
                "rd_1367_2007": acustica.RD_OBJETIVOS,
                "oms_2018": acustica.OMS_GUIA,
            },
            "zones": out,
        })
    except Exception as e:
        log.exception("acustica")
        return jsonify({"error": str(e)}), 500

@app.route("/narrativa/<geo3>")
def narrativa_endpoint(geo3):
    """
    Redacta el analisis de una zona en castellano llamando a una API remota.

    NO se llama en el ciclo: solo aqui, a peticion, para que no haya gasto sin
    una accion explicita. Y el texto solo se publica si todas sus cifras estan
    en los datos de entrada; si no, se devuelve en 'texto_rechazado' para que se
    pueda inspeccionar, y 'texto' viene vacio.
    """
    try:
        hours = _horas_arg(TIER3_HOURS)
        forzar = request.args.get("forzar") in ("1", "true", "si")
        ok, falta = narrador.disponible()
        if not ok:
            return jsonify({
                "disponible": False, "falta": falta,
                "modelo": narrador.NARRA_MODEL,
                "base_url": narrador.NARRA_BASE_URL,
                "nota": ("el narrador esta desactivado: no se llama a ninguna "
                         "API ni se gasta nada. Hace falta " +
                         " y ".join(falta) + " en el .env."),
            })
        res = analyze_zone_full(geo3, hours)
        if not res:
            return jsonify({"error": f"sin analisis para {geo3}"}), 404
        acu = res.get("acustica")
        out = narrador.narra(res, acustica_inf=acu, forzar=forzar)
        out["geo3"] = geo3
        out["hours"] = hours
        return jsonify(out)
    except Exception as e:
        log.exception("narrativa")
        return jsonify({"error": str(e)}), 500

@app.route("/drift")
@app.route("/drift/<geo3>")
def drift_endpoint(geo3=None):
    """
    Deriva del factor de corrección (regla α-de-W). Sin zona, recorre las
    activas. Lee pm_factor_history, que hasta ahora solo se escribía.

    Por zona publica la serie de la ZONA y, en 'sensores', el resumen de
    cada sensor con historial propio (1.6.0). ?mac=<mac> da el detalle
    completo de un sensor.
    """
    try:
        mac = request.args.get("mac") or None
        if geo3:
            zonas = [geo3]
        else:
            zonas = [z["geo3"] if isinstance(z, dict) else z
                     for z in (active_zones() or [])]
        try:
            nombres = _sensor_names()
        except Exception:
            nombres = {}
        out = {}
        for g in zonas:
            leido = _drift_lee(g)
            if mac:
                d = detect_factor_drift(g, mac=mac, _leido=leido)
                if d:
                    d["name"] = nombres.get(mac)
                    out[g] = d
                continue
            d = detect_factor_drift(g, _leido=leido)
            sens = drift_sensores(g, _leido=leido)
            for mk, v in sens.items():
                v["name"] = nombres.get(mk, mk[-6:])
            if d or sens:
                d = d or {"mac": "zona", "metrics": {}}
                d["sensores"] = sens
                d["sensores_en_deriva"] = sorted(
                    mk for mk, v in sens.items()
                    if any(x.get("status") == "deriva"
                           for x in v["metrics"].values()))
                out[g] = d
        return jsonify({
            "enabled": DRIFT_ENABLE,
            "window_days": DRIFT_W, "alpha": DRIFT_ALPHA,
            "min_days": DRIFT_MIN_DAYS, "k_sigmas": DRIFT_K,
            "band_min_pct": DRIFT_BAND_MIN_PCT,
            "note": ("factor = referencia / sensor. Si sube, el sensor lee cada "
                     "vez más bajo frente a la cabina."),
            "zones": out,
        })
    except Exception as e:
        log.exception("drift")
        return jsonify({"error": str(e)}), 500

@app.route("/esod-debug/<geo3>")
def esod_debug(geo3):
    """
    Diagnóstico de ESOD-WH. Compara, métrica a métrica, lo que ve el crudo con
    lo que sobrevive a la limpieza, y muestra el estado del repositorio
    histórico. Es la forma de comprobar si el filtro de ventana estaba borrando
    episodios reales.
    """
    try:
        hours = _horas_arg(TIER3_HOURS)
        mac = request.args.get("mac") or None
        raw = fetch_zone_series(geo3, hours, mac=mac, info={})
        if not raw:
            return jsonify({"error": f"sin datos para {geo3}"}), 404
        hist = _esod_hist_load(geo3, mac)
        out = {}
        for m, (t, v) in raw.items():
            lo, hi = METRICS[m]["range"]
            ok = (v >= lo) & (v <= hi)
            vr = v[ok]
            if len(vr) < 5:
                continue
            med = float(np.median(vr)); mad = float(np.median(np.abs(vr - med)))
            techo = med + MAD_FACTOR * mad / 0.6745 if mad > 0 else None
            th = (THRESHOLDS.get(m) or {}).get("warn")
            # con ESOD-WH
            _, vc, info = clean_series(t, v, m, hist=hist)
            # sin ESOD-WH, para tener el antes/después en la misma llamada
            global ESOD_ENABLE
            _prev = ESOD_ENABLE; ESOD_ENABLE = False
            try:
                _, vc0, info0 = clean_series(t, v, m, hist=None)
            finally:
                ESOD_ENABLE = _prev
            hh = hist.get(m) or {}
            out[m] = {
                "raw_points": int(len(vr)),
                "raw_median": round(med, 2),
                "raw_max": round(float(np.max(vr)), 2),
                "mad_ceiling": round(techo, 2) if techo is not None else None,
                "episode_threshold": th,
                "threshold_above_ceiling": (
                    bool(th is not None and techo is not None and th > techo)),
                "hours_over_threshold_raw": (
                    int(np.sum(vr >= th)) if th is not None else None),
                "kept_without_esod": int(len(vc0)),
                "kept_with_esod": int(len(vc)),
                "rescued_history": info.get("rescued_history", 0),
                "rescued_run": info.get("rescued_run", 0),
                "dropped_outlier_before": info0.get("dropped_outlier", 0),
                "dropped_outlier_now": info.get("dropped_outlier", 0),
                "history_hours_ready": len(hh),
                "history_min_n": ESOD_HIST_MIN_N,
            }
        return jsonify({
            "geo3": geo3, "mac": mac, "hours": hours,
            "esod_enabled": ESOD_ENABLE,
            "run_hours": ESOD_RUN_H,
            "hist_days": ESOD_HIST_DAYS,
            "hist_k": ESOD_HIST_K,
            "note": ("threshold_above_ceiling=true significa que el umbral de "
                     "episodio está por encima del techo que impone el MAD: sin "
                     "ESOD-WH ese episodio era imposible de detectar."),
            "metrics": out,
        })
    except Exception as e:
        log.exception("esod-debug")
        return jsonify({"error": str(e)}), 500

@app.route("/euskadi-debug")
@app.route("/euskadi-debug/<geo3>")
@_protegida("diagnóstico de Euskadi")
def euskadi_debug(geo3=None):
    """
    Diagnóstico de la red vasca. Sin argumento usa la zona de referencia
    (EUSKADI_DEBUG_ZONE, o la primera zona activa); con
    /euskadi-debug/<geo3> prueba esa zona.
    Muestra el índice descubierto, qué estaciones elige por cercanía y qué
    métricas aporta cada una.
    """
    geo3 = geo3 or os.getenv("EUSKADI_DEBUG_ZONE") or _primera_zona_activa()
    out = {"enabled": euskadi.EUSKADI_ENABLED, "zone": geo3,
           "radius_km": euskadi.EUSKADI_RADIUS_KM,
           "max_fetch": euskadi.EUSKADI_MAX_FETCH,
           "hour_offset": euskadi.EUSKADI_HOUR_OFFSET,
           "forced_stations": euskadi.EUSKADI_STATIONS or None,
           "detail": {}}
    try:
        idx = euskadi.fetch_station_index()
        out["index_size"] = len(idx)
    except Exception as e:
        out["index_error"] = str(e)
        return jsonify(out), 502

    lat, lon, nsens = zone_sensor_center(geo3)
    out["center"] = {"lat": round(lat, 4) if lat is not None else None,
                     "lon": round(lon, 4) if lon is not None else None,
                     "sensors_located": nsens}
    try:
        near = euskadi.resolve_stations(lat=lat, lon=lon)
    except Exception as e:
        out["select_error"] = str(e)
        return jsonify(out), 502
    out["selected"] = [{"name": s.get("name"), "slug": s.get("slug"),
                        "dist_km": s.get("dist_km"), "town": s.get("town")}
                       for s in near if isinstance(s, dict)]
    for st in near:
        label = st.get("name") if isinstance(st, dict) else st
        try:
            s = euskadi.fetch_station(st)
            out["detail"][label] = {m: len(v) for m, v in s.items()} or "vacio"
        except Exception as e:
            out["detail"][label] = f"error: {e}"
    try:
        combined, src = euskadi.fetch_official_series(72, lat=lat, lon=lon)
        out["combined_metrics"] = {m: len(v) for m, v in combined.items()}
        out["sources"] = src
        faltan = [m for m in euskadi.EUSKADI_TARGET_METRICS if m not in combined]
        out["uncovered_metrics"] = faltan or None
    except Exception as e:
        out["combined_error"] = str(e)
    return jsonify(out)

@app.route("/openaq-debug")
@app.route("/openaq-debug/<geo3>")
@_protegida("diagnóstico de OpenAQ")
def openaq_debug(geo3=None):
    """
    Diagnóstico de la referencia global OpenAQ para una zona: qué estaciones
    oficiales hay en el radio, qué métricas miden y cuántas horas se obtienen.
    """
    geo3 = geo3 or os.getenv("OPENAQ_DEBUG_ZONE") or _primera_zona_activa()
    hours = _horas_arg(48)
    lat, lon, nsens = zone_sensor_center(geo3)
    if lat is None:
        return jsonify({"error": f"sin posicion para la zona {geo3}"}), 404
    try:
        out = openaq.diagnose(lat, lon, hours=hours)
    except Exception as e:
        return jsonify({"zone": geo3, "error": str(e)}), 502
    out["zone"] = geo3
    out["center"] = {"lat": round(lat, 4), "lon": round(lon, 4),
                     "sensors_located": nsens}
    return jsonify(out)

@app.route("/eea-debug")
@app.route("/eea-debug/<geo3>")
@_protegida("diagnóstico de la EEA")
def eea_debug(geo3=None):
    """
    Diagnóstico de la referencia europea EEA para una zona, con un cotejo de
    ALINEACIÓN HORARIA contra Euskadi cuando las dos fuentes cubren el punto:
    sirven las mismas cabinas, así que si el parquet de la EEA etiquetara la
    hora con otro criterio, el desfase sale aquí como un lag != 0 y se corrige
    con EEA_HOUR_OFFSET sin tocar código.
    """
    geo3 = geo3 or _primera_zona_activa()
    hours = _horas_arg(48)
    lat, lon, nsens = zone_sensor_center(geo3)
    if lat is None:
        return jsonify({"error": f"sin posicion para la zona {geo3}"}), 404
    try:
        out = eea.diagnose(lat, lon, hours=hours)
    except Exception as e:
        return jsonify({"zone": geo3, "error": str(e)}), 502
    out["zone"] = geo3
    out["center"] = {"lat": round(lat, 4), "lon": round(lon, 4),
                     "sensors_located": nsens}

    # Cotejo contra la red local: la MISMA cabina por los dos caminos, no
    # los promedios de cada fuente. La version anterior comparaba promedios
    # de conjuntos distintos de cabinas y salian desfases de -2 a +2 h segun
    # la metrica; su nota recomendaba tocar EEA_HOUR_OFFSET, que habria sido
    # un error. El veredicto lo da eea.cotejo_con, que solo dictamina un
    # desfase si todas las parejas que coinciden al dato estan de acuerdo.
    try:
        if euskadi.EUSKADI_ENABLED and out.get("series_horas"):
            out["cotejo_euskadi"] = eea.cotejo_con(euskadi, hours, lat, lon)
    except Exception as e:
        out["cotejo_error"] = str(e)
    return jsonify(out)

@app.route("/aerosoles-debug")
@app.route("/aerosoles-debug/<geo3>")
def aerosoles_debug(geo3=None):
    """
    Lo que publicaría la tarjeta de aerosoles de cada zona, dónde se guarda
    y qué ha devuelto CAMS para el polvo en cada punto. Con ?refrescar=1
    lanza el refresco de la NASA ahora (puede tardar AEROSOLES_BUDGET_S);
    si ya hay uno en marcha, no lanza otro.
    """
    refresco = None
    if request.args.get("refrescar"):
        if not _admin_ok():
            return _admin_denegado("refresco manual de la NASA")
        r = refresca_aerosoles(zonas=[geo3] if geo3 else None)
        refresco = {k: v for k, v in r.items() if k != "zonas"}
    _carga_aerosoles()
    with _aerosoles_lock:
        guardadas = sorted(_aerosoles["zonas"])
    zonas = [geo3] if geo3 else sorted(set(guardadas) | set(_zonas_publicadas))
    ruta = _ruta_aerosoles()
    out = {"enabled": AEROSOLES_ENABLED and geoscf.GEOSCF_ENABLED,
           "minuto": AEROSOLES_MINUTE, "presupuesto_s": AEROSOLES_BUDGET_S,
           "cache_dir": geoscf.GEOSCF_CACHE_DIR,
           "cache_dir_efectiva": os.path.dirname(ruta), "fichero": ruta,
           "fichero_existe": os.path.exists(ruta),
           "zonas_publicadas": list(_zonas_publicadas),
           "zonas": {g: _bloque_aerosoles_zona(g) for g in zonas},
           "cams_polvo_puntos": {
               "%s,%s" % k: {"presente": e["presente"], "unidad": e["unidad"],
                             "horas": len(e["serie"]), "nulos": e["nulos"],
                             "ultima_hora": (_iso_utc(max(e["serie"]))
                                             if e["serie"] else None),
                             "recibido": _iso_utc(e["recibido"])}
               for k, e in sorted(_cams_polvo.items())},
           "cams_polvo_rechazado": _CAMS_POLVO["rechazado"]}
    if refresco is not None:
        out["refresco"] = refresco
    return jsonify(out)


@app.route("/geoscf-debug")
@app.route("/geoscf-debug/<geo3>")
@_protegida("diagnóstico de GEOS-CF (NASA)")
def geoscf_debug(geo3=None):
    """
    Segundo modelo (NASA GEOS-CF v2) en el punto de la zona, o de un sensor
    con ?mac=: eje de tiempo, celda, series, AOD por componente y un cotejo
    contra las cabinas oficiales y contra CAMS pedido en el MISMO punto, con
    cual de los dos modelos queda mas cerca de las cabinas en cada metrica.

    SOLO LECTURA: no toca el analisis ni el historico. GEOS-CF se valido
    con este endpoint el 24-nov-2026 y se descarto como referencia
    (docs/VALIDACION.md, caso 11). Por defecto 7 dias: GEOS-CF llega con
    retraso (el flujo de análisis; geoscf.py habla de un día, y
    retraso_h lo mide en cada llamada) y el cotejo pide al menos 24 horas
    comunes.
    """
    geo3 = geo3 or _primera_zona_activa()
    hours = _horas_arg(168)
    mac = request.args.get("mac") or None
    lat, lon, nsens = zone_sensor_center(geo3, mac=mac)
    if lat is None:
        return jsonify({"error": f"sin posicion para la zona {geo3}"}), 404
    out = geoscf.diagnose(lat, lon, hours=hours)
    out.update({"zone": geo3, "hours": hours, "mac": mac,
                "center": {"lat": round(lat, 4), "lon": round(lon, 4),
                           "sensors_located": nsens}})
    # donde pide CAMS el analisis de produccion (desde la 1.6.0, en los
    # sensores redondeado a REF_POINT_GRID_DEG; con REF_POINT_MODE=celda, en
    # el centro de la celda geo3 como antes)
    try:
        cla, clo = _punto_ref(geo3, mac=mac)
        out["cams_produccion"] = {
            "lat": round(cla, 4), "lon": round(clo, 4),
            "modo": REF_POINT_MODE,
            "dist_km": round(geoscf._haversine_km(lat, lon, cla, clo), 1)}
    except Exception:
        pass
    if not geoscf.GEOSCF_ENABLED or "error_eje" in out \
            or not any((out.get("series_horas") or {}).values()):
        return jsonify(out)
    # lo que diagnose() acaba de llenar, sin volver a la red (presupuesto 0 =
    # solo cache): si el llenado quedo a medias, el cotejo va con lo que hay
    try:
        geos, _meta = geoscf.fetch_series(hours, lat=lat, lon=lon,
                                          presupuesto=0)
    except Exception as e:
        out["error_series"] = str(e)
        return jsonify(out)

    oficial, cams, ref = None, None, {}
    try:
        off, _src, meta = fetch_official_any(geo3, hours, mac=mac)
        if off:
            oficial = off
            out["oficial"] = {"provider": meta.get("provider"),
                              "stations": meta.get("stations")}
    except Exception as e:
        out["oficial_error"] = str(e)
    if SATCOMP_ENABLED:
        try:
            ref = fetch_reference(geo3, hours, lat=lat, lon=lon)
            cams = {m: s for m, s in ref.items() if m != "aod" and s}
            out["cams_punto"] = {"lat": round(lat, 4), "lon": round(lon, 4)}
        except Exception as e:
            out["cams_error"] = str(e)
    out["cotejo"] = geoscf.cotejo(geos, oficial, cams)
    # AOD total: la suma de componentes troposfericos de GEOS-CF frente al
    # AOD de CAMS. Columna, no suelo: sirve para ver si los dos modelos
    # ven el mismo episodio, no para calibrar.
    try:
        comp = geoscf.fetch_components(min(hours, 72), lat=lat, lon=lon,
                                       presupuesto=0)
        if comp and ref.get("aod"):
            tot = {}
            for s in comp.values():
                for t, v in s.items():
                    tot[t] = tot.get(t, 0.0) + v
            r = geoscf.compara(tot, ref["aod"])
            if r:
                out["cotejo"]["contra_cams"]["aod"] = r
    except Exception as e:
        out["aod_error"] = str(e)
    return jsonify(out)

def _series_limpias_lectura(geo3, hours, mac=None):
    """
    Las MISMAS series limpias que zone_statistics (rango fisico, MAD con
    rescate ESOD-WH contra el historico, interpolacion), pero SIN escribir:
    zone_statistics graba cada ciclo en el historico ESOD y un endpoint de
    diagnostico no debe alimentarlo. Asi las etiquetas que calcula
    /punto-debug son las que publicaria el analisis.
    """
    raw = fetch_zone_series(geo3, hours, mac=mac)
    if not raw:
        return {}
    convert_gases(raw)
    hist = _esod_hist_load(geo3, mac)
    out = {}
    for m, (t, v) in raw.items():
        if m not in METRICS:
            continue
        tc, vc, _info = clean_series(t, v, m, hist=hist)
        if len(vc) >= 6 and float(np.std(vc)) >= 1e-9:
            out[m] = (tc, vc)
    return out


def _dif_angular(a, b):
    """Diferencia entre dos direcciones, en grados (0..180)."""
    return abs((a - b + 180.0) % 360.0 - 180.0)


def _sector_dominante(rosa, m="pm25"):
    """Sector de la rosa con la media mas alta (al menos 3 h), o None."""
    sec = ((rosa or {}).get("sectors") or {}).get(m) or {}
    cand = {k: d for k, d in sec.items() if k != "calma" and d["n"] >= 3}
    if not cand:
        return None
    k = max(cand, key=lambda x: cand[x]["mean"])
    return {"sector": k, "media": cand[k]["mean"], "horas": cand[k]["n"]}


@app.route("/punto-debug")
@app.route("/punto-debug/<geo3>")
@_protegida("diagnóstico del punto de referencia")
def punto_debug(geo3=None):
    """
    Cuanto cuesta pedir CAMS, la meteo y el viento en el CENTRO de la celda
    geo3 (lo que hacia el analisis hasta la 1.6.0) en vez de donde estan los
    sensores (lo que hace ahora, ver _punto_ref). La celda mide ~156 km: su
    centro cae a 62 km de Barakaldo (ezt), a 43 km de Bogota (d2g) y a 18 km
    de Cali (d29), lo destapo /geoscf-debug. 'sensores' es el punto que usa
    produccion, ya redondeado a REF_POINT_GRID_DEG.

    Pide todo en los dos sitios y mide, con las cabinas y con los propios
    sensores como arbitros:
      - CAMS frente a las cabinas en cada punto: cual se acerca mas;
      - las etiquetas de confianza que publicaria el analisis con cada uno
        (solo CAMS y finales, tras combinar con las cabinas) y cuales
        cambiarian; y el factor de PM contra CAMS;
      - el viento: cuanto difiere la direccion hora a hora y si cambia el
        sector dominante de la rosa de PM2.5;
      - la presion del modelo en cada punto frente a la que miden los
        sensores (delata un desnivel).

    SOLO LECTURA: no escribe en el historico ESOD, ni en el de factores, ni
    en el de cabina. Fue la medida con la que se decidio el cambio
    (docs/VALIDACION.md, caso 12); sigue sirviendo para zonas nuevas.
    """
    geo3 = geo3 or _primera_zona_activa()
    hours = _horas_arg(168)
    mac = request.args.get("mac") or None
    slat, slon, nsens = zone_sensor_center(geo3, mac=mac)
    if slat is None:
        return jsonify({"error": f"sin posicion para la zona {geo3}"}), 404
    clat, clon = geohash_center(geo3)
    # el punto de los sensores, tal como lo usa produccion (redondeado); si
    # REF_POINT_MODE=celda, el centroide sin redondear, para seguir midiendo
    plat, plon = (_punto_ref(geo3, mac=mac) if REF_POINT_MODE != "celda"
                  else (slat, slon))
    dist = round(geoscf._haversine_km(plat, plon, clat, clon), 1)
    out = {"zone": geo3, "hours": hours, "mac": mac,
           "modo_produccion": REF_POINT_MODE,
           "puntos": {"centro_celda": {"lat": round(clat, 4),
                                       "lon": round(clon, 4)},
                      "sensores": {"lat": round(plat, 4),
                                   "lon": round(plon, 4), "n": nsens,
                                   "centroide": {"lat": round(slat, 4),
                                                 "lon": round(slon, 4)}},
                      "distancia_km": dist},
           "errores": {}}
    slat, slon = plat, plon
    sitios = {"centro": (clat, clon), "sensores": (slat, slon)}
    series_clean = _series_limpias_lectura(geo3, hours, mac=mac)
    out["metricas_sensor"] = sorted(series_clean)

    # ── 1. CAMS en los dos sitios y cabinas ─────────────────────────────────
    refs = {}
    if SATCOMP_ENABLED:
        for k, (la, lo) in sitios.items():
            try:
                refs[k] = fetch_reference(geo3, hours, lat=la, lon=lo)
            except Exception as e:
                out["errores"]["cams_" + k] = str(e)
    ultimo = lambda m: (float(series_clean[m][1][-1])
                        if m in series_clean and len(series_clean[m][1])
                        else None)
    off, prov = None, None
    try:
        off, _src, meta = fetch_official_any(
            geo3, hours, t_c=ultimo("tmp"), p_hpa=ultimo("prs"), mac=mac)
        prov = (meta or {}).get("provider")
        out["oficial"] = {"provider": prov,
                          "stations": len((meta or {}).get("stations") or [])}
    except Exception as e:
        out["errores"]["oficial"] = str(e)

    # ── 2. CAMS frente a las cabinas, en cada sitio ─────────────────────────
    if off and len(refs) == 2:
        cc = {}
        for m in sorted(set(off) & set(refs["centro"]) & set(refs["sensores"])
                        - {"aod"}):
            a = geoscf.compara(refs["centro"][m], off[m])
            b = geoscf.compara(refs["sensores"][m], off[m])
            q = geoscf.quien_se_acerca(refs["centro"][m], refs["sensores"][m],
                                       off[m], nombres=("centro", "sensores"))
            if a or b:
                cc[m] = {"centro": a, "sensores": b,
                         "mas_cerca": (q or {}).get("mas_cerca"),
                         "error_abs_mediano": (
                             {"centro": q["error_centro"],
                              "sensores": q["error_sensores"]} if q else None)}
        out["cams_contra_cabinas"] = cc

    # ── 3. Etiquetas y factores que publicaria el analisis ──────────────────
    off_conf = None
    if off:
        off_conf = build_confidence(compare_with_reference(series_clean, off))
    por_sitio = {}
    for k, ref in refs.items():
        comp = compare_with_reference(series_clean, ref)
        conf = build_confidence(comp)
        # sin cabina el analisis publica la de CAMS sin 'source'; aqui se
        # dice de donde sale, que es lo que se esta comparando
        final = (merge_confidence(conf, off_conf, official_source=prov or
                                  "oficial") if off_conf else
                 {m: dict(c, source="cams") for m, c in conf.items()})
        por_sitio[k] = {"solo_cams": conf, "final": final,
                        "factor": pm_corrections(comp, basis="cams")}
    if len(por_sitio) == 2:
        et, et_cams, fac = {}, {}, {}
        c, s = por_sitio["centro"], por_sitio["sensores"]
        for m in sorted(set(c["final"]) | set(s["final"])):
            fc, fs = c["final"].get(m) or {}, s["final"].get(m) or {}
            et[m] = {"centro": fc.get("label"), "fuente_centro": fc.get("source"),
                     "sensores": fs.get("label"),
                     "fuente_sensores": fs.get("source"),
                     "cambia": fc.get("label") != fs.get("label")}
        for m in sorted(set(c["solo_cams"]) | set(s["solo_cams"])):
            ac, asn = c["solo_cams"].get(m) or {}, s["solo_cams"].get(m) or {}
            et_cams[m] = {"centro": ac.get("label"), "sensores": asn.get("label"),
                          "rho": {"centro": ac.get("spearman_rho"),
                                  "sensores": asn.get("spearman_rho")},
                          "sesgo_pct": {"centro": ac.get("bias_pct"),
                                        "sensores": asn.get("bias_pct")},
                          "cambia": ac.get("label") != asn.get("label")}
        for m in sorted(set(c["factor"]) | set(s["factor"])):
            fac[m] = {"centro": (c["factor"].get(m) or {}).get("factor"),
                      "sensores": (s["factor"].get(m) or {}).get("factor")}
        out["etiquetas_finales"] = et
        out["etiquetas_solo_cams"] = et_cams
        out["factor_pm_contra_cams"] = fac or None

    # ── 4. Viento, presion y rosa ───────────────────────────────────────────
    vientos = {}
    for k, (la, lo) in sitios.items():
        try:
            vientos[k] = fetch_wind_series(geo3, hours, lat=la, lon=lo)
        except Exception as e:
            out["errores"]["viento_" + k] = str(e)
    if len(vientos) == 2:
        wc, ws = vientos["centro"], vientos["sensores"]
        hs = sorted(set(wc) & set(ws))
        difs = [_dif_angular(wc[h][1], ws[h][1]) for h in hs
                if wc[h][0] >= ROSE_CALM_KMH and ws[h][0] >= ROSE_CALM_KMH]
        med = lambda xs: (round(float(np.median(xs)), 1) if xs else None)
        out["viento"] = {
            "horas": len(hs), "horas_sin_calma_en_ambos": len(difs),
            "dif_direccion_mediana_deg": med(difs),
            "pct_horas_dif_mayor_45": (round(100.0 * sum(d > 45 for d in difs)
                                             / len(difs), 1) if difs else None),
            "vel_mediana_kmh": {"centro": med([wc[h][0] for h in hs]),
                                "sensores": med([ws[h][0] for h in hs])}}
        out["presion_hpa"] = {
            "centro": med([wc[h][3] for h in hs if wc[h][3] is not None]),
            "sensores": med([ws[h][3] for h in hs if ws[h][3] is not None]),
            "medida_por_sensores": (med([float(x) for x in
                                         series_clean["prs"][1]])
                                    if "prs" in series_clean else None)}
        rosas = {k: pollution_rose(geo3, hours, series_clean, lat=la, lon=lo)
                 for k, (la, lo) in sitios.items()}
        out["rosa_pm25_sector_dominante"] = {
            k: _sector_dominante(r) for k, r in rosas.items()}
        out["rosa_nota"] = {k: (r or {}).get("note") for k, r in rosas.items()}

    # meteo "ahora" (la que muestra el analisis y lee el narrador) frente a
    # lo ultimo que han medido los propios sensores
    ahora = {}
    for k, (la, lo) in sitios.items():
        try:
            n = (fetch_weather(geo3, lat=la, lon=lo) or {}).get("now") or {}
            ahora[k] = {"temp_c": n.get("temperature_c"),
                        "hr_pct": n.get("humidity_pct"),
                        "presion_hpa": n.get("pressure_hpa")}
        except Exception as e:
            out["errores"]["meteo_" + k] = str(e)
    if ahora:
        r1 = lambda x: None if x is None else round(x, 1)
        ahora["medido_por_sensores"] = {"temp_c": r1(ultimo("tmp")),
                                        "hr_pct": r1(ultimo("hum")),
                                        "presion_hpa": r1(ultimo("prs"))}
        out["meteo_ahora"] = ahora

    # ── 5. Resumen ──────────────────────────────────────────────────────────
    res = {"distancia_km": dist}
    votos = [v.get("mas_cerca") for v in (out.get("cams_contra_cabinas") or
                                          {}).values() if v.get("mas_cerca")]
    if votos:
        res["cams_mas_cerca_de_cabinas"] = {k: votos.count(k) for k in
                                            ("sensores", "centro", "empate")
                                            if k in votos}
    if "etiquetas_finales" in out:
        res["etiquetas_finales_que_cambian"] = sorted(
            m for m, e in out["etiquetas_finales"].items() if e["cambia"])
        res["etiquetas_solo_cams_que_cambian"] = sorted(
            m for m, e in out["etiquetas_solo_cams"].items() if e["cambia"])
    if out.get("viento"):
        res["viento_dif_mayor_45_pct"] = out["viento"]["pct_horas_dif_mayor_45"]
        dc = (out["rosa_pm25_sector_dominante"].get("centro") or {}).get("sector")
        ds = (out["rosa_pm25_sector_dominante"].get("sensores") or {}).get("sector")
        res["rosa_pm25_cambia_de_sector"] = (dc != ds) if (dc and ds) else None
    out["resumen"] = res
    if not out["errores"]:
        del out["errores"]
    return jsonify(out)


def _rho_spearman(a, b):
    """Spearman robusto: None si no hay varianza o sale NaN."""
    if len(a) < 3 or len(set(a)) < 2 or len(set(b)) < 2:
        return None
    r, _p = sps.spearmanr(a, b)
    return None if r != r else float(r)


def _lag_scan_series(sens, ref, lags=tuple(range(-3, 4)), min_n=48,
                     n_boot=200, semilla=0):
    """
    Correla la serie horaria de los sensores ({hora: valor}) con una
    referencia oficial desplazada 'lag' horas: la hora h del sensor se
    empareja con ref[h + lag]. El maximo de correlacion cae en la alineacion
    buena; lag > 0 significa que la referencia etiqueta el mismo aire 'lag'
    horas MAS TARDE que los sensores.

    Se calcula sobre niveles y sobre DIFERENCIAS hora a hora. Los niveles de
    PM varian despacio y, desplazados una hora, se siguen pareciendo mucho:
    su maximo sale romo. Las diferencias quitan la tendencia lenta y dejan un
    maximo mas nitido; son el criterio cuando hay datos para calcularlas.

    INCERTIDUMBRE. Con n ~ 330 horas el error tipico de una rho es ~0,055, y
    los margenes entre desfases contiguos suelen ser menores. La primera
    version decidia con un umbral de margen fijo (0,02) y en produccion dio
    'hora_buena' a partir de una sola metrica con margen 0,07: ruido. Ahora
    se remuestrean DIAS completos (bootstrap por bloques: respeta la
    autocorrelacion dentro del dia) n_boot veces y se cuenta cuantas gana
    cada desfase. 'estabilidad' es la fraccion de remuestreos en que gana el
    mejor; por debajo de 0,8 la metrica no vota.
    """
    res, pares_dif, pares_niv = {}, {}, {}
    for lag in lags:
        d = lag * 3600
        hs = sorted(h for h in sens if (h + d) in ref)
        if len(hs) < min_n:
            continue
        niv = [(h // 86400, sens[h], ref[h + d]) for h in hs]
        dif = [(h // 86400, sens[h + 3600] - sens[h],
                ref[h + 3600 + d] - ref[h + d]) for h in hs
               if (h + 3600) in sens and (h + 3600 + d) in ref]
        pares_niv[lag], pares_dif[lag] = niv, dif
        res[lag] = {"n": len(hs),
                    "rho_niveles": _rho_spearman([p[1] for p in niv],
                                                 [p[2] for p in niv]),
                    "rho_diferencias": (
                        _rho_spearman([p[1] for p in dif], [p[2] for p in dif])
                        if len(dif) >= min_n else None)}
    validos = {k: v for k, v in res.items() if v["rho_niveles"] is not None}
    if not validos:
        return None
    usar_dif = all(v["rho_diferencias"] is not None for v in validos.values())
    criterio = "rho_diferencias" if usar_dif else "rho_niveles"
    pares = pares_dif if usar_dif else pares_niv
    mejor = max(validos, key=lambda k: (validos[k][criterio], -abs(k)))
    orden = sorted((v[criterio] for v in validos.values()), reverse=True)

    # bootstrap por dias
    por_dia = {lag: {} for lag in validos}
    for lag in validos:
        for dia, a, b in pares[lag]:
            por_dia[lag].setdefault(dia, []).append((a, b))
    dias = sorted(set().union(*(set(x) for x in por_dia.values())))
    gana = {lag: 0 for lag in validos}
    rng = np.random.default_rng(semilla)
    validas = 0
    if len(dias) >= 5:
        for _ in range(n_boot):
            muestra = rng.choice(dias, size=len(dias), replace=True)
            mejor_b, rho_b = None, None
            for lag in validos:
                pa = [p for dia in muestra for p in por_dia[lag].get(dia, ())]
                if len(pa) < min_n:
                    continue
                rho = _rho_spearman([p[0] for p in pa], [p[1] for p in pa])
                if rho is not None and (rho_b is None or rho > rho_b or (
                        rho == rho_b and abs(lag) < abs(mejor_b))):
                    mejor_b, rho_b = lag, rho
            if mejor_b is not None:
                gana[mejor_b] += 1
                validas += 1
    estabilidad = (gana[mejor] / validas) if validas else None

    r = lambda x: None if x is None else round(x, 3)
    return {"mejor_lag_h": mejor, "criterio": criterio,
            "rho_mejor": r(validos[mejor][criterio]),
            "rho_en_lag_0": r((validos.get(0) or {}).get(criterio)),
            "margen": r(orden[0] - orden[1]) if len(orden) > 1 else None,
            "estabilidad": r(estabilidad),
            "bootstrap": {str(k): r(v / validas) for k, v in sorted(gana.items())
                          if validas and v},
            "dias": len(dias),
            "rho_niveles_mejor": r(validos[mejor]["rho_niveles"]),
            "rho_niveles_lag_0": r((validos.get(0) or {}).get("rho_niveles")),
            "por_lag": {str(k): {"n": v["n"],
                                 "rho_niveles": r(v["rho_niveles"]),
                                 "rho_diferencias": r(v["rho_diferencias"])}
                        for k, v in sorted(res.items())}}


def _veredicto_lag(por_metrica, offset_actual, variable,
                   rho_min=0.15, estabilidad_min=0.8, votos_min=2):
    """
    Consenso de una fuente. Solo vota una metrica cuyo mejor desfase gana en
    al menos el 80 % de los remuestreos por dias; y hacen falta al menos dos
    metricas de acuerdo para dictaminar. Con un solo voto es un 'indicio',
    no un veredicto: la primera version dio 'hora_buena' con un voto de
    margen 0,07, que estaba dentro del error.
    """
    votos = {m: r["mejor_lag_h"] for m, r in por_metrica.items()
             if r["rho_mejor"] is not None and r["rho_mejor"] >= rho_min
             and r.get("estabilidad") is not None
             and r["estabilidad"] >= estabilidad_min}
    out = {"votan": votos}
    lags = sorted(set(votos.values()))
    if not votos:
        out["veredicto"] = "inconcluso"
        out["nota"] = ("ninguna metrica fija su desfase en al menos el %d %% "
                       "de los remuestreos por dias: los datos no deciden la "
                       "hora. Prueba con ?hours=720 o con un sensor junto a "
                       "una cabina (?mac=)." % round(estabilidad_min * 100))
    elif len(lags) > 1:
        out["veredicto"] = "inconsistente"
        out["nota"] = ("las metricas que votan discrepan (%s): no toques "
                       "nada." % lags)
    elif len(votos) < votos_min:
        out["veredicto"] = "indicio"
        out["lag_h"] = lags[0]
        out["nota"] = ("solo %d metrica fija su desfase (%+d h); hacen falta "
                       "%d de acuerdo para dictaminar. No toques nada por esto."
                       % (len(votos), lags[0], votos_min))
    elif lags == [0]:
        out["veredicto"] = "hora_buena"
        out["nota"] = ("%d metricas casan con esta fuente sin desplazarla, "
                       "cada una en al menos el %d %% de los remuestreos: su "
                       "sellado horario es correcto."
                       % (len(votos), round(estabilidad_min * 100)))
    else:
        L = lags[0]
        out["veredicto"] = "desfasada"
        out["lag_h"] = L
        out["nota"] = ("%d metricas casan con esta fuente desplazada %+d h: "
                       "etiqueta el aire %d h %s." % (
                           len(votos), L, abs(L),
                           "tarde" if L > 0 else "pronto"))
        if offset_actual is not None:
            out["nota"] += (" Se corrige con %s=%d (ahora %d)."
                            % (variable, offset_actual - L, offset_actual))
    return out


@app.route("/lag-scan")
@app.route("/lag-scan/<geo3>")
@_protegida("barrido de desfases")
def lag_scan(geo3=None):
    """
    ¿Que fuente oficial tiene bien la hora? Los sensores fechan en UTC desde
    InfluxDB y son el arbitro INDEPENDIENTE: se correla su serie horaria con
    cada fuente oficial desplazada de -3 a +3 h, y el maximo cae en la
    alineacion buena.

    Nace del cotejo EEA-Euskadi: las mismas cabinas, identicas al dato, salen
    una hora mas tarde en la EEA. Eso dice que discrepan, no quien tiene
    razon, y el sellado de euskadi.py (-1 h, version 1.0.0) se valido solo con
    "subio el rho de PM2.5", corrigiendo a la vez un error de -23 h en la
    hora 24 que por si solo ya lo habria subido.

    SOLO LECTURA: lee la serie de la zona con fetch_zone_series y un filtro de
    rango fisico, sin pasar por zone_statistics, que escribe en el historico
    ESOD.
    """
    geo3 = geo3 or _primera_zona_activa()
    hours = _horas_arg(336)
    # un sensor junto a una cabina sigue sus oscilaciones hora a hora mucho
    # mejor que la mediana de la zona: mas senal para fechar
    mac = request.args.get("mac") or None
    raw = fetch_zone_series(geo3, hours, mac=mac)
    if not raw:
        return jsonify({"error": f"sin datos de sensores en {geo3}"}), 404
    convert_gases(raw)
    sens = {}
    for m, (t, v) in raw.items():
        if m not in METRICS:
            continue
        lo, hi = METRICS[m]["range"]
        por_h = {}
        for ti, vi in zip(t, v):
            vi = float(vi)
            if vi == vi and lo <= vi <= hi:
                por_h.setdefault(int(ti // 3600) * 3600, []).append(vi)
        if len(por_h) >= 48:
            sens[m] = {h: sum(x) / len(x) for h, x in por_h.items()}

    fuentes, offsets = {}, {}
    off, _src, meta = fetch_official_any(geo3, hours, mac=mac)
    prov = (meta or {}).get("provider")
    if off and prov:
        fuentes[prov] = off
    if prov == "euskadi":
        offsets["euskadi"] = (getattr(euskadi, "EUSKADI_HOUR_OFFSET", None),
                              "EUSKADI_HOUR_OFFSET")
    lat, lon, _n = zone_sensor_center(geo3, mac=mac)
    if eea.EEA_ENABLED and lat is not None and prov != "eea":
        try:
            s_eea, _f = eea.fetch_official_series(hours, lat=lat, lon=lon)
            if s_eea:
                fuentes["eea"] = s_eea
        except Exception as e:
            log.warning("lag-scan: EEA no disponible en %s: %s", geo3, e)
    if "eea" in fuentes:
        offsets["eea"] = (eea.EEA_HOUR_OFFSET, "EEA_HOUR_OFFSET")
    # GEOS-CF: modelo, no cabina, pero su hora tambien hay que fecharla
    # (sella las medias horarias en el centro de la hora: ver geoscf.py)
    if geoscf.GEOSCF_ENABLED and lat is not None:
        try:
            s_geo, _m = geoscf.fetch_series(hours, lat=lat, lon=lon)
            if s_geo:
                fuentes["geoscf"] = s_geo
                offsets["geoscf"] = (geoscf.GEOSCF_HOUR_OFFSET,
                                     "GEOSCF_HOUR_OFFSET")
        except Exception as e:
            log.warning("lag-scan: GEOS-CF no disponible en %s: %s", geo3, e)

    out = {"zone": geo3, "hours": hours, "mac": mac,
           "metricas_sensor": sorted(sens), "fuentes": {}}
    for nombre, ref in fuentes.items():
        por_m = {}
        for m in sorted(set(sens) & set(ref)):
            r = _lag_scan_series(sens[m], ref[m])
            if r:
                por_m[m] = r
        actual, variable = offsets.get(nombre, (None, None))
        out["fuentes"][nombre] = {"metricas": por_m,
                                  **_veredicto_lag(por_m, actual, variable)}

    # coherencia con el cotejo estacion a estacion: alli la EEA salia +1 h
    # respecto a euskadi; aqui lag(eea) - lag(euskadi) deberia dar lo mismo
    fe, fu = out["fuentes"].get("eea"), out["fuentes"].get("euskadi")
    datables = ("hora_buena", "desfasada")
    if fe and fu and fe["veredicto"] in datables and fu["veredicto"] in datables:
        out["diferencia_eea_menos_euskadi_h"] = (fe.get("lag_h", 0)
                                                 - fu.get("lag_h", 0))
    return jsonify(out)

@app.route("/official-sources")
@_protegida("fuentes oficiales")
def official_sources_endpoint():
    """
    Qué fuente de referencia oficial le toca a cada zona activa. Útil para ver
    de un golpe cuántas zonas han dejado de depender solo de CAMS.
    """
    max_tier = int(request.args.get("max_tier", 2))
    out = {"zones": [], "max_tier": max_tier}
    try:
        zones = all_zones_tiered()
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    for z in zones:
        if z.get("tier", 9) > max_tier:
            continue
        geo3 = z["geo3"]
        lat, lon, nsens = zone_sensor_center(geo3)
        row = {"geo3": geo3, "tier": z.get("tier"),
               "lat": round(lat, 4) if lat else None,
               "lon": round(lon, 4) if lon else None,
               "sensors_located": nsens, "provider": None, "stations": []}
        if lat is not None:
            try:
                near = euskadi.resolve_stations(lat=lat, lon=lon)
            except Exception:
                near = []
            if near:
                row["provider"] = "euskadi"
                row["stations"] = [s.get("name") for s in near
                                   if isinstance(s, dict)]
            elif openaq.OPENAQ_ENABLED and openaq.OPENAQ_API_KEY:
                try:
                    locs = openaq.find_locations(lat, lon)
                except Exception as e:
                    row["error"] = str(e)
                    locs = []
                if locs:
                    row["provider"] = "openaq"
                    row["stations"] = [l["name"] for l in locs]
            if row["provider"] is None and eea.EEA_ENABLED:
                try:
                    cerca = eea.nearest_stations(lat, lon)
                except Exception as e:
                    row["error"] = str(e)
                    cerca = []
                if cerca:
                    row["provider"] = "eea"
                    row["stations"] = [s["eoi"] for s in cerca]
        row["provider"] = row["provider"] or "cams"
        out["zones"].append(row)
    out["count"] = len(out["zones"])
    return jsonify(out)

@app.route("/compare-official/<geo3>")
def compare_official_endpoint(geo3):
    hours = _horas_arg(DEFAULT_HOURS)
    zs = zone_statistics(geo3, hours)
    if not zs:
        return jsonify({"error": f"sin datos suficientes para {geo3}"}), 404
    return jsonify({"geo3": geo3, "hours": hours,
                    "official_provider": zs.get("official_provider"),
                    "official_meta": zs.get("official_meta"),
                    "official_stations": zs.get("official_stations"),
                    "official_sources": zs.get("official_sources"),
                    "official_comparison": zs.get("official_comparison"),
                    "official_notes": zs.get("official_notes"),
                    "official_confidence": zs.get("official_confidence")})

@app.route("/compare/<geo3>")
def compare_endpoint(geo3):
    hours = _horas_arg(DEFAULT_HOURS)
    zs = zone_statistics(geo3, hours)
    if not zs:
        return jsonify({"error": f"sin datos suficientes para {geo3}"}), 404
    return jsonify({"geo3": geo3, "hours": hours,
                    "reference_comparison": zs.get("reference_comparison"),
                    "reference_notes": zs.get("reference_notes"),
                    "confidence": zs.get("confidence")})

@app.route("/publish")
def publish_endpoint():
    if _admin_activo() and not _admin_ok():
        return _admin_denegado("publicación manual")
    with _metricas("publicación manual"):
        nz, npts = publish_site()
    return jsonify({"published": bool(nz or npts), "zones": nz, "points": npts,
                    "enabled": publisher.PUBLISH_ENABLED})

@app.route("/run-cycle")
def run_cycle_endpoint():
    """Dispara el ciclo de analisis ahora (analiza zonas, guarda historico, avisa)."""
    if _admin_activo() and not _admin_ok():
        return _admin_denegado("ciclo manual")
    with _metricas("ciclo manual"):
        scheduled_analysis()
    return jsonify({"triggered": True})

@app.route("/telegram/test")
def telegram_test():
    if _admin_activo() and not _admin_ok():
        return _admin_denegado("prueba de Telegram")
    ok = telegram_send("\u2705 ai-bridge: prueba de Telegram correcta.")
    return jsonify({"sent": ok,
                    "configured": bool(TELEGRAM_TOKEN and TELEGRAM_CHAT_ID)})

@app.route("/summary/daily")
def summary_daily_endpoint():
    if _admin_activo() and not _admin_ok():
        return _admin_denegado("resumen diario")
    daily_summary()
    return jsonify({"triggered": True})

# ── Ciclo programado ─────────────────────────────────────────────────────────
def scheduled_analysis():
    """
    P2.4: Análisis estratificado por tier — sin límite de zonas.
    Tier 1 (< TIER1_HOURS): análisis completo cada ciclo.
    Tier 2 (< TIER2_HOURS): análisis completo en ciclos pares (cada 2 ciclos).
    Tier 3 (< TIER3_HOURS): solo estadística, sin meteo ni rosa, cada 6 ciclos.
    Tier 4 (históricas): una vez al día, solo estadística.
    """
    with _metricas("ciclo") as m, _contexto_ciclo():
        _ciclo(m)


def _ciclo(m):
    try:
        all_z = all_zones_tiered()
        if not all_z:
            log.info("[AI] sin zonas con datos en la base")
            return
        cycle_n = getattr(scheduled_analysis, "_cycle", 0) + 1
        scheduled_analysis._cycle = cycle_n
        m["nombre"] += f" {cycle_n}"

        t1 = [z for z in all_z if z["tier"] == 1]
        t2 = [z for z in all_z if z["tier"] == 2 and cycle_n % 2 == 0]
        t3 = [z for z in all_z if z["tier"] == 3 and cycle_n % 6 == 0]
        t4 = [z for z in all_z if z["tier"] == 4]  # se gestionan en daily

        to_process = t1 + t2 + t3
        log.info("[AI] ciclo %d: %d zonas tier1, %d tier2, %d tier3, %d tier4 (históric.)",
                 cycle_n, len(t1), len(t2), len(t3), len(t4))

        with _fase("zonas"):
            for z in to_process:
                g = z["geo3"]; tier = z["tier"]
                try:
                    # tier 3: análisis reducido (sin meteo ni rosa para ahorrar peticiones)
                    r = analyze_zone_full(g, DEFAULT_HOURS,
                                          skip_weather=(tier >= 3 and TIER3_NO_WEATHER))
                    if not r:
                        continue
                    store_analysis(r)
                    maybe_alert_critical(r)
                    log.info("[AI][%s] tier=%d status=%s AQI=%s alertas=%d",
                             g, tier, r.get("status", "?"),
                             r.get("air_quality_index", "?"),
                             len(r.get("alerts", [])))
                except Exception as e:
                    log.error("[AI][%s] error: %s", g, e)

        if publisher.PUBLISH_ENABLED:
            with _fase("publicacion"):
                nz, npts = publish_site()
            log.info("[publisher] %d zonas, %d puntos historicos", nz, npts)
    except Exception as e:
        log.error("[AI] ciclo fallido: %s", e)

def _programa_ciclos(sch, ahora=None):
    """
    Programa el ciclo en 'sch' y devuelve cómo, para el log de arranque.

    Con ANALYSIS_MINUTES (por defecto "5,35") corre a esos minutos de cada
    hora, y además una vez al arrancar si el siguiente queda a más de
    ARRANQUE_MARGEN_S. Si ANALYSIS_MINUTES está vacío o no vale, cada
    ANALYSIS_INTERVAL segundos desde el arranque, como hasta la 1.9.0.
    """
    from datetime import datetime, timedelta
    ahora = ahora or datetime.now(sch.timezone)
    if ANALYSIS_MINUTES:
        from apscheduler.triggers.cron import CronTrigger
        try:
            disparo = CronTrigger(minute=ANALYSIS_MINUTES, timezone=sch.timezone)
        except ValueError as e:
            log.error("ANALYSIS_MINUTES=%r no vale (%s): ciclo cada %d s",
                      ANALYSIS_MINUTES, e, ANALYSIS_INTERVAL)
            disparo = None
        if disparo is not None:
            # coalesce + margen: si el planificador llega tarde (máquina
            # cargada) el ciclo corre igual, una sola vez, en vez de perderse
            sch.add_job(scheduled_analysis, disparo, id="ciclo",
                        coalesce=True, misfire_grace_time=300)
            siguiente = disparo.get_next_fire_time(None, ahora)
            if (siguiente - ahora).total_seconds() > ARRANQUE_MARGEN_S:
                sch.add_job(scheduled_analysis, "date", id="ciclo_arranque",
                            run_date=ahora + timedelta(seconds=15))
                return f"minutos {ANALYSIS_MINUTES} + uno al arrancar"
            return f"minutos {ANALYSIS_MINUTES}"
    sch.add_job(scheduled_analysis, "interval", seconds=ANALYSIS_INTERVAL,
                id="ciclo", next_run_time=ahora + timedelta(seconds=15))
    return f"cada {ANALYSIS_INTERVAL} s"

if __name__ == "__main__":
    from apscheduler.events import EVENT_JOB_MAX_INSTANCES, EVENT_JOB_MISSED
    sch = BackgroundScheduler()
    programa = _programa_ciclos(sch)
    programa_aer = _programa_aerosoles(sch)
    sch.add_job(daily_summary, "cron", hour=DAILY_SUMMARY_HOUR, minute=0)

    def _ciclo_omitido(ev):
        # el ciclo anterior seguía en marcha (max_instances=1) o no se pudo
        # lanzar a su hora: si pasa, el ciclo dura más que el hueco entre dos.
        # Solo cuentan los ciclos; la de aerosoles o el resumen se avisan.
        if str(ev.job_id).startswith("ciclo"):
            _ciclos_omitidos["n"] += 1
        log.warning("[métricas] ejecución omitida de %s (%d ciclos desde el "
                    "arranque)", ev.job_id, _ciclos_omitidos["n"])
    sch.add_listener(_ciclo_omitido, EVENT_JOB_MAX_INSTANCES | EVENT_JOB_MISSED)
    sch.start()
    if not _admin_activo():
        log.warning("ADMIN_TOKEN sin definir: /run-cycle, /publish, "
                    "/telegram/test y /summary/daily quedan abiertos a quien "
                    "llegue al puerto 5000, y el refresco manual de "
                    "aerosoles (?refrescar=1) desactivado")
    log.info("ai-bridge v2 | db=%s meas=%s | modelo=%s | ciclo: %s | "
             "aerosoles: %s | admin: %s | "
             "tiers=%d/%d/%dh | historico=%s | telegram=%s | resumen=%02d:00",
             INFLUX_DB, MEASUREMENT, OLLAMA_MODEL, programa, programa_aer,
             "token" if _admin_activo() else "sin token",
             TIER1_HOURS, TIER2_HOURS, TIER3_HOURS, ANALYSIS_DB,
             "on" if (TELEGRAM_TOKEN and TELEGRAM_CHAT_ID) else "off",
             DAILY_SUMMARY_HOUR)
    app.run(host="0.0.0.0", port=5000)