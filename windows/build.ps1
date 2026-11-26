# Build CloakTunnel for Windows.
#   powershell -ExecutionPolicy Bypass -File windows\build.ps1
# Needs Python 3.11+ from python.org (with the "py" launcher). Produces:
#   dist\CloakTunnel\CloakTunnel.exe   (portable app folder)
#   dist\CloakTunnel-<version>-windows-x64.zip
#   dist\CloakTunnel-<version>-setup.exe       (only if Inno Setup 6 is installed)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

$Version = (Select-String -Path "cloaktunnel\__init__.py" -Pattern 'VERSION = "(.+)"').Matches[0].Groups[1].Value
$Name = "CloakTunnel"

# Native commands don't throw on failure: stop on a non-zero exit code.
function Invoke-Checked {
    & $args[0] $args[1..($args.Count - 1)]
    if ($LASTEXITCODE -ne 0) { throw "Failed (exit $LASTEXITCODE): $($args -join ' ')" }
}

if (-not (Test-Path ".venv-win")) { Invoke-Checked py -3 -m venv .venv-win }
Invoke-Checked .\.venv-win\Scripts\python.exe -m pip install --quiet --upgrade pip
Invoke-Checked .\.venv-win\Scripts\python.exe -m pip install -r windows\requirements.txt

# VPN mode components, pinned by SHA-256. Fetched once into windows\vendor.
#   hev-socks5-tunnel (MIT): https://github.com/heiher/hev-socks5-tunnel
#   Wintun (signed driver DLL, WireGuard LLC): https://www.wintun.net
$Vendor = "windows\vendor"
$Deps = @(
    @{ Url = "https://github.com/heiher/hev-socks5-tunnel/releases/download/2.20.0/hev-socks5-tunnel-win-x64.zip"
       Sha256 = "34fb2bef8000c2c6f948694caeaaf90ee0c307a124e8e436485953804b06c99d"
       Files = @{ "hev-socks5-tunnel\hev-socks5-tunnel.exe" = "hev-socks5-tunnel.exe" } },
    @{ Url = "https://www.wintun.net/builds/wintun-0.14.1.zip"
       Sha256 = "07c256185d6ee3652e09fa55c0b673e2624b565e02c4b9091c79ca7d2f24ef51"
       Files = @{ "wintun\bin\amd64\wintun.dll" = "wintun.dll" } }
)
foreach ($Dep in $Deps) {
    if (-not ($Dep.Files.Values | Where-Object { -not (Test-Path "$Vendor\$_") })) { continue }
    $Tmp = Join-Path ([IO.Path]::GetTempPath()) ([IO.Path]::GetRandomFileName())
    New-Item -ItemType Directory $Tmp | Out-Null
    try {
        Write-Host "Downloading $($Dep.Url)"
        Invoke-Checked curl.exe -sSLf --max-time 300 -o "$Tmp\dep.zip" $Dep.Url  # curl ignores a stale system proxy
        $Hash = (Get-FileHash "$Tmp\dep.zip" -Algorithm SHA256).Hash.ToLower()
        if ($Hash -ne $Dep.Sha256) { throw "Checksum mismatch for $($Dep.Url): $Hash" }
        Expand-Archive "$Tmp\dep.zip" "$Tmp\x"
        New-Item -ItemType Directory -Force $Vendor | Out-Null
        foreach ($From in $Dep.Files.Keys) { Copy-Item "$Tmp\x\$From" "$Vendor\$($Dep.Files[$From])" -Force }
    } finally {
        Remove-Item -Recurse -Force $Tmp
    }
}
if ((Get-AuthenticodeSignature "$Vendor\wintun.dll").Status -ne "Valid") { throw "wintun.dll is not validly signed" }

Invoke-Checked .\.venv-win\Scripts\pyinstaller.exe --noconfirm --clean --windowed `
    --name $Name `
    --paths $Root `
    --icon windows\app.ico `
    --add-data "data\icons;data\icons" `
    --add-data "$Vendor;vendor" `
    --collect-submodules asyncssh `
    --hidden-import PySide6.QtSvg --hidden-import PySide6.QtNetwork `
    --exclude-module gi --exclude-module cloaktunnel.app --exclude-module cloaktunnel.sysproxy `
    --exclude-module tkinter `
    --distpath dist --workpath build `
    windows\launcher.pyw

$Zip = "dist\CloakTunnel-$Version-windows-x64.zip"
if (Test-Path $Zip) { Remove-Item $Zip }
Compress-Archive -Path "dist\$Name" -DestinationPath $Zip
Write-Host "Built: dist\$Name\$Name.exe"
Write-Host "Zip:   $Zip"

$Iscc = @("${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe", "$env:ProgramFiles\Inno Setup 6\ISCC.exe",
          "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe") | Where-Object { Test-Path $_ } | Select-Object -First 1
if ($Iscc) {
    Invoke-Checked $Iscc "/DAppVersion=$Version" windows\installer.iss
    Write-Host "Installer: dist\CloakTunnel-$Version-setup.exe"
} else {
    Write-Host "Inno Setup 6 not found: skipped the installer (the zip is portable)."
}
