#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Caso DCH battery as a service (BAAS) contra swap propio y on-board, por tasa.

La corrida BAAS (recortar_holgada.py --baas 1,1, datos <tasa>/RED_BAAS) solo optimiza
la operacion con el diseño BAAS fijo: 1 bateria en estacion y 1 cargador por LHD activo,
cargadores y baterias sin costo (los cubre la cuota) y sin degradacion. Aca:

  1. el costo de la corrida pasa por los MISMOS dos ajustes que swap propio y OB
     (energia real de cada swap y LP de red y punta; procesar() de
     resultados_finales_dch.py);
  2. se le suma la cuota COMPLETA en valor presente (47.000 USD/mes por LHD activo, tal
     como la informa el proveedor: cubre las 2 baterias del LHD, la de a bordo y la de
     estacion, y su cargador):
       VP cuota = 12 * cuota * sum_y n_activos[y] / (1 + r)^y    (pago anual, como el modelo)
  3. para comparar, a swap propio y a OB se les suma la compra de la bateria a bordo, que
     el modelo supone incluida en el precio del LHD: 1 por LHD al activarse por primera vez
     (maximo acumulado de LHD activos; los que se retiran no la devuelven), al precio de
     la bateria (299.000). Su reemplazo por degradacion ya esta en el costo de los casos
     propios; en BAAS lo cubre la cuota. Es el mismo monto en swap y OB, asi que swap
     contra OB no cambia;
  4. cuota de equilibrio: la que iguala el total BAAS al de swap propio (y al de OB),
     los dos con la bateria a bordo.

Variantes con supuestos del informe JRI (4600027116-02000-INFMI-00053), en todos los
casos por igual:
  A. recargos sobre el CAPEX (no sobre la energia ni la cuota, que son OPEX):
     indirectos, costo del dueño y contingencia en cascada. Sin BAAS 21,9 % + 6,2 % +
     27,6 % (x1,652, tabla 7-16: 115,77 -> 191,24 M); con BAAS 22,4 % + 6,5 % + 29,6 %
     (x1,690, tabla 7-17: 90,83 -> 153,54 M). CAPEX = estaciones, naves, cargadores,
     baterias (pool y a bordo), subestacion y reemplazos.
  B. A + reacondicionamiento JRI en vez del reemplazo por degradacion del modelo: cada
     bateria cada 4 años desde su compra o su ultimo reacondicionamiento, al 80 % del
     precio nuevo, solo las que se siguen usando ese año (las sobrantes se retiran
     primero entre las que vencen). Se usan: swap, el pool de cada estacion hasta sus LHD
     activos (el stock del modelo no baja al cerrar) mas 1 a bordo por LHD activo; OB, 1
     por LHD activo. En BAAS lo cubre la cuota.

Escribe cost_comparisons/resultados_finales_dch/baas/resumen_baas_dch.xlsx. Las tasas
sin corrida BAAS terminada (sin consumer.log o parameters.json) se saltan.

    python cost_comparisons/resultados_baas_dch.py [--tasas 05C,1C,2C]
"""
import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import matplotlib                                           # noqa: E402
import matplotlib.colors                                    # noqa: E402
import matplotlib.pyplot as plt                             # noqa: E402
import numpy as np                                          # noqa: E402
import pandas as pd                                         # noqa: E402

import resultados_finales_dch as rfd                        # noqa: E402

TASAS = ("05C", "1C", "2C")
DATOS = rfd.REPO_ROOT / "data/Tesis_final/DCH/Bateria_482/Costo_fijo"
OUT = rfd.OUT / "baas"
NOMBRE_TASA = {"05C": "0,5C", "1C": "1C", "2C": "2C"}
TOTAL = rfd.ETIQUETAS["total_cost"]
PROPIOS = {t: dict(c) for t, c in rfd.FINALES.items()}       # antes de que procesar_baas los pise

# Informe JRI: costos directos y CAPEX total (tablas 7-16 sin BAAS y 7-17 con BAAS)
RECARGO = {"sin": 191_239_870 / 115_769_898, "con": 153_536_033 / 90_833_498}
CAPEX = ("cost_stations", "cost_bays", "cost_chargers", "cost_batteries", "substation_cost",
         "gen_inv_cost", "bess_inv_cost", "battery_replace_cost")
VIDA_JRI, REACOND_JRI = 4, 0.80          # años entre reacondicionamientos y fraccion del precio nuevo


def hoja_baas(tasa):
    """Hoja BAAS de elmo_data.xlsx (la primera fila es de unidades)."""
    d = pd.read_excel(DATOS / tasa / "RED_BAAS" / "elmo_data.xlsx", sheet_name="BAAS")
    f = d.iloc[-1]
    return {c: float(f[c]) for c in d.columns if c != "id"}


def cuota_y_bordo(b, params):
    """VP de la cuota completa y de la compra de las baterias a bordo."""
    if abs(float(params["c_bat_replace"]) - b["precio_bateria_ref"]) > 1e-6:
        raise SystemExit("precio de bateria de la hoja BAAS ({:,.0f}) distinto del del modelo ({:,.0f})"
                         .format(b["precio_bateria_ref"], float(params["c_bat_replace"])))
    r = float(params["discount_rate"])
    n = {int(y): float(v) for y, v in params["n_active_slhd"]["_1"].items()}
    lhd_desc = sum(v / (1 + r) ** y for y, v in n.items())
    bordo, maximo, compras = 0.0, 0.0, {}
    for y in sorted(n):
        nuevos = max(0.0, n[y] - maximo)
        maximo = max(maximo, n[y])
        if nuevos:
            compras[y] = nuevos * b["baterias_a_bordo_por_lhd"]
        bordo += nuevos * b["baterias_a_bordo_por_lhd"] * b["precio_bateria_ref"] / (1 + r) ** y
    return {"cuota [USD/mes/LHD]": b["cuota_usd_mes"], "LHD-año activos": sum(n.values()),
            "LHD-año descontados": lhd_desc, "VP cuota": 12 * b["cuota_usd_mes"] * lhd_desc,
            "Baterías a bordo compradas": sum(compras.values()),
            "Compras a bordo por año": ", ".join("{}: {:g}".format(y, v) for y, v in compras.items()),
            "VP baterías a bordo": bordo}


def referencias():
    """Costos por item de swap propio ajustado y OB comparable de resumen_swap_vs_ob_dch.xlsx."""
    d = pd.read_excel(rfd.OUT / "resumen_swap_vs_ob_dch.xlsx", sheet_name="Costos")
    return {(f["Tasa"], f["Variante"]): {k: float(f[e]) for k, e in rfd.ETIQUETAS.items() if e in d.columns}
            for _, f in d.iterrows()}


def activos_por_estacion(tasa):
    """{estacion: {año: LHD activos}} (StationAssignment y NodeAssignment, como recortar_holgada)."""
    ts = DATOS / tasa / "RED" / "time_series.xlsx"
    sa, na = pd.read_excel(ts, "StationAssignment"), pd.read_excel(ts, "NodeAssignment")
    cols = [c for c in na.columns if str(c).isdigit()]
    act = na.groupby("elhd_name")[cols].max()
    out = {}
    for _, f in sa.iterrows():
        for c in cols:
            d = out.setdefault(f["station_name"], {})
            d[int(c)] = d.get(int(c), 0) + int(act.loc[f["elh_name"], c])
    return out


def reacondicionar(compras, uso, years):
    """Reacondicionamientos JRI por año: cada bateria a los VIDA_JRI años de su compra o
    de su ultimo reacondicionamiento, si se sigue usando; las que sobran ese año se
    retiran, primero las que vencen y despues las mas viejas."""
    lotes, out = [], {}                        # lotes: [año de compra o reacondicionamiento, n]
    for y in years:
        if compras.get(y):
            lotes.append([y, float(compras[y])])
        exceso = sum(n for _, n in lotes) - uso.get(y, 0.0)
        for lote in sorted(lotes, key=lambda l: (y - l[0] < VIDA_JRI, l[0])):
            if exceso <= 1e-9:
                break
            q = min(lote[1], exceso)
            lote[1] -= q
            exceso -= q
        lotes = [l for l in lotes if l[1] > 1e-9]
        n = 0.0
        for lote in lotes:
            if y - lote[0] >= VIDA_JRI:
                n += lote[1]
                lote[0] = y
        if n:
            out[y] = n
    return out


def compras_a_bordo(params):
    """{año: baterias a bordo nuevas} (maximo acumulado de LHD activos) y {año: activos}."""
    n = {int(y): float(v) for y, v in params["n_active_slhd"]["_1"].items()}
    compras, maximo = {}, 0.0
    for y in sorted(n):
        if n[y] > maximo:
            compras[y] = n[y] - maximo
            maximo = n[y]
    return compras, n


def compra_diseno(sol, params, precio_cargador, precio_bateria):
    """VP de comprar los cargadores y las baterias de estacion de una solucion (el diseño
    BAAS, que en su corrida cuestan 0), al precio del caso propio y con el descuento del
    modelo (pago al año de compra)."""
    r = float(params["discount_rate"])
    out = {"cargadores": 0.0, "baterias": 0.0, "n_cargadores": 0.0, "n_baterias": 0.0}
    for archivo, clave, precio in (("Delta_N_chargers.json", "cargadores", precio_cargador),
                                   ("Delta_N_batteries.json", "baterias", precio_bateria)):
        d = rfd.leer_json(sol, archivo)
        for k in rfd.ESTACIONES:
            for y, v in rfd.por_anio(d, "k", k, "y").items():
                out[clave] += precio * v / (1 + r) ** y
                out["n_" + clave] += v
    return out


def degradacion_posterior(sol, params_propio):
    """Degradacion del modelo aplicada despues a una operacion corrida sin ella (la BAAS,
    gamma_coef = 0), con el gamma de la tasa (el del caso propio). Las mismas ecuaciones
    del modelo (functions.py: n_ciclos_link, n_total_def, d_y_fade, b_y_link):
        ciclos por bateria = EnergyConsumed[y] * scaling_factor_op_cost / b[y] / flota[y]
        D[y] = b[y] - gamma_coef * ciclos;   b[y+1] = D[y]
    y reemplazo de TODA la flota (Z_repl = n_battery_fleet) al inicio del año en que D
    bajaria de B_L, a c_bat_replace (el modelo reemplaza recien cuando hace falta: mas
    tarde es mas barato). Reproduce el D.json de los propios 0,5C, 1C y 2C con error
    < 0,2 kWh (2C tambien reemplaza en el año 7). -> (VP reemplazos, años, capacidad
    al final del año 11, capacidad minima)."""
    pp = params_propio
    gamma, esc = float(pp["gamma_coef"]), float(pp["scaling_factor_op_cost"])
    bmax, piso = float(pp["b_max_pool"]), float(pp["B_L"])
    precio, r = float(pp["c_bat_replace"]), float(pp["discount_rate"])
    E = {int(k): float(v) for k, v in rfd.leer_json(sol, "EnergyConsumed.json")["_1"].items()}
    flota = rfd.por_anio(rfd.leer_json(sol, "n_battery_fleet.json"), "y")
    b, vp, anios, cap = bmax, 0.0, [], []
    for y in sorted(E):
        f = flota.get(y, 0.0)
        if f > 0 and b - gamma * E[y] * esc / b / f < piso - 1e-9:
            b = bmax
            vp += precio * f / (1 + r) ** y
            anios.append(y)
        if f > 0:
            b -= gamma * E[y] * esc / b / f
        cap.append(b)
    return vp, anios, cap[-1], min(cap)


def reacond_propio(tasa, sol, params, precio):
    """VP y detalle del reacondicionamiento JRI: las baterias a bordo (1 por LHD activo)
    y, si se da la solucion de swap, su pool de estacion."""
    years = sorted(int(y) for y in params["years"])
    r = float(params["discount_rate"])
    compras, uso = compras_a_bordo(params)
    if sol is not None:
        act = activos_por_estacion(tasa)
        dn, stock = rfd.leer_json(sol, "Delta_N_batteries.json"), rfd.leer_json(sol, "N_batteries.json")
        compras, uso = dict(compras), dict(uso)
        for k in rfd.ESTACIONES:
            for y, v in rfd.por_anio(dn, "k", k, "y").items():
                compras[y] = compras.get(y, 0.0) + v
            # el stock del modelo no baja al cerrar: en uso, a lo mas 1 por LHD activo
            for y, v in rfd.por_anio(stock, "k", k, "y").items():
                uso[y] = uso.get(y, 0.0) + min(v, act.get(k, {}).get(y, 0))
    re = reacondicionar(compras, uso, years)
    vp = sum(n * REACOND_JRI * precio / (1 + r) ** y for y, n in re.items())
    return vp, ", ".join("{}: {:g}".format(y, n) for y, n in re.items())


def _usd(v):
    return "{:,.0f}".format(v).replace(",", ".")


def figura_baas(barras, fila, c, tasa, out_png):
    """Costo total del horizonte de swap propio, swap propio con la infraestructura BAAS y
    BAAS, con el formato de costo_total_dch.png (figura_total de resultados_finales_dch.py):
    tramos de STACK_ORDER, cada item en % de su barra, total arriba. Se agregan la bateria
    a bordo (mismo azul del pool, achurada) y la cuota (morado), mas los dos pasos entre
    barras y la cuota de equilibrio."""
    orden = [(cl, col, et, None) for cl, col, et in rfd.STACK_ORDER]
    orden.insert(3, (("onboard_battery_cost",), "#5B9BD5", "Baterías a bordo (12 LHD)", "///"))
    orden.append((("baas_fee",), "#7030A0", "Cuota BAAS Sandvik", None))
    xs = np.arange(len(barras)) * 1.7
    tot = np.array([b[1]["total_cost"] for b in barras]) / 1000.0
    ymax = tot.max() * 1.10
    fig, ax = plt.subplots(figsize=(11, 6.4))
    bottom, segmentos = np.zeros(len(barras)), []
    for claves, color, etiqueta, achurado in orden:
        vals = np.array([sum(b[1].get(k, 0.0) for k in claves) for b in barras]) / 1000.0
        if not np.any(vals > 0):
            continue
        ax.bar(xs, vals, 0.9, bottom=bottom, color=color, label=etiqueta, edgecolor="black",
               linewidth=0.5, hatch=achurado)
        segmentos += [(x, b0, v, color, t, achurado) for x, b0, v, t in zip(xs, bottom, vals, tot) if v > 0]
        bottom += vals
    for x, b0, v, color, t, achurado in segmentos:       # cada item en % de su barra
        if v >= 0.03 * ymax:
            r_, g_, b_ = matplotlib.colors.to_rgb(color)
            tinta = "white" if 0.2126 * r_ + 0.7152 * g_ + 0.0722 * b_ < 0.5 and not achurado else "#222222"
            ax.text(x, b0 + v / 2, "{:.1f} %".format(100 * v / t).replace(".", ","), ha="center",
                    va="center", fontsize=8, color=tinta, zorder=5,     # sobre el achurado, fondo claro
                    bbox=dict(boxstyle="round,pad=0.25", fc="white", ec="none", alpha=0.9) if achurado else None)
    for x, t in zip(xs, tot):
        ax.text(x, t + 0.01 * ymax, rfd.miles(t), ha="center", va="bottom", fontsize=10, fontweight="bold")
    # Los dos pasos: flecha en el borde izquierdo de la barra siguiente, texto sobre la anterior
    pasos = ["dimensionar por LHD\n(1 cargador y 1 batería de\nestación por LHD, sin compartir)",
             "arrendar el mismo equipo\nen vez de comprarlo"]
    for i, texto in enumerate(pasos):
        xa = xs[i + 1] - 0.58
        ax.annotate("", xy=(xa, tot[i + 1]), xytext=(xa, tot[i]),
                    arrowprops=dict(arrowstyle="->", color="#333333", lw=1.2))
        ax.plot([xs[i] + 0.45, xa], [tot[i], tot[i]], ls="--", lw=0.8, color="#333333")
        ax.text(xs[i] + 0.1, (tot[i] + tot[i + 1]) / 2 + (0.06 * ymax if i == 0 else 0),
                "+{} kUSD\n{}".format(rfd.miles(tot[i + 1] - tot[i]), texto),
                ha="center", va="center", fontsize=9, color="#222222")
    eq1 = fila["Cuota equilibrio vs swap propio [base] USD/mes/LHD"]
    eq2 = fila["Cuota equilibrio vs swap diseño JRI [base] USD/mes/LHD"]
    cuota = c["cuota [USD/mes/LHD]"]
    ax.text(0.02, 0.97, "Cuota de equilibrio (USD/mes por LHD activo)\n"
            "  vs swap propio: {} ({:.0f} % de {})\n"
            "  vs la misma infraestructura comprada: {} ({:.0f} % de {})".format(
                _usd(eq1), 100 * eq1 / cuota, _usd(cuota), _usd(eq2), 100 * eq2 / cuota, _usd(cuota)),
            transform=ax.transAxes, ha="left", va="top", fontsize=9.5,
            bbox=dict(boxstyle="round,pad=0.4", fc="white", ec="#999999"))
    ax.set_xticks(xs)
    ax.set_xticklabels([b[0] for b in barras], fontsize=10)
    ax.set_xlim(xs[0] - 0.8, xs[-1] + 0.8)
    ax.set_ylim(0, ymax)
    ax.set_ylabel("Costo total [kUSD, VP 11 años]")
    ax.set_title("DCH {}: battery swapping propio vs BAAS (cuota Sandvik), solo red".format(tasa))
    ax.grid(axis="y", alpha=0.3)
    ax.set_axisbelow(True)
    h, l = ax.get_legend_handles_labels()
    ax.legend(h[::-1], l[::-1], loc="center left", bbox_to_anchor=(1.01, 0.5), fontsize=9)
    fig.text(0.01, -0.02, "Las tres barras con la misma flota (89 LHD-año), la batería a bordo de los 12 LHD, "
             "la degradación del modelo (sin reemplazos) y el ajuste de energía real y red.\nEn BAAS, "
             "cargadores y baterías son solo el espacio en la estación: los equipos y su reemplazo van "
             "en la cuota (47.000 USD/mes por LHD activo).", ha="left", va="top", fontsize=8, color="#444444")
    fig.savefig(out_png, dpi=150, bbox_inches="tight")
    plt.close(fig)
    print("listo:", out_png)


def procesar_baas(tasa):
    carpeta = rfd.SW + "/{}/RED_BAAS/baas".format(tasa)
    raiz = rfd.REPO_ROOT / carpeta
    if not ((raiz / "consumer.log").exists() and (raiz / "solucion" / "parameters.json").exists()):
        print("[{}] BAAS sin consumer.log o parameters.json, se salta".format(tasa), flush=True)
        return None
    rfd.FINALES[tasa] = {"titulo": "DCH {} BAAS, solo red".format(NOMBRE_TASA[tasa]),
                         "swap": {"dir": carpeta, "lbs": []}, "ob": None}
    return rfd.procesar(tasa)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tasas", default=",".join(TASAS))
    a = ap.parse_args()
    ref = referencias()
    filas, costos = [], []
    for tasa in a.tasas.split(","):
        r = procesar_baas(tasa)
        if r is None:
            continue
        b = hoja_baas(tasa)
        c = cuota_y_bordo(b, r["params"])
        baas = r["costos"]["Swap ajustado"]
        capex_baas = sum(baas.get(k, 0.0) for k in CAPEX)
        sin_cuota = {"base": baas["total_cost"],
                     "A recargos": baas["total_cost"] + (RECARGO["con"] - 1) * capex_baas}
        sin_cuota["B recargos y reacond."] = sin_cuota["A recargos"]       # la cuota cubre el reacond.
        fila = {"Tasa": NOMBRE_TASA[tasa], "BAAS modelo sin cuota": r["costos"]["Swap modelo"]["total_cost"],
                "BAAS ajustado sin cuota": baas["total_cost"], "CAPEX BAAS": capex_baas, **c}
        for v, s in sin_cuota.items():
            fila["BAAS total [{}]".format(v)] = s + c["VP cuota"]
        # Swap con la infraestructura de JRI: el diseño y la operacion de la corrida BAAS
        # (1 cargador y 1 bateria de estacion por LHD activo), pero comprado a los precios
        # del caso propio de la tasa. La corrida BAAS no tiene degradacion: los reemplazos
        # salen de aplicarle despues la del modelo a sus ciclos (degradacion_posterior).
        sol_b = rfd.REPO_ROOT / rfd.SW / tasa / "RED_BAAS" / "baas" / "solucion"
        p_own = json.loads((rfd.REPO_ROOT / PROPIOS[tasa]["swap"]["dir"] / "solucion" / "parameters.json")
                           .read_text(encoding="utf-8"))
        cd = compra_diseno(sol_b, r["params"], float(p_own["charger_cost"]), float(p_own["battery_cost"]))
        compra = cd["cargadores"] + cd["baterias"]
        rep, anios_rep, cap_fin, cap_min = degradacion_posterior(sol_b, p_own)
        diseno = {k: v for k, v in baas.items()}
        diseno["cost_chargers"] += cd["cargadores"]
        diseno["cost_batteries"] += cd["baterias"]
        diseno["battery_replace_cost"] = diseno.get("battery_replace_cost", 0.0) + rep
        diseno["total_cost"] += compra + rep
        fila["Diseño JRI: cargadores y baterias de estacion"] = "{:g} y {:g}".format(cd["n_cargadores"], cd["n_baterias"])
        fila["Diseño JRI: VP compra de equipos"] = compra
        fila["Diseño JRI: capacidad fin año 11 [kWh] (degradacion del modelo)"] = cap_fin
        fila["Diseño JRI: capacidad minima [kWh]"] = cap_min
        fila["Diseño JRI: años de reemplazo"] = ", ".join(str(y) for y in anios_rep) or "-"
        fila["Diseño JRI: VP reemplazos"] = rep
        casos = [("swap propio", ref.get((tasa, "Swap ajustado")), rfd.REPO_ROOT / PROPIOS[tasa]["swap"]["dir"] / "solucion"),
                 ("swap diseño JRI", diseno, sol_b),
                 ("OB", ref.get((tasa, "OB comparable")), None)]
        for nombre, p, sol in casos:
            if p is None:
                continue
            bordo = c["VP baterías a bordo"]
            capex = sum(p.get(k, 0.0) for k in CAPEX) + bordo
            vp_re, detalle = reacond_propio(tasa, sol, r["params"], b["precio_bateria_ref"])
            tot = {"base": p["total_cost"] + bordo,
                   "A recargos": p["total_cost"] + bordo + (RECARGO["sin"] - 1) * capex}
            tot["B recargos y reacond."] = tot["A recargos"] + RECARGO["sin"] * (vp_re - p["battery_replace_cost"])
            fila["{}: sin bateria a bordo".format(nombre)] = p["total_cost"]
            fila["{}: CAPEX con bateria a bordo".format(nombre)] = capex
            fila["{}: reemplazo del modelo".format(nombre)] = p["battery_replace_cost"]
            fila["{}: reacondicionamientos JRI (año: n)".format(nombre)] = detalle
            fila["{}: VP reacondicionamiento JRI".format(nombre)] = vp_re
            for v in tot:
                fila["{} total [{}]".format(nombre, v)] = tot[v]
                fila["BAAS / {} [{}]".format(nombre, v)] = (sin_cuota[v] + c["VP cuota"]) / tot[v]
                fila["Cuota equilibrio vs {} [{}] USD/mes/LHD".format(nombre, v)] = (
                    (tot[v] - sin_cuota[v]) / (12 * c["LHD-año descontados"]))
        filas.append(fila)
        bordo = c["VP baterías a bordo"]
        p_sw = ref[(tasa, "Swap ajustado")]
        barras = [("Swap propio\n(solución del modelo)",
                   {**p_sw, "onboard_battery_cost": bordo, "total_cost": p_sw["total_cost"] + bordo}),
                  ("Swap propio con la\ninfraestructura BAAS",
                   {**diseno, "onboard_battery_cost": bordo, "total_cost": diseno["total_cost"] + bordo}),
                  ("BAAS\n(cuota Sandvik)",
                   {**baas, "baas_fee": c["VP cuota"], "total_cost": baas["total_cost"] + c["VP cuota"]})]
        OUT.mkdir(parents=True, exist_ok=True)
        figura_baas(barras, fila, c, NOMBRE_TASA[tasa], OUT / "baas_vs_swap_{}.png".format(tasa))
        for var in ("Swap modelo", "Swap ajustado"):
            costos.append({"Tasa": NOMBRE_TASA[tasa], "Variante": var.replace("Swap", "BAAS"),
                           **{rfd.ETIQUETAS[k]: v for k, v in r["costos"][var].items() if k in rfd.ETIQUETAS}})
        costos.append({"Tasa": NOMBRE_TASA[tasa], "Variante": "Cuota completa (VP)", TOTAL: c["VP cuota"]})

    if not filas:
        print("no hay corridas BAAS terminadas")
        return 1
    OUT.mkdir(parents=True, exist_ok=True)
    res = pd.DataFrame(filas)
    with pd.ExcelWriter(OUT / "resumen_baas_dch.xlsx") as w:
        res.set_index("Tasa").T.to_excel(w, sheet_name="Resumen")
        pd.DataFrame(costos).to_excel(w, sheet_name="Costos BAAS", index=False)
    pd.set_option("display.width", 200)
    pd.set_option("display.float_format", lambda v: "{:,.3f}".format(v) if abs(v) < 10 else "{:,.0f}".format(v))
    print(res.set_index("Tasa").T.to_string())
    print("listo:", OUT / "resumen_baas_dch.xlsx")
    return 0


if __name__ == "__main__":
    sys.exit(main())
