"""Read and control the programs of a SONiC container under supervisord or pebble.

Kept free of Ansible imports so unit tests can load it directly.

Dockerfile-built containers run their programs under supervisord; rock-built
containers run them under pebble and ship no supervisorctl. Both kinds run on
one switch, so the backend is taken from each container's entrypoint.
"""
import datetime
import json
import os
import re
import shlex
from dataclasses import dataclass, field
from typing import List, Optional

import yaml

CONTROL_ACTIONS = ("start", "stop", "restart")
SUPERVISORD_STATES = ("RUNNING", "EXITED", "STOPPED", "FATAL", "BACKOFF", "STARTING", "STOPPING", "UNKNOWN")
# supervisorctl status exits 3 when a program is not running
STATUS_RCS = (0, 3)
# pebble 'current' -> supervisord state word
PEBBLE_STATES = {"active": "RUNNING", "backoff": "BACKOFF", "error": "EXITED", "inactive": "STOPPED"}
CRITICAL_PROCESSES = "/etc/supervisor/critical_processes"
_INSPECT_FORMAT = "{{.Name}}|{{.HostConfig.PidMode}}|{{.State.Pid}}|{{json .Config.Entrypoint}}"
# Checked with fullmatch: "$" would also accept a trailing newline
_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:@-]*")
_SIGNAL_RE = re.compile(r"(SIG)?[A-Z][A-Z0-9]*")


@dataclass(frozen=True)
class ContainerInfo:
    backend: str
    # pebble's pid as seen inside the container
    pebble_pid: int


def build_inspect_command(containers):
    """Return the shell command that reports the backend of each of ``containers``."""
    return 'docker inspect -f "{}" {}'.format(_INSPECT_FORMAT, " ".join(containers))


def parse_inspect_output(stdout):
    """Map each container that build_inspect_command() found to its ContainerInfo."""
    infos = {}
    for line in (stdout or "").splitlines():
        fields = line.split("|", 3)
        if len(fields) != 4:
            continue
        name, pid_mode, pid, entrypoint = fields
        try:
            entrypoint = json.loads(entrypoint) or []
            pid = int(pid)
        except ValueError:
            continue
        pebble = isinstance(entrypoint, list) and bool(entrypoint) and os.path.basename(str(entrypoint[0])) == "pebble"
        infos[name.lstrip("/")] = ContainerInfo(backend="pebble" if pebble else "supervisord",
                                                pebble_pid=pid if pid_mode == "host" else 1)
    return infos


def build_control_command(container, action, names, backend):
    """Return the shell command that runs ``action`` on ``names`` under ``backend``.

    Names may carry a supervisord group prefix ('group:program'); pebble gets the bare program name.
    Unlike supervisorctl, `pebble stop` also stops the services that require the named ones.
    """
    if action not in CONTROL_ACTIONS:
        raise ValueError("unsupported action '{}'".format(action))
    return _backend_command(container, action, names, backend)


def build_signal_command(container, signal, names, backend):
    """Return the shell command that sends ``signal`` ('SIGHUP' or 'HUP') to ``names`` under ``backend``."""
    if not _SIGNAL_RE.fullmatch(signal):
        raise ValueError("unsupported signal '{}'".format(signal))
    return _backend_command(container, "signal " + signal, names, backend)


def _backend_command(container, action, names, backend):
    if not names:
        raise ValueError("no process names given")
    for name in names:
        if not _NAME_RE.fullmatch(name):
            raise ValueError("unsupported process name '{}'".format(name))
    if backend == "pebble":
        bare = " ".join(name.split(":", 1)[-1] for name in names)
        return "docker exec {} pebble {} {}".format(container, action, bare)
    return "docker exec {} supervisorctl {} {}".format(container, action, " ".join(names))


def build_status_commands(container, info, critical_groups=()):
    """Return the shell commands whose outputs give the program states of ``container``."""
    if info.backend != "pebble":
        return ["docker exec {} supervisorctl status".format(container)]
    commands = ["docker exec {} pebble services --format json".format(container),
                "docker exec {} pebble plan".format(container),
                "docker exec {} ps -o pid=,args= --ppid {}".format(container, info.pebble_pid)]
    if critical_groups:
        commands.append('docker exec {} sh -c "cat /etc/supervisor/conf.d/*.conf"'.format(container))
    return commands


@dataclass
class ProcessInfo:
    name: str
    group: Optional[str]
    state: str
    pid: int = -1
    raw_state: str = ""

    @property
    def full_name(self):
        return "{}:{}".format(self.group, self.name) if self.group else self.name


@dataclass
class ContainerProcesses:
    container: str
    backend: Optional[str] = None
    running: bool = False
    processes: List[ProcessInfo] = field(default_factory=list)
    critical_groups: List[str] = field(default_factory=list)
    critical_programs: List[str] = field(default_factory=list)
    critical_parse_ok: bool = True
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


def read_process_tables(containers, run, allow_bare_critical=False):
    """Read the program states and critical lists of ``containers`` in two batches of commands.

    ``run(commands)`` runs shell commands on the DUT and returns an (rc, stdout) pair for each.
    allow_bare_critical accepts critical_processes lines without a 'program:' prefix (201811 images).
    """
    containers = list(containers)
    outputs = run([build_inspect_command(containers)] +
                  ["docker exec {} cat {}".format(container, CRITICAL_PROCESSES) for container in containers])
    infos = parse_inspect_output(outputs[0][1])
    tables, status_commands = {}, {}
    for container, (rc, stdout) in zip(containers, outputs[1:]):
        table = tables[container] = ContainerProcesses(container=container)
        if container not in infos:
            table._add_error("container not found")
            continue
        table.backend = infos[container].backend
        # A missing critical_processes file means no critical processes
        if rc == 0:
            _parse_critical(table, stdout, allow_bare_critical)
        status_commands[container] = build_status_commands(container, infos[container], table.critical_groups)
    if status_commands:
        outputs = iter(run([command for commands in status_commands.values() for command in commands]))
        for container, commands in status_commands.items():
            parse_status_outputs(tables[container], [next(outputs) for _ in commands])
    return tables


def parse_status_outputs(table, outputs):
    """Fill ``table`` from the (rc, stdout) pairs of build_status_commands(), in the same order."""
    rc, stdout = outputs[0]
    if table.backend != "pebble":
        if rc not in STATUS_RCS:
            table._add_error("container not running or supervisorctl failed (rc={})".format(rc))
            return
        table.running = True
        _parse_supervisorctl_status(table, (stdout or "").split("\n"))
        return
    if rc != 0:
        table._add_error("container not running or pebble failed (rc={})".format(rc))
        return
    table.running = True
    try:
        _parse_pebble(table, *[stdout or "" for _, stdout in outputs])
    except (AttributeError, KeyError, TypeError, ValueError, yaml.YAMLError) as error:
        table._add_error("unexpected pebble output: {!r}".format(error))
    table.processes.sort(key=lambda process: process.full_name)


def _parse_critical(table, stdout, allow_bare):
    """Collect the valid entries; any other line, blank ones included, clears critical_parse_ok."""
    for line in (stdout or "").rstrip("\r\n").splitlines():
        fields = line.strip().split(":")
        if len(fields) == 1 and allow_bare and fields[0].strip():
            table.critical_programs.append(fields[0].strip())
        elif len(fields) == 2 and fields[0].strip() == "group" and fields[1].strip():
            table.critical_groups.append(fields[1].strip())
        elif len(fields) == 2 and fields[0].strip() == "program" and fields[1].strip():
            table.critical_programs.append(fields[1].strip())
        else:
            table.critical_parse_ok = False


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
        result.processes.append(ProcessInfo(name=name, group=group or None, state=fields[1], pid=pid,
                                            raw_state=fields[1]))


def _parse_group_definitions(lines):
    """Map program -> group from the [group:X] sections of supervisord conf text."""
    groups, current, programs = {}, None, None
    for line in lines + ["[end]"]:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if current and programs is not None:
                for program in programs.split(","):
                    if program.strip():
                        groups[program.strip()] = current
            current = stripped[len("[group:"):-1] if stripped.startswith("[group:") else None
            programs = None
        elif current and stripped.startswith("programs") and "=" in stripped:
            programs = stripped.split("=", 1)[1]
        elif current and programs is not None and line[:1].isspace() and stripped:
            programs += stripped
    return groups


def _parse_since(value):
    if not isinstance(value, str):
        return None
    match = re.match(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d:\d\d)$", value)
    if not match:
        return None
    zone = "+00:00" if match.group(3) == "Z" else match.group(3)
    moment = datetime.datetime.fromisoformat(match.group(1) + zone).timestamp()
    return moment + float("0" + match.group(2)) if match.group(2) else moment


def _command_words(command):
    """Split a pebble command the way `ps -o args=` prints it: words joined by single spaces."""
    if not isinstance(command, str):
        return []
    try:
        return " ".join(arg for arg in shlex.split(command) if arg not in ("[", "]")).split()
    except ValueError:
        return []


def _process_name(words):
    return os.path.basename(words[0]).split(":", 1)[0] if words else ""


def _parse_children(stdout):
    """Map pid -> args words from `ps -o pid=,args=`."""
    children = {}
    for line in stdout.splitlines():
        fields = line.split(None, 1)
        if len(fields) == 2 and fields[0].isdigit():
            children[int(fields[0])] = fields[1].split()
    return children


def _resolve_pebble_pids(services, commands, children):
    """Map each active pebble service to the pid of the pebble child running it.

    Under each rule a service takes a child only if it is the service's only candidate and no other unresolved
    service lists it. The services left are paired with the children left in start order (current-since against
    pid), only when the counts match. Anything else is not guessed.
    """
    active = sorted(name for name, service in services.items() if service.get("current") == "active")

    def by_command(name, words):
        return words == _command_words(commands.get(name))

    def by_interpreter(name, words):
        command = _command_words(commands.get(name))
        return bool(command) and len(words) - len(command) in (1, 2) and words[-len(command):] == command

    def by_name(name, words):
        return _process_name(words) == name

    resolved = {}
    for rule in (by_command, by_interpreter, by_name):
        free = [pid for pid in children if pid not in resolved.values()]
        candidates = {name: [pid for pid in free if rule(name, children[pid])]
                      for name in active if name not in resolved}
        resolved.update({name: pids[0] for name, pids in candidates.items() if len(pids) == 1
                         and not any(pids[0] in others for other, others in candidates.items() if other != name)})
    # Wrappers that exec another binary (gnmi-native -> telemetry) and retitled redis-server match no rule
    left = [name for name in active if name not in resolved]
    free = sorted(pid for pid in children if pid not in resolved.values())
    since = {name: _parse_since(services[name].get("current-since")) for name in left}
    if len(left) == len(free) and None not in since.values():
        resolved.update(zip(sorted(left, key=since.get), free))
    return resolved


def _parse_pebble(table, services_json, plan_yaml, ps_output, conf_text=None):
    services = json.loads(services_json)["services"]
    plan = yaml.safe_load(plan_yaml) or {}
    commands = {name: (spec or {}).get("command", "") for name, spec in (plan.get("services") or {}).items()}
    groups = _parse_group_definitions(conf_text.split("\n")) if conf_text else {}
    if table.critical_groups and not (conf_text or "").strip():
        table._add_error("members of critical group(s) {} unknown: no supervisord conf rendered in the container"
                         .format(", ".join(table.critical_groups)))
    pids = _resolve_pebble_pids(services, commands, _parse_children(ps_output))
    for name in sorted(services):
        raw_state = services[name].get("current", "")
        state = PEBBLE_STATES.get(raw_state)
        if state is None:
            table._add_error("unknown pebble state '{}' for service {}".format(raw_state, name))
            continue
        process = ProcessInfo(name=name, group=groups.get(name), state=state, raw_state=raw_state)
        if state == "RUNNING":
            process.pid = pids.get(name, -1)
        table.processes.append(process)


def critical_process_status(result, groups=None, programs=None, strict=True):
    """Summarise critical processes the way SonicHost.critical_process_status() reports them.

    groups/programs replace the container's own critical lists when given. With strict=False a malformed
    critical_processes line is skipped instead of failing the container, as all_critical_process_status() did.
    """
    groups = result.critical_groups if groups is None else groups
    programs = result.critical_programs if programs is None else programs
    status = {"status": True, "exited_critical_process": [], "running_critical_process": []}
    if strict and not result.critical_parse_ok:
        status["status"] = False
        return status
    if not result.running or result.error or not result.processes:
        status["status"] = False
    for process in result.processes:
        # supervisorctl's STOPPING and UNKNOWN fail the container, as parse_service_status_and_critical_process does
        if process.state in ("STOPPING", "UNKNOWN"):
            status["status"] = False
            continue
        critical = process.full_name in programs or (process.group is not None and process.group in groups)
        if not critical:
            continue
        if process.state == "RUNNING":
            status["running_critical_process"].append(process.full_name)
        else:
            status["exited_critical_process"].append(process.full_name)
            status["status"] = False
    return status
