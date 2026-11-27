#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
TA04 · Apartat 3 — Processar les dades i mostrar-les per pantalla.

Llegeix incidencies.xml, valida i FILTRA els registres erronis o sense valor
informatiu (p. ex. una incidència del 2064) i mostra un informe estadístic a la
consola, amb colors, targetes, barres i mapa de calor.

Només fa servir la llibreria estàndard de Python (3.8 o superior).

Ús:
    python analisi.py                          # analitza incidencies.xml
    python analisi.py altre.xml                # un altre fitxer
    python analisi.py --top 15                 # top 15 en lloc de top 10
    python analisi.py --max-antiguitat 730     # accepta incidències de fins a 2 anys
    python analisi.py --anonimitza             # emmascara els noms (RGPD)
    python analisi.py --descartats errors.csv  # desa els registres descartats
    python analisi.py --no-color               # sense colors (o variable NO_COLOR)
    python analisi.py --ascii                  # sense caràcters Unicode
    python analisi.py --debug                  # traceback complet si falla

Ús com a mòdul (p. ex. des de l'apartat 4, JSON):
    from analisi import carrega_i_filtra
    valids, descartats, info = carrega_i_filtra("incidencies.xml")

Codis de sortida: 0 = correcte · 1 = error · 2 = cap registre vàlid · 130 = cancel·lat.
"""

import sys

if sys.version_info < (3, 8):  # abans d'importar res més
    sys.exit("[ERROR] Cal Python 3.8 o superior (tens %d.%d)." % sys.version_info[:2])

import argparse
import calendar
import csv
import os
import re
import shutil
import statistics
import textwrap
import time
import traceback
import unicodedata
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from datetime import datetime, timedelta
import json
import webbrowser

VERSIO = "2.0"


class ErrorAnalisi(Exception):
    """Error esperable i explicable a l'usuari (no és un fallo del programa)."""


# ======================================================================
# Constants del domini
# ======================================================================
# clau interna -> etiqueta XML
CAMPS = {
    "marca": "Marca_de_temps",
    "nom": "Nombre_completo",
    "email": "Correo_electronico_de_contacto",
    "urgencia": "Nivel_de_urgencia",
    "impacte": "Impacto",
    "data": "Fecha",
    "ubicacio": "Ubicacion_Aula_Departamento",
    "categoria": "Categoria_del_equipo",
    "descripcio": "Descripcion_del_problema",
    "so": "Sistema_operativo_o_modelo",
    "equip": "Identificador_del_equipo_afectado",
}
OBLIGATORIS = ("marca", "nom", "email", "urgencia", "impacte", "data", "descripcio")

URGENCIES = ["Crítica", "Alta", "Media", "Baja"]
IMPACTES = ["Afecta a todo el centro", "Afecta a toda la clase", "Me afecta solo a mi"]
CATEGORIES = [
    "Red e Internet",
    "Impresora",
    "Informático (pc + periféricos)",
    "Audiovisual (proyector, pantalla...)",
]
SISTEMES = ["Windows", "Mac", "Linux", "Otros"]
SENSE_CATEGORIA = "(sense categoria)"
SENSE_SO = "(no indicat)"

FORMATS_DATA = ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y")
FORMATS_MARCA = ("%d/%m/%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%d/%m/%Y %H:%M")

EMAIL_RE = re.compile(r"^[\w.%+\-]+@[\w\-]+(\.[\w\-]+)*\.[^\W\d_]{2,}$")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")

DIES_SETMANA = ["Dilluns", "Dimarts", "Dimecres", "Dijous", "Divendres", "Dissabte", "Diumenge"]
MESOS = ["gen", "feb", "mar", "abr", "mai", "jun", "jul", "ago", "set", "oct", "nov", "des"]

COLOR_URGENCIA = {"Crítica": "bred", "Alta": "byellow", "Media": "bblue", "Baja": "bgreen"}
MAX_ETIQUETA = 38
MAX_MESOS = 24


# ======================================================================
# Utilitats de text
# ======================================================================
def clau_text(s):
    """Clau de comparació: sense accents, minúscules i espais normalitzats."""
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return " ".join(s.split()).casefold()


CANON = {
    "urgencia": {clau_text(v): v for v in URGENCIES},
    "impacte": {clau_text(v): v for v in IMPACTES},
    "categoria": {clau_text(v): v for v in CATEGORIES},
    "so": {clau_text(v): v for v in SISTEMES},
}


def neteja(s):
    """Text segur per a la consola: sense caràcters de control (evita injecció ANSI)."""
    return " ".join(CONTROL_RE.sub(" ", str(s)).split())


def fmt(n):
    return f"{n:,}".replace(",", ".")


def fmt_dec(x, dec=1):
    return f"{x:.{dec}f}".replace(".", ",")


def fmt_pct(x, dec=1):
    return fmt_dec(x, dec) + " %"


def mida_humana(n):
    for unitat in ("B", "KB", "MB", "GB"):
        if n < 1024 or unitat == "GB":
            return f"{n:.0f} {unitat}" if unitat == "B" else f"{n:.1f} {unitat}".replace(".", ",")
        n /= 1024.0


def emmascara_nom(nom):
    return " ".join((p[0] + "***") if p else "" for p in nom.split()) or "***"


def parseja_data(text, formats):
    for f in formats:
        try:
            return datetime.strptime(text, f)
        except (ValueError, OverflowError):
            continue
    return None


# ======================================================================
# Càrrega del XML (streaming: memòria constant per al parser)
# ======================================================================
def _suggereix_xml(ruta):
    carpeta = os.path.dirname(ruta) or os.getcwd()
    if not os.path.isdir(carpeta):
        return f"\nLa carpeta '{carpeta}' no existeix."
    try:
        xmls = sorted(n for n in os.listdir(carpeta) if n.lower().endswith(".xml"))
    except OSError:
        return ""
    if not xmls:
        return (f"\nNo hi ha cap fitxer .xml a '{carpeta}'. "
                "Genera'l primer amb:  python csv_to_xml.py")
    return f"\nFitxers .xml a '{carpeta}': " + ", ".join(xmls[:8])


def _comprova_fitxer(fitxer):
    if not isinstance(fitxer, str) or not fitxer.strip():
        raise ErrorAnalisi("No s'ha indicat cap fitxer XML.")
    ruta = os.path.abspath(os.path.expanduser(fitxer.strip().strip("\"'")))
    if not os.path.exists(ruta):
        raise ErrorAnalisi(f"No s'ha trobat el fitxer: {ruta}{_suggereix_xml(ruta)}")
    if os.path.isdir(ruta):
        raise ErrorAnalisi(f"Has indicat una carpeta, no un fitxer: {ruta}")
    if not os.path.isfile(ruta):
        raise ErrorAnalisi(f"No és un fitxer normal: {ruta}")
    if not os.access(ruta, os.R_OK):
        raise ErrorAnalisi(f"No tens permís de lectura sobre: {ruta}")
    mida = os.path.getsize(ruta)
    if mida == 0:
        raise ErrorAnalisi(f"El fitxer està buit (0 bytes): {ruta}")
    return ruta, mida


def _a_registre(elem, num):
    trobats = {}
    for fill in elem:
        if isinstance(fill.tag, str):
            trobats[fill.tag] = (fill.text or "").strip()
    id_xml = (elem.attrib.get("id") or "").strip()
    reg_id = int(id_xml) if id_xml.isdigit() else (id_xml or num)
    r = {"id": reg_id, "num": num}
    absents = []
    for clau, tag in CAMPS.items():
        if tag in trobats:
            r[clau] = trobats[tag]
        else:
            r[clau] = ""
            absents.append(clau)
    r["absents"] = absents
    if num <= 50:
        r["_etiquetes"] = list(trobats)
    return r


def carrega(fitxer):
    """Llegeix el XML i retorna (registres, info). Llança ErrorAnalisi si no és usable."""
    ruta, mida = _comprova_fitxer(fitxer)
    registres, arrel, profunditat, node_arrel = [], None, 0, None
    try:
        with open(ruta, "rb") as f:
            capcal = f.read(65536)
    except OSError as e:
        raise ErrorAnalisi(f"No s'ha pogut llegir '{ruta}': {e.strerror or e}.") from e
    if b"<!ENTITY" in capcal:
        raise ErrorAnalisi("L'XML declara entitats (<!ENTITY>), que aquest programa no admet "
                           "per seguretat. Torna'l a generar amb csv_to_xml.py.")
    try:
        for esdeveniment, elem in ET.iterparse(ruta, events=("start", "end")):
            if esdeveniment == "start":
                profunditat += 1
                if profunditat == 1:
                    arrel = elem.tag
                    node_arrel = elem
                continue
            if profunditat == 2:
                registres.append(_a_registre(elem, len(registres) + 1))
                elem.clear()
                node_arrel.clear()  # allibera els fills ja processats
            profunditat -= 1
    except ET.ParseError as e:
        pos = getattr(e, "position", None)
        on = f" (línia {pos[0]}, columna {pos[1] + 1})" if pos else ""
        motiu = re.sub(r":?\s*line \d+, column \d+$", "", str(e))
        if "no element found" in motiu:
            motiu = "el fitxer sembla tallat: s'acaba abans d'hora"
        raise ErrorAnalisi(
            f"El fitxer no és un XML ben format{on}: {motiu}\n"
            "Comprova que és el fitxer generat amb csv_to_xml.py i que no s'ha tallat o editat a mà."
        ) from e
    except OSError as e:
        raise ErrorAnalisi(f"No s'ha pogut llegir '{ruta}': {e.strerror or e}.") from e
    except MemoryError:
        raise ErrorAnalisi("Memòria insuficient per processar aquest fitxer.") from None

    if not registres:
        raise ErrorAnalisi(f"L'XML no conté cap incidència (arrel <{arrel}> sense fills).")

    primers = [r for r in registres if "_etiquetes" in r]
    reconeguts = sum(1 for r in primers if len(r["absents"]) <= len(CAMPS) // 2)
    if reconeguts < max(1, len(primers) // 2):
        vistes = sorted({t for r in primers for t in r["_etiquetes"]})
        raise ErrorAnalisi(
            "Aquest XML no sembla un fitxer d'incidències: no hi trobo els camps esperats "
            "(" + ", ".join(list(CAMPS.values())[:4]) + "...).\n"
            "Etiquetes trobades: " + (", ".join(vistes[:8]) or "cap") + "."
        )

    info = {"ruta": ruta, "mida": mida, "arrel": arrel, "avisos": []}
    if arrel not in ("incidencias", "registros"):
        info["avisos"].append(f"Arrel inesperada <{arrel}>: s'han llegit igualment els seus fills.")
    elif arrel == "registros":
        info["avisos"].append("XML amb format antic (<registros>/<registro>): es llegeix igualment.")
    return registres, info


# ======================================================================
# Validació i filtratge
# ======================================================================
def valida(r, max_dies):
    """Valida i normalitza un registre. Retorna (motius, nº de valors normalitzats)."""
    motius, norm = [], 0
    absents = set(r["absents"])

    if absents & set(OBLIGATORIS):
        motius.append("Estructura incompleta (falten etiquetes)")

    # --- dates ---------------------------------------------------------
    enviat = data = None
    if "marca" not in absents:
        enviat = parseja_data(r["marca"], FORMATS_MARCA)
        if enviat is None:
            motius.append("Marca de temps invàlida")
    if "data" not in absents:
        data = parseja_data(r["data"], FORMATS_DATA)
        if data is None:
            motius.append("Data d'incidència invàlida")
    if enviat and data:
        try:
            if data.date() > enviat.date():
                motius.append("Data futura (posterior a l'enviament)")
            elif data.date() < (enviat - timedelta(days=max_dies)).date():
                motius.append(f"Data massa antiga (> {max_dies} dies)")
        except OverflowError:
            motius.append("Data fora de rang")
    r["data_dt"], r["enviat_dt"] = data, enviat

    # --- correu / nom --------------------------------------------------
    if "email" not in absents and (not EMAIL_RE.match(r["email"]) or ".." in r["email"]
                                   or len(r["email"]) > 254):
        motius.append("Correu electrònic invàlid")
    if "nom" not in absents and not r["nom"]:
        motius.append("Sense nom")

    # --- camps amb valors permesos (tolera majúscules, accents i espais) --
    for clau, motiu in (("urgencia", "Urgència no vàlida"), ("impacte", "Impacte no vàlid")):
        if clau in absents:
            continue
        canonic = CANON[clau].get(clau_text(r[clau]))
        if canonic is None:
            motius.append(motiu)
        elif canonic != r[clau]:
            r[clau] = canonic
            norm += 1
    # Categoria / SO buits = acceptats (incomplets, no erronis); text arbitrari = soroll
    for clau, motiu in (("categoria", "Categoria no vàlida (text arbitrari)"),
                        ("so", "Sistema operatiu no vàlid")):
        if clau in absents or not r[clau]:
            continue
        canonic = CANON[clau].get(clau_text(r[clau]))
        if canonic is None:
            motius.append(motiu)
        elif canonic != r[clau]:
            r[clau] = canonic
            norm += 1

    # --- descripció ----------------------------------------------------
    if "descripcio" not in absents:
        if len(r["descripcio"]) < 5:
            motius.append("Descripció massa curta (< 5 caràcters)")
        elif not any(ch.isalnum() for ch in r["descripcio"]):
            motius.append("Descripció sense text útil")
    return motius, norm


def filtra(registres, max_dies=365):
    valids, descartats = [], []
    motius_total, vistos, normalitzats, incomplets = Counter(), set(), 0, 0
    for r in registres:
        motius, norm = valida(r, max_dies)
        clau = (clau_text(r["nom"]), r["email"].lower(), r["data"], clau_text(r["descripcio"]))
        if not motius and clau in vistos:
            motius.append("Registre duplicat")
        if r["absents"]:
            incomplets += 1
        if motius:
            r["motius"] = motius
            descartats.append(r)
            motius_total.update(motius)
        else:
            vistos.add(clau)
            normalitzats += norm
            r["categoria"] = r["categoria"] or SENSE_CATEGORIA
            r["so"] = r["so"] or SENSE_SO
            valids.append(r)
    return valids, descartats, motius_total, normalitzats, incomplets


def carrega_i_filtra(fitxer="incidencies.xml", max_antiguitat=365):
    """Funció reutilitzable: retorna (valids, descartats, info)."""
    registres, info = carrega(fitxer)
    completitud = {clau: sum(1 for r in registres if r[clau]) for clau in CAMPS}
    valids, descartats, motius, norm, incomplets = filtra(registres, max_antiguitat)
    info.update(total=len(registres), motius=motius, normalitzats=norm,
                incomplets=incomplets, registres=registres, completitud=completitud)
    if incomplets:
        info["avisos"].append(f"{fmt(incomplets)} registre(s) amb alguna etiqueta absent.")
    if norm:
        info["avisos"].append(f"{fmt(norm)} valor(s) normalitzats (majúscules, accents o espais).")
    return valids, descartats, info


# ======================================================================
# Estadístiques (càlcul pur, sense impressió)
# ======================================================================
def percentil(valors, p):
    v = sorted(valors)
    return v[int(round(p * (len(v) - 1)))]


def calcula(valids):
    S = {}
    S["urgencia"] = Counter(r["urgencia"] for r in valids)
    S["impacte"] = Counter(r["impacte"] for r in valids)
    S["categoria"] = Counter(r["categoria"] for r in valids)
    S["so"] = Counter(r["so"] for r in valids)
    S["ubicacio"] = Counter(neteja(r["ubicacio"]) or "(buit)" for r in valids)

    usuaris, noms = Counter(), {}
    for r in valids:
        k = clau_text(r["nom"])
        usuaris[k] += 1
        noms.setdefault(k, r["nom"])
    S["usuaris"] = Counter({noms[k]: n for k, n in usuaris.items()})
    S["usuaris_unics"] = len(usuaris)

    S["mes"] = Counter(r["data_dt"].strftime("%Y-%m") for r in valids)
    S["dia_setmana"] = Counter(r["data_dt"].weekday() for r in valids)
    S["dia"] = Counter(r["data_dt"].date() for r in valids)

    creuada = defaultdict(Counter)
    for r in valids:
        creuada[r["categoria"]][r["urgencia"]] += 1
    S["creuada"] = creuada

    longituds = [len(r["descripcio"]) for r in valids]
    S["long"] = longituds
    S["descripcio_llarga"] = max(valids, key=lambda r: len(r["descripcio"]))
    S["retards"] = [(r["enviat_dt"].date() - r["data_dt"].date()).days for r in valids]
    S["dominis"] = Counter(r["email"].split("@")[-1].lower() for r in valids)

    S["critiques_centre"] = sum(1 for r in valids
                                if r["urgencia"] == "Crítica" and r["impacte"] == IMPACTES[0])
    S["critiques_una"] = sum(1 for r in valids
                             if r["urgencia"] == "Crítica" and r["impacte"] == IMPACTES[2])
    S["baixes_centre"] = sum(1 for r in valids
                             if r["urgencia"] == "Baja" and r["impacte"] == IMPACTES[0])

    # Darrer mes: si l'última comunicació no és a final de mes, és un mes PARCIAL
    ultim = max(r["enviat_dt"].date() for r in valids)
    mes_ultim = ultim.strftime("%Y-%m")
    parcial = ultim.day < calendar.monthrange(ultim.year, ultim.month)[1]
    S["mes_parcial"] = mes_ultim if parcial and mes_ultim in S["mes"] else None
    return S


# ======================================================================
# Terminal: capacitats, colors i glifs
# ======================================================================
STIL = {
    "bold": "1", "dim": "2", "red": "31", "green": "32", "yellow": "33", "blue": "34",
    "magenta": "35", "cyan": "36", "gray": "90", "bred": "91", "bgreen": "92",
    "byellow": "93", "bblue": "94", "bmagenta": "95", "bcyan": "96", "white": "97",
}


def _activa_vt_windows():
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if not k32.GetConsoleMode(h, ctypes.byref(mode)):
            return False
        return bool(k32.SetConsoleMode(h, mode.value | 0x0004))
    except Exception:
        return False


def suporta_color(stream, desactivat):
    if desactivat or os.environ.get("NO_COLOR"):
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    try:
        if not stream.isatty() or os.environ.get("TERM") == "dumb":
            return False
    except (AttributeError, ValueError):
        return False
    if os.name == "nt":
        return _activa_vt_windows()
    return True


def suporta_unicode(forcar_ascii):
    if forcar_ascii:
        return False
    try:
        "█░▏═│╭╮╰╯─━▁▂▃▄▅▆▇•›…▲✔".encode(sys.stdout.encoding or "ascii")
        return True
    except (UnicodeEncodeError, LookupError):
        return False


class Glifs:
    def __init__(self, uni):
        if uni:
            self.plena, self.parcials, self.buida = "█", "▏▎▍▌▋▊▉", "░"
            self.h, self.hh, self.v = "─", "━", "│"
            self.tl, self.tr, self.bl, self.br = "╭", "╮", "╰", "╯"
            self.punt, self.fletxa, self.punts, self.alerta = "•", "›", "…", "▲"
            self.spark, self.ombra, self.ok = "▁▂▃▄▅▆▇█", " ░▒▓█", "✔"
        else:
            self.plena, self.parcials, self.buida = "#", "", "-"
            self.h, self.hh, self.v = "-", "=", "|"
            self.tl = self.tr = self.bl = self.br = "+"
            self.punt, self.fletxa, self.punts, self.alerta = "*", ">", "...", "!"
            self.spark, self.ombra, self.ok = "_.-~=+*#", " .:+#", "OK"


# ======================================================================
# Pantalla: tot el que té a veure amb dibuixar
# ======================================================================
class Pantalla:
    def __init__(self, color, unicode_ok, ample, top, anonim):
        self.color = color
        self.g = Glifs(unicode_ok)
        self.W = ample
        self.top = top
        self.anonim = anonim

    # --- primitives ----------------------------------------------------
    def c(self, text, *estils):
        if not self.color or not estils:
            return str(text)
        codis = ";".join(STIL[e] for e in estils)
        return f"\033[{codis}m{text}\033[0m"

    @staticmethod
    def vis(s):
        return len(ANSI_RE.sub("", s))

    def out(self, s=""):
        print(s)

    def max_etiqueta(self):
        return max(14, min(MAX_ETIQUETA, self.W - 50))

    def tall(self, s, maxim):
        return s if len(s) <= maxim else s[:max(1, maxim - len(self.g.punts))] + self.g.punts

    def centra(self, s, ample):
        falta = max(0, ample - self.vis(s))
        esq = falta // 2
        return " " * esq + s + " " * (falta - esq)

    def regla(self, estil="gray"):
        self.out(self.c(self.g.h * self.W, estil))

    # --- estructura ------------------------------------------------------
    def capcalera(self, info):
        g, W = self.g, self.W
        titol = self.c("ANÀLISI D'INCIDÈNCIES", "bold", "bcyan")
        sub = self.c(f"{os.path.basename(info['ruta'])}  {g.punt}  {mida_humana(info['mida'])}  {g.punt}  "
                     f"{datetime.now().strftime('%d/%m/%Y %H:%M')}", "gray")
        sub2 = self.c("TA04 · Programació i Llenguatges de Marques · ASIX", "gray")
        self.out()
        self.out(self.c(g.tl + g.h * (W - 2) + g.tr, "cyan"))
        for linia in (titol, sub, sub2):
            self.out(self.c(g.v, "cyan") + self.centra(linia, W - 2) + self.c(g.v, "cyan"))
        self.out(self.c(g.bl + g.h * (W - 2) + g.br, "cyan"))

    def seccio(self, num, text):
        etiqueta = f" {num}  {text} "
        resta = max(3, self.W - len(etiqueta) - 2)
        self.out()
        self.out(self.c(self.g.hh * 2, "cyan") + self.c(etiqueta, "bold", "bcyan")
                 + self.c(self.g.hh * resta, "cyan"))

    def subtitol(self, text):
        self.out()
        self.out(" " + self.c(self.tall(self.g.fletxa + " " + text, self.W - 2), "bold"))

    def linia_punt(self, etiqueta, valor, estil, pista=""):
        """Punt amb valor destacat; la pista va al costat si hi cap, i si no, a sota."""
        base = f"  {self.g.punt} {etiqueta}: "
        cos = base.replace(self.g.punt, self.c(self.g.punt, estil), 1) + self.c(valor, "bold", estil)
        if pista and len(base) + len(valor) + 2 + len(pista) <= self.W:
            self.out(cos + "  " + self.c(pista, "gray"))
        else:
            self.out(cos)
            if pista:
                self.out("    " + self.c(pista, "gray"))

    def parells(self, items):
        """items: (etiqueta, valor). Els reparteix en tantes línies com calgui."""
        linia, llarg = "  ", 2
        for et, va in items:
            tros = f"{et} {self.c(va, 'bold')}"
            ll = len(et) + 1 + len(va)
            if llarg > 2 and llarg + ll + 3 > self.W:
                self.out(linia)
                linia, llarg = "  ", 2
            linia += ("   " if llarg > 2 else "") + tros
            llarg += ll + (3 if llarg > 2 else 0)
        self.out(linia)

    def nota(self, text, estil="gray"):
        for linia in textwrap.wrap(text, self.W - 4) or [""]:
            self.out("  " + self.c(linia, estil))

    # --- gràfics -------------------------------------------------------------
    def barra(self, valor, maxim, ample, color):
        g = self.g
        if maxim <= 0 or valor <= 0:
            plens, resta = 0, 0
        elif g.parcials:
            vuitens = max(1, int(round(valor / maxim * ample * 8)))
            plens, resta = divmod(vuitens, 8)
        else:
            plens, resta = max(1, int(round(valor / maxim * ample))), 0
        plens = min(plens, ample)
        cos = g.plena * plens + (g.parcials[resta - 1] if resta and plens < ample else "")
        buit = g.buida * max(0, ample - len(cos))
        return self.c(cos, color) + self.c(buit, "gray")

    def taula_barres(self, items, total=None, colors=None, color_defecte="bblue", sufix=None):
        if not items:
            self.out("  " + self.c("(sense dades)", "gray"))
            return
        total = sum(v for _, v in items) if total is None else total
        etiquetes = [self.tall(neteja(k), self.max_etiqueta()) for k, _ in items]
        lw = max(len(e) for e in etiquetes)
        valors = [fmt(v) for _, v in items]
        pcts = [fmt_pct(100.0 * v / total) if total else "-" for _, v in items]
        vw, pw = max(len(x) for x in valors), max(len(x) for x in pcts)
        sufixos = [sufix(k, v) if sufix else "" for k, v in items]
        xw = max((self.vis(x) + 2 for x in sufixos if x), default=0)
        ample = max(8, min(40, self.W - 8 - lw - vw - pw - xw))
        maxim = max(v for _, v in items)
        for (k, v), et, va, pc, ex in zip(items, etiquetes, valors, pcts, sufixos):
            color = (colors or {}).get(k, color_defecte)
            extra = f"  {ex}" if ex else ""
            self.out(f"  {et.ljust(lw)}  {self.barra(v, maxim, ample, color)}  "
                     f"{self.c(va.rjust(vw), 'bold')}  {self.c(pc.rjust(pw), 'gray')}{extra}")

    def sparkline(self, valors):
        g = self.g
        if not valors:
            return ""
        lo, hi = min(valors), max(valors)
        n = len(g.spark) - 1
        return "".join(g.spark[n // 2 if hi == lo else int(round((v - lo) / (hi - lo) * n))]
                       for v in valors)

    def targetes(self, dades):
        """dades: llista de (titol, valor, estil). Dibuixa targetes en una fila."""
        g, n = self.g, len(dades)
        sep = 2
        cw = (self.W - sep * (n - 1)) // n
        files = ["", "", "", ""]
        for i, (titol, valor, estil) in enumerate(dades):
            cares = [
                self.c(g.tl + g.h * (cw - 2) + g.tr, "gray"),
                self.c(g.v, "gray") + self.centra(self.c(titol, "gray"), cw - 2) + self.c(g.v, "gray"),
                self.c(g.v, "gray") + self.centra(self.c(valor, "bold", estil), cw - 2) + self.c(g.v, "gray"),
                self.c(g.bl + g.h * (cw - 2) + g.br, "gray"),
            ]
            for j in range(4):
                files[j] += cares[j] + (" " * sep if i < n - 1 else "")
        for f in files:
            self.out(f)

    def barra_apilada(self, valids, descartats):
        total = valids + descartats
        ample = self.W - 4
        nv = int(round(ample * valids / total)) if total else 0
        if descartats and nv >= ample:
            nv = ample - 1
        self.out("  " + self.c(self.g.plena * nv, "bgreen") + self.c(self.g.plena * (ample - nv), "bred"))

    def heatmap(self, files, columnes, matriu, colors_col):
        g = self.g
        maxim = max((matriu[f][c] for f in files for c in columnes), default=0) or 1
        lw = min(self.max_etiqueta(), max(len(f) for f in files))
        nw = max(len(fmt(maxim)), 5)
        cw = max(max(len(c) for c in columnes), nw + 2) + (2 if self.W >= 90 else 1)
        cap = " " * (lw + 2) + "".join(self.c(c.rjust(cw), "bold", colors_col[c]) for c in columnes)
        cap += self.c("Total".rjust(cw), "bold")
        self.out("  " + cap)
        tot_col = Counter()
        for f in files:
            fila = "  " + self.tall(neteja(f), lw).ljust(lw) + "  "
            for c in columnes:
                v = matriu[f][c]
                tot_col[c] += v
                nivell = 0 if v == 0 else min(4, 1 + int(3.999 * v / maxim))
                cel = f"{g.ombra[nivell]} {fmt(v)}".rjust(cw)
                if nivell <= 1:
                    cel = self.c(cel, "gray")
                elif nivell == 2:
                    cel = self.c(cel, colors_col[c])
                else:
                    cel = self.c(cel, "bold", colors_col[c])
                fila += cel
            fila += self.c(fmt(sum(matriu[f].values())).rjust(cw), "bold")
            self.out(fila)
        self.out("  " + self.c(g.h * (lw + 2 + cw * (len(columnes) + 1)), "gray"))
        self.out("  " + " " * (lw + 2)
                 + "".join(self.c(fmt(tot_col[c]).rjust(cw), "bold") for c in columnes)
                 + self.c(fmt(sum(tot_col.values())).rjust(cw), "bold"))


# ======================================================================
# Informes
# ======================================================================
def informe_qualitat(p, info, valids, descartats):
    total = info["total"]
    pct_ok = 100.0 * len(valids) / total
    p.seccio(1, "QUALITAT DE LES DADES  ·  dades vs. informació")
    estil_q = "bgreen" if pct_ok >= 95 else ("byellow" if pct_ok >= 85 else "bred")
    p.out()
    p.targetes([
        ("LLEGITS", fmt(total), "white"),
        ("VÀLIDS", fmt(len(valids)), "bgreen"),
        ("DESCARTATS", fmt(len(descartats)), "bred" if descartats else "bgreen"),
        ("QUALITAT", fmt_pct(pct_ok), estil_q),
    ])
    p.out()
    p.barra_apilada(len(valids), len(descartats))
    p.out("  " + p.c(f"{p.g.plena} vàlids", "bgreen") + "   " + p.c(f"{p.g.plena} descartats", "bred"))

    p.subtitol("Motius de descart  (% sobre descartats)")
    if info["motius"]:
        p.taula_barres(info["motius"].most_common(), total=len(descartats),
                       color_defecte="bred")
    else:
        p.out("  " + p.c(f"{p.g.ok} Cap registre descartat", "bgreen"))

    p.subtitol("Completitud dels camps  (sobre tots els registres)")
    ordre = sorted(info["completitud"].items(), key=lambda kv: kv[1])
    items = [(CAMPS[k], n) for k, n in ordre]

    def color_camp(nom, n):
        return "bgreen" if n >= total * 0.98 else ("byellow" if n >= total * 0.8 else "bred")
    colors = {nom: color_camp(nom, n) for nom, n in items}
    p.taula_barres(items, total=total, colors=colors)

    if descartats:
        p.subtitol("Exemples de registres descartats")
        for r in descartats[:5]:
            data = neteja(r["data"]) or "-"
            p.out(f"  {p.c(p.g.punt, 'red')} {p.c('#' + str(r['num']), 'bold')}"
                  f"{p.c(('  data ' + data), 'gray')}  "
                  f"{p.c(p.tall('; '.join(r['motius']), max(20, p.W - 30)), 'red')}")
    for av in info["avisos"]:
        p.nota(f"{p.g.alerta} {av}", "byellow")


def informe_distribucio(p, S):
    p.seccio(2, "DISTRIBUCIÓ GENERAL")
    p.subtitol("Nivell d'urgència")
    p.taula_barres([(u, S["urgencia"].get(u, 0)) for u in URGENCIES], colors=COLOR_URGENCIA)
    p.subtitol("Impacte")
    p.taula_barres([(i, S["impacte"].get(i, 0)) for i in IMPACTES],
                   colors={IMPACTES[0]: "bred", IMPACTES[1]: "byellow", IMPACTES[2]: "bgreen"})
    p.subtitol("Categoria de l'equip")
    p.taula_barres(S["categoria"].most_common(), colors={SENSE_CATEGORIA: "gray"},
                   color_defecte="bmagenta")
    p.subtitol("Sistema operatiu")
    p.taula_barres(S["so"].most_common(), colors={SENSE_SO: "gray"}, color_defecte="bcyan")


def informe_persones(p, S):
    p.seccio(3, "UBICACIONS I USUARIS")
    n = p.top
    p.subtitol(f"Top {n} ubicacions amb més incidències")
    p.taula_barres(S["ubicacio"].most_common(n), color_defecte="bblue",
                   total=sum(S["ubicacio"].values()))
    p.subtitol(f"Top {n} usuaris que més n'han reportat"
               + ("  (noms emmascarats)" if p.anonim else ""))
    top = S["usuaris"].most_common(n)
    if p.anonim:
        top = [(emmascara_nom(k), v) for k, v in top]
    p.taula_barres(top, color_defecte="bmagenta", total=sum(S["usuaris"].values()))
    p.nota(f"{fmt(S['usuaris_unics'])} usuaris diferents han reportat incidències vàlides.")


def informe_temps(p, S):
    p.seccio(4, "EVOLUCIÓ TEMPORAL")
    mesos = sorted(S["mes"])
    omesos = max(0, len(mesos) - MAX_MESOS)
    mesos = mesos[-MAX_MESOS:]
    parcial = S["mes_parcial"]
    complets = [m for m in mesos if m != parcial] or mesos
    etiqueta = {m: f"{MESOS[int(m[5:7]) - 1]} {m[:4]}" for m in mesos}
    pic = max(S["mes"][m] for m in complets)
    p.subtitol("Incidències per mes  (segons la data de la incidència)")
    p.out("  " + p.c("tendència ", "gray")
          + p.c(p.sparkline([S["mes"][m] for m in complets]), "bcyan"))
    p.out()
    colors = {etiqueta[m]: ("byellow" if S["mes"][m] == pic and m in complets else
                            "gray" if m == parcial else "bblue") for m in mesos}

    def marca(k, v):
        if k == etiqueta.get(parcial):
            return p.c("(mes parcial)", "gray")
        return p.c(("◀ pic" if p.g.punt == "•" else "< pic"), "byellow") if v == pic else ""
    p.taula_barres([(etiqueta[m], S["mes"][m]) for m in mesos],
                   total=sum(S["mes"][m] for m in mesos), colors=colors, sufix=marca)
    if parcial:
        p.nota("El darrer mes està incomplet (les dades acaben abans de final de mes): "
               "no es té en compte per a la tendència ni el pic.")
    if omesos:
        p.nota(f"(s'han omès {omesos} mes(os) més antics)")
    p.subtitol("Per dia de la setmana")
    ds = [(DIES_SETMANA[i], S["dia_setmana"].get(i, 0)) for i in range(7)]
    maxim = max(v for _, v in ds)
    p.taula_barres(ds, colors={d: ("byellow" if v == maxim else "bblue") for d, v in ds})
    dia, n = S["dia"].most_common(1)[0]
    p.out()
    p.out("  Dia amb més incidències: " + p.c(dia.strftime("%d/%m/%Y"), "bold", "byellow")
          + p.c(f"  ({fmt(n)} incidències)", "gray"))


def informe_creuat(p, S):
    p.seccio(5, "ANÀLISI CREUADA  ·  urgència × categoria")
    files = [c for c in CATEGORIES + [SENSE_CATEGORIA] if sum(S["creuada"][c].values())]
    extra = [c for c in S["creuada"] if c not in files]
    p.out()
    p.heatmap(files + extra, URGENCIES, S["creuada"], COLOR_URGENCIA)
    p.subtitol("Alertes de coherència")
    p.linia_punt("Crítiques que afecten a tot el centre", fmt(S["critiques_centre"]), "bred")
    p.linia_punt("Crítiques que només afecten una persona", fmt(S["critiques_una"]), "byellow",
                 "possible inconsistència")
    p.linia_punt("Urgència baixa i impacte a tot el centre", fmt(S["baixes_centre"]), "byellow",
                 "possible inconsistència")


def informe_text(p, S, valids):
    p.seccio(6, "DESCRIPCIONS I TEMPS DE COMUNICACIÓ")
    l = S["long"]
    p.subtitol("Longitud de les descripcions (caràcters)")
    trams = [("< 20", lambda x: x < 20), ("20 - 59", lambda x: 20 <= x < 60),
             ("60 - 199", lambda x: 60 <= x < 200), ("≥ 200" if p.g.punt == "•" else ">= 200", lambda x: x >= 200)]
    p.taula_barres([(n, sum(1 for x in l if f(x))) for n, f in trams], color_defecte="bcyan")
    p.out()
    p.parells([("mitjana", fmt(round(statistics.mean(l)))),
               ("mediana", fmt(round(statistics.median(l)))),
               ("màxim", f"{fmt(max(l))} (reg. #{S['descripcio_llarga']['num']})")])
    d = S["retards"]
    mateix = sum(1 for x in d if x == 0)
    p.subtitol("Retard entre la incidència i la seva comunicació (dies)")
    p.parells([("mitjana", fmt_dec(statistics.mean(d))),
               ("mediana", fmt_dec(statistics.median(d))),
               ("percentil 90", fmt(percentil(d, 0.9))),
               ("mateix dia", fmt_pct(100.0 * mateix / len(d)))])
    p.subtitol("Dominis de correu més freqüents")
    p.taula_barres(S["dominis"].most_common(5), color_defecte="bblue",
                   total=sum(S["dominis"].values()))


def informe_conclusions(p, S, valids, info, descartats):
    p.seccio(7, "CONCLUSIONS AUTOMÀTIQUES")
    n = len(valids)
    punts = []
    cats = [(k, v) for k, v in S["categoria"].most_common() if k != SENSE_CATEGORIA]
    if cats:
        punts.append(f"La categoria més reportada és «{cats[0][0]}» amb {fmt(cats[0][1])} "
                     f"incidències ({fmt_pct(100.0 * cats[0][1] / n)}).")
    sense = S["categoria"].get(SENSE_CATEGORIA, 0)
    if sense:
        punts.append(f"{fmt_pct(100.0 * sense / n)} de les incidències no tenen categoria: "
                     "el formulari hauria de fer aquest camp obligatori.")
    u, nu = S["urgencia"].most_common(1)[0]
    crit = S["urgencia"].get("Crítica", 0)
    punts.append(f"El nivell d'urgència més habitual és «{u}» ({fmt_pct(100.0 * nu / n)}); "
                 f"les crítiques són el {fmt_pct(100.0 * crit / n)}.")
    complets = {m: v for m, v in S["mes"].items() if m != S["mes_parcial"]} or dict(S["mes"])
    mes, nm = Counter(complets).most_common(1)[0]
    mitjana = sum(complets.values()) / len(complets)
    punts.append(f"El mes amb més incidències és {MESOS[int(mes[5:7]) - 1]} {mes[:4]} "
                 f"({fmt(nm)}, {fmt_dec(nm / mitjana, 1)}× la mitjana mensual).")
    if info["motius"]:
        motiu, nmot = info["motius"].most_common(1)[0]
        punts.append(f"Han calgut filtres: s'ha descartat el {fmt_pct(100.0 * len(descartats) / info['total'])} "
                     f"dels registres; el motiu principal és «{motiu}» ({fmt(nmot)} casos).")
    if S["critiques_una"]:
        punts.append(f"{fmt(S['critiques_una'])} incidències crítiques afecten només una persona: "
                     "convé revisar la prioritat assignada.")
    p.out()
    for t in punts:
        # que el "%" no quedi separat del seu número en tallar la línia
        linies = [x.replace("\x00", " ") for x in textwrap.wrap(t.replace(" %", "\x00%"), p.W - 6)]
        p.out("  " + p.c(p.g.punt, "bcyan") + " " + linies[0])
        for extra in linies[1:]:
            p.out("    " + extra)


# ======================================================================
# Exportació dels registres descartats (sense dades personals)
# ======================================================================
def comprova_ruta_exportacio(ruta):
    """Valida la ruta ABANS de processar res, per no fallar al final."""
    ruta = os.path.abspath(os.path.expanduser(str(ruta).strip().strip("\"'")))
    if os.path.isdir(ruta):
        raise ErrorAnalisi(f"La ruta d'exportació és una carpeta: {ruta}")
    carpeta = os.path.dirname(ruta)
    if not os.path.isdir(carpeta):
        raise ErrorAnalisi(f"La carpeta d'exportació no existeix: {carpeta}")
    if not os.access(carpeta, os.W_OK):
        raise ErrorAnalisi(f"No tens permís d'escriptura a la carpeta: {carpeta}")
    if os.path.exists(ruta) and not os.access(ruta, os.W_OK):
        raise ErrorAnalisi(f"El fitxer ja existeix i no es pot sobreescriure: {ruta}")
    return ruta


def exporta_descartats(ruta, descartats):
    ruta = comprova_ruta_exportacio(ruta)
    tmp = f"{ruta}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["num_registre", "data_incidencia", "motius"])
            for r in descartats:
                w.writerow([r["num"], r["data"], "; ".join(r["motius"])])
        os.replace(tmp, ruta)
    except OSError as e:
        raise ErrorAnalisi(f"No s'ha pogut escriure '{ruta}': {e.strerror or e}.") from e
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
    return ruta


# ======================================================================
# Línia d'ordres
# ======================================================================
def _enter_positiu(minim, maxim):
    def conv(text):
        try:
            v = int(text)
        except ValueError:
            raise argparse.ArgumentTypeError(f"'{text}' no és un nombre enter")
        if not minim <= v <= maxim:
            raise argparse.ArgumentTypeError(f"ha d'estar entre {minim} i {maxim}")
        return v
    return conv


def parseja_args(argv):
    ap = argparse.ArgumentParser(
        prog="analisi.py", description="Analitza incidencies.xml i mostra un informe per consola.")
    ap.add_argument("fitxer", nargs="?", default="incidencies.xml",
                    help="XML d'entrada (per defecte: incidencies.xml)")
    ap.add_argument("--top", type=_enter_positiu(1, 50), default=10, help="mida dels rànquings (10)")
    ap.add_argument("--max-antiguitat", type=_enter_positiu(1, 36500), default=365, metavar="DIES",
                    help="antiguitat màxima acceptada d'una incidència en dies (365)")
    ap.add_argument("--amplada", type=_enter_positiu(60, 200), default=None,
                    help="amplada de l'informe (per defecte, la del terminal)")
    ap.add_argument("--anonimitza", action="store_true", help="emmascara els noms d'usuari")
    ap.add_argument("--descartats", metavar="FITXER.csv",
                    help="desa els registres descartats i els seus motius (sense dades personals)")
    ap.add_argument("--no-color", action="store_true", help="sense colors")
    ap.add_argument("--ascii", action="store_true", help="sense caràcters Unicode")
    ap.add_argument("--debug", action="store_true", help="mostra el traceback complet si hi ha error")
    ap.add_argument("--versio", action="version", version=f"analisi.py {VERSIO}")
    ap.add_argument("--no-web", action="store_true", help="no genera ni obre el dashboard web")
    return ap.parse_args(argv)


def _err(msg, color_err):
    try:
        sys.stdout.flush()  # que l'error no surti abans que el text ja generat
    except (OSError, ValueError):
        pass
    etiqueta = "\033[1;91m[ERROR]\033[0m" if color_err else "[ERROR]"
    print(f"{etiqueta} {msg}", file=sys.stderr)


def genera_informe_web(valids, descartats, info, S, top=10, anonim=False):
    """
    Genera un dashboard HTML interactiu i professional.
    No modifica ni substitueix cap sortida de terminal.
    """
    import html

    # --------------------------------------------------------------
    # Preparació de dades
    # --------------------------------------------------------------
    total = info["total"]

    def serie(counter, labels):
        return [counter.get(k, 0) for k in labels]

    urgencies = URGENCIES
    impactes = IMPACTES

    categories = [k for k, v in S["categoria"].most_common()]
    sistemes = [k for k, v in S["so"].most_common()]

    mesos = sorted(S["mes"])
    dies = [DIES_SETMANA[i] for i in range(7)]

    ubicacions = S["ubicacio"].most_common(top)
    usuaris = S["usuaris"].most_common(top)

    if anonim:
        usuaris = [(emmascara_nom(k), v) for k, v in usuaris]

    motius = info["motius"].most_common()
    camps = sorted(info["completitud"].items(),
                   key=lambda x: x[1], reverse=True)

    creuada_labels = [
        c for c in CATEGORIES + [SENSE_CATEGORIA]
        if sum(S["creuada"][c].values())
    ]

    dades = {
        "resum": {
            "total": total,
            "valids": len(valids),
            "descartats": len(descartats),
            "qualitat": round(100 * len(valids) / total, 1) if total else 0,
            "usuaris": S["usuaris_unics"],
            "urgencies_crit": S["urgencia"].get("Crítica", 0)
        },

        "urgencia": {
            "labels": urgencies,
            "values": serie(S["urgencia"], urgencies)
        },

        "impacte": {
            "labels": impactes,
            "values": serie(S["impacte"], impactes)
        },

        "categoria": {
            "labels": categories,
            "values": serie(S["categoria"], categories)
        },

        "sistemes": {
            "labels": sistemes,
            "values": serie(S["so"], sistemes)
        },

        "mesos": {
            "labels": [
                f"{MESOS[int(m[5:7])-1].capitalize()} {m[:4]}"
                for m in mesos
            ],
            "values": [S["mes"][m] for m in mesos]
        },

        "setmana": {
            "labels": dies,
            "values": serie(S["dia_setmana"], range(7))
        },

        "ubicacions": {
            "labels": [k for k, v in ubicacions],
            "values": [v for k, v in ubicacions]
        },

        "usuaris": {
            "labels": [k for k, v in usuaris],
            "values": [v for k, v in usuaris]
        },

        "creuada": {
            "labels": creuada_labels,
            "series": [
                {
                    "label": u,
                    "values": [
                        S["creuada"][c].get(u, 0)
                        for c in creuada_labels
                    ]
                }
                for u in urgencies
            ]
        },

        "motius": {
            "labels": [k for k, v in motius],
            "values": [v for k, v in motius]
        },

        "camps": {
            "labels": [CAMPS[k] for k, v in camps],
            "values": [
                round(100 * v / total, 1) if total else 0
                for k, v in camps
            ]
        }
    }

    # Evita que les dades del XML puguin injectar HTML o JavaScript.
    dades_json = json.dumps(
        dades, ensure_ascii=False
    ).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")

    nom_fitxer = html.escape(os.path.basename(info["ruta"]))
    data_generacio = datetime.now().strftime("%d/%m/%Y · %H:%M")

    # El dashboard es desa al costat del XML original.
    base = os.path.splitext(info["ruta"])[0]
    ruta_html = base + "_informe.html"

    plantilla = r"""<!DOCTYPE html>
<html lang="ca">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="color-scheme" content="dark">
<title>Dashboard d'incidències</title>

<script src="https://cdn.jsdelivr.net/npm/chart.js"></script>

<style>
:root {
    --bg: #080e1b;
    --panel: #111b2e;
    --panel2: #16233a;
    --border: #263650;
    --text: #edf3ff;
    --muted: #91a2bd;
    --cyan: #38bdf8;
    --blue: #6366f1;
    --green: #22c55e;
    --yellow: #fbbf24;
    --red: #f87171;
    --purple: #c084fc;
}

* {
    box-sizing: border-box;
    margin: 0;
    padding: 0;
}

body {
    background:
        radial-gradient(ellipse at 10% 0%, #172b4b 0%, transparent 35%),
        var(--bg);
    color: var(--text);
    font-family: Inter, "Segoe UI", Arial, sans-serif;
    min-height: 100vh;
}

.container {
    max-width: 1500px;
    margin: auto;
    padding: 35px 32px 60px;
}

header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    flex-wrap: wrap;
    gap: 20px;
    margin-bottom: 35px;
}

.brand {
    display: flex;
    align-items: center;
    gap: 15px;
}

.logo {
    width: 54px;
    height: 54px;
    display: grid;
    place-items: center;
    border-radius: 16px;
    font-size: 27px;
    background: linear-gradient(135deg,#2563eb,#06b6d4);
    box-shadow: 0 8px 30px #2563eb55;
}

h1 {
    font-size: clamp(23px,3vw,34px);
    letter-spacing: -1px;
}

.subtitle {
    color: var(--muted);
    font-size: 13px;
    margin-top: 6px;
}

.header-info {
    color: var(--muted);
    font-size: 12px;
    text-align: right;
    line-height: 1.8;
}

.section-title {
    font-size: 17px;
    margin: 35px 0 17px;
    display: flex;
    align-items: center;
    gap: 10px;
}

.section-title:before {
    content: "";
    width: 4px;
    height: 21px;
    border-radius: 5px;
    background: var(--cyan);
}

.kpis {
    display: grid;
    grid-template-columns: repeat(4,minmax(0,1fr));
    gap: 16px;
}

.card {
    background: linear-gradient(145deg,var(--panel2),var(--panel));
    border: 1px solid var(--border);
    border-radius: 16px;
    padding: 23px;
    box-shadow: 0 10px 30px #00000018;
    transition: transform .2s,border-color .2s;
    min-width: 0;
}

.card:hover {
    transform: translateY(-3px);
    border-color: #4772a8;
}

.kpi-label {
    font-size: 12px;
    text-transform: uppercase;
    letter-spacing: 1px;
    color: var(--muted);
}

.kpi-value {
    font-size: 34px;
    font-weight: 750;
    margin: 13px 0 5px;
    letter-spacing: -1px;
}

.kpi-note {
    color: var(--muted);
    font-size: 12px;
}

.cyan {color:var(--cyan)}
.green {color:var(--green)}
.red {color:var(--red)}
.yellow {color:var(--yellow)}
.purple {color:var(--purple)}

.grid {
    display: grid;
    grid-template-columns: repeat(2,minmax(0,1fr));
    gap: 17px;
}

.chart-card {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 16px;
    padding: 23px;
    min-width: 0;
    min-height: 350px;
}

.chart-card h3 {
    font-size: 14px;
    margin-bottom: 8px;
}

.chart-card p {
    color: var(--muted);
    font-size: 12px;
    margin-bottom: 20px;
}

.chart-container {
    height: 265px;
    position: relative;
}

.full {
    grid-column: 1/-1;
}

.footer {
    border-top: 1px solid var(--border);
    margin-top: 45px;
    padding-top: 22px;
    display: flex;
    justify-content: space-between;
    gap: 15px;
    flex-wrap: wrap;
    color: var(--muted);
    font-size: 12px;
}

@media(max-width:900px) {
    .kpis {grid-template-columns:repeat(2,minmax(0,1fr))}
    .grid {grid-template-columns:1fr}
    .full {grid-column:auto}
}

@media(max-width:500px) {
    .container {padding:22px 14px}
    .kpis {grid-template-columns:1fr 1fr;gap:9px}
    .card {padding:15px}
    .kpi-value {font-size:26px}
    .chart-card {padding:15px}
}
</style>
</head>

<body>
<div class="container">

<header>
    <div class="brand">
        <div class="logo">◈</div>
        <div>
            <h1>Analytics Dashboard</h1>
            <div class="subtitle">TA04 · Sistema de gestió d'incidències</div>
        </div>
    </div>

    <div class="header-info">
        <div>FITXER: <strong>__FITXER__</strong></div>
        <div>GENERAT: __DATA__</div>
        <div>INFORME ESTADÍSTIC · VERSIÓ 2.0</div>
    </div>
</header>

<h2 class="section-title">Visió general</h2>

<div class="kpis">
    <div class="card">
        <div class="kpi-label">Incidències llegides</div>
        <div class="kpi-value cyan" id="total">0</div>
        <div class="kpi-note">Registres totals del XML</div>
    </div>

    <div class="card">
        <div class="kpi-label">Incidències vàlides</div>
        <div class="kpi-value green" id="valids">0</div>
        <div class="kpi-note">Registres que superen el filtratge</div>
    </div>

    <div class="card">
        <div class="kpi-label">Incidències descartades</div>
        <div class="kpi-value red" id="descartats">0</div>
        <div class="kpi-note">Registres eliminats de l'anàlisi</div>
    </div>

    <div class="card">
        <div class="kpi-label">Qualitat de les dades</div>
        <div class="kpi-value cyan" id="qualitat">0%</div>
        <div class="kpi-note">Percentatge de registres vàlids</div>
    </div>
</div>

<h2 class="section-title">Distribució de les incidències</h2>

<div class="grid">

    <div class="chart-card">
        <h3>Nivell d'urgència</h3>
        <p>Distribució segons la prioritat de cada incidència</p>
        <div class="chart-container"><canvas id="urgencia"></canvas></div>
    </div>

    <div class="chart-card">
        <h3>Impacte de les incidències</h3>
        <p>Persones o àrees afectades</p>
        <div class="chart-container"><canvas id="impacte"></canvas></div>
    </div>

    <div class="chart-card">
        <h3>Categoria dels equips</h3>
        <p>Tipologia dels problemes reportats</p>
        <div class="chart-container"><canvas id="categoria"></canvas></div>
    </div>

    <div class="chart-card">
        <h3>Sistemes operatius</h3>
        <p>Distribució dels equips afectats</p>
        <div class="chart-container"><canvas id="sistemes"></canvas></div>
    </div>
</div>

<h2 class="section-title">Evolució temporal</h2>

<div class="grid">
    <div class="chart-card full">
        <h3>Evolució mensual</h3>
        <p>Nombre d'incidències segons la data en què es van produir</p>
        <div class="chart-container"><canvas id="mesos"></canvas></div>
    </div>

    <div class="chart-card">
        <h3>Incidències per dia de la setmana</h3>
        <p>Identificació dels dies amb més activitat</p>
        <div class="chart-container"><canvas id="setmana"></canvas></div>
    </div>

    <div class="chart-card">
        <h3>Top ubicacions</h3>
        <p>Espais amb més incidències registrades</p>
        <div class="chart-container"><canvas id="ubicacions"></canvas></div>
    </div>
</div>

<h2 class="section-title">Anàlisi de persones i coherència</h2>

<div class="grid">
    <div class="chart-card">
        <h3>Usuaris amb més incidències</h3>
        <p>Rànquing de notificacions enviades</p>
        <div class="chart-container"><canvas id="usuaris"></canvas></div>
    </div>

    <div class="chart-card">
        <h3>Urgència per categoria</h3>
        <p>Anàlisi creuada de la tipologia i la prioritat</p>
        <div class="chart-container"><canvas id="creuada"></canvas></div>
    </div>
</div>

<h2 class="section-title">Qualitat i validació de les dades</h2>

<div class="grid">
    <div class="chart-card">
        <h3>Completitud dels camps</h3>
        <p>Percentatge de registres que contenen cada camp</p>
        <div class="chart-container"><canvas id="camps"></canvas></div>
    </div>

    <div class="chart-card">
        <h3>Motius de descart</h3>
        <p>Errors detectats durant la validació</p>
        <div class="chart-container"><canvas id="motius"></canvas></div>
    </div>
</div>

<footer class="footer">
    <span>◈ Analytics Dashboard · TA04</span>
    <span>Generat automàticament per analisi.py</span>
</footer>

</div>

<script>
const D = __DADES__;

document.getElementById("total").textContent =
    D.resum.total.toLocaleString("ca-ES");

document.getElementById("valids").textContent =
    D.resum.valids.toLocaleString("ca-ES");

document.getElementById("descartats").textContent =
    D.resum.descartats.toLocaleString("ca-ES");

document.getElementById("qualitat").textContent =
    D.resum.qualitat.toLocaleString("ca-ES") + "%";

Chart.defaults.color = "#91a2bd";
Chart.defaults.font.family = "Segoe UI, Arial";
Chart.defaults.font.size = 11;

const paleta = [
    "#38bdf8","#6366f1","#22c55e","#fbbf24",
    "#f87171","#c084fc","#2dd4bf","#fb923c"
];

const baseOptions = {
    responsive: true,
    maintainAspectRatio: false,
    plugins: {
        legend: {
            labels: {usePointStyle:true, padding:18}
        },
        tooltip: {
            backgroundColor:"#080e1b",
            borderColor:"#263650",
            borderWidth:1,
            padding:12
        }
    }
};

function crear(id, type, labels, values, options={}) {
    const ctx = document.getElementById(id);
    if (!ctx) return;

    new Chart(ctx, {
        type,
        data: {
            labels,
            datasets: [{
                data: values,
                backgroundColor: paleta,
                borderColor: paleta,
                borderWidth: 1,
                borderRadius: type === "bar" ? 5 : 0,
                hoverOffset: 7,
                tension: .35,
                fill: type === "line",
                pointRadius: 4
            }]
        },
        options: {
            ...baseOptions,
            ...options,
            plugins: {
                ...baseOptions.plugins,
                ...(options.plugins || {})
            }
        }
    });
}

crear("urgencia","doughnut",
    D.urgencia.labels,D.urgencia.values,{
    cutout:"68%"
});

crear("impacte","doughnut",
    D.impacte.labels,D.impacte.values,{
    cutout:"68%"
});

crear("categoria","bar",
    D.categoria.labels,D.categoria.values,{
    indexAxis:"y",
    plugins:{legend:{display:false}},
    scales:{x:{beginAtZero:true,grid:{color:"#263650"}}}
});

crear("sistemes","doughnut",
    D.sistemes.labels,D.sistemes.values,{
    cutout:"68%"
});

crear("mesos","line",
    D.mesos.labels,D.mesos.values,{
    plugins:{legend:{display:false}},
    scales:{
        y:{beginAtZero:true,grid:{color:"#263650"}},
        x:{grid:{display:false}}
    }
});

crear("setmana","bar",
    D.setmana.labels,D.setmana.values,{
    plugins:{legend:{display:false}},
    scales:{y:{beginAtZero:true,grid:{color:"#263650"}}}
});

crear("ubicacions","bar",
    D.ubicacions.labels,D.ubicacions.values,{
    indexAxis:"y",
    plugins:{legend:{display:false}},
    scales:{x:{beginAtZero:true,grid:{color:"#263650"}}}
});

crear("usuaris","bar",
    D.usuaris.labels,D.usuaris.values,{
    indexAxis:"y",
    plugins:{legend:{display:false}},
    scales:{x:{beginAtZero:true,grid:{color:"#263650"}}}
});

// Gràfic apilat: urgència segons categoria.
new Chart(document.getElementById("creuada"), {
    type:"bar",
    data:{
        labels:D.creuada.labels,
        datasets:D.creuada.series.map((s,i)=>({
            label:s.label,
            data:s.values,
            backgroundColor:paleta[i],
            borderRadius:3
        }))
    },
    options:{
        ...baseOptions,
        responsive:true,
        maintainAspectRatio:false,
        scales:{
            x:{stacked:true,grid:{display:false}},
            y:{stacked:true,beginAtZero:true,grid:{color:"#263650"}}
        }
    }
});

crear("camps","bar",
    D.camps.labels,D.camps.values,{
    indexAxis:"y",
    plugins:{
        legend:{display:false},
        tooltip:{
            callbacks:{
                label:c=>c.raw.toLocaleString("ca-ES")+"%"
            }
        }
    },
    scales:{
        x:{beginAtZero:true,max:100,grid:{color:"#263650"}}
    }
});

crear("motius","bar",
    D.motius.labels,D.motius.values,{
    indexAxis:"y",
    plugins:{legend:{display:false}},
    scales:{x:{beginAtZero:true,grid:{color:"#263650"}}}
});
</script>
</body>
</html>
"""

    pagina = (
        plantilla
        .replace("__FITXER__", nom_fitxer)
        .replace("__DATA__", data_generacio)
        .replace("__DADES__", dades_json)
    )

    try:
        with open(ruta_html, "w", encoding="utf-8") as f:
            f.write(pagina)
    except OSError as e:
        raise ErrorAnalisi(
            f"No s'ha pogut generar el dashboard web: {e}"
        ) from e

    # Obre el fitxer local al navegador predeterminat.
    try:
        webbrowser.open_new_tab(
            "file://" + os.path.abspath(ruta_html).replace(os.sep, "/")
            if os.name != "nt"
            else os.path.abspath(ruta_html)
        )
    except Exception:
        pass

    return ruta_html


def main(argv=None):
    for flux in (sys.stdout, sys.stderr):
        try:
            flux.reconfigure(errors="replace")  # una consola limitada no ha de fer petar el programa
        except (AttributeError, ValueError):
            pass
    args = parseja_args(argv)
    color_err = suporta_color(sys.stderr, args.no_color)
    t0 = time.perf_counter()
    try:
        if args.descartats:
            comprova_ruta_exportacio(args.descartats)
        valids, descartats, info = carrega_i_filtra(args.fitxer, args.max_antiguitat)

        ample = args.amplada or max(60, min(110, shutil.get_terminal_size((100, 30)).columns - 2))
        p = Pantalla(suporta_color(sys.stdout, args.no_color), suporta_unicode(args.ascii),
                     ample, args.top, args.anonimitza)

        p.capcalera(info)
        if not valids:
            informe_qualitat(p, info, valids, descartats)
            p.out()
            _err("Cap registre ha superat el filtratge: no es pot fer l'anàlisi. "
                 "Revisa les dades o amplia --max-antiguitat.", color_err)
            return 2

        S = calcula(valids)
        informe_qualitat(p, info, valids, descartats)
        informe_distribucio(p, S)
        informe_persones(p, S)
        informe_temps(p, S)
        informe_creuat(p, S)
        informe_text(p, S, valids)
        informe_conclusions(p, S, valids, info, descartats)

        p.out()
        p.regla()
        pie = f"Informe generat en {fmt_dec(time.perf_counter() - t0, 2)} s  {p.g.punt}  analisi.py v{VERSIO}"
        if args.descartats:
            ruta = exporta_descartats(args.descartats, descartats)
            pie += f"  {p.g.punt}  descartats desats a {os.path.basename(ruta)}"
        p.out(" " + p.c(pie, "gray"))
        p.out()

         # Generar i obrir el dashboard web
        if not args.no_web:
            ruta_web = genera_informe_web(
                valids,
                descartats,
                info,
                S,
                top=args.top,
                anonim=args.anonimitza
            )

            p.out()
            p.out(p.c("  ✓ Dashboard web generat correctament", "bgreen"))
            p.out(p.c("  " + ruta_web, "gray"))

        return 0

    except ErrorAnalisi as e:
        _err(str(e), color_err)
        return 1
    except KeyboardInterrupt:
        print("\n[CANCEL·LAT] Execució interrompuda.", file=sys.stderr)
        return 130
    except BrokenPipeError:
        # p. ex. `python analisi.py | head`: sortida tancada pel lector, no és un error
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        except (OSError, ValueError):
            pass
        return 0
    except Exception as e:  # fallo inesperat: informar sense amagar-lo
        _err(f"Error inesperat ({type(e).__name__}): {e}", color_err)
        if args.debug:
            traceback.print_exc()
        else:
            print("Executa amb --debug per veure el detall tècnic.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())