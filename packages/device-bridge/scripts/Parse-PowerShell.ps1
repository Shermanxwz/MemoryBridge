[CmdletBinding()]
param([string]$Root)
$ErrorActionPreference = 'Stop'
# Windows PowerShell 5.1 can evaluate parameter defaults before PSScriptRoot is set.
if ([string]::IsNullOrWhiteSpace($Root)) { $Root = Split-Path -Parent $PSScriptRoot }
$Root = (Resolve-Path -LiteralPath $Root).ProviderPath
$files = @(Get-ChildItem -LiteralPath (Join-Path $Root 'windows') -Filter '*.ps1' -Recurse)
if ($files.Count -eq 0) { throw 'No Windows PowerShell scripts found; refusing an empty validation' }
$failed = $false
foreach ($file in $files) {
    $tokens = $null
    $parseErrors = $null
    [Management.Automation.Language.Parser]::ParseFile($file.FullName, [ref]$tokens, [ref]$parseErrors) | Out-Null
    if ($parseErrors.Count -gt 0) {
        $failed = $true
        $parseErrors | Format-List Message, Extent
    } else { Write-Host ('PARSE OK ' + $file.Name) }
}
if ($failed) { exit 1 }
