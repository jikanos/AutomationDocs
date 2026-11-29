param([string]$Template, [string]$Username)

$ErrorActionPreference = 'Stop'
$directory = Join-Path $env:LOCALAPPDATA 'AutomationDocs'
$secretPath = Join-Path $directory 'ocr-atlas.dpapi'

if (!$Template) { $Template = Read-Host 'Paste the Atlas connection string template' }
$template = $Template.Trim()
if ($template -notmatch '^mongodb\+srv://<db_username>:<db_password>@[A-Za-z0-9.-]+\.mongodb\.net(?:/[^ ]*)?$') {
    throw 'Use the Atlas SRV template with the <db_username> and <db_password> placeholders.'
}
if (!$Username) { $Username = Read-Host 'Database username' }
$username = $Username.Trim()
$password = Read-Host 'Database password (hidden)' -AsSecureString
if (!$username -or !$password.Length) { throw 'Enter the username and password.' }
$encodedName = [Uri]::EscapeDataString($username)
$encodedPassword = [Uri]::EscapeDataString([Net.NetworkCredential]::new('', $password).Password)
$uri = $template.Replace('<db_username>', $encodedName).Replace('<db_password>', $encodedPassword)
Add-Type -AssemblyName System.Security
$plainBytes = [Text.Encoding]::Unicode.GetBytes($uri)
try {
    $encryptedBytes = [Security.Cryptography.ProtectedData]::Protect(
        $plainBytes, $null, [Security.Cryptography.DataProtectionScope]::CurrentUser)
} finally {
    [Array]::Clear($plainBytes, 0, $plainBytes.Length)
}
$encrypted = [BitConverter]::ToString($encryptedBytes).Replace('-', '')
[void][IO.Directory]::CreateDirectory($directory)
[IO.File]::WriteAllText($secretPath, $encrypted)
Write-Host 'Atlas connection saved for your Windows user.'
