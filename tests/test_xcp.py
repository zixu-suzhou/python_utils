# tests/test_xcp.py
import pytest
from unittest.mock import patch, MagicMock
from xcp import (
    is_remote_token,
    parse_xcp_args,
    _exec_scp,
    _extract_positional,
    _dispatch_scp,
    _looks_like_missing_sftp,
    _with_legacy_flag,
)
from xsh_config import ServerInfo, JumpInfo


# --- is_remote_token ---

def test_server_colon_path_is_remote():
    assert is_remote_token("bench01:/tmp/foo") is True

def test_server_colon_empty_path_is_remote():
    assert is_remote_token("bench01:") is True

def test_dotslash_prefix_is_local():
    assert is_remote_token("./log:data") is False

def test_absolute_path_is_local():
    assert is_remote_token("/tmp/file:backup") is False

def test_plain_local_file_is_local():
    assert is_remote_token("myfile.txt") is False

def test_relative_subdir_colon_is_local():
    assert is_remote_token("subdir/file:foo") is False


# --- parse_xcp_args ---

def test_parse_upload():
    flags, local, remotes = parse_xcp_args(["file.txt", "bench01:/tmp/"])
    assert flags == []
    assert local == ["file.txt"]
    assert remotes == [("bench01", "/tmp/", "bench01:/tmp/")]

def test_parse_recursive_flag():
    flags, local, remotes = parse_xcp_args(["-r", "dir/", "zeekr:/dest/"])
    assert "-r" in flags
    assert local == ["dir/"]

def test_parse_download():
    flags, local, remotes = parse_xcp_args(["zeekr:/data/file.txt", "./"])
    assert remotes == [("zeekr", "/data/file.txt", "zeekr:/data/file.txt")]
    assert local == ["./"]

def test_parse_no_remote_gives_empty_remotes():
    flags, local, remotes = parse_xcp_args(["file1.txt", "file2.txt"])
    assert remotes == []
    assert local == ["file1.txt", "file2.txt"]


# --- _exec_scp command building ---

def _direct_server(password=None):
    return ServerInfo(host="10.0.0.1", user="root", password=password, port=22)


def _jump_server(target_pw=None, jump_pw=None):
    jump = JumpInfo(host="10.0.0.2", user="jumper", password=jump_pw)
    return ServerInfo(host="10.0.0.1", user="root", password=target_pw, jump=jump)


def test_exec_scp_no_password_builds_plain_scp():
    server_map = {"bench01": _direct_server()}
    with patch("xcp._dispatch_scp", return_value=0) as mock_dispatch, patch("sys.exit"):
        _exec_scp(server_map, [], ["file.txt", "bench01:/tmp/"])
        cmd = mock_dispatch.call_args[0][0]
        assert cmd[0] == "scp"
        assert "root@10.0.0.1:/tmp/" in cmd
        assert mock_dispatch.call_args.kwargs["needs_password"] is False


def test_exec_scp_with_password_uses_sshpass():
    server_map = {"zeekr": _direct_server(password="secret")}
    with patch("xcp._dispatch_scp", return_value=0) as mock_dispatch, patch("sys.exit"):
        _exec_scp(server_map, ["-r"], ["dir/", "zeekr:/dest/"])
        cmd = mock_dispatch.call_args[0][0]
        assert cmd[0] == "sshpass"
        assert "scp" in cmd
        assert "root@10.0.0.1:/dest/" in cmd
        assert "-r" in cmd


def test_exec_scp_jump_both_passwords():
    server_map = {"zeekr": _jump_server(target_pw="tp", jump_pw="jp")}
    with patch("xcp._dispatch_scp", return_value=0) as mock_dispatch, patch("sys.exit"):
        _exec_scp(server_map, [], ["file.txt", "zeekr:/tmp/"])
        cmd = mock_dispatch.call_args[0][0]
        proxy_val = cmd[cmd.index("-o") + 1]
        assert "sshpass" in proxy_val
        assert "sshpass" in cmd[0]


# --- _extract_positional ---

def test_extract_positional_preserves_order_download():
    # remote token comes first, local last — order must be preserved
    result = _extract_positional(["zeekr:/data/file.txt", "./"])
    assert result == ["zeekr:/data/file.txt", "./"]

def test_extract_positional_preserves_order_upload():
    result = _extract_positional(["file.txt", "bench01:/tmp/"])
    assert result == ["file.txt", "bench01:/tmp/"]

def test_extract_positional_skips_flags_and_their_values():
    # -P consumes its value; -r is a boolean flag
    result = _extract_positional(["-r", "-P", "2222", "zeekr:/src/", "./dst/"])
    assert result == ["zeekr:/src/", "./dst/"]

def test_extract_positional_flag_only():
    result = _extract_positional(["-r", "-v"])
    assert result == []

def test_extract_positional_flag_between_positionals():
    # Flags interspersed between positional args must not affect positional order
    result = _extract_positional(["file.txt", "-P", "2222", "bench01:/tmp/"])
    assert result == ["file.txt", "bench01:/tmp/"]


# --- download ordering in _exec_scp ---

def test_exec_scp_download_order_preserved():
    """Remote token first → stays first in scp cmd (download, not upload)."""
    server_map = {"zeekr": _direct_server()}
    with patch("xcp._dispatch_scp", return_value=0) as mock_dispatch, patch("sys.exit"):
        _exec_scp(server_map, [], ["zeekr:/data/file.txt", "./"])
        cmd = mock_dispatch.call_args[0][0]
        remote_idx = cmd.index("root@10.0.0.1:/data/file.txt")
        local_idx = cmd.index("./")
        assert remote_idx < local_idx, "remote source must precede local dest for a download"


def test_exec_scp_recursive_download():
    """xcp -r zeekr:/data/dir ./ — recursive flag forwarded and order correct."""
    server_map = {"zeekr": _direct_server(password="pw")}
    with patch("xcp._dispatch_scp", return_value=0) as mock_dispatch, patch("sys.exit"):
        _exec_scp(server_map, ["-r"], ["zeekr:/data/dir", "./"])
        cmd = mock_dispatch.call_args[0][0]
        assert "-r" in cmd
        remote_idx = cmd.index("root@10.0.0.1:/data/dir")
        local_idx = cmd.index("./")
        assert remote_idx < local_idx, "remote source must precede local dest for a recursive download"


# --- legacy-protocol fallback for servers without an SFTP subsystem ---

def test_missing_sftp_signature_recognised():
    assert _looks_like_missing_sftp("scp: Connection closed") is True
    assert _looks_like_missing_sftp("subsystem request failed on channel 0") is True
    assert _looks_like_missing_sftp("scp: /tmp/x: Permission denied") is False


def test_with_legacy_flag_follows_the_executable():
    assert _with_legacy_flag(["sshpass", "-f", "/tmp/p", "scp", "-r", "a", "b"]) == [
        "sshpass", "-f", "/tmp/p", "scp", "-O", "-r", "a", "b",
    ]


def test_dispatch_retries_with_legacy_protocol_and_remembers_the_server():
    attempts = []

    def fake_run(cmd, capture_stderr):
        attempts.append(list(cmd))
        if "-O" in cmd:
            return 0, ""
        return 1, "scp: Connection closed\n"

    with patch("xcp._run_scp", side_effect=fake_run), \
         patch("xcp._scp_supports_legacy_protocol", return_value=True), \
         patch("xcp._load_legacy_servers", return_value=set()), \
         patch("xcp._remember_legacy_server") as mock_remember:
        code = _dispatch_scp(["scp", "f", "orinY:/tmp/"], "orinY", needs_password=False)

    assert code == 0
    assert len(attempts) == 2
    assert "-O" not in attempts[0] and "-O" in attempts[1]
    mock_remember.assert_called_once_with("orinY")


def test_dispatch_uses_legacy_protocol_immediately_for_a_known_server():
    attempts = []

    def fake_run(cmd, capture_stderr):
        attempts.append(list(cmd))
        return 0, ""

    with patch("xcp._run_scp", side_effect=fake_run), \
         patch("xcp._load_legacy_servers", return_value={"orinY"}), \
         patch("xcp._scp_supports_legacy_protocol") as mock_probe:
        code = _dispatch_scp(["scp", "f", "orinY:/tmp/"], "orinY", needs_password=False)

    assert code == 0
    assert len(attempts) == 1 and "-O" in attempts[0]
    # A known server must not pay for the capability probe either.
    mock_probe.assert_not_called()


def test_dispatch_does_not_retry_an_unrelated_failure():
    attempts = []

    def fake_run(cmd, capture_stderr):
        attempts.append(list(cmd))
        return 1, "scp: /tmp/x: Permission denied\n"

    with patch("xcp._run_scp", side_effect=fake_run), \
         patch("xcp._scp_supports_legacy_protocol", return_value=True), \
         patch("xcp._load_legacy_servers", return_value=set()), \
         patch("xcp._remember_legacy_server") as mock_remember:
        code = _dispatch_scp(["scp", "f", "bench01:/tmp/"], "bench01", needs_password=False)

    assert code == 1
    assert len(attempts) == 1
    mock_remember.assert_not_called()


def test_dispatch_respects_an_explicit_protocol_flag():
    attempts = []

    def fake_run(cmd, capture_stderr):
        attempts.append(list(cmd))
        return 1, "scp: Connection closed\n"

    with patch("xcp._run_scp", side_effect=fake_run), \
         patch("xcp._load_legacy_servers", return_value=set()), \
         patch("xcp._scp_supports_legacy_protocol") as mock_probe:
        # -s pins the SFTP protocol; the fallback must not override the caller.
        code = _dispatch_scp(["scp", "-s", "f", "bench01:/tmp/"], "bench01", needs_password=False)

    assert code == 1
    assert len(attempts) == 1
    mock_probe.assert_not_called()


def test_dispatch_does_not_retry_when_the_local_scp_has_no_legacy_flag():
    attempts = []

    def fake_run(cmd, capture_stderr):
        attempts.append(list(cmd))
        assert capture_stderr is False, "stderr must pass through when no retry is possible"
        return 1, ""

    with patch("xcp._run_scp", side_effect=fake_run), \
         patch("xcp._scp_supports_legacy_protocol", return_value=False), \
         patch("xcp._load_legacy_servers", return_value=set()):
        code = _dispatch_scp(["scp", "f", "bench01:/tmp/"], "bench01", needs_password=False)

    assert code == 1
    assert len(attempts) == 1
