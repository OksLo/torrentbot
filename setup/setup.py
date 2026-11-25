#!/usr/bin/env python3
"""First-time setup: configures qBittorrent password and Jellyfin admin + library.

Runs as a Docker Compose service inside the shared Docker network, so service
hostnames (qbittorrent, jellyfin) are used instead of localhost.

The Docker socket is mounted read-only to read qBittorrent's temporary password
from container logs without needing the docker CLI binary.

The script is idempotent and verifies required setup on every compose start,
so upgrades and container recreation can reapply needed configuration.
"""

import http.client
import http.cookiejar
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

# Written on successful setup to aid diagnostics. The script does not skip
# future starts based on this file alone, because upgrades and reconfiguration
# may still require rerunning setup tasks.
SENTINEL = '/config/.setup_done'

QBIT_URL = 'http://qbittorrent:8080'
JELLYFIN_URL = 'http://jellyfin:8096'
QBIT_USERNAME = os.environ.get('QBIT_USERNAME', 'admin')
QBIT_PASSWORD = os.environ['QBIT_PASSWORD']
JELLYFIN_USERNAME = os.environ.get('JELLYFIN_USERNAME', 'admin')
JELLYFIN_PASSWORD = os.environ['JELLYFIN_PASSWORD']
JELLYFIN_HW_ACCEL = os.environ.get('JELLYFIN_HW_ACCEL', '')
# The bot's AceStream playlist; mounted at the same path in setup, bot and Jellyfin,
# so it is also the tuner URL Jellyfin reads.
ACESTREAM_PLAYLIST = os.environ['ACESTREAM_PLAYLIST']
# Global speed limits in KiB/s (0 = unlimited) and the share ratio at which seeding stops.
# Empty values (unset ${VAR} passed through docker-compose) fall back to the defaults.
QBIT_DOWNLOAD_LIMIT = int(os.environ.get('QBIT_DOWNLOAD_LIMIT') or 0)
QBIT_UPLOAD_LIMIT = int(os.environ.get('QBIT_UPLOAD_LIMIT') or 0)
QBIT_MAX_RATIO = float(os.environ.get('QBIT_MAX_RATIO') or 2)


def wait_for(url, timeout=120):
    """Poll url until it returns any HTTP response or timeout expires.

    The Docker Compose healthcheck already ensures services are up before this
    script starts, but a brief extra wait guards against race conditions during
    the healthcheck window.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            urllib.request.urlopen(url, timeout=3)
            return True
        except Exception:
            time.sleep(2)
    return False


class _DockerSocketConnection(http.client.HTTPConnection):
    """HTTPConnection that routes over the Docker Unix socket instead of TCP.

    The Docker Engine exposes a REST API on /var/run/docker.sock.
    Docs: https://docs.docker.com/engine/api/
    """

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect('/var/run/docker.sock')


def get_container_logs(container_name):
    """Fetch stdout+stderr of a container via the Docker Engine API.

    Endpoint: GET /containers/{id}/logs
    Docs: https://docs.docker.com/engine/api/v1.43/#tag/Container/operation/ContainerLogs

    Docker multiplexes stdout and stderr into a single stream. Each chunk is
    prefixed with an 8-byte header:
      byte 0    : stream type (1 = stdout, 2 = stderr)
      bytes 1-3 : padding (zeros)
      bytes 4-7 : payload size as big-endian uint32
    Docs: https://docs.docker.com/engine/api/v1.43/#tag/Container/operation/ContainerAttach
    """
    conn = _DockerSocketConnection('localhost')
    conn.request('GET', f'/containers/{container_name}/logs?stdout=1&stderr=1&tail=200')
    resp = conn.getresponse()
    raw = resp.read()

    lines, i = [], 0
    while i + 8 <= len(raw):
        size = int.from_bytes(raw[i + 4:i + 8], 'big')
        lines.append(raw[i + 8:i + 8 + size].decode('utf-8', errors='ignore'))
        i += 8 + size
    return ''.join(lines)


def setup_qbittorrent():
    """Set the qBittorrent WebUI password via its Web API.

    qBittorrent Web API docs: https://github.com/qbittorrent/qBittorrent/wiki/WebUI-API-(qBittorrent-4.1)

    Flow:
      1. Try logging in with the target password — if it succeeds, already done.
      2. Otherwise read the one-time temporary password from container logs
         (qBittorrent 5+ generates a random password on first boot when no
         password is set in the config).
         Fallback: 'adminadmin' (default for older versions).
      3. Log in with the temporary password and call setPreferences to replace it.
    """
    print('==> Waiting for qBittorrent...')
    if not wait_for(f'{QBIT_URL}/'):
        print('  WARN: qBittorrent not ready, skipping.')
        return

    # A CookieJar is required because the qBittorrent API uses a session cookie
    # (SID) returned by /auth/login for all subsequent authenticated requests.
    # Docs: https://github.com/qbittorrent/qBittorrent/wiki/WebUI-API-(qBittorrent-4.1)#login
    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))

    # Step 1: check whether the target password is already active.
    data = urllib.parse.urlencode({'username': QBIT_USERNAME, 'password': QBIT_PASSWORD}).encode()
    try:
        resp = opener.open(f'{QBIT_URL}/api/v2/auth/login', data)

        status_code = resp.getcode()
        set_cookie_header = resp.headers.get('Set-Cookie')
        
        if 200 <= status_code < 300 and set_cookie_header:
            print('  qBittorrent already configured, skipping.')
            return
    except Exception:
        pass

    # Step 2: retrieve the temporary password from container logs.
    # The linuxserver/qbittorrent image logs it as:
    #   "The temporary password for the admin account is: <password>"
    temp_pass = 'adminadmin'  # fallback for qBittorrent < 5
    try:
        logs = get_container_logs('qbittorrent')
        for line in logs.splitlines():
            if 'temporary password' in line.lower() and ':' in line:
                temp_pass = line.rsplit(':', 1)[-1].strip()
                break
    except Exception:
        pass

    # Step 3: authenticate with the temporary password and update preferences.
    # POST /api/v2/app/setPreferences accepts a JSON-encoded 'json' form field.
    # Docs: https://github.com/qbittorrent/qBittorrent/wiki/WebUI-API-(qBittorrent-4.1)#set-application-preferences
    print('==> Setting qBittorrent password...')
    cj.clear()
    data = urllib.parse.urlencode({'username': QBIT_USERNAME, 'password': temp_pass}).encode()
    try:
        resp = opener.open(f'{QBIT_URL}/api/v2/auth/login', data)
        
        status_code = resp.getcode()
        set_cookie_header = resp.headers.get('Set-Cookie')
        
        if 200 <= status_code < 300 and set_cookie_header:
            prefs = urllib.parse.urlencode({'json': json.dumps({'web_ui_password': QBIT_PASSWORD})}).encode()
            opener.open(f'{QBIT_URL}/api/v2/app/setPreferences', prefs)
            print('  Password set.')
        else:
            print('  WARN: Could not authenticate — set the qBittorrent password manually.')
    except Exception as e:
        print(f'  WARN: {e}')


def _jf(path, data=None, token=None, method=None):
    """Send a JSON request to the Jellyfin API and return (status, body).

    Unauthenticated requests (token=None) use the MediaBrowser identification
    header required by Jellyfin's startup wizard endpoints.
    Authenticated requests pass the access token obtained after completing the
    wizard.

    Jellyfin API reference: https://api.jellyfin.org/
    """
    headers = {}
    if data is not None:
        headers['Content-Type'] = 'application/json'
    if token:
        # Standard bearer-style token for authenticated API calls.
        headers['Authorization'] = f'MediaBrowser Token="{token}"'
    else:
        # Client identification is required even for unauthenticated endpoints.
        # Docs: https://jellyfin.org/docs/general/clients/api/
        headers['Authorization'] = (
            'MediaBrowser Client="SetupScript", Device="cli", DeviceId="setup", Version="1.0"'
        )
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(f'{JELLYFIN_URL}{path}', data=body, headers=headers, method=method)
    try:
        resp = urllib.request.urlopen(req)
        return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def setup_jellyfin():
    """Complete the Jellyfin first-run wizard and add the Downloads media library.

    Uses /System/Info/Public to reliably detect wizard state instead of relying
    on ambiguous 4xx codes from the wizard endpoints themselves.

    Startup wizard API docs: https://api.jellyfin.org/#tag/Startup

    Flow:
      1. GET /System/Info/Public  — check StartupWizardCompleted.
      2. If wizard pending:
         a. GET /Startup/User  — seeds the default user record in Jellyfin's DB
            (required in 10.11+; skipping causes 500 "Sequence contains no elements").
         b. POST /Startup/User — set admin username and password.
         c. POST /Startup/Complete — mark wizard done.
      3. POST /Users/AuthenticateByName — obtain an access token.
      4. GET /Library/VirtualFolders — check if Downloads library exists.
      5. POST /Library/VirtualFolders — add /media as the Downloads library if absent.
    """
    print('==> Waiting for Jellyfin...')
    if not wait_for(f'{JELLYFIN_URL}/health'):
        print('  WARN: Jellyfin not ready, skipping.')
        return

    print('==> Configuring Jellyfin...')

    # Step 1: check wizard state via public endpoint (no auth required).
    # Docs: https://api.jellyfin.org/#tag/System/operation/GetPublicSystemInfo
    status, body = _jf('/System/Info/Public')
    if status != 200:
        print(f'  WARN: Could not reach Jellyfin system info ({status}). Skipping.')
        return
    wizard_completed = json.loads(body).get('StartupWizardCompleted', False)

    # Step 2: complete the wizard if still pending.
    if not wizard_completed:
        # GET must precede POST — it seeds the user record; without it POST 500s.
        # Docs: https://api.jellyfin.org/#tag/Startup/operation/UpdateStartupUser
        for attempt in range(1, 11):
            status, _ = _jf('/Startup/User')
            if status == 200:
                break
            print(f'  Attempt {attempt}/10: GET /Startup/User returned {status}, retrying in 5s...')
            time.sleep(5)
        else:
            print('  WARN: Jellyfin wizard endpoint unavailable after 10 attempts. Configure manually.')
            return

        status, _ = _jf('/Startup/User', {'Name': JELLYFIN_USERNAME, 'Password': JELLYFIN_PASSWORD})
        if status != 204:
            print(f'  WARN: POST /Startup/User returned {status}. Configure Jellyfin manually.')
            return
        _jf('/Startup/Complete', {})
        print('  Wizard completed.')

    # Step 3: authenticate to get an access token for library management.
    # Retry because Jellyfin can return 500 briefly after wizard completion or
    # restart while its user DB finishes initializing.
    # Docs: https://api.jellyfin.org/#tag/User/operation/AuthenticateUserByName
    token = None
    for attempt in range(1, 11):
        status, body = _jf('/Users/AuthenticateByName', {
            'Username': JELLYFIN_USERNAME, 'Pw': JELLYFIN_PASSWORD,
        })
        if status == 200:
            token = json.loads(body)['AccessToken']
            break
        print(f'  Attempt {attempt}/10: Jellyfin auth returned {status}: {body[:200]}, retrying in 5s...')
        time.sleep(5)
    if not token:
        print(f'  WARN: Jellyfin auth failed after 10 attempts. Downloads library not added.')
        return

    # Step 4: add /media as a mixed-content library called "Downloads" if not already present.
    # collectionType=mixed means Jellyfin will auto-detect movies, shows, music, etc.
    # refreshLibrary=true triggers an immediate scan after creation.
    # Docs: https://api.jellyfin.org/#tag/LibraryStructure/operation/AddVirtualFolder
    status, body = _jf('/Library/VirtualFolders', token=token)
    existing = [f['Name'] for f in json.loads(body)] if status == 200 else []
    if 'Downloads' in existing:
        print('  Downloads library already exists.')
    else:
        _jf(
            '/Library/VirtualFolders?name=Downloads&collectionType=mixed&refreshLibrary=true',
            {'libraryOptions': {'pathInfos': [{'path': '/media'}]}},
            token=token,
        )
        print('  Downloads library added.')

    if wizard_completed:
        print('  Jellyfin was already configured (wizard skipped).')

    # Create/retrieve a dedicated Jellyfin API key for the qBittorrent autorun command.
    # Docs: https://api.jellyfin.org/#tag/ApiKey/operation/CreateKey
    api_key = None
    status, body = _jf('/Auth/Keys', token=token)
    if status == 200:
        api_key = next(
            (k['AccessToken'] for k in json.loads(body).get('Items', []) if k.get('AppName') == 'TorrentBot'),
            None,
        )
    if not api_key:
        _jf('/Auth/Keys?app=TorrentBot', method='POST', token=token)
        status, body = _jf('/Auth/Keys', token=token)
        if status == 200:
            api_key = next(
                (k['AccessToken'] for k in json.loads(body).get('Items', []) if k.get('AppName') == 'TorrentBot'),
                None,
            )
    if api_key:
        with open('/config/jellyfin.env', 'w') as f:
            f.write(f'JELLYFIN_API_KEY={api_key}\n')
        print('  Jellyfin API key written to /config/jellyfin.env.')
    else:
        print('  WARN: Could not create Jellyfin API key.')

    setup_jellyfin_hw_accel(token)
    setup_jellyfin_livetv(token)
    return api_key


def setup_jellyfin_livetv(token):
    """Register the AceStream M3U playlist as a Jellyfin Live TV tuner (idempotent).

    Live TV config docs: https://api.jellyfin.org/#tag/Configuration/operation/GetNamedConfiguration
    Tuner host docs: https://api.jellyfin.org/#tag/LiveTv/operation/AddTunerHost
    """
    print('==> Configuring Jellyfin Live TV (AceStream)...')
    # Jellyfin validates the playlist when the tuner is added, so it must exist first.
    if not os.path.exists(ACESTREAM_PLAYLIST):
        with open(ACESTREAM_PLAYLIST, 'w') as f:
            f.write('#EXTM3U\n')

    status, body = _jf('/System/Configuration/livetv', token=token)
    if status != 200:
        print(f'  WARN: Could not read Live TV config ({status}). Skipping.')
        return
    if any(h.get('Url') == ACESTREAM_PLAYLIST for h in json.loads(body).get('TunerHosts') or []):
        print('  AceStream tuner already registered.')
        return

    status, body = _jf('/LiveTv/TunerHosts', {
        'Type': 'm3u',
        'Url': ACESTREAM_PLAYLIST,
        'FriendlyName': 'AceStream',
        'AllowHWTranscoding': True,
    }, token=token)
    if status == 200:
        print('  AceStream tuner registered.')
    else:
        print(f'  WARN: Failed to register AceStream tuner ({status}): {body[:200]}')


# Codecs supported for VA-API decode on Intel JasperLake (iHD driver, Gen11 LP).
# Source: intel/media-driver ehlCodecInfo struct (JSL shares the EHL platform ID).
# hevc_10bit and vp9_10bit are separate Jellyfin codec identifiers for 10-bit decode.
# Excluded — not supported by iHD at any generation:
#   mpeg4  (MPEG-4 Part 2 / DivX / Xvid) — ffmpeg exits with code 234 if attempted
#   av1    (first supported on Tiger Lake Gen12)
_VAAPI_HW_DECODE_CODECS = ["h264", "hevc", "hevc_10bit", "vp8", "vp9", "vp9_10bit", "mpeg2video", "vc1"]


def setup_jellyfin_hw_accel(token):
    if not JELLYFIN_HW_ACCEL:
        return

    print(f'==> Configuring Jellyfin hardware transcoding ({JELLYFIN_HW_ACCEL})...')
    status, body = _jf('/System/Configuration/encoding', token=token)
    if status != 200:
        print(f'  WARN: Could not read encoding config ({status}). Skipping.')
        return

    # EnableHardwareEncoding is disabled because Jellyfin's software-decode +
    # hardware-encode path is broken on JasperLake iHD: the hwupload filter uses
    # derive_device=vaapi but the device is initialized as vaapi=va:..., causing
    # ffmpeg to exit with code 234 (AVERROR(EINVAL)) for any codec not in
    # HardwareDecodingCodecs (e.g. MPEG-4 AVI files). GPU is still used for decoding.
    desired = {
        'HardwareAccelerationType': JELLYFIN_HW_ACCEL,
        'VaapiDevice': '/dev/dri/renderD128',
        'EnableHardwareEncoding': False,
    }

    config = json.loads(body)
    already_set = (
        all(config.get(k) == v for k, v in desired.items())
        and set(config.get('HardwareDecodingCodecs') or []) == set(_VAAPI_HW_DECODE_CODECS)
    )
    if already_set:
        print('  Hardware transcoding already configured.')
        return

    config.update(desired)
    config['HardwareDecodingCodecs'] = _VAAPI_HW_DECODE_CODECS
    status, _ = _jf('/System/Configuration/encoding', config, token=token)
    if status == 204:
        print(f'  Hardware transcoding set to {JELLYFIN_HW_ACCEL}.')
    else:
        print(f'  WARN: Failed to set hardware transcoding ({status}).')


def setup_qbittorrent_prefs(api_key):
    """Apply speed limits, the seeding ratio limit and the Jellyfin refresh autorun.

    Speed limits: dl_limit / up_limit in bytes/s (0 = unlimited).
    Ratio limit: torrents stop seeding once uploaded >= QBIT_MAX_RATIO x downloaded
    (max_ratio_act 0 = Stop; "Pause" before qBittorrent 5).
    Autorun (Preferences > Run external program on torrent completion) calls the
    Jellyfin /Library/Refresh endpoint with the API key created during Jellyfin setup;
    it is skipped when no key is available.

    qBittorrent API docs:
    https://github.com/qbittorrent/qBittorrent/wiki/WebUI-API-(qBittorrent-4.1)#set-application-preferences
    Jellyfin Library/Refresh docs: https://api.jellyfin.org/#tag/Library/operation/RefreshLibrary
    """
    print('==> Configuring qBittorrent preferences...')

    cj = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    data = urllib.parse.urlencode({'username': QBIT_USERNAME, 'password': QBIT_PASSWORD}).encode()
    try:
        opener.open(f'{QBIT_URL}/api/v2/auth/login', data)
    except Exception as e:
        print(f'  WARN: qBittorrent auth failed: {e}')
        return

    prefs = {
        'dl_limit': QBIT_DOWNLOAD_LIMIT * 1024,
        'up_limit': QBIT_UPLOAD_LIMIT * 1024,
        'max_ratio_enabled': True,
        'max_ratio': QBIT_MAX_RATIO,
        'max_ratio_act': 0,
    }
    if api_key:
        prefs['autorun_enabled'] = True
        prefs['autorun_program'] = (
            f'curl -s -X POST "{JELLYFIN_URL}/Library/Refresh"'
            f' -H "Authorization: MediaBrowser Token=\\"{api_key}\\""'
        )
    else:
        print('  WARN: No Jellyfin API key available; skipping autorun setup.')
    try:
        opener.open(f'{QBIT_URL}/api/v2/app/setPreferences',
                    urllib.parse.urlencode({'json': json.dumps(prefs)}).encode())
        print(f'  Applied: download/upload limit {QBIT_DOWNLOAD_LIMIT}/{QBIT_UPLOAD_LIMIT} KiB/s'
              f' (0 = unlimited), stop seeding at ratio {QBIT_MAX_RATIO}'
              f'{", autorun" if api_key else ""}.')
    except Exception as e:
        print(f'  WARN: Could not set qBittorrent preferences: {e}')


if __name__ == '__main__':
    if os.path.exists(SENTINEL):
        print('Setup previously completed; verifying configuration and reapplying if needed.')

    setup_qbittorrent()
    api_key = setup_jellyfin()
    setup_qbittorrent_prefs(api_key)

    # Write the sentinel only after both steps succeed so a partial failure
    # causes a full retry on the next container start.
    open(SENTINEL, 'w').close()
    print(f'\nSetup complete!')
    print(f'  qBittorrent: {QBIT_URL}  ({QBIT_USERNAME} / {QBIT_PASSWORD})')
    print(f'  Jellyfin:    {JELLYFIN_URL}  ({JELLYFIN_USERNAME} / {JELLYFIN_PASSWORD})')
