"""Arma los datos multianio de Teniente (DET) para SWAP (caso red), espejo de los de carga
on-board, igual que armar_datos_dch_swap.py para DCH.

Uso (desde la raiz del repo, en la rama battery_swapping_multiaño, con el worktree de
carga_ob_multiaño en ../Elmo_ob y sus datos DET ya armados por
data/Resultados_finales_tesis/DET/armar_datos_det.py):
    python data/Tesis_final/DET/armar_datos_det_swap.py

Genera data/Tesis_final/DET/Bateria_482/Costo_fijo/{05C,1C,2C}/RED con elmo_data.xlsx,
time_series.xlsx y electric_routes_within_time.json (WP2).

Lo comun con OB se toma TAL CUAL de los datos DET de OB
(../Elmo_ob/data/Resultados_finales_tesis/DET/Bateria_482/Costo_fijo/<tasa>/P_red):
time_series.xlsx entero (plan DET de 14 anios con el regimen subido a 30.000 t/dia,
NodeAssignment, StationAssignment, Shifts de 3 turnos y MarginalCost de la mina modelo),
extraction_nodes, discharge_nodes, FleetByYear y el WP2. Asi la produccion y sus cotas
son las mismas en las dos ramas.

Lo propio de swap sale de la mina modelo v4 de esta rama
(data/Tesis_final/Mina_modelo_v4/Produccion_base/zona_norte):
- plantilla 05C/RED: LHD (tecnologia Battery_swap, swap_time), Generators/Storage del caso
  red (g_max = h_max = 0) y la estacion (costos de la mina modelo; sus limites son los de
  la estacion swap DET: 4 bahias, 2 baterias y 2 cargadores por bahia, 2.400 kW; se verifica);
- por tasa: hoja chargers (241 / 482 / 964 kW, battery_cost) y BatteryDegradation (gamma
  0,0188 / 0,0273 / 0,0451) de 05C/RED, 1C/RED_GEN_BESS y 2C/RED_GEN_BESS.

Correr con --n_years 14 --days_per_year 2 --consumption_model wp2 --free_charging
(pausas DET reales, sin --free_maintenance; el rack sigue cargando en mantencion).
"""
import os

import openpyxl

RAIZ = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..', '..'))
MM = os.path.join(RAIZ, 'data', 'Tesis_final', 'Mina_modelo_v4', 'Produccion_base', 'zona_norte')
PLANTILLA = os.path.join(MM, '05C', 'RED')
FUENTE_TASA = {'05C': os.path.join(MM, '05C', 'RED'),
               '1C': os.path.join(MM, '1C', 'RED_GEN_BESS'),
               '2C': os.path.join(MM, '2C', 'RED_GEN_BESS')}
OB = os.path.join(os.path.dirname(RAIZ), 'Elmo_ob', 'data', 'Resultados_finales_tesis', 'DET',
                  'Bateria_482', 'Costo_fijo', '{tasa}', 'P_red', '{f}')
SALIDA = os.path.join(RAIZ, 'data', 'Tesis_final', 'DET', 'Bateria_482', 'Costo_fijo')

LIMITES_DET = {'max_bays': 4, 'max_batteries_per_bay': 2, 'max_chargers_per_bay': 2,
               'p_max_ssee': 2400}
P_PEAK_DIST_DET = 3000


def de_ob(tasa, f):
    with open(OB.format(tasa=tasa, f=f), 'rb') as fh:
        return fh.read()


def reescribir(ws, filas, desde):
    """Borra desde la fila `desde` hacia abajo y escribe `filas` ahi."""
    if ws.max_row >= desde:
        ws.delete_rows(desde, ws.max_row - desde + 1)
    for i, fila in enumerate(filas):
        for j, valor in enumerate(fila):
            ws.cell(row=desde + i, column=j + 1, value=valor)


def encabezado(ws):
    return [c.value for c in ws[1]]


def copiar_hoja(ws, ws_ob):
    """Reemplaza ws por el contenido completo de ws_ob (encabezado y unidades incluidos)."""
    reescribir(ws, [[c.value for c in fila] for fila in ws_ob.iter_rows()], 1)


def armar_elmo_data(destino, tasa):
    wb = openpyxl.load_workbook(os.path.join(PLANTILLA, 'elmo_data.xlsx'))
    ob = openpyxl.load_workbook(OB.format(tasa=tasa, f='elmo_data.xlsx'))
    fuente = openpyxl.load_workbook(os.path.join(FUENTE_TASA[tasa], 'elmo_data.xlsx'))

    # LHD: la fila de swap de la plantilla para cada LHD de OB.
    ws = wb['LHD']
    cols = encabezado(ws)
    base = dict(zip(cols, [c.value for c in ws[3]]))
    cols_ob = encabezado(ob['LHD'])
    filas = []
    for fila_ob in ob['LHD'].iter_rows(min_row=3, values_only=True):
        r = dict(zip(cols_ob, fila_ob))
        if not r.get('name'):
            continue
        fila = dict(base)
        fila.update(id=r['id'], name=r['name'], weight=r['weight'], speed=r['speed'])
        filas.append([fila[c] for c in cols])
    reescribir(ws, filas, 3)

    # stations: la de la plantilla swap; sus limites son los de DET.
    est = dict(zip(encabezado(wb['stations']), [c.value for c in wb['stations'][3]]))
    for k, v in LIMITES_DET.items():
        assert est[k] == v, f'stations.{k} = {est[k]}, DET usa {v}'

    # chargers y BatteryDegradation de la tasa.
    ws = wb['chargers']
    cols = encabezado(ws)
    ch = dict(zip(encabezado(fuente['chargers']), [c.value for c in fuente['chargers'][3]]))
    assert ch['p_peak_dist'] == P_PEAK_DIST_DET, ch['p_peak_dist']
    reescribir(ws, [[ch[c] for c in cols]], 3)
    reescribir(wb['BatteryDegradation'], [[c.value for c in fuente['BatteryDegradation'][3]]], 3)

    # Plan y geometria DET, iguales a OB.
    for hoja in ('extraction_nodes', 'discharge_nodes', 'FleetByYear'):
        copiar_hoja(wb[hoja], ob[hoja])

    wb.save(os.path.join(destino, 'elmo_data.xlsx'))
    return len(filas)


def main():
    for tasa in FUENTE_TASA:
        destino = os.path.join(SALIDA, tasa, 'RED')
        os.makedirs(destino, exist_ok=True)
        n = armar_elmo_data(destino, tasa)
        for f in ('time_series.xlsx', 'electric_routes_within_time.json'):
            with open(os.path.join(destino, f), 'wb') as out:
                out.write(de_ob(tasa, f))
        print('listo', os.path.relpath(destino, RAIZ), f'({n} LHD)')


if __name__ == '__main__':
    main()
