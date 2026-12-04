"""
API del servicio de monitoreo (FastAPI) para el dashboard.

Al arrancar carga los modelos y deja corriendo, en segundo plano, el ciclo que consulta la API de
datos, pasa las lecturas al motor y procesa cada hora cerrada. Los endpoints solo leen el estado
del motor.

  GET /health                           si el servicio está en pie; con clave de API o sesión de administrador,
                                        también los problemas, la versión y los modelos cargados
  GET /docs, /redoc, /openapi.json      documentación de la API (sesión de administrador o clave de API)
  POST /predict/contaminacion           predicción a pedido con lecturas que manda el cliente (422 si faltan
                                        datos); pide la clave de API en el encabezado X-API-Key (401 sin ella)
  POST /predict/fugas                   lo mismo para fugas: probabilidad, alarma, tramo y caudal de más
  GET /api/estado                       hora simulada, conexión, alarma activa, modo de pronóstico
  GET /api/sensores                     estado actual de los sensores (observado, pronóstico, detector)
  GET /api/sensores/{nodo}/serie?horas= serie horaria para graficar (observado, pronóstico, prob. de evento)
  GET /api/red/series?horas=48          series de todos los sensores a la vez (vista general)
  GET /api/alarmas                      alarmas de red (la más reciente primero)
  GET /api/anticipacion                 probabilidad de que empiece cada tipo de evento en 24 h y avisos
  GET /api/fugas?horas=168              probabilidad de fuga por hora, tramo y alarmas de fuga
  GET /api/deriva                       deriva de los datos: la última semana contra el entrenamiento
  GET /api/rendimiento                  F1 de las alarmas en los últimos 7 días e historial diario (RNF-003)
  GET/POST /api/rendimiento/no-detectados  eventos que ocurrieron sin alerta (falsos negativos)
  GET /api/referencias                  norma, tolerancias de la meta y umbral del detector
  GET/PUT /api/lugares                  nombre, zona y ubicación de cada punto de medición y la clave del mapa
                                        (cambiar los nombres: administrador)
  GET /                                 dashboard (React, compilado en frontend/dist)

Uso (desde backend/):  python -m monitoreo.servicio            → http://127.0.0.1:8001
Con CERTIFICADO_TLS y CLAVE_TLS en el .env atiende solo por HTTPS (https://127.0.0.1:8001).
"""

import argparse
import asyncio
import base64
import hashlib
import json
import os
import re
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

import pandas as pd
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from calidad_agua import calidad, metas

from monitoreo import __version__, prediccion, seguridad
from monitoreo import cursor as cursor_
from monitoreo import fuentes_lluvia
from monitoreo import lugares as lugares_
from monitoreo import gestion as gestion_
from monitoreo import rendimiento as rendimiento_
from monitoreo import usuarios as usuarios_
from monitoreo.alertas import Alertas
from monitoreo.cliente_datos import ClienteDatos
from monitoreo.config import Config, RAIZ
from monitoreo.modelos import Modelos, con_registro, firma
from monitoreo.motor import DIAS_LLUVIA, Motor
from monitoreo.trabajadores import Trabajadores

REVISAR_MODELOS_S = 600         # cada cuánto se revisa si hay modelos nuevos en la carpeta
SIN_DATOS_MIN = 60              # minutos sin lecturas nuevas antes de avisar (RNF-002; env SIN_DATOS_MIN)

DIST = RAIZ / "frontend" / "dist"
COOKIE = "sesion"
CACHE_SESION_S = 10             # cuánto se recuerda una sesión sin volver a consultar la base

# ---------------------------------------------------------------------------- cabeceras y tamaño (RNF-004)
LIMITE_CUERPO = 256 * 1024                  # lo más grande que manda el dashboard es una nota de 2000 caracteres
LIMITE_CUERPO_PREDICT = 16 * 1024 * 1024    # /predict/fugas: 8 días de lecturas de toda la red son ~4,2 MB
CSP = ("default-src 'self'; script-src 'self'{scripts}; style-src 'self'; img-src 'self' data:; "
       "font-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; "
       "frame-ancestors 'none'")
# Con GOOGLE_MAPS_CLAVE, el mapa del inicio: los dominios que pide Google Maps (guía de CSP de la Maps
# JavaScript API). El mapa pone estilos en línea, así que style-src lleva 'unsafe-inline'; los
# scripts siguen limitados a este servidor, a las huellas de index.html y a los dominios de Google.
CSP_MAPA = {
    "script-src": "https://*.googleapis.com https://*.gstatic.com *.google.com https://*.ggpht.com "
                  "*.googleusercontent.com blob:",
    "style-src": "'unsafe-inline' https://fonts.googleapis.com",
    "img-src": "https://*.googleapis.com https://*.gstatic.com *.google.com *.googleusercontent.com",
    "font-src": "https://fonts.gstatic.com",
    "connect-src": "https://*.googleapis.com *.google.com https://*.gstatic.com data: blob:",
    "frame-src": "*.google.com",
    "worker-src": "blob:",
}
# Swagger UI y ReDoc (FastAPI) se cargan de cdn.jsdelivr.net y llevan un script en la página
CSP_DOCS = ("default-src 'self'; script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
            "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com; "
            "img-src 'self' data: https://fastapi.tiangolo.com https://cdn.redoc.ly; "
            "font-src 'self' https://fonts.gstatic.com; worker-src 'self' blob:; connect-src 'self'; "
            "object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
CABECERAS = [(b"x-content-type-options", b"nosniff"), (b"x-frame-options", b"DENY"),
             (b"cross-origin-opener-policy", b"same-origin"),
             (b"permissions-policy", b"camera=(), microphone=(), geolocation=(), payment=()")]


def csp_del_tablero(index_html, mapa=False):
    """
    La CSP con la huella (SHA-256) de cada script en línea de index.html: el que pide la sesión y
    los primeros datos mientras baja el JavaScript (RNF-001). Así ese script corre y cualquier otro
    script en línea (uno inyectado, por ejemplo) no. Se calcula del archivo compilado, de modo que
    sigue valiendo si el script cambia. Los saltos de línea van como LF, igual que los cuenta el
    navegador, aunque el archivo tenga CRLF (git en Windows). Con `mapa`, agrega lo que necesita
    Google Maps (CSP_MAPA).
    """
    try:
        html = Path(index_html).read_text(encoding="utf-8")
    except OSError:
        html = ""
    html = html.replace("\r\n", "\n").replace("\r", "\n")
    huellas = [base64.b64encode(hashlib.sha256(s.encode()).digest()).decode()
               for s in re.findall(r"<script>(.*?)</script>", html, flags=re.S)]
    csp = CSP.format(scripts="".join(f" 'sha256-{h}'" for h in huellas))
    return con_mapa(csp) if mapa else csp


def con_mapa(csp):
    """Agrega a cada directiva de la CSP los orígenes de CSP_MAPA (y las que no estaban, al final)."""
    directivas = [d.strip() for d in csp.split(";") if d.strip()]
    nombres = [d.split()[0] for d in directivas]
    for nombre, origenes in CSP_MAPA.items():
        if nombre in nombres:
            i = nombres.index(nombre)
            directivas[i] = f"{directivas[i]} {origenes}"
        else:
            directivas.append(f"{nombre} {origenes}")
    return "; ".join(directivas)


class Proteccion:
    """
    Middleware ASGI (va por fuera de todo lo demás): agrega las cabeceras de seguridad a cada
    respuesta y corta con 413 una solicitud más grande que el límite. Si trae Content-Length se
    decide con eso (el servidor no deja pasar más bytes de los que dice); si llega por partes
    (chunked) se juntan hasta el límite y, si lo pasa, se corta sin leer el resto.
    """

    def __init__(self, app, https=False, csp=None, mapa=False):
        self.app, self.https, self.csp = app, https, csp or CSP.format(scripts="")
        # la clave de Google Maps se restringe por sitio: Google tiene que ver de qué sitio viene la
        # solicitud. Con el mapa se manda solo el origen (sin la ruta) a otros sitios; sin él, nada.
        self.referrer = b"strict-origin-when-cross-origin" if mapa else b"same-origin"

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        ruta = scope["path"]
        limite = LIMITE_CUERPO_PREDICT if ruta.startswith("/predict/") else LIMITE_CUERPO
        csp = CSP_DOCS if ruta in ("/docs", "/redoc") else self.csp
        extra = [*CABECERAS, (b"referrer-policy", self.referrer), (b"content-security-policy", csp.encode())]
        if self.https:
            extra.append((b"strict-transport-security", b"max-age=31536000"))

        async def enviar(m):
            if m["type"] == "http.response.start":
                propias = {k.lower() for k, _ in m.get("headers", [])}
                m["headers"] = [*m.get("headers", []), *[(k, v) for k, v in extra if k not in propias]]
            await send(m)

        async def demasiado_grande():
            error = f"La solicitud es demasiado grande (máximo {limite // 1024} KB)."
            cuerpo = json.dumps({"detail": {"error": error}}, ensure_ascii=False).encode()
            await enviar({"type": "http.response.start", "status": 413,
                          "headers": [(b"content-type", b"application/json"),
                                      (b"content-length", str(len(cuerpo)).encode())]})
            await enviar({"type": "http.response.body", "body": cuerpo})

        cabeceras = dict(scope.get("headers", []))
        largo = cabeceras.get(b"content-length", b"")
        if largo.isdigit():
            if int(largo) > limite:
                return await demasiado_grande()
            return await self.app(scope, receive, enviar)
        if b"chunked" not in cabeceras.get(b"transfer-encoding", b"").lower():
            return await self.app(scope, receive, enviar)
        partes, total = [], 0
        while True:
            m = await receive()
            partes.append(m)
            if m["type"] != "http.request":
                break
            total += len(m.get("body", b""))
            if total > limite:
                return await demasiado_grande()
            if not m.get("more_body"):
                break

        async def repetir():
            return partes.pop(0) if partes else await receive()

        await self.app(scope, repetir, enviar)


# ---------------------------------------------------------------------------- sesiones (CU-00, CU-07)
# Largos máximos: los de las columnas de la base (en PostgreSQL un texto más largo no se guarda) y,
# para las contraseñas, un tope que deja de sobra cualquier contraseña real.
CORREO_MAX, NOMBRE_MAX, CONTRASENA_MAX = 254, 120, usuarios_.MAXIMO_CONTRASENA
NOTA_MAX = 2000                 # alertas_historial.texto
CIERRE_MAX = 1900               # va en el mismo texto, después del resultado ("Falso positivo. …")
NO_DETECTADO_MAX = 1000         # no_detectados.observaciones


class Credenciales(BaseModel):
    correo: str = Field(max_length=CORREO_MAX)
    contrasena: str = Field(max_length=CONTRASENA_MAX)


class CambioContrasena(BaseModel):
    actual: str = Field(max_length=CONTRASENA_MAX)
    nueva: str = Field(max_length=CONTRASENA_MAX)


class UsuarioNuevo(BaseModel):
    nombre: str = Field(max_length=NOMBRE_MAX)
    correo: str = Field(max_length=CORREO_MAX)
    rol: str = Field(max_length=20)
    contrasena: str = Field(max_length=CONTRASENA_MAX)


class CambiosUsuario(BaseModel):
    nombre: str | None = Field(default=None, max_length=NOMBRE_MAX)
    rol: str | None = Field(default=None, max_length=20)
    activo: bool | None = None
    notificar_rojo: bool | None = None
    notificar_amarillo: bool | None = None
    contrasena: str | None = Field(default=None, max_length=CONTRASENA_MAX)


class Nota(BaseModel):
    texto: str = Field(max_length=NOTA_MAX)


class Cierre(BaseModel):
    resultado: str = Field(max_length=20)
    observaciones: str = Field(max_length=CIERRE_MAX)


class Lugar(BaseModel):
    codigo: str = Field(max_length=40)
    nombre: str = Field(max_length=lugares_.NOMBRE_MAX)
    zona: str | None = Field(default=None, max_length=lugares_.ZONA_MAX)


class NombresLugares(BaseModel):
    lugares: list[Lugar] = Field(max_length=500)


class NoDetectado(BaseModel):
    fecha: str = Field(max_length=40)
    tipo: str = Field(max_length=20)
    lugar: str | None = Field(default=None, max_length=300)
    fuente: str = Field(max_length=20)
    observaciones: str = Field(max_length=NO_DETECTADO_MAX)


SIN_SESION = {"id": 0, "nombre": "Sin inicio de sesión", "correo": None, "rol": "administrador",
              "rol_nombre": "Administrador", "activo": True, "debe_cambiar": False}


def _permisos(u):
    return {"gestionar_usuarios": u["rol"] == "administrador",
            "atender_alertas": u["rol"] in ("operador", "administrador")}


def _instalar_sesiones(app, cfg, cuentas):
    """
    Inicio de sesión del dashboard. Todo /api/... pide una sesión vigente (cookie), salvo
    /api/sesion (entrar, salir y ver quién está). /api/usuarios, /api/bitacora y /api/notificaciones
    son solo para el rol administrador; reconocer, anotar y cerrar alertas (POST /api/alertas/...), para
    el operador y el administrador. Con una contraseña temporal solo se puede cambiarla. /health,
    la página del dashboard y /predict (con su clave de API) no cambian. Con INICIO_SESION=no queda todo abierto.
    """
    cache, candado = {}, threading.Lock()

    def origen(request):
        return request.client.host if request.client else None

    def usuario_de(request):
        if not cfg.inicio_sesion:
            return SIN_SESION
        codigo = request.cookies.get(COOKIE)
        if not codigo:
            return None
        with candado:
            c = cache.get(codigo)
            if c and c[1] > time.time():
                return c[0]
        u = cuentas.de_sesion(codigo)
        with candado:
            if u:
                cache[codigo] = (u, time.time() + CACHE_SESION_S)
            else:
                cache.pop(codigo, None)
        return u

    def olvidar():
        with candado:
            cache.clear()

    def error(codigo, mensaje, **extra):
        return JSONResponse(status_code=codigo, content={"detail": {"error": mensaje, **extra}})

    @app.middleware("http")
    async def exigir_sesion(request: Request, call_next):
        ruta = request.url.path
        if ruta.startswith("/api/") and ruta != "/api/sesion":
            u = await run_in_threadpool(usuario_de, request)
            if u is None:
                return error(401, "Inicia sesión para continuar.")
            if u["debe_cambiar"] and ruta != "/api/sesion/contrasena":
                return error(403, "Cambia tu contraseña temporal para continuar.", debe_cambiar=True)
            if ruta.startswith(("/api/usuarios", "/api/bitacora", "/api/notificaciones")) \
                    and u["rol"] != "administrador":
                return error(403, "Esta sección es solo para el administrador.")
            if ruta.startswith(("/api/alertas/", "/api/rendimiento/")) and request.method == "POST" \
                    and not _permisos(u)["atender_alertas"]:
                return error(403, "Solo el operador técnico y el administrador atienden las alertas.")
            if ruta.startswith("/api/lugares") and request.method != "GET" and u["rol"] != "administrador":
                return error(403, "Solo el administrador cambia los nombres de los lugares.")
            request.state.usuario = u
        return await call_next(request)

    def respuesta_usuario(u):
        return {"inicio_sesion": cfg.inicio_sesion, "usuario": u, "permisos": _permisos(u)}

    @app.get("/api/sesion")
    def ver_sesion(request: Request):
        """Quién tiene la sesión abierta (401 si nadie)."""
        u = usuario_de(request)
        if u is None:
            raise HTTPException(401, {"error": "Inicia sesión para continuar."})
        return respuesta_usuario(u)

    @app.post("/api/sesion", responses={401: {"description": "Correo o contraseña incorrectos"},
                                        403: {"description": "Cuenta desactivada"},
                                        429: {"description": "Demasiados intentos fallidos"}})
    def entrar(datos: Credenciales, request: Request, response: Response):
        """Inicia sesión con correo y contraseña; deja la sesión en una cookie (CU-00)."""
        try:
            codigo, u = cuentas.iniciar_sesion(datos.correo, datos.contrasena, origen(request))
        except usuarios_.ErrorUsuarios as e:
            raise HTTPException(e.codigo, {"error": e.mensaje})
        # Secure también detrás de un proxy con HTTPS (Caddy en AWS: uvicorn toma el esquema de
        # X-Forwarded-Proto si FORWARDED_ALLOW_IPS confía en el proxy)
        segura = bool(cfg.certificado_tls) or request.url.scheme == "https"
        response.set_cookie(COOKIE, codigo, max_age=int(usuarios_.DURACION_SESION.total_seconds()), httponly=True,
                            samesite="strict", secure=segura, path="/")
        return respuesta_usuario(u)

    @app.delete("/api/sesion")
    def salir(request: Request, response: Response):
        cuentas.cerrar_sesion(request.cookies.get(COOKIE), origen(request))
        olvidar()
        response.delete_cookie(COOKIE, path="/")
        return {"ok": True}

    @app.post("/api/sesion/contrasena")
    def cambiar_contrasena(datos: CambioContrasena, request: Request):
        u = request.state.usuario
        if not u["correo"]:
            raise HTTPException(400, {"error": "Sin inicio de sesión no hay contraseña que cambiar."})
        try:
            nuevo = cuentas.cambiar_propia(u["id"], datos.actual, datos.nueva, origen(request),
                                           conservar=request.cookies.get(COOKIE))
        except usuarios_.ErrorUsuarios as e:
            raise HTTPException(e.codigo, {"error": e.mensaje})
        olvidar()
        return respuesta_usuario(nuevo)

    @app.get("/api/usuarios")
    def ver_usuarios():
        return {"usuarios": cuentas.lista(), "roles": usuarios_.ROLES,
                "minimo_contrasena": usuarios_.MINIMO_CONTRASENA}

    @app.post("/api/usuarios", status_code=201)
    def crear_usuario(datos: UsuarioNuevo, request: Request):
        try:
            return cuentas.crear(datos.nombre, datos.correo, datos.rol, datos.contrasena,
                                 por=request.state.usuario["correo"], origen=origen(request))
        except usuarios_.ErrorUsuarios as e:
            raise HTTPException(e.codigo, {"error": e.mensaje})

    @app.patch("/api/usuarios/{uid}")
    def modificar_usuario(uid: int, datos: CambiosUsuario, request: Request):
        try:
            r = cuentas.modificar(uid, datos.model_dump(exclude_none=True), por=request.state.usuario["correo"],
                                  origen=origen(request))
        except usuarios_.ErrorUsuarios as e:
            raise HTTPException(e.codigo, {"error": e.mensaje})
        olvidar()
        return r

    @app.get("/api/bitacora")
    def ver_bitacora(limite: int = 100):
        return cuentas.ver_bitacora(max(1, min(limite, 500)))

    return usuario_de


def _instalar_gestion(app, gestion):
    """Gestión de las alertas (CU-06): la lista y el detalle para todos; reconocer, anotar y cerrar
    para el operador y el administrador (lo controla el middleware de sesión)."""

    def quien(request):
        u = request.state.usuario
        return {"correo": u["correo"] or "sin_sesion", "nombre": u["nombre"]}

    def hacer(f, *args):
        try:
            return f(*args)
        except gestion_.ErrorGestion as e:
            raise HTTPException(e.codigo, {"error": e.mensaje})

    @app.get("/api/alertas")
    def ver_alertas(estado: str | None = None, tipo: str | None = None, nodo: str | None = None,
                    desde: str | None = None, hasta: str | None = None, limite: int = 200):
        """Alertas para atender, filtrables por estado (nueva, en_atencion, cerrada o pendientes), tipo
        (alarma, fuga, aviso o riesgo), nodo y fecha de inicio (AAAA-MM-DD). Primero lo pendiente."""
        try:
            return gestion.lista(estado, tipo, nodo, desde, hasta, max(1, min(limite, 500)))
        except ValueError:
            raise HTTPException(422, {"error": "Las fechas van como AAAA-MM-DD."})

    @app.get("/api/alertas/indicadores")
    def ver_indicadores(dias: int = 30):
        return gestion.indicadores(max(1, min(dias, 365)))

    @app.get("/api/alertas/{uid}")
    def ver_alerta(uid: int):
        return hacer(gestion.detalle, uid)

    @app.post("/api/alertas/{uid}/reconocer", responses={409: {"description": "Cerrada o ya la atiende otra persona"}})
    def reconocer(uid: int, request: Request):
        return hacer(gestion.reconocer, uid, quien(request))

    @app.post("/api/alertas/{uid}/notas")
    def anotar(uid: int, datos: Nota, request: Request):
        return hacer(gestion.nota, uid, quien(request), datos.texto)

    @app.post("/api/alertas/{uid}/cerrar")
    def cerrar(uid: int, datos: Cierre, request: Request):
        return hacer(gestion.cerrar, uid, quien(request), datos.resultado, datos.observaciones)


def _instalar_rendimiento(app, rendimiento, hora_datos):
    """F1 de las alarmas en producción (RF-004.2, RNF-003) y los eventos que ocurrieron sin alerta."""
    def hacer(f, *args):
        try:
            return f(*args)
        except gestion_.ErrorGestion as e:
            raise HTTPException(e.codigo, {"error": e.mensaje})

    @app.get("/api/rendimiento")
    def ver_rendimiento():
        """F1 de los últimos días (hora de los datos), cómo se calcula y el historial diario."""
        return rendimiento.resumen(hora_datos())

    @app.get("/api/rendimiento/no-detectados")
    def ver_no_detectados(limite: int = 50):
        return rendimiento.lista_no_detectados(max(1, min(limite, 500)))

    @app.post("/api/rendimiento/no-detectados", status_code=201)
    def registrar_no_detectado(datos: NoDetectado, request: Request):
        u = getattr(request.state, "usuario", SIN_SESION)
        return hacer(rendimiento.registrar_no_detectado, u, datos.fecha, datos.tipo, datos.lugar, datos.fuente,
                     datos.observaciones)


def silenciar_cortes(loop):
    """
    En Windows, asyncio imprime un error largo (ConnectionResetError, WinError 10054) cada vez que un
    cliente corta la conexión de golpe, por ejemplo un navegador que todavía no confía en el
    certificado de prueba. No es una falla del servicio: esos casos se ignoran y lo demás se
    reporta como siempre.
    """
    anterior = loop.get_exception_handler()

    def manejador(lp, contexto):
        if isinstance(contexto.get("exception"), ConnectionResetError):
            return
        if anterior is not None:
            anterior(lp, contexto)
        else:
            lp.default_exception_handler(contexto)

    loop.set_exception_handler(manejador)


def _duracion(segundos):
    """'45 min', '2 h 10 min', '3 días' (para los avisos de datos que no llegan)."""
    minutos = int(round(segundos / 60))
    if minutos < 60:
        return f"{minutos} min"
    if minutos < 48 * 60:
        h, m = divmod(minutos, 60)
        return f"{h} h" + (f" {m} min" if m else "")
    return f"{minutos // (24 * 60)} días"


class Servicio:
    """El motor más el ciclo en segundo plano que lo alimenta desde la API de datos."""

    def __init__(self, cfg, cuentas=None, gestion=None, rendimiento=None, lugares=None):
        self.cfg = cfg
        self.motor = Motor(cfg)
        # la lluvia observada, de la fuente elegida con FUENTE_LLUVIA (RNF-009, fuentes_lluvia.py)
        self.fuente_lluvia = fuentes_lluvia.desde_entorno(cfg.carpeta_modelos)
        self.cliente = fuentes_lluvia.ConLluvia(ClienteDatos(cfg.url_datos), self.fuente_lluvia)
        # correo (SMTP) y Telegram si están configurados; si no, consola. Los destinatarios del correo
        # son los usuarios marcados en la página Usuarios, y cada envío queda en la tabla notificaciones
        self.alertas = Alertas(destinatarios=cuentas.destinatarios if cuentas else None,
                               registro=cuentas.anotar_notificacion if cuentas else None, gestion=gestion,
                               rendimiento=rendimiento,
                               nombres=(lambda: lugares.nombres(self.motor.sensores)) if lugares else None)
        # cola de trabajo persistente (RNF-002): la API de datos guarda las lecturas y el cursor, la
        # última hora procesada; al reiniciar se sigue desde ahí (cursor.py)
        self.cursor = cursor_.Cursor(gestion.motor) if gestion is not None else None
        self.retomado, self.error_cursor = None, None
        self.candado = threading.Lock()
        self.conectado = False
        self.ultimo_error = None
        self.ultimo_ciclo_s = None
        self._parar = threading.Event()
        self.hilo = threading.Thread(target=self._ciclo, daemon=True)
        self.recargas, self.error_recarga, self._ultima_revision = [], None, time.time()
        self.trabajadores, self.error_trabajadores = None, None
        # vigilancia de los datos: si dejan de llegar lecturas se avisa (vigilar_datos)
        self.sin_datos_min = float(os.environ.get("SIN_DATOS_MIN") or SIN_DATOS_MIN)
        self._ultima_vista, self._vista_t, self.sin_datos_desde = None, time.time(), None

    def revisar_modelos(self):
        """
        Si cambiaron los archivos de la carpeta de modelos (un reentrenamiento,
        Modelo_calidad_agua/herramientas/reentrenar.py), carga los nuevos y el motor sigue con
        ellos sin reiniciar el servicio (RF-004.2). Si los nuevos no cargan, o son de otros sensores,
        se sigue con los actuales y queda el error en /health.
        """
        if firma(self.cfg.carpeta_modelos) == self.motor.modelos.firma:
            return False
        try:
            nuevos = Modelos(self.cfg.carpeta_modelos, self.cfg.modo_pronostico)
        except Exception as e:                           # un archivo a medio copiar, una versión vieja...
            self.error_recarga = str(e)[:200]
            return False
        if nuevos.sensores != self.motor.sensores:
            self.error_recarga = f"los modelos nuevos son de otros sensores ({nuevos.sensores}): reinicie el servicio"
            return False
        with self.candado:
            self.motor.modelos = nuevos
        self.recargas.append({"hora": time.strftime("%Y-%m-%d %H:%M:%S"),
                              "modelos": {k: v["sha256"] for k, v in nuevos.version.items()}})
        self.error_recarga = None
        print(f"Modelos nuevos cargados: {self.recargas[-1]['modelos']}")
        return True

    def _ciclo(self):
        while not self._parar.is_set():
            t0 = time.time()
            if t0 - self._ultima_revision >= REVISAR_MODELOS_S:
                self._ultima_revision = t0
                self.revisar_modelos()
            try:
                self.paso()
                self.ultimo_ciclo_s = round(time.time() - t0, 2)
            except Exception as e:                       # la API de datos se cayó o no responde
                self.conectado, self.ultimo_error = False, str(e)[:200]
            self.vigilar_datos()
            self._parar.wait(max(0.2, self.cfg.intervalo_consulta_s - (time.time() - t0)))

    def paso(self):
        """Un ciclo: trae las lecturas nuevas, procesa las horas cerradas, avisa y guarda el cursor."""
        if self.motor.ultima_lectura is None:
            lecturas = self._lecturas_al_arrancar()
        else:
            lecturas = self.cliente.lecturas_desde(self.motor.ultima_lectura)
        self.conectado, self.ultimo_error = True, None
        with self.candado:
            for lec in lecturas:
                self.motor.recibir(lec["fecha"], lec["valores"])
            antes = self.motor.ultima_hora_procesada
            novedades = self.motor.procesar()
            self.alertas.revisar(self.motor, novedades)
            hora = self.motor.ultima_hora_procesada
            if self.cursor is not None and hora is not None and hora != antes:
                self._guardar_cursor(hora)

    def _guardar_cursor(self, hora):
        """Sin base de datos el monitoreo sigue: el cursor se guarda en el siguiente ciclo que pueda."""
        try:
            self.cursor.guardar(hora)
        except Exception as e:
            if self.error_cursor is None:
                print(f"No se pudo guardar el cursor ({type(e).__name__}); se reintenta en cada ciclo", flush=True)
            self.error_cursor = str(e)[:200]
        else:
            self.error_cursor = None

    def vigilar_datos(self, ahora=None):
        """
        Avisa a todos los destinatarios si pasan `sin_datos_min` minutos (reloj de la pared) sin
        lecturas nuevas, porque mientras tanto no se puede detectar nada: la API de datos no responde,
        o responde pero los sensores no mandan. Avisa una sola vez, y otra cuando vuelven los datos.
        """
        ahora = time.time() if ahora is None else ahora
        ultima = self.motor.ultima_lectura
        if ultima is not None and ultima != self._ultima_vista:
            self._ultima_vista, self._vista_t = ultima, ahora
            if self.sin_datos_desde is not None:
                duracion = _duracion(ahora - self.sin_datos_desde)
                self.sin_datos_desde = None
                self.alertas.avisar(
                    f"<b>Vuelven a llegar datos de los sensores</b>\nEstuvieron sin llegar {duracion}. "
                    "Las horas que quedaron pendientes se procesan en orden, sin saltarse ninguna.",
                    "resumen", "ASADA La Lucha · Vuelven a llegar los datos de los sensores")
            return
        if self.sin_datos_desde is not None or ahora - self._vista_t < self.sin_datos_min * 60:
            return
        self.sin_datos_desde = self._vista_t
        causa = (f"la API de datos no responde: {self.ultimo_error}" if not self.conectado
                 else "la API de datos responde, pero no trae lecturas nuevas")
        desde = f"la última es de {pd.Timestamp(ultima):%d/%m/%Y %H:%M}" if ultima is not None \
            else "todavía no ha llegado ninguna"
        duracion = _duracion(ahora - self._vista_t)
        self.alertas.avisar(
            f"<b>No están llegando datos de los sensores</b>\nHace {duracion} que no llega ninguna lectura "
            f"nueva ({desde}); {causa}.\nMientras tanto el sistema no puede detectar eventos. Cuando vuelvan, "
            "las horas pendientes se procesan en orden, sin perder ninguna.",
            "resumen", f"ASADA La Lucha · Sin datos de los sensores desde hace {duracion}")

    def _lecturas_al_arrancar(self):
        """
        Con un cursor guardado, solo las lecturas que hacen falta para seguir después de él (la
        historia que usan los modelos); el motor retoma en la hora siguiente. Si las lecturas de la
        API de datos no llegan hasta el cursor (la fuente empezó de nuevo, como el simulador al
        reiniciarlo), se procesa desde el principio.
        """
        hora = self.cursor.leer() if self.cursor is not None else None
        if hora is not None:
            # la historia que usan los modelos, y 31 días para la lluvia de 30 días de la anticipación
            desde = hora - max(pd.Timedelta(hours=self.cfg.historia_h), pd.Timedelta(days=DIAS_LLUVIA)) \
                + pd.Timedelta(minutes=15)
            lecturas = self.cliente.lecturas_desde(desde)
            if lecturas and pd.Timestamp(lecturas[-1]["fecha"]) >= hora:
                self.motor.reanudar(hora)
                self.retomado = {"despues_de": str(hora), "lecturas": len(lecturas)}
                print(f"Se retoma el procesamiento después de {hora} (cursor guardado)", flush=True)
                return lecturas
            print(f"Las lecturas de la API de datos no llegan hasta {hora}: se procesa desde el principio", flush=True)
        return self.cliente.lecturas_desde(None)

    def iniciar(self):
        if self.cfg.trabajadores_prediccion > 0:
            try:
                self.trabajadores = Trabajadores(self.cfg.carpeta_modelos, self.cfg.modo_pronostico,
                                                 self.cfg.trabajadores_prediccion)
            except Exception as e:                       # sin procesos aparte: /predict en este proceso
                self.error_trabajadores = str(e)[:200]
        self.hilo.start()

    def detener(self):
        self._parar.set()
        if self.trabajadores:
            self.trabajadores.cerrar()

    def predecir(self, tipo, solicitud):
        """
        POST /predict: en un proceso trabajador si los hay (monitoreo/trabajadores.py), con los
        mismos modelos que usa el motor; si no, o si el trabajador falla, en este proceso.
        """
        m, cfg = self.motor.modelos, self.cfg
        if self.trabajadores:
            try:
                return self.trabajadores.atender(tipo, solicitud, getattr(m, "firma", None), cfg.historia_h,
                                                 cfg.umbral_amarillo)
            except prediccion.ErrorEntrada:
                raise
            except Exception as e:                       # un trabajador se cayó o no cargó los modelos
                self.error_trabajadores = f"{type(e).__name__}: {str(e)[:200]}"
        if tipo == "contaminacion":
            return prediccion.predecir(solicitud, m, cfg.historia_h, cfg.umbral_amarillo)
        return prediccion.predecir_fugas(solicitud, m, cfg.historia_h)


def crear_app(cfg=None):
    cfg = cfg or Config()
    estado = {}

    @asynccontextmanager
    async def ciclo_de_vida(_app):
        silenciar_cortes(asyncio.get_running_loop())
        print("Cargando modelos...")
        estado["s"] = Servicio(cfg, cuentas, gestion, rendimiento, lugares)
        estado["s"].iniciar()
        print(f"Servicio de monitoreo listo · modo {cfg.modo_pronostico} · datos desde {cfg.url_datos}")
        al = estado["s"].alertas
        print(f"Alertas: {al.nombre}" + (f" · remitente {al.correo.remitente} por {al.correo.servidor}"
                                         if al.correo else "  (para el correo: SMTP_SERVIDOR, SMTP_USUARIO y "
                                         "SMTP_CONTRASENA en el .env)"))
        claves = len(seguridad.claves_configuradas())
        print(f"Clave de API para /predict: {claves} configurada{'s' if claves != 1 else ''}" if claves else
              "Sin CLAVES_API: /predict/contaminacion responde 503 hasta que se configure una clave")
        print(f"Dashboard: {cfg.esquema}://127.0.0.1:8001" + ("" if DIST.exists() else
              "  (falta compilar el frontend: cd frontend && npm run build)"))
        yield
        estado["s"].detener()

    # la documentación no queda abierta: /docs, /redoc y /openapi.json van abajo, con sesión o clave
    app = FastAPI(title="Monitoreo de calidad de agua", version=__version__, lifespan=ciclo_de_vida,
                  docs_url=None, redoc_url=None, openapi_url=None)
    cuentas = usuarios_.Usuarios(cfg.base_usuarios)
    if cfg.inicio_sesion and not cuentas.hay_usuarios():
        print("Todavía no hay usuarios del dashboard. Crea el primer administrador (desde backend/):\n"
              '  python -m monitoreo.usuarios --crear-admin correo@asada.cr "Nombre"', flush=True)
    gestion = gestion_.GestionAlertas(cfg.base_usuarios)
    lugares = lugares_.Lugares(cfg.base_usuarios)
    rendimiento = rendimiento_.Rendimiento(gestion)
    usuario_de = _instalar_sesiones(app, cfg, cuentas)
    _instalar_gestion(app, gestion)

    def ve_detalle(request):
        """El detalle de /health y la documentación: con una clave de API o con sesión de administrador."""
        if seguridad.clave_valida(request.headers.get(seguridad.ENCABEZADO)):
            return True
        u = usuario_de(request)
        return u is not None and u["rol"] == "administrador" and not u["debe_cambiar"]

    def hora_datos():
        """La última hora procesada (las alertas van con la hora de los datos), o la de ahora."""
        s = estado.get("s")
        hora = s.motor.ultima_hora_procesada if s is not None else None
        return hora if hora is not None else pd.Timestamp.now().floor("h")
    _instalar_rendimiento(app, rendimiento, hora_datos)
    # en desarrollo el dashboard corre en el servidor de Vite (puerto 5173)
    app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
                       allow_methods=["GET"], allow_headers=["*"])
    # RNF-001 (LCP ≤ 2,5 s en Fast 3G): el dashboard y las respuestas JSON van comprimidos (el
    # JavaScript pasa de ~230 KB a ~75 KB), y los archivos de assets/, que llevan un hash en el
    # nombre, se guardan en el navegador por un año: cambian de nombre cuando cambian.
    app.add_middleware(GZipMiddleware, minimum_size=1000)
    app.add_middleware(Proteccion, https=bool(cfg.certificado_tls),      # el último agregado queda por fuera
                       csp=csp_del_tablero(DIST / "index.html", mapa=bool(cfg.google_maps_clave)),
                       mapa=bool(cfg.google_maps_clave))

    @app.middleware("http")
    async def guardar_assets(request: Request, call_next):
        r = await call_next(request)
        if request.url.path.startswith("/assets/") and r.status_code == 200:
            r.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        elif request.url.path == "/":
            r.headers["Cache-Control"] = "no-cache"          # index.html: siempre la versión nueva
        return r

    # errores de validación en español y con la ubicación del campo (RF-003.1, RNF-010)
    MENSAJES = {"missing": "falta este campo", "float_parsing": "debe ser un número o null",
                "float_type": "debe ser un número o null", "datetime_from_date_parsing": "no es una fecha válida",
                "datetime_parsing": "no es una fecha válida", "datetime_type": "no es una fecha válida",
                "list_type": "debe ser una lista", "dict_type": "debe ser un objeto",
                "too_short": "no puede estar vacío", "json_invalid": "el cuerpo no es JSON válido",
                "string_too_long": "es demasiado largo",
                "model_attributes_type": "debe ser un objeto JSON", "string_type": "debe ser texto"}

    @app.exception_handler(RequestValidationError)
    async def error_validacion(_req: Request, exc: RequestValidationError):
        detalles = []
        for e in exc.errors()[:20]:
            donde = ".".join(str(x) for x in e.get("loc", ()) if x != "body") or "cuerpo"
            detalles.append(f"{donde}: {MENSAJES.get(e.get('type'), e.get('msg'))}")
        return JSONResponse(status_code=422, content={"detail": {
            "error": "La solicitud no tiene el formato esperado.", "detalles": detalles}})

    con_clave = Depends(seguridad.exigir_clave(seguridad.RegistroAccesos(cfg.carpeta_registros)))

    def servicio():
        if "s" not in estado:
            raise HTTPException(503, "El servicio todavía está cargando los modelos")
        return estado["s"]

    @app.get("/health")
    def salud(request: Request):
        """
        200 con estado "ok" si todo funciona, o "degradado" si el servicio está en pie pero no
        llegan datos o falla el pronóstico o la fuente de la lluvia. Mientras carga los
        modelos el puerto todavía no responde. Para Docker y para monitoreo externo. Sin clave de
        API ni sesión de administrador solo dice el estado; con ellas, también los problemas, la
        versión y los modelos.
        """
        detalle = ve_detalle(request)
        if "s" not in estado:
            return JSONResponse(status_code=503, content={"estado": "iniciando", **(
                {"version": __version__, "detalle": "cargando los modelos"} if detalle else {})})
        s = estado["s"]
        with s.candado:
            e = s.motor.estado()
            m = s.motor.modelos
        problemas = []
        if not s.conectado:
            problemas.append("sin conexión con la API de datos" + (f": {s.ultimo_error}" if s.ultimo_error else ""))
        if s.sin_datos_desde is not None:
            problemas.append(f"sin lecturas nuevas desde hace {_duracion(time.time() - s.sin_datos_desde)}")
        if s.error_cursor:
            problemas.append(f"no se pudo guardar el cursor en la base de datos: {s.error_cursor}")
        if e["error_pronostico_lluvia"]:
            problemas.append(f"pronóstico de lluvia: {e['error_pronostico_lluvia']}")
        if s.fuente_lluvia.error:
            problemas.append(f"lluvia observada ({s.fuente_lluvia.nombre}): {s.fuente_lluvia.error}")
        otra_lluvia = fuentes_lluvia.diferencia(s.fuente_lluvia, s.cfg.carpeta_modelos)
        if otra_lluvia:
            problemas.append(otra_lluvia)
        if s.error_recarga:
            problemas.append(f"modelos nuevos sin cargar: {s.error_recarga}")
        if s.error_trabajadores:
            problemas.append(f"/predict en el proceso del servicio: {s.error_trabajadores}")
        if not detalle:
            return {"estado": "degradado" if problemas else "ok"}
        return {"estado": "degradado" if problemas else "ok", "problemas": problemas,
                "version": __version__,
                "modelos": {**con_registro(s.cfg.carpeta_modelos, m.version), "modo": m.modo,
                            "por_parametro": m.elegido, "umbral_detector": m.umbral},
                "pronostico_lluvia": e["pronostico_lluvia"],
                "lluvia_observada": {**s.fuente_lluvia.estado(),
                                     "modelos_entrenados_con": fuentes_lluvia.entrenados_con(s.cfg.carpeta_modelos)},
                "conectado_a_datos": s.conectado,
                "ultima_hora_procesada": e["ultima_hora_procesada"],
                "alertas": s.alertas.nombre,
                "procesos_prediccion": s.trabajadores.cuantos if s.trabajadores else 0,
                "recargas_de_modelos": s.recargas[-5:]}

    @app.post("/predict/contaminacion", dependencies=[con_clave],
              responses={401: {"description": "Clave de API ausente o inválida"},
                         422: {"description": "Faltan datos o no tienen el formato esperado"},
                         503: {"description": "El servicio no tiene claves de API configuradas"}})
    def predecir_contaminacion(solicitud: prediccion.SolicitudContaminacion):
        """
        Probabilidad de evento de contaminación por sensor para la última hora cerrada, pronóstico a
        24 h de cloro, turbidez y pH, y nivel de riesgo (verde, amarillo, rojo). Recibe las lecturas
        de 15 min de toda la red de al menos las últimas 98 h, en el formato que los sensores le
        mandan a la API de datos. Responde 422 con el detalle si faltan columnas, lecturas o datos.
        """
        s = servicio()
        try:
            r = s.predecir("contaminacion", solicitud)
        except prediccion.ErrorEntrada as e:
            raise HTTPException(422, {"error": e.error, "detalles": e.detalles})
        prediccion.guardar(s.motor.carpeta_sesion, r)
        return r

    @app.post("/predict/fugas", dependencies=[con_clave],
              responses={401: {"description": "Clave de API ausente o inválida"},
                         422: {"description": "Faltan datos o no tienen el formato esperado"},
                         503: {"description": "El servicio no tiene claves de API configuradas"}})
    def predecir_fugas(solicitud: prediccion.SolicitudContaminacion):
        """
        Probabilidad de fuga en la última hora cerrada, alarma confirmada, tramo más probable (entre
        qué dos sensores) y caudal de más que entrega la fuente. Recibe las mismas lecturas que
        /predict/contaminacion. Responde 422 con el detalle si faltan datos.
        """
        s = servicio()
        try:
            return s.predecir("fugas", solicitud)
        except prediccion.ErrorEntrada as e:
            raise HTTPException(422, {"error": e.error, "detalles": e.detalles})

    @app.get("/api/notificaciones")
    def ver_notificaciones(limite: int = 30):
        """Para el administrador: si el correo está configurado, cuántos reciben cada nivel y los
        últimos envíos (CU-04 y CU-07)."""
        al = estado["s"].alertas if "s" in estado else None
        c = al.correo if al else None
        return {"correo": {"configurado": c is not None, **(c.descripcion() if c else {})},
                "canales": al.estado()["canales"] if al else {},
                "destinatarios": {n: len(cuentas.destinatarios(n)) for n in ("rojo", "amarillo")},
                "ultimas": cuentas.ver_notificaciones(max(1, min(limite, 200)))}

    @app.post("/api/notificaciones/prueba",
              responses={409: {"description": "El correo no está configurado"},
                         502: {"description": "El servidor de correo no aceptó el envío"}})
    async def probar_correo(request: Request):
        """Manda un correo de prueba al administrador que lo pide."""
        s = servicio()
        if s.alertas.correo is None:
            raise HTTPException(409, {"error": "El envío por correo no está configurado: faltan SMTP_SERVIDOR, "
                                               "SMTP_USUARIO y SMTP_CONTRASENA en el .env del servicio."})
        para = request.state.usuario["correo"]
        if not para:
            raise HTTPException(409, {"error": "Con INICIO_SESION=no no hay a quién mandarlo: usa "
                                               "python -m monitoreo.correo --prueba tu@correo."})
        error = await run_in_threadpool(s.alertas.probar_correo, para)
        if error:
            raise HTTPException(502, {"error": error})
        return {"enviado_a": para}

    @app.get("/api/fugas")
    def ver_fugas(horas: int = 168):
        s = servicio()
        with s.candado:
            if getattr(s.motor.modelos, "fugas", None) is None:
                return {"disponible": False, "hora": None, "actual": None, "serie": [], "fugas": [], "tramos": []}
            return {"disponible": True, **s.motor.resumen_fugas(max(6, min(horas, 336)))}

    @app.get("/api/deriva")
    def ver_deriva():
        """Deriva de los datos: cada lectura de la última semana contra el entrenamiento (PSI)."""
        s = servicio()
        with s.candado:
            if getattr(s.motor.modelos, "deriva", None) is None:
                return {"disponible": False}
            return {"disponible": True, **(s.motor.ultima_deriva or {"hora": None, "columnas": []}),
                    "criterio": "PSI < 0,10 estable · 0,10 a 0,25 vigilar · > 0,25 deriva"}

    @app.get("/api/estado")
    def ver_estado():
        s = servicio()
        with s.candado:
            e = s.motor.estado()
            abierta = s.motor.lista_alarmas()[-1] if s.motor.alarma_abierta else None
            en_alarma = sum(1 for x in s.motor.resumen_sensores() if x["en_alarma"])
        return {**e, "conectado_a_datos": s.conectado, "error": s.ultimo_error, "retomado": s.retomado,
                "sin_datos_desde": (None if s.sin_datos_desde is None
                                    else time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(s.sin_datos_desde))),
                "duracion_ultimo_ciclo_s": s.ultimo_ciclo_s, "sensores_en_alarma": en_alarma,
                "alarma_abierta": abierta, "sensores": len(s.motor.sensores), "alertas": s.alertas.estado()}

    @app.get("/api/sensores")
    def ver_sensores():
        s = servicio()
        with s.candado:
            return s.motor.resumen_sensores()

    @app.get("/api/sensores/{nodo}/serie")
    def ver_serie(nodo: str, horas: int = 72):
        s = servicio()
        if nodo not in s.motor.sensores:
            raise HTTPException(404, f"No existe el sensor {nodo}")
        with s.candado:
            return s.motor.serie_sensor(nodo, max(6, min(horas, 168)))

    @app.get("/api/red/series")
    def ver_series_red(horas: int = 48):
        s = servicio()
        with s.candado:
            return s.motor.series_red(max(6, min(horas, 168)))

    @app.get("/api/alarmas")
    def ver_alarmas():
        s = servicio()
        with s.candado:
            return list(reversed(s.motor.lista_alarmas()))

    @app.get("/api/anticipacion")
    def ver_anticipacion():
        s = servicio()
        with s.candado:
            if getattr(s.motor.modelos, "anticipacion", None) is None:
                return {"disponible": False, "hora": None, "tipos": [], "avisos": []}
            return {"disponible": True, **s.motor.resumen_anticipacion(),
                    "avisos": list(reversed(s.motor.lista_avisos()))}

    @app.get("/api/referencias")
    def ver_referencias():
        s = servicio()
        return {"norma": calidad.NORMA, "tolerancia": metas.TOLERANCIA, "meta_pct": metas.META_PCT,
                "umbral_detector": s.motor.modelos.umbral, "confirmar_h": s.motor.modelos.confirmar_h}

    @app.get("/api/lugares")
    def ver_lugares():
        """Nombre y zona de cada punto de medición (vista sencilla). `propio`: lo puso el administrador."""
        s = servicio()
        return {"lugares": lugares.lista(s.motor.sensores), "nombre_max": lugares_.NOMBRE_MAX,
                "zona_max": lugares_.ZONA_MAX, "mapa": {"clave": cfg.google_maps_clave}}

    @app.put("/api/lugares")
    def guardar_lugares(datos: NombresLugares, request: Request):
        """Para el administrador: cambia los nombres de los lugares (página Lugares)."""
        s = servicio()
        u = request.state.usuario
        try:
            nuevos = lugares.guardar([x.model_dump() for x in datos.lugares], s.motor.sensores, por=u["correo"])
        except lugares_.ErrorLugares as e:
            raise HTTPException(e.codigo, {"error": e.mensaje})
        cuentas.anotar("lugares_modificados", u["correo"], f"{len(datos.lugares)} lugares", request.client.host
                       if request.client else None)
        return {"lugares": nuevos, "nombre_max": lugares_.NOMBRE_MAX, "zona_max": lugares_.ZONA_MAX}

    def solo_con_detalle(request):
        if not ve_detalle(request):
            raise HTTPException(401, {"error": "La documentación de la API es para el administrador: inicia sesión en "
                                               "el tablero con una cuenta de administrador, o pide /openapi.json "
                                               f"con la clave de API en el encabezado {seguridad.ENCABEZADO}."})

    @app.get("/openapi.json", include_in_schema=False)
    def esquema_api(request: Request):
        solo_con_detalle(request)
        return JSONResponse(app.openapi())

    @app.get("/docs", include_in_schema=False)
    def documentacion(request: Request):
        solo_con_detalle(request)
        return get_swagger_ui_html(openapi_url="/openapi.json", title=f"{app.title} · API")

    @app.get("/redoc", include_in_schema=False)
    def documentacion_redoc(request: Request):
        solo_con_detalle(request)
        return get_redoc_html(openapi_url="/openapi.json", title=f"{app.title} · API")

    if DIST.exists():
        app.mount("/assets", StaticFiles(directory=DIST / "assets"), name="assets")

        @app.get("/")
        def dashboard():
            return FileResponse(DIST / "index.html")

    return app


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--modo", choices=["combinado", "arboles"], default=None)
    ap.add_argument("--puerto", type=int, default=8001)
    ap.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"),
                    help="dirección donde atender (0.0.0.0 dentro de Docker)")
    args = ap.parse_args()
    cfg = Config()
    if args.modo:
        cfg.modo_pronostico = args.modo
    seguridad.servidor(crear_app(cfg), args.host, args.puerto, cfg.certificado_tls, cfg.clave_tls,
                       log_level="warning").run()
