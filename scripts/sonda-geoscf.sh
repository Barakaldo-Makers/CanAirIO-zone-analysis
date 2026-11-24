#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# CanAirIO-zone-analysis — sonda del servidor OPeNDAP de GEOS-CF (NASA)
# Copyright (C) 2026 Barakaldo Makers
#
# =====================================================================
#  SOLO LECTURA. No instala, no escribe en el proyecto, no toca Docker.
#  Comprueba, con curl y python3 de la biblioteca estandar, las cuatro
#  cosas de las que depende geoscf.py:
#    1. la pagina de informacion trae el eje de tiempo y la rejilla
#    2. el .dds dice las dimensiones de cada variable (aqc 4-D, xgc 3-D)
#    3. el servidor acepta varias variables en una sola peticion
#    4. la coleccion de componentes responde en 3-D
#
#  Uso:  bash sonda-geoscf.sh [lat] [lon]     (por defecto Barakaldo)
# =====================================================================
set -uo pipefail
LAT="${1:-43.297}"
LON="${2:--2.987}"
BASE="${GEOSCF_BASE:-https://opendap.nccs.nasa.gov/dods/gmao/geos-cf/v2}/${GEOSCF_STREAM:-ana}"
AQC="$BASE/${GEOSCF_AQC:-aqc_tavg_1hr_glo_L1440x721_slv}"
XGC="$BASE/${GEOSCF_XGC:-xgc_tavg_1hr_glo_L1440x721_slv}"
UA="CanAirIO-zone-analysis/1.6 (+https://github.com/Barakaldo-Makers)"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
pide() { curl -sg -A "$UA" --max-time 60 "$1"; }

read -r IY IX < <(python3 -c "
import sys
lat, lon = float(sys.argv[1]), float(sys.argv[2])
iy = max(0, min(720, round((lat + 90) / 0.25)))
ix = round((lon + 180) / 0.25) % 1440
print(iy, ix)" "$LAT" "$LON")
echo "Punto $LAT, $LON -> celda [$IY][$IX]"

echo
echo "== 1. Pagina de informacion (eje de tiempo y rejilla) =="
pide "$AQC" > "$TMP/info.html"
python3 - "$TMP/info.html" <<'PY'
import re, sys
t = re.sub(r"<[^>]+>", " ", open(sys.argv[1], encoding="utf-8",
                                 errors="replace").read())
t = re.sub(r"\s+", " ", t.replace("&deg;", "°").replace("&nbsp;", " "))
ok = True
for eje in ("Longitude", "Latitude", "Time"):
    m = re.search(eje + r":\s*(.{0,90}?points)", t)
    print("   %-10s %s" % (eje, m.group(1) if m else "NO ESTA"))
    ok &= bool(m)
print("   VEREDICTO: " + ("se lee" if ok else
      "NO se lee: geoscf.py tirara de GEOSCF_T0 (avisa en /geoscf-debug)"))
PY

echo
echo "== 2. Dimensiones (.dds) =="
pide "$AQC.dds" > "$TMP/aqc.dds"
pide "$XGC.dds" > "$TMP/xgc.dds"
grep -m1 -E "Float32 pm25_rh35\[" "$TMP/aqc.dds" | sed 's/^ */   aqc: /' \
  || echo "   aqc: pm25_rh35 NO ESTA en el .dds"
grep -m1 -E "Float32 aod550_dust\[" "$TMP/xgc.dds" | sed 's/^ */   xgc: /' \
  || echo "   xgc: aod550_dust NO ESTA en el .dds"
N=$(grep -m1 -oE "time = [0-9]+" "$TMP/aqc.dds" | grep -oE "[0-9]+")
if [ -z "${N:-}" ]; then
  echo "   sin eje de tiempo en el .dds: no se puede seguir"; exit 1
fi
A=$((N - 3)); B=$((N - 1))
echo "   horas en el eje: $N  (se piden las tres ultimas: $A..$B)"

echo
echo "== 3. Varias variables en una peticion (aqc, 4-D) =="
pide "$AQC.ascii?pm25_rh35[$A:$B][0][$IY][$IX],no2[$A:$B][0][$IY][$IX]" \
  > "$TMP/multi.txt"
grep -v '^ *$' "$TMP/multi.txt" | head -5 | sed 's/^/   /'
VARS=$(grep -oE '^(pm25_rh35|no2), \[' "$TMP/multi.txt" | cut -d, -f1 | tr '\n' ' ')
echo "   variables devueltas: ${VARS:-ninguna}"
case "$VARS" in
  *pm25_rh35*no2*|*no2*pm25_rh35*)
    echo "   VEREDICTO: acepta varias por peticion (una sola peticion por ciclo)" ;;
  *) echo "   VEREDICTO: no las devuelve todas; geoscf.py lo detecta, pide de"
     echo "              una en una y lo recuerda (lo veras en /geoscf-debug)" ;;
esac

echo
echo "== 4. Componentes (xgc, 3-D) =="
pide "$XGC.ascii?aod550_dust[$A:$B][$IY][$IX]" \
  | sed 's/^/   /' | grep -v '^ *$' | head -6

echo
echo "== 5. Cuanto tarda segun las horas pedidas (pm25_rh35) =="
# El primer despliegue pidio 168 h x 6 variables de golpe y agoto los 60 s
# de timeout. Esto mide si el coste crece con las horas, para ajustar
# GEOSCF_CHUNK_H (por defecto 24) sin tocar codigo.
for H in 6 24 72; do
  A=$((N - H)); B=$((N - 1))
  R=$(curl -sg -A "$UA" --max-time 120 -o "$TMP/t.txt" \
       -w '%{http_code} %{time_total}' \
       "$AQC.ascii?pm25_rh35[$A:$B][0][$IY][$IX]" 2>/dev/null || true)
  L=$(grep -cE '^\[[0-9]+\]' "$TMP/t.txt" 2>/dev/null || echo 0)
  printf '   %3d h: HTTP %s  %ss  (%s horas recibidas)\n' "$H" \
    "${R%% *}" "${R##* }" "$L"
done

echo
echo "Si 2 o 4 fallan, pasame la salida antes de desplegar. El 3 solo decide"
echo "cuantas peticiones hace el modulo, no si funciona. Con el 5 se ajusta"
echo "GEOSCF_CHUNK_H: que un bloque tarde bastante menos de 60 s."
