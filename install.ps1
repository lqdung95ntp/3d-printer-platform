# ==============================================================================
# BeE Printer Platform - Official 1-Command Windows PowerShell Installer
# Supported OS: Windows 10, Windows 11 (PowerShell 5.1+)
# Website: https://beestemsolutions.com.vn
# ==============================================================================

$ErrorActionPreference = "Stop"

Write-Host ""
Write-Host "================================================================================" -ForegroundColor Cyan
Write-Host "          BeE PRINTER PLATFORM - TRUNG TAM QUAN LY MAY IN 3D                    " -ForegroundColor Cyan
Write-Host "                     Powered by BeE STEM Solutions                              " -ForegroundColor Cyan
Write-Host "================================================================================" -ForegroundColor Cyan
Write-Host ""

# 0. Check & Auto-Enable WSL2 / Virtual Machine Platform (Required by Docker Desktop on Windows)
Write-Host "[1/6] Kiem tra trang thai Docker & moi truong Windows..." -ForegroundColor Cyan
$isAdmin = ([Security.Principal.WindowsPrincipal] [Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
$needsReboot = $false
$dockerRunning = $false
$dockerInstalled = [bool](Get-Command docker -ErrorAction SilentlyContinue)

$prevErrorAction = $ErrorActionPreference
$ErrorActionPreference = "Continue"
if ($dockerInstalled) {
    Write-Host "   - Phat hien Docker CLI, dang kiem tra ket noi Docker Engine (co the mat vai giay)..."
    $null = & docker info 2>$null
    if ($LASTEXITCODE -eq 0) {
        $dockerRunning = $true
        Write-Host "[OK] Docker Engine dang hoat dong san sang." -ForegroundColor Green
    } else {
        Write-Host "[!] Docker CLI da co nhung Docker Engine chua chay hoac chua san sang." -ForegroundColor Yellow
    }
} else {
    Write-Host "[!] Chua phat hien Docker CLI tren may nay." -ForegroundColor Yellow
}
$ErrorActionPreference = $prevErrorAction

if (-not $dockerRunning) {
    if ($isAdmin) {
        Write-Host "Dang kiem tra tinh nang Windows (WSL2 & Virtual Machine Platform)..." -ForegroundColor Cyan
        $requiredFeatures = @("VirtualMachinePlatform", "Microsoft-Windows-Subsystem-Linux")
        foreach ($featureName in $requiredFeatures) {
            try {
                Write-Host "   - Dang kiem tra tinh nang: $featureName ..."
                $feature = Get-WindowsOptionalFeature -Online -FeatureName $featureName -ErrorAction Stop
                if ($feature.State -eq "EnablePending") {
                    Write-Host "[!] Tinh nang '$featureName' da duoc bat nhung dang cho khoi dong lai Windows." -ForegroundColor Yellow
                    $needsReboot = $true
                } elseif ($feature.State -ne "Enabled") {
                    Write-Host "Dang tu dong bat tinh nang Windows: $featureName ..." -ForegroundColor Yellow
                    $null = Enable-WindowsOptionalFeature -Online -FeatureName $featureName -All -NoRestart -ErrorAction Stop
                    Write-Host "[OK] Da bat tinh nang '$featureName'." -ForegroundColor Green
                    $needsReboot = $true
                } else {
                    Write-Host "   [OK] Tinh nang '$featureName' da duoc bat." -ForegroundColor Green
                }
            } catch {
                Write-Host "[!] Khong the tu dong kiem tra/bat '$featureName': $($_.Exception.Message)" -ForegroundColor Yellow
            }
        }
        if (-not $needsReboot -and (Get-Command wsl -ErrorAction SilentlyContinue)) {
            Write-Host "   - Dang cau hinh WSL mac dinh phien ban 2..."
            $prevErrorAction = $ErrorActionPreference
            $ErrorActionPreference = "Continue"
            & wsl --set-default-version 2 2>$null | Out-Null
            $ErrorActionPreference = $prevErrorAction
        }
    } else {
        Write-Host "[INFO] Dang chay PowerShell khong co quyen Administrator." -ForegroundColor Yellow
        Write-Host "       Neu Docker bao loi 'Virtual Machine Platform is not enabled', hay mo PowerShell bang 'Run as Administrator' va chay lai." -ForegroundColor Yellow
    }
}

# 1. Check and Auto-Install Docker Desktop on Windows
$dockerJustInstalled = $false
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Write-Host "[2/6] Cai dat & khoi dong Docker Desktop..." -ForegroundColor Cyan
    Write-Host "[!] Docker chua duoc cai dat tren may nay." -ForegroundColor Yellow
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        Write-Host "Dang tu dong cai dat Docker Desktop qua winget..." -ForegroundColor Cyan
        try {
            winget install -e --id Docker.DockerDesktop --accept-source-agreements --accept-package-agreements
            Write-Host "[OK] Da cai dat Docker Desktop thanh cong!" -ForegroundColor Green
            $dockerJustInstalled = $true
        } catch {
            Write-Host "[!] Winget gap su co, chuyen sang tai truc tiep tu may chu Docker..." -ForegroundColor Yellow
        }
    }
    
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
        $dockerPath = "${env:ProgramFiles}\Docker\Docker\Docker Desktop.exe"
        if (-not (Test-Path $dockerPath)) {
            Write-Host "Dang tai bo cai dat Docker Desktop Installer.exe..." -ForegroundColor Cyan
            $installerPath = "$env:TEMP\DockerDesktopInstaller.exe"
            Invoke-WebRequest -Uri "https://desktop.docker.com/win/main/amd64/Docker%20Desktop%20Installer.exe" -OutFile $installerPath
            Write-Host "Dang tien hanh cai dat Docker Desktop (vui long cho trong giay lat)..." -ForegroundColor Cyan
            Start-Process -FilePath $installerPath -ArgumentList "install", "--quiet" -Wait
            Remove-Item $installerPath -Force -ErrorAction SilentlyContinue
            Write-Host "[OK] Cai dat Docker Desktop hoan tat!" -ForegroundColor Green
            $dockerJustInstalled = $true
        }
    }

    $dockerBinDir = "${env:ProgramFiles}\Docker\Docker\resources\bin"
    if (Test-Path $dockerBinDir) {
        $env:PATH = "$dockerBinDir;$env:PATH"
    }
}

# Stop early and ask for Windows restart if VirtualMachinePlatform / WSL was just enabled
if ($needsReboot) {
    Write-Host ""
    Write-Host "================================================================================" -ForegroundColor Yellow
    Write-Host "         YEU CAU KHOI DONG LAI WINDOWS DE KICH HOAT VIRTUAL MACHINE PLATFORM    " -ForegroundColor Yellow
    Write-Host "================================================================================" -ForegroundColor Yellow
    Write-Host "Tinh nang Virtual Machine Platform / WSL2 vua duoc bat (hoac dang cho ap dung)."
    Write-Host "Docker Desktop se KHONG the khoi dong cho den khi ban khoi dong lai Windows."
    Write-Host "Sau khi may tinh khoi dong lai, hay chay lai lenh cai dat 1 dong nay de hoan tat."
    Write-Host ""
    $rebootChoice = Read-Host "Ban co muon luu cong viec va khoi dong lai Windows ngay bay gio khong? [y/N]"
    if ($rebootChoice -match "^[yY]") {
        Write-Host "Dang khoi dong lai Windows..." -ForegroundColor Cyan
        Restart-Computer
    }
    exit 0
}

# 2. Check and start Docker Desktop if not running
if (-not $dockerRunning -and $dockerJustInstalled) {
    $prevErrorAction = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    if (Get-Command docker -ErrorAction SilentlyContinue) {
        Write-Host "   - Dang kiem tra ket noi Docker Engine sau khi cai dat..."
        $null = & docker info 2>$null
        if ($LASTEXITCODE -eq 0) { $dockerRunning = $true }
    }
    $ErrorActionPreference = $prevErrorAction
}

if (-not $dockerRunning) {
    Write-Host "[2/6] Dang khoi dong Docker Desktop..." -ForegroundColor Cyan
    Write-Host "--------------------------------------------------------------------------------" -ForegroundColor Yellow
    Write-Host "[LUU Y] Neu cua so Docker Desktop hien len:" -ForegroundColor Yellow
    Write-Host "   1. Bam 'Accept' de chap nhan dieu khoan (neu co)." -ForegroundColor Yellow
    Write-Host "   2. Bam 'Continue without signing in' hoac 'Skip' (KHONG bat buoc dang nhap)." -ForegroundColor Yellow
    Write-Host "   3. Cho goc duoi trai Docker Desktop hien xanh 'Engine running'." -ForegroundColor Yellow
    Write-Host "--------------------------------------------------------------------------------" -ForegroundColor Yellow
    $dockerPath = "${env:ProgramFiles}\Docker\Docker\Docker Desktop.exe"
    if (Test-Path $dockerPath) {
        Start-Process $dockerPath
    }
    Write-Host -NoNewline "Dang cho Docker daemon san sang"
    $prevErrorAction = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    for ($i = 1; $i -le 40; $i++) {
        Start-Sleep -Seconds 3
        $null = & docker info 2>$null
        if ($LASTEXITCODE -eq 0) {
            Write-Host ""
            Write-Host "[OK] Docker daemon da san sang!" -ForegroundColor Green
            $dockerRunning = $true
            break
        }
        Write-Host -NoNewline "."
        if ($i % 5 -eq 0) {
            Write-Host -NoNewline " ($($i * 3)s/120s)"
        }
    }
    $ErrorActionPreference = $prevErrorAction
    if (-not $dockerRunning) {
        Write-Host ""
        Write-Host "[!] Docker Desktop chua san sang sau 120 giay." -ForegroundColor Yellow
        Write-Host "Vui long kiem tra 2 buoc sau:" -ForegroundColor Cyan
        Write-Host "   1. Mo Docker Desktop -> bam 'Accept' -> chon 'Continue without signing in' (hoac 'Skip') va cho 'Engine running'." -ForegroundColor White
        Write-Host "   2. Neu Docker bao loi 'Virtual Machine Platform is not enabled', mo PowerShell bang 'Run as Administrator' va chay:" -ForegroundColor White
        Write-Host "      Enable-WindowsOptionalFeature -Online -FeatureName VirtualMachinePlatform -NoRestart" -ForegroundColor White
        Write-Host "      Enable-WindowsOptionalFeature -Online -FeatureName Microsoft-Windows-Subsystem-Linux -NoRestart" -ForegroundColor White
        Write-Host "      Sau do KHOI DONG LAI WINDOWS (Restart) va chay lai lenh cai dat 1 dong nay." -ForegroundColor Yellow
        exit 1
    }
} else {
    Write-Host "[2/6] Docker Desktop da san sang, dang kiem tra Docker Compose..." -ForegroundColor Cyan
}

# 3. Check Docker Compose
$composeCmd = "docker compose"
Write-Host "   - Dang kiem tra Docker Compose..."
try {
    $null = docker compose version 2>$null
    Write-Host "[OK] Docker Compose san sang." -ForegroundColor Green
} catch {
    Write-Host "[X] Khong tim thay Docker Compose. Vui long cap nhat Docker Desktop." -ForegroundColor Red
    exit 1
}

# 4. Prepare Clean Installation Directory ($env:USERPROFILE\3d-printer-platform) & Clean Old Docker Resources
Write-Host "[3/6] Chuan bi thu muc cai dat & don dep tai nguyen cu..." -ForegroundColor Cyan
$currentPath = (Get-Location).Path
$winDir = if ($env:WINDIR) { $env:WINDIR } else { "C:\Windows" }
$winDirTrimmed = $winDir.TrimEnd('\')
$inWindowsDir = ($currentPath -ieq $winDirTrimmed) -or $currentPath.StartsWith("$winDirTrimmed\", [System.StringComparison]::OrdinalIgnoreCase)

$installDir = Join-Path $env:USERPROFILE "3d-printer-platform"
Write-Host "   - Thu muc cai dat: $installDir"
if ($inWindowsDir) {
    Write-Host "[!] Phat hien dang chay trong thu muc he thong ($currentPath)." -ForegroundColor Yellow
    Write-Host "Tu dong chuyen thu muc cai dat sang: $installDir" -ForegroundColor Cyan
}

# Always move out of $installDir first so PowerShell itself does not lock the folder during cleanup
Set-Location $env:USERPROFILE

# 4.1. Stop & remove existing BeE containers and images FIRST (releases Docker bind-mount file locks)
Write-Host "Dang kiem tra container/image cu trong Docker..." -ForegroundColor Cyan
$prevErrorAction = $ErrorActionPreference
$ErrorActionPreference = "Continue"

$existingCompose = Join-Path $installDir "docker-compose.yml"
if (Test-Path $existingCompose) {
    & docker compose -f $existingCompose down --remove-orphans 2>$null | Out-Null
}

# Remove any lingering BeE containers (e.g. previously started from C:\Windows\System32 or failed runs)
$beeContainers = @("bee-platform-core", "bee-platform-pro", "bee-platform-watchtower")
$removedAnyContainer = $false
foreach ($containerName in $beeContainers) {
    $cid = (& docker ps -aq --filter "name=^/${containerName}$" 2>$null)
    if ($cid) {
        Write-Host "   - Dang dung va xoa container cu: $containerName" -ForegroundColor Yellow
        & docker rm -f $containerName 2>$null | Out-Null
        $removedAnyContainer = $true
    }
}

# Remove existing BeE Docker images so fresh images are pulled cleanly
$beeImageRepos = @(
    "ghcr.io/lqdung95ntp/bee-core",
    "ghcr.io/lqdung95ntp/bee-pro",
    "lqdung95ntp/bee-core",
    "lqdung95ntp/bee-pro"
)
$existingImageIds = @()
foreach ($repo in $beeImageRepos) {
    $ids = (& docker images --format "{{.ID}}" $repo 2>$null)
    if ($ids) {
        $existingImageIds += $ids
    }
}
$existingImageIds = @($existingImageIds | Where-Object { $_ -and $_.Trim() -ne "" } | Select-Object -Unique)
if ($existingImageIds.Count -gt 0) {
    Write-Host "Phat hien $($existingImageIds.Count) image BeE cu trong Docker, dang xoa de cai dat lai..." -ForegroundColor Yellow
    foreach ($imgId in $existingImageIds) {
        & docker rmi -f $imgId 2>$null | Out-Null
    }
    Write-Host "[OK] Da xoa image BeE cu thanh cong!" -ForegroundColor Green
}

if (-not $removedAnyContainer -and $existingImageIds.Count -eq 0) {
    Write-Host "   [OK] Khong co container/image cu can don dep." -ForegroundColor Green
}

$ErrorActionPreference = $prevErrorAction

if ($removedAnyContainer) {
    # Give Windows/Docker a moment to release bind-mount file handles before deleting folder
    Start-Sleep -Seconds 2
}

# 4.2. If installation folder already exists, remove it cleanly (anti Access-Denied on Windows/.git)
if (Test-Path $installDir) {
    Write-Host "Phat hien thu muc cai dat cu '$installDir', dang xoa de cai dat sach lai..." -ForegroundColor Yellow
    $prevErrorAction = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        # Clear ReadOnly/Hidden/System attributes (prevents 'Access Denied' on .git/objects on Windows)
        Get-ChildItem -Path $installDir -Recurse -Force -ErrorAction SilentlyContinue | ForEach-Object {
            try { $_.Attributes = "Normal" } catch {}
        }
        Remove-Item -Path $installDir -Recurse -Force -ErrorAction SilentlyContinue
    } catch {}
    if (Test-Path $installDir) {
        # Fallback via cmd attrib + rmdir for stubborn Windows locks / long paths (handles spaces in username)
        & cmd /c attrib -r -h -s "$installDir\*.*" /s /d 2>$null | Out-Null
        & cmd /c rmdir /s /q "$installDir" 2>$null | Out-Null
    }
    $ErrorActionPreference = $prevErrorAction

    if (Test-Path $installDir) {
        Write-Host "[X] Khong the xoa thu muc cu '$installDir' (Access Denied - co the dang bi chuong trinh khac mo)." -ForegroundColor Red
        Write-Host "Vui long dong File Explorer / VS Code / Terminal dang mo thu muc nay roi chay lai lenh." -ForegroundColor Yellow
        exit 1
    }
    Write-Host "[OK] Da xoa thu muc cu thanh cong!" -ForegroundColor Green
}

New-Item -ItemType Directory -Force -Path $installDir | Out-Null
Set-Location $installDir

# 4.3. Download fresh BeE Printer Platform files
Write-Host "Dang tai ma nguon BeE Printer Platform tu GitHub..." -ForegroundColor Cyan
if (Get-Command git -ErrorAction SilentlyContinue) {
    Write-Host "   - Dang tai ma nguon qua Git..."
    $prevErrorAction = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    & git clone --depth=1 https://github.com/lqdung95ntp/3d-printer-platform.git . 2>$null
    $ErrorActionPreference = $prevErrorAction
}

if (-not (Test-Path "docker-compose.yml")) {
    Write-Host "   - Dang tai goi ma nguon ZIP tu GitHub..."
    $zipUrl = "https://github.com/lqdung95ntp/3d-printer-platform/archive/refs/heads/main.zip"
    $zipFile = "$env:TEMP\bee_repo.zip"
    $extractDir = "$env:TEMP\bee_extracted"
    Remove-Item $zipFile -Force -ErrorAction SilentlyContinue
    Remove-Item $extractDir -Recurse -Force -ErrorAction SilentlyContinue
    Invoke-WebRequest -Uri $zipUrl -OutFile $zipFile -UseBasicParsing
    Expand-Archive -Path $zipFile -DestinationPath $extractDir -Force
    $innerFolder = Get-ChildItem -Path $extractDir -Directory | Select-Object -First 1
    if ($innerFolder) {
        Copy-Item -Path "$($innerFolder.FullName)\*" -Destination . -Recurse -Force
    }
    Remove-Item $zipFile -Force -ErrorAction SilentlyContinue
    Remove-Item $extractDir -Recurse -Force -ErrorAction SilentlyContinue
}

if (-not (Test-Path "docker-compose.yml")) {
    Write-Host "Dang tai truc tiep docker-compose.yml tu GitHub..." -ForegroundColor Yellow
    Invoke-WebRequest -Uri "https://raw.githubusercontent.com/lqdung95ntp/3d-printer-platform/main/docker-compose.yml" -OutFile "docker-compose.yml" -UseBasicParsing -ErrorAction SilentlyContinue
}

Write-Host "[OK] Da chuan bi ma nguon tai: $(Get-Location)" -ForegroundColor Green

# 5. Setup Directories & .env
Write-Host "[4/6] Cau hinh thu muc du lieu & file .env..." -ForegroundColor Cyan
New-Item -ItemType Directory -Force -Path "data/core", "data/pro", "logs" | Out-Null

$envFilePath = Join-Path (Get-Location).Path ".env"
if (-not (Test-Path $envFilePath)) {
    if (Test-Path ".env.example") {
        Copy-Item ".env.example" $envFilePath
    } else {
        $defaultEnv = "BEE_PORT=8000`nTZ=Asia/Ho_Chi_Minh`nDATA_PATH=./data`n"
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        [System.IO.File]::WriteAllText($envFilePath, $defaultEnv, $utf8NoBom)
    }
    Write-Host "[OK] Da tao file cau hinh .env mac dinh (Port: 8000)." -ForegroundColor Green
}

# Strip UTF-8 BOM if present in .env (prevents parsing issues from PowerShell 5.1 Out-File)
if (Test-Path $envFilePath) {
    $envBytes = [System.IO.File]::ReadAllBytes($envFilePath)
    if ($envBytes.Length -ge 3 -and $envBytes[0] -eq 0xEF -and $envBytes[1] -eq 0xBB -and $envBytes[2] -eq 0xBF) {
        $noBomBytes = New-Object byte[] ($envBytes.Length - 3)
        [Array]::Copy($envBytes, 3, $noBomBytes, 0, $envBytes.Length - 3)
        [System.IO.File]::WriteAllBytes($envFilePath, $noBomBytes)
        Write-Host "[OK] Da loai bo ky tu UTF-8 BOM trong file .env." -ForegroundColor Green
    }
}

# Ensure a random internal Watchtower HTTP API token exists in .env
if (Test-Path $envFilePath) {
    $envContent = [System.IO.File]::ReadAllText($envFilePath)
    if ($envContent -notmatch "(?m)^WATCHTOWER_TOKEN=") {
        $rngBytes = New-Object byte[] 24
        $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
        $rng.GetBytes($rngBytes)
        $wtToken = ($rngBytes | ForEach-Object { $_.ToString("x2") }) -join ""
        $suffix = if ($envContent.EndsWith("`n")) { "" } else { "`n" }
        $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
        $envContent = "${envContent}${suffix}WATCHTOWER_TOKEN=${wtToken}`n"
        [System.IO.File]::WriteAllText($envFilePath, $envContent, $utf8NoBom)
    }
    # Ensure a deterministic host-hardware BEE_DEVICE_ID is shared by both Core & Pro containers
    if ($envContent -notmatch "(?m)^BEE_DEVICE_ID=") {
        try {
            $machineGuid = (Get-ItemProperty -Path "HKLM:\SOFTWARE\Microsoft\Cryptography" -Name "MachineGuid" -ErrorAction Stop).MachineGuid
            if ($machineGuid) {
                $rawSeed = "win:$($machineGuid.ToString().Trim())"
                $sha256 = [System.Security.Cryptography.SHA256]::Create()
                $hashBytes = $sha256.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($rawSeed))
                $hexHash = (($hashBytes | ForEach-Object { $_.ToString("X2") }) -join "").Substring(0, 12)
                $beeDeviceId = "BEE-DEV-${hexHash}"
                $suffix = if ($envContent.EndsWith("`n")) { "" } else { "`n" }
                $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
                [System.IO.File]::WriteAllText($envFilePath, "${envContent}${suffix}BEE_DEVICE_ID=${beeDeviceId}`n", $utf8NoBom)
            }
        } catch {}
    }
}

# Read port from .env
$beePort = "8000"
if (Test-Path $envFilePath) {
    $portLine = Get-Content $envFilePath | Where-Object { $_ -match "^BEE_PORT=(\d+)" } | Select-Object -First 1
    if ($portLine -match "^BEE_PORT=(\d+)") {
        $beePort = $matches[1]
    }
}
Write-Host "[OK] File cau hinh .env san sang (Cong: $beePort)." -ForegroundColor Green

# 6. Launch System
Write-Host "[5/6] Tai Docker images moi nhat & khoi dong he thong..." -ForegroundColor Cyan
Write-Host "Dang tai container images moi nhat tu GitHub Packages..." -ForegroundColor Cyan
docker compose pull
if ($LASTEXITCODE -ne 0) {
    Write-Host "[X] Khong the tai Docker images. Vui long kiem tra ket noi mang va thu lai." -ForegroundColor Red
    exit 1
}

Write-Host "Dang khoi dong he thong BeE Printer Platform..." -ForegroundColor Cyan
docker compose up -d
if ($LASTEXITCODE -ne 0) {
    Write-Host "[X] Khong the khoi dong Docker Compose. Vui long kiem tra loi o tren." -ForegroundColor Red
    exit 1
}

# 6.5. Verify bee-platform-core container is actually running & responding
Write-Host -NoNewline "Dang kiem tra trang thai khoi dong cua bee-platform-core" -ForegroundColor Cyan
$coreReady = $false
$coreCrashDetected = $false
$maxWaitChecks = 30 # Up to ~60 seconds

$prevErrorAction = $ErrorActionPreference
$ErrorActionPreference = "Continue"

for ($i = 1; $i -le $maxWaitChecks; $i++) {
    Start-Sleep -Seconds 2
    $inspectInfo = (& docker inspect --format "{{.State.Status}}|{{.RestartCount}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}" bee-platform-core 2>$null)
    if ($LASTEXITCODE -eq 0 -and $inspectInfo) {
        $parts = ("$inspectInfo").Trim().Split("|")
        $stateStatus = if ($parts.Length -ge 1) { $parts[0] } else { "" }
        $restartCount = 0
        if ($parts.Length -ge 2) {
            [void][int]::TryParse($parts[1], [ref]$restartCount)
        }
        $healthStatus = if ($parts.Length -ge 3) { $parts[2] } else { "none" }

        if ($stateStatus -eq "restarting" -or $stateStatus -eq "exited" -or $stateStatus -eq "dead" -or $restartCount -ge 2) {
            $coreCrashDetected = $true
            break
        }

        if ($stateStatus -eq "running") {
            if ($healthStatus -eq "healthy") {
                $coreReady = $true
                break
            }
            try {
                $resp = Invoke-WebRequest -Uri "http://localhost:${beePort}/health" -UseBasicParsing -TimeoutSec 3 -ErrorAction Stop
                if ($resp.StatusCode -ge 200 -and $resp.StatusCode -lt 400) {
                    $coreReady = $true
                    break
                }
            } catch {}
        }
    }
    Write-Host -NoNewline "."
    if ($i % 5 -eq 0) {
        Write-Host -NoNewline " ($($i * 2)s/60s)"
    }
}
Write-Host ""

$ErrorActionPreference = $prevErrorAction

if (-not $coreReady) {
    Write-Host ""
    Write-Host "================================================================================" -ForegroundColor Red
    if ($coreCrashDetected) {
        Write-Host "[X] LOI: Container bee-platform-core bi dung hoac khoi dong lai lien tuc!" -ForegroundColor Red
    } else {
        Write-Host "[X] LOI: Container bee-platform-core khong phan hoi tren cong ${beePort} sau 60 giay!" -ForegroundColor Red
    }
    Write-Host "================================================================================" -ForegroundColor Red
    Write-Host "Trang thai container hien tai:" -ForegroundColor Yellow
    $ErrorActionPreference = "Continue"
    & docker compose ps
    Write-Host ""
    Write-Host "Log gan nhat cua bee-platform-core:" -ForegroundColor Yellow
    & docker logs --tail 30 bee-platform-core
    Write-Host ""
    Write-Host "Vui long gui doan log o tren cho doi ngu ho tro: https://beestemsolutions.com.vn" -ForegroundColor Cyan
    exit 1
}

Write-Host "[OK] Container bee-platform-core da chay on dinh va san sang tren cong ${beePort}!" -ForegroundColor Green

# 7. Detect Local / LAN IP Address
Write-Host "[6/6] Kiem tra dia chi mang & cau hinh truy cap tu xa..." -ForegroundColor Cyan
$serverIp = "localhost"
try {
    $foundIp = (Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object { 
        $_.IPAddress -notmatch "^127\." -and 
        $_.IPAddress -notmatch "^169\.254\." -and 
        $_.IPAddress -notmatch "^172\.(1[6-9]|2[0-9]|3[0-1])\." -and 
        $_.InterfaceAlias -notmatch "vEthernet|Loopback|Docker"
    } | Select-Object -First 1).IPAddress
    if ($foundIp) { $serverIp = $foundIp }
} catch {}

# 8. Optional Tailscale Remote Access
$tailscaleIp = ""
$tsCmd = Get-Command tailscale -ErrorAction SilentlyContinue
if (-not $tsCmd) {
    $tsDefaultDir = "${env:ProgramFiles}\Tailscale"
    if (Test-Path "$tsDefaultDir\tailscale.exe") {
        $env:PATH = "$tsDefaultDir;$env:PATH"
        $tsCmd = Get-Command tailscale -ErrorAction SilentlyContinue
    }
}

if ($tsCmd) {
    try {
        $tsStatus = & tailscale status 2>$null
        if ($tsStatus -and ($tsStatus -notmatch "NeedsLogin|Logged out|stopped")) {
            $tailscaleIp = (& tailscale ip -4 2>$null).Trim()
        }
    } catch {}
}

if ($tailscaleIp) {
    Write-Host "[OK] Da phat hien ket noi Tailscale (IP: $tailscaleIp)" -ForegroundColor Green
} else {
    Write-Host ""
    Write-Host "--------------------------------------------------------------------------------" -ForegroundColor Cyan
    Write-Host "CAU HINH TRUY CAP TU XA NGOAI MANG LAN (TAILSCALE)" -ForegroundColor Cyan
    Write-Host "--------------------------------------------------------------------------------" -ForegroundColor Cyan
    Write-Host "Tailscale cho phep ban theo doi va dieu khien may in tu 4G / mang ngoai an toan."
    Write-Host "Dang nhap nhanh bang tai khoan Google, Apple, Microsoft hoac GitHub."
    Write-Host ""
    
    $choice = Read-Host "Ban co muon cai dat / ket noi Tailscale ngay khong? [y/N]"
    if ($choice -match "^[yY]") {
        Write-Host "Dang chuan bi Tailscale..." -ForegroundColor Cyan
        if (-not (Get-Command tailscale -ErrorAction SilentlyContinue)) {
            if (Get-Command winget -ErrorAction SilentlyContinue) {
                Write-Host "Dang cai dat Tailscale qua winget..." -ForegroundColor Cyan
                try {
                    winget install -e --id Tailscale.Tailscale --accept-source-agreements --accept-package-agreements
                } catch {}
            }
            if (-not (Get-Command tailscale -ErrorAction SilentlyContinue)) {
                $installerPath = "$env:TEMP\tailscale-setup.exe"
                Write-Host "Dang tai bo cai dat Tailscale..." -ForegroundColor Cyan
                Invoke-WebRequest -Uri "https://pkgs.tailscale.com/stable/tailscale-setup-latest.exe" -OutFile $installerPath
                Start-Process -FilePath $installerPath -ArgumentList "/quiet" -Wait
                Remove-Item $installerPath -Force -ErrorAction SilentlyContinue
            }
            if (Test-Path "${env:ProgramFiles}\Tailscale\tailscale.exe") {
                $env:PATH = "${env:ProgramFiles}\Tailscale;$env:PATH"
            }
        }

        if (Get-Command tailscale -ErrorAction SilentlyContinue) {
            Write-Host "Khoi dong xac thuc Tailscale..." -ForegroundColor Cyan
            Write-Host "Vui long mo lien ket xac thuc hien thi duoi day tren trinh duyet de dang nhap:"
            & tailscale up
            $tailscaleIp = (& tailscale ip -4 2>$null).Trim()
            if ($tailscaleIp) {
                Write-Host ""
                Write-Host "[OK] Da ket noi Tailscale thanh cong! (IP: $tailscaleIp)" -ForegroundColor Green
            } else {
                Write-Host "[INFO] Sau khi hoan tat dang nhap tren trinh duyet, IP truy cap tu xa se tu dong san sang." -ForegroundColor Cyan
            }
        } else {
            Start-Process "https://login.tailscale.com/start" -ErrorAction SilentlyContinue
            Write-Host "[INFO] Vui long hoan tat cai dat va dang nhap Tailscale tu: https://tailscale.com/download" -ForegroundColor Cyan
        }
    }
}

Write-Host ""
Write-Host "================================================================================" -ForegroundColor Green
Write-Host "          BeE PRINTER PLATFORM DA KHOI CHAY THANH CONG                          " -ForegroundColor Green
Write-Host "================================================================================" -ForegroundColor Green
Write-Host "Mo trinh duyet web va truy cap Dashboard tai:"
Write-Host "   - Mang noi bo (LAN):      http://${serverIp}:${beePort}" -ForegroundColor Cyan
if ($tailscaleIp) {
    Write-Host "   - Mang tu xa (Tailscale): http://${tailscaleIp}:${beePort}" -ForegroundColor Cyan
} else {
    Write-Host "   - Truy cap tu xa (4G):    Chua cau hinh (Chay 'tailscale up' sau khi cai Tailscale)" -ForegroundColor Yellow
}
if ($serverIp -ne "localhost") {
    Write-Host "   - Cuc bo (Localhost):     http://localhost:${beePort}" -ForegroundColor Cyan
}
Write-Host ""
Write-Host "Lenh quan ly thong dung:"
Write-Host "   - Xem log:       docker compose logs -f"
Write-Host "   - Khoi dong lai: docker compose restart"
Write-Host "   - Dung he thong: docker compose down"
Write-Host "   - Cap nhat:      docker compose pull && docker compose up -d"
Write-Host ""
Write-Host "Ho tro ky thuat & Cong dong: https://beestemsolutions.com.vn" -ForegroundColor Blue
Write-Host "================================================================================"

