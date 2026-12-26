# Run after the primary and shadow commands have finished.
$ErrorActionPreference = "Stop"
function Invoke-HarborDemo {
    docker compose -p harbor12b -f docker-compose.simulation.yml @args
    if ($LASTEXITCODE) { throw "Simulation Compose command failed" }
}
$folder = "evals/results/runs/phase12b"
Invoke-HarborDemo exec -T worker python -c "from simulation.workflows import check_environment; check_environment()"
Invoke-HarborDemo exec -d worker sh -c "python -m simulation.alerts > /out/observer.log 2>&1"
Start-Sleep 8
Invoke-HarborDemo exec -d worker sh -c "python -m simulation.run demo --workers 3 > /out/demo.log 2>&1"
try {
    Start-Sleep 30
    Invoke-HarborDemo stop mcp
    Start-Sleep 165
} finally {
    Invoke-HarborDemo start mcp
}
for ($i=0; $i -lt 60; $i++) {
    $rows = Get-Content "$folder/alerts.jsonl" | ConvertFrom-Json
    $ready = ($rows | Where-Object state -eq "firing" | Select-Object -ExpandProperty name -Unique).Count
    if ($ready -eq 3 -and (Get-Content "$folder/workers.json" -Raw).Trim() -eq '[]') {
        $rows | Format-Table
        if (Get-Content "$folder/observer.log") { throw "Inspect observer.log" }
        foreach ($group in ($rows | Group-Object name)) {
            if (($group.Group.state -join ',') -notlike '*inactive,pending,firing,inactive') {
                throw "Missing recovery"
            }
        }
        return
    }
    Start-Sleep 5
}
throw "Review demo.log, observer.log and alerts.jsonl"
