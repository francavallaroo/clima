"""
Motor de medición del nowcast ("verificación río arriba") en MODO SOMBRA.

Qué hace, cada vez que corre (idealmente una vez por hora):
  1. REGISTRA una foto del momento por ciudad: la probabilidad de lluvia de las próximas horas
     (ensembles) + qué está pasando río arriba (puntos aguas arriba del viento y estaciones
     de aeropuerto con METAR reales) + si ya llueve en la ciudad.
  2. VERIFICA fotos pasadas contra la REALIDAD: los METAR del aeropuerto de la ciudad
     (observaciones reales; no un modelo juzgando a otro modelo).
  3. EVALÚA con datos acumulados si corregir las probabilidades (calibración) o usar la señal
     río arriba las hace más exactas, con una prueba fuera de muestra y un intervalo de
     confianza. Solo si hay mejora estadísticamente clara marca `activo: true`.

La página NO usa nada de esto hasta que `activo` sea true. Así nada empeora por ocurrencia.
"""
import math
import random
import re
import requests
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

TZ = "America/Argentina/Buenos_Aires"
ZONA = ZoneInfo(TZ)
ENS_URL = "https://ensemble-api.open-meteo.com/v1/ensemble"
FC_URL = "https://api.open-meteo.com/v1/forecast"
METAR_URL = "https://aviationweather.gov/api/data/metar"
ENS_MODELS = "gfs025,ecmwf_ifs025,icon_seamless"
UMBRALES = {"a": 0.1, "b": 0.5, "c": 1.0}     # mm en la ventana: qué cuenta como "llueve"
HORAS_VENTANA = 3
HORAS_ESPERA_VERIF = 1                        # esperar 1 h después de la ventana para que lleguen los METAR
HORAS_MAX_VERIF = 40                          # pasado esto, una foto sin verificar se descarta
MAX_MUESTRAS = 3000

# Estación de aeropuerto que sirve de "verdad" para cada ciudad
ESTACION_CIUDAD = {"parana": "SAAP", "mardelplata": "SAZM", "puntadeleste": "SULS"}
# Estaciones que sirven para mirar "río arriba" (códigos OACI; si alguna no responde, se ignora)
ESTACIONES = {
    "SAAP": ("Paraná", -31.7948, -60.4804),
    "SAAV": ("Santa Fe", -31.7117, -60.8117),
    "SAAR": ("Rosario", -32.9036, -60.7850),
    "SAAG": ("Gualeguaychú", -33.0103, -58.6117),
    "SAAC": ("Concordia", -31.2969, -57.9966),
    "SACO": ("Córdoba", -31.3236, -64.2080),
    "SAEZ": ("Ezeiza", -34.8222, -58.5358),
    "SAZM": ("Mar del Plata", -37.9342, -57.5733),
    "SAZT": ("Tandil", -37.2374, -59.2279),
    "SAZB": ("Bahía Blanca", -38.7250, -62.1693),
    "SULS": ("Punta del Este (Laguna del Sauce)", -34.8551, -55.0943),
    "SUMU": ("Montevideo (Carrasco)", -34.8384, -56.0308),
}
HEADERS = {"User-Agent": "clima-parana-nowcast/1.0 (proyecto personal)"}

# Criterios para activar una corrección (todos deben cumplirse)
MIN_MUESTRAS = 400
MIN_POSITIVOS = 40
MIN_NEGATIVOS = 40
MIN_TEST = 70
MIN_TEST_POSITIVOS = 12
MEJORA_MINIMA = 0.03          # 3 % menos de error (Brier) que el pronóstico crudo, fuera de muestra
CORTES = (0.6, 0.7, 0.8)      # la mejora debe sostenerse en los TRES cortes del historial (evita falsas alarmas)


# ----------------------------------------------------------------------------- geografía
def destino(lat, lon, rumbo_deg, dist_km):
    R = 6371.0
    d = dist_km / R
    th = math.radians(rumbo_deg)
    p1, l1 = math.radians(lat), math.radians(lon)
    p2 = math.asin(math.sin(p1) * math.cos(d) + math.cos(p1) * math.sin(d) * math.cos(th))
    l2 = l1 + math.atan2(math.sin(th) * math.sin(d) * math.cos(p1), math.cos(d) - math.sin(p1) * math.sin(p2))
    return math.degrees(p2), (math.degrees(l2) + 540) % 360 - 180


def distancia_rumbo(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    dist = 2 * 6371.0 * math.asin(math.sqrt(a))
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return dist, (math.degrees(math.atan2(y, x)) + 360) % 360


def dif_angulo(a, b):
    return abs((a - b + 180) % 360 - 180)


# ----------------------------------------------------------------------------- METAR
_RE_LLUVIA = re.compile(r"^(RE)?[-+]?(SH|TS|FZ)?(DZ|RA|GR|GS|UP)+$")


def llueve_en_metar(raw):
    """True si el METAR reporta precipitación EN la estación (ignora 'VC' = en las cercanías)."""
    cuerpo = (raw or "").split(" RMK")[0]
    for tok in cuerpo.split():
        if tok.startswith("VC"):
            continue
        if _RE_LLUVIA.match(tok):
            return True
    return False


def descargar_metar(horas=48):
    """-> {OACI: [(epoch, llueve_bool), ...]} o {} si falla (el resto del sistema lo tolera)."""
    try:
        r = requests.get(METAR_URL, params={"ids": ",".join(ESTACIONES), "format": "json", "hours": horas},
                         headers=HEADERS, timeout=40)
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        print(f"[nowcast] No se pudieron bajar los METAR: {e}")
        return {}
    out = {}
    for o in data if isinstance(data, list) else []:
        cod = o.get("icaoId") or o.get("station_id")
        raw = o.get("rawOb") or o.get("raw_text") or ""
        t = o.get("obsTime")
        if not cod or not isinstance(t, (int, float)):
            continue
        out.setdefault(cod, []).append((float(t), llueve_en_metar(raw)))
    for v in out.values():
        v.sort()
    return out


def epoch(iso_local):
    return datetime.fromisoformat(iso_local).replace(tzinfo=ZONA).timestamp()


# ----------------------------------------------------------------------------- ensembles
def _ensemble(c, dias=2):
    r = requests.get(ENS_URL, params={"latitude": c["lat"], "longitude": c["lon"], "hourly": "precipitation",
                                      "models": ENS_MODELS, "timezone": TZ, "forecast_days": dias}, timeout=60)
    r.raise_for_status()
    h = r.json()["hourly"]
    por_modelo = {}
    for k, serie in h.items():
        m = re.match(r"^precipitation(?:_member\d+)?(?:_(.+))?$", k)
        if not m or not serie or all(v is None for v in serie):
            continue
        por_modelo.setdefault(m.group(1) or "ens", []).append(serie)
    return h["time"], por_modelo


def prob_ventana(times, por_modelo, desde, hasta, umbral):
    """Misma cuenta que la página: fracción de miembros con >= umbral mm por modelo, promedio entre modelos."""
    idx = [i for i, t in enumerate(times) if desde <= t < hasta]
    if not idx:
        return None
    fr = []
    for miembros in por_modelo.values():
        hits = n = 0
        for s in miembros:
            vals = [s[i] for i in idx if s[i] is not None]
            if vals:
                n += 1
                hits += sum(vals) >= umbral
        if n:
            fr.append(hits / n)
    return sum(fr) / len(fr) if fr else None


# ----------------------------------------------------------------------------- viento y río arriba
def viento_guia(c):
    """Viento 'que empuja' la lluvia: 700 hPa si está disponible (si no, el de 10 m)."""
    r = requests.get(FC_URL, params={"latitude": c["lat"], "longitude": c["lon"],
                                     "current": "precipitation,wind_speed_10m,wind_direction_10m",
                                     "hourly": "wind_speed_700hPa,wind_direction_700hPa",
                                     "timezone": TZ, "forecast_days": 1}, timeout=30)
    r.raise_for_status()
    j = r.json()
    cur = j["current"]
    vel, dir_, fuente = None, None, "700hPa"
    try:
        idx = j["hourly"]["time"].index(cur["time"][:13] + ":00")
        vel, dir_ = j["hourly"]["wind_speed_700hPa"][idx], j["hourly"]["wind_direction_700hPa"][idx]
    except Exception:
        pass
    if vel is None or dir_ is None:
        vel, dir_, fuente = cur.get("wind_speed_10m"), cur.get("wind_direction_10m"), "10m"
    if vel is None or dir_ is None:
        raise ValueError("sin datos de viento")
    return {"dir": float(dir_), "vel": float(vel), "fuente": fuente, "lluvia_local_mm": float(cur.get("precipitation") or 0)}


def lluvia_rio_arriba(c, dir_from):
    """Lluvia actual (modelo) en 12 puntos aguas arriba: 3 rumbos (-30°, 0°, +30°) x 4 distancias."""
    pts = [(d, destino(c["lat"], c["lon"], (dir_from + o) % 360, d)) for o in (-30, 0, 30) for d in (30, 60, 100, 150)]
    r = requests.get(FC_URL, params={"latitude": ",".join(f"{p[1][0]:.4f}" for p in pts),
                                     "longitude": ",".join(f"{p[1][1]:.4f}" for p in pts),
                                     "current": "precipitation", "timezone": TZ}, timeout=30)
    r.raise_for_status()
    data = r.json()
    data = data if isinstance(data, list) else [data]
    return [(d, float((loc.get("current") or {}).get("precipitation") or 0)) for (d, _), loc in zip(pts, data)]


def rasgos_rio_arriba(puntos, vel_kmh):
    lluvia = [(d, mm) for d, mm in puntos if mm >= 0.1]
    eta = min(d / max(vel_kmh, 5.0) for d, _ in lluvia) if lluvia else None   # horas hasta que llegue
    return {"up_n": len(lluvia), "up_mm_max": round(max([mm for _, mm in puntos] + [0.0]), 2),
            "up_eta_h": round(eta, 2) if eta is not None else None}


def metar_rio_arriba(metar, key, c, dir_from, ahora):
    """Estaciones reales aguas arriba (±45° del viento, 15 a 250 km) que reportan lluvia en su último METAR (<90 min)."""
    propia = ESTACION_CIUDAD.get(key)
    t_ahora = ahora.timestamp()
    llueven = []
    for cod, (_, la, lo) in ESTACIONES.items():
        if cod == propia:
            continue
        d, b = distancia_rumbo(c["lat"], c["lon"], la, lo)
        if not (15 <= d <= 250) or dif_angulo(b, dir_from) > 45:
            continue
        obs = [o for o in metar.get(cod, []) if t_ahora - 90 * 60 <= o[0] <= t_ahora]
        if obs and obs[-1][1]:
            llueven.append(cod)
    return llueven


# ----------------------------------------------------------------------------- 1) registrar
def registrar(db, key, c, ahora, metar):
    t1 = ahora.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)   # ventana 100 % futura
    desde, hasta = t1.strftime("%Y-%m-%dT%H:%M"), (t1 + timedelta(hours=HORAS_VENTANA)).strftime("%Y-%m-%dT%H:%M")
    times, pm = _ensemble(c)
    p = {k: prob_ventana(times, pm, desde, hasta, u) for k, u in UMBRALES.items()}
    if any(v is None for v in p.values()):
        print(f"[{c['nombre']}] nowcast: sin ensembles para {desde}, no se registra")
        return
    v = viento_guia(c)
    feats = rasgos_rio_arriba(lluvia_rio_arriba(c, v["dir"]), v["vel"])
    up_metar = metar_rio_arriba(metar, key, c, v["dir"], ahora)
    db.collection("nowcast_log").document(f"{key}_{ahora:%Y%m%dT%H%M}").set({
        "ciudad": key, "ts": ahora.isoformat(timespec="minutes"), "desde": desde, "hasta": hasta,
        "p_a": round(p["a"], 4), "p_b": round(p["b"], 4), "p_c": round(p["c"], 4),
        "viento_dir": round(v["dir"]), "viento_kmh": round(v["vel"], 1), "viento_fuente": v["fuente"],
        "lluvia_local_mm": v["lluvia_local_mm"], **feats,
        "metar_ok": bool(metar), "metar_up": len(up_metar), "metar_up_est": up_metar,
        "verificado": False,
    })
    print(f"[{c['nombre']}] nowcast registrado {desde}: p(>=0.5mm)={p['b']:.0%}, río arriba: {feats['up_n']} pts con lluvia, METAR: {up_metar or 'sin lluvia'}")


# ----------------------------------------------------------------------------- 2) verificar
def verificar(db, key, ahora, metar):
    est = ESTACION_CIUDAD.get(key)
    obs_est = metar.get(est, [])
    ref_datos = db.collection("calibracion_datos").document(key)
    snap = ref_datos.get()
    muestras = (snap.to_dict() or {}).get("muestras", []) if snap.exists else []
    nuevas = 0
    for d in db.collection("nowcast_log").where("ciudad", "==", key).where("verificado", "==", False).stream():
        x = d.to_dict()
        t_hasta, t_desde = epoch(x["hasta"]), epoch(x["desde"])
        if ahora.timestamp() < t_hasta + HORAS_ESPERA_VERIF * 3600:
            continue
        en_ventana = [o for o in obs_est if t_desde <= o[0] < t_hasta]
        if len(en_ventana) >= 2:                 # con menos de 2 METAR no hay base para afirmar nada
            y = any(o[1] for o in en_ventana)
            d.reference.update({"verificado": True, "llovio": y, "n_obs": len(en_ventana)})
            if x.get("metar_ok"):
                muestras.append({"t": x["desde"], "pa": x["p_a"], "pb": x["p_b"], "pc": x["p_c"],
                                 "x2": int(x.get("up_eta_h") is not None and x["up_eta_h"] <= 4),
                                 "x3": int(x.get("up_n", 0) == 0),
                                 "x4": int(x.get("lluvia_local_mm", 0) >= 0.1),
                                 "x5": int(x.get("metar_up", 0) > 0), "y": int(y)})
                nuevas += 1
        elif ahora.timestamp() - epoch(x["ts"][:16]) > HORAS_MAX_VERIF * 3600:
            d.reference.update({"verificado": True, "descartado": True})   # sin METAR suficientes: no cuenta
    if nuevas:
        muestras = sorted(muestras, key=lambda m: m["t"])[-MAX_MUESTRAS:]
        ref_datos.set({"muestras": muestras})
    return muestras


# ----------------------------------------------------------------------------- 3) evaluar
def _logit(p):
    p = min(max(p, 0.01), 0.99)
    return math.log(p / (1 - p))


def _sigm(z):
    return 1 / (1 + math.exp(-max(min(z, 35), -35)))


def _resolver(A, b):
    n = len(b)
    M = [row[:] + [b[i]] for i, row in enumerate(A)]
    for i in range(n):
        piv = max(range(i, n), key=lambda r: abs(M[r][i]))
        M[i], M[piv] = M[piv], M[i]
        if abs(M[i][i]) < 1e-12:
            raise ValueError("matriz singular")
        for r in range(n):
            if r != i:
                f = M[r][i] / M[i][i]
                for c_ in range(i, n + 1):
                    M[r][c_] -= f * M[i][c_]
    return [M[i][n] / M[i][i] for i in range(n)]


def ajustar_logistica(X, y, l2=1.0, iters=60):
    """Regresión logística por Newton-Raphson con penalización L2 (sin penalizar el intercepto)."""
    k = len(X[0])
    beta = [0.0] * k
    for _ in range(iters):
        g = [0.0] * k
        H = [[0.0] * k for _ in range(k)]
        for xi, yi in zip(X, y):
            p = _sigm(sum(b * v for b, v in zip(beta, xi)))
            w = p * (1 - p)
            for a in range(k):
                g[a] += (p - yi) * xi[a]
                for b_ in range(k):
                    H[a][b_] += w * xi[a] * xi[b_]
        for a in range(1, k):
            g[a] += l2 * beta[a]
            H[a][a] += l2
        for a in range(k):
            H[a][a] += 1e-9
        paso = _resolver(H, g)
        beta = [b - s for b, s in zip(beta, paso)]
        if max(abs(s) for s in paso) < 1e-7:
            break
    return beta


def predecir(beta, x):
    return _sigm(sum(b * v for b, v in zip(beta, x)))


def brier(ps, ys):
    return sum((p - y) ** 2 for p, y in zip(ps, ys)) / len(ys)


def mejora_bootstrap(p0, p1, y, B=400, semilla=1, q=0.01):
    """Reducción del Brier de p1 respecto de p0 (positivo = mejor) y su cota inferior (percentil q; 1 % = confianza del 99 %)."""
    rnd = random.Random(semilla)
    n = len(y)
    dif = [(p0[i] - y[i]) ** 2 - (p1[i] - y[i]) ** 2 for i in range(n)]
    medias = []
    for _ in range(B):
        medias.append(sum(dif[rnd.randrange(n)] for _ in range(n)) / n)
    medias.sort()
    return sum(dif) / n, medias[int(q * B)]


NOMBRES_FULL = ["intercepto", "logit(p)", "lluvia_llega_en_4h", "sin_lluvia_rio_arriba", "llueve_ahora", "estacion_rio_arriba_con_lluvia"]


def _fila(m, k, completo):
    base = [1.0, _logit(m[k])]
    return base + [m["x2"], m["x3"], m["x4"], m["x5"]] if completo else base


def _corte(muestras, frac):
    """Entrena con el pasado (frac) y prueba con el futuro. None si no hay suficiente prueba."""
    c = int(len(muestras) * frac)
    train, test = muestras[:c], muestras[c:]
    if len(test) < MIN_TEST or sum(m["y"] for m in test) < MIN_TEST_POSITIVOS or len(train) < MIN_MUESTRAS // 2:
        return None
    ytr, yte = [m["y"] for m in train], [m["y"] for m in test]
    # qué umbral de "lluvia" del pronóstico crudo coincide mejor con lo que reportan los METAR (se elige con el entrenamiento)
    k = min("pa", "pb", "pc", key=lambda kk: brier([m[kk] for m in train], ytr))
    crudo = [m[k] for m in test]
    b_crudo = brier(crudo, yte)
    cand = {}
    for nombre, completo in (("platt", False), ("completo", True)):
        beta = ajustar_logistica([_fila(m, k, completo) for m in train], ytr)
        p_te = [predecir(beta, _fila(m, k, completo)) for m in test]
        _, cota = mejora_bootstrap(crudo, p_te, yte)
        b = brier(p_te, yte)
        cand[nombre] = {"brier": round(b, 4), "mejora_rel": round((b_crudo - b) / b_crudo, 4), "cota_inferior": round(cota, 5)}
    return {"k": k, "b_crudo": b_crudo, "cand": cand}


def evaluar(muestras):
    """-> dict listo para guardar en Firestore (calibracion/<ciudad>)."""
    n = len(muestras)
    pos = sum(m["y"] for m in muestras)
    res = {"n": n, "n_pos": pos, "n_neg": n - pos, "activo": False, "modelo": None}
    if n < MIN_MUESTRAS or pos < MIN_POSITIVOS or n - pos < MIN_NEGATIVOS:
        res["estado"] = "juntando_datos"
        res["falta"] = {"muestras": max(0, MIN_MUESTRAS - n), "eventos_de_lluvia": max(0, MIN_POSITIVOS - pos)}
        return res
    cortes = [_corte(muestras, f) for f in CORTES]
    if any(c is None for c in cortes):
        res["estado"] = "juntando_datos"
        res["falta"] = {"detalle": "faltan lluvias o muestras en el tramo de prueba"}
        return res

    ref = cortes[1]
    k = ref["k"]
    res["umbral_mm"] = {"pa": UMBRALES["a"], "pb": UMBRALES["b"], "pc": UMBRALES["c"]}[k]
    res["brier_crudo"] = round(ref["b_crudo"], 4)
    res["modelos"] = ref["cand"]

    validos = {}
    for nm in ("platt", "completo"):
        if all(c["cand"][nm]["mejora_rel"] >= MEJORA_MINIMA and c["cand"][nm]["cota_inferior"] > 0 for c in cortes):
            validos[nm] = sum(c["cand"][nm]["brier"] for c in cortes) / len(cortes)
    if not validos:
        res["estado"] = "sin_mejora_demostrada"
        return res
    mejor = min(validos, key=validos.get)
    completo = mejor == "completo"
    beta = ajustar_logistica([_fila(m, k, completo) for m in muestras], [m["y"] for m in muestras])   # reajuste con todos los datos
    res.update({"estado": "activo", "activo": True, "modelo": mejor, "umbral_clave": k,
                "coef": [round(b, 5) for b in beta], "rasgos": NOMBRES_FULL if completo else NOMBRES_FULL[:2]})
    return res


def guardar_evaluacion(db, key, nombre, muestras, ts_servidor):
    res = evaluar(muestras)
    res["actualizado"] = ts_servidor
    db.collection("calibracion").document(key).set(res)
    if res["estado"] == "juntando_datos":
        print(f"[{nombre}] calibración: juntando datos (muestras {res['n']}, lluvias {res['n_pos']}); falta {res['falta']}")
    else:
        print(f"[{nombre}] calibración: {res['estado']} | error crudo {res.get('brier_crudo')} | {res.get('modelos')}")
    return res


# ----------------------------------------------------------------------------- orquestador
def ejecutar(db, ciudades, ts_servidor, ahora=None):
    """Devuelve la lista de ciudades con error (para que el workflow se marque en rojo)."""
    ahora = ahora or datetime.now(ZONA)
    metar = descargar_metar()
    fallos = []
    for key, c in ciudades.items():
        try:
            registrar(db, key, c, ahora, metar)
        except Exception as e:
            print(f"[{c['nombre']}] nowcast ERROR al registrar: {e}")
            fallos.append(key)
        try:
            muestras = verificar(db, key, ahora, metar)
            guardar_evaluacion(db, key, c["nombre"], muestras, ts_servidor)
        except Exception as e:
            print(f"[{c['nombre']}] nowcast ERROR al verificar/evaluar: {e}")
            fallos.append(key)
    return fallos
