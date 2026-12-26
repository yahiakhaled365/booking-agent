# Local-only. Never echo Docker streams or the unfiltered scanner report.
$ErrorActionPreference = "Stop"
$image = "zricethezav/gitleaks@sha256:cdbb7c955abce02001a9f6c9f602fb195b7fadc1e812065883f695d1eeaba854"
$findings = 0
foreach ($mode in "git", "dir") {
    $options = @()
    if ($mode -eq "git") {
        $options = @("--log-opts=--all --full-history --reflog -m")
    }
    $report = docker run --rm --network none -e GIT_CONFIG_COUNT=1 -e GIT_CONFIG_KEY_0=safe.directory `
        -e GIT_CONFIG_VALUE_0=/src -v "${PWD}:/src:ro" $image $mode /src --redact=100 --no-banner `
        --log-level=fatal --max-archive-depth=2 --max-decode-depth=2 --report-format=json --report-path=- @options 2>$null
    $status = $LASTEXITCODE
    if ($status -notin 0,1 -or !$report) { throw "Scanner failed ($mode)" }
    try {
        $items = ConvertFrom-Json -InputObject ($report -join "`n")
    } catch {
        throw "Unreadable scanner report"
    }
    $count = @($items | Where-Object { $_.RuleID }).Count
    if ($status -eq 1 -and !$count) { throw "Incomplete scanner report" }
    Write-Output "$mode findings=$count"
    $items | Select-Object RuleID,File,StartLine,Commit | Format-Table -AutoSize
    $findings += $count
}
if ((Test-Path .env) -and (Test-Path .env.example)) {
    $local = Get-Content .env
    foreach ($line in Get-Content .env.example) {
        if ($line -cmatch '^([A-Z0-9_]+_(KEY|PASSWORD|TOKEN))=.+' -and $local -ccontains $line) {
            Write-Output "Local value reused from template for $($Matches[1])"
            $findings++
        }
    }
}
if ($findings) { exit 1 }
