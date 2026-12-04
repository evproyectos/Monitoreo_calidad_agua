"""
Nombres de los lugares de medición (vista sencilla del tablero y mensajes de alerta).

Cada sensor tiene un código de la red (J280, J101…) que no dice nada a quien vive en la comunidad.
Aquí se guarda, para cada código, el nombre del lugar ("Escuela") y una zona o referencia
("Centro"). El administrador los cambia desde el tablero (página Lugares); mientras no lo haga, se
usan los nombres de ejemplo de EJEMPLOS, y los sensores que no están ahí se muestran con su código.

Los códigos siguen guardados en las alertas: el nombre se pone al mostrarlas o al enviarlas, así un
cambio de nombre vale también para las alertas de antes.

Se guarda en la misma base que los usuarios (BASE_USUARIOS: PostgreSQL en Docker o SQLite).

La ubicación de cada punto (COORDENADAS) es fija: la usa el mapa del inicio. Un sensor sin
coordenadas sigue en la lista del inicio, pero no aparece en el mapa.
"""

import html
import re
import threading
from datetime import datetime

from sqlalchemy import Column, DateTime, MetaData, String, Table, create_engine, delete, insert, select

NOMBRE_MAX, ZONA_MAX = 60, 80
# Los 10 puntos propuestos para los sensores (Puntos_Sensores_por_Comunidad, 04/12/2026): en cada
# comunidad de la ASADA, P1 = cabecera (donde entra el agua) y P2 = extremo (final de la calle más
# lejana). La red de prueba (D-Town) no es la de la ASADA: cada sensor de la red de prueba se asignó
# a un punto por su distancia a la fuente por tubería, y las parejas de sensores de los tramos de
# fuga quedaron en comunidades vecinas o en la misma comunidad (El Molino y La Vega).
# Nombre del lugar y zona (comunidad); el administrador los cambia en la página Lugares.
EJEMPLOS = {
    "J280": ("Tanque San Pedro", "San Pedro · salida del tanque"),
    "J101": ("Escuela El Futuro", "La Lucha · extremo"),
    "J439": ("Tanque Jabillos", "Jabillos · cabecera"),
    "J1058": ("Vía 738, extremo oeste", "San Pedro · extremo"),
    "J345": ("EBAIS La Lucha", "La Lucha · cabecera"),
    "J144": ("Final de Calle Jabillos", "Jabillos · extremo"),
    "J237": ("Escuela El Molino", "El Molino · cabecera"),
    "J69": ("Calle El Molino Oeste", "El Molino · extremo"),
    "J284": ("Escuela de La Vega", "La Vega · cabecera"),
    "J224": ("Final de Calle La Vega", "La Vega · extremo"),
}

# ubicación de cada punto de medición (latitud, longitud en grados, WGS 84) para el mapa del inicio.
# Los extremos salen de las calles de OpenStreetMap (falta confirmarlos con el fontanero) y la del
# tanque Jabillos es la del caserío (falta tomarla con GPS en el sitio).
COORDENADAS = {
    "J280": (10.373985, -84.558427),
    "J101": (10.366546, -84.549932),
    "J439": (10.3785, -84.5446),
    "J1058": (10.370904, -84.575076),
    "J345": (10.355302, -84.570287),
    "J144": (10.365785, -84.536789),
    "J237": (10.405590, -84.526622),
    "J69": (10.425260, -84.531069),
    "J284": (10.421582, -84.523891),
    "J224": (10.432916, -84.533681),
}

meta = MetaData()
lugares = Table(
    "lugares", meta,
    Column("codigo", String(40), primary_key=True),
    Column("nombre", String(NOMBRE_MAX), nullable=False),
    Column("zona", String(ZONA_MAX)),
    Column("actualizado", DateTime, nullable=False),
    Column("por", String(254)),
)


class ErrorLugares(Exception):
    def __init__(self, mensaje, codigo=400):
        super().__init__(mensaje)
        self.mensaje, self.codigo = mensaje, codigo


class Lugares:
    def __init__(self, url):
        opciones = {"connect_args": {"check_same_thread": False}} if url.startswith("sqlite") else {}
        self.motor = create_engine(url, pool_pre_ping=True, **opciones)
        meta.create_all(self.motor)
        self._candado = threading.Lock()
        self._guardados = None                          # código -> (nombre, zona); None: leer la base

    def _leer(self):
        with self._candado:
            if self._guardados is None:
                with self.motor.connect() as c:
                    self._guardados = {f.codigo: (f.nombre, f.zona or "") for f in c.execute(select(lugares))}
            return dict(self._guardados)

    def lista(self, codigos):
        """Nombre y zona de cada sensor, en el orden de `codigos`. `propio` dice si lo puso el
        administrador (o si es el de ejemplo o el código)."""
        guardados = self._leer()
        out = []
        for c in codigos:
            if c in guardados:
                nombre, zona = guardados[c]
            else:
                nombre, zona = EJEMPLOS.get(c, (c, ""))
            lat, lon = COORDENADAS.get(c, (None, None))
            out.append({"codigo": c, "nombre": nombre, "zona": zona, "propio": c in guardados, "lat": lat, "lon": lon})
        return out

    def nombres(self, codigos):
        """Código -> nombre, para los mensajes de alerta."""
        return {x["codigo"]: x["nombre"] for x in self.lista(codigos)}

    def guardar(self, cambios, codigos, por=None):
        """Guarda los nombres de los lugares. `cambios`: [{codigo, nombre, zona}]; `codigos`: los
        sensores que existen. Devuelve la lista nueva."""
        validos = set(codigos)
        filas = {}
        for x in cambios:
            codigo = str(x.get("codigo", "")).strip()
            if codigo not in validos:
                raise ErrorLugares(f"No hay ningún sensor {codigo}.")
            nombre = " ".join(str(x.get("nombre") or "").split())
            zona = " ".join(str(x.get("zona") or "").split())
            if not nombre:
                raise ErrorLugares(f"Falta el nombre del lugar del sensor {codigo}.")
            if len(nombre) > NOMBRE_MAX or len(zona) > ZONA_MAX:
                raise ErrorLugares(f"El nombre va hasta {NOMBRE_MAX} caracteres y la zona hasta {ZONA_MAX}.")
            filas[codigo] = (nombre, zona)
        actuales = {x["codigo"]: x["nombre"] for x in self.lista(codigos)}
        actuales.update({c: n for c, (n, _) in filas.items()})
        vistos = {}
        for codigo, nombre in actuales.items():
            otro = vistos.setdefault(nombre.casefold(), codigo)
            if otro != codigo:
                raise ErrorLugares(f"Dos lugares no pueden llamarse igual: «{nombre}» ({otro} y {codigo}).")
        ahora = datetime.now()
        with self._candado, self.motor.begin() as c:
            if filas:
                c.execute(delete(lugares).where(lugares.c.codigo.in_(list(filas))))
                c.execute(insert(lugares), [{"codigo": k, "nombre": n, "zona": z or None, "actualizado": ahora,
                                             "por": por} for k, (n, z) in filas.items()])
            self._guardados = None
        return self.lista(codigos)


def con_nombres(texto, nombres, escapar=True):
    """Cambia cada código de sensor del texto por «Nombre (código)». Con `escapar` el nombre va
    escapado para HTML (los mensajes de correo y Telegram son HTML)."""
    otros = {c: n for c, n in (nombres or {}).items() if n and n != c}
    if not texto or not otros:
        return texto
    patron = re.compile(r"(?<![\w-])(" + "|".join(re.escape(c) for c in sorted(otros, key=len, reverse=True))
                        + r")(?![\w-])")
    return patron.sub(lambda m: f"{html.escape(otros[m.group(1)]) if escapar else otros[m.group(1)]} ({m.group(1)})",
                      texto)
