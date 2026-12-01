#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
TA04 · Apartat 4 — Emmagatzemar la informació en JSON.

Reutilitza analisi.py per carregar i filtrar les incidències vàlides i les desa
a incidencies.json:
  - Si no existeix: el crea amb totes les incidències noves.
  - Si ja existeix: pregunta si sobreescriure'l o afegir-hi només les noves (sense duplicats per ID).
"""

import sys

if sys.version_info < (3, 8):
    sys.exit("[ERROR] Cal Python 3.8 o superior (tens %d.%d)." % sys.version_info[:2])

import argparse
import json
import os
import traceback
import xml.etree.ElementTree as ET

try:
    from EX03_analisi import (
        ErrorAnalisi,
        carrega_i_filtra,
        comprova_ruta_exportacio,
        emmascara_nom,
        fmt,
    )
except ImportError as e:
    sys.exit(
        "[ERROR] No s'ha trobat el mòdul 'analisi.py' a la mateixa carpeta "
        f"({e}). Assegura't que guardar_json.py i analisi.py són junts."
    )

VERSIO = "1.0"


def _normalitza_id(valor, defecte):
    """Converteix l'ID a enter si és numèric; si és buit, usa el valor per defecte."""
    text = (valor or "").strip()
    if not text:
        return defecte
    return int(text) if text.isdigit() else text


def _llegeix_ids_xml(ruta_xml):
    """Llegeix l'atribut id="..." de cada <incidencia> del XML sense modificar analisi.py."""
    ids = {}
    profunditat = 0
    num = 0
    node_arrel = None
    try:
        for esdeveniment, elem in ET.iterparse(ruta_xml, events=("start", "end")):
            if esdeveniment == "start":
                profunditat += 1
                if profunditat == 1:
                    node_arrel = elem
                continue
            if profunditat == 2:
                num += 1
                ids[num] = _normalitza_id(elem.attrib.get("id"), num)
                elem.clear()
                if node_arrel is not None:
                    node_arrel.clear()
            profunditat -= 1
    except (ET.ParseError, OSError) as e:
        raise ErrorAnalisi(f"No s'han pogut llegir els IDs de '{ruta_xml}': {e}") from e
    return ids


def a_registre_json(r, reg_id, anonim=False):
    """Converteix un registre validat d'analisi.py en un diccionari net per a JSON."""
    return {
        "id": reg_id,
        "marca_de_temps": r["marca"],
        "nom": emmascara_nom(r["nom"]) if anonim else r["nom"],
        "email": r["email"],
        "urgencia": r["urgencia"],
        "impacte": r["impacte"],
        "data": r["data"],
        "ubicacio": r["ubicacio"],
        "categoria": r["categoria"],
        "descripcio": r["descripcio"],
        "sistema_operatiu": r["so"],
        "equip": r["equip"],
    }


def _llegeix_json_existent(ruta):
    """Carrega un fitxer JSON existent i verifica que contingui una llista de registres."""
    try:
        with open(ruta, "r", encoding="utf-8") as f:
            dades = json.load(f)
    except json.JSONDecodeError as e:
        raise ErrorAnalisi(
            f"El fitxer '{ruta}' ja existeix però no és un JSON vàlid "
            f"(línia {e.lineno}, columna {e.colno}): {e.msg}"
        ) from e
    except OSError as e:
        raise ErrorAnalisi(f"No s'ha pogut llegir '{ruta}': {e.strerror or e}.") from e

    if not isinstance(dades, list):
        raise ErrorAnalisi(
            f"El fitxer '{ruta}' no té l'estructura esperada: ha de ser una llista JSON."
        )
    return dades


def _escriu_json_atomic(ruta, dades):
    """Escriu el JSON en un fitxer temporal i el substitueix atòmicament."""
    tmp = f"{ruta}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(dades, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, ruta)
    except OSError as e:
        raise ErrorAnalisi(f"No s'ha pogut escriure '{ruta}': {e.strerror or e}.") from e
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _demana_accio(ruta):
    """Pregunta a l'usuari què fer quan el fitxer JSON ja existeix."""
    print(f"\nEl fitxer '{os.path.basename(ruta)}' ja existeix ({ruta}).")
    print("Què vols fer?")
    print("  [1] Sobreescriure'l -> esborra el contingut anterior i escriu totes les dades de nou.")
    print("  [2] Afegir les noves incidències -> conserva les existents i evita duplicats per ID.")
    while True:
        try:
            opcio = input("Tria una opció (1/2): ").strip().lower()
        except EOFError:
            raise ErrorAnalisi(
                "No s'ha pogut llegir la resposta (entrada no interactiva)."
            ) from None
        if opcio in ("1", "s", "sobreescriure"):
            return "sobreescriure"
        if opcio in ("2", "a", "afegir"):
            return "afegir"
        print("Opció no vàlida. Escriu 1 (sobreescriure) o 2 (afegir).")


def desa_incidencies_json(valids, ids_xml, ruta="incidencies.json", anonim=False):
    """Desa les incidències vàlides a `ruta` controlant si el fitxer ja existeix."""
    ruta = comprova_ruta_exportacio(ruta)
    noves = [
        a_registre_json(r, ids_xml.get(r["num"], r["num"]), anonim=anonim)
        for r in valids
    ]

    if not os.path.exists(ruta):
        _escriu_json_atomic(ruta, noves)
        return {
            "ruta": ruta,
            "accio": "creat",
            "existents": 0,
            "afegides": len(noves),
            "duplicades": 0,
            "total": len(noves),
        }

    accio = _demana_accio(ruta)

    if accio == "sobreescriure":
        _escriu_json_atomic(ruta, noves)
        return {
            "ruta": ruta,
            "accio": "sobreescrit",
            "existents": 0,
            "afegides": len(noves),
            "duplicades": 0,
            "total": len(noves),
        }

    existents = _llegeix_json_existent(ruta)
    ids_existents = {
        str(item["id"]).strip()
        for item in existents
        if isinstance(item, dict) and "id" in item
    }

    afegides = []
    duplicades = 0
    for inc in noves:
        clau_id = str(inc["id"]).strip()
        if clau_id in ids_existents:
            duplicades += 1
        else:
            ids_existents.add(clau_id)
            afegides.append(inc)

    resultat = existents + afegides
    _escriu_json_atomic(ruta, resultat)
    return {
        "ruta": ruta,
        "accio": "afegit",
        "existents": len(existents),
        "afegides": len(afegides),
        "duplicades": duplicades,
        "total": len(resultat),
    }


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
        prog="guardar_json.py",
        description="Filtra incidencies.xml (via analisi.py) i desa les incidències vàlides a incidencies.json.",
    )
    ap.add_argument("entrada", nargs="?", default="incidencies.xml",
                    help="XML d'entrada (per defecte: incidencies.xml)")
    ap.add_argument("sortida", nargs="?", default="incidencies.json",
                    help="JSON de sortida (per defecte: incidencies.json)")
    ap.add_argument("--max-antiguitat", type=_enter_positiu(1, 36500), default=365, metavar="DIES",
                    help="antiguitat màxima acceptada d'una incidència en dies (365)")
    ap.add_argument("--anonimitza", action="store_true",
                    help="emmascara els noms d'usuari al JSON generat")
    ap.add_argument("--debug", action="store_true",
                    help="mostra el traceback complet si hi ha un error inesperat")
    ap.add_argument("--versio", action="version", version=f"guardar_json.py {VERSIO}")
    return ap.parse_args(argv)


def main(argv=None):
    for flux in (sys.stdout, sys.stderr):
        try:
            flux.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass

    args = parseja_args(argv)
    try:
        comprova_ruta_exportacio(args.sortida)
        valids, descartats, info = carrega_i_filtra(args.entrada, args.max_antiguitat)
        if not valids:
            print(
                "[ERROR] Cap registre ha superat el filtratge: no s'ha creat ni modificat el JSON.",
                file=sys.stderr,
            )
            return 2

        ids_xml = _llegeix_ids_xml(info["ruta"])
        res = desa_incidencies_json(
            valids,
            ids_xml,
            ruta=args.sortida,
            anonim=args.anonimitza,
        )

        print(f"\n[OK] Llegits: {fmt(info['total'])} · Vàlids: {fmt(len(valids))} · Descartats: {fmt(len(descartats))}")
        if res["accio"] == "creat":
            print(f"     Fitxer creat amb {fmt(res['total'])} incidències.")
        elif res["accio"] == "sobreescrit":
            print(f"     Fitxer sobreescrit amb {fmt(res['total'])} incidències.")
        else:
            print(
                f"     Afegides: {fmt(res['afegides'])} noves · "
                f"Duplicades omeses: {fmt(res['duplicades'])} · "
                f"Total al fitxer: {fmt(res['total'])}"
            )
        print(f"     Sortida: {res['ruta']}")
        return 0

    except ErrorAnalisi as e:
        print(f"[ERROR] {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n[CANCEL·LAT] Operació interrompuda; no s'ha modificat el fitxer JSON.", file=sys.stderr)
        return 130
    except Exception as e:
        print(f"[ERROR INESPERAT] ({type(e).__name__}): {e}", file=sys.stderr)
        if args.debug:
            traceback.print_exc()
        else:
            print("Executa amb --debug per veure el detall tècnic.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())