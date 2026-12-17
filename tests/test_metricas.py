# SPDX-License-Identifier: GPL-3.0-or-later
# CanAirIO-zone-analysis — pruebas
# Copyright (C) 2026 Barakaldo Makers
#
# Pruebas de la instrumentación de 1.8.0 ("[métricas]"): tiempos por fase y
# consultas a InfluxDB por categoría, una línea por ejecución, sin cambiar
# resultados.
#
#   cd tests && python3 test_metricas.py
#
# Hermético: InfluxDB se suplanta a nivel HTTP (por debajo del cliente real
# de la librería influxdb) y no sale ninguna petición a la red.
import json
import logging
import os
import sys
import threading

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ai-bridge"))

import requests  # noqa: E402
import app       # noqa: E402

FALLOS = []


def check(nombre, cond, detalle=""):
    if cond:
        print(f"  OK  {nombre}")
    else:
        print(f"FALLO {nombre}  {detalle}")
        FALLOS.append(nombre)


# ── HTTP falso: InfluxDB y un tercero ────────────────────────────────────────
PEDIDAS = []


def _resp(payload, ctype="application/json", code=200):
    r = requests.Response()
    r.status_code = code
    r._content = json.dumps(payload).encode()
    r.headers["Content-Type"] = ctype
    return r


def http_falso(self, method, url, *a, **k):
    PEDIDAS.append(url)
    if "/query" in url:
        return _resp({"results": [{"statement_id": 0, "series": [
            {"name": "m", "columns": ["time", "v"], "values": [[0, 1]]}]}]})
    if "/write" in url:
        return _resp({}, code=204)
    return _resp({"ok": True})                       # un proveedor externo


app._request_original = http_falso
app.INFLUX_HOST, app.INFLUX_PORT = "influxdb", 8086

LINEAS = []


class Captura(logging.Handler):
    def emit(self, rec):
        msg = rec.getMessage()
        if msg.startswith("[métricas]"):
            LINEAS.append(msg)


app.log.addHandler(Captura())

# ─────────────────────────────────────────────────────────────────────────────
print("== A. fuera de una ejecución no se cuenta nada ==")
c = app.influx_client()
c.query('SELECT last("geo") FROM "m" WHERE "mac" = \'x\'')
check("A1 el cliente contado funciona sin ejecución abierta y no escribe "
      "líneas", len(PEDIDAS) == 1 and not LINEAS, f"{PEDIDAS} {LINEAS}")

# ─────────────────────────────────────────────────────────────────────────────
print("== B. una ejecución: consultas, escrituras, externos ==")
PEDIDAS.clear()
with app._metricas("prueba") as d:
    c = app.influx_client()
    c.query('SELECT last("geo") AS g FROM "m" WHERE "mac" = \'x\' AND time > now() - 48h')
    c.query('SELECT last("geo") AS g FROM "m" WHERE "mac" = \'y\' AND time > now() - 48h')
    c.query('SELECT mean("pm25") FROM "m" WHERE time > now() - 48h GROUP BY time(1h), "mac"')
    c.query('SELECT last("name_1") FROM "m" GROUP BY "mac"')
    c.write_points([{"measurement": "x", "fields": {"v": 1}},
                    {"measurement": "x", "fields": {"v": 2}}])
    requests.get("https://api.open-meteo.com/v1/forecast?x=1")
    with app._metricas("anidada") as d2:
        same = d2 is d
check("B1 una sola línea al cerrar, con el nombre de la ejecución exterior",
      len(LINEAS) == 1 and LINEAS[0].startswith("[métricas] prueba:"), str(LINEAS))
L = LINEAS[0] if LINEAS else ""
check("B2 consultas por categoría: 2 de posición, 1 de series, 1 de nombres",
      "4 consultas" in L and "posicion 2" in L and "series_sensor 1" in L
      and "nombres 1" in L, L)
check("B3 clientes y escrituras (llamadas y puntos)",
      "1 clientes" in L and "1 escrituras (2 puntos)" in L, L)
check("B4 la petición a Open-Meteo cuenta como externa; las de InfluxDB no",
      "externos" in L and "1 peticiones" in L, L)
check("B5 anidar no abre otra contabilidad", same)
check("B6 lleva el contador de ciclos omitidos", "ciclos omitidos desde el arranque 0" in L, L)

# ─────────────────────────────────────────────────────────────────────────────
print("== C. hilos y errores ==")
LINEAS.clear()
hecho = threading.Event()


def otro_hilo():
    app.influx_client().query('SELECT last("geo") FROM "m"')
    hecho.set()


with app._metricas("hilo principal"):
    t = threading.Thread(target=otro_hilo)
    t.start(); t.join()
check("C1 lo que hace otro hilo (una petición manual) no entra en el ciclo",
      hecho.is_set() and "0 consultas" in LINEAS[0], LINEAS[0])
LINEAS.clear()
try:
    with app._metricas("con error"):
        raise ValueError("simulado")
except ValueError:
    pass
check("C2 si la ejecución falla, la línea sale igual y el error se propaga",
      len(LINEAS) == 1 and "con error" in LINEAS[0])
check("C3 al terminar, el hilo queda sin ejecución abierta",
      getattr(app._metr, "d", None) is None)

# ─────────────────────────────────────────────────────────────────────────────
print("== D. el ciclo y las llamadas manuales ==")
LINEAS.clear()
app.all_zones_tiered = lambda: [{"geo3": "ezt", "tier": 1, "age_h": 0.1}]


def analisis_falso(g, h, skip_weather=False, mac=None):
    with app._fase("validacion"):
        app.influx_client().query('SELECT last("geo") FROM "m"')
    return {"geo3": g, "status": "ok", "alerts": []}


app.analyze_zone_full = analisis_falso
app.store_analysis = lambda r: None
app.maybe_alert_critical = lambda r: None
app.publisher.PUBLISH_ENABLED = True
app.publish_site = lambda: (1, 10)
app.scheduled_analysis._cycle = 41
app.scheduled_analysis()
check("D1 el ciclo programado escribe una línea 'ciclo N' con fases",
      len(LINEAS) == 1 and LINEAS[0].startswith("[métricas] ciclo 42:")
      and "| zonas " in LINEAS[0] and "| publicacion " in LINEAS[0]
      and "validaciones cruzadas 1" in LINEAS[0], str(LINEAS))
LINEAS.clear()
cli = app.app.test_client()
cli.get("/run-cycle")
check("D2 /run-cycle se etiqueta como ciclo manual",
      len(LINEAS) == 1 and LINEAS[0].startswith("[métricas] ciclo manual 43:"), str(LINEAS))
LINEAS.clear()
cli.get("/publish")
check("D3 /publish tiene su propia línea", len(LINEAS) == 1
      and LINEAS[0].startswith("[métricas] publicación manual:"), str(LINEAS))
LINEAS.clear()
app._daily_summary = lambda: None
app.daily_summary()
check("D4 el resumen diario tiene su propia línea", len(LINEAS) == 1
      and LINEAS[0].startswith("[métricas] resumen diario:"), str(LINEAS))

# ─────────────────────────────────────────────────────────────────────────────
print("== E. zona que se queda sin validación cruzada ==")
LINEAS.clear()
import numpy as np  # noqa: E402
T = np.arange(1_780_000_000, 1_780_000_000 + 48 * 3600, 3600, dtype=float)
app.fetch_zone_series = lambda geo3, hours, mac=None, info=None: {
    "pm25": (T, 12.0 + 3.0 * np.sin(np.arange(len(T)) / 4.0))}
app._punto_ref = lambda geo3, mac=None: (43.25, -2.95)
app._esod_hist_load = lambda *a, **k: None
app._esod_hist_save = lambda *a, **k: None
app.influx_client = lambda: (_ for _ in ()).throw(RuntimeError("sin red"))
app.analysis_db_client = app.influx_client


def cruzada_no_disponible(geo3, hours):
    raise app.ValidacionNoDisponible("consulta de posiciones fallida")


def cruzada_con_fallo(geo3, hours):
    raise TypeError("fallo de programacion simulado")


app.cross_sensor_validation = cruzada_no_disponible
app.requests.get = lambda *a, **k: (_ for _ in ()).throw(requests.RequestException("sin red"))
with app._metricas("zona"):
    r = app.zone_statistics("ezt", 48)
check("E1 zone_statistics sigue devolviendo la zona", r is not None and
      "cross_sensor" not in r, str(r)[:120] if r else "None")
check("E2 la validación no disponible queda contada en la línea",
      LINEAS and "validacion_no_disponible 1" in LINEAS[-1], str(LINEAS[-1:]))
ERRORES = []


class CapturaError(logging.Handler):
    def emit(self, rec):
        if rec.levelno >= logging.ERROR:
            ERRORES.append((rec.getMessage(), bool(rec.exc_info)))


app.log.addHandler(CapturaError())
app.cross_sensor_validation = cruzada_con_fallo
with app._metricas("zona con fallo"):
    r = app.zone_statistics("ezt", 48)
check("E3 un fallo de programación no se disfraza de falta de datos: "
      "contador propio y error con traza",
      r is not None and LINEAS and "validacion_error 1" in LINEAS[-1]
      and "validacion_no_disponible" not in LINEAS[-1]
      and any("ezt" in m and tb for m, tb in ERRORES), f"{LINEAS[-1:]} {ERRORES}")

print()
if FALLOS:
    print(f"{len(FALLOS)} PRUEBAS FALLIDAS: {FALLOS}")
    sys.exit(1)
print("TODAS LAS PRUEBAS PASAN")
