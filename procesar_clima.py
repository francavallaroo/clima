import requests
import statistics
import firebase_admin
from firebase_admin import credentials, firestore
from datetime import datetime, timedelta

cred = credentials.Certificate("credenciales.json")
if not firebase_admin._apps:
    firebase_admin.initialize_app(cred)
db = firestore.client()

lat, lon = -31.73, -60.52
UMBRAL_LLUVIA_MM = 1.0  # a partir de cuánta lluvia acumulada consideramos "llovió"
UMBRAL_PROB_PREDICCION = 50  # a partir de qué % de prob. consideramos que "predijimos lluvia"

hoy = datetime.now().date()
ayer = hoy - timedelta(days=1)
manana = hoy + timedelta(days=1)

# 1. ACTUAL
url_actual = f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}&current=temperature_2m,relative_humidity_2m,wind_speed_10m,cloud_cover,precipitation&timezone=America/Argentina/Cordoba"
current = requests.get(url_actual).json().get("current", {})

# 2. DIARIO (Hoy - Para el bloque principal)
url_hoy = f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}&daily=temperature_2m_max,temperature_2m_min,uv_index_max&models=ecmwf_ifs025,gfs_seamless,icon_global&timezone=America/Argentina/Cordoba&forecast_days=1"
daily_hoy = requests.get(url_hoy).json().get("daily", {})

def extraer_hoy(variable):
    m_ecmwf = daily_hoy.get(f"{variable}_ecmwf_ifs025", [None])[0]
    m_gfs = daily_hoy.get(f"{variable}_gfs_seamless", [None])[0]
    m_icon = daily_hoy.get(f"{variable}_icon_global", [None])[0]
    return {"ecmwf": m_ecmwf, "gfs": m_gfs, "icon": m_icon}

maximas_hoy = extraer_hoy("temperature_2m_max")
minimas_hoy = extraer_hoy("temperature_2m_min")
max_validas = [v for v in maximas_hoy.values() if v is not None]
min_validas = [v for v in minimas_hoy.values() if v is not None]

# 3. PRONÓSTICO HORARIO (próximas horas de hoy, para la timeline corta)
url_horario = f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}&hourly=precipitation_probability,temperature_2m&timezone=America/Argentina/Cordoba&forecast_days=1"
horario_raw = requests.get(url_horario).json().get("hourly", {})

pronostico_horario = []
horas = horario_raw.get("time", [])
hora_actual_str = datetime.now().strftime("%Y-%m-%dT%H:00")
try:
    idx_inicio = horas.index(hora_actual_str)
except ValueError:
    idx_inicio = 0

for offset in [0, 3, 6, 9, 12]:
    idx = idx_inicio + offset
    if idx < len(horas):
        pronostico_horario.append({
            "hora": horas[idx][-5:],  # "HH:MM"
            "prob_lluvia_pct": horario_raw.get("precipitation_probability", [])[idx] if idx < len(horario_raw.get("precipitation_probability", [])) else None,
            "temp": horario_raw.get("temperature_2m", [])[idx] if idx < len(horario_raw.get("temperature_2m", [])) else None,
        })

# 4. PRONÓSTICO EXTENDIDO 7 DÍAS ESTADÍSTICO
url_extendido = f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}&daily=precipitation_probability_max,temperature_2m_max,temperature_2m_min&models=ecmwf_ifs025,gfs_seamless,icon_global&timezone=America/Argentina/Cordoba"
extendido = requests.get(url_extendido).json().get("daily", {})

dias_futuros = []
fechas = extendido.get("time", [])

for i in range(len(fechas)):
    prob_ecmwf = extendido.get("precipitation_probability_max_ecmwf_ifs025", [0] * 7)[i]
    prob_gfs = extendido.get("precipitation_probability_max_gfs_seamless", [0] * 7)[i]
    prob_icon = extendido.get("precipitation_probability_max_icon_global", [0] * 7)[i]

    probs = [p for p in [prob_ecmwf, prob_gfs, prob_icon] if p is not None]
    consenso_lluvia = round(sum(probs) / len(probs)) if probs else 0

    desviacion_lluvia = statistics.stdev(probs) if len(probs) > 1 else 0
    certeza = "Alta" if desviacion_lluvia < 20 else "Baja (Inestable)"

    t_maxs = [
        extendido.get("temperature_2m_max_ecmwf_ifs025", [0] * 7)[i],
        extendido.get("temperature_2m_max_gfs_seamless", [0] * 7)[i],
        extendido.get("temperature_2m_max_icon_global", [0] * 7)[i],
    ]
    t_maxs_validas = [t for t in t_maxs if t is not None]
    max_prom = round(sum(t_maxs_validas) / len(t_maxs_validas)) if t_maxs_validas else 0

    dias_futuros.append({
        "fecha": fechas[i],
        "prob_lluvia_pct": consenso_lluvia,
        "certeza_lluvia": certeza,
        "temp_max": max_prom,
    })

# 5. VERIFICACIÓN DE ACIERTOS (track record) --------------------------------
# Comparamos la predicción que hicimos hace 2 días para "ayer" contra lo que
# realmente pasó ayer, y actualizamos las estadísticas acumuladas.

def verificar_prediccion_de_ayer():
    ref_ayer = db.collection("historial").document(str(ayer))
    snap_ayer = ref_ayer.get()

    if not snap_ayer.exists:
        return  # no había predicción guardada para ayer, no hay nada que verificar

    datos_ayer = snap_ayer.to_dict()
    if datos_ayer.get("verificado"):
        return  # ya se verificó en una corrida anterior

    # Pedimos el dato observado (reanálisis) de ayer con past_days
    url_real = f"https://api.open-meteo.com/v1/forecast?latitude={lat}&longitude={lon}&daily=precipitation_sum&timezone=America/Argentina/Cordoba&past_days=2&forecast_days=1"
    real = requests.get(url_real).json().get("daily", {})
    fechas_real = real.get("time", [])
    precs_real = real.get("precipitation_sum", [])

    if str(ayer) not in fechas_real:
        return  # todavía no está disponible el dato observado, se reintenta mañana

    idx = fechas_real.index(str(ayer))
    lluvia_real_mm = precs_real[idx] if precs_real[idx] is not None else 0.0

    llovio_real = lluvia_real_mm >= UMBRAL_LLUVIA_MM
    predijimos_lluvia = datos_ayer.get("prob_lluvia_pct", 0) >= UMBRAL_PROB_PREDICCION
    acierto = (llovio_real == predijimos_lluvia)

    ref_ayer.set({
        "verificado": True,
        "lluvia_real_mm": lluvia_real_mm,
        "llovio_real": llovio_real,
        "acierto": acierto,
    }, merge=True)

    # Actualizamos el resumen acumulado (ventana de últimos 30 verificados)
    ref_resumen = db.collection("estadisticas").document("resumen")
    snap_resumen = ref_resumen.get()
    ultimos = snap_resumen.to_dict().get("ultimos_30", []) if snap_resumen.exists else []

    ultimos.append(acierto)
    ultimos = ultimos[-30:]
    aciertos = sum(1 for a in ultimos if a)
    total = len(ultimos)
    porcentaje = round((aciertos / total) * 100) if total else 0

    ref_resumen.set({
        "ultimos_30": ultimos,
        "aciertos": aciertos,
        "total": total,
        "porcentaje_acierto": porcentaje,
        "actualizado": firestore.SERVER_TIMESTAMP,
    })

verificar_prediccion_de_ayer()

# 6. EMPAQUETADO FINAL A FIREBASE --------------------------------------------
datos_subir = {
    "fecha": daily_hoy.get("time", [""])[0],
    "ultima_actualizacion": firestore.SERVER_TIMESTAMP,
    "consenso_t_max": round(sum(max_validas) / len(max_validas), 1) if max_validas else 0,
    "consenso_t_min": round(sum(min_validas) / len(min_validas), 1) if min_validas else 0,
    "incertidumbre": round(statistics.stdev(max_validas), 2) if len(max_validas) > 1 else 0.0,
    "humedad": current.get("relative_humidity_2m", 0),
    "nubes": current.get("cloud_cover", 0),
    "precip_actual_mm": current.get("precipitation", 0),
    "viento_actual": current.get("wind_speed_10m", 0),
    "uv_max": daily_hoy.get("uv_index_max", [0])[0] or 0,
    "modelos": maximas_hoy,
    "pronostico_horario": pronostico_horario,
    "pronostico_7_dias": dias_futuros,
}

db.collection("clima").document("parana").set(datos_subir)

# Guardamos la predicción de HOY para "mañana", para poder verificarla pasado mañana.
# dias_futuros[0] es hoy, dias_futuros[1] es mañana (si el array trae al menos 2 días).
if len(dias_futuros) > 1:
    prediccion_manana = dias_futuros[1]
    db.collection("historial").document(str(manana)).set({
        "fecha": str(manana),
        "prob_lluvia_pct": prediccion_manana["prob_lluvia_pct"],
        "temp_max_predicha": prediccion_manana["temp_max"],
        "verificado": False,
    }, merge=True)

print("¡Éxito! Motor analítico, pronóstico extendido y verificación de aciertos actualizados.")
