"""Track new provider work and locally verifiable activity from a running shell tool."""

from pathlib import Path
import time


class ProcessActivity:
    """Sample CPU and storage reads from descendants of the owned provider."""

    def __init__(self, pid, *, skip_depth=0):
        self.pid = pid
        self.skip_depth = skip_depth
        self.previous = self.snapshot()
        self.excluded = set(self.previous)
        self.next_sample = time.monotonic() + 5

    def snapshot(self):
        if type(self.pid) is not int:
            return {}
        children = {}
        for path in Path("/proc").glob("[0-9]*/stat"):
            try:
                fields = path.read_text().rpartition(") ")[2].split()
                if fields[0] in {"X", "Z"}:
                    continue
                pid = int(path.parent.name)
                children.setdefault(int(fields[1]), []).append(
                    (pid, int(fields[19]), int(fields[11]) + int(fields[12])))
            except (OSError, ValueError, IndexError):
                continue
        sample = {}
        pending = [(self.pid, 0)]
        while pending:
            parent, depth = pending.pop()
            for pid, started, cpu in children.get(parent, ()):
                pending.append((pid, depth + 1))
                if depth < self.skip_depth:
                    continue
                try:
                    reads = next(
                        int(line.split()[1]) for line in Path(f"/proc/{pid}/io").read_text().splitlines()
                        if line.startswith("read_bytes:"))
                except (OSError, ValueError, StopIteration, IndexError):
                    reads = 0
                sample[pid, started] = cpu, reads
        return sample

    def advance(self):
        now = time.monotonic()
        if now < self.next_sample:
            return False, False
        self.next_sample = now + 5
        current = self.snapshot()
        shared = (current.keys() & self.previous.keys()) - self.excluded
        cpu = any(current[key][0] > self.previous[key][0] for key in shared)
        reads = any(current[key][1] > self.previous[key][1] for key in shared)
        self.previous = current
        return cpu, reads


class TurnProgress:
    def __init__(self, budget, activity):
        self.budget = budget
        self.activity = activity
        self.commands = {}
        self.completed = set()
        self.tool_calls = {}
        self.last_operation_evidence = None

    def start_command(self, item_id, evidence):
        if not isinstance(item_id, str) or item_id in self.completed or item_id in self.commands:
            return
        if self.budget.progress_key("command_completed", evidence) in self.budget.seen:
            return
        if not self.commands:
            self.last_operation_evidence = time.monotonic()
        self.commands[item_id] = evidence

    def complete(self, item_id, kind=None, evidence=None):
        if not isinstance(item_id, str) or item_id in self.completed:
            return
        self.completed.add(item_id)
        command = self.commands.pop(item_id, None)
        if kind == "command_completed" and evidence is None:
            evidence = command
        if kind and evidence and self.budget.progress(kind, evidence):
            self.last_operation_evidence = time.monotonic()

    def sample(self):
        if not self.commands:
            return
        cpu, reads = self.activity.advance()
        now = time.monotonic()
        # A spin loop consumes CPU too. Renew the CPU-only allowance on storage
        # reads or another distinct completion. Waiting children and output do
        # not provide evidence by themselves.
        if reads:
            self.last_operation_evidence = now
        if reads or (cpu and now - self.last_operation_evidence < 3600):
            self.budget.active_command()
