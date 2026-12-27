import os
import re
import sys
import json
import requests
import nowcast
import firebase_admin
from firebase_admin import credentials, firestore
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

# --- Credenciales -------------------------------------------------------------
# NO subas credenciales.json al repo. En GitHub Actions el workflow reconstruye el archivo
# desde el secret FIREBASE_CREDENTIALS; en tu PC podés usar el archivo local.
cred_env = os.environ.get("FIREBASE_CREDENTIALS")
cred = credentials.Certificate(json.loads(cred_env)) if cred_env else credentials.Certificate("credenciales.json")
if not firebase_admin._apps:
    firebase_admin.initialize_app(cred)
db = firestore.client()

TZ = "America/Argentina/Buenos_Aires"
ENS_MODELS = "gfs025,ecmwf_ifs025,icon_seamless"   # mismos modelos que usa la web
UMBRAL_LLUVIA_MM = 1.0        # "llovió" = acumulado del día >= 1 mm (igual que la web)
UMBRAL_PROB_PREDICCION = 50   # "anticipamos lluvia" = probabilidad >= 50 %

# Ciudades que se siguen. Paraná conserva sus colecciones originales ("historial" y
# "estadisticas/resumen") para no perder lo ya guardado; las demás usan colecciones propias.
CIUDADES = {
    "parana": {
        "nombre": "Paraná", "lat": -31.7333, "lon": -60.5333,
        "historial": "historial", "resumen": "resumen",
    },
    "mardelplata": {
        "nombre": "Mar del Plata", "lat": -38.0055, "lon": -57.5426,
        "historial": "historial_mardelplata", "resumen": "resumen_mardelplata",
    },
    "puntadeleste": {
        "nombre": "Punta del Este", "lat": -34.9600, "lon": -54.9450,
        "historial": "historial_puntadeleste", "resumen": "resumen_puntadeleste",
    },
}

# Fecha en hora de Argentina (el servidor suele estar en UTC: sin esto, de noche "hoy" ya es mañana)
hoy = datetime.now(ZoneInfo(TZ)).date()
ayer = hoy - timedelta(days=1)
manana = hoy + timedelta(days=1)


def calcular_brier_skill(brier_val, llovio_n, n):
    """Brier Skill Score respecto de la tasa base de lluvia de la ventana.
    1 = perfecto, 0 = igual que predecir siempre la tasa base, <0 = peor que la tasa base.
    Si la tasa base es 0 % o 100 % (sin varianza), devuelve (None, p_base)."""
    if not n:
        return None, None
    p_base = llovio_n / n
    brier_ref = p_base * (1 - p_base)
    if brier_ref == 0:
        return None, round(p_base, 3)
    return round(1 - (brier_val / brier_ref), 3), round(p_base, 3)


def prob_lluvia_dia(c, fecha_str):
    """Probabilidad (%) de que el día acumule >= UMBRAL_LLUVIA_MM, según los ensembles.
    Mismo método que index.html: fracción de miembros con lluvia por modelo, promedio entre modelos.
    Devuelve (prob_promedio_pct, {modelo: prob_pct})."""
    r = requests.get(
        "https://ensemble-api.open-meteo.com/v1/ensemble",
        params={"latitude": c["lat"], "longitude": c["lon"], "hourly": "precipitation",
                "models": ENS_MODELS, "timezone": TZ, "forecast_days": 4},
        timeout=30,
    )
    r.raise_for_status()
    h = r.json()["hourly"]
    idx = [i for i, t in enumerate(h["time"]) if t.startswith(fecha_str)]
    if not idx:
        return None, {}
    por_modelo = {}
    for k, serie in h.items():
        m = re.match(r"^precipitation(?:_member\d+)?(?:_(.+))?$", k)
        if not m or not serie:
            continue
        vals = [serie[i] for i in idx]
        if all(v is None for v in vals):
            continue
        total = sum(v or 0 for v in vals)
        por_modelo.setdefault(m.group(1) or "ens", []).append(total >= UMBRAL_LLUVIA_MM)
    if not por_modelo:
        return None, {}
    fracs = {mod: sum(v) / len(v) for mod, v in por_modelo.items()}
    por_modelo_pct = {mod: round(100 * f) for mod, f in fracs.items()}
    return round(100 * sum(fracs.values()) / len(fracs)), por_modelo_pct


# 1. VERIFICACIÓN DE ACIERTOS (track record) ------------------------------------
def verificar_prediccion_de_ayer(c):
    ref_ayer = db.collection(c["historial"]).document(str(ayer))
    snap_ayer = ref_ayer.get()
    if not snap_ayer.exists:
        return
    datos_ayer = snap_ayer.to_dict()
    if datos_ayer.get("verificado"):
        return

    real = requests.get(
        "https://api.open-meteo.com/v1/forecast",
        params={"latitude": c["lat"], "longitude": c["lon"], "daily": "precipitation_sum",
                "timezone": TZ, "past_days": 2, "forecast_days": 1},
        timeout=30,
    ).json().get("daily", {})
    fechas_real = real.get("time", [])
    precs_real = real.get("precipitation_sum", [])
    if str(ayer) not in fechas_real:
        return  # todavía no está el dato observado, se reintenta en la próxima corrida

    idx = fechas_real.index(str(ayer))
    lluvia_real_mm = precs_real[idx] if precs_real[idx] is not None else 0.0
    llovio_real = lluvia_real_mm >= UMBRAL_LLUVIA_MM
    prob = datos_ayer.get("prob_lluvia_pct") or 0
    predijimos_lluvia = prob >= UMBRAL_PROB_PREDICCION
    acierto = llovio_real == predijimos_lluvia
    brier = round(((prob / 100) - (1 if llovio_real else 0)) ** 2, 4)
    prob_por_modelo = datos_ayer.get("prob_por_modelo") or {}
    brier_por_modelo = {
        mod: round(((p / 100) - (1 if llovio_real else 0)) ** 2, 4)
        for mod, p in prob_por_modelo.items()
    }

    payload_ayer = {
        "verificado": True,
        "lluvia_real_mm": lluvia_real_mm,
        "llovio_real": llovio_real,
        "acierto": acierto,
        "brier": brier,
    }
    if brier_por_modelo:
        payload_ayer["brier_por_modelo"] = brier_por_modelo
    ref_ayer.set(payload_ayer, merge=True)

    ref_resumen = db.collection("estadisticas").document(c["resumen"])
    snap_resumen = ref_resumen.get()
    previo = snap_resumen.to_dict() if snap_resumen.exists else {}

    ultimos = (previo.get("ultimos_30", []) + [acierto])[-30:]
    # Historial largo (120 días) para poder medir calibración; las métricas del resumen usan los últimos 30
    nuevo_detalle = {"f": str(ayer), "llovio": llovio_real, "predijo": predijimos_lluvia, "p": prob,
                     "mm": round(lluvia_real_mm, 1)}
    if prob_por_modelo:
        nuevo_detalle["pm"] = prob_por_modelo
    detalle = (previo.get("detalle", previo.get("detalle_30", [])) + [nuevo_detalle])[-120:]
    ult30 = detalle[-30:]

    aciertos = sum(1 for a in ultimos if a)
    total = len(ultimos)
    llovio_n = sum(1 for d in ult30 if d["llovio"])
    anticipado_n = sum(1 for d in ult30 if d["llovio"] and d["predijo"])
    brier_raw = sum(((d["p"] / 100) - (1 if d["llovio"] else 0)) ** 2 for d in ult30) / len(ult30)
    brier_30 = round(brier_raw, 3)
    brier_skill_30, tasa_base_lluvia_30 = calcular_brier_skill(brier_raw, llovio_n, len(ult30))

    ref_resumen.set({
        "ultimos_30": ultimos,
        "detalle": detalle,
        "aciertos": aciertos,
        "total": total,
        "porcentaje_acierto": round(aciertos / total * 100) if total else 0,
        "llovio_n": llovio_n,                  # días de lluvia en la ventana
        "llovio_anticipado_n": anticipado_n,   # de esos, cuántos habíamos anticipado
        "brier_30": brier_30,                  # 0 = perfecto, 0.25 = tirar una moneda; cuanto más bajo, mejor
        "brier_skill_30": brier_skill_30,      # >0 = le gana a la tasa base; None si tasa base 0% o 100%
        "tasa_base_lluvia_30": tasa_base_lluvia_30,
        "actualizado": firestore.SERVER_TIMESTAMP,
    })


# 2. GUARDAR LA PREDICCIÓN DE MAÑANA ---------------------------------------------
# Se calcula la primera vez y se CONGELA en la primera corrida de las 21 h o después. Así lo que se mide
# es lo que realmente vio la gente la noche anterior (no una versión recalculada minutos antes).
def guardar_prediccion_de_manana(c):
    hora = datetime.now(ZoneInfo(TZ)).hour
    ref = db.collection(c["historial"]).document(str(manana))
    snap = ref.get()
    if snap.exists:
        previo = snap.to_dict()
        if previo.get("fijada") or hora < 21:
            return   # ya congelada, o todavía no es la hora de congelarla
    prob_manana, prob_por_modelo = prob_lluvia_dia(c, str(manana))
    if prob_manana is not None:
        payload = {
            "fecha": str(manana),
            "prob_lluvia_pct": prob_manana,
            "verificado": False,
            "fijada": hora >= 21,
        }
        if prob_por_modelo:
            payload["prob_por_modelo"] = prob_por_modelo
        ref.set(payload, merge=True)


fallos = []
for clave, c in CIUDADES.items():
    try:   # si una ciudad falla, la otra igual se procesa
        verificar_prediccion_de_ayer(c)
        guardar_prediccion_de_manana(c)
        print(f"[{c['nombre']}] ok")
    except Exception as e:
        print(f"[{c['nombre']}] ERROR: {e}")
        fallos.append(clave)

# 3. NOWCAST EN MODO SOMBRA: registra, verifica contra METAR reales y evalúa (no cambia nada en la página)
fallos += nowcast.ejecutar(db, CIUDADES, firestore.SERVER_TIMESTAMP)

if fallos:
    sys.exit(1)   # así GitHub Actions marca la corrida en rojo y te enterás
print("¡Listo! Track record y nowcast actualizados.")
