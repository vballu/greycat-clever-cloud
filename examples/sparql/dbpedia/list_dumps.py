"""Lists the compressed Turtle files of a DBpedia dump folder, as absolute addresses.

The script reads the HTML index of the folder and prints the absolute address of each `.ttl.bz2` and `.ttl.gz` file it
links to, one per line, sorted, without duplicates. The output feeds `extensions/sparql/sources/cellar_upload.py` of the
extension, which streams each file into a Cellar bucket.

It stops with a non-zero exit code and a message on standard error when the index cannot be read, or when it lists no
such file. It never prints a partial list.

Usage: list_dumps.py FOLDER_ADDRESS
Example: list_dumps.py https://prod-dbpedia.inria.fr/dumps/lastUpdate/
"""

import sys
import time
import urllib.parse
import urllib.request
from html.parser import HTMLParser

SUFFIXES = (".ttl.bz2", ".ttl.gz")
TIMEOUT_SECONDS = 60


class Failure(Exception):
    """A reason to stop: the message goes to standard error as it is."""


class Links(HTMLParser):
    """Collects the `href` of every `<a>` element of a page."""

    def __init__(self):
        super().__init__()
        self.found = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.found += [value for name, value in attrs if name == "href" and value]


def read_within(response, seconds, clock=time.monotonic):
    """The whole body of `response`, read in chunks. The timeout of urlopen bounds each read only: past `seconds` in
    all, a server that trickles its answer stops the download with TimeoutError. read1 returns what one read of the
    socket brings: read would wait for a full chunk, and the deadline would only be checked between two of them."""
    deadline = clock() + seconds
    chunks = []
    while chunk := response.read1(1 << 16):
        if clock() > deadline:
            raise TimeoutError(f"the answer did not arrive in {seconds} s")
        chunks.append(chunk)
    return b"".join(chunks)


def fetch(address):
    """The final address of the index, after redirects, and its text. Replaced in the tests: they never go online."""
    with urllib.request.urlopen(address, timeout=TIMEOUT_SECONDS) as response:  # nosec B310  # the operator's index
        charset = response.headers.get_content_charset() or "utf-8"
        return response.geturl(), read_within(response, TIMEOUT_SECONDS).decode(charset)


def dump_files(base, html):
    """The absolute addresses of the compressed Turtle files that the index links to, sorted, without duplicates."""
    parser = Links()
    parser.feed(html)
    parser.close()
    addresses = set()
    for href in parser.found:
        address = urllib.parse.urljoin(base, href.strip())
        parts = urllib.parse.urlsplit(address)
        if parts.path.endswith(SUFFIXES):
            addresses.add(urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, "", "")))
    return sorted(addresses)


def list_dumps(address, fetch=fetch):
    """The dump files of the folder at `address`. Raises Failure when the index cannot be read or lists none."""
    if urllib.parse.urlsplit(address).scheme not in ("http", "https"):
        raise Failure(f"{address}: not an http:// or https:// address of a dump folder")
    # A folder address without its final slash would resolve relative links against its parent folder.
    folder = address if address.endswith("/") else address + "/"
    try:
        base, html = fetch(folder)
    except (OSError, UnicodeDecodeError, LookupError) as error:
        raise Failure(f"{folder}: the index cannot be read ({error})") from error
    files = dump_files(base, html)
    if not files:
        raise Failure(f"{folder}: the index lists no {' or '.join(SUFFIXES)} file")
    return files


def main(argv, fetch=fetch, out=sys.stdout, err=sys.stderr):
    """Prints the dump files, one per line. Returns the exit code: 0, 1 on failure, 2 on a usage error."""
    if len(argv) != 1:
        print("Usage: list_dumps.py FOLDER_ADDRESS", file=err)
        return 2
    try:
        files = list_dumps(argv[0], fetch=fetch)
    except Failure as failure:
        print(f"FAILED: {failure}", file=err)
        return 1
    for address in files:
        print(address, file=out)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
