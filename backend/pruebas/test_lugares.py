"""Nombres de los lugares de medición (lugares.py y /api/lugares)."""

import time

import pytest
from fastapi.testclient import TestClient

from conftest import ModelosFalsos, configuracion
from monitoreo import alertas
from monitoreo import lugares as lg
from monitoreo import servicio as srv
from monitoreo import usuarios as us
from monitoreo.motor import Motor

CLAVE = "una-clave-larga-1"
CODIGOS = ["J280", "J10", "J101"]


@pytest.fixture
def lugares(tmp_path):
    return lg.Lugares(f"sqlite:///{tmp_path / 'lugares.db'}")


def test_sin_cambios_usa_los_ejemplos_y_si_no_el_codigo(lugares):
    lista = lugares.lista(CODIGOS)
    assert [x["codigo"] for x in lista] == CODIGOS                       # en el orden pedido
    assert lista[0] == {"codigo": "J280", "nombre": "Tanque San Pedro", "zona": "San Pedro · salida del tanque",
                        "propio": False, "lat": 10.373985, "lon": -84.558427}
    assert lista[1]["nombre"] == "J10" and lista[1]["zona"] == ""        # sin ejemplo: el código


def test_el_administrador_cambia_los_nombres(lugares):
    lugares.guardar([{"codigo": "J10", "nombre": "  Pulpería   La Esquina ", "zona": "Centro"}], CODIGOS, por="a@b.cr")
    por_codigo = {x["codigo"]: x for x in lugares.lista(CODIGOS)}
    assert por_codigo["J10"] == {"codigo": "J10", "nombre": "Pulpería La Esquina", "zona": "Centro", "propio": True,
                                 "lat": None, "lon": None}
    assert lugares.nombres(CODIGOS)["J280"] == "Tanque San Pedro"
    # en otra instancia (otro proceso, o al reiniciar) sigue igual
    otra = lg.Lugares(str(lugares.motor.url))
    assert otra.nombres(CODIGOS)["J10"] == "Pulpería La Esquina"


@pytest.mark.parametrize("cambio, mensaje", [
    ({"codigo": "J999", "nombre": "X"}, "No hay ningún sensor J999"),
    ({"codigo": "J10", "nombre": "   "}, "Falta el nombre"),
    ({"codigo": "J10", "nombre": "x" * (lg.NOMBRE_MAX + 1)}, "hasta"),
    ({"codigo": "J10", "nombre": "escuela el futuro"}, "no pueden llamarse igual"),  # J101 ya es «Escuela El Futuro»
])
def test_validaciones(lugares, cambio, mensaje):
    with pytest.raises(lg.ErrorLugares, match=mensaje):
        lugares.guardar([cambio], CODIGOS)


def test_la_ubicacion_de_cada_lugar_para_el_mapa(lugares, monkeypatch):
    """Las coordenadas son fijas (COORDENADAS); un sensor sin ellas queda fuera del mapa (lat y lon None)."""
    monkeypatch.setattr(lg, "COORDENADAS", {"J280": (10.0123, -84.5678)})
    por_codigo = {x["codigo"]: x for x in lugares.lista(CODIGOS)}
    assert (por_codigo["J280"]["lat"], por_codigo["J280"]["lon"]) == (10.0123, -84.5678)
    assert por_codigo["J101"]["lat"] is None and por_codigo["J101"]["lon"] is None


def test_los_diez_puntos_de_la_red_tienen_nombre_y_ubicacion():
    """Los 10 sensores del sistema: cada uno con su lugar de ejemplo y sus coordenadas en la zona de la ASADA."""
    assert set(lg.EJEMPLOS) == set(lg.COORDENADAS) and len(lg.COORDENADAS) == 10
    assert len({n for n, _ in lg.EJEMPLOS.values()}) == 10                # sin nombres repetidos
    for lat, lon in lg.COORDENADAS.values():
        assert 10.3 < lat < 10.5 and -84.6 < lon < -84.5                  # La Lucha, San Carlos


def test_codigos_por_nombres_en_los_mensajes():
    n = {"J10": "Plaza", "J101": "Escuela <norte>", "J280": "J280"}
    assert lg.con_nombres("Cloro bajo en J10 y J101; J1010 no existe", n) == \
        "Cloro bajo en Plaza (J10) y Escuela &lt;norte&gt; (J101); J1010 no existe"
    assert lg.con_nombres("Sensores J10, J280", n, escapar=False) == "Sensores Plaza (J10), J280"
    assert lg.con_nombres("sin sensores", n) == "sin sensores" and lg.con_nombres(None, n) is None


def test_las_alertas_salen_con_el_nombre_del_lugar():
    class Canal:
        nombre = "prueba"

        def __init__(self):
            self.avisos = []

        def enviar(self, aviso):
            self.avisos.append(aviso)
            return ["alguien"]
    canal = Canal()
    al = alertas.Alertas(canal=canal, nombres=lambda: {"J10": "Plaza"})
    al.avisar("<b>Cloro bajo en J10</b>\nRevisar la dosis", asunto="Alerta roja: cloro bajo en J10")
    for _ in range(200):
        if canal.avisos:
            break
        time.sleep(0.01)
    assert canal.avisos[0].texto.startswith("<b>Cloro bajo en Plaza (J10)</b>")
    assert canal.avisos[0].asunto == "Alerta roja: cloro bajo en Plaza (J10)"


# ---------------------------------------------------------------------------- por la API
@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_TOKEN", raising=False)
    monkeypatch.setattr(srv, "Motor", lambda cfg: Motor(cfg, ModelosFalsos(), registrar=False))
    monkeypatch.setattr(srv, "ClienteDatos", lambda url: type("D", (), {"lecturas_desde": lambda self, d=None: []})())
    cfg = configuracion(tmp_path, inicio_sesion=True)
    cuentas = us.Usuarios(cfg.base_usuarios)
    cuentas.crear("Admin", "admin@asada.cr", "administrador", CLAVE, debe_cambiar=False)
    cuentas.crear("Beto", "beto@asada.cr", "junta", CLAVE, debe_cambiar=False)
    with TestClient(srv.crear_app(cfg)) as c:
        c.cuentas = cuentas
        yield c


def entrar(c, correo):
    assert c.post("/api/sesion", json={"correo": correo, "contrasena": CLAVE}).status_code == 200


def test_todos_ven_los_lugares_y_solo_el_administrador_los_cambia(api):
    entrar(api, "beto@asada.cr")
    r = api.get("/api/lugares")
    assert r.status_code == 200
    assert {x["codigo"]: x["nombre"] for x in r.json()["lugares"]}["J280"] == "Tanque San Pedro"
    cambio = {"lugares": [{"codigo": "J10", "nombre": "Plaza", "zona": "Centro"}]}
    assert api.put("/api/lugares", json=cambio).status_code == 403
    entrar(api, "admin@asada.cr")
    r = api.put("/api/lugares", json=cambio)
    assert r.status_code == 200 and {x["codigo"]: x["nombre"] for x in r.json()["lugares"]}["J10"] == "Plaza"
    assert api.cuentas.ver_bitacora()[0]["accion"] == "lugares_modificados"
    r = api.put("/api/lugares", json={"lugares": [{"codigo": "J10", "nombre": "x" * 61}]})
    assert r.status_code == 422
    r = api.put("/api/lugares", json={"lugares": [{"codigo": "NO", "nombre": "Otro"}]})
    assert r.status_code == 400 and "No hay ningún sensor" in r.json()["detail"]["error"]


def test_la_clave_del_mapa_va_con_los_lugares(api):
    """Sin GOOGLE_MAPS_CLAVE el tablero recibe clave None (el panel avisa que falta)."""
    entrar(api, "beto@asada.cr")
    assert api.get("/api/lugares").json()["mapa"] == {"clave": None}


def test_con_clave_del_mapa(tmp_path, monkeypatch):
    """Con la clave, /api/lugares la entrega a quien tiene sesión y la CSP deja cargar Google Maps."""
    monkeypatch.delenv("TELEGRAM_TOKEN", raising=False)
    monkeypatch.setattr(srv, "Motor", lambda cfg: Motor(cfg, ModelosFalsos(), registrar=False))
    monkeypatch.setattr(srv, "ClienteDatos", lambda url: type("D", (), {"lecturas_desde": lambda self, d=None: []})())
    cfg = configuracion(tmp_path, inicio_sesion=True, google_maps_clave="clave-de-mapa-de-prueba")
    us.Usuarios(cfg.base_usuarios).crear("Beto", "beto@asada.cr", "junta", CLAVE, debe_cambiar=False)
    with TestClient(srv.crear_app(cfg)) as c:
        assert c.get("/api/lugares").status_code == 401                 # sin sesión, ni la clave ni los lugares
        entrar(c, "beto@asada.cr")
        r = c.get("/api/lugares")
        assert r.json()["mapa"] == {"clave": "clave-de-mapa-de-prueba"}
        csp = r.headers["content-security-policy"]
        assert "https://*.googleapis.com" in csp and "frame-src *.google.com" in csp
        assert "frame-ancestors 'none'" in csp and "object-src 'none'" in csp
        # la clave se restringe por sitio: a Google le llega el origen (no la ruta)
        assert r.headers["referrer-policy"] == "strict-origin-when-cross-origin"
