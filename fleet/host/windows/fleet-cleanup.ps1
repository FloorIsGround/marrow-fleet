# Self-cleaning retention & maintenance script for a Windows marrow-fleet host.
# Safe to run concurrently with active tests (checks per-run .active.lock exclusive lock).
param(
  [string]$FleetRoot = $(Join-Path $env:LOCALAPPDATA "marrow-fleet"),
  [switch]$Json,
  [switch]$Quiet,
  [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

$retCfgPath = Join-Path $FleetRoot "retention.json"
$cfg = @{
  retention_days         = 7
  max_runs               = 50
  max_runs_gb            = 20
  tmp_max_age_hours      = 4
  cache_retention_days   = 14
  max_cache_gb           = 5
  runtime_retention_days = 14
  max_custom_runtimes    = 5
  log_max_bytes          = 5242880
}
$runtimesDir = Join-Path $FleetRoot "runtime"
if (Test-Path $retCfgPath) {
  $loaded = Get-Content -Raw $retCfgPath | ConvertFrom-Json
  foreach ($k in @($cfg.Keys)) {
    if ($null -ne $loaded.$k) { $cfg[$k] = [int64]$loaded.$k }
  }
  if ($loaded.runtimes_dir) { $runtimesDir = [string]$loaded.runtimes_dir }
}

foreach ($sub in @("runs", "tmp", "cache\clots", "cache\src", "cache\jars", "cache\scenarios", "cache\configs", "locks", "logs")) {
  New-Item -ItemType Directory -Force -Path (Join-Path $FleetRoot $sub) | Out-Null
}

function Test-LockHeld([string]$LockPath) {
  if (-not (Test-Path $LockPath)) { return $false }
  try {
    $fs = [System.IO.File]::Open($LockPath, [System.IO.FileMode]::Open, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None)
    $fs.Close()
    return $false
  } catch {
    return $true
  }
}

function Get-DirBytes([string]$Path) {
  if (-not (Test-Path $Path)) { return [int64]0 }
  $item = Get-Item -LiteralPath $Path -ErrorAction SilentlyContinue
  if (-not $item) { return [int64]0 }
  if (-not $item.PSIsContainer) { return [int64]$item.Length }
  $sum = (Get-ChildItem -LiteralPath $Path -Recurse -File -ErrorAction SilentlyContinue | Measure-Object -Property Length -Sum).Sum
  if ($null -eq $sum) { return [int64]0 }
  return [int64]$sum
}

function Remove-SafePath([string]$Path) {
  $sz = Get-DirBytes $Path
  if (-not $DryRun) {
    Remove-Item -LiteralPath $Path -Recurse -Force -ErrorAction SilentlyContinue
  }
  return $sz
}

$now = [DateTime]::UtcNow
$removedRuns = 0
$removedTmp = 0
$removedCache = 0
$removedRuntimes = 0
[int64]$freedBytes = 0

# 1. Prune stale tmp entries
$tmpDir = Join-Path $FleetRoot "tmp"
foreach ($e in @(Get-ChildItem -LiteralPath $tmpDir -ErrorAction SilentlyContinue)) {
  $lock = Join-Path $e.FullName ".active.lock"
  if ($e.PSIsContainer -and (Test-LockHeld $lock)) { continue }
  $ageHours = ($now - $e.LastWriteTimeUtc).TotalHours
  if ($ageHours -ge $cfg.tmp_max_age_hours) {
    $freedBytes += Remove-SafePath $e.FullName
    $removedTmp++
  }
}

# 2. Prune runs by age, count, and size
$runsDir = Join-Path $FleetRoot "runs"
$runList = New-Object System.Collections.ArrayList
foreach ($e in @(Get-ChildItem -LiteralPath $runsDir -Directory -ErrorAction SilentlyContinue | Sort-Object LastWriteTimeUtc)) {
  if (Test-LockHeld (Join-Path $e.FullName ".active.lock")) { continue }
  $ageDays = ($now - $e.LastWriteTimeUtc).TotalDays
  if ($ageDays -gt $cfg.retention_days) {
    $freedBytes += Remove-SafePath $e.FullName
    $removedRuns++
  } else {
    [void]$runList.Add([PSCustomObject]@{ Path = $e.FullName; Bytes = (Get-DirBytes $e.FullName) })
  }
}

while ($runList.Count -gt $cfg.max_runs) {
  $oldest = $runList[0]
  $runList.RemoveAt(0)
  $freedBytes += Remove-SafePath $oldest.Path
  $removedRuns++
}

[int64]$maxRunsBytes = [int64]$cfg.max_runs_gb * 1GB
[int64]$totalRunsBytes = 0
foreach ($r in $runList) { $totalRunsBytes += $r.Bytes }
while ($runList.Count -gt 0 -and $totalRunsBytes -gt $maxRunsBytes) {
  $oldest = $runList[0]
  $runList.RemoveAt(0)
  $freedBytes += Remove-SafePath $oldest.Path
  $totalRunsBytes -= $oldest.Bytes
  $removedRuns++
}

# 3. Prune build & artifact cache (clots + src + jars + scenarios)
$cacheList = New-Object System.Collections.ArrayList
foreach ($sub in @("cache\clots", "cache\src", "cache\jars", "cache\scenarios", "cache\configs")) {
  $cdir = Join-Path $FleetRoot $sub
  foreach ($e in @(Get-ChildItem -LiteralPath $cdir -ErrorAction SilentlyContinue | Sort-Object LastWriteTimeUtc)) {
    $ageDays = ($now - $e.LastWriteTimeUtc).TotalDays
    if ($ageDays -gt $cfg.cache_retention_days) {
      $freedBytes += Remove-SafePath $e.FullName
      $removedCache++
    } else {
      [void]$cacheList.Add([PSCustomObject]@{ Path = $e.FullName; Bytes = (Get-DirBytes $e.FullName) })
    }
  }
}

[int64]$maxCacheBytes = [int64]$cfg.max_cache_gb * 1GB
[int64]$totalCacheBytes = 0
foreach ($c in $cacheList) { $totalCacheBytes += $c.Bytes }
while ($cacheList.Count -gt 0 -and $totalCacheBytes -gt $maxCacheBytes) {
  $oldest = $cacheList[0]
  $cacheList.RemoveAt(0)
  $freedBytes += Remove-SafePath $oldest.Path
  $totalCacheBytes -= $oldest.Bytes
  $removedCache++
}

# 3b. Prune custom commit-built runtimes (ONLY git-* / local-* dirs; never touch pinned releases)
$anySlotActive = $false
foreach ($lf in @(Get-ChildItem (Join-Path $FleetRoot "locks\*-slot-*.lock") -ErrorAction SilentlyContinue)) {
  if (Test-LockHeld $lf.FullName) { $anySlotActive = $true; break }
}
if (-not $anySlotActive) {
  $queueRoot = Join-Path $FleetRoot "locks\queue"
  if (Test-Path -LiteralPath $queueRoot) {
    foreach ($wf in @(Get-ChildItem -LiteralPath $queueRoot -Recurse -File -Filter "*.wait" -ErrorAction SilentlyContinue)) {
      if (Test-LockHeld $wf.FullName) { $anySlotActive = $true; break }
    }
  }
}
if ((-not $anySlotActive) -and $runtimesDir -and (Test-Path $runtimesDir)) {
  $customRts = New-Object System.Collections.ArrayList
  foreach ($e in @(Get-ChildItem -LiteralPath $runtimesDir -Directory -ErrorAction SilentlyContinue | Sort-Object LastWriteTimeUtc)) {
    if (-not ($e.Name.StartsWith("git-") -or $e.Name.StartsWith("local-"))) { continue }
    $ageDays = ($now - $e.LastWriteTimeUtc).TotalDays
    if ($ageDays -gt $cfg.runtime_retention_days) {
      $freedBytes += Remove-SafePath $e.FullName
      $removedRuntimes++
    } else {
      [void]$customRts.Add($e)
    }
  }
  while ($customRts.Count -gt $cfg.max_custom_runtimes) {
    $oldest = $customRts[0]
    $customRts.RemoveAt(0)
    $freedBytes += Remove-SafePath $oldest.FullName
    $removedRuntimes++
  }
}

# 4. Cap maintenance log size
$logFile = Join-Path $FleetRoot "logs\maintenance.log"
if ((Test-Path $logFile) -and ((Get-Item $logFile).Length -gt $cfg.log_max_bytes) -and (-not $DryRun)) {
  $lines = Get-Content $logFile -Tail 200
  Set-Content -Path $logFile -Value $lines -Encoding UTF8
}

$summary = [ordered]@{
  ok             = $true
  root           = $FleetRoot
  dry_run        = [bool]$DryRun
  timestamp      = $now.ToString("yyyy-MM-ddTHH:mm:ssZ")
  removed_runs     = $removedRuns
  removed_tmp      = $removedTmp
  removed_cache    = $removedCache
  removed_runtimes = $removedRuntimes
  freed_mb         = [Math]::Round($freedBytes / 1MB, 2)
  remaining_runs = $runList.Count
  runs_mb        = [Math]::Round($totalRunsBytes / 1MB, 2)
  cache_mb       = [Math]::Round($totalCacheBytes / 1MB, 2)
}

$jsonText = $summary | ConvertTo-Json -Compress
if (-not $DryRun) {
  Add-Content -Path $logFile -Value $jsonText -Encoding UTF8
}

if ($Json) {
  Write-Output $jsonText
} elseif (-not $Quiet) {
  Write-Output "[cleanup] root=$FleetRoot removed_runs=$removedRuns removed_tmp=$removedTmp removed_cache=$removedCache freed=$($summary.freed_mb)MiB remaining_runs=$($summary.remaining_runs) ($($summary.runs_mb)MiB)"
}
