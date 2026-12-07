$ErrorActionPreference = 'Continue'
$repo = 'C:\Users\TECNO-MASTER\Desktop\Elmo_infrastructure_sizing_NP-'
$python = Join-Path $repo '.venv_elmo\Scripts\python.exe'
$data = Join-Path $repo 'data\Resultados_finales_tesis\Mina_modelo\Produccion_escalada20\zona_norte\1C\P_red_gen_bat'
$base = Join-Path $repo 'output\Resultados_finales_tesis\Mina_modelo\casos_finales\Produccion_escalada20\zona_norte\1C\P_red_gen_bat\r2'
$out = Join-Path $base 'benders_9h'
$watchLog = Join-Path $base 'watch_9h.log'
$stopFile = Join-Path $out 'STOP'
$pidToWatch = 29324

function Write-WatchLog([string]$message) {
    Add-Content -Path $watchLog -Value ("[{0}] {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $message)
}

Write-WatchLog "Vigilante iniciado para PID $pidToWatch."
Wait-Process -Id $pidToWatch -ErrorAction SilentlyContinue

while ($true) {
    if (Test-Path $stopFile) {
        Write-WatchLog 'STOP presente; no se relanza.'
        break
    }

    $logs = Get-ChildItem -Path $out -Filter '*.log' -File -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending
    $lastLog = $logs | Select-Object -First 1
    $text = if ($lastLog) { Get-Content -Path $lastLog.FullName -Raw -ErrorAction SilentlyContinue } else { '' }

    if ($text -match 'tope de tiempo|parada manual pedida|NestedBenders.*tiempo_total=') {
        Write-WatchLog "Finalizacion normal detectada en $($lastLog.Name); no se relanza."
        break
    }

    $checkpoint9 = Join-Path $out 'incumbente_respaldo.pkl'
    $checkpoint4 = Join-Path $base 'benders_4iter\incumbente_respaldo.pkl'
    if (Test-Path $checkpoint9) {
        $checkpoint = $checkpoint9
    } elseif (Test-Path $checkpoint4) {
        $checkpoint = $checkpoint4
    } else {
        Write-WatchLog 'No hay checkpoint disponible; no se puede relanzar.'
        break
    }

    $stamp = Get-Date -Format 'yyyyMMdd_HHmmss'
    $log = Join-Path $out ("retry_{0}.log" -f $stamp)
    $err = Join-Path $out ("retry_{0}.err" -f $stamp)
    $args = @(
        '-u', 'setup.py', '--data_folder', $data, '--solver', 'gurobi',
        '--days_per_year', '4', '--free_charging', '--free_maintenance',
        '--block_build_jobs', '1', '--output_folder', $out, '--mode', 'decomposed',
        '--n_years', '10', '--gap_tol', '0.01', '--max_iter', '100000',
        '--max_hours', '9', '--no_monolithic_lp_bound', '--stabilization', 'box',
        '--stab_center', 'first', '--box_delta_int', '1', '--strengthen',
        '--strengthened_timelimit', '300', '--block_mip_focus', '1',
        '--solve_timelimit', '120', '--day_warm_start', 'always',
        '--day_timelimit', '120', '--day_gap', '0.05', '--day_jobs', '4',
        '--polish_each_iter', '--skip_last_backward', '--incumbente_inicial',
        $checkpoint, '--lb_inicial', '4662046.7157'
    )
    Write-WatchLog "Relanzando desde $checkpoint; log $log."
    $p = Start-Process -FilePath $python -ArgumentList $args -WorkingDirectory $repo -RedirectStandardOutput $log -RedirectStandardError $err -PassThru
    $pidToWatch = $p.Id
    Write-WatchLog "Nuevo PID $pidToWatch."
    Wait-Process -Id $pidToWatch -ErrorAction SilentlyContinue
}

Write-WatchLog 'Vigilante finalizado.'
