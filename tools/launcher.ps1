param(
    [ValidateSet("menu", "web", "desktop", "install", "check", "test", "build")]
    [string]$Action = "menu"
)

$ErrorActionPreference = "Stop"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$BackendDir = Join-Path $ProjectRoot "backend"
$DesktopDir = Join-Path $ProjectRoot "desktop"
$FrontendDir = Join-Path $ProjectRoot "frontend"
$AuditPort = 5001
$CorePort = 5000
$GatewayPort = 8000

function Find-Python {
    if ($env:PLATFORM_PYTHON -and (Test-Path -LiteralPath $env:PLATFORM_PYTHON)) {
        return $env:PLATFORM_PYTHON
    }
    if (Test-Path -LiteralPath "D:\Anaconda\python.exe") {
        return "D:\Anaconda\python.exe"
    }
    $command = Get-Command python -ErrorAction SilentlyContinue
    if ($command) { return $command.Source }
    $command = Get-Command py -ErrorAction SilentlyContinue
    if ($command) { return $command.Source }
    return $null
}

function Pause-Launcher {
    if ($Action -eq "menu") {
        Write-Host ""
        [void](Read-Host "按 Enter 键返回菜单")
    }
}

function Assert-Python {
    $python = Find-Python
    if (-not $python) {
        throw "未找到 Python。请安装 Python 3.10 或更高版本。"
    }
    return $python
}

function Install-PythonRuntime {
    $python = Assert-Python
    & $python -c "import flask, waitress, openpyxl, requests" 2>$null
    if ($LASTEXITCODE -ne 0) {
        Write-Host "正在安装 Python 运行依赖..." -ForegroundColor Cyan
        & $python -m pip install -r (Join-Path $BackendDir "requirements.txt")
        if ($LASTEXITCODE -ne 0) { throw "Python 运行依赖安装失败。" }
    }
    return $python
}

function Assert-Npm {
    $npmCommand = if ($env:OS -eq "Windows_NT") { "npm.cmd" } else { "npm" }
    $npm = Get-Command $npmCommand -CommandType Application -ErrorAction SilentlyContinue
    if (-not $npm) {
        throw "未找到 npm。请安装 Node.js 22.12 或更高版本。"
    }
    return $npm.Path
}

function Wait-ServiceReady {
    param(
        [string]$Url,
        [int]$TimeoutSeconds = 15,
        [System.Diagnostics.Process]$Process = $null
    )
    $attempts = [Math]::Max(1, $TimeoutSeconds * 2)
    for ($i = 0; $i -lt $attempts; $i++) {
        if ($Process -and $Process.HasExited) { return $false }
        try {
            Invoke-WebRequest -UseBasicParsing -Uri $Url -TimeoutSec 1 | Out-Null
            return $true
        }
        catch {
            Start-Sleep -Milliseconds 500
        }
    }
    return $false
}

function Stop-ProcessSafe {
    param([System.Diagnostics.Process]$Process)
    if ($Process -and -not $Process.HasExited) {
        try {
            Stop-Process -Id $Process.Id -Force -ErrorAction SilentlyContinue
        }
        catch {
        }
    }
}

function Assert-PortsFree {
    param([int[]]$Ports)
    if (-not (Get-Command Get-NetTCPConnection -ErrorAction SilentlyContinue)) {
        return
    }
    foreach ($port in $Ports) {
        $listener = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
        if ($listener) {
            throw "端口 $port 已被占用，请先关闭之前启动的服务窗口后再试。"
        }
    }
}

function Start-Web {
    $python = Install-PythonRuntime
    Assert-PortsFree @($AuditPort, $CorePort, $GatewayPort)

    $env:PLATFORM_DESKTOP = "0"
    $env:AUDIT_PORT = [string]$AuditPort
    $env:PORT = [string]$CorePort
    $env:GATEWAY_PORT = [string]$GatewayPort
    $env:CORE_SERVICE_URL = "http://127.0.0.1:$CorePort"
    $env:AUDIT_SERVICE_URL = "http://127.0.0.1:$AuditPort"

    $auditProc = $null
    $coreProc = $null

    try {
        Write-Host "正在启动审计通知服务（端口 $AuditPort）..." -ForegroundColor Cyan
        $auditProc = Start-Process -FilePath $python -ArgumentList @("audit_service.py") -WorkingDirectory $BackendDir -PassThru -WindowStyle Minimized
        if (-not (Wait-ServiceReady -Url "http://127.0.0.1:$AuditPort/health" -TimeoutSeconds 10 -Process $auditProc)) {
            throw "审计通知服务启动失败或超时（端口 $AuditPort）。"
        }

        Write-Host "正在启动核心业务服务（端口 $CorePort）..." -ForegroundColor Cyan
        $coreProc = Start-Process -FilePath $python -ArgumentList @("app.py") -WorkingDirectory $BackendDir -PassThru -WindowStyle Minimized
        if (-not (Wait-ServiceReady -Url "http://127.0.0.1:$CorePort/api/health" -TimeoutSeconds 15 -Process $coreProc)) {
            throw "核心业务服务启动失败或超时（端口 $CorePort）。"
        }

        $url = "http://127.0.0.1:$GatewayPort/?version=4.0.0"
        Write-Host "正在启动网关与前端页面：$url" -ForegroundColor Green
        Write-Host "运行期间请保持此窗口开启；按 Ctrl+C 可停止全部服务。" -ForegroundColor DarkGray

        $currentPowerShell = (Get-Process -Id $PID).Path
        $waitCommand = "for (`$i=0; `$i -lt 40; `$i++) { try { Invoke-WebRequest -UseBasicParsing 'http://127.0.0.1:$GatewayPort/api/health' -TimeoutSec 1 | Out-Null; Start-Process '$url'; break } catch { Start-Sleep -Milliseconds 500 } }"
        Start-Process -FilePath $currentPowerShell -WindowStyle Hidden -ArgumentList @("-NoLogo", "-NoProfile", "-Command", $waitCommand) | Out-Null

        & $python (Join-Path $BackendDir "gateway.py")
        if ($LASTEXITCODE -ne 0) { throw "网关服务启动失败。" }
    }
    finally {
        Stop-ProcessSafe $coreProc
        Stop-ProcessSafe $auditProc
    }
}

function Start-Desktop {
    [void](Install-PythonRuntime)
    $npm = Assert-Npm
    Push-Location $DesktopDir
    try {
        if (-not (Test-Path -LiteralPath (Join-Path $DesktopDir "node_modules\electron\dist\electron.exe"))) {
            Write-Host "首次运行，正在按照 package-lock.json 安装桌面端依赖..." -ForegroundColor Cyan
            & $npm ci
            if ($LASTEXITCODE -ne 0) { throw "桌面端依赖安装失败。" }
        }
        & $npm run desktop
        if ($LASTEXITCODE -ne 0) { throw "桌面版启动失败。" }
    }
    finally {
        Pop-Location
    }
}

function Install-All {
    $python = Assert-Python
    Write-Host "正在安装 Python 运行与测试依赖..." -ForegroundColor Cyan
    & $python -m pip install -r (Join-Path $BackendDir "requirements-dev.txt")
    if ($LASTEXITCODE -ne 0) { throw "Python 测试依赖安装失败。" }
    Write-Host "正在安装桌面打包依赖..." -ForegroundColor Cyan
    $buildVenvDir = Join-Path $DesktopDir ".desktop-venv"
    $buildPython = Join-Path $buildVenvDir "Scripts\python.exe"
    if (-not (Test-Path -LiteralPath $buildPython)) {
        & $python -m venv $buildVenvDir
        if ($LASTEXITCODE -ne 0) { throw "桌面打包隔离环境创建失败。" }
    }
    & $buildPython -m pip install -r (Join-Path $DesktopDir "requirements-desktop.txt")
    if ($LASTEXITCODE -ne 0) { throw "桌面打包依赖安装失败。" }
    $npm = Assert-Npm
    Push-Location $DesktopDir
    try {
        & $npm ci
        if ($LASTEXITCODE -ne 0) { throw "Node.js 依赖安装失败。" }
    }
    finally {
        Pop-Location
    }
    Write-Host "全部环境安装完成。" -ForegroundColor Green
}

function Check-Environment {
    Write-Host ""
    Write-Host "[Python]" -ForegroundColor Cyan
    $python = Find-Python
    if ($python) {
        & $python --version
        & $python -m pip --version
    }
    else {
        Write-Host "未安装 Python" -ForegroundColor Red
    }

    Write-Host ""
    Write-Host "[Node.js]" -ForegroundColor Cyan
    $node = Get-Command node -ErrorAction SilentlyContinue
    try { $npm = Assert-Npm } catch { $npm = $null }
    if ($node) { & $node.Source --version } else { Write-Host "未安装 Node.js" -ForegroundColor Yellow }
    if ($npm) { & $npm --version } else { Write-Host "未安装 npm" -ForegroundColor Yellow }

    Write-Host ""
    Write-Host "[项目文件]" -ForegroundColor Cyan
    $checks = @(
        @{ Name = "核心业务服务"; Path = (Join-Path $BackendDir "app.py") },
        @{ Name = "审计通知服务"; Path = (Join-Path $BackendDir "audit_service.py") },
        @{ Name = "API 网关"; Path = (Join-Path $BackendDir "gateway.py") },
        @{ Name = "前端"; Path = (Join-Path $FrontendDir "index.html") },
        @{ Name = "桌面端"; Path = (Join-Path $DesktopDir "main.cjs") },
        @{ Name = "环境清单"; Path = (Join-Path $ProjectRoot "1、环境清单.txt") },
        @{ Name = "系统说明"; Path = (Join-Path $ProjectRoot "3、系统说明.txt") }
    )
    foreach ($check in $checks) {
        $status = if (Test-Path -LiteralPath $check.Path) { "正常" } else { "缺失" }
        Write-Host ("{0}：{1}" -f $check.Name, $status)
    }
}

function Invoke-Tests {
    $python = Assert-Python
    & $python -c "import pytest" 2>$null
    if ($LASTEXITCODE -ne 0) {
        & $python -m pip install -r (Join-Path $BackendDir "requirements-dev.txt")
        if ($LASTEXITCODE -ne 0) { throw "pytest 安装失败。" }
    }
    $previousBytecode = $env:PYTHONDONTWRITEBYTECODE
    $env:PYTHONDONTWRITEBYTECODE = "1"
    try {
        & $python -m pytest (Join-Path $BackendDir "tests") -q -p no:cacheprovider
        if ($LASTEXITCODE -ne 0) { throw "后端测试失败。" }
    }
    finally {
        $env:PYTHONDONTWRITEBYTECODE = $previousBytecode
    }
    $node = Get-Command node -ErrorAction SilentlyContinue
    if ($node) {
        & $node.Source --check (Join-Path $FrontendDir "app.js")
        & $node.Source --check (Join-Path $DesktopDir "main.cjs")
        if ($LASTEXITCODE -ne 0) { throw "JavaScript 语法检查失败。" }
    }
    Write-Host "全部测试通过。" -ForegroundColor Green
}

function Build-Desktop {
    $python = Assert-Python
    $npm = Assert-Npm
    $buildVenvDir = Join-Path $DesktopDir ".desktop-venv"
    $buildPython = Join-Path $buildVenvDir "Scripts\python.exe"
    if (-not (Test-Path -LiteralPath $buildPython)) {
        Write-Host "正在创建桌面打包隔离环境..." -ForegroundColor Cyan
        & $python -m venv $buildVenvDir
        if ($LASTEXITCODE -ne 0) { throw "桌面打包隔离环境创建失败。" }
    }
    & $buildPython -m pip install -r (Join-Path $DesktopDir "requirements-desktop.txt")
    if ($LASTEXITCODE -ne 0) { throw "桌面打包依赖安装失败。" }
    $previousPath = $env:PATH
    $env:PATH = (Split-Path -Parent $buildPython) + [IO.Path]::PathSeparator + $env:PATH
    Push-Location $DesktopDir
    try {
        & $npm ci
        if ($LASTEXITCODE -ne 0) { throw "Node.js 依赖安装失败。" }
        & $npm run dist:win
        if ($LASTEXITCODE -ne 0) { throw "桌面便携版构建失败。" }
    }
    finally {
        Pop-Location
        $env:PATH = $previousPath
    }
    Write-Host "构建完成，产物位于 desktop\release。" -ForegroundColor Green
}

function Invoke-Action([string]$SelectedAction) {
    switch ($SelectedAction) {
        "web" { Start-Web }
        "desktop" { Start-Desktop }
        "install" { Install-All; Pause-Launcher }
        "check" { Check-Environment; Pause-Launcher }
        "test" { Invoke-Tests; Pause-Launcher }
        "build" { Build-Desktop; Pause-Launcher }
    }
}

if ($Action -ne "menu") {
    try {
        Invoke-Action $Action
        exit 0
    }
    catch {
        Write-Host ""
        Write-Host ("操作失败：{0}" -f $_.Exception.Message) -ForegroundColor Red
        exit 1
    }
}

while ($true) {
    Clear-Host
    Write-Host "==================================================" -ForegroundColor Blue
    Write-Host "   高校课程项目协作与评审平台 V4.0（分布式演化版）" -ForegroundColor White
    Write-Host "==================================================" -ForegroundColor Blue
    Write-Host "  1. 启动网页版（网关 8000 + 核心 5000 + 审计 5001）"
    Write-Host "  2. 启动桌面版"
    Write-Host "  3. 安装或更新运行环境"
    Write-Host "  4. 检查环境"
    Write-Host "  5. 运行自动化测试"
    Write-Host "  6. 构建 Windows 桌面便携版"
    Write-Host "  Q. 退出"
    Write-Host "==================================================" -ForegroundColor Blue
    $choice = (Read-Host "请输入选项").Trim().ToUpperInvariant()
    if ($choice -eq "Q") { break }
    $actionMap = @{ "1" = "web"; "2" = "desktop"; "3" = "install"; "4" = "check"; "5" = "test"; "6" = "build" }
    if (-not $actionMap.ContainsKey($choice)) { continue }
    try {
        Invoke-Action $actionMap[$choice]
    }
    catch {
        Write-Host ""
        Write-Host ("操作失败：{0}" -f $_.Exception.Message) -ForegroundColor Red
        [void](Read-Host "按 Enter 键返回菜单")
    }
}