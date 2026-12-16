"""Desglose del costo de una solucion segun el OBJETIVO DEL MODELO (2026-12-16).

Arma el modelo con los mismos flags de la corrida, carga la solucion (JSON de
variables) y evalua cada termino de ObjectiveRules sin resolver nada. Escribe
<carpeta>/costos_modelo.json: los terminos, los creditos por baterias retiradas
(reemplazo, salida con el LHD, final del horizonte), el total y, con cohortes,
la trayectoria de cada cohorte. Es la fuente de los costos de los reportes: no
recalcula nada por fuera (consumer.py y cost_comparisons/ replicaban las
formulas y quedaban desfasados con cada cambio del modelo). Igual que el de
battery_swapping_multiaño, sin el pool.

Las convenciones salen del entorno, igual que en la corrida: ELMO_COHORTES,
ELMO_INVERSION_FIN_ANIO, ELMO_SEGUNDA_VIDA_USD_KWH, ELMO_POT_MIN_CARGA.

    python -u desglose_costos.py --data_folder <datos> [--free_charging --free_maintenance
        --n_years 10 ...] <carpeta solucion> [...]
"""
import argparse
import json
import os
import sys
import tempfile
from argparse import Namespace

REPO = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, REPO)
os.chdir(REPO)

import pyomo.environ as pyo                                      # noqa: E402
from pyomo.environ import value                                  # noqa: E402

from setup import build_mine                                     # noqa: E402
from src.optimization import functions as fn                     # noqa: E402
from src.optimization.opt_model import OptModel                  # noqa: E402

TERMINOS = ("lhd_charge_cost", "inversion_cost", "station_constant_cost", "substation_investment_cost",
            "gen_investment_cost", "gen_op_cost", "bess_investment_cost", "bess_op_cost",
            "power_cost", "battery_replace_cost", "battery_initial_cost")


def desglose(om):
    m, o = om.model, om.objective_rules
    for v in m.component_data_objects(pyo.Var):
        if v.value is None:
            v.set_value(0, skip_validation=True)
    out = {"terminos": {t: float(value(getattr(o, t)(m))) for t in TERMINOS}}
    cred = o.battery_residual_credit(m, partes=True)
    out["credito_baterias"] = {k: float(value(v)) for k, v in cred.items()}
    out["total"] = float(value(m.obj))
    out["total_terminos"] = sum(out["terminos"].values()) - sum(out["credito_baterias"].values())
    out["convenciones"] = {
        "cohortes": bool(o.usa_cohortes()),
        "inversion_fin_de_anio": fn.inversion_fin_de_anio(),
        "segunda_vida_usd_kwh": fn.segunda_vida_usd_kwh(),
        "pot_min_carga": fn.pot_min_carga(),
        "discount_rate": float(value(m.discount_rate)) if hasattr(m, "discount_rate") else None,
    }
    if hasattr(m, "R"):
        out["R"] = {int(y): int(round(m.R[y].value)) for y in m.years}
        out["b_bar"] = {int(y): float(m.b_bar[y].value) for y in m.years}
        out["baterias_reemplazadas"] = {int(y): float(value(m.n_elhd_bd[y])) * int(round(m.R[y].value))
                                        for y in m.years}
    if o.usa_cohortes():
        dc = o.datos_cohortes(m)
        out["cohortes_L"] = {
            str(c): {"entran": int(dc["entradas"].get(c, 0)),
                     "por_año": {int(y): {"n": int(dc["L"][(c, y)]),
                                          "cap_inicio": float(m.cS_L[c, y].value),
                                          "cap_fin": float(m.cE_L[c, y].value),
                                          "reemplazo": int(round(m.Rc_L[c, y].value)) if (c, y) in m.coh_L_rep else 0,
                                          "salen_inicio": int(dc["X"].get((c, y), 0))}
                                 for (c2, y) in m.coh_L if c2 == c}}
            for c in sorted({c for (c, _y) in m.coh_L})}
        out["baterias_reemplazadas"] = {
            int(y): sum(dc["L"][(c, y2)] * int(round(m.Rc_L[c, y2].value)) for (c, y2) in m.coh_L_rep if y2 == y)
            for y in m.years}
    return out


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("carpetas", nargs="+")
    ap.add_argument("--data_folder", required=True)
    ap.add_argument("--n_years", type=int, default=10)
    ap.add_argument("--days_per_year", type=int, choices=[2, 4], default=4)
    ap.add_argument("--consumption_model", choices=["wp1", "wp2"], default="wp1")
    ap.add_argument("--wp2_consumption_json", default=None)
    ap.add_argument("--free_charging", action="store_true")
    ap.add_argument("--free_maintenance", action="store_true")
    ap.add_argument("--pause_scheme", choices=["det", "dch", "det_v2"], default="det")
    ap.add_argument("--autonomous_mode", action="store_true")
    a = ap.parse_args(argv)
    ns = Namespace(data_folder=a.data_folder, model="elmo_data.xlsx", series="time_series.xlsx",
                   consumption_model=a.consumption_model, wp2_consumption_json=a.wp2_consumption_json,
                   n_years=a.n_years, days_per_year=a.days_per_year)
    for carpeta in a.carpetas:
        _s, ms, ts = build_mine(ns)
        om = OptModel(ms, ts, os.path.join(tempfile.gettempdir(), "desglose_costos_ob"), init_solution_folder=carpeta,
                      mccormick_degradation=True, free_charging=a.free_charging, free_maintenance=a.free_maintenance,
                      autonomous_mode=a.autonomous_mode, pause_scheme=a.pause_scheme)
        out = desglose(om)
        destino = os.path.join(carpeta, "costos_modelo.json")
        with open(destino, "w", encoding="utf-8") as f:
            json.dump(out, f, indent=1)
        print(f"escrito {destino}: total {out['total']:,.2f} (suma de terminos {out['total_terminos']:,.2f}); "
              + ", ".join(f"{k} {v:,.0f}" for k, v in out["terminos"].items() if abs(v) > 0.5)
              + "; creditos " + ", ".join(f"{k} {v:,.0f}" for k, v in out["credito_baterias"].items()),
              flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
