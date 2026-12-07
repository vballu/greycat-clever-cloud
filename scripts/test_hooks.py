"""Tests of the git hooks that refuse a commit or a push carrying a secret (scripts/hooks/).

Each test creates a throwaway git repository, installs the hooks in it, and tries to commit or push. The test secrets
are built at run time, never written in plain text here: gitleaks reads this file too.
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import secrets
import string

HERE = Path(__file__).resolve().parent
INSTALL = HERE / "hooks" / "install.sh"
pytestmark = pytest.mark.skipif(shutil.which("gitleaks") is None, reason="gitleaks missing")

# a real-looking token, drawn at random for each run: it never appears in plain text in the repository
FAKE_KEY = "gh" + "p_" + "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(36))


def git(repo, *args, env=None, **kwargs):
    env = {**os.environ, "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.org",
           "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@example.org", **(env or {})}
    return subprocess.run(["git", "-C", str(repo), "-c", "commit.gpgsign=false", *args], env=env,
                          capture_output=True, text=True, **kwargs)


@pytest.fixture
def repo(tmp_path):
    work = tmp_path / "repository"
    work.mkdir()
    git(work, "init", "-q", "-b", "main")
    subprocess.run(["bash", str(INSTALL), str(work)], check=True, capture_output=True)
    (work / "readme.txt").write_text("nothing\n")
    git(work, "add", ".")
    assert git(work, "commit", "-q", "-m", "start").returncode == 0
    return work


def test_a_commit_with_a_secret_is_refused_and_the_value_is_not_shown(repo):
    (repo / "conf.py").write_text(f'token = "{FAKE_KEY}"\n')
    git(repo, "add", "conf.py")
    done = git(repo, "commit", "-q", "-m", "secret")
    assert done.returncode != 0
    assert "commit refused" in done.stderr
    assert FAKE_KEY not in done.stderr + done.stdout
    assert git(repo, "log", "--oneline").stdout.count("\n") == 1


def test_a_clean_commit_and_a_marked_test_value_pass(repo):
    (repo / "clean.py").write_text("value = 1\n")
    (repo / "sample.py").write_text(f'token = "{FAKE_KEY}"  # fake local test value (gitleaks:allow)\n')
    git(repo, "add", ".")
    assert git(repo, "commit", "-q", "-m", "clean").returncode == 0


def test_a_push_whose_tree_holds_a_secret_is_refused(repo, tmp_path):
    remote = tmp_path / "upstream.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    git(repo, "remote", "add", "upstream", str(remote))
    assert git(repo, "push", "-q", "upstream", "main").returncode == 0
    # a secret committed without the pre-commit hook (--no-verify) is stopped at push time
    (repo / "conf.py").write_text(f'token = "{FAKE_KEY}"\n')
    git(repo, "add", "conf.py")
    assert git(repo, "commit", "-q", "--no-verify", "-m", "secret").returncode == 0
    pushed = git(repo, "push", "-q", "upstream", "main")
    assert pushed.returncode != 0
    assert "push refused" in pushed.stderr
    assert FAKE_KEY not in pushed.stderr + pushed.stdout


def test_the_installer_puts_both_hooks_and_they_are_executable(repo):
    hooks = Path(git(repo, "rev-parse", "--git-common-dir").stdout.strip())
    hooks = (repo / hooks if not hooks.is_absolute() else hooks) / "hooks"
    for hook in ("pre-commit", "pre-push"):
        assert os.access(hooks / hook, os.X_OK)
        assert (hooks / hook).read_text() == (HERE / "hooks" / hook).read_text()


# --- every pushed commit is read ---------------------------------------------------------------------------------------

def remote_with_main(repo, tmp_path):
    """A bare remote repository that has already received `main`."""
    remote = tmp_path / "upstream.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    git(repo, "remote", "add", "upstream", str(remote))
    assert git(repo, "push", "-q", "upstream", "main").returncode == 0
    return remote


def commit_without_hook(repo, message):
    git(repo, "add", "-A")
    assert git(repo, "commit", "-q", "--no-verify", "-m", message).returncode == 0


def refused_and_nothing_sent(repo, remote, branch="main"):
    before = subprocess.run(["git", "-C", str(remote), "rev-parse", "-q", "--verify", branch], capture_output=True, text=True).stdout
    pushed = git(repo, "push", "-q", "upstream", branch)
    assert pushed.returncode != 0 and "push refused" in pushed.stderr, pushed.stderr
    assert FAKE_KEY not in pushed.stderr + pushed.stdout
    after = subprocess.run(["git", "-C", str(remote), "rev-parse", "-q", "--verify", branch], capture_output=True, text=True).stdout
    assert after == before
    log = subprocess.run(["git", "-C", str(remote), "log", "-p", "--all"], capture_output=True, text=True).stdout
    assert FAKE_KEY not in log


def test_a_secret_added_then_removed_in_the_pushed_history_is_refused(repo, tmp_path):
    """The hook reads every commit of the pushed history, not only the tree of the pushed tip: a secret committed
    without pre-commit (rebase, cherry-pick, --no-verify), then removed by the next commit, never reaches the remote."""
    remote = remote_with_main(repo, tmp_path)
    (repo / "settings.py").write_text(f'TOKEN = "{FAKE_KEY}"\n')
    commit_without_hook(repo, "with the secret")
    (repo / "settings.py").unlink()
    commit_without_hook(repo, "secret removed")
    refused_and_nothing_sent(repo, remote)


def test_a_new_branch_is_read_from_where_the_remote_stops(repo, tmp_path):
    """A new branch: its commits that the remote does not have are read, even when a later commit removes the secret."""
    remote = remote_with_main(repo, tmp_path)
    git(repo, "checkout", "-q", "-b", "feature")
    (repo / "settings.py").write_text(f'TOKEN = "{FAKE_KEY}"\n')
    commit_without_hook(repo, "with the secret")
    (repo / "settings.py").unlink()
    commit_without_hook(repo, "secret removed")
    refused_and_nothing_sent(repo, remote, "feature")


def test_a_file_outside_the_archive_is_read(repo, tmp_path):
    """`git archive` leaves out the files marked export-ignore: a hook that read the archive would let them through."""
    remote = remote_with_main(repo, tmp_path)
    (repo / "settings.py").write_text(f'TOKEN = "{FAKE_KEY}"\n')
    (repo / ".gitattributes").write_text("settings.py export-ignore\n")
    commit_without_hook(repo, "file outside the archive")
    refused_and_nothing_sent(repo, remote)


@pytest.mark.parametrize("attribute", ["-diff", "binary"])
def test_a_file_marked_binary_is_read(repo, tmp_path, attribute):
    """`git log -p` does not show the content of a file marked binary or `-diff`: without `--text`, gitleaks would
    not see it."""
    remote = remote_with_main(repo, tmp_path)
    (repo / ".gitattributes").write_text(f"settings.py {attribute}\n")
    (repo / "settings.py").write_text(f'TOKEN = "{FAKE_KEY}"\n')
    commit_without_hook(repo, "file marked binary")
    refused_and_nothing_sent(repo, remote)


def test_a_secret_added_by_a_merge_is_read(repo, tmp_path):
    """Without `-m`, `git log -p` shows nothing of a merge: a secret added while concluding it would get
    through."""
    remote = remote_with_main(repo, tmp_path)
    git(repo, "checkout", "-q", "-b", "other")
    (repo / "other.txt").write_text("other\n")
    commit_without_hook(repo, "other")
    git(repo, "checkout", "-q", "main")
    (repo / "next.txt").write_text("next\n")
    commit_without_hook(repo, "next")
    assert git(repo, "merge", "-q", "--no-ff", "--no-commit", "other").returncode == 0
    (repo / "settings.py").write_text(f'TOKEN = "{FAKE_KEY}"\n')
    commit_without_hook(repo, "merge")
    refused_and_nothing_sent(repo, remote)


def test_clean_commits_on_main_and_on_a_new_branch_are_sent(repo, tmp_path):
    remote = remote_with_main(repo, tmp_path)
    (repo / "clean.txt").write_text("clean\n")
    commit_without_hook(repo, "clean")
    assert git(repo, "push", "-q", "upstream", "main").returncode == 0
    git(repo, "checkout", "-q", "-b", "feature")
    (repo / "feature.txt").write_text("feature\n")
    commit_without_hook(repo, "feature")
    pushed = git(repo, "push", "-q", "upstream", "feature")
    assert pushed.returncode == 0, pushed.stderr
    assert subprocess.run(["git", "-C", str(remote), "rev-parse", "-q", "--verify", "feature"], capture_output=True).returncode == 0


# --- the messages are read ---------------------------------------------------------------------------------------------

def test_a_secret_in_a_commit_message_is_refused(repo, tmp_path):
    """gitleaks reads only the changes: a token pasted into the message of a commit would pass both hooks and reach
    the remote: the messages are read too."""
    remote = remote_with_main(repo, tmp_path)
    (repo / "clean.txt").write_text("clean\n")
    git(repo, "add", "-A")
    assert git(repo, "commit", "-q", "-m", f"setting\n\nTOKEN = \"{FAKE_KEY}\"").returncode == 0
    refused_and_nothing_sent(repo, remote)


def test_a_secret_in_an_annotated_tag_message_is_refused(repo, tmp_path):
    remote = remote_with_main(repo, tmp_path)
    assert git(repo, "tag", "-a", "v9", "-m", f"version\n\nTOKEN = \"{FAKE_KEY}\"").returncode == 0
    pushed = git(repo, "push", "-q", "upstream", "v9")
    assert pushed.returncode != 0 and "push refused" in pushed.stderr, pushed.stderr
    assert FAKE_KEY not in pushed.stderr + pushed.stdout
    assert subprocess.run(["git", "-C", str(remote), "tag"], capture_output=True, text=True).stdout == ""


def test_a_clean_annotated_tag_is_sent(repo, tmp_path):
    remote = remote_with_main(repo, tmp_path)
    assert git(repo, "tag", "-a", "v9", "-m", "clean version").returncode == 0
    pushed = git(repo, "push", "-q", "upstream", "v9")
    assert pushed.returncode == 0, pushed.stderr
    assert subprocess.run(["git", "-C", str(remote), "tag"], capture_output=True, text=True).stdout == "v9\n"


# --- the chain of tags is followed to its end --------------------------------------------------------------------------

def remote_tags(remote):
    return subprocess.run(["git", "-C", str(remote), "tag"], capture_output=True, text=True).stdout


@pytest.mark.parametrize("annotated", [False, True], ids=["lightweight tag", "annotated tag"])
@pytest.mark.parametrize("target", ["blob", "tree"])
def test_a_tag_on_a_blob_or_a_tree_is_refused(repo, tmp_path, target, annotated):
    """`git log` reads only commits: given the range of a tag on a blob or a tree, gitleaks would read zero commits and
    the push would get through, its content unread. Such a tag is refused."""
    remote = remote_with_main(repo, tmp_path)
    (repo / "settings.py").write_text(f'TOKEN = "{FAKE_KEY}"\n')
    blob = git(repo, "hash-object", "-w", "settings.py").stdout.strip()
    obj = blob if target == "blob" else git(repo, "rev-parse", "HEAD^{tree}").stdout.strip()
    if annotated:
        assert git(repo, "tag", "-a", "-m", "clean", "object", obj).returncode == 0
    else:
        # a lightweight tag is a plain reference (`git tag` would sign it under tag.gpgSign)
        assert git(repo, "update-ref", "refs/tags/object", obj).returncode == 0
    pushed = git(repo, "push", "-q", "upstream", "object")
    assert pushed.returncode != 0 and "does not point to a commit" in pushed.stderr, pushed.stderr
    assert FAKE_KEY not in pushed.stderr + pushed.stdout
    assert remote_tags(remote) == ""


def test_the_message_of_an_inner_tag_is_read(repo, tmp_path):
    """A tag of a tag: the message of the inner tag, which goes to the remote with the pushed one, is read too."""
    remote = remote_with_main(repo, tmp_path)
    assert git(repo, "tag", "-a", "inner", "-m", f"version\n\nTOKEN = \"{FAKE_KEY}\"").returncode == 0
    assert git(repo, "tag", "-a", "outer", "inner", "-m", "clean version").returncode == 0
    assert git(repo, "tag", "-d", "inner").returncode == 0
    pushed = git(repo, "push", "-q", "upstream", "outer")
    assert pushed.returncode != 0 and "push refused" in pushed.stderr, pushed.stderr
    assert FAKE_KEY not in pushed.stderr + pushed.stdout
    assert remote_tags(remote) == ""
    found = subprocess.run(["git", "-C", str(remote), "cat-file", "--batch-all-objects", "--batch"], capture_output=True)
    assert FAKE_KEY.encode() not in found.stdout


def test_a_clean_chain_of_tags_on_a_commit_is_sent(repo, tmp_path):
    remote = remote_with_main(repo, tmp_path)
    assert git(repo, "tag", "-a", "inner", "-m", "clean version").returncode == 0
    assert git(repo, "tag", "-a", "outer", "inner", "-m", "clean version too").returncode == 0
    pushed = git(repo, "push", "-q", "upstream", "outer")
    assert pushed.returncode == 0, pushed.stderr
    assert remote_tags(remote) == "outer\n"


# --- ambiguous names and gitleaks masks --------------------------------------------------------------------------------

# A configuration that keeps the default rules and allows any path: read by gitleaks, it would hide everything.
PERMISSIVE = "[extend]\nuseDefault = true\n\n[allowlist]\npaths = ['''.*''']\n"


def test_a_gitleaks_toml_is_refused_by_both_hooks(repo, tmp_path):
    """gitleaks reads `.gitleaks.toml` from the scanned folder: a configuration that allows a path would hide the secret
    from both the commit and the push: it is refused."""
    remote = remote_with_main(repo, tmp_path)
    (repo / ".gitleaks.toml").write_text(PERMISSIVE)
    (repo / "settings.py").write_text(f'TOKEN = "{FAKE_KEY}"\n')
    git(repo, "add", "-A")
    done = git(repo, "commit", "-q", "-m", "secret")
    assert done.returncode != 0 and ".gitleaks.toml" in done.stderr and "commit refused" in done.stderr, done.stderr
    commit_without_hook(repo, "secret")
    refused_and_nothing_sent(repo, remote)
    pushed = git(repo, "push", "-q", "upstream", "main")
    assert ".gitleaks.toml" in pushed.stderr, pushed.stderr


def test_a_configuration_given_by_the_environment_is_not_read(repo, tmp_path):
    """GITLEAKS_CONFIG and GITLEAKS_CONFIG_TOML also give gitleaks a configuration: the hooks unset them."""
    remote = remote_with_main(repo, tmp_path)
    config = tmp_path / "permissive.toml"
    config.write_text(PERMISSIVE)
    (repo / "settings.py").write_text(f'TOKEN = "{FAKE_KEY}"\n')
    git(repo, "add", "-A")
    for setting in ({"GITLEAKS_CONFIG": str(config)}, {"GITLEAKS_CONFIG_TOML": PERMISSIVE}):
        done = git(repo, "commit", "-q", "-m", "secret", env=setting)
        assert done.returncode != 0 and "commit refused" in done.stderr, (setting, done.stderr)
    commit_without_hook(repo, "secret")
    for setting in ({"GITLEAKS_CONFIG": str(config)}, {"GITLEAKS_CONFIG_TOML": PERMISSIVE}):
        pushed = git(repo, "push", "-q", "upstream", "main", env=setting)
        assert pushed.returncode != 0 and "push refused" in pushed.stderr, (setting, pushed.stderr)


def test_a_tag_named_like_a_remote_branch_does_not_empty_the_range(repo, tmp_path):
    """A remote branch named by its short name (origin/develop) loses to a tag of that name, which empties the range.
    The hook names the branches of the remote with `--remotes=`, without ambiguity: a tag `upstream/main` changes
    nothing."""
    remote = remote_with_main(repo, tmp_path)
    git(repo, "checkout", "-q", "-b", "feature")
    (repo / "settings.py").write_text(f'TOKEN = "{FAKE_KEY}"\n')
    commit_without_hook(repo, "with the secret")
    assert git(repo, "update-ref", "refs/tags/upstream/main", "HEAD").returncode == 0
    refused_and_nothing_sent(repo, remote, "feature")
