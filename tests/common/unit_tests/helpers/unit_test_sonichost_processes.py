"""SonicHost and dut_utils process helpers on top of container_processes, with a fake DUT.

Run from the repo root with::

    python3 -m pytest --noconftest --confcutdir=tests/common/unit_tests \
        tests/common/unit_tests/helpers/unit_test_sonichost_processes.py -v

The helpers are loaded with ast so the Ansible dependency tree is not imported. The fake DUT answers shell and
shell_cmds with the command output captured in data/container_processes.
"""
import ast
import importlib.util
import json
import logging
import os
from collections import defaultdict
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("captured_dut", Path(__file__).resolve().parent / "captured_dut.py")
captured_dut = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(captured_dut)
cp = captured_dut.cp
CapturedDut = captured_dut.CapturedDut
COMMON = captured_dut.COMMON


class _FakeTime:
    @staticmethod
    def sleep(_):
        pass


def _pytest_assert(condition, message=None):
    assert condition, message


def _wait_until(timeout, interval, delay, condition, *args, **kwargs):
    return condition(*args, **kwargs)


def _namespace():
    return {"container_processes": cp, "logging": logging,
            "logger": logging.getLogger("unit"), "time": _FakeTime, "json": json, "os": os,
            "defaultdict": defaultdict, "pytest_assert": _pytest_assert, "wait_until": _wait_until}


def _load_functions(path, names, class_name=None):
    tree = ast.parse(path.read_text())
    body = tree.body
    if class_name:
        body = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name).body
    funcs = [n for n in body if isinstance(n, ast.FunctionDef) and n.name in names]
    assert sorted(f.name for f in funcs) == sorted(names)
    namespace = _namespace()
    exec(compile(ast.Module(body=funcs, type_ignores=[]), str(path), "exec"), namespace)
    return {name: namespace[name] for name in names}


SONICHOST_METHODS = _load_functions(COMMON / "devices" / "sonic.py", [
    "get_process_table", "get_process_tables", "_run_process_commands", "get_container_backend",
    "control_container_process", "signal_container_process", "_critical_lists",
    "get_critical_group_and_process_lists", "critical_process_status", "all_critical_process_status",
    "start_pmon_daemon", "stop_pmon_daemon_service", "get_pmon_daemon_status", "get_pmon_daemon_states",
    "kill_bgpd", "start_bgpd", "is_service_running"], class_name="SonicHost")
DUT_UTILS = _load_functions(COMMON / "helpers" / "dut_utils.py",
                            ["get_program_info", "get_group_program_info", "verify_orchagent_running_or_assert"])
MULTI_ASIC = _load_functions(COMMON / "devices" / "multi_asic.py", ["modify_syslog_rate_limit"],
                             class_name="MultiAsicSonicHost")


class FakeHost:
    """Answers shell and shell_cmds from a CapturedDut and records every command."""

    hostname = "vlab-01"
    _os_version = ""
    sonic_release = "202605"
    facts = {"platform": "x86_64-kvm_x86_64-r0"}

    def __init__(self, dut=None):
        self.dut = dut or CapturedDut()
        self.commands = []
        self.critical_services = ["swss", "syncd", "radv", "bgp", "database", "pmon"]

    def _answer(self, cmd):
        self.commands.append(cmd)
        rc, stdout = self.dut.answer(cmd)
        return {"rc": rc, "stdout": stdout, "stderr": "", "cmd": cmd}

    def shell(self, cmd, module_ignore_errors=False, **kwargs):
        result = self._answer(cmd)
        if result["rc"] != 0 and not module_ignore_errors:
            raise RuntimeError(cmd)
        return result

    def shell_cmds(self, cmds, **kwargs):
        return {"results": [dict(self._answer(cmd), cmd="reordered " + cmd) for cmd in cmds]}

    def _retry_if_oci_exec_race(self, cmd, result):
        return result

    def is_service_fully_started(self, service):
        return True

    def get_bgp_docker_names(self):
        return ["bgp"]

    def get_frr_mgmt_framework_config(self):
        return False


for _name, _func in SONICHOST_METHODS.items():
    setattr(FakeHost, _name, _func)


class RecordingHost(FakeHost):
    """Records control calls instead of running them."""

    def __init__(self, dut=None):
        super().__init__(dut)
        self.control_calls = []

    def control_container_process(self, container, action, names, module_ignore_errors=False):
        self.control_calls.append((container, action, list(names)))
        return {"rc": 0, "stdout": "", "stderr": ""}


def _pid(container, name):
    return CapturedDut().table(container).get(name).pid


def _status_cmd(container):
    return "docker exec {} supervisorctl status".format(container)


def test_get_process_table_reads_in_two_batches():
    host = FakeHost()
    table = host.get_process_table("swss")
    assert host.commands == [cp.build_inspect_command(["swss"]),
                             "docker exec swss cat /etc/supervisor/critical_processes",
                             "docker exec swss pebble services --format json", "docker exec swss pebble plan",
                             "docker exec swss ps -o pid=,args= --ppid 1"]
    assert (table.backend, table.get("orchagent").state) == ("pebble", "RUNNING")


def test_get_process_tables_matches_results_by_position():
    tables = FakeHost().get_process_tables(["syncd", "swss"])
    assert (tables["syncd"].backend, tables["swss"].backend) == ("supervisord", "pebble")
    assert tables["swss"].get("orchagent").pid > 0 and tables["syncd"].get("syncd").pid > 0


def test_get_process_table_of_stopped_container():
    dut = CapturedDut()
    for cmd in [cmd for cmd in dut.outputs if cmd.startswith("docker exec swss ")]:
        dut.set(cmd, "", rc=1)
    table = FakeHost(dut).get_process_table("swss")
    assert (table.running, table.processes) == (False, [])


def _unreachable(host):
    host.shell_cmds = lambda cmds, **kwargs: {"unreachable": True, "msg": "Failed to connect to the host via ssh"}
    return host


def test_get_process_tables_reports_a_failed_batch():
    # without a results list, report Ansible's message instead of KeyError: 'results'
    with pytest.raises(RuntimeError, match="Failed to connect to the host via ssh"):
        _unreachable(FakeHost()).get_process_tables(["swss"])


def test_get_process_table_of_an_unreachable_dut_is_an_error():
    table = _unreachable(FakeHost()).get_process_table("swss")
    assert (table.running, table.processes) == (False, [])
    assert "Failed to connect to the host via ssh" in table.error


@pytest.mark.parametrize("container, expected", [
    ("swss", "docker exec swss pebble stop arp_update"),
    ("syncd", "docker exec syncd supervisorctl stop syncd"),
])
def test_control_container_process_uses_the_backend_of_the_container(container, expected):
    host = FakeHost()
    host.control_container_process(container, "stop", [expected.rsplit(" ", 1)[1]], module_ignore_errors=True)
    assert host.commands == [cp.build_inspect_command([container]), expected]


def test_signal_container_process_uses_the_backend_of_the_container():
    host = FakeHost()
    host.signal_container_process("radv", "SIGHUP", ["radvd"], module_ignore_errors=True)
    assert host.commands == [cp.build_inspect_command(["radv"]), "docker exec radv pebble signal SIGHUP radvd"]


def test_get_container_backend_of_a_missing_container_is_supervisord():
    dut = CapturedDut()
    dut.remove("swss")
    assert FakeHost(dut).get_container_backend("swss") == "supervisord"


def test_all_critical_process_status():
    status = FakeHost().all_critical_process_status()
    assert sorted(status) == ["bgp", "database", "pmon", "radv", "swss", "syncd"]
    assert all(s["status"] for s in status.values()), status
    assert "orchagent" in status["swss"]["running_critical_process"]
    assert status["syncd"] == {"status": True, "exited_critical_process": [], "running_critical_process": ["syncd"]}


def test_all_critical_process_status_reads_every_service_in_two_batches():
    host = FakeHost()
    batches = []
    host.shell_cmds = lambda cmds, **kwargs: batches.append(cmds) or FakeHost.shell_cmds(host, cmds)
    host.all_critical_process_status()
    assert len(batches) == 2


def test_critical_process_status():
    status = FakeHost().critical_process_status("database")
    assert status == {"status": True, "exited_critical_process": [],
                      "running_critical_process": ["redis", "redis_bmp"]}


def test_critical_process_status_of_service_not_started():
    host = FakeHost()
    host.is_service_fully_started = lambda service: False
    assert host.critical_process_status("swss")["status"] is False


def test_get_critical_group_and_process_lists():
    groups, programs, succeeded = FakeHost().get_critical_group_and_process_lists("swss")
    assert (groups, succeeded) == ([], True)
    assert programs[:2] == ["orchagent", "portsyncd"]


def test_pmon_critical_lists_keep_only_running_programs():
    dut = CapturedDut()
    running = [p.name for p in dut.table("pmon").processes if p.state == "RUNNING" and p.name != "proc-exit-listener"]
    dut.set("docker exec pmon cat /etc/supervisor/critical_processes",
            "program:{}\nprogram:no-such-daemon\n".format(running[0]))
    assert FakeHost(dut).get_critical_group_and_process_lists("pmon") == ([], [running[0]], True)


def test_get_pmon_daemon_status():
    host = FakeHost()
    running = next(p for p in CapturedDut().table("pmon").processes if p.state == "RUNNING")
    assert host.get_pmon_daemon_status(running.name) == ("RUNNING", running.pid)
    assert host.get_pmon_daemon_status("no-such-daemon") == (None, -1)


def test_get_pmon_daemon_states():
    states = FakeHost().get_pmon_daemon_states()
    table = CapturedDut().table("pmon")
    exemptions = ['lm-sensors', 'start.sh', 'rsyslogd', 'start', 'dependent-startup', 'chassis_db_init', 'delay']
    assert states == {p.full_name: p.state for p in table.processes if p.full_name not in exemptions}


def test_pmon_daemon_start_and_stop():
    host = RecordingHost()
    host.start_pmon_daemon("xcvrd")
    host.stop_pmon_daemon_service("xcvrd")
    assert host.control_calls == [("pmon", "start", ["xcvrd"]), ("pmon", "stop", ["xcvrd"])]


def test_bgpd_stop_and_start():
    host = RecordingHost()
    assert host.kill_bgpd()["rc"] == 0
    assert host.start_bgpd()["rc"] == 0
    assert host.control_calls == [("bgp", "stop", ["bgpd"]), ("bgp", "start", ["bgpd"]),
                                  ("bgp", "restart", ["bgpcfgd"])]


def test_get_program_info():
    host = FakeHost()
    assert DUT_UTILS["get_program_info"](host, "swss", "orchagent") == ("RUNNING", _pid("swss", "orchagent"))
    assert DUT_UTILS["get_program_info"](host, "swss", "start") == ("STOPPED", -1)
    assert DUT_UTILS["get_program_info"](host, "swss", "no-such-program") == (None, -1)


def test_get_group_program_info():
    table = CapturedDut().table("dhcp_relay")
    expected = {p.name: [p.state, p.pid] for p in table.processes if p.group == "dhcp-relay"}
    assert expected
    info = DUT_UTILS["get_group_program_info"](FakeHost(), "dhcp_relay", "dhcp-relay")
    assert dict(info) == expected


def test_get_group_program_info_of_a_fatal_supervisord_program():
    # 36c29fc raised ValueError on int("Exited"); now the pid is -1 and kill_process_by_pid refuses it
    dut = CapturedDut(captured_dut.DOCKERFILE)
    dut.set("docker exec dhcp_relay supervisorctl status",
            "dhcp-relay:dhcp6relay            FATAL     Exited too quickly (process log may have details)\n"
            "dhcp-relay:dhcprelayd            RUNNING   pid 41, uptime 1:00:00\n", rc=3)
    info = DUT_UTILS["get_group_program_info"](FakeHost(dut), "dhcp_relay", "dhcp-relay")
    assert dict(info) == {"dhcp6relay": ["FATAL", -1], "dhcprelayd": ["RUNNING", 41]}


def test_is_service_running():
    host = FakeHost()
    assert host.is_service_running("orchagent", "swss") is True
    assert host.is_service_running("start", "swss") is False
    assert host.is_service_running("no-such-program", "swss") is False


def test_is_service_running_needs_the_group_prefix_like_supervisorctl():
    host = FakeHost(CapturedDut(captured_dut.DOCKERFILE))
    grouped = next(p for p in host.get_process_table("dhcp_relay").processes
                   if p.group == "dhcp-relay" and p.state == "RUNNING")
    assert host.is_service_running(grouped.name, "dhcp_relay") is False
    assert host.is_service_running(grouped.full_name, "dhcp_relay") is True


def _orchagent(current):
    dut = CapturedDut()
    dut.edit("docker exec swss pebble services --format json",
             '"orchagent":{"name":"orchagent","startup":"disabled","current":"active"',
             '"orchagent":{"name":"orchagent","startup":"disabled","current":"' + current + '"')
    host = FakeHost(dut)
    host.is_multi_asic = False
    return host


def test_verify_orchagent_running_or_assert():
    host = FakeHost()
    host.is_multi_asic = False
    DUT_UTILS["verify_orchagent_running_or_assert"](host)
    # a stopped orchagent fails at once, as the non-zero exit of `supervisorctl status orchagent` did
    with pytest.raises(AssertionError, match="Unable to check orchagent status output"):
        DUT_UTILS["verify_orchagent_running_or_assert"](_orchagent("error"))
    with pytest.raises(AssertionError, match="Orchagent is not running"):
        DUT_UTILS["verify_orchagent_running_or_assert"](_orchagent("backoff"))


class FakeMultiAsicHost:
    def __init__(self):
        self.sonichost = FakeHost()
        self.sonichost.DEFAULT_ASIC_SERVICES = ["swss", "bgp"]
        self.sonichost.shell_calls = []
        self.sonichost.shell_cmds = lambda cmds, **kwargs: self.sonichost.shell_calls.extend(cmds) or {"results": []}
        self.asics = []

    def get_facts(self):
        return {"asic_type": "vs"}


MultiAsic = type("MultiAsic", (FakeMultiAsicHost,), MULTI_ASIC)


@pytest.mark.parametrize("option, expression", [
    ("disable", r"'s/^\$SystemLogRateLimit/#\$SystemLogRateLimit/g'"),
    ("enable", r"'s/^#\$SystemLogRateLimit/\$SystemLogRateLimit/g'"),
])
@pytest.mark.parametrize("container, restart", [
    ("database", "docker exec database pebble restart rsyslogd"),
    ("syncd", "docker exec syncd supervisorctl restart rsyslogd"),
])
def test_modify_syslog_rate_limit(option, expression, container, restart):
    host = MultiAsic()
    host.modify_syslog_rate_limit(container, rl_option=option)
    assert host.sonichost.shell_calls == [
        r"docker exec -i {} sed -i {} /etc/rsyslog.conf".format(container, expression), restart]
