# Re-corrida de swap Teniente con naves sin cargador (2026-11-20): cola_det_swap.sh (1C, 0,5C, 2C en
# casos_finales_v4_swap_nsc, partiendo de las soluciones de casos_finales_v4_swap) y el vigia, los dos
# fijados a los E-cores (logicos 16-31) antes de lanzar: la cola, sus python y lo que relance el
# vigia heredan la afinidad (la CPU de este equipo bota procesos en los P-cores).
#   Start-Process powershell -ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-File','lanzar_det_swap_nsc.ps1' -WindowStyle Hidden
[System.Diagnostics.Process]::GetCurrentProcess().ProcessorAffinity = [IntPtr]([long]4294901760)
Set-Location 'C:\Users\TECNO-MASTER\Desktop\Elmo_infrastructure_sizing_NP-'
New-Item -ItemType Directory -Force 'output\Resultados_finales_tesis\DET\casos_finales_v4_swap_nsc' | Out-Null
Start-Process -FilePath 'C:\Program Files\Git\bin\bash.exe' -ArgumentList '-lc "cd /c/Users/TECNO-MASTER/Desktop/Elmo_infrastructure_sizing_NP- && bash cola_det_swap.sh >> output/Resultados_finales_tesis/DET/cola_det_swap_nsc.out 2>&1"' -WindowStyle Hidden
Start-Sleep -Seconds 5
Start-Process powershell -ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-File','vigia_cola_det.ps1' -WindowStyle Hidden
