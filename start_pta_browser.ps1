$ErrorActionPreference = 'Stop'

try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}

$root = $PSScriptRoot
$candidates = @(
    'C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe',
    'C:\Program Files\Microsoft\Edge\Application\msedge.exe',
    (Join-Path $env:LOCALAPPDATA 'Microsoft\Edge\Application\msedge.exe')
)
$edge = $candidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
if (-not $edge) {
    Write-Host '[ERROR] 找不到 Edge，请确认 Edge 已安装。'
    exit 1
}

$profile = Join-Path $root 'pta_edge_profile'
$port = 9222
$url = 'https://pintia.cn/home'
$cdp = 'http://127.0.0.1:9222/json/version'

if (-not (Test-Path -LiteralPath $profile)) {
    New-Item -ItemType Directory -Path $profile -Force | Out-Null
}

function Test-Cdp {
    try {
        [void](Invoke-RestMethod -Uri $cdp -TimeoutSec 2)
        return $true
    } catch {
        return $false
    }
}

if (Test-Cdp) {
    Write-Host '专用 Edge 已经在运行（9222），正在新标签页打开 PTA 首页...'
    try {
        $encoded = [uri]::EscapeDataString($url)
        [void](Invoke-RestMethod -Method Put -Uri ("http://127.0.0.1:9222/json/new?$encoded") -TimeoutSec 5)
        Write-Host '已打开 PTA 首页。请登录后进入对应题型页面。'
    } catch {
        Write-Host '专用 Edge 已在运行，但无法自动新开标签；请手动切到 PTA 首页。'
    }
    exit 0
}

Write-Host '正在打开专用 PTA 调试浏览器...'
Write-Host "配置目录：$profile"
Write-Host '第一次需要在这个 Edge 里手动登录 PTA；登录状态会保存在专用配置中，不保存密码。'
Write-Host ''

$args = @(
    "--remote-debugging-port=$port",
    '--remote-allow-origins=*',
    "--user-data-dir=$profile",
    '--no-first-run',
    '--no-default-browser-check',
    '--new-window',
    $url
)

try {
    $proc = Start-Process -FilePath $edge -ArgumentList $args -PassThru
} catch {
    Write-Host ('[ERROR] 启动 Edge 失败：' + $_.Exception.Message)
    exit 1
}

$ok = $false
for ($i = 0; $i -lt 30; $i++) {
    Start-Sleep -Milliseconds 500
    if (Test-Cdp) {
        $ok = $true
        break
    }
}

if ($ok) {
    Write-Host '专用 Edge 已启动，调试端口 9222 正常。'
    Write-Host '请在专用 Edge 里登录 PTA、打开对应题型页面，然后回控制台选模式并按 F8。'
    exit 0
}

Write-Host '[ERROR] Edge 进程已启动，但 9222 调试端口没有起来。'
Write-Host '常见原因：专用 Edge 已经有一个窗口开着，但不是用调试参数启动的。'
Write-Host '请关闭所有使用 pta_edge_profile 的 Edge 窗口，再双击 start_pta_browser.cmd。'
Write-Host ("Edge 进程 ID：" + $proc.Id)
exit 1