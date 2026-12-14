param(
    [Parameter(Mandatory=$true)][long]$SourceId,
    [Parameter(Mandatory=$true)][string]$FolderId,
    [switch]$SendToModel
)
$ErrorActionPreference = 'Stop'
if ($SourceId -lt 1) {throw 'Expected a positive source ID'}
$readerPath = Join-Path $env:LOCALAPPDATA 'AutomationDocs\StoreDocReader'
$reader = Import-Clixml -LiteralPath (Join-Path $readerPath 'reader.dpapi.xml')
if ($reader.UserName -cnotmatch '^[a-z0-9-]+\.mdb\.yandexcloud\.net {throw 'Unexpected StoreDoc host'}
$python = Join-Path $readerPath 'Scripts\python.exe'
$ca = Join-Path $readerPath 'RootCA.pem'
$scriptPath = Join-Path $PSScriptRoot 'pilot_storedoc.py'
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$payload = @{host=$reader.UserName; password=$reader.GetNetworkCredential().Password}
try {
    if ($SendToModel) {
        Write-Host "One paid request to YandexGPT Pro 5.1 with the OCR text of source $SourceId. No database changes."
        do {
            $secret = Read-Host 'API key (Enter to cancel)' -AsSecureString
            if (!$secret.Length) {Write-Output 'Cancelled.'; return}
            $key = [PSCredential]::new('api',$secret).GetNetworkCredential().Password.Trim() -replace '^Api-Key\s+', ''
            if ($key -cmatch '^[!-~]+$') {break}
            Write-Host 'Invalid paste. Use the secret key only. Try Shift+Insert.'
        } while ($true)
        $payload.key = $key
    }
    ConvertTo-Json -Compress -InputObject $payload |
        & $python -B -u -X utf8 $scriptPath --source-id $SourceId --folder-id $FolderId --ca $ca
    if ($LASTEXITCODE) {throw 'StoreDoc pilot failed'}
} finally {
    $payload.Clear()
    $key = $null
    if ($secret) {$secret.Dispose()}
}
) {throw 'Unexpected StoreDoc host'}
$python = Join-Path $readerPath 'Scripts\python.exe'
$ca = Join-Path $readerPath 'RootCA.pem'
$scriptPath = Join-Path $PSScriptRoot 'pilot_storedoc.py'
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$payload = @{password=$reader.GetNetworkCredential().Password}
try {
    if ($SendToModel) {
        Write-Host "One paid request to YandexGPT Pro 5.1 with the OCR text of source $SourceId. No database changes."
        do {
            $secret = Read-Host 'API key (Enter to cancel)' -AsSecureString
            if (!$secret.Length) {Write-Output 'Cancelled.'; return}
            $key = [PSCredential]::new('api',$secret).GetNetworkCredential().Password.Trim() -replace '^Api-Key\s+', ''
            if ($key -cmatch '^[!-~]+$') {break}
            Write-Host 'Invalid paste. Use the secret key only. Try Shift+Insert.'
        } while ($true)
        $payload.key = $key
    }
    ConvertTo-Json -Compress -InputObject $payload |
        & $python -B -u -X utf8 $scriptPath --source-id $SourceId --folder-id $FolderId --ca $ca
    if ($LASTEXITCODE) {throw 'StoreDoc pilot failed'}
} finally {
    $payload.Clear()
    $key = $null
    if ($secret) {$secret.Dispose()}
}
