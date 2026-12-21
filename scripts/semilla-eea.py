#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# CanAirIO-zone-analysis — herramienta
# Copyright (C) 2026 Barakaldo Makers
"""
Semilla de la lista de estaciones de la EEA, para cuando el AQViewer no
responde (17-dic-2026: 503 continuo) y no hay copia en la caché.

Lee el stations.rds que mantienen los autores del paquete de R EEAaq
(https://github.com/PaoloMaranzano/EEAaq_R, Support_files/stations.rds:
una fila por sampling point de la red de la EEA, con las mismas columnas
que la descarga del AQViewer) y escribe spos_compacto_v3.csv con el propio
parser de eea.py. Ese fichero se copia a la caché de la EEA del servidor
(./cache/eea/ con el volumen de docker-compose). eea.py lo usará tal cual
y, cuando el AQViewer vuelva, lo sustituirá por la lista oficial.

    pip install rdata
    curl -LO https://github.com/PaoloMaranzano/EEAaq_R/raw/refs/heads/main/Support_files/stations.rds
    python3 scripts/semilla-eea.py stations.rds spos_compacto_v3.csv

OJO: leer el .rds con rdata necesita unos 2,5 GB de RAM y un minuto largo.
Hazlo en un PC, no en el servidor (ai-bridge tiene 512 MB).
"""
import csv
import os
import sys
import tempfile
import warnings

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "ai-bridge"))


def main(rds, salida):
    warnings.simplefilter("ignore")
    import rdata                      # solo hace falta aquí, no en el servidor
    import pandas as pd
    os.environ.setdefault("EEA_CACHE_DIR", tempfile.mkdtemp(prefix="eea-semilla-"))
    import eea

    df = rdata.read_rds(rds)
    with tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False,
                                     newline="", encoding="utf-8") as f:
        ruta = f.name
        w = csv.writer(f)
        cols = list(df.columns)
        w.writerow(cols)
        for fila in df.itertuples(index=False):
            w.writerow(["" if pd.isna(v) else v for v in fila])
    del df
    try:
        spos = eea._parsea_metadatos(ruta)
    finally:
        os.remove(ruta)
    if not spos:
        sys.exit("0 sampling points tras filtrar: ¿han cambiado las columnas?")
    eea._escribe_compacto(salida, spos)
    paises = sorted({s["pais"] for s in spos})
    print(f"{salida}: {len(spos)} sampling points de "
          f"{len({s['metrica'] for s in spos})} métricas en {len(paises)} países")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2])
