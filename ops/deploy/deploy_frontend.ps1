# Build service/frontend and deploy it to the GCP VM over SSH.
﻿param([switch]$Run, [switch]$SkipBuild)
$ErrorActionPreference = 'Stop'
$Root = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent
foreach ($Name in @('SYNAPSE_SSH_HOST','SYNAPSE_SSH_USER','SYNAPSE_SSH_KEY')) {
    if ([string]::IsNullOrWhiteSpace([Environment]::GetEnvironmentVariable($Name))) { throw "Missing environment variable: $Name" }
}
$Key = $env:SYNAPSE_SSH_KEY
if ($env:SYNAPSE_SSH_USER -notmatch '^[a-z_][a-z0-9_-]*$' -or $env:SYNAPSE_SSH_HOST -notmatch '^[a-zA-Z0-9][a-zA-Z0-9.-]*$') { throw 'Invalid SSH host or user' }
$Server = "$($env:SYNAPSE_SSH_USER)@$($env:SYNAPSE_SSH_HOST)"
if (-not (Test-Path -LiteralPath $Key -PathType Leaf)) { throw 'SSH key file not found' }
$Frontend = Join-Path $Root 'service/frontend'
foreach ($Name in @('package.json','node_modules')) {
    if (-not (Test-Path -LiteralPath (Join-Path $Frontend $Name))) { throw "Missing frontend $Name" }
}
Get-Command npm.cmd, ssh, scp -ErrorAction Stop | Out-Null
Write-Host "Frontend: $Frontend"
Write-Host "Destination: ${Server}:/var/www/synapse"
if (-not $Run) { Write-Host 'Preview only. Use -Run to deploy.'; return }
$Id = [Guid]::NewGuid().ToString('N')
$Zip = Join-Path $env:USERPROFILE "Downloads\synapse-frontend-$Id.zip"
$Remote = "/home/$($env:SYNAPSE_SSH_USER)/synapse-frontend-$Id.zip"
$RemoteCode = @'
import sys, pathlib, zipfile, tempfile, shutil, subprocess, fcntl, os, re, stat, hashlib, time
from html.parser import HTMLParser
from urllib.parse import urlsplit, unquote
from urllib.request import urlopen
home = pathlib.Path.home()
archive = pathlib.Path(sys.argv[1])
ident = sys.argv[2]
if not re.fullmatch(r'[0-9a-f]{32}', ident): raise RuntimeError('Invalid release ID')
root = pathlib.Path('/var/www/synapse')
releases = pathlib.Path('/var/www/synapse-releases')
release = releases / ident
legacy = releases / ('legacy-' + ident)
link = root.parent / ('.synapse-next-' + ident)
lock = open(home / '.config/synapse/deploy.lock', 'a')
fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
def sudo(*args):
    subprocess.run(['sudo','-n',*map(str,args)], check=True)
def fetch(path):
    with urlopen('http://127.0.0.1' + path, timeout=10) as r:
        if r.status != 200: raise RuntimeError('HTTP failure: ' + path)
        return r.read()
class Assets(HTMLParser):
    def __init__(self): super().__init__(); self.paths = []
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'script' and a.get('src'): self.paths.append(a['src'])
        if tag == 'link' and a.get('rel') in ('stylesheet','modulepreload'): self.paths.append(a.get('href',''))
def health(expected):
    body = fetch('/')
    if body != (expected / 'index.html').read_bytes(): raise RuntimeError('Served index differs from release')
    parser = Assets(); parser.feed(body.decode('utf-8'))
    for url in parser.paths:
        u = urlsplit(url)
        if u.scheme or u.netloc: continue
        p = pathlib.PurePosixPath(unquote(u.path).lstrip('/'))
        if not p.parts or '..' in p.parts: raise RuntimeError('Unsafe asset URL')
        if fetch('/' + str(p)) != (expected / p).read_bytes(): raise RuntimeError('Asset mismatch: ' + str(p))
    fetch('/api/health/db')
    print('[PASS] Frontend, assets and API health', flush=True)
def switch(target):
    sudo('ln','-s',target,link)
    try: sudo('mv','-Tf',link,root)
    finally:
        if link.is_symlink(): sudo('rm','-f',link)
try:
    if not root.is_dir(): raise RuntimeError('Existing frontend missing')
    old = root.resolve()
    was_link = root.is_symlink()
    if was_link and old.parent != releases: raise RuntimeError('Unexpected existing symlink target')
    if releases.is_symlink(): raise RuntimeError('Unsafe releases directory')
    health(old)
    with tempfile.TemporaryDirectory(prefix='synapse-frontend-',dir=home) as tmp:
        stage = pathlib.Path(tmp)
        seen = set()
        with zipfile.ZipFile(archive) as z:
            if sum(i.file_size for i in z.infolist()) > 512*1024*1024: raise RuntimeError('Archive too large')
            for i in z.infolist():
                p = pathlib.PurePosixPath(i.filename.replace('\\','/'))
                if p.is_absolute() or '..' in p.parts or not p.parts or stat.S_ISLNK(i.external_attr >> 16): raise RuntimeError('Unsafe archive entry')
                if any(x.startswith('.') for x in p.parts): raise RuntimeError('Unexpected hidden file')
                if i.is_dir(): continue
                if p in seen: raise RuntimeError('Duplicate archive entry')
                seen.add(p)
                dest = stage / p; dest.parent.mkdir(parents=True,exist_ok=True); dest.write_bytes(z.read(i))
        if not (stage/'index.html').is_file(): raise RuntimeError('Missing index.html')
        sudo('mkdir','-p',releases)
        if release.exists() or legacy.exists() or link.is_symlink(): raise RuntimeError('Release path collision')
        sudo('mkdir',release)
        try:
            sudo('cp','-a',str(stage)+'/.',release)
            sudo('chown','-R','root:root',release)
            sudo('chmod','-R','a+rX',release)
            sudo('chmod','755',release)
        except BaseException:
            sudo('rm','-rf',release); raise
        moved = False
        try:
            if not was_link:
                sudo('mv','-T',root,legacy); moved = True
            switch(release)
            health(release)
        except BaseException:
            try:
                if was_link: switch(old)
                elif moved:
                    if root.is_symlink(): sudo('rm','-f',root)
                    sudo('mv','-T',legacy,root)
                health(old)
                sudo('rm','-rf',release)
                print('[PASS] Previous frontend restored',flush=True)
            except BaseException:
                print('ROLLBACK FAILED; inspect '+str(root)+' and '+str(legacy if moved else old),flush=True)
                raise
            raise
        print('[PASS] Frontend deployment completed: '+str(release),flush=True)
finally:
    archive.unlink(missing_ok=True)
'@
try {
    if (-not $SkipBuild) {
        Push-Location $Frontend
        try {
            npm.cmd run build
            if ($LASTEXITCODE -ne 0) { throw 'Frontend build failed' }
        } finally { Pop-Location }
    } else {
        Write-Host 'Using existing frontend build.'
    }
    $Dist = Join-Path $Frontend 'dist'
    if (-not (Test-Path -LiteralPath (Join-Path $Dist 'index.html') -PathType Leaf)) { throw 'Missing dist/index.html' }
    Compress-Archive -Path (Join-Path $Dist '*') -DestinationPath $Zip
    scp -i $Key $Zip "${Server}:$Remote"
    if ($LASTEXITCODE -ne 0) { throw 'Upload failed' }
    $RemoteCode | ssh -i $Key $Server "python3 - '$Remote' '$Id'"
    if ($LASTEXITCODE -ne 0) { throw "Deployment failed. Inspect output; remote archive may remain: $Remote" }
} finally {
    if (Test-Path -LiteralPath $Zip) { Remove-Item -LiteralPath $Zip -Force }
}
