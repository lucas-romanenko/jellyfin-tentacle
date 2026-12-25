#!/usr/bin/env python3
"""smoke.py <jellyfin dir> <plugin build dir> <work dir>: a fresh Jellyfin (127.0.0.1, a free port) with only the plugin,
the startup wizard, a movie library of three generated films, then More Like This (SimilarItemsFilter),
the plugin Active, index.html injected, and no load/missing-method errors in the log. Exit 1 on any failure."""
import json, os, re, shutil, socket, subprocess, sys, time, urllib.request, urllib.error
jf, plug, B = sys.argv[1], sys.argv[2], sys.argv[3]
FFMPEG = shutil.which('ffmpeg') or sys.exit('ffmpeg not found on PATH')
tag = 'smoke'; D = f'{B}/run'
_s = socket.socket(); _s.bind(('127.0.0.1', 0)); port = _s.getsockname()[1]; _s.close()  # a free port: another Jellyfin may have 8096
shutil.rmtree(D, ignore_errors=True)
pd = f'{D}/data/plugins/Tentacle_9.9.9.9'; os.makedirs(pd)
shutil.copy(f'{plug}/Jellyfin.Plugin.Tentacle.dll', pd)
media = f'{D}/media'
for i, name in enumerate(['Alpha Film', 'Beta Film', 'Gamma Film']):
    d = f'{media}/{name} ({2000+i})'; os.makedirs(d)
    subprocess.run([FFMPEG, '-loglevel', 'error', '-f', 'lavfi', '-i', 'testsrc=d=2:s=160x90', '-c:v', 'libx264', f'{d}/{name}.mkv'], check=True)
    open(f'{d}/movie.nfo', 'w').write(f'<movie><title>{name}</title><year>{2000+i}</year><genre>Drama</genre><genre>Comedy</genre><director>Same Person</director></movie>')
os.makedirs(f'{D}/cfg')
# Only this machine may reach it (the script makes an admin with a known password), no discovery
open(f'{D}/cfg/network.xml', 'w').write('<?xml version="1.0" encoding="utf-8"?>\n<NetworkConfiguration><LocalNetworkAddresses><string>127.0.0.1</string></LocalNetworkAddresses>'
                                         f'<InternalHttpPort>{port}</InternalHttpPort><AutoDiscovery>false</AutoDiscovery><EnableUPnP>false</EnableUPnP></NetworkConfiguration>')
log = open(f'{B}/{tag}.log', 'w')
p = subprocess.Popen([f'{jf}/jellyfin', '--datadir', f'{D}/data', '--configdir', f'{D}/cfg', '--cachedir', f'{D}/cache', '--logdir', f'{D}/log',
                      '--webdir', f'{jf}/jellyfin-web', '--ffmpeg', FFMPEG], stdout=log, stderr=subprocess.STDOUT)
U = f'http://127.0.0.1:{port}'; AUTH = 'MediaBrowser Client="smoke", Device="smoke", DeviceId="smoke1", Version="1"'
fails = []
def req(method, path, body=None, token=None, raw=False):
    h = {'Content-Type': 'application/json', 'Authorization': AUTH + (f', Token="{token}"' if token else '')}
    r = urllib.request.Request(U + path, data=json.dumps(body).encode() if body is not None else None, method=method, headers=h)
    with urllib.request.urlopen(r, timeout=60) as resp:
        data = resp.read()
        return data.decode() if raw else (json.loads(data) if data else None)
try:
    for _ in range(120):
        if 'Startup complete' in open(f'{B}/{tag}.log').read(): break
        if p.poll() is not None: raise SystemExit('jellyfin exited')
        time.sleep(1)
    else:
        raise SystemExit('Jellyfin did not finish starting in 120 s')
    time.sleep(1)
    req('POST', '/Startup/Configuration', {'UICulture': 'en-US', 'MetadataCountryCode': 'US', 'PreferredMetadataLanguage': 'en'})
    req('GET', '/Startup/User')
    req('POST', '/Startup/User', {'Name': 'admin', 'Password': 'pw'})
    req('POST', '/Startup/Complete')
    tok = req('POST', '/Users/AuthenticateByName', {'Username': 'admin', 'Pw': 'pw'})['AccessToken']
    req('POST', f'/Library/VirtualFolders?name=Movies&collectionType=movies&refreshLibrary=true', {'LibraryOptions': {'PathInfos': [{'Path': media}]}}, tok)
    print('folders:', [(f['Name'], f.get('Locations')) for f in req('GET', '/Library/VirtualFolders', token=tok)])
    req('POST', '/Library/Refresh', token=tok)
    items = []
    for _ in range(120):
        items = req('GET', '/Items?Recursive=true&IncludeItemTypes=Movie&Fields=Genres', token=tok)['Items']
        if len(items) == 3 and all(x.get('Genres') for x in items): break
        time.sleep(1)
    print('movies:', len(items))
    if len(items) != 3: fails.append('library scan')
    else:
        sim = req('GET', f'/Items/{items[0]["Id"]}/Similar?limit=5', token=tok)
        names = [x['Name'] for x in sim['Items']]
        print('similar:', names)
        if not names: fails.append('similar empty')
        # answered by Tentacle's SimilarItemsFilter (the JellyfinCompat.GetBaseItemDtos path), not Jellyfin's fallback
        if not re.search(r'More Like This for Alpha Film: [1-9]\d* titles', open(f'{B}/{tag}.log').read()):
            fails.append('More Like This not answered by Tentacle')
    plugins = req('GET', '/Plugins', token=tok)
    t = [x for x in plugins if x['Name'] == 'Tentacle']
    print('plugin:', [(x['Name'], x['Status']) for x in t])
    if not t or t[0]['Status'] != 'Active': fails.append('plugin not active')
    html = req('GET', '/web/index.html', raw=True)
    inj = 'Tentacle/home.js' in html
    print('index.html injected:', inj)
    if not inj: fails.append('index.html not injected')
    js = req('GET', '/Tentacle/home.js', raw=True); print('home.js bytes:', len(js))
except BaseException as e:
    fails.append(f'stopped: {e!r}'[:300])
finally:
    p.terminate()
    try: p.wait(30)
    except subprocess.TimeoutExpired: p.kill(); p.wait()
    log.close()
bad = [l.rstrip()[:300] for l in open(f'{B}/{tag}.log') if any(k in l for k in ('MissingMethod', 'TypeLoad', 'MissingField', 'PlatformNotSupported', 'Disabling plugin', 'EntryPointNotFound'))]
for l in bad: print('LOG:', l)
if bad: fails.append('errors in log')
print('FAIL: ' + ', '.join(fails) if fails else 'PASS'); sys.exit(1 if fails else 0)
