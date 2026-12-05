<#
.SYNOPSIS
    Sign the Windows binaries with signtool, against a Certum SimplySign key.

.DESCRIPTION
    This is the counterpart of contrib/build-wine/sign.sh, which cannot be
    used here: it drives osslsigncode from a certificate and key file, and a
    SimplySign key is not a file. The key lives in Certum's cloud HSM and is
    reached through the SimplySign Desktop client, which presents it as a
    virtual smart card in the Windows certificate store. signtool then signs
    against it by thumbprint.

    That also means signing cannot run on a hosted CI runner: SimplySign
    Desktop has to be installed and logged in, with a one-time code from the
    phone app, and the session is per-login. So the GitHub Actions build
    publishes Windows binaries unsigned, and they are signed here.

    If the SimplySign session has expired, signtool does not fail: the client
    raises a login window and signtool waits on it indefinitely. This script
    checks the certificate is reachable first, and puts a timeout around each
    signing call, so a lapsed session is reported rather than hung on.

.PARAMETER Path
    Folder holding the unsigned binaries. Searched recursively for *.exe.

.PARAMETER Thumbprint
    SHA1 thumbprint of the signing certificate. Omit it and the script lists
    the code-signing certificates it can see, with their thumbprints.

.PARAMETER TimestampUrl
    RFC 3161 timestamp service. Defaults to Certum's.

.PARAMETER SignTool
    Path to signtool.exe. Found in the Windows SDK if not given.

.EXAMPLE
    .\sign-windows.ps1 -Path C:\Users\craig\win-signing -Thumbprint 6E05...0B55
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string] $Path,
    [string] $Thumbprint = $env:WIN_SIGN_THUMBPRINT,
    [string] $TimestampUrl = 'http://time.certum.pl',
    [string] $SignTool = $env:SIGNTOOL,
    [int] $TimeoutSeconds = 120
)

$ErrorActionPreference = 'Stop'

function Find-SignTool {
    if ($SignTool) {
        if (-not (Test-Path $SignTool)) { throw "signtool not found at $SignTool" }
        return $SignTool
    }
    $roots = @(
        "${env:ProgramFiles(x86)}\Windows Kits\10\bin",
        "${env:ProgramFiles}\Windows Kits\10\bin"
    ) | Where-Object { Test-Path $_ }
    $found = foreach ($root in $roots) {
        Get-ChildItem -Path $root -Recurse -Filter signtool.exe -ErrorAction SilentlyContinue |
            Where-Object { $_.FullName -match '\\x64\\' }
    }
    # highest SDK version wins
    $best = $found | Sort-Object { $_.FullName } -Descending | Select-Object -First 1
    if (-not $best) {
        throw "Could not find signtool.exe. Install the Windows SDK, or pass -SignTool."
    }
    return $best.FullName
}

function Show-AvailableCerts {
    Write-Host ""
    Write-Host "Code-signing certificates visible in CurrentUser\My:" -ForegroundColor Cyan
    $certs = Get-ChildItem Cert:\CurrentUser\My |
        Where-Object { $_.EnhancedKeyUsageList.FriendlyName -contains 'Code Signing' }
    if (-not $certs) {
        Write-Host "  (none)" -ForegroundColor Yellow
        Write-Host ""
        Write-Host "If you expected one here, open SimplySign Desktop and log in." -ForegroundColor Yellow
        Write-Host "The certificate only appears while a session is active." -ForegroundColor Yellow
        return
    }
    foreach ($c in $certs) {
        $hasKey = if ($c.HasPrivateKey) { "private key" } else { "NO PRIVATE KEY" }
        Write-Host ("  {0}`n     {1}`n     expires {2:yyyy-MM-dd}, {3}" -f `
            $c.Thumbprint, $c.Subject, $c.NotAfter, $hasKey)
    }
}

# ---- the certificate must be reachable before we start -------------------

if (-not $Thumbprint) {
    Write-Host "No -Thumbprint given (and WIN_SIGN_THUMBPRINT is not set)." -ForegroundColor Yellow
    Show-AvailableCerts
    exit 1
}

$Thumbprint = $Thumbprint -replace '\s', ''
$cert = Get-ChildItem Cert:\CurrentUser\My |
    Where-Object { $_.Thumbprint -eq $Thumbprint }

if (-not $cert) {
    Write-Host "Certificate $Thumbprint is not in CurrentUser\My." -ForegroundColor Red
    Write-Host "With SimplySign, that usually means the session is not open." -ForegroundColor Red
    Write-Host "Start SimplySign Desktop and log in, then run this again." -ForegroundColor Red
    Show-AvailableCerts
    exit 1
}
if (-not $cert.HasPrivateKey) {
    throw "Certificate $Thumbprint has no private key available; signing would fail."
}
if ($cert.NotAfter -lt (Get-Date)) {
    throw "Certificate expired on $($cert.NotAfter.ToString('yyyy-MM-dd'))."
}
$daysLeft = [int]($cert.NotAfter - (Get-Date)).TotalDays
if ($daysLeft -lt 30) {
    Write-Host "Certificate expires in $daysLeft days ($($cert.NotAfter.ToString('yyyy-MM-dd')))." -ForegroundColor Yellow
}

$st = Find-SignTool
Write-Host "signtool:    $st"
Write-Host "certificate: $($cert.Subject)"
Write-Host "expires:     $($cert.NotAfter.ToString('yyyy-MM-dd'))"
Write-Host "timestamp:   $TimestampUrl"
Write-Host ""

if (-not (Test-Path $Path)) { throw "No such folder: $Path" }
$binaries = @(Get-ChildItem -Path $Path -Recurse -Filter *.exe -File)
if ($binaries.Count -eq 0) { throw "No .exe files under $Path" }
Write-Host "Found $($binaries.Count) binaries to sign."
Write-Host ""

# ---- sign ----------------------------------------------------------------

function Invoke-WithTimeout([string] $exe, [string[]] $argv, [int] $seconds) {
    # A lapsed SimplySign session makes signtool block on a login window
    # rather than return, so never wait on it forever.
    $p = Start-Process -FilePath $exe -ArgumentList $argv -NoNewWindow -PassThru
    if (-not $p.WaitForExit($seconds * 1000)) {
        try { $p.Kill() } catch { }
        throw ("signtool did not return within $seconds seconds. A SimplySign " +
               "login prompt may be waiting for input; check for it, or " +
               "re-open the session.")
    }
    return $p.ExitCode
}

$failed = @()
foreach ($bin in $binaries) {
    Write-Host "Signing $($bin.Name) ..."
    $code = Invoke-WithTimeout $st @(
        'sign',
        '/fd', 'SHA256',
        '/td', 'SHA256',
        '/sha1', $Thumbprint,
        '/tr', $TimestampUrl,
        $bin.FullName
    ) $TimeoutSeconds
    if ($code -ne 0) {
        Write-Host "  FAILED (exit $code)" -ForegroundColor Red
        $failed += $bin.FullName
    }
}

if ($failed.Count -gt 0) {
    Write-Host ""
    Write-Host "$($failed.Count) binaries failed to sign:" -ForegroundColor Red
    $failed | ForEach-Object { Write-Host "  $_" -ForegroundColor Red }
    exit 1
}

# ---- verify --------------------------------------------------------------
# /pa checks it against the Authenticode policy a user's machine applies,
# which is the thing that actually matters.

Write-Host ""
Write-Host "Verifying ..." -ForegroundColor Cyan
$badVerify = @()
foreach ($bin in $binaries) {
    $code = Invoke-WithTimeout $st @('verify', '/pa', '/v', $bin.FullName) $TimeoutSeconds
    if ($code -ne 0) { $badVerify += $bin.FullName }
}

if ($badVerify.Count -gt 0) {
    Write-Host ""
    Write-Host "$($badVerify.Count) binaries failed verification:" -ForegroundColor Red
    $badVerify | ForEach-Object { Write-Host "  $_" -ForegroundColor Red }
    exit 1
}

Write-Host ""
Write-Host "All $($binaries.Count) binaries signed and verified." -ForegroundColor Green
Write-Host ""
Write-Host "SHA256 of the signed binaries:" -ForegroundColor Cyan
Get-FileHash -Algorithm SHA256 $binaries.FullName |
    ForEach-Object { "{0}  {1}" -f $_.Hash.ToLower(), (Split-Path $_.Path -Leaf) }
