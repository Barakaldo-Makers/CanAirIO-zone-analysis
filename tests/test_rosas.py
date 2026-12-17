# SPDX-License-Identifier: GPL-3.0-or-later
# CanAirIO-zone-analysis — pruebas
# Copyright (C) 2026 Barakaldo Makers
#
# Pruebas de las rosas de frecuencia que publica la web (1.6.0): rosa de
# contaminación por tramos del ICA y rosa de vientos por escala Beaufort,
# 16 sectores, en % de horas con la calma en el centro.
#
#   cd tests && python3 test_rosas.py     (necesita flask/numpy/scipy de app.py)
#
# Hermético: Open-Meteo, InfluxDB y el punto de referencia se suplantan.
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ai-bridge"))

import app  # noqa: E402

FALLOS = []


def check(nombre, cond, detalle=""):
    if cond:
        print(f"  OK  {nombre}")
    else:
        print(f"FALLO {nombre}  {detalle}")
        FALLOS.append(nombre)


def suma(r):
    return sum(sum(f) for f in r["pct"]) + r["calma_pct"]


# ─────────────────────────────────────────────────────────────────────────────
print("== A. sectores de 22,5 grados ==")
casos = {0: "N", 11.24: "N", 11.25: "NNE", 348.7: "NNO", 348.75: "N",
         359.9: "N", 360: "N", -10: "N", 90: "E", 135: "SE", 180: "S",
         202.5: "SSO", 270: "O", 315: "NO"}
mal = {d: app.ROSA16[app._sector16(d)] for d in casos
       if app.ROSA16[app._sector16(d)] != casos[d]}
check("A1 cada rumbo cae en su sector, centrado (N = 348,75..11,25)",
      not mal, str(mal))

# ─────────────────────────────────────────────────────────────────────────────
print("== B. tramos del ICA (Orden TEC/351/2019, resolución de 2-sep-2020) ==")
L = app.ICA_LIMITES["pm25"]
check("B1 PM2.5: 10 buena, 10,01 razonablemente buena, 25 regular, 25,1 "
      "desfavorable, 75 muy desfavorable, 800 extremadamente desfavorable",
      [app._tramo(v, L) for v in (0, 10, 10.01, 20, 25, 25.1, 50, 75, 75.1, 800)]
      == [0, 0, 1, 1, 2, 3, 3, 4, 5, 5])
check("B2 por encima de 800 el ICA lo da por erróneo: fuera de escala",
      app._tramo(800.1, L) is None)
check("B3 PM10: 20 / 40 / 50 / 100 / 150 / 1200",
      [app._tramo(v, app.ICA_LIMITES["pm10"]) for v in (20, 21, 40, 50, 51,
                                                        100, 150, 151, 1200)]
      == [0, 1, 1, 2, 3, 3, 4, 5, 5] and
      app._tramo(1201, app.ICA_LIMITES["pm10"]) is None)

# ─────────────────────────────────────────────────────────────────────────────
print("== C. rosas de una ventana ==")
T0 = 1_780_000_000 // 3600 * 3600
viento, t, v = {}, [], []
for i in range(100):
    h = T0 + i * 3600
    if i < 40:                      # SE a 3 m/s, aire limpio
        viento[h], pm = (10.8, 135.0, 0, 1010), 5.0
    elif i < 70:                    # O a 7 m/s, PM desfavorable
        viento[h], pm = (25.2, 270.0, 0, 1010), 30.0
    elif i < 90:                    # calma, PM razonablemente buena
        viento[h], pm = (1.0, 200.0, 0, 1010), 15.0
    else:                           # N a 1 m/s, PM fuera de escala
        viento[h], pm = (3.6, 0.0, 0, 1010), 900.0
    t.append(h + 600)               # lecturas a y 10, dentro de la hora
    v.append(pm)
viento[T0 + 100 * 3600] = (None, None, None, None)      # hora sin viento
r = app.rosas_frecuencia({"pm25": (t, v)}, viento)
w = r["viento"]
iSE, iO, iN = (app.ROSA16.index(x) for x in ("SE", "O", "N"))
nb = [b[2] for b in app.BEAUFORT]
check("C1 viento: 100 horas (la hora sin dato fuera), 20 % de calma",
      w["horas"] == 100 and w["calma_pct"] == 20.0, str(w["horas"]))
check("C2 viento: SE 40 % flojito, O 30 % bonancible, N 10 % ventolina",
      w["pct"][iSE][nb.index("flojito")] == 40.0
      and w["pct"][iO][nb.index("bonancible")] == 30.0
      and w["pct"][iN][nb.index("ventolina")] == 10.0, str(w["pct"][iSE]))
check("C3 los pétalos y la calma suman 100", abs(suma(w) - 100) < 0.05,
      str(suma(w)))
p = r["pm25"]
check("C4 PM2.5: las 10 horas fuera de escala se cuentan aparte y no "
      "entran en el %", p["horas"] == 90 and p["horas_fuera_de_escala"] == 10)
check("C5 PM2.5: SE es aire 'buena', O 'desfavorable', la calma "
      "'razonablemente buena'",
      p["pct"][iSE][0] == 44.44 and p["pct"][iO][3] == 33.33
      and p["calma_pct"] == 22.22 and p["calma_pct_por_tramo"][1] == 22.22,
      str(p["pct"][iSE]) + str(p["pct"][iO]))
check("C6 y suman 100", abs(suma(p) - 100) < 0.05, str(suma(p)))
r7 = app.rosas_frecuencia({"pm25": (t, v)}, viento, desde=T0 + 70 * 3600)
check("C7 'desde' recorta la ventana: solo las 30 horas finales",
      r7["viento"]["horas"] == 30 and r7["pm25"]["horas"] == 20,
      f"{r7['viento']['horas']} {r7['pm25']['horas']}")

# ─────────────────────────────────────────────────────────────────────────────
print("== D. viento de más de una semana: por fechas ==")
PEDIDOS = []


class Resp:
    def raise_for_status(self):
        pass

    def json(self):
        return {"hourly": {"time": [], "wind_speed_10m": [],
                           "wind_direction_10m": []}}


app.requests.get = lambda url, params=None, timeout=None, **k: (
    PEDIDOS.append(dict(params)) or Resp())
app._wind_cache.clear()
app.fetch_wind_series("ezt", 48, lat=43.25, lon=-2.95)
app.fetch_wind_series("ezt", 720, lat=43.25, lon=-2.95)
a, b = PEDIDOS
check("D1 hasta 7 días, como siempre (past_days)",
      a.get("past_days") == 3 and "start_date" not in a, str(a))
check("D2 30 días: start_date/end_date, sin past_days",
      "past_days" not in b and b.get("end_date") and b.get("start_date")
      and (time.mktime(time.strptime(b["end_date"], "%Y-%m-%d"))
           - time.mktime(time.strptime(b["start_date"], "%Y-%m-%d")))
      / 86400 == 31, str(b))

# ─────────────────────────────────────────────────────────────────────────────
print("== E. rosas publicables de una zona ==")
AHORA = int(time.time() // 3600) * 3600
VIENTO = {AHORA - i * 3600: (10.8, 135.0, 0, 1010) for i in range(0, 700)}
VIENTO[AHORA + 3 * 3600] = (30.0, 0.0, 0, 1010)      # previsión: fuera
LLAMADAS = []


def viento_falso(geo3, hours, lat=None, lon=None):
    LLAMADAS.append(hours)
    if FALLA_LARGO[0] and hours > 168:
        raise app.requests.RequestException("simulado")
    return {h: w for h, w in VIENTO.items() if h >= AHORA - hours * 3600}


FALLA_LARGO = [False]
app.fetch_wind_series = viento_falso
app._punto_ref = lambda geo3, mac=None: (43.25, -2.95)
SERIES = []
app._series_limpias_lectura = lambda geo3, hours, mac=None: (
    SERIES.append(hours) or
    {"pm25": ([float(h) for h in VIENTO if h <= AHORA],
              [12.0 for h in VIENTO if h <= AHORA])})
app._rosas_cache.clear()
ro = app.rosas_publicables("ezt")
ven = ro["ventanas"]
check("E1 dos ventanas, 7 y 30 días, con una sola petición de viento y una "
      "sola consulta de series", sorted(ven) == ["30d", "7d"]
      and LLAMADAS == [720] and SERIES == [720], f"{sorted(ven)} {LLAMADAS}")
check("E2 la semana sale de la ventana larga: 168 horas",
      ven["7d"]["viento"]["horas"] == 168 and ven["7d"]["pm25"]["horas"] == 168,
      str(ven["7d"]["viento"]["horas"]))
check("E3 las horas de previsión (futuras) no cuentan",
      ven["30d"]["viento"]["pct"][app.ROSA16.index("N")] == [0.0] * 6,
      str(ven["30d"]["viento"]["pct"][0]))
check("E4 publica el punto, los sectores y las escalas para la leyenda",
      ro["punto"] == {"lat": 43.25, "lon": -2.95} and len(ro["sectores"]) == 16
      and ro["ica"]["limites"]["pm25"][0] == 10 and len(ro["beaufort"]) == 6)
app.rosas_publicables("ezt")
check("E5 caché: la segunda llamada no vuelve a pedir nada",
      LLAMADAS == [720], str(LLAMADAS))
FALLA_LARGO[0] = True
LLAMADAS.clear()
ro = app.rosas_publicables("ezt", fresco=True)
check("E6 si el viento de 30 días falla, publica al menos la semana",
      sorted(ro["ventanas"]) == ["7d"] and LLAMADAS == [720, 168],
      f"{sorted(ro['ventanas'])} {LLAMADAS}")
FALLA_LARGO[0] = False

# ─────────────────────────────────────────────────────────────────────────────
print("== F. endpoint ==")
cli = app.app.test_client()
j = cli.get("/rosas/ezt?fresco=1").get_json()
check("F1 /rosas/<geo3> devuelve las rosas de la zona",
      j["geo3"] == "ezt" and "7d" in j["ventanas"], str(j)[:120])
app.fetch_wind_series = lambda *a, **k: {}
r = cli.get("/rosas/d29?fresco=1")
check("F2 sin viento, 404 con explicación", r.status_code == 404,
      str(r.status_code))

# ─────────────────────────────────────────────────────────────────────────────
print("== G. la web las recibe en state.json ==")


class RS:
    """Imita el ResultSet de influxdb: items() -> ((medida, tags), puntos)."""
    def __init__(self, filas):
        self.filas = filas

    def items(self):
        return self.filas


class CliFalso:
    def query(self, q):
        if 'last("status_code")' in q:          # estado actual: dos zonas
            return RS([(("analysis", {"geo3": "ezt"}), [{"sc": 0}]),
                       (("analysis", {"geo3": "d29"}), [{"sc": 0}])])
        return RS([])                           # historico: vacio

    def close(self):
        pass


EXPORT = {}
app.analysis_db_client = lambda: CliFalso()
app._load_ref_history = lambda dias, diag=None: {}
app._sensor_names = lambda: {}
app.zone_sensors = lambda g: []
app.zone_statistics = lambda g, h, mac=None: None
app.rosas_publicables = lambda g, fresco=False: (
    {"punto": {"lat": 1, "lon": 2}, "ventanas": {"7d": {}}} if g == "ezt"
    else None)
app.publisher.export_json = lambda zones, points, meta=None: EXPORT.update(
    zones=zones)
app.publisher.export_sensors = lambda *a, **k: None
app.collect_sensors = lambda: []
app.publisher.git_publish = lambda: None
app.publish_site()
zs = {z["geo3"]: z for z in EXPORT.get("zones", [])}
check("G1 cada zona con viento publica sus rosas; la que no tiene, nada",
      zs.get("ezt", {}).get("rosas", {}).get("ventanas") == {"7d": {}}
      and "rosas" not in zs.get("d29", {"rosas": 1}), str(zs)[:200])

print()
if FALLOS:
    print(f"{len(FALLOS)} PRUEBAS FALLIDAS: {FALLOS}")
    sys.exit(1)
print("TODAS LAS PRUEBAS PASAN")
