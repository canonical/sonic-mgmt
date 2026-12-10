"""critical_process_status() against the supervisorctl parser it replaced, on real command output.

Run from the repo root with::

    python3 -m pytest --noconftest --confcutdir=tests/common/unit_tests \
        tests/common/unit_tests/helpers/unit_test_container_processes_parity.py -v

data/container_processes/dockerfile-7a081af43c-t0 holds the raw output of every command read_process_tables()
runs, for every running container of the Dockerfile build of sonic-buildimage 202605_resolute 7a081af43c, on a
VM after `config load_minigraph` with sonic-config-engine's t0-sample-graph.xml.
SonicHost.parse_service_status_and_critical_process() is the supervisorctl parser from before the change, kept
unchanged.
"""
import ast
import importlib.util
import re
from pathlib import Path

import pytest

# the old parser passes re.split's maxsplit positionally
pytestmark = pytest.mark.filterwarnings("ignore:'maxsplit' is passed as positional argument:DeprecationWarning")

_spec = importlib.util.spec_from_file_location("captured_dut", Path(__file__).resolve().parent / "captured_dut.py")
captured_dut = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(captured_dut)
cp = captured_dut.cp
CapturedDut = captured_dut.CapturedDut
DOCKERFILE = captured_dut.DOCKERFILE


def _old_parser():
    tree = ast.parse((captured_dut.COMMON / "devices" / "sonic.py").read_text())
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "SonicHost")
    func = next(n for n in cls.body if isinstance(n, ast.FunctionDef)
                and n.name == "parse_service_status_and_critical_process")
    namespace = {"re": re}
    exec(compile(ast.Module(body=[func], type_ignores=[]), "sonic.py", "exec"), namespace)
    return namespace["parse_service_status_and_critical_process"]


OLD = _old_parser()
CONTAINERS = captured_dut.containers(DOCKERFILE)


def _status_cmd(container):
    return "docker exec {} supervisorctl status".format(container)


def _both(dut, container):
    table = dut.table(container)
    # Ansible's shell module strips trailing newlines before splitting stdout into lines
    lines = dut.stdout(_status_cmd(container)).rstrip("\r\n").splitlines()
    old = OLD(None, service_result={"stdout_lines": lines},
              critical_group_list=table.critical_groups, critical_process_list=table.critical_programs)
    return cp.critical_process_status(table), old


@pytest.mark.parametrize("container", CONTAINERS)
def test_supervisord_status_matches_the_old_parser(container):
    new, old = _both(CapturedDut(DOCKERFILE), container)
    assert new == old


@pytest.mark.parametrize("container", CONTAINERS)
def test_supervisord_status_matches_the_old_parser_with_a_critical_program_exited(container):
    dut = CapturedDut(DOCKERFILE)
    running = cp.critical_process_status(dut.table(container))["running_critical_process"]
    if not running:
        pytest.skip("no running critical program")
    status = _status_cmd(container)
    dut.set(status, re.sub(r"^({}\s+)RUNNING\s+pid \d+, uptime \S+".format(re.escape(running[0])),
                           r"\1EXITED    Nov 10 09:07 PM", dut.stdout(status), count=1, flags=re.M), rc=3)
    new, old = _both(dut, container)
    assert new == old
    assert running[0] in new["exited_critical_process"]


@pytest.mark.parametrize("state", ["STOPPING", "UNKNOWN"])
def test_states_the_old_parser_did_not_list_still_fail_the_container(state):
    dut = CapturedDut(DOCKERFILE)
    status = _status_cmd("syncd")
    # supervisorctl pads the state column, so the old parser's three-way split also holds
    dut.set(status, dut.stdout(status) + "{:<32} {:<10} \n".format("x", state), rc=3)
    new, old = _both(dut, "syncd")
    assert new == old
    assert new["status"] is False


def test_supervisord_groups_on_the_t0_config():
    table = CapturedDut(DOCKERFILE).table("dhcp_relay")
    assert {p.group for p in table.processes if p.group} >= {"dhcp-relay"}
    assert all(p.full_name == "{}:{}".format(p.group, p.name) for p in table.processes if p.group)


# The critical_processes parsing of 36c29fc, which the change replaced: the per-service path
# (get_critical_group_and_process_lists) fails on a bad line, the batch path (critical_group_process) skips it.
def _old_critical_per_service(lines):
    groups, programs = [], []
    for line in lines:
        line_info = line.strip().split(':')
        if len(line_info) != 2:
            return groups, programs, False
        key, value = line_info[0].strip(), line_info[1].strip()
        if key == "group" and value:
            groups.append(value)
        elif key == "program" and value:
            programs.append(value)
        else:
            return groups, programs, False
    return groups, programs, True


def _old_critical_batch(lines):
    groups, programs = [], []
    for line in lines:
        line_info = line.strip().split(':')
        if len(line_info) == 2:
            key, value = line_info[0].strip(), line_info[1].strip()
            if key == "group" and value:
                groups.append(value)
            elif key == "program" and value:
                programs.append(value)
    return groups, programs


def _captured_critical_files():
    files = set()
    for image in (captured_dut.ROCK, DOCKERFILE):
        dut = CapturedDut(image)
        files |= {stdout for cmd, (rc, stdout) in dut.outputs.items()
                  if rc == 0 and cmd.endswith(" cat /etc/supervisor/critical_processes")}
    return sorted(files)


CRAFTED_CRITICAL = ["program:a\nbogus\nprogram:b\n", "# comment\nprogram:a\n", "foo:bar\nprogram:a\n",
                    "program:\nprogram:a\n", "program:a\n\nprogram:b\n", "group:g:x\n", "", "program:a\n\n\n"]


@pytest.mark.parametrize("content", _captured_critical_files() + CRAFTED_CRITICAL)
def test_critical_processes_parsing_matches_36c29fc(content):
    dut = CapturedDut(DOCKERFILE)
    dut.set("docker exec syncd cat /etc/supervisor/critical_processes", content)
    table = dut.table("syncd")
    # 36c29fc read the file with the shell module, whose stdout_lines lose the trailing newlines
    lines = content.rstrip("\r\n").splitlines()
    groups, programs, succeeded = _old_critical_per_service(lines)
    assert table.critical_parse_ok is succeeded
    if succeeded:
        assert (table.critical_groups, table.critical_programs) == (groups, programs)
    assert (table.critical_groups, table.critical_programs) == _old_critical_batch(lines)
