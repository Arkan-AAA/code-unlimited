# Code Unlimited installer for Windows (PowerShell 5.1+)
#
# One-liner:
#   irm https://raw.githubusercontent.com/Arkan-AAA/code-unlimited/main/install.ps1 | iex
#
# Flags (when run as a file / with -File):
#   --version vX.Y.Z   --no-autostart   --no-path   --uninstall   --help
# Environment equivalents: CU_VERSION, CU_NO_AUTOSTART=1, CU_NO_PATH=1, CU_UNINSTALL=1

& {
  param([object[]]$ScriptArgs = @())

  $ErrorActionPreference = 'Stop'
  $ProgressPreference = 'SilentlyContinue'

  try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
  } catch { }

  $Repo = 'Arkan-AAA/code-unlimited'
  if ($env:CU_VERSION) { $Version = [string]$env:CU_VERSION } else { $Version = '' }
  $NoAutostart = ($env:CU_NO_AUTOSTART -eq '1')
  $NoPath = ($env:CU_NO_PATH -eq '1')
  $Uninstall = ($env:CU_UNINSTALL -eq '1')

  $Usage = @'
Code Unlimited installer for Windows

usage: install.ps1 [options]    (or the one-liner: irm .../install.ps1 | iex)

options:
  --version vX.Y.Z   install a specific release (default: latest)
  --no-autostart     do not create the Startup entry
  --no-path          do not modify the user PATH
  --uninstall        remove code-unlimited (OpenCode itself and chats are kept)
  -h, --help         show this help

environment equivalents:
  CU_VERSION, CU_NO_AUTOSTART=1, CU_NO_PATH=1, CU_UNINSTALL=1,
  CU_HOME, CU_DATA_HOME, CU_CONFIG_HOME, CU_BIN_DIR, CU_OPENCODE_DATA,
  CU_LISTEN_PORT, CU_USQUE_PORT, CU_CONTROL_PORT, CU_REAL_BIN
'@

  $i = 0
  while ($i -lt $ScriptArgs.Count) {
    $a = [string]$ScriptArgs[$i]
    if ($a -eq '--version') {
      if ($i + 1 -ge $ScriptArgs.Count) { throw 'install.ps1: --version needs a value (for example --version v0.1.0)' }
      $Version = [string]$ScriptArgs[$i + 1]
      $i += 2
    }
    elseif ($a -like '--version=*') {
      $Version = $a.Substring(10)
      $i += 1
    }
    elseif ($a -eq '--no-autostart') { $NoAutostart = $true; $i += 1 }
    elseif ($a -eq '--no-path') { $NoPath = $true; $i += 1 }
    elseif ($a -eq '--uninstall') { $Uninstall = $true; $i += 1 }
    elseif ($a -eq '-h' -or $a -eq '--help' -or $a -eq '/?') { Write-Host $Usage; return }
    else { throw "install.ps1: unknown option: $a" }
  }

  if ($env:CU_HOME) { $CuHome = $env:CU_HOME }
  elseif ($env:USERPROFILE) { $CuHome = $env:USERPROFILE }
  else { $CuHome = $Home }

  if ($env:CU_DATA_HOME) { $DataDir = $env:CU_DATA_HOME }
  else { $DataDir = Join-Path $CuHome '.local\share\code-unlimited' }

  $AppDir = Join-Path $DataDir 'app'
  $PythonExe = Join-Path $DataDir 'python\python.exe'

  # Offline uninstall: use the already installed embedded Python and app package.
  if ($Uninstall -and (Test-Path (Join-Path $AppDir 'code_unlimited\installer.py')) -and (Test-Path $PythonExe)) {
    & $PythonExe -m code_unlimited.installer --uninstall
    $rc = $LASTEXITCODE
    if ($rc -ne 0) { throw "code-unlimited uninstall failed (exit code $rc)" }
    return
  }

  if (-not $Version) {
    $req = [System.Net.HttpWebRequest]::Create("https://github.com/$Repo/releases/latest")
    $req.AllowAutoRedirect = $true
    $req.UserAgent = 'code-unlimited-installer'
    $resp = $req.GetResponse()
    try { $FinalUrl = $resp.ResponseUri.AbsoluteUri } finally { $resp.Close() }
    $tag = $FinalUrl.Substring($FinalUrl.LastIndexOf('/') + 1)
    if ($tag -match '^v\d') { $Version = $tag }
    else { throw 'install.ps1: could not resolve the latest GitHub release (pass --version v0.1.0)' }
  }
  else {
    if ($Version -match '^\d') { $Version = 'v' + $Version }
    if ($Version -notmatch '^v\d') { throw "install.ps1: bad --version value: $Version" }
  }

  $Ver = $Version.Substring(1)
  $Asset = "code-unlimited-$Ver.zip"
  $Base = "https://github.com/$Repo/releases/download/$Version"

  function Get-File([string]$Url, [string]$OutFile) {
    Write-Host "downloading $Url"
    Invoke-WebRequest -Uri $Url -OutFile $OutFile -UseBasicParsing
  }

  $Work = Join-Path ([System.IO.Path]::GetTempPath()) ('code-unlimited-install-' + [Guid]::NewGuid().ToString('N'))
  New-Item -ItemType Directory -Path $Work -Force | Out-Null
  try {
    Write-Host "code-unlimited installer: fetching $Asset ($Version)"
    $AssetPath = Join-Path $Work $Asset
    Get-File "$Base/$Asset" $AssetPath
    $SumsPath = Join-Path $Work 'SHA256SUMS'
    Get-File "$Base/SHA256SUMS" $SumsPath

    $Expected = $null
    foreach ($line in (Get-Content -Path $SumsPath)) {
      if ($line -match '^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$') {
        if ($Matches[2] -eq $Asset) { $Expected = $Matches[1].ToLowerInvariant(); break }
      }
    }
    if (-not $Expected) { throw "install.ps1: $Asset is not listed in SHA256SUMS" }
    $Actual = (Get-FileHash -Algorithm SHA256 -Path $AssetPath).Hash.ToLowerInvariant()
    if ($Actual -ne $Expected) {
      throw "install.ps1: SHA-256 mismatch for $Asset (expected $Expected, got $Actual)"
    }

    $SrcDir = Join-Path $Work 'src'
    Expand-Archive -Path $AssetPath -DestinationPath $SrcDir -Force
    if (-not (Test-Path (Join-Path $SrcDir 'code_unlimited\installer.py'))) {
      throw 'install.ps1: unexpected archive layout (code_unlimited/installer.py is missing)'
    }

    $Machine = $env:PROCESSOR_ARCHITECTURE
    if ($env:PROCESSOR_ARCHITEW6432) { $Machine = $env:PROCESSOR_ARCHITEW6432 }
    $Machine = ([string]$Machine).ToUpperInvariant()
    if ($Machine -eq 'AMD64') { $Arch = 'amd64' }
    elseif ($Machine -eq 'ARM64') { $Arch = 'arm64' }
    else { throw "install.ps1: unsupported CPU architecture: $Machine" }

    $PyVersion = '3.13.9'
    $PyShaMap = @{
      'amd64' = '91d828c2da3a029b41699e918674a0cb379c02cf20dab9c501306885f837402a'
      'arm64' = 'cba392bd5c7aed68b26d1b523822cc3d80802c085481dfde79262ebfc7179d26'
    }
    $PyUrl = "https://www.python.org/ftp/python/$PyVersion/python-$PyVersion-embed-$Arch.zip"
    $PyZip = Join-Path $Work 'python-embed.zip'
    Get-File $PyUrl $PyZip
    $PyActual = (Get-FileHash -Algorithm SHA256 -Path $PyZip).Hash.ToLowerInvariant()
    if ($PyActual -ne $PyShaMap[$Arch]) {
      throw "install.ps1: SHA-256 mismatch for the embedded Python (got $PyActual)"
    }
    $PyDir = Join-Path $Work 'pyboot'
    Expand-Archive -Path $PyZip -DestinationPath $PyDir -Force
    $BootPy = Join-Path $PyDir 'python.exe'

    if ($Uninstall) {
      $InstallerArgs = @('--uninstall')
    }
    else {
      $InstallerArgs = @('--source', $SrcDir)
      if ($NoAutostart) { $InstallerArgs += '--no-autostart' }
      if ($NoPath) { $InstallerArgs += '--no-path' }
    }
    $BootCode = 'import sys; sys.path.insert(0, sys.argv[1]); from code_unlimited.installer import main; sys.exit(main(sys.argv[2:]))'
    & $BootPy -c $BootCode $SrcDir @InstallerArgs
    $rc = $LASTEXITCODE
    if ($rc -ne 0) { throw "code-unlimited installer failed (exit code $rc)" }
  }
  finally {
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $Work
  }
} $args
