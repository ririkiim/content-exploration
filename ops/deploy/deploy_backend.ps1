# Deploy the FastAPI backend (service/**/*.py) to the GCP VM over SSH with health check and rollback.
# Needs SYNAPSE_SSH_HOST, SYNAPSE_SSH_USER, SYNAPSE_SSH_KEY. Preview by default; -Run to deploy.
param([switch]$Run)
$ErrorActionPreference = 'Stop'
$Root = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent
$RequiredEnv = @(
    'SYNAPSE_SSH_HOST'
    'SYNAPSE_SSH_USER'
    'SYNAPSE_SSH_KEY'
)

foreach ($Name in $RequiredEnv) {
    if ([string]::IsNullOrWhiteSpace(
        [Environment]::GetEnvironmentVariable($Name)
    )) {
        throw "Missing environment variable: $Name"
    }
}

$Key = $env:SYNAPSE_SSH_KEY
$Server = "$($env:SYNAPSE_SSH_USER)@$($env:SYNAPSE_SSH_HOST)"

if (-not (Test-Path -LiteralPath $Key -PathType Leaf)) {
    throw 'SSH key file not found.'
}
$Id = [Guid]::NewGuid().ToString('N')
$Stage = Join-Path $env:USERPROFILE "Downloads\synapse-deploy-$Id"
$Zip = "$Stage.zip"
$Remote = "/home/$($env:SYNAPSE_SSH_USER)/synapse-deploy-$Id.zip"
$Files = @(Get-ChildItem (Join-Path $Root 'service') -Recurse -File | Where-Object {
    $r = $_.FullName.Substring($Root.Length + 1).Replace('\','/')
    $r -notmatch '(^|/)(frontend|migrations|tests|__pycache__|\.git|\.venv)(/|$)' -and
    $_.Name -notmatch '^(test_|\.env)' -and
    ($_.Extension -eq '.py' -or $r -eq 'service/backend/requirements.txt')
})
foreach ($r in @('service/backend/main.py','service/backend/requirements.txt','service/rag/config.py')) {
    if (-not (Test-Path (Join-Path $Root $r))) { throw "Missing $r" }
}
Write-Host "Backend files: $($Files.Count)"
if (-not $Run) { Write-Host 'Preview only. Use -Run to deploy.'; return }
$RemoteCode = @'
import sys, pathlib, zipfile, tempfile, shutil, subprocess, time, fcntl, os
root = pathlib.Path.home() / 'synapse'
archive = pathlib.Path(sys.argv[1])
lock = open(pathlib.Path.home() / '.config/synapse/deploy.lock', 'a')
fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
def cmd(*args):
    subprocess.run(args, check=True)
def health():
    for _ in range(10):
        if subprocess.run(['curl','-fsS','--max-time','10','http://127.0.0.1:8000/api/health/db']).returncode == 0:
            print('\n[PASS] Health HTTP response', flush=True)
            return
        time.sleep(2)
    raise RuntimeError('Health check failed')
with tempfile.TemporaryDirectory(prefix='synapse-deploy-', dir=root.parent) as tmp:
    tmp = pathlib.Path(tmp)
    stage = tmp / 'stage'; stage.mkdir()
    backup = tmp / 'backup'; backup.mkdir()
    paths = []
    with zipfile.ZipFile(archive) as z:
        for info in z.infolist():
            if info.is_dir(): continue
            p = pathlib.PurePosixPath(info.filename.replace('\\','/'))
            if p.is_absolute() or '..' in p.parts or not p.parts:
                raise RuntimeError('Unsafe archive path')
            s = str(p)
            if not (p.parts[0] == 'service' and (p.suffix == '.py' or s == 'service/backend/requirements.txt')):
                raise RuntimeError('Unexpected file: ' + s)
            if p in paths: raise RuntimeError('Duplicate path')
            paths.append(p)
            dest = stage / p; dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(z.read(info))
            if p.suffix == '.py': compile(dest.read_bytes(), s, 'exec')
    req = 'service/backend/requirements.txt'
    if (stage / req).read_bytes() != (root / req).read_bytes():
        raise RuntimeError('Requirements changed; dependency deployment required separately')
    cmd('sudo','-n','systemctl','is-active','--quiet','synapse.service')
    health()
    for p in paths:
        dest = root / p
        if not dest.resolve().is_relative_to(root.resolve()): raise RuntimeError('Unsafe destination')
        if dest.exists():
            b = backup / p; b.parent.mkdir(parents=True, exist_ok=True); shutil.copy2(dest,b)
    changed = []
    try:
        cmd('sudo','-n','systemctl','stop','synapse.service')
        for p in paths:
            dest = root / p; dest.parent.mkdir(parents=True, exist_ok=True)
            changed.append(p); shutil.copy2(stage / p,dest)
        cmd('sudo','-n','systemctl','start','synapse.service')
        health()
    except BaseException:
        try:
            cmd('sudo','-n','systemctl','stop','synapse.service')
            for p in changed:
                dest = root / p; b = backup / p
                if b.exists(): shutil.copy2(b,dest)
                else: dest.unlink(missing_ok=True)
            cmd('sudo','-n','systemctl','start','synapse.service'); health()
            print('[PASS] Previous files restored', flush=True)
        except BaseException:
            saved = root.parent / ('synapse-recovery-' + archive.stem)
            shutil.copytree(backup,saved)
            print('ROLLBACK FAILED; backup: ' + str(saved), flush=True)
            raise
        raise
    print('[PASS] Backend deployment completed', flush=True)
archive.unlink(missing_ok=True)
'@
try {
    foreach ($File in $Files) {
        $Relative = $File.FullName.Substring($Root.Length + 1)
        $Dest = Join-Path $Stage $Relative
        New-Item -ItemType Directory -Path (Split-Path $Dest) -Force | Out-Null
        Copy-Item -LiteralPath $File.FullName -Destination $Dest
    }
    Compress-Archive -Path (Join-Path $Stage '*') -DestinationPath $Zip
    scp -i $Key $Zip "${Server}:$Remote"
    if ($LASTEXITCODE -ne 0) { throw 'Upload failed' }
    $RemoteCode | ssh -i $Key $Server "python3 - '$Remote'"
    if ($LASTEXITCODE -ne 0) { throw "Deployment failed. Remote archive: $Remote" }
} finally {
    if (Test-Path $Stage) { Remove-Item -LiteralPath $Stage -Recurse -Force }
    if (Test-Path $Zip) { Remove-Item -LiteralPath $Zip -Force }
}
