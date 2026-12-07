"""Print `true` when the pushed branch has an open pull request into develop or main from this same repository, and
`false` otherwise.

The `secrets` job of .forgejo/workflows/ci.yml runs it on every branch push. A branch with such a pull request gets
only the verification of the pull request run, at the full tier: the push run then starts no verification job, and
does not take a second set of runners for the same commit.

    python3 -I scripts/ci/open_pull_request.py

The workflow sets SERVER_URL, REPOSITORY (owner/name), BRANCH and TOKEN (the token of the job). The token is sent in
the Authorization header only, and never written. Any error stops the job: an unreadable answer is never taken as "no
pull request".
"""
import json
import os
import sys
import urllib.error
import urllib.request

# the pull requests that start a full-tier run (`pull_request: branches` of ci.yml)
BASES = {"develop", "main"}
PAGE_SIZE = 50
MAX_PAGES = 20
SETTINGS = ("SERVER_URL", "REPOSITORY", "BRANCH", "TOKEN")


def fail(message):
    sys.exit(f"open_pull_request: {message}")


def open_pull_request(server, repository, branch, token, timeout=30):
    """True if an open pull request of `repository` goes from `branch` of the same repository into develop or main."""
    for page in range(1, MAX_PAGES + 1):
        url = f"{server.rstrip('/')}/api/v1/repos/{repository}/pulls?state=open&limit={PAGE_SIZE}&page={page}"
        request = urllib.request.Request(url, headers={"Authorization": f"token {token}", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:  # nosec B310  # the forge's server URL
                pulls = json.load(response)
        except (urllib.error.URLError, OSError, ValueError) as error:
            fail(f"the open pull requests could not be read (page {page}): {error}")
        if not isinstance(pulls, list):
            fail(f"the forge did not answer a list of pull requests (page {page})")
        for pull in pulls:
            try:
                head, base = pull["head"], pull["base"]
                same_repository = head["repo_id"] == base["repo_id"]
                if same_repository and head["ref"] == branch and base["ref"] in BASES:
                    return True
            except (KeyError, TypeError):
                fail(f"a pull request of page {page} has no head or base branch")
        if len(pulls) < PAGE_SIZE:
            return False
    fail(f"more than {MAX_PAGES * PAGE_SIZE} open pull requests: raise MAX_PAGES")


def main():
    missing = [name for name in SETTINGS if not os.environ.get(name)]
    if missing:
        fail(f"{', '.join(missing)} missing: the workflow sets them")
    found = open_pull_request(*(os.environ[name] for name in SETTINGS))
    print("true" if found else "false")


if __name__ == "__main__":
    main()
