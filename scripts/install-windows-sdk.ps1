$ErrorActionPreference = 'Stop'

$vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
$vs = & $vswhere -latest -products '*' -property installationPath
if ($LASTEXITCODE -ne 0 -or !$vs) { throw 'Visual Studio was not found.' }
$vcVersion = (Get-Content (Join-Path $vs 'VC\Auxiliary\Build\Microsoft.VCToolsVersion.default.txt') -Raw).Trim()

# This servicing release is the SDK used by V8's current Chromium build configuration.
$sdkVersion = '10.0.28000.0'
$sdkRoot = Join-Path ${env:ProgramFiles(x86)} 'Windows Kits\10'
$sdkHeader = Join-Path $sdkRoot "Include\$sdkVersion\um\Windows.h"
$debugger = Join-Path $sdkRoot 'Debuggers\arm64\dbghelp.dll'

if (!(Test-Path $sdkHeader) -or !(Test-Path $debugger)) {
    $setup = Join-Path $env:RUNNER_TEMP 'winsdksetup.exe'
    $url = 'https://download.microsoft.com/download/78b533c3-6724-4e28-a984-b9fa93265781/KIT_BUNDLE_WINDOWSSDK_MEDIACREATION/winsdksetup.exe'
    & curl.exe --fail --location --retry 3 --silent --show-error --output $setup $url
    if ($LASTEXITCODE -ne 0) {
        throw "Windows SDK download failed ($LASTEXITCODE)."
    }
    $expected = 'e9f1bde566381355e594e2f90daf4f714eb5c7ef2c45c501ce236afe2abea300'
    if ((Get-FileHash $setup -Algorithm SHA256).Hash -ne $expected) {
        throw 'Windows SDK installer checksum mismatch.'
    }
    $signature = Get-AuthenticodeSignature $setup
    if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notmatch 'CN=Microsoft Corporation\b') {
        throw 'Windows SDK installer did not have a valid Microsoft signature.'
    }

    $log = Join-Path $env:RUNNER_TEMP 'winsdk-install.log'
    $arguments = @(
        '/quiet', '/norestart', '/log', ('"{0}"' -f $log), '/features',
        'OptionId.DesktopCPPx64', 'OptionId.DesktopCPPx86',
        'OptionId.DesktopCPParm64', 'OptionId.UWPCPP', 'OptionId.WindowsDesktopDebuggers'
    )
    $process = Start-Process -FilePath $setup -ArgumentList $arguments -Wait -PassThru
    if ($process.ExitCode -notin @(0, 3010)) {
        if (Test-Path $log) { Get-Content $log -Tail 30 }
        throw "Windows SDK installation failed ($($process.ExitCode))."
    }
}

foreach ($arch in @('x64', 'arm64', 'x86')) {
    if (!(Test-Path (Join-Path $sdkRoot "Lib\$sdkVersion\um\$arch\kernel32.lib")) -or
        !(Test-Path (Join-Path $sdkRoot "Debuggers\$arch\dbghelp.dll"))) {
        throw "Windows SDK $sdkVersion does not contain the required $arch libraries and debuggers."
    }
}
if (!(Test-Path $sdkHeader)) { throw "Windows SDK $sdkVersion headers are missing." }
Write-Host "Windows SDK $sdkVersion is available."
Write-Host "Visual C++ toolset $vcVersion at $vs"
"toolchain=$vcVersion-$sdkVersion" >> $env:GITHUB_OUTPUT
