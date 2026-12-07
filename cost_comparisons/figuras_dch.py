#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regenera tres figuras de cost_comparisons/resultados_finales_dch/ sin correr todo
resultados_finales_dch.py (las funciones que las dibujan estan alli):

  costo_total_dch.png         figura_total: costo total del horizonte por tasa, BS
                              ajustado y OB comparable, cada item en % de su barra
  degradacion_dch.png         figura_degradacion_total: capacidad por bateria al inicio
                              y al final de cada año, BS arriba y OB abajo, una columna
                              por tasa (formato de degradacion_tasa_carga.png de la mina
                              modelo), eje en años calendario (2035-2045); tambien la
                              de cada caso en caso_<tasa>/comparacion/degradacion.png
  despacho_punta_Y<a>_d<d>.png  figura_despacho_punta: potencia de carga de OB y BS
                              ajustado por tasa en el año de mayor produccion y un dia
                              con cargo por potencia, con las detenciones DCH y las
                              horas de punta (formato de json_plotter.py); tambien la
                              version de una tasa en caso_<tasa>/comparacion/

Costo y degradacion se leen de resumen_swap_vs_ob_dch.xlsx (lo escribe
resultados_finales_dch.py; no se recalcula nada). El despacho necesita las series
ajustadas, asi que corre procesar() de cada tasa (ajuste de energia y LP de red, unos
minutos).

    python cost_comparisons/figuras_dch.py                      # las tres
    python cost_comparisons/figuras_dch.py --figuras costo,degradacion
    python cost_comparisons/figuras_dch.py --figuras despacho --anio 7 --dia 196
"""
import argparse
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import pandas as pd                                         # noqa: E402

import resultados_finales_dch as rfd                        # noqa: E402

TASAS = ("05C", "1C", "2C")


def _excel():
    return rfd.OUT / "resumen_swap_vs_ob_dch.xlsx"


def costo():
    """costo_total_dch.png desde la hoja Costos (Swap ajustado y OB comparable)."""
    d = pd.read_excel(_excel(), sheet_name="Costos")
    inv = {v: k for k, v in rfd.ETIQUETAS.items()}
    res = []
    for tasa in TASAS:
        costos = {}
        for var in ("Swap ajustado", "OB comparable"):
            f = d[(d["Tasa"] == tasa) & (d["Variante"] == var)]
            if len(f):
                costos[var] = {inv[c]: float(f.iloc[0][c]) for c in d.columns if c in inv}
        res.append({"clave": tasa, "costos": costos})
    out = rfd.OUT / "costo_total_dch.png"
    rfd.figura_total(res, out)
    print("listo:", out)


def degradacion():
    """degradacion_dch.png desde la hoja Degradacion (año, capacidad al inicio y al final,
    reemplazo) de cada tecnologia y tasa."""
    xlsx = _excel()
    hoja = [s for s in pd.ExcelFile(xlsx).sheet_names if s.startswith("Degrad")][0]
    d = pd.read_excel(xlsx, sheet_name=hoja)
    c_tasa, c_tec, c_anio, c_ini, c_fin, c_rep = d.columns[:6]
    res = []
    for tasa in TASAS:
        deg = {}
        for tec, clave in (("Battery swapping", "Swap"), ("On-board", "OB")):
            f = d[(d[c_tasa] == tasa) & (d[c_tec] == tec)].sort_values(c_anio)
            if len(f):
                deg[clave] = [(int(a), float(i), float(e), str(r).upper().startswith("S"))
                              for a, i, e, r in zip(f[c_anio], f[c_ini], f[c_fin], f[c_rep])]
        res.append({"clave": tasa, "deg": deg})
        # la de cada caso (caso_<tasa>/comparacion/degradacion.png), con los mismos datos
        caso = rfd.OUT / "caso_{}".format(tasa) / "comparacion" / "degradacion.png"
        if deg and caso.parent.is_dir():
            rfd.figura_degradacion({"titulo": rfd.FINALES[tasa]["titulo"], "deg": deg}, caso)
            print("listo:", caso)
    out = rfd.OUT / "degradacion_dch.png"
    rfd.figura_degradacion_total(res, out)
    print("listo:", out)


def despacho(anio, dia):
    """despacho_punta_Y<anio>_d<dia>.png con las tres tasas y la de cada caso."""
    res = [rfd.procesar(t) for t in TASAS]
    nombre = "despacho_punta_Y{}_d{}.png".format(anio, dia)
    for r in res:
        rfd.figura_despacho_punta([r], rfd.OUT / "caso_{}".format(r["clave"]) / "comparacion" / nombre, anio, dia)
    out = rfd.OUT / nombre
    rfd.figura_despacho_punta(res, out, anio, dia)
    print("listo:", out)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--figuras", default="costo,degradacion,despacho",
                    help="cuales, por coma: costo, degradacion, despacho")
    ap.add_argument("--anio", type=int, default=7, help="año del despacho (7: el de mayor produccion)")
    ap.add_argument("--dia", type=int, default=196, help="dia del despacho (196: con cargo por potencia)")
    a = ap.parse_args()
    figuras = set(a.figuras.split(","))
    if "costo" in figuras:
        costo()
    if "degradacion" in figuras:
        degradacion()
    if "despacho" in figuras:
        despacho(a.anio, a.dia)
    return 0


if __name__ == "__main__":
    sys.exit(main())
