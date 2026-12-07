#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Anexo DCH: despacho de potencia de on-board 0,5C PERMITIENDO cargar en mantencion, año 7
(el de mayor produccion), dia 196 (con cargo por potencia), para respaldar que con las
condiciones de carga de la tesis (sin cargar en mantencion) 0,5C es inviable.

Mismo formato y mismo dia que despacho_punta_Y7_d196.png: lo dibuja figura_despacho_punta
de resultados_finales_dch.py, con solo la columna de on-board.

Corrida: ../Elmo_ob, casos_finales_traccion_Carga_mant/05C/P_red/benders (2026-11-13, Nested
Benders UB 4.647.378 / LB 4.645.622, gap 0,04 %; --free_charging --free_maintenance
--pause_scheme dch: en mantencion el LHD no opera pero puede cargar).

    python cost_comparisons/figura_anexo_ob_05C.py
Salida: cost_comparisons/resultados_finales_dch/caso_05C/anexo_ob_carga_mantencion/
        despacho_punta_Y7_d196_ob_carga_mantencion.png
"""
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import resultados_finales_dch as rfd                        # noqa: E402

SOL = rfd.OB_REPO / "output/Resultados_finales_tesis/DCH/casos_finales_traccion_Carga_mant/05C/P_red/benders"
SALIDA = rfd.OUT / "caso_05C" / "anexo_ob_carga_mantencion" / "despacho_punta_Y7_d196_ob_carga_mantencion.png"
ANIO, DIA = 7, 196
BASE_HORA = 9.0          # t = 1 empieza a las 09:00 (base_hour de swap DCH; OB no la guarda)


def main():
    params = json.loads((SOL / "parameters.json").read_text(encoding="utf-8"))
    params["base_hour"] = BASE_HORA
    years = sorted(int(y) for y in params["years"])
    T = len(params["time_intervals_set"])
    dias = tuple(int(d) for d in params["days"])
    r = {"clave": "05C", "params": params, "dt": float(params["delta_t"]),
         "despacho": {"ob": rfd.despacho_solucion(SOL, years, T, dias)},
         "infra": {"OB": rfd.infraestructura(SOL, years, False, len(params.get("lhd_set") or []))}}
    s = r["despacho"]["ob"][(ANIO, DIA)]["red"]
    mant = [int(float(t)) for t in params["time_intervals_maintenance_set"]]
    print("año {}, día {}: {:,.0f} kWh, {:.0%} en mantención, máximo {:,.0f} kW".format(
        ANIO, DIA, s.sum() * r["dt"], sum(s[t - 1] for t in mant) / s.sum(), s.max()))
    SALIDA.parent.mkdir(parents=True, exist_ok=True)
    rfd.figura_despacho_punta([r], SALIDA, ANIO, DIA,
                              lados=(("ob", "On-board con carga en mantención", "OB"),))
    print("figura:", SALIDA)


if __name__ == "__main__":
    main()
