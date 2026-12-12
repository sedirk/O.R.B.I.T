function Resolve-OrbitPython {
    if ($env:ORBIT_PYTHON) {
        if (-not (Test-Path -LiteralPath $env:ORBIT_PYTHON -PathType Leaf)) {
            throw "ORBIT_PYTHON does not point to a Python executable."
        }
        return (Resolve-Path -LiteralPath $env:ORBIT_PYTHON).Path
    }
    $prefixes = @()
    if ($env:CONDA_PREFIX -and $env:CONDA_DEFAULT_ENV -eq "orbit") {
        $prefixes += $env:CONDA_PREFIX
    }
    if (Get-Command conda -ErrorAction SilentlyContinue) {
        $info = conda env list --json | ConvertFrom-Json
        $prefixes += $info.envs | Where-Object { (Split-Path -Path $_ -Leaf) -eq "orbit" }
    }
    $prefixes += Join-Path $env:USERPROFILE ".conda\envs\orbit"
    foreach ($prefix in $prefixes) {
        if (-not $prefix) { continue }
        $python = Join-Path $prefix "python.exe"
        if (Test-Path -LiteralPath $python -PathType Leaf) { return $python }
    }
    throw "Create the orbit environment with conda env create -f environment.yml, or set ORBIT_PYTHON."
}
