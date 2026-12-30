# Schickt neue Kontoauszug-Dateien (CSV oder CAMT-XML) aus dem Exportordner der Banksoftware an WaWOK.
# Die Datei enthaelt bewusst keine Umlaute: Windows PowerShell 5.1 liest Skripte ohne BOM nicht als UTF-8.
#
#   bank_upload.ps1 -Einrichten   fragt Adresse, Mandant, Exportordner und Schluessel ab (je Mandant einmal aufrufen)
#   bank_upload.ps1 -Aufgabe      legt die Windows-Aufgabe an, die taeglich um 09:00 und 15:00 hochlaedt (ohne Fenster)
#   bank_upload.ps1               laedt jetzt hoch
#
# Einstellungen und Protokoll liegen in %APPDATA%\wwok. Der Schluessel wird mit dem Windows-Benutzerkonto verschluesselt
# gespeichert (DPAPI) und ist nur fuer dieses Konto auf diesem PC lesbar.
param([switch]$Einrichten, [switch]$Aufgabe)

$ErrorActionPreference = "Stop"
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$ordnerKonfig = Join-Path $env:APPDATA "wwok"
$dateiKonfig = Join-Path $ordnerKonfig "bank_upload.json"
$dateiLog = Join-Path $ordnerKonfig "bank_upload.log"
$nameAufgabe = "wwok Bank-Upload"

function Write-Protokoll([string]$text) {
    $zeile = "{0:yyyy-MM-dd HH:mm:ss} {1}" -f (Get-Date), $text
    Add-Content -Path $dateiLog -Value $zeile -Encoding utf8
    Write-Host $zeile
}

function Read-Konfig {
    if (-not (Test-Path $dateiKonfig)) { return $null }
    return (Get-Content $dateiKonfig -Raw | ConvertFrom-Json)
}

function Test-Adresse([string]$adresse) {
    # der Schluessel darf nur verschluesselt uebertragen werden; http ist nur fuer die lokale Testumgebung erlaubt
    return ($adresse -match '^https://') -or ($adresse -match '^http://(localhost|127\.0\.0\.1)(:\d+)?$')
}

function Move-Erledigt($datei, [string]$unterordner) {
    $ziel = Join-Path $datei.DirectoryName $unterordner
    New-Item -ItemType Directory -Force $ziel | Out-Null
    $neu = "{0:yyyyMMdd-HHmmss}_{1}" -f (Get-Date), $datei.Name
    Move-Item -LiteralPath $datei.FullName -Destination (Join-Path $ziel $neu)
}

New-Item -ItemType Directory -Force $ordnerKonfig | Out-Null

if ($Einrichten) {
    $konfig = Read-Konfig
    $bisher = ""
    $konten = @()
    if ($konfig) { $bisher = $konfig.adresse; $konten = @($konfig.konten) }
    $adresse = (Read-Host "Adresse von WaWOK, z. B. https://erp.example.de [$bisher]").Trim().TrimEnd("/")
    if (-not $adresse) { $adresse = $bisher }
    if (-not (Test-Adresse $adresse)) { throw "Die Adresse muss mit https:// beginnen." }
    $mandant = (Read-Host "Mandant (Kurzname wie in WaWOK, z. B. OKAY)").Trim()
    if (-not $mandant) { throw "Mandant fehlt." }
    $ordner = (Read-Host "Exportordner der Banksoftware fuer diesen Mandanten").Trim().Trim('"')
    if (-not (Test-Path -LiteralPath $ordner -PathType Container)) { throw "Ordner nicht gefunden: $ordner" }
    $geheim = Read-Host "Schluessel (wird verschluesselt gespeichert)" -AsSecureString
    if ($geheim.Length -lt 32) { throw "Der Schluessel muss mindestens 32 Zeichen haben." }
    $konten = @($konten | Where-Object { $_.mandant -ne $mandant })
    $konten += [pscustomobject]@{ mandant = $mandant; ordner = $ordner; schluessel = (ConvertFrom-SecureString $geheim) }
    [pscustomobject]@{ adresse = $adresse; konten = $konten } | ConvertTo-Json -Depth 4 | Set-Content $dateiKonfig -Encoding utf8
    Write-Host "Gespeichert in $dateiKonfig. Weitere Firma: -Einrichten noch einmal aufrufen. Danach: -Aufgabe."
    exit 0
}

if ($Aufgabe) {
    # Wunsch des Nutzers 08.12.2026: nur 09:00 und 15:00, sonst von Hand; ohne aufblitzendes Fenster
    # (-WindowStyle Hidden zeigt die Konsole trotzdem kurz; conhost --headless gibt es ab Windows 10 22H2 / Windows 11)
    $ps = Join-Path $PSHOME "powershell.exe"
    $argumente = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$PSCommandPath`""
    $conhost = Join-Path $env:SystemRoot "System32\conhost.exe"
    if (Test-Path $conhost) {
        $aktion = New-ScheduledTaskAction -Execute $conhost -Argument "--headless `"$ps`" $argumente"
    } else {
        $aktion = New-ScheduledTaskAction -Execute $ps -Argument $argumente
    }
    $ausloeser = @((New-ScheduledTaskTrigger -Daily -At "09:00"), (New-ScheduledTaskTrigger -Daily -At "15:00"))
    $einstellungen = New-ScheduledTaskSettingsSet -StartWhenAvailable  # PC war aus: beim naechsten Start nachholen
    Register-ScheduledTask -TaskName $nameAufgabe -Action $aktion -Trigger $ausloeser -Settings $einstellungen -Force | Out-Null
    Write-Host "Aufgabe '$nameAufgabe' angelegt: laeuft taeglich um 09:00 und 15:00, solange dieser Benutzer angemeldet ist."
    Write-Host "Von Hand: Start-ScheduledTask -TaskName '$nameAufgabe'  (oder Aufgabenplanung -> Ausfuehren)"
    exit 0
}

$konfig = Read-Konfig
if (-not $konfig) { Write-Protokoll "Nicht eingerichtet. Zuerst: bank_upload.ps1 -Einrichten"; exit 1 }
if (-not (Test-Adresse $konfig.adresse)) { Write-Protokoll "Adresse ohne https, nichts gesendet."; exit 1 }

$fehler = 0
foreach ($konto in @($konfig.konten)) {
    try {
        if (-not (Test-Path -LiteralPath $konto.ordner -PathType Container)) { throw "Ordner fehlt: $($konto.ordner)" }
        # 30 Sekunden Abstand: die Banksoftware soll die Datei fertig geschrieben haben
        $dateien = @(Get-ChildItem -LiteralPath $konto.ordner -File | Where-Object {
            (".csv", ".xml") -contains $_.Extension.ToLower() -and $_.LastWriteTime -lt (Get-Date).AddSeconds(-30) } | Sort-Object LastWriteTime)
        if ($dateien.Count -eq 0) { continue }
        $zeiger = [Runtime.InteropServices.Marshal]::SecureStringToBSTR((ConvertTo-SecureString $konto.schluessel))
        try { $kopf = @{ Authorization = "Bearer " + [Runtime.InteropServices.Marshal]::PtrToStringBSTR($zeiger) } }
        finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($zeiger) }
        $ziel = "$($konfig.adresse)/finanzen/bank/upload/$([uri]::EscapeDataString($konto.mandant))/"
        foreach ($datei in $dateien) {
            $status = 200
            $meldung = ""
            try {
                $antwort = Invoke-WebRequest -Uri $ziel -Method Post -InFile $datei.FullName -ContentType "application/octet-stream" `
                    -Headers $kopf -UseBasicParsing -TimeoutSec 120
                $meldung = $antwort.Content
            } catch {
                $status = 0
                if ($_.Exception.Response) { $status = [int]$_.Exception.Response.StatusCode }
                $meldung = $_.Exception.Message
                $fehler++
            }
            if ($status -eq 200) {
                Write-Protokoll "$($konto.mandant): $($datei.Name) eingelesen: $meldung"
                Move-Erledigt $datei "erledigt"
            } elseif ($status -eq 413) {
                # zu gross: ein neuer Versuch hilft nicht
                Write-Protokoll "$($konto.mandant): $($datei.Name) zu gross (Status 413, Ordner 'fehler'). Export in der Banksoftware auf einen kuerzeren Zeitraum stellen."
                Move-Erledigt $datei "fehler"
            } elseif ($status -eq 422) {
                # WaWOK kann die Datei nicht lesen: ein neuer Versuch hilft nicht
                Write-Protokoll "$($konto.mandant): $($datei.Name) nicht lesbar (Status 422, Ordner 'fehler'). Spalten in der Banksoftware pruefen."
                Move-Erledigt $datei "fehler"
            } elseif ($status -eq 409) {
                # Konto der Datei gehoert nicht zu diesem Mandanten: liegen lassen (gemeinsamer Ordner: die andere Firma nimmt sie)
                $fehler--
                Write-Protokoll "$($konto.mandant): $($datei.Name) gehoert zu einem Konto, das bei $($konto.mandant) nicht eingetragen ist. Die Datei bleibt liegen (falscher Ordner? Sonst Konto in WaWOK eintragen: Verwaltung, Mandanten, Konten)."
            } elseif ($status -eq 403) {
                Write-Protokoll "$($konto.mandant): Zugriff verweigert. Schluessel und Mandant pruefen; die Dateien bleiben liegen."
                break
            } elseif ($status -eq 0) {
                Write-Protokoll "$($konto.mandant): WaWOK nicht erreichbar: $meldung. Naechster Versuch folgt."
                break
            } else {
                # Fehler bei dieser einen Datei: die uebrigen trotzdem senden, diese beim naechsten Lauf erneut
                Write-Protokoll "$($konto.mandant): $($datei.Name) nicht eingelesen (Status $status): $meldung. Naechster Versuch folgt."
            }
        }
    } catch {
        # z. B. Schluessel mit anderem Windows-Konto gespeichert oder Datei beim Verschieben gesperrt: naechstes Konto trotzdem
        $fehler++
        Write-Protokoll "$($konto.mandant): $($_.Exception.Message)"
    }
}
if ($fehler) { exit 1 }
