#requires -Version 7.2
# Inventory the 64-bit system components without starting a recorder or a TLS connection.
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
if ([Runtime.InteropServices.RuntimeInformation]::ProcessArchitecture -ne 'X64' -or !$IsWindows) {
    throw 'Run the x64 edition of PowerShell on Windows.'
}
$system = [Environment]::SystemDirectory

function Get-MediaFile([string]$role, [string]$path, [string]$registration) {
    if (!$path) {
        throw "Missing registration for $role"
    }
    $path = [Environment]::ExpandEnvironmentVariables($path.Trim('"'))
    if (![IO.Path]::IsPathFullyQualified($path) -or [IO.Path]::GetDirectoryName($path) -ne $system) {
        throw "Unexpected system component location for $role"
    }
    $file = Get-Item -LiteralPath $path
    if ($file.Extension -ne '.dll' -or $file.VersionInfo.CompanyName -ne 'Microsoft Corporation') {
        throw "Unexpected file metadata for $role"
    }
    [ordered]@{
        role = $role
        registration = $registration
        dll = $file.Name.ToLowerInvariant()
        version = $file.VersionInfo.FileVersionRaw.ToString()
        sha256 = (Get-FileHash -Algorithm SHA256 -LiteralPath $file.FullName).Hash.ToLowerInvariant()
    }
}

# CMSH264EncoderMFT, AACMFTEncoder and MMDeviceEnumerator in the Windows SDK.
$classes = [ordered]@{
    h264 = '{6ca50344-051a-4ded-9779-a43305165e35}'
    aac = '{93af0c51-2275-45d2-a35b-f2ba21caed00}'
    audio_devices = '{bcde0395-e52f-467c-8e3d-c4579291692e}'
}
$components = @(
    foreach ($entry in $classes.GetEnumerator()) {
        $key = "HKEY_LOCAL_MACHINE\SOFTWARE\Classes\CLSID\$($entry.Value)\InprocServer32"
        Get-MediaFile $entry.Key ([Microsoft.Win32.Registry]::GetValue($key, '', $null)) $entry.Value
    }
    Get-MediaFile 'media_foundation' (Join-Path $system 'mfplat.dll') 'import'
    Get-MediaFile 'graphics' (Join-Path $system 'd3d11.dll') 'import'
    Get-MediaFile 'tls_candidate' (Join-Path $system 'schannel.dll') 'candidate'
)
$os = Get-CimInstance -ClassName Win32_OperatingSystem -Property Caption, Version
[ordered]@{
    os = $os.Caption
    version = $os.Version
    arch = 'x64'
    components = $components
} | ConvertTo-Json -Depth 4 -Compress
