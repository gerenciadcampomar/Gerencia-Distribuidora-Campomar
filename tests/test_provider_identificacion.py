import datetime

import campomar_compras.provider_identificacion as provider_identificacion
from campomar_compras.provider_identificacion import (
    COMPROBANTE_RE,
    CUIT_RE,
    FECHA_RE,
    _normalizar_cuit,
    extraer_comprobante_factura,
    identificar_proveedor,
)


def test_cuit_con_guiones():
    m = CUIT_RE.search("CUIT: 30-50404289-4 IVA - Responsable Inscripto")
    assert _normalizar_cuit(m.group(1)) == "30504042894"


def test_cuit_sin_guiones():
    m = CUIT_RE.search("C.U.I.T.: 30539258660")
    assert _normalizar_cuit(m.group(1)) == "30539258660"


def test_cuit_con_nro():
    m = CUIT_RE.search("C.U.I.T. Nro: 30-64698450-1")
    assert _normalizar_cuit(m.group(1)) == "30646984501"


def test_fecha_nosso_sin_cero_a_la_izquierda():
    m = FECHA_RE.search("Fecha: 28/8/2026")
    assert m.groups() == ("28", "8", "2026")
    assert datetime.date(2026, 8, 28) == datetime.date(int(m.group(3)), int(m.group(2)), int(m.group(1)))


def test_fecha_ralux_sin_espacio_tras_dos_puntos():
    m = FECHA_RE.search("FECHA:06/08/2026")
    assert m.groups() == ("06", "08", "2026")


def test_fecha_oro_con_de_emision_en_el_medio():
    # Confirmado real (Autopartes Oro, factura y presupuesto): el rótulo
    # no es "FECHA:" solo, trae "de Emision" en el medio -- sin esto, el
    # extractor genérico de fecha no encontraba nada, y entonces
    # _elegir_remitos_mas_cercanos traía TODOS los remitos pendientes del
    # proveedor en vez de filtrar por cercanía de fecha.
    m = FECHA_RE.search("COD. Fecha de Emision: 26/11/2026")
    assert m.groups() == ("26", "11", "2026")


def test_identificar_por_razon_social_cuando_no_hay_cuit(tmp_path, monkeypatch):
    """Comprobante "así nomás" sin CUIT pero que sí menciona el nombre del
    proveedor en el texto -- debe identificarlo antes de recurrir al
    nombre del archivo."""
    monkeypatch.setattr(provider_identificacion, "extraer_cuit_proveedor", lambda pdf_path: None)
    monkeypatch.setattr(
        provider_identificacion,
        "extraer_texto",
        lambda pdf_path: "DOLZ ARGENTINA S.A.U.\nFECHA: 09/11/2026\n...",
    )
    pdf_falso = tmp_path / "comprobante_generico.pdf"
    pdf_falso.write_bytes(b"x")
    assert identificar_proveedor(pdf_falso) == "dolz"


def test_identificar_por_nombre_archivo_cuando_no_hay_cuit(tmp_path, monkeypatch):
    """Algunos comprobantes (remitos/vales escaneados) no traen CUIT ni
    ningún dato identificatorio -- el nombre del archivo sirve de
    respaldo, sin importar mayúsculas/minúsculas ni qué más diga."""
    monkeypatch.setattr(provider_identificacion, "extraer_cuit_proveedor", lambda pdf_path: None)
    monkeypatch.setattr(provider_identificacion, "extraer_texto", lambda pdf_path: "texto sin nombre de proveedor")
    pdf_falso = tmp_path / "Nosso_factura123.pdf"
    pdf_falso.write_bytes(b"contenido falso, no se usa")
    assert identificar_proveedor(pdf_falso) == "nosso"


def test_identificar_por_nombre_archivo_sin_coincidencia(tmp_path, monkeypatch):
    monkeypatch.setattr(provider_identificacion, "extraer_cuit_proveedor", lambda pdf_path: None)
    monkeypatch.setattr(provider_identificacion, "extraer_texto", lambda pdf_path: "texto sin nombre de proveedor")
    pdf_falso = tmp_path / "comprobante_generico.pdf"
    pdf_falso.write_bytes(b"x")
    assert identificar_proveedor(pdf_falso) is None


def test_identificar_por_pista_texto_cuando_no_hay_cuit_ni_razon_social(tmp_path, monkeypatch):
    """Confirmado real (presupuesto de Autopartes Oro): no imprime CUIT
    ni razón social del proveedor en ningún lado, solo los datos del
    comprador -- la única marca de texto propia y estable es la IP del
    servidor interno que emite el comprobante, igual en la factura y en
    el presupuesto reales de ese proveedor."""
    monkeypatch.setattr(provider_identificacion, "extraer_cuit_proveedor", lambda pdf_path: None)
    monkeypatch.setattr(provider_identificacion, "_cargar_tabla_cuits", lambda: {})
    monkeypatch.setattr(provider_identificacion, "_cargar_pistas_texto", lambda: {"192.168.1.98:5478": "oro"})
    monkeypatch.setattr(
        provider_identificacion,
        "extraer_texto",
        lambda pdf_path: "192.168.1.98:5478/oro1/ngf_imprimefactura.jsp?idc=75552\nX Presupuesto\n...",
    )
    pdf_falso = tmp_path / "RTO_49135.pdf"
    pdf_falso.write_bytes(b"x")
    assert identificar_proveedor(pdf_falso) == "oro"


def test_comprobante_re_reconoce_el_patron_en_varios_proveedores_reales():
    # Confirmado real en cuatro proveedores sin relación entre sí (MD,
    # Some, Nosso, Autopartes Oro): todos numeran "NNNN-NNNNNNNN" en algún
    # lado cerca del principio -- parece ser la convención estándar
    # argentina, no una casualidad de un proveedor puntual.
    casos = {
        "Nº 00003- 00013991": ("00003", "00013991"),
        "FACTURA A 0004-00081152": ("0004", "00081152"),
        "A 0015-00142283": ("0015", "00142283"),
        "AUTOPARTES ORO S.R.L. A Factura\n0002-00004304": ("0002", "00004304"),
    }
    for texto, esperado in casos.items():
        m = COMPROBANTE_RE.search(texto)
        assert m.groups() == esperado, texto


def test_extraer_comprobante_factura_devuelve_none_sin_el_patron(tmp_path, monkeypatch):
    monkeypatch.setattr(provider_identificacion, "extraer_texto", lambda pdf_path: "sin ningún número de comprobante")
    assert extraer_comprobante_factura(tmp_path / "prueba.pdf") is None
