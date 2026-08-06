import { initializeApp } from "https://www.gstatic.com/firebasejs/12.17.1/firebase-app.js";
import { getFirestore, doc, getDoc } from "https://www.gstatic.com/firebasejs/12.17.1/firebase-firestore.js";

// Tu configuración de Firebase
const firebaseConfig = {
    apiKey: "AIzaSyBY_kVXhfD8EpV128ITA5ILUlxG4qpvx5U",
    authDomain: "clima-parana.firebaseapp.com",
    projectId: "clima-parana",
    storageBucket: "clima-parana.firebasestorage.app",
    messagingSenderId: "290986379031",
    appId: "1:290986379031:web:04bd3d2d752cffd88d5952"
};

const app = initializeApp(firebaseConfig);
const db = getFirestore(app);

// Manejo de la fecha
const fechaEl = document.getElementById('fecha-actual');
const opcionesFecha = { weekday: 'long', year: 'numeric', month: 'long', day: 'numeric' };
fechaEl.textContent = new Date().toLocaleDateString('es-ES', opcionesFecha);

// --- Helpers -----------------------------------------------------------

function mostrarError(mensaje) {
    const errorBox = document.getElementById('error-box');
    if (errorBox) {
        errorBox.textContent = mensaje;
        errorBox.style.display = 'block';
    }
}

function ocultarError() {
    const errorBox = document.getElementById('error-box');
    if (errorBox) errorBox.style.display = 'none';
}

function formatearActualizacion(timestamp) {
    const el = document.getElementById('ultima-actualizacion');
    if (!el) return;

    if (!timestamp) {
        el.textContent = '';
        return;
    }

    const fechaUpd = timestamp.toDate();
    const minutos = Math.round((Date.now() - fechaUpd.getTime()) / 60000);

    let texto;
    if (minutos < 1) texto = 'Actualizado hace instantes';
    else if (minutos < 60) texto = `Actualizado hace ${minutos} min`;
    else texto = `Actualizado hace ${Math.round(minutos / 60)} h`;

    el.textContent = texto;
    el.className = minutos > 180 ? 'update-badge desactualizado' : 'update-badge';
}

function renderHorario(pronosticoHorario) {
    const cont = document.getElementById('lista-horaria');
    if (!cont || !pronosticoHorario) return;
    cont.innerHTML = '';

    pronosticoHorario.forEach(h => {
        const item = document.createElement('div');
        item.className = 'hour-item';
        const prob = h.prob_lluvia_pct !== null && h.prob_lluvia_pct !== undefined ? `${h.prob_lluvia_pct}%` : '--';
        const temp = h.temp !== null && h.temp !== undefined ? `${Math.round(h.temp)}°` : '--';
        item.innerHTML = `
            <div class="hour-time">${h.hora}</div>
            <div class="hour-prob">💧 ${prob}</div>
            <div class="hour-temp">${temp}</div>
        `;
        cont.appendChild(item);
    });
}

async function cargarEstadisticas() {
    try {
        const ref = doc(db, "estadisticas", "resumen");
        const snap = await getDoc(ref);
        const badge = document.getElementById('track-record');
        if (!badge) return;

        if (snap.exists()) {
            const d = snap.data();
            if (d.total > 0) {
                badge.textContent = `Acertamos ${d.porcentaje_acierto}% de los últimos ${d.total} pronósticos de lluvia`;
            } else {
                badge.textContent = 'Todavía juntando datos para mostrar el historial de aciertos';
            }
        } else {
            badge.textContent = 'Todavía juntando datos para mostrar el historial de aciertos';
        }
    } catch (error) {
        console.error("Error cargando estadísticas:", error);
    }
}

// --- Carga principal -----------------------------------------------------

async function cargarDatos() {
    try {
        const docRef = doc(db, "clima", "parana");
        const docSnap = await getDoc(docRef);

        if (docSnap.exists()) {
            const datos = docSnap.data();
            ocultarError();

            formatearActualizacion(datos.ultima_actualizacion);

            // Temperaturas principales
            document.getElementById('temp-max').textContent = `${datos.consenso_t_max}°`;
            document.getElementById('temp-min').textContent = `${datos.consenso_t_min}°`;

            // Grilla de detalles en tiempo real
            document.getElementById('val-humedad').textContent = `${datos.humedad}%`;
            document.getElementById('val-viento').textContent = `${datos.viento_actual} km/h`;
            document.getElementById('val-lluvia').textContent = `${datos.precip_actual_mm} mm`;
            document.getElementById('val-nubes').textContent = `${datos.nubes}%`;
            document.getElementById('val-uv').textContent = datos.uv_max !== 0 ? datos.uv_max : '--';

            // Función para atajar "nulls" en los modelos
            const formatearMod = (val) => val !== null && val !== undefined ? `${val}°` : "No disp.";

            document.getElementById('mod-ecmwf').textContent = formatearMod(datos.modelos.ecmwf);
            document.getElementById('mod-gfs').textContent = formatearMod(datos.modelos.gfs);
            document.getElementById('mod-icon').textContent = formatearMod(datos.modelos.icon);

            // Semáforo de precisión
            const badge = document.getElementById('confiabilidad-badge');
            if (datos.incertidumbre <= 1.5) {
                badge.textContent = `Alta (Desviación: ±${datos.incertidumbre}°)`;
                badge.className = "badge alta";
            } else {
                badge.textContent = `Baja (Desviación: ±${datos.incertidumbre}°)`;
                badge.className = "badge baja";
            }

            // --- Timeline horaria ---
            renderHorario(datos.pronostico_horario);

            // --- Renderizar Pronóstico 7 Días ---
            const listaExtendida = document.getElementById('lista-extendida');
            listaExtendida.innerHTML = ''; // Limpiar por las dudas

            // Omitimos el día 0 porque es hoy
            const diasFuturos = datos.pronostico_7_dias.slice(1);

            diasFuturos.forEach(dia => {
                // Convertir fecha '2026-08-07' a 'Viernes'
                const fechaObj = new Date(dia.fecha + 'T00:00:00');
                const nombreDia = fechaObj.toLocaleDateString('es-ES', { weekday: 'short' });

                // Definir color de alerta para lluvia
                let rainColor = "#b0bec5"; // gris si no llueve
                if (dia.prob_lluvia_pct > 40) rainColor = "#4fc3f7"; // celeste
                if (dia.prob_lluvia_pct > 75) rainColor = "#ff5252"; // rojo alerta

                const item = document.createElement('div');
                item.className = 'forecast-day';
                item.innerHTML = `
                    <div class="fd-date">${nombreDia}</div>
                    <div class="fd-rain">
                        <span class="fd-rain-val" style="color: ${rainColor}">💧 ${dia.prob_lluvia_pct}%</span>
                        <span class="fd-rain-cert">${dia.certeza_lluvia}</span>
                    </div>
                    <div class="fd-temp">${dia.temp_max}°</div>
                `;
                listaExtendida.appendChild(item);
            });
        } else {
            mostrarError('Todavía no hay datos cargados para Paraná.');
        }
    } catch (error) {
        console.error("Error conectando con Firebase:", error);
        mostrarError('No se pudo conectar con el servidor de datos. Reintentando en unos segundos...');
        setTimeout(cargarDatos, 15000);
    }
}

// Ejecutar apenas cargue la página
cargarDatos();
cargarEstadisticas();
