param(
    [Parameter(Mandatory=$true)][ValidateRange(1,2147483647)][int]$SourceId,
    [Parameter(Mandatory=$true)][ValidatePattern('^[a-z0-9]{20}$')][string]$FolderId,
    [switch]$SendToModels
)
$ErrorActionPreference = 'Stop'
$root = Join-Path $env:LOCALAPPDATA 'AutomationDocs\StoreDocReader'
$reader = Import-Clixml -LiteralPath (Join-Path $root 'reader.dpapi.xml')
if ($reader.UserName -cnotmatch '^[a-z0-9-]+\.mdb\.yandexcloud\.net$') { throw 'Unexpected StoreDoc host' }
$python = Join-Path $root 'Scripts\python.exe'
$pilot = Join-Path $PSScriptRoot 'compare_models.py'
$params = @('--source-id', $SourceId, '--folder-id', $FolderId, '--ca', (Join-Path $root 'RootCA.pem'))
if ($SendToModels) { $params += '--send' }
$OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$payload = @{host=$reader.UserName; password=$reader.GetNetworkCredential().Password}
try {
    ConvertTo-Json -Compress -InputObject $payload | & $python -B -X utf8 -u $pilot @params
    if ($LASTEXITCODE) {throw 'Comparison failed. Do not retry paid calls automatically.'}
} finally {
    $payload.Clear()
}
