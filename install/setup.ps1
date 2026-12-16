<#
  Macro Studio installer / updater for Windows.

  Run through "MacroStudio-Setup.bat" (double-click it). The same file installs the first time and
  updates every time after that. It:
    * finds Python 3.10+ (installs Python 3.12 for the current user if there is none)
    * downloads the latest Macro Studio from GitHub
    * swaps the program files in safely (the previous version is kept and restored if anything fails)
    * installs / updates the Python packages only when requirements.txt changed
    * installs Tesseract OCR for "Search for text" steps (winget, or the official installer from GitHub)
    * creates "Macro Studio" and "Update Macro Studio" shortcuts (Start menu + desktop)

  Your macros are NOT in the program folder, so updates never touch them:
    program        %LOCALAPPDATA%\MacroStudio\app        (replaced on every update)
    python env     %LOCALAPPDATA%\MacroStudio\venv
    your macros    Documents\Macro Studio                 (never modified by this script)
    settings       %APPDATA%\MacroStudio\settings.json    (never modified by this script)
  If the old program folder contains files that are not part of Macro Studio (for example macros you
  saved there), they are copied to "Documents\Macro Studio\Recovered from program folder" first.

  Works with Windows PowerShell 5.1 (built into Windows 10/11) and PowerShell 7.
#>
param(
    [switch]$Force,                 # reinstall even when already up to date
    [int]$WaitPid = 0,              # wait for this process (the running app) to exit first
    [switch]$Relaunch,              # start Macro Studio when done
    [switch]$Quiet,                 # no questions, no "press Enter" at the end
    [string]$Ref = "main",          # branch, tag or commit to install
    [string]$Repo = "nirvairkataria/macro-studio",
    [string]$Root = "",             # install folder (default %LOCALAPPDATA%\MacroStudio)
    [string]$MacroDir = "",         # macros folder (default Documents\Macro Studio)
    [string]$Python = "",           # use this python.exe instead of searching
    [string]$ZipFile = "",          # install from a local zip instead of downloading (testing / offline)
    [switch]$NoShortcuts,
    [switch]$SkipPip,               # testing: don't install packages
    # Text recognition (Tesseract OCR) for "Search for text" steps:
    #   auto = install it unless it was turned down before (default), yes = install / repair now,
    #   no = don't install it (remembered).
    [ValidateSet("auto", "ask", "yes", "no")][string]$Ocr = "auto",
    [switch]$OcrOnly                # only install / repair OCR, don't touch the program files
)

$ErrorActionPreference = "Stop"
$OnWindows = ($env:OS -eq "Windows_NT")
try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 } catch { }
$ProgressPreference = "SilentlyContinue"     # Invoke-WebRequest is very slow with the progress bar

function Short($v) { if ("$v" -match '^[0-9a-f]{40}$') { return "$v".Substring(0, 7) } return "$v" }
function Say($msg, $color = "Gray") { Write-Host $msg -ForegroundColor $color }
function Step($msg) { Write-Host ""; Write-Host "== $msg" -ForegroundColor Cyan }
function Done-Exit($code) {
    if (-not $Quiet) { Write-Host ""; Read-Host "Press Enter to close" | Out-Null }
    exit $code
}

if (-not $Root) {
    $base = if ($env:LOCALAPPDATA) { $env:LOCALAPPDATA } else { Join-Path $HOME ".local/share" }
    $Root = Join-Path $base "MacroStudio"
}
if (-not $MacroDir) {
    $docs = [Environment]::GetFolderPath("MyDocuments")
    if (-not $docs) { $docs = $HOME }
    $MacroDir = Join-Path $docs "Macro Studio"
}
$App = Join-Path $Root "app"
$Prev = Join-Path $Root "app.previous"
$Venv = Join-Path $Root "venv"
$VersionFile = Join-Path $App "VERSION.json"
$OptionsFile = Join-Path $Root "options.json"
$Bin = if ($OnWindows) { "Scripts" } else { "bin" }
$VenvPy = Join-Path (Join-Path $Venv $Bin) $(if ($OnWindows) { "python.exe" } else { "python" })
$VenvPyw = Join-Path (Join-Path $Venv $Bin) $(if ($OnWindows) { "pythonw.exe" } else { "python" })

Say ""
Say "  Macro Studio setup" White
Say "  program: $App"
Say "  macros:  $MacroDir   (left untouched)"

New-Item -ItemType Directory -Force -Path $Root, $MacroDir | Out-Null
$options = @{}
if (Test-Path $OptionsFile) {
    try { (Get-Content $OptionsFile -Raw | ConvertFrom-Json).PSObject.Properties | ForEach-Object { $options[$_.Name] = $_.Value } } catch { }
}

# --------------------------------------------------------------------------- OCR (Tesseract)
$TesseractFallbackUrl = "https://github.com/UB-Mannheim/tesseract/releases/download/v5.4.0.20240606/tesseract-ocr-w64-setup-5.4.0.20240606.exe"
function Find-Tesseract {
    $c = @()
    if ($env:ProgramFiles) { $c += Join-Path $env:ProgramFiles "Tesseract-OCR\tesseract.exe" }
    if (${env:ProgramFiles(x86)}) { $c += Join-Path ${env:ProgramFiles(x86)} "Tesseract-OCR\tesseract.exe" }
    if ($env:LOCALAPPDATA) { $c += Join-Path $env:LOCALAPPDATA "Programs\Tesseract-OCR\tesseract.exe" }
    foreach ($p in $c) { if (Test-Path $p) { return $p } }
    $cmd = Get-Command tesseract -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    return $null
}
function Get-TesseractInstallerUrl {
    # newest official Windows build from the UB-Mannheim releases (the build Tesseract's docs point to)
    try {
        $rel = Invoke-RestMethod -UseBasicParsing -Headers @{ "User-Agent" = "MacroStudio-setup" } `
               "https://api.github.com/repos/UB-Mannheim/tesseract/releases/latest"
        $a = @($rel.assets | Where-Object { $_.name -match 'w64.*setup.*\.exe$' }) | Select-Object -First 1
        if ($a) { return $a.browser_download_url }
    } catch { }
    return $TesseractFallbackUrl
}
function Install-Tesseract {
    # Returns the path of tesseract.exe, or $null. Never throws: OCR is optional.
    $t = Find-Tesseract
    if ($t) { Say "Tesseract OCR found: $t"; return $t }
    if (-not $OnWindows) { Say "Tesseract OCR not found - install it with your package manager (e.g. apt install tesseract-ocr)." Yellow; return $null }
    try {
        if (Get-Command winget -ErrorAction SilentlyContinue) {
            Say "Installing Tesseract OCR with winget (Windows may ask for permission)..."
            & winget install -e --id UB-Mannheim.TesseractOCR --silent --accept-package-agreements --accept-source-agreements | Out-Host
            $t = Find-Tesseract
            if ($t) { return $t }
            Say "winget did not finish the job - trying the official installer instead." Yellow
        }
        $url = Get-TesseractInstallerUrl
        $exe = Join-Path ([IO.Path]::GetTempPath()) ([IO.Path]::GetFileName(([uri]$url).AbsolutePath))
        Say "Downloading $url"
        Invoke-WebRequest -UseBasicParsing -Headers @{ "User-Agent" = "MacroStudio-setup" } $url -OutFile $exe
        Say "Installing Tesseract OCR - click Yes if Windows asks for permission..."
        $p = Start-Process -FilePath $exe -ArgumentList "/S" -Verb RunAs -Wait -PassThru
        Remove-Item $exe -Force -ErrorAction SilentlyContinue
        $t = Find-Tesseract
        if ($t) { return $t }
        Say "The Tesseract installer finished (exit code $($p.ExitCode)) but tesseract.exe was not found." Yellow
    } catch {
        Say "Tesseract OCR was not installed: $($_.Exception.Message)" Yellow
    }
    return $null
}
function Ensure-Ocr([bool]$force) {
    # pytesseract (python side) + tesseract.exe. Remembers a failure / refusal so updates don't nag.
    if (Test-Path $VenvPy) {
        & $VenvPy -c "import importlib.util as u, sys; sys.exit(0 if u.find_spec('pytesseract') else 1)"
        if ($LASTEXITCODE -ne 0) {
            & $VenvPy -m pip install pytesseract --disable-pip-version-check -q | Out-Host
        }
    }
    if (-not $force -and $options.ContainsKey("tesseract_skip") -and $options["tesseract_skip"] -and -not (Find-Tesseract)) {
        Say "Text recognition is not installed (skipped after an earlier attempt). Add it any time: Settings > OCR > Install OCR."
        return $null
    }
    $t = Install-Tesseract
    if ($t) {
        $options["tesseract_skip"] = $false
        Say "Text recognition (OCR) is ready." Green
    } else {
        $options["tesseract_skip"] = $true
        Say "Macro Studio works without it; only 'Search for text' / 'If text' steps need it." Yellow
        Say "To add it later: Settings > OCR > Install OCR (or run 'Update Macro Studio' with -Ocr yes)." Yellow
    }
    return $t
}
function Save-Options { $options | ConvertTo-Json | Set-Content -Encoding UTF8 $OptionsFile }

if ($OcrOnly) {
    Step "Text recognition (OCR)"
    if (-not (Test-Path $VenvPy)) { Say "Macro Studio is not installed here ($Root) - run the full setup first." Red; Done-Exit 1 }
    $options["ocr_off"] = $false
    $t = Ensure-Ocr $true
    Save-Options
    if ($t) { Say "Done. Restart Macro Studio (or press Test in a text step) to use it." Green; Done-Exit 0 }
    Done-Exit 1
}

# --------------------------------------------------------------------------- wait for the app to close
function Get-AppProcesses {
    if (-not $OnWindows) { return @() }
    try {
        return @(Get-CimInstance Win32_Process -Filter "Name like 'python%'" |
                 Where-Object { $_.CommandLine -and $_.CommandLine -like "*$App*main.py*" })
    } catch { return @() }
}
if ($WaitPid -gt 0) {
    Say "Waiting for Macro Studio to close..."
    try { Wait-Process -Id $WaitPid -Timeout 60 -ErrorAction SilentlyContinue } catch { }
}
$running = Get-AppProcesses
if ($running.Count -gt 0) {
    if ($Quiet) { Say "Macro Studio is running - close it and run the update again." Yellow; exit 3 }
    Say "Macro Studio is still open. Save your work and close it, then press Enter." Yellow
    Read-Host | Out-Null
    if ((Get-AppProcesses).Count -gt 0) { Say "It is still running - update cancelled." Red; Done-Exit 3 }
}

# --------------------------------------------------------------------------- Python
function Test-Python($exe, [string[]]$pre = @()) {
    try {
        $out = & $exe @pre -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
        if ($LASTEXITCODE -ne 0 -or -not $out) { return $null }
        $v = [version]("$out".Trim())
        if ($v -ge [version]"3.10") { return $v }
    } catch { }
    return $null
}
function Find-Python {
    if ($Python) {
        if (Test-Python $Python) { return [pscustomobject]@{ Exe = $Python; Pre = @() } }
        throw "$Python is not Python 3.10+"
    }
    $cands = @()
    if ($OnWindows) {
        $cands += , @("py", @("-3.12")); $cands += , @("py", @("-3"))
        $lp = Join-Path $env:LOCALAPPDATA "Programs\Python"
        foreach ($d in @("Python312", "Python313", "Python311", "Python310")) {
            $cands += , @((Join-Path $lp "$d\python.exe"), @())
        }
        $cands += , @("python", @())
    } else {
        $cands += , @("python3", @()); $cands += , @("python", @())
    }
    foreach ($c in $cands) {
        $v = Test-Python $c[0] $c[1]
        if ($v) { return [pscustomobject]@{ Exe = $c[0]; Pre = [string[]]$c[1] } }
    }
    return $null
}
function Install-Python {
    if (-not $OnWindows) { throw "Install Python 3.10 or newer first." }
    Say "Python 3.10+ was not found - installing Python 3.12 for your user account (no admin needed)..."
    $ok = $false
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        & winget install -e --id Python.Python.3.12 --scope user --silent --accept-package-agreements --accept-source-agreements | Out-Host
        $ok = ($LASTEXITCODE -eq 0)
    }
    if (-not $ok -and -not (Find-Python)) {
        $url = "https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.exe"
        $exe = Join-Path $env:TEMP "python-3.12.10-amd64.exe"
        Say "Downloading $url"
        Invoke-WebRequest -UseBasicParsing $url -OutFile $exe
        $p = Start-Process $exe -ArgumentList "/quiet InstallAllUsers=0 PrependPath=1 Include_launcher=1 Include_test=0" -Wait -PassThru
        if ($p.ExitCode -ne 0) { throw "The Python installer failed (exit code $($p.ExitCode))." }
    }
}

Step "Checking Python"
$py = Find-Python
if (-not $py) {
    Install-Python
    $py = Find-Python
    if (-not $py) { Say "Python was installed but can't be found yet. Sign out and in again (or restart), then run setup again." Red; Done-Exit 2 }
}
$PyExe = $py.Exe
$PyPre = @($py.Pre)
Say ("Using " + (& $PyExe @PyPre -c "import sys; print(sys.executable, sys.version.split()[0])"))

# --------------------------------------------------------------------------- what is installed / latest
$installed = $null
if (Test-Path $VersionFile) { try { $installed = Get-Content $VersionFile -Raw | ConvertFrom-Json } catch { } }
$headers = @{ "User-Agent" = "MacroStudio-setup"; "Accept" = "application/vnd.github+json" }

Step "Checking for the latest version"
$sha = $null; $date = ""; $message = ""
if ($ZipFile) {
    $sha = "local-" + (Get-FileHash $ZipFile -Algorithm SHA256).Hash.Substring(0, 12).ToLower()
    $message = "installed from $ZipFile"
} else {
    try {
        $c = Invoke-RestMethod -UseBasicParsing -Headers $headers "https://api.github.com/repos/$Repo/commits/$Ref"
        $sha = $c.sha; $date = $c.commit.committer.date; $message = ($c.commit.message -split "`n")[0]
    } catch {
        Say "Could not reach GitHub ($($_.Exception.Message)). Check your internet connection." Red
        Done-Exit 1
    }
}
$swapped = $false
$upToDate = ($installed -and $installed.sha -eq $sha -and (Test-Path (Join-Path $App "main.py")))
if ($upToDate -and -not $Force) {
    Say "Already up to date ($(Short $sha)  $message)" Green
} else {
    if ($installed) { Say "Updating $(Short $installed.sha) -> $(Short $sha)  $message" }
    else { Say "Installing $(Short $sha)  $message" }

    # ----------------------------------------------------------------------- download + unpack
    Step "Downloading"
    $tmp = Join-Path ([IO.Path]::GetTempPath()) ("macrostudio-" + [Guid]::NewGuid().ToString("N").Substring(0, 8))
    New-Item -ItemType Directory -Force -Path $tmp | Out-Null
    $zip = Join-Path $tmp "src.zip"
    if ($ZipFile) { Copy-Item $ZipFile $zip }
    else { Invoke-WebRequest -UseBasicParsing -Headers @{ "User-Agent" = "MacroStudio-setup" } "https://codeload.github.com/$Repo/zip/$sha" -OutFile $zip }
    Expand-Archive -Path $zip -DestinationPath (Join-Path $tmp "x") -Force
    $src = Get-ChildItem (Join-Path $tmp "x") -Directory | Select-Object -First 1
    if (-not $src -or -not (Test-Path (Join-Path $src.FullName "main.py"))) { Say "The download looks broken (no main.py)." Red; Done-Exit 1 }
    $new = $src.FullName

    # ----------------------------------------------------------------------- rescue user files in the old folder
    if (Test-Path $App) {
        $known = @{}
        Get-ChildItem $new -Recurse -File -Force | ForEach-Object { $known[$_.FullName.Substring($new.Length).TrimStart('\', '/')] = 1 }
        $skip = '(^|[\\/])(__pycache__|\.git|\.venv|venv)([\\/]|$)|\.py[cod]$|^VERSION\.json$'
        $extra = @(Get-ChildItem $App -Recurse -File -Force | Where-Object {
            $rel = $_.FullName.Substring($App.Length).TrimStart('\', '/')
            -not $known.ContainsKey($rel) -and $rel -notmatch $skip })
        if ($extra.Count -gt 0) {
            $rescue = Join-Path $MacroDir "Recovered from program folder"
            foreach ($f in $extra) {
                $rel = $f.FullName.Substring($App.Length).TrimStart('\', '/')
                $dst = Join-Path $rescue $rel
                New-Item -ItemType Directory -Force -Path (Split-Path $dst) | Out-Null
                Copy-Item $f.FullName $dst -Force
            }
            Say "Copied $($extra.Count) file(s) of yours from the program folder to: $rescue" Yellow
        }
    }

    # ----------------------------------------------------------------------- swap (keep previous for rollback)
    Step "Installing files"
    if (Test-Path $Prev) { Remove-Item $Prev -Recurse -Force }
    if (Test-Path $App) { Move-Item $App $Prev }
    try {
        Move-Item $new $App
        $swapped = $true
        $info = [ordered]@{ sha = $sha; date = $date; message = $message; repo = $Repo; ref = $Ref;
                            installed = (Get-Date).ToString("s"); root = $Root }
        $info | ConvertTo-Json | Set-Content -Encoding UTF8 $VersionFile
    } catch {
        Say "Could not install the new files: $($_.Exception.Message)" Red
        if (Test-Path $App) { Remove-Item $App -Recurse -Force }
        if (Test-Path $Prev) { Move-Item $Prev $App; Say "The previous version was restored." Yellow }
        Done-Exit 1
    }
    Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue
}

# --------------------------------------------------------------------------- python packages
function Restore-Previous($why) {
    Say $why Red
    if ($swapped -and (Test-Path $Prev)) {
        if (Test-Path $App) { Remove-Item $App -Recurse -Force }
        Move-Item $Prev $App
        Say "The previous version was restored, so Macro Studio still works as before." Yellow
    }
    Done-Exit 1
}

if (-not $SkipPip) {
    Step "Python packages"
    if (-not (Test-Path $VenvPy)) {
        Say "Creating the Python environment..."
        & $PyExe @PyPre -m venv $Venv
        if ($LASTEXITCODE -ne 0) { Restore-Previous "Creating the Python environment failed." }
    }
    $req = Join-Path $App "requirements.txt"
    $reqHash = (Get-FileHash $req -Algorithm SHA256).Hash
    $stamp = "$reqHash"
    $stampFile = Join-Path $Root "packages.stamp"
    $have = if (Test-Path $stampFile) { (Get-Content $stampFile -Raw).Trim() } else { "" }
    if ($have -ne $stamp -or $Force) {
        Say "Installing / updating packages (first time takes a few minutes)..."
        & $VenvPy -m pip install --upgrade pip --disable-pip-version-check -q
        & $VenvPy -m pip install -r $req --disable-pip-version-check -q
        if ($LASTEXITCODE -ne 0) { Restore-Previous "Installing the Python packages failed (see above)." }
        Set-Content -Path $stampFile -Value $stamp
    } else {
        Say "Packages are up to date."
    }
    # quick self-test: can the app's modules be imported?
    Push-Location $App
    $eap = $ErrorActionPreference; $ErrorActionPreference = "Continue"   # PS 5.1 turns stderr into errors
    & $VenvPy -c "import PySide6, cv2, mss, numpy, pynput, models, dsl, vision, engine" 2>&1 | Out-Host
    $okImport = ($LASTEXITCODE -eq 0)
    $ErrorActionPreference = $eap
    Pop-Location
    if (-not $okImport) { Restore-Previous "The new version failed its start-up check." }

    # text recognition: on by default; a problem here never undoes the update
    Step "Text recognition (OCR)"
    if ($Ocr -eq "no") { $options["ocr_off"] = $true; Say "Skipped (-Ocr no)." }
    elseif ($Ocr -eq "yes") { $options["ocr_off"] = $false; Ensure-Ocr $true | Out-Null }
    elseif ($options.ContainsKey("ocr_off") -and [bool]$options["ocr_off"] -and -not (Find-Tesseract)) {
        Say "Skipped (turned off with -Ocr no). Add it any time: Settings > OCR > Install OCR."
    } else { Ensure-Ocr $false | Out-Null }
}
Save-Options

# --------------------------------------------------------------------------- updater + shortcuts
$UpdateBat = Join-Path $Root "Update Macro Studio.bat"
$bundled = Join-Path $App "install\MacroStudio-Setup.bat"
if (Test-Path $bundled) { Copy-Item $bundled $UpdateBat -Force }
Copy-Item (Join-Path $App "install\setup.ps1") (Join-Path $Root "setup.ps1") -Force -ErrorAction SilentlyContinue

if ($OnWindows -and -not $NoShortcuts) {
    Step "Shortcuts"
    $shell = New-Object -ComObject WScript.Shell
    $icon = Join-Path $App "install\macrostudio.ico"
    $menu = Join-Path ([Environment]::GetFolderPath("Programs")) "Macro Studio"
    New-Item -ItemType Directory -Force -Path $menu | Out-Null
    foreach ($dir in @($menu, [Environment]::GetFolderPath("Desktop"))) {
        $s = $shell.CreateShortcut((Join-Path $dir "Macro Studio.lnk"))
        $s.TargetPath = $VenvPyw
        $s.Arguments = "`"$(Join-Path $App 'main.py')`""
        $s.WorkingDirectory = $MacroDir           # Save / Open dialogs start in your macros folder
        if (Test-Path $icon) { $s.IconLocation = $icon }
        $s.Description = "Macro Studio"
        $s.Save()
    }
    $u = $shell.CreateShortcut((Join-Path $menu "Update Macro Studio.lnk"))
    $u.TargetPath = $UpdateBat
    $u.WorkingDirectory = $Root
    $u.Description = "Download and install the latest Macro Studio (your macros are kept)"
    $u.Save()
    Say "Start menu: Macro Studio, Update Macro Studio.  Desktop: Macro Studio."
}

Step "Done"
Say "Macro Studio is ready. Your macros live in: $MacroDir" Green
if ($Relaunch -or (-not $Quiet -and -not $upToDate)) {
    $go = $Relaunch
    if (-not $go) { $go = ((Read-Host "Start Macro Studio now? [Y/n]") -notmatch '^(n|no)$') }
    if ($go -and $OnWindows) {
        Start-Process -FilePath $VenvPyw -ArgumentList "`"$(Join-Path $App 'main.py')`"" -WorkingDirectory $MacroDir
    }
    if ($Relaunch) { exit 0 }
}
Done-Exit 0
