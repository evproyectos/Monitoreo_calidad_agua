import { useEffect, useMemo, useRef, useState } from "react";
import { estadoLugar, nombreDe } from "../sencillo.js";

// Mapa de los lugares de medición en el inicio (Google Maps): un punto por sensor, del color de su
// estado. Rojo si hay que revisarlo (lectura fuera de la norma, alerta urgente sin cerrar o posible
// fuga en su tramo), amarillo si hay que vigilarlo, verde si está bien y gris si no hay dato. Un clic
// en un punto lleva a los datos de ese sensor (#/sensor/J101). Las
// coordenadas vienen de /api/lugares (lat, lon) y la clave del mapa también (GOOGLE_MAPS_CLAVE en
// el .env del servicio). La lista de lugares de al lado dice lo mismo en texto.

const ORDEN = { "sin-dato": 0, normal: 1, atencion: 2, alarma: 3 };
const PALABRA = { alarma: "Revisar", atencion: "Vigilar", normal: "Bien", "sin-dato": "Sin dato" };
const VARIABLE = { alarma: "--alarma-punto", atencion: "--atencion-punto", normal: "--normal-punto", "sin-dato": "--sin-dato" };

// sin negocios ni sitios turísticos: en el mapa solo cuentan los puntos de medición (estilos de
// Google Maps sin Map ID)
const SIN_SITIOS = [
  { featureType: "poi", elementType: "labels", stylers: [{ visibility: "off" }] },
  { featureType: "poi.business", stylers: [{ visibility: "off" }] },
  { featureType: "transit", elementType: "labels.icon", stylers: [{ visibility: "off" }] },
];
const OSCURO = [
  { elementType: "geometry", stylers: [{ color: "#242a33" }] },
  { elementType: "labels.text.fill", stylers: [{ color: "#aeb4c2" }] },
  { elementType: "labels.text.stroke", stylers: [{ color: "#1a1e24" }] },
  { featureType: "administrative", elementType: "geometry.stroke", stylers: [{ color: "#4a5160" }] },
  { featureType: "poi", elementType: "geometry", stylers: [{ color: "#2b323c" }] },
  { featureType: "poi.park", elementType: "geometry", stylers: [{ color: "#24382f" }] },
  { featureType: "road", elementType: "geometry", stylers: [{ color: "#3a414d" }] },
  { featureType: "road", elementType: "geometry.stroke", stylers: [{ color: "#1f242b" }] },
  { featureType: "road.highway", elementType: "geometry", stylers: [{ color: "#4b5361" }] },
  { featureType: "water", elementType: "geometry", stylers: [{ color: "#17263c" }] },
  { featureType: "water", elementType: "labels.text.fill", stylers: [{ color: "#6f86a8" }] },
  ...SIN_SITIOS,
];

// --------------------------------------------------------------------- carga de Google Maps
let carga = null;
function cargarGoogleMaps(clave) {
  if (window.google?.maps?.importLibrary) return Promise.resolve(window.google.maps);
  if (carga) return carga;
  carga = new Promise((listo, fallo) => {
    window.__mapaListo = () => listo(window.google.maps);
    const s = document.createElement("script");
    s.src = `https://maps.googleapis.com/maps/api/js?key=${encodeURIComponent(clave)}`
      + "&loading=async&callback=__mapaListo&language=es&region=CR&v=weekly";
    s.async = true;
    s.onerror = () => { carga = null; s.remove(); fallo(new Error("red")); };
    document.head.appendChild(s);
  });
  return carga;
}

// --------------------------------------------------------------------- qué color lleva cada lugar
export function puntosDelMapa({ sensores, norma, nombres, pendientes, estado, fugas }) {
  const alertas = {};                                 // nodo -> { tono, texto }
  const subir = (nodo, tono, texto) => {
    if (!alertas[nodo] || ORDEN[tono] > ORDEN[alertas[nodo].tono]) alertas[nodo] = { tono, texto };
  };
  for (const a of pendientes ?? []) {
    for (const n of a.nodos ?? []) subir(n, a.nivel === "rojo" ? "alarma" : "atencion",
      a.nivel === "rojo" ? "Alerta urgente sin cerrar" : "Aviso sin cerrar");
  }
  const tramo = estado?.fuga_activa && fugas?.actual?.tramo ? fugas.actual.tramo.split(/\s*[–-]\s*/) : [];
  for (const n of tramo) subir(n, "alarma", "Posible fuga en este tramo");

  const puntos = [];
  const sinUbicacion = [];
  for (const s of sensores ?? []) {
    const l = nombres?.[s.nodo];
    if (l?.lat == null || l?.lon == null) { sinUbicacion.push(nombreDe(nombres, s.nodo)); continue; }
    const e = estadoLugar(s, norma);
    const motivos = e.parametros.filter((x) => x.tono !== "normal" && x.tono !== "sin-dato").map((x) => x.etiqueta);
    let tono = e.tono;
    const a = alertas[s.nodo];
    if (a) {
      motivos.push(a.texto);
      if (ORDEN[a.tono] > ORDEN[tono]) tono = a.tono;
    }
    puntos.push({ nodo: s.nodo, nombre: nombreDe(nombres, s.nodo), zona: l.zona, lat: l.lat, lon: l.lon,
                  tono, palabra: PALABRA[tono], motivos });
  }
  const linea = tramo.length === 2 && tramo.every((n) => puntos.some((p) => p.nodo === n)) ? tramo : null;
  return { puntos, sinUbicacion, tramo: linea };
}

function colores() {
  const css = getComputedStyle(document.documentElement);
  return Object.fromEntries(Object.entries(VARIABLE).map(([t, v]) => [t, css.getPropertyValue(v).trim() || "#878a99"]));
}

const oscuro = () => window.matchMedia("(prefers-color-scheme: dark)").matches;

// --------------------------------------------------------------------- componente
export default function MapaLugares({ clave, admin, ...datos }) {
  const { puntos, sinUbicacion, tramo } = puntosDelMapa(datos);
  const firma = JSON.stringify([puntos, tramo]);      // se redibuja solo si algo cambió
  const caja = useRef(null);
  const g = useRef(null);                             // { maps, mapa, marcas: {nodo: Marker}, linea }
  const [error, setError] = useState(null);           // "clave" | "red"
  const [listo, setListo] = useState(false);
  const hayPuntos = puntos.length > 0;

  // carga el mapa una vez
  useEffect(() => {
    if (!clave || !hayPuntos || g.current) return undefined;
    let vivo = true;
    window.gm_authFailure = () => vivo && setError("clave");
    cargarGoogleMaps(clave)
      .then(async (maps) => {
        const [{ Map, Polyline }, { Marker }] = await Promise.all([
          maps.importLibrary("maps"), maps.importLibrary("marker")]);
        if (!vivo || !caja.current) return;
        const mapa = new Map(caja.current, {
          center: { lat: puntos[0].lat, lng: puntos[0].lon }, zoom: 15, styles: oscuro() ? OSCURO : SIN_SITIOS,
          mapTypeControl: true, streetViewControl: false, fullscreenControl: true, clickableIcons: false,
          gestureHandling: "cooperative",
        });
        const limites = new maps.LatLngBounds();
        puntos.forEach((p) => limites.extend({ lat: p.lat, lng: p.lon }));
        if (puntos.length > 1) mapa.fitBounds(limites, 48);
        g.current = { maps, Marker, Polyline, mapa, marcas: {}, linea: null };
        setListo(true);
      })
      .catch(() => vivo && setError("red"));
    return () => { vivo = false; };
  }, [clave, hayPuntos]);                             // eslint-disable-line react-hooks/exhaustive-deps

  // modo claro / oscuro
  useEffect(() => {
    if (!listo) return undefined;
    const mq = window.matchMedia("(prefers-color-scheme: dark)");
    const cambio = () => { g.current.mapa.setOptions({ styles: mq.matches ? OSCURO : SIN_SITIOS }); dibujar(); };
    mq.addEventListener("change", cambio);
    return () => mq.removeEventListener("change", cambio);
  }, [listo]);                                        // eslint-disable-line react-hooks/exhaustive-deps

  // puntos y tramo de la fuga, cada vez que cambian
  function dibujar() {
    const { maps, Marker, Polyline, mapa, marcas } = g.current;
    const c = colores();
    const vistos = new Set();
    for (const p of puntos) {
      vistos.add(p.nodo);
      const icono = { path: maps.SymbolPath.CIRCLE, scale: p.tono === "alarma" ? 11 : 8, fillColor: c[p.tono],
                      fillOpacity: 1, strokeColor: oscuro() ? "#1a1e24" : "#ffffff", strokeWeight: 2 };
      let m = marcas[p.nodo];
      if (!m) {
        m = new Marker({ map: mapa });
        m.addListener("click", () => { window.location.hash = `#/sensor/${m.punto.nodo}`; });
        marcas[p.nodo] = m;
      }
      m.punto = p;
      const motivo = p.motivos.length ? ` (${p.motivos.join(", ")})` : "";
      m.setOptions({ position: { lat: p.lat, lng: p.lon }, icon: icono, cursor: "pointer",
                     title: `${p.nombre}: ${p.palabra}${motivo}. Ver sus datos`,
                     zIndex: 10 + ORDEN[p.tono] });
    }
    for (const [nodo, m] of Object.entries(marcas)) {
      if (!vistos.has(nodo)) { m.setMap(null); delete marcas[nodo]; }
    }
    g.current.linea?.setMap(null);
    g.current.linea = null;
    if (tramo) {
      const [a, b] = tramo.map((n) => puntos.find((p) => p.nodo === n));
      g.current.linea = new Polyline({
        map: mapa, path: [{ lat: a.lat, lng: a.lon }, { lat: b.lat, lng: b.lon }], strokeOpacity: 0, zIndex: 5,
        icons: [{ icon: { path: "M 0,-1 0,1", strokeOpacity: 1, strokeColor: c.alarma, scale: 3 }, offset: "0", repeat: "14px" }],
      });
    }
  }

  useEffect(() => {
    if (listo) dibujar();
  }, [listo, firma]);                                 // eslint-disable-line react-hooks/exhaustive-deps

  const cuenta = useMemo(() => puntos.reduce((n, p) => ({ ...n, [p.tono]: (n[p.tono] ?? 0) + 1 }), {}), [firma]); // eslint-disable-line react-hooks/exhaustive-deps

  // sin clave, el operador no ve el panel; el administrador ve qué falta
  if (!clave && !admin) return null;

  let aviso = null;
  if (!clave) aviso = "Para ver el mapa falta la clave de Google Maps: agrégala como GOOGLE_MAPS_CLAVE en el archivo .env del servicio y reinícialo.";
  else if (!hayPuntos) aviso = "Todavía no hay coordenadas de los lugares para ubicarlos en el mapa.";
  else if (error === "clave") aviso = admin
    ? "Google Maps rechazó la clave. Revisa que tenga activa la Maps JavaScript API y que permita este sitio."
    : "No se pudo mostrar el mapa.";
  else if (error === "red") aviso = "No se pudo cargar el mapa. Revisa la conexión a internet; la lista de lugares tiene la misma información.";

  return (
    <section className="panel mapa-lugares" aria-labelledby="mapa-titulo">
      <div className="titulo-con-nota">
        <h2 id="mapa-titulo" className="titulo-tarjeta">Mapa de los lugares</h2>
        {!aviso && <span className="nota">Toca un punto para ver los datos de ese sensor</span>}
      </div>
      {aviso ? <p className="vacio mapa-aviso">{aviso}</p> : (
        <>
          {/* Google Maps es dueño de lo que va dentro de la caja: React no pone nada ahí */}
          <div className="mapa-marco">
            <div ref={caja} className="mapa-caja" role="region" aria-label="Mapa con la ubicación y el estado de cada lugar" />
            {!listo && <p className="vacio mapa-cargando">Cargando el mapa…</p>}
          </div>
          <ul className="mapa-leyenda" aria-label="Qué significa cada color">
            {["alarma", "atencion", "normal", "sin-dato"].map((t) => (
              <li key={t}><span className={`punto tono-${t}`} aria-hidden="true" />{PALABRA[t]}
                <span className="nota">{cuenta[t] ?? 0}</span></li>
            ))}
            {tramo && <li><span className="linea-fuga" aria-hidden="true" />Posible fuga</li>}
          </ul>
          {admin && sinUbicacion.length > 0 && (
            <p className="nota mapa-faltan">Sin ubicación en el mapa: {sinUbicacion.join(", ")}.</p>
          )}
        </>
      )}
    </section>
  );
}
