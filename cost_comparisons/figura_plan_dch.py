#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Figura del plan minero DCH: produccion diaria (barras, ktpd), LHD activos y flota de
camiones (lineas), con el formato de la figura de produccion y flota de BDR.

Datos: meta diaria del plan (suma de la hoja ExtractionGoal de time_series.xlsx, t/dia;
la misma en todas las tasas) y LHD activos de la hoja FleetByYear de elmo_data.xlsx;
año 1 del modelo = 2035. La flota de camiones no esta en los datos del modelo: la dio la
usuaria (plan DCH, 2026-11-12).

Colores: los dos de la figura de BDR (slots 1 y 2 de la paleta de referencia) y el
slot 3 para los camiones; los tres validan todos los pares para daltonismo. El slot 3
tiene poco contraste sobre blanco: los camiones llevan ademas marcadores cuadrados.

    python cost_comparisons/figura_plan_dch.py
Salida: cost_comparisons/resultados_finales_dch/plan_dch_produccion_flota.png
"""
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd

REPO = Path(__file__).resolve().parent.parent
DATOS = REPO / "data/Tesis_final/DCH/Bateria_482/Costo_fijo/1C/RED"
SALIDA = REPO / "cost_comparisons/resultados_finales_dch/plan_dch_produccion_flota.png"
PLAN_ORIGINAL = REPO / "data/DCH/160kW_2dias/time_series.xlsx"     # trae los nombres de los macrobloques
AÑO_INICIAL = 2035
CAMIONES = {2035: 1, 2036: 3, 2037: 8, 2038: 10, 2039: 11, 2040: 12, 2041: 13, 2042: 10,
            2043: 8, 2044: 3, 2045: 1}

AZUL, NARANJA, AGUA = "#2a78d6", "#eb6834", "#1baf7a"
TINTA, TINTA_2, GRILLA = "#222222", "#555555", "#e6e6e6"


def leer():
    eg = pd.read_excel(DATOS / "time_series.xlsx", "ExtractionGoal")
    t_dia = eg[[c for c in eg.columns if isinstance(c, int)]].sum()
    flota = pd.read_excel(DATOS / "elmo_data.xlsx", "FleetByYear").iloc[1:]   # fila 2: unidades
    lhd = {int(y): int(n) for y, n in zip(flota["year"], flota["n_active_lhd"])}
    años = sorted(int(y) for y in t_dia.index)
    df = pd.DataFrame({
        "año": [AÑO_INICIAL + y - 1 for y in años],
        "ktpd": [float(t_dia[y]) / 1e3 for y in años],
        "lhd": [lhd[y] for y in años],
    })
    if sorted(CAMIONES) != list(df["año"]):
        raise SystemExit(f"los años de CAMIONES no son los del plan: {list(df['año'])}")
    df["camiones"] = df["año"].map(CAMIONES)
    return df


# Con macrobloques, las barras llevan los slots 1-3 (los mismos colores por macrobloque que
# plan_dch_produccion_macrobloque.png) y las lineas pasan a tinta neutra, distinguidas por
# marcador y trazo (LHD: circulo y linea continua; camiones: cuadrado y linea cortada).
COLORES_MB = (AZUL, NARANJA, AGUA)
TINTA_LHD, TINTA_CAM = "#222222", "#6b6b6b"


def figura(df, t=None, salida=SALIDA, mina="MCHS", prod_max=80, prod_paso=20, eq_max=16, eq_paso=4,
           etiqueta_lhd="LHD activos (unidades)", etiqueta_cam="Flota de camiones (unidades)"):
    """Produccion (barras) y flota de LHD y camiones (lineas). Con t (leer_macrobloques), la
    produccion va apilada por macrobloque. mina y las escalas permiten reusarla para otra mina
    (figura_plan_det.py); prod_max/prod_paso y eq_max/eq_paso deben dar el mismo numero de
    divisiones para que las grillas de los dos ejes calcen."""
    fig, ax = plt.subplots(figsize=(9.5, 5.1), dpi=200)
    if t is None:
        barras = [ax.bar(df["año"], df["ktpd"], width=0.7, color=AZUL, zorder=2,
                         label="Producción (ktpd)")]
        c_lhd, c_cam, ls_cam = NARANJA, AGUA, "-"
    else:
        barras, base = [], pd.Series(0.0, index=t.columns)
        for mb, color in zip(t.index, COLORES_MB):
            barras.append(ax.bar(t.columns, t.loc[mb], width=0.7, bottom=base, color=color,
                                 edgecolor="white", linewidth=1.0, zorder=2,
                                 label="{} (ktpd)".format(mb)))
            base += t.loc[mb]
        c_lhd, c_cam, ls_cam = TINTA_LHD, TINTA_CAM, (0, (4, 2))
    ax2 = ax.twinx()
    l_lhd, = ax2.plot(df["año"], df["lhd"], color=c_lhd, lw=2, marker="o", ms=9,
                      mfc="white", mec=c_lhd, mew=2, zorder=3, label=etiqueta_lhd)
    l_cam, = ax2.plot(df["año"], df["camiones"], color=c_cam, lw=2, ls=ls_cam, marker="s", ms=6,
                      mfc="white", mec=c_cam, mew=2, zorder=3, label=etiqueta_cam)

    # Grillas alineadas (DCH: 0-80 ktpd cada 20 y 0-16 equipos cada 4).
    ax.set_ylim(0, prod_max)
    ax.set_yticks(range(0, prod_max + 1, prod_paso))
    ax2.set_ylim(0, eq_max)
    ax2.set_yticks(range(0, eq_max + 1, eq_paso))
    ax.set_xticks(df["año"])
    ax.yaxis.grid(True, color=GRILLA, lw=0.8)
    ax.set_axisbelow(True)
    for a in (ax, ax2):
        for lado in ("top", "left", "right"):
            a.spines[lado].set_visible(False)
        a.spines["bottom"].set_color("#cccccc")
        a.tick_params(length=0, colors=TINTA_2, labelsize=10)

    titulo = "Producción {} y flota de LHD y camiones".format(mina)
    if t is not None:
        titulo = "Producción {} por macrobloque y flota de LHD y camiones".format(mina)
    ax.set_title(titulo, fontsize=14, color=TINTA, pad=12 if t is None else 30)
    ax.set_xlabel("Años", fontsize=11, color=TINTA_2)
    ax.set_ylabel("Producción (ktpd)", fontsize=11, color=TINTA_2)
    ax2.set_ylabel("Cantidad de equipos", fontsize=11, color=TINTA_2)
    h = barras + [l_lhd, l_cam]
    # con macrobloques, dos filas: los tres macrobloques arriba y las dos flotas abajo (la
    # leyenda se llena por columnas)
    if t is not None:
        h = [barras[0], l_lhd, barras[1], l_cam, barras[2]]
    ax.legend(h, [x.get_label() for x in h], loc="upper center",
              bbox_to_anchor=(0.5, 1.02 if t is None else 1.11), ncol=3, frameon=False,
              fontsize=9.5, labelcolor=TINTA_2)
    fig.tight_layout()
    salida.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(salida, bbox_inches="tight", facecolor="white")
    plt.close(fig)


def leer_macrobloques():
    """Produccion diaria (ktpd) por macrobloque y año: cada punto de ExtractionGoal es de una
    sola calle y un solo LHD (NodeAssignment), y cada LHD de una estacion (StationAssignment);
    macrobloque k = station_k."""
    ts = DATOS / "time_series.xlsx"
    eg = pd.read_excel(ts, "ExtractionGoal")
    na = pd.read_excel(ts, "NodeAssignment")
    sa = pd.read_excel(ts, "StationAssignment")
    if (na.groupby("ex_node_name")["elhd_name"].nunique() > 1).any():
        raise SystemExit("hay puntos con mas de un LHD: no se pueden asignar a un macrobloque")
    estacion = eg["name"].map(na.groupby("ex_node_name")["elhd_name"].first()).map(
        sa.set_index("elh_name")["station_name"])
    if estacion.isna().any():
        raise SystemExit("hay puntos sin LHD o sin estacion")
    años = [c for c in eg.columns if isinstance(c, int)]
    t = eg[años].groupby(estacion).sum() / 1e3
    t.columns = [AÑO_INICIAL + y - 1 for y in años]
    # nombre del macrobloque: station_alias del plan original (N01 / N21 / S01), con la misma
    # asignacion de LHD a estaciones que los datos del modelo
    orig = pd.read_excel(PLAN_ORIGINAL, "StationAssignment")
    if dict(zip(orig["elh_name"], orig["station_name"])) != dict(zip(sa["elh_name"], sa["station_name"])):
        raise SystemExit("la asignacion de LHD a estaciones no es la del plan original")
    alias = dict(zip(orig["station_name"], orig["station_alias"]))
    t = t.sort_index()
    t.index = ["Macrobloque " + alias[s] for s in t.index]
    return t


def figura_macrobloques(t, salida):
    """Produccion por año en barras apiladas, un color por macrobloque (slots 1-3 de la paleta
    de referencia, los de la figura del plan), con el total sobre cada barra."""
    fig, ax = plt.subplots(figsize=(9.5, 5.1), dpi=200)
    base = pd.Series(0.0, index=t.columns)
    for mb, color in zip(t.index, (AZUL, NARANJA, AGUA)):
        ax.bar(t.columns, t.loc[mb], width=0.7, bottom=base, color=color, edgecolor="white",
               linewidth=1.0, zorder=2, label=mb)
        base += t.loc[mb]
    for año, total in base.items():
        ax.text(año, total + 0.8, "{:.1f}".format(total).replace(".", ","), ha="center", va="bottom",
                fontsize=9, color=TINTA)
    ax.set_ylim(0, 65)
    ax.set_yticks(range(0, 61, 10))
    ax.set_xticks(t.columns)
    ax.yaxis.grid(True, color=GRILLA, lw=0.8)
    ax.set_axisbelow(True)
    for lado in ("top", "left", "right"):
        ax.spines[lado].set_visible(False)
    ax.spines["bottom"].set_color("#cccccc")
    ax.tick_params(length=0, colors=TINTA_2, labelsize=10)
    ax.set_title("Producción MCHS por macrobloque", fontsize=14, color=TINTA, pad=12)
    ax.set_xlabel("Años", fontsize=11, color=TINTA_2)
    ax.set_ylabel("Producción (ktpd)", fontsize=11, color=TINTA_2)
    ax.legend(loc="upper center", bbox_to_anchor=(0.5, 1.02), ncol=3, frameon=False, fontsize=9.5,
              labelcolor=TINTA_2)
    fig.tight_layout()
    fig.savefig(salida, bbox_inches="tight", facecolor="white")
    plt.close(fig)


def main():
    df = leer()
    print(df.to_string(index=False, formatters={"ktpd": "{:.1f}".format}))
    figura(df)
    print(f"figura: {SALIDA}")
    t = leer_macrobloques()
    if (t.sum() - df.set_index("año")["ktpd"]).abs().max() > 1e-6:
        raise SystemExit("la suma por macrobloque no calza con la meta del plan")
    print(t.round(2).to_string())
    salida = SALIDA.with_name("plan_dch_produccion_macrobloque.png")
    figura_macrobloques(t, salida)
    print(f"figura: {salida}")
    salida = SALIDA.with_name("plan_dch_produccion_macrobloque_flota.png")
    figura(df, t, salida)
    print(f"figura: {salida}")


if __name__ == "__main__":
    main()
