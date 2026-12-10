"""A fake DUT that answers the commands of container_processes with output captured on vs images.

data/container_processes/<image>/<container>.yaml lists every command read_process_tables() ran for that
container, in order, with its exit code and raw stdout.
"""
import importlib.util
from pathlib import Path

import yaml

COMMON = Path(__file__).resolve().parents[2]
DATA = Path(__file__).resolve().parent / "data" / "container_processes"
ROCK = DATA / "rock-7a081af43c-t0"
DOCKERFILE = DATA / "dockerfile-7a081af43c-t0"


def load_container_processes():
    spec = importlib.util.spec_from_file_location("container_processes",
                                                  COMMON / "helpers" / "container_processes.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cp = load_container_processes()


def containers(image=ROCK):
    return sorted(path.stem for path in image.glob("*.yaml"))


class CapturedDut:
    """run(cmds) gives the captured (rc, stdout) of each command; a command never captured fails as docker exec does."""

    def __init__(self, image=ROCK):
        self.outputs, self.inspect, self.batches = {}, {}, []
        for path in sorted(image.glob("*.yaml")):
            for record in yaml.safe_load(path.read_text()):
                if record["cmd"].startswith("docker inspect "):
                    self.inspect[path.stem] = record["stdout"]
                else:
                    self.outputs[record["cmd"]] = (record["rc"], record["stdout"])

    def run(self, cmds):
        self.batches.append(list(cmds))
        return [self.answer(cmd) for cmd in cmds]

    def answer(self, cmd):
        if cmd.startswith("docker inspect "):
            names = cmd.rsplit('" ', 1)[1].split()
            found = [self.inspect[name] for name in names if name in self.inspect]
            return (0 if len(found) == len(names) else 1), "".join(found)
        return self.outputs.get(cmd, (1, ""))

    def stdout(self, cmd):
        return self.outputs[cmd][1]

    def set(self, cmd, stdout, rc=0):
        self.outputs[cmd] = (rc, stdout)

    def edit(self, cmd, old, new):
        rc, stdout = self.outputs[cmd]
        assert old in stdout, (cmd, old)
        self.outputs[cmd] = (rc, stdout.replace(old, new, 1))

    def remove(self, container):
        self.inspect.pop(container)

    def tables(self, names=None, allow_bare_critical=False):
        return cp.read_process_tables(names or sorted(self.inspect), self.run, allow_bare_critical)

    def table(self, name, allow_bare_critical=False):
        return self.tables([name], allow_bare_critical)[name]
