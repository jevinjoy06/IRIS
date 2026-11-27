# Run the Icarus testbenches or the Yosys synth estimate without touching PATH.
#   powershell -File hardware\sim\run_all.ps1            # all benches
#   powershell -File hardware\sim\run_all.ps1 tb_pe      # selected benches
#   powershell -File hardware\sim\run_all.ps1 -Synth     # synth_check.sh (add -Par for iris_top parallel)
# The bash scripts already find ~/tools/oss/oss-cad-suite; this only locates Git bash.
param([switch]$Synth, [switch]$Par, [Parameter(ValueFromRemainingArguments)][string[]]$Bench)
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$bash = @("$env:ProgramFiles\Git\bin\bash.exe", "$env:LOCALAPPDATA\Programs\Git\bin\bash.exe") |
    Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $bash) { Write-Error 'Git bash not found'; exit 2 }
if ($Synth) { $script = 'synth_check.sh'; $args2 = @(); if ($Par) { $args2 = @('par') } }
else { $script = 'run_all.sh'; $args2 = $Bench }
& $bash (Join-Path $here $script) @args2
exit $LASTEXITCODE
