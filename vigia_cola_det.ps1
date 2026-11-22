# Vigia de las dos colas de Teniente (DET, esquema normal): on-board (../Elmo_ob/cola_det_ob_v4.sh)
# y swap (cola_det_swap.sh). Si una cola muere (bash caido, ventana cerrada) sin haber terminado
# sus 3 casos, la relanza. Pedido de la usuaria (2026-11-18): "recuerda relanzarlo si se cae".
#
#   Lanzar:  Start-Process powershell -ArgumentList '-NoProfile','-ExecutionPolicy','Bypass','-File','vigia_cola_det.ps1' -WindowStyle Hidden
#   Detener una cola sin que se relance: crear NO_RELANZAR en su carpeta de salida ($V).
#
# Las caidas de Python dentro de una cola las reintenta la propia cola (OB: Benders desde su
# respaldo; swap: 2 intentos por caso). Al relanzar:
#   - OB retoma sola: salta los casos cerrados y sigue el Benders a medias desde su respaldo;
#   - swap: el L-shaped no se retoma, asi que la carpeta lshaped/ sin resumen.json se aparta
#     (lshaped.interrumpido_<fecha>) y el caso parte de cero.
# Si una cola termina por si sola (escribe su linea "fin") dos veces seguidas sin cerrar ningun
# caso nuevo, se deja de relanzar: el caso no tiene arreglo relanzando.
$ErrorActionPreference = 'Continue'
$bash = 'C:\Program Files\Git\bin\bash.exe'
$principal = 'C:\Users\TECNO-MASTER\Desktop\Elmo_infrastructure_sizing_NP-'
$log = Join-Path $principal 'output\Resultados_finales_tesis\DET\vigia_det.log'
$TASAS = @('05C', '1C', '2C')
$CHEQUEOS_SIN_COLA = 3      # chequeos seguidos (1 por minuto) sin la cola antes de relanzar
$MAX_RELANZAMIENTOS = 8

$colas = @(
    @{ nombre = 'ob'; repo = 'C:\Users\TECNO-MASTER\Desktop\Elmo_ob'; posix = '/c/Users/TECNO-MASTER/Desktop/Elmo_ob'
       script = 'cola_det_ob_v4.sh'; patron = 'cola_det_ob_v4\.sh|cola_dch_ob_v4\.sh'
       V = 'C:\Users\TECNO-MASTER\Desktop\Elmo_ob\output\Resultados_finales_tesis\DET\casos_finales_v4'
       out = 'output/Resultados_finales_tesis/DET/cola_det_ob.out'; logcola = 'cola.log'; fin = '\[det v4 r1 fin\]' },
    @{ nombre = 'swap'; repo = $principal; posix = '/c/Users/TECNO-MASTER/Desktop/Elmo_infrastructure_sizing_NP-'
       script = 'cola_det_swap.sh'; patron = '[ /]cola_det_swap\.sh'
       V = (Join-Path $principal 'output\Resultados_finales_tesis\DET\casos_finales_v4_swap_nsc')
       out = 'output/Resultados_finales_tesis/DET/cola_det_swap.out'; logcola = 'cola_lshaped.log'; fin = '\[det swap fin\]' }
)
foreach ($c in $colas) { $c.sin = 0; $c.relanz = 0; $c.activa = $true; $c.hechos_prev = -1; $c.fines_prev = 0; $c.sin_avance = 0 }

function Anotar($texto) {
    "[vigia det] $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') $texto" | Out-File -FilePath $log -Append -Encoding utf8
}

function Viva($c) {
    $p = Get-CimInstance Win32_Process -Filter "Name='bash.exe'" |
        Where-Object { $_.CommandLine -match $c.patron -and $_.CommandLine -notmatch 'shell-snapshots' }
    return [bool]$p
}

function Hechos($c) {
    $n = 0
    foreach ($t in $TASAS) {
        if ($c.nombre -eq 'ob') {
            $R = Join-Path $c.V "$t\P_red"
            $cert = Join-Path $R 'certificado.log'
            if ((Test-Path (Join-Path $R 'sin_certificado.txt')) -or
                ((Test-Path $cert) -and (Select-String -Path $cert -Pattern 'LB CERTIFICADA' -Quiet))) { $n++ }
        } else {
            $S = Join-Path $c.V "$t\RED\lshaped"
            $cons = Join-Path $S 'consumer.log'
            if ((Test-Path (Join-Path $S 'resumen.json')) -and (Test-Path $cons) -and ((Get-Item $cons).Length -gt 0)) { $n++ }
        }
    }
    return $n
}

function Fines($c) {
    $f = Join-Path $c.V $c.logcola
    if (-not (Test-Path $f)) { return 0 }
    return @(Select-String -Path $f -Pattern $c.fin).Count
}

function Apartar-Swap($c) {
    foreach ($t in $TASAS) {
        $R = Join-Path $c.V "$t\RED"
        $S = Join-Path $R 'lshaped'
        if ((Test-Path $S) -and -not (Test-Path (Join-Path $S 'resumen.json'))) {
            $sello = Get-Date -Format 'yyyyMMdd_HHmmss'
            Rename-Item -Path $S -NewName "lshaped.interrumpido_$sello"
            if (Test-Path (Join-Path $R 'lshaped.log')) { Rename-Item -Path (Join-Path $R 'lshaped.log') -NewName "lshaped.interrumpido_$sello.log" }
            Anotar "swap $t : L-shaped a medias apartado en lshaped.interrumpido_$sello"
        }
    }
}

Anotar "inicio (pid $PID)"
while ($true) {
    $quedan = 0
    foreach ($c in $colas) {
        if (-not $c.activa) { continue }
        $quedan++
        if (Test-Path (Join-Path $c.V 'NO_RELANZAR')) { Anotar "$($c.nombre): existe NO_RELANZAR, deja de vigilarla"; $c.activa = $false; continue }
        if (Viva $c) { $c.sin = 0; continue }
        $c.sin++
        if ($c.sin -lt $CHEQUEOS_SIN_COLA) { continue }
        $c.sin = 0
        $h = Hechos $c
        if ($h -ge $TASAS.Count) { Anotar "$($c.nombre): los $h casos terminados, deja de vigilarla"; $c.activa = $false; continue }
        $f = Fines $c
        if ($f -gt $c.fines_prev) {          # la cola termino por si sola, con casos sin cerrar
            if ($h -le $c.hechos_prev) { $c.sin_avance++ } else { $c.sin_avance = 0 }
            if ($c.sin_avance -ge 2) { Anotar "$($c.nombre): termino 2 veces sin cerrar casos nuevos ($h de 3): no se relanza mas"; $c.activa = $false; continue }
        }
        if ($c.relanz -ge $MAX_RELANZAMIENTOS) { Anotar "$($c.nombre): ya van $($c.relanz) relanzamientos, no se relanza mas"; $c.activa = $false; continue }
        if ($c.nombre -eq 'swap') { Apartar-Swap $c }
        $c.relanz++; $c.hechos_prev = $h; $c.fines_prev = $f
        Anotar "$($c.nombre): la cola no esta corriendo ($h de 3 casos cerrados): RELANZAMIENTO $($c.relanz)"
        Start-Process -FilePath $bash -ArgumentList "-lc `"cd $($c.posix) && bash $($c.script) >> $($c.out) 2>&1`"" -WindowStyle Hidden
    }
    if ($quedan -eq 0) { Anotar 'no queda ninguna cola que vigilar: termina'; break }
    Start-Sleep -Seconds 60
}
