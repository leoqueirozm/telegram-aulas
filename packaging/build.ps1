param(
    [string]$Python = '.venv\Scripts\python.exe',
    [string]$Iscc = '',
    [string]$SigningCertificate = ''
)

$ErrorActionPreference = 'Stop'
$project = Split-Path -Parent $PSScriptRoot
Push-Location -LiteralPath $project
try {
    $version = & $Python -c 'from core import VERSION; print(VERSION)'
    if ($LASTEXITCODE) { throw 'Falha ao consultar a versão.' }
    $options = @('--noconfirm', '--onedir', '--add-data', 'migrations:migrations')
    & $Python -m PyInstaller @options --windowed --name TelegramAulas app.py
    if ($LASTEXITCODE) { throw 'Falha na compilação do aplicativo Windows.' }
    & $Python -m PyInstaller @options --console --name TelegramAulasCLI cli.py
    if ($LASTEXITCODE) { throw 'Falha na compilação da CLI.' }
    if ($SigningCertificate) {
        foreach ($exe in 'dist\TelegramAulas\TelegramAulas.exe', 'dist\TelegramAulasCLI\TelegramAulasCLI.exe') {
            & signtool.exe sign /sha1 $SigningCertificate /fd SHA256 /tr http://timestamp.digicert.com /td SHA256 $exe
            if ($LASTEXITCODE) { throw "Falha na assinatura de $exe." }
        }
    }
    $artifacts = @("dist\TelegramAulas-$version-windows-x64.zip")
    Compress-Archive -LiteralPath 'dist\TelegramAulas','dist\TelegramAulasCLI' -DestinationPath $artifacts[0] -Force
    if ($Iscc) {
        & $Iscc "/DAppVersion=$version" 'packaging\installer.iss'
        if ($LASTEXITCODE) { throw 'Falha na compilação do instalador Inno Setup.' }
        $installer = "dist\TelegramAulas-$version-setup.exe"
        if ($SigningCertificate) {
            & signtool.exe sign /sha1 $SigningCertificate /fd SHA256 /tr http://timestamp.digicert.com /td SHA256 $installer
            if ($LASTEXITCODE) { throw 'Falha na assinatura do instalador.' }
        }
        $artifacts += $installer
    }
    Get-FileHash -Algorithm SHA256 -LiteralPath $artifacts | ForEach-Object {
        '{0}  {1}' -f $_.Hash.ToLowerInvariant(), (Split-Path -Leaf $_.Path)
    } | Set-Content -Encoding Ascii -LiteralPath 'dist\SHA256SUMS.txt'
}
finally {
    Pop-Location
}
