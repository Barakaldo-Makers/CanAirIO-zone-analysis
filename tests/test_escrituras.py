# SPDX-License-Identifier: GPL-3.0-or-later
# CanAirIO-zone-analysis — pruebas
# Copyright (C) 2026 Barakaldo Makers
#
# Segunda tanda (1.9.0): qué escribe el análisis, cuándo y cuánto.
#
#   cd tests && python3 test_escrituras.py
#
# Hermético: InfluxDB simulado que guarda lo que se le escribe.
import collections
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ai-bridge"))

import app  # noqa: E402

FALLOS = []


def check(nombre, cond, detalle=""):
    if cond:
        print(f"  OK  {nombre}")
    else:
        print(f"FALLO {nombre}  {detalle}")
        FALLOS.append(nombre)


class RS:
    def __init__(self, filas=()):
        self.filas = list(filas)

    def items(self):
        return self.filas


ESCRITO = []        # puntos escritos, en orden
CONSULTAS = []


class Cli:
    def switch_database(self, *a):
        pass

    def write_points(self, puntos, *a, **k):
        ESCRITO.extend(puntos)
        return True

    def query(self, q, *a, **k):
        CONSULTAS.append(q)
        return RS()

    def close(self):
        pass

    def get_list_database(self):
        return [{"name": app.ANALYSIS_DB}]


app.influx_client = lambda *a, **k: Cli()
app.analysis_db_client = lambda *a, **k: Cli()
app._ESOD_DB_LISTA[0] = True

H0 = 1_780_000_000 // 3600 * 3600
SERIE = {"pm25": {H0: 5.5, H0 + 3600: 6.0}, "pm10": {H0: 9.0}}

# ─────────────────────────────────────────────────────────────────────────────
print("== A. ref_history por sensor ==")
ESCRITO.clear()
app._ref_hist_save("ezt", "euskadi", SERIE)
app._ref_hist_save("ezt", "euskadi", SERIE, mac="A8:46:74:40:6C:66")
zona = [p for p in ESCRITO if "mac" not in p["tags"]]
sensor = [p for p in ESCRITO if p["tags"].get("mac") == "A8:46:74:40:6C:66"]
check("A1 la serie de zona se guarda como siempre, sin tag mac",
      len(zona) == 3 and all(set(p["tags"]) == {"geo3", "provider", "metric"}
                             for p in zona), str(zona[:1]))
check("A2 la del sensor lleva su mac: ya no pisa la de la zona",
      len(sensor) == 3, str(sensor[:1]))
claves = {(p["measurement"], tuple(sorted(p["tags"].items())), p["time"]) for p in ESCRITO}
check("A3 zona y sensor son series distintas en InfluxDB (no se sobrescriben)",
      len(claves) == 6, str(len(claves)))
CONSULTAS.clear()
app._load_ref_history(30)
app.ref_history_state("ezt")
check("A4 history.json y /ref-history leen solo la serie de zona",
      len(CONSULTAS) == 2 and all("\"mac\" = ''" in q for q in CONSULTAS),
      str(CONSULTAS))

# ─────────────────────────────────────────────────────────────────────────────
print("== C. solo lo que cambia ==")
import numpy as _np  # noqa: E402

app._YA_ESCRITO.clear()
ahora = int(app.time.time() // 3600) * 3600
t48 = _np.array([ahora - (47 - i) * 3600 for i in range(48)], dtype=float)
v48 = _np.array([10.0 + i % 7 for i in range(48)])
ESCRITO.clear()
app._esod_hist_save("ezt", None, "pm25", t48, v48)
n1 = len(ESCRITO)
ESCRITO.clear()
app._esod_hist_save("ezt", None, "pm25", t48, v48)
n2 = len(ESCRITO)
check("C1 la primera vez se escriben las 48 h; la segunda, idéntica, nada",
      n1 == 48 and n2 == 0, f"{n1} {n2}")
v_hora = v48.copy()
v_hora[-1] += 0.5                               # la hora en curso cambia
t_mas = _np.append(t48, ahora + 3600)           # y llega una hora nueva
ESCRITO.clear()
app._esod_hist_save("ezt", None, "pm25", t_mas, _np.append(v_hora, 3.0))
check("C2 solo se manda lo que cambió: la hora en curso y la nueva",
      sorted(p["time"] // 10**9 for p in ESCRITO) == [ahora, ahora + 3600],
      str([p["time"] // 10**9 - ahora for p in ESCRITO]))
ESCRITO.clear()
app._esod_hist_save("ezt", "A8:46:74:40:6C:66", "pm25", t48, v48)
check("C3 otra serie (un sensor) con los mismos valores sí se escribe: la "
      "memoria es por serie", len(ESCRITO) == 48, str(len(ESCRITO)))
# una hora que llega tarde a la referencia
ref1 = {"pm25": {ahora - 7200: 5.0, ahora - 3600: 6.0}}
ref2 = {"pm25": {ahora - 10800: 4.0, ahora - 7200: 5.0, ahora - 3600: 6.0}}
ESCRITO.clear()
app._ref_hist_save("ezt", "euskadi", ref1)
app._ref_hist_save("ezt", "euskadi", ref2)
check("C4 referencia: una hora que llega tarde se escribe; las repetidas no",
      len(ESCRITO) == 3 and ESCRITO[-1]["time"] // 10**9 == ahora - 10800,
      str([p["time"] // 10**9 - ahora for p in ESCRITO]))


class CliRoto(Cli):
    def write_points(self, puntos, *a, **k):
        raise ConnectionError("InfluxDB no responde")


orig_db = app._esod_db
app._esod_db = lambda: CliRoto()
app._ref_hist_save("ezt", "openaq", ref1)
app._esod_db = orig_db
ESCRITO.clear()
app._ref_hist_save("ezt", "openaq", ref1)
check("C5 si la escritura falla, no se da por escrita: se reintenta en el "
      "siguiente ciclo", len(ESCRITO) == 2, str(len(ESCRITO)))
LIN = []
import logging as _lg  # noqa: E402
_h = _lg.Handler()
_h.emit = lambda rec: LIN.append(rec.getMessage())
app.log.addHandler(_h)
app.log.setLevel(_lg.INFO)
with app._metricas("prueba"):
    app._esod_hist_save("ezt", None, "pm25", t48, v48)
app.log.removeHandler(_h)
check("C6 la línea de métricas dice cuántos puntos se ahorraron",
      any("47 sin cambios" in m for m in LIN), str(LIN[-1:]))
# poda de la memoria
app._YA_ESCRITO.clear()
viejo = (ahora - 30 * 86400) * 10**9
for i in range(app._YA_ESCRITO_TOPE + 5):
    app._YA_ESCRITO[("esod_history", (("i", str(i)),), viejo)] = {"v": 1.0}
app._recuerda_escritos([(("esod_history", (("x", "y"),), ahora * 10**9), {"v": 2.0})])
check("C7 la memoria no crece sin fin: al pasar el tope olvida lo que el "
      "ciclo ya no puede reescribir", len(app._YA_ESCRITO) == 1,
      str(len(app._YA_ESCRITO)))
app._YA_ESCRITO.clear()
check("C8 lo que recuerda es la ventana más larga más un día (3 días por "
      "defecto)", app._YA_ESCRITO_DIAS == 3.0, str(app._YA_ESCRITO_DIAS))
for i in range(app._YA_ESCRITO_TOPE):
    dias = 4 if i % 2 else 1          # la mitad fuera de la ventana
    app._YA_ESCRITO[("esod_history", (("i", str(i)),),
                     (ahora - dias * 86400) * 10**9)] = {"v": 1.0}
app._recuerda_escritos([(("esod_history", (("x", "y"),), ahora * 10**9), {"v": 2.0})])
check("C9 al pasar el tope conserva lo que está dentro de la ventana",
      len(app._YA_ESCRITO) == app._YA_ESCRITO_TOPE // 2 + 1,
      str(len(app._YA_ESCRITO)))
app._YA_ESCRITO.clear()

# Dos ciclos a la vez (el programado y /run-cycle): uno poda mientras otro
# anota. Sin cerrojo esto daba «dictionary changed size during iteration».
import threading  # noqa: E402
_tope, _sw = app._YA_ESCRITO_TOPE, sys.getswitchinterval()
app._YA_ESCRITO_TOPE = 2000
sys.setswitchinterval(1e-6)
ERR = []


def _hilo(n):
    try:
        for r in range(200):
            app._recuerda_escritos([
                (("esod_history", (("h", f"{n}-{r}-{i}"),),
                  (ahora - (4 if i % 2 else 1) * 86400) * 10**9), {"v": 1.0})
                for i in range(60)])
            app._sin_repetidos([{"measurement": "esod_history",
                                 "tags": {"h": "x"}, "time": ahora * 10**9,
                                 "fields": {"v": 1.0}}])
    except Exception as e:  # noqa: BLE001
        ERR.append(repr(e))


_hs = [threading.Thread(target=_hilo, args=(n,)) for n in range(4)]
[h.start() for h in _hs]
[h.join() for h in _hs]
sys.setswitchinterval(_sw)
app._YA_ESCRITO_TOPE = _tope
check("C10 dos ciclos a la vez no rompen la memoria de lo escrito",
      not ERR, str(ERR[:1]))
app._YA_ESCRITO.clear()

# ─────────────────────────────────────────────────────────────────────────────
print("== B. solo el ciclo escribe ==")
import logging  # noqa: E402
import math  # noqa: E402
import random  # noqa: E402
import numpy as np  # noqa: E402
import requests  # noqa: E402

rnd = random.Random(7)
AHORA = int(app.time.time() // 3600) * 3600
HORAS = [AHORA - (47 - i) * 3600 for i in range(48)]
BASE = {h: 10 + 6 * math.sin(2 * math.pi * i / 24) + rnd.gauss(0, 0.4)
        for i, h in enumerate(HORAS)}
T = np.array(HORAS, dtype=float)
SENS = {"pm25": (T, np.array([1.3 * BASE[h] + rnd.gauss(0, 0.3) for h in HORAS])),
        "tmp": (T, np.array([15 + rnd.gauss(0, 0.5) for _ in HORAS])),
        "hum": (T, np.array([70 + rnd.gauss(0, 2) for _ in HORAS]))}
app.fetch_zone_series = lambda geo3, hours, mac=None, info=None: {
    m: (a.copy(), b.copy()) for m, (a, b) in SENS.items()}
app.fetch_reference = lambda geo3, hours, lat=None, lon=None: {"pm25": dict(BASE)}
app.fetch_official_any = lambda geo3, hours, t_c=None, p_hpa=None, mac=None: (
    {"pm25": {h: 1.1 * v for h, v in BASE.items()}}, {"pm25": ["MAZARREDO"]},
    {"provider": "euskadi", "stations": [{"name": "MAZARREDO"}]})
app.cross_sensor_validation = lambda geo3, hours: None
app._esod_hist_load = lambda geo3, mac: {}
app._punto_ref = lambda geo3, mac=None: (43.25, -2.95)
app.zone_sensor_center = lambda geo3, hours=168, mac=None: (43.25, -2.95, 3)


def sin_red(*a, **k):
    raise requests.RequestException("sin red en la prueba")


app.requests.get = sin_red
ESCR = []
for nombre in ("_esod_hist_save", "_save_pm_factor_history", "_ref_hist_save"):
    setattr(app, nombre, lambda *a, _n=nombre, **k: ESCR.append(
        (_n, a[1] if _n == "_esod_hist_save" else k.get("mac"), k.get("basis"))))
logging.disable(logging.WARNING)
app.ANALYSIS_MODE = "rules"          # como en producción: sin Ollama


def resumen():
    return collections.Counter(n for n, _m, _b in ESCR)


ESCR.clear()
app._last_alerts.clear()
zs = app.zone_statistics("ezt", 48)
check("B1 fuera del ciclo (una consulta) se calcula todo...",
      zs and zs.get("pm_corrections") and zs.get("official_comparison"),
      str(sorted(zs or {}))[:150])
check("B2 ...pero no se escribe nada ni se toca el estado de las alertas",
      not ESCR and "ezt|" not in app._last_alerts, f"{ESCR[:3]} {app._last_alerts}")
with app._contexto_ciclo():
    zs = app.zone_statistics("ezt", 48)
r = resumen()
check("B3 dentro del ciclo, lo de siempre: histórico ESOD por métrica, factor "
      "contra CAMS y contra la cabina, referencia, y estado de alertas",
      r["_esod_hist_save"] == 3 and r["_save_pm_factor_history"] == 2
      and r["_ref_hist_save"] == 1 and "ezt|" in app._last_alerts
      and sorted(b for n, _m, b in ESCR if n == "_save_pm_factor_history")
      == ["cams_sensores", "euskadi"], f"{r} {ESCR}")
ESCR.clear()
with app._contexto_ciclo():
    app.zone_statistics("ezt", 48, mac="A8:46:74:40:6C:66")
check("B4 el análisis de un sensor guarda SU referencia (con su mac) y su factor",
      [m for n, m, _b in ESCR if n == "_ref_hist_save"] == ["A8:46:74:40:6C:66"]
      and {m for n, m, _b in ESCR if n == "_save_pm_factor_history"}
      == {"A8:46:74:40:6C:66"}, str(ESCR))

ESCR.clear()
ESTADO = app._last_alerts["ezt|"]          # el que dejó el ciclo en B3
cli = app.app.test_client()
codigos = {u: cli.get(u).status_code for u in
           ("/stats/ezt", "/analysis/ezt", "/analysis-sensor/ezt/AA:BB",
            "/compare/ezt", "/compare-official/ezt", "/pollution-rose/ezt",
            "/narrativa/ezt")}
check("B5 los endpoints de consulta responden...", all(c in (200, 404) for c in codigos.values())
      and codigos["/stats/ezt"] == 200 and codigos["/analysis/ezt"] == 200, str(codigos))
check("B6 ...sin escribir historia ni cambiar el estado de las alertas",
      not ESCR and app._last_alerts.get("ezt|") is ESTADO
      and "ezt|AA:BB" not in app._last_alerts, f"{ESCR[:3]} {app._last_alerts}")

# /run-cycle es el ciclo: escribe
ESCR.clear()
app.all_zones_tiered = lambda: [{"geo3": "ezt", "tier": 1, "age_h": 0.1}]
app.store_analysis = lambda r: None
app.maybe_alert_critical = lambda r: None
app.publisher.PUBLISH_ENABLED = False
cli.get("/run-cycle")
check("B7 /run-cycle es el ciclo: escribe como el programado",
      resumen()["_save_pm_factor_history"] == 2 and resumen()["_esod_hist_save"] == 3,
      str(resumen()))
check("B8 y al terminar el ciclo se cierra el contexto", not app._en_ciclo())

# /publish a mano: regenera la web, no escribe historia
LINEAS = []


class Captura(logging.Handler):
    def emit(self, rec):
        if rec.getMessage().startswith("[métricas]"):
            LINEAS.append(rec.getMessage())


logging.disable(logging.NOTSET)
app.log.addHandler(Captura())
app.log.setLevel(logging.INFO)


class CliPublica(Cli):
    def query(self, q, *a, **k):
        if 'last("status_code")' in q:
            return RS([(("analysis", {"geo3": "ezt"}), [{"sc": 0}])])
        return RS()


app.analysis_db_client = lambda *a, **k: CliPublica()
app._load_ref_history = lambda dias, diag=None: {}
app._sensor_names = lambda: {}
app.zone_sensors = lambda g: [{"mac": "AA:BB", "points": 10}]
app._ultimas_lecturas = lambda c=None: {}
app.rosas_publicables = lambda g, fresco=False: None
app.collect_sensors = lambda last_times=None: []
app.publisher.export_json = lambda zones, points, meta=None: None
app.publisher.export_sensors = lambda rows, ranges=None: None
app.publisher.git_publish = lambda: None
ESCR.clear()
LINEAS.clear()
cli.get("/publish")
check("B9 /publish a mano calcula zona y sensores pero no escribe historia",
      not ESCR, str(ESCR[:3]))
check("B10 y la línea de métricas dice cuántas escrituras se omitieron",
      LINEAS and "fuera del ciclo" in LINEAS[-1], str(LINEAS[-1:]))
logging.disable(logging.WARNING)

# ─────────────────────────────────────────────────────────────────────────────
print("== D. la publicación reutiliza la estadística del análisis ==")
import copy  # noqa: E402

LLAMADAS = []
_zs_real = app.zone_statistics
# aerosoles: publicar solo LEE el último refresco; la NASA, nunca
NASA = []
app.geoscf.fetch_components = lambda *a, **k: NASA.append(a) or {}
app.geoscf.eje = lambda *a, **k: NASA.append(a) or {}
app._aerosoles["zonas"].clear()
app._aerosoles["cargado"] = True


def zs_contado(geo3, hours, mac=None):
    LLAMADAS.append((geo3, mac, int(hours)))
    return _zs_real(geo3, hours, mac=mac)


app.zone_statistics = zs_contado
SALIDA = {}
app.publisher.export_json = lambda zones, points, meta=None: SALIDA.update(
    zones=copy.deepcopy(zones))
app.publisher.PUBLISH_ENABLED = True
app.all_zones_tiered = lambda: [{"geo3": "ezt", "tier": 1, "age_h": 0.1}]
CAMPOS = ("caqi", "episodes", "env_correlations", "peer_notes", "rose_note")
LLAMADAS.clear()
LINEAS.clear()
logging.disable(logging.NOTSET)
app.scheduled_analysis()
logging.disable(logging.WARNING)
de_zona = [x for x in LLAMADAS if x[1] is None]
check("D1 en el ciclo la estadística de la zona se calcula una vez, no dos",
      de_zona == [("ezt", None, 48)], str(LLAMADAS))
check("D2 la de cada sensor se sigue calculando al publicar",
      ("ezt", "AA:BB", 48) in LLAMADAS, str(LLAMADAS))
check("D3 la línea de métricas lo cuenta",
      LINEAS and "reutilizadas al publicar 1" in LINEAS[-1], str(LINEAS[-1:]))
z_ciclo = {k: SALIDA["zones"][0].get(k) for k in CAMPOS}
LLAMADAS.clear()
SALIDA.clear()
cli.get("/publish")
z_manual = {k: SALIDA["zones"][0].get(k) for k in CAMPOS}
check("D4 /publish a mano no tiene ciclo: la calcula, y sale lo mismo",
      [x for x in LLAMADAS if x[1] is None] == [("ezt", None, 48)]
      and z_manual == z_ciclo and any(v for v in z_ciclo.values()),
      f"{LLAMADAS} {z_ciclo} {z_manual}")
aer = SALIDA["zones"][0].get("aerosoles") or {}
check("D4b la zona publicada lleva el bloque de aerosoles (GEOS-CF y CAMS), "
      "aunque aún no haya datos",
      aer.get("geos_cf_aod", {}).get("status") == "unavailable"
      and aer.get("cams_dust_surface", {}).get("status") == "unavailable"
      and NASA == [], (aer, NASA))
LLAMADAS.clear()
app.all_zones_tiered = lambda: [{"geo3": "u33", "tier": 1, "age_h": 0.1}]
app.scheduled_analysis()
check("D5 una zona que no se analizó en este ciclo (su tier no tocaba) se "
      "calcula al publicar", ("ezt", None, 48) in LLAMADAS
      and ("u33", None, 48) in LLAMADAS, str(LLAMADAS))
LLAMADAS.clear()
app.all_zones_tiered = lambda: [{"geo3": "ezt", "tier": 1, "age_h": 0.1}]
orig_ph = app.PUBLISH_HOURS
app.PUBLISH_HOURS = 24
app.scheduled_analysis()
app.PUBLISH_HOURS = orig_ph
check("D6 con ventanas distintas no se reutiliza: se calcula cada una",
      sorted(x for x in LLAMADAS if x[1] is None) == [("ezt", None, 24), ("ezt", None, 48)],
      str(LLAMADAS))
check("D7 al acabar el ciclo no queda nada guardado",
      not app._en_ciclo() and not getattr(app._ciclo_ctx, "stats", {}))
with app._contexto_ciclo():
    app._guarda_stats_ciclo("ezt", None, 48, {"caqi": {"nivel": 2}})
    a = app._stats_del_ciclo("ezt", None, 48)
    a["caqi"]["nivel"] = 99
    b = app._stats_del_ciclo("ezt", None, 48)
check("D8 cada uno recibe su copia: modificarla no cambia la guardada",
      b == {"caqi": {"nivel": 2}}, str(b))
app.zone_statistics = _zs_real

print()
if FALLOS:
    print(f"{len(FALLOS)} PRUEBAS FALLIDAS: {FALLOS}")
    sys.exit(1)
print("TODAS LAS PRUEBAS PASAN")