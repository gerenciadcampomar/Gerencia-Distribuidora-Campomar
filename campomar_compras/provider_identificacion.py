"""Identifica qué proveedor es una factura a partir del CUIT que trae el PDF,
para elegir automáticamente el parser y el mapeo de código correctos
(ver provider_parsers.PROVIDER_PARSERS).
"""

from __future__ import annotations

import datetime
import json
import re
from pathlib import Path

from campomar_compras.pdf_extractor import extraer_texto

CUITS_PATH = Path(__file__).parent / "providers" / "cuits.json"
NOMBRES_CENTUM_PATH = Path(__file__).parent / "providers" / "nombres_centum.json"
JURISDICCIONES_CENTUM_PATH = Path(__file__).parent / "providers" / "jurisdicciones_centum.json"
DESCUENTOS_CENTUM_PATH = Path(__file__).parent / "providers" / "descuentos_centum.json"
PISTAS_TEXTO_PATH = Path(__file__).parent / "providers" / "pistas_texto.json"

CUIT_RE = re.compile(
    r"C\.?U\.?I\.?T\.?\s*(?:Nro\.?|N[°º]?)?\s*[:\.]?\s*([\d][\d\-]{9,12}\d)",
    re.IGNORECASE,
)

# "Fecha: 28/8/2026" (Nosso), "FECHA:06/08/2026" (Ralux) o "Fecha de
# Emision: 26/11/2026" (Autopartes Oro, confirmado real en su factura y
# en su presupuesto) -> acepta con o sin ceros a la izquierda en día/mes,
# y con o sin la frase "de Emisión" en el medio.
FECHA_RE = re.compile(r"FECHA(?:\s+DE\s+EMISI[OÓ]N)?\s*:?\s*(\d{1,2})/(\d{1,2})/(\d{4})", re.IGNORECASE)

# Punto de venta y número del comprobante, formato estándar argentino
# "NNNN-NNNNNNNN" (4 o 5 dígitos, guion, 6 a 8 dígitos) -- confirmado real
# que aparece así, cerca del principio del documento, en CUATRO
# proveedores distintos con layouts totalmente diferentes (MD "Nº 00003-
# 00013991", Some "FACTURA A 0004-00081152", Nosso "A 0015-00142283",
# Autopartes Oro "0002-00004304"): parece ser la convención estándar de
# numeración de comprobantes en Argentina, no una casualidad de un
# proveedor puntual. Se usa como respaldo genérico para cualquier
# proveedor sin un extractor a medida (ver PROVIDER_COMPROBANTE_PARSERS
# en provider_parsers.py, que tiene prioridad cuando existe).
COMPROBANTE_RE = re.compile(r"(?<!\d)(\d{4,5})\s*-\s*(\d{6,8})(?!\d)")


def extraer_comprobante_factura(pdf_path: Path) -> tuple[str, str] | None:
    """Punto de venta y número del comprobante -- respaldo genérico (ver
    COMPROBANTE_RE) para cuando el proveedor no tiene su propio extractor
    calibrado. Devuelve None si no encuentra el patrón, para que quede en
    blanco y se complete a mano en Centum."""
    texto = extraer_texto(pdf_path)
    m = COMPROBANTE_RE.search(texto)
    if not m:
        return None
    return m.group(1), m.group(2)


def _normalizar_cuit(cuit: str) -> str:
    return re.sub(r"\D", "", cuit)


def extraer_cuit_proveedor(pdf_path: Path) -> str | None:
    """Busca el primer CUIT del documento. Ojo: la mayoría de las facturas
    traen dos CUIT (el del proveedor y el nuestro, Distribuidora Campomar);
    esto asume que el primero que aparece es el del emisor, que es lo que
    se vio en los ejemplos reales hasta ahora. Si un proveedor nuevo rompe
    ese supuesto, hay que ajustar esta heurística."""
    texto = extraer_texto(pdf_path)
    m = CUIT_RE.search(texto)
    return _normalizar_cuit(m.group(1)) if m else None


def _cargar_tabla_cuits() -> dict[str, str]:
    if not CUITS_PATH.exists():
        return {}
    return json.loads(CUITS_PATH.read_text(encoding="utf-8"))


def _identificar_por_razon_social(pdf_path: Path) -> str | None:
    """Respaldo cuando el comprobante no trae CUIT (pasa con remitos/vales
    "así nomás" hechos a mano, sin los datos fiscales completos, pero que
    sí mencionan el nombre del proveedor en algún lado del texto): busca
    el slug de un proveedor conocido (ej. "dolz") como substring del
    texto del PDF completo. No hace falta que coincida exacto con el
    nombre de Centum (nombres_centum.json) ni con mayúsculas/minúsculas."""
    texto = extraer_texto(pdf_path).lower()
    for slug in set(_cargar_tabla_cuits().values()):
        if slug in texto:
            return slug
    return None


def _identificar_por_nombre_archivo(pdf_path: Path) -> str | None:
    """Último respaldo, para comprobantes que no traen ni CUIT ni ningún
    nombre identificatorio adentro (pasa con algunos remitos/vales
    escaneados): si el nombre del archivo contiene el slug de un
    proveedor conocido (ej. "Nosso_factura123.pdf" -> contiene "nosso"),
    lo usa. No hace falta un nombre exacto ni mayúsculas/minúsculas."""
    nombre = pdf_path.stem.lower()
    for slug in set(_cargar_tabla_cuits().values()):
        if slug in nombre:
            return slug
    return None


def _cargar_pistas_texto() -> dict[str, str]:
    if not PISTAS_TEXTO_PATH.exists():
        return {}
    return json.loads(PISTAS_TEXTO_PATH.read_text(encoding="utf-8"))


def _identificar_por_pista_texto(pdf_path: Path) -> str | None:
    """Respaldo para cuando ni el CUIT ni la razón social aparecen en el
    texto -- confirmado real con el presupuesto de Autopartes Oro: no
    imprime ninguno de los dos (solo los datos de Distribuidora Campomar
    como comprador), así que _identificar_por_razon_social tampoco lo
    encuentra. Lo único que queda es alguna otra marca de texto propia y
    estable del proveedor -- en ese caso, la IP del servidor interno que
    emite el comprobante ("192.168.1.98:5478", igual en la factura y en
    el presupuesto reales). No hay una regla general para esto -- se
    configura a mano por proveedor en providers/pistas_texto.json (pista
    de texto literal -> slug), igual que cuits.json."""
    texto = extraer_texto(pdf_path)
    for pista, slug in _cargar_pistas_texto().items():
        if pista in texto:
            return slug
    return None


def identificar_proveedor(pdf_path: Path) -> str | None:
    """Devuelve el slug de proveedor (ej. 'nosso', 'ralux') a partir del
    PDF, probando en orden: CUIT -> nombre del proveedor dentro del texto
    -> otra pista de texto configurada a mano -> nombre del archivo.
    Devuelve None si ninguna funciona."""
    cuit = extraer_cuit_proveedor(pdf_path)
    if cuit is not None:
        slug = _cargar_tabla_cuits().get(cuit)
        if slug is not None:
            return slug
    slug = _identificar_por_razon_social(pdf_path)
    if slug is not None:
        return slug
    slug = _identificar_por_pista_texto(pdf_path)
    if slug is not None:
        return slug
    return _identificar_por_nombre_archivo(pdf_path)


def extraer_fecha_factura(pdf_path: Path) -> datetime.date | None:
    """Fecha del comprobante, para elegir los remitos pendientes más
    cercanos a esa fecha. Devuelve None si no se encuentra (hay que
    revisarlo a mano en ese caso)."""
    texto = extraer_texto(pdf_path)
    m = FECHA_RE.search(texto)
    if not m:
        return None
    dia, mes, anio = (int(x) for x in m.groups())
    try:
        return datetime.date(anio, mes, dia)
    except ValueError:
        return None


def cuit_proveedor(slug_proveedor: str) -> str | None:
    """CUIT (sin guiones) del proveedor a partir de su slug -- inverso de
    la tabla de cuits.json. Se usa para buscar al proveedor en Centum,
    más confiable que por Razón Social (la razón social impresa en la
    factura puede no coincidir exacto con cómo está cargada en
    Centum)."""
    for cuit, slug in _cargar_tabla_cuits().items():
        if slug == slug_proveedor:
            return cuit
    return None


def _normalizar_jurisdiccion(texto: str) -> str:
    sin_puntos = texto.replace(".", "")
    return re.sub(r"\s+", " ", sin_puntos).strip().lower()


def jurisdiccion_centum(jurisdiccion_pdf: str) -> str | None:
    """Traduce la jurisdicción tal como la escribe un proveedor (ej. "Bs.
    As.", "C.A.B.A.", "CABA", "Buenos Aires" -- cada uno la llama
    distinto, nunca coincide literal con Centum) al texto exacto de la
    fila correspondiente en la sección Regímenes Especiales de Centum
    (ej. "Percepcion IIBB BsAs (C)"). Devuelve None si esa jurisdicción
    todavía no está en la tabla -- hay que agregarla a mano la primera
    vez que aparece (ver campomar_compras/providers/jurisdicciones_centum.json),
    confirmando el texto exacto de la fila en Centum. Siempre hay que
    usar la fila que termina en "(C)" (de Compra), nunca la de "(V)"
    (Venta)."""
    if not JURISDICCIONES_CENTUM_PATH.exists():
        return None
    tabla = json.loads(JURISDICCIONES_CENTUM_PATH.read_text(encoding="utf-8"))
    return tabla.get(_normalizar_jurisdiccion(jurisdiccion_pdf))


def nombre_centum(slug_proveedor: str) -> str | None:
    """Nombre tal como hay que buscarlo en el campo Proveedor de Centum.
    Hay que cargarlo a mano por proveedor la primera vez (no se puede
    inferir del PDF)."""
    if not NOMBRES_CENTUM_PATH.exists():
        return None
    tabla = json.loads(NOMBRES_CENTUM_PATH.read_text(encoding="utf-8"))
    return tabla.get(slug_proveedor)


def tipo_descuento_centum(slug_proveedor: str) -> str | None:
    """Valor del combo "Tipo de Descuento de Proveedor" en la cabecera de
    Centum (ej. "40+5 Dipra" para Some) -- algunos proveedores tienen el
    descuento general de sus artículos cargado por un código de este
    combo en vez de por artículo individual, y hay que elegirlo al
    completar la cabecera para que el sistema calcule el "Descuento
    Obtenido" solo. No todos los proveedores lo necesitan (ver
    completar_cabecera en centum_browser_client.py)."""
    if not DESCUENTOS_CENTUM_PATH.exists():
        return None
    tabla = json.loads(DESCUENTOS_CENTUM_PATH.read_text(encoding="utf-8"))
    return tabla.get(slug_proveedor)
