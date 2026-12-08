import os
import shlex
import stat
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import xsh
import xsh_probe as probe


TARGET = '192.0.2.20'
JUMP = '192.0.2.10'
TARGET_PW = 'private target value'
JUMP_PW = 'private jump value'


@pytest.fixture
def inventory(monkeypatch, tmp_path):
    cfg = {'servers': {'app': {'host': TARGET, 'port': 2202, 'user': 'app', 'password': TARGET_PW}},
           'jumphosts': {'gate': {'host': JUMP, 'port': 2222, 'user': 'gate', 'password': JUMP_PW}}}
    monkeypatch.setattr(probe, 'load_config', lambda: cfg)
    kb = tmp_path / 'kb.md'
    kb.write_text(f'| `app` | {TARGET} |\n')
    return cfg, kb


@pytest.fixture
def network(monkeypatch):
    run = MagicMock()
    connect = MagicMock()
    monkeypatch.setattr(probe.subprocess, 'run', run)
    monkeypatch.setattr(probe.socket, 'create_connection', connect)
    return run, connect


def reply(rc, error=''):
    return subprocess.CompletedProcess([], rc, '', error)


def test_probe_ok_through_jump(monkeypatch, inventory, network, capsys):
    cfg, kb = inventory
    cfg['servers']['app']['jump'] = 'gate'
    run, connect = network
    files = []
    monkeypatch.setenv('https_proxy', 'example')
    monkeypatch.setenv('NO_PROXY', 'example')
    monkeypatch.setenv('CuStOm_PrOxY', 'example')

    def tcp(address, timeout):
        assert timeout == 2
        assert not any(k.lower().endswith('_proxy') for k in os.environ)
        if address == (TARGET, 2202):
            raise OSError('no direct route')
        assert address == (JUMP, 2222)
        return MagicMock()

    def execute(cmd, **kwargs):
        assert not any(k.lower().endswith('_proxy') for k in kwargs['env'])
        if cmd[0] == 'ping':
            assert cmd[1:3] == ['-c2', '-W1']
            return reply(1)
        assert kwargs['timeout'] == 15
        assert cmd[-2:] == [f'app@{TARGET}', 'true']
        proxy = shlex.split(next(s for s in cmd if s.startswith('ProxyCommand=')).split('=', 1)[1])
        assert proxy[-1] == f'gate@{JUMP}'
        assert proxy[proxy.index('-W') + 1] == '%h:%p'
        for args, pw, port in ((cmd, TARGET_PW, 2202), (proxy, JUMP_PW, 2222)):
            assert args[:2] == ['sshpass', '-f']
            assert args[args.index('-p') + 1] == str(port)
            for option in ('BatchMode=no', 'ConnectTimeout=5', 'StrictHostKeyChecking=no',
                           'UserKnownHostsFile=/dev/null', 'NumberOfPasswordPrompts=1'):
                assert option in args
            path = Path(args[2])
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            assert path.read_text() == pw
            files.append(path)
        assert all(pw not in str(cmd) for pw in (TARGET_PW, JUMP_PW))
        return reply(0)

    connect.side_effect = tcp
    run.side_effect = execute
    monkeypatch.setattr('sys.argv', ['xsh', 'probe', '--kb', str(kb), 'app'])
    with pytest.raises(SystemExit) as exit_info:
        xsh.main()
    assert exit_info.value.code == 0
    out, err = capsys.readouterr()
    assert out.splitlines()[-1].startswith('VERDICT app OK ')
    assert 'ping fail' in out and 'KB: target matches' in out
    assert all(pw not in out + err for pw in (TARGET_PW, JUMP_PW))
    assert len(files) == 2 and not any(path.exists() for path in files)
    assert connect.call_count == 2 and run.call_count == 3
    assert os.environ['https_proxy'] == os.environ['NO_PROXY'] == os.environ['CuStOm_PrOxY'] == 'example'


@pytest.mark.parametrize('rc,error,expected', [
    (5, '', probe.Code.AUTH_FAIL), (255, 'Permission denied', probe.Code.AUTH_FAIL),
    (255, 'Connection refused', probe.Code.PORT_CLOSED), (255, 'banner exchange', probe.Code.TIMEOUT),
    (255, 'Connection timed out', probe.Code.TIMEOUT), (255, 'No route to host', probe.Code.NET_DOWN),
    (0, '', probe.Code.CONFIG_DRIFT),
])
def test_direct_verdict_and_drift(inventory, network, capsys, rc, error, expected):
    _, kb = inventory
    # An address elsewhere in the row cannot establish a match.
    kb.write_text(f'| `app2` / `app` | {JUMP} | see {TARGET} |\n')
    run, connect = network
    if expected == probe.Code.NET_DOWN:
        connect.side_effect = OSError('network unreachable')
    run.side_effect = [reply(1), reply(rc, f'{error}: {TARGET_PW}')]
    assert probe.main(['--kb', str(kb), 'app']) == expected
    out, err = capsys.readouterr()
    assert f'VERDICT app {expected.name} ' in out.splitlines()[-1]
    assert 'KB: CONFIG_DRIFT' in out
    assert TARGET_PW not in out + err
    ssh = run.call_args.args[0]
    assert ssh[-1] == 'true' and not any(s.startswith('ProxyCommand=') for s in ssh)
    assert not Path(ssh[2]).exists()


def test_ssh_timeout_cleans_password(inventory, network, capsys):
    _, kb = inventory
    run, _ = network
    run.side_effect = [reply(0), subprocess.TimeoutExpired('ssh', 15)]
    assert probe.main(['app', '--kb', str(kb)]) == 13
    assert 'VERDICT app TIMEOUT ' in capsys.readouterr().out
    assert not Path(run.call_args.args[0][2]).exists()


def test_jump_down_skips_auth(inventory, network, capsys):
    cfg, kb = inventory
    cfg['servers']['app']['jump'] = 'gate'
    run, connect = network
    run.return_value = reply(0)
    connect.side_effect = [MagicMock(), ConnectionRefusedError()]
    assert probe.main(['app', '--kb', str(kb)]) == 14
    assert 'VERDICT app JUMP_DOWN ' in capsys.readouterr().out
    assert [call.args[0][0] for call in run.call_args_list] == ['ping', 'ping']


def test_all_reports_each_alias_and_worst_code(inventory, network, capsys):
    _, kb = inventory
    run, _ = network
    run.side_effect = lambda cmd, **kw: reply(5 if f'gate@{JUMP}' in cmd else 0)
    assert probe.main(['--all', '--kb', str(kb)]) == 11
    out = capsys.readouterr().out
    assert 'KB: no entry' in out
    assert [line.split()[:3] for line in out.splitlines() if line.startswith('VERDICT ')] == [
        ['VERDICT', 'app', 'OK'], ['VERDICT', 'gate', 'AUTH_FAIL']]


def test_unknown_alias_never_connects(inventory, network, capsys):
    _, kb = inventory
    run, connect = network
    assert probe.main(['--kb', str(kb), 'missing']) == 2
    assert 'VERDICT missing UNKNOWN_ALIAS ' in capsys.readouterr().out
    run.assert_not_called()
    connect.assert_not_called()
