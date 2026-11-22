"""Arma los datos multianio de Teniente (DET, carga on board, caso red) sobre la plantilla
de la mina modelo v4, igual que armar_datos_dch.py para DCH.

Uso (desde la raiz del repo):
    python data/Resultados_finales_tesis/DET/armar_datos_det.py

Genera data/Resultados_finales_tesis/DET/Bateria_482/Costo_fijo/{05C,1C,2C}/P_red
con elmo_data.xlsx, time_series.xlsx y electric_routes_within_time.json (WP2).

Fuentes:
- Plantilla: Mina_modelo_v4/Produccion_base/zona_norte/05C/P_red (caso red:
  Generators con g_max = 0 y Storage con h_max = 0; costos unitarios, limites de la
  estacion y tasa de descuento 8 %).
- Precio de la energia: el de Teniente (MarginalCost Profile_fixed de DET, 0,0876 USD/kWh
  plano), no el 0,1 USD/kWh de la mina modelo (decision de la usuaria, 2026-11-18).
- Por tasa de carga (0,5C / 1C / 2C): hoja chargers y BatteryDegradation de la
  mina modelo v4 zona_norte/{05C,1C,2C}/P_red_gen_bat (cargador de 241 / 482 /
  964 kW a 1.000 USD/kW, gamma 0,0188 / 0,0273 / 0,0451).
- Plan DET de 14 anios, 8 LHD y 1 estacion (rama carga_ob_multiaño,
  data/DET/241kW_2dias): ExtractionGoal, NodeAssignment, StationAssignment y Shifts de
  su time_series.xlsx; extraction_nodes (435 puntos), discharge_nodes y FleetByYear de
  su elmo_data.xlsx; y el WP2 (electric_routes_within_time.json, el mismo que el de
  swap). Los LHD son los de la plantilla (mismo LH518B).
- Meta: decision de la usuaria (2026-11-18), el regimen sube a META_REGIMEN t/dia y
  todos los anios se escalan con el mismo factor (META_REGIMEN / meta del anio
  ANIO_REGIMEN). El reparto entre puntos queda igual.
- Limites fisicos: los de la plantilla, que son los de DET (4 bahias, 1 cargador por
  bahia, p_max_ssee 2.400 kW, p_peak_dist 3.000 kW); se verifica.

Correr con --n_years 14 --days_per_year 2 --consumption_model wp2 --free_charging
(pausas DET reales: sin --free_maintenance).
"""
import io
import os
import shutil
import subprocess

import openpyxl
import pandas as pd

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..'))
MM = os.path.join(RAIZ, 'data', 'Resultados_finales_tesis', 'Mina_modelo_v4',
                  'Produccion_base', 'zona_norte')
PLANTILLA = os.path.join(MM, '05C', 'P_red')
DET = 'carga_ob_multiaño:data/DET/241kW_2dias/{f}'
SALIDA = os.path.join(RAIZ, 'data', 'Resultados_finales_tesis', 'DET', 'Bateria_482',
                      'Costo_fijo')

N_ANIOS = 14
TASAS = ['05C', '1C', '2C']
META_REGIMEN = 30000.0      # t/dia en regimen (anios 7-10 del plan)
ANIO_REGIMEN = 7
LIMITES_DET = {'max_bays': 4, 'max_chargers_per_bay': 1, 'p_max_ssee': 2400}
P_PEAK_DIST_DET = 3000


def de_det(f):
    return subprocess.run(['git', 'show', DET.format(f=f)], cwd=RAIZ, check=True,
                          capture_output=True).stdout


def reescribir(ws, filas, desde):
    """Borra desde la fila `desde` hacia abajo y escribe `filas` ahi."""
    if ws.max_row >= desde:
        ws.delete_rows(desde, ws.max_row - desde + 1)
    for i, fila in enumerate(filas):
        for j, valor in enumerate(fila):
            ws.cell(row=desde + i, column=j + 1, value=valor)


def encabezado(ws):
    return [c.value for c in ws[1]]


def copiar_hoja(ws, ws_det):
    """Reemplaza ws por el contenido completo de ws_det (encabezado y unidades incluidos)."""
    reescribir(ws, [[c.value for c in fila] for fila in ws_det.iter_rows()], 1)


def armar_elmo_data(destino, tasa, det):
    wb = openpyxl.load_workbook(os.path.join(PLANTILLA, 'elmo_data.xlsx'))
    fuente_tasa = openpyxl.load_workbook(os.path.join(MM, tasa, 'P_red_gen_bat', 'elmo_data.xlsx'))

    # LHD: un equipo por cada LHD de DET, con la fila de la plantilla.
    ws = wb['LHD']
    cols = encabezado(ws)
    base = [c.value for c in ws[3]]
    nombres = [r[1] for r in det['LHD'].iter_rows(min_row=3, values_only=True) if r[1]]
    filas = []
    for i, nombre in enumerate(nombres, 1):
        fila = dict(zip(cols, base))
        fila.update(id=i, name=nombre)
        filas.append([fila[c] for c in cols])
    reescribir(ws, filas, 3)

    # stations: la de la plantilla (costos de la mina modelo); sus limites son los de DET.
    est = dict(zip(encabezado(wb['stations']), [c.value for c in wb['stations'][3]]))
    for k, v in LIMITES_DET.items():
        assert est[k] == v, f'stations.{k} = {est[k]}, DET usa {v}'

    # chargers y BatteryDegradation de la tasa (mina modelo).
    ws = wb['chargers']
    cols = encabezado(ws)
    ch = dict(zip(encabezado(fuente_tasa['chargers']), [c.value for c in fuente_tasa['chargers'][3]]))
    assert ch['p_peak_dist'] == P_PEAK_DIST_DET, ch['p_peak_dist']
    reescribir(ws, [[ch[c] for c in cols]], 3)
    reescribir(wb['BatteryDegradation'], [[c.value for c in fuente_tasa['BatteryDegradation'][3]]], 3)

    # Geometria y flota de DET.
    for hoja in ('extraction_nodes', 'discharge_nodes', 'FleetByYear'):
        copiar_hoja(wb[hoja], det[hoja])

    wb.save(os.path.join(destino, 'elmo_data.xlsx'))
    return len(nombres)


def armar_time_series(destino):
    wb = openpyxl.load_workbook(os.path.join(PLANTILLA, 'time_series.xlsx'))
    ts = io.BytesIO(de_det('time_series.xlsx'))
    anios = list(range(1, N_ANIOS + 1))

    sh = pd.read_excel(ts, 'Shifts').dropna(subset=['name'])
    cols = encabezado(wb['Shifts'])
    reescribir(wb['Shifts'], [cols] + [[None if pd.isna(r[c]) else r[c] for c in cols]
                                       for _, r in sh.iterrows()], 1)

    na = pd.read_excel(ts, 'NodeAssignment').dropna(subset=['elhd_name'])
    na[anios] = na[anios].fillna(0)
    reescribir(wb['NodeAssignment'],
               [['id', 'elhd_name', 'ex_node_name'] + anios]
               + [[i, r['elhd_name'], r['ex_node_name']] + [int(r[y]) for y in anios]
                  for i, (_, r) in enumerate(na.iterrows(), 1)], 1)

    sa = pd.read_excel(ts, 'StationAssignment').dropna(subset=['elh_name'])
    reescribir(wb['StationAssignment'],
               [['id', 'elh_name', 'station_name']]
               + [[i, r['elh_name'], r['station_name']] for i, (_, r) in enumerate(sa.iterrows(), 1)], 1)

    # Precio de la energia de Teniente (decision de la usuaria, 2026-11-18): los 8.760 valores
    # horarios del perfil Profile_fixed de DET (0,0876 USD/kWh plano) en la fila de la plantilla
    # (0,1 USD/kWh de la mina modelo). El modelo busca el perfil por su nombre.
    ws = wb['MarginalCost']
    cab = encabezado(ws)
    fila = next(r for r in range(2, ws.max_row + 1) if ws.cell(r, cab.index('name') + 1).value == 'Profile_fixed')
    precio = pd.read_excel(ts, 'MarginalCost').set_index('name').loc['Profile_fixed']
    for c, h in enumerate(cab, 1):
        if isinstance(h, (int, float)) and not isinstance(h, bool):
            ws.cell(fila, c).value = float(precio[h])

    eg = pd.read_excel(ts, 'ExtractionGoal').dropna(subset=['name'])
    eg[anios] = eg[anios].apply(pd.to_numeric, errors='coerce').fillna(0.0)
    factor = META_REGIMEN / float(eg[ANIO_REGIMEN].sum())
    reescribir(wb['ExtractionGoal'],
               [['id', 'name'] + anios]
               + [[i, r['name']] + [float(r[y]) * factor for y in anios]
                  for i, (_, r) in enumerate(eg.iterrows(), 1)], 1)

    wb.save(os.path.join(destino, 'time_series.xlsx'))
    return factor, [float(eg[y].sum()) * factor for y in anios]


def main():
    det = openpyxl.load_workbook(io.BytesIO(de_det('elmo_data.xlsx')))
    rutas = de_det('electric_routes_within_time.json')
    for tasa in TASAS:
        destino = os.path.join(SALIDA, tasa, 'P_red')
        os.makedirs(destino, exist_ok=True)
        n_lhd = armar_elmo_data(destino, tasa, det)
        factor, metas = armar_time_series(destino)
        with open(os.path.join(destino, 'electric_routes_within_time.json'), 'wb') as out:
            out.write(rutas)
        print('listo', os.path.relpath(destino, RAIZ), f'({n_lhd} LHD, factor de meta {factor:.5f})')
    print('meta t/dia por anio:', ', '.join(f'{m:,.0f}' for m in metas))


if __name__ == '__main__':
    main()
