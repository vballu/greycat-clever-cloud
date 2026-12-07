"""Runs the shell blocks of a walkthrough document as written, in a fresh copy of the repository.

`scripts/test_local_walkthrough.py` runs section 2 of `extensions/sparql/docs/deployment.md` with it, and
`scripts/test_walkthrough.py` tests it.

A walkthrough block is a ```bash block whose opening fence immediately follows a marker line:

    <!-- walkthrough -->
    <!-- walkthrough timeout=600 -->
    <!-- walkthrough machine="Linux x86_64" timeout=600 -->

`timeout` is the time the block is given, in seconds (120 by default, from 1 to 3,600). `machine` limits the block to
one kind of machine, written as `uname -s` and `uname -m` print it, separated by a space ("Linux x86_64",
"Darwin arm64"). A machine that no block names, when some do, is refused before anything runs.
The comment lines that end a block (`# ...`) are its expected output: a block never ends with a plain comment. The
non-empty lines of the output, standard output and error together, trailing spaces removed, must match them one for
one, in order, with the same count; `...` stands for any text. A block without such lines is checked by its exit
code only.

The walkthrough is one section of the document (`section`, the start of its heading), down to the next heading of the
same level or higher. Inside it, every code block carries a marker, unless its language is one that is never run
(`NOT_PLAYED`): a command added without a marker would never run. A marker outside the section is refused, and so is
a document without any walkthrough block.

The blocks run one after the other in a single `bash`, as a reader runs them in one terminal: variables, functions,
the current folder and background processes carry over. The shell runs with `set -eE -o pipefail`: the first command
that fails stops the walkthrough, and the failure names it. Each block reads its standard input from /dev/null.
The copy holds the files that git tracks or would add (`git ls-files --cached --others --exclude-standard`), as they
are in the working tree: nothing built, nothing installed. `HOME` is a new empty folder, and the environment holds
only what a fresh terminal needs (`KEPT`): no GreyCat, bridge or platform setting goes through, and no proxy.
The shell is not interactive: job control and a terminal attached to background processes, as a reader has them, are
not covered.

Whatever happens, the processes started by the walkthrough are stopped (TERM, then KILL after `STOP_SECONDS`), and the
copy is removed; a copy that cannot be removed is a failure. Processes still running after the last block, which
should have stopped them, are a failure.
"""
import os
import queue
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_TIMEOUT = 120
MAX_TIMEOUT = 3600
# the time the processes left at the end are given to stop after TERM, before KILL
STOP_SECONDS = 60
# the time the processes are given to exit on their own after the last block, before they count as left behind
SETTLE_SECONDS = 10
MARKER = re.compile(r'<!--\s*walkthrough((?:\s+[a-z]+=(?:"[^"]*"|[^\s"]+))*)\s*-->')
ATTRIBUTE = re.compile(r'([a-z]+)=(?:"([^"]*)"|([^\s"]+))')
WILDCARD = "..."
# the code block languages that a walkthrough shows without running them
NOT_PLAYED = ("mermaid", "text", "json", "turtle", "sparql")
# what a fresh terminal has, and nothing else; RUSTUP_HOME and CARGO_HOME default to the real HOME (see `environment`)
KEPT = ("PATH", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "USER", "LOGNAME", "SHELL", "TERM", "RUSTUP_HOME",
        "CARGO_HOME", "SSL_CERT_FILE", "SSL_CERT_DIR", "VERIFY_STEP_MARK")
LOG_LINES = 30


class WalkthroughError(Exception):
    """A walkthrough that cannot be read, or whose block failed: the message says which, and why."""


@dataclass
class Block:
    line: int  # the line of the opening fence in the document, from 1
    text: str
    timeout: int = DEFAULT_TIMEOUT
    machine: str = ""
    expected: list = field(default_factory=list)


def read_blocks(text, name="document", section=None):
    """The walkthrough blocks of a document, in order. `section` is the start of the heading of the walkthrough section
    ("## 2. "); without it, the whole document is the walkthrough."""
    lines = text.splitlines()
    if section is not None and not any(line.startswith(section) for line in lines):
        raise WalkthroughError(f"{name}: no walkthrough section (a heading that starts with {section!r})")
    blocks, i = [], 0
    inside, level = section is None, 0
    while i < len(lines):
        stripped = lines[i].strip()
        heading = re.match(r"(#+) ", lines[i])
        if heading and section is not None:
            if lines[i].startswith(section):
                inside, level = True, len(heading.group(1))
            elif inside and len(heading.group(1)) <= level:
                inside = False
        if stripped.startswith("```"):
            # an unmarked block: inside the walkthrough, only a language that is never run may go without a marker
            fence = i
            i += 1
            while i < len(lines) and lines[i].strip() != "```":
                i += 1
            if i == len(lines):
                raise WalkthroughError(f"{name}, line {fence + 1}: a code block is never closed")
            language = stripped[3:].strip()
            if inside and language not in NOT_PLAYED:
                raise WalkthroughError(f"{name}, line {fence + 1}: a {language or 'plain'} code block of the walkthrough has no "
                                       f"walkthrough marker: add one, or give it a language that is never run "
                                       f"({', '.join(NOT_PLAYED)})")
            i += 1
            continue
        if not stripped.startswith("<!-- walkthrough"):
            i += 1
            continue
        if not inside:
            raise WalkthroughError(f"{name}, line {i + 1}: a walkthrough marker outside the walkthrough section ({section})")
        found = MARKER.fullmatch(stripped)
        if not found:
            raise WalkthroughError(f"{name}, line {i + 1}: malformed walkthrough marker: {stripped}")
        block = Block(line=i + 2, text="")
        for key, quoted, bare in ATTRIBUTE.findall(found.group(1)):
            value = quoted if quoted or bare == "" else bare
            if key == "timeout":
                if not re.fullmatch(r"[1-9][0-9]*", value) or int(value) > MAX_TIMEOUT:
                    raise WalkthroughError(f"{name}, line {i + 1}: timeout must be a whole number of seconds from 1 to {MAX_TIMEOUT}, not {value!r}")
                block.timeout = int(value)
            elif key == "machine":
                if not re.fullmatch(r"\S+ \S+", value):
                    raise WalkthroughError(f"{name}, line {i + 1}: machine must be `uname -s` and `uname -m`, separated by a space, not {value!r}")
                block.machine = value
            else:
                raise WalkthroughError(f"{name}, line {i + 1}: unknown attribute {key!r} of a walkthrough marker (timeout, machine)")
        if i + 1 >= len(lines) or lines[i + 1].strip() != "```bash":
            raise WalkthroughError(f"{name}, line {i + 1}: a walkthrough marker must be followed, on the next line, by a ```bash block")
        end = i + 2
        while end < len(lines) and lines[end].strip() != "```":
            end += 1
        if end == len(lines):
            raise WalkthroughError(f"{name}, line {i + 2}: the walkthrough block is never closed")
        body = lines[i + 2:end]
        if body and re.match(r"#[^\s!]", body[-1]):
            raise WalkthroughError(f"{name}, line {i + 2 + len(body)}: the last line of a walkthrough block, {body[-1]!r}, "
                                   "is neither a command nor an expected output line, which starts with '# '")
        commands = len(body)
        while commands > 0 and (body[commands - 1].startswith("# ") or body[commands - 1] == "#"):
            commands -= 1
        if not any(line.strip() and not line.lstrip().startswith("#") for line in body[:commands]):
            raise WalkthroughError(f"{name}, line {i + 2}: a walkthrough block has no command")
        block.text = "\n".join(body[:commands]) + "\n"
        block.expected = [line[2:].rstrip() for line in body[commands:] if line[2:].strip()]
        blocks.append(block)
        i = end + 1
    if not blocks:
        raise WalkthroughError(f"{name}: no walkthrough block (<!-- walkthrough --> before a ```bash block)")
    return blocks


def matches(expected, actual):
    """`actual` (lines) matches `expected` (lines, where `...` stands for any text within one line), line by line."""
    if len(expected) != len(actual):
        return False
    return all(re.fullmatch(".*".join(re.escape(part) for part in want.split(WILDCARD)), have)
               for want, have in zip(expected, actual))


def this_machine():
    return f"{os.uname().sysname} {os.uname().machine}"


def fresh_copy(root, destination):
    """The files of the working tree that git tracks or would add, copied to `destination`, links kept as links."""
    done = subprocess.run(["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                          capture_output=True, timeout=60)
    if done.returncode != 0:
        raise WalkthroughError(f"{root}: git cannot list the files of the repository: {done.stderr.decode(errors='replace').strip()}")
    listed = done.stdout
    destination.mkdir(parents=True)
    for name in sorted(set(filter(None, listed.decode().split("\0")))):
        source = Path(root) / name
        if not os.path.lexists(source):
            continue  # deleted from the working tree, not yet from the index
        target = destination / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if source.is_symlink():
            os.symlink(os.readlink(source), target)
        elif source.is_dir():
            raise WalkthroughError(f"{name} is a folder in the index (a submodule): the walkthrough copies files only")
        else:
            shutil.copy2(source, target)


def environment(home):
    """The environment of the walkthrough: what a fresh terminal has (`KEPT`), with a new HOME."""
    env = {key: os.environ[key] for key in KEPT if key in os.environ}
    real_home = Path(os.environ.get("HOME", "/nonexistent"))
    # rustup and cargo look for their toolchains and their registry under HOME: the new one is empty
    for key, folder in (("RUSTUP_HOME", ".rustup"), ("CARGO_HOME", ".cargo")):
        if key not in env and (real_home / folder).is_dir():
            env[key] = str(real_home / folder)
    env["HOME"] = str(home)
    return env


def group_alive(group):
    """A process of the group still runs. A zombie does not count: an orphan reparented to a first process that never
    reaps (a container without an init) would otherwise keep the group alive for ever."""
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return bool(group_processes(group))


def wait_group(shell, seconds):
    """True once the process group of `shell` is gone, False if it is still there after `seconds`. The shell is
    reaped on the way: a dead shell not yet reaped would keep its group alive."""
    deadline = time.monotonic() + seconds
    while True:
        shell.poll()
        if not group_alive(shell.pid):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)


def group_processes(group):
    """The processes of the group, zombies left out. The walkthrough reaches only the processes that stay in the
    group of its shell: run.sh and the bridge call neither setsid nor nohup."""
    done = subprocess.run(["ps", "-ax", "-o", "pid=,pgid=,stat=,command="], capture_output=True, text=True, timeout=30)
    return [line.strip()[:200] for line in done.stdout.splitlines()
            if len(line.split()) >= 3 and line.split()[1] == str(group) and not line.split()[2].startswith("Z")]


def stop_group(shell):
    """TERM to the process group of `shell`, then KILL after STOP_SECONDS; returns once it is gone."""
    for sent, patience in ((signal.SIGTERM, STOP_SECONDS), (signal.SIGKILL, 10)):
        shell.poll()
        try:
            os.killpg(shell.pid, sent)
        except ProcessLookupError:
            return
        if wait_group(shell, patience):
            return


def log_tails(home):
    """The end of each log file the walkthrough wrote under its HOME, to read beside a failure."""
    out = []
    for log in sorted(Path(home).rglob("*.log")):
        try:
            lines = log.read_text(errors="replace").splitlines()
        except OSError:
            continue
        out.append(f"--- end of {log.relative_to(home)} ---")
        out.extend(lines[-LOG_LINES:])
    return out


@dataclass
class Played:
    blocks: int  # the blocks run on this machine
    skipped: int  # the blocks of another machine
    installed: str  # extensions/sparql/server/lib/installed of the copy at the end of the walkthrough, or ""


def play(document, root, workdir, name=None, section=None):
    """Runs the walkthrough of `document` (its `section`, see `read_blocks`) in a fresh copy of `root`, inside
    `workdir` (created, then removed)."""
    document = Path(document)
    name = name or document.name
    blocks = read_blocks(document.read_text(), name, section)
    machines = {block.machine for block in blocks if block.machine}
    machine = this_machine()
    if machines and machine not in machines:
        raise WalkthroughError(f"{name}: the walkthrough is written for {', '.join(sorted(machines))}; this machine is {machine}")
    for tool in ("bash", "git", "ps"):
        if shutil.which(tool) is None:
            raise WalkthroughError(f"{tool} not found (PATH: {os.environ.get('PATH', '')}): the walkthrough cannot run")
    workdir = Path(workdir)
    copy, home, scripts = workdir / "repository", workdir / "home", workdir / "blocks"
    shell = error = None
    try:
        fresh_copy(root, copy)
        home.mkdir(parents=True)
        scripts.mkdir()
        shell = subprocess.Popen(["bash", "--noprofile", "--norc"], cwd=copy, env=environment(home),
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 start_new_session=True)
        lines = queue.Queue()

        def read():
            for raw in shell.stdout:
                lines.put(raw.decode("utf-8", errors="replace").rstrip("\r\n"))
            lines.put(None)

        threading.Thread(target=read, daemon=True).start()
        nonce = os.urandom(8).hex()
        done, failed = f"walkthrough-{nonce}-done", f"walkthrough-{nonce}-failed"
        # The ERR trap names the failing command; errexit then stops the shell. Its line goes to standard error, so
        # that a failure inside $(...) is not swallowed by the substitution.
        trap = f"printf '\\n%s %s %s\\n' {failed} \"$LINENO\" \"$BASH_COMMAND\" >&2"
        send(shell, f"set -eE -o pipefail\ntrap {shlex.quote(trap)} ERR\n")
        played = skipped = 0
        for number, block in enumerate(blocks, 1):
            if block.machine and block.machine != machine:
                skipped += 1
                continue
            script = scripts / f"{number:02d}.sh"
            script.write_text(block.text)
            send(shell, f"source {shlex.quote(str(script))} < /dev/null\nprintf '\\n%s\\n' {done}\n")
            output, failures = [], []
            ended = wait_block(shell, lines, time.monotonic() + block.timeout, done, failed, output, failures)
            output = [line.rstrip() for line in output if line.strip()]
            # A command that fails inside $(...) is seen by the ERR trap, but errexit does not stop the shell there
            # (bash applies it inside a substitution only under `inherit_errexit`, which bash 3.2 lacks): it fails too.
            if ended == "done" and failures:
                ended = "failed"
            if ended == "done" and (not block.expected or matches(block.expected, output)):
                played += 1
                continue
            raise WalkthroughError(failure(name, block, ended, output, failures, shell, home, script))
        send(shell, "exit 0\n")
        shell.stdin.close()
        try:
            shell.wait(timeout=30)
        except subprocess.TimeoutExpired:
            raise WalkthroughError(f"{name}: the shell did not exit after the last block") from None
        if not wait_group(shell, SETTLE_SECONDS):
            left = group_processes(shell.pid)
            raise WalkthroughError(f"{name}: processes still running after the last block, which should stop them "
                                   "(stopped now):\n  " + "\n  ".join(left))
        installed = copy / "extensions" / "sparql" / "server" / "lib" / "installed"
        return Played(played, skipped, installed.read_text() if installed.is_file() else "")
    except BaseException as caught:
        error = caught
        raise
    finally:
        if shell is not None:
            stop_group(shell)
            if shell.poll() is None:
                shell.kill()
            shell.wait(timeout=30)
        left = remove(workdir)
        if left:
            # never swallowed: alone, the failed clean-up is the failure; after another failure, it is added to it
            if error is None:
                raise WalkthroughError(left)
            error.add_note(left)


def remove(folder):
    """Removes `folder`; returns what went wrong, or an empty text."""
    problems = []
    if not os.path.lexists(folder):
        return ""
    shutil.rmtree(folder, onexc=lambda _function, path, exception: problems.append(f"{path}: {exception}"))
    if not problems and not os.path.lexists(folder):
        return ""
    return f"the copy of the walkthrough could not be removed, {folder} is left on the machine:\n  " + "\n  ".join(problems[:10])


def wait_block(shell, lines, deadline, done, failed, output, failures):
    """Reads the output of the running block into `output` and `failures` until it ends: "done" (its last command
    passed), "exit" (the shell stopped) or "timeout"."""
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "timeout"
        try:
            line = lines.get(timeout=min(remaining, 0.5))
        except queue.Empty:
            if shell.poll() is None:
                continue
            # The shell has stopped, but a process it left may still hold its output open: what is already written
            # is read for one more second, then the block ends.
            line = drain(lines)
        if line is None:
            return "exit"
        if line == done:
            return "done"
        if line.startswith(failed + " "):
            failures.append(line[len(failed) + 1:])
        else:
            output.append(line)


def drain(lines):
    try:
        return lines.get(timeout=1)
    except queue.Empty:
        return None


def send(shell, text):
    try:
        shell.stdin.write(text.encode())
        shell.stdin.flush()
    except BrokenPipeError:
        pass  # the shell has stopped: the reader sees the end of its output


def failure(name, block, ended, output, failures, shell, home, script):
    """The message of a failed block: the failing command first, then the block, its output and the logs."""
    where = f"{name}, line {block.line}"
    if ended == "timeout":
        first = f"{where}: the block did not finish within {block.timeout} s"
    elif ended == "exit":
        code = shell.wait(timeout=30)
        command = ""
        for item in reversed(failures):
            number, _, text = item.partition(" ")
            if not text.startswith(f"source {shlex.quote(str(script))}"):
                command = f", line {block.line + int(number)}: `{text}`" if number.isdigit() else f": `{text}`"
                break
        first = f"{name}{command or ', line ' + str(block.line)} failed (the shell stopped, exit code {code})"
    elif ended == "failed":
        commands = ", ".join(f"`{item.partition(' ')[2]}`" for item in failures)
        first = f"{where}: {commands} failed inside a substitution, which the shell did not stop on"
    else:
        first = (f"{where}: the output differs from the one the document shows "
                 "(the '# ' lines that end a block are its expected output)")
    parts = [first, "block:"]
    parts += ["  " + line for line in block.text.splitlines()]
    if ended == "done":
        parts.append("expected output:")
        parts += ["  " + line for line in block.expected]
    parts.append("output:" if output else "output: none")
    parts += ["  " + line for line in output[-100:]]
    if failures:
        parts.append("failing commands, innermost first, with their line in the script of the block that defines them:")
        parts += ["  " + line for line in failures]
    parts += log_tails(home)
    return "\n".join(parts)
