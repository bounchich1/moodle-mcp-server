param(
    [string]$WorkspaceRoot,
    [string]$Profile = 'sfu',
    [string]$MoodleUrl = 'https://e.sfu-kras.ru',
    [string]$Service = 'moodle_mobile_app',
    [string]$CodexPath,
    [string]$InstallDirectory,
    [string]$RuntimeDirectory,
    [string]$DataDirectory,
    [switch]$NoLogin,
    [switch]$NoPythonInstall
)
$ErrorActionPreference = 'Stop'

function Find-CompatiblePython {
    $launcher = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($launcher) {
        foreach ($version in @('-3.14', '-3.13', '-3.12')) {
            try {
                $candidate = & $launcher.Source $version -c 'import sys; print(sys.executable)' 2>$null
                if ($LASTEXITCODE -eq 0 -and $candidate -and (Test-Path -LiteralPath "$candidate")) {
                    return "$candidate"
                }
            } catch { continue }
        }
    }
    $candidates = @()
    $command = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($command -and $command.Source -notlike '*Microsoft\WindowsApps\python.exe') {
        $candidates += $command.Source
    }
    foreach ($version in @('314', '313', '312')) {
        $candidates += (Join-Path $env:LOCALAPPDATA "Programs/Python/Python$version/python.exe")
    }
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate) {
            & $candidate -c 'import sys; sys.exit(0 if (3,12) <= sys.version_info[:2] <= (3,14) else 1)' 2>$null
            if ($LASTEXITCODE -eq 0) { return $candidate }
        }
    }
    return $null
}

try {
    if (-not $CodexPath) {
        $codexCommand = Get-Command codex.exe -ErrorAction SilentlyContinue
        if (-not $codexCommand) { $codexCommand = Get-Command codex -ErrorAction SilentlyContinue }
        if ($codexCommand) { $CodexPath = $codexCommand.Source }
        if (-not $CodexPath -and (Get-Command Get-AppxPackage -ErrorAction SilentlyContinue)) {
            $package = Get-AppxPackage -Name 'OpenAI.Codex' | Select-Object -First 1
            if ($package) {
                $candidate = Join-Path $package.InstallLocation 'app/resources/codex.exe'
                if (Test-Path -LiteralPath $candidate) { $CodexPath = $candidate }
            }
        }
    }
    if (-not $CodexPath -or -not (Test-Path -LiteralPath $CodexPath)) {
        throw 'Install/open Codex first, or pass -CodexPath with its executable path.'
    }
    & $CodexPath plugin add --help *> $null
    if ($LASTEXITCODE -ne 0) { throw 'Update Codex: this installer requires the plugin add command.' }

    $pythonPath = Find-CompatiblePython
    if (-not $pythonPath) {
        if ($NoPythonInstall) { throw 'Python 3.12-3.14 was not found.' }
        $winget = Get-Command winget.exe -ErrorAction SilentlyContinue
        if (-not $winget) { throw 'Install Python 3.14, then rerun this script. Windows Package Manager is unavailable.' }
        Write-Host 'Installing Python 3.14 for your Windows user with Windows Package Manager...'
        & $winget.Source install --id Python.Python.3.14 --exact --scope user --source winget
        if ($LASTEXITCODE -ne 0) { throw 'Python installation did not complete. Rerun after installing Python 3.14.' }
        $pythonPath = Find-CompatiblePython
        if (-not $pythonPath) { throw 'Python was installed but could not be located. Open a new PowerShell and rerun.' }
    }
    $installerArguments = @((Join-Path $PSScriptRoot 'scripts/install.py'), '--codex', $CodexPath,
        '--profile', $Profile, '--url', $MoodleUrl, '--service', $Service)
    foreach ($option in @(@('--workspace-root', $WorkspaceRoot), @('--install-dir', $InstallDirectory),
            @('--runtime-dir', $RuntimeDirectory), @('--data-dir', $DataDirectory))) {
        if ($option[1]) { $installerArguments += $option }
    }
    if ($NoLogin) { $installerArguments += '--no-login' }
    & $pythonPath @installerArguments
    if ($LASTEXITCODE -ne 0) { throw 'Setup did not complete. See the message above; rerun the same command to retry.' }
} catch {
    [Console]::Error.WriteLine("Moodle setup failed: " + $_.Exception.Message)
    exit 1
}
