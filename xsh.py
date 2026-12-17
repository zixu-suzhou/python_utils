#!/usr/bin/python3
"""xsh — SSH wrapper with automatic password and jump-host handling."""

import os
import shlex
import sys
import shutil
import tempfile
import subprocess
from typing import List, Optional, Tuple

from xsh_config import load_config, resolve_server, ServerInfo, JumpInfo

# Flags that consume the next argument (not a server name)
_SSH_OPTION_FLAGS = {
    "-b", "-c", "-D", "-E", "-e", "-F", "-I", "-i", "-J",
    "-L", "-l", "-m", "-o", "-p", "-Q", "-R", "-S", "-W", "-w",
}


def parse_xsh_args(argv: List[str]) -> Tuple[List[str], str, List[str], Optional[str]]:
    """Parse xsh arguments.

    Returns (ssh_flags, server_name, remote_cmd, bg_log).
    Exits if no server name is provided.
    """
    ssh_flags = []
    bg_log: Optional[str] = None
    i = 0
    while i < len(argv):
        token = argv[i]
        if token == "--bg":
            if i + 1 >= len(argv):
                print("xsh: --bg requires a remote log path", file=sys.stderr)
                sys.exit(1)
            bg_log = argv[i + 1]
            i += 2
            continue
        if token.startswith("--bg="):
            bg_log = token.split("=", 1)[1]
            if not bg_log:
                print("xsh: --bg requires a remote log path", file=sys.stderr)
                sys.exit(1)
            i += 1
            continue
        if token.startswith("-"):
            ssh_flags.append(token)
            if token in _SSH_OPTION_FLAGS and i + 1 < len(argv):
                i += 1
                ssh_flags.append(argv[i])
        else:
            server_name = token
            remote_cmd = argv[i + 1:]
            return ssh_flags, server_name, remote_cmd, bg_log
        i += 1

    print("xsh: no server name provided\nUsage: xsh [--bg <remote_log>] [ssh-flags] <server> [command]",
          file=sys.stderr)
    sys.exit(1)


def _wrap_bg_command(remote_cmd: List[str], bg_log: str) -> List[str]:
    """Detach a remote command with closed stdio so ssh returns immediately with its PID."""
    raw = " ".join(remote_cmd)
    q_cmd = shlex.quote(raw)
    q_log = shlex.quote(bg_log)
    wrapped = (
        f"if command -v setsid >/dev/null 2>&1; then "
        f"setsid sh -c {q_cmd} </dev/null >{q_log} 2>&1 & "
        f"else nohup sh -c {q_cmd} </dev/null >{q_log} 2>&1 & fi; echo $!"
    )
    return [wrapped]


def main():
    if sys.argv[1:2] == ["probe"]:
        from xsh_probe import main as probe_main
        sys.exit(probe_main(sys.argv[2:]))

    ssh_flags, server_name, remote_cmd, bg_log = parse_xsh_args(sys.argv[1:])
    if bg_log is not None:
        if not remote_cmd:
            print("xsh: --bg requires a remote command", file=sys.stderr)
            sys.exit(1)
        if "-n" not in ssh_flags:
            ssh_flags = ["-n"] + ssh_flags
        remote_cmd = _wrap_bg_command(remote_cmd, bg_log)

    cfg = load_config()
    info = resolve_server(server_name, cfg)

    if info is None:
        os.execvp("ssh", ["ssh"] + ssh_flags + [server_name] + remote_cmd)
        return  # unreachable

    if info.nested:
        if bg_log is not None:
            print("xsh: --bg is not supported for nested servers", file=sys.stderr)
            sys.exit(1)
        info, ssh_flags, remote_cmd = nested_hop(info, ssh_flags, remote_cmd)

    _exec_ssh(info, ssh_flags, remote_cmd)


def jump_as_server(info: ServerInfo) -> ServerInfo:
    jump = info.jump
    assert jump is not None
    return ServerInfo(host=jump.host, user=jump.user, password=jump.password, port=jump.port)


def inner_ssh_prefix(info: ServerInfo, tty: bool = False) -> List[str]:
    """ssh argv run on the jump host to reach a nested target with the jump's own ssh config."""
    cmd = ["ssh"] + (["-t"] if tty else [])
    if info.port != 22:
        cmd += ["-p", str(info.port)]
    return cmd + [f"{info.user}@{info.host}"]


def nested_hop(info: ServerInfo, ssh_flags: List[str],
               remote_cmd: List[str]) -> Tuple[ServerInfo, List[str], List[str]]:
    """Rewrite a nested target into an ssh call to its jump host that runs ssh there."""
    interactive = not remote_cmd
    inner = shlex.join(inner_ssh_prefix(info, tty=interactive))
    if remote_cmd:
        inner += " " + shlex.quote(" ".join(remote_cmd))
    flags = (["-t"] + ssh_flags) if interactive else ssh_flags
    return jump_as_server(info), flags, [inner]


def _write_temp_password(password: str) -> str:
    fd, path = tempfile.mkstemp(prefix="xsh_")
    try:
        with os.fdopen(fd, "w") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(password)
    except BaseException:
        os.unlink(path)
        raise
    return path


def _build_proxy_command(jump: JumpInfo, jump_tmp: Optional[str], extra_flags=()) -> str:
    inner = []
    if jump_tmp:
        inner += ["sshpass", "-f", jump_tmp]
    inner += [
        "ssh", "-W", "%h:%p",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
    ]
    inner.extend(extra_flags)
    if jump.port != 22:
        inner += ["-p", str(jump.port)]
    inner.append(f"{jump.user}@{jump.host}")
    return shlex.join(inner)


def run_ssh(info: ServerInfo, ssh_flags: List[str], remote_cmd: List[str],
            **run_kwargs) -> subprocess.CompletedProcess:
    """Run ssh to info and return the finished process (used by xcp's nested transfers)."""
    temp_files: List[str] = []
    try:
        cmd = _build_ssh_cmd(info, ssh_flags, remote_cmd, temp_files)
        if temp_files:
            _check_sshpass()
        return subprocess.run(cmd, **run_kwargs)
    finally:
        _remove_files(temp_files)


def _exec_ssh(info: ServerInfo, ssh_flags: List[str], remote_cmd: List[str]):
    temp_files: List[str] = []
    try:
        cmd = _build_ssh_cmd(info, ssh_flags, remote_cmd, temp_files)

        if not temp_files:
            os.execvp(cmd[0], cmd)
            return  # unreachable

        _check_sshpass()
        result = subprocess.run(cmd)
        sys.exit(result.returncode)
    finally:
        _remove_files(temp_files)


def _remove_files(paths: List[str]) -> None:
    for f in paths:
        try:
            os.unlink(f)
        except OSError:
            pass


def _build_ssh_cmd(info: ServerInfo, ssh_flags: List[str], remote_cmd: List[str],
                   temp_files: List[str]) -> List[str]:
    """Build the ssh argv; password files are appended to temp_files for the caller to remove."""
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
    cmd += ["ssh"]

    cmd += [
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
    ]

    if info.jump:
        proxy = _build_proxy_command(info.jump, jump_tmp)
        cmd += ["-o", f"ProxyCommand={proxy}"]

    if info.port != 22:
        cmd += ["-p", str(info.port)]

    cmd += ssh_flags
    cmd.append(f"{info.user}@{info.host}")
    cmd += remote_cmd
    return cmd


def _check_sshpass():
    if not shutil.which("sshpass"):
        print("xsh: sshpass not found. Install with: sudo apt install sshpass",
              file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
