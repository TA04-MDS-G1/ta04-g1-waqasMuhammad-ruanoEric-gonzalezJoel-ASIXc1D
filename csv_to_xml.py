#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Conversor CSV -> XML con manejo de errores.

Uso como script:
    python csv_a_xml.py                               # incidencies.csv -> incidencies.xml
    python csv_a_xml.py entrada.csv [salida.xml]
    python csv_a_xml.py datos.csv -d ";" -e cp1252    # forzar delimitador / codificación
    python csv_a_xml.py datos.csv --debug             # traceback completo si algo falla

Uso como módulo:
    from csv_a_xml import csv_a_xml, ConversionError
    resultado = csv_a_xml("incidencies.csv", "incidencies.xml")

La lógica de conversión es la de siempre: un <registros> raíz, un <registro> por
fila y una etiqueta por columna con el nombre de la cabecera limpiado para que
sea un nombre XML válido. Lo nuevo es la robustez: detección de codificación y
delimitador, validación de rutas, tolerancia a filas descuadradas, limpieza de
caracteres prohibidos, escritura atómica y verificación del XML resultante.
"""

import argparse
import codecs
import csv
import errno
import functools
import io
import os
import re
import sys
import traceback
import unicodedata
import xml.etree.ElementTree as ET
from xml.parsers import expat


class ConversionError(Exception):
    """Error esperado y explicable al usuario (no es un fallo del programa)."""


# --------------------------------------------------------------------------- #
# Constantes
# --------------------------------------------------------------------------- #
CANDIDATOS_DELIMITADOR = [",", ";", "\t", "|"]
TAM_MUESTRA = 256 * 1024         # caracteres usados para detectar el delimitador
MAX_LONG_ETIQUETA = 100          # longitud máxima de un nombre de etiqueta
MAX_LINEAS_REGISTRO = 500        # a partir de aquí se sospecha de una comilla sin cerrar
RESERVADOS = {"registro", "registros"}   # nombres que usa la propia estructura

FIRMAS_BINARIAS = {
    b"PK\x03\x04": "un archivo ZIP / Excel moderno (.xlsx)",
    b"\xd0\xcf\x11\xe0": "un archivo de Excel antiguo (.xls)",
    b"%PDF": "un PDF",
    b"\x1f\x8b": "un archivo comprimido (gzip)",
    b"\x89PNG": "una imagen PNG",
    b"\xff\xd8\xff": "una imagen JPEG",
}

# Caracteres que XML 1.0 NO admite en el contenido de texto
_RE_ILEGAL = re.compile(r"[^\x09\x0A\x0D\x20-\uD7FF\uE000-\uFFFD\U00010000-\U0010FFFF]")

# Bytes de control (excepto tab, salto de línea, retorno de carro y salto de página)
_RE_CONTROL_BYTES = re.compile(rb"[\x00-\x08\x0b\x0e-\x1f]")

# Primera línea que escribe Excel para indicar el separador: "sep=;"
_RE_SEP = re.compile(r"\ufeff?sep=[^\r\n]\r?\n?")


# --------------------------------------------------------------------------- #
# Utilidades de rutas y errores del sistema operativo
# --------------------------------------------------------------------------- #
def _normalizar_ruta(ruta, descripcion):
    try:
        ruta = os.fspath(ruta)
    except TypeError:
        raise ConversionError(
            f"La ruta del {descripcion} no es válida: se esperaba texto y se recibió "
            f"{type(ruta).__name__}."
        ) from None
    if isinstance(ruta, bytes):
        ruta = os.fsdecode(ruta)
    ruta = ruta.strip().strip("\"'").strip()      # rutas copiadas con comillas
    if not ruta:
        raise ConversionError(f"No has indicado la ruta del {descripcion}.")
    if "\x00" in ruta:
        raise ConversionError(f"La ruta del {descripcion} contiene un carácter nulo.")
    return os.path.abspath(os.path.expanduser(ruta))


def _describir_os(e, ruta_defecto, ruta_entrada):
    ruta = e.filename if isinstance(e.filename, str) else ruta_defecto
    accion = "leer" if os.path.normcase(os.path.abspath(ruta)) == os.path.normcase(ruta_entrada) else "escribir"
    if isinstance(e, FileNotFoundError):
        motivo = "no existe (o falta alguna carpeta de la ruta)"
    elif isinstance(e, PermissionError):
        motivo = "sin permisos, o el archivo está abierto en otro programa (cierra Excel u otro programa que lo use)"
    elif isinstance(e, IsADirectoryError):
        motivo = "es una carpeta, no un archivo"
    elif isinstance(e, NotADirectoryError):
        motivo = "una parte de la ruta no es una carpeta"
    elif e.errno == errno.ENOSPC:
        motivo = "no queda espacio libre en el disco"
    elif e.errno == errno.ENAMETOOLONG:
        motivo = "el nombre o la ruta es demasiado largo"
    elif e.errno == errno.EROFS:
        motivo = "el disco es de solo lectura"
    else:
        motivo = e.strerror or str(e)
    return ConversionError(f"No se pudo {accion} '{ruta}': {motivo}.")


def _sugerir_csv(ruta):
    carpeta = os.path.dirname(ruta) or os.getcwd()
    if not os.path.isdir(carpeta):
        return f"\nLa carpeta '{carpeta}' no existe."
    try:
        csvs = sorted(n for n in os.listdir(carpeta) if n.lower().endswith(".csv"))
    except OSError:
        return ""
    if not csvs:
        return f"\nNo hay archivos .csv en '{carpeta}'."
    mas = f" (y {len(csvs) - 8} más)" if len(csvs) > 8 else ""
    return f"\nArchivos .csv en '{carpeta}': {', '.join(csvs[:8])}{mas}"


def _comprobar_entrada(ruta):
    if not os.path.exists(ruta):
        raise ConversionError(f"No se encuentra el archivo de entrada: {ruta}{_sugerir_csv(ruta)}")
    if os.path.isdir(ruta):
        raise ConversionError(f"La entrada es una carpeta, no un archivo: {ruta}")
    if not os.path.isfile(ruta):
        raise ConversionError(f"La entrada no es un archivo normal: {ruta}")
    if not os.access(ruta, os.R_OK):
        raise ConversionError(f"No tienes permiso de lectura sobre: {ruta}")
    if os.path.getsize(ruta) == 0:
        raise ConversionError(f"El archivo de entrada está vacío (0 bytes): {ruta}")


def _comprobar_salida(ruta_in, ruta_out):
    if os.path.isdir(ruta_out):
        raise ConversionError(f"La ruta de salida es una carpeta, no un archivo: {ruta_out}")
    mismo = os.path.normcase(ruta_in) == os.path.normcase(ruta_out)
    if not mismo and os.path.exists(ruta_out):
        try:
            mismo = os.path.samefile(ruta_in, ruta_out)
        except OSError:
            mismo = False
    if mismo:
        raise ConversionError("La salida y la entrada son el mismo archivo: se sobrescribiría el CSV original.")
    carpeta = os.path.dirname(ruta_out)
    try:
        os.makedirs(carpeta, exist_ok=True)
    except OSError as e:
        raise _describir_os(e, carpeta, ruta_in) from e
    if not os.access(carpeta, os.W_OK):
        raise ConversionError(f"No tienes permiso de escritura en la carpeta: {carpeta}")
    if os.path.exists(ruta_out) and not os.access(ruta_out, os.W_OK):
        raise ConversionError(f"El archivo de salida ya existe y no se puede sobrescribir: {ruta_out}")


# --------------------------------------------------------------------------- #
# Codificación
# --------------------------------------------------------------------------- #
def _decodifica_todo(ruta, enc):
    """True si TODO el archivo se decodifica sin errores con `enc` (memoria constante)."""
    decodificador = codecs.getincrementaldecoder(enc)(errors="strict")
    with open(ruta, "rb") as f:
        while True:
            trozo = f.read(1 << 20)
            if not trozo:
                return True
            try:
                decodificador.decode(trozo)      # final=False: tolera un carácter cortado al final
            except UnicodeDecodeError:
                return False


def _detectar_codificacion(ruta, pedida, avisos):
    if pedida is not None:
        try:
            "a".encode(pedida)
            b"a".decode(pedida)
        except (LookupError, ValueError, TypeError):
            raise ConversionError(
                f"Codificación desconocida o no válida para texto: '{pedida}'. "
                "Ejemplos: utf-8, cp1252, latin-1, utf-16."
            ) from None

    with open(ruta, "rb") as f:
        cabecera = f.read(8192)

    for firma, nombre in FIRMAS_BINARIAS.items():
        if cabecera.startswith(firma):
            raise ConversionError(
                f"'{os.path.basename(ruta)}' parece {nombre}, no un CSV de texto. "
                "Exporta o guarda primero el archivo como CSV."
            )

    # 1) BOM: es información explícita dentro del propio archivo
    bom = None
    if cabecera.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        bom = "utf-32"
    elif cabecera.startswith(codecs.BOM_UTF8):
        bom = "utf-8-sig"
    elif cabecera.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        bom = "utf-16"
    if bom:
        if pedida and codecs.lookup(pedida).name != codecs.lookup(bom).name \
                and not (bom == "utf-8-sig" and codecs.lookup(pedida).name == "utf-8"):
            avisos.append(f"El archivo declara su codificación ({bom}); se ignora encoding='{pedida}'.")
        return bom

    # 2) UTF-16 sin BOM: muchos NUL alternados en posiciones pares o impares
    if b"\x00" in cabecera:
        pares = cabecera[0::2].count(0)
        impares = cabecera[1::2].count(0)
        total = len(cabecera)
        if impares > total * 0.25 and pares < impares * 0.1:
            avisos.append("El archivo parece UTF-16 (little endian) sin BOM; se ha leído como utf-16-le.")
            return "utf-16-le"
        if pares > total * 0.25 and impares < pares * 0.1:
            avisos.append("El archivo parece UTF-16 (big endian) sin BOM; se ha leído como utf-16-be.")
            return "utf-16-be"

    # 3) ¿Binario? Un texto normal casi no tiene bytes de control; un binario, muchos.
    #    (Un NUL suelto se tolera: se limpia más adelante con un aviso.)
    controles = len(_RE_CONTROL_BYTES.findall(cabecera))
    if controles > max(2, len(cabecera) * 0.02):
        raise ConversionError(
            f"'{os.path.basename(ruta)}' contiene datos binarios (bytes de control): no parece un CSV de texto."
        )

    # 4) Codificación pedida por el usuario, si realmente sirve
    if pedida is not None:
        if _decodifica_todo(ruta, pedida):
            return pedida
        avisos.append(f"El archivo no está en '{pedida}'; se ha detectado la codificación automáticamente.")

    # 5) Autodetección: UTF-8 estricto -> cp1252 (Excel/Windows) -> latin-1 (nunca falla)
    if _decodifica_todo(ruta, "utf-8"):
        return "utf-8"
    if _decodifica_todo(ruta, "cp1252"):
        avisos.append("El archivo no estaba en UTF-8; se ha leído como cp1252 (Windows/Excel).")
        return "cp1252"
    avisos.append("El archivo no estaba en UTF-8 ni cp1252; se ha leído como latin-1.")
    return "latin-1"


# --------------------------------------------------------------------------- #
# Delimitador
# --------------------------------------------------------------------------- #
def _delimitador_valido(c):
    return isinstance(c, str) and len(c) == 1 and c not in '"\r\n'


def _normalizar_delimitador(pedido):
    if pedido is None:
        return None
    if not isinstance(pedido, str):
        raise ConversionError(f"El delimitador debe ser texto (por ejemplo ',' o ';'), no {type(pedido).__name__}.")
    if pedido.lower() in ("auto", "automatico", "automático"):
        return None
    if pedido.lower() in ("\\t", "tab", "tabulador"):
        return "\t"
    if not _delimitador_valido(pedido):
        raise ConversionError(
            f"Delimitador no válido: {pedido!r}. Debe ser UN solo carácter (',' ';' '|' o 'tab'), "
            "distinto de comillas y saltos de línea; o 'auto' para detectarlo."
        )
    return pedido


def _nombre_delimitador(d):
    return "TAB" if d == "\t" else repr(d)


def _puntuar_delimitador(muestra, truncada, delimitador):
    """(consistencia, nº de columnas): más alto = mejor candidato."""
    filas, agotada = [], True
    try:
        for fila in csv.reader(io.StringIO(muestra, newline=""), delimiter=delimitador):
            if any(c.strip() for c in fila):
                filas.append(fila)
            if len(filas) >= 200:
                agotada = False
                break
    except csv.Error:
        return (0.0, 0)
    if truncada and agotada and len(filas) > 1:
        filas.pop()                      # la última fila de la muestra puede estar cortada
    if not filas or len(filas[0]) < 2:
        return (0.0, 0)
    n = len(filas[0])
    return (round(sum(len(f) == n for f in filas) / len(filas), 3), n)


def _resolver_delimitador(ruta, enc, pedido, avisos):
    explicito = _normalizar_delimitador(pedido)
    with open(ruta, "r", encoding=enc, errors="replace", newline="") as f:
        muestra = f.read(TAM_MUESTRA)
        truncada = bool(f.read(1))

    declarado = None
    m = _RE_SEP.match(muestra)
    if m:
        if _delimitador_valido(m.group(0).lstrip("\ufeff")[4]):
            declarado = m.group(0).lstrip("\ufeff")[4]
        muestra = muestra[m.end():]

    puntos = {d: _puntuar_delimitador(muestra, truncada, d) for d in CANDIDATOS_DELIMITADOR}
    mejor = max(CANDIDATOS_DELIMITADOR, key=lambda d: (puntos[d], -CANDIDATOS_DELIMITADOR.index(d)))
    if puntos[mejor][1] < 2:
        mejor = None

    if explicito is not None:
        if mejor is not None and mejor != explicito and _puntuar_delimitador(muestra, truncada, explicito)[1] < 2:
            avisos.append(
                f"Con el delimitador {_nombre_delimitador(explicito)} el archivo sale con una sola columna, "
                f"pero parece usar {_nombre_delimitador(mejor)}. Si el resultado no es el esperado, "
                f"prueba con delimitador={mejor!r}."
            )
        return explicito
    return declarado or mejor or ","


# --------------------------------------------------------------------------- #
# Limpieza de nombres de etiqueta y de valores (misma lógica, más estricta)
# --------------------------------------------------------------------------- #
def _quitar_acentos(texto):
    """Quita diacríticos solo de letras latinas: 'Ubicación' -> 'Ubicacion' (no toca otros alfabetos)."""
    salida = []
    for c in texto:
        if c.isascii():
            salida.append(c)
            continue
        d = unicodedata.normalize("NFKD", c)
        if d and d[0].isascii():
            salida.append("".join(x for x in d if not unicodedata.combining(x)))
        else:
            salida.append(c)
    return "".join(salida)


@functools.lru_cache(maxsize=None)
def _char_valido(c, inicio):
    """
    ¿Admite un parser XML real el carácter `c` en un nombre de etiqueta?
    Se pregunta al propio parser (expat) en lugar de fiarse de tablas: el estándar
    permite cosas (p. ej. emojis) que los parsers reales rechazan.
    """
    if c.isascii():
        return c.isalpha() or c == "_" or (not inicio and (c.isdigit() or c in "-."))
    fragmento = f"<{c}b/>" if inicio else f"<a{c}b/>"
    try:
        expat.ParserCreate().Parse(fragmento, True)
        return True
    except (expat.ExpatError, UnicodeError, ValueError):
        return False


def _sanear_nombre(texto):
    """Sustituye cada tramo de caracteres no válidos (espacios, "/", ":", emojis...) por un "_"."""
    salida, previo_invalido = [], False
    for c in texto:
        if _char_valido(c, False):
            salida.append(c)
            previo_invalido = False
        elif not previo_invalido:
            salida.append("_")
            previo_invalido = True
    return "".join(salida)


def limpiar_etiqueta(nombre, usadas, posicion):
    """Convierte un encabezado de CSV en un nombre de etiqueta XML válido y único."""
    texto = _quitar_acentos((nombre or "").replace("\ufeff", "").strip())
    texto = _sanear_nombre(texto).strip("_")
    texto = texto[:MAX_LONG_ETIQUETA].strip("_")
    if not texto:
        texto = f"campo_{posicion}"                       # cabecera vacía o solo símbolos
    elif not _char_valido(texto[0], True):
        texto = "campo_" + texto                          # no puede empezar por número, "-" o "."
    if texto[:3].lower() == "xml" or texto in RESERVADOS:
        texto = "campo_" + texto                          # reservado por XML / por la estructura
    base, n = texto, 2
    while texto in usadas:                                # evitar duplicados
        texto = f"{base}_{n}"
        n += 1
    usadas.add(texto)
    return texto


def limpiar_valor(valor, stats=None):
    """Normaliza saltos de línea y elimina caracteres que XML 1.0 no permite."""
    if "\r" in valor:
        valor = valor.replace("\r\n", "\n").replace("\r", "\n")
    valor, n = _RE_ILEGAL.subn("", valor)
    if n and stats is not None:
        stats["eliminados"] += n
    return valor


# --------------------------------------------------------------------------- #
# Conversión
# --------------------------------------------------------------------------- #
def _lineas(entrada, estado):
    """Líneas del CSV sin bytes nulos y sin la línea 'sep=;' que añade Excel."""
    primera = True
    for linea in entrada:
        if primera:
            primera = False
            if _RE_SEP.fullmatch(linea):
                estado["saltadas"] = 1
                continue
        if "\x00" in linea:
            estado["nulos"] += linea.count("\x00")
            linea = linea.replace("\x00", "")
        yield linea


def _subir_limite_csv():
    limite = sys.maxsize
    while True:
        try:
            csv.field_size_limit(limite)
            return
        except OverflowError:
            limite //= 2


def _ejemplos(lineas, total, maximo=5):
    txt = ", ".join(str(n) for n in lineas[:maximo])
    return txt + (f" y {total - maximo} más" if total > maximo else "")


def _convertir(ruta_in, ruta_tmp, enc, delim, avisos):
    estado = {"nulos": 0, "saltadas": 0}
    st = {"eliminados": 0, "vacias": 0,
          "cortas": 0, "cortas_ej": [], "largas": 0, "largas_ej": []}
    registros = 0
    avisado_comilla = False

    limite_previo = csv.field_size_limit()
    _subir_limite_csv()
    try:
        with open(ruta_in, "r", encoding=enc, errors="replace", newline="") as entrada, \
                open(ruta_tmp, "w", encoding="utf-8", newline="\n") as salida:
            lector = csv.reader(_lineas(entrada, estado), delimiter=delim)
            try:
                # --- cabecera: primera fila con contenido ---
                cabecera = None
                for fila in lector:
                    if any(c.strip() for c in fila):
                        cabecera = fila
                        break
                if cabecera is None:
                    raise ConversionError("El archivo no contiene datos: solo tiene líneas en blanco.")
                cabecera[0] = cabecera[0].lstrip("\ufeff")

                usadas, etiquetas, renombradas = set(), [], []
                for i, nombre in enumerate(cabecera, 1):
                    etiqueta = limpiar_etiqueta(nombre, usadas, i)
                    etiquetas.append(etiqueta)
                    if nombre.strip().replace(" ", "_") != etiqueta:
                        visible = " ".join(nombre.split())[:60] or "(vacía)"
                        renombradas.append((visible, etiqueta))
                ncols = len(etiquetas)
                if ncols == 1:
                    avisos.append("Solo se ha detectado UNA columna. Si no es lo esperado, revisa el delimitador.")

                # --- filas ---
                anterior = lector.line_num
                for fila in lector:
                    inicio = anterior + 1 + estado["saltadas"]
                    ocupadas = lector.line_num - anterior
                    anterior = lector.line_num

                    if ocupadas > MAX_LINEAS_REGISTRO and not avisado_comilla:
                        avisado_comilla = True
                        avisos.append(
                            f"El registro que empieza en la línea {inicio} ocupa {ocupadas} líneas: "
                            "puede haber unas comillas (\") sin cerrar."
                        )

                    if not any(c.strip() for c in fila):          # línea vacía o solo separadores
                        st["vacias"] += 1
                        continue

                    n = len(fila)
                    if n < ncols:
                        st["cortas"] += 1
                        if len(st["cortas_ej"]) < 5:
                            st["cortas_ej"].append(inicio)
                        fila = fila + [""] * (ncols - n)
                    elif n > ncols:
                        sobrantes = fila[ncols:]
                        if not any(c.strip() for c in sobrantes):  # separador final sin datos
                            fila = fila[:ncols]
                        else:
                            st["largas"] += 1
                            if len(st["largas_ej"]) < 5:
                                st["largas_ej"].append(inicio)
                            while len(etiquetas) < n:
                                pos = len(etiquetas) + 1
                                etiquetas.append(limpiar_etiqueta(f"campo_{pos}", usadas, pos))

                    registro = ET.Element("incidencia", {"id": str(registros + 1)})
                    for etiqueta, valor in zip(etiquetas, fila):
                        ET.SubElement(registro, etiqueta).text = limpiar_valor(valor, st)
                    ET.indent(registro, space="  ", level=1)

                    if registros == 0:
                        salida.write("<?xml version='1.0' encoding='utf-8'?>\n<incidencias>\n")
                    salida.write("  " + ET.tostring(registro, encoding="unicode") + "\n")
                    registros += 1

                if registros == 0:
                    salida.write("<?xml version='1.0' encoding='utf-8'?>\n<incidencias />\n")
                    avisos.append("El CSV solo tiene cabecera, sin filas de datos: el XML no contiene registros.")
                else:
                    salida.write("</incidencias>\n")

            except csv.Error as e:
                raise ConversionError(
                    f"Error al leer el CSV cerca de la línea {lector.line_num + estado['saltadas']}: {e}"
                ) from e
    finally:
        csv.field_size_limit(limite_previo)

    # --- avisos agregados ---
    if st["vacias"]:
        avisos.append(f"Se omitieron {st['vacias']} fila(s) vacía(s).")
    if st["cortas"]:
        avisos.append(
            f"{st['cortas']} fila(s) tenían MENOS columnas que la cabecera (líneas "
            f"{_ejemplos(st['cortas_ej'], st['cortas'])}); se rellenaron con valores vacíos."
        )
    if st["largas"]:
        avisos.append(
            f"{st['largas']} fila(s) tenían MÁS columnas que la cabecera (líneas "
            f"{_ejemplos(st['largas_ej'], st['largas'])}); las columnas extra se guardaron como campo_N."
        )
    if st["eliminados"]:
        avisos.append(f"Se eliminaron {st['eliminados']} carácter(es) no permitidos en XML (de control u otros).")
    if estado["nulos"]:
        avisos.append(f"Se eliminaron {estado['nulos']} byte(s) nulos del CSV.")
    if estado["saltadas"]:
        avisos.append("Se ignoró la primera línea 'sep=' que añade Excel.")

    return {"registros": registros, "columnas": ncols, "etiquetas": etiquetas[:ncols],
            "renombradas": renombradas}


def _verificar_xml(ruta_tmp, esperados):
    """Re-lee el XML generado con un parser real antes de darlo por bueno."""
    cuenta = 0

    def fin(nombre):
        nonlocal cuenta
        if nombre == "incidencia":
            cuenta += 1

    parser = expat.ParserCreate()
    parser.EndElementHandler = fin
    try:
        with open(ruta_tmp, "rb") as f:
            parser.ParseFile(f)
    except expat.ExpatError as e:
        raise ConversionError(
            f"El XML generado no es válido ({expat.ErrorString(e.code)}, línea {e.lineno}). No se ha guardado."
        ) from e
    if cuenta != esperados:
        raise ConversionError(
            f"El XML generado tiene {cuenta} registros pero se esperaban {esperados}. No se ha guardado."
        )


def csv_a_xml(archivo_csv, archivo_xml, delimitador="auto", encoding="auto"):
    """
    Convierte un CSV en XML. Devuelve un diccionario con el resumen
    (registros, columnas, codificación, delimitador, avisos...).
    Lanza ConversionError con un mensaje claro ante cualquier problema esperable.
    """
    if sys.version_info < (3, 9):
        raise ConversionError("Se necesita Python 3.9 o superior (por ET.indent).")

    ruta_in = _normalizar_ruta(archivo_csv, "CSV de entrada")
    ruta_out = _normalizar_ruta(archivo_xml, "XML de salida")
    _comprobar_entrada(ruta_in)
    _comprobar_salida(ruta_in, ruta_out)

    avisos = []
    pedida = None
    if encoding is not None and not (isinstance(encoding, str) and encoding.strip().lower() in ("", "auto")):
        pedida = encoding if isinstance(encoding, str) else str(encoding)

    ruta_tmp = f"{ruta_out}.{os.getpid()}.tmp"
    try:
        try:
            enc = _detectar_codificacion(ruta_in, pedida, avisos)
            delim = _resolver_delimitador(ruta_in, enc, delimitador, avisos)
            res = _convertir(ruta_in, ruta_tmp, enc, delim, avisos)
            _verificar_xml(ruta_tmp, res["registros"])
            os.replace(ruta_tmp, ruta_out)          # atómico: o queda el XML nuevo completo o el anterior
        except OSError as e:
            raise _describir_os(e, ruta_out, ruta_in) from e
        except MemoryError:
            raise ConversionError("Memoria insuficiente: algún campo o fila es enorme.") from None
    finally:
        try:
            if os.path.exists(ruta_tmp):
                os.remove(ruta_tmp)
        except OSError:
            pass

    res.update(entrada=ruta_in, salida=ruta_out, codificacion=enc, delimitador=delim, avisos=avisos)
    return res


# --------------------------------------------------------------------------- #
# Línea de comandos
# --------------------------------------------------------------------------- #
def main(argv=None):
    for flujo in (sys.stdout, sys.stderr):
        try:
            flujo.reconfigure(errors="replace")      # consolas que no soportan algún carácter
        except (AttributeError, ValueError):
            pass

    ap = argparse.ArgumentParser(description="Convierte un CSV en XML.")
    ap.add_argument("entrada", nargs="?", default="incidencies.csv", help="CSV de entrada (por defecto: incidencies.csv)")
    ap.add_argument("salida", nargs="?", default=None, help="XML de salida (por defecto: mismo nombre con .xml)")
    ap.add_argument("-d", "--delimitador", default="auto", help="',' ';' '|' 'tab' o 'auto' (por defecto)")
    ap.add_argument("-e", "--encoding", default="auto", help="utf-8, cp1252, latin-1... o 'auto' (por defecto)")
    ap.add_argument("--debug", action="store_true", help="mostrar el traceback completo ante errores")
    args = ap.parse_args(argv)

    salida = args.salida or (os.path.splitext(args.entrada)[0] + ".xml")
    try:
        r = csv_a_xml(args.entrada, salida, args.delimitador, args.encoding)
    except ConversionError as e:
        print(f"[ERROR] {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n[CANCELADO] Conversión interrumpida; no se ha modificado el archivo de salida.", file=sys.stderr)
        return 130
    except Exception as e:                              # fallo inesperado: informar sin ocultarlo
        print(f"[ERROR INESPERADO] {type(e).__name__}: {e}", file=sys.stderr)
        if args.debug:
            traceback.print_exc()
        else:
            print("Ejecuta con --debug para ver el detalle técnico.", file=sys.stderr)
        return 1

    print(f"[OK] {r['registros']} registros convertidos ({r['columnas']} columnas)")
    print(f"     Entrada: {r['entrada']}  (codificación: {r['codificacion']}, "
          f"delimitador: {_nombre_delimitador(r['delimitador'])})")
    print(f"     Salida : {r['salida']}")
    if r["renombradas"]:
        print("[INFO] Etiquetas XML ajustadas respecto a la cabecera del CSV:")
        for original, nueva in r["renombradas"][:15]:
            if original.replace(" ", "_") != nueva:
                print(f"       '{original}' -> <{nueva}>")
    for aviso in r["avisos"]:
        print(f"[AVISO] {aviso}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())