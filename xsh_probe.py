"""Read-only checks for SSH aliases in the xsh inventory."""

import argparse
import os
import re
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from enum import IntEnum
from functools import partial
from ipaddress import IPv4Address
from pathlib import Path

from xsh import _build_proxy_command, _write_temp_password
from xsh_config import load_config, resolve_server


DEFAULT_KB = Path('/home/hdz2szh/workspace/knowledge_base/environment/xsh-remote-hosts.md')
SSH_FLAGS = ('-F', '/dev/null', '-o', 'BatchMode=no', '-o', 'ConnectTimeout=5',
             '-o', 'NumberOfPasswordPrompts=1')


class Code(IntEnum):
    OK = 0
    UNKNOWN_ALIAS = 2
    CONFIG_DRIFT = 10
    AUTH_FAIL = 11
    PORT_CLOSED = 12
    TIMEOUT = 13
    JUMP_DOWN = 14
    NET_DOWN = 15


@dataclass
class Report:
    alias: str
    code: Code
    reason: str
    details: list[str]

    def show(self):
        for detail in self.details:
            print(f'  {detail}')
        print(f'VERDICT {self.alias} {self.code.name} {self.reason}')


@contextmanager
def _without_proxies():
    # Socket calls have no env argument. Strip once around the entire worker pool.
    proxies = {k: v for k, v in os.environ.items() if k.lower().endswith('_proxy')}
    try:
        for key in proxies:
            del os.environ[key]
        yield {**os.environ, 'LC_ALL': 'C'}
    finally:
        os.environ.update(proxies)


def _ipv4(value):
    try:
        return IPv4Address(value)
    except ValueError:
        return None


def _read_kb(path):
    try:
        lines = path.read_text(encoding='utf-8').splitlines()
    except (OSError, UnicodeError):
        return None
    rows = {}
    for line in lines:
        cells = line.strip().strip('|').split('|')
        if len(cells) < 2 or not cells[0].strip().startswith('`'):
            continue
        candidates = re.findall(r'(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])', cells[1])
        addresses = {ip for value in candidates if (ip := _ipv4(value)) is not None}
        for alias in re.findall(r'`([^`]+)`', cells[0]):
            rows.setdefault(alias, set()).update(addresses)
    return rows


def _reachability(label, host, port, env, details):
    try:
        ping = subprocess.run(['ping', '-c2', '-W1', '--', host], env=env,
                              capture_output=True, timeout=5).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        ping = False
    try:
        with socket.create_connection((host, port), timeout=2):
            tcp = Code.OK
    except ConnectionRefusedError:
        tcp = Code.PORT_CLOSED
    except TimeoutError:
        tcp = Code.TIMEOUT
    except OSError:
        tcp = Code.NET_DOWN
    details.append(f"{label} {host}:{port}: ping {'ok' if ping else 'fail'}, TCP {tcp.name}")
    return tcp


def _password_file(password, stack):
    if password:
        path = _write_temp_password(password)
        stack.callback(os.unlink, path)
        return path
    return None


def _ssh(info, env, tcp):
    with ExitStack() as stack:
        target = _password_file(info.password, stack)
        cmd = ['sshpass', '-f', target] if target else []
        cmd += ['ssh', *SSH_FLAGS, '-o', 'StrictHostKeyChecking=no',
                '-o', 'UserKnownHostsFile=/dev/null']
        if info.jump:
            jump = _password_file(info.jump.password, stack)
            proxy = _build_proxy_command(info.jump, jump, SSH_FLAGS)
            cmd += ['-o', f'ProxyCommand={proxy}']
        cmd += ['-p', str(info.port), '--', f'{info.user}@{info.host}', 'true']
        try:
            ssh = subprocess.run(cmd, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                                 text=True, errors='replace', start_new_session=True, timeout=15)
        except subprocess.TimeoutExpired:
            return Code.TIMEOUT, 'SSH exceeded 15 seconds'
        except OSError:
            return Code.NET_DOWN, 'could not start local SSH client'
    if ssh.returncode == 0:
        return Code.OK, 'SSH true succeeded'
    error = ssh.stderr.lower()
    if ssh.returncode == 5 or 'permission denied' in error:
        return Code.AUTH_FAIL, 'SSH authentication failed'
    if 'connection refused' in error:
        return Code.PORT_CLOSED, 'SSH connection refused'
    if 'timed out' in error or 'banner' in error:
        return Code.TIMEOUT, 'SSH connection or banner timed out'
    if not info.jump and tcp in (Code.PORT_CLOSED, Code.TIMEOUT):
        return tcp, 'direct TCP and SSH checks failed'
    return Code.NET_DOWN, 'could not establish SSH connection'


def _probe(alias, cfg, kb, env):
    details = []
    info = resolve_server(alias, cfg)
    if info is None:
        return Report(alias, Code.UNKNOWN_ALIAS, 'not in xsh config', details)
    tcp = _reachability('direct', info.host, info.port, env, details)
    if info.jump and _reachability('jump', info.jump.host, info.jump.port, env, details) != Code.OK:
        code, reason = Code.JUMP_DOWN, 'jump TCP check failed; SSH skipped'
    else:
        code, reason = _ssh(info, env, tcp)
        details.append(f'SSH: {reason}')

    if kb is None:
        details.append('KB: unavailable')
    elif alias not in kb:
        details.append('KB: no entry')
    elif (ip := _ipv4(info.host)) is None:
        details.append('KB: configured host is not an IPv4 address')
    elif ip not in kb[alias]:
        note = f'{ip} not in KB target cell'
        details.append(f'KB: CONFIG_DRIFT: {note}')
        if code == Code.OK:
            code, reason = Code.CONFIG_DRIFT, note
    else:
        details.append('KB: target matches')
    return Report(alias, code, reason, details)


def main(argv=None):
    parser = argparse.ArgumentParser(prog='xsh probe', description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--all', action='store_true', help='check every configured alias')
    group.add_argument('alias', nargs='?')
    parser.add_argument('--kb', type=Path, default=DEFAULT_KB, help='host inventory Markdown page')
    args = parser.parse_args(argv)
    cfg = load_config()
    # YAML loads numeric aliases such as `65` as int; xsh argv is always str.
    for section in ('servers', 'jumphosts'):
        cfg[section] = {str(k): v for k, v in (cfg.get(section) or {}).items()}
    kb = _read_kb(args.kb)
    with _without_proxies() as env:
        probe = partial(_probe, cfg=cfg, kb=kb, env=env)
        if not args.all:
            report = probe(args.alias)
            report.show()
            return int(report.code)
        aliases = sorted({*cfg['servers'], *cfg['jumphosts']})
        status = 0
        with ThreadPoolExecutor(max_workers=8) as pool:
            for report in pool.map(probe, aliases):
                report.show()
                status = max(status, report.code)
        return int(status)
