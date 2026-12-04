[CmdletBinding()]
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [ValidateSet('setup', 'start', 'demo-start', 'stop', 'demo-stop', 'status', 'snapshot', 'inject', 'revert', 'scenario-status', 'scenario-reset', 'monitoring-refresh', 'collector', 'app-forward', 'monitoring-forward')]
    [string]$Action,

    [ValidateSet('01-crashloop-missing-env', '02-oomkilled-low-memory-limit', '03-imagepullbackoff-bad-tag', '04-service-selector-mismatch', '05-latency-extra-latency-env', '06-readiness-probe-wrong-port', '07-pending-unschedulable-resources', '08-dependency-down-redis-scaled-zero')]
    [string]$Scenario,

    [string]$ValuesPath
)

$ErrorActionPreference = 'Stop'
$RepoRoot = Split-Path -Parent $PSScriptRoot
$EnvPath = Join-Path $RepoRoot '.env'
$MonitoringEnvPath = Join-Path $RepoRoot '.env.monitoring'
$VenvPython = Join-Path $RepoRoot '.venv\Scripts\python.exe'
$Bash = 'bash'

function Require-Command {
    param([Parameter(Mandatory = $true)][string]$Name)

    if (-not (Get-Command $Name -ErrorAction SilentlyContinue)) {
        throw "Required command '$Name' was not found on PATH. Install it and rerun this command."
    }
}

function Invoke-Checked {
    param(
        [Parameter(Mandatory = $true)][string]$FilePath,
        [Parameter(Mandatory = $true)][string[]]$Arguments,
        [string]$WorkingDirectory = $RepoRoot
    )

    Push-Location $WorkingDirectory
    try {
        & $FilePath @Arguments
        if ($LASTEXITCODE -ne 0) {
            throw "Command failed with exit code ${LASTEXITCODE}: $FilePath $($Arguments -join ' ')"
        }
    }
    finally {
        Pop-Location
    }
}

function Invoke-InDemoNamespace {
    param([Parameter(Mandatory = $true)][scriptblock]$Command)

    $previousNamespace = $env:NAMESPACE
    try {
        $env:NAMESPACE = 'default'
        & $Command
    }
    finally {
        if ($null -eq $previousNamespace) {
            Remove-Item Env:\NAMESPACE -ErrorAction SilentlyContinue
        }
        else {
            $env:NAMESPACE = $previousNamespace
        }
    }
}

function Assert-DemoContext {
    Require-Command 'kubectl'
    $context = & kubectl config current-context
    if ($LASTEXITCODE -ne 0) {
        throw 'Could not read the current kubectl context.'
    }
    if ($context -ne 'kind-demo-cluster') {
        throw "Refusing scenario operation on context '$context'; switch to kind-demo-cluster first."
    }
}

function Set-EnvValueIfUnset {
    param(
        [Parameter(Mandatory = $true)][string]$Key,
        [Parameter(Mandatory = $true)][string]$Value,
        [string]$Placeholder = ''
    )

    $lines = [System.Collections.Generic.List[string]]::new()
    $found = $false
    foreach ($line in ([System.IO.File]::ReadAllText($EnvPath) -split "`r?`n")) {
        if ($line -match "^\s*$([regex]::Escape($Key))=(.*)$") {
            $found = $true
            $currentValue = $Matches[1].Trim()
            if ($currentValue -eq '' -or $currentValue -eq $Placeholder) {
                $lines.Add("$Key=$Value")
            }
            else {
                $lines.Add($line)
            }
        }
        else {
            $lines.Add($line)
        }
    }

    if (-not $found) {
        $lines.Add("$Key=$Value")
    }

    $content = ($lines -join [Environment]::NewLine).TrimEnd([char[]]@("`r", "`n")) + [Environment]::NewLine
    [System.IO.File]::WriteAllText($EnvPath, $content, [System.Text.UTF8Encoding]::new($false))
}

function Save-MonitoringToken {
    param([Parameter(Mandatory = $true)][string]$Token)

    $lines = [System.Collections.Generic.List[string]]::new()
    $found = $false
    if (Test-Path -LiteralPath $MonitoringEnvPath) {
        foreach ($line in ([System.IO.File]::ReadAllText($MonitoringEnvPath) -split "`r?`n")) {
            if ($line -match '^\s*ALERTMANAGER_CLUSTER_TOKEN=(.*)$') {
                $found = $true
                $lines.Add("ALERTMANAGER_CLUSTER_TOKEN=$Token")
            }
            else {
                $lines.Add($line)
            }
        }
    }
    if (-not $found) {
        $lines.Add("ALERTMANAGER_CLUSTER_TOKEN=$Token")
    }
    $content = ($lines -join [Environment]::NewLine).TrimEnd([char[]]@("`r", "`n")) + [Environment]::NewLine
    [System.IO.File]::WriteAllText($MonitoringEnvPath, $content, [System.Text.UTF8Encoding]::new($false))
}

function Initialize-LocalEnvironment {
    Require-Command 'python'
    Require-Command 'docker'
    Invoke-Checked -FilePath 'python' -Arguments @('-c', 'import sys; raise SystemExit(sys.version_info < (3, 12))')
    Invoke-Checked -FilePath 'docker' -Arguments @('compose', 'version')

    if (-not (Test-Path -LiteralPath $EnvPath)) {
        Copy-Item (Join-Path $RepoRoot '.env.example') $EnvPath
        Write-Host 'Created .env from .env.example.'
    }

    $bytes = New-Object byte[] 32
    $random = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try {
        $random.GetBytes($bytes)
        $accessSecret = [Convert]::ToBase64String($bytes).TrimEnd('=').Replace('+', '-').Replace('/', '_')
        $random.GetBytes($bytes)
        $encryptionKey = [Convert]::ToBase64String($bytes)
    }
    finally {
        $random.Dispose()
    }

    Set-EnvValueIfUnset -Key 'DEVOPS_AGENT_ACCESS_TOKEN_SECRET' -Value $accessSecret -Placeholder 'replace-with-a-random-32-character-minimum-secret'
    Set-EnvValueIfUnset -Key 'ENCRYPTION_KEY' -Value $encryptionKey

    if (-not (Test-Path -LiteralPath $VenvPython)) {
        Invoke-Checked -FilePath 'python' -Arguments @('-m', 'venv', '.venv')
    }
    Invoke-Checked -FilePath $VenvPython -Arguments @('-m', 'pip', 'install', '-e', '.[cli]', '-r', 'requirements-collector.txt')

    Write-Host 'Local setup is ready. Configure a model provider/key in .env for full LLM analysis.'
}

function Start-Backend {
    if (-not (Test-Path -LiteralPath $EnvPath)) {
        throw 'No .env file found. Run .\scripts\dev.ps1 setup first.'
    }
    Require-Command 'docker'
    Invoke-Checked -FilePath 'docker' -Arguments @('compose', '--env-file', '.env', 'up', '--build', '-d')

    Write-Host 'Waiting for the API and database readiness check...'
    $deadline = (Get-Date).AddMinutes(2)
    while ((Get-Date) -lt $deadline) {
        try {
            $response = Invoke-RestMethod -Uri 'http://127.0.0.1:8000/health/ready' -TimeoutSec 3
            if ($response.status -eq 'ready') {
                Write-Host 'Backend is ready at http://127.0.0.1:8000.'
                return
            }
        }
        catch {
            Start-Sleep -Seconds 2
        }
    }

    throw 'The API did not become ready within 2 minutes. Inspect with: docker compose --env-file .env logs api worker'
}

function Get-MonitoringRelease {
    $json = & helm list --namespace monitoring --output json
    if ($LASTEXITCODE -ne 0) {
        throw 'Could not query Helm releases in the monitoring namespace.'
    }
    if ([string]::IsNullOrWhiteSpace(($json -join ''))) {
        return $null
    }
    return @($json -join "`n" | ConvertFrom-Json | Where-Object { $_.name -eq 'monitoring' }) | Select-Object -First 1
}

function Read-ClusterWebhookToken {
    $secureToken = Read-Host 'Paste the cluster-specific whsec_ token (input hidden)' -AsSecureString
    $pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secureToken)
    try {
        $plainToken = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer)
    }
    finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer)
        $secureToken.Dispose()
    }
    if ([string]::IsNullOrWhiteSpace($plainToken)) {
        throw 'A non-empty cluster webhook token is required to configure monitoring.'
    }
    return $plainToken
}

function Start-ChildTerminal {
    param(
        [Parameter(Mandatory = $true)][string]$ChildAction,
        [string]$ChildValuesPath = ''
    )

    $hostExecutable = Join-Path $PSHOME 'pwsh.exe'
    if (-not (Test-Path -LiteralPath $hostExecutable)) {
        $hostExecutable = Join-Path $PSHOME 'powershell.exe'
    }
    if (-not (Test-Path -LiteralPath $hostExecutable)) {
        throw 'Could not locate the current PowerShell executable to open a service terminal.'
    }

    $escapedScript = $PSCommandPath.Replace("'", "''")
    $escapedValues = $ChildValuesPath.Replace("'", "''")
    $command = "& '$escapedScript' -Action '$ChildAction' -ValuesPath '$escapedValues'"
    $encodedCommand = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($command))
    Start-Process -FilePath $hostExecutable -ArgumentList @('-NoExit', '-EncodedCommand', $encodedCommand) -WorkingDirectory $RepoRoot | Out-Null
}

function Start-Demo {
    foreach ($command in @('kind', 'kubectl', 'skaffold', 'helm', 'bash', 'jq', 'openssl', 'docker')) {
        Require-Command $command
    }
    Start-Backend

    $clusters = @(& kind get clusters)
    if ($LASTEXITCODE -ne 0) {
        throw 'Could not query kind clusters.'
    }
    if ($clusters -notcontains 'demo-cluster') {
        Invoke-Checked -FilePath 'kind' -Arguments @('create', 'cluster', '--config', 'cluster-config.yaml') -WorkingDirectory (Join-Path $RepoRoot 'incident-investigation-lab')
    }

    Invoke-Checked -FilePath 'kubectl' -Arguments @('config', 'use-context', 'kind-demo-cluster')
    Write-Host 'kubectl current-context is now kind-demo-cluster for the demo.'
    Invoke-Checked -FilePath 'kubectl' -Arguments @('get', 'nodes')
    Invoke-Checked -FilePath 'skaffold' -Arguments @('run', '--verbosity=info') -WorkingDirectory (Join-Path $RepoRoot 'incident-investigation-lab\demo-apps\microservices-demo')
    Invoke-Checked -FilePath 'kubectl' -Arguments @('-n', 'default', 'wait', '--for=condition=Available', 'deployment', '--all', '--timeout=10m')

    if (-not (Get-MonitoringRelease)) {
        Write-Host 'First-time monitoring setup: register kind-demo-cluster in Settings, then download its private collector values file.'
        Start-Process 'http://127.0.0.1:8000'
        Read-Host 'Press Enter after cluster registration is complete and the values file has been downloaded' | Out-Null

        $webhookToken = Read-ClusterWebhookToken
        try {
            Save-MonitoringToken -Token $webhookToken
            Invoke-Checked -FilePath $Bash -Arguments @('./scripts/monitoring_up.sh')
        }
        finally {
            $webhookToken = $null
        }
    }
    else {
        Write-Host 'Monitoring release already installed; reusing it.'
        Write-Host 'After rotating cluster credentials, run .\scripts\dev.ps1 monitoring-refresh.'
    }

    if ([string]::IsNullOrWhiteSpace($ValuesPath)) {
        $defaultValuesPath = Join-Path $HOME 'Downloads\devops-agent-collector-kind-demo-cluster-values.yaml'
        if (Test-Path -LiteralPath $defaultValuesPath) {
            $answer = Read-Host "Use downloaded collector values at '$defaultValuesPath'? [Y/n]"
            if ($answer -notmatch '^(n|no)$') {
                $ValuesPath = $defaultValuesPath
            }
        }
        if ([string]::IsNullOrWhiteSpace($ValuesPath)) {
            $ValuesPath = Read-Host 'Enter the full path to the private collector values YAML'
        }
    }
    if (-not (Test-Path -LiteralPath $ValuesPath -PathType Leaf)) {
        throw "Collector values file not found: $ValuesPath"
    }
    $ValuesPath = (Resolve-Path -LiteralPath $ValuesPath).Path

    Start-ChildTerminal -ChildAction 'app-forward'
    Start-ChildTerminal -ChildAction 'monitoring-forward'
    Start-ChildTerminal -ChildAction 'collector' -ChildValuesPath $ValuesPath

    Write-Host ''
    Write-Host 'Demo services started. Keep the three opened PowerShell terminals running.'
    Write-Host 'Boutique: http://localhost:8081 | API/report: http://127.0.0.1:8000/investigations'
    Write-Host 'Grafana: http://localhost:3000 | Prometheus: http://localhost:9090 | Alertmanager: http://localhost:9093'
    Write-Host 'If the healthy scenario baseline is missing, capture it before injecting a fault: .\scripts\dev.ps1 snapshot'
}

function Invoke-ScenarioCommand {
    param([Parameter(Mandatory = $true)][string]$ScenarioAction)

    Require-Command $Bash
    Assert-DemoContext
    Invoke-InDemoNamespace {
        Invoke-Checked -FilePath $Bash -Arguments @('./incident-investigation-lab/scenarios/run.sh', $Scenario, $ScenarioAction)
    }
}

switch ($Action) {
    'setup' {
        Initialize-LocalEnvironment
    }
    'start' {
        Start-Backend
        Write-Host 'Run .\.venv\Scripts\devops-agent.exe --api-url http://127.0.0.1:8000 to start the CLI.'
    }
    'demo-start' {
        Start-Demo
    }
    'monitoring-refresh' {
        foreach ($command in @('bash', 'helm', 'kubectl', 'openssl')) { Require-Command $command }
        $webhookToken = Read-ClusterWebhookToken
        try {
            Save-MonitoringToken -Token $webhookToken
            Invoke-Checked -FilePath $Bash -Arguments @('./scripts/monitoring_up.sh')
        }
        finally {
            $webhookToken = $null
        }
    }
    'stop' {
        Require-Command 'docker'
        Invoke-Checked -FilePath 'docker' -Arguments @('compose', '--env-file', '.env', 'down')
    }
    'demo-stop' {
        foreach ($command in @('kind', 'kubectl', 'bash', 'jq', 'docker')) { Require-Command $command }
        Read-Host 'Stop the three collector/port-forward terminals with Ctrl+C, then press Enter to continue' | Out-Null
        $clusters = @(& kind get clusters)
        if ($LASTEXITCODE -ne 0) {
            throw 'Could not query kind clusters.'
        }
        if ($clusters -contains 'demo-cluster') {
            Invoke-Checked -FilePath 'kubectl' -Arguments @('config', 'use-context', 'kind-demo-cluster')
            Invoke-InDemoNamespace {
                Invoke-Checked -FilePath $Bash -Arguments @('./incident-investigation-lab/scenarios/run.sh', 'all-revert')
            }
        }
        Invoke-Checked -FilePath 'docker' -Arguments @('compose', '--env-file', '.env', 'down')
        Write-Host 'Demo stopped. The kind cluster, monitoring release, and Docker data volume were retained for a quick next run.'
    }
    'status' {
        Require-Command 'docker'
        Invoke-Checked -FilePath 'docker' -Arguments @('compose', '--env-file', '.env', 'ps')
        try {
            $response = Invoke-RestMethod -Uri 'http://127.0.0.1:8000/health/ready' -TimeoutSec 3
            Write-Host "API: $($response.status)"
        }
        catch {
            Write-Host 'API: not ready'
        }
    }
    'snapshot' {
        Assert-DemoContext
        $stateDirectory = Join-Path $RepoRoot 'incident-investigation-lab\scenarios\.state'
        if (Test-Path -LiteralPath $stateDirectory) {
            $activeStates = @(Get-ChildItem -LiteralPath $stateDirectory -Filter '*.json' -File -ErrorAction SilentlyContinue)
            if ($activeStates.Count -gt 0) {
                throw 'Active scenario state exists. Revert scenarios before capturing a new healthy baseline.'
            }
        }
        Invoke-Checked -FilePath 'kubectl' -Arguments @('-n', 'default', 'wait', '--for=condition=Available', 'deployment', '--all', '--timeout=10m')
        Invoke-InDemoNamespace {
            Invoke-Checked -FilePath $Bash -Arguments @('./incident-investigation-lab/scenarios/run.sh', 'snapshot')
        }
    }
    'inject' {
        if ([string]::IsNullOrWhiteSpace($Scenario)) { throw 'Specify a scenario, for example -Scenario 01-crashloop-missing-env.' }
        Invoke-ScenarioCommand -ScenarioAction 'inject'
    }
    'revert' {
        if ([string]::IsNullOrWhiteSpace($Scenario)) { throw 'Specify a scenario, for example -Scenario 01-crashloop-missing-env.' }
        Invoke-ScenarioCommand -ScenarioAction 'revert'
    }
    'scenario-status' {
        Assert-DemoContext
        Invoke-InDemoNamespace {
            Invoke-Checked -FilePath $Bash -Arguments @('./incident-investigation-lab/scenarios/run.sh', 'status')
        }
    }
    'scenario-reset' {
        Assert-DemoContext
        Invoke-InDemoNamespace {
            Invoke-Checked -FilePath $Bash -Arguments @('./incident-investigation-lab/scenarios/run.sh', 'all-revert')
        }
    }
    'collector' {
        if ([string]::IsNullOrWhiteSpace($ValuesPath)) { throw 'Collector terminal requires -ValuesPath.' }
        $Host.UI.RawUI.WindowTitle = 'DevOps Agent - local collector'
        Invoke-Checked -FilePath $VenvPython -Arguments @('-m', 'agent_collector.local_runner', '--values', $ValuesPath, '--kubeconfig', (Join-Path $HOME '.kube\config'))
    }
    'app-forward' {
        $Host.UI.RawUI.WindowTitle = 'DevOps Agent - Boutique port forward'
        Invoke-Checked -FilePath 'kubectl' -Arguments @('-n', 'default', 'port-forward', 'svc/frontend', '8081:80')
    }
    'monitoring-forward' {
        $Host.UI.RawUI.WindowTitle = 'DevOps Agent - monitoring port forwards'
        Invoke-Checked -FilePath $Bash -Arguments @('./scripts/monitoring_port_forward.sh')
    }
}
