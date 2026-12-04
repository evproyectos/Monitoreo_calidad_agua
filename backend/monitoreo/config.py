"""
Configuración del servicio. Cada valor se puede cambiar con una variable de entorno.

  URL_DATOS          API de datos de los sensores           (por defecto http://127.0.0.1:8000)
  CARPETA_MODELOS    modelos entrenados                     (por defecto: modelos/ del proyecto de modelos)
  MODO_PRONOSTICO    "combinado" (árboles + LSTM) o "arboles" (sin TensorFlow)
  CARPETA_REGISTROS  CSV de cada sesión                     (por defecto registros/ de este proyecto)
  FUENTE_PRONOSTICO  pronóstico de lluvia: "archivo" (pronósticos pasados, para los datos del
                     emisor) u "open-meteo" (pronóstico vigente, para sensores reales)
  FUENTE_LLUVIA      lluvia observada: "lecturas" (viene en las lecturas, como la manda el simulador)
                     u "open-meteo" (se consulta para cada hora; los sensores reales no miden lluvia).
                     Por defecto, la misma con que se entrenaron los modelos (fuente_lluvia.json en
                     la carpeta de modelos). Ver monitoreo/fuentes_lluvia.py (RNF-009)
  LLUVIA_MODELOS     modelos meteorológicos de Open-Meteo para esa lluvia (separados por comas)
  OPEN_METEO_API_KEY clave de un plan pagado de Open-Meteo (sin ella, la API gratuita)
  CERTIFICADO_TLS,   certificado y clave (PEM) para atender por HTTPS; rutas absolutas o
  CLAVE_TLS          relativas a la raíz del proyecto (ver monitoreo/seguridad.py)
  BASE_DE_DATOS      URL de SQLAlchemy donde guardar también los resultados de cada hora (p. ej.
                     postgresql://usuario:clave@servidor/monitoreo); vacía = solo los CSV
  BASE_USUARIOS      dónde guardar usuarios, sesiones y bitácora del dashboard (por defecto la de
                     BASE_DE_DATOS o, sin ella, SQLite en registros/usuarios.db)
  INICIO_SESION      "no" deja el dashboard sin inicio de sesión (solo para desarrollo)

Se pueden poner en el archivo .env de la raíz del proyecto (ver .env.ejemplo).
"""

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import calidad_agua

RAIZ = Path(__file__).resolve().parents[2]


def _trabajadores_por_defecto():
    from monitoreo.trabajadores import cuantos_por_defecto
    return cuantos_por_defecto()


def _ruta(valor):
    """Ruta de una variable de entorno (relativa a la raíz del proyecto), o None si está vacía."""
    if not valor or not valor.strip():
        return None
    p = Path(valor.strip())
    return p if p.is_absolute() else RAIZ / p


@dataclass
class Config:
    url_datos: str = field(default_factory=lambda: os.environ.get("URL_DATOS", "http://127.0.0.1:8000"))
    carpeta_modelos: Path = field(default_factory=lambda: Path(os.environ.get(
        "CARPETA_MODELOS", Path(calidad_agua.__file__).resolve().parents[1] / "modelos")))
    modo_pronostico: str = field(default_factory=lambda: os.environ.get("MODO_PRONOSTICO", "combinado"))
    carpeta_registros: Path = field(default_factory=lambda: Path(os.environ.get(
        "CARPETA_REGISTROS", RAIZ / "registros")))
    # historia que se usa para armar las variables: la que más mira hacia atrás es la lluvia de
    # 72 h; se dejan 96 h de margen (la prueba de variables en vivo lo verifica). Si la anticipación
    # es la LSTM, el motor guarda además su ventana (largo_h, 48 h): cada secuencia mira esas horas
    historia_h: int = 96
    # sin alarma en ningún sensor durante estas horas seguidas = la alarma de red se cierra
    # (equivale a unir alarmas separadas por menos de 2 h, como en la evaluación del notebook 07)
    horas_para_cerrar: int = 2
    # cada cuántos segundos se consulta la API de datos
    intervalo_consulta_s: float = 1.0
    # POST /predict/contaminacion: probabilidad desde la que un sensor pasa a nivel amarillo
    # (rojo = umbral del detector). Pendiente de calibrar con la ASADA.
    umbral_amarillo: float = field(default_factory=lambda: float(os.environ.get("UMBRAL_AMARILLO", "0.5")))
    # HTTPS (opcional): sin estas dos rutas el servicio atiende por HTTP
    certificado_tls: Optional[Path] = field(default_factory=lambda: _ruta(os.environ.get("CERTIFICADO_TLS")))
    clave_tls: Optional[Path] = field(default_factory=lambda: _ruta(os.environ.get("CLAVE_TLS")))
    base_de_datos: Optional[str] = field(default_factory=lambda: os.environ.get("BASE_DE_DATOS") or None)
    # procesos que atienden /predict (monitoreo/trabajadores.py); 0 = en el proceso del servicio
    trabajadores_prediccion: int = field(default_factory=lambda: int(
        os.environ.get("TRABAJADORES_PREDICCION") or _trabajadores_por_defecto()))

    base_usuarios: Optional[str] = field(default_factory=lambda: os.environ.get("BASE_USUARIOS") or None)
    # mapa de los lugares en el inicio (Google Maps JavaScript API); sin clave, el panel avisa que falta
    google_maps_clave: Optional[str] = field(default_factory=lambda: os.environ.get("GOOGLE_MAPS_CLAVE", "").strip()
                                             or None)
    inicio_sesion: bool = field(default_factory=lambda: os.environ.get("INICIO_SESION", "si").strip().lower()
                                not in ("no", "0", "false"))

    @property
    def esquema(self):
        return "https" if self.certificado_tls else "http"

    def __post_init__(self):
        if self.modo_pronostico not in ("combinado", "arboles"):
            raise ValueError("MODO_PRONOSTICO debe ser 'combinado' o 'arboles'")
        if not self.base_usuarios:
            if self.base_de_datos:
                self.base_usuarios = self.base_de_datos
            else:
                Path(self.carpeta_registros).mkdir(parents=True, exist_ok=True)
                self.base_usuarios = f"sqlite:///{Path(self.carpeta_registros) / 'usuarios.db'}"
