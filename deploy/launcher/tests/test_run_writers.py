"""The launcher's record of what writes to the storage: `recall`, `ended`, `watched`, `left_behind` and the record that
the child of a maintenance run writes before it becomes GreyCat.

These functions are run on their own, taken from run.sh as they are, in a bash that defines only the variables they
read. A whole launch cannot place a process ID reused between two reads, nor a record that fails while the next one
succeeds; here, a process ID that ends and is reused at once is played by a fake `alive` and a fake `kill`, which keep
the fake process's state in a file. Every signal sent to that ID is written down with the state it found.
"""
import concurrent.futures
import os
import re
import signal
import subprocess
import time
from pathlib import Path

import pytest

from conftest import bash_major, lease_command, mark_of, released
from test_run import alive_pid, long_pauses, recorded_pauses, wait_for

HERE = Path(__file__).resolve().parents[1]  # the launcher folder, deploy/launcher
RUN = HERE / "run.sh"
# an ID that only the fake `alive` and the fake `kill` answer for
FAKE = "999999"


def function(name):
    """The text of the function `name` in run.sh."""
    return body_of(RUN.read_text(), name)


def body_of(text, name):
    """The text of the function `name` in `text`, from `name() {` to its closing brace at the start of a line."""
    lines = text.splitlines()
    start = lines.index(f"{name}() {{")
    return "\n".join(lines[start:lines.index("}", start) + 1])


def harness(tmp_path, body, *, fake=False, launcher_dead=False, errexit=False, clock=None, stderr=None):
    """Runs `body` in a bash that holds the functions of run.sh about writers, with every variable they read set.
    With `fake`, the ID FAKE is a process that `alive` and `kill` simulate: "alive" until it receives TERM, then
    "dying", seen ended by the next `alive`, and from that moment on "reused" by another process, until KILL. KILL
    ends it at once, alive or reused.
    With `errexit`, the bash runs under `set -euo pipefail`, as the launcher does (`release` and its `ended`).
    With `clock`, a file the test moves stands for the forward-only clock (LOCK_CLOCK, alive.sh).
    With `stderr`, the bash writes its errors there and its output nowhere: `done.stdout` and `done.stderr` are None."""
    protected = tmp_path / "protected"
    protected.touch()
    script = [
        "set -euo pipefail" if errexit else "set -u",
        *([f'LOCK_CLOCK="{clock}"'] if clock else []),
        f'source "{HERE / "alive.sh"}"',
        'eval "real_$(declare -f alive)"',
        f'PROTECTED="{protected}"; RENEWED="{tmp_path / "renewed"}"; LOCK="{tmp_path / "instance.lock"}"; STOP_MAX=1; LOCK_LIFE=90; holder=""; server=""',
        f'FAKE={FAKE}; STATE="{tmp_path / "state"}"; SIGNALS="{tmp_path / "signals"}"',
        'echo alive > "$STATE"; : > "$SIGNALS"',
    ]
    if fake:
        script += [
            'alive() {',
            '  if [ "$1" = "$FAKE" ]; then',
            '    case "$(cat "$STATE")" in',
            '      alive|reused) return 0 ;;',
            '      dying) echo reused > "$STATE"; return 1 ;;',
            '      *) return 1 ;;',
            '    esac',
            '  fi',
            f'  if [ "$1" = "$$" ] && [ "{int(launcher_dead)}" = 1 ]; then return 1; fi',
            '  real_alive "$1"',
            '}',
            'kill() {',
            '  if [ "${2:-}" = "$FAKE" ]; then',
            '    echo "$1 $(cat "$STATE")" >> "$SIGNALS"',
            '    case "$1 $(cat "$STATE")" in',
            '      "-TERM alive") echo dying > "$STATE" ;;',
            '      "-KILL alive"|"-KILL reused") echo ended > "$STATE" ;;',
            '    esac',
            '    return 0',
            '  fi',
            '  builtin kill "$@"',
            '}',
        ]
    script += [function(name) for name in ("parent_of", "launcher_alive", "slay", "rescue", "recall", "forget",
                                           "left_behind", "ended", "overtaken", "clock_lost", "begun", "elapsed",
                                           "renew", "renewed_at", "unrenewed", "watched", "within")]
    # the bash that runs the body stands for the launcher, with its start time read as run.sh reads its own, and the
    # date of the last heartbeat that succeeded as the acquisition leaves it (`renewed_at`)
    script += ['started_at "$$"; LAUNCHER_STARTED="$started"; writers=""; gone=" "; clock_said=0; '
               'clock; echo "$clock_now" > "$RENEWED"', body]
    if stderr is None:
        done = subprocess.run(["bash", "-c", "\n".join(script)], cwd=tmp_path, capture_output=True, text=True, timeout=20)
    else:
        done = subprocess.run(["bash", "-c", "\n".join(script)], cwd=tmp_path, stdout=subprocess.DEVNULL, stderr=stderr,
                              timeout=20)
    signals = (tmp_path / "signals").read_text().splitlines()
    return done, signals


def test_an_id_waited_for_by_ended_is_never_stopped_again_when_reused(tmp_path):
    """`release` waits for GreyCat (`ended`), then calls `left_behind`, which
    reads the protected processes file again: GreyCat's ID is still in it. Reused by another process within those few
    milliseconds, it would receive TERM, then KILL. `ended` therefore drops the ID it has waited for (`gone`)."""
    done, signals = harness(tmp_path, f'printf "%s\\n" {FAKE} > "$PROTECTED"; ended {FAKE}; left_behind; echo "left: $writers"', fake=True)
    assert done.returncode == 0, done.stderr
    assert signals == ["-TERM alive"], f"signals sent to the ID: {signals}; said: {done.stderr}"


def test_an_id_waited_for_by_the_watcher_is_never_stopped_again_when_reused(tmp_path):
    """The watcher's side. Launcher and keeper dead, the watcher stops GreyCat,
    waits for it to end, then calls `left_behind`: the same reread of the file, and the same reused ID stopped. The
    watcher therefore drops the ID it has waited for before calling `left_behind`."""
    done, signals = harness(tmp_path, f'printf "%s\\n" {FAKE} > "$PROTECTED"; ( watched {FAKE} "stopping GreyCat" ); echo done',
                            fake=True, launcher_dead=True)
    assert done.returncode == 0 and "done" in done.stdout, done.stderr
    assert "lock lost: stopping GreyCat" in done.stderr
    assert signals == ["-TERM alive"], f"signals sent to the ID: {signals}; said: {done.stderr}"


# The wait of the bash that stands for the launcher until the fake GreyCat has set its TERM trap and written `ready`:
# a short pause between two looks, 10 s at most, then a plain failure.
READY = ('until [ -e ready ] || [ "$SECONDS" -ge 10 ]; do sleep 0.05; done; '
         '[ -e ready ] || { echo "the fake GreyCat never wrote ready" >&2; exit 3; }; ')


def foreign_sleep():
    """A process that has nothing to do with the storage, whose ID is written into the protected processes file."""
    return subprocess.Popen(["sleep", "30"])


def test_an_id_removed_from_the_file_is_no_longer_a_writer(tmp_path):
    """A maintenance run that ends normally is removed from the file (`forget`). While the file exists, it alone says
    who writes: `recall` does not merge it with what it read before. Otherwise the ID would stay a writer, and a
    process that reused it would receive TERM from `left_behind`. Here the ID is that of a foreign `sleep`, recorded,
    read, then removed: it receives nothing. Were `recall` to merge the two lists, the `sleep` would receive TERM."""
    other = foreign_sleep()
    try:
        done, _ = harness(tmp_path, f'echo {other.pid} > "$PROTECTED"; recall; echo "read: $writers"; forget {other.pid}; '
                                    f'left_behind; echo "left: $writers"')
        assert done.returncode == 0, done.stderr
        assert f"read:  {other.pid}" in done.stdout, done.stdout
        assert "left: \n" in done.stdout, done.stdout
        assert other.poll() is None, f"the foreign process was stopped: {done.stderr}"
        assert "kept writing" not in done.stderr, done.stderr
    finally:
        other.kill()
        other.wait()


def test_a_start_time_is_never_taken_for_a_writer(tmp_path):
    """Each line holds an ID, then the process's start time: on Linux a number of clock ticks, which may be the ID of
    a live process. `recall` reads the first field only. Here the second field is the ID of another live `sleep`."""
    other, bystander = foreign_sleep(), foreign_sleep()
    try:
        done, _ = harness(tmp_path, f'echo "{other.pid} {bystander.pid}" > "$PROTECTED"; recall; echo "read: [$writers]"')
        assert done.returncode == 0, done.stderr
        assert f"read: [ {other.pid}]" in done.stdout, done.stdout
    finally:
        for process in (other, bystander):
            process.kill()
            process.wait()


def test_a_line_that_is_not_a_whole_number_is_ignored(tmp_path):
    """A line that is not a decimal whole number is not an ID for `recall`. `12abc`, or a live process's ID followed
    by letters, makes no writer, draws no signal and does not enter the list of IDs seen dead (`gone`). `alive`
    refuses such a line too, so without the rule in `recall` only the `gone` check would fail. The test keeps the rule
    in place should `alive` change."""
    other = foreign_sleep()
    try:
        done, _ = harness(tmp_path, f'printf "%s\\n" 12abc {other.pid}abc "" > "$PROTECTED"; recall; echo "read: [$writers]"; '
                                    'left_behind; echo "gone: [$gone]"')
        assert done.returncode == 0, done.stderr
        assert "read: []" in done.stdout, done.stdout
        assert "gone: [ ]" in done.stdout, done.stdout
        assert other.poll() is None, f"the foreign process was stopped: {done.stderr}"
    finally:
        other.kill()
        other.wait()


def test_a_lost_lock_leaves_alone_a_process_that_took_greycat_s_id_while_the_launcher_runs(tmp_path):
    """The lock has passed to another instance. While the launcher runs, the GreyCat it started is its child until it
    ends: a live process with GreyCat's ID and another parent is a foreign process that took the ID, and GreyCat has
    already ended. `overtaken` must not kill it, and its log must say so rather than "killed". Here the foreign
    process is a `sleep` started by the test, not by the bash that stands for the launcher."""
    other = foreign_sleep()
    try:
        done, _ = harness(tmp_path, f'overtaken {other.pid}; echo done')
        assert done.returncode == 0 and "done" in done.stdout, done.stderr
        assert other.poll() is None, f"a foreign process was killed: {done.stderr}"
        assert f"process {other.pid} left alone" in done.stderr, done.stderr
        assert f"process {other.pid} killed" not in done.stderr, done.stderr
    finally:
        other.kill()
        other.wait()


def test_a_lost_lock_kills_greycat_when_another_process_has_taken_the_launcher_s_id(tmp_path):
    """The launcher was killed outright and another process took its ID: `alive "$$"` is true, yet GreyCat now has
    another parent. The parent check would refuse it, and a live writer would be left beside the other instance.
    `launcher_alive` compares the start time too: the launcher counts as dead, and GreyCat is killed. Here the
    launcher's recorded start time is changed, and GreyCat is a process the test started."""
    other = foreign_sleep()
    try:
        done, _ = harness(tmp_path, f'LAUNCHER_STARTED=elsewhere; overtaken {other.pid}; echo done')
        assert done.returncode == 0 and "done" in done.stdout, done.stderr
        assert other.wait(timeout=5) == -9, done.stderr
        assert f"process {other.pid} killed at once (KILL)" in done.stderr, done.stderr
    finally:
        other.kill()
        other.wait()


@pytest.mark.parametrize("waiter", ["ended", "watched, keeper gone", "watched, keeper frozen"])
@pytest.mark.parametrize("life, age, earliest, latest", [(6, 0, 2, 5), (30, 26, 0, 3)],
                         ids=["renewed at the stop", "renewed long before the stop"])
def test_a_stop_without_a_heartbeat_for_the_expiry_kills_greycat_before_the_bound(tmp_path, waiter, life, age,
                                                                                  earliest, latest):
    """The volume does not answer: every heartbeat of the wait answers 1, never 4. Past the expiry, another instance
    may take the lease: GreyCat, which ignores TERM, gets KILL once the expiry less 3 s has passed since the last
    heartbeat that succeeded (`$RENEWED`, whoever sent it), not at the stop bound (30 s here), and not 3 s
    before (a KILL with no reason). Counted from that heartbeat, not from the stop order: one 26 s old with an expiry of
    30 s leaves 1 s. In the launcher's own wait (`ended`), in the watcher's once the keeper is gone, and in the
    watcher's while the keeper lives but sends nothing (frozen: it never writes its `stop` file).
    The lock folder cannot be listed here (it does not exist)."""
    lock_scripts(tmp_path)
    wait = {"ended": 'ended "$p"', "watched, keeper gone": '( watched "$p" "stopping GreyCat" )',
            "watched, keeper frozen": 'sleep 30 & holder=$!; ( watched "$p" "stopping GreyCat" ); builtin kill "$holder"'}[waiter]
    body = ('bash -c \'trap "" TERM; : > ready; exec tail -f /dev/null\' & p=$!; trap \'builtin kill -KILL "$p" 2>/dev/null\' EXIT; '
            + READY +
            f'export LOCK_INSTANCE=a LOCK_MARK={mark_of("a")}; STOP_MAX=30; LOCK_LIFE={life}; '
            f'clock; echo $(( clock_now - {age} )) > "$RENEWED"; '
            f'SECONDS=0; {wait}; echo "took $SECONDS s"')
    done, _ = harness(tmp_path, body)
    assert done.returncode == 0, done.stderr
    took = int(done.stdout.split("took ")[1].split()[0])
    assert earliest <= took <= latest, f"GreyCat was killed {took} s after the stop order: {done.stderr}"
    assert "the lease may pass to another instance" in done.stderr, done.stderr


def test_the_launcher_s_own_wait_kills_greycat_once_the_lock_has_passed(tmp_path):
    """A stop with the keeper and the watcher both gone: the launcher sends TERM and waits up to the stop bound
    (`ended`). It sends a heartbeat every second meanwhile: once the lease has passed to another instance, GreyCat is
    killed at once, not at the bound. Here GreyCat ignores TERM, the bound is 10 s, and the lease is another
    instance's from the start."""
    lock_scripts(tmp_path)
    # GreyCat ignores TERM once it has said so (`ready`): a TERM sent before its trap would end it at once
    body = ('bash -c \'trap "" TERM; : > ready; exec tail -f /dev/null\' & p=$!; trap \'builtin kill -KILL "$p" 2>/dev/null\' EXIT; '
            + READY +
            'STOP_MAX=10; ' + TAKEN +
            'SECONDS=0; ended "$p"; echo "took $SECONDS s"')
    done, _ = harness(tmp_path, body)
    assert done.returncode == 0, done.stderr
    took = int(done.stdout.split("took ")[1].split()[0])
    assert took <= 3, f"GreyCat was killed {took} s after the stop order: {done.stderr}"
    assert "killed at once (KILL)" in done.stderr, done.stderr


def lock_scripts(tmp_path):
    """lock.sh and alive.sh in the harness's folder, where the functions of run.sh look for them (`./scripts/`)."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("lock.sh", "alive.sh"):
        (scripts / name).write_text((HERE / name).read_text())
        (scripts / name).chmod(0o755)


# the harness's storage lock, as a shell word
HARNESS_LOCK = '"$LOCK"'
# a lease in another instance's name, for an instance named "a"
TAKEN = f'export LOCK_INSTANCE=a LOCK_MARK={mark_of("a")}; {lease_command(HARNESS_LOCK, "b", 600)}; '


@pytest.mark.parametrize("output", ["open", "closed"])
def test_a_lost_lock_seen_by_the_launcher_s_own_wait_does_not_end_its_stop_half_way(tmp_path, output):
    """`ended` runs in the launcher, under `set -euo pipefail`, inside `release`. A maintenance run is stopped, and the
    lease has passed to another instance: `overtaken` kills the run and its GreyCat (`slay`, children first),
    then sends KILL to each recorded writer, among them that GreyCat, already gone. A failing `kill`, or a failing
    message, would end the launcher there with code 1: no `left_behind`, no stop order to the keeper, and no line in
    the log. Here the run ignores TERM, as does its child, and both are recorded as writing. Whether the child has
    already been collected when its KILL goes out is a race: `kill` is made to fail for it, as it does once it has.
    With `closed`, nobody reads the launcher's output any more: its messages fail too."""
    lock_scripts(tmp_path)
    body = (('exec 2>&-; ' if output == "closed" else '') + TAKEN + 'STOP_MAX=10; '
            '( trap "" TERM; bash -c \'trap "" TERM; : > ready; exec tail -f /dev/null\' & echo $! > child; wait ) & run=$!; '
            'trap \'builtin kill -KILL "$run" "$(cat child 2>/dev/null)" 2>/dev/null || true\' EXIT; '
            + READY +
            'child="$(cat child)"; printf "%s\\n" "$run" "$child" > "$PROTECTED"; '
            'kill() { if [ "$1" = -KILL ] && [ "${2:-}" = "$child" ]; then builtin kill "$@" 2>/dev/null; return 1; fi; builtin kill "$@"; }; '
            'ended "$run"; echo "stop carried on"')
    done, _ = harness(tmp_path, body, errexit=True)
    assert done.returncode == 0 and "stop carried on" in done.stdout, f"code {done.returncode}: {done.stderr}"
    if output == "open":
        assert "the storage has passed to another instance" in done.stderr, done.stderr


def test_the_watcher_releases_the_lock_when_another_process_has_taken_the_dead_launcher_s_id(tmp_path):
    """The keeper and the launcher are dead: once nothing writes any more, the watcher releases the lock, as nobody else
    will. Another process that took the launcher's ID must not make it seem alive (`launcher_alive`, start time),
    or the lock would stay until it expires. Here the launcher's recorded start time is changed, and the lease is this
    launch's."""
    lock_scripts(tmp_path)
    body = (f'export LOCK_INSTANCE=a LOCK_MARK={mark_of("a")}; {lease_command(HARNESS_LOCK, "a", 600)}; '
            'LAUNCHER_STARTED=elsewhere; true & p=$!; wait "$p"; '
            '( watched "$p" "stopping GreyCat" ); echo done')
    done, _ = harness(tmp_path, body)
    assert done.returncode == 0 and "done" in done.stdout, done.stderr
    assert released(tmp_path / "instance.lock"), f"the lock was not released: {done.stderr}"


def test_a_start_time_that_cannot_be_read_counts_as_unchanged(tmp_path):
    """A read of the launcher's start time that fails (no process could be started) must not make a live launcher
    pass for dead: the watcher would release the lock, and `slay` would skip its parent check. It counts as
    unchanged."""
    done, _ = harness(tmp_path, 'started_at() { started=""; }; if launcher_alive; then echo alive; else echo dead; fi')
    assert done.returncode == 0 and "alive" in done.stdout, done.stderr


@pytest.mark.parametrize("readable", [True, False])
def test_the_start_stops_when_the_launcher_s_own_start_time_cannot_be_read(tmp_path, readable):
    """run.sh reads its own start time once, before anything is started. Without it, nothing would tell the launcher
    from another process that later takes its ID: the start stops, with a message. Here the lines of run.sh from that
    read to its check run on their own, with a `started_at` that reads nothing, or the real one."""
    lines = RUN.read_text().splitlines()
    first = lines.index('started_at "$$"')
    last = lines.index("fi", first)
    script = ["set -euo pipefail", 'stop_on() { echo "$*: start-up stopped, nothing is started" >&2; exit 1; }',
              f'source "{HERE / "alive.sh"}"' if readable else 'started_at() { started=""; }', *lines[first:last + 1],
              'echo "carried on: $LAUNCHER_STARTED"']
    done = subprocess.run(["bash", "-c", "\n".join(script)], cwd=tmp_path, capture_output=True, text=True, timeout=20)
    if readable:
        assert done.returncode == 0 and "carried on: " in done.stdout and done.stdout.strip() != "carried on:", done.stderr
    else:
        assert done.returncode == 1 and "carried on" not in done.stdout, done.stdout
        assert "the start time of this launcher" in done.stderr and "cannot be read" in done.stderr, done.stderr


def test_after_a_lost_lock_the_watcher_tries_the_kill_again_every_second(tmp_path):
    """The launcher has died and another process took its ID. The first read of its start time fails, so it counts as
    alive, and the parent check refuses GreyCat, now the child of another process. The next read succeeds: the
    watcher must kill GreyCat then, not leave it until the stop bound. Here GreyCat is a process the test started,
    the bound is 10 s, and the keeper a live process."""
    lock_scripts(tmp_path)
    other = foreign_sleep()
    keeper = subprocess.Popen(["tail", "-f", "/dev/null"])
    try:
        body = (TAKEN + f'STOP_MAX=10; holder={keeper.pid}; LAUNCHER_STARTED=elsewhere; reads=0; '
                'started_at() { reads=$(( reads + 1 )); if [ "$reads" = 1 ]; then started=""; else started=now; fi; }; '
                f'SECONDS=0; ( watched {other.pid} "stopping GreyCat" ); echo "took $SECONDS s"')
        done, _ = harness(tmp_path, body)
        assert done.returncode == 0, done.stderr
        assert other.wait(timeout=5) == -9, done.stderr
        took = int(done.stdout.split("took ")[1].split()[0])
        assert took <= 4, f"GreyCat was killed {took} s after the loss: {done.stderr}"
        assert f"process {other.pid} left alone" in done.stderr and "on a later attempt" in done.stderr, done.stderr
    finally:
        for process in (other, keeper):
            process.kill()
            process.wait()


def in_folder_child():
    """The command that the child of `in_folder` runs (WRITER in run.sh): it records its ID and start time, and its ID
    in the announcement, checks that the launcher is alive, then becomes the program."""
    line = next(line for line in RUN.read_text().splitlines() if line.startswith("WRITER='"))
    return line.split("'")[1]


def dead_pid():
    """The ID of a process that has ended and been collected."""
    ended = subprocess.Popen(["true"])
    ended.wait()
    return ended.pid


def test_the_greycat_that_serves_records_itself_before_it_starts_as_a_maintenance_run_does():
    """If `bin/greycat serve &` were followed by `protect "$server"`, a launcher killed between the two
    would leave a GreyCat unknown to the lock keeper, which would release the lock while it serves. GreyCat is
    started by the same child as in `in_folder` (WRITER), which records its ID, checks the launcher, then becomes
    GreyCat."""
    lines = RUN.read_text().splitlines()
    at = next(n for n, line in enumerate(lines) if "bin/greycat serve" in line and not line.lstrip().startswith("#"))
    command = lines[at - 1] + "\n" + lines[at]
    assert command.startswith('"$BASH" -c "$WRITER" serve "$PROTECTED" "$ANNOUNCE" "$ALIVE" "$$" '), command
    assert '"$BASH" -c "$WRITER" in_folder "$PROTECTED" "$ANNOUNCE" "$ALIVE" "$$" "$@" &' in function("in_folder")
    assert 'protect "$server"' not in RUN.read_text()


def test_greycat_does_not_start_when_its_record_fails(tmp_path):
    """The child of a maintenance run writes its ID into the protected processes
    file and into the announcement, then becomes GreyCat. A GreyCat started after a failed write would be recorded
    nowhere, and a launcher killed outright would leave it writing unseen: a failed write stops the child before
    GreyCat. Each of the two files is replaced in turn by a folder, which refuses `>>`."""
    launcher = [str(HERE / "alive.sh"), str(os.getpid())]
    for refused in (1, 2):
        files = [tmp_path / f"record{refused}.{n}" for n in (1, 2)]
        for n, path in enumerate(files, 1):
            path.mkdir() if n == refused else path.touch()
        started = tmp_path / f"started{refused}"
        done = subprocess.run(["bash", "-c", in_folder_child(), "in_folder", *map(str, files), *launcher,
                               "touch", str(started)], capture_output=True, text=True, timeout=10)
        assert done.returncode != 0, f"record {refused} refused, yet the child exited with 0"
        assert not started.exists(), f"record {refused} refused, yet the program was started"
    # both records written: the program starts, under the ID written, with its start time for the keeper
    files = [tmp_path / "ok.1", tmp_path / "ok.2"]
    started = tmp_path / "started-ok"
    done = subprocess.run(["bash", "-c", in_folder_child(), "in_folder", *map(str, files), *launcher,
                           "touch", str(started)], capture_output=True, text=True, timeout=10)
    assert done.returncode == 0 and started.exists(), done.stderr
    pid, start = files[0].read_text().split()
    assert pid.isdigit() and start and files[1].read_text() == f"{pid}\n", (files[0].read_text(), files[1].read_text())


def test_greycat_does_not_start_when_the_launcher_is_dead_once_it_is_recorded(tmp_path):
    """A launcher killed outright between the start of the child and its record: the keeper sees the launcher dead
    and an empty file and releases the lock, so a child that then became GreyCat would run with no lock and nobody
    watching. The child checks the launcher after its record: dead, the program does not start."""
    files = [tmp_path / "record.1", tmp_path / "record.2"]
    started = tmp_path / "started"
    done = subprocess.run(["bash", "-c", in_folder_child(), "in_folder", *map(str, files), str(HERE / "alive.sh"),
                           str(dead_pid()), "touch", str(started)], capture_output=True, text=True, timeout=10)
    assert done.returncode != 0 and not started.exists(), done.stderr
    assert files[0].read_text().split()[0].isdigit(), "the child did not record itself before checking the launcher"

@pytest.mark.parametrize("volume, earliest, latest", [("taken", 0, 2), ("silent", 2, 5), ("keeper frozen", 2, 5)])
def test_a_writer_left_behind_is_killed_once_the_lease_may_have_passed(tmp_path, volume, earliest, latest):
    """`left_behind`, the keeper dead: it sends the heartbeats itself while the writer left by a killed maintenance run
    finishes. A heartbeat that meets another instance's entry (code 4) kills the writer at once; heartbeats that fail
    (the lock folder cannot be listed) kill it once the expiry less 3 s (6 s here) has passed since the last one that
    succeeded. So does a keeper alive but frozen, which sends none, while `left_behind` sends none in its place.
    Never at the stop bound (30 s here): another instance may be writing by then."""
    lock_scripts(tmp_path)
    setup = TAKEN if volume == "taken" else f'export LOCK_INSTANCE=a LOCK_MARK={mark_of("a")}; '
    if volume == "keeper frozen":
        setup += 'sleep 30 & holder=$!; '
    body = ('bash -c \'trap "" TERM; : > ready; exec tail -f /dev/null\' & p=$!; trap \'builtin kill -KILL "$p" 2>/dev/null\' EXIT; '
            + READY +
            'echo "$p x" > "$PROTECTED"; STOP_MAX=30; LOCK_LIFE=6; clock; echo "$clock_now" > "$RENEWED"; ' + setup +
            'SECONDS=0; left_behind; echo "took $SECONDS s"; [ -z "$holder" ] || builtin kill "$holder"')
    done, _ = harness(tmp_path, body)
    assert done.returncode == 0, done.stderr
    took = int(done.stdout.split("took ")[1].split()[0])
    assert earliest <= took <= latest, f"the writer was killed {took} s after the stop order: {done.stderr}"
    said = "the storage has passed to another instance" if volume == "taken" else "or the expiry without a heartbeat"
    assert said in done.stderr, done.stderr


def test_the_launcher_kills_at_the_expiry_less_3_s_on_its_own_clock(tmp_path):
    """The margin of `unrenewed`, on a clock the test moves (LOCK_CLOCK reads a file): expiry 10 s, last heartbeat
    that succeeded at 1000, every heartbeat of the wait fails. At 1006 GreyCat lives on; 2.5 s later the clock reads
    1007, and GreyCat is killed. A margin of 2, 1 or 0 s would wait for a time that never comes; one of 4 s would kill
    at once."""
    lock_scripts(tmp_path)
    (tmp_path / "clock").write_text("1006\n")
    body = ('bash -c \'trap "" TERM; : > ready; exec tail -f /dev/null\' & p=$!; trap \'builtin kill -KILL "$p" 2>/dev/null\' EXIT; '
            + READY +
            f'export LOCK_INSTANCE=a LOCK_MARK={mark_of("a")}; STOP_MAX=30; LOCK_LIFE=10; echo 1000 > "$RENEWED"; '
            '( sleep 2.5; echo 1007 > clock.new && mv clock.new clock ) & '
            'SECONDS=0; ended "$p"; echo "took $SECONDS s"')
    done, _ = harness(tmp_path, body, clock=tmp_path / "clock")
    assert done.returncode == 0, done.stderr
    took = int(done.stdout.split("took ")[1].split()[0])
    assert 2 <= took <= 5, f"GreyCat was killed {took} s after the stop order: {done.stderr}"
    assert "no heartbeat for 7 s, the lease may pass to another instance" in done.stderr, done.stderr


def fake_lock(tmp_path, body):
    """A lock.sh in the harness's folder that runs `body` and answers its code: a heartbeat that succeeds or fails as
    the test needs, with no volume."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "lock.sh").write_text(f"#!/usr/bin/env bash\n{body}\n")
    (scripts / "lock.sh").chmod(0o755)


def test_a_heartbeat_is_dated_at_its_start_and_never_on_another_clock(tmp_path):
    """`renew` records the start of a heartbeat that succeeds: one that the volume holds 5 s says the lease was renewed
    when it started, as the server may have dated the entry at any moment in between. A clock that cannot be read
    records nothing: falling back on the machine's time would write a date about 1.8 x 10^9, which every later
    `unrenewed` would read as a heartbeat in the future, and the KILL past the expiry would never come. Without a
    clock, `unrenewed` says so, and counts as past the expiry."""
    clock = tmp_path / "clock"
    clock.write_text("1000\n")
    fake_lock(tmp_path, f'echo 1005 > "{clock}"; exit 0')
    body = ('renew verify; echo "renewed at $(cat "$RENEWED")"; '
            'echo soon > clock; renew verify; echo "then $(cat "$RENEWED")"; echo soon > clock; '
            'if unrenewed; then echo "unrenewed: $unrenewed_said"; fi; '
            'echo 1100 > clock; if unrenewed; then echo "unrenewed: $unrenewed_said"; fi')
    done, _ = harness(tmp_path, body, clock=clock)
    assert done.returncode == 0, done.stderr
    assert "renewed at 1000" in done.stdout, done.stdout
    assert "then 1000" in done.stdout, done.stdout
    assert f"unrenewed: the clock ({clock}) cannot be read" in done.stdout, done.stdout
    assert "unrenewed: no heartbeat for 100 s" in done.stdout, done.stdout


@pytest.mark.parametrize("waiter", ["ended", "left_behind", "watched"])
def test_the_stop_bound_is_counted_on_the_forward_only_clock(tmp_path, waiter):
    """The stop bound (`rescue`, `left_behind`) counts the seconds of the forward-only clock, never the machine's time:
    a correction of the time would otherwise be taken for that many seconds of waiting. Here that clock stands still
    for 3 s, the bound is 1 s and the heartbeats succeed: GreyCat, which ignores TERM, gets KILL only once the clock
    moves on, 3 s after the stop order. Counted on the machine's time, the KILL would come after 1 s."""
    clock = tmp_path / "clock"
    clock.write_text("1000\n")
    fake_lock(tmp_path, "exit 0")
    wait = {"ended": 'ended "$p"', "left_behind": 'echo "$p x" > "$PROTECTED"; sleep 30 & holder=$!; left_behind',
            "watched": 'sleep 30 & holder=$!; : > "$PROTECTED.stop"; ( watched "$p" "stopping GreyCat" )'}[waiter]
    body = ('bash -c \'trap "" TERM; : > ready; exec tail -f /dev/null\' & p=$!; trap \'builtin kill -KILL "$p" 2>/dev/null\' EXIT; '
            + READY +
            'STOP_MAX=1; ( sleep 3; echo 1002 > clock.new && mv clock.new clock ) & '
            f'SECONDS=0; {wait}; echo "took $SECONDS s"; [ -z "$holder" ] || builtin kill "$holder"')
    done, _ = harness(tmp_path, body, clock=clock)
    assert done.returncode == 0, done.stderr
    took = int(done.stdout.split("took ")[1].split()[0])
    assert 3 <= took <= 6, f"GreyCat was killed {took} s after the stop order: {done.stderr}"


def test_a_restore_after_a_long_download_survives_one_failed_check(tmp_path):
    """The restore's download takes long (here 8 s, past the expiry of 10 s less 3 s), while only the lock keeper sends
    heartbeats; then the watcher starts, and its first check fails once (a passing fault of the volume). The keeper
    has recorded its own heartbeats in the renewal file: the lease is renewed, the restore goes on. Finding the date
    of the acquisition instead, the watcher would kill it (KILL). Here the restore is a process of 3 s that must end on
    its own, under a real keeper."""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("lock.sh", "alive.sh"):
        (scripts / ("real-lock.sh" if name == "lock.sh" else name)).write_text((HERE / name).read_text())
    (scripts / "real-lock.sh").chmod(0o755)
    (scripts / "lock.sh").write_text('#!/usr/bin/env bash\nif [ "$1" = verify ] && [ ! -e failed ]; then : > failed; '
                                     'exit 1; fi\nexec "$(dirname "$0")/real-lock.sh" "$@"\n')
    (scripts / "lock.sh").chmod(0o755)
    body = (f'export LOCK_INSTANCE=a LOCK_MARK={mark_of("a")}; LOCK_LIFE=10; STOP_MAX=30; '
            './scripts/real-lock.sh acquire "$LOCK" 10; clock; echo "$clock_now" > "$RENEWED"; '
            './scripts/real-lock.sh keep "$LOCK" 1 10 "$$" "$PROTECTED" "$RENEWED" & holder=$!; '
            'sleep 8; sleep 3 & p=$!; ( watched "$p" "stopping the restore" ); wait "$p"; echo "restore: code $?"; '
            'builtin kill -USR1 "$holder"; wait "$holder"')
    done, _ = harness(tmp_path, body)
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "failed").exists(), "the watcher's first check did not fail"
    assert "restore: code 0" in done.stdout, done.stdout + done.stderr
    assert "lease may pass" not in done.stderr, done.stderr


def full_pipe():
    """A pipe whose writing end is full: a write to it blocks until someone reads, which nobody does."""
    read_end, write_end = os.pipe()
    os.set_blocking(write_end, False)
    try:
        while True:
            os.write(write_end, b"x" * 4096)
    except BlockingIOError:
        pass
    os.set_blocking(write_end, True)
    return read_end, write_end


@pytest.mark.parametrize("waiter", ["ended", "watched, keeper gone"])
def test_a_log_nobody_reads_never_holds_back_the_kill_of_the_stop(tmp_path, waiter):
    """The launcher's own wait (`ended`) and the watcher, the keeper gone, say why they stop GreyCat after its TERM.
    Their output may be a pipe nobody reads any more, full, where a write blocks: the KILL past the expiry less 3 s
    must still go out. Here the pipe is full from the start, every heartbeat fails (the lock folder cannot be listed),
    the expiry is 6 s from the stop order, and GreyCat ignores TERM: it must be dead within 8 s. (Once GreyCat has
    died of KILL, bash itself reports it on that output and blocks there: the test watches GreyCat, not the bash.)"""
    lock_scripts(tmp_path)
    wait = {"ended": 'ended "$p"', "watched, keeper gone": '( watched "$p" "stopping GreyCat" )'}[waiter]
    body = ('bash -c \'trap "" TERM; : > ready; exec tail -f /dev/null\' & p=$!; trap \'builtin kill -KILL "$p" 2>/dev/null\' EXIT; '
            + READY +
            f'export LOCK_INSTANCE=a LOCK_MARK={mark_of("a")}; STOP_MAX=30; LOCK_LIFE=6; '
            f'clock; echo "$clock_now" > "$RENEWED"; echo "$p" > pid; {wait}')
    read_end, write_end = full_pipe()
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        running = pool.submit(harness, tmp_path, body, stderr=write_end)
        try:
            assert wait_for(lambda: (tmp_path / "pid").exists() and (tmp_path / "pid").read_text().strip(), 15)
            pid = int((tmp_path / "pid").read_text())
            stopped = time.monotonic()
            dead = wait_for(lambda: not living(pid), 10)
            took = time.monotonic() - stopped
        finally:
            # the blocked writes fail (EPIPE) once nobody can read any more: the bash ends
            os.close(read_end)
            os.close(write_end)
            running.result(timeout=30)
    assert dead and took <= 8, f"GreyCat still alive {took:.1f} s after the stop order"


def living(pid):
    """True while `pid` runs: neither gone nor a zombie waiting to be collected."""
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=10).stdout
    return bool(state.strip()) and not state.strip().startswith("Z")


def test_a_heartbeat_after_the_launch_s_own_release_renews_nothing(tmp_path):
    """A heartbeat of this launch after its own release (lock.sh code 10) creates no entry: it renews nothing and
    records no date. The lease is no longer this launch's, as a check would answer: `renew` answers 4, and whatever
    still writes is stopped at once (`left_behind`, `ended`)."""
    clock = tmp_path / "clock"
    clock.write_text("1000\n")
    fake_lock(tmp_path, "exit 10")
    done, _ = harness(tmp_path, 'echo 1005 > clock; renew heartbeat; echo "code $?, renewed $(cat "$RENEWED")"',
                      clock=clock)
    assert done.returncode == 0 and "code 4, renewed 1000" in done.stdout, done.stdout + done.stderr


def test_a_clock_set_back_counts_as_no_heartbeat_for_the_launcher(tmp_path):
    """Where the machine's time stands in for the forward-only clock (macOS), it can go back: the last heartbeat then
    looks dated in the future. Waiting for the clock to catch up would leave writers alive past the expiry: such a date
    counts as no heartbeat (`unrenewed`)."""
    clock = tmp_path / "clock"
    clock.write_text("1000\n")
    done, _ = harness(tmp_path, 'echo 900 > clock; if unrenewed; then echo "unrenewed: $unrenewed_said"; fi',
                      clock=clock)
    assert "unrenewed: the clock is behind the last heartbeat" in done.stdout, done.stdout + done.stderr


def test_a_clock_that_cannot_be_read_ends_every_wait_and_says_so_once(tmp_path):
    """A clock that cannot be read never gives way to another one: a wait that starts dates itself 0, a wait under
    way counts as over, and the log says so once for the launch."""
    clock = tmp_path / "clock"
    clock.write_text("soon\n")
    done, _ = harness(tmp_path, 'begun; echo "begun $begun"; elapsed 5; echo "elapsed $elapsed"; elapsed 5', clock=clock)
    assert done.returncode == 0, done.stderr
    assert "begun 0" in done.stdout and "elapsed 999999999" in done.stdout, done.stdout
    assert done.stderr.count("cannot be read: every wait of this launch counts as over") == 1, done.stderr


def test_a_full_pipe_never_piles_up_the_launcher_s_lines(tmp_path):
    """The lines of the stop path (`note`) are written by a process of their own, one at a time: on a full pipe, the
    first blocks, and the following ones, each after a tenth of a second at most, are dropped. Six lines leave one
    such process, never six."""
    body = 'for i in 1 2 3 4 5 6; do note "line $i"; done; jobs -p | wc -l > pending'
    read_end, write_end = full_pipe()
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        running = pool.submit(harness, tmp_path, body, stderr=write_end)
        try:
            assert wait_for(lambda: (tmp_path / "pending").exists() and (tmp_path / "pending").read_text().strip(), 15)
            pending = int((tmp_path / "pending").read_text())
        finally:
            os.close(read_end)
            os.close(write_end)
            running.result(timeout=30)
    assert pending == 1, f"{pending} processes blocked on the full pipe"


def test_a_watcher_stopped_during_its_pause_leaves_no_pause_behind(tmp_path):
    """The watcher ignores TERM, and so does its pause: a one-second pause run in the background would outlive the
    watcher stopped by its order (USR1), alone in the start's process group, for up to a second. Here the watcher's
    pauses last 30 s: the stop order must end the one under way."""
    lock_scripts(tmp_path)
    (tmp_path / "long").touch()
    body = (f'export PATH="{long_pauses(tmp_path, "1")}"; '
            'tail -f /dev/null & p=$!; tail -f /dev/null & holder=$!; '
            'trap \'builtin kill -KILL "$p" "$holder" 2>/dev/null\' EXIT; '
            '( watched "$p" "stopping GreyCat" ) & w=$!; '
            'until [ -s pauses ] || [ "$SECONDS" -ge 10 ]; do sleep 0.05; done; '
            '[ -s pauses ] || { echo "the watcher never paused" >&2; exit 3; }; '
            'builtin kill -USR1 "$w"; wait "$w"; echo "watcher ended"')
    try:
        done, _ = harness(tmp_path, body)
        assert done.returncode == 0 and "watcher ended" in done.stdout, done.stderr
        pause = recorded_pauses(tmp_path)[0][0]
        assert wait_for(lambda: not alive_pid(pause), 5), "the watcher's pause outlived it"
    finally:
        for pid, _ in recorded_pauses(tmp_path):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


# A DEBUG trap (inherited with `set -T` by functions and subshells) that sends TERM to the bash `whom` just before the
# command COMMAND, after writing `$!` (the background job just started) to the file `nap`. `$BASHPID`, the bash the
# trap runs in (a subshell's own), appeared in bash 4.
def term_before(command, whom='"$BASHPID"'):
    return (f'set -T; trap \'if [ "$BASH_COMMAND" = "{command}" ]; then echo "$!" > nap; '
            f'builtin kill -TERM {whom}; fi\' DEBUG; ')


def test_a_stop_between_the_start_of_a_pause_and_its_record_leaves_no_pause_behind(tmp_path):
    """A trap can run between the start of the `sleep` of `pause` (alive.sh) and the line that records its ID. Here
    TERM comes at that very point, every time, and its trap ends the bash, as the launcher's does (`release`, which
    calls `unpause` first): the `sleep` of 30 s must end with it. No background job has run before the pause: bash 3.2
    stops on `$!` under `set -u` until one has."""
    body = ('trap \'unpause; exit 0\' TERM; ' + term_before("pause_pid=\\$!", '"$$"')
            + 'pause 30 > /dev/null 2>&1; echo "paused"')
    nap = tmp_path / "nap"
    try:
        done, _ = harness(tmp_path, body)
        assert done.returncode == 0 and "paused" not in done.stdout, done.stderr
        pause = int(nap.read_text())
        assert wait_for(lambda: not alive_pid(pause), 5), "the pause outlived the bash"
    finally:
        if nap.exists():
            try:
                os.kill(int(nap.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_a_stop_before_the_sleep_of_a_pause_has_started_stops_nothing_else(tmp_path):
    """`unpause` takes `$!` while the pause's ID is not recorded yet. Before the `sleep` has started, `$!` still names
    the background job started before the pause (`pause_after`): that job, GreyCat or the watcher in the launcher,
    must not be stopped. The trap comes here once `pause` has set `pausing`, before its `sleep`: the state is set as
    `pause` leaves it there (bash runs the DEBUG trap of a background command in the child under bash 4 and later, so
    that trap cannot stop the parent at that point). A KILL takes a moment to end a process: the witness is watched
    for a second."""
    body = ('tail -f /dev/null & witness=$!; trap \'builtin kill -KILL "$witness" 2>/dev/null\' EXIT; '
            'last_job; pause_after="$last_job_pid"; pause_pid=""; pausing=1; unpause; '
            'SECONDS=0; while alive "$witness" && [ "$SECONDS" -lt 2 ]; do sleep 0.05; done; '
            'if alive "$witness"; then echo "witness alive"; fi')
    done, _ = harness(tmp_path, body)
    assert done.returncode == 0 and "witness alive" in done.stdout, done.stderr


def test_every_pause_of_the_launcher_and_the_keeper_goes_through_pause():
    """A `sleep` started in the background by a script whose trap exits outlives it unless the trap stops it. In
    run.sh, lock.sh and alive.sh, only `pause` and the watchdog of `within` start one, and both stop it in their
    traps. Each loop of the launcher and of the watcher is held here, one by one."""
    background_sleep = re.compile(r"(?<![\w-])sleep\b(?:[^&|;#\n]|[<>]&)*(?<![<>])&(?!&)")
    found = []
    for path in (RUN, HERE / "lock.sh", HERE / "alive.sh"):
        text = path.read_text()
        for name in ("within", "pause"):
            if f"\n{name}() {{\n" in text:
                text = text.replace(body_of(text, name), "")
        found += [f"{path.name}: {line.strip()}" for line in text.splitlines()
                  if not line.lstrip().startswith("#") and background_sleep.search(line)]
    assert not found, "a pause in the background outside `pause`:\n" + "\n".join(found)


@pytest.mark.skipif(bash_major() < 4, reason="the trap names the watchdog's subshell with $BASHPID (bash 4)")
def test_a_watchdog_stopped_before_it_records_its_nap_leaves_no_nap_behind(tmp_path):
    """`within` stops its watchdog (TERM) as soon as the command has ended. A command that fails at once can stop
    the watchdog just after it starts its nap, before the line that records the nap's ID: a trap that killed that
    empty ID would leave the nap running for the whole wait. Here TERM comes at that very point, every time: the nap
    of 30 s must end with the watchdog. The command lasts a second, so that the watchdog reaches its nap before the
    command ends."""
    body = term_before("nap=\\$!") + 'within 30 sleep 1; echo "within: $?"'
    nap = tmp_path / "nap"
    try:
        done, _ = harness(tmp_path, body)
        assert done.returncode == 0 and "within: 0" in done.stdout, done.stderr
        pause = int(nap.read_text())
        assert wait_for(lambda: not alive_pid(pause), 5), "the watchdog's nap outlived it"
    finally:
        if nap.exists():
            try:
                os.kill(int(nap.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass

