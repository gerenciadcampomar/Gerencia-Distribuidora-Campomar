"""Vigila `C:\\Campomar\\facturas_pendientes` (configurable) y, por cada PDF
nuevo, prepara automáticamente la compra en Centum hasta el punto previo a
Guardar. NUNCA hace click en Guardar/Cerrar -- eso lo hace siempre una
persona, mirando la pantalla real.

Uso (Windows, PowerShell):

    $env:CENTUM_URL = "https://plataforma5.centum.com.ar:22480/CentumSuite/BL1?dominio=DistribuidoraCampomarSA"
    $env:CENTUM_USUARIO = "tu_usuario"
    $env:CENTUM_CONTRASENA = "tu_contraseña"
    # Opcional: el combo "Sucursal" del login no es obligatorio en Centum.
    $env:CENTUM_SUCURSAL = "Distribuidora Campomar"
    python -m campomar_compras.watcher --carpeta-base C:\\Campomar

Primero probar con --modo solo-login (no toca ningún dato, solo confirma
que el login y la navegación a Compras funcionan) antes de usar --modo
completo.
"""

from __future__ import annotations

import argparse
import datetime
import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

from playwright.sync_api import sync_playwright

from campomar_compras.centum_browser_client import CentumBrowserClient, CentumCredenciales, PasoCentumError
from campomar_compras.code_mapping import CodeMappingStore
from campomar_compras.matcher import match_remitos_contra_factura, proponer_conceptos_faltantes
from campomar_compras.models import MatchResult
from campomar_compras.extraccion_generica import extraer_lineas_generico
from campomar_compras.provider_identificacion import (
    cuit_proveedor,
    extraer_comprobante_factura,
    extraer_cuit_proveedor,
    extraer_fecha_factura,
    identificar_proveedor,
    jurisdiccion_centum,
    nombre_centum,
    tipo_descuento_centum,
)
from campomar_compras.provider_parsers import (
    PROVIDER_COMPROBANTE_PARSERS,
    PROVIDER_FECHA_PARSERS,
    PROVIDER_PARSERS,
    PROVIDER_REGIMENES_PARSERS,
    regla_codigo_ralux,
)
from campomar_compras.validator import validar_subtotal

# Marcador de versión, sin relación con git (el ZIP que se baja no es un
# clon) -- se actualiza a mano en cada cambio real, para poder confirmar
# con certeza, mirando la consola, si una corrida usa el código más nuevo
# o uno viejo que quedó sin reemplazar. Pedido explícito del usuario tras
# varias corridas seguidas con resultados idénticos a los de antes de un
# arreglo, que terminaron siendo, cada vez, código desactualizado sin
# reemplazar -- esto saca la duda de encima apenas arranca el comando.
VERSION = "2026-12-07-ralux-corchetes-y-falso-ok"

REGLAS_CODIGO = {"ralux": regla_codigo_ralux}

POLL_SEGUNDOS = 10


def notificar_usuario(titulo: str, mensaje: str) -> None:
    """Aviso nativo de Windows. Hace falta porque el modo completo corre
    en segundo plano -- un print en la consola no alcanza si no hay
    nadie mirando la terminal en ese momento.

    OJO: se probó primero con win10toast y después con win11toast
    (notificaciones tipo "toast" del Centro de actividades), pero
    Windows las descartaba en silencio -- confirmado mirando
    Configuración > Notificaciones: un script de Python sin empaquetar
    no queda registrado ahí como app, así que Windows nunca las
    muestra. Un MessageBox clásico (ctypes, ya viene con Python, sin
    librerías extra) sí funciona siempre porque no depende de ningún
    registro ni permiso. Es modal (bloquea hasta que se cierra) --
    buscado a propósito, para no perderse el aviso."""
    try:
        import ctypes

        MB_OK = 0x0
        MB_ICONINFORMATION = 0x40
        MB_SYSTEMMODAL = 0x1000  # para que aparezca siempre arriba de todo
        ctypes.windll.user32.MessageBoxW(0, mensaje, titulo, MB_OK | MB_ICONINFORMATION | MB_SYSTEMMODAL)
    except Exception as exc:  # noqa: BLE001 - un fallo acá nunca debe tumbar el proceso
        print(f"[aviso] no pude mostrar el cartel de Windows: {exc}")


@dataclass
class Carpetas:
    base: Path

    @property
    def pendientes(self) -> Path:
        return self.base / "facturas_pendientes"

    @property
    def procesadas(self) -> Path:
        return self.base / "facturas_procesadas"

    @property
    def reportes(self) -> Path:
        return self.base / "reportes"

    def crear(self) -> None:
        for carpeta in (self.pendientes, self.procesadas, self.reportes):
            carpeta.mkdir(parents=True, exist_ok=True)


def _credenciales_desde_entorno() -> CentumCredenciales:
    faltantes = [
        var
        for var in ("CENTUM_URL", "CENTUM_USUARIO", "CENTUM_CONTRASENA")
        if not os.environ.get(var)
    ]
    if faltantes:
        raise SystemExit(
            "Faltan variables de entorno: " + ", ".join(faltantes) + ". Ver el docstring de este archivo."
        )
    return CentumCredenciales(
        url_login=os.environ["CENTUM_URL"],
        usuario=os.environ["CENTUM_USUARIO"],
        contrasena=os.environ["CENTUM_CONTRASENA"],
        sucursal=os.environ.get("CENTUM_SUCURSAL", ""),
    )


RANGO_DIAS_REMITOS = 21  # "tres semanas", confirmado con el usuario.


def _elegir_remitos_mas_cercanos(remitos_pendientes: list[dict], fecha_factura) -> list[str]:
    """Toma los remitos pendientes del proveedor cuya fecha esté dentro de
    RANGO_DIAS_REMITOS días de la fecha de la factura (antes o después,
    porque el remito puede llegar un poco después de emitida la factura),
    ordenados del más cercano al más lejano. Si no hay fecha de factura,
    los toma todos (hay que revisarlo a mano en ese caso)."""
    import datetime as _dt

    def _parse(fecha_str: str) -> _dt.date:
        d, m, a = (int(x) for x in fecha_str.split("/"))
        return _dt.date(a, m, d)

    if fecha_factura is None:
        return [r["numero"] for r in remitos_pendientes]

    candidatos = [
        r for r in remitos_pendientes if abs((_parse(r["fecha"]) - fecha_factura).days) <= RANGO_DIAS_REMITOS
    ]
    candidatos.sort(key=lambda r: abs((_parse(r["fecha"]) - fecha_factura).days))
    return [r["numero"] for r in candidatos]


def procesar_factura(
    pdf_path: Path,
    client: CentumBrowserClient,
    carpetas: Carpetas,
    tipo_comprobante: str = "Factura de Compras",
    punto_venta: str | None = None,
    numero: str | None = None,
    es_ultima_del_lote: bool = False,
) -> str:
    """Devuelve el texto del reporte generado para esta factura.

    Estandarizado para TODOS los proveedores (calibrados o no, pedido
    explícito del usuario): en esta etapa solo se valida y se corrige en
    pantalla código, cantidad, Conceptos faltantes y Regímenes Especiales
    -- precio y descuentos NO se comparan (match_remitos_contra_factura se
    llama con comparar_precio=False) y no son lo que decide el veredicto
    final del reporte. Queda para una etapa siguiente.

    punto_venta y numero se extraen solos del PDF cuando el proveedor
    tiene un extractor registrado en PROVIDER_COMPROBANTE_PARSERS (ver
    correr_watcher, modo completo); si no hay uno, quedan en blanco en
    Centum para completarlos a mano. La fecha sí se extrae sola siempre.

    es_ultima_del_lote: confirmado con el usuario que un código remitido
    de más (excedente, total o parcial) no es un problema de ESTA factura
    -- se ajusta/elimina igual y "es problema del siguiente comprobante".
    Pero si esta es la ÚLTIMA factura del lote que se está procesando, no
    hay un "siguiente comprobante" en esta corrida que se haga cargo, así
    que el reporte lo marca con una alerta aparte para que se revise (capaz
    hay otra factura o un presupuesto del proveedor, todavía no cargado,
    que lo cubre)."""
    slug = identificar_proveedor(pdf_path)
    if slug is None or slug not in PROVIDER_PARSERS:
        # Sin parser calibrado para este proveedor (o sin poder
        # identificarlo por CUIT/nombre/archivo) -- pedido explícito del
        # usuario: en vez de frenar acá, cae al camino genérico (solo
        # código y cantidad, ver procesar_factura_generico) para no
        # depender de calibrar cada proveedor antes de poder usarlo.
        return procesar_factura_generico(
            pdf_path,
            client,
            carpetas,
            tipo_comprobante=tipo_comprobante,
            punto_venta=punto_venta,
            numero=numero,
            es_ultima_del_lote=es_ultima_del_lote,
        )

    cuit_buscar = cuit_proveedor(slug)
    if cuit_buscar is None:
        return f"NO PROCESADO: proveedor '{slug}' identificado, pero no tiene CUIT en cuits.json."
    # El nombre en nombres_centum.json es opcional: solo hace falta para
    # desambiguar cuando la búsqueda por CUIT trae más de un proveedor
    # (ver elegir_proveedor) -- si el CUIT es único en Centum (el caso
    # normal), no se necesita. Si hace falta y no está, elegir_proveedor
    # tira un PasoCentumError claro pidiéndolo, en vez de frenar acá.
    nombre_buscar = nombre_centum(slug)
    # Algunos proveedores (ej. Some) tienen el descuento general cargado
    # por un código del combo "Tipo de Descuento de Proveedor" en vez de
    # por artículo (ver descuentos_centum.json) -- si no aplica, queda en
    # None y completar_cabecera no toca ese campo.
    tipo_descuento_buscar = tipo_descuento_centum(slug)

    parse_lineas, parse_totales = PROVIDER_PARSERS[slug]
    lineas_factura = parse_lineas(pdf_path)
    totales_factura = parse_totales(pdf_path)
    # Algunos proveedores necesitan un extractor de fecha a medida (ver
    # PROVIDER_FECHA_PARSERS) -- el genérico asume la etiqueta "Fecha"
    # pegada al número con barras, y no todos los PDF lo imprimen así.
    extractor_fecha = PROVIDER_FECHA_PARSERS.get(slug, extraer_fecha_factura)
    fecha_factura = extractor_fecha(pdf_path)
    fecha_documento = fecha_factura.strftime("%d/%m/%Y") if fecha_factura else None
    mapping = CodeMappingStore(slug, regla=REGLAS_CODIGO.get(slug))

    client.ir_a_compras_crear()
    client.elegir_proveedor(cuit_buscar, nombre_buscar)
    client.completar_cabecera(
        tipo_comprobante=tipo_comprobante,
        fecha_documento=fecha_documento,
        punto_venta=punto_venta,
        numero=numero,
        tipo_descuento_proveedor=tipo_descuento_buscar,
    )
    client.abrir_remitos_pendientes()
    remitos_pendientes = client.listar_remitos_pendientes()
    numeros_elegidos = _elegir_remitos_mas_cercanos(remitos_pendientes, fecha_factura)
    client.seleccionar_remitos(numeros_elegidos)

    remitos_cargados = client.leer_articulos_cargados()
    # comparar_precio=False: pedido explícito del usuario -- esta etapa
    # estandariza códigos/cantidades/conceptos/regímenes para TODOS los
    # proveedores (calibrados o no); precio y descuentos quedan para la
    # siguiente etapa, no se comparan ni se usan para decidir si se puede
    # guardar (ver el final de esta función).
    resultados = match_remitos_contra_factura(remitos_cargados, lineas_factura, mapping, comparar_precio=False)

    excedentes = [r for r in resultados if r.status.value == "excedente"]
    for r in excedentes:
        # Un código puede venir repetido en más de un renglón del remito
        # (ver matcher.py) -- si está excedente, se elimina cada renglón.
        for remito_line in r.remito_lines:
            client.marcar_articulo_para_eliminar(
                remito_line.numero_remito,
                remito_line.codigo_articulo,
                remito_line.codigo_propio_proveedor,
                cantidad_esperada=remito_line.cantidad,
            )
    if excedentes:
        client.eliminar_articulos_marcados()

    # Excedente parcial (mismo código, el remito trae más cantidad que la
    # factura): se baja la cantidad a lo facturado, dejando el resto
    # pendiente de suscribir para otra factura del proveedor. Si el
    # código vino repetido en más de un renglón del remito, no hay forma
    # de decidir sola en cuál de los varios aplicar el ajuste -- ahí
    # queda para revisión manual (ver reporte). El ajuste en sí se hace
    # más abajo, al final de todo el proceso -- confirmado con error
    # real que un paso posterior (Conceptos/Regímenes) lo pisaba.
    excedentes_parciales = [r for r in resultados if r.status.value == "excedente_parcial"]
    excedentes_parciales_sin_ajustar = [r for r in excedentes_parciales if len(r.remito_lines) != 1]

    conceptos = proponer_conceptos_faltantes(resultados)
    if conceptos:
        client.abrir_conceptos()
        for i, concepto in enumerate(conceptos):
            es_ultimo = i == len(conceptos) - 1
            client.cargar_concepto_mercaderias_varias(concepto, confirmar=es_ultimo)

    regimenes_parser = PROVIDER_REGIMENES_PARSERS.get(slug)
    regimenes = regimenes_parser(pdf_path) if regimenes_parser else []
    regimenes_sin_traducir = []
    regimenes_a_cargar = []
    for regimen in regimenes:
        etiqueta = jurisdiccion_centum(regimen.jurisdiccion)
        if etiqueta is None:
            # No adivinamos la fila de Centum -- cada proveedor llama a la
            # jurisdicción distinto, hay que confirmar el texto exacto a
            # mano la primera vez (ver jurisdicciones_centum.json) antes
            # de cargarla sola.
            regimenes_sin_traducir.append(regimen)
            continue
        regimenes_a_cargar.append((etiqueta, regimen))

    if regimenes_a_cargar:
        # Se abre la lista UNA sola vez, se escriben todos los importes,
        # y recién al final se confirma -- igual que con los excedentes
        # (tildar todos, eliminar en un solo paso).
        client.abrir_regimenes_no_asignados()
        for etiqueta, regimen in regimenes_a_cargar:
            client.marcar_regimen_especial(etiqueta, regimen.importe)
        client.confirmar_regimenes_especiales()

    ajustes_no_verificados: list[MatchResult] = []
    for r in excedentes_parciales:
        if len(r.remito_lines) == 1:
            remito_line = r.remito_lines[0]
            verificado = client.ajustar_cantidad_excedente_parcial(
                remito_line.numero_remito,
                remito_line.codigo_articulo,
                r.invoice_line.cantidad,
                remito_line.codigo_propio_proveedor,
                cantidad_esperada=remito_line.cantidad,
            )
            if not verificado:
                ajustes_no_verificados.append(r)

    if fecha_documento:
        # El usuario notó que "Fecha Documento" puede quedar pisada con
        # la fecha de hoy por algún paso posterior (remitos, conceptos,
        # regímenes) -- la sincronización automática con "Fecha
        # Imputación" que hace Centum cuando una persona edita el campo
        # a mano no se dispara con el fill() del script. Se vuelve a
        # fijar acá, al final de todo, para asegurar que quede bien.
        client.fijar_fecha_documento(fecha_documento)

    # Deja la pantalla en la sección Totales (subtotal, IVA, Regímenes
    # Especiales, total) para que quien revisa la vea de entrada, sin
    # tener que scrollear.
    client.mostrar_totales()

    # Se compara contra el total REAL que Centum calculó (leído de la
    # pantalla), no contra nuestra propia cuenta en Python -- Centum
    # puede tener su propio redondeo al calcular descuentos que no
    # siempre coincide exacto con una cuenta simple hecha acá. Si por
    # algún motivo no se puede leer, se cae al cálculo propio como
    # respaldo en vez de frenar todo el proceso.
    try:
        subtotal_sistema_real = client.leer_subtotal_con_descuento()
    except PasoCentumError:
        subtotal_sistema_real = None

    # validar_subtotal se sigue calculando y se muestra en el reporte como
    # referencia, pero YA NO decide el veredicto final -- pedido explícito
    # del usuario: esta etapa estandariza códigos/cantidades/conceptos/
    # regímenes para todos los proveedores; precio y descuentos quedan
    # para la siguiente etapa, no se usan todavía para decidir si se
    # puede guardar.
    validacion = validar_subtotal(resultados, totales_factura, subtotal_sistema_real=subtotal_sistema_real)

    numero_comprobante = f"{punto_venta}-{numero}" if punto_venta and numero else pdf_path.name

    # Marcador aparte, pedido explícito del usuario: necesita saber de
    # entrada si lo que va a ver en pantalla (códigos y cantidades) ya
    # coincide con el comprobante, SIN tener que leer todo el detalle de
    # precio -- son dos preguntas distintas (¿está bien cargado? vs.
    # ¿cierra la plata?). Si quedó algo que no se pudo ajustar solo
    # (código repetido en varios renglones sin un subconjunto exacto, o
    # un ajuste que no se pudo verificar en pantalla), todavía NO está.
    # Esta es ahora la señal que decide el veredicto final (ver más abajo)
    # -- precio y descuentos ya no son parte de esta decisión.
    # Confirmado con error real (Ralux, factura con el código impreso
    # entre corchetes que el parser todavía no reconocía): con 0 líneas
    # extraídas de la factura, TODO el remito queda como "excedente" (no
    # hay ninguna línea de factura con la que matchear), y como
    # codigos_sin_resolver solo mira excedentes_parciales/ajustes, acá da
    # vacío -- marcaba "CÓDIGOS Y CANTIDADES: OK" cuando en realidad no
    # se comparó NADA, probablemente porque el parser falló. Mismo
    # peligro que ya tenía resuelto validar_subtotal (ver
    # hay_algun_match_con_factura ahí) pero que este marcador, al dejar
    # de depender de validacion.ok, había dejado de contemplar.
    hay_algun_match_con_factura = any(r.invoice_line is not None for r in resultados)
    sin_ningun_match = bool(resultados) and not hay_algun_match_con_factura
    codigos_sin_resolver = excedentes_parciales_sin_ajustar + ajustes_no_verificados
    if sin_ningun_match:
        marcador_codigos = (
            ">>> CÓDIGOS Y CANTIDADES: NO OK -- NINGÚN artículo de la factura matcheó con el "
            "remito (todo quedó como excedente). Probablemente el parser no leyó bien esta "
            "factura -- revisar antes de continuar, NO guardar. <<<"
        )
        notificar_usuario(
            f"Compra con pendientes ({slug})",
            f"Comprobante {numero_comprobante}: ningún artículo matcheó con el remito, "
            "probablemente falló el parser. Revisá antes de continuar, NO guardes.",
        )
    elif codigos_sin_resolver:
        marcador_codigos = (
            f">>> CÓDIGOS Y CANTIDADES: NO OK -- quedaron {len(codigos_sin_resolver)} código(s) "
            "sin poder ajustar solo, no coinciden todavía con el comprobante (ver detalle abajo). <<<"
        )
        notificar_usuario(
            f"Compra con pendientes ({slug})",
            f"Comprobante {numero_comprobante}: quedaron {len(codigos_sin_resolver)} código(s) "
            "sin poder ajustar solo (ver reporte). Precio y descuentos todavía no se validan "
            "en esta etapa. NO guardes sin revisar.",
        )
    else:
        marcador_codigos = ">>> CÓDIGOS Y CANTIDADES: OK -- lo que ves en pantalla coincide con el comprobante. <<<"
        notificar_usuario(
            f"Compra lista para revisar ({slug})",
            f"Comprobante {numero_comprobante}: códigos y cantidades OK. Precio y descuentos "
            "todavía no se validan en esta etapa -- revisalos vos antes de guardar.",
        )

    lineas_reporte = [
        f"Factura: {pdf_path.name}",
        f"Proveedor: {slug}",
        # Pedido explícito del usuario, tras un error real (traía TODOS
        # los remitos pendientes sin darse cuenta de por qué): mostrar acá
        # mismo, sin tener que preguntar, si se pudo extraer la fecha del
        # comprobante y si por eso se filtró por ventana de días o no.
        f"Fecha factura/presupuesto: "
        f"{fecha_factura.strftime('%d/%m/%Y') if fecha_factura else 'NO ENCONTRADA -- se trajeron TODOS los remitos pendientes, sin filtrar por fecha'}",
        f"Remitos elegidos (ventana de {RANGO_DIAS_REMITOS} días): {', '.join(numeros_elegidos) or '(ninguno)'}",
        "",
        marcador_codigos,
        "",
    ]
    for r in resultados:
        codigo = r.remito_lines[0].codigo_articulo if r.remito_lines else r.invoice_line.codigo_proveedor
        lineas_reporte.append(f"  [{r.status.value}] {codigo}  {r.notes}")
    excedentes_parciales_ajustados = [r for r in excedentes_parciales if r not in excedentes_parciales_sin_ajustar]
    if excedentes_parciales_ajustados:
        lineas_reporte.append("")
        lineas_reporte.append("Cantidad ajustada (el proveedor entregó de más que lo facturado):")
        for r in excedentes_parciales_ajustados:
            codigo = r.remito_lines[0].codigo_articulo
            aviso = "  >>> NO SE PUDO VERIFICAR, revisalo a mano <<<" if r in ajustes_no_verificados else ""
            lineas_reporte.append(
                f"  {codigo}: sobraban {r.cantidad_diferencia}, quedó en {r.invoice_line.cantidad}{aviso}"
            )
    if excedentes_parciales_sin_ajustar:
        lineas_reporte.append("")
        lineas_reporte.append(
            ">>> ATENCIÓN: hay artículos remitidos de más en más de un renglón repetido "
            "del mismo código -- no se pudo decidir solo cuál ajustar, hacelo a mano: <<<"
        )
        for r in excedentes_parciales_sin_ajustar:
            codigo = r.remito_lines[0].codigo_articulo
            lineas_reporte.append(
                f"  {codigo}: sobran {r.cantidad_diferencia} entre {len(r.remito_lines)} renglones "
                f"(dejar {r.invoice_line.cantidad} en total)"
            )
    if regimenes:
        cargados = [r for r in regimenes if r not in regimenes_sin_traducir]
        if cargados:
            lineas_reporte.append("")
            lineas_reporte.append("Regímenes Especiales cargados:")
            for regimen in cargados:
                lineas_reporte.append(f"  {regimen.jurisdiccion}: ${regimen.importe:,.2f}")
    if regimenes_sin_traducir:
        lineas_reporte.append("")
        lineas_reporte.append(
            ">>> ATENCIÓN: hay Regímenes Especiales en la factura que el agente NO "
            "sabe a qué fila de Centum corresponden -- cargalos a mano: <<<"
        )
        for regimen in regimenes_sin_traducir:
            lineas_reporte.append(f"  {regimen.jurisdiccion}: ${regimen.importe:,.2f}")

    # Un excedente (total o parcial) no es problema de ESTA factura --
    # confirmado con el usuario: se ajusta/elimina igual y queda pendiente
    # para la próxima. Pero si esta es la ÚLTIMA factura del lote, no hay
    # "próxima" en esta corrida que se haga cargo, así que se marca aparte
    # para que se revise (puede haber otra factura o un presupuesto del
    # proveedor, todavía no cargado, que sí lo cubra).
    if es_ultima_del_lote and (excedentes or excedentes_parciales):
        lineas_reporte.append("")
        lineas_reporte.append(
            ">>> ÚLTIMA FACTURA DEL LOTE: esto quedó pendiente de suscribir y "
            "NINGUNA otra factura de esta corrida lo va a cubrir -- si no esperás "
            "otra factura o un presupuesto del proveedor que lo incluya, revisalo: <<<"
        )
        for r in excedentes:
            for remito_line in r.remito_lines:
                lineas_reporte.append(
                    f"  {remito_line.codigo_articulo}: {remito_line.cantidad} eliminado de esta compra"
                )
        for r in excedentes_parciales:
            codigo = r.remito_lines[0].codigo_articulo
            lineas_reporte.append(f"  {codigo}: {r.cantidad_diferencia} quedó pendiente")
        notificar_usuario(
            f"Quedó pendiente de suscribir ({slug})",
            f"Comprobante {numero_comprobante}: es la última factura de esta tanda, "
            "y quedaron artículos remitidos de más que ninguna otra factura de esta "
            "corrida va a cubrir. Revisá el reporte antes de dar por cerrado el "
            "proveedor.",
        )

    # "Marcar las diferencias" -- pedido del usuario para saber de dónde
    # sale la diferencia entre el subtotal del sistema y el de la
    # factura, en vez de solo un número agregado al final. Estimación por
    # código de cuánto de más (o de menos) queda en el sistema respecto
    # de lo facturado, para los casos que el matcher ya sabe que no
    # cierran solos.
    impactos: list[tuple[str, float, str]] = []
    for r in resultados:
        if r.status.value == "precio_difiere":
            codigo = r.remito_lines[0].codigo_articulo
            subtotal_remito = sum(linea.subtotal for linea in r.remito_lines)
            impacto = round(subtotal_remito - r.invoice_line.subtotal, 2)
            impactos.append((codigo, impacto, "precio distinto"))
    for r in excedentes_parciales_sin_ajustar:
        codigo = r.remito_lines[0].codigo_articulo
        cantidad_remito = sum(linea.cantidad for linea in r.remito_lines)
        precio_neto = sum(linea.subtotal for linea in r.remito_lines) / cantidad_remito if cantidad_remito else 0.0
        impacto = round(r.cantidad_diferencia * precio_neto, 2)
        impactos.append((codigo, impacto, "sin ajustar, sobra cantidad entre varios renglones"))
    for r in ajustes_no_verificados:
        codigo = r.remito_lines[0].codigo_articulo
        cantidad_remito = sum(linea.cantidad for linea in r.remito_lines)
        precio_neto = sum(linea.subtotal for linea in r.remito_lines) / cantidad_remito if cantidad_remito else 0.0
        impacto = round(r.cantidad_diferencia * precio_neto, 2)
        impactos.append((codigo, impacto, "ajuste de cantidad no se pudo verificar"))
    if impactos:
        impactos.sort(key=lambda t: abs(t[1]), reverse=True)
        lineas_reporte.append("")
        lineas_reporte.append("Diferencias que explican el subtotal (de mayor a menor):")
        for codigo, impacto, motivo in impactos:
            signo = "sistema de más" if impacto > 0 else "sistema de menos"
            lineas_reporte.append(f"  {codigo}: ${abs(impacto):,.2f} ({signo}, {motivo})")

    lineas_reporte += [
        "",
        f"Subtotal sistema: ${validacion.subtotal_sistema:,.2f}",
        f"Subtotal factura: ${validacion.subtotal_factura:,.2f}",
        f"{validacion.detalle} (de referencia -- precio y descuentos todavía no se "
        "validan en esta etapa, no es lo que decide si se puede guardar)",
        "",
        ">>> NO guardes todavía: hay códigos/cantidades sin resolver (ver arriba). La "
        "pestaña quedó abierta. <<<"
        if (sin_ningun_match or codigos_sin_resolver)
        else ">>> Códigos y cantidades OK. Precio y descuentos NO están validados en "
        "esta etapa -- revisalos a mano antes de guardar. <<<",
    ]
    return "\n".join(lineas_reporte)


def procesar_factura_generico(
    pdf_path: Path,
    client: CentumBrowserClient,
    carpetas: Carpetas,
    tipo_comprobante: str = "Factura de Compras",
    punto_venta: str | None = None,
    numero: str | None = None,
    es_ultima_del_lote: bool = False,
) -> str:
    """Camino genérico para proveedores SIN parser calibrado todavía (ver
    extraccion_generica.py) -- pedido explícito del usuario para no
    depender de calibrar cada proveedor antes de poder usar el agente.

    Solo compara CÓDIGO y CANTIDAD -- no hay precio confiable en esta vía
    (extraer_lineas_generico no lo intenta), así que NO valida precio,
    NO toca descuentos, y NO carga Regímenes Especiales (sigue haciendo
    falta un parser por proveedor para eso). Sí actúa sobre lo que puede
    decidir solo con código y cantidad: elimina excedentes, ajusta
    cantidades parciales (mismo truco de subconjuntos que el flujo
    calibrado) -- para que lo que quede en pantalla sea el comprobante
    real, no el remito crudo con sobrantes. Los faltantes NO se cargan
    solos como Concepto (necesitaría un precio que acá no tenemos, y
    cargarlo en $0 sería un dato falso) -- quedan marcados en el reporte
    para cargarlos a mano con el precio real de la factura."""
    # Confirmado con error real (presupuesto de Autopartes Oro): un
    # comprobante "no oficial" puede no imprimir el CUIT del proveedor en
    # ningún lado (ni siquiera su razón social, solo los datos del
    # comprador) -- antes acá solo se intentaba extraer_cuit_proveedor
    # directo sobre ESE documento puntual. Ahora primero se usa la misma
    # cascada completa que la vía calibrada (identificar_proveedor: CUIT
    # -> razón social -> pista de texto -> nombre de archivo) para
    # resolver un slug ya conocido -- aprovechando que el proveedor puede
    # haberse identificado antes por otro comprobante del mismo lote (ej.
    # la factura real) -- y de ahí sacar su CUIT de cuits.json. Si tampoco
    # eso encuentra nada, cae al intento directo de siempre.
    slug_generico = identificar_proveedor(pdf_path)
    cuit_buscar = (cuit_proveedor(slug_generico) if slug_generico else None) or extraer_cuit_proveedor(pdf_path)
    if cuit_buscar is None:
        return (
            f"NO PROCESADO: no encontré el CUIT del proveedor en '{pdf_path.name}'. "
            "Revisar a mano."
        )

    fecha_factura = extraer_fecha_factura(pdf_path)
    fecha_documento = fecha_factura.strftime("%d/%m/%Y") if fecha_factura else None
    mapping = CodeMappingStore("generico", providers_dir=carpetas.base / "providers_generico")

    client.ir_a_compras_crear()
    client.elegir_proveedor(cuit_buscar, None)
    client.completar_cabecera(
        tipo_comprobante=tipo_comprobante,
        fecha_documento=fecha_documento,
        punto_venta=punto_venta,
        numero=numero,
    )
    client.abrir_remitos_pendientes()
    remitos_pendientes = client.listar_remitos_pendientes()
    numeros_elegidos = _elegir_remitos_mas_cercanos(remitos_pendientes, fecha_factura)
    client.seleccionar_remitos(numeros_elegidos)

    remitos_cargados = client.leer_articulos_cargados()
    codigos_remito = [r.codigo_propio_proveedor or r.codigo_articulo for r in remitos_cargados]
    lineas_factura = extraer_lineas_generico(pdf_path, codigos_remito=codigos_remito)
    resultados = match_remitos_contra_factura(remitos_cargados, lineas_factura, mapping, comparar_precio=False)

    excedentes = [r for r in resultados if r.status.value == "excedente"]
    for r in excedentes:
        for remito_line in r.remito_lines:
            client.marcar_articulo_para_eliminar(
                remito_line.numero_remito,
                remito_line.codigo_articulo,
                remito_line.codigo_propio_proveedor,
                cantidad_esperada=remito_line.cantidad,
            )
    if excedentes:
        client.eliminar_articulos_marcados()

    excedentes_parciales = [r for r in resultados if r.status.value == "excedente_parcial"]
    excedentes_parciales_sin_ajustar = [r for r in excedentes_parciales if len(r.remito_lines) != 1]

    faltantes = [r for r in resultados if r.status.value in ("faltante", "faltante_parcial")]

    ajustes_no_verificados: list[MatchResult] = []
    for r in excedentes_parciales:
        if len(r.remito_lines) == 1:
            remito_line = r.remito_lines[0]
            verificado = client.ajustar_cantidad_excedente_parcial(
                remito_line.numero_remito,
                remito_line.codigo_articulo,
                r.invoice_line.cantidad,
                remito_line.codigo_propio_proveedor,
                cantidad_esperada=remito_line.cantidad,
            )
            if not verificado:
                ajustes_no_verificados.append(r)

    if fecha_documento:
        client.fijar_fecha_documento(fecha_documento)

    client.mostrar_totales()

    numero_comprobante = f"{punto_venta}-{numero}" if punto_venta and numero else pdf_path.name
    # Mismo chequeo que en procesar_factura (ver ahí el error real que lo
    # motivó, Ralux): si no se extrajo ninguna línea de la factura (el
    # extractor genérico falló del todo), TODO el remito queda como
    # "excedente" sin ningún "faltante" -- hay_revision_manual daba falso
    # OK en ese caso.
    hay_algun_match_con_factura = any(r.invoice_line is not None for r in resultados)
    sin_ningun_match = bool(resultados) and not hay_algun_match_con_factura
    hay_revision_manual = bool(
        sin_ningun_match or excedentes_parciales_sin_ajustar or faltantes or ajustes_no_verificados
    )
    if sin_ningun_match:
        notificar_usuario(
            f"Compra genérica con pendientes (CUIT {cuit_buscar})",
            f"Comprobante {numero_comprobante}: ningún artículo matcheó con el remito, "
            "probablemente falló la extracción de código/cantidad. Revisá antes de "
            "continuar, NO guardes.",
        )
    elif hay_revision_manual:
        notificar_usuario(
            f"Compra genérica con pendientes (CUIT {cuit_buscar})",
            f"Comprobante {numero_comprobante}: código y cantidad procesados, pero hay "
            "cosas para revisar a mano (ver reporte) -- esta vía no valida precio. "
            "NO guardes sin revisar.",
        )
    else:
        notificar_usuario(
            f"Compra genérica lista para revisar (CUIT {cuit_buscar})",
            f"Comprobante {numero_comprobante}: código y cantidad OK. Esta vía NO valida "
            "precio ni descuentos -- revisalos vos antes de guardar.",
        )

    if sin_ningun_match:
        marcador_codigos = (
            ">>> CÓDIGOS Y CANTIDADES: NO OK -- NINGÚN artículo de la factura matcheó con "
            "el remito (todo quedó como excedente). Probablemente falló la extracción de "
            "código/cantidad -- revisar antes de continuar, NO guardar. <<<"
        )
    elif hay_revision_manual:
        marcador_codigos = (
            ">>> CÓDIGOS Y CANTIDADES: NO OK -- hay algo que todavía no coincide con el "
            "comprobante, revisá el detalle abajo. <<<"
        )
    else:
        marcador_codigos = ">>> CÓDIGOS Y CANTIDADES: OK -- lo que ves en pantalla coincide con el comprobante. <<<"

    lineas_reporte = [
        f"Factura: {pdf_path.name}",
        f"Proveedor: genérico (CUIT {cuit_buscar}, sin parser calibrado)",
        f"Fecha factura/presupuesto: "
        f"{fecha_factura.strftime('%d/%m/%Y') if fecha_factura else 'NO ENCONTRADA -- se trajeron TODOS los remitos pendientes, sin filtrar por fecha'}",
        f"Remitos elegidos (ventana de {RANGO_DIAS_REMITOS} días): {', '.join(numeros_elegidos) or '(ninguno)'}",
        "",
        marcador_codigos,
        "",
        ">>> Modo genérico: solo se compararon código y cantidad. Precio, descuentos "
        "y Regímenes Especiales NO están validados en esta vía -- revisalos a mano. <<<",
        "",
    ]
    for r in resultados:
        codigo = r.remito_lines[0].codigo_articulo if r.remito_lines else r.invoice_line.codigo_proveedor
        aviso = ""
        if r.invoice_line is not None and r.invoice_line.descripcion.startswith("(encontrado por búsqueda"):
            aviso = "  [cantidad SIN CONFIRMAR, encontrado solo por texto]"
        lineas_reporte.append(f"  [{r.status.value}] {codigo}  {r.notes}{aviso}")

    excedentes_parciales_ajustados = [r for r in excedentes_parciales if r not in excedentes_parciales_sin_ajustar]
    if excedentes_parciales_ajustados:
        lineas_reporte.append("")
        lineas_reporte.append("Cantidad ajustada (el proveedor entregó de más que lo facturado):")
        for r in excedentes_parciales_ajustados:
            codigo = r.remito_lines[0].codigo_articulo
            aviso = "  >>> NO SE PUDO VERIFICAR, revisalo a mano <<<" if r in ajustes_no_verificados else ""
            lineas_reporte.append(
                f"  {codigo}: sobraban {r.cantidad_diferencia}, quedó en {r.invoice_line.cantidad}{aviso}"
            )
    if excedentes_parciales_sin_ajustar:
        lineas_reporte.append("")
        lineas_reporte.append(
            ">>> ATENCIÓN: hay artículos remitidos de más en más de un renglón repetido "
            "del mismo código -- no se pudo decidir solo cuál ajustar, hacelo a mano: <<<"
        )
        for r in excedentes_parciales_sin_ajustar:
            codigo = r.remito_lines[0].codigo_articulo
            lineas_reporte.append(
                f"  {codigo}: sobran {r.cantidad_diferencia} entre {len(r.remito_lines)} renglones "
                f"(dejar {r.invoice_line.cantidad} en total)"
            )
    if faltantes:
        lineas_reporte.append("")
        lineas_reporte.append(
            ">>> ATENCIÓN: facturado pero no remitido -- cargalo a mano como Concepto "
            "'Mercaderías Varias' con el precio real de la factura (acá no se cargó "
            "solo porque esta vía no tiene precio confiable): <<<"
        )
        for r in faltantes:
            cantidad = r.cantidad_diferencia if r.status.value == "faltante_parcial" else r.invoice_line.cantidad
            lineas_reporte.append(f"  {r.invoice_line.codigo_proveedor}: {cantidad}")

    if es_ultima_del_lote and (excedentes or excedentes_parciales):
        lineas_reporte.append("")
        lineas_reporte.append(
            ">>> ÚLTIMA FACTURA DEL LOTE: esto quedó pendiente de suscribir y "
            "NINGUNA otra factura de esta corrida lo va a cubrir -- si no esperás "
            "otra factura o un presupuesto del proveedor que lo incluya, revisalo: <<<"
        )
        for r in excedentes:
            for remito_line in r.remito_lines:
                lineas_reporte.append(
                    f"  {remito_line.codigo_articulo}: {remito_line.cantidad} eliminado de esta compra"
                )
        for r in excedentes_parciales:
            codigo = r.remito_lines[0].codigo_articulo
            lineas_reporte.append(f"  {codigo}: {r.cantidad_diferencia} quedó pendiente")

    lineas_reporte += [
        "",
        ">>> Revisá código, cantidad, precio y descuentos a mano -- esta vía no "
        "valida precio. Guardá en Centum solo si está todo OK. <<<",
    ]
    return "\n".join(lineas_reporte)


def correr_watcher(
    carpeta_base: Path,
    modo: str,
    headless: bool,
    proveedor_test: str | None = None,
    tipo_comprobante: str | None = None,
    fecha_documento: str | None = None,
    punto_venta: str | None = None,
    numero: str | None = None,
    factura_pdf: str | None = None,
) -> None:
    print(f"campomar_compras versión: {VERSION}")
    carpetas = Carpetas(carpeta_base)
    carpetas.crear()
    credenciales = _credenciales_desde_entorno()

    with sync_playwright() as p:
        # --start-maximized + viewport=None: si no, Chromium arranca con un
        # viewport chico (1280x720 por defecto) adentro de una ventana más
        # grande y queda una franja gris a la derecha/abajo sin usar.
        browser = p.chromium.launch(headless=headless, args=None if headless else ["--start-maximized"])
        context = browser.new_context(no_viewport=not headless)
        page = context.new_page()
        client = CentumBrowserClient(page, directorio_debug=carpetas.base / "debug")
        client.login(credenciales)

        if modo == "solo-login":
            print("Login OK. Dejo el navegador abierto 30s para que confirmes visualmente.")
            time.sleep(30)
            return

        if modo == "solo-navegacion":
            client.ir_a_compras_crear()
            print("Navegación a Compras > Compras > Crear OK. Dejo el navegador abierto 30s.")
            time.sleep(30)
            return

        if modo == "solo-proveedor":
            client.ir_a_compras_crear()
            nombre = nombre_centum(proveedor_test) if proveedor_test else None
            cuit = cuit_proveedor(proveedor_test) if proveedor_test else None
            if not nombre or not cuit:
                raise SystemExit(
                    f"Falta nombre y/o CUIT para '{proveedor_test}' en "
                    f"campomar_compras/providers/nombres_centum.json y cuits.json, "
                    f"o no pasaste --proveedor-test."
                )
            client.elegir_proveedor(cuit, nombre)
            print(f"Elegir proveedor '{nombre}' OK. Dejo el navegador abierto 30s.")
            time.sleep(30)
            return

        if modo == "solo-remitos":
            client.ir_a_compras_crear()
            nombre = nombre_centum(proveedor_test) if proveedor_test else None
            cuit = cuit_proveedor(proveedor_test) if proveedor_test else None
            if not nombre or not cuit:
                raise SystemExit(
                    f"Falta nombre y/o CUIT para '{proveedor_test}' en "
                    f"campomar_compras/providers/nombres_centum.json y cuits.json, "
                    f"o no pasaste --proveedor-test."
                )
            client.elegir_proveedor(cuit, nombre)
            client.completar_cabecera(
                tipo_comprobante=tipo_comprobante or "Factura de Compras",
                fecha_documento=fecha_documento,
                punto_venta=punto_venta,
                numero=numero,
            )
            client.abrir_remitos_pendientes()
            remitos = client.listar_remitos_pendientes()
            print(f"Cabecera OK. Remitos pendientes encontrados: {len(remitos)}")
            for r in remitos:
                print(f"  {r}")
            print("Dejo el navegador abierto 30s.")
            time.sleep(30)
            return

        if modo == "solo-articulos":
            client.ir_a_compras_crear()
            nombre = nombre_centum(proveedor_test) if proveedor_test else None
            cuit = cuit_proveedor(proveedor_test) if proveedor_test else None
            if not nombre or not cuit:
                raise SystemExit(
                    f"Falta nombre y/o CUIT para '{proveedor_test}' en "
                    f"campomar_compras/providers/nombres_centum.json y cuits.json, "
                    f"o no pasaste --proveedor-test."
                )
            client.elegir_proveedor(cuit, nombre)
            client.completar_cabecera(
                tipo_comprobante=tipo_comprobante or "Factura de Compras",
                fecha_documento=fecha_documento,
                punto_venta=punto_venta,
                numero=numero,
            )
            client.abrir_remitos_pendientes()
            remitos = client.listar_remitos_pendientes()
            fecha_factura = None
            if fecha_documento:
                import datetime as _dt

                d, m, a = (int(x) for x in fecha_documento.split("/"))
                fecha_factura = _dt.date(a, m, d)
            numeros_elegidos = _elegir_remitos_mas_cercanos(remitos, fecha_factura)
            print(f"Remitos elegidos (ventana de {RANGO_DIAS_REMITOS} días): {numeros_elegidos}")
            client.seleccionar_remitos(numeros_elegidos)
            articulos = client.leer_articulos_cargados()
            print(f"Artículos cargados: {len(articulos)}")
            for a in articulos:
                print(f"  {a}")
            print("Dejo el navegador abierto 30s.")
            time.sleep(30)
            return

        if modo == "solo-eliminar":
            client.ir_a_compras_crear()
            nombre = nombre_centum(proveedor_test) if proveedor_test else None
            cuit = cuit_proveedor(proveedor_test) if proveedor_test else None
            if not nombre or not cuit:
                raise SystemExit(
                    f"Falta nombre y/o CUIT para '{proveedor_test}' en "
                    f"campomar_compras/providers/nombres_centum.json y cuits.json, "
                    f"o no pasaste --proveedor-test."
                )
            client.elegir_proveedor(cuit, nombre)
            client.completar_cabecera(
                tipo_comprobante=tipo_comprobante or "Factura de Compras",
                fecha_documento=fecha_documento,
                punto_venta=punto_venta,
                numero=numero,
            )
            client.abrir_remitos_pendientes()
            remitos = client.listar_remitos_pendientes()
            fecha_factura = None
            if fecha_documento:
                import datetime as _dt

                d, m, a = (int(x) for x in fecha_documento.split("/"))
                fecha_factura = _dt.date(a, m, d)
            numeros_elegidos = _elegir_remitos_mas_cercanos(remitos, fecha_factura)
            client.seleccionar_remitos(numeros_elegidos)
            articulos = client.leer_articulos_cargados()
            if not articulos:
                raise SystemExit("No se cargó ningún artículo, no hay nada para eliminar de prueba.")
            primero = articulos[0]
            print(f"Voy a marcar para eliminar (solo de prueba): {primero}")
            client.marcar_articulo_para_eliminar(
                primero.numero_remito, primero.codigo_articulo, primero.codigo_propio_proveedor
            )
            client.eliminar_articulos_marcados()
            print("eliminar_articulos_marcados OK (sin error). Dejo el navegador abierto 30s para que confirmes visualmente.")
            time.sleep(30)
            return

        if modo == "solo-validar":
            if factura_pdf:
                pdfs_a_procesar = [(Path(factura_pdf), punto_venta, numero)]
            else:
                # No hace falta escribir ni renombrar nada: toma todos los
                # PDFs que haya en facturas_pendientes y los procesa de a
                # uno, en orden de la FECHA DE LA FACTURA (no del nombre
                # del archivo) -- pedido del usuario, para suscribirlos en
                # el orden real en que se facturaron. punto_venta/numero
                # se sacan solos del PDF, con el extractor calibrado del
                # proveedor si lo tiene (ver PROVIDER_COMPROBANTE_PARSERS)
                # y si no con el patrón genérico "NNNN-NNNNNNNN" (ver
                # extraer_comprobante_factura, confirmado real en varios
                # proveedores sin relación entre sí); si tampoco eso
                # encuentra nada, quedan en blanco para completar a mano.
                pendientes = sorted(carpetas.pendientes.glob("*.pdf"))
                if not pendientes:
                    raise SystemExit(
                        f"No hay ningún PDF en {carpetas.pendientes} y no pasaste --factura-pdf. "
                        "Poné la factura ahí (con el nombre que tenga) o pasá la ruta con --factura-pdf."
                    )

                def _fecha_para_orden(p: Path) -> datetime.date:
                    try:
                        slug_p = identificar_proveedor(p)
                        extractor = PROVIDER_FECHA_PARSERS.get(slug_p, extraer_fecha_factura)
                        return extractor(p) or datetime.date.max
                    except Exception:  # noqa: BLE001 - si no se puede leer, va al final
                        return datetime.date.max

                pendientes.sort(key=_fecha_para_orden)

                def _comprobante_para(p: Path) -> tuple[str | None, str | None]:
                    try:
                        slug_p = identificar_proveedor(p)
                        extractor = PROVIDER_COMPROBANTE_PARSERS.get(slug_p, extraer_comprobante_factura)
                        resultado = extractor(p)
                        return resultado if resultado else (None, None)
                    except Exception:  # noqa: BLE001 - si no se puede leer, queda para completar a mano
                        return None, None

                pdfs_a_procesar = [(p, *_comprobante_para(p)) for p in pendientes]
                if len(pdfs_a_procesar) > 1:
                    print(f"Encontré {len(pdfs_a_procesar)} PDFs pendientes, los proceso en orden de fecha de factura:")
                    for p, _, _ in pdfs_a_procesar:
                        print(f"  - {p.name}")

            pagina_actual = page
            client_actual = client
            for i, (pdf_path, pv, num) in enumerate(pdfs_a_procesar):
                if i > 0:
                    # Pestaña nueva en el mismo contexto -- comparte
                    # cookies/sesión, así que no hace falta volver a
                    # completar usuario/contraseña. Pero la pestaña en sí
                    # arranca en blanco (about:blank): confirmado con
                    # error real que, sin este goto, ir_a_compras_crear()
                    # fallaba buscando el menú porque no había ninguna
                    # página de Centum cargada todavía.
                    print(f"Pasando a la próxima factura ({pdf_path.name})...")
                    pagina_actual = context.new_page()
                    pagina_actual.goto(credenciales.url_login)
                    pagina_actual.wait_for_load_state("networkidle")
                    client_actual = CentumBrowserClient(pagina_actual, directorio_debug=carpetas.base / "debug")
                    # Por las dudas la sesión no se haya mantenido entre
                    # pestañas, si sigue mostrando el formulario de login
                    # se vuelve a loguear antes de seguir.
                    try:
                        pagina_actual.get_by_placeholder("Usuario").wait_for(timeout=3000)
                        client_actual.login(credenciales)
                    except Exception:  # noqa: BLE001 - ya está logueado, el campo no aparece
                        pass

                print(f"Procesando {pdf_path.name}...")
                reporte = procesar_factura(
                    pdf_path,
                    client_actual,
                    carpetas,
                    tipo_comprobante=tipo_comprobante or "Factura de Compras",
                    punto_venta=pv,
                    numero=num,
                    es_ultima_del_lote=(i == len(pdfs_a_procesar) - 1),
                )
                print(reporte)
                print(
                    "Dejo el navegador abierto hasta que vos lo cierres (sin límite de "
                    "tiempo). NUNCA guarda solo -- revisalo, guardalo a mano si está OK, "
                    "y cerrá la ventana del navegador cuando termines."
                )
                # Sin timeout: espera indefinidamente a que la persona
                # cierre la pestaña/el navegador antes de seguir con la
                # próxima factura (si hay más de una). Un timeout fijo no
                # tiene sentido acá -- nadie puede revisar y guardar en
                # Centum en 60 segundos siempre.
                try:
                    pagina_actual.wait_for_event("close", timeout=0)
                except Exception:  # noqa: BLE001 - si ya se cerró de otra forma, no importa
                    pass
            return

        print(f"Vigilando {carpetas.pendientes} cada {POLL_SEGUNDOS}s (Ctrl+C para cortar)...")
        while True:
            for pdf_path in sorted(carpetas.pendientes.glob("*.pdf")):
                print(f"Procesando {pdf_path.name}...")
                navegador_cerrado = False
                try:
                    nueva_pestana = context.new_page()
                    client_factura = CentumBrowserClient(nueva_pestana, directorio_debug=carpetas.base / "debug")
                    # BUG REAL encontrado con evidencia (captura + diagnóstico
                    # de consola): esta pestaña nueva arranca en blanco
                    # (about:blank) y acá nunca se la navegaba a ningún lado
                    # antes de intentar ir_a_compras_crear() -- por eso nunca
                    # encontraba el menú: no es que tardara en cargar, es que
                    # no había NADA cargado, ni siquiera el login. Mismo
                    # patrón que ya se resolvía bien en la rama de
                    # --modo solo-validar con varios PDFs (más abajo en este
                    # archivo): pestaña nueva en el mismo contexto comparte
                    # cookies/sesión, pero igual hay que mandarla a la URL de
                    # Centum y, si no quedó la sesión, volver a loguearse.
                    nueva_pestana.goto(credenciales.url_login)
                    nueva_pestana.wait_for_load_state("networkidle")
                    try:
                        nueva_pestana.get_by_placeholder("Usuario").wait_for(timeout=3000)
                        client_factura.login(credenciales)
                    except Exception:  # noqa: BLE001 - ya está logueado, el campo no aparece
                        pass
                    # Confirmado con error real (Punto de Venta/Número vacíos en
                    # pantalla): el extractor automático de número de
                    # comprobante (ver extraer_comprobante_md/_some/_nosso y
                    # PROVIDER_COMPROBANTE_PARSERS) ya existe y se usa en la
                    # rama de --modo solo-validar con varios PDFs, pero acá en
                    # el bucle principal nunca se llamaba -- procesar_factura()
                    # se quedaba sin punto_venta/numero y dejaba esos dos
                    # campos obligatorios en blanco para completar a mano. Si
                    # el proveedor no tiene extractor propio (o ni se
                    # identifica), se usa el patrón genérico "NNNN-NNNNNNNN"
                    # (ver extraer_comprobante_factura, confirmado real en
                    # varios proveedores sin relación entre sí) antes de
                    # rendirse y dejarlo en blanco.
                    try:
                        slug_pdf = identificar_proveedor(pdf_path)
                        extractor_comprobante = PROVIDER_COMPROBANTE_PARSERS.get(slug_pdf, extraer_comprobante_factura)
                        punto_venta_pdf, numero_pdf = extractor_comprobante(pdf_path) or (None, None)
                    except Exception:  # noqa: BLE001 - si no se puede leer, queda para completar a mano
                        punto_venta_pdf, numero_pdf = None, None
                    reporte = procesar_factura(
                        pdf_path, client_factura, carpetas, punto_venta=punto_venta_pdf, numero=numero_pdf
                    )
                except PasoCentumError as exc:
                    reporte = f"ERROR procesando {pdf_path.name}: {exc}"
                except Exception as exc:  # noqa: BLE001 - cualquier otra falla (ej. el navegador se
                    # cerró a mano) no debe tirar abajo TODO el watcher -- se
                    # reporta igual que un PasoCentumError y se sigue con el
                    # próximo PDF. Confirmado con error real: cerrar el
                    # navegador en el medio de una corrida tiraba un
                    # traceback crudo de Playwright que terminaba el proceso
                    # entero, dejando de vigilar la carpeta sin ningún aviso
                    # claro.
                    reporte = f"ERROR procesando {pdf_path.name}: {exc}"
                    if "closed" in str(exc).lower():
                        navegador_cerrado = True

                (carpetas.reportes / f"{pdf_path.stem}.txt").write_text(reporte, encoding="utf-8")
                shutil.move(str(pdf_path), str(carpetas.procesadas / pdf_path.name))
                print(reporte)
                print("-" * 60)
                if navegador_cerrado:
                    print(
                        "El navegador se cerró (a mano, probablemente) -- no puedo seguir "
                        "vigilando sin él. Volvé a correr el comando para abrir uno nuevo."
                    )
                    return

            time.sleep(POLL_SEGUNDOS)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--carpeta-base", type=Path, default=Path(r"C:\Campomar"))
    parser.add_argument(
        "--modo",
        choices=[
            "solo-login",
            "solo-navegacion",
            "solo-proveedor",
            "solo-remitos",
            "solo-articulos",
            "solo-eliminar",
            "solo-validar",
            "completo",
        ],
        default="solo-login",
        help="Empezar siempre con 'solo-login' para probar sin tocar datos.",
    )
    parser.add_argument(
        "--proveedor-test",
        help="Slug de proveedor (ej. 'nosso', 'ralux') para --modo solo-proveedor / solo-remitos.",
    )
    parser.add_argument("--tipo-comprobante", default="Factura de Compras")
    parser.add_argument("--fecha-documento", help="DD/MM/AAAA, para --modo solo-remitos.")
    parser.add_argument("--punto-venta", help="Para --modo solo-remitos / solo-validar.")
    parser.add_argument("--numero", help="Para --modo solo-remitos / solo-validar.")
    parser.add_argument(
        "--factura-pdf",
        help=(
            "Ruta al PDF real de la factura, para --modo solo-validar. Si se omite, "
            "usa el único PDF que haya en facturas_pendientes (o avisa si hay más de uno)."
        ),
    )
    parser.add_argument("--headless", action="store_true", help="Correr sin mostrar el navegador.")
    args = parser.parse_args()
    correr_watcher(
        args.carpeta_base,
        args.modo,
        args.headless,
        args.proveedor_test,
        args.tipo_comprobante,
        args.fecha_documento,
        args.punto_venta,
        args.numero,
        args.factura_pdf,
    )


if __name__ == "__main__":
    main()
