"""Guard test: the code tracked by git holds no value that belongs to an installation.

Rule: no identifier, no URL and no parameter of a specific installation (applications, networks, accounts, workstation
paths, real public addresses). The default values of the software's rules stay if a setting changes them.

Scope: every file tracked by git, `.md` included. The `.md` files are published like the code: a value that belongs
to an installation makes the guard fail there too.

What the guard looks for and what belongs to a person or to an installation is not written here: it is read on the
workstation, at start (WORKSTATION, below):
- the people: the git identity of the workstation (`user.name`, `user.email`) and the author and committer of the
  checked commit;
- the words of an installation (names of its resources and of the tools of its workstation):
  the file that GUARD_WORDS names, otherwise `guard-words` in the user's configuration folder
  (`$XDG_CONFIG_HOME/greycat/`, or `~/.config/greycat/`), if it exists. One word per line, case-insensitive; empty
  lines and comments (`#`) are ignored. Without this file, the word test is skipped, with a message giving the reason;
- the patterns of lines that no tracked file may hold: the file that GUARD_PATTERNS names, otherwise `guard-patterns`
  in the same folder, if it exists (format in `line_patterns`). Without this file, the test of the patterns is skipped,
  with a message giving the reason.

Run from the root of the repository:
    uv run --with pytest pytest -s tests/test_guard.py
"""
import base64
import binascii
import functools
import ipaddress
import os
import re
import subprocess
from collections import Counter
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
# allowed fake identifier: all zeros, the last two digits may count
FAKE_UUID = re.compile(r"00000000-0000-0000-0000-0000000000[0-9]{2}")
# A Network Group WireGuard interface (`wg-` and the end of the group identifier): it belongs to an installation,
# except for the made-up value of the tests.
FAKE_INTERFACE = "wg-0a1b2c3d"


def _git(*args):
    """The non-empty lines of a git command in the repository; none if it fails (identity not set)."""
    done = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True)
    return [line.strip() for line in done.stdout.splitlines() if line.strip()] if done.returncode == 0 else []


def identities():
    """The identities of the workstation: `user.name` and `user.email` of git, and the author and committer of the
    checked commit (in the continuous integration, where git has no identity set)."""
    return _git("config", "user.name") + _git("config", "user.email") + _git("log", "-1", "--format=%an%n%ae%n%cn%n%ce")


def people(read):
    """The (first name, surname) pairs of the identities read, in lower case: the first and the last word of a name; a
    one-word name serves as both first name and surname. Email addresses are left to `user_ids`."""
    found = []
    for text in read:
        if "@" in text:
            continue
        words = [w.lower() for w in re.findall(r"[^\W\d_]{3,}", text)]
        if words and (words[0], words[-1]) not in found:
            found.append((words[0], words[-1]))
    return found


def user_ids(read):
    """The local part of each email address read (after any `+`), of at least four characters."""
    found = []
    for text in read:
        local = text.partition("@")[0].rpartition("+")[2].lower() if "@" in text else ""
        if len(local) >= 4 and local not in found:
            found.append(local)
    return found


def workstation_file(variable, name, env=os.environ):
    """A file of the workstation: the one the variable names, otherwise `greycat/<name>` in the user's configuration
    folder; None if there is none. The variable set to a missing file stops the guard."""
    if env.get(variable):
        path = Path(env[variable])
        assert path.is_file(), f"{variable} names {path}, which is not a file"
        return path
    base = Path(env["XDG_CONFIG_HOME"]) if env.get("XDG_CONFIG_HOME") else Path(env.get("HOME", "/nonexistent")) / ".config"
    path = base / "greycat" / name
    return path if path.is_file() else None


def words_file(env=os.environ):
    """The file of the words of an installation: GUARD_WORDS, otherwise `greycat/guard-words`."""
    return workstation_file("GUARD_WORDS", "guard-words", env)


def patterns_file(env=os.environ):
    """The file of the line patterns: GUARD_PATTERNS, otherwise `greycat/guard-patterns`."""
    return workstation_file("GUARD_PATTERNS", "guard-patterns", env)


def words(text):
    """The words of a words file: one per line, in lower case, without empty lines or comments."""
    return sorted({line.strip().lower() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")})


WORKSTATION = identities()
PEOPLE = people(WORKSTATION)
USER_IDS = user_ids(WORKSTATION)
WORDS_FILE = words_file()
WORDS = words(WORDS_FILE.read_text()) if WORDS_FILE else []
assert PEOPLE, ("no identity read on the workstation (git config user.name, nor author of the checked commit): the "
                "guard would not know which name to look for")
# The first name and surname for the pattern tests, read on the workstation. The tests write their examples with a
# fake first name and surname (FAKE_FIRST_NAME, FAKE_SURNAME), then check that the guard refuses the same form written
# with the real ones.
FIRST_NAME, SURNAME = PEOPLE[0]
FAKE_FIRST_NAME, FAKE_SURNAME = "jeanne", "durand"

def person_pattern(first_name, surname):
    """The pattern of a first name and surname: the first name alone (`firstname-ci` and its runner tags included), the
    first name followed by "_", joined to the surname or separated from it by ".", "_" or "-", the surname alone,
    `GC_FIRSTNAME_`, and the first name in base 64."""
    p, n = re.escape(first_name), re.escape(surname)
    b64 = re.escape(base64.b64encode(first_name.encode())[:len(first_name) // 3 * 4].decode())
    return re.compile(rf"\b{p}\d*\b|{p}_|{p}[._-]?{n}|\b{n}\b|GC_{p}_|{b64}", re.I)


def words_pattern(words):
    """The words of an installation, anywhere in a line, case-insensitive; None when there are no words."""
    return re.compile("|".join(re.escape(w) for w in words), re.I) if words else None


PATTERNS = {
    "platform identifier": re.compile(rf"\b(?:orga|app|addon|bucket|ng|user)_{UUID}", re.I),
    "application host": re.compile(rf"\bapp-{UUID}", re.I),
    "platform domain": re.compile(r"cleverapps\.io|cc-ng\.cloud|clvrcld\.net|services\.clever-cloud\.com"
                                  r"|cellar-c\d\.|clever-cloud\.com/cluster", re.I),
    "Network Group interface": re.compile(r"\bwg-[0-9a-f]{8}\b", re.I),
    # /var/folders/: the per-user temporary folder of macOS, like a Windows path or a documents folder
    # /root/ (the home folder of root, not files/root/ of GreyCat), \\Users\ and its form
    # encoded in an address (%2FUsers%2F)
    "workstation path": re.compile(r"/Users/|/home/[a-z]|~/projects|\$HOME/projects|/private/tmp/"
                                   r"|/var/folders/|/Volumes/|\b[A-Z]:\\Users\b|~/Documents/"
                                   r"|(?<![\w.])/root/|\\Users\\|%2FUsers%2F"
                                   # the per-user temporary folder that a tool of the workstation creates
                                   # (`/tmp/<tool>-<user number>/`), and the workstation documents written with $HOME
                                   r"|/tmp/[\w.]+-\d+/|\$HOME/Documents"
                                   # ${HOME} in braces, the usual form in shell, and the temporary folder encoded in
                                   # an address
                                   r"|\$\{HOME\}/(?:projects|Documents)|%2Fprivate%2F", re.I),
}
# The patterns read on the workstation: each person, their identifiers, the words of the installation.
for _rank, (_first_name, _surname) in enumerate(PEOPLE, 1):
    PATTERNS[f"workstation person {_rank}"] = person_pattern(_first_name, _surname)
if USER_IDS:
    PATTERNS["person identifier"] = re.compile("|".join(rf"\b{re.escape(i)}\b" for i in USER_IDS), re.I)
if WORDS:
    PATTERNS["installation word"] = words_pattern(WORDS)
WORKSTATION_PATTERNS = [name for name in PATTERNS if name.startswith(("workstation person", "person identifier", "installation word"))]
# An IPv4 address: four numbers separated by dots, whatever surrounds it (after ":", ",", "|", a backtick or an angle
# bracket too). Each number may be
# written in decimal, in hexadecimal (0x5d) or in octal (0135): curl and inet_aton read these forms as the four
# numbers. A full stop ending a sentence does not count; nor does a name that follows (`.nip.io`).
PART = r"(?:0x[0-9a-f]{1,8}|\d{1,10})"
IPV4 = re.compile(rf"(?<![\w.])({PART}(?:\.{PART}){{3}})(?!\.?[0-9])(?![\w])", re.I)
# The forms in two or three numbers (93.12113954, 93.184.55330): curl reads them too, but a decimal number of the code
# (1.5) has the same form. They are only looked for in a network address: after //, @, or "host", "addr", "ip"
# followed by "=", ":" or a space.
NETWORK = r"(?:(?<=//)|(?<=@)|(?<=\bhost[=:\s])|(?<=\baddr[=:\s])|(?<=\bip[=:\s]))"
SHORT = re.compile(rf"{NETWORK}({PART}(?:\.{PART}){{1,2}})(?![\w.])", re.I)
# A section number of a standard ("SPARQL 17.4.2.4", "XML Schema 1.1, 3.3.5.2", "SPARQL 1.1, 17.3 and 17.4.3.14"):
# set aside only when the word of the standard comes before it, followed by other numbers and by "and" (or the French
# "et"), ",", parentheses. A word further ahead is not enough: "# current version, host 93.184.216.34" is an address.
STANDARD = re.compile(r"(?:SPARQL|XML Schema|XPath|RFC|section|§|version)(?:[\s,()]+(?:\d+(?:\.\d+)*|et|and))*[\s,(]+$", re.I)
# A section number has only small numbers (17.4.2.4, 3.3.5.2): "GreyCat version 8.4, 93.184.216.34",
# "RFC 93.184.216.34" or "§ 93.184.216.34" are addresses. The standard context only sets aside a text whose every
# number is below 100.
SECTION = re.compile(r"\d{1,2}(?:\.\d{1,2}){3}")
# An IPv4 address written with hyphens in a host name, which gives it ("93-184-216-34.nip.io",
# "ec2-93-184-216-34.eu-west-3.compute.amazonaws.com"): four numbers separated by hyphens, followed by a dot and a
# name. Also with a leading zero ("034"), without a name after
# ("host-93-184-216-34"), and with "_" followed by a name ("93_184_216_34.nip.io"); without a name, "1_000_000_000" is
# a Python number.
HYPHENATED_IPV4 = re.compile(r"(?<![0-9])(\d{1,3}(?:-\d{1,3}){3}(?!-?[0-9])|\d{1,3}(?:_\d{1,3}){3}(?!_?[0-9])(?=\.[a-z]))",
                             re.I)
# An IPv4 address inside an IPv6 address, written in hexadecimal ("[::ffff:5db8:d822]"): it designates the IPv4
# machine.
IPV4_IN_IPV6 = re.compile(r"(?<![0-9A-Za-z:])((?:0{1,4}:){0,5}:?:ffff:[0-9a-f]{1,4}:[0-9a-f]{1,4})(?![0-9A-Za-z:.])", re.I)
# An IPv6 address: preceded by nothing that extends it, or by a word followed by ":" ("host:2a00:...").
IPV6 = re.compile(r"(?:(?<![0-9A-Za-z:.])|(?<=[g-zG-Z]:))([0-9a-fA-F]{1,4}(?::[0-9a-fA-F]{0,4}){2,7})(?![0-9A-Za-z:])")
# An IPv4 address written as a single number, decimal or hexadecimal, in a network address (after //, @, "host="...).
# The repository tests this form itself: it designates a machine just like the four numbers.
SINGLE_NUMBER = re.compile(rf"{NETWORK}(0x[0-9a-fA-F]{{1,8}}|\d{{8,10}})(?=[:/\]\"'\s`,;)]|$)")
# A base 64 text that hides the first name or the surname ("YTpqZWFubmU=", "a:jeanne" for a fake first name, first
# name shifted by one byte):
# each long enough run is decoded, and the first name looked for in what it gives.
BASE64 = re.compile(r"[A-Za-z0-9+/_-]{6,}={0,2}")
HIDDEN = tuple(dict.fromkeys(word.encode() for pair in PEOPLE for word in pair))
# A UUID without a prefix: it belongs to an installation, except the fake ones (all zeros) and those of the
# ALLOWED_UUIDS list, each with the reason for it.
BARE_UUID = re.compile(rf"(?<![0-9a-f]){UUID}(?![0-9a-f])", re.I)
ALLOWED_UUIDS = {}
DOCUMENTATION = [ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32")]
NAT64 = ipaddress.ip_network("64:ff9b::/96")
# Public addresses allowed in the tests that need a public address outside the documentation ranges: textbook values
# and range boundaries, none of them a known machine.
ALLOWED_PUBLIC_IPS = {
    "1.2.3.4": "textbook value",
    "2.2.2.2": "textbook value",
    "11.0.0.1": "first public address after 10/8",
    "172.32.0.1": "first public address after 172.16/12",
    "100.128.0.1": "first public address after 100.64/10",
    "2000::1": "first address of the IPv6 global unicast (2000::/3), outside the allocated blocks",
    "100:0:0:1::1": "first address after the discard-only block 100::/64",
    "3fff:1000::1": "first address after the documentation block 3fff::/20",
}

# Files left out of the guard, each with the reason for it.
EXCLUDED_FILES = {
    "tests/test_guard.py": "the guard test writes the patterns it looks for",
}
# The folders of the OpenTofu modules and of the examples, which deploy to Clever Cloud, and the metrics extraction,
# which reads the public Warp 10 endpoint of the platform: they name the domains of the platform (cleverapps.io, the
# Network Group names in cc-ng.cloud, the hosts of its services), a convention of the platform rather than a value of
# an installation. The extension, its engine, its bridge and its tools never do.
PLATFORM_FOLDERS = ("deploy/", "extensions/sparql/deploy/", "examples/", "tools/metrics-extract/")

# Precise exceptions: (file, pattern, text found) and their reason.
EXCEPTIONS = {
    ("extensions/sparql/server/src/model/iri_input_test.gcl", "public IP address", "01.1.1.1"):
        "malformed address (leading zero) in http://[::01.1.1.1]/, which the test makes the Oxigraph parser refuse",
}



def inet_aton(text):
    """The IPv4 address that curl and inet_aton read in `text` (one to four numbers, decimal, hexadecimal with 0x or
    octal with 0), as a four-number text; None if it is not one."""
    parts = text.split(".")
    values = []
    for part in parts:
        try:
            if part.lower().startswith("0x"):
                values.append(int(part, 16))
            elif len(part) > 1 and part.startswith("0"):
                values.append(int(part, 8))
            else:
                values.append(int(part, 10))
        except ValueError:
            return None
    # the first numbers are one byte each, the last one fills what remains
    if any(v > 255 for v in values[:-1]) or values[-1] >= 256 ** (5 - len(values)):
        return None
    value = 0
    for v in values[:-1]:
        value = value * 256 + v
    value = value * 256 ** (5 - len(values)) + values[-1]
    return str(ipaddress.IPv4Address(value))


# A pure function of hashable arguments (a str and a tuple of bytes), called about 260,000 times on 18,000 distinct
# tokens over the tree: the cache saves a third of the whole-tree test, which keeps it within its 30 s
# timeout under load.
URL_SAFE = str.maketrans("-_", "+/")


@functools.cache
def hides_a_name(token, hidden=HIDDEN):
    """True if the base 64 text `token` hides the first name or the surname (`hidden`, in lower case)."""
    # The URL-safe alphabet is read by translating "-_" to "+/" first: base64.urlsafe_b64decode warns that "+" and "/"
    # will be rejected (FutureWarning), and a token may mix both alphabets.
    for decode in (base64.b64decode, lambda text: base64.b64decode(text.translate(URL_SAFE))):
        try:
            data = decode(token.rstrip("=") + "=" * (-len(token.rstrip("=")) % 4))
        except (binascii.Error, ValueError):
            continue
        if any(name in data.lower() for name in hidden):
            return True
    return False


def forbidden_ip(text):
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return False
    if any(ip in n for n in DOCUMENTATION if n.version == ip.version):
        return False
    # An IPv6 address that carries an IPv4 address (NAT64 64:ff9b::/96, 6to4 2002::/16) designates the IPv4 machine
    if ip.version == 6 and ip in NAT64:
        return forbidden_ip(str(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)))
    if ip.version == 6 and ip.sixtofour is not None:
        return forbidden_ip(str(ip.sixtofour))
    if ip.is_multicast or getattr(ip, "is_site_local", False):
        return False
    return ip.is_global and text not in ALLOWED_PUBLIC_IPS


def forbidden_single_number(text):
    """An address written as a single number: public, and outside the allowed addresses."""
    value = int(text, 16) if text.lower().startswith("0x") else int(text)
    if value > 0xFFFFFFFF:
        return False
    return forbidden_ip(str(ipaddress.IPv4Address(value)))


def findings(line):
    """The forbidden (pattern, text) pairs of a line."""
    found = []
    for name, pattern in PATTERNS.items():
        for m in pattern.finditer(line):
            if name in ("platform identifier", "application host") and FAKE_UUID.search(m.group(0)):
                continue
            if name == "Network Group interface" and m.group(0).lower() == FAKE_INTERFACE:
                continue
            found.append((name, m.group(0)))
    for m in IPV4.finditer(line):
        if STANDARD.search(line[:m.start(1)]) and SECTION.fullmatch(m.group(1)):
            continue
        written = inet_aton(m.group(1))
        if written and forbidden_ip(written):
            found.append(("public IP address", m.group(1)))
    for m in SHORT.finditer(line):
        written = inet_aton(m.group(1))
        if written and forbidden_ip(written):
            found.append(("public IP address in two or three numbers", m.group(1)))
    for m in IPV6.finditer(line):
        if forbidden_ip(m.group(1)):
            found.append(("public IP address", m.group(1)))
    for m in HYPHENATED_IPV4.finditer(line):
        if forbidden_ip(".".join(str(int(n)) for n in re.split("[-_]", m.group(1)))):
            found.append(("public IP address in a host name", m.group(1)))
    for m in IPV4_IN_IPV6.finditer(line):
        try:
            mapped = ipaddress.IPv6Address(m.group(1)).ipv4_mapped
        except ValueError:
            continue
        if mapped is not None and forbidden_ip(str(mapped)):
            found.append(("public IP address inside an IPv6 address", m.group(1)))
    for m in SINGLE_NUMBER.finditer(line):
        if forbidden_single_number(m.group(1)):
            found.append(("public IP address as a single number", m.group(1)))
    for m in BASE64.finditer(line):
        if hides_a_name(m.group(0)):
            found.append(("first name in base 64", m.group(0)))
    for m in BARE_UUID.finditer(line):
        if not FAKE_UUID.fullmatch(m.group(0)) and m.group(0).lower() not in ALLOWED_UUIDS:
            found.append(("unprefixed identifier", m.group(0)))
    return found


def from_workstation(line):
    """The (pattern, text) pairs of a line that come from the workstation: people, their identifiers, words of the
    installation, and first name or surname in base 64."""
    found = [(pattern, m.group(0)) for pattern in WORKSTATION_PATTERNS for m in PATTERNS[pattern].finditer(line)]
    return found + [("first name in base 64", m.group(0)) for m in BASE64.finditer(line) if hides_a_name(m.group(0))]


def tracked():
    out = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, text=True, check=True).stdout
    return [f for f in out.split("\0") if f and (ROOT / f).is_file()]


def lines_of(name):
    data = (ROOT / name).read_bytes()
    if b"\0" in data:
        return []  # binary file (images)
    # a text file that is not UTF-8 is still read: a single latin-1 byte must not let the whole file escape
    return data.decode("utf-8", errors="replace").splitlines()


def env_files(names):
    """The `.env` files of a list of tracked files. GreyCat reads the `.env` of its current folder: a tracked `.env`
    would be deployed, and its GREYCAT_ settings would escape the check of run.sh."""
    return [name for name in names if name.rsplit("/", 1)[-1] == ".env"]


def test_no_env_file_is_tracked():
    assert env_files(["extensions/sparql/server/.env", ".env", "a/.env.example", "a/env", "b/x.env"]) == [
        "extensions/sparql/server/.env", ".env"]
    assert not env_files(tracked()), "a .env file is tracked by git: remove it (git rm --cached)"


# An email address, or the account part of an address in a link (`user@host`), on a domain with letters. Every one in
# the tree is on a domain kept for examples and tests (RFC 2606 and RFC 6761): `example`, `example.org`, `.com` and
# `.net`, `.invalid`, `.test`, `.localhost`. This test needs no file of the workstation, so it also runs in the
# continuous integration, where the guard of the people and of the words of an installation is skipped.
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@((?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,})\b")
EXAMPLE_DOMAIN = re.compile(r"(?:^|\.)(?:example(?:\.(?:org|com|net))?|invalid|test|localhost)$", re.I)


def addresses_outside_examples(line):
    return [m.group(0) for m in EMAIL.finditer(line) if not EXAMPLE_DOMAIN.search(m.group(1))]


@pytest.mark.parametrize("path", ["tools/metrics-extract/organisations.toml",
                                  # where operators kept it up to v1.3.0: a copy left there stops every `tofu plan`
                                  "examples/metrics/extract/organisations.toml"])
def test_the_organisations_of_the_metrics_extraction_are_ignored_by_the_repository(path):
    """The file holds the identifiers of real organisations. The repository's .gitignore ignores it, whatever the
    global ignores of the workstation."""
    done = subprocess.run(["git", "-C", str(ROOT), "-c", "core.excludesFile=/dev/null", "check-ignore", "-v", path],
                          capture_output=True, text=True, timeout=20)
    assert done.returncode == 0 and done.stdout.startswith(".gitignore:"), (path, done.stdout, done.stderr)


def test_every_email_address_is_on_a_domain_kept_for_examples():
    for line in ("jane.doe" + "@" + "company.eu", "ops+ci" + "@" + "mail.provider.com", "x" + "@" + "examples.org",
                 "a" + "@" + "example.org.eu"):
        assert addresses_outside_examples(line), line
    for line in ("test@example.invalid", "http://user:password@public.example/doc.nt", "a@other.example.org",
                 "http://127.0.0.1:1@127.0.0.1:9", "http://user:pass@[::1]:8080", "git@host.test:repo.git",
                 "@expose", "@library(\"std\", \"8.4.666-stable\")", "a@localhost.localhost"):
        assert not addresses_outside_examples(line), line
    found = [f"{name}:{n}: {address}" for name in tracked() if name != "tests/test_guard.py"
             for n, line in enumerate(lines_of(name), 1) for address in addresses_outside_examples(line)]
    assert not found, "email addresses outside the domains kept for examples:\n" + "\n".join(found)


def real_form(text):
    """`text` written with the real first name and surname in place of the fake ones, in the same case."""
    def replace(m):
        word = m.group(0)
        real = FIRST_NAME if word.lower() == FAKE_FIRST_NAME else SURNAME
        return real.upper() if word.isupper() else real.capitalize() if word[0].isupper() else real
    return re.sub(rf"{FAKE_FIRST_NAME}|{FAKE_SURNAME}", replace, text, flags=re.I)


def person_refused(fakes):
    """Each fake example is matched by the pattern built from the fake first name and surname, and its real form by the
    guard."""
    fake = person_pattern(FAKE_FIRST_NAME, FAKE_SURNAME)
    for text in fakes:
        assert fake.search(text), text
        assert real_form(text) != text, text
        assert findings(real_form(text)), text


def test_the_patterns_recognise_the_values_of_an_installation():
    forbidden = ["https://app-12345678-1234-1234-1234-123456789abc.cleverapps.io",
                 "orga_12345678-1234-1234-1234-123456789abc", "http://bridge.cc-ng.cloud:8080",
                 "/Users/someone/projects", "~/projects/x", "'93.184.216.34'", "\"1.1.1.1\"",
                 "[2a00:1450:4007::1]", "http://91.193.172.1/",
                 # addresses written as a single number, workstation folders, unprefixed identifiers
                 "# 91.193.172.1 written as a single number", "HOST=93.184.216.34", "ip 93.184.216.34 port", "(93.184.216.34)",
                 "93.184.216.34 at the start", "http://1572395042/", "http://0x5db8d822/", "addr=2a00:1450:4007::1",
                 "/var/folders/3z/abc/T/x", "C:\\Users\\someone", "~/Documents/notes",
                 "12345678-1234-1234-1234-123456789abc",
                 "orga-12345678-1234-1234-1234-123456789abc", "/Volumes/Data/x", "http://93.184.216.34.nip.io/",
                 # a Network Group interface other than the made-up value of the tests
                 "wg-5f3c9e21", "interface WG-5F3C9E21:"]
    for text in forbidden:
        assert findings(text), text
    # first name and surname: an email address, the first name joined to the surname or separated from it, the surname
    # alone, and runner tags named after the first name, refused everywhere
    person_refused(["jeannedurand@example.com", "jeanne_durand", "JeanneDurand", "jeanne.durand@example.org",
                    "Durand", "jeanne-durand", "account Jeanne", "GC_JEANNE_PASSWORD", "jeanne-cia",
                    "jeanne2-ci", "jeanne_ci", "jeanne-ci-perso", "jeanne-ci", "jeanne-ci-xs", "jeanne-ci-3xl", "jeanne"])
    # the first name in base 64: matched in the fake form as in the real one
    assert person_pattern(FAKE_FIRST_NAME, FAKE_SURNAME).search("amVhbm5lOng=")
    assert findings(base64.b64encode(f"{FIRST_NAME}:x".encode()).decode())
    allowed = ["orga_00000000-0000-0000-0000-000000000000", "user_00000000-0000-0000-0000-000000000001",
               "'127.0.0.1'", "'203.0.113.7'", "'198.51.100.1'", "'192.0.2.1'", "'10.2.0.5'", "[fd00::1]",
               "[2001:db8::1]", "[64:ff9b::a00:1]", "[ff02::1]", "'224.0.0.1'", "'1.2.3.4'", "'2.2.2.2'",
               "'11.0.0.1'", "'172.32.0.1'", "'100.128.0.1'", "[2000::1]", "a.example", "bridge.test", "greycat.invalid",
               "sparql.example.org", "www.w3.org", "SPARQL 17.4.2.4", "admin", "bob",
               "bridge.triplestore.svc.cluster.local", "https://api.clever-cloud.com/v2/metrics/read/{org}",
               # fake values of the tests, not to be taken for installation values
               "SPARQL 17.4.2.4", "section 18.2.4.1", "version 1.2.3.4", "// SPARQL 1.1, 17.3 and 17.4.3.14: a pattern",
               "// SPARQL 1.1, 17.4.3.14: a pattern",
               "XML Schema 1.1, 3.3.5.2 and 3.3.4.2", "XML Schema 1.1 (3.3.5.2)", "HOST=203.0.113.7", "ip 10.0.0.1 port", "(127.0.0.1)",
               "http://184549377:8080/", "http://0x0b000001/", "http://2130706433/", "port 8080", "1795312820",
               "addr=2001:db8::1", "00000000-0000-0000-0000-000000000001", "12:30:00", "8.4.666-stable",
               # the made-up value of the bridge tests, and interfaces that are not a Network Group's
               FAKE_INTERFACE, "wg-1", "wg0", "wg-0a1b2c3d4", real_form("jeanneieux")]
    for text in allowed:
        assert not findings(text), text


def test_identities_and_words_are_read_on_the_workstation(tmp_path):
    """The first name, the surname and the words of an installation are not written in the repository: they are read
    on the workstation. The forms of the identities, how the words file is read and how it is chosen are checked
    here on fake values."""
    read = ["Jeanne Marie Durand", "jeanne.durand@example.org", "12345+jdurand@users.example.com", "Jo", "Bot 2"]
    assert people(read) == [("jeanne", "durand"), ("bot", "bot")]
    assert user_ids(read) == ["jeanne.durand", "jdurand"]
    assert words("# comment\n\nExample-PAAS-\n  dispatcher-example \nexample-paas-\n") == [
        "dispatcher-example", "example-paas-"]
    pattern = words_pattern(["example-paas-", "dispatcher-example"])
    assert pattern.search("app EXAMPLE-PAAS-bench") and pattern.search("repository dispatcher-example)")
    assert not pattern.search("example-paas") and words_pattern([]) is None
    # the file: GUARD_WORDS first, then the user's configuration folder; GUARD_WORDS set to a missing file stops the
    # guard
    (tmp_path / "conf" / "greycat").mkdir(parents=True)
    (tmp_path / "conf" / "greycat" / "guard-words").write_text("x\n")
    (tmp_path / "other").write_text("y\n")
    assert words_file({"XDG_CONFIG_HOME": str(tmp_path / "conf")}) == tmp_path / "conf" / "greycat" / "guard-words"
    assert words_file({"GUARD_WORDS": str(tmp_path / "other"), "XDG_CONFIG_HOME": str(tmp_path / "conf")}) == (
        tmp_path / "other")
    assert words_file({"HOME": str(tmp_path / "empty")}) is None
    with pytest.raises(AssertionError, match="GUARD_WORDS"):
        words_file({"GUARD_WORDS": str(tmp_path / "missing")})
    # the workstation gave at least one person: the guard knows which name to look for
    assert PEOPLE and all(len(p) >= 3 and len(n) >= 3 for p, n in PEOPLE)


def test_no_workstation_data_in_the_tree_guard_included():
    """The people, their identifiers and the words of the installation, read on the workstation, are nowhere in the
    tracked files, the guard included: it does not write them, it reads them. Runner tags named after the first name
    (`firstname-ci-xs`) are refused everywhere, workflows of `.forgejo/workflows/` included: each installation sets its
    own in the variables of its repository."""
    faults = []
    for name in tracked():
        for n, line in enumerate(lines_of(name), 1):
            faults += [f"{name}:{n}: {pattern}: {text}" for pattern, text in from_workstation(line)]
    assert not faults, f"{len(faults)} workstation values in the repository:\n" + "\n".join(faults)


def test_the_words_of_the_installation_are_looked_for():
    """The words of the installation (words file): looked for everywhere by the guard when the workstation has some."""
    if not WORDS:
        pytest.skip("no words file on this workstation (GUARD_WORDS, or greycat/guard-words in the configuration "
                    "folder): the names of an installation are not looked for")
    assert "installation word" in WORKSTATION_PATTERNS
    for word in WORDS:
        assert findings(f"x {word} y") and from_workstation(f"# {word}"), word


def test_the_code_holds_no_installation_value():
    """The code and the published documentation (`.md`) carry no value that belongs to an installation. The `.md`
    files are read like the code: a real address there would be published."""
    faults = []
    read = 0
    for name in tracked():
        if name in EXCLUDED_FILES:
            continue
        read += name.endswith(".md")
        for n, line in enumerate(lines_of(name), 1):
            for pattern, text in findings(line):
                if pattern == "platform domain" and name.startswith(PLATFORM_FOLDERS):
                    continue
                if (name, pattern, text) not in EXCEPTIONS:
                    faults.append(f"{name}:{n}: {pattern}: {text}")
    # the repository tracks more than ten .md files: fewer means the guard no longer reads them
    assert read > 10, "the guard no longer reads the .md files"
    assert not faults, f"{len(faults)} installation values in the repository:\n" + "\n".join(faults)


def test_a_platform_domain_is_refused_in_every_form():
    """No document outside PLATFORM_FOLDERS names a domain of the platform: a real address fails, and so does a domain
    named alone or a template address. A `.md` is read like the code, with no allowed example."""
    for line in ("Addresses in `.cc-ng.cloud`.", "a `cleverapps.io` domain or your own",
                 "`http://app-XXXXXXXX.m.ng-YYYYYYYY.cc-ng.cloud:8080`", "`<GreyCat application id>.m.<network id>.cc-ng.cloud`",
                 "http://app-1a2b3c4d.m.ng-5e6f7a8b.cc-ng.cloud:8080", "https://my-bridge.cleverapps.io/sparql"):
        assert ("platform domain" in [pattern for pattern, _ in findings(line)]), line


def test_joined_or_encoded_addresses_and_workstation_paths_are_seen():
    """Addresses joined to punctuation, in one or two numbers, in hexadecimal or in octal, names in base 64 and
    workstation paths: all seen, and without false positives."""
    forbidden = ["host:93.184.216.34", "a,93.184.216.34", "`93.184.216.34`", "<93.184.216.34>", "{93.184.216.34}",
                 "x|93.184.216.34", "# current version, host 93.184.216.34", "# section on the server, 93.184.216.34",
                 "# see RFC: 93.184.216.34", "host=1572395042", "http://93.12113954/", "host=93.12113954",
                 "'93.0xb8.216.34'", "'0x5d.184.216.34'", "'0135.184.216.34'",
                 "host:2a00:1450:4007::1", "`2a00:1450:4007::1`",
                 base64.b64encode(f"a:{FIRST_NAME}".encode()).decode(),
                 base64.b64encode(f"ab{FIRST_NAME.capitalize()}".encode()).decode(),
                 "/root/x", "\\\\Users\\x", "%2FUsers%2F", "the address 93.184.216.34.", "203.000.113.007.nip.io 93.184.216.34"]
    for text in forbidden:
        assert findings(text), text
    # the name in base 64: matched in the fake form as in the real one
    fakes = (FAKE_FIRST_NAME.encode(), FAKE_SURNAME.encode())
    for text in ("RHVyYW5k", "YTpqZWFubmU="):
        assert hides_a_name(text, fakes), text
        real = base64.b64encode(real_form(base64.b64decode(text).decode()).encode()).decode()
        assert findings(real), text
    allowed = ["files/root/streams/log.ndjson", "SPARQL 1.1, 17.3 and 17.4.3.14", "SPARQL 1.1, 17.3, 17.4.3.14",
               "XML Schema 1.1 (3.3.5.2)", "version 1.2.3.4", "x = 1.5", "3.14159265", "0.5, 1.25", "'203.000.113.007'",
               "8.4.666-stable", "8.4.133-stable", "std::io::Read", "12:30:00", "a:b:c", "Vic Harper",
               "dGVzdA==", "SMOKE_TEST_READER_PASSWORD", "http://127.1:9", "http://0x7f000001:9"]
    for text in allowed:
        assert not findings(text), (text, findings(text))


def test_hyphenated_addresses_and_temporary_folders_are_seen():
    """Addresses written with hyphens, after a word of a standard, IPv4 inside IPv6, temporary folders and workstation
    documents: all seen, and without false positives."""
    forbidden = ["93-184-216-34.nip.io", "ec2-93-184-216-34.eu-west-3.compute.amazonaws.com",
                 "http://93-184-216-34.sslip.io:8080/", "GreyCat version 8.4, 93.184.216.34", "RFC 93.184.216.34",
                 "§ 93.184.216.34", "(SPARQL 93.184.216.34)", "[::ffff:5db8:d822]", "http://[::FFFF:5DB8:D822]:8080/",
                 "[0:0:0:0:0:ffff:5db8:d822]", "/tmp/tool-501/x", "/tmp/a.tool-0/", "$HOME/Documents/x"]
    for text in forbidden:
        assert findings(text), text
    allowed = ["SPARQL 17.4.2.4", "section 18.2.4.1", "version 1.2.3.4", "// SPARQL 1.1, 17.3 and 17.4.3.14: a pattern",
               "XML Schema 1.1, 3.3.5.2 and 3.3.4.2", "XML Schema 1.1 (3.3.5.2)", "10-0-0-1.nip.io", "203-0-113-7.nip.io",
               "127-0-0-1.sslip.io", "2026-11-23-10.journal", "8-4-666-stable", "[::ffff:7f00:1]", "[::ffff:c000:201]",
               "std::io::Read", "/tmp/test", "/tmp/test-2", "$HOME/project-test", "a-1-2-3-4"]
    for text in allowed:
        assert not findings(text), (text, findings(text))


def test_home_in_braces_and_nat64_or_6to4_addresses_are_seen():
    """${HOME} in braces, addresses with a leading zero or with "_", IPv4 inside NAT64 or 6to4, encoded temporary
    folder: all seen, and without false positives."""
    forbidden = ["${HOME}/projects/x", "${HOME}/Documents/x", "\"${HOME}/projects/greycat\"", "93-184-216-034.nip.io",
                 "host-93-184-216-34", "93_184_216_34.nip.io", "[64:ff9b::5db8:d822]", "[2002:5db8:d822::1]",
                 "%2Fprivate%2Ftmp%2F"]
    for text in forbidden:
        assert findings(text), text
    allowed = ["[64:ff9b::a00:1]", "[2002:a00:1::1]", "10_0_0_1.nip.io", "host-10-0-0-1", "1_000_000_000", "x = 2_000_000_000", "${HOME}/project-test",
               "${HOME}/.cache", "2026-11-23-10.journal", "8-4-666-stable", "a-1-2-3-4", "%2Ftmp%2F"]
    for text in allowed:
        assert not findings(text), (text, findings(text))


def test_runner_tags_named_after_the_first_name_are_refused_everywhere():
    """Runner tags named after the first name (`firstname-ci`, alone or followed by a size or another word) are
    operations values: refused in every file, workflows of `.forgejo/workflows/` included."""
    tags = ["jeanne-ci-perso", "jeanne-ci-x", "JEANNE-CI-PERSO", "jeanne-ci-docker", "jeanne-ci-4xl", "jeanne-ci",
            "`jeanne-ci`", "jeanne-ci.", "jeanne-ci-xs", "jeanne-ci-3xl", "jeanne-ci-docker-xs",
            "(jeanne-ci-xs, jeanne-ci-3xl...)", "JEANNE-CI-XS", "  SECRETS_RUNNER_TAG: jeanne-ci-xs"]
    for text in tags:
        assert from_workstation(real_form(text)) and findings(real_form(text)), text


# gitleaks runs without an allowlist. A `.gitleaksignore` (one fingerprint per finding) would hide the finding in every
# commit, past and future, in the hooks and in the continuous integration: the fingerprint of a real token, which the
# hook gives for a refused commit, would be enough to let it through everywhere. None is tracked, none is at the root,
# and the `secrets` job refuses one (checked by scripts/platform/test_continuous_integration.py).
TEST_FILE = re.compile(r"(?:^|/)tests?/|(?:^|/)test_[^/]+$|_test\.[^/]+$")


def allowlists(names):
    """The `.gitleaksignore` files of a list of tracked files."""
    return [name for name in names if name.rsplit("/", 1)[-1] == ".gitleaksignore"]


def test_no_gitleaksignore_is_tracked():
    assert allowlists([".gitleaksignore", "a/.gitleaksignore", "gitleaksignore", "a/x.gitleaksignore"]) == [
        ".gitleaksignore", "a/.gitleaksignore"]
    assert not allowlists(tracked()), "a .gitleaksignore is tracked: remove it (git rm)"
    root = ROOT / ".gitleaksignore"
    assert not (root.exists() or root.is_symlink()), ".gitleaksignore at the root: gitleaks would read it, remove it"


# gitleaks also reads `.gitleaks.toml` (its configuration, which can allow a path or a whole rule) and its end-of-line
# mark (MARK) on any line. No `.gitleaks.toml` is tracked, and the mark lives only in the test files, plus the places
# of ALLOWED_MARKS, each with its exact count and its reason: one more mark in one of these files makes the guard fail.
# An allowed place does not accept any content (a mark without the phrase, at the end of a real token, would pass).
# Everywhere, each line that carries the mark carries the whole phrase (PHRASE), as the `secrets` job requires of every
# added line.
MARK = "gitleaks" + ":allow"
PHRASE = f"fake local test value ({MARK})"
ALLOWED_MARKS = {
    "docs/verification.md": (1, "the documentation gives the phrase"),
    "scripts/hooks/pre-commit": (2, "the hook gives the phrase in its help and in its message"),
}


def gitleaks_configurations(names):
    """The `.gitleaks.toml` files of a list of tracked files."""
    return [name for name in names if name.rsplit("/", 1)[-1] == ".gitleaks.toml"]


def faulty_marks(counts):
    """The files whose marks are not allowed: `counts` gives the number of marks of each file."""
    faults = []
    for name, count in sorted(counts.items()):
        if not count or TEST_FILE.search(name):
            continue
        allowed = ALLOWED_MARKS.get(name, (0, ""))[0]
        if count != allowed:
            faults.append(f"{name}: {count} {MARK} marks, {allowed} allowed (outside the test files)")
    return faults


def marks_without_phrase(name, lines):
    """The numbers of the lines of `name` that carry the mark without the whole phrase."""
    return [n for n, line in enumerate(lines, 1) if MARK in line and PHRASE not in line]


def test_no_gitleaks_toml_is_tracked():
    assert gitleaks_configurations([".gitleaks.toml", "a/.gitleaks.toml", "gitleaks.toml", "a/x.gitleaks.toml"]) == [
        ".gitleaks.toml", "a/.gitleaks.toml"]
    assert not gitleaks_configurations(tracked()), "a .gitleaks.toml is tracked: remove it (git rm)"
    assert not (ROOT / ".gitleaks.toml").exists(), ".gitleaks.toml at the root: gitleaks would read it, remove it"


def test_the_gitleaks_mark_lives_only_in_test_files():
    assert faulty_marks({"tests/x.rs": 9, "a/test_x.py": 2, "src/x_test.gcl": 1, "docs/verification.md": 1,
                         "src/none.rs": 0}) == []
    assert len(faulty_marks({"src/main.rs": 1, "docs/verification.md": 2, "README.md": 1,
                             "extensions/sparql/bridge/src/federation.rs": 1})) == 4
    counts = Counter()
    for name in tracked():
        counts[name] = sum(line.count(MARK) for line in lines_of(name))
    # the test values of the bridge are plain enough for gitleaks to pass them unmarked: the marks left are those of
    # the allowed places, which the guard must still see
    missing = [name for name, (count, _) in ALLOWED_MARKS.items() if counts[name] != count]
    assert not missing, f"the guard no longer sees the marks of: {missing}"
    faults = faulty_marks(counts)
    assert not faults, "\n".join(faults)


def test_each_mark_carries_the_whole_phrase():
    """A mark without the phrase in an allowed place (federation.rs, at the end of a real token, same number of marks)
    is refused by the guard. Each marked line carries the whole phrase, allowed place or test file; the number of marks
    changes nothing."""
    token = 'let token = "value";'
    assert marks_without_phrase("extensions/sparql/bridge/src/federation.rs", [f"{token} // {PHRASE}"]) == []
    assert marks_without_phrase("extensions/sparql/bridge/src/federation.rs", ["x", f"{token} // {MARK}"]) == [2]
    assert marks_without_phrase("tests/x.rs", [f"{token} // {MARK}"]) == [1]
    assert marks_without_phrase(".gitleaksignore", [f"# before their mark \"{MARK}\""]) == [1]
    faults = [f"{name}, line {n}: the mark {MARK} without \"{PHRASE}\""
              for name in tracked() for n in marks_without_phrase(name, lines_of(name))]
    assert not faults, "\n".join(faults)


# Under macOS, `mktemp` and `mktemp -d` without a template create in the user's temporary folder, whatever TMPDIR is.
# What they create would escape the folder of each verification, its removal, and the search for leftover processes.
# Every `mktemp` of a tracked script takes a template (`XXXXXX`), without -t.
MKTEMP = re.compile(r"(?<![\w.$-])mktemp\b([^)|;&`\n]*)")


def mktemp_without_template(line):
    """The `mktemp` calls of a script line that have no template (or go through -t)."""
    if line.lstrip().startswith("#"):
        return []
    faults = []
    for m in MKTEMP.finditer(line):
        words = m.group(1).split()
        options = [w for w in words if w.startswith("-")]
        if any(not re.fullmatch(r"-[dqu]+", w) for w in options) or not any("XXXXXX" in w for w in words if w not in options):
            faults.append(m.group(0).strip())
    return faults


def script(name):
    if name.endswith(".sh") or re.fullmatch(r"\.forgejo/workflows/[^/]+\.ya?ml", name):
        return True
    first = (lines_of(name) or [""])[0]
    return bool(re.match(r"#!.*\b(?:ba)?sh\b", first))


def test_each_mktemp_of_a_script_has_a_template():
    forbidden = ['tmp="$(mktemp)"', 'work="$(mktemp -d)"', "x=`mktemp -d`", "mktemp -q", "mktemp -d; echo",
                 'mktemp -t test', 'mktemp -d -t "test.XXXXXXXX"', 'mktemp --tmpdir "a.XXXXXXXX"',
                 'LOGS="${VERIFY_LOGS_DIR:-$(mktemp -d)}"', "a=$(mktemp -d) b=$(mktemp)"]
    for text in forbidden:
        assert mktemp_without_template(text), text
    allowed = ['work="$(mktemp -d "${TMPDIR:-/tmp}/secrets.XXXXXXXX")"', 'probe="$(mktemp "$file.clock.XXXXXXXX")"',
               'mktemp -q "$latch/mark.XXXXXXXX"', "# while `mktemp` was taken", "tmp_path_factory.mktemp(\"x\")",
               "  # `draft=\"$(mktemp ...)\"`, before"]
    for text in allowed:
        assert not mktemp_without_template(text), text
    faults, read = [], 0
    for name in tracked():
        if not script(name):
            continue
        read += 1
        for n, line in enumerate(lines_of(name), 1):
            faults += [f"{name}:{n}: {call}" for call in mktemp_without_template(line)]
    # the repository tracks more than fifteen scripts: fewer means the guard no longer sees them
    assert read > 15, "the guard no longer sees the scripts"
    assert not faults, "mktemp without a template (it ignores TMPDIR under macOS):\n" + "\n".join(faults)


# A program started through `command` (`command sleep 1`), in a subshell that traps TERM, lets TERM end that subshell
# under bash 3.2 (/bin/bash on macOS): the trap never runs (test_run_in_folder.py shows it). A
# script starts its programs by their name or their path; `command -v` and `command -V` only look a program up.
COMMAND_LAUNCH = re.compile(r"(?:^|[;&|({`!]|\bthen\b|\bdo\b|\belse\b|\btime\b)\s*command\s+(?!-[vV]\b)[\w./\"'$-]")


def command_launches(line):
    """The programs that a line of shell starts through `command`; a comment is not read."""
    code = "" if line.lstrip().startswith("#") else line
    return COMMAND_LAUNCH.findall(code)


def test_no_script_starts_a_program_through_command():
    for text in ["command sleep 1", "  command sleep 1", "x; command tail -f f", "if true; then command cat a; fi",
                 "( command sleep 1 )", "a && command -p ls", "if ! command grep -q a f; then",
                 "time command sleep 1"]:
        assert command_launches(text), text
    for text in ["command -v busybox > /dev/null || return 0", "if ! command -V curl; then", "# command sleep 1",
                 "if ! command -v pkill > /dev/null; then", "time command -v sleep",
                 "echo 'the command line'", "the greycat command would"]:
        assert not command_launches(text), text
    faults, read = [], 0
    for name in tracked():
        if not script(name):
            continue
        read += 1
        for n, line in enumerate(lines_of(name), 1):
            if command_launches(line):
                faults.append(f"{name}:{n}: {line.strip()}")
    assert read > 15, "the guard no longer sees the scripts"
    assert not faults, "a program started through `command` (TERM ends a trapping subshell under bash 3.2):\n" + \
        "\n".join(faults)


# --- Fail fast in the tests (docs/verification.md, "Fail fast in the tests") ------------------------------------------
# Each suite stops at the first failing test and gives each test a timeout: -x and pytest-timeout for pytest,
# cargo-nextest for the bridge, a timeout per run of `greycat test`; each job of the continuous integration has a
# timeout.
# No test waits blindly. Each pause of a test file (`time.sleep(` in Python, `thread::sleep(` or `time::sleep(` in
# Rust, in a `tests/` folder or in a `#[cfg(test)] mod` module of a source file, and `sleep <number>` in the shell
# text of either, the fake programs that the tests write, or `sleep` started from a list of arguments) is counted
# here, by class, each with the reason for it:
#   a        bounded wait for an observable state, which fails clearly at the deadline;
#   c        real time is the subject of the test (timeout, lock expiry, silence that must last, slow fake
#            server, pace): kept and bounded;
#   fake     the text of a fake program started by the test (`python -c "...time.sleep(97)"`, a fake GreyCat that
#            sleeps until it is stopped), or a text that names a pause (an assertion, a docstring).
# A fixed pause that waits for a state without looking at it has no class: it becomes a wait for that state. A pause
# of the tested code goes through a function that the test replaces (`pause=`, `sleep=`), or through a test setting:
# the test does not wait its real time.
# One pause more, or one less, makes the guard fail.
PAUSES = {
    "scripts/test_smoke_test.py": ({"a": 2}, "bounded wait for the local stack"),
    "scripts/test_verify.py": ({"a": 8, "c": 1, "fake": 15}, "bounded wait for the end of a process or for a mark, "
                                 "and for the other run's mark inside a step; two runs kept side by side for 0.3 s; "
                                 "fake processes left behind by a step, slow fake steps, and the assertions that name "
                                 "them"),
    "scripts/test_walkthrough.py": ({"fake": 3}, "a fake block that outlives its timeout, and the message that "
                                    "names it"),
    "extensions/sparql/w3c-conformance/test_run_local.py": ({"a": 1, "fake": 7}, "bounded wait for the end of the fake "
                                                      "GreyCat; fake launcher and bridge that wait until they are "
                                                      "stopped"),
    "extensions/sparql/tools/test_bulk_loader_stop.py": ({"a": 1, "fake": 2}, "word awaited in the log; slow fake GreyCat"),
    "extensions/sparql/tools/test_bulk_loader_lease.py": ({"a": 3}, "awaited heartbeats, bounded (period replaced by "
                                                "brisk)"),
    "extensions/sparql/tools/test_bulk_loader_hold.py": ({"a": 1, "fake": 1}, "call awaited in the log; slow fake GreyCat"),
    "extensions/sparql/tools/test_bulk_loader_recovery.py": ({"a": 1, "fake": 1}, "awaited heartbeats, bounded; a process "
                                                       "started by a generated test, that the run must stop"),
    "extensions/sparql/tools/test_integration_loading.py": ({"a": 6}, "start and stop of the test servers, bounded"),
    "extensions/sparql/tools/test_integration_out_of_order_runs.py": ({"a": 3}, "a background task awaited while it waits "
                                                                "and while it runs, then its result, bounded"),
    "extensions/sparql/tools/test_integration_native_timeout.py": ({"a": 1, "c": 1}, "return of the server after the cut, "
                                                          "bounded; spaced reads: nothing appears later"),
    "extensions/sparql/tools/test_integration_federation.py": ({"a": 2, "c": 1}, "bounded stop and start; throughput "
                                                         "ceiling"),
    "extensions/sparql/tools/test_integration_lost_hold.py": ({"a": 1}, "end of the group of the killed server"),
    "extensions/sparql/tools/test_integration_restore.py": ({"a": 1}, "line of the bridge's log, written through a queue, "
                                                      "bounded"),
    "extensions/sparql/tools/test_port_isolation.py": ({"a": 2, "c": 2, "fake": 1}, "the fake placeholder awaited until it "
                                                  "answers and until it lets the port go, bounded; the placeholder "
                                                  "kept serving a second before GreyCat or the thief; a fake launcher "
                                                  "that waits for its signal"),
    "extensions/sparql/tools/test_integration_concurrent_actions.py": ({"c": 1}, "bounded back-off of a refused client"),
    "scripts/test_greycat_test_parallel.py": ({"a": 5, "fake": 25}, "bounded waits for the start "
                                                                 "of the fake GreyCat and for the end of a stopped "
                                                                 "process; fake modules that sleep until they are "
                                                                 "stopped (some ignoring TERM, one after killing its "
                                                                 "worker), fake processes left behind (four in the "
                                                                 "group of the module, of 3 s to 30 s), stand-ins "
                                                                 "with the command line of the script (one that "
                                                                 "survives its first TERM), a docstring and their "
                                                                 "bounded waits for that command line or that trap; "
                                                                 "fake ones that wait, bounded, for another to start, "
                                                                 "for their entry or for the script to read their "
                                                                 "process, and one that fails 1 s after another; a "
                                                                 "fake ps that holds the reads of the script, "
                                                                 "bounded, until a module has started"),
    "extensions/sparql/tools/test_integration_held_graph.py": ({"c": 1}, "pace of the concurrent writer"),
    "extensions/sparql/tools/test_integration_background_word_index.py": ({"a": 2}, "client and indexing queue, bounded"),
    "extensions/sparql/tools/test_integration_service_procedure.py": ({"c": 4}, "long write in progress, transaction "
                                                                "invisible from outside; parametrised offset of the crossing"),
    "extensions/sparql/tools/test_integration_index_reload.py": ({"c": 4}, "large write in progress, invisible from "
                                                                 "outside; pace and back-off of the concurrent clients"),
    "extensions/sparql/tools/test_integration_storage_footprint.py": ({"a": 1}, "bounded wait for the storage size to come "
                                                              "back at rest"),
    "extensions/sparql/tools/test_integration_structures.py": ({"a": 1}, "bounded wait for the word index queue"),
    "extensions/sparql/tools/test_integration_recovery.py": ({"a": 4, "c": 1}, "bounded start, stop and session refusal; "
                                                      "freeze of 9 s, more than GC_LOCK_EXPIRY_SECONDS"),
    "extensions/sparql/tools/test_integration_roles.py": ({"a": 12, "c": 1}, "states of the tasks, folders, uploads and "
                                                     "readiness file, bounded; 2 s silence of the loader file"),
    "extensions/sparql/tools/test_bulk_sort_fingerprint_and_probe.py": ({"c": 1}, "the gzip header is dated to the second"),
    "extensions/sparql/bridge/tests/common/mod.rs": ({"a": 1, "c": 1}, "start of the bridge; silent fake GreyCat"),
    "extensions/sparql/bridge/src/greycat.rs": ({"a": 1}, "connection awaited by the fake GreyCat, bounded"),
    "extensions/sparql/bridge/tests/connections.rs": ({"a": 12, "c": 2}, "bounded start, answers, stops and states; "
                                                      "slow reader, budget that never exceeds its share"),
    "extensions/sparql/bridge/tests/writes.rs": ({"a": 3, "c": 2}, "until and gates of the fake GreyCats; slow fake "
                                                     "GreyCat, pace of the health checks"),
    "extensions/sparql/bridge/tests/operations.rs": ({"a": 6, "c": 4}, "awaited start, stop and states, bounded; "
                                                        "refill of the throttle per /48, memory readings, client that "
                                                        "leaves after a given time, pace of the departures"),
    "extensions/sparql/bridge/tests/operations_response_budget.rs": ({"a": 6, "c": 7}, "budget filled, 499 lines in "
                                                                        "the counters, bounded; slow clients and fake GreyCat"),
    "extensions/sparql/bridge/tests/operations_limits.rs": ({"a": 4, "c": 5}, "bounded; 499 lines in the counters; "
                                                                "sends stalled for more than 5 s, slow readers"),
    "extensions/sparql/bridge/tests/operations_refusals_and_shutdown.rs": ({"a": 3, "c": 8}, "bounded; first 503s, "
                                                                       "compute stopped with 499; slow clients and fake "
                                                                       "GreyCat, 1.5 s silence"),
    "extensions/sparql/bridge/tests/operations_send_resumption.rs": ({"a": 6, "c": 9}, "bounded; places returned to "
                                                                       "the budget, call that reached the fake GreyCat; "
                                                                       "slow clients and fake GreyCat"),
    "extensions/sparql/bridge/tests/safety_net.rs": ({"a": 1}, "awaited storage reading, bounded to 20 s"),
    "extensions/sparql/bridge/tests/federation.rs": ({"a": 3, "c": 5}, "awaited source and bridge, bounded; slow "
                                                      "sources, 2 s silence after the cut requests"),
    "extensions/sparql/bridge/tests/nesting.rs": ({"a": 1, "c": 4}, "compute processes and refused LOAD, bounded; "
                                                       "slow or silent document servers"),
    "extensions/sparql/bridge/tests/isolation.rs": ({"a": 7, "c": 2}, "bounded compute processes; memory readings"),
    "extensions/sparql/bridge/tests/write_lock.rs": ({"a": 2, "c": 4}, "until, gate of the fake GreyCat; 0.5 s "
                                                  "silences, slow fake GreyCat, offset moments of the lock rhythm"),
    "deploy/launcher/tests/test_run.py": ({"a": 3, "c": 4, "fake": 14}, "wait_for, and a compaction that waits "
                                                "for the test's go-ahead, bounded; lease not yet expired, second "
                                                "instance that had every chance; fake GreyCat, curl and busybox that "
                                                "hang, are slow, or wait until they are stopped; a fake date slowed "
                                                "by 0.5 s that widens the window of two acquisitions; the renewal "
                                                "file read every 0.05 s for 3 s; four checks of the watcher that "
                                                "fail; a fake sleep that makes a pause of the launcher last 30 s, and "
                                                "passes the others on"),
    "deploy/launcher/tests/conftest.py": ({"a": 2}, "bounded waits for a heartbeat of the keeper (heartbeat_seen), "
                                               "and for the end of another instance's hold on the lock "
                                               "(taken_by_another)"),
    "deploy/launcher/tests/test_run_compaction_marker.py": ({"fake": 1}, "a fake defrag that holds another "
                                                                  "instance's name in the lock's file until the "
                                                                  "keeper stops it, bounded to 15 s"),
    "deploy/launcher/tests/test_run_bounded_stop.py": ({"a": 1}, "a fake GreyCat that waits for the gate, "
                                                             "bounded to 60 s"),
    "deploy/launcher/tests/test_run_in_folder.py": ({"a": 1, "fake": 1}, "bounded wait for the fake GreyCat, "
                                                          "and a fake GreyCat that writes until it is stopped"),
    "deploy/launcher/tests/test_run_passwords_and_launches.py": ({"a": 1, "fake": 3}, "a failing download that "
                                                                       "waits for the placeholder server, bounded; "
                                                                       "slow warm-up queries, a process that shows a "
                                                                       "word to ps, a fake GreyCat that waits until "
                                                                       "it is stopped"),
    "deploy/launcher/tests/test_lock_stop.py": ({"fake": 4}, "fake GreyCat slower to stop than the lock expiry, "
                                                       "slow compaction, serving until it is stopped (bounded)"),
    "extensions/sparql/tools/test_integration_tokens.py": ({"fake": 1}, "a fake curl that makes each password setting 3 s "
                                                          "longer, the subject of the test"),
    "deploy/launcher/tests/test_run_lock_races.py": ({"c": 2, "fake": 1}, "length of the cut, silence after it; "
                                                          "a fake command slowed once by the test"),
    "deploy/launcher/tests/test_run_lock_transient_files.py": ({"c": 3}, "dead launcher, stop order before "
                                                                           "GC_STOP_TIMEOUT_SECONDS, silence"),
    "deploy/launcher/tests/test_run_lock_maintenance.py": ({"a": 1, "c": 1, "fake": 2}, "wait_for; silence after "
                                                                   "the loss of the lock; slow fake compaction"),
    "deploy/launcher/tests/test_run_lock_volume_failures.py": ({"c": 6, "fake": 2}, "volume failures longer than "
                                                                     "the patience, silences; a writer that ignores "
                                                                     "TERM, a process that stands in for a launcher"),
    "deploy/launcher/tests/test_run_lock_protected_and_clock.py": (
        {"a": 3, "c": 2, "fake": 7}, "bounded readings; silence, deaths 3 s apart; the `sleep 1` of the launcher's "
                                     "loop, named to see it go round; slow fake restore; a live child process; a fake "
                                     "ln held 1.5 s so that the keeper freezes in the middle of a creation, and one "
                                     "held 3 s so that a stop comes during the acquisition"),
    "deploy/launcher/tests/test_run_writers.py": ({"a": 2, "c": 5, "fake": 6}, "bounded waits for the fake "
                                                        "GreyCat's TERM trap and for the watcher's pause; a foreign "
                                                        "process whose ID is written in the protected processes file; "
                                                        "keepers that live and send nothing; a restore of 3 s; the "
                                                        "test's clock moved once, 2.5 or 3 s later; a download of 7 s, "
                                                        "past the expiry; a command of 1 s that lets the watchdog "
                                                        "reach its nap; a witness watched for a second, which must "
                                                        "outlive a stop"),
    "deploy/launcher/tests/test_run_lock_signals.py": ({"a": 1, "c": 7, "fake": 1}, "bounded; ignored signals, "
                                                               "lease that stays fresh, delayed arrival of the "
                                                               "second instance; a fallback never reached when the "
                                                               "trap works"),
    "deploy/launcher/tests/test_run_lock_kill_matrix.py": ({"a": 2, "c": 6}, "bounded readings; stale lease, "
                                                                       "silences"),
    "deploy/launcher/tests/test_lock.py": ({"a": 1, "c": 1, "fake": 5}, "bounded wait for an entry created again; "
                                                "three heartbeats missed that the keeper must outlast; a writer that "
                                                "ignores TERM until it is killed, a launcher and a writer that wait "
                                                "until the test kills them; a fake sleep whose pauses of the keeper "
                                                "fail, and that passes the others on"),
    "deploy/launcher/tests/test_lock_lease.py": ({"a": 2, "c": 4, "fake": 15}, "bounded waits for a state of "
                                                     "the bench, the keeper's close of the test's clock among them; "
                                                     "three heartbeats that fail and must not end the "
                                                     "keeper; a heartbeat the volume holds 4 s; the test's clock moved "
                                                     "every 0.3 s while another process renews the lease; eight "
                                                     "heartbeats that fail into a full pipe; fake volume commands that "
                                                     "wait, bounded, for the test's go-ahead or for one another (pause, "
                                                     "barrier, blocked volume, blocked listing), and writers that wait "
                                                     "until they are killed, four of them deaf to TERM"),
    "deploy/launcher/tests/test_time_limit.py": ({"c": 2}, "a process that lasts a fraction of a second, "
                                                           "which a wait past the test's deadline must outlast"),
    "deploy/linux/tests/test_scripts.py": ({"a": 3, "fake": 1}, "bounded waits for the end of a process group and for "
                                          "the health server; a fake restic that waits, as a slow repository would"),
    "extensions/sparql/deploy/tests/test_automate.py": ({"a": 2, "fake": 1}, "bounded waits for the end of a process "
                                                       "group and for the health server; a fake task that runs until "
                                                       "it is stopped"),
    "examples/sparql/compare-oxigraph/tests/test_backup.py": ({"fake": 2}, "a fake restic and a fake oxigraph that hang "
                                                             "until their bound"),
    "examples/sparql/compare-oxigraph/tests/test_gate.py": ({"c": 1}, "a client that sends its request one byte at a "
                                                           "time, slower than the gate allows"),
    "examples/sparql/compare-oxigraph/tests/test_load.py": ({"fake": 1}, "a fake oxigraph that runs until it is stopped"),
    "examples/sparql/compare-oxigraph/tests/test_scripts.py": ({"a": 1, "fake": 10}, "bounded wait for the end of a "
                                                              "process group; fake programs that run until they are "
                                                              "stopped, wait for a mark or fail late"),
    "examples/sparql/dbpedia/test_list_dumps.py": ({"c": 1}, "a slow fake server, one byte at a time"),
    "examples/sparql/eurovoc/test_fetch_eurovoc.py": ({"c": 1}, "a slow fake server, one byte at a time"),
}
PAUSE_CLASSES = {"a", "c", "fake"}
RUST_PAUSE = re.compile(r"(?:thread|time)::sleep\(")
# `sleep 0.1`, `sleep 60 &`, `exec sleep 300`, `sleep "${DURATION:-30}"`, `sleep $n`, `sleep {seconds}` (an f-string):
# a pause of the shell, in the text of a fake program, fixed or variable
# A `sleep` glued to an escape sequence of the Python source (`'#!/bin/bash\nsleep 1.5'`, `\t`, `\r`, `\f`, `\0`) counts
# too: the `n` of `\n` is a letter, and a word boundary alone would miss it. Only a letter, digit or `_` of the same
# word (`nosleep`) rules it out. A duration without a leading digit (`sleep .5`) and `sleep infinity` count as well.
SHELL_PAUSE = re.compile(r"(?:(?<![A-Za-z0-9_])|(?<=\\[ntrf0]))sleep\s+(?:[0-9]|\.[0-9]|infinity\b|\"?\$|\{)")
# `["sleep", "30"]`, `("sleep", f"{n}")`, `["/bin/sleep", str(n)]`, `Command::new("sleep").arg(n.to_string())`: the
# same program, started from a list of arguments rather than from a shell text. Its argument is a number, quoted or
# not, `infinity`, a variable or an expression; a quoted word ("30 seconds", "in") is not a duration, and
# `setattr(…, "sleep", …)` or `patch.object(…, "sleep", …)` replaces a pause rather than making one.
LIST_PAUSE = re.compile(r"[\"'](?:[\w./-]*/)?sleep[\"']\s*(?:,|\)\s*\.args?\(\s*[\[&]*)\s*"
                        r"(?:f?[\"'](?:[0-9.]+|infinity|%[ds]|\$\{?\w[^\"']*|\{[^\"']*\})[\"']"
                        r"|[0-9]|(?!lambda\b)[A-Za-z_][\w.!]*(?:\(|\s*[\],)]))")
# `setattr(time, "sleep", …)`, `patch.object(time, "sleep", …)`: the name of the pause, replaced
REPLACED_PAUSE = re.compile(r"(?:setattr|patch\.object)\(\s*[^,()]+,\s*$")


def list_pauses(text):
    """The pauses started from a list of arguments; `sleep` named as the attribute a test replaces is not one."""
    return sum(1 for m in LIST_PAUSE.finditer(text)
               if not REPLACED_PAUSE.search(text[text.rfind("\n", 0, m.start()) + 1:m.start()]))


def is_test_file(name):
    """A Python test file (`test_*.py`, `conftest.py`) or a Rust one (under a `tests/` folder, or a source file whose
    test modules `#[cfg(test)] mod ... { ... }` are counted)."""
    base = name.rsplit("/", 1)[-1]
    return (name.endswith(".py") and (base.startswith("test_") or base == "conftest.py")) or name.endswith(".rs")


def rust_test_modules(text):
    """The text of the test modules of a Rust source file: from `#[cfg(test)]` followed by `mod ...` in the first
    column, to the `}` line in the first column that closes it."""
    out, inside, previous = [], False, ""
    for line in text.splitlines():
        if not inside and previous.startswith("#[cfg(test)]") and line.startswith("mod "):
            inside = True
        if inside:
            out.append(line)
            if line.startswith("}"):
                inside = False
        previous = line
    return "\n".join(out)


def pauses(name, text):
    """The number of pauses of a test file, those of the shell included: in Rust outside a `tests/` folder, in its test
    modules only."""
    if name.endswith(".py"):
        return text.count("time.sleep(") + len(SHELL_PAUSE.findall(text)) + list_pauses(text)
    if "/tests/" not in f"/{name}":
        text = rust_test_modules(text)
    return len(RUST_PAUSE.findall(text)) + len(SHELL_PAUSE.findall(text)) + list_pauses(text)


def faulty_pauses(counts):
    """What is wrong between the counted pauses (`counts`, per file) and the PAUSES inventory."""
    faults = []
    for name, count in sorted(counts.items()):
        if not count:
            continue
        if name not in PAUSES:
            faults.append(f"{name}: {count} pauses outside the PAUSES inventory: wait for a state with a deadline, "
                          "or go through a function replaced in the tests; otherwise list them, by class, with "
                          "their reason")
            continue
        classes, why = PAUSES[name]
        if sum(classes.values()) != count:
            faults.append(f"{name}: {count} pauses, {sum(classes.values())} listed in PAUSES")
        if set(classes) - PAUSE_CLASSES or not why.strip():
            faults.append(f"{name}: unknown class or empty reason in PAUSES")
    for name in PAUSES:
        if not counts.get(name):
            faults.append(f"{name}: listed in PAUSES without a pause: remove the line")
    return faults


def test_a_shell_pause_glued_to_an_escape_sequence_is_counted():
    """A `sleep` right after `\\n`, `\\t` or `\\r` in the text of a fake program is counted: a pattern that wants a
    word boundary would miss it, since the `n` of `\\n` is a letter."""
    assert pauses("x/test_a.py", r"""w('#!/bin/bash\nsleep 1.5\nexec x'); f'a\tsleep {n}'; 'b\rsleep "$D"'""") == 3
    assert pauses("x/test_a.py", r"""'c\fsleep 1'; 'd\0sleep 2'""") == 2
    assert pauses("x/test_a.py", "'c;sleep 2'; 'd sleep 3'; '(sleep 4)'") == 3
    # a letter, digit or `_` of the same word still rules it out, and so does a backslash before another letter
    assert pauses("x/test_a.py", r"""'nosleep 3; asleep 1; _sleep 2; 2sleep 1; \xsleep 1'""") == 0


def test_a_shell_pause_without_a_leading_digit_is_counted():
    """`sleep .5` and `sleep infinity` are counted, though they start with neither a digit, a variable nor a
    placeholder."""
    assert pauses("x/test_a.py", "'sleep .5'; 'exec sleep infinity'; r'#!/bin/sh\\nsleep .25'") == 3
    assert pauses("x/test_a.py", "'sleep in a bed'; 'sleep infinityx 1'; 'sleep .x'") == 0


def test_fail_fast_each_pause_of_a_test_is_listed_with_its_class():
    assert pauses("x/test_a.py", "time.sleep(1)\nx = 'time.sleep(2)'") == 2
    assert pauses("a/tests/b.rs", "std::thread::sleep(d); tokio::time::sleep(d).await; sleep_ms(1)") == 2
    # the shell pauses of the fake programs, fixed or variable, are counted
    assert pauses("x/test_a.py", "fake = 'sleep 60 & wait; exec sleep 0.1; sleep \"$n\"; nosleep 3; sleep in'") == 3
    assert pauses("x/test_a.py", "f'sleep {seconds}; sleep ${D:-30}; sleep \"${D:-30}\"'") == 3
    assert pauses("a/tests/b.rs", "let fake = \"trap '' TERM; sleep 30\";") == 1
    # and so are those started from a list of arguments; a replaced pause is not one
    assert pauses("x/test_a.py", "Popen([\"sleep\", \"30\"]); Popen(('sleep', f'{n}')); "
                                 "Popen([\"sleep\", \"$D\"])") == 3
    assert pauses("a/tests/b.rs", "Command::new(\"sleep\").arg(\"5\"); Command::new(\"sleep\").args([\"5\"])") == 2
    assert pauses("x/test_a.py", "monkeypatch.setattr(m.time, \"sleep\", lambda _: None); x = [\"sleep\", \"in\"]") == 0
    assert pauses("x/test_a.py", "Popen([\"sleep\", str(n)]); Popen([\"sleep\", n]); Popen([\"/bin/sleep\", \"30\"])"
                                 ) == 3
    assert pauses("a/tests/b.rs", "Command::new(\"sleep\").arg(n.to_string());") == 1
    assert pauses("x/test_a.py", "Popen([\"sleep\", 30]); Popen([\"sleep\", \"infinity\"]); "
                                 "Popen([\"sleep\", \"%d\" % n])") == 3
    assert pauses("a/tests/b.rs", "Command::new(\"sleep\").arg(format!(\"{n}\"));") == 1
    assert pauses("x/test_a.py", "monkeypatch.setattr(t, \"sleep\", f); Popen([\"sleep\", \"30\"])") == 1
    assert pauses("x/test_a.py", "with patch.object(time, \"sleep\", waits.append):") == 0
    assert pauses("x/test_a.py", "say(\"sleep\", \"30 seconds\")\nmonkeypatch.setattr(t, \"sleep\", waits.append)") == 0
    assert is_test_file("extensions/sparql/tools/conftest.py") and is_test_file("a/tests/common/mod.rs")
    assert not is_test_file("extensions/sparql/tools/bulk_load.py")
    source = "fn f() { std::thread::sleep(d); }\n#[cfg(test)]\nmod tests {\n    fn t() { std::thread::sleep(d); }\n}\nfn g() {}\n"
    assert pauses("a/src/main.rs", source) == 1 and pauses("a/tests/main.rs", source) == 2
    assert faulty_pauses({"scripts/test_verify.py": 24}) == [
        f"{name}: listed in PAUSES without a pause: remove the line" for name in PAUSES if name != "scripts/test_verify.py"]
    assert len(faulty_pauses({**{name: sum(c.values()) for name, (c, _) in PAUSES.items()}, "x/test_new.py": 1})) == 1
    # the guard itself writes the forms it looks for
    counts = {name: pauses(name, "\n".join(lines_of(name))) for name in tracked()
              if is_test_file(name) and name != "tests/test_guard.py"}
    assert sum(counts.values()) > 200, "the guard no longer sees the pauses of the tests"
    faults = faulty_pauses(counts)
    assert not faults, "\n".join(faults)
    assert not [name for name in counts if re.search(r"from time import[^\n]*\bsleep\b|import time as ",
                                                      "\n".join(lines_of(name)))], "time.sleep imported under another name"


def test_fail_fast_each_suite_stops_at_the_first_failure_with_a_timeout_per_test():
    """Each pytest suite of verify.sh passes -x and --timeout=30 with pytest-timeout; the bridge goes through
    cargo-nextest, stopping at the first failure with a 30 s timeout; `greycat test` has its timeout; each job of the
    continuous integration has its own; a test that needs more than 30 s declares its own timeout, with the reason
    written beside it."""
    for level in ("quick", "full"):
        listed = subprocess.run(["bash", str(ROOT / "scripts" / "verify.sh"), level, "--list"], capture_output=True,
                                text=True, check=True).stdout.splitlines()
        assert listed
        for line in listed:
            if "pytest" in line:
                assert " -x " in line and " --timeout=30 " in line and "pytest-timeout==" in line, line
            assert "cargo test" not in line and "--no-fail-fast" not in line, line
            if line.split()[0] in ("bridge", "bridge-debug"):
                assert "cargo nextest run" in line, line
    nextest = (ROOT / "extensions" / "sparql" / "bridge" / ".config" / "nextest.toml").read_text()
    assert "fail-fast = true" in nextest and 'slow-timeout = { period = "30s", terminate-after = 1 }' in nextest
    assert re.search(r'^GREYCAT_TIMEOUT_SECONDS="\$\{VERIFY_GREYCAT_TIMEOUT_SECONDS-[0-9]+\}"$',
                     (ROOT / "scripts" / "verify.sh").read_text(), re.M)
    # Every job of every workflow has its timeout (`timeout-minutes`, read without a YAML library: the guard has none).
    jobs_found = []
    for workflow in sorted((ROOT / ".forgejo" / "workflows").glob("*.y*ml")):
        jobs, current = {}, None
        in_jobs = False
        for line in workflow.read_text().splitlines():
            if re.match(r"^\S", line):
                in_jobs = line.rstrip() == "jobs:"
                current = None
            elif in_jobs and re.match(r"^  [\w-]+:\s*$", line):
                current = line.strip().rstrip(":")
                jobs[current] = ""
            elif current:
                jobs[current] += line + "\n"
        assert jobs, workflow.name
        jobs_found += [(f"{workflow.name}:{name}", body) for name, body in jobs.items()]
    assert len(jobs_found) >= 7, [name for name, _ in jobs_found]
    for name, body in jobs_found:
        assert re.search(r"^    timeout-minutes: \d+$", body, re.M), name
    for name in tracked():
        if not name.endswith(".py"):
            continue
        text = lines_of(name)
        for n, line in enumerate(text):
            if "pytest.mark.timeout(" in line and name != "tests/test_guard.py":
                assert "#" in line or text[n - 1].lstrip().startswith("#"), f"{name}:{n + 1}: a timeout without its reason"


# --- the line patterns of the workstation -----------------------------------------------------------------------------
# Lines that no tracked file may hold, written as regular expressions. They are not written here: they are read on the
# workstation (GUARD_PATTERNS, or greycat/guard-patterns), like the words of an installation, with lines that the
# patterns must refuse and lines that they must let pass, so that the file checks itself.
PATTERN_KINDS = ("pattern", "refused", "allowed")


def line_patterns(text):
    """The patterns of a patterns file, and the lines that check them. One `KIND<TAB>VALUE` per line; empty lines and
    comments (`#`) are ignored, and an unknown kind, a missing value or a pattern that does not compile stops the guard:
    - `pattern`: a regular expression (Python `re`), case-sensitive unless it starts with `(?i)`;
    - `refused`: a line that at least one pattern finds;
    - `allowed`: a line that no pattern finds."""
    kinds = {kind: [] for kind in PATTERN_KINDS}
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        kind, _, value = line.partition("\t")
        assert kind in PATTERN_KINDS and value.strip(), (
            f"patterns file, line {n}: {line!r}: expected KIND<TAB>VALUE, KIND among {', '.join(PATTERN_KINDS)}")
        if kind == "pattern":
            try:
                value = re.compile(value)
            except re.error as error:
                raise AssertionError(f"patterns file, line {n}: {line!r}: {error}") from None
        kinds[kind].append(value)
    return kinds


def matches_a_pattern(line, patterns):
    return any(pattern.search(line) for pattern in patterns)


LINE_PATTERNS_FILE = patterns_file()
LINE_PATTERNS = line_patterns(LINE_PATTERNS_FILE.read_text(encoding="utf-8")) if LINE_PATTERNS_FILE else None


def test_the_patterns_file_is_read_and_checks_its_patterns(tmp_path):
    # made-up patterns: the real ones are read on the workstation
    read = line_patterns("# comment\n\npattern\t(?i)\\bforbidden[\\s_-]*[0-9]+\npattern\t\\bSecret\\b\n"
                         "refused\tForbidden 12\nrefused\ta Secret\nallowed\ta secret\n")
    assert len(read["pattern"]) == 2 and read["refused"] == ["Forbidden 12", "a Secret"]
    assert read["allowed"] == ["a secret"]
    for line in ("forbidden-3", "FORBIDDEN_40", "the Secret", *read["refused"]):
        assert matches_a_pattern(line, read["pattern"]), line
    for line in ("forbidden", "Secrets", "SECRET", *read["allowed"]):
        assert not matches_a_pattern(line, read["pattern"]), line
    for wrong in ("other\tX\n", "pattern\t\n", "pattern X\n", "pattern\t(unclosed\n"):
        with pytest.raises(AssertionError, match="patterns file, line 1"):
            line_patterns(wrong)
    # the file: GUARD_PATTERNS first, then the user's configuration folder; GUARD_PATTERNS set to a missing file stops
    # the guard
    (tmp_path / "conf" / "greycat").mkdir(parents=True)
    (tmp_path / "conf" / "greycat" / "guard-patterns").write_text("pattern\tX\n")
    assert patterns_file({"XDG_CONFIG_HOME": str(tmp_path / "conf")}) == tmp_path / "conf" / "greycat" / "guard-patterns"
    assert patterns_file({"HOME": str(tmp_path / "empty")}) is None
    with pytest.raises(AssertionError, match="GUARD_PATTERNS"):
        patterns_file({"GUARD_PATTERNS": str(tmp_path / "missing")})


def test_no_tracked_line_matches_a_pattern_of_the_workstation():
    if LINE_PATTERNS is None:
        pytest.skip("no patterns file on this workstation (GUARD_PATTERNS, or greycat/guard-patterns in the "
                    "configuration folder): the line patterns are not looked for")
    patterns = LINE_PATTERNS["pattern"]
    assert patterns, f"{LINE_PATTERNS_FILE} lists no pattern"
    missed = [line for line in LINE_PATTERNS["refused"] if not matches_a_pattern(line, patterns)]
    assert not missed, f"{LINE_PATTERNS_FILE}: refused lines that no pattern finds:\n" + "\n".join(missed)
    passed = [line for line in LINE_PATTERNS["allowed"] if matches_a_pattern(line, patterns)]
    assert not passed, f"{LINE_PATTERNS_FILE}: allowed lines that a pattern finds:\n" + "\n".join(passed)
    found = [f"{name}:{n}" for name in tracked()
             for n, line in enumerate(lines_of(name), 1) if matches_a_pattern(line, patterns)]
    assert not found, f"lines that a pattern of {LINE_PATTERNS_FILE} finds:\n" + "\n".join(found)


# --- The tools of the workstation are those of the platform ------------------------------------------------------


def test_the_workstation_takes_the_uv_of_the_platform():
    """Each mise.toml pins the uv version of verify_on_platform.sh: with `uv = "latest"`, the workstation and the
    platform would run two versions of uv."""
    pinned = re.findall(r"^UV_VERSION=(\S+)$", "\n".join(lines_of("scripts/platform/verify_on_platform.sh")), re.M)
    assert len(pinned) == 1, pinned
    files = [name for name in tracked() if name.rsplit("/", 1)[-1] == "mise.toml"]
    assert files, "the guard no longer sees the mise.toml files"
    for name in files:
        asked = re.findall(r'^uv\s*=\s*"([^"]*)"', "\n".join(lines_of(name)), re.M)
        assert asked == pinned, f"{name}: uv {asked}, the platform installs {pinned[0]}"


def test_the_workstation_takes_the_python_of_the_verification():
    """Python 3.15 is written in scripts/verify.sh (PYTHON_VERSION, which every step and every uv takes) and in each
    mise.toml. Nothing else holds them equal: each mise.toml asks for the Python of verify.sh."""
    pinned = re.findall(r"^PYTHON_VERSION=(\S+)$", "\n".join(lines_of("scripts/verify.sh")), re.M)
    assert len(pinned) == 1, pinned
    files = [name for name in tracked() if name.rsplit("/", 1)[-1] == "mise.toml"]
    assert files, "the guard no longer sees the mise.toml files"
    for name in files:
        asked = re.findall(r'^python\s*=\s*"([^"]*)"', "\n".join(lines_of(name)), re.M)
        assert asked == pinned, f"{name}: python {asked}, verify.sh takes {pinned[0]}"


# --- The launcher records GreyCat before it becomes GreyCat ------------------------------------------------------

def in_folder_body():
    """The lines of `in_folder` in the launcher, from its first line to its closing brace."""
    lines = lines_of("deploy/launcher/run.sh")
    start = lines.index("in_folder() {")
    return lines[start:lines.index("}", start) + 1]


def test_a_maintenance_greycat_records_itself_before_it_starts():
    """In `in_folder`, the child writes its own ID to the protected processes file and the announcement, checks that
    the launcher is alive, then becomes GreyCat (`exec`), in one command (WRITER): a kill of the run, or of the
    launcher, around the start of GreyCat cannot leave a GreyCat that nobody knows about. A test that runs the launcher
    cannot tell this order from a record after `&`, so this guard reads it. Without `$BASHPID`, missing
    from bash 3.2 (/bin/bash on macOS)."""
    body = in_folder_body()
    started = [line for line in body if line.rstrip().endswith("&") and '"$BASH" -c "$WRITER"' in line]
    assert len(started) == 1, "in_folder starts its child in more than one place, or not through WRITER"
    assert '"$PROTECTED" "$ANNOUNCE" "$ALIVE" "$$"' in started[0], started[0]
    writer = [line for line in lines_of("deploy/launcher/run.sh") if line.startswith("WRITER='")]
    assert len(writer) == 1, "WRITER is not defined once"
    line = writer[0]
    assert line.index('>> "$1"') < line.index("exec") and line.index('>> "$2"') < line.index("exec"), line
    assert line.index('>> "$2"') < line.index('alive "$4"') < line.index("exec"), line
    assert not [line for line in body if re.search(r'^\s*protect\b', line)], "in_folder records its child after starting it"
    assert "BASHPID" not in "\n".join(lines_of("deploy/launcher/run.sh")), "$BASHPID is missing from bash 3.2"
