#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Figura del plan minero de Teniente (BDR): produccion diaria (barras, ktpd), LHD activos y
flota de camiones (lineas). Es la version sin macrobloques de plan_dch_produccion_flota.png
(misma funcion figura() de figura_plan_dch.py, mismo formato y colores).

Datos: meta diaria del plan (suma de la hoja ExtractionGoal de time_series.xlsx, t/dia; la
misma en las tres tasas, se verifica) y LHD activos de la hoja FleetByYear de elmo_data.xlsx;
año 1 del modelo = 2033. La flota de camiones no esta en los datos del modelo: la dio la
usuaria (plan BDR, 2026-11-23).

    python cost_comparisons/figura_plan_det.py
Salida: cost_comparisons/resultados_finales_det/plan_det_produccion_flota.png
"""
from pathlib import Path

import pandas as pd

import figura_plan_dch as base

REPO = Path(__file__).resolve().parent.parent
DATOS = REPO / "data/Tesis_final/DET/Bateria_482/Costo_fijo/{}/RED"
SALIDA = REPO / "cost_comparisons/resultados_finales_det/plan_det_produccion_flota.png"
AÑO_INICIAL = 2033
CAMIONES = {2033: 1, 2034: 2, 2035: 3, 2036: 4, 2037: 5, 2038: 6, 2039: 7, 2040: 7, 2041: 7,
            2042: 8, 2043: 7, 2044: 6, 2045: 4, 2046: 2}


def leer_tasa(tasa):
    d = Path(str(DATOS).format(tasa))
    eg = pd.read_excel(d / "time_series.xlsx", "ExtractionGoal")
    t_dia = eg[[c for c in eg.columns if isinstance(c, int)]].sum()
    flota = pd.read_excel(d / "elmo_data.xlsx", "FleetByYear").iloc[1:]   # fila 2: unidades
    lhd = {int(y): int(n) for y, n in zip(flota["year"], flota["n_active_lhd"])}
    años = sorted(int(y) for y in t_dia.index)
    return pd.DataFrame({
        "año": [AÑO_INICIAL + y - 1 for y in años],
        "ktpd": [float(t_dia[y]) / 1e3 for y in años],
        "lhd": [lhd[y] for y in años],
    })


def leer():
    df = leer_tasa("1C")
    for tasa in ("05C", "2C"):
        if not leer_tasa(tasa).equals(df):
            raise SystemExit(f"el plan de {tasa} no es el de 1C")
    if sorted(CAMIONES) != list(df["año"]):
        raise SystemExit(f"los años de CAMIONES no son los del plan: {list(df['año'])}")
    df["camiones"] = df["año"].map(CAMIONES)
    return df


def main():
    df = leer()
    print(df.to_string(index=False, formatters={"ktpd": "{:.2f}".format}))
    # 0-50 ktpd cada 10 y 0-10 equipos cada 2: cinco divisiones en ambos ejes
    base.figura(df, salida=SALIDA, mina="BDR", prod_max=50, prod_paso=10, eq_max=10, eq_paso=2,
                etiqueta_lhd="Flota de LHD", etiqueta_cam="Flota de camiones")
    print(f"figura: {SALIDA}")


if __name__ == "__main__":
    main()
