# Self-contained Windows host worker for marrow-fleet.
# Supports: doctor | status | compile | server | client | fuzz | bench | prune
# Uses OS-enforced exclusive FileStream locks for cross-process parallel + queued slot scheduling.
param(
  [Parameter(Mandatory = $true, Position = 0)]
  [ValidateSet("doctor", "status", "compile", "server", "client", "multiplayer", "fuzz", "bench", "java", "prune")]
  [string]$Command,

  [string]$FleetRoot = $(Join-Path $env:LOCALAPPDATA "marrow-fleet"),
  [string]$MarrowRuntimeDirOverride = "",
  [string]$RunId = "",
  [string]$Clot = "",
  [string]$ClientClot = "",
  [switch]$NoClientClot,
  [switch]$VanillaServer,
  [string]$ServerBin = "",
  [string[]]$ServerArgs = @(),
  [string[]]$ServerEnvs = @(),
  [string]$ServerReadyPattern = "",
  [string]$ServerStopMode = "",
  [string]$ServerRconPassword = "",
  [string]$ExternalServer = "",
  [switch]$OpClients,
  [string]$ClientXmx = "1536M",
  [int]$MpWidth = 640,
  [int]$MpHeight = 360,
  [string[]]$MpClients = @(),
  [string[]]$ServerExpectLogs = @(),
  [string[]]$ServerForbidLogs = @(),
  [string]$AgentJar = "",
  [string]$BridgeJar = "",
  [string]$SrcDir = "",
  [string]$OutClot = "",
  [string]$Scenario = "",
  [string]$McVersion = "26.4.1",
  [string]$RenderMode = "auto",
  [string]$ServerXmx = "2G",
  [string]$LevelType = "flat",
  [string]$LevelSeed = "",
  [double]$CmdDelaySec = 1.0,
  [double]$PostCmdWaitSec = 1.0,
  [int]$StopTimeoutSec = 60,
  [int]$TimeoutSec = 180,
  [int]$QueueTimeoutSec = 900,
  [int]$MaxCpuSlots = 2,
  [int]$MaxGpuSlots = 1,
  [int]$FuzzRuns = 40,
  [int]$FuzzSteps = 40,
  [double]$FuzzFaultRate = 0.1,
  [string]$Seed = "",
  [string]$MainClass = "",
  [string[]]$ProbeJars = @(),
  [string[]]$ModConfigs = @(),
  [string[]]$BenchJars = @(),
  [string[]]$BenchArgs = @(),
  [string[]]$JvmArgs = @(),
  [string[]]$ExpectLogs = @(),
  [string[]]$ForbidLogs = @(),
  [string[]]$ExpectShots = @(),
  [string[]]$ServerCmds = @(),
  [string[]]$Stage1ExpectLogs = @(),
  [string[]]$Stage1ForbidLogs = @(),
  [string]$RestartPhasesB64 = "",
  [switch]$Restart,
  [string[]]$RestartCmds = @(),
  [string[]]$RestartExpectLogs = @(),
  [string[]]$RestartForbidLogs = @(),
  [switch]$NoAgent,
  [switch]$AcceptEula,
  [switch]$RegistryBuild,
  [switch]$AllowInputWrite,
  [switch]$SoundTest,
  [int]$MaxFps = 0,
  [switch]$GpuExclusive,
  [switch]$RegexLogs,
  [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

$hostCfgPath = Join-Path $FleetRoot "host.json"
$hostCfg = if (Test-Path $hostCfgPath) { Get-Content -Raw $hostCfgPath | ConvertFrom-Json } else { $null }
$HostMaxCpuSlots = if ($hostCfg -and $hostCfg.max_parallel_cpu) { [int]$hostCfg.max_parallel_cpu } else { 2 }
$HostMaxGpuSlots = if ($hostCfg -and $hostCfg.max_parallel_gpu) { [int]$hostCfg.max_parallel_gpu } else { 1 }
if (-not $PSBoundParameters.ContainsKey("MaxCpuSlots")) { $MaxCpuSlots = $HostMaxCpuSlots }
if (-not $PSBoundParameters.ContainsKey("MaxGpuSlots")) { $MaxGpuSlots = $HostMaxGpuSlots }

$MarrowRuntimeDir = if ($MarrowRuntimeDirOverride) { $MarrowRuntimeDirOverride } elseif ($hostCfg -and $hostCfg.marrow_runtime_dir) { $hostCfg.marrow_runtime_dir } else { Join-Path $FleetRoot "runtime\0.3.22" }
$PrismDir         = if ($hostCfg -and $hostCfg.prism_dir)          { $hostCfg.prism_dir }          else { Join-Path $FleetRoot "mc-cache\prism" }
$JavaBin          = if ($hostCfg -and $hostCfg.java_bin)           { $hostCfg.java_bin }           else { "C:\Program Files\Java\jdk-25\bin\java.exe" }
$BloodBin         = if ($hostCfg -and $hostCfg.blood_bin)          { $hostCfg.blood_bin }          else { Join-Path $FleetRoot "blood\0.0.25\bin\blood.exe" }
$rtReleaseJson    = Join-Path $MarrowRuntimeDir "release.json"
if (Test-Path $rtReleaseJson) {
  try {
    $rtMeta = Get-Content -Raw $rtReleaseJson | ConvertFrom-Json
    if ($rtMeta -and $rtMeta.blood) {
      $candBlood = Join-Path $FleetRoot ("blood\" + ("$($rtMeta.blood)".Trim()) + "\bin\blood.exe")
      if (Test-Path $candBlood) {
        $BloodBin = $candBlood
      }
    }
  } catch {}
}
$MarrowBin        = Join-Path $MarrowRuntimeDir "bin\marrow.exe"
$MarrowDll        = Join-Path $MarrowRuntimeDir "lib\marrow.dll"
$MarrowAgentJar   = Join-Path $MarrowRuntimeDir "lib\marrow-agent-core.jar"
$MarrowBridgeJar  = Join-Path $MarrowRuntimeDir "lib\marrow-bridge-core.jar"
$MarrowSdk        = Join-Path $MarrowRuntimeDir "sdk"
$ServerJar        = Join-Path $FleetRoot "mc-cache\server\$McVersion\server.jar"

foreach ($sub in @("runs", "tmp", "locks", "logs", "cache\clots", "cache\src", "cache\jars", "cache\scenarios", "cache\configs")) {
  New-Item -ItemType Directory -Force -Path (Join-Path $FleetRoot $sub) | Out-Null
}

function New-RunNonce {
  return [Guid]::NewGuid().ToString("N").Substring(0, 8)
}

function Claim-RunOutDir([string]$RunIdVal) {
  if (-not $RunIdVal -or $RunIdVal -match '[\\/]' -or $RunIdVal -eq '.' -or $RunIdVal -eq '..') {
    throw "Invalid RunId: $RunIdVal"
  }
  $runsRoot = Join-Path $FleetRoot "runs"
  New-Item -ItemType Directory -Force -Path $runsRoot | Out-Null
  $dir = Join-Path $runsRoot $RunIdVal
  if (Test-Path -LiteralPath $dir) {
    throw "Run directory already exists for RunId='$RunIdVal': $dir (refusing to mix artifacts)"
  }
  # Without -Force, directory creation fails atomically if another process creates $dir concurrently.
  New-Item -ItemType Directory -Path $dir -ErrorAction Stop | Out-Null
  return $dir
}

function Find-Python3 {
  $candidates = @(
    @{ Exe = "py"; Prefix = @("-3") },
    @{ Exe = "python3"; Prefix = @() },
    @{ Exe = "python"; Prefix = @() }
  )
  foreach ($cand in $candidates) {
    $cmd = Get-Command $cand.Exe -ErrorAction SilentlyContinue
    if (-not $cmd) { continue }
    $prevEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
      $verOut = & $cmd.Source @($cand.Prefix + @("-c", "import sys; print(sys.executable)")) 2>$null
      if ($LASTEXITCODE -eq 0 -and $verOut) {
        $resolved = ($verOut | Select-Object -Last 1).ToString().Trim()
        if ($resolved -and (Test-Path -LiteralPath $resolved)) {
          return $resolved
        }
      }
    } finally {
      $ErrorActionPreference = $prevEap
    }
  }
  throw "Python 3 executable not found on Windows host (checked py -3, python3, python)."
}

function Find-WindowsClang {
  $cands = @(
    (Join-Path $FleetRoot "tools\llvm\bin\clang.exe"),
    "C:\Program Files\LLVM\bin\clang.exe",
    "C:\Program Files\Microsoft Visual Studio\2022\Community\VC\Tools\Llvm\x64\bin\clang.exe",
    "C:\Program Files (x86)\Microsoft Visual Studio\2019\Community\VC\Tools\Llvm\x64\bin\clang.exe"
  )
  foreach ($c in $cands) {
    if (Test-Path $c) { return $c }
  }
  $cmd = Get-Command clang.exe -ErrorAction SilentlyContinue
  if ($cmd) { return $cmd.Source }
  return $null
}

function Get-FreeTcpPort {
  $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, 0)
  $listener.Start()
  $port = ([System.Net.IPEndPoint]$listener.LocalEndpoint).Port
  $listener.Stop()
  return $port
}

function Read-SharedText([string]$Path) {
  $fs = $null
  $sr = $null
  try {
    $fs = [System.IO.File]::Open($Path, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)
    $sr = New-Object System.IO.StreamReader($fs, [System.Text.Encoding]::UTF8)
    return $sr.ReadToEnd()
  } catch {
    return ""
  } finally {
    if ($sr) { $sr.Close() }
    elseif ($fs) { $fs.Close() }
  }
}

function Test-PidAlive([int]$ProcId) {
  if ($ProcId -le 0) { return $false }
  try {
    $p = [System.Diagnostics.Process]::GetProcessById($ProcId)
    return (-not $p.HasExited)
  } catch {
    return $false
  }
}

function Read-SlotOwnerInfo([string]$LockPath) {
  $ownerPath = "$LockPath.owner"
  for ($attempt = 0; $attempt -lt 5; $attempt++) {
    if (Test-Path -LiteralPath $ownerPath) {
      $text = (Read-SharedText $ownerPath).Trim()
      if ($text) {
        $tok = ($text -split '\s+', 2)[0]
        $parsedPid = 0
        if ((-not [int]::TryParse($tok, [ref]$parsedPid)) -or (Test-PidAlive $parsedPid)) {
          return $text
        }
      }
    }
    if ($attempt -lt 4) { Start-Sleep -Milliseconds 20 }
  }
  if (Test-Path -LiteralPath $ownerPath) {
    $text = (Read-SharedText $ownerPath).Trim()
    if ($text) { return $text }
  }
  return "locked"
}

function Get-TicketSeq([string]$FileName) {
  $head = ($FileName -split '-', 2)[0]
  $seq = [int64]0
  if ([int64]::TryParse($head, [ref]$seq)) { return $seq }
  return [int64]0
}

function Acquire-Slot([string]$Pool, [int]$MaxSlots, [int]$Timeout, [string]$Tag, [bool]$Exclusive = $false) {
  if ($MaxSlots -lt 1) { $MaxSlots = 1 }
  $sw = [System.Diagnostics.Stopwatch]::StartNew()
  $locksDir = Join-Path $FleetRoot "locks"
  $queueDir = Join-Path $locksDir "queue\$Pool"
  New-Item -ItemType Directory -Force -Path $queueDir | Out-Null

  $qLockPath = Join-Path $locksDir "$Pool-queue.lock"
  $qSeqPath  = Join-Path $locksDir "$Pool-queue.seq"
  $safeTag = ($Tag -replace '[^A-Za-z0-9._-]+', '_').Trim('_')
  if (-not $safeTag) { $safeTag = "unknown" }
  if ($safeTag.Length -gt 80) { $safeTag = $safeTag.Substring(0, 80) }

  # Mint a strictly monotonic sequence ticket and lock its .wait file (FileShare.Read)
  # while holding the short-lived pool queue lock so there is zero unlocked window.
  $mySeq = [int64]0
  $ticketPath = ""
  $ticketName = ""
  $ticketFs = $null
  $qLockFs = $null
  while ($true) {
    try {
      $qLockFs = [System.IO.File]::Open($qLockPath, [System.IO.FileMode]::OpenOrCreate, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None)
      break
    } catch {
      if ($sw.Elapsed.TotalSeconds -ge $Timeout) {
        throw "Timed out after $([int]$sw.Elapsed.TotalSeconds)s waiting for $Pool queue coordinator lock"
      }
      Start-Sleep -Milliseconds 25
    }
  }
  try {
    $prev = [int64]0
    if (Test-Path -LiteralPath $qSeqPath) {
      $rawSeq = (Read-SharedText $qSeqPath).Trim()
      $parsed = [int64]0
      if ([int64]::TryParse($rawSeq, [ref]$parsed)) { $prev = $parsed }
    }
    $mySeq = $prev + 1
    $seqTmp = "$qSeqPath.$PID.tmp"
    Write-Utf8NoBom $seqTmp "$mySeq`n"
    Move-Item -LiteralPath $seqTmp -Destination $qSeqPath -Force

    $ticketName = ("{0:D20}-{1}-{2}.wait" -f $mySeq, $PID, $safeTag)
    $ticketPath = Join-Path $queueDir $ticketName
    $ticketFs = [System.IO.File]::Open($ticketPath, [System.IO.FileMode]::CreateNew, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::Read)
    $ticketMeta = ([ordered]@{
      seq         = $mySeq
      pid         = $PID
      run_id      = $Tag
      pool        = $Pool
      max_slots   = $MaxSlots
      exclusive   = [bool]$Exclusive
      enqueued_at = [DateTime]::UtcNow.ToString("yyyy-MM-ddTHH:mm:ssZ")
    } | ConvertTo-Json -Compress) + "`n"
    $tBytes = [System.Text.Encoding]::UTF8.GetBytes($ticketMeta)
    $ticketFs.Write($tBytes, 0, $tBytes.Length)
    $ticketFs.Flush()
  } catch {
    if ($ticketFs) {
      try { $ticketFs.Close() } catch {}
      $ticketFs = $null
    }
    if ($ticketPath -and (Test-Path -LiteralPath $ticketPath)) {
      Remove-Item -LiteralPath $ticketPath -Force -ErrorAction SilentlyContinue
    }
    throw
  } finally {
    if ($qLockFs) { $qLockFs.Close() }
  }

  $lastLogBucket = -1
  try {
    while ($true) {
      $olderLive = New-Object System.Collections.Generic.List[int]
      foreach ($wf in @(Get-ChildItem -LiteralPath $queueDir -Filter "*.wait" -File -ErrorAction SilentlyContinue | Sort-Object Name)) {
        if ($wf.Name -eq $ticketName) { continue }
        $oseq = Get-TicketSeq $wf.Name
        if ($oseq -le 0 -or $oseq -ge $mySeq) { continue }
        $probeFs = $null
        $alive = $false
        try {
          $probeFs = [System.IO.File]::Open($wf.FullName, [System.IO.FileMode]::Open, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None)
        } catch [System.IO.FileNotFoundException] {
          continue
        } catch {
          $alive = $true
        } finally {
          if ($probeFs) { $probeFs.Close() }
        }
        if (-not $alive) {
          # Dead/finished waiter (kernel released its handle): auto-prune stale ticket.
          Remove-Item -LiteralPath $wf.FullName -Force -ErrorAction SilentlyContinue
          continue
        }
        $omax = 999999
        try {
          $raw = (Read-SharedText $wf.FullName).Trim()
          if ($raw) {
            $obj = $raw | ConvertFrom-Json
            if ($null -ne $obj.max_slots -and [int]$obj.max_slots -gt 0) {
              $omax = [int]$obj.max_slots
            }
          }
        } catch {}
        [void]$olderLive.Add($omax)
      }

      if ($Exclusive) {
        if ($olderLive.Count -eq 0) {
          $acquiredStreams = New-Object System.Collections.ArrayList
          $acquiredLocks = New-Object System.Collections.ArrayList
          $allOk = $true
          for ($i = 0; $i -lt $MaxSlots; $i++) {
            $lockPath = Join-Path $locksDir "$Pool-slot-$i.lock"
            try {
              $fs = [System.IO.File]::Open($lockPath, [System.IO.FileMode]::OpenOrCreate, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None)
              [void]$acquiredStreams.Add($fs)
              [void]$acquiredLocks.Add($lockPath)
            } catch {
              $allOk = $false
              break
            }
          }
          if ($allOk) {
            $tsUtc = [DateTime]::UtcNow.ToString("yyyy-MM-ddTHH:mm:ssZ")
            $ownerTag = if ($MaxSlots -gt 1) { "$Tag [exclusive]" } else { $Tag }
            $ownerLine = "$PID $tsUtc $ownerTag`n"
            $bytes = [System.Text.Encoding]::UTF8.GetBytes($ownerLine)
            $ownerPaths = New-Object System.Collections.ArrayList
            for ($i = 0; $i -lt $acquiredStreams.Count; $i++) {
              $fs = $acquiredStreams[$i]
              $lp = $acquiredLocks[$i]
              $fs.SetLength(0)
              $fs.Write($bytes, 0, $bytes.Length)
              $fs.Flush()
              $op = "$lp.owner"
              $tmpOwner = "$op.$PID.tmp"
              Write-Utf8NoBom $tmpOwner $ownerLine
              Move-Item -LiteralPath $tmpOwner -Destination $op -Force
              [void]$ownerPaths.Add($op)
            }
            if ($ticketFs) {
              $ticketFs.Close()
              $ticketFs = $null
            }
            if ($ticketPath) {
              Remove-Item -LiteralPath $ticketPath -Force -ErrorAction SilentlyContinue
              $ticketPath = ""
            }
            $waitedSec = [int]$sw.Elapsed.TotalSeconds
            [Console]::Error.WriteLine("[slot] acquired $Pool exclusive (all $MaxSlots slots, waited ${waitedSec}s, ticket=$mySeq)")
            $handle = [PSCustomObject]@{
              Streams    = @($acquiredStreams)
              OwnerPaths = @($ownerPaths)
            }
            $handle | Add-Member -MemberType ScriptMethod -Name Close -Value {
              foreach ($op in $this.OwnerPaths) {
                if ($op) { Remove-Item -LiteralPath $op -Force -ErrorAction SilentlyContinue }
              }
              $this.OwnerPaths = @()
              foreach ($st in $this.Streams) {
                if ($st) { try { $st.Close() } catch {} }
              }
              $this.Streams = @()
            }
            return $handle
          } else {
            for ($j = $acquiredStreams.Count - 1; $j -ge 0; $j--) {
              try { $acquiredStreams[$j].Close() } catch {}
            }
          }
        }
      } else {
      for ($i = 0; $i -lt $MaxSlots; $i++) {
        # Reserve slot $i for any older live waiter that can also use slot $i.
        $blockedByOlder = $false
        foreach ($omax in $olderLive) {
          if ($omax -gt $i) { $blockedByOlder = $true; break }
        }
        if ($blockedByOlder) { continue }

        $lockPath = Join-Path $locksDir "$Pool-slot-$i.lock"
        try {
          $fs = [System.IO.File]::Open($lockPath, [System.IO.FileMode]::OpenOrCreate, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None)
          $tsUtc = [DateTime]::UtcNow.ToString("yyyy-MM-ddTHH:mm:ssZ")
          $ownerTag = if ($Pool -eq "gpu" -and $MaxSlots -gt 1) { "$Tag [shared]" } else { $Tag }
          $ownerLine = "$PID $tsUtc $ownerTag`n"
          $bytes = [System.Text.Encoding]::UTF8.GetBytes($ownerLine)
          $fs.SetLength(0)
          $fs.Write($bytes, 0, $bytes.Length)
          $fs.Flush()

          $ownerPath = "$lockPath.owner"
          $tmpOwner = "$ownerPath.$PID.tmp"
          Write-Utf8NoBom $tmpOwner $ownerLine
          Move-Item -LiteralPath $tmpOwner -Destination $ownerPath -Force

          # Release our queue ticket ONLY AFTER holding the slot lock and writing owner metadata.
          if ($ticketFs) {
            $ticketFs.Close()
            $ticketFs = $null
          }
          if ($ticketPath) {
            Remove-Item -LiteralPath $ticketPath -Force -ErrorAction SilentlyContinue
            $ticketPath = ""
          }

          $waitedSec = [int]$sw.Elapsed.TotalSeconds
          [Console]::Error.WriteLine("[slot] acquired $Pool slot $i/$MaxSlots (waited ${waitedSec}s, ticket=$mySeq)")
          $handle = [PSCustomObject]@{
            Stream    = $fs
            LockPath  = $lockPath
            OwnerPath = $ownerPath
          }
          $handle | Add-Member -MemberType ScriptMethod -Name Close -Value {
            if ($this.OwnerPath) {
              Remove-Item -LiteralPath $this.OwnerPath -Force -ErrorAction SilentlyContinue
              $this.OwnerPath = ""
            }
            if ($this.Stream) {
              $this.Stream.Close()
              $this.Stream = $null
            }
          }
          return $handle
        } catch {
          # Slot currently held
        }
      }
      }

      $waitedSec = [int]$sw.Elapsed.TotalSeconds
      if ($sw.Elapsed.TotalSeconds -ge $Timeout) {
        throw "Timed out after ${waitedSec}s waiting for $Pool slot (max=$MaxSlots, ticket=$mySeq, ahead=$($olderLive.Count))"
      }
      $bucket = [int][Math]::Floor($waitedSec / 10)
      if ($bucket -gt $lastLogBucket) {
        $lastLogBucket = $bucket
        [Console]::Error.WriteLine("[slot] queued waiting for $Pool slot (max=$MaxSlots, waited=${waitedSec}s, ticket=$mySeq, ahead=$($olderLive.Count))...")
      }
      Start-Sleep -Milliseconds 100
    }
  } finally {
    if ($ticketFs) {
      try { $ticketFs.Close() } catch {}
    }
    if ($ticketPath -and (Test-Path -LiteralPath $ticketPath)) {
      Remove-Item -LiteralPath $ticketPath -Force -ErrorAction SilentlyContinue
    }
  }
}

function Trigger-Cleanup {
  $cleanup = Join-Path $FleetRoot "bin\fleet-cleanup.ps1"
  if (Test-Path $cleanup) {
    try { & $cleanup -FleetRoot $FleetRoot -Quiet | Out-Null } catch {}
  }
}

function Get-VersionLine([string]$Exe, [string[]]$ArgsList) {
  if (-not (Test-Path $Exe)) { return $null }
  try {
    $out = (& $Exe @ArgsList 2>&1 | Select-Object -First 1)
    return "$out".Trim()
  } catch {
    return "ERR: $_"
  }
}

function Write-Utf8NoBom([string]$Path, [string]$Text) {
  [System.IO.File]::WriteAllText($Path, $Text, (New-Object System.Text.UTF8Encoding($false)))
}

function Resolve-HostJars([string]$TmpDir, [string]$OvAgent, [string]$OvBridge) {
  if (-not $OvAgent -and -not $OvBridge) {
    return @{ Agent = $MarrowAgentJar; Bridge = $MarrowBridgeJar }
  }
  $srcAgent = if ($OvAgent) { $OvAgent } else { $MarrowAgentJar }
  $srcBridge = if ($OvBridge) { $OvBridge } else { $MarrowBridgeJar }
  if (-not (Test-Path $srcAgent)) { throw "Missing agent jar: $srcAgent" }
  if (-not (Test-Path $srcBridge)) { throw "Missing bridge jar: $srcBridge" }
  $pairDir = Join-Path $TmpDir "host-jars"
  New-Item -ItemType Directory -Force -Path $pairDir | Out-Null
  $dstAgent = Join-Path $pairDir "marrow-agent-core.jar"
  $dstBridge = Join-Path $pairDir "marrow-bridge-core.jar"
  Copy-Item -Force $srcAgent $dstAgent
  Copy-Item -Force $srcBridge $dstBridge
  return @{ Agent = $dstAgent; Bridge = $dstBridge }
}

function Convert-MavenRelPath([string]$Coord) {
  $parts = $Coord -split ":"
  $g = $parts[0].Replace(".", "\")
  $a = $parts[1]
  $v = $parts[2]
  if ($parts.Count -gt 3) {
    return "libraries\$g\$a\$v\$a-$v-$($parts[3]).jar"
  }
  return "libraries\$g\$a\$v\$a-$v.jar"
}

function Test-PrismRuleWindows($Rules) {
  if (-not $Rules -or $Rules.Count -eq 0) { return $true }
  $allowed = $false
  foreach ($r in $Rules) {
    $act = if ($r.action) { $r.action } else { "allow" }
    $m = $true
    if ($r.os -and $r.os.name) { $m = ($r.os.name -eq "windows") }
    if ($m) { $allowed = ($act -eq "allow") }
  }
  return $allowed
}

function Build-McClasspath([string]$PrismRoot, [string]$McVer, [string]$BridgePath, [string]$AgentPath, [string[]]$ExtraJars) {
  $cp = New-Object System.Collections.Generic.List[string]
  $seen = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
  function AddCp([string]$p) {
    if ($p -and (Test-Path $p) -and $seen.Add($p)) { [void]$cp.Add($p) }
  }
  foreach ($ej in $ExtraJars) { AddCp $ej }
  AddCp $BridgePath
  AddCp $AgentPath

  $metaPath = Join-Path $PrismRoot "meta\net.minecraft\$McVer.json"
  if (Test-Path $metaPath) {
    $mcMeta = Get-Content -Raw $metaPath | ConvertFrom-Json
    $docs = @($mcMeta)
    foreach ($req in @($mcMeta.requires)) {
      if ($req.uid -eq "org.lwjgl3") {
        $lv = if ($req.suggests) { $req.suggests } else { $req.equals }
        if ($lv) {
          $lp = Join-Path $PrismRoot "meta\org.lwjgl3\$lv.json"
          if (Test-Path $lp) { $docs += (Get-Content -Raw $lp | ConvertFrom-Json) }
        }
      }
    }
    if ($mcMeta.mainJar -and $mcMeta.mainJar.name) {
      AddCp (Join-Path $PrismRoot (Convert-MavenRelPath $mcMeta.mainJar.name))
    }
    foreach ($doc in $docs) {
      foreach ($lib in @($doc.libraries)) {
        if (-not (Test-PrismRuleWindows $lib.rules)) { continue }
        $name = "$($lib.name)"
        if ($name.ToLowerInvariant().Contains("natives-")) { continue }
        $art = if ($lib.downloads) { $lib.downloads.artifact } else { $null }
        if ($art) {
          $rel = if ($art.path) { "libraries\" + $art.path.Replace("/", "\") } else { Convert-MavenRelPath $name }
          if (-not $rel.ToLowerInvariant().Contains("natives-")) {
            AddCp (Join-Path $PrismRoot $rel)
          }
        }
      }
    }
  } else {
    $libsRoot = Join-Path $PrismRoot "libraries"
    if (Test-Path $libsRoot) {
      foreach ($f in @(Get-ChildItem -LiteralPath $libsRoot -Recurse -File -Filter "*.jar" -ErrorAction SilentlyContinue | Sort-Object FullName)) {
        if (-not $f.Name.ToLowerInvariant().Contains("natives-")) { AddCp $f.FullName }
      }
    }
  }
  return ($cp -join ";")
}

function Test-LogPattern([string]$Pattern, [string]$Text, [bool]$UseRegex) {
  if ([string]::IsNullOrEmpty($Pattern)) { return @{ matched = $false; error = $null } }
  if ($UseRegex -or $Pattern.StartsWith("re:")) {
    $raw = if ($Pattern.StartsWith("re:")) { $Pattern.Substring(3) } else { $Pattern }
    try {
      return @{ matched = [System.Text.RegularExpressions.Regex]::IsMatch($Text, $raw); error = $null }
    } catch {
      return @{ matched = $false; error = "invalid regex '$Pattern': $($_.Exception.Message)" }
    }
  }
  return @{ matched = ($Text.IndexOf($Pattern, [System.StringComparison]::Ordinal) -ge 0); error = $null }
}

switch ($Command) {
  "doctor" {
    $clang = Find-WindowsClang
    $driveName = ([IO.Path]::GetPathRoot($FleetRoot)).TrimEnd(":\")
    $drive = Get-PSDrive -Name $driveName -ErrorAction SilentlyContinue
    $freeGb = if ($drive) { [Math]::Round($drive.Free / 1GB, 2) } else { 0 }
    $prismMeta = Join-Path $PrismDir "meta\net.minecraft\$McVersion.json"

    $checks = [ordered]@{
      hostname   = $env:COMPUTERNAME
      os         = "windows"
      fleet_root = $FleetRoot
      marrow_bin = @{ path = $MarrowBin; exists = (Test-Path $MarrowBin); version = (Get-VersionLine $MarrowBin @("--version")) }
      libmarrow  = @{ path = $MarrowDll; exists = (Test-Path $MarrowDll); size = $(if (Test-Path $MarrowDll) { (Get-Item $MarrowDll).Length } else { 0 }) }
      agent_jar  = @{ path = $MarrowAgentJar; exists = (Test-Path $MarrowAgentJar) }
      bridge_jar = @{ path = $MarrowBridgeJar; exists = (Test-Path $MarrowBridgeJar) }
      java       = @{ path = $JavaBin; exists = (Test-Path $JavaBin); version = (Get-VersionLine $JavaBin @("-version")) }
      blood      = @{ path = $BloodBin; exists = (Test-Path $BloodBin); version = (Get-VersionLine $BloodBin @("--version")) }
      clang      = @{ path = $clang; exists = ($null -ne $clang) }
      server_jar = @{ path = $ServerJar; exists = (Test-Path $ServerJar) }
      prism_meta = @{ path = $prismMeta; exists = (Test-Path $prismMeta) }
      disk_free_gb = $freeGb
    }
    $checks.ok = (
      $checks.marrow_bin.exists -and
      $checks.libmarrow.exists -and
      $checks.agent_jar.exists -and
      $checks.bridge_jar.exists -and
      $checks.java.exists -and
      $checks.blood.exists -and
      $checks.server_jar.exists -and
      $checks.prism_meta.exists
    )
    Write-Output ($checks | ConvertTo-Json -Depth 4 -Compress)
    exit 0
  }

  "status" {
    $activeSlots = @()
    foreach ($lf in @(Get-ChildItem (Join-Path $FleetRoot "locks\*-slot-*.lock") -ErrorAction SilentlyContinue | Sort-Object Name)) {
      try {
        $fs = [System.IO.File]::Open($lf.FullName, [System.IO.FileMode]::Open, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None)
        $fs.Close()
      } catch {
        $activeSlots += @{ slot = $lf.BaseName; info = (Read-SlotOwnerInfo $lf.FullName) }
      }
    }
    $queued = @()
    $queueRoot = Join-Path $FleetRoot "locks\queue"
    if (Test-Path -LiteralPath $queueRoot) {
      foreach ($poolDir in @(Get-ChildItem -LiteralPath $queueRoot -Directory -ErrorAction SilentlyContinue | Sort-Object Name)) {
        if ($poolDir.Name.StartsWith(".")) { continue }
        foreach ($wf in @(Get-ChildItem -LiteralPath $poolDir.FullName -Filter "*.wait" -File -ErrorAction SilentlyContinue | Sort-Object Name)) {
          $live = $false
          try {
            $fs = [System.IO.File]::Open($wf.FullName, [System.IO.FileMode]::Open, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None)
            $fs.Close()
          } catch [System.IO.FileNotFoundException] {
            continue
          } catch {
            $live = $true
          }
          if ($live) {
            $entry = [ordered]@{ pool = $poolDir.Name; ticket = $wf.Name }
            try {
              $raw = (Read-SharedText $wf.FullName).Trim()
              if ($raw) {
                $parsed = $raw | ConvertFrom-Json
                foreach ($prop in $parsed.PSObject.Properties) {
                  $entry[$prop.Name] = $prop.Value
                }
              }
            } catch {}
            $queued += $entry
          }
        }
      }
    }
    function DirMb([string]$p) {
      if (-not (Test-Path $p)) { return 0 }
      $s = (Get-ChildItem $p -Recurse -File -ErrorAction SilentlyContinue | Measure-Object -Property Length -Sum).Sum
      if ($null -eq $s) { return 0 }
      return [Math]::Round($s / 1MB, 2)
    }
    $driveName = ([IO.Path]::GetPathRoot($FleetRoot)).TrimEnd(":\")
    $drive = Get-PSDrive -Name $driveName -ErrorAction SilentlyContinue
    $runCount = @(Get-ChildItem (Join-Path $FleetRoot "runs") -Directory -ErrorAction SilentlyContinue).Count
    $status = [ordered]@{
      hostname     = $env:COMPUTERNAME
      fleet_root   = $FleetRoot
      active_slots = $activeSlots
      queued       = $queued
      run_count    = $runCount
      runs_mb      = DirMb (Join-Path $FleetRoot "runs")
      cache_mb     = DirMb (Join-Path $FleetRoot "cache")
      mc_cache_mb  = DirMb (Join-Path $FleetRoot "mc-cache")
      disk_free_gb = if ($drive) { [Math]::Round($drive.Free / 1GB, 2) } else { 0 }
    }
    Write-Output ($status | ConvertTo-Json -Depth 5 -Compress)
    exit 0
  }

  "prune" {
    $cleanup = Join-Path $FleetRoot "bin\fleet-cleanup.ps1"
    & $cleanup -FleetRoot $FleetRoot -Json -DryRun:$DryRun
    exit $LASTEXITCODE
  }

  "compile" {
    if (-not $SrcDir -or -not (Test-Path $SrcDir)) { throw "Missing -SrcDir: $SrcDir" }
    if (-not $OutClot) { throw "Missing -OutClot" }
    $slotFs = Acquire-Slot "cpu" $MaxCpuSlots $QueueTimeoutSec "compile"
    $tmpDir = Join-Path $FleetRoot ("tmp\compile-" + [guid]::NewGuid().ToString("N").Substring(0, 8))
    New-Item -ItemType Directory -Force -Path $tmpDir | Out-Null
    try {
      $bloodDir = Split-Path -Parent $BloodBin
      $marrowDir = Split-Path -Parent $MarrowBin
      $clang = Find-WindowsClang
      $extraPaths = @($bloodDir, $marrowDir)
      if ($clang) {
        $extraPaths += (Split-Path -Parent $clang)
        $env:BLOOD_CC = $clang
      }
      $env:PATH = ($extraPaths -join ";") + ";" + $env:PATH
      $env:TMP = $tmpDir
      $env:TEMP = $tmpDir
      $env:MARROW_SDK = $MarrowSdk

      $dbDir = Join-Path $tmpDir "blood-db"
      $stagedSrc = Join-Path $tmpDir "src"
      Copy-Item -Recurse -Force -Path $SrcDir -Destination $stagedSrc
      $tmpOut = Join-Path $tmpDir "out.clot"
      $outParent = Split-Path -Parent $OutClot
      New-Item -ItemType Directory -Force -Path $outParent | Out-Null

      $logFile = Join-Path $tmpDir "compile.log"
      if ($AllowInputWrite -and -not $RegistryBuild) {
        throw "-AllowInputWrite requires -RegistryBuild"
      }
      $argsList = @("fuse", $stagedSrc, "-o", $tmpOut, "--compile", "--mc", $McVersion, "--sdk", $MarrowSdk, "--db", $dbDir, "--release")
      if ($RegistryBuild) {
        $argsList += @("--no-export-content", "--sandbox", "--check-sides")
        if ($AllowInputWrite) {
          $argsList += "--allow-input-write"
        }
      }
      $prevEap = $ErrorActionPreference
      $ErrorActionPreference = "Continue"
      try {
        & $MarrowBin @argsList > $logFile 2>&1
        $rc = $LASTEXITCODE
      } finally {
        $ErrorActionPreference = $prevEap
      }
      if ($rc -eq 0 -and (Test-Path $tmpOut)) {
        Move-Item -Force -Path $tmpOut -Destination $OutClot
      }
      $logText = if (Test-Path $logFile) { Get-Content -Raw $logFile } else { "" }
      $res = [ordered]@{
        ok                = ($rc -eq 0 -and (Test-Path $OutClot))
        exit_code         = $rc
        out_clot          = $OutClot
        registry_build    = [bool]$RegistryBuild
        allow_input_write = [bool]$AllowInputWrite
        clang             = $clang
        log_tail          = ($logText -split "`n" | Select-Object -Last 30) -join "`n"
      }
      Write-Output ($res | ConvertTo-Json -Depth 3 -Compress)
      if (-not $res.ok) { exit 1 }
      exit 0
    } finally {
      $slotFs.Close()
      Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $tmpDir
    }
  }

  "server" {
    if (-not $AcceptEula -and ($env:MARROW_FLEET_ACCEPT_EULA -notin @("1", "true", "yes"))) {
      throw "Mojang Minecraft EULA (https://aka.ms/MinecraftEULA) must be explicitly accepted (-AcceptEula or MARROW_FLEET_ACCEPT_EULA=1)."
    }
    if (-not $RunId) { $RunId = "srv-" + ([DateTime]::UtcNow.ToString("yyyyMMddTHHmmssZ")) + "-$PID-" + (New-RunNonce) }
    $outDir = Claim-RunOutDir $RunId
    $activeFs = [System.IO.File]::Open((Join-Path $outDir ".active.lock"), [System.IO.FileMode]::OpenOrCreate, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None)
    $slotFs = $null
    $tmpDir = Join-Path $FleetRoot "tmp\$RunId"
    try {
      $slotFs = Acquire-Slot "cpu" $MaxCpuSlots $QueueTimeoutSec $RunId
      $srvDir = Join-Path $tmpDir "server"
      New-Item -ItemType Directory -Force -Path $srvDir | Out-Null
      $port = Get-FreeTcpPort
      Set-Content -Path (Join-Path $srvDir "eula.txt") -Value "eula=true" -Encoding ASCII
      $propLevelType = switch -Exact ($LevelType) {
        "default"                { "minecraft\:normal" }
        "normal"                 { "minecraft\:normal" }
        "minecraft:normal"       { "minecraft\:normal" }
        "flat"                   { "minecraft\:flat" }
        "superflat"              { "minecraft\:flat" }
        "minecraft:flat"         { "minecraft\:flat" }
        "large_biomes"           { "minecraft\:large_biomes" }
        "largeBiomes"            { "minecraft\:large_biomes" }
        "minecraft:large_biomes" { "minecraft\:large_biomes" }
        "amplified"              { "minecraft\:amplified" }
        "minecraft:amplified"    { "minecraft\:amplified" }
        default                  { $LevelType.Replace(":", "\:") }
      }
      $props = @"
server-port=$port
online-mode=false
level-type=$propLevelType
gamemode=creative
difficulty=peaceful
pvp=false
max-players=4
view-distance=4
simulation-distance=4
spawn-protection=0
pause-when-empty-seconds=0
sync-chunk-writes=false
enable-rcon=false
enable-query=false
motd=marrow-fleet $RunId
"@
      if ($LevelSeed) {
        $props += "`nlevel-seed=$LevelSeed`n"
      }
      if ($propLevelType -eq "minecraft\:flat") {
        $props += "`ngenerator-settings={`"layers`":[{`"block`":`"minecraft:bedrock`",`"height`":1},{`"block`":`"minecraft:dirt`",`"height`":2},{`"block`":`"minecraft:grass_block`",`"height`":1}],`"biome`":`"minecraft:plains`"}`n"
      }
      Set-Content -Path (Join-Path $srvDir "server.properties") -Value $props -Encoding ASCII

      $jars = Resolve-HostJars $tmpDir $AgentJar $BridgeJar
      $effAgent = $jars.Agent
      $effBridge = $jars.Bridge

      foreach ($mcSpec in $ModConfigs) {
        if (-not $mcSpec) { continue }
        $idxEq = $mcSpec.LastIndexOf("=")
        if ($idxEq -gt 0) {
          $mcSrc = $mcSpec.Substring(0, $idxEq)
          $mcDest = $mcSpec.Substring($idxEq + 1)
        } else {
          $mcSrc = $mcSpec
          $mcDest = Split-Path -Leaf $mcSpec
        }
        $mcDest = $mcDest.Replace("/", "\").TrimStart("\")
        if ($mcDest.StartsWith("config\", [System.StringComparison]::OrdinalIgnoreCase)) { $mcDest = $mcDest.Substring(7) }
        if ((-not $mcDest) -or $mcDest.Contains("..")) { throw "Unsafe -ModConfigs destination: $mcDest" }
        if (-not (Test-Path $mcSrc)) { throw "Missing -ModConfigs file: $mcSrc" }
        $dstFile = Join-Path (Join-Path $srvDir "config") $mcDest
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $dstFile) | Out-Null
        Copy-Item -Force $mcSrc $dstFile
      }

      $baseArgList = @(
        "-Xms512M", "-Xmx$ServerXmx", "-Xss8m",
        "--enable-native-access=ALL-UNNAMED",
        "-javaagent:$effAgent",
        "-Dmarrow.server=true",
        "-Dmarrow.headless=true",
        "-Dmarrow.mc=$McVersion",
        "-Dmarrow.dll=$MarrowDll"
      )
      foreach ($pj in $ProbeJars) {
        if ($pj) { $baseArgList += ("-javaagent:" + $pj.Replace("{out_dir}", $outDir)) }
      }
      foreach ($ja in $JvmArgs) {
        if ($ja) { $baseArgList += $ja.Replace("{out_dir}", $outDir) }
      }

      $allStages = New-Object System.Collections.ArrayList
      [void]$allStages.Add(@{ cmds = @($ServerCmds); expect_logs = @($Stage1ExpectLogs); forbid_logs = @($Stage1ForbidLogs); clot = $Clot; stop_mode = "clean" })
      if ($RestartPhasesB64) {
        $rpJson = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String($RestartPhasesB64))
        $rpArr = ConvertFrom-Json $rpJson
        foreach ($ph in @($rpArr)) {
          $pCmds = if ($ph.cmds) { @($ph.cmds) } elseif ($ph.server_cmds) { @($ph.server_cmds) } else { @() }
          $pExps = if ($ph.expect_logs) { @($ph.expect_logs) } else { @() }
          $pForbs = if ($ph.forbid_logs) { @($ph.forbid_logs) } else { @() }
          $hasClot = ($null -ne $ph.PSObject.Properties["clot"]) -and ($null -ne $ph.clot)
          $pClot = if ($hasClot) { [string]$ph.clot } else { $Clot }
          if (($null -ne $ph.PSObject.Properties["prev_stop_mode"]) -and ([string]$ph.prev_stop_mode -eq "kill") -and ($allStages.Count -gt 0)) {
            $allStages[$allStages.Count - 1].stop_mode = "kill"
          }
          $pStop = if (($null -ne $ph.PSObject.Properties["stop_mode"]) -and ([string]$ph.stop_mode -eq "kill")) { "kill" } else { "clean" }
          [void]$allStages.Add(@{ cmds = $pCmds; expect_logs = $pExps; forbid_logs = $pForbs; clot = $pClot; stop_mode = $pStop })
        }
      }
      if ($Restart -or ($RestartCmds.Count -gt 0) -or ($RestartExpectLogs.Count -gt 0) -or ($RestartForbidLogs.Count -gt 0)) {
        [void]$allStages.Add(@{ cmds = @($RestartCmds); expect_logs = @($RestartExpectLogs); forbid_logs = @($RestartForbidLogs); clot = $Clot; stop_mode = "clean" })
      }

      $numStages = $allStages.Count

      $errors = @()
      $stagesOut = @()
      $combinedConsoleParts = @()
      $combinedLatestParts = @()
      $overallReady = $true
      $totalReadySec = 0
      $firstNonZeroExit = 0
      $abortRest = $false

      for ($si = 0; $si -lt $numStages; $si++) {
        $stageNum = $si + 1
        $stageSpec = $allStages[$si]
        $prefix = if ($numStages -gt 1) { "stage ${stageNum}: " } else { "" }
        $consoleName = if ($numStages -gt 1) { "console-stage${stageNum}.log" } else { "console.log" }
        $latestName  = if ($numStages -gt 1) { "latest-stage${stageNum}.log" } else { "latest.log" }
        $consolePath = Join-Path $outDir $consoleName
        $latestPath  = Join-Path $outDir $latestName

        if ($abortRest) {
          $msg = "stage ${stageNum}: skipped because earlier stage failed"
          $errors += $msg
          $stagesOut += [ordered]@{
            stage       = $stageNum
            clot        = [string]$stageSpec.clot
            ready       = $false
            ready_sec   = 0
            exit_code   = -1
            skipped     = $true
            console_log = $consoleName
            latest_log  = $latestName
            errors      = @($msg)
          }
          continue
        }

        $stageArgList = @($baseArgList)
        if ($stageSpec.clot) { $stageArgList += "-Dmarrow.clot=$($stageSpec.clot)" }
        $stageArgList += @("-jar", $ServerJar, "nogui")
        $escapedArgs = $stageArgList | ForEach-Object { if ($_ -match '\s') { '"' + $_ + '"' } else { $_ } }
        $joinedArgs = ($escapedArgs -join " ")

        $psi = New-Object System.Diagnostics.ProcessStartInfo
        $psi.FileName = $JavaBin
        $psi.WorkingDirectory = $srvDir
        $psi.UseShellExecute = $false
        $psi.RedirectStandardInput = $true
        $psi.RedirectStandardOutput = $true
        $psi.RedirectStandardError = $true
        $psi.CreateNoWindow = $true
        $psi.Arguments = $joinedArgs

        $proc = New-Object System.Diagnostics.Process
        $proc.StartInfo = $psi
        $sb = New-Object System.Text.StringBuilder
        $syncRoot = New-Object Object
        $handler = {
          param($sender, $e)
          if ($null -ne $e.Data) {
            [System.Threading.Monitor]::Enter($Event.MessageData.Sync)
            try { [void]$Event.MessageData.Buf.AppendLine($e.Data) } finally { [System.Threading.Monitor]::Exit($Event.MessageData.Sync) }
          }
        }
        $msgData = @{ Buf = $sb; Sync = $syncRoot }
        $outEv = Register-ObjectEvent -InputObject $proc -EventName OutputDataReceived -Action $handler -MessageData $msgData
        $errEv = Register-ObjectEvent -InputObject $proc -EventName ErrorDataReceived  -Action $handler -MessageData $msgData

        $sw = [System.Diagnostics.Stopwatch]::StartNew()
        [void]$proc.Start()
        $proc.BeginOutputReadLine()
        $proc.BeginErrorReadLine()

        $ready = $false
        $failReason = ""
        while ($true) {
          [System.Threading.Monitor]::Enter($syncRoot)
          try { $cur = $sb.ToString() } finally { [System.Threading.Monitor]::Exit($syncRoot) }
          if ($cur -match "Done \([^)]+\)! For help") {
            $ready = $true
            break
          }
          if ($proc.HasExited) {
            $failReason = "${prefix}server exited before Done"
            break
          }
          if ($sw.Elapsed.TotalSeconds -ge $TimeoutSec) {
            $failReason = "${prefix}timed out after ${TimeoutSec}s waiting for Done"
            break
          }
          Start-Sleep -Milliseconds 500
        }

        $readySec = [int]$sw.Elapsed.TotalSeconds
        $totalReadySec += $readySec
        if ($ready) {
          $sentAny = $false
          foreach ($sc in @($stageSpec.cmds)) {
            if ($sc) {
              $proc.StandardInput.WriteLine($sc)
              $proc.StandardInput.Flush()
              $sentAny = $true
              if ($CmdDelaySec -gt 0) { Start-Sleep -Milliseconds ([int]($CmdDelaySec * 1000)) }
            }
          }
          if ($sentAny -and $PostCmdWaitSec -gt 0) {
            Start-Sleep -Milliseconds ([int]($PostCmdWaitSec * 1000))
          }
          if ($stageSpec.stop_mode -eq "kill") {
            try { $proc.Kill() } catch {}
          } else {
            $proc.StandardInput.WriteLine("stop")
            $proc.StandardInput.Flush()
          }
        }
        $proc.StandardInput.Close()

        if (-not $proc.WaitForExit($StopTimeoutSec * 1000)) {
          try { $proc.Kill() } catch {}
          if (-not $failReason) { $failReason = "${prefix}server did not stop cleanly within ${StopTimeoutSec}s" }
        }
        $proc.WaitForExit()
        Start-Sleep -Milliseconds 300
        Unregister-Event -SourceIdentifier $outEv.Name -ErrorAction SilentlyContinue
        Unregister-Event -SourceIdentifier $errEv.Name -ErrorAction SilentlyContinue

        [System.Threading.Monitor]::Enter($syncRoot)
        try { $consoleText = $sb.ToString() } finally { [System.Threading.Monitor]::Exit($syncRoot) }
        Write-Utf8NoBom $consolePath $consoleText

        $latestSrc = Join-Path $srvDir "logs\latest.log"
        $latestText = ""
        if (Test-Path $latestSrc) {
          Copy-Item -Force $latestSrc $latestPath
          $latestText = Get-Content -Raw $latestSrc
        }
        $stageCombined = $consoleText + "`n" + $latestText
        if ($numStages -gt 1) {
          $combinedConsoleParts += "=== STAGE ${stageNum} ===`n$consoleText"
          $combinedLatestParts  += "=== STAGE ${stageNum} ===`n$latestText"
        }

        $stageErrors = @()
        if ($failReason) { $stageErrors += $failReason; $errors += $failReason }
        if (-not $ready) {
          $overallReady = $false
          $abortRest = $true
          $msg = "${prefix}server never reached ready state"
          $stageErrors += $msg
          $errors += $msg
        }
        if (($proc.ExitCode -ne 0) -and ($stageSpec.stop_mode -ne "kill")) {
          if ($firstNonZeroExit -eq 0) { $firstNonZeroExit = $proc.ExitCode }
          $abortRest = $true
          $msg = "${prefix}non-zero exit code: $($proc.ExitCode)"
          $stageErrors += $msg
          $errors += $msg
        }
        foreach ($p in @($stageSpec.forbid_logs)) {
          if ($p) {
            $m = Test-LogPattern $p $stageCombined ([bool]$RegexLogs)
            if ($m.error) { $stageErrors += $m.error; $errors += $m.error }
            elseif ($m.matched) { $msg = "stage ${stageNum}: forbidden log matched: $p"; $stageErrors += $msg; $errors += $msg }
          }
        }
        foreach ($p in @($stageSpec.expect_logs)) {
          if ($p) {
            $m = Test-LogPattern $p $stageCombined ([bool]$RegexLogs)
            if ($m.error) { $stageErrors += $m.error; $errors += $m.error }
            elseif (-not $m.matched) { $msg = "stage ${stageNum}: expected log missing: $p"; $stageErrors += $msg; $errors += $msg }
          }
        }

        $stagesOut += [ordered]@{
          stage       = $stageNum
          clot        = [string]$stageSpec.clot
          stop_mode   = [string]$stageSpec.stop_mode
          ready       = $ready
          ready_sec   = $readySec
          exit_code   = $proc.ExitCode
          skipped     = $false
          console_log = $consoleName
          latest_log  = $latestName
          errors      = $stageErrors
        }
      }

      if ($numStages -gt 1) {
        $allConsole = ($combinedConsoleParts -join "`n")
        $allLatest  = ($combinedLatestParts -join "`n")
        Write-Utf8NoBom (Join-Path $outDir "console.log") $allConsole
        Write-Utf8NoBom (Join-Path $outDir "latest.log") $allLatest
        $combined = $allConsole + "`n" + $allLatest
      } else {
        $allConsole = if (Test-Path (Join-Path $outDir "console.log")) { Get-Content -Raw (Join-Path $outDir "console.log") } else { "" }
        $allLatest  = if (Test-Path (Join-Path $outDir "latest.log"))  { Get-Content -Raw (Join-Path $outDir "latest.log") }  else { "" }
        $combined = $allConsole + "`n" + $allLatest
      }

      foreach ($p in @("TRAP_", "FATAL", "Minecraft Crash Report", "UnsatisfiedLinkError")) {
        if ($combined.IndexOf($p, [System.StringComparison]::Ordinal) -ge 0) { $errors += "forbidden log matched: $p" }
      }
      foreach ($p in $ForbidLogs) {
        if ($p) {
          $m = Test-LogPattern $p $combined ([bool]$RegexLogs)
          if ($m.error) { $errors += $m.error } elseif ($m.matched) { $errors += "forbidden log matched: $p" }
        }
      }
      foreach ($p in $ExpectLogs) {
        if ($p) {
          $m = Test-LogPattern $p $combined ([bool]$RegexLogs)
          if ($m.error) { $errors += $m.error } elseif (-not $m.matched) { $errors += "expected log missing: $p" }
        }
      }

      $result = [ordered]@{
        ok         = ($errors.Count -eq 0)
        kind       = "server"
        host       = $env:COMPUTERNAME
        os         = "windows"
        run_id     = $RunId
        port       = $port
        clot       = $Clot
        level_type = $LevelType
        level_seed = $(if ($LevelSeed) { $LevelSeed } else { $null })
        ready      = $overallReady
        ready_sec  = $totalReadySec
        exit_code  = $firstNonZeroExit
        errors     = $errors
        out_dir    = $outDir
      }
      if ($numStages -gt 1) {
        $result.stages = $stagesOut
        $result.restart_clot = $stagesOut[1].clot
        $result.stage_clots = @($stagesOut | ForEach-Object { $_.clot })
      }
      $json = $result | ConvertTo-Json -Depth 4
      Write-Utf8NoBom (Join-Path $outDir "result.json") $json
      Write-Output ($result | ConvertTo-Json -Depth 4 -Compress)
      if (-not $result.ok) { exit 1 }
      exit 0
    } finally {
      if ($slotFs) { $slotFs.Close() }
      $activeFs.Close()
      Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $tmpDir
      Trigger-Cleanup
    }
  }

  "client" {
    if ($ModConfigs.Count -gt 0) {
      throw "--mod-config is currently supported for server (Linux/Windows) and Linux client; Windows client mc-driver wipes game_dir on launch."
    }
    if (-not $Scenario -or -not (Test-Path $Scenario)) { throw "Missing -Scenario: $Scenario" }
    if (-not $RunId) { $RunId = "cli-" + ([DateTime]::UtcNow.ToString("yyyyMMddTHHmmssZ")) + "-$PID-" + (New-RunNonce) }
    $outDir = Claim-RunOutDir $RunId
    $activeFs = [System.IO.File]::Open((Join-Path $outDir ".active.lock"), [System.IO.FileMode]::OpenOrCreate, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None)
    $slotFs = $null
    $tmpDir = Join-Path $FleetRoot "tmp\$RunId"
    try {
      $effectiveMaxFps = $null
      if ($MaxFps -ne 0) {
        if ($MaxFps -lt 10 -or $MaxFps -gt 260) {
          throw "Invalid -MaxFps: $MaxFps (expected integer 10..260)"
        }
        $effectiveMaxFps = [int]$MaxFps
      } else {
        try {
          $scProbe = Get-Content -Raw -LiteralPath $Scenario | ConvertFrom-Json
          if ($null -ne $scProbe.PSObject.Properties["options"] -and $null -ne $scProbe.options -and $null -ne $scProbe.options.PSObject.Properties["maxFps"] -and $null -ne $scProbe.options.maxFps) {
            $effectiveMaxFps = [int]$scProbe.options.maxFps
          }
        } catch {}
      }

      $effGpuExclusive = [bool]$GpuExclusive -or ($RenderMode -ne "headless") -or ($ProbeJars.Count -gt 0) -or ($null -eq $effectiveMaxFps) -or ($effectiveMaxFps -gt 120)
      $gpuLockMode = "exclusive"
      if ($RenderMode -eq "software") {
        $gpuLockMode = "cpu"
        $slotFs = Acquire-Slot "cpu" $MaxCpuSlots $QueueTimeoutSec $RunId $false
      } elseif ($effGpuExclusive) {
        $gpuLockMode = "exclusive"
        $effGpuSlots = [Math]::Max($MaxGpuSlots, $HostMaxGpuSlots)
        $slotFs = Acquire-Slot "gpu" $effGpuSlots $QueueTimeoutSec $RunId $true
      } else {
        $gpuLockMode = "shared"
        $slotFs = Acquire-Slot "gpu" $MaxGpuSlots $QueueTimeoutSec $RunId $false
      }
      New-Item -ItemType Directory -Force -Path $tmpDir | Out-Null
      $agentPort = Get-FreeTcpPort

      $jars = Resolve-HostJars $tmpDir $AgentJar $BridgeJar
      $effAgent = $jars.Agent

      $effScenario = $Scenario
      $soundWav = ""
      if ($SoundTest -or $MaxFps -gt 0) {
        $effScenario = Join-Path $tmpDir "scenario-overlay.json"
        if ($SoundTest) { $soundWav = Join-Path $tmpDir "sound-test.wav" }
        $scObj = Get-Content -Raw -LiteralPath $Scenario | ConvertFrom-Json
        if ($null -eq $scObj.PSObject.Properties["options"] -or $null -eq $scObj.options) {
          $optsObj = [PSCustomObject]@{}
          $scObj | Add-Member -MemberType NoteProperty -Name "options" -Value $optsObj -Force
        }
        if ($SoundTest) {
          foreach ($kv in @(
            @{ k = "soundCategory_master"; v = 1.0 },
            @{ k = "soundCategory_music";  v = 0.0 },
            @{ k = "soundCategory_record"; v = 0.0 },
            @{ k = "showSubtitles";        v = $true }
          )) {
            $scObj.options | Add-Member -MemberType NoteProperty -Name $kv.k -Value $kv.v -Force
          }
        }
        if ($MaxFps -gt 0) {
          $scObj.options | Add-Member -MemberType NoteProperty -Name "maxFps" -Value ([int]$MaxFps) -Force
        }
        Write-Utf8NoBom $effScenario ($scObj | ConvertTo-Json -Depth 20)
      }

      $argsList = @(
        "mc-driver",
        "--mc", $McVersion,
        "--java", $JavaBin,
        "--prism", $PrismDir,
        "--dll", $MarrowDll,
        "--agent-jar", $effAgent,
        "--agent-port", "$agentPort",
        "--scenario", $effScenario,
        "--out-dir", $outDir,
        "--strict-logs",
        "--keep-gamedir",
        "--timeout-sec", "$TimeoutSec"
      )
      if ($Clot) { $argsList += @("--clot", $Clot) }
      if ($soundWav) { $argsList += @("--audio-wav", $soundWav) }
      if ($RenderMode -eq "gpu") {
        $argsList += "--no-headless"
      } else {
        $argsList += "--headless"
      }

      $env:TMP = $tmpDir
      $env:TEMP = $tmpDir
      if (-not $SoundTest) {
        $env:ALSOFT_DRIVERS = "null"
      } else {
        Remove-Item Env:ALSOFT_DRIVERS -ErrorAction SilentlyContinue
      }
      $jdkOpts = @()
      foreach ($pj in $ProbeJars) {
        if ($pj) { $jdkOpts += ("-javaagent:" + $pj.Replace("{out_dir}", $outDir)) }
      }
      foreach ($ja in $JvmArgs) {
        if ($ja) { $jdkOpts += $ja.Replace("{out_dir}", $outDir) }
      }
      if ($jdkOpts.Count -gt 0) {
        $escapedJvm = $jdkOpts | ForEach-Object { if ($_ -match '\s') { '"' + $_ + '"' } else { $_ } }
        $env:JDK_JAVA_OPTIONS = ($escapedJvm -join " ")
      }

      $driverLog = Join-Path $outDir "driver.log"
      $sw = [System.Diagnostics.Stopwatch]::StartNew()
      $prevEap = $ErrorActionPreference
      $ErrorActionPreference = "Continue"
      try {
        & $MarrowBin @argsList > $driverLog 2>&1
        $drvRc = $LASTEXITCODE
      } finally {
        $ErrorActionPreference = $prevEap
      }
      $elapsed = [int]$sw.Elapsed.TotalSeconds

      # Harvest kept gamedir latest.log and stdout.log before tmpDir cleanup
      $outLatest = Join-Path $outDir "latest.log"
      if (-not (Test-Path $outLatest)) {
        $foundLatest = Get-ChildItem -LiteralPath $tmpDir -Recurse -File -Filter "latest.log" -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($foundLatest) { Copy-Item -Force $foundLatest.FullName $outLatest }
      }
      $outStdout = Join-Path $outDir "stdout.log"
      if (-not (Test-Path $outStdout)) {
        $foundStdout = Get-ChildItem -LiteralPath $tmpDir -Recurse -File -Filter "stdout.log" -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($foundStdout) { Copy-Item -Force $foundStdout.FullName $outStdout }
      }

      $logParts = @()
      foreach ($lf in @($driverLog, $outLatest, $outStdout)) {
        if (Test-Path $lf) { $logParts += (Get-Content -Raw $lf) }
      }
      $combinedLogs = $logParts -join "`n"

      $shots = @(Get-ChildItem -LiteralPath $outDir -Filter "*.png" -ErrorAction SilentlyContinue | Where-Object { $_.Length -gt 0 } | Select-Object -ExpandProperty Name)
      $errors = @()
      if ($drvRc -ne 0) { $errors += "mc-driver exited with code $drvRc" }
      foreach ($p in $ForbidLogs) {
        if ($p) {
          $m = Test-LogPattern $p $combinedLogs ([bool]$RegexLogs)
          if ($m.error) { $errors += $m.error } elseif ($m.matched) { $errors += "forbidden log matched: $p" }
        }
      }
      foreach ($p in $ExpectLogs) {
        if ($p) {
          $m = Test-LogPattern $p $combinedLogs ([bool]$RegexLogs)
          if ($m.error) { $errors += $m.error } elseif (-not $m.matched) { $errors += "expected log missing: $p" }
        }
      }
      foreach ($s in $ExpectShots) {
        $sp = Join-Path $outDir $s
        if (-not (Test-Path $sp) -or ((Get-Item $sp).Length -eq 0)) { $errors += "expected screenshot missing or empty: $s" }
      }

      $result = [ordered]@{
        ok                 = ($errors.Count -eq 0)
        kind               = "client"
        host               = $env:COMPUTERNAME
        os                 = "windows"
        run_id             = $RunId
        clot               = $Clot
        render_mode        = $RenderMode
        sound_test         = [bool]$SoundTest
        max_fps            = $effectiveMaxFps
        gpu_lock_mode      = $gpuLockMode
        elapsed_sec        = $elapsed
        exit_code          = $drvRc
        screenshots        = $shots
        report_present     = (Test-Path (Join-Path $outDir "report.json"))
        latest_log_present = (Test-Path $outLatest)
        errors             = $errors
        out_dir            = $outDir
      }
      Write-Utf8NoBom (Join-Path $outDir "result.json") ($result | ConvertTo-Json -Depth 4)
      Write-Output ($result | ConvertTo-Json -Depth 4 -Compress)
      if (-not $result.ok) { exit 1 }
      exit 0
    } finally {
      if ($slotFs) { $slotFs.Close() }
      $activeFs.Close()
      Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $tmpDir
      Trigger-Cleanup
    }
  }

  "fuzz" {
    if (-not $Clot -or -not (Test-Path $Clot)) { throw "Missing -Clot: $Clot" }
    if (-not $RunId) { $RunId = "fuzz-" + ([DateTime]::UtcNow.ToString("yyyyMMddTHHmmssZ")) + "-$PID-" + (New-RunNonce) }
    $outDir = Claim-RunOutDir $RunId
    $activeFs = [System.IO.File]::Open((Join-Path $outDir ".active.lock"), [System.IO.FileMode]::OpenOrCreate, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None)
    $slotFs = $null
    $tmpDir = Join-Path $FleetRoot "tmp\$RunId"
    try {
      $slotFs = Acquire-Slot "cpu" $MaxCpuSlots $QueueTimeoutSec $RunId
      New-Item -ItemType Directory -Force -Path $tmpDir | Out-Null
      $env:TMP = $tmpDir
      $env:TEMP = $tmpDir

      $argsList = @("fuzz", "--clot", $Clot, "--dll", $MarrowDll, "--runs", "$FuzzRuns", "--steps", "$FuzzSteps", "--fault-rate", "$FuzzFaultRate")
      if ($Seed) { $argsList += @("--seed", $Seed) }
      $fuzzLog = Join-Path $outDir "fuzz.log"
      $sw = [System.Diagnostics.Stopwatch]::StartNew()
      $prevEap = $ErrorActionPreference
      $ErrorActionPreference = "Continue"
      try {
        & $MarrowBin @argsList > $fuzzLog 2>&1
        $rc = $LASTEXITCODE
      } finally {
        $ErrorActionPreference = $prevEap
      }
      $elapsed = [int]$sw.Elapsed.TotalSeconds

      $result = [ordered]@{
        ok          = ($rc -eq 0)
        kind        = "fuzz"
        host        = $env:COMPUTERNAME
        os          = "windows"
        run_id      = $RunId
        clot        = $Clot
        elapsed_sec = $elapsed
        exit_code   = $rc
        errors      = $(if ($rc -eq 0) { @() } else { @("marrow fuzz exited with code $rc") })
        out_dir     = $outDir
      }
      Write-Utf8NoBom (Join-Path $outDir "result.json") ($result | ConvertTo-Json -Depth 4)
      Write-Output ($result | ConvertTo-Json -Depth 4 -Compress)
      if (-not $result.ok) { exit 1 }
      exit 0
    } finally {
      if ($slotFs) { $slotFs.Close() }
      $activeFs.Close()
      Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $tmpDir
      Trigger-Cleanup
    }
  }

  { $_ -in @("bench", "java") } {
    if (-not $MainClass -and $BenchJars.Count -eq 0) { throw "bench requires -MainClass or -BenchJars" }
    if (-not $RunId) { $RunId = "bench-" + ([DateTime]::UtcNow.ToString("yyyyMMddTHHmmssZ")) + "-$PID-" + (New-RunNonce) }
    $outDir = Claim-RunOutDir $RunId
    $activeFs = [System.IO.File]::Open((Join-Path $outDir ".active.lock"), [System.IO.FileMode]::OpenOrCreate, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None)
    $slotFs = $null
    $tmpDir = Join-Path $FleetRoot "tmp\$RunId"
    try {
      $slotFs = Acquire-Slot "cpu" $MaxCpuSlots $QueueTimeoutSec $RunId
      $benchDir = Join-Path $tmpDir "bench"
      New-Item -ItemType Directory -Force -Path $benchDir | Out-Null

      $jars = Resolve-HostJars $tmpDir $AgentJar $BridgeJar
      $effAgent = $jars.Agent
      $effBridge = $jars.Bridge

      foreach ($mcSpec in $ModConfigs) {
        if (-not $mcSpec) { continue }
        $idxEq = $mcSpec.LastIndexOf("=")
        if ($idxEq -gt 0) {
          $mcSrc = $mcSpec.Substring(0, $idxEq)
          $mcDest = $mcSpec.Substring($idxEq + 1)
        } else {
          $mcSrc = $mcSpec
          $mcDest = Split-Path -Leaf $mcSpec
        }
        $mcDest = $mcDest.Replace("/", "\").TrimStart("\")
        if ($mcDest.StartsWith("config\", [System.StringComparison]::OrdinalIgnoreCase)) { $mcDest = $mcDest.Substring(7) }
        if ((-not $mcDest) -or $mcDest.Contains("..")) { throw "Unsafe -ModConfigs destination: $mcDest" }
        if (-not (Test-Path $mcSrc)) { throw "Missing -ModConfigs file: $mcSrc" }
        $dstFile = Join-Path (Join-Path $benchDir "config") $mcDest
        New-Item -ItemType Directory -Force -Path (Split-Path -Parent $dstFile) | Out-Null
        Copy-Item -Force $mcSrc $dstFile
      }
      $cp = Build-McClasspath $PrismDir $McVersion $effBridge $effAgent $BenchJars

      $argList = @("-Xms512M", "-Xmx$ServerXmx", "-Xss8m", "--enable-native-access=ALL-UNNAMED")
      if (-not $NoAgent) {
        $argList += @(
          "-javaagent:$effAgent",
          "-Dmarrow.server=true",
          "-Dmarrow.headless=true",
          "-Dmarrow.mc=$McVersion",
          "-Dmarrow.dll=$MarrowDll"
        )
        if ($Clot) { $argList += "-Dmarrow.clot=$Clot" }
      }
      foreach ($pj in $ProbeJars) {
        if ($pj) { $argList += ("-javaagent:" + $pj.Replace("{out_dir}", $outDir)) }
      }
      foreach ($ja in $JvmArgs) { if ($ja) { $argList += $ja.Replace("{out_dir}", $outDir) } }
      if ($MainClass) {
        $argList += @("-cp", $cp, $MainClass)
      } else {
        $argList += @("-jar", $BenchJars[0])
      }
      foreach ($ba in $BenchArgs) { if ($ba) { $argList += $ba } }

      $psi = New-Object System.Diagnostics.ProcessStartInfo
      $psi.FileName = $JavaBin
      $psi.WorkingDirectory = $benchDir
      $psi.UseShellExecute = $false
      $psi.RedirectStandardOutput = $true
      $psi.RedirectStandardError = $true
      $psi.CreateNoWindow = $true
      $escapedArgs = $argList | ForEach-Object { if ($_ -match '[\s;]') { '"' + $_.Replace('"', '\"') + '"' } else { $_ } }
      $psi.Arguments = ($escapedArgs -join " ")

      $proc = New-Object System.Diagnostics.Process
      $proc.StartInfo = $psi
      $sw = [System.Diagnostics.Stopwatch]::StartNew()
      [void]$proc.Start()
      $outTask = $proc.StandardOutput.ReadToEndAsync()
      $errTask = $proc.StandardError.ReadToEndAsync()

      $timedOut = $false
      if (-not $proc.WaitForExit($TimeoutSec * 1000)) {
        $timedOut = $true
        try { $proc.Kill() } catch {}
        $proc.WaitForExit(5000) | Out-Null
      }
      $elapsedMs = [int64]$sw.ElapsedMilliseconds
      $stdoutText = try { $outTask.GetAwaiter().GetResult() } catch { "" }
      $stderrText = try { $errTask.GetAwaiter().GetResult() } catch { "" }
      $rc = if ($timedOut) { 124 } else { $proc.ExitCode }

      Write-Utf8NoBom (Join-Path $outDir "stdout.log") $stdoutText
      Write-Utf8NoBom (Join-Path $outDir "stderr.log") $stderrText
      $combined = $stdoutText + "`n" + $stderrText

      $errors = @()
      if ($timedOut) {
        $errors += "bench timed out after ${TimeoutSec}s"
      } elseif ($rc -ne 0) {
        $errors += "bench exited with code $rc"
      }
      foreach ($p in $ForbidLogs) {
        if ($p) {
          $m = Test-LogPattern $p $combined ([bool]$RegexLogs)
          if ($m.error) { $errors += $m.error } elseif ($m.matched) { $errors += "forbidden log matched: $p" }
        }
      }
      foreach ($p in $ExpectLogs) {
        if ($p) {
          $m = Test-LogPattern $p $combined ([bool]$RegexLogs)
          if ($m.error) { $errors += $m.error } elseif (-not $m.matched) { $errors += "expected log missing: $p" }
        }
      }

      $result = [ordered]@{
        ok         = ($errors.Count -eq 0)
        kind       = "bench"
        host       = $env:COMPUTERNAME
        os         = "windows"
        run_id     = $RunId
        main_class = $(if ($MainClass) { $MainClass } else { $null })
        agent_jar  = $effAgent
        bridge_jar = $effBridge
        elapsed_ms = $elapsedMs
        exit_code  = $rc
        timed_out  = $timedOut
        errors     = $errors
        out_dir    = $outDir
      }
      Write-Utf8NoBom (Join-Path $outDir "result.json") ($result | ConvertTo-Json -Depth 4)
      Write-Output ($result | ConvertTo-Json -Depth 4 -Compress)
      if (-not $result.ok) { exit 1 }
      exit 0
    } finally {
      if ($slotFs) { $slotFs.Close() }
      $activeFs.Close()
      Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $tmpDir
      Trigger-Cleanup
    }
  }

  "multiplayer" {
    if (-not $AcceptEula -and ($env:MARROW_FLEET_ACCEPT_EULA -notin @("1", "true", "yes"))) {
      throw "Mojang Minecraft EULA (https://aka.ms/MinecraftEULA) must be explicitly accepted (-AcceptEula or MARROW_FLEET_ACCEPT_EULA=1)."
    }
    if ($MpClients.Count -eq 0) { throw "multiplayer requires at least one -MpClients NAME=SCENARIO" }
    $mpScript = Join-Path $FleetRoot "bin\fleet-mp.py"
    if (-not (Test-Path -LiteralPath $mpScript)) { throw "Missing fleet-mp.py at $mpScript" }
    $pyExe = Find-Python3
    if (-not $RunId) { $RunId = "mp-" + ([DateTime]::UtcNow.ToString("yyyyMMddTHHmmssZ")) + "-$PID-" + (New-RunNonce) }
    $outDir = Claim-RunOutDir $RunId
    $activeFs = [System.IO.File]::Open((Join-Path $outDir ".active.lock"), [System.IO.FileMode]::OpenOrCreate, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None)
    $slotFs = $null
    $tmpDir = Join-Path $FleetRoot "tmp\$RunId"
    try {
      $effGpuSlots = [Math]::Max($MaxGpuSlots, $HostMaxGpuSlots)
      $slotFs = if ($RenderMode -eq "software") { Acquire-Slot "cpu" $MaxCpuSlots $QueueTimeoutSec $RunId $false } else { Acquire-Slot "gpu" $effGpuSlots $QueueTimeoutSec $RunId $true }
      $effAgent = if ($AgentJar) { $AgentJar } else { $MarrowAgentJar }
      $effBridge = if ($BridgeJar) { $BridgeJar } else { $MarrowBridgeJar }
      $mpArgs = @(
        $mpScript,
        "--run-id", $RunId,
        "--out-dir", $outDir,
        "--tmp-dir", $tmpDir,
        "--prism-dir", $PrismDir,
        "--server-jar", $ServerJar,
        "--dll", $MarrowDll,
        "--agent-jar", $effAgent,
        "--bridge-jar", $effBridge,
        "--java-bin", $JavaBin,
        "--mc", $McVersion,
        "--width", "$MpWidth",
        "--height", "$MpHeight",
        "--server-xmx", $ServerXmx,
        "--client-xmx", $ClientXmx,
        "--level-type", $LevelType,
        "--timeout", "$TimeoutSec",
        "--stop-timeout", "$StopTimeoutSec",
        "--cmd-delay", "$CmdDelaySec",
        "--post-cmd-wait", "$PostCmdWaitSec",
        "--accept-eula"
      )
      if ($Clot) { $mpArgs += @("--clot", $Clot) }
      if ($ClientClot) { $mpArgs += @("--client-clot", $ClientClot) }
      if ($NoClientClot) { $mpArgs += "--no-client-clot" }
      if ($VanillaServer -or $NoAgent) { $mpArgs += "--vanilla-server" }
      if ($ServerBin) { $mpArgs += @("--server-bin", $ServerBin) }
      foreach ($sa in $ServerArgs) { if ($null -ne $sa -and $sa -ne "") { $mpArgs += @("--server-arg", $sa) } }
      foreach ($se in $ServerEnvs) { if ($se) { $mpArgs += @("--server-env", $se) } }
      if ($ServerReadyPattern) { $mpArgs += @("--server-ready-pattern", $ServerReadyPattern) }
      if ($ServerStopMode) { $mpArgs += @("--server-stop-mode", $ServerStopMode) }
      if ($ServerRconPassword) { $mpArgs += @("--server-rcon-password", $ServerRconPassword) }
      if ($ExternalServer) { $mpArgs += @("--external-server", $ExternalServer) }
      if ($LevelSeed) { $mpArgs += @("--level-seed", $LevelSeed) }
      if ($OpClients) { $mpArgs += "--op-clients" }
      if ($SoundTest) { $mpArgs += "--sound-test" }
      if ($MaxFps -gt 0) { $mpArgs += @("--max-fps", "$MaxFps") }
      if ($RenderMode -eq "gpu") { $mpArgs += "--no-headless" }
      if ($RegexLogs) { $mpArgs += "--regex" }
      foreach ($mc in $MpClients) { if ($mc) { $mpArgs += @("--client", $mc) } }
      foreach ($sc in $ServerCmds) { if ($sc) { $mpArgs += @("--server-cmd", $sc) } }
      foreach ($pj in $ProbeJars) { if ($pj) { $mpArgs += @("--probe-jar", $pj) } }
      foreach ($mcfg in $ModConfigs) { if ($mcfg) { $mpArgs += @("--mod-config", $mcfg) } }
      foreach ($ja in $JvmArgs) { if ($ja) { $mpArgs += ("--jvm-arg=" + $ja) } }
      foreach ($p in $ExpectLogs) { if ($p) { $mpArgs += @("--expect-log", $p) } }
      foreach ($p in $ForbidLogs) { if ($p) { $mpArgs += @("--forbid-log", $p) } }
      foreach ($p in $ServerExpectLogs) { if ($p) { $mpArgs += @("--server-expect-log", $p) } }
      foreach ($p in $ServerForbidLogs) { if ($p) { $mpArgs += @("--server-forbid-log", $p) } }

      $prevEap = $ErrorActionPreference
      $ErrorActionPreference = "Continue"
      try {
        & $pyExe @mpArgs
        $rc = $LASTEXITCODE
      } finally {
        $ErrorActionPreference = $prevEap
      }
      exit $rc
    } finally {
      if ($slotFs) { $slotFs.Close() }
      $activeFs.Close()
      Remove-Item -Recurse -Force -ErrorAction SilentlyContinue $tmpDir
      Trigger-Cleanup
    }
  }
}
