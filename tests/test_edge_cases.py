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

    # Small mistakes were put into the server on purpose, one at a time. The checks above and in test_server.py
    # missed the ones below.
    def ask(line, *headers, body=b"", timeout=1.0):
        """One request on its own connection: (status, headers, body)."""
        raw = "\r\n".join([line + " HTTP/1.1", "Host: x", *headers, "Connection: close", "", ""]).encode() + body
        head, _, rest = talk(raw, timeout=timeout)[0].partition(b"\r\n\r\n")
        return status(head), head.decode(), rest

    for name, text in (("page.v2.html", "default"), ("page.v2_he.html", "hebrew"), ("photo.jpeg", ""), ("app.js", ""), ("OLD.HTML", ""),
                       ("v1.0/readme", "default"), ("v1.0/readme_he", "hebrew")):
        os.makedirs(os.path.dirname(os.path.join(root, name)), exist_ok=True)
        with open(os.path.join(root, name), "w") as f:
            f.write(text)
    check("'..' is refused deep in a path too", ask("GET /folder/../../x")[0] == 400)
    check("lang works as the second parameter", ask("GET /page.v2.html?x=1&lang=he")[2] == b"hebrew")
    check("the query starts at the first '?'", ask("GET /index.html?next=/a?b")[0] == 200)
    check("a dot in a folder name doesn't hide the language file", ask("GET /v1.0/readme?lang=he")[2] == b"hebrew")
    check(".jpeg is an image", "Content-Type: image/jpeg" in ask("GET /photo.jpeg")[1])
    check("extensions in capital letters work", "Content-Type: text/html" in ask("GET /OLD.HTML")[1])
    check("& and quotes are escaped", b"&amp;lt; &quot;" in ask("POST /", "Content-Length: 6", body=b'&lt; "')[2])
    check("the POST page says it is UTF-8", "charset=utf-8" in ask("POST /", "Content-Length: 2", body=b"hi")[1])
    check("a tab before a header value is fine", ask("POST /", "Content-Length:\t5", body=b"hello")[0] == 200)
    for line, header in (("HEAD /../x", "A: b"), ("HEAD /", "Content-Length: abc"), ("HEAD /", "Content-Length: 99999"),
                         ("HEAD /", "Transfer-Encoding: chunked"), ("HEAD", "A: b"), ("HEAD /", "A: " + "x" * 70_000)):
        code, _, rest = ask(line, header)
        check(f"a HEAD error has no body ({line}, {header[:30]})", code >= 400 and rest == b"")
    check("the server knows a script file", "Content-Type: application/javascript" in ask("GET /app.js")[1])
    reply, closed = talk(b"GET / HTTP/1.0\r\nConnection: keep-alive\r\n\r\n")
    check("HTTP/1.0 with keep-alive stays open", status(reply) == 200 and not closed)
    hidden = b"DELETE /keep.html HTTP/1.1\r\n\r\n"
    reply, _ = talk(b"POST / HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n" % len(hidden) + hidden)
    check("a body that looks like a request is not run", reply.count(b"HTTP/1.1 ") == 1)
    trace = b"TRACE / HTTP/1.1\r\nHost: x\r\n\r\n"
    check("TRACE sends back the exact request", talk(trace)[0].endswith(b"\r\n\r\n" + trace))
    reply, closed = talk(b"GET / HTTP/1.1\r\nHost: x\r\nConnection: Close\r\n\r\n")
    check("'Connection: Close' in capitals closes, and the answer says so", closed and b"Connection: close" in reply)
    check("headers that never end -> 431", status(talk(b"GET / HTTP/1.1\r\nA: " + b"x" * 70_000)[0]) == 431)
    head = b"POST / HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n"
    for total, wanted in ((65_535, 200), (65_536, 413)):   # the server's buffer holds 65,535 bytes
        size = total - len(head % 10_000)
        check(f"a request of {total} bytes -> {wanted}", status(talk(head % size + b"y" * size)[0]) == wanted)

    rude = socket.create_connection(("127.0.0.1", 8080))
    rude.sendall(b"GET /big.bin HTTP/1.1\r\nHost: x\r\n\r\n")
    rude.shutdown(socket.SHUT_WR)
    time.sleep(0.3)
    rude.close()   # leaves without reading the answer
    time.sleep(0.3)
    check("a client that leaves in the middle doesn't stop the server", server.poll() is None and ask("GET /")[0] == 200)

    # tests/test_server.py sends only the headers. Here the client really uploads the 3 MB.
    upload = b"POST / HTTP/1.1\r\nHost: x\r\nContent-Length: 3000000\r\n\r\n" + b"x" * 3_000_000
    got = sum(status(talk(upload)[0]) == 413 for _ in range(5))
    check(f"a client that uploads too much can read the 413 ({got} of 5)", got == 5)

    # The check above can pass even if the server closes at once. Sending in pieces, it can't.
    with socket.create_connection(("127.0.0.1", 8080), timeout=1) as s:
        reply = b""
        try:
            s.sendall(upload[:100_000])
            for i in range(1, 6):
                time.sleep(0.1)
                s.sendall(upload[i * 100_000:(i + 1) * 100_000])
            reply = s.recv(65536)
        except OSError:
            pass
        check("a client that uploads too much in pieces can read the 413", status(reply) == 413)

    _, head, rest = ask("HEAD /keep.html")
    check("HEAD sends the real Content-Length", "Content-Length: 7\r\n" in head + "\r\n" and rest == b"")

    # Files are read into memory, so one that is too big is refused before reading it
    limit = 32 * 1024 * 1024
    for name, size in (("limit.bin", limit), ("over.bin", limit + 1), ("huge.bin", 400_000_000), ("page.v2_fr.html", limit + 1)):
        with open(os.path.join(root, name), "wb") as f:
            f.truncate(size)   # takes no real disk space
    code, _, rest = ask("GET /limit.bin", timeout=15)
    check("a file of exactly 32 MB is sent in full", code == 200 and len(rest) == limit)
    for name in ("over.bin", "huge.bin", "page.v2.html?lang=fr"):
        code, head, rest = ask("GET /" + name)
        check(f"GET of a file over 32 MB -> 500 ({name})", code == 500 and b"too large" in rest)
        check(f"HEAD gives the same headers ({name})", ask("HEAD /" + name) == (code, head, b""))
    code, _, rest = ask("PUT /huge.bin", "Content-Length: 3", body=b"new")
    check("PUT over a file that is too big to keep a copy of -> 500, and the file stays",
          code == 500 and b"too large" in rest and os.path.getsize(os.path.join(root, "huge.bin")) == 400_000_000)
    check("DELETE still removes it, and then PUT works", ask("DELETE /huge.bin")[0] == 200
          and ask("PUT /huge.bin", "Content-Length: 3", body=b"new")[0] == 201)

    # Two slow clients at once, both refused with 413. One needs 8 seconds to upload and then reads the answer.
    # The other sends one byte every half second and never stops.
    slow, endless = (socket.create_connection(("127.0.0.1", 8080), timeout=1) for _ in range(2))
    for c in (slow, endless):
        c.sendall(upload[:1000])
    started = time.time()
    reply, held = b"", None
    slow_open = True
    while time.time() - started < 45 and held is None:
        time.sleep(0.5)
        try:
            endless.sendall(b"x")
        except OSError:
            held = time.time() - started
        if slow_open:
            try:
                slow.sendall(b"x" * 100_000)
                if time.time() - started > 8:
                    reply = slow.recv(65536)
                    slow_open = False
            except OSError:
                slow_open = False
    check("an upload that takes 8 seconds still gets its 413", status(reply) == 413)
    check(f"a client that never stops sending is closed after about 30 seconds ({held and round(held)})",
          held is not None and 25 < held < 40)
    slow.close()
    endless.close()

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

        # Ten clients at once get 20 MB each. One set stays connected, the other asked to close and doesn't.
        for header in (b"", b"Connection: close\r\n"):
            readers = [socket.create_connection(("127.0.0.1", 8080), timeout=5) for _ in range(10)]
            for c in readers:
                c.sendall(b"GET /big.bin HTTP/1.1\r\nHost: x\r\n" + header + b"\r\n")
            for c in readers:
                left = 20_000_000   # and a little more: the headers
                while left > 0:
                    left -= len(c.recv(1 << 20)) or left
            time.sleep(0.3)
            with open(f"/proc/{server.pid}/statm") as f:
                used = int(f.read().split()[1]) * resource.getpagesize() // 1_000_000
            name = "closing" if header else "open"
            check(f"memory is given back after big answers, connections still {name} ({used} MB)", used < 60)
            for c in readers:
                c.close()
    else:
        print("SKIP  3 checks of CPU and memory: they read /proc, which only Linux has")

    # A named pipe in the folder: opening one waits for a program at its other end, and every client waits too
    os.mkfifo(os.path.join(root, "pipe"))
    check("GET on a named pipe -> 404", ask("GET /pipe")[0] == 404)
    check("PUT on a named pipe -> 500, and the server goes on",
          ask("PUT /pipe", "Content-Length: 2", body=b"hi")[0] == 500 and ask("GET /")[0] == 200)

    server.kill()
    server.wait()
    server = start(preexec_fn=small_files_only)
    reply, _ = talk(b"PUT /large.txt HTTP/1.1\r\nHost: x\r\nContent-Length: 30000\r\n\r\n" + b"x" * 30_000)
    check("a PUT that can't be written in full -> 500", status(reply) == 500)
    check("and no half file is left", not os.path.exists(os.path.join(root, "large.txt")))
    reply, _ = talk(b"PUT /keep.html HTTP/1.1\r\nHost: x\r\nContent-Length: 30000\r\n\r\n" + b"x" * 30_000)
    with open(os.path.join(root, "keep.html")) as f:
        check("a failed PUT over an old file brings the old text back", status(reply) == 500 and f.read() == "keep me")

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
