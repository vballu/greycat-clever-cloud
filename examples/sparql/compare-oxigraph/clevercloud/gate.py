"""Password gate in front of Oxigraph: asks for a password, then relays to Oxigraph.

Oxigraph has no accounts: without this gate, its SPARQL endpoint would be open to anyone.
The gate listens on PORT, which run.sh always passes, expects the account OXIGRAPH_USER with OXIGRAPH_PASSWORD (HTTP basic
authentication), and relays every request to Oxigraph, which listens on a local address only (OXIGRAPH_UPSTREAM).
Without OXIGRAPH_PASSWORD, the gate refuses to start rather than open the endpoint to anyone.
GET / answers without a password: it is the health check of the platform, and it relays nothing. With
OXIGRAPH_QUERY_PAGE=1, GET / asks for the password like every other path, and relays the query page of Oxigraph; the
health check of the platform then takes the 401 for an application that answers, per the platform's documentation.
A client that sends or reads nothing for READ_SECONDS is cut, a client that has not sent its request line and headers
within HEADERS_SECONDS of their first byte is cut too, and at most CONNECTIONS_MAX connections are served at once: a client without the
password cannot hold every thread of the gate by trickling its headers.
"""

import base64
import hmac
import http.client
import os
import socket
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Headers that belong to one connection, or carry the password: they are never relayed.
HOP = {"connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade", "proxy-authorization",
       "proxy-authenticate", "host", "authorization", "content-length"}

UPSTREAM_SECONDS = 3600  # longest wait for one answer of Oxigraph
BODY_MAX = 64 * 1024 * 1024  # largest request body, held in memory: larger datasets go through the load (docs/operations.md, Loading)
CHUNK = 64 * 1024  # the answer of Oxigraph is relayed by pieces of this size
READ_SECONDS = 30  # longest silence of a client, while the gate reads its request or sends it the answer
# Longest time, in all, for the request line and the headers, counted from their first byte: an idle connection, such
# as a kept-alive one between two requests, waits READ_SECONDS for that byte instead, and is closed without a log line.
# READ_SECONDS bounds each read only: one byte every 20 s would never reach it.
HEADERS_SECONDS = 10
CONNECTIONS_MAX = 64  # connections served at once; any further one gets 503 and is closed at once
BUSY = (b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: text/plain; charset=utf-8\r\nContent-Length: 18\r\n"
        b"Connection: close\r\n\r\ngate is too busy\r\n")


class Server(ThreadingHTTPServer):
    """ThreadingHTTPServer that serves at most `connections` connections at once. A connection beyond is answered
    503, closed and logged, without a thread of its own."""

    daemon_threads = True

    def __init__(self, address, handler_class, connections=CONNECTIONS_MAX):
        super().__init__(address, handler_class)
        self.connections = connections
        self.slots = threading.BoundedSemaphore(connections)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            print(f"gate: {self.connections} connections at once, connection from {client_address[0]} refused (503)",
                  flush=True)
            try:
                request.sendall(BUSY)
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


def body_refusal(headers):
    """(status, message) when the body of a request is refused before it is read, or None. The body is read whole
    into memory: its length must be given, and stay under BODY_MAX."""
    if headers.get("Transfer-Encoding"):
        return 411, "send the body with a Content-Length, not Transfer-Encoding\n"
    raw = (headers.get("Content-Length") or "0").strip()
    if not (raw.isascii() and raw.isdigit()):
        return 400, "Content-Length is a whole number of bytes\n"
    if int(raw) > BODY_MAX:
        return 413, f"the body is larger than {BODY_MAX} bytes: load large datasets from Cellar\n"
    return None


def expected(user, password):
    """The expected Authorization header, or None when no password is set."""
    if not password:
        return None
    return "Basic " + base64.b64encode(f"{user or ''}:{password}".encode()).decode()


def allowed(header, authorization):
    """True when the request carries the expected Authorization header (compared in constant time)."""
    return authorization is not None and hmac.compare_digest((header or "").encode(), authorization.encode())


def handler(upstream, authorization, query_page=False):
    target = urllib.parse.urlsplit(upstream)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        # Without it, the socket waits for ever: a client that never ends its headers would hold its thread for good.
        timeout = READ_SECONDS
        headers_seconds = HEADERS_SECONDS

        def handle_one_request(self):
            """One request, its request line and headers within headers_seconds in all from their first byte. Past
            that deadline, a timer shuts the socket down: the read in progress ends, and the request is never served.
            Before that first byte, the connection is idle, as a kept-alive one between two requests: it waits
            READ_SECONDS (timeout), then closes without a line in the log."""
            try:
                first = self.rfile.peek(1)
            except TimeoutError:
                first = b""
            if not first:  # silent for READ_SECONDS, or closed by the client: no request, nothing to report
                self.close_connection = True
                return
            self.headers_lock = threading.Lock()
            self.reading_headers, self.headers_cut = True, False
            timer = threading.Timer(self.headers_seconds, self.cut_slow_headers)
            timer.daemon = True
            timer.start()
            try:
                super().handle_one_request()
            finally:
                timer.cancel()

        def cut_slow_headers(self):
            with self.headers_lock:
                if not self.reading_headers:
                    return
                self.headers_cut = True
            print(f"gate: no complete request from {self.client_address[0]} within {self.headers_seconds} s, "
                  "connection closed", flush=True)
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        def parse_request(self):
            if self.headers_cut:  # cut during the request line: nothing to parse, nothing to answer
                self.close_connection = True
                return False
            parsed = super().parse_request()
            with self.headers_lock:
                self.reading_headers = False
                if self.headers_cut:
                    # Headers cut short by the deadline: what was read is never taken for a request.
                    self.close_connection = True
                    return False
            return parsed

        def relay(self):
            if not query_page and self.path == "/" and self.command == "GET":
                return self.answer(200, b"Oxigraph: /query\n", {"Content-Type": "text/plain; charset=utf-8"})
            if not allowed(self.headers.get("Authorization"), authorization):
                # The body of a refused request is never read: the connection closes, so that its body is never
                # taken for the next request.
                self.close_connection = True
                return self.answer(401, b"password required\n", {"WWW-Authenticate": 'Basic realm="oxigraph"',
                                                                  "Content-Type": "text/plain; charset=utf-8",
                                                                  "Connection": "close"})
            refusal = body_refusal(self.headers)
            if refusal is not None:
                # The body is never read: the connection closes, so that it is never taken for the next request.
                self.close_connection = True
                return self.answer(refusal[0], refusal[1].encode(), {"Content-Type": "text/plain; charset=utf-8",
                                                                     "Connection": "close"})
            body = self.rfile.read(int((self.headers.get("Content-Length") or "0").strip()))
            headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
            connection = http.client.HTTPConnection(target.hostname, target.port, timeout=UPSTREAM_SECONDS)
            started = False
            try:
                connection.request(self.command, self.path, body=body or None, headers=headers)
                response = connection.getresponse()
                started = True
                self.stream(response)
            except OSError as error:
                if started:
                    # Part of the answer is already sent: the client sees a cut connection, never a wrong answer.
                    self.close_connection = True
                else:
                    self.answer(502, f"Oxigraph does not answer: {error}\n".encode(),
                                {"Content-Type": "text/plain; charset=utf-8"})
            finally:
                connection.close()

        def stream(self, response):
            """Relays the answer of Oxigraph piece by piece: a large result never sits whole in the memory."""
            self.send_response(response.status)
            for key, value in response.getheaders():
                if key.lower() not in HOP:
                    self.send_header(key, value)
            length = (response.getheader("Content-Length") or "").strip()
            no_body = self.command == "HEAD" or response.status in (204, 304) or response.status < 200
            chunked = not no_body and not (length.isascii() and length.isdigit())
            if chunked:
                self.send_header("Transfer-Encoding", "chunked")
            elif length.isascii() and length.isdigit():
                self.send_header("Content-Length", length)
            self.end_headers()
            if no_body:
                return
            while piece := response.read(CHUNK):
                self.wfile.write(b"%x\r\n%s\r\n" % (len(piece), piece) if chunked else piece)
            if chunked:
                self.wfile.write(b"0\r\n\r\n")

        def answer(self, status, content, headers):
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(content)

        do_GET = do_POST = do_HEAD = do_PUT = do_DELETE = relay

        def log_message(self, *args):
            pass

    return Handler


def settings(env):
    """(expected header, Oxigraph address, port, query page). Without OXIGRAPH_PASSWORD, the gate does not start rather than
    let anyone through. PORT and OXIGRAPH_UPSTREAM, which run.sh always passes, are required too: the gate has no
    port and no address of its own. A PORT that is absent, or not a whole number from 1 to 65535, stops it.
    OXIGRAPH_QUERY_PAGE, which the module always sets, is 1 (GET / relays the query page) or 0: absent, or any other
    value, it stops the gate."""
    password = str(env.get("OXIGRAPH_PASSWORD", "") or "").strip()
    if not password:
        raise SystemExit("OXIGRAPH_PASSWORD is required: without it, the gate would let anyone through to Oxigraph")
    upstream = str(env.get("OXIGRAPH_UPSTREAM", "") or "").strip()
    if not upstream.startswith("http://"):
        raise SystemExit(f"OXIGRAPH_UPSTREAM is the http:// address of Oxigraph on the instance, got {upstream!r}")
    raw = str(env.get("PORT", "") or "").strip()
    if not (raw.isascii() and raw.isdigit()) or not 1 <= int(raw) <= 65535:
        raise SystemExit(f"PORT is a whole number from 1 to 65535, got {raw!r}")
    page = str(env.get("OXIGRAPH_QUERY_PAGE", "") or "").strip()
    if page not in ("0", "1"):
        raise SystemExit(f"OXIGRAPH_QUERY_PAGE is 1 or 0, got {page!r}")
    return expected(env.get("OXIGRAPH_USER"), password), upstream, int(raw), page == "1"


def main():
    authorization, upstream, port, query_page = settings(os.environ)
    page = "query page relayed on /" if query_page else "/ answered by the gate"
    print(f"gate: port {port}, Oxigraph at {upstream}, password required, {page}, at most {CONNECTIONS_MAX} connections, "
          f"{READ_SECONDS} s of silence, {HEADERS_SECONDS} s for the headers of a request", flush=True)
    Server(("0.0.0.0", port), handler(upstream, authorization, query_page)).serve_forever()  # nosec B104


if __name__ == "__main__":
    main()
