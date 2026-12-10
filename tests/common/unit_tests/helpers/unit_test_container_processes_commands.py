"""The commands container_processes builds: backend lookup, status reads, control and signals.

Run from the repo root with::

    python3 -m pytest --noconftest --confcutdir=tests/common/unit_tests \
        tests/common/unit_tests/helpers/unit_test_container_processes_commands.py -v
"""
import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("captured_dut", Path(__file__).resolve().parent / "captured_dut.py")
captured_dut = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(captured_dut)
cp = captured_dut.cp


@pytest.mark.parametrize("line, backend, pebble_pid", [
    ('/swss||1234|["/usr/bin/pebble","enter"]', "pebble", 1),
    ('/swss|host|5678|["/usr/bin/pebble","enter"]', "pebble", 5678),
    ('/swss||2345|["/usr/local/bin/supervisord"]', "supervisord", 1),
    ('/swss||3456|["/usr/bin/docker-init.sh"]', "supervisord", 1),
    ('/swss||4567|null', "supervisord", 1),
])
def test_backend_comes_from_the_entrypoint(line, backend, pebble_pid):
    assert cp.parse_inspect_output(line + "\n") == {"swss": cp.ContainerInfo(backend, pebble_pid)}


def test_inspect_lines_that_cannot_be_read_are_skipped():
    stdout = ('Error: No such object: gone\n/swss||1|not json\n/syncd||x|null\n'
              '/radv||7|["/usr/bin/pebble","enter"]\n')
    assert list(cp.parse_inspect_output(stdout)) == ["radv"]


def test_one_inspect_command_for_all_containers():
    assert cp.build_inspect_command(["swss", "syncd"]).endswith('" swss syncd')


@pytest.mark.parametrize("info, groups, expected", [
    (cp.ContainerInfo("supervisord", 1), ["dhcp-relay"], ["docker exec ctr supervisorctl status"]),
    (cp.ContainerInfo("pebble", 1), [], ["docker exec ctr pebble services --format json",
                                         "docker exec ctr pebble plan",
                                         "docker exec ctr ps -o pid=,args= --ppid 1"]),
    (cp.ContainerInfo("pebble", 5678), ["dhcp-relay"], ["docker exec ctr pebble services --format json",
                                                        "docker exec ctr pebble plan",
                                                        "docker exec ctr ps -o pid=,args= --ppid 5678",
                                                        'docker exec ctr sh -c "cat /etc/supervisor/conf.d/*.conf"']),
])
def test_status_commands(info, groups, expected):
    assert cp.build_status_commands("ctr", info, groups) == expected


@pytest.mark.parametrize("backend, expected", [
    ("supervisord", "docker exec ctr supervisorctl stop grp:svc other"),
    ("pebble", "docker exec ctr pebble stop svc other"),
])
def test_control_strips_the_group_only_under_pebble(backend, expected):
    assert cp.build_control_command("ctr", "stop", ["grp:svc", "other"], backend) == expected


@pytest.mark.parametrize("backend, expected", [
    ("supervisord", "docker exec ctr supervisorctl signal SIGHUP grp:svc"),
    ("pebble", "docker exec ctr pebble signal SIGHUP svc"),
])
def test_signal_strips_the_group_only_under_pebble(backend, expected):
    assert cp.build_signal_command("ctr", "SIGHUP", ["grp:svc"], backend) == expected


@pytest.mark.parametrize("signal", ["", "hup", "-9", "9", "HUP; reboot", "SIGHUP radvd", "HUP\n"])
def test_signal_rejects_what_is_not_a_signal_name(signal):
    with pytest.raises(ValueError):
        cp.build_signal_command("ctr", signal, ["svc"], "pebble")


def test_control_rejects_unknown_action():
    with pytest.raises(ValueError):
        cp.build_control_command("ctr", "reread", ["svc"], "supervisord")


@pytest.mark.parametrize("names", [[], ["-9"], ["--all"], ["svc\n"], ["svc\nreboot"]])
def test_control_rejects_names_that_are_not_programs(names):
    with pytest.raises(ValueError):
        cp.build_control_command("ctr", "stop", names, "supervisord")


def test_no_command_has_a_single_quote():
    # shell_cmds runs a command without its timeout when the command has a single quote
    commands = [cp.build_inspect_command(["swss", "syncd"])]
    for backend, pebble_pid in (("supervisord", 1), ("pebble", 1), ("pebble", 5678)):
        commands += cp.build_status_commands("ctr", cp.ContainerInfo(backend, pebble_pid), ["g"])
        commands.append(cp.build_control_command("ctr", "restart", ["g:svc"], backend))
        commands.append(cp.build_signal_command("ctr", "SIGHUP", ["svc"], backend))
    assert [command for command in commands if "'" in command] == []
