"""Edge cases, each one a bug found after the main tests passed. Starts its own server on port 8080.
Needs Linux or macOS.

Run from the repo root, after building:  python3 tests/test_edge_cases.py ./webserver
"""
import os
import resource
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

GET = b"GET / HTTP/1.1\r\nHost: x\r\n\r\n"


def talk(raw, done_sending=False, timeout=1.0):
    """Send raw bytes, read until the server closes or goes quiet. Returns (bytes, closed)."""
    data = b""
    with socket.create_connection(("127.0.0.1", 8080), timeout=timeout) as s:
        try:
            s.sendall(raw)
            if done_sending:
                s.shutdown(socket.SHUT_WR)
            while chunk := s.recv(65536):
                data += chunk
            return data, True
        except socket.timeout:
            return data, False
        except ConnectionError:   # the server reset the connection
            return data, True


def status(reply):
    return int(reply.split(b" ", 2)[1]) if reply.startswith(b"HTTP/") else None


passed = failed = 0


def check(name, ok):
    global passed, failed
    passed, failed = passed + bool(ok), failed + (not ok)
    print(("PASS  " if ok else "FAIL  ") + name)


root = tempfile.mkdtemp()
with open(os.path.join(root, "index.html"), "w") as f:
    f.write("hello")
with open(os.path.join(root, "keep.html"), "w") as f:
    f.write("keep me")
with open(os.path.join(root, "big.bin"), "wb") as f:
    f.write(b"z" * 20_000_000)
os.mkdir(os.path.join(root, "folder"))


def start(**options):
    process = subprocess.Popen([sys.argv[1], root], stdout=subprocess.DEVNULL, **options)
    time.sleep(0.5)
    if process.poll() is not None:
        sys.exit("the server did not start: is port 8080 in use?")
    return process


def small_files_only():
    """Runs in the new server: a write past 4 KB fails, as on a full disk."""
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    resource.setrlimit(resource.RLIMIT_FSIZE, (4096, 4096))


server = start()
try:
    # Like `printf ... | nc`: the client says "I'm done sending" and then waits for the answer
    answered = sum(status(talk(GET, done_sending=True)[0]) == 200 for _ in range(10))
    check(f"a client that finished sending still gets its answer ({answered} of 10)", answered == 10)
    reply, _ = talk(GET * 3, done_sending=True)
    check("the same with 3 requests in a row", reply.count(b"HTTP/1.1 200 OK") == 3)

    reply, closed = talk(b"GET / HTTP/1.0\r\n\r\n")
    check("an HTTP/1.0 connection is closed after the answer", status(reply) == 200 and closed)

    # Like `echo new | curl -T - URL`
    reply, _ = talk(b"PUT /keep.html HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n3\r\nnew\r\n0\r\n\r\n")
    check("a chunked PUT is refused and doesn't empty the file",
          status(reply) == 501 and os.path.getsize(os.path.join(root, "keep.html")) == 7)

    reply, _ = talk(b"POST / HTTP/1.1\r\nHost: x\r\nContent-Length: 40\r\nContent-Length: 0\r\n\r\n"
                    b"DELETE /keep.html HTTP/1.1\r\nHost: x\r\n\r\n")
    check("with two Content-Length headers the body doesn't run as a request",
          status(reply) == 400 and os.path.exists(os.path.join(root, "keep.html")))

    reply, _ = talk(b"PUT /new.txt HTTP/1.1\r\nHost: x\r\nContent-Length: abc\r\n\r\nhello")
    check("a Content-Length that isn't a number -> 400",
          status(reply) == 400 and not os.path.exists(os.path.join(root, "new.txt")))

    reply, _ = talk(b"GET /folder HTTP/1.1\r\nHost: x\r\n\r\n")
    check("GET on a folder -> 404", status(reply) == 404)
    reply, _ = talk(b"DELETE /folder HTTP/1.1\r\nHost: x\r\n\r\n")
    check("DELETE on a folder does not remove it",
          status(reply) == 404 and os.path.isdir(os.path.join(root, "folder")))

    # tests/test_server.py sends only the headers. Here the client really uploads the 3 MB.
    upload = b"POST / HTTP/1.1\r\nHost: x\r\nContent-Length: 3000000\r\n\r\n" + b"x" * 3_000_000
    got = sum(status(talk(upload)[0]) == 413 for _ in range(5))
    check(f"a client that uploads too much can read the 413 ({got} of 5)", got == 5)

    if os.path.exists(f"/proc/{server.pid}/stat"):   # Linux only
        def cpu_ticks():
            with open(f"/proc/{server.pid}/stat") as f:
                return sum(int(n) for n in f.read().split()[13:15])   # 100 ticks = 1 second of CPU

        lazy = socket.create_connection(("127.0.0.1", 8080))
        lazy.sendall(b"GET /big.bin HTTP/1.1\r\nHost: x\r\n\r\n")   # asks for 20 MB and never reads it
        time.sleep(0.3)
        lazy.setblocking(False)
        try:
            for _ in range(100):
                lazy.send(GET * 200)   # keeps sending until everything is full
        except BlockingIOError:
            pass
        before = cpu_ticks()
        time.sleep(1)
        used = cpu_ticks() - before
        check(f"a client that never reads doesn't keep the CPU busy ({used}%)", used < 20)
        lazy.close()

    server.kill()
    server.wait()
    server = start(preexec_fn=small_files_only)
    reply, _ = talk(b"PUT /keep.html HTTP/1.1\r\nHost: x\r\nContent-Length: 30000\r\n\r\n" + b"x" * 30_000)
    check("a PUT that can't be written in full -> 500", status(reply) == 500)
    with open(os.path.join(root, "keep.html")) as f:
        check("and the old file is still whole", f.read() == "keep me" and len(os.listdir(root)) == 4)

    # Clients that got their last answer but are slow to close must not keep new ones out
    clients, served = [], 0
    for _ in range(90):
        c = socket.create_connection(("127.0.0.1", 8080), timeout=1)
        clients.append(c)
        try:
            c.sendall(b"GET / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
            served += c.recv(100).startswith(b"HTTP/1.1 200")
        except OSError:
            pass
    check(f"90 clients in a row that don't close are all served ({served} of 90)", served == 90)
    for c in clients:
        c.close()
finally:
    server.kill()
    shutil.rmtree(root)

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
