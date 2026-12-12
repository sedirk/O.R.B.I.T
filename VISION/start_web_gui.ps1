$ErrorActionPreference = "Stop"

. (Join-Path $PSScriptRoot "resolve_orbit_python.ps1")
$python = Resolve-OrbitPython

$hostName = if ($env:ORBIT_WEB_HOST) { $env:ORBIT_WEB_HOST } else { "0.0.0.0" }
$port = if ($env:ORBIT_WEB_PORT) { $env:ORBIT_WEB_PORT } else { "8765" }
$logDir = Join-Path $PSScriptRoot "logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$stdoutLog = Join-Path $logDir "web-gui.out.log"
$stderrLog = Join-Path $logDir "web-gui.err.log"

$localConfig = @{}
$localConfigPath = if ($env:ORBIT_CONFIG_FILE) { $env:ORBIT_CONFIG_FILE } else { Join-Path $PSScriptRoot "orbit_runtime.local.json" }
if (Test-Path $localConfigPath) {
    try {
        $rawConfig = Get-Content -Raw -Encoding UTF8 $localConfigPath | ConvertFrom-Json
        $configNode = if ($rawConfig.config) { $rawConfig.config } else { $rawConfig }
        foreach ($property in $configNode.PSObject.Properties) {
            if ($null -ne $property.Value -and "$($property.Value)" -ne "") {
                $localConfig[$property.Name] = "$($property.Value)"
            }
        }
    } catch {
        Write-Warning "Failed to load local GUI config: $($_.Exception.Message)"
    }
}

function Set-OrbitEnvDefault {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [AllowEmptyString()][string]$Fallback,
        [string]$ConfigKey
    )
    if (-not $ConfigKey) {
        $ConfigKey = $Name.ToLowerInvariant() -replace '^orbit_', '' -replace '^ollama_', 'ollama_' -replace '^homebox_', 'homebox_' -replace '^scale_', 'scale_' -replace '^rfid_', 'rfid_'
    }
    if ([Environment]::GetEnvironmentVariable($Name, "Process")) {
        return
    }
    if ($localConfig.ContainsKey($ConfigKey)) {
        [Environment]::SetEnvironmentVariable($Name, $localConfig[$ConfigKey], "Process")
        return
    }
    [Environment]::SetEnvironmentVariable($Name, $Fallback, "Process")
}

$env:PYTHONIOENCODING = "utf-8"
$env:PYTHONUNBUFFERED = "1"
Set-OrbitEnvDefault "OLLAMA_MODEL" "gemma3:4b" "ollama_model"
Set-OrbitEnvDefault "OLLAMA_NUM_GPU" "36" "ollama_num_gpu"
Set-OrbitEnvDefault "OLLAMA_NUM_CTX" "2048" "ollama_num_ctx"
Set-OrbitEnvDefault "OLLAMA_NUM_PREDICT" "192" "num_predict"
Set-OrbitEnvDefault "OLLAMA_TIMEOUT" "150" "ollama_timeout"
Set-OrbitEnvDefault "OLLAMA_KEEP_ALIVE" "15m" "ollama_keep_alive"
Set-OrbitEnvDefault "ORBIT_AI_TARGET" "local" "ai_target"
# Resolve service endpoints and credentials together in web_gui.py.
# Preloading a stored password here could bind it to an overridden address.
Set-OrbitEnvDefault "ORBIT_SCAN_MODE" "auto" "mode"
$env:ORBIT_SEGMENT_MAX_SIZE = if ($env:ORBIT_SEGMENT_MAX_SIZE) { $env:ORBIT_SEGMENT_MAX_SIZE } else { "960" }
$env:ORBIT_EXPOSURE_RETRY = if ($env:ORBIT_EXPOSURE_RETRY) { $env:ORBIT_EXPOSURE_RETRY } else { "1" }
$env:ORBIT_EXPOSURE_TARGET_MEAN = if ($env:ORBIT_EXPOSURE_TARGET_MEAN) { $env:ORBIT_EXPOSURE_TARGET_MEAN } else { "54" }
$env:ORBIT_EXPOSURE_HIGHLIGHT_P98 = if ($env:ORBIT_EXPOSURE_HIGHLIGHT_P98) { $env:ORBIT_EXPOSURE_HIGHLIGHT_P98 } else { "242" }
$env:ORBIT_EXPOSURE_CLIP_RATIO = if ($env:ORBIT_EXPOSURE_CLIP_RATIO) { $env:ORBIT_EXPOSURE_CLIP_RATIO } else { "0.012" }
$env:ORBIT_AI_ENHANCE = if ($env:ORBIT_AI_ENHANCE) { $env:ORBIT_AI_ENHANCE } else { "1" }
$env:ORBIT_AI_COMPOSITE_VIEW = if ($env:ORBIT_AI_COMPOSITE_VIEW) { $env:ORBIT_AI_COMPOSITE_VIEW } else { "0" }
$env:ORBIT_AI_IMAGE_MAX_SIZE = if ($env:ORBIT_AI_IMAGE_MAX_SIZE) { $env:ORBIT_AI_IMAGE_MAX_SIZE } else { if ($localConfig.ContainsKey("image_max_size")) { $localConfig["image_max_size"] } else { "0" } }
$env:ORBIT_AI_IMAGE_JPEG_QUALITY = if ($env:ORBIT_AI_IMAGE_JPEG_QUALITY) { $env:ORBIT_AI_IMAGE_JPEG_QUALITY } else { "80" }
$env:ORBIT_EXPOSURE_ROI = if ($env:ORBIT_EXPOSURE_ROI) { $env:ORBIT_EXPOSURE_ROI } else { "0" }
Set-OrbitEnvDefault "ORBIT_AUX_CAMERA_ENABLED" "1" "aux_camera_enabled"
Set-OrbitEnvDefault "ORBIT_AUX_CAMERA_INDEX" "0" "aux_camera_index"
Set-OrbitEnvDefault "ORBIT_AUX_CAMERA_BACKEND" "dshow" "aux_camera_backend"
Set-OrbitEnvDefault "ORBIT_AUX_CAMERA_WIDTH" "1280" "aux_camera_width"
Set-OrbitEnvDefault "ORBIT_AUX_CAMERA_HEIGHT" "720" "aux_camera_height"
Set-OrbitEnvDefault "ORBIT_AUX_CAMERA_AUTO_EXPOSURE" "1" "aux_camera_auto_exposure"
Set-OrbitEnvDefault "ORBIT_AUX_CAMERA_CENTER_CROP" "1" "aux_camera_center_crop"
Set-OrbitEnvDefault "ORBIT_AUX_CAMERA_WARMUP_SECONDS" "1.2" "aux_camera_warmup_seconds"
$env:ORBIT_AUX_RECAPTURE_ON_SELECTION = if ($env:ORBIT_AUX_RECAPTURE_ON_SELECTION) { $env:ORBIT_AUX_RECAPTURE_ON_SELECTION } else { "0" }
Set-OrbitEnvDefault "ORBIT_PRINT_LABELS" "1" "print_pet_labels"
Set-OrbitEnvDefault "ORBIT_WRITE_RFID" "1" "write_rfid_tags"
Set-OrbitEnvDefault "RFID_PORT" "" "rfid_port"
Set-OrbitEnvDefault "SCALE_PORT" "COM9" "scale_port"
Set-OrbitEnvDefault "SCALE_BAUD" "9600" "scale_baud"

$healthHost = if ($hostName -eq "0.0.0.0") { "127.0.0.1" } else { $hostName }
function Show-OrbitAddresses {
    $client = New-Object System.Net.WebClient
    try {
        $client.Proxy = $null
        $client.Encoding = [System.Text.Encoding]::UTF8
        $access = $client.DownloadString("http://${healthHost}:$port/api/access") | ConvertFrom-Json
        if (!$access.ok) { throw "Cannot read O.R.B.I.T. access policy." }
        Write-Host "Console: http://${healthHost}:$port"
        Write-Host "Access: $($access.mode)"
        if ($access.mode -ne "local") {
            foreach ($network in $access.networks) {
                Write-Host "LAN: $($network.url) ($($network.cidr))"
            }
        }
        if ($access.message) { Write-Warning $access.message }
    } finally {
        $client.Dispose()
    }
}

$existing = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
if ($existing) {
    Write-Host "Port $port is already in use. Checking the existing console."
    Show-OrbitAddresses
    exit 0
}

Write-Host "Starting O.R.B.I.T. Web GUI"
Write-Host "Logs:"
Write-Host "  $stdoutLog"
Write-Host "  $stderrLog"

$script = Join-Path $PSScriptRoot "web_gui.py"
$arguments = @("`"$script`"", "--host", $hostName, "--port", $port)

Start-Process `
    -FilePath $python `
    -ArgumentList $arguments `
    -WindowStyle Hidden `
    -RedirectStandardOutput $stdoutLog `
    -RedirectStandardError $stderrLog

for ($attempt = 0; $attempt -lt 15; $attempt++) {
    Start-Sleep -Milliseconds 500
    try {
        Show-OrbitAddresses
        return
    } catch {
        if ($attempt -eq 14) { throw "Console not ready. Check $stderrLog. $_" }
    }
}
