$ErrorActionPreference = 'Stop'
Push-Location $PSScriptRoot
try {
    foreach ($directory in @('.venv', 'venv')) {
        $candidate = Join-Path $directory 'Scripts/python.exe'
        if (Test-Path -LiteralPath $candidate -PathType Leaf) {
            & (Resolve-Path -LiteralPath $candidate).Path run.py @args
            exit $LASTEXITCODE
        }
    }
    if (Get-Command py -ErrorAction SilentlyContinue) {
        py -3 run.py @args
    } else {
        python run.py @args
    }
    exit $LASTEXITCODE
} finally {
    Pop-Location
}
