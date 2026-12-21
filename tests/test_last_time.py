# SPDX-License-Identifier: GPL-3.0-or-later
# CanAirIO-zone-analysis — pruebas
# Copyright (C) 2026 Barakaldo Makers
#
# last_time de cada sensor en state.json (1.8.0).
#
# _sensor_last_time() usaba timezone.utc sin importar timezone: el NameError
# se tragaba en un except y devolvía None SIEMPRE (20 de 20 sensores con
# last_time null en el state.json publicado el 17-dic-2026), tras hacer una
# consulta de 48 días por sensor. Ahora sale del mismo mapa que la tabla de
# sensores (_ultimas_lecturas): PM2.5 y, si no hay, ruido; dos consultas
# agrupadas para todo, asociado por MAC.
#
#   cd tests && python3 test_last_time.py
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
    def __init__(self, filas):
        self.filas = filas

    def items(self):
        return self.filas


# A: solo PM2.5 · B: solo ruido · C: los dos, ruido más reciente
# D: está en la zona pero no manda ni PM2.5 ni ruido en la ventana
T = {"A": "2026-12-17T08:05:00Z", "B": "2026-12-17T08:10:00Z",
     "C_pm": "2026-12-17T07:00:00Z", "C_db": "2026-12-17T08:20:00Z"}
PM25 = {"AA:00:00:00:00:0A": T["A"], "CC:00:00:00:00:0C": T["C_pm"]}
DB = {"BB:00:00:00:00:0B": T["B"], "CC:00:00:00:00:0C": T["C_db"]}
ZONA = ["AA:00:00:00:00:0A", "BB:00:00:00:00:0B", "CC:00:00:00:00:0C",
        "DD:00:00:00:00:0D"]
CUENTA = collections.Counter()
FALLA = {"ultimas": False}


class Cli:
    def __init__(self, *a, **k):
        CUENTA["clientes"] += 1

    def close(self):
        CUENTA["cerrados"] += 1

    def query(self, q, epoch=None):
        if "\"mac\" = '" in q:
            CUENTA["por_sensor"] += 1
            return RS([])
        if 'last("status_code")' in q:
            return RS([(("analysis", {"geo3": "ezt"}), [{"sc": 0}])])
        if 'SELECT last("pm25") FROM' in q or 'SELECT last("db") FROM' in q:
            CUENTA["ultimas"] += 1
            if FALLA["ultimas"]:
                raise ConnectionError("InfluxDB no responde")
            fuente = PM25 if '"pm25"' in q else DB
            return RS([(("m", {"mac": k}), [{"time": v, "last": 1.0}])
                       for k, v in fuente.items()])
        if 'last("geo") AS geo, last("name_1") AS sname' in q:
            CUENTA["listado"] += 1
            return RS([(("m", {"mac": k, "geo3": "ezt"}),
                        [{"time": "1970-01-01T00:00:00Z", "pm25": 5.0,
                          "geo": "ezs42e4", "sname": k[-2:]}]) for k in ZONA])
        return RS([])


app.influx_client = Cli
app.analysis_db_client = Cli
app._load_ref_history = lambda dias, diag=None: {}
app._sensor_names = lambda: {}
app.zone_sensors = lambda g: [{"mac": k, "points": 10} for k in ZONA]
app.analyze_zone_full = lambda g, h, mac=None, skip_weather=False: {
    "status": "ok", "statistics": {"pm25": {"last_value": 5.0}}}
app.zone_statistics = lambda g, h, mac=None: None
app.rosas_publicables = lambda g, fresco=False: None
EXPORT = {}
app.publisher.export_json = lambda zones, points, meta=None: EXPORT.update(zones=zones)
app.publisher.export_sensors = lambda rows, ranges=None: EXPORT.update(sensors=rows)
app.publisher.git_publish = lambda: None

# ─────────────────────────────────────────────────────────────────────────────
print("== A. publicación normal ==")
app.publish_site()
fichas = {s["mac"]: s for s in EXPORT["zones"][0]["sensors"]}
tabla = {r["mac"]: r for r in EXPORT["sensors"]}
check("A1 sensor con PM2.5: la hora de su último PM2.5",
      fichas["AA:00:00:00:00:0A"]["last_time"] == T["A"])
check("A2 sensor solo de ruido: la de su último ruido",
      fichas["BB:00:00:00:00:0B"]["last_time"] == T["B"])
check("A3 con los dos campos manda PM2.5, aunque el ruido sea más reciente "
      "(el criterio de la tabla, sin cambiar)",
      fichas["CC:00:00:00:00:0C"]["last_time"] == T["C_pm"],
      fichas["CC:00:00:00:00:0C"]["last_time"])
check("A4 un sensor que no está en el mapa sale null: ni se inventa ni se usa "
      "la hora de publicación", fichas["DD:00:00:00:00:0D"]["last_time"] is None)
check("A5 la ficha y la tabla dicen lo mismo para los sensores comunes",
      all(fichas[k]["last_time"] == tabla[k]["last_time"]
          for k in ("AA:00:00:00:00:0A", "BB:00:00:00:00:0B", "CC:00:00:00:00:0C")),
      str({k: (fichas[k]["last_time"], tabla[k]["last_time"]) for k in fichas}))
check("A6 dos consultas de últimas lecturas para todo (no 2 + 1 por sensor, "
      "ni 4) y ninguna por sensor", CUENTA["ultimas"] == 2
      and CUENTA["por_sensor"] == 0, str(dict(CUENTA)))
check("A7 todos los clientes se cierran", CUENTA["clientes"] == CUENTA["cerrados"],
      str(dict(CUENTA)))

print("== B. si la consulta falla ==")
CUENTA.clear()
EXPORT.clear()
FALLA["ultimas"] = True
app.publish_site()
check("B1 se publica todo igual (estado y tabla), con last_time null",
      EXPORT.get("zones") and EXPORT.get("sensors")
      and all(s["last_time"] is None for s in EXPORT["zones"][0]["sensors"]),
      str(EXPORT.keys()))
check("B2 y no se reintenta: una consulta fallida, no dos ni una por sensor",
      CUENTA["ultimas"] == 1 and CUENTA["por_sensor"] == 0, str(dict(CUENTA)))
check("B3 clientes cerrados también en el fallo",
      CUENTA["clientes"] == CUENTA["cerrados"], str(dict(CUENTA)))
FALLA["ultimas"] = False

print("== C. el listado suelto (/sensors) sigue leyendo su mapa ==")
CUENTA.clear()
rows = {r["mac"]: r for r in app.collect_sensors()}
check("C1 sin mapa previo, collect_sensors lo lee él (2 consultas, su cliente)",
      CUENTA["ultimas"] == 2 and rows["BB:00:00:00:00:0B"]["last_time"] == T["B"]
      and CUENTA["clientes"] == 1, str(dict(CUENTA)))
check("C2 _sensor_last_time ya no existe", not hasattr(app, "_sensor_last_time"))

print()
if FALLOS:
    print(f"{len(FALLOS)} PRUEBAS FALLIDAS: {FALLOS}")
    sys.exit(1)
print("TODAS LAS PRUEBAS PASAN")
