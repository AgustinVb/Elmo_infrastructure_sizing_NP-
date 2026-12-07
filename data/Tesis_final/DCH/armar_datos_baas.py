"""Datos del caso BAAS (battery as a service) de DCH swap.

Copia Bateria_482/Costo_fijo/<tasa>/RED en RED_BAAS y cambia solo lo que pasa a
pagar el proveedor (informe JRI 4600027116-02000-INFMI-00053, seccion 7.2):

  chargers.charger_cost = 0         la cuota cubre los cargadores
  chargers.battery_cost = 0         la cuota cubre las baterias
  BatteryDegradation.gamma_coef = 0 la degradacion la gestiona el proveedor: la
                                    capacidad queda en b_max y no hay reemplazos
  hoja BAAS (nueva)                 parametros de la cuota, para el postproceso

La mina sigue pagando apertura, bahias, espacios de bateria y de cargador,
subestacion, energia y potencia. El descuento (discount_rate, en la hoja
BatteryDegradation) no cambia.

Criterio de la usuaria (2026-11-12): por LHD, 2 baterias (1 a bordo + 1 en la
estacion) y 1 cargador. La cuota no entra al modelo (depende solo de los LHD
activos del plan): se suma en el postproceso. Para comparar con los casos
propios, que no cobran la bateria a bordo, se descuenta su parte de la cuota.

    python data/Tesis_final/DCH/armar_datos_baas.py
"""
import os
import shutil
import sys

from openpyxl import load_workbook

BASE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "Bateria_482", "Costo_fijo")
TASAS = ("05C", "1C", "2C")

CAMBIOS = {
    "chargers": {"charger_cost": 0, "battery_cost": 0},
    "BatteryDegradation": {"gamma_coef": 0},
}

# (columna, unidad, valor)
BAAS = [
    ("id", "int", 1),
    ("cuota_usd_mes", "USD/mes por LHD activo", 47000),
    ("baterias_estacion_por_lhd", "int", 1),
    ("baterias_a_bordo_por_lhd", "int", 1),
    ("cargadores_por_lhd", "int", 1),
    ("precio_bateria_ref", "USD", 299000),
    ("precio_sistema_carga_ref", "USD", 370000),
]


def poner(ws, columna, valor):
    """Fila 1 encabezados, fila 2 unidades, fila 3 el dato (id 1)."""
    for celda in ws[1]:
        if celda.value == columna:
            ws.cell(row=3, column=celda.column, value=valor)
            return
    raise SystemExit(f"{ws.title}: no esta la columna {columna}")


def main():
    for tasa in TASAS:
        src = os.path.join(BASE, tasa, "RED")
        dst = os.path.join(BASE, tasa, "RED_BAAS")
        if os.path.exists(dst):
            raise SystemExit(f"ya existe {dst}; borrarla a mano para rehacerla")
        shutil.copytree(src, dst)
        ruta = os.path.join(dst, "elmo_data.xlsx")
        wb = load_workbook(ruta)
        for hoja, cols in CAMBIOS.items():
            for c, v in cols.items():
                poner(wb[hoja], c, v)
        ws = wb.create_sheet("BAAS")
        for j, (c, u, v) in enumerate(BAAS, start=1):
            ws.cell(row=1, column=j, value=c)
            ws.cell(row=2, column=j, value=u)
            ws.cell(row=3, column=j, value=v)
        wb.save(ruta)
        print(f"{tasa}: {dst}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
