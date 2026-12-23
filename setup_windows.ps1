# Installs / updates Roblox Manager for Windows.
# Run by double-clicking "Install Roblox Manager.bat" (next to this file).
$ErrorActionPreference = "Stop"
$Src  = Split-Path -Parent $MyInvocation.MyCommand.Path
$Base = Join-Path $env:LOCALAPPDATA "RobloxManager"
$Code = Join-Path $Base "app"
$RT   = Join-Path $Base "runtime"

function Step($msg) { Write-Host "==> $msg" -ForegroundColor Cyan }

foreach ($f in "roblox_manager.py", "icon.png", "icon.ico") {
  if (-not (Test-Path (Join-Path $Src $f))) { throw "Missing $f next to this installer. Unzip the whole folder first." }
}

# 1. uv: a small tool that downloads a private copy of Python for this app.
$uv = Join-Path $env:USERPROFILE ".local\bin\uv.exe"
if (Get-Command uv -ErrorAction SilentlyContinue) { $uv = (Get-Command uv).Source }
elseif (-not (Test-Path $uv)) {
  Step "Installing uv (Python tool manager)..."
  powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex"
  if (-not (Test-Path $uv)) { throw "uv didn't install. Check your internet connection and try again." }
}

# 2. The app's own Python 3.12 (doesn't touch any other Python on this PC).
if (-not (Test-Path (Join-Path $RT "Scripts\python.exe"))) {
  Step "Creating the app's own Python 3.12..."
  New-Item -ItemType Directory -Force -Path $Base | Out-Null
  & $uv venv --python 3.12 --managed-python $RT
  if ($LASTEXITCODE -ne 0) { throw "Couldn't create Python." }
}
$Py  = Join-Path $RT "Scripts\python.exe"
$Pyw = Join-Path $RT "Scripts\pythonw.exe"

Step "Installing packages (first time takes a minute)..."
& $uv pip install --quiet --python $Py requests customtkinter pillow pywebview psutil
if ($LASTEXITCODE -ne 0) { throw "Package install failed." }

# 3. Copy the app.
Step "Copying the app..."
New-Item -ItemType Directory -Force -Path $Code | Out-Null
Copy-Item (Join-Path $Src "roblox_manager.py"), (Join-Path $Src "icon.png"), (Join-Path $Src "icon.ico") $Code -Force

$Font = Join-Path $Code "PressStart2P-Regular.ttf"
if (-not (Test-Path $Font)) {
  Step "Getting the pixel font (Press Start 2P, free OFL license)..."
  try {
    Invoke-WebRequest -UseBasicParsing -OutFile $Font `
      "https://github.com/google/fonts/raw/main/ofl/pressstart2p/PressStart2P-Regular.ttf"
  } catch { Write-Host "   (couldn't download it; the Pixel theme will use Consolas instead)" }
}

# 4. Start Menu + Desktop shortcuts.
Step "Adding Start Menu and Desktop shortcuts..."
$Shell = New-Object -ComObject WScript.Shell
$StartMenu = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Roblox Manager.lnk"
$Desktop   = Join-Path ([Environment]::GetFolderPath("Desktop")) "Roblox Manager.lnk"
foreach ($path in $StartMenu, $Desktop) {
  $lnk = $Shell.CreateShortcut($path)
  $lnk.TargetPath = $Pyw
  $lnk.Arguments = "`"$(Join-Path $Code 'roblox_manager.py')`""
  $lnk.WorkingDirectory = $Code
  $lnk.IconLocation = (Join-Path $Code "icon.ico")
  $lnk.Description = "Roblox Manager - multi-account launcher"
  $lnk.Save()
}

Write-Host ""
Write-Host "Done! Open Roblox Manager from the Desktop or Start Menu." -ForegroundColor Green
Write-Host "Tip: close all Roblox windows BEFORE opening Roblox Manager, so several can run at once."
Start-Process -FilePath $Pyw -ArgumentList "`"$(Join-Path $Code 'roblox_manager.py')`"" -WorkingDirectory $Code
