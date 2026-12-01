param(
  [switch]$NoInstall,
  [switch]$Clean
)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $root

$py = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $py)) { $py = 'python' }

if (-not $NoInstall) {
  Write-Host 'Installing the build tools (PyInstaller and pywebview)...'
  & $py -m pip install --upgrade pyinstaller pywebview
  if (-not $?) { throw 'pip install failed' }
}

$args = @('-m', 'PyInstaller', '--noconfirm', 'narezalka.spec')
if ($Clean) { $args += '--clean' }
Write-Host "Building with $py ..."
& $py @args
if (-not $?) { throw 'PyInstaller failed' }

$out = Join-Path $root 'dist\narezalka\narezalka.exe'
if (-not (Test-Path -LiteralPath $out)) { throw "Build finished but $out is missing." }
Write-Host ''
Write-Host "Ready: $out"
Write-Host 'Put the whole dist\narezalka folder in a short path (for example D:\narezalka), then run narezalka.exe.'
Write-Host 'Data, storage.json and logs appear next to the exe (or in %LOCALAPPDATA%\narezalka if that folder is read-only).'
