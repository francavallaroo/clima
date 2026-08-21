import requests
import firebase_admin
from firebase_admin import credentials, firestore
from datetime import datetime, timedelta

cred = credentials.Certificate("credenciales.json")
if not firebase_admin._apps:
    firebase_admin.initialize_app(cred)
db = firestore.client()

LAT, LON = -31.7333, -60.5333
UMBRAL_LLUVIA_MM = 1.0  # a partir de cuánta lluvia acumulada consideramos "llovió"
UMBRAL_PROB_PREDICCION = 50  # a partir de qué % de prob. consideramos que "predijimos lluvia"

hoy = datetime.now().date()
ayer = hoy - timedelta(days=1)
manana = hoy + timedelta(days=1)

# El resto del clima (multi-modelo, viento, humedad, etc.) lo trae el index.html
# directo del navegador. Este script solo necesita la probabilidad de lluvia de
# mañana para poder verificarla pasado mañana y mantener el track record.
url_diario = (
    f"https://api.open-meteo.com/v1/forecast?latitude={LAT}&longitude={LON}"
    "&daily=temperature_2m_max,precipitation_probability_max"
    "&timezone=America/Argentina/Cordoba&forecast_days=2"
)
diario = requests.get(url_diario).json().get("daily", {})
fechas_diario = diario.get("time", [])


def datos_del_dia(fecha_str):
    if fecha_str not in fechas_diario:
        return None
    idx = fechas_diario.index(fecha_str)
    return {
        "temp_max": diario.get("temperature_2m_max", [None])[idx],
        "prob_lluvia_pct": diario.get("precipitation_probability_max", [None])[idx],
    }


# 1. VERIFICACIÓN DE ACIERTOS (track record) -------------------------------------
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

    url_real = (
        f"https://api.open-meteo.com/v1/forecast?latitude={LAT}&longitude={LON}"
        "&daily=precipitation_sum&timezone=America/Argentina/Cordoba&past_days=2&forecast_days=1"
    )
    real = requests.get(url_real).json().get("daily", {})
    fechas_real = real.get("time", [])
    precs_real = real.get("precipitation_sum", [])

    if str(ayer) not in fechas_real:
        return  # todavía no está disponible el dato observado, se reintenta mañana

    idx = fechas_real.index(str(ayer))
    lluvia_real_mm = precs_real[idx] if precs_real[idx] is not None else 0.0

    llovio_real = lluvia_real_mm >= UMBRAL_LLUVIA_MM
    predijimos_lluvia = (datos_ayer.get("prob_lluvia_pct") or 0) >= UMBRAL_PROB_PREDICCION
    acierto = llovio_real == predijimos_lluvia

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

# 2. GUARDAR LA PREDICCIÓN DE HOY PARA "MAÑANA" -----------------------------------
# Así, dentro de dos días, podemos compararla contra lo que realmente pasó.
dia_manana = datos_del_dia(str(manana))
if dia_manana:
    db.collection("historial").document(str(manana)).set({
        "fecha": str(manana),
        "prob_lluvia_pct": dia_manana["prob_lluvia_pct"],
        "temp_max_predicha": dia_manana["temp_max"],
        "verificado": False,
    }, merge=True)

print("¡Listo! Track record de aciertos actualizado.")
