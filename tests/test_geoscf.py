# SPDX-License-Identifier: GPL-3.0-or-later
# CanAirIO-zone-analysis — pruebas
# Copyright (C) 2026 Barakaldo Makers
#
# Pruebas de geoscf.py (1.6.0): segundo modelo de referencia, NASA GEOS-CF v2.
#
#   cd tests && python3 test_geoscf.py     (necesita requests; la seccion H
#                                           ademas flask/numpy/scipy de app.py)
#
# Hermetico: el HTTP se suplanta. La respuesta .ascii de la seccion A es la
# REAL del servidor de la NASA (capturada en el Q6600 el 24-nov-2026 con
# curl, primeras 10 horas, tal cual, con sus lineas en blanco); el resto de
# fixtures imita el formato DAP2/GrADS. Regla del proyecto: con el modulo
# apagado no se hace ni una llamada de red.
import datetime as dt
import os
import re
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "ai-bridge"))

import shutil
import tempfile

CACHE = tempfile.mkdtemp(prefix="geoscf-test-")
os.environ["GEOSCF_CACHE_DIR"] = CACHE
import geoscf
import requests

FALLOS = []


def check(nombre, cond, detalle=""):
    if cond:
        print(f"  OK  {nombre}")
    else:
        print(f"FALLO {nombre}  {detalle}")
        FALLOS.append(nombre)


def utc(s):
    return dt.datetime.strptime(s, "%Y-%m-%dT%H:%M").replace(
        tzinfo=dt.timezone.utc).timestamp()


# ── fixtures ────────────────────────────────────────────────────────────────
REAL_ASCII = """pm25_rh35, [24][1][1][1]
[0][0][0], 2.734375


[1][0][0], 2.4453125


[2][0][0], 1.8125


[3][0][0], 1.296875


[4][0][0], 1.1796875


[5][0][0], 1.265625


[6][0][0], 1.5078125


[7][0][0], 1.9140625


[8][0][0], 2.34375


[9][0][0], 2.8828125
"""

N_T = 11424   # tamaño del eje el 23-nov-2026 (pagina info de la coleccion aqc)


def dds(coleccion, variables, con_nivel, n=N_T):
    dim_t = f"[time = {n}]"
    nivel = "[lev = 1]" if con_nivel else ""
    cuerpo = [f"  Float64 time{dim_t};"]
    if con_nivel:
        cuerpo.append("  Float64 lev[lev = 1];")
    cuerpo += ["  Float64 lat[lat = 721];", "  Float64 lon[lon = 1440];"]
    for v in variables:
        cuerpo += ["  Grid {", "   ARRAY:",
                   f"    Float32 {v}{dim_t}{nivel}[lat = 721][lon = 1440];",
                   "   MAPS:", f"    Float64 time{dim_t};"]
        if con_nivel:
            cuerpo.append("    Float64 lev[lev = 1];")
        cuerpo += ["    Float64 lat[lat = 721];", "    Float64 lon[lon = 1440];",
                   f"  }} {v};"]
    return "Dataset {\n" + "\n".join(cuerpo) + f"\n}} {coleccion};\n"


INICIO = "09:30Z04AUG2025"


def info_html(n=N_T, fin=None, con_nivel=True):
    if fin is None:       # coherente con n: t0 + (n - 1) h
        f = dt.datetime(2025, 8, 4, 9, 30) + dt.timedelta(hours=n - 1)
        fin = f.strftime("%H:%MZ%d") + f.strftime("%b").upper() + f.strftime("%Y")
    nivel = ("<b>Altitude:</b> 72.00000000000 to 72.00000000000 "
             "(1 points)<br>\n") if con_nivel else ""
    return ("<html><body><h2>GrADS Data Server - info for "
            "/gmao/geos-cf/v2/ana/aqc</h2>\n"
            "<b>Description:</b> GEOS-CF (Composition Forecast)<br>\n"
            # '&nbsp;(' tal cual sale en la pagina real (sonda del 24-nov)
            "<b>Longitude:</b> -180.00000000000&deg;E to "
            "179.75000000000&deg;E &nbsp;(1440 points, avg. res. "
            "0.25&deg;)<br>\n<b>Latitude:</b> -90.00000000000&deg;N to "
            "90.00000000000&deg;N &nbsp;(721 points, avg. res. 0.25&deg;)"
            "<br>\n" + nivel +
            f"<b>Time:</b> {INICIO} to {fin} &nbsp;({n} points, "
            "avg. res. 0.042 days)<br>\n</body></html>")


AQC = list(geoscf.AQC_VARS.values())
XGC = list(geoscf.XGC_VARS.values()) + ["aod550_psc", "aod550_sla"]


def valor(var, i):
    """Valor sintetico por variable e indice absoluto de tiempo."""
    return {"pm25_rh35": 2.0 + (i % 24) / 10.0, "pm10_rh35": 5.0,
            "no2": 1.0e-8, "o3": 4.0e-8, "co": 2.0e-7, "so2": 1.0e-9,
            "aod550_dust": 0.2, "aod550_ss": 0.05, "aod550_bc": 0.01,
            "aod550_oc": 0.03, "aod550_sna": 0.04}.get(var, 0.0)


class Resp:
    def __init__(self, texto, codigo=200):
        self.text, self.status_code = texto, codigo

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class Servidor:
    """Imita el GrADS Data Server: .dds, pagina info y .ascii."""

    def __init__(self, n=N_T, info_ok=True, multi_ok=True, info=None,
                 solo_ultima=False, timeout_si_mas_de=None, retardo=0.0):
        self.n, self.info_ok, self.multi_ok = n, info_ok, multi_ok
        self.info, self.solo_ultima = info, solo_ultima
        # bloques de mas de N horas no llegan a tiempo (como el 24-nov)
        self.timeout_si_mas_de = timeout_si_mas_de
        self.retardo = retardo
        self.urls = []

    def ascii(self):
        return [u for u in self.urls if ".ascii?" in u]

    @staticmethod
    def horas(url):
        m = re.search(r"\[(\d+):(\d+)\]", url)
        return int(m.group(2)) - int(m.group(1)) + 1 if m else 0

    def get(self, url, timeout=None, headers=None):
        self.urls.append(url)
        con_nivel = "/aqc_" in url
        col = "aqc" if con_nivel else "xgc"
        if url.endswith(".dds"):
            return Resp(dds(col, AQC if con_nivel else XGC, con_nivel, self.n))
        if ".ascii?" in url:
            if "%5B" in url or "%5b" in url:
                return Resp("<html>check your url, please<br>wrong URL or "
                            "bad injection !!!!</html>")
            proy = url.split(".ascii?", 1)[1]
            if self.retardo:
                time.sleep(self.retardo)
            if (self.timeout_si_mas_de is not None
                    and self.horas(url) > self.timeout_si_mas_de):
                raise requests.exceptions.ReadTimeout("read timeout=60")
            if "," in proy and not self.multi_ok:
                return Resp("<html>check your url, please<br>wrong URL or "
                            "bad injection !!!!</html>")
            out = []
            pedidas = list(re.finditer(r"(\w+)\[(\d+):(\d+)\]((?:\[\d+\])+)",
                                       proy))
            if self.solo_ultima:
                pedidas = pedidas[-1:]
            else:                        # el servidor real las da al reves
                pedidas = pedidas[::-1]
            for m in pedidas:
                v, a, b, resto = m.group(1), int(m.group(2)), int(m.group(3)), m.group(4)
                ndim = 1 + resto.count("[")
                out.append(f"{v}, [{b - a + 1}]" + "[1]" * (ndim - 1))
                for k in range(b - a + 1):
                    x = valor(v, a + k)
                    out.append(f"[{k}]" + "[0]" * (ndim - 2) + f", {x}")
                    out.append("")
                # el servidor real añade los mapas detras de cada variable
                out.append(f"time, [{b - a + 1}]")
                out.append(", ".join("739944.2708333334"
                                     for _ in range(b - a + 1)))
                if ndim == 4:
                    out += ["lev, [1]", "72.0"]
                out += ["lat, [1]", "43.25", "lon, [1]", "-3.0"]
            return Resp("\n".join(out) + "\n")
        # pagina de informacion (la URL de la coleccion a secas)
        if not self.info_ok:
            return Resp("<html>pagina rediseñada sin linea de tiempo</html>")
        return Resp(self.info or info_html(self.n, con_nivel=con_nivel))


def reinicia(srv, disco=True):
    geoscf._ejes.clear()
    geoscf._celdas.clear()
    geoscf._ultima.clear()
    geoscf._solo_una.clear()
    geoscf._bloque_h.clear()
    if disco:
        shutil.rmtree(CACHE, ignore_errors=True)
    geoscf.requests.get = srv.get


# ─────────────────────────────────────────────────────────────────────────────
print("== A. respuesta .ascii REAL del servidor ==")
p = geoscf.parse_ascii(REAL_ASCII)
check("A1 lee la variable", list(p) == ["pm25_rh35"], str(list(p)))
check("A2 diez horas con sus valores exactos",
      len(p["pm25_rh35"]) == 10 and p["pm25_rh35"][0] == 2.734375
      and p["pm25_rh35"][9] == 2.8828125, str(p["pm25_rh35"]))
p = geoscf.parse_ascii("no2, [3][1][1][1]\n[0][0][0], 1.0E15\n"
                       "[1][0][0], 2e-08\n[2][0][0], nan\n"
                       "time, [3]\n739832.4, 739832.43, 739832.47\n")
check("A3 relleno 1.0E15 y NaN fuera; mapa de tiempo ignorado",
      p.get("no2") == {1: 2e-08} and p.get("time") == {}, str(p))
p = geoscf.parse_ascii("aod550_dust, [2][1][1]\n[0][0], 0.1\n[1][0], 0.2\n"
                       "aod550_ss, [2][1][1]\n[0][0], 0.01\n[1][0], 0.02\n")
check("A4 varias variables 3-D en una respuesta",
      p == {"aod550_dust": {0: 0.1, 1: 0.2}, "aod550_ss": {0: 0.01, 1: 0.02}},
      str(p))

# sonda del 24-nov, pasos 3 y 4, tal cual (mapas time/lev/lat/lon detras)
SONDA_3 = """no2, [3][1][1][1]
[0][0][0], 4.5038178E-9
[1][0][0], 4.452886E-9
[2][0][0], 4.7657522E-9
time, [3]
739944.2708333334, 739944.3125, 739944.3541666666
lev, [1]
72.0
lat, [1]
43.25
lon, [1]
-3.0
"""
SONDA_4 = """aod550_dust, [3][1][1]
[0][0], 9.6797943E-4
[1][0], 9.508133E-4
[2][0], 9.16481E-4
time, [3]
739944.2708333334, 739944.3125, 739944.3541666666
"""
p3, p4 = geoscf.parse_ascii(SONDA_3), geoscf.parse_ascii(SONDA_4)
check("A5 respuestas reales de la sonda: exponentes 'E-9' y mapas ignorados",
      p3["no2"] == {0: 4.5038178e-9, 1: 4.452886e-9, 2: 4.7657522e-9}
      and p3["lat"] == {} and p3["lev"] == {}
      and p4["aod550_dust"][0] == 9.6797943e-4, str(p3))
s3 = {geoscf._cubo({"t0": utc("2025-08-04T09:30"), "paso_s": 3600.0}, 11421 + k):
      geoscf.a_unidades("no2", v) for k, v in p3["no2"].items()}
check("A6 NO2 real: 4,5 ppb el 23-nov 06:00Z -> 8,6 ug/m3",
      round(s3[utc("2026-11-23T06:00")], 1) == 8.6, str(s3))

# ─────────────────────────────────────────────────────────────────────────────
print("== B. pagina de informacion y .dds ==")
inf = geoscf.parse_info(info_html())
check("B1 t0 = 2025-08-04 09:30Z, 11424 horas, paso 1 h",
      inf and inf["t0"] == utc("2025-08-04T09:30") and inf["n_tiempo"] == N_T
      and inf["paso_s"] == 3600.0, str(inf))
check("B2 rejilla: lon -180 cada 0,25 (1440), lat -90 cada 0,25 (721)",
      inf["lon0"] == -180.0 and inf["dlon"] == 0.25 and inf["nlon"] == 1440
      and inf["lat0"] == -90.0 and inf["dlat"] == 0.25 and inf["nlat"] == 721,
      str(inf))
check("B3 hora sin minutos (formato GrADS '00Z01JAN2018')",
      geoscf.parse_info("Time: 00Z01JAN2018 to 23Z01JAN2018 (24 points")
      ["t0"] == utc("2018-01-01T00:00"))
check("B4 pagina sin linea de tiempo -> None",
      geoscf.parse_info("<html>otra cosa</html>") is None)
d = geoscf.parse_dds(dds("aqc", AQC, True))
check("B5 aqc es 4-D (time, lev, lat, lon)",
      [x for x, _n in d["pm25_rh35"]] == ["time", "lev", "lat", "lon"]
      and d["pm25_rh35"][0] == ("time", N_T), str(d.get("pm25_rh35")))
d = geoscf.parse_dds(dds("xgc", XGC, False))
check("B6 xgc es 3-D (sin nivel)",
      [x for x, _n in d["aod550_dust"]] == ["time", "lat", "lon"],
      str(d.get("aod550_dust")))

# ─────────────────────────────────────────────────────────────────────────────
print("== C. celda y recorte ==")
c = geoscf.celda(43.297, -2.987)
check("C1 Barakaldo -> [533][708], los indices verificados en el servidor",
      (c["iy"], c["ix"]) == (533, 708) and c["lat"] == 43.25
      and c["lon"] == -3.0, str(c))
check("C2 distancia al centro de la celda < 18 km (media diagonal)",
      c["dist_km"] < 18, str(c))
c = geoscf.celda(3.45, -76.53)
check("C3 Cali", (c["iy"], c["ix"]) == (374, 414), str(c))
c = geoscf.celda(10.0, 179.95)
check("C4 antimeridiano: 179,95 E cae en la celda de -180",
      c["ix"] == 0 and c["dist_km"] < 15, str(c))
dims4 = geoscf.parse_dds(dds("aqc", AQC, True))["pm25_rh35"]
dims3 = geoscf.parse_dds(dds("xgc", XGC, False))["aod550_dust"]
check("C5 recorte 4-D identico al curl verificado",
      geoscf._recorte(dims4, 11400, 11423, 533, 708)
      == "[11400:11423][0][533][708]")
check("C6 recorte 3-D sin nivel",
      geoscf._recorte(dims3, 5, 7, 533, 708) == "[5:7][533][708]")

# ─────────────────────────────────────────────────────────────────────────────
print("== D. series de extremo a extremo ==")
srv = Servidor()
reinicia(srv)
s, meta = geoscf.fetch_series(24, lat=43.297, lon=-2.987)
urls_ascii = [u for u in srv.urls if ".ascii?" in u]
check("D1 una sola peticion .ascii para las seis variables",
      len(urls_ascii) == 1 and urls_ascii[0].count(",") == 5, str(urls_ascii))
check("D2 corchetes SIN codificar y el recorte del curl verificado",
      "%5B" not in urls_ascii[0]
      and "pm25_rh35[11400:11423][0][533][708]" in urls_ascii[0],
      urls_ascii[0][:160])
check("D3 indice 11400 -> cubo 2026-11-22 09:00Z (media de 09:00 a 10:00)",
      min(s["pm25"]) == utc("2026-11-22T09:00")
      and max(s["pm25"]) == utc("2026-11-23T08:00") and len(s["pm25"]) == 24,
      str(sorted(s["pm25"])[:2]))
check("D4 PM tal cual en ug/m3", s["pm25"][utc("2026-11-22T09:00")]
      == round(2.0 + (11400 % 24) / 10.0, 2), str(s["pm25"]))
check("D5 NO2 10 ppb -> 19,13 ug/m3 (293 K, 101,3 kPa)",
      list(s["no2"].values())[0] == 19.13, str(list(s["no2"].values())[0]))
# 40e-9 * 101325 / (8,314462618 * 293,15) * 48 * 1e6 = 79,82 (la tabla UE
# redondea el factor a 1,996 y daria 79,84: no es el mismo calculo)
check("D6 O3 40 ppb -> 79,82 ug/m3", list(s["o3"].values())[0] == 79.82,
      str(list(s["o3"].values())[0]))
check("D7 SO2 1 ppb -> 2,66 ug/m3", list(s["so2"].values())[0] == 2.66,
      str(list(s["so2"].values())[0]))
check("D8 CO 200 ppb -> 0,233 mg/m3 (CO en mg/m3, como el resto)",
      list(s["co"].values())[0] == 0.233, str(list(s["co"].values())[0]))
check("D9 metadatos: celda y ultimo cubo",
      meta["celda"]["iy"] == 533 and meta["ultimo_cubo"]
      == utc("2026-11-23T08:00"), str(meta))
n_antes = len(srv.urls)
geoscf.fetch_series(24, lat=43.297, lon=-2.987)
check("D10 segunda llamada sale de cache (cero peticiones)",
      len(srv.urls) == n_antes, str(srv.urls[n_antes:]))
comp = geoscf.fetch_components(24, lat=43.297, lon=-2.987)
check("D11 componentes: cinco, sin los estratosfericos",
      sorted(comp) == sorted(geoscf.XGC_VARS)
      and comp["polvo"][utc("2026-11-22T09:00")] == 0.2, str(sorted(comp)))
u_xgc = [u for u in srv.urls if "/xgc_" in u and ".ascii?" in u][0]
check("D12 xgc pedido en 3-D", "aod550_dust[11400:11423][533][708]" in u_xgc,
      u_xgc[:140])
r = geoscf.resumen_componentes(comp)
check("D13 resumen: polvo dominante, fracciones que suman 1",
      r["dominante"] == "polvo" and abs(sum(r["fraccion"].values()) - 1) < 0.02
      and r["aod_total"] == 0.33, str(r))

# ─────────────────────────────────────────────────────────────────────────────
print("== E. degradacion ==")
srv = Servidor(multi_ok=False)
reinicia(srv)
s, _m = geoscf.fetch_series(24, lat=43.297, lon=-2.987)
n_ascii = len([u for u in srv.urls if ".ascii?" in u])
check("E1 proyeccion multiple rechazada -> variable a variable, mismos datos",
      n_ascii == 7 and len(s) == 6 and len(s["pm25"]) == 24,
      f"{n_ascii} peticiones, {sorted(s)}")
geoscf._celdas.clear()
shutil.rmtree(CACHE, ignore_errors=True)
srv.urls.clear()
geoscf.fetch_series(24, lat=43.297, lon=-2.987)
n_ascii = [u for u in srv.urls if ".ascii?" in u]
check("E1b y lo recuerda: la siguiente vez, seis peticiones y ninguna multiple",
      len(n_ascii) == 6 and not any("," in u.split("?", 1)[1] for u in n_ascii),
      str(len(n_ascii)))
srv = Servidor(solo_ultima=True)
reinicia(srv)
s, _m = geoscf.fetch_series(24, lat=43.297, lon=-2.987)
d = geoscf.diagnose(43.297, -2.987, hours=24)
t = (d.get("peticiones") or {}).get(geoscf.GEOSCF_AQC, {})
check("E7 servidor que devuelve solo la ultima variable -> datos completos",
      len(s) == 6 and all(len(x) == 24 for x in s.values()), str(sorted(s)))
check("E8 /geoscf-debug lo cuenta: la coleccion queda variable a variable, "
      "aunque su ultimo llenado saliera entero de la cache",
      # el servidor falso tambien recorta la de componentes: las dos
      d["llenado"]["variable_a_variable"]
      == sorted([geoscf.GEOSCF_AQC, geoscf.GEOSCF_XGC])
      and t.get("modo") == "variable_a_variable" and t["peticiones"] == [],
      str(d["llenado"]) + " " + str(t))
srv = Servidor(info_ok=False)
reinicia(srv)
s, _m = geoscf.fetch_series(24, lat=43.297, lon=-2.987)
ej = geoscf.eje(geoscf.GEOSCF_AQC)
check("E2 pagina info ilegible -> t0 de GEOSCF_T0, mismos cubos",
      ej["origen_t0"] == "GEOSCF_T0"
      and min(s["pm25"]) == utc("2026-11-22T09:00"), str(ej.get("origen_t0")))
srv = Servidor(info=info_html(n=100, fin="09:30Z08AUG2025"))
reinicia(srv)
try:
    geoscf.eje(geoscf.GEOSCF_AQC)
    check("E3 eje no horario -> se rechaza", False, "no lanzo")
except RuntimeError as e:
    check("E3 eje no horario -> se rechaza", "no horario" in str(e), str(e))
srv = Servidor(info=info_html(n=N_T + 1, fin="08:30Z23NOV2026"))
reinicia(srv)
try:
    geoscf.eje(geoscf.GEOSCF_AQC)
    check("E3b una hora de descuadre en 11425 puntos -> se rechaza", False,
          "no lanzo")
except RuntimeError as e:
    check("E3b una hora de descuadre en 11425 puntos -> se rechaza",
          "no horario" in str(e), str(e))
srv = Servidor()
reinicia(srv)
viejo = geoscf.GEOSCF_ENABLED
geoscf.GEOSCF_ENABLED = False
s, m = geoscf.fetch_series(24, lat=43.297, lon=-2.987)
d = geoscf.diagnose(43.297, -2.987)
geoscf.GEOSCF_ENABLED = viejo
check("E4 apagado -> ni una llamada de red", s == {} and srv.urls == [],
      str(srv.urls))
srv = Servidor()
reinicia(srv)
geoscf.GEOSCF_HOUR_OFFSET = -1
s, _m = geoscf.fetch_series(24, lat=43.297, lon=-2.987)
geoscf.GEOSCF_HOUR_OFFSET = 0
check("E5 GEOSCF_HOUR_OFFSET=-1 adelanta los cubos una hora",
      min(s["pm25"]) == utc("2026-11-22T08:00"), str(min(s["pm25"])))
srv = Servidor()
reinicia(srv)
srv.get = lambda url, timeout=None, headers=None: Resp(
    "<html>wrong URL or bad injection !!!!</html>")
geoscf.requests.get = srv.get
d = geoscf.diagnose(43.297, -2.987)
check("E6 servidor que lo rechaza todo -> diagnostico con error, sin excepcion",
      "error_eje" in d, str(d)[:200])

# ─────────────────────────────────────────────────────────────────────────────
print("== G. llenado por bloques, presupuesto y cache en disco ==")
srv = Servidor()
reinicia(srv)
s, m = geoscf.fetch_series(168, lat=43.297, lon=-2.987)
u = srv.ascii()
check("G1 168 h -> 7 bloques de 24 h, el MAS RECIENTE primero",
      len(u) == 7 and all(srv.horas(x) == 24 for x in u)
      and "[11400:11423]" in u[0] and "[11256:11279]" in u[-1]
      and len(s["pm25"]) == 168 and not m["parcial"], f"{len(u)} {u[:1]}")
srv = Servidor(timeout_si_mas_de=12)
reinicia(srv)
s, m = geoscf.fetch_series(48, lat=43.297, lon=-2.987)
t = geoscf._ultima[geoscf.GEOSCF_AQC]
check("G2c el bloque reducido es estado publicado en /geoscf-debug",
      geoscf.diagnose(43.297, -2.987, hours=48)["llenado"]["bloque_vigente_h"]
      == {geoscf.GEOSCF_AQC: 12, geoscf.GEOSCF_XGC: 12},
      str(geoscf._bloque_h))
check("G2 timeout con 24 h -> parte a 12 h y completa la ventana",
      len(s["pm25"]) == 48 and t["bloque_h"] == 12
      and any(p["estado"] == "timeout" for p in t["peticiones"])
      and not m["parcial"], str(t)[:300])
geoscf._celdas.clear()
shutil.rmtree(CACHE, ignore_errors=True)
srv.urls.clear()
geoscf.fetch_series(48, lat=43.297, lon=-2.987)
check("G2b y lo recuerda: la siguiente llamada empieza en 12 h, sin "
      "volver a perder un timeout con 24 h",
      srv.ascii() and all(srv.horas(x) <= 12 for x in srv.ascii()),
      str([srv.horas(x) for x in srv.ascii()]))
srv = Servidor(timeout_si_mas_de=0)
reinicia(srv)
s, m = geoscf.fetch_series(48, lat=43.297, lon=-2.987)
check("G3 servidor que nunca llega a tiempo -> para solo (24, 12, 6, 6), "
      "sin excepcion", s == {} and len(srv.ascii()) == 4
      and "no responde" in (m["parcial"] or ""),
      f"{len(srv.ascii())} {m.get('parcial')}")
srv = Servidor()
reinicia(srv)
viejo = geoscf.GEOSCF_BUDGET_S
geoscf.GEOSCF_BUDGET_S = 1e-6           # un bloque por llamada
s1, m1 = geoscf.fetch_series(168, lat=43.297, lon=-2.987)
llamadas = 1
while m1["parcial"] and llamadas < 20:
    geoscf._celdas.clear()              # como un reinicio: tira del disco
    s1, m1 = geoscf.fetch_series(168, lat=43.297, lon=-2.987)
    llamadas += 1
geoscf.GEOSCF_BUDGET_S = viejo
check("G4 presupuesto agotado -> devuelve lo que hay; cada llamada sigue "
      "donde lo dejo, tambien tras reiniciar (caché en disco)",
      llamadas == 7 and len(s1["pm25"]) == 168 and len(srv.ascii()) == 7,
      f"{llamadas} llamadas, {len(srv.ascii())} peticiones")
srv2 = Servidor(n=N_T + 1)              # el eje crece una hora
reinicia(srv2, disco=False)
s2, _m = geoscf.fetch_series(168, lat=43.297, lon=-2.987)
check("G5 refresco horario con la caché llena -> una peticion de 1 h",
      len(srv2.ascii()) == 1 and srv2.horas(srv2.ascii()[0]) == 1
      and max(s2["pm25"]) == utc("2026-11-23T09:00"),
      str([srv2.horas(x) for x in srv2.ascii()]))
# todo el eje una hora mas tarde (inicio y fin), coherente consigo mismo
srv3 = Servidor(info=info_html().replace("09:30Z04AUG2025", "10:30Z04AUG2025")
                .replace("08:30Z23NOV2026", "09:30Z23NOV2026"))
reinicia(srv3, disco=False)
geoscf.fetch_series(24, lat=43.297, lon=-2.987)
check("G6 eje rebasado (otro t0) -> lo guardado no se mezcla, se pide de nuevo",
      len(srv3.ascii()) >= 1, str(len(srv3.ascii())))
srv4 = Servidor()
reinicia(srv4)
s4, _m = geoscf.fetch_series(24, lat=43.297, lon=-2.987, presupuesto=0)
check("G7 presupuesto 0 = solo caché: ni una peticion de datos",
      s4 == {} and srv4.ascii() == [], str(srv4.ascii()))

srv5 = Servidor(retardo=0.2)
reinicia(srv5)
res5, err5 = [], []


def hilo():
    try:
        res5.append(geoscf.fetch_series(48, lat=43.297, lon=-2.987)[0])
    except Exception as e:                       # noqa: BLE001
        err5.append(e)


hs = [threading.Thread(target=hilo) for _ in range(2)]
for h in hs:
    h.start()
for h in hs:
    h.join()
check("G8 dos llamadas a la vez (lag-scan + debug) -> un solo llenado, "
      "sin peticiones repetidas ni excepciones",
      not err5 and len(res5) == 2 and all(len(r["pm25"]) == 48 for r in res5)
      and len(srv5.ascii()) == 2, f"{len(srv5.ascii())} {err5}")

# G9: la traza es del ULTIMO llenado y de SU celda (el 24-nov, la de Cali
# enseñaba peticiones de Bilbao)
srv6 = Servidor()
reinicia(srv6)
geoscf.fetch_series(48, lat=43.297, lon=-2.987)          # Bilbao: 2 bloques
geoscf.fetch_series(24, lat=3.45, lon=-76.53)            # Cali: 1 bloque
t = geoscf._ultima[geoscf.GEOSCF_AQC]
check("G9 traza del ultimo llenado y de su celda, sin arrastrar la anterior",
      t["celda"] == [374, 414] and len(t["peticiones"]) == 1, str(t)[:200])
geoscf.fetch_series(24, lat=3.45, lon=-76.53)            # todo en cache
t = geoscf._ultima[geoscf.GEOSCF_AQC]
check("G10 llenado servido entero desde la cache -> lista de peticiones vacia",
      t["peticiones"] == [] and t["parcial"] is None, str(t)[:200])

# ─────────────────────────────────────────────────────────────────────────────
print("== F. cotejo ==")
H0 = utc("2026-11-10T00:00")
import math
import random
rnd = random.Random(1)
base = {H0 + i * 3600: 10 + 6 * math.sin(2 * math.pi * i / 24) + rnd.gauss(0, 1)
        for i in range(24 * 7)}
oficial = {"pm25": dict(base)}
# GEOS-CF: la mitad del nivel (subestima) pero en fase
geos = {"pm25": {t: 0.5 * v for t, v in base.items()}}
# CAMS: nivel parecido pero adelantado 2 h (pico desplazado)
cams = {"pm25": {t + 2 * 3600: v * 0.9 for t, v in base.items()}}
r = geoscf.compara(geos["pm25"], oficial["pm25"])
check("F1 cociente de medianas ~0,5 y rho alta en fase",
      0.45 <= r["cociente_medianas"] <= 0.55 and r["rho"] > 0.9
      and r["lag_orientativo_h"] == 0, str(r))
r = geoscf.compara(cams["pm25"], oficial["pm25"])
check("F2 lag orientativo: la otra serie etiqueta 2 h ANTES -> -2",
      r["lag_orientativo_h"] == -2, str(r))
r = geoscf.quien_se_acerca(geos["pm25"], cams["pm25"], oficial["pm25"])
check("F3 CAMS (nivel bien, hora mal) vs GEOS-CF (hora bien, nivel mitad): "
      "por error absoluto gana CAMS", r and r["mas_cerca"] == "cams", str(r))
casi = {t: v * 1.02 for t, v in geos["pm25"].items()}
r = geoscf.quien_se_acerca(geos["pm25"], casi, oficial["pm25"])
check("F4 diferencia < 10 % -> empate", r["mas_cerca"] == "empate", str(r))
r = geoscf.compara({H0: 1.0}, {H0: 1.0})
check("F5 menos de 24 horas comunes -> None", r is None)
ct = geoscf.cotejo(geos, oficial, cams)
check("F6 cotejo completo con resumen",
      "pm25" in ct["contra_oficial"] and "pm25" in ct["contra_cams"]
      and ct["resumen"] == {"cams": 1}, str(ct.get("resumen")))
check("F7 Spearman propio = scipy en un caso con empates",
      abs(geoscf._spearman([1, 2, 2, 3, 5, 4], [2, 1, 3, 3, 6, 5])
          - 0.8676470588235294) < 1e-9)   # scipy.stats.spearmanr

# ─────────────────────────────────────────────────────────────────────────────
print("== H. endpoint /geoscf-debug (Flask, sin red) ==")
try:
    import app  # noqa: E402
except Exception as e:                       # sin flask/influxdb: se salta
    print(f"  --  app.py no importable aqui ({e}); seccion H omitida")
    app = None
if app is not None:
    srv = Servidor()
    reinicia(srv)
    app.zone_sensor_center = lambda geo3, hours=168, mac=None: (43.297, -2.987, 3)
    ofi_h = {"pm25": {utc("2026-11-22T00:00") + i * 3600: 5.0 + (i % 24) / 5
                      for i in range(48)}}
    app.fetch_official_any = lambda geo3, hours, mac=None, **k: (
        ofi_h, {"pm25": ["Barakaldo"]},
        {"provider": "euskadi", "stations": [{"name": "Barakaldo"}]})
    pedido = {}

    def cams_falso(geo3, hours, lat=None, lon=None):
        pedido["punto"] = (lat, lon)
        return {"pm25": {t: v * 1.1 for t, v in ofi_h["pm25"].items()},
                "aod": {t: 0.3 for t in ofi_h["pm25"]}}
    app.fetch_reference = cams_falso
    cli = app.app.test_client()
    resp = cli.get("/geoscf-debug/ezt?hours=48")
    j = resp.get_json() or {}
    check("H1 responde 200", resp.status_code == 200, str(resp.status_code))
    check("H2 CAMS pedido en el MISMO punto que GEOS-CF",
          pedido.get("punto") == (43.297, -2.987), str(pedido))
    check("H3 publica donde pide CAMS produccion: en los sensores "
          "(redondeado), ya no a 62 km en el centro de ezt",
          (j.get("cams_produccion") or {}).get("modo") == "sensores"
          and (j.get("cams_produccion") or {}).get("dist_km", 99) < 5,
          str(j.get("cams_produccion")))
    co = j.get("cotejo") or {}
    check("H4 cotejo contra cabinas, contra CAMS y quien se acerca",
          "pm25" in co.get("contra_oficial", {})
          and "pm25" in co.get("contra_cams", {})
          and "pm25" in co.get("mas_cerca_de_oficial", {}), str(co)[:300])
    check("H5 AOD total de componentes frente al de CAMS",
          "aod" in co.get("contra_cams", {}), str(co.get("contra_cams"))[:200])
    check("H7 el cotejo reutiliza lo que bajo el diagnostico: 2 bloques de "
          "aqc + 2 de xgc, ninguno repetido",
          len(srv.ascii()) == 4 and len(set(srv.ascii())) == 4,
          str([srv.horas(x) for x in srv.ascii()]))
    check("H6 celda y eje en la respuesta",
          (j.get("celda") or {}).get("ix") == 708
          and (j.get("eje") or {}).get("origen_t0") == "pagina_info",
          str(j.get("celda")))

shutil.rmtree(CACHE, ignore_errors=True)
print()
if FALLOS:
    print(f"{len(FALLOS)} PRUEBAS FALLIDAS: {FALLOS}")
    sys.exit(1)
print("TODAS LAS PRUEBAS PASAN")
