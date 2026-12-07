$pidToWatch = 30636
$out = 'C:\Users\TECNO-MASTER\Desktop\Elmo_infrastructure_sizing_NP-\output\Resultados_finales_tesis\Mina_modelo\casos_finales\Produccion_escalada20\zona_norte\1C\P_red_gen_bat\r2\operational_breakdown_energy_cut_v2'
$log = Join-Path $out 'watch.log'
function Write-Status([string]$message) {
    Add-Content -Path $log -Value ("[{0}] {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $message)
}
Write-Status "Vigilando PID $pidToWatch."
Wait-Process -Id $pidToWatch -ErrorAction SilentlyContinue
$result = Join-Path $out 'operational_costs.json'
$err = Join-Path $out 'run.err'
if (Test-Path $result) {
    $data = Get-Content $result -Raw | ConvertFrom-Json
    Write-Status ("TERMINO correctamente. bound={0}; objective={1}; termination={2}" -f $data.solver_bound, $data.objective_value, $data.termination_condition)
} elseif ((Test-Path $err) -and (Get-Item $err).Length -gt 0) {
    Write-Status 'TERMINO con errores; revisar run.err.'
} else {
    Write-Status 'TERMINO sin operational_costs.json; revisar run.log.'
}
