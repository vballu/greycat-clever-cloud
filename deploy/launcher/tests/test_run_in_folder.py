"""The wait of a maintenance run for its GreyCat (`in_folder` of run.sh), taken from run.sh as it is, and the stop of
that GreyCat by the watcher (`watched`).

When the lock is lost, the watcher stops the run, and the lock keeper stops the run and GreyCat: GreyCat ends as the
stop signal reaches the run. Bash (5.3, on Linux) may lose the code of a child that ends as a stop signal ends a
`wait`, whatever that wait is for: a later `wait` for GreyCat would then wait for ever, on the `tee` that `guarded`
gives the run. And a `wait` that ends early without the trap having run would let the run forget GreyCat while it
writes, and `forget` would remove it from the protected processes file. The run therefore starts no `wait` while
GreyCat is alive.

That race of bash cannot be placed from outside. These tests replace `wait` instead, by a bash function that plays
what bash does there, and `forget`, by one that writes down a GreyCat forgotten while it runs: what they check does
not depend on the timing of the machine.
"""
import os
import shutil
import signal
import subprocess
import time

from conftest import bash_major
from test_run_writers import FAKE, HERE, TAKEN, function, harness, in_folder_child

# A fake GreyCat that writes until it is stopped, then ends with code CODE, as `greycat defrag` does on TERM (code 0)
GREYCAT = 'sleep 60 & nap=$!; trap "kill $nap; exit CODE" TERM; : > ready; wait $nap; exit CODE'
# What the replaced `wait` plays, before it hands over to bash's own:
#   running  a wait that starts while GreyCat is alive is written down: a stop signal would end it early, and bash may
#            then lose GreyCat's code, so that the next wait for GreyCat never ends;
#   early    the first wait of the run, whatever it waits for, ends with TERM's code, without any signal, once GreyCat
#            writes (10 s at most); the run's pause writes down that it has started.
WAITS = {
    "running": ['wait() {',
                '  if [ -n "${child:-}" ] && alive "$child"; then',
                '    echo "waited for $* while GreyCat $child runs" >> "$DIR/faults"',
                '  fi',
                '  builtin wait "$@"',
                '}'],
    "early": ['wait() {',
              '  if [ -z "$played" ]; then',
              '    played=1',
              '    local end=$(( SECONDS + 10 ))',
              '    until [ -e "$DIR/ready" ] || [ "$SECONDS" -ge "$end" ]; do :; done',
              '    : > "$DIR/played"',
              '    return 143',
              '  fi',
              '  builtin wait "$@"',
              '}',
              'played=""',
              # the pause of the run, written down once it has started, so that the test knows the run goes on
              # (bash 3.2 lets TERM end a run whose pause goes through `command`: the program is named by its path)
              f'sleep() {{ : > "$DIR/paused"; "{shutil.which("sleep")}" "$@"; }}'],
    # not a `wait`: TERM reaches the run as it moves to its folder, before GreyCat has started, from a child of the
    # run (whose parent is the run)
    "before": ['cd() { builtin cd "$@" && sh -c \'kill -TERM "$PPID"\'; }'],
    # not a `wait` either: TERM reaches the run just after its last check before GreyCat starts (the first test of
    # `"$stopped" = 1`, still false), so that the run learns it once GreyCat is being started; each pause of the run
    # writes down whether GreyCat was still alive at its end
    "between": ['checks=""',
                '[() {',
                '  if builtin [ -z "$checks" ] && builtin [ "$*" = "0 = 1 ]" ]; then',
                '    checks=1',
                '    sh -c \'kill -TERM "$PPID"\'',
                '  fi',
                '  builtin [ "$@"',
                '}',
                f'sleep() {{ "{shutil.which("sleep")}" "$@"; ',
                '  if alive "$child"; then echo "pause ended, GreyCat alive"',
                '  else echo "pause ended, GreyCat ended"; fi',
                '} >> "$DIR/pauses"'],
    "none": [],
}


def start(tmp_path, waits, code=0):
    """Starts `in_folder` around the fake GreyCat, as `guarded` runs it (in a subshell of its own, its output to a
    `tee`), with the `wait` of WAITS[waits]. The bash that holds it stands for the launcher: it stays until the test
    closes its input, so that GreyCat's record never finds the launcher dead. Returns that bash."""
    protected = tmp_path / "protected"
    protected.touch()
    script = [
        "set -u",
        f'DIR="{tmp_path}"; PROTECTED="{protected}"; ANNOUNCE=announce; ALIVE="{HERE / "alive.sh"}"',
        'source "$ALIVE"',
        f"WRITER='{in_folder_child()}'",
        function("forget").replace("forget() {", "real_forget() {"),
        'forget() {',
        '  if alive "$1"; then echo "forgot GreyCat $1 while it runs" >> "$DIR/faults"; fi',
        '  real_forget "$1"',
        '}',
        function("in_folder"),
        *WAITS[waits],
        f'in_folder "$DIR" bash -c \'{GREYCAT.replace("CODE", str(code))}\' > >(exec tee -a "$DIR/output") 2>&1 &',
        'echo $! > "$DIR/run.pid"',
        'builtin wait $!',
        'echo $? > "$DIR/run.code"',
        'read -r _',
    ]
    return subprocess.Popen(["bash", "-c", "\n".join(script)], cwd=tmp_path, start_new_session=True,
                            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)


def until(condition, seconds=10):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return condition()


def text(path):
    return path.read_text() if path.exists() else ""


def started(tmp_path):
    """The run's ID and GreyCat's (from the announcement it writes beside its record, which `forget` leaves alone),
    once GreyCat writes."""
    assert until(lambda: (tmp_path / "ready").exists() and text(tmp_path / "run.pid").strip()
                 and text(tmp_path / "announce").split()), \
        f"the fake GreyCat did not start. Faults: {text(tmp_path / 'faults')!r}, output: {text(tmp_path / 'output')!r}"
    return int(text(tmp_path / "run.pid")), int(text(tmp_path / "announce").split()[0])


def finished(tmp_path, holder, line, seconds=10):
    """The faults written down, whether the run had ended within `seconds`, its code, and its output, once it holds
    `line` (written by the `tee`, which may come after the run). The whole group of the bash that holds the run
    (GreyCat and its pause included) is then killed, whatever happened, before its error output is read."""
    ended = until(lambda: (tmp_path / "run.code").exists(), seconds)
    if ended:
        until(lambda: line in text(tmp_path / "output") or text(tmp_path / "faults"), 5)
    try:
        os.killpg(holder.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    holder.wait(timeout=5)
    errors = holder.stderr.read()
    return text(tmp_path / "faults"), ended, text(tmp_path / "run.code").strip(), text(tmp_path / "output"), errors


def test_the_run_never_waits_while_its_greycat_runs(tmp_path):
    """TERM reaches the run while GreyCat writes: GreyCat receives it from the run, and ends. No `wait` of the run
    starts while GreyCat is alive: a stop signal would end it early, bash may then lose GreyCat's code, and the next
    wait for GreyCat would never end. The run collects GreyCat's code once GreyCat has ended."""
    holder = start(tmp_path, "running")
    run, _ = started(tmp_path)
    os.kill(run, signal.SIGTERM)
    line = "told to stop before it finished (exit code 0): it counts as failed"
    faults, ended, code, output, errors = finished(tmp_path, holder, line)
    assert not faults, faults
    assert ended, f"the run never ended. {errors}"
    assert code == "1" and line in output, output


def test_a_wait_that_ends_early_never_lets_the_run_forget_a_greycat_still_writing(tmp_path):
    """The first wait of the run ends with TERM's code, without any signal, while GreyCat writes. The run goes on
    until GreyCat has ended, and keeps it in the protected processes file until then."""
    holder = start(tmp_path, "early")
    run, _ = started(tmp_path)
    # the run has either played the early wait, or paused while GreyCat
    # writes; a run that goes on is told to stop: it stops GreyCat, and only then forgets it
    assert until(lambda: (tmp_path / "played").exists() or (tmp_path / "paused").exists()), \
        f"the run neither waited nor paused. Faults: {text(tmp_path / 'faults')!r}"
    if not (tmp_path / "played").exists():
        os.kill(run, signal.SIGTERM)
    faults, ended, code, output, errors = finished(tmp_path, holder, "told to stop before it finished")
    assert not faults, faults
    assert ended, f"the run never ended. {errors}"
    assert code == "1" and "told to stop before it finished" in output, output


def test_a_stop_signal_received_before_greycat_starts_reaches_greycat(tmp_path):
    """TERM reaches the run before it knows GreyCat's ID: the trap can pass it on to nobody, and GreyCat would write
    until its end, or until the stop bound. A run told to stop by then does not start GreyCat."""
    holder = start(tmp_path, "before")
    # GreyCat's announcement shows at once that it was started; the end of the run shows that it was not
    until(lambda: (tmp_path / "run.code").exists() or (tmp_path / "announce").exists(), 5)
    started_anyway = (tmp_path / "announce").exists()
    line = "told to stop before it started: it counts as failed"
    faults, ended, code, output, errors = finished(tmp_path, holder, line, 0 if started_anyway else 5)
    assert not started_anyway, f"GreyCat was started. Output: {output!r}"
    assert not faults, faults
    assert ended, f"the run went on: the stop never reached GreyCat. {errors}"
    assert code == "1" and line in output, output


def test_a_stop_signal_received_as_greycat_starts_reaches_greycat(tmp_path):
    """TERM reaches the run between its last check and GreyCat's ID: the run passes it on as soon as it knows the ID,
    and once more after its first pause. Bash 3.2 loses the first one (the child has just been started), and the
    second one stops GreyCat; under later versions, GreyCat has ended before the run's first pause ends."""
    holder = start(tmp_path, "between")
    line = "told to stop before it finished"
    faults, ended, code, output, errors = finished(tmp_path, holder, line, 8)
    pauses = text(tmp_path / "pauses").splitlines()
    assert not faults, faults
    assert ended, f"the run went on: the stop never reached GreyCat. Pauses: {pauses}. {errors}"
    assert code == "1" and line in output, output
    if bash_major() >= 4:
        assert "pause ended, GreyCat alive" not in pauses[:1], f"GreyCat outlived the run's first pause: {pauses}"


def test_greycat_is_never_forgotten_while_it_runs_when_the_keeper_stops_the_run_and_greycat(tmp_path):
    """The guarantee: no second writer while GreyCat lives. The lock keeper stops the run and GreyCat in one command,
    as `stop_writers` does, eight times over. GreyCat leaves the protected processes file only once it has ended, the
    run always ends, and it gives GreyCat's own code (7 here)."""
    for turn in range(8):
        folder = tmp_path / str(turn)
        folder.mkdir()
        holder = start(folder, "none", code=7)
        run, greycat = started(folder)
        os.kill(run, signal.SIGTERM)
        os.kill(greycat, signal.SIGTERM)
        line = "(exit code 7)"
        faults, ended, code, output, errors = finished(folder, holder, line)
        assert not faults, f"turn {turn}: {faults}"
        assert ended, f"turn {turn}: the run never ended. {errors}"
        assert code == "1" and line in output, f"turn {turn}: {output}"


# The maintenance run of the two tests below: a child of the bash that stands for the launcher, as `guarded` makes it,
# so that the launcher's parent check (`slay`) lets the watcher kill it. Its exit code is written down once it ends.
RUN = 'tail -f /dev/null & run=$!; trap \'builtin kill -KILL "$run" 2>/dev/null\' EXIT; '
RUN_CODE = 'wait "$run"; echo "run code $?"'


def test_the_watcher_that_sees_the_lock_taken_kills_greycat_itself(tmp_path):
    """Another instance has taken the lock. The watcher of a maintenance run kills the run, and GreyCat itself, as the
    keeper stops them: GreyCat ends at once, without waiting for the run's pause to pass the signal on. KILL, not TERM:
    the other instance may already be writing. Here GreyCat is the simulated ID FAKE, and the lock bears another
    instance's name."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("lock.sh", "alive.sh"):
        shutil.copy(HERE / name, scripts / name)
    keeper = subprocess.Popen(["tail", "-f", "/dev/null"])
    try:
        body = (f'{RUN}{TAKEN}'
                f'holder={keeper.pid}; printf "%s\\n" "$run" {FAKE} > "$PROTECTED"; '
                f'( watched "$run" "stopping the maintenance run" ); echo done; {RUN_CODE}')
        done, signals = harness(tmp_path, body, fake=True)
        assert done.returncode == 0 and "done" in done.stdout, done.stderr
        assert "lock lost: stopping the maintenance run" in done.stderr, done.stderr
        assert "killed at once (KILL)" in done.stderr, done.stderr
        assert signals == ["-KILL alive"], f"signals sent to GreyCat: {signals}; said: {done.stderr}"
        assert f"run code {128 + signal.SIGKILL}" in done.stdout, done.stdout
    finally:
        keeper.kill()
        keeper.wait()


def test_the_watcher_reads_the_protected_processes_again_before_its_stop(tmp_path):
    """GreyCat records itself after the watcher's last reading of the protected processes file, just before the watcher
    sees the lock taken: the watcher reads the file again before its stop, and stops that GreyCat too. Here GreyCat (the
    simulated ID FAKE) is recorded by the lock check itself, a `lock.sh` that writes it, then runs the real one."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    shutil.copy(HERE / "lock.sh", scripts / "real-lock.sh")
    shutil.copy(HERE / "alive.sh", scripts / "alive.sh")
    (scripts / "lock.sh").write_text(f'#!/usr/bin/env bash\necho {FAKE} >> "{tmp_path / "protected"}"\n'
                                     'exec bash "$(dirname "$0")/real-lock.sh" "$@"\n')
    (scripts / "lock.sh").chmod(0o755)
    keeper = subprocess.Popen(["tail", "-f", "/dev/null"])
    try:
        body = (f'{RUN}{TAKEN}'
                f'holder={keeper.pid}; echo "$run" > "$PROTECTED"; '
                f'( watched "$run" "stopping the maintenance run" ); echo done; {RUN_CODE}')
        done, signals = harness(tmp_path, body, fake=True)
        assert done.returncode == 0 and "done" in done.stdout, done.stderr
        assert signals == ["-KILL alive"], f"signals sent to GreyCat: {signals}; said: {done.stderr}"
        assert f"run code {128 + signal.SIGKILL}" in done.stdout, done.stdout
    finally:
        keeper.kill()
        keeper.wait()
