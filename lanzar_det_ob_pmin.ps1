# OB Teniente con potencia minima de carga (ELMO_POT_MIN_CARGA = Pmin: P >= Pmin * p_charger mientras
# carga; con 1.0 la potencia queda FIJA en la del cargador, como el bloque de swap), casos dados
# (1 = 0,5C, 2 = 1C, 3 = 2C). Decisiones de la usuaria: 2026-11-19 OB 2C con 0,9 (salida
# casos_finales_v4_pmin90); 2026-11-20 las tres tasas a 1.0 ("si impongamos al 100%"), salida
# casos_finales_v4_pmin100. La afinidad se fija aqui antes de lanzar bash: la heredan la cola y sus python.
#   Start-Process powershell -ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-File','lanzar_det_ob_pmin.ps1','-Casos','1 2 3','-Pmin','1.0' -WindowStyle Hidden
param([string]$Casos = '1 2 3', [string]$Pmin = '1.0', [long]$Mascara = 4294901760)
[System.Diagnostics.Process]::GetCurrentProcess().ProcessorAffinity = [IntPtr]$Mascara
$env:ELMO_POT_MIN_CARGA = $Pmin
$sufijo = if ($Pmin -eq '1.0' -or $Pmin -eq '1') { 'pmin100' } else { 'pmin' + [int]([double]$Pmin * 100) }
$env:V = "output/Resultados_finales_tesis/DET/casos_finales_v4_$sufijo"
& 'C:\Program Files\Git\bin\bash.exe' -lc "cd /c/Users/TECNO-MASTER/Desktop/Elmo_ob && mkdir -p $($env:V) && bash cola_det_ob_v4.sh $Casos >> output/Resultados_finales_tesis/DET/cola_det_ob_$sufijo.out 2>&1"
