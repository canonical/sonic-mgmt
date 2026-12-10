"""Read process tables from command output captured on vs images.

Run from the repo root with::

    python3 -m pytest --noconftest --confcutdir=tests/common/unit_tests \
        tests/common/unit_tests/helpers/unit_test_container_processes_parse.py -v

data/container_processes/rock-7a081af43c-t0 holds the raw output of every command read_process_tables() runs, for
every running container of the rock build of sonic-buildimage 202605_resolute 7a081af43c, on a VM after
`config load_minigraph` with sonic-config-engine's t0-sample-graph.xml.
"""
import datetime
import importlib.util
import json
import re
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("captured_dut", Path(__file__).resolve().parent / "captured_dut.py")
captured_dut = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(captured_dut)
cp = captured_dut.cp
CapturedDut = captured_dut.CapturedDut
ROCK_CONTAINERS = captured_dut.containers()
ROCK_PEBBLE = [name for name in ROCK_CONTAINERS if CapturedDut().table(name).backend == "pebble"]


def _cmd(container, words):
    return "docker exec {} {}".format(container, words)


def _ps_cmd(dut, container):
    return next(cmd for cmd in dut.outputs if cmd.startswith(_cmd(container, "ps ")))


def _pid_of(dut, container, prefix):
    """The pid of the one pebble child in the captured `ps` output whose args start with ``prefix``."""
    pids = [int(line.split(None, 1)[0]) for line in dut.stdout(_ps_cmd(dut, container)).splitlines()
            if line.split(None, 1)[1].startswith(prefix)]
    assert len(pids) == 1, pids
    return pids[0]


def _supervisorctl_pid(dut, container, program):
    match = re.search(r"^{}\s+RUNNING\s+pid (\d+),".format(re.escape(program)),
                      dut.stdout(_cmd(container, "supervisorctl status")), re.M)
    return int(match.group(1))


def test_supervisord_container():
    dut = CapturedDut()
    result = dut.table("syncd")
    assert (result.backend, result.running, result.error) == ("supervisord", True, None)
    assert result.critical_programs == ["syncd"] and result.critical_groups == []
    assert result.get("syncd").state == "RUNNING"
    assert result.get("syncd").pid == _supervisorctl_pid(dut, "syncd", "syncd")
    assert result.get("start").state == "EXITED" and result.get("start").pid == -1


def test_pebble_states_map_to_supervisord_words():
    result = CapturedDut().table("swss")
    assert (result.backend, result.running, result.error) == ("pebble", True, None)
    assert (result.get("orchagent").state, result.get("orchagent").raw_state) == ("RUNNING", "active")
    assert (result.get("start").state, result.get("start").raw_state) == ("STOPPED", "inactive")


@pytest.mark.parametrize("container, service, args", [
    ("swss", "orchagent", "/usr/bin/orchagent "),              # orchagent.sh execs orchagent
    ("swss", "portsyncd", "/usr/bin/portsyncd"),               # args equal the command
    ("bgp", "bgpcfgd", "/usr/bin/python3 /usr/bin/bgpcfgd"),   # script run by its interpreter
    ("gnmi", "gnmi-native", "/usr/sbin/telemetry "),           # wrappers exec binaries of other names
    ("gnmi", "dialout", "/usr/sbin/dialout_client_cli "),
    ("database", "redis", "/usr/bin/redis-server 127.0.0.1:6379"),    # retitled
    ("database", "redis_bmp", "/usr/bin/redis-server 127.0.0.1:6400"),
])
def test_pebble_pid_resolution(container, service, args):
    dut = CapturedDut()
    assert dut.table(container).get(service).pid == _pid_of(dut, container, args)


def test_gnmi_shares_the_host_pid_namespace():
    dut = CapturedDut()
    dut.table("gnmi")
    pebble_pid = int(dut.inspect["gnmi"].split("|")[2])
    assert pebble_pid != 1
    assert _ps_cmd(dut, "gnmi") == _cmd("gnmi", "ps -o pid=,args= --ppid {}".format(pebble_pid))


@pytest.mark.parametrize("container", ROCK_PEBBLE)
def test_every_running_pebble_service_gets_its_own_pid(container):
    result = CapturedDut().table(container)
    running = [p for p in result.processes if p.state == "RUNNING"]
    assert [p.name for p in running if p.pid <= 0] == []
    pids = [p.pid for p in running]
    assert len(pids) == len(set(pids))


# The VM has no gearbox, so gbsyncdmgrd exits.
NOT_RUNNING_ON_VS = {"gbsyncd": ["gbsyncdmgrd"]}
# Vlan1000 of the sample graph has no IPv6 address, so neither image configures radvd.
NOT_CONFIGURED = {"radv": ["radvd"]}


@pytest.mark.parametrize("container", [name for name in ROCK_CONTAINERS if name not in NOT_RUNNING_ON_VS])
def test_every_critical_entry_resolves_on_a_healthy_switch(container):
    result = CapturedDut().table(container)
    status = cp.critical_process_status(result)
    assert status["status"] is True, (status, result.error)
    assert status["exited_critical_process"] == []
    for name in result.critical_programs:
        assert (result.get(name) is None) is (name in NOT_CONFIGURED.get(container, [])), name


@pytest.mark.parametrize("container", sorted(NOT_RUNNING_ON_VS))
def test_critical_program_not_started_is_reported(container):
    status = cp.critical_process_status(CapturedDut().table(container))
    assert (status["status"], status["exited_critical_process"]) == (False, NOT_RUNNING_ON_VS[container])


@pytest.mark.parametrize("image", [captured_dut.ROCK, captured_dut.DOCKERFILE])
def test_critical_program_that_is_not_configured_is_not_listed(image):
    result = CapturedDut(image).table("radv")
    assert (result.critical_programs, result.get("radvd")) == (["radvd"], None)
    assert cp.critical_process_status(result) == {"status": True, "exited_critical_process": [],
                                                  "running_critical_process": []}


def _conf_cmd(container):
    return _cmd(container, 'sh -c "cat /etc/supervisor/conf.d/*.conf"')


def test_pebble_groups_come_from_rendered_supervisord_conf():
    dut = CapturedDut()
    result = dut.table("dhcp_relay")
    assert result.critical_groups == ["dhcp-relay"]
    members = re.search(r"^\[group:dhcp-relay\]\nprograms=(.*)$", dut.stdout(_conf_cmd("dhcp_relay")), re.M)
    members = [name.strip() for name in members.group(1).split(",")]
    running = [p.name for p in result.processes if p.state == "RUNNING" and p.name in members]
    assert running
    process = result.get("dhcp-relay:" + running[0])
    assert (process.name, process.group) == (running[0], "dhcp-relay")
    assert result.get(running[0]) is process
    assert cp.critical_process_status(result)["running_critical_process"] == ["dhcp-relay:" + n for n in running]


def test_conf_is_read_only_for_a_critical_group():
    dut = CapturedDut()
    dut.tables()
    assert [cmd for batch in dut.batches for cmd in batch if "conf.d" in cmd] == [_conf_cmd("dhcp_relay")]


def test_pebble_group_absent_from_rendered_conf_has_no_members():
    dut = CapturedDut()
    dut.edit(_conf_cmd("dhcp_relay"), "[group:dhcp-relay]", "[group:renamed]")
    result = dut.table("dhcp_relay")
    assert all(p.group != "dhcp-relay" for p in result.processes)
    assert cp.critical_process_status(result)["status"] is True


def test_pebble_group_without_any_rendered_conf_fails():
    dut = CapturedDut()
    dut.set(_conf_cmd("dhcp_relay"), "", rc=1)
    result = dut.table("dhcp_relay")
    assert cp.critical_process_status(result)["status"] is False
    assert "dhcp-relay" in result.error


def _exit_syncd(dut):
    status = _cmd("syncd", "supervisorctl status")
    dut.set(status, re.sub(r"^(syncd\s+)RUNNING\s+pid \d+, uptime \S+", r"\1EXITED    Nov 10 08:50 AM",
                           dut.stdout(status), flags=re.M), rc=3)


def test_critical_process_not_running_is_reported():
    dut = CapturedDut()
    _exit_syncd(dut)
    assert cp.critical_process_status(dut.table("syncd")) == {
        "status": False, "exited_critical_process": ["syncd"], "running_critical_process": []}


def test_pebble_critical_service_in_error_is_reported():
    dut = CapturedDut()
    dut.edit(_cmd("swss", "pebble services --format json"),
             '"orchagent":{"name":"orchagent","startup":"disabled","current":"active"',
             '"orchagent":{"name":"orchagent","startup":"disabled","current":"error"')
    status = cp.critical_process_status(dut.table("swss"))
    assert status["status"] is False
    assert status["exited_critical_process"] == ["orchagent"]


@pytest.mark.parametrize("state", ["STOPPING", "UNKNOWN"])
def test_stopping_and_unknown_programs_fail_the_container(state):
    dut = CapturedDut()
    status = _cmd("syncd", "supervisorctl status")
    dut.set(status, dut.stdout(status) + "{:<32} {:<10} \n".format("x", state), rc=3)
    result = dut.table("syncd")
    assert (result.error, result.get("x").state) == (None, state)
    assert cp.critical_process_status(result) == {
        "status": False, "exited_critical_process": [], "running_critical_process": ["syncd"]}


def test_unrecognised_supervisorctl_line_marks_container_unhealthy():
    dut = CapturedDut()
    status = _cmd("syncd", "supervisorctl status")
    dut.set(status, "error: <class 'xmlrpc.client.Fault'>\n" + dut.stdout(status))
    result = dut.table("syncd")
    assert result.error is not None
    assert cp.critical_process_status(result)["status"] is False


@pytest.mark.parametrize("rc, running", [(0, True), (3, True), (4, False), (1, False), (126, False)])
def test_supervisorctl_exit_code(rc, running):
    # 3: a program is not running; 4: supervisord does not answer; 1 and 126: docker exec failed
    dut = CapturedDut()
    status = _cmd("syncd", "supervisorctl status")
    dut.set(status, dut.stdout(status), rc=rc)
    result = dut.table("syncd")
    assert (result.running, result.error is None) == (running, running)


def test_missing_critical_file_means_no_critical_processes():
    dut = CapturedDut()
    dut.set(_cmd("syncd", "cat /etc/supervisor/critical_processes"), "", rc=1)
    result = dut.table("syncd")
    assert (result.critical_programs, result.critical_groups, result.critical_parse_ok) == ([], [], True)
    assert cp.critical_process_status(result) == {"status": True, "exited_critical_process": [],
                                                  "running_critical_process": []}


def test_malformed_critical_line_fails_parse():
    dut = CapturedDut()
    dut.edit(_cmd("syncd", "cat /etc/supervisor/critical_processes"), "program:syncd", "syncd")
    assert dut.table("syncd").critical_parse_ok is False


def test_bare_critical_names_are_accepted_when_allowed():
    dut = CapturedDut()
    dut.edit(_cmd("syncd", "cat /etc/supervisor/critical_processes"), "program:syncd", "syncd")
    result = dut.table("syncd", allow_bare_critical=True)
    assert (result.critical_parse_ok, result.critical_programs) == (True, ["syncd"])


def test_container_not_running():
    dut = CapturedDut()
    for cmd in [cmd for cmd in dut.outputs if cmd.startswith("docker exec swss ")]:
        dut.set(cmd, "", rc=1)
    result = dut.table("swss")
    assert (result.running, result.backend, result.processes) == (False, "pebble", [])
    assert cp.critical_process_status(result)["status"] is False


def test_container_not_found():
    dut = CapturedDut()
    dut.remove("swss")
    tables = dut.tables(["swss", "syncd"])
    assert (tables["swss"].running, tables["swss"].error) == (False, "container not found")
    assert tables["syncd"].running is True
    assert not any(cmd.startswith("docker exec swss ") for cmd in dut.batches[1])


def test_two_batches_of_plain_commands():
    dut = CapturedDut()
    dut.tables(["swss", "syncd"])
    assert dut.batches == [
        [cp.build_inspect_command(["swss", "syncd"]), _cmd("swss", "cat /etc/supervisor/critical_processes"),
         _cmd("syncd", "cat /etc/supervisor/critical_processes")],
        [_cmd("swss", "pebble services --format json"), _cmd("swss", "pebble plan"),
         _cmd("swss", "ps -o pid=,args= --ppid 1"), _cmd("syncd", "supervisorctl status")]]


def test_malformed_pebble_json_is_an_error():
    dut = CapturedDut()
    dut.set(_cmd("swss", "pebble services --format json"), "{not json\n")
    assert "unexpected pebble output" in dut.table("swss").error


@pytest.mark.parametrize("services", ['{"services": null}', '{"services": []}', '{"services": {"svc": "x"}}'])
def test_unexpected_pebble_json_shape_is_an_error(services):
    dut = CapturedDut()
    dut.set(_cmd("swss", "pebble services --format json"), services + "\n")
    assert dut.table("swss").error is not None


def test_unexpected_pebble_plan_shape_keeps_the_service():
    dut = CapturedDut()
    dut.set(_cmd("swss", "pebble plan"), "services:\n    orchagent:\n        command: [a, b]\n")
    assert dut.table("swss").get("orchagent").state == "RUNNING"


def test_non_string_current_since_counts_as_missing():
    dut = CapturedDut()
    dut.edit(_cmd("swss", "pebble services --format json"), '"current-since":"', '"current-since":5,"x":"')
    result = dut.table("swss")
    assert result.error is None and result.get("orchagent").state == "RUNNING"


def test_critical_status_with_explicit_lists():
    status = cp.critical_process_status(CapturedDut().table("swss"), groups=[],
                                        programs=["orchagent", "no-such-program"])
    assert status == {"status": True, "exited_critical_process": [], "running_critical_process": ["orchagent"]}


def _synthetic(services, children):
    """A pebble container: services {name: (command, seconds after boot it became active)}, children {pid: args}."""
    def since(t):
        return datetime.datetime.fromtimestamp(1000 + t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    svc = {n: {"name": n, "startup": "enabled", "current": "active", "current-since": since(s)}
           for n, (_, s) in services.items()}
    plan = "services:\n" + "".join("    {}:\n        command: {}\n".format(n, c) for n, (c, _) in services.items())
    outputs = {
        cp.build_inspect_command(["ctr"]): (0, '/ctr||4242|["/usr/bin/pebble","enter"]\n'),
        _cmd("ctr", "pebble services --format json"): (0, json.dumps({"services": svc}) + "\n"),
        _cmd("ctr", "pebble plan"): (0, plan),
        _cmd("ctr", "ps -o pid=,args= --ppid 1"): (0, "".join("{:>7} {}\n".format(p, a) for p, a in children.items())),
    }
    return cp.read_process_tables(["ctr"], lambda cmds: [outputs.get(cmd, (1, "")) for cmd in cmds])["ctr"]


ANCHORS = {"rsyslogd": ("/usr/sbin/rsyslogd -n", 1.0), "listener": ("/usr/bin/listener --pebble", 2.0)}
ANCHOR_CHILDREN = {10: "/usr/sbin/rsyslogd -n", 11: "/usr/bin/listener --pebble"}


def test_services_left_pair_with_children_left_in_start_order():
    # both wrappers exec a binary of another name; y became active first, so it has the lower pid
    services = dict(ANCHORS, x=("/usr/bin/x.sh", 10.5), y=("/usr/bin/y.sh", 10.0))
    table = _synthetic(services, {**ANCHOR_CHILDREN, 40: "two", 30: "one"})
    assert {p.name: p.pid for p in table.processes} == {"rsyslogd": 10, "listener": 11, "x": 40, "y": 30}


def test_unresolved_running_service_has_no_pid():
    # an orphan reparented to pebble leaves more children than services, so nothing is paired
    services = dict(ANCHORS, lost=("/usr/bin/lost.sh", 30.0))
    process = _synthetic(services, {**ANCHOR_CHILDREN, 50: "something-else", 60: "orphan"}).get("lost")
    assert (process.state, process.pid) == ("RUNNING", -1)


def test_batch_status_skips_malformed_critical_lines_like_before():
    # SonicHost.critical_group_process() skipped them; get_critical_group_and_process_lists() failed on them
    dut = CapturedDut()
    dut.edit(_cmd("syncd", "cat /etc/supervisor/critical_processes"), "program:syncd", "bogus line\nprogram:syncd")
    result = dut.table("syncd")
    assert cp.critical_process_status(result)["status"] is False
    assert cp.critical_process_status(result, strict=False) == {
        "status": True, "exited_critical_process": [], "running_critical_process": ["syncd"]}


def test_blank_line_inside_critical_processes_is_malformed():
    dut = CapturedDut()
    dut.edit(_cmd("syncd", "cat /etc/supervisor/critical_processes"), "program:syncd", "program:syncd\n\nprogram:x")
    assert dut.table("syncd").critical_parse_ok is False


def test_trailing_newlines_of_critical_processes_are_not_lines():
    dut = CapturedDut()
    critical = _cmd("syncd", "cat /etc/supervisor/critical_processes")
    dut.set(critical, dut.stdout(critical) + "\n\n")
    assert dut.table("syncd").critical_parse_ok is True


def test_exact_lookup_needs_the_group_prefix():
    result = CapturedDut().table("dhcp_relay")
    grouped = next(p for p in result.processes if p.group == "dhcp-relay")
    assert result.get(grouped.name, bare=False) is None
    assert result.get(grouped.full_name, bare=False) is grouped


def test_pebble_processes_are_ordered_like_supervisorctl():
    names = [p.full_name for p in CapturedDut().table("dhcp_relay").processes]
    assert names == sorted(names)
