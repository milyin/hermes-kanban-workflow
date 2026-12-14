"""Report installer subprocess stages without replaying their output."""
# Copyright (c) 2026

import re
import subprocess
import sys
import time


FAILURES = (
    (rb"no space left on device|disk quota exceeded", "Free disk space in the installation directory."),
    (rb"authentication failed|permission denied \(publickey|could not read (username|password)|"
     rb"repository not found|access denied|(?:error|status)[: ]+(?:401|403)\b",
     "Check credentials and access to the repository or package index."),
    (rb"certificate[ _]verify[ _]failed|ssl certificate|certificate verification",
     "Check TLS certificates and proxy settings."),
    (rb"could not resolve|failed to connect|connection (?:reset|refused|timed out)|"
     rb"temporary failure in name resolution|network is unreachable|read timed out",
     "Check the network connection and proxy settings."),
    (rb"no matching distribution found|could not find a version that satisfies|resolutionimpossible|"
     rb"conflicting dependencies",
     "Check the package index, dependency versions, and Python version."),
    (rb"ensurepip is not available|no module named (?:venv|ensurepip|pip)\b",
     "Install Python with venv and pip support."),
    (rb"permission denied|read-only file system", "Check write permissions in the installation directory."),
)
PHASES = (
    (rb"enumerating objects|receiving objects|resolving deltas", "Git object transfer"),
    (rb"preparing the isolated hermes runtime|installing python dependencies", "Hermes runtime preparation"),
    (rb"\bcollecting |\busing cached ", "Python package resolution"),
    (rb"installing collected packages|successfully installed", "Python package installation"),
)


class InstallStageError(RuntimeError):
    def __init__(self, stage, returncode, cause):
        self.status = 128 - returncode if returncode < 0 else returncode
        super().__init__(f"{stage} failed (exit {self.status}). {cause}")


def progress(message):
    print(message, file=sys.stderr, flush=True)


def matching_failures(output):
    line = output.lower()
    return (index for index, (pattern, _) in enumerate(FAILURES) if re.search(pattern, line))


def failure_cause(matches, fallback):
    index = min(matches, default=None)
    return fallback if index is None else FAILURES[index][1]


def run_stage(stage, purpose, command, *, fallback, verbose=False, **options):
    progress(f"{stage} {purpose}.")
    started = time.monotonic()
    size = 0
    causes = set()
    phases = set()
    try:
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **options) as child:
            # Cap each read even if a child emits a long record without newlines.
            for output in iter(lambda: child.stdout.readline(8192), b""):
                size += len(output)
                causes.update(matching_failures(output))
                if verbose:
                    line = output.lower()
                    phases.update(label for pattern, label in PHASES if re.search(pattern, line))
            status = child.wait()
    except OSError as error:
        raise InstallStageError(stage, 1, f"{error.strerror or 'Could not run the subprocess'}. {fallback}") from None
    if verbose:
        progress(f"  Exit {status} after {time.monotonic() - started:.1f}s, {size} bytes of child output withheld.")
        if phases:
            progress(f"  Observed {', '.join(sorted(phases))}.")
    if status:
        raise InstallStageError(stage, status, failure_cause(causes, fallback))
