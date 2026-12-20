# SPDX-License-Identifier: GPL-3.0-or-later
# CanAirIO-zone-analysis — segundo modelo de referencia: NASA GEOS-CF v2
# Copyright (C) 2026 Barakaldo Makers
"""
Segundo modelo de composición atmosférica junto a CAMS: GEOS-CF v2, del
Global Modeling and Assimilation Office (GMAO) de la NASA. Global, 0,25°
(~25 km), horario, con los seis contaminantes que ya cotejamos (PM2.5, PM10,
NO2, O3, SO2, CO) y además el espesor óptico (AOD) POR COMPONENTE: polvo,
sal marina, carbono negro, orgánico y sulfato-nitrato-amonio.

Para qué sirve:
  - Dos modelos independientes en el mismo punto. Si coinciden, la
    referencia de modelo gana confianza; si discrepan, la diferencia es una
    medida razonable de su incertidumbre. Un solo modelo no la tiene.
  - El AOD por componente dice QUÉ es un episodio (polvo sahariano, sal
    marina, humo) aunque no diga cuánto respira el sensor.

SOLO LECTURA, Y ASÍ SE QUEDA. Validado en producción el 24-nov-2026 y
descartado como referencia (docs/VALIDACION.md, caso 11): CAMS queda más
cerca de las cabinas en Bilbao y Bogotá, y GEOS-CF tiene sesgos
sistemáticos —O3 alto, NO2 bajo en ciudad, PM2.5 alto en los Andes, PM10
igual a su PM2.5—, así que su desacuerdo con CAMS mide su propio error, no
la incertidumbre de CAMS. No entra en la cadena de referencia ni en el
análisis; lo usan /geoscf-debug (cotejo contra cabinas y CAMS en el mismo
punto) y /lag-scan (fecha su hora contra los sensores). Lo que sí aporta:
el AOD por componente, la forma horaria del NO2 y el CO, y ese reloj.

Cómo se leen los datos — y por qué así:
  El servidor OPeNDAP de la NASA (GrADS Data Server) devuelve un recorte en
  TEXTO PLANO con el sufijo .ascii: un punto, N horas, unos KB. No hace
  falta netCDF4, HDF5 ni ninguna librería compilada, así que nada de esto
  puede repetir el SIGILL de pyarrow/fastparquet en el Q6600: solo requests
  y la biblioteca estándar. Verificado en el servidor el 24-nov-2026:

      .../aqc_tavg_1hr_glo_L1440x721_slv.ascii?pm25_rh35[11400:11423][0][533][708]
      pm25_rh35, [24][1][1][1]
      [0][0][0], 2.734375
      ...

Trampas conocidas, cada una con su defensa:
  - Los corchetes NO pueden ir codificados (%5B): el servidor contesta
    "wrong URL or bad injection". Por eso la URL se construye a mano y no
    con params= de requests.
  - Las colecciones no tienen las mismas dimensiones: aqc lleva un nivel
    vertical (4-D: time, lev, lat, lon) y xgc no (3-D). Las dimensiones se
    leen del .dds de cada colección, nunca se suponen.
  - El eje de tiempo se lee de la página de información de la colección
    ("09:30Z04AUG2025 to 08:30Z23NOV2026 (11424 points"). NO del mapa de
    tiempo que acompaña a cada respuesta .ascii: viene en "días desde
    1-1-1" con el calendario de GrADS, que va 2 días por delante del
    gregoriano de Python (sonda del 24-nov: el índice 11421 sale como
    739944.2708 = 24-nov 06:30 con date.fromordinal, y es el 23-nov 06:30;
    la hora coincide exacta, la fecha no). Los productos
    tavg se sellan en el CENTRO de la hora: el valor de las 09:30 es la
    media de 09:00 a 10:00 y va al cubo de las 09:00, el mismo convenio
    que el resto del motor (inicio del periodo, UTC). Si /lag-scan dijera
    otra cosa, se corrige con GEOSCF_HOUR_OFFSET sin tocar código.
  - Unidades: los gases llegan en fracción molar (mol/mol) y se pasan a
    µg/m³ a 293,15 K y 101,325 kPa, las condiciones de referencia de la
    Directiva 2008/50/CE con las que publican las cabinas; CO a mg/m³,
    como el resto del sistema. El PM llega en µg/m³ a 35 % de humedad
    relativa con el agua incluida (pm25_rh35): no es PM seco.
  - Valor de relleno 1.0E15: se descarta, nunca se promedia.
"""
import datetime
import json
import logging
import math
import os
import re
import threading
import time

import requests

log = logging.getLogger("geoscf")

GEOSCF_ENABLED = os.getenv("GEOSCF_ENABLED", "1") == "1"
GEOSCF_BASE = os.getenv(
    "GEOSCF_BASE", "https://opendap.nccs.nasa.gov/dods/gmao/geos-cf/v2")
# 'ana' = análisis (el modelo re-ejecutado con observaciones): llega con un
# día de retraso y es lo que se coteja con cabinas. Las previsiones viven en
# otro árbol con un fichero por inicialización; quedan para otra fase.
GEOSCF_STREAM = os.getenv("GEOSCF_STREAM", "ana")
GEOSCF_AQC = os.getenv("GEOSCF_AQC", "aqc_tavg_1hr_glo_L1440x721_slv")
GEOSCF_XGC = os.getenv("GEOSCF_XGC", "xgc_tavg_1hr_glo_L1440x721_slv")
GEOSCF_HTTP_TIMEOUT = int(os.getenv("GEOSCF_HTTP_TIMEOUT", "60"))
GEOSCF_AXIS_TTL = int(os.getenv("GEOSCF_AXIS_TTL", "900"))
# El servidor tarda más cuantas más horas se le piden: el primer despliegue
# pidió 168 h x 6 variables de golpe y agotó el timeout de 60 s (24-nov).
# Ahora se pide por bloques de GEOSCF_CHUNK_H horas, del más reciente al más
# antiguo; un timeout parte el bloque por la mitad hasta GEOSCF_CHUNK_MIN_H.
# Cada llamada gasta como mucho GEOSCF_BUDGET_S segundos (más la petición
# en vuelo) y lo que falte lo trae la siguiente: la caché en disco recuerda
# lo ya bajado, así que tras el primer llenado solo se piden horas nuevas.
GEOSCF_CHUNK_H = int(os.getenv("GEOSCF_CHUNK_H", "24"))
GEOSCF_CHUNK_MIN_H = int(os.getenv("GEOSCF_CHUNK_MIN_H", "6"))
GEOSCF_BUDGET_S = float(os.getenv("GEOSCF_BUDGET_S", "75"))
GEOSCF_CACHE_DIR = os.getenv("GEOSCF_CACHE_DIR", "/tmp/geoscf-cache")
GEOSCF_KEEP_H = int(os.getenv("GEOSCF_KEEP_H", "1500"))   # ~2 meses por celda
# tope de horas por petición: 31 días son ~750 líneas por variable
GEOSCF_MAX_HOURS = int(os.getenv("GEOSCF_MAX_HOURS", "744"))
GEOSCF_HOUR_OFFSET = int(os.getenv("GEOSCF_HOUR_OFFSET", "0"))
GEOSCF_T_REF_K = float(os.getenv("GEOSCF_T_REF_K", "293.15"))
GEOSCF_P_REF_PA = float(os.getenv("GEOSCF_P_REF_PA", "101325"))
# Respaldo si la página de información cambia de formato: primer instante
# de la v2 (centro de la primera hora). Con él y el tamaño del eje que da
# el .dds se puede seguir indexando.
GEOSCF_T0 = os.getenv("GEOSCF_T0", "2025-08-04T09:30Z")
GEOSCF_USER_AGENT = os.getenv(
    "GEOSCF_USER_AGENT",
    "CanAirIO-zone-analysis/1.6 (+https://github.com/Barakaldo-Makers)")

_R = 8.314462618            # J/(mol·K)
_FILL = 1.0e14              # todo |v| >= esto es relleno (el servidor usa 1e15)
# masas molares: las que declara el propio metadato de GEOS-CF
_MOLAR = {"no2": 46.01, "o3": 48.00, "so2": 64.04, "co": 28.01}
_MG_METRICS = {"co"}

# métrica del proyecto -> variable de la colección aqc
AQC_VARS = {"pm25": "pm25_rh35", "pm10": "pm10_rh35", "no2": "no2",
            "o3": "o3", "so2": "so2", "co": "co"}
# componente -> variable de la colección xgc (AOD a 550 nm). Se dejan fuera
# los aerosoles estratosféricos (psc, sla): no dicen nada a ras de suelo.
XGC_VARS = {"polvo": "aod550_dust", "sal_marina": "aod550_ss",
            "carbono_negro": "aod550_bc", "organico": "aod550_oc",
            "sulfato_nitrato": "aod550_sna"}

# Nombres con los que se publican los componentes (state.json, web). El de
# "sulfato_nitrato" es sulfato-nitrato-amonio (SNA): el aod550_sna de XGC.
COMPONENTES_PUB = {"sulfato_nitrato": "sna", "organico": "organic",
                   "polvo": "dust", "sal_marina": "sea_salt",
                   "carbono_negro": "black_carbon"}
# Resumen publicable (brief del 20-dic): ventana de horas comunes a los cinco
# componentes, mínimo de horas para darlo por completo y umbral de señal. Por
# debajo del umbral el reparto es poco concluyente; NUNCA "aire limpio": un
# AOD de columna bajo no dice nada del aire a ras de suelo.
AOD_VENTANA_H = int(os.getenv("AOD_VENTANA_H", "24"))
AOD_MIN_HORAS = int(os.getenv("AOD_MIN_HORAS", "18"))
AOD_UMBRAL_SENAL = float(os.getenv("AOD_UMBRAL_SENAL", "0.1"))

# rejilla por defecto (L1440x721); se sobreescribe con la de la página info
_REJILLA_DEF = {"lat0": -90.0, "dlat": 0.25, "nlat": 721,
                "lon0": -180.0, "dlon": 0.25, "nlon": 1440}

_MESES = {m: i + 1 for i, m in enumerate(
    ("JAN", "FEB", "MAR", "APR", "MAY", "JUN",
     "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"))}

_ejes = {}            # coleccion -> (epoch_carga, eje)
_celdas = {}          # (coleccion, iy, ix) -> {"t0":, "vars": {var: {i: v}}}
_lock = threading.Lock()
_ultima = {}          # coleccion -> traza de su última petición (/geoscf-debug)
# Colecciones en las que el servidor NO devolvió todas las variables de una
# petición múltiple: desde entonces se piden de una en una sin probar. El
# servidor de la NASA sí las devuelve todas, pero en ORDEN INVERSO (sonda
# del 24-nov: a 'pm25_rh35[..],no2[..]' contesta no2 y luego pm25_rh35);
# por eso se leen por nombre, nunca por posición.
_solo_una = set()
# Tamaño de bloque vigente por colección. Si un bloque da timeout se parte
# y el tamaño reducido se RECUERDA: sin esto, cada llamada volvía a probar
# GEOSCF_CHUNK_H y perdía 60 s en el mismo timeout. Medido el 24-nov para
# una variable: 6 h 3,6 s, 24 h 6,6 s, 72 h 26,7 s (~3 s fijos + ~0,3-0,4 s
# por hora).
_bloque_h = {}


# ── utilidades ──────────────────────────────────────────────────────────────
def _haversine_km(lat1, lon1, lat2, lon2):
    p = math.radians
    a = (math.sin(p(lat2 - lat1) / 2) ** 2 + math.cos(p(lat1))
         * math.cos(p(lat2)) * math.sin(p(lon2 - lon1) / 2) ** 2)
    return 2 * 6371.0 * math.asin(math.sqrt(a))


def _url(coleccion, sufijo=""):
    return "%s/%s/%s%s" % (GEOSCF_BASE.rstrip("/"), GEOSCF_STREAM,
                           coleccion, sufijo)


def _get_text(url):
    r = requests.get(url, timeout=GEOSCF_HTTP_TIMEOUT,
                     headers={"User-Agent": GEOSCF_USER_AGENT})
    r.raise_for_status()
    txt = r.text
    # el GrADS Data Server contesta los errores de sintaxis con una página
    # normal (HTTP 200): hay que mirarla, o se parsearía como "sin datos"
    bajo = txt[:600].lower()
    if "bad injection" in bajo or "check your url" in bajo:
        raise RuntimeError("el servidor rechaza la URL: %s" % url)
    return txt


def _epoch_utc(anio, mes, dia, hh, mm):
    return datetime.datetime(anio, mes, dia, hh, mm,
                             tzinfo=datetime.timezone.utc).timestamp()


def _parse_t0(txt):
    """'2025-08-04T09:30Z' -> epoch."""
    m = re.match(r"\s*(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})Z?\s*$", txt or "")
    if not m:
        return None
    a, me, d, h, mi = (int(x) for x in m.groups())
    return _epoch_utc(a, me, d, h, mi)


# ── metadatos: página de información y .dds ─────────────────────────────────
def parse_info(html):
    """
    Lee de la página de información de una colección el eje de tiempo y la
    rejilla. Formato GrADS:
        Longitude: -180.00000000000°E to 179.75000000000°E (1440 points, ...)
        Time: 09:30Z04AUG2025 to 08:30Z23NOV2026 (11424 points, ...)
    Devuelve dict con t0, t_fin, n_tiempo, paso_s y la rejilla que encuentre;
    None si no hay línea de tiempo.
    """
    txt = re.sub(r"<[^>]+>", " ", html or "")
    txt = txt.replace("&deg;", "°").replace("&nbsp;", " ")
    txt = re.sub(r"\s+", " ", txt)
    m = re.search(
        r"Time:\s*(\d{1,2})(?::(\d{2}))?Z(\d{1,2})([A-Za-z]{3})(\d{4})\s*to\s*"
        r"(\d{1,2})(?::(\d{2}))?Z(\d{1,2})([A-Za-z]{3})(\d{4})\s*"
        r"\(\s*(\d+)\s*points", txt)
    if not m:
        return None
    g = m.groups()
    try:
        t0 = _epoch_utc(int(g[4]), _MESES[g[3].upper()], int(g[2]),
                        int(g[0]), int(g[1] or 0))
        t1 = _epoch_utc(int(g[9]), _MESES[g[8].upper()], int(g[7]),
                        int(g[5]), int(g[6] or 0))
    except (KeyError, ValueError):
        return None
    n = int(g[10])
    out = {"t0": t0, "t_fin": t1, "n_tiempo": n,
           "paso_s": (t1 - t0) / (n - 1) if n > 1 else None}
    for eje, clave in (("Longitude", "lon"), ("Latitude", "lat")):
        mm = re.search(eje + r":\s*(-?[\d.]+)\S*\s*to\s*(-?[\d.]+)\S*\s*"
                       r"\(\s*(\d+)\s*points", txt)
        if mm:
            a, b, k = float(mm.group(1)), float(mm.group(2)), int(mm.group(3))
            if k > 1:
                out[clave + "0"] = a
                out["d" + clave] = (b - a) / (k - 1)
                out["n" + clave] = k
    return out


_TIPOS = r"(?:Float32|Float64|Int16|Int32|UInt16|UInt32|Byte|Int8|UInt8)"


def parse_dds(texto):
    """
    Dimensiones de cada variable en un .dds de DAP2:
        Float32 co[time = 11424][lev = 1][lat = 721][lon = 1440];
    -> {"co": [("time", 11424), ("lev", 1), ("lat", 721), ("lon", 1440)]}.
    Dentro de un Grid el ARRAY aparece antes que sus MAPS, así que una
    variable de datos nunca queda pisada por un mapa (los mapas se llaman
    time/lat/lon, no como la variable).
    """
    out = {}
    for m in re.finditer(_TIPOS + r"\s+(\w+)\s*((?:\[[^\]]*\])+)\s*;",
                         texto or ""):
        nombre, dims = m.group(1), m.group(2)
        lista = [(d, int(n)) for d, n in
                 re.findall(r"\[\s*(\w+)\s*=\s*(\d+)\s*\]", dims)]
        if lista and nombre not in out:
            out[nombre] = lista
    return out


def eje(coleccion, forzar=False):
    """
    Eje de una colección: t0, n_tiempo, paso, rejilla y dimensiones de cada
    variable. El tamaño del eje de tiempo manda el del .dds (es el que rige
    los índices); t0 sale de la página de información o, si esa no se puede
    leer, de GEOSCF_T0. Se cachea GEOSCF_AXIS_TTL s: el eje crece una hora
    cada hora.
    """
    ahora = time.time()
    hit = _ejes.get(coleccion)
    if hit and not forzar and ahora - hit[0] < GEOSCF_AXIS_TTL:
        return hit[1]
    dims = parse_dds(_get_text(_url(coleccion, ".dds")))
    if not dims:
        raise RuntimeError("el .dds de %s no trae variables" % coleccion)
    n_dds = None
    for lista in dims.values():
        for d, n in lista:
            if d == "time":
                n_dds = n if n_dds is None else max(n_dds, n)
    if not n_dds:
        raise RuntimeError("el .dds de %s no trae eje de tiempo" % coleccion)

    info, err_info = None, None
    try:
        info = parse_info(_get_text(_url(coleccion)))
    except Exception as e:                      # la página es un extra
        err_info = str(e)
    out = dict(_REJILLA_DEF)
    out.update({"coleccion": coleccion, "dims": dims, "n_tiempo": n_dds,
                "paso_s": 3600.0})
    if info:
        out.update({k: v for k, v in info.items()
                    if k in ("lat0", "dlat", "nlat", "lon0", "dlon", "nlon")})
        out["t0"] = info["t0"]
        out["origen_t0"] = "pagina_info"
        out["n_tiempo_info"] = info["n_tiempo"]
        if info.get("paso_s"):
            out["paso_s"] = info["paso_s"]
    else:
        t0 = _parse_t0(GEOSCF_T0)
        if t0 is None:
            raise RuntimeError("sin eje de tiempo: la página de información "
                               "no se lee (%s) y GEOSCF_T0 no es válido"
                               % (err_info or "formato desconocido"))
        out["t0"] = t0
        out["origen_t0"] = "GEOSCF_T0"
        out["error_info"] = err_info or "formato de la página no reconocido"
    # Solo se indexa un eje horario regular. Se comprueba sobre el eje ENTERO
    # (fin - inicio = (n - 1) h, al minuto), no sobre el paso medio: en
    # 11424 horas, una hora de más o de menos cambia el paso medio en 0,3 s
    # y una tolerancia de 1 s la dejaba pasar, descuadrando el final.
    if info:
        total = info["t_fin"] - info["t0"]
        if abs(total - (info["n_tiempo"] - 1) * 3600.0) >= 60:
            raise RuntimeError(
                "eje de tiempo no horario en %s: %d puntos en %.2f h"
                % (coleccion, info["n_tiempo"], total / 3600.0))
        out["paso_s"] = 3600.0
    elif abs(out["paso_s"] - 3600.0) > 1e-6:
        raise RuntimeError("eje de tiempo no horario en %s (paso %.1f s)"
                           % (coleccion, out["paso_s"]))
    _ejes[coleccion] = (ahora, out)
    return out


def celda(lat, lon, rejilla=None):
    """Celda más cercana: índices, centro y distancia al punto pedido."""
    g = rejilla or _REJILLA_DEF
    iy = int(round((lat - g["lat0"]) / g["dlat"]))
    iy = max(0, min(g["nlat"] - 1, iy))
    ix = int(round((lon - g["lon0"]) / g["dlon"])) % g["nlon"]
    lat_c = g["lat0"] + iy * g["dlat"]
    lon_c = g["lon0"] + ix * g["dlon"]
    return {"iy": iy, "ix": ix, "lat": round(lat_c, 4), "lon": round(lon_c, 4),
            "dist_km": round(_haversine_km(lat, lon, lat_c, lon_c), 1)}


def _recorte(dims, i0, i1, iy, ix):
    partes = []
    for d, _n in dims:
        if d == "time":
            partes.append("[%d:%d]" % (i0, i1))
        elif d == "lat":
            partes.append("[%d]" % iy)
        elif d == "lon":
            partes.append("[%d]" % ix)
        else:                   # nivel vertical u otra dimensión de tamaño 1
            partes.append("[0]")
    faltan = {"time", "lat", "lon"} - {d for d, _n in dims}
    if faltan:
        raise RuntimeError("variable sin dimensiones %s" % sorted(faltan))
    return "".join(partes)


def parse_ascii(texto):
    """
    Respuesta .ascii del GrADS Data Server:
        pm25_rh35, [24][1][1][1]
        [0][0][0], 2.734375
        [1][0][0], 2.4453125
    Devuelve {variable: {indice_relativo_de_tiempo: valor}}. El primer índice
    de cada línea es el de tiempo; con un solo punto de longitud hay un
    valor por línea. Las líneas que no empiezan por corchete (mapas de
    coordenadas que algunos servidores añaden) se ignoran, y el relleno
    1.0E15 se descarta.
    """
    out, actual = {}, None
    for linea in (texto or "").splitlines():
        linea = linea.strip()
        if not linea:
            continue
        mh = re.match(r"^([A-Za-z_][\w.]*)\s*,\s*((?:\[\d+\])+)\s*$", linea)
        if mh:
            actual = mh.group(1).split(".")[-1]
            out.setdefault(actual, {})
            continue
        md = re.match(r"^\[(\d+)\]((?:\[\d+\])*)\s*,\s*(.+)$", linea)
        if md and actual is not None:
            try:
                v = float(md.group(3).split(",")[0])
            except ValueError:
                continue
            if v != v or abs(v) >= _FILL:
                continue
            out[actual][int(md.group(1))] = v
    return out


def _pide_bloque(coleccion, variables, ini, fin, iy, ix, dims, traza):
    """
    Un bloque de horas [ini, fin] de varias variables. Prueba primero una
    sola petición con todas (si la colección no está marcada); lo que no
    vuelva se pide de una en una. Devuelve (datos, hubo_timeout), con datos
    = {variable: {indice_absoluto: valor}} SOLO de las variables que el
    servidor devolvió de verdad (una variable ausente no es "sin dato").
    Un timeout no aborta el bloque: se apunta y el llamante reduce el
    tamaño; cualquier otro error de red sí se propaga.
    """
    res, hubo_timeout = {}, False

    def una(url, nvars):
        t = time.time()
        fila = {"vars": nvars, "horas": fin - ini + 1}
        try:
            txt = _get_text(url)
            fila.update(estado="ok", s=round(time.time() - t, 1))
            return parse_ascii(txt)
        except requests.exceptions.Timeout:
            fila.update(estado="timeout", s=round(time.time() - t, 1))
            raise
        except RuntimeError:                 # el servidor rechaza la sintaxis
            fila.update(estado="rechazada", s=round(time.time() - t, 1))
            raise
        finally:
            traza["peticiones"] = (traza.get("peticiones", []) + [fila])[-30:]

    if len(variables) > 1 and coleccion not in _solo_una:
        proy = ",".join(v + _recorte(dims[v], ini, fin, iy, ix)
                        for v in variables)
        try:
            res = una(_url(coleccion, ".ascii?" + proy), len(variables))
        except requests.exceptions.Timeout:
            return {}, True
        except RuntimeError:
            res = {}
        devueltas = sum(1 for v in variables if v in res)
        traza["multiple_devueltas"] = devueltas
        if devueltas < len(variables):
            _solo_una.add(coleccion)
            log.info("GEOS-CF: %s devolvió %d de %d variables en una "
                     "petición; desde ahora, de una en una",
                     coleccion, devueltas, len(variables))
    for v in variables:
        if v in res:
            continue
        try:
            res.update(una(_url(coleccion, ".ascii?" + v
                                + _recorte(dims[v], ini, fin, iy, ix)), 1))
        except requests.exceptions.Timeout:
            hubo_timeout = True
            break
    traza["modo"] = ("variable_a_variable" if coleccion in _solo_una
                     else "una_peticion")
    datos = {v: {ini + k: x for k, x in res[v].items()}
             for v in variables if v in res}
    return datos, hubo_timeout


def _ventana(ej, hours):
    n = ej["n_tiempo"]
    h = max(1, min(int(hours), GEOSCF_MAX_HOURS))
    return max(0, n - h), n - 1


def _cubo(ej, i):
    """Índice de tiempo -> cubo horario del motor (inicio de la hora, UTC)."""
    t = ej["t0"] + i * ej["paso_s"]
    return int(t // 3600) * 3600 + GEOSCF_HOUR_OFFSET * 3600


def a_unidades(metrica, x):
    """mol/mol -> µg/m³ (CO a mg/m³) a las condiciones de referencia."""
    if metrica not in _MOLAR:
        return x                          # PM: ya viene en µg/m³
    mol_m3 = GEOSCF_P_REF_PA / (_R * GEOSCF_T_REF_K)
    g_m3 = x * mol_m3 * _MOLAR[metrica]
    return g_m3 * (1e3 if metrica in _MG_METRICS else 1e6)


# ── caché incremental en disco ──────────────────────────────────────────────
# El análisis de GEOS-CF no cambia una vez publicado: lo que ya se bajó no
# hay que volver a pedirlo. Cada celda guarda {variable: {indice: valor}}
# (None = el servidor contestó y no había dato) y solo se piden los índices
# que faltan. Así, tras el primer llenado, cada refresco son unas pocas
# horas nuevas. La clave incluye t0: si la NASA rebasara el eje, lo
# guardado se descarta en vez de mezclarse.
_dir_cache_efectivo = [None]


def dir_cache():
    """
    GEOSCF_CACHE_DIR si se puede escribir en ella (en producción, un volumen:
    /cache/geoscf). Si no (la carpeta del host no existe y Docker la creó
    como root), /tmp/geoscf-cache con un aviso: funciona, pero se pierde al
    recrear el contenedor. Mismo criterio que la caché de la EEA.
    """
    if _dir_cache_efectivo[0]:
        return _dir_cache_efectivo[0]
    error = None
    for d in dict.fromkeys((GEOSCF_CACHE_DIR, "/tmp/geoscf-cache")):
        try:
            os.makedirs(d, exist_ok=True)
            prueba = os.path.join(d, ".escribible.%d" % os.getpid())
            with open(prueba, "w") as f:
                f.write("ok")
            os.remove(prueba)
        except OSError as e:
            error = e
            continue
        if d != GEOSCF_CACHE_DIR:
            log.warning("GEOS-CF: no puedo escribir en %s (%s); caché en %s, "
                        "que se pierde al recrear el contenedor",
                        GEOSCF_CACHE_DIR, error, d)
        _dir_cache_efectivo[0] = d
        return d
    raise OSError("GEOS-CF: ninguna carpeta de caché escribible (%s)" % error)


def _ruta_celda(coleccion, iy, ix):
    return os.path.join(dir_cache(), "%s_%d_%d.json" % (coleccion, iy, ix))


def _carga_celda(coleccion, iy, ix, t0):
    k = (coleccion, iy, ix)
    c = _celdas.get(k)
    if c is not None and c["t0"] == t0:
        return c
    c = {"t0": t0, "vars": {}}
    try:
        with open(_ruta_celda(coleccion, iy, ix), encoding="utf-8") as f:
            d = json.load(f)
        if d.get("t0") == t0:
            c["vars"] = {v: {int(i): x for i, x in s.items()}
                         for v, s in (d.get("vars") or {}).items()}
    except FileNotFoundError:
        pass
    except Exception as e:                       # caché corrupta: se rehace
        log.warning("GEOS-CF: caché ilegible %s: %s", k, e)
    _celdas[k] = c
    return c


def _guarda_celda(coleccion, iy, ix, c, n_tiempo):
    lim = n_tiempo - GEOSCF_KEEP_H
    for s in c["vars"].values():
        for i in [i for i in s if i < lim]:
            del s[i]
    try:
        ruta = _ruta_celda(coleccion, iy, ix)
        os.makedirs(os.path.dirname(ruta), exist_ok=True)
        tmp = ruta + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"t0": c["t0"],
                       "vars": {v: {str(i): x for i, x in s.items()}
                                for v, s in c["vars"].items()}}, f)
        os.replace(tmp, ruta)
    except Exception as e:                       # sin disco sigue en memoria
        log.warning("GEOS-CF: no se pudo guardar la caché: %s", e)


def _rellena(coleccion, variables, i0, i1, iy, ix, ej, presupuesto):
    """
    Pide lo que falta en caché de [i0, i1], del bloque MÁS RECIENTE al más
    antiguo (lo último es lo que se coteja), en bloques de GEOSCF_CHUNK_H
    horas. Si un bloque da timeout, el tamaño se reduce a la mitad hasta
    GEOSCF_CHUNK_MIN_H; dos timeouts seguidos con el mínimo, o agotar el
    presupuesto de tiempo, paran el llenado: se devuelve lo que haya y la
    próxima llamada sigue donde lo dejó. Nunca bloquea más de 'presupuesto'
    segundos más una petición.
    """
    c = _carga_celda(coleccion, iy, ix, ej["t0"])
    dims = ej["dims"]
    pedir = [v for v in variables if v in dims]
    tam = _bloque_h.get(coleccion, GEOSCF_CHUNK_H)
    # Traza NUEVA en cada llenado, con su celda. La primera versión heredaba
    # las últimas peticiones del llenado anterior, y como la traza es por
    # colección, /geoscf-debug/d29 enseñaba peticiones de Bilbao (24-nov).
    # Una lista vacía significa que todo salió de la caché.
    traza = {"celda": [iy, ix], "ventana": [i0, i1], "bloque_h": tam,
             "modo": ("variable_a_variable" if coleccion in _solo_una
                      else "una_peticion"),
             "parcial": None, "peticiones": []}
    _ultima[coleccion] = traza
    t_ini = time.time()
    seguidos, vacios, cambios, vueltas = 0, 0, False, 0
    while vueltas < 500:
        vueltas += 1
        pend = {}
        for v in pedir:
            s = c["vars"].setdefault(v, {})
            faltan = [i for i in range(i0, i1 + 1) if i not in s]
            if faltan:
                pend[v] = faltan
        if not pend:
            break
        if vueltas > 1 and time.time() - t_ini > presupuesto:
            traza["parcial"] = "presupuesto de %gs agotado" % presupuesto
            break
        fin = max(max(f) for f in pend.values())
        # el bloque empieza en el primer hueco dentro de su tramo: con la
        # caché llena, el refresco horario pide 1 h, no un bloque entero
        lo = max(i0, fin - tam + 1)
        ini = min(i for f in pend.values() for i in f if i >= lo)
        vs = [v for v, f in pend.items() if any(ini <= i <= fin for i in f)]
        try:
            datos, hubo_timeout = _pide_bloque(coleccion, vs, ini, fin,
                                               iy, ix, dims, traza)
        except Exception as e:
            traza["parcial"] = "error: %s" % e
            break
        for v, s in datos.items():
            for i in range(ini, fin + 1):
                c["vars"][v][i] = s.get(i)       # None = sin dato, consultado
            cambios = True
        if hubo_timeout:
            seguidos += 1
            if tam > GEOSCF_CHUNK_MIN_H:
                tam = max(GEOSCF_CHUNK_MIN_H, tam // 2)
                _bloque_h[coleccion] = tam
                traza["bloque_h"] = tam
                seguidos = 0
            elif seguidos >= 2:
                traza["parcial"] = ("el servidor no responde ni con bloques "
                                    "de %d h" % tam)
                break
            continue
        seguidos = 0
        if any(v not in datos for v in vs):
            vacios += 1                  # ni rechazo ni timeout: no lo trajo
            if vacios >= 3:
                traza["parcial"] = "el servidor no devuelve %s" % sorted(
                    v for v in vs if v not in datos)
                break
    if cambios:
        _guarda_celda(coleccion, iy, ix, c, ej["n_tiempo"])
    traza["segundos"] = round(time.time() - t_ini, 1)
    return c


def _cacheado(coleccion, variables, lat, lon, hours, presupuesto=None):
    """(eje, celda, {variable: {indice: valor}}) de la ventana pedida."""
    ej = eje(coleccion)
    c = celda(lat, lon, ej)
    i0, i1 = _ventana(ej, hours)
    p = GEOSCF_BUDGET_S if presupuesto is None else presupuesto
    # Presupuesto 0 = solo caché, sin red. Todo, también la lectura, va bajo
    # el cerrojo: un llenado a la vez (dos endpoints a la par no piden lo
    # mismo dos veces) y nadie recorre una celda mientras otro hilo la llena.
    if not _lock.acquire(timeout=max(1.0, p) if p > 0 else 5.0):
        _ultima.setdefault(coleccion, {})["parcial"] = "otro llenado en curso"
        return ej, c, {v: {} for v in variables}
    try:
        if p > 0:
            cel = _rellena(coleccion, variables, i0, i1, c["iy"], c["ix"],
                           ej, p)
        else:
            cel = _carga_celda(coleccion, c["iy"], c["ix"], ej["t0"])
        crudo = {v: {i: x for i, x in (cel["vars"].get(v) or {}).items()
                     if i0 <= i <= i1 and x is not None} for v in variables}
    finally:
        _lock.release()
    return ej, c, crudo


# ── series ──────────────────────────────────────────────────────────────────
def fetch_series(hours=48, lat=None, lon=None, presupuesto=None):
    """
    Serie horaria del modelo en la celda del punto, en las unidades del
    motor: {metrica: {epoch_hora: valor}}, y un dict de metadatos (celda,
    último cubo, retraso, cobertura de la ventana y si quedó a medias).
    ({}, meta) si el módulo está apagado. Puede devolver la ventana
    INCOMPLETA si el servidor va lento: la siguiente llamada la completa.
    """
    meta = {"enabled": GEOSCF_ENABLED}
    if not GEOSCF_ENABLED or lat is None or lon is None:
        return {}, meta
    ej, c, crudo = _cacheado(GEOSCF_AQC, list(AQC_VARS.values()),
                             lat, lon, hours, presupuesto)
    out = {}
    for met, var in AQC_VARS.items():
        serie = crudo.get(var) or {}
        if serie:
            nd = 3 if met in _MG_METRICS else 2
            out[met] = {_cubo(ej, i): round(a_unidades(met, x), nd)
                        for i, x in serie.items()}
    i0, i1 = _ventana(ej, hours)
    ultimo = max((max(s) for s in out.values() if s), default=None)
    meta.update({"celda": c, "ultimo_cubo": ultimo,
                 "retraso_h": (round((time.time() - ultimo) / 3600.0, 1)
                               if ultimo else None),
                 "ventana_h": i1 - i0 + 1,
                 "parcial": (_ultima.get(GEOSCF_AQC) or {}).get("parcial")})
    return out, meta


def fetch_components(hours=48, lat=None, lon=None, presupuesto=None):
    """AOD a 550 nm por componente: {componente: {epoch_hora: aod}}."""
    if not GEOSCF_ENABLED or lat is None or lon is None:
        return {}
    ej, _c, crudo = _cacheado(GEOSCF_XGC, list(XGC_VARS.values()),
                              lat, lon, hours, presupuesto)
    out = {}
    for comp, var in XGC_VARS.items():
        serie = crudo.get(var) or {}
        if serie:
            out[comp] = {_cubo(ej, i): round(x, 4) for i, x in serie.items()}
    return out


def resumen_componentes(comp, horas=24):
    """
    Media de las últimas 'horas' de cada componente, su fracción del total y
    el dominante. Es COLUMNA (toda la atmósfera), no aire a ras de suelo: dice
    qué tipo de aerosol hay, no cuánto respira el sensor.
    """
    if not comp:
        return None
    fin = max(max(s) for s in comp.values() if s)
    desde = fin - (horas - 1) * 3600
    medias = {}
    for k, s in comp.items():
        xs = [v for t, v in s.items() if t >= desde]
        if xs:
            medias[k] = sum(xs) / len(xs)
    total = sum(medias.values())
    if total <= 0:
        return {"aod_total": 0.0, "horas": horas}
    dom = max(medias, key=medias.get)
    return {"horas": horas, "hasta": fin, "aod_total": round(total, 3),
            "aod": {k: round(v, 4) for k, v in sorted(medias.items())},
            "fraccion": {k: round(v / total, 2) for k, v in sorted(medias.items())},
            "dominante": dom}


def resumen_aod(comp, horas=None, min_horas=None, umbral=None):
    """
    Resumen PUBLICABLE del AOD a 550 nm por componente.

    - Ventana de 'horas' horas que acaba en la última hora en la que los
      cinco componentes tienen dato (no "ahora": el análisis llega tarde).
    - Las medias se hacen sobre las horas COMUNES de la ventana, las mismas
      para todos, para que el reparto sume 1 sin mezclar ventanas distintas.
      Se informa de la cobertura de cada componente.
    - aod_total = suma de las medias; fractions = media / total (0..1).
    - Estados: 'unavailable' (sin horas comunes), 'partial' (menos de
      min_horas comunes), 'low_signal' (total bajo el umbral: el reparto es
      poco concluyente), 'ok'. 'flags' lleva todos los que apliquen.
    - valid_from / valid_until en epoch: inicio de la primera hora y FIN de
      la última media horaria de la ventana.

    Es COLUMNA y es MODELO: dice qué tipo de aerosol ve GEOS-CF en toda la
    atmósfera, no cuánto respira el sensor ni de dónde viene.
    """
    horas = int(horas or AOD_VENTANA_H)
    min_horas = AOD_MIN_HORAS if min_horas is None else int(min_horas)
    umbral = AOD_UMBRAL_SENAL if umbral is None else float(umbral)
    series = {}
    for k, pub in COMPONENTES_PUB.items():
        s = (comp or {}).get(k) or {}
        series[pub] = {int(t): float(v) for t, v in s.items() if v is not None}
    faltan = sorted(pub for pub, s in series.items() if not s)
    if faltan:
        return {"status": "unavailable", "flags": ["unavailable"],
                "window_hours": horas,
                "reason": "sin datos de: " + ", ".join(faltan)}
    comunes_todas = set.intersection(*(set(s) for s in series.values()))
    if not comunes_todas:
        return {"status": "unavailable", "flags": ["unavailable"],
                "window_hours": horas,
                "reason": "los componentes no tienen ninguna hora en común"}
    fin = max(comunes_todas)
    desde = fin - (horas - 1) * 3600
    ventana = [desde + i * 3600 for i in range(horas)]
    comunes = [t for t in ventana if t in comunes_todas]
    cobertura = {pub: sum(1 for t in ventana if t in s)
                 for pub, s in series.items()}
    medias = {pub: max(0.0, sum(s[t] for t in comunes) / len(comunes))
              for pub, s in series.items()}
    total = sum(medias.values())
    flags = []
    if len(comunes) < min_horas:
        flags.append("partial")
    if total < umbral:
        flags.append("low_signal")
    status = flags[0] if flags else "ok"
    out = {"status": status, "flags": flags or ["ok"],
           "window_hours": horas, "valid_from": desde,
           "valid_until": fin + 3600, "common_hours": len(comunes),
           "min_common_hours": min_horas, "coverage": cobertura,
           "aod_total": round(total, 4),
           "aod": {k: round(v, 4) for k, v in medias.items()},
           "signal_threshold": umbral}
    if total > 0:
        out["fractions"] = {k: round(v / total, 3) for k, v in medias.items()}
        out["dominant"] = max(medias, key=medias.get)
    else:
        out["fractions"] = None
        out["dominant"] = None
    return out


# ── cotejo ──────────────────────────────────────────────────────────────────
def _rangos(xs):
    orden = sorted(range(len(xs)), key=lambda i: xs[i])
    r = [0.0] * len(xs)
    i = 0
    while i < len(orden):
        j = i
        while j + 1 < len(orden) and xs[orden[j + 1]] == xs[orden[i]]:
            j += 1
        medio = (i + j) / 2.0 + 1
        for k in range(i, j + 1):
            r[orden[k]] = medio
        i = j + 1
    return r


def _spearman(a, b):
    n = len(a)
    if n < 3 or len(set(a)) < 2 or len(set(b)) < 2:
        return None
    ra, rb = _rangos(a), _rangos(b)
    ma, mb = sum(ra) / n, sum(rb) / n
    cov = sum((x - ma) * (y - mb) for x, y in zip(ra, rb))
    va = sum((x - ma) ** 2 for x in ra)
    vb = sum((y - mb) ** 2 for y in rb)
    if va <= 0 or vb <= 0:
        return None
    return cov / math.sqrt(va * vb)


def _mediana(xs):
    s = sorted(xs)
    n = len(s)
    if not n:
        return None
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2.0


def compara(modelo, otro, min_n=24, lags=(-3, -2, -1, 0, 1, 2, 3)):
    """
    Modelo frente a otra serie horaria en las horas comunes. Medianas (no
    medias: un pico de tráfico no debe decidir el sesgo), cociente de
    medianas, error absoluto mediano, rho de Spearman y un desfase
    ORIENTATIVO: el lag de ±3 h con mejor rho en niveles, sin remuestreo.
    No es un veredicto de hora: ese lo da /lag-scan contra los sensores.
    lag > 0 = la otra serie etiqueta el mismo aire 'lag' horas más tarde.
    """
    hs = sorted(set(modelo) & set(otro))
    if len(hs) < min_n:
        return None
    a = [modelo[h] for h in hs]
    b = [otro[h] for h in hs]
    ma, mb = _mediana(a), _mediana(b)
    rho = _spearman(a, b)
    rhos = {}
    for L in lags:
        d = L * 3600
        hl = [h for h in modelo if (h + d) in otro]
        if len(hl) >= min_n:
            r = _spearman([modelo[h] for h in hl], [otro[h + d] for h in hl])
            if r is not None:
                rhos[L] = r
    lag = (max(rhos, key=lambda k: (rhos[k], -abs(k))) if rhos else None)
    r3 = lambda x: None if x is None else round(x, 3)
    return {"n": len(hs),
            "mediana_modelo": r3(ma), "mediana_otro": r3(mb),
            "cociente_medianas": r3(ma / mb) if mb else None,
            "error_abs_mediano": r3(_mediana([abs(x - y)
                                              for x, y in zip(a, b)])),
            "rho": r3(rho),
            "lag_orientativo_h": lag,
            "rho_lag_orientativo": r3(rhos.get(lag)) if lag is not None else None}


def quien_se_acerca(geos, cams, oficial, min_n=24, margen=0.10,
                    nombres=("geoscf", "cams")):
    """
    En las horas en que hay las TRES series (dos candidatas y las cabinas),
    cuál queda más cerca de las cabinas por error absoluto mediano. 'empate'
    si la diferencia es menor que 'margen' (10 %): con un par de semanas de
    datos no da para más. 'nombres' etiqueta las dos candidatas; por defecto
    GEOS-CF y CAMS, y /punto-debug lo usa con CAMS en dos sitios.
    """
    hs = sorted(set(geos) & set(cams) & set(oficial))
    if len(hs) < min_n:
        return None
    eg = _mediana([abs(geos[h] - oficial[h]) for h in hs])
    ec = _mediana([abs(cams[h] - oficial[h]) for h in hs])
    if eg is None or ec is None:
        return None
    ref = max(eg, ec)
    a, b = nombres
    if ref == 0 or abs(eg - ec) / ref < margen:
        gana = "empate"
    else:
        gana = a if eg < ec else b
    return {"n": len(hs), "error_" + a: round(eg, 3),
            "error_" + b: round(ec, 3), "mas_cerca": gana}


def cotejo(geos, oficial=None, cams=None, min_n=24):
    """
    Cotejo de /geoscf-debug: GEOS-CF contra las cabinas oficiales del punto,
    contra CAMS en el MISMO punto, y cuál de los dos modelos se acerca más a
    las cabinas, métrica a métrica.
    """
    out = {"contra_oficial": {}, "contra_cams": {}, "mas_cerca_de_oficial": {}}
    for m in sorted(geos):
        if oficial and m in oficial:
            r = compara(geos[m], oficial[m], min_n=min_n)
            if r:
                out["contra_oficial"][m] = r
        if cams and m in cams:
            r = compara(geos[m], cams[m], min_n=min_n)
            if r:
                out["contra_cams"][m] = r
        if oficial and cams and m in oficial and m in cams:
            r = quien_se_acerca(geos[m], cams[m], oficial[m], min_n=min_n)
            if r:
                out["mas_cerca_de_oficial"][m] = r
    votos = [r["mas_cerca"] for r in out["mas_cerca_de_oficial"].values()]
    if votos:
        out["resumen"] = {k: votos.count(k)
                          for k in ("geoscf", "cams", "empate") if k in votos}
    return out


# ── diagnóstico ─────────────────────────────────────────────────────────────
def diagnose(lat, lon, hours=48):
    """Para /geoscf-debug: eje, celda, series y componentes en el punto."""
    out = {"enabled": GEOSCF_ENABLED, "base": GEOSCF_BASE,
           "stream": GEOSCF_STREAM, "hour_offset": GEOSCF_HOUR_OFFSET,
           "condiciones_ref": {"t_k": GEOSCF_T_REF_K,
                               "p_pa": GEOSCF_P_REF_PA}}
    if not GEOSCF_ENABLED:
        out["nota"] = "apagado (GEOSCF_ENABLED=0)"
        return out
    try:
        ej = eje(GEOSCF_AQC)
        out["eje"] = {"t0_utc": _iso(ej["t0"]),
                      "ultimo_utc": _iso(ej["t0"] + (ej["n_tiempo"] - 1)
                                         * ej["paso_s"]),
                      "n_tiempo": ej["n_tiempo"],
                      "n_tiempo_info": ej.get("n_tiempo_info"),
                      "origen_t0": ej["origen_t0"],
                      "error_info": ej.get("error_info"),
                      "dims_aqc": {v: [d for d, _n in ej["dims"][v]]
                                   for v in AQC_VARS.values()
                                   if v in ej["dims"]}}
    except Exception as e:
        out["error_eje"] = str(e)
        return out
    out["llenado"] = {"bloque_h": GEOSCF_CHUNK_H,
                      "bloque_min_h": GEOSCF_CHUNK_MIN_H,
                      "presupuesto_s": GEOSCF_BUDGET_S,
                      "timeout_s": GEOSCF_HTTP_TIMEOUT}
    try:
        series, meta = fetch_series(hours, lat=lat, lon=lon)
        out["celda"] = meta.get("celda")
        out["retraso_h"] = meta.get("retraso_h")
        out["ventana_h"] = meta.get("ventana_h")
        out["series_horas"] = {m: len(s) for m, s in sorted(series.items())}
        if meta.get("parcial"):
            out["parcial"] = meta["parcial"]
            out["nota"] = ("ventana incompleta: vuelve a llamar y seguirá "
                           "donde lo dejó (lo ya bajado queda en caché)")
        out["ultimo"] = {m: {"utc": _iso(max(s)), "valor": s[max(s)]}
                         for m, s in sorted(series.items()) if s}
        faltan = [m for m in AQC_VARS if m not in series]
        if faltan:
            out["sin_datos"] = faltan
    except Exception as e:
        out["error_series"] = str(e)
    try:
        # el resumen es de 24 h: no hace falta llenar la semana entera
        comp = fetch_components(min(hours, 72), lat=lat, lon=lon)
        out["componentes_24h"] = resumen_componentes(comp)
        if out["componentes_24h"] and out["componentes_24h"].get("hasta"):
            out["componentes_24h"]["hasta"] = _iso(
                out["componentes_24h"]["hasta"])
    except Exception as e:
        out["error_componentes"] = str(e)
    # Lo que el módulo ha APRENDIDO del servidor es estado, no traza: el
    # bloque reducido tras un timeout y las colecciones que se piden de una
    # en una. Se publica después de llenar, que es cuando puede cambiar.
    out["llenado"]["bloque_vigente_h"] = dict(_bloque_h) or None
    out["llenado"]["variable_a_variable"] = sorted(_solo_una) or None
    # y la traza del último llenado de cada colección: tiempos, timeouts y
    # dónde se quedó (lista vacía = todo salió de la caché)
    out["peticiones"] = {c: dict(t) for c, t in _ultima.items()} or None
    return out


def _iso(t):
    if t is None:
        return None
    return datetime.datetime.fromtimestamp(
        t, tz=datetime.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")