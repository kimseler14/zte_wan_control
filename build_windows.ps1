# Build and optionally install ZTE WAN Control (Windows System Tray EXE)
param(
    [switch]$Install,
    [switch]$StartAfterInstall
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $RepoRoot

Write-Host "[*] Generating application icon..."
python make_icon.py

Write-Host "[*] Building ZTEWanControl.exe with PyInstaller..."
pyinstaller --noconfirm --clean `
    --onefile --windowed `
    --name ZTEWanControl `
    --icon assets/zte_wan.ico `
    --manifest windows.manifest `
    --hidden-import pystray._win32 `
    --hidden-import PIL._tkinter_finder `
    --hidden-import PIL.ImageTk `
    zte_wan_control.py

if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller build failed with exit code $LASTEXITCODE"
}

$BuiltExe = Join-Path $RepoRoot "dist\ZTEWanControl.exe"
if (-not (Test-Path $BuiltExe)) {
    throw "Expected output not found: $BuiltExe"
}
Write-Host "[+] Built: $BuiltExe"

if ($Install) {
    $InstallDir = Join-Path $env:LOCALAPPDATA "ZTEWanControl"
    New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
    $InstalledExe = Join-Path $InstallDir "ZTEWanControl.exe"

    # Stop running instance before overwriting
    Get-Process -Name "ZTEWanControl" -ErrorAction SilentlyContinue | Stop-Process -Force
    Start-Sleep -Milliseconds 500

    Copy-Item -Path $BuiltExe -Destination $InstalledExe -Force
    Write-Host "[+] Installed to: $InstalledExe"

    # Create Start Menu and Desktop shortcuts
    $WshShell = New-Object -ComObject WScript.Shell
    $StartMenuLnk = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\ZTE WAN Control.lnk"
    $DesktopDir = [Environment]::GetFolderPath("Desktop")
    $DesktopLnk = Join-Path $DesktopDir "ZTE WAN Control.lnk"

    foreach ($lnkPath in @($StartMenuLnk, $DesktopLnk)) {
        $sc = $WshShell.CreateShortcut($lnkPath)
        $sc.TargetPath = $InstalledExe
        $sc.WorkingDirectory = $InstallDir
        $sc.IconLocation = "$InstalledExe,0"
        $sc.Description = "ZTE WAN Control (System Tray)"
        $sc.Save()
        Write-Host "[+] Created shortcut: $lnkPath"
    }

    # Register Windows Startup (HKCU Run)
    $RunKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
    Set-ItemProperty -Path $RunKey -Name "ZTEWanControl" -Value "`"$InstalledExe`" --minimized"
    Write-Host "[+] Registered startup entry in $RunKey"

    if ($StartAfterInstall) {
        Start-Process -FilePath $InstalledExe -WorkingDirectory $InstallDir
        Write-Host "[+] Started $InstalledExe"
    }
}
