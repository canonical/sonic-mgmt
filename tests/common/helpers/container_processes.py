"""Read and control the programs of a SONiC container.

Kept free of Ansible imports so unit tests can load it directly.
"""
import re
from dataclasses import dataclass, field
from typing import List, Optional

CONTROL_ACTIONS = ("start", "stop", "restart")
SUPERVISORD_STATES = ("RUNNING", "EXITED", "STOPPED", "FATAL", "BACKOFF", "STARTING", "STOPPING", "UNKNOWN")
# supervisorctl status exits 3 when a program is not running
STATUS_RCS = (0, 3)
# Checked with fullmatch: "$" would also accept a trailing newline
_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:@-]*")
_SIGNAL_RE = re.compile(r"(SIG)?[A-Z][A-Z0-9]*")


def build_status_command(container):
    """Return the shell command that lists the programs of ``container`` and their states."""
    return "docker exec {} supervisorctl status".format(container)


def build_control_command(container, action, names):
    """Return the shell command that runs ``action`` on ``names``.

    Names may carry a supervisord group prefix ('group:program').
    """
    if action not in CONTROL_ACTIONS:
        raise ValueError("unsupported action '{}'".format(action))
    return _backend_command(container, action, names)


def build_signal_command(container, signal, names):
    """Return the shell command that sends ``signal`` ('SIGHUP' or 'HUP') to ``names``."""
    if not _SIGNAL_RE.fullmatch(signal):
        raise ValueError("unsupported signal '{}'".format(signal))
    return _backend_command(container, "signal " + signal, names)


def _backend_command(container, action, names):
    if not names:
        raise ValueError("no process names given")
    for name in names:
        if not _NAME_RE.fullmatch(name):
            raise ValueError("unsupported process name '{}'".format(name))
    return "docker exec {} supervisorctl {} {}".format(container, action, " ".join(names))


@dataclass
class ProcessInfo:
    name: str
    group: Optional[str]
    state: str
    pid: int = -1

    @property
    def full_name(self):
        return "{}:{}".format(self.group, self.name) if self.group else self.name


@dataclass
class ContainerProcesses:
    container: str
    running: bool = False
    processes: List[ProcessInfo] = field(default_factory=list)
    error: Optional[str] = None

    def get(self, name, bare=True):
        """Find a process by 'group:program', or also by bare program name when ``bare``.

        supervisorctl itself knows a grouped program only as 'group:program' (bare=False).
        """
        for process in self.processes:
            if process.full_name == name:
                return process
        for process in self.processes if bare else []:
            if process.name == name:
                return process
        return None

    def _add_error(self, message):
        self.error = message if self.error is None else "{}; {}".format(self.error, message)


def _parse_supervisorctl_status(result, lines):
    for line in lines:
        if not line.strip():
            continue
        fields = re.split(r"\s+", line.strip(), maxsplit=2)
        if len(fields) < 2 or fields[1] not in SUPERVISORD_STATES:
            result._add_error("unrecognised supervisorctl status line: {}".format(line.strip()))
            continue
        group, _, name = fields[0].rpartition(":")
        pid = -1
        if fields[1] == "RUNNING":
            match = re.search(r"pid (\d+),", fields[2] if len(fields) > 2 else "")
            pid = int(match.group(1)) if match else -1
        result.processes.append(ProcessInfo(name=name, group=group or None, state=fields[1], pid=pid))


def parse_status_output(container, rc, stdout):
    """Parse the output of build_status_command(container), run with return code ``rc``."""
    result = ContainerProcesses(container=container)
    if rc not in STATUS_RCS:
        result._add_error("container not running or supervisorctl failed (rc={})".format(rc))
        return result
    result.running = True
    _parse_supervisorctl_status(result, (stdout or "").split("\n"))
    return result
