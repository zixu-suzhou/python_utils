#!/usr/bin/python3
"""xcp — SCP wrapper with automatic password and jump-host handling."""

import os
import re
import shlex
import sys
import subprocess
from pathlib import Path
from typing import List, Set, Tuple

from xsh_config import load_config, resolve_server, ServerInfo
from xsh import _write_temp_password, _build_proxy_command, _check_sshpass, jump_as_server, run_ssh

# Flags that consume the next argument
_SCP_OPTION_FLAGS = {"-F", "-i", "-J", "-l", "-o", "-P", "-S"}

# Flags that already pin the transfer protocol, so the fallback must keep out.
_PROTOCOL_FLAGS = {"-O", "-s"}

# Servers whose sshd has no SFTP subsystem, learnt at the first failed transfer.
# QNX ADCUs are the usual case: sshd ships without sftp-server, while scp from
# OpenSSH 9 speaks SFTP by default and dies with an unhelpful "Connection
# closed".
_LEGACY_CACHE = Path.home() / ".config" / "xsh" / "scp_legacy_servers"

# Symptoms of that, as the client reports them. Matched case-insensitively
# against the failed attempt's stderr.
_NO_SFTP_SIGNS = (
    "connection closed",
    "subsystem request failed",
    "sftp-server",
    "protocol error",
)


def _load_legacy_servers() -> Set[str]:
    try:
        return {
            line.strip()
            for line in _LEGACY_CACHE.read_text().splitlines()
            if line.strip()
        }
    except OSError:
        return set()


def _remember_legacy_server(name: str) -> None:
    known = _load_legacy_servers()
    if name in known:
        return
    known.add(name)
    try:
        _LEGACY_CACHE.parent.mkdir(parents=True, exist_ok=True)
        _LEGACY_CACHE.write_text("\n".join(sorted(known)) + "\n")
    except OSError:
        # A cache that cannot be written only costs one extra attempt next time.
        pass


def _scp_supports_legacy_protocol() -> bool:
    """True when the local scp accepts -O (OpenSSH 8.6+)."""
    try:
        usage = subprocess.run(
            ["scp"], capture_output=True, text=True, timeout=10
        ).stderr
    except (OSError, subprocess.SubprocessError):
        return False
    match = re.search(r"usage: scp \[-([0-9A-Za-z]+)\]", usage)
    return bool(match) and "O" in match.group(1)


def _with_legacy_flag(cmd: List[str]) -> List[str]:
    """Insert -O right after the scp executable."""
    out = list(cmd)
    out.insert(out.index("scp") + 1, "-O")
    return out


def _run_scp(cmd: List[str], capture_stderr: bool) -> Tuple[int, str]:
    """Run one scp attempt.

    stderr is captured rather than inherited only while a retry is still
    possible, so a failure that is about to be retried does not print a
    misleading error first.
    """
    if not capture_stderr:
        return subprocess.run(cmd).returncode, ""
    result = subprocess.run(cmd, stderr=subprocess.PIPE, text=True)
    return result.returncode, result.stderr or ""


def _looks_like_missing_sftp(stderr_text: str) -> bool:
    lowered = stderr_text.lower()
    return any(sign in lowered for sign in _NO_SFTP_SIGNS)


def is_remote_token(token: str) -> bool:
    """Return True if token looks like server:/path (not a local path with colon)."""
    if ":" not in token:
        return False
    prefix = token.split(":")[0]
    return "/" not in prefix and not prefix.startswith(".")


def parse_xcp_args(
    argv: List[str],
) -> Tuple[List[str], List[str], List[Tuple[str, str, str]]]:
    """Parse xcp arguments.

    Returns (scp_flags, local_tokens, remote_tokens).
    remote_tokens is a list of (server_name, remote_path, original_token).
    """
    scp_flags = []
    local_tokens = []
    remote_tokens = []
    i = 0
    while i < len(argv):
        token = argv[i]
        if token.startswith("-"):
            scp_flags.append(token)
            if token in _SCP_OPTION_FLAGS and i + 1 < len(argv):
                i += 1
                scp_flags.append(argv[i])
        elif is_remote_token(token):
            server, _, path = token.partition(":")
            remote_tokens.append((server, path, token))
        else:
            local_tokens.append(token)
        i += 1

    return scp_flags, local_tokens, remote_tokens


def _extract_positional(argv: List[str]) -> List[str]:
    """Extract positional (non-flag) tokens from argv, preserving their original order."""
    positional = []
    i = 0
    while i < len(argv):
        token = argv[i]
        if token.startswith("-"):
            if token in _SCP_OPTION_FLAGS and i + 1 < len(argv):
                i += 1  # skip the option's value argument
        else:
            positional.append(token)
        i += 1
    return positional


def _exec_scp(server_map, scp_flags, argv):
    """Build and run the scp command with rewrites for known servers."""
    sys.exit(_run_scp_job(server_map, scp_flags, argv))


def _run_scp_job(server_map, scp_flags, argv) -> int:
    """Build and run one scp transfer for known servers; return its exit code."""
    # Pick any server for the connection params (upload or download, one jump config)
    server_name = next(iter(server_map))
    info = server_map[server_name]

    temp_files = []
    try:
        target_tmp = None
        jump_tmp = None

        if info.password:
            target_tmp = _write_temp_password(info.password)
            temp_files.append(target_tmp)

        if info.jump and info.jump.password:
            jump_tmp = _write_temp_password(info.jump.password)
            temp_files.append(jump_tmp)

        cmd = []
        if target_tmp:
            cmd += ["sshpass", "-f", target_tmp]
        cmd += ["scp"]

        cmd += [
            "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null",
        ]

        if info.jump:
            proxy = _build_proxy_command(info.jump, jump_tmp)
            cmd += ["-o", f"ProxyCommand={proxy}"]

        if info.port != 22:
            cmd += ["-P", str(info.port)]

        cmd += scp_flags

        # Rewrite remote tokens: server:/path → user@host:/path
        for token in argv:
            if is_remote_token(token):
                srv, _, path = token.partition(":")
                if srv in server_map:
                    s = server_map[srv]
                    cmd.append(f"{s.user}@{s.host}:{path}")
                else:
                    cmd.append(token)
            else:
                cmd.append(token)

        return _dispatch_scp(cmd, server_name, needs_password=bool(temp_files))
    finally:
        for f in temp_files:
            try:
                os.unlink(f)
            except OSError:
                pass


def _dispatch_scp(cmd: List[str], server_name: str, needs_password: bool) -> int:
    """Run scp, falling back to the legacy protocol for SFTP-less servers.

    The fallback is learnt, not configured: the first transfer to such a server
    pays one failed attempt, and every later one goes straight to -O.
    """
    if needs_password:
        _check_sshpass()

    pinned = any(flag in _PROTOCOL_FLAGS for flag in cmd)
    if not pinned and server_name in _load_legacy_servers():
        cmd = _with_legacy_flag(cmd)
        pinned = True

    retry_possible = not pinned and _scp_supports_legacy_protocol()
    code, stderr_text = _run_scp(cmd, capture_stderr=retry_possible)
    if code == 0 or not retry_possible:
        sys.stderr.write(stderr_text)
        return code

    if not _looks_like_missing_sftp(stderr_text):
        sys.stderr.write(stderr_text)
        return code

    sys.stderr.write(
        f"xcp: '{server_name}' appears to have no SFTP subsystem; "
        "retrying with the legacy scp protocol (-O)\n"
    )
    retry_code, _ = _run_scp(_with_legacy_flag(cmd), capture_stderr=False)
    if retry_code == 0:
        _remember_legacy_server(server_name)
    else:
        sys.stderr.write(stderr_text)
    return retry_code


def main():
    scp_flags, local_tokens, remote_tokens = parse_xcp_args(sys.argv[1:])

    if not remote_tokens:
        # No remote tokens → fall back to system scp
        os.execvp("scp", ["scp"] + sys.argv[1:])
        return

    cfg = load_config()
    server_map = {}
    for server_name, _, _ in remote_tokens:
        info = resolve_server(server_name, cfg)
        if info is None:
            # Any unknown server → full fallback
            os.execvp("scp", ["scp"] + sys.argv[1:])
            return
        server_map[server_name] = info

    # Preserve original positional argument order so that downloads (remote first,
    # local last) are not silently reversed into uploads.
    positional_argv = _extract_positional(sys.argv[1:])
    nested = [name for name, info in server_map.items() if info.nested]
    if nested:
        if len(remote_tokens) != 1:
            print("xcp: a nested server must be the only remote side of a transfer",
                  file=sys.stderr)
            sys.exit(1)
        sys.exit(_run_nested_scp(nested[0], server_map[nested[0]], scp_flags, positional_argv))
    _exec_scp(server_map, scp_flags, positional_argv)


# scp flags without values that also make sense for the inner hop on the jump host.
_INNER_SCP_FLAGS = {"-r", "-p", "-q"}


def _run_nested_scp(name: str, info: ServerInfo, scp_flags: List[str], argv: List[str]) -> int:
    """Copy via a staging dir on the jump host, whose own ssh setup reaches the target.

    The inner hop always uses the legacy scp protocol: nested targets so far are
    QNX boards without an SFTP subsystem.
    """
    jump = jump_as_server(info)
    jump_key = f"{name}-jump"
    stage = run_ssh(jump, [], ["mktemp -d /tmp/xcp_nested.XXXXXX"],
                    capture_output=True, text=True).stdout.strip()
    if not stage.startswith("/tmp/xcp_nested."):
        print(f"xcp: cannot create a staging dir on the jump host of '{name}'", file=sys.stderr)
        return 1

    inner_scp = shlex.join(
        ["scp", "-O"] + [f for f in scp_flags if f in _INNER_SCP_FLAGS]
        + (["-P", str(info.port)] if info.port != 22 else []))
    stage_glob = shlex.quote(stage) + "/*"
    remote_idx = next(i for i, t in enumerate(argv) if is_remote_token(t))
    remote_path = argv[remote_idx].partition(":")[2]
    target = shlex.quote(f"{info.user}@{info.host}:{remote_path}")
    try:
        if remote_idx == len(argv) - 1:  # upload
            code = _run_scp_job({jump_key: jump}, scp_flags, argv[:-1] + [f"{jump_key}:{stage}/"])
            if code == 0:
                code = run_ssh(jump, [], [f"{inner_scp} {stage_glob} {target}"]).returncode
        else:  # download
            code = run_ssh(jump, [], [f"{inner_scp} {target} {shlex.quote(stage)}/"]).returncode
            if code == 0:
                code = _run_scp_job({jump_key: jump}, scp_flags, [f"{jump_key}:{stage}/*", argv[-1]])
        return code
    finally:
        run_ssh(jump, [], [f"rm -rf {shlex.quote(stage)}"])


if __name__ == "__main__":
    main()
