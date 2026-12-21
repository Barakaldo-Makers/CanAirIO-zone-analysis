#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# CanAirIO-zone-analysis — sonda del polvo de CAMS en Open-Meteo
# Copyright (C) 2026 Barakaldo Makers
#
# =====================================================================
#  SOLO LECTURA. No instala, no escribe en el proyecto, no toca Docker.
#  Antes de enseñar el polvo cerca del suelo fuera de Europa hay que ver
#  si Open-Meteo lo devuelve de verdad. Para cada lugar y cada dominio
#  (auto, cams_europe, cams_global) pide 'dust' y AOD como lo hace
#  ai-bridge y cuenta: HTTP, celda devuelta, unidad, horas, nulos, última
#  hora con dato que no es futura y su valor. La respuesta no dice qué
#  dominio usa 'auto': se deduce comparando su celda con las otras dos.
#
#  Uso:  bash sonda-polvo-cams.sh            (Albacete, Cali y Calgary)
#        bash sonda-polvo-cams.sh 43.30 -2.99   (un punto cualquiera)
# =====================================================================
set -uo pipefail
URL="${OPEN_METEO_AQ_URL:-https://air-quality-api.open-meteo.com/v1/air-quality}"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT

if [ $# -ge 2 ]; then
  LUGARES=("punto $1 $2")
else
  LUGARES=("Albacete 38.9943 -1.8585" "Cali 3.4516 -76.5320" "Calgary 51.0447 -114.0719")
fi

for L in "${LUGARES[@]}"; do
  read -r NOMBRE LAT LON <<<"$L"
  for DOM in auto cams_europe cams_global; do
    F="$TMP/${NOMBRE}_${DOM}.json"
    COD=$(curl -sS -o "$F" -w '%{http_code}' --max-time 60 -G "$URL" \
          --data-urlencode "latitude=$LAT" --data-urlencode "longitude=$LON" \
          --data-urlencode "hourly=dust,aerosol_optical_depth" \
          --data-urlencode "past_days=2" --data-urlencode "forecast_days=1" \
          --data-urlencode "timezone=UTC" --data-urlencode "domains=$DOM" \
          2>"$TMP/err" || true)
    echo "$COD" > "$F.http"
  done
done

python3 - "$TMP" "${LUGARES[@]}" <<'PY'
import json, os, sys, time
tmp, lugares = sys.argv[1], sys.argv[2:]
ahora = time.strftime("%Y-%m-%dT%H:00", time.gmtime())
print("ahora (UTC):", ahora)
for l in lugares:
    nombre, lat, lon = l.rsplit(" ", 2)
    print(f"\n== {nombre} ({lat}, {lon}) ==")
    celdas = {}
    for dom in ("auto", "cams_europe", "cams_global"):
        f = os.path.join(tmp, f"{nombre}_{dom}.json")
        try:
            http = open(f + ".http").read().strip()
            d = json.load(open(f))
        except Exception as e:
            print(f"  {dom:12s} sin respuesta legible ({e})")
            continue
        if d.get("error"):
            print(f"  {dom:12s} HTTP {http}  error: {d.get('reason')}")
            continue
        h, u = d.get("hourly") or {}, d.get("hourly_units") or {}
        celdas[dom] = (d.get("latitude"), d.get("longitude"))
        t = h.get("time") or []
        for var in ("dust", "aerosol_optical_depth"):
            if var not in h:
                print(f"  {dom:12s} {var:22s} AUSENTE en la respuesta")
                continue
            v = h[var]
            con = [(ti, x) for ti, x in zip(t, v) if x is not None]
            pas = [(ti, x) for ti, x in con if ti <= ahora]
            ult = f"{pas[-1][0]}Z = {pas[-1][1]}" if pas else "ninguna"
            print(f"  {dom:12s} {var:22s} HTTP {http} celda {celdas[dom]} "
                  f"unidad '{u.get(var)}' | {len(v)} h, {len(v) - len(con)} nulos"
                  f" | última no futura: {ult}")
    a = celdas.get("auto")
    if a:
        iguales = [k for k in ("cams_europe", "cams_global") if celdas.get(k) == a]
        print("  'auto' usa la celda de:", ", ".join(iguales) or "ninguna de las dos (no concluyente)")
PY