# Arquitectura del motor de análisis

**CanAirIO-zone-analysis** · septiembre de 2026

> Documento en español. El README está en
> [inglés](../README.md) y [español](../README.es.md).
>
> Describe el despliegue de referencia de Barakaldo Makers (Debian 12, CPU sin
> AVX, 8 GB de RAM). Las rutas concretas son ejemplos: en el repositorio todo
> se configura por variables de entorno.

---

## 1. Visión general en una frase

Un sincronizador replica cada media hora los datos de la red mundial CanAirIO a un
InfluxDB local; un servicio de análisis los procesa con estadística rigurosa,
los valida contra referencias externas y publica los resultados en una web
estática de GitHub Pages y en avisos de Telegram.

---

## 2. Mapa de directorios

```
<repo>/                    ← stack Docker principal
├── docker-compose.yml           ← define influxdb, grafana, telegraf, ai-bridge
├── .env                         ← credenciales (NO subir a git)
├── ai-bridge/                   ← código del servicio de análisis
│   ├── app.py                   ← TODO el motor de análisis (~2.600 líneas)
│   ├── euskadi.py               ← red oficial vasca, selección automática
│   ├── openaq.py                ← referencia oficial GLOBAL (OpenAQ v3)
│   ├── eea.py                   ← referencia oficial EUROPEA (Agencia Europea de Medio Ambiente)
│   ├── geoscf.py                ← segundo MODELO: NASA GEOS-CF v2 (OPeNDAP en texto plano)
│   ├── acustica.py              ← indicadores acústicos (Lden, Ld/Le/Ln, L90)
│   ├── narrador.py              ← redacción vía API remota, con verificador de cifras
│   ├── publisher.py             ← exporta JSON y hace git push
│   ├── requirements.txt
│   └── Dockerfile
├── telegraf/telegraf.conf
└── grafana/provisioning/

<sincronizador>/                 ← replicación desde CanAirIO (compose aparte)
├── docker-compose.yml           ← GEO3_PREFIXES="" → importa TODO el mundo
├── sync.py                      ← sincronizador incremental
└── Dockerfile

<SITE_DIR>/             ← repo git de la web (montado como /site)
├── index.html                   ← la web completa (mapa, tarjetas, tabla)
├── data/state.json              ← estado actual por zona  (lo genera el ai-bridge)
├── data/history.json            ← histórico para gráficas
├── data/sensors.json            ← listado de todos los sensores
└── .gitconfig                   ← identidad git del contenedor
```

**Firmware** (proyectos PlatformIO, fuera del servidor):
- Nodo de gases NH3/NO2/O3 + SHT31 → XIAO ESP32-S3
- Módulo de ruido (`main.cpp`, `DSP_Engine.*`, `I2C_Comm.*`) → LOLIN C3 Mini

---

## 3. Contenedores

| Contenedor | Estado | Función |
|---|---|---|
| `influxdb` | activo | Base de datos de series temporales (v1.12) |
| `ai-bridge` | activo | Análisis, publicación web, Telegram |
| `canairio-sync` | externo | Replica CanAirIO → InfluxDB local. No forma parte de este repositorio |
| `grafana` | activo | Visualización interna |
| `telegraf` | externo | Ingesta directa de sensores locales, si la usas |

`influxdb`, `grafana` y `ai-bridge` son los que define el `docker-compose.yml`
de este repositorio. El resto pertenece al despliegue completo original.

---

## 4. Bases de datos InfluxDB

| Base | Measurement | Contenido |
|---|---|---|
| `canairio` | `fixed_stations_01` | Datos crudos replicados de CanAirIO (~26M+ puntos) |
| `canairio` | `_sync_state` | Checkpoint de progreso del sincronizador |
| `analysis` | `zone_analysis` | Histórico de cada análisis (estado, AQI, meteo, confianza). Textos de la zona en español y, desde la 1.11.0, en inglés (`alerts_txt_en`, `trend_txt_en`, `prediction_txt_en`) |
| `analysis` | `pm_factor_history` | Deriva semanal del factor de corrección PM. Tags `geo3`, `basis` (CAMS o proveedor oficial), `mac` (`zona` o la del sensor) |
| `analysis` | `ref_history` | Referencia oficial horaria. Tags `geo3`, `provider`; `mac` solo en la serie de un sensor (1.9.0). La de la zona va sin `mac` |
| `analysis` | `esod_history` | Valor horario por zona/sensor, métrica y hora del día. Lo lee el detector ESOD |
| `air_quality` | (telegraf) | Sensores locales — **no tocar** |

**Tags** de `fixed_stations_01`: `geo3` (prefijo geohash de 3 chars), `mac`, `rev`.
**Fields clave**: `pm25`, `pm10`, `pm1`, `no2`, `o3`, `nh3`, `co`, `co2`, `db`,
`tmp`, `hum`, `prs`, `geo` (geohash fino de 7 chars), `name_1` (nombre del sensor).

> Ojo: `name` es palabra reservada en InfluxQL → siempre usar alias (`AS sname`).

---

## 5. Flujo de datos completo

```
┌─────────────────────────────┐
│  InfluxDB remoto CanAirIO   │  influxdb.canair.io:8086
└──────────────┬──────────────┘
               │ sync.py — a las :00 y :30 (SYNC_MINUTES), incremental con
               │ 5 min de solape, SIN filtro geográfico
               ▼
┌─────────────────────────────┐
│  InfluxDB local "canairio"  │
└──────────────┬──────────────┘
               │ app.py — a las :05 y :35 (ANALYSIS_MINUTES), 5 min
               │ después de cada importación
               ▼
   ┌───────────────────────────────────────────┐
   │  PIPELINE DE ANÁLISIS (ver sección 6)     │
   └────┬─────────────┬──────────────┬─────────┘
        ▼             ▼              ▼
  InfluxDB      Telegram        GitHub Pages
  "analysis"    (avisos)        (web pública)
```

---

## 6. Pipeline de análisis — paso a paso

Todo ocurre en `app.py`. Orden de ejecución dentro de `zone_statistics()` y
`analyze_zone_full()`:

| # | Función | Qué hace |
|---|---|---|
| 1 | `all_zones_tiered()` | Clasifica TODAS las zonas del mundo en 4 tiers según antigüedad del último dato |
| 2 | `fetch_zone_series()` | Media horaria **por sensor** (`GROUP BY mac`), excluye al que lee 0 exacto en toda la ventana (no lleva ese sensor) y combina con **mediana**. Descarta horas congeladas (`stddev = 0`) |
| 3 | `clean_series()` | Rango físico por métrica + outliers MAD + interpolación de huecos ≤2 h. Lo que se cae entero queda en `discarded_metrics` con el motivo |
| 4 | `convert_gases()` | ppm → µg/m³ usando la T y P reales de la estación |
| 5 | `analyze_series()` | Mann-Kendall, Theil-Sen, IC 95 %; `correlations()` para Spearman entre métricas |
| 6 | `fetch_weather()` | Open-Meteo: temperatura, humedad, viento, **weathercode**, nubosidad, visibilidad, UV |
| 7 | `fetch_reference()` | CAMS/Copernicus (cobertura global), pedido en `_punto_ref()`: el centroide de los sensores desde la 1.6.0 |
| 8 | `zone_sensor_center()` | Posición real de los sensores (la celda geo3 mide 156 km). Con `mac`, la de ESE sensor |
| 8b | `fetch_official_any()` | Cadena de referencia oficial: red vasca (por cercanía + cobertura de métricas) → OpenAQ global → EEA (Europa; respaldo de la red local) → nada. Desde la 1.8.2: la red vasca aparta 24 h las estaciones que no miden nada nuestro (Munoa); OpenAQ descarta estaciones sin datos en 7 días y espera en los 429; la EEA usa su lista de estaciones en caché (volumen `./cache/eea`) aunque haya caducado si el AQViewer no responde, y se puede sembrar con `scripts/semilla-eea.py` |
| 9 | `build_confidence()` + `merge_confidence()` | Etiqueta por métrica tomando el **mejor veredicto** (no el mejor rho); empate a favor de la cabina oficial |
| 10 | `pm_corrections()` / `apply_malm_correction()` | Corrección PM. Jerarquía: cabina oficial > Malm (humedad) > nada. CAMS nunca se aplica. Publica `applied_*` con una sola cifra |
| 11 | `cross_sensor_validation()` | Cada sensor vs la mediana de sus vecinos a `<= CROSS_MAX_KM`. Posiciones: una consulta `last("geo")` de 48 h agrupada por `mac` por validación (1.8.0), sin filtrar por zona |
| 12 | `pollution_rose()` | Concentración media por sector de viento (8 sectores + calma): la nota de texto |
| 12b | `rosas_publicables()` | Rosas de la web: % de horas por sector (16) apilado por categoría del ICA o por Beaufort, 7 y 30 días. Ver «Rosas de la web» |
| 13 | `compute_caqi()` | Índice europeo CAQI |
| 14 | `detect_episodes()` | Períodos sostenidos sobre umbral. Solo contaminantes y ruido (`EPISODE_METRICS`): la humedad a 80 % es tiempo normal, no un episodio |
| 15 | `hourly_profile()` / `env_correlations()` | Perfil por hora del día; correlación con lluvia y presión |
| 16 | `detect_alerts()` | Alertas con persistencia e histéresis; excluye `no_fiable`. Una alerta que sigue solo por histéresis lleva `hysteresis: true` y `exit_below`, y su mensaje lo dice (1.10.3) |
| 17 | `rules_summary()` | Informe con motor de reglas determinista (**sin LLM**) |
| 18 | `store_analysis()` | Guarda el resultado en la BD `analysis` |
| 19 | `maybe_alert_critical()` | Aviso a Telegram si entra/sale de crítico |
| 20 | `publish_site()` | Genera los 3 JSON y llama a `publisher.git_publish()` |

### Quién escribe (1.9.0)

Calcular y escribir están separados. `zone_statistics()` calcula siempre
igual, pero sus escrituras pasan por `_persistir()`:

| Escritura | Dentro del ciclo | Fuera del ciclo |
|---|---|---|
| `esod_history`, `ref_history`, `pm_factor_history` (×2) | se escriben | se omiten |
| estado de alertas (`_last_alerts`) | se actualiza | se lee, no se toca |

- **Qué cuenta como ciclo.** Lo marca `_contexto_ciclo()`: el ciclo
  programado y `/run-cycle`.
- **Qué no cuenta.** Los endpoints de consulta y `/publish` a mano calculan
  igual, pero no escriben.
- **Solo lo que cambia.** `_sin_repetidos()` / `_recuerda_escritos()`
  comparan cada punto de `esod_history` y `ref_history` con lo ya escrito.
  La memoria guarda la ventana más larga más un día (3 días por defecto),
  con un tope de 50.000 entradas, y se pierde al reiniciar.
- **Reutilización.** Dentro del ciclo, `analyze_zone_full()` guarda una
  copia de la estadística de cada zona (clave zona/sensor/ventana).
  `publish_site()` la reutiliza si coincide la ventana.

### Estratificación por tiers (análisis global)

| Tier | Último dato | Frecuencia | Análisis |
|---|---|---|---|
| 1 — activa | < 2 h (`TIER1_HOURS`) | cada ciclo | completo |
| 2 — reciente | < 24 h (`TIER2_HOURS`) | cada 2 ciclos | completo |
| 3 — dormida | < 7 días (`TIER3_HOURS`) | cada 6 ciclos | sin meteo ni rosa |
| 4 — histórica | > 7 días | una vez al día | solo estadística |

---

## 7. Fuentes externas (todas gratuitas; solo OpenAQ pide API key)

| Fuente | URL | Para qué |
|---|---|---|
| CanAirIO | `influxdb.canair.io:8086` | Datos crudos de sensores |
| Open-Meteo Forecast | `api.open-meteo.com/v1/forecast` | Meteo actual y previsión |
| Open-Meteo Historical Forecast | `historical-forecast-api.open-meteo.com` | Viento pasado (rosas; más de 7 días por `start_date`/`end_date`) |
| Open-Meteo Air Quality | `air-quality-api.open-meteo.com` | Referencia CAMS/Copernicus |
| NASA GEOS-CF v2 | `opendap.nccs.nasa.gov/dods/gmao/geos-cf/v2` | Segundo modelo, solo lectura: validado y descartado como referencia ([`VALIDACION.md`, caso 11](VALIDACION.md#11-un-segundo-modelo-para-medir-la-incertidumbre-de-cams)). Recortes `.ascii` de un punto; sin clave |
| Open Data Euskadi | `opendata.euskadi.eus/.../calidad_aire_2026/…` | Red vasca: 62 estaciones. `estaciones.csv` (coordenadas) + `url.txt` (URLs reales) + `datos_horarios/*.csv` |
| OpenAQ v3 | `api.openaq.org/v3` | Estaciones oficiales de ~100 países. Requiere API key gratuita (`OPENAQ_API_KEY`) |

> El CSV de Euskadi **exige cabecera User-Agent de navegador**; sin ella el
> servidor rechaza la petición. Formato: separador `;`, decimal con coma,
> hora 01:00–24:00 GMT (24:00 = medianoche).

---

## 8. Endpoints del ai-bridge (puerto 5000)

```
/health                          estado del servicio
/zones                           zonas activas
/zones/all                       TODAS las zonas con su tier
/stats/<geo3>                    estadística bruta
/weather/<geo3>                  meteo actual + previsión
/analysis/<geo3>?hours=48        análisis completo de una zona
/analysis/all                    análisis de todas las zonas
/analysis-sensor/<geo3>/<mac>    análisis de UN sensor
/analysis-sensors/<geo3>         análisis individual de todos los sensores
/zone-sensors/<geo3>             lista de sensores de una zona
/sensors                         listado global de sensores
/cross-validation/<geo3>         consenso entre sensores (503 si no se pueden leer las posiciones)
/pollution-rose/<geo3>           rosa de contaminación (media por sector)
/rosas/<geo3>[?fresco=1]         rosas de la web (frecuencias, ICA / Beaufort)
/compare/<geo3>                  cotejo vs CAMS
/compare-official/<geo3>         cotejo vs estaciones oficiales
/euskadi-debug[/<geo3>]          índice de la red vasca, selección y cobertura
/openaq-debug[/<geo3>]           estaciones OpenAQ del radio y métricas
/official-sources[?max_tier=N]   qué referencia oficial usa cada zona activa
/eea-debug[/<geo3>]              referencia EEA y cotejo cabina a cabina
/lag-scan[/<geo3>]               qué fuente tiene la hora buena (sensores como árbitro)
/geoscf-debug[/<geo3>]           GEOS-CF (NASA) contra cabinas y contra CAMS en el mismo punto
/aerosoles-debug[/<geo3>]        bloque de aerosoles publicado, caché y polvo CAMS (?refrescar=1)
/punto-debug[/<geo3>]            CAMS/meteo/viento en el centro de celda vs en los sensores

> Las estadísticas por métrica se publican como **`statistics`**, no `metrics`
> (`result["statistics"] = zs["metrics"]`). Confundirlas hace que un verificador
> informe «0 métricas analizadas» con el análisis correcto.
/run-cycle                       fuerza un ciclo completo ahora                  (*)
/publish                         fuerza la publicación web                       (*)
/telegram/test                   prueba de envío                                 (*)
/summary/daily                   fuerza el resumen diario                        (*)

(*) Con ADMIN_TOKEN en .env piden la cabecera X-Admin-Token; sin él siguen
    abiertas, como antes de la 1.10.2, y el arranque lo avisa en el log.
    Desde la 1.10.4 también los diagnósticos que llaman a fuentes externas o
    leen mucho: /geoscf-debug, /eea-debug, /openaq-debug, /euskadi-debug,
    /punto-debug, /lag-scan y /official-sources.
    /aerosoles-debug?refrescar=1 exige el token siempre: sin ADMIN_TOKEN está
    desactivado. El puerto 5000 no tiene más autenticación que esta.
    ?hours= se acota en todas las rutas a [1, API_MAX_HOURS] (720 h).
```

### Métricas de ejecución (1.8.0)

Cada ciclo programado, ciclo manual (`/run-cycle`), publicación manual
(`/publish`) y resumen diario deja **una** línea en el log:

```
[métricas] ciclo 42: 312.4 s | influx 280.1 s, 1234 consultas (posicion 4,
series_sensor 20, ...), 310 clientes, 85 escrituras (410 puntos) | externos
12.3 s, 40 peticiones | git 4.1 s | json 0.2 s | resto 15.7 s | validaciones
cruzadas 4 (3.2 s) | zonas 200.0 s | publicacion 110.0 s | incidencias: ... |
ciclos omitidos desde el arranque 0
```

- Los contadores son locales al hilo: una petición manual no se mezcla con
  el ciclo que corre a la vez, y los endpoints de consulta no cuentan.
- `zonas`, `publicacion` y `validaciones` se solapan con `influx`/`externos`
  (son fases del ciclo, no partes disjuntas del total).
- Incidencias: `sin_posicion`, `geohash_invalido`, `validacion_no_disponible`,
  `validacion_error`, `ultimas_lecturas_fallidas`.
- Para el antes/después: `docker logs --since 6h ai-bridge 2>&1 | grep "\[métricas\]"`.
- Desde la 1.9.0, las escrituras se desglosan como
  `85 escrituras (410 puntos, 9200 sin cambios; 12 fuera del ciclo)`.
  - `sin cambios`: puntos idénticos a los ya escritos, que no se envían.
  - `fuera del ciclo`: escrituras omitidas porque no había ciclo, por
    ejemplo en `/publish`.
- La línea acaba con `estadísticas de zona reutilizadas al publicar N`.

---

## 9. Publicación web

`publisher.py` escribe tres JSON en `/site/data/` y hace commit + push:

- **`state.json`** — estado por zona, con el bloque `sensors[]` de cada una
  (métricas dinámicas, confianza, consenso, corrección Malm), CAQI, episodios,
  meteo y correlaciones ambientales.
- **`history.json`** — serie histórica para las gráficas: un punto por zona y
  hora (`geo3`, `t`, `aqi`, `pm25`, `noise_db`, `status`). Si hay referencia
  oficial de PM2.5 en esa zona y hora (medida `ref_history`, la serie de la
  zona: sin tag `mac`), además
  `ref_pm25` (µg/m³, media horaria), `ref_source` (proveedor) y `ref_n`
  (cuántos proveedores tenían dato; si hay más de uno manda el orden de la
  cadena: red vasca → OpenAQ → EEA). El cruce es por zona y hora UTC
  (`_hora_utc()`), no por el texto de la fecha.
  Desde la 1.10.5, `cams_pm25`: el PM2.5 que estima el modelo CAMS en esa
  zona y hora (`_cams_para_historial()`). Se pide al publicar con
  `fetch_reference()` en el punto del análisis, con la ventana del
  histórico y la caché de `SATCOMP_CACHE_TTL` (una petición por zona y hora
  como mucho), con un tope de `CAMS_HISTORIAL_BUDGET_S` (60 s). No se guarda
  en la BD y no se mezcla con `ref_pm25`. El log lo resume en la línea
  `[cams_historial]`.
- **`sensors.json`** — todos los sensores con posición (lat/lon del geohash fino),
  últimas lecturas, flags de fuera de rango y timestamp real por sensor.

Antes de cada push hace `git pull --no-rebase -X ours origin main` para
reconciliar automáticamente y evitar el rechazo *"fetch first"*.

La web (`index.html`) se sirve desde GitHub Pages:
**https://barakaldo-makers.github.io/CanAirIO-analysis/**

Contiene: mapa Leaflet con un marcador por sensor y flujo de viento animado,
tarjetas por zona expandibles con el análisis de cada sensor, gráficas de
evolución y tabla global de sensores con búsqueda y orden.

**La referencia oficial en el visor.**
- La gráfica de PM2.5 dibuja `ref_pm25` con una línea discontinua; el tooltip
  da el proveedor de cada hora.
- Debajo, una nota da la cobertura y, en las horas con los dos datos, la
  mediana de nodo/oficial y la correlación de Spearman de los 30 días.
- Si un pico aplasta la escala, el eje se corta en 1,5 × p99 y la nota lo
  avisa.
- El modelo CAMS (`cams_pm25`, 1.10.5) va en otra línea, gris y punteada.
  En las zonas sin estación oficial se ve de entrada y la nota da la mediana
  de nodo/CAMS y la Spearman. En las zonas con estación sale oculta (se
  activa en la leyenda).
- El CSV del histórico de zona (`dlCsv`) lleva las columnas `t, geo3, aqi,
  pm25, noise_db, status, ref_pm25, ref_source, ref_n, cams_pm25`.

### Rosas de la web (1.7.0)

Las rosas de frecuencia de las plataformas de redes de calidad del aire
(openair, Carslaw y Ropkins 2012: `pollutionRose` y `windRose`), dibujadas en
SVG por `index.html` sin librerías nuevas: en la tarjeta de cada zona y sobre
el mapa, con un control para elegir PM2.5 / PM10 / Viento y 7 / 30 días. En el
mapa, cada rosa se refiere a `rosas.punto` (el centroide de los sensores
redondeado a 0,05°, donde se toma el viento), pero se dibuja en el hueco libre
más cercano con una línea punteada hasta ese punto, para no tapar los sensores
(`colocaRosa()`: 12 rumbos × varias distancias, penalizando tapar sensores,
controles u otras rosas y salirse del mapa). Se recoloca con el zoom.

`state.json` → `zones[].rosas`:

```
punto {lat, lon}   sectores [16]   calma_ms 0.5   hasta "2026-12-10T10:00Z"
ica {categorias [6], limites {pm25 [10,20,25,50,75,800], pm10 [...]}}
beaufort [{desde, hasta, nombre}]  (6 tramos en m/s)
ventanas {"7d": {...}, "30d": {...}}, cada una con
  viento {horas, calma_pct, pct[16][6]}
  pm25 / pm10 {horas, calma_pct, calma_pct_por_tramo[6], pct[16][6],
               horas_fuera_de_escala}
```

- `pct[s][c]` es el % del total de horas de la ventana con viento *del*
  sector `s` y en el tramo `c`; con `calma_pct` suma 100. Sector `s` centrado
  en `s·22,5°` (N = 348,75°…11,25°).
- PM: media de la hora, clasificada con los límites superiores del ICA
  (inclusive). El ICA oficial usa medias de 24 h: la web avisa de que esto no
  es el ICA oficial. Valores sin corregir: un factor de corrección movería
  horas de una categoría a otra, pero no cambia qué rumbos traen las
  concentraciones más altas, que es lo que la rosa enseña.
- Viento: Open-Meteo Historical Forecast a 10 m en `rosas.punto`; solo horas
  ya pasadas (la API trae también la previsión de hoy).
- Colores del ICA: los del MITECO (azul 56,162,206 · verde 50,161,94 ·
  amarillo 241,229,73 · rojo 200,52,65 · granate 110,22,29 · morado
  162,91,164). Beaufort: azules secuenciales.

### La web en dos idiomas (1.11.0)

- **Un solo `index.html`, con selector ES/EN.** Son dos enlaces `?lang=`.
  - Orden: lo que diga `?lang=`, lo elegido la última vez (`localStorage`) y
    el idioma del navegador. Español, euskera, catalán o gallego abren en
    español; cualquier otro, en inglés.
- **Textos de la web:**
  - Los fijos del HTML llevan `data-i18n`: el español está en el HTML y el
    inglés en `I18N_EN`.
  - Los del código, con `T(es, en)`: los dos idiomas juntos, para que un
    cambio se haga en los dos a la vez.
- **Frases del motor:** cada campo de texto de `state.json` lleva su
  `<campo>_en`, redactado en el motor con las mismas cifras. La web los usa
  con `tx(obj, campo)` y cae al español si faltan.
  - Las frases de la zona (alertas, tendencia, predicción) salen de
    `zone_analysis`, así que el inglés se guarda allí también.
  - El tiempo (WMO), el rumbo (O → W), las etiquetas CAQI y los motivos de
    los aerosoles son tablas cerradas y se traducen al publicar.
- **Fuera de la traducción:** Telegram, el log y los diagnósticos siguen en
  español, y los nombres de columna de los CSV no se traducen.

### Aerosoles: contexto de modelo (1.10.0)

`state.json` → `zones[].aerosoles`, opcional. Si no está, la web no pinta
nada.

- **Fuera del análisis.** No entra en el AQI, en las lecturas, en la
  referencia oficial, en los factores, en la confianza ni en las alertas.
- **Quién llama a la NASA.** Solo la tarea `refresca_aerosoles()`, que corre a
  las :20 (`AEROSOLES_MINUTE`).
  - Nunca hay dos a la vez: `max_instances=1`, `coalesce` y un cerrojo propio.
  - Tiene 240 s para toda la ejecución (`AEROSOLES_BUDGET_S`).
  - Hace una consulta por celda de 0,25°: las zonas que caen en la misma
    celda la comparten.
  - Guarda el resultado en `GEOSCF_CACHE_DIR/aerosoles.json` con escritura
    atómica. En producción esa carpeta es el volumen `./cache/geoscf`; si no
    se puede escribir, usa `/tmp` y avisa en el log.
- **Quién lee.** El ciclo y la publicación solo leen ese fichero.

```
geos_cf_aod {model "NASA GEOS-CF v2", stream "ana", quantity "AOD550", unit "1",
             window_hours 24, valid_from, valid_until, retrieved_at, checked_at,
             aod_total, aod {sna, organic, sea_salt, dust, black_carbon},
             fractions {…} (0..1, suman 1), dominant, common_hours,
             min_common_hours 18, coverage {…}, signal_threshold 0.1,
             cell {lat, lon, dist_km}, flags [...], status, [stale_reason | reason]}
cams_dust_surface {model "CAMS via Open-Meteo", quantity "dust",
                   level "near surface (10 m)", unit, status, value, valid_at,
                   retrieved_at, [reason]}
```

**Cómo se calcula `geos_cf_aod`:**
- **Ventana:** 24 h que acaban en la última hora con los cinco componentes.
  No acaba «ahora»: el flujo de análisis llega con retraso, y la edad sale de
  `valid_until`, que es el fin de la última media horaria de la colección
  XGC.
- **Medias:** sobre las horas comunes, las mismas para los cinco
  componentes.
- **Estados, por precedencia:**
  - `unavailable`: no hay horas comunes;
  - `stale`: es el último resultado bueno, reutilizado con sus fechas, o el
    llenado quedó a medias;
  - `partial`: menos de 18 horas comunes;
  - `low_signal`: AOD total por debajo de 0,1. El reparto es poco
    concluyente, que no es lo mismo que «aire limpio».
- `flags` lleva todos los que aplican.

**`cams_dust_surface`:**
- `dust` llega en la misma petición que la referencia CAMS (`fetch_reference`),
  pero se guarda aparte: el dict de referencia lo recorren la comparación y
  el cotejo, y el polvo no es una métrica de los sensores.
- Se publica la última hora con dato que no sea futura. `stale` si tiene más
  de 6 h.
- Nulo o ausente = `unavailable`, nunca 0. Si Open-Meteo rechazara la
  variable, se repite la petición sin ella y la referencia CAMS sigue.
- Cobertura, comprobada el 20-dic con `scripts/sonda-polvo-cams.sh`: hay
  polvo en las tres ciudades de prueba.
  - Con `domains=auto`, Albacete sale de CAMS Europa (0,1°) y Cali y Calgary
    del CAMS global (0,4°, ~45 km), porque `cams_europe` devuelve HTTP 400
    fuera de su dominio.
  - El AOD de CAMS Europa viene nulo; `auto` lo toma del global.

**En la web:**
- Las dos fuentes van por separado. La edad se calcula al mostrar.
- El reparto se dibuja en una barra fina con colores categóricos en orden
  fijo, nunca los del AQI ni los del ICA.
- La etiqueta es «hora actual» solo si la hora de validez es la actual; si
  no, «última hora modelada».
- El polvo de CAMS es polvo mineral del desierto, no el PM2.5 total. Por
  debajo de 1 µg/m³ la tarjeta dice «no apreciable» (el valor, en el
  tooltip); por encima, el número.

---

## 10. Decisiones de diseño importantes

**Sin LLM.** `ANALYSIS_MODE=rules`. Se probó Ollama con `tinyllama`, `phi4-mini`
y un modelo propio `airquality-ai`: la CPU **no tiene AVX** (`grep -c avx
/proc/cpuinfo` → 0), lo que da ~4,4 s por token. Un informe tardaría 30-45 min.
El motor de reglas es instantáneo, determinista y no puede alucinar.

**Sin filtro geográfico.** `GEO3_PREFIXES=""` en el sync: cualquier sensor nuevo
del mundo entra automáticamente sin tocar configuración.

**El contenedor escribe como el usuario.** `user: "1000:1000"` en `ai-bridge`
evita que `.git/objects` quede como root y bloquee los commits desde VS Code.

**Referencia oficial automática.** No hay lista de zonas con referencia:
`ZONE_HAS_OFFICIAL` vacío significa que se intenta en todas y cada fuente decide
si cubre la posición. La red vasca se descubre de `estaciones.csv` + `url.txt`
(el nombre de fichero no se deduce del de la estación) y se eligen estaciones
por cercanía **y por cobertura de métricas**: por pura distancia se quedaban
fuera las unidades móviles de Zorroza y Elorrieta, las únicas con NH3 y O3.
Detalle completo en `REFERENCIAS_OFICIALES.md`.

**La convención del viento.** `wind_direction_10m` de Open-Meteo indica de dónde
VIENE el viento. Para dibujar el flujo en el mapa hay que rotar `wdir + 90`.

---

## 11. Veredicto de fiabilidad de los sensores

Validado contra triple referencia (CAMS + 3 estaciones oficiales):

| Métrica | Confianza | Detalle |
|---|---|---|
| **PM2.5** | fiable | rho 0,64; subestima ~19 % (factor x1,23 aplicado) |
| **PM10** | dudoso | rho 0,58; subestima ~52 % (factor x2,07) |
| **NO2** | no fiable | rho −0,48 y sesgo +585 %; correlación negativa |
| **O3** | fiable (al límite) | rho 0,77, sesgo +48 %; un solo sensor lo mide |
| **NH3** | descartado | sensor ~1.521 vs oficial ~2,4 µg/m³: fuera del rango físico 0-400, no entra al análisis |

> Medido el 19/09/2026 contra la red vasca, con la agregación ya corregida.
> El detalle de cómo se llegó a estas cifras está en
> `CORRECCIONES_19SEP2026.md`.
| Ruido, CO2 | sin referencia | no hay con qué validar |

Las métricas `no_fiable` se excluyen automáticamente de las alertas.

### Hallazgos del consenso entre sensores
- `EZTXIAOS361222` — divergente en todo (sesgo −99 %): revisar o retirar.
- `EZTTTGOTD08C9E` — lee ~20× bajo: óptico degradado, limpiar.
- `EZTTTGOTD0CC4E` — temperatura +25-30 % sobre el consenso: ¿sol directo?

---

## 12. Bugs de firmware identificados

**Desbordamiento de `micros()`** en el módulo de ruido C3: `micros()` es uint32
y desborda cada 2³² µs = **71,58 minutos**, exactamente la duración de las
rachas de valor congelado observadas. Corregido con `esp_timer_get_time()`
(int64) más watchdog activo que reinicia si el muestreo muere 60 s.

**Congelaciones largas (14-15 h)**: afectan a *todas* las métricas del nodo
(PM, temperatura y ruido a la vez) mientras el `heap` sigue variando → la tarea
de adquisición del firmware CanAirIO se para y la de publicación sigue enviando
el último snapshot. Mitigado en el servidor descartando horas con `stddev = 0`.

---

## 13. Comandos habituales

```bash
# desplegar cambios en el análisis
cp app.py <repo>/ai-bridge/app.py
cd ~/envmonitor && docker compose up -d --build ai-bridge

# forzar ciclo y publicación (con ADMIN_TOKEN definido, con su cabecera)
cd ~/envmonitor && TOKEN=$(grep ^ADMIN_TOKEN= .env | cut -d= -f2-)
curl -s -H "X-Admin-Token: $TOKEN" http://localhost:5000/run-cycle
curl -s -H "X-Admin-Token: $TOKEN" http://localhost:5000/publish

# ver logs sin el ruido del health check
docker compose logs ai-bridge --tail 30 | grep -vi "GET /health"

# desplegar la web
sudo chown -R $(id -un):$(id -gn) ~/CanAirIO-analysis
cp index.html <SITE_DIR>/index.html
cd ~/CanAirIO-analysis && git add index.html && git commit -m "..." && git push

# consultar la base cruda
docker compose exec influxdb influx -username admin -password "$INFLUXDB_ADMIN_PASSWORD" \
  -database canairio -precision rfc3339 \
  -execute "SELECT last(\"pm25\") FROM \"fixed_stations_01\" WHERE \"geo3\"='ezt'"

# ver todas las zonas del mundo con su tier
curl -s http://localhost:5000/zones/all | python3 -m json.tool
```

---

## 14. Pendientes

1. **Seguridad**: regenerar el token de Telegram expuesto (`/revoke` en
   @BotFather) y dejarlo solo en `.env`.
2. Revisar físicamente los nodos señalados por el consenso (sección 11).
3. Desplegar el firmware corregido del módulo de ruido C3.
4. Recalibrar los ceros de los sensores de gas en exterior, a temperatura real
   de operación, y revalidar con `/compare-official/ezt`.
5. Investigar MeteoEuskadi como fuente de viento local (más precisa que el
   modelo de 9 km para la rosa de contaminación).
6. `d29` (Cali) sigue sin cabina oficial a menos de 25 km (máximo de la API de
   OpenAQ): ahí la corrección aplicada es la de humedad.

---

*Datos de sensores comunitarios CanAirIO. No constituye una fuente oficial de
calidad del aire.*