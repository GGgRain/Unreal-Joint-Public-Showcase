<#
.SYNOPSIS
    Moves a Joint manager made in the editor (or from a joint-text document) to a .jdsl file, keeping its nodes:
    their objects and guids stay, so level sequences, node pointers and translations that point at them keep working.

.DESCRIPTION
    Docs/JointDslGrammar.md 4.2. With the editor closed:
    1. JointScript export: the asset as a joint-text document, with the guid of every node.
    2. joint_dsl.py convert --adopt: the .jdsl file (text keys kept), and the adopt document: what the file compiles to, with
       the guid of the asset's node each node was made from. It stops when the file doesn't make the same graph, or when it
       can't tell which node a node was made from.
    3. JointScript apply -DryRun of the adopt document: it must plan no create, remove or replace of a node with an instance
       (nodes, fragments). Comment boxes, connectors and reroutes may be made again.
    4. (Not with -DryRun.) Apply the adopt document (the nodes are renamed in place), unlink a previous link, link the asset
       to the .jdsl file, apply it, and check that status reports them in sync.
    The temporary files are under <Project>/Saved/JointDSL/Adopt.

.EXAMPLE
    .\AdoptAsset.ps1 -Asset /Game/Narrative/JM_Intro -Out JointScripts/Game/Narrative/JM_Intro.jdsl -Import joint-native.jdsl
.EXAMPLE
    .\AdoptAsset.ps1 -Asset /Game/Narrative/JM_Intro -Out Saved/JM_Intro.jdsl -DryRun     # the checks only; nothing is saved
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Asset,
    [Parameter(Mandatory = $true)][string]$Out,
    [string[]]$Import = @('joint-native.jdsl'),
    [string]$Project,
    [string]$EngineRoot = $env:UE_ENGINE_ROOT,
    # Run the checks of steps 1 to 3 only. The asset is not changed.
    [switch]$DryRun,
    # Write over an existing .jdsl file.
    [switch]$Force
)
$ErrorActionPreference = 'Stop'

# A .jdsl file this run made, removed when it stops before the asset is changed.
$script:MadeFile = $null

function Fail([string]$Message) {
    if ($script:MadeFile -and (Test-Path -LiteralPath $script:MadeFile)) { Remove-Item -LiteralPath $script:MadeFile -Force }
    Write-Host "AdoptAsset: $Message" -ForegroundColor Red
    exit 1
}

$JointScript = Join-Path $PSScriptRoot '..\..\Joint\Tools\JointScript.ps1'
if (-not (Test-Path -LiteralPath $JointScript)) { Fail "Joint's JointScript.ps1 is not next to this plugin ($JointScript)." }
$JointDsl = Join-Path $PSScriptRoot 'joint_dsl.py'
# powershell -File passes a list as one string.
$Import = @($Import | ForEach-Object { $_ -split ',' } | ForEach-Object { $_.Trim() } | Where-Object { $_ })

if (-not $Project) {
    $directory = (Get-Location).Path
    while ($directory) {
        $found = Get-ChildItem -LiteralPath $directory -Filter *.uproject -File -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($found) { $Project = $found.FullName; break }
        $parent = Split-Path -Parent $directory
        if ($parent -eq $directory) { break }
        $directory = $parent
    }
}
if (-not $Project -or -not (Test-Path -LiteralPath $Project)) { Fail 'No .uproject found. Pass -Project.' }
$Project = (Resolve-Path -LiteralPath $Project).Path
$ProjectDirectory = Split-Path -Parent $Project

$OutPath = if ([System.IO.Path]::IsPathRooted($Out)) { $Out } else { Join-Path $ProjectDirectory $Out }
$OutPath = [System.IO.Path]::GetFullPath($OutPath)
if ((Test-Path -LiteralPath $OutPath) -and -not $Force -and -not $DryRun) { Fail "[$OutPath] exists. Pass -Force to write over it." }

$Name = ($Asset.TrimStart('/') -replace '[/\\]', '_')
$Work = Join-Path $ProjectDirectory "Saved\JointDSL\Adopt\$Name"
New-Item -ItemType Directory -Force -Path $Work | Out-Null
$Export = Join-Path $Work 'export.joint.json'
$AdoptDocument = Join-Path $Work 'adopt.joint.json'
# A dry run writes the .jdsl file next to the one it would write (it finds the same vocabularies there), and removes it.
$JdslPath = if ($DryRun) { [System.IO.Path]::ChangeExtension($OutPath, '.adopt-dryrun.jdsl') } else { $OutPath }
if ($DryRun -or -not (Test-Path -LiteralPath $JdslPath)) { $script:MadeFile = $JdslPath }

$Common = @{ Project = $Project }
if ($EngineRoot) { $Common.EngineRoot = $EngineRoot }

function Invoke-JointScript([hashtable]$Arguments, [string]$Step) {
    $report = Join-Path $Work "$Step.report.json"
    & $JointScript @Common @Arguments -Report $report | ForEach-Object { if ("$_" -match '^JointScript ') { Write-Host $_ } }
    $code = $LASTEXITCODE
    $data = if (Test-Path -LiteralPath $report) { Get-Content -LiteralPath $report -Raw -Encoding UTF8 | ConvertFrom-Json } else { $null }
    return @{ Code = $code; Report = $data }
}

Write-Host "`n== 1. Export $Asset ==" -ForegroundColor Cyan
$step = Invoke-JointScript @{ Op = 'export'; Asset = $Asset; Path = $Export; Force = $true } 'export'
if ($step.Code -ne 0) { Fail "The export failed (exit code $($step.Code))." }

Write-Host "`n== 2. Convert ==" -ForegroundColor Cyan
New-Item -ItemType Directory -Force -Path (Split-Path -Parent $JdslPath) | Out-Null
$convert = @($JointDsl, 'convert', $Export, '--out', $JdslPath, '--adopt', $AdoptDocument)
foreach ($vocabulary in $Import) { $convert += @('--import', $vocabulary) }
& python @convert
if ($LASTEXITCODE -ne 0) { Fail "The conversion can't adopt the asset's nodes (above). Nothing was changed." }

Write-Host "`n== 3. Dry run of the adopt document ==" -ForegroundColor Cyan
$step = Invoke-JointScript @{ Op = 'apply'; Path = $AdoptDocument; DryRun = $true } 'dryrun'
if ($step.Code -ne 0) { Fail "The dry run failed (exit code $($step.Code))." }
$operations = @($step.Report.results | ForEach-Object { $_.operations } | Where-Object { $_ })
$replaced = @($operations | Where-Object { $_.op -in @('create', 'remove', 'replace') -and $_.kind -notin @('comment', 'connector', 'reroute') })
if ($replaced.Count -gt 0) {
    $replaced | ForEach-Object { Write-Host ("  {0} {1} ({2})" -f $_.op, $_.id, $_.kind) }
    Fail "Adopting would make or remove $($replaced.Count) node(s) above. Nothing was changed."
}
$renamed = @($operations | Where-Object { $_.op -eq 'rename' }).Count
Write-Host "No node is made or removed: $renamed renamed, $($operations.Count) operation(s) in all."

if ($DryRun) {
    Copy-Item -LiteralPath $JdslPath -Destination (Join-Path $Work ([System.IO.Path]::GetFileName($OutPath))) -Force
    Remove-Item -LiteralPath $JdslPath -Force
    Write-Host "`nDry run: the asset was not changed. The file it would write is in [$Work]." -ForegroundColor Green
    exit 0
}

Write-Host "`n== 4. Adopt ==" -ForegroundColor Cyan
# From here the asset changes: the file stays, whatever happens.
$script:MadeFile = $null
$step = Invoke-JointScript @{ Op = 'apply'; Path = $AdoptDocument } 'apply-adopt'
if ($step.Code -ne 0) { Fail "Applying the adopt document failed (exit code $($step.Code))." }

$step = Invoke-JointScript @{ Op = 'status'; Asset = $Asset } 'status-before'
$linked = @($step.Report.results | Where-Object { $_.storedPath -and $_.file -and ([System.IO.Path]::GetFullPath($_.file) -ne $OutPath) })
if ($linked.Count -gt 0) {
    $step = Invoke-JointScript @{ Op = 'unlink'; Asset = $Asset } 'unlink'
    if ($step.Code -ne 0) { Fail "Unlinking the previous file failed (exit code $($step.Code))." }
}

$step = Invoke-JointScript @{ Op = 'link'; Asset = $Asset; Path = $OutPath } 'link'
if ($step.Code -ne 0) { Fail "Linking [$OutPath] failed (exit code $($step.Code))." }
$step = Invoke-JointScript @{ Op = 'apply'; Path = $OutPath } 'apply'
if ($step.Code -ne 0) { Fail "Applying [$OutPath] failed (exit code $($step.Code))." }
$made = @($step.Report.results | ForEach-Object { $_.operations } | Where-Object { $_ -and $_.op -in @('create', 'remove', 'replace') -and $_.kind -notin @('comment', 'connector', 'reroute') })
if ($made.Count -gt 0) { Fail "Applying the file made or removed $($made.Count) node(s) after the adopt. Check the asset." }

$step = Invoke-JointScript @{ Op = 'status'; Path = $OutPath } 'status'
if ($step.Code -ne 0) { Fail "The asset is not in sync with [$OutPath] (exit code $($step.Code))." }

Remove-Item -LiteralPath $Work -Recurse -Force -ErrorAction SilentlyContinue
Write-Host "`n$Asset now comes from [$OutPath]. Commit the file with the saved asset." -ForegroundColor Green
