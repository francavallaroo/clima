import os
import re
import json
import requests
import firebase_admin
from firebase_admin import credentials, firestore
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

# --- Credenciales -------------------------------------------------------------
# NO subas credenciales.json al repo. En GitHub Actions guardá el contenido del JSON
# como secret FIREBASE_CREDENTIALS; en tu PC podés seguir usando el archivo local.
cred_env = os.environ.get("FIREBASE_CREDENTIALS")
cred = credentials.Certificate(json.loads(cred_env)) if cred_env else credentials.Certificate("credenciales.json")
if not firebase_admin._apps:
    firebase_admin.initialize_app(cred)
db = firestore.client()

LAT, LON = -31.7333, -60.5333
TZ = "America/Argentina/Buenos_Aires"
ENS_MODELS = "gfs025,ecmwf_ifs025,icon_seamless"   # mismos modelos que usa la web
UMBRAL_LLUVIA_MM = 1.0        # "llovió" = acumulado del día >= 1 mm (igual que la web)
UMBRAL_PROB_PREDICCION = 50   # "anticipamos lluvia" = probabilidad >= 50 %

# Fecha en hora de Paraná (el servidor suele estar en UTC: sin esto, de noche "hoy" ya es mañana)
hoy = datetime.now(ZoneInfo(TZ)).date()
ayer = hoy - timedelta(days=1)
manana = hoy + timedelta(days=1)


def prob_lluvia_dia(fecha_str):
    """Probabilidad (%) de que el día acumule >= UMBRAL_LLUVIA_MM, según los ensembles.
    Mismo método que index.html: fracción de miembros con lluvia por modelo, promedio entre modelos."""
    r = requests.get(
        "https://ensemble-api.open-meteo.com/v1/ensemble",
        params={"latitude": LAT, "longitude": LON, "hourly": "precipitation",
                "models": ENS_MODELS, "timezone": TZ, "forecast_days": 4},
        timeout=30,
    )
    r.raise_for_status()
    h = r.json()["hourly"]
    idx = [i for i, t in enumerate(h["time"]) if t.startswith(fecha_str)]
    if not idx:
        return None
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
        return None
    fracs = [sum(v) / len(v) for v in por_modelo.values()]
    return round(100 * sum(fracs) / len(fracs))


# 1. VERIFICACIÓN DE ACIERTOS (track record) ------------------------------------
def verificar_prediccion_de_ayer():
    ref_ayer = db.collection("historial").document(str(ayer))
    snap_ayer = ref_ayer.get()
    if not snap_ayer.exists:
        return
    datos_ayer = snap_ayer.to_dict()
    if datos_ayer.get("verificado"):
        return

    real = requests.get(
        "https://api.open-meteo.com/v1/forecast",
        params={"latitude": LAT, "longitude": LON, "daily": "precipitation_sum",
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

    ref_ayer.set({
        "verificado": True,
        "lluvia_real_mm": lluvia_real_mm,
        "llovio_real": llovio_real,
        "acierto": acierto,
        "brier": brier,
    }, merge=True)

    ref_resumen = db.collection("estadisticas").document("resumen")
    snap_resumen = ref_resumen.get()
    previo = snap_resumen.to_dict() if snap_resumen.exists else {}

    ultimos = (previo.get("ultimos_30", []) + [acierto])[-30:]
    detalle = (previo.get("detalle_30", []) + [
        {"f": str(ayer), "llovio": llovio_real, "predijo": predijimos_lluvia, "p": prob}
    ])[-30:]

    aciertos = sum(1 for a in ultimos if a)
    total = len(ultimos)
    llovio_n = sum(1 for d in detalle if d["llovio"])
    anticipado_n = sum(1 for d in detalle if d["llovio"] and d["predijo"])
    brier_30 = round(sum(((d["p"] / 100) - (1 if d["llovio"] else 0)) ** 2 for d in detalle) / len(detalle), 3)

    ref_resumen.set({
        "ultimos_30": ultimos,
        "detalle_30": detalle,
        "aciertos": aciertos,
        "total": total,
        "porcentaje_acierto": round(aciertos / total * 100) if total else 0,
        "llovio_n": llovio_n,            # días de lluvia en la ventana
        "llovio_anticipado_n": anticipado_n,   # de esos, cuántos habíamos anticipado
        "brier_30": brier_30,            # 0 = perfecto, 0.25 = tirar una moneda; cuanto más bajo, mejor
        "actualizado": firestore.SERVER_TIMESTAMP,
    })


verificar_prediccion_de_ayer()

# 2. GUARDAR LA PREDICCIÓN DE MAÑANA ---------------------------------------------
prob_manana = prob_lluvia_dia(str(manana))
if prob_manana is not None:
    db.collection("historial").document(str(manana)).set({
        "fecha": str(manana),
        "prob_lluvia_pct": prob_manana,
        "verificado": False,
    }, merge=True)

print("¡Listo! Track record actualizado.")
