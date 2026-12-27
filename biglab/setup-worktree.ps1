[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$targetBranch = 'biglab-arceos-async-io'
$baseBranch = 'ch8'
$sourceRoot = Split-Path -Parent $PSScriptRoot

function Invoke-RepoGit {
    param([string]$Directory, [string[]]$GitArguments)
    $gitOutput = @(& git -C $Directory @GitArguments 2>&1)
    if ($LASTEXITCODE -ne 0) {
        throw ($gitOutput -join [Environment]::NewLine)
    }
    return $gitOutput
}

$repoRoot = [string](Invoke-RepoGit -Directory $sourceRoot -GitArguments @('rev-parse', '--show-toplevel'))
$repoRoot = [System.IO.Path]::GetFullPath($repoRoot.Trim())
$sourceRoot = [System.IO.Path]::GetFullPath($sourceRoot)
if (-not $sourceRoot.Equals($repoRoot, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw 'Run this script from the biglab directory of the original repository.'
}
if (-not (Test-Path -LiteralPath (Join-Path $repoRoot '.git') -PathType Container)) {
    throw 'Use the script in the original checkout, not the copy inside a linked worktree.'
}

$targetPath = [System.IO.Path]::GetFullPath((Join-Path $repoRoot 'worktrees\biglab'))
$rootPrefix = $repoRoot.TrimEnd('\', '/') + [System.IO.Path]::DirectorySeparatorChar
if (-not $targetPath.StartsWith($rootPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw 'The worktree path must stay inside the original repository directory.'
}

$files = @('README.md', 'arceos-async-io-experiment.md', 'setup-worktree.ps1')
foreach ($file in $files) {
    if (-not (Test-Path -LiteralPath (Join-Path $PSScriptRoot $file) -PathType Leaf)) {
        throw "Missing source file: $file"
    }
}

$originalBranch = [string](Invoke-RepoGit -Directory $repoRoot -GitArguments @('branch', '--show-current'))
$null = Invoke-RepoGit -Directory $repoRoot -GitArguments @('rev-parse', '--verify', "refs/heads/$baseBranch")

if (Test-Path -LiteralPath $targetPath) {
    $existingRoot = [string](Invoke-RepoGit -Directory $targetPath -GitArguments @('rev-parse', '--show-toplevel'))
    $existingRoot = [System.IO.Path]::GetFullPath($existingRoot.Trim())
    $existingBranch = [string](Invoke-RepoGit -Directory $targetPath -GitArguments @('branch', '--show-current'))
    if (-not $existingRoot.Equals($targetPath, [System.StringComparison]::OrdinalIgnoreCase) -or
        $existingBranch.Trim() -ne $targetBranch) {
        throw 'The target directory exists but is not the expected biglab worktree.'
    }
} else {
    $existingBranches = @(Invoke-RepoGit -Directory $repoRoot -GitArguments @('branch', '--list', '--format=%(refname:short)', $targetBranch))
    if ($existingBranches.Count -gt 0) {
        $null = Invoke-RepoGit -Directory $repoRoot -GitArguments @('worktree', 'add', $targetPath, $targetBranch)
    } else {
        $null = Invoke-RepoGit -Directory $repoRoot -GitArguments @('worktree', 'add', '-b', $targetBranch, $targetPath, $baseBranch)
    }
}

$excludeValue = [string](Invoke-RepoGit -Directory $repoRoot -GitArguments @('rev-parse', '--git-path', 'info/exclude'))
if ([System.IO.Path]::IsPathRooted($excludeValue.Trim())) {
    $excludePath = [System.IO.Path]::GetFullPath($excludeValue.Trim())
} else {
    $excludePath = [System.IO.Path]::GetFullPath((Join-Path $repoRoot $excludeValue.Trim()))
}
$excludeEntries = @()
if (Test-Path -LiteralPath $excludePath) {
    $excludeEntries = @(Get-Content -LiteralPath $excludePath)
}
if ($excludeEntries -notcontains '/worktrees/') {
    Add-Content -LiteralPath $excludePath -Value "`n/worktrees/" -Encoding UTF8
}

$destinationDirectory = Join-Path $targetPath 'biglab'
$null = New-Item -ItemType Directory -Path $destinationDirectory -Force

# Validate every existing destination before copying any source file.
foreach ($file in $files) {
    $source = Join-Path $PSScriptRoot $file
    $destination = Join-Path $destinationDirectory $file
    if ((Test-Path -LiteralPath $destination) -and
        (Get-FileHash -LiteralPath $source).Hash -ne (Get-FileHash -LiteralPath $destination).Hash) {
        throw "Existing destination differs; merge it manually: $destination"
    }
}
foreach ($file in $files) {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot $file) -Destination (Join-Path $destinationDirectory $file)
}

$relativeFiles = @($files | ForEach-Object { 'biglab/' + $_ })
$null = Invoke-RepoGit -Directory $targetPath -GitArguments (@('add', '--') + $relativeFiles)
$stagedFiles = @(Invoke-RepoGit -Directory $targetPath -GitArguments (@('diff', '--cached', '--name-only', '--') + $relativeFiles))
if ($stagedFiles.Count -gt 0) {
    $null = Invoke-RepoGit -Directory $targetPath -GitArguments (@('commit', '--only', '-m', 'docs(biglab): add experiment guide and worktree setup', '--') + $relativeFiles)
}

$finalBranch = [string](Invoke-RepoGit -Directory $repoRoot -GitArguments @('branch', '--show-current'))
if ($finalBranch.Trim() -ne $originalBranch.Trim()) {
    throw 'The original directory branch changed during setup; check for concurrent Git activity.'
}
Write-Output "Reading directory: $repoRoot"
Write-Output "Reading branch: $($finalBranch.Trim())"
Write-Output "Biglab directory: $targetPath"
Write-Output "Biglab branch: $targetBranch"
Write-Output ('Guide: ' + (Join-Path $destinationDirectory 'arceos-async-io-experiment.md'))
