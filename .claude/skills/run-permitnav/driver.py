"""Runs the real PermitNav API, database and UI on a small corpus, without keys or models.

Only the two models are stand-ins (permitnav.llm.fake, permitnav.embedding.fake). Everything
is its own: a container, ports, a virtual environment and a UI build, so the developer's
database, .env and .venv are never read or changed. Each checkout has its own, so two can run
at once. Standard library only until `_serve`.

    python3 driver.py up | ask "question" [--as-of D] [--history Q ...] | mcp "query"
                      | py script.py | psql "SQL" | logs | down
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def short(path: Path) -> str:
    return hashlib.sha256(str(path).encode()).hexdigest()[:10]


# In the home folder, not the shared temp folder: programs are run from it. ui.mjs works out
# the same path. Absolute, because the commands below run in different folders.
RUN = Path(
    os.environ.get("PERMITNAV_RUN_DIR") or Path.home() / ".cache" / "permitnav-run" / short(ROOT)
).resolve()
CONTAINER = f"permitnav-run-{short(RUN)}"
LOG, PID, WEB = RUN / "server.log", RUN / "server.pid", RUN / "web"
STATE, READY = RUN / "running.json", RUN / "ready"


def running() -> dict:
    """The ports and the secret of the last `up`, until `down`. The secret is the access token
    and the database's password: when another checkout has taken the ports since, nothing sent
    from here is let in there."""
    if not STATE.exists():
        sys.exit("nothing is running for this checkout; run `up` first")
    return json.loads(STATE.read_text())


def url() -> str:
    return f"http://127.0.0.1:{running()['api']}"


def database() -> str:
    now = running()
    return f"postgresql://permitnav:{now['secret']}@127.0.0.1:{now['db']}/permitnav"


def free_port(setting: str, usual: int) -> int:
    """The port asked for in `setting`, which must be free; else the usual one, or any."""
    asked = os.environ.get(setting)
    for port in [int(asked)] if asked else [usual, 0]:
        with socket.socket() as probe:
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind(("127.0.0.1", port))
            except OSError:
                continue
            return probe.getsockname()[1]
    sys.exit(f"port {asked} ({setting}) is in use")


def env() -> dict[str, str]:
    """For the app: a sourced .env must not bring in real keys, accounts or tracing."""
    kept = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "TMPDIR", "LANG")}
    return kept | {
        "DATABASE_URL": database(),
        "UV_PROJECT_ENVIRONMENT": str(RUN / "venv"),
        "PERMITNAV_RUN_DIR": str(RUN),
        "PYTHONPATH": str(ROOT),  # tests.*, whose fixtures are the corpus
    }


def run(*command: str, cwd: Path = ROOT, **extra: str) -> None:
    """A tool (docker, uv, npm), with the person's own settings: DOCKER_HOST, proxies."""
    tools = os.environ | {"UV_PROJECT_ENVIRONMENT": str(RUN / "venv")} | extra
    subprocess.run(command, cwd=cwd, env=tools, check=True)


def python(*args: str) -> list[str]:
    return [str(RUN / "venv" / "bin" / "python"), *args]


def own_folder() -> None:
    """RUN, made if needed. Programs are run from it, so nobody else may write in it."""
    RUN.mkdir(parents=True, exist_ok=True, mode=0o700)
    if RUN.stat().st_uid != os.getuid():
        sys.exit(f"{RUN} belongs to another user; set PERMITNAV_RUN_DIR")
    RUN.chmod(0o700)


@contextlib.contextmanager
def alone(wait: int):
    """One `up` or `down` at a time for a checkout: two would remove each other's database.
    Waits up to `wait` seconds for the other. The system lets go of the lock when the process
    ends, however it ends."""
    own_folder()
    with (RUN / "lock").open("a+") as lock:  # not "w": it holds the other's process id
        for left in range(wait, -1, -1):
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                lock.seek(0)
                pid = lock.read() or "just started"  # it has the lock, its id is not written yet
                other = f"another `up` or `down` is at work for this checkout (process {pid})"
            if not left:
                sys.exit(f"{other}; try again when it ends, or `kill` it if it is stuck")
            if left == wait:
                print(f"{other}; waiting up to {wait} s", file=sys.stderr, flush=True)
            time.sleep(1)
        lock.truncate(0)
        lock.write(str(os.getpid()))
        lock.flush()
        yield


def packages_stale() -> bool:
    """Whether web/node_modules is not what package-lock.json asks for."""
    web = ROOT / "web"
    try:
        has = json.loads((web / "node_modules" / ".package-lock.json").read_text())["packages"]
    except FileNotFoundError:
        return True
    wants = json.loads((web / "package-lock.json").read_text())["packages"]
    wants.pop("", None)  # the app itself
    return any(p.get("version") != wants.get(n, {}).get("version") for n, p in has.items()) or any(
        n not in has and not (p.get("optional") or p.get("devOptional")) for n, p in wants.items()
    )


def server_pid() -> int | None:
    """The server's process, if the recorded one is still it (process ids are reused)."""
    if not PID.exists():
        return None
    pid = int(PID.read_text())
    found = subprocess.run(
        ["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True
    ).stdout
    return pid if "driver.py _serve" in found else None


def stopped(*_) -> None:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)  # a second one must not cut the clean-up short
    sys.exit("stopped")


def up(_: argparse.Namespace) -> None:
    # A plain `kill` would end only this process: the docker command it waits for would go on, and
    # start a database after the clean-up. As an exception it makes subprocess.run end that first.
    signal.signal(signal.SIGTERM, stopped)
    with alone(wait=0):
        restart()


def restart() -> None:
    stop()
    # --dev and --include=dev: UV_NO_DEV or NODE_ENV=production would leave out pytest, which the
    # fixtures import, and vite. No PyTorch.
    run("uv", "sync", "--quiet", "--locked", "--dev", "--extra", "api", "--extra", "mcp")
    if packages_stale():
        run("npm", "ci", "--include=dev", "--no-audit", "--no-fund", cwd=ROOT / "web")
    run("npx", "vite", "build", "--outDir", str(WEB), "--emptyOutDir", "--logLevel", "warn",
        cwd=ROOT / "web")  # fmt: skip
    image = re.search(r"image: (pgvector/\S+)", (ROOT / "docker-compose.yml").read_text())
    assert image, "no pgvector image in docker-compose.yml"
    state = {
        "api": free_port("PERMITNAV_RUN_PORT", 8010),
        "db": free_port("PERMITNAV_RUN_DB_PORT", 54329),
        "secret": secrets.token_hex(16),
    }
    try:
        start(image[1], state)
    except BaseException:  # an interrupt too: nothing half started is left behind
        stop()
        time.sleep(1)  # Docker finishes a container it was asked for, also when nobody waits
        stop()
        raise


def start(image: str, state: dict) -> None:
    STATE.write_text(json.dumps(state))
    run("docker", "run", "--detach", "--rm", "--name", CONTAINER,
        "--publish", f"127.0.0.1:{state['db']}:5432", "--tmpfs", "/var/lib/postgresql/data",
        "--env", "POSTGRES_USER=permitnav", "--env", "POSTGRES_DB=permitnav",
        "--env", "POSTGRES_PASSWORD", image,  # by name: a failure prints this command
        POSTGRES_PASSWORD=state["secret"])  # fmt: skip
    READY.unlink(missing_ok=True)
    with LOG.open("w") as log:
        server = subprocess.Popen(
            python("-u", __file__, "_serve"), cwd=ROOT, env=env(), stdout=log, stderr=log,
            start_new_session=True,
        )  # fmt: skip
    PID.write_text(str(server.pid))
    for _ in range(120):
        if server.poll() is not None:
            sys.exit(f"the server stopped:\n{LOG.read_text()[-3000:]}")
        # Written by this very server once it listens: another one on the port cannot pass for it.
        if READY.exists() and READY.read_text() == str(server.pid):
            print(f"up: {url()}  access token: in {STATE}  log: {LOG}")
            return
        time.sleep(0.5)
    sys.exit(f"not ready after 60 s; see {LOG}")


def down(_: argparse.Namespace) -> None:
    with alone(wait=60):  # an `up` at work ends first, and is then stopped
        stop()


def stop() -> None:
    pid = server_pid()
    for how in (signal.SIGTERM, signal.SIGKILL):  # an open answer stream can hold up the first
        if server_pid() is None:
            break
        os.kill(pid, how)
        for _ in range(50):
            if server_pid() is None:
                break
            time.sleep(0.1)
    if server_pid() is not None:
        sys.exit(f"the server (process {pid}) did not stop")
    PID.unlink(missing_ok=True)
    STATE.unlink(missing_ok=True)
    subprocess.run(["docker", "rm", "--force", CONTAINER], capture_output=True)


def post(path: str, body: dict, **headers: str) -> dict:
    request = urllib.request.Request(
        url() + path,
        json.dumps(body).encode(),
        {
            "Authorization": f"Bearer {running()['secret']}",
            "Content-Type": "application/json",
            **headers,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as reply:
            return json.load(reply)
    except urllib.error.HTTPError as error:
        sys.exit(f"HTTP {error.code}: {error.read().decode()}")
    except urllib.error.URLError as error:
        sys.exit(f"no server at {url()} ({error.reason}); run `up` first")


def show(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def ask(args: argparse.Namespace) -> None:
    show(post("/ask", {"question": args.question, "as_of": args.as_of, "history": args.history}))


def mcp(args: argparse.Namespace) -> None:
    call = {"name": "search", "arguments": {"query": args.query}}
    reply = post(
        "/mcp",
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
        Accept="application/json, text/event-stream",
        **{"MCP-Protocol-Version": "2025-06-18"},
    )
    show(reply.get("result", {}).get("structuredContent", reply))


def py(args: list[str]) -> None:
    sys.exit(subprocess.run(python(*args), cwd=ROOT, env=env()).returncode)


def psql(args: argparse.Namespace) -> None:
    command = ["docker", "exec", CONTAINER, "psql", "-U", "permitnav", "-c", args.sql]
    sys.exit(subprocess.run(command).returncode)


def logs(_: argparse.Namespace) -> None:
    print(LOG.read_text(), end="")


# --- inside the server's own environment from here on ---------------------------------------


def reply(request) -> str:
    """The scripted model: it answers from the first source it is shown, with an exact quote.
    `kind:not_settled` (or follow_up, out_of_scope) in a question gives that kind of answer;
    `kind:broken` a reply that cannot be read."""
    question = request.messages[0]["content"]
    if request.system.startswith("Translate"):
        return question
    if request.system.startswith("You prepare the latest question"):
        earlier = json.loads(question)
        return json.dumps({"question": " ".join(map(str, _strings(earlier))), "situation": {}})
    # The last one: a follow-on arrives with the earlier questions written into it.
    kind = (re.findall(r"kind:(\w+)", question) or ["answered"])[-1]
    if kind == "broken":
        return "This is not JSON."
    if kind == "out_of_scope":
        return json.dumps({"kind": kind, "answer": "Scripted: not covered.", "quotes": []})
    sources = request.system.rsplit("# Sources (as of", 1)[1]
    first = re.search(r"\[S1\] (.*)\ntype: .*\nid: .*\n(.*)", sources)
    if first is None:
        return json.dumps({"kind": "not_settled", "answer": "Scripted: no sources.", "quotes": []})
    quote = {"source": "S1", "swedish": first[2].strip(), "translation": "(scripted)"}
    text = f"Scripted answer from {first[1]} [S1].\n\nNo model wrote this [S1]."
    return json.dumps({"kind": kind, "answer": text, "quotes": [quote]}, ensure_ascii=False)


def _strings(value) -> list[str]:
    if isinstance(value, str):
        return [value]
    items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else []
    return [s for item in items for s in _strings(item)]


def serve(_: argparse.Namespace) -> None:
    from permitnav import textless

    # The site hides the text of errors, which can hold a question ("an uncaught error ended
    # the program [ValueError at ...]"). Here it is only in the way. Before any other import.
    textless.install = lambda: None

    import traceback

    import psycopg
    import uvicorn

    from permitnav import api, db, service
    from permitnav.api import create_app
    from permitnav.corpus.indexing import build_chunks, build_points, embed_chunks
    from permitnav.corpus.store import ingest_page
    from permitnav.embedding.fake import FakeEmbedder
    from permitnav.llm.fake import ScriptedLLM
    from permitnav.parsing.webpage import parse_page
    from tests import test_ingest, test_webpage

    api._crashed = traceback.print_exception  # it leaves the text out by itself as well

    for attempt in range(60):  # Postgres restarts once while a new container sets itself up
        try:
            with psycopg.connect(database(), connect_timeout=2) as conn:
                conn.execute("SELECT 1")
            break
        except psycopg.OperationalError:
            if attempt == 59:
                raise
            time.sleep(0.5)
    # Under the real model's name: a vector table belongs to one model, others are refused.
    embedder = FakeEmbedder(model_id="BAAI/bge-m3")
    with psycopg.connect(database()) as conn:
        db.migrate(conn)
        test_ingest.ingest(conn, test_ingest.FIXTURE, 20)
        page = test_webpage.FIXTURE
        ingest_page(conn, test_webpage.raw_page(page, 20), parse_page(page, test_webpage.SV))
        chunks = build_chunks(conn, "structure") + build_points(conn)
        print(f"corpus: {chunks} chunks, {embed_chunks(conn, embedder)} embedded")
    # Calibrated for bge-m3; the stand-in's scores never reach it, and every question would be
    # declined as out of scope.
    service.BGE_M3_FLOOR = 0.0
    answers = service.AnswerService(
        model="scripted", embedder=embedder, llm=ScriptedLLM(reply),
        config=service.default_retrieval_config(), translate_model="scripted",
        database_url=database(),
    )  # fmt: skip
    app = create_app(answers, token=running()["secret"], web_dir=str(WEB), mcp=True)

    class Server(uvicorn.Server):
        async def startup(self, sockets=None) -> None:
            await super().startup(sockets)  # ends the program if the port is taken
            if self.started:
                READY.write_text(str(os.getpid()))

    Server(uvicorn.Config(app, host="127.0.0.1", port=running()["api"], lifespan="on")).run()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(required=True)
    for name, does in (("up", up), ("down", down), ("logs", logs), ("_serve", serve)):
        sub.add_parser(name).set_defaults(run=does)
    asking = sub.add_parser("ask")
    asking.add_argument("question")
    asking.add_argument("--as-of")
    asking.add_argument("--history", nargs="*", default=[])
    asking.set_defaults(run=ask)
    searching = sub.add_parser("mcp")
    searching.add_argument("query")
    searching.set_defaults(run=mcp)
    sub.add_parser("py", help="Python in the server's environment: a script, or -m module")
    query = sub.add_parser("psql")
    query.add_argument("sql")
    query.set_defaults(run=psql)
    if sys.argv[1:2] == ["py"]:  # its arguments are Python's (argparse would refuse -m)
        py(sys.argv[2:])
    args = parser.parse_args()
    args.run(args)


if __name__ == "__main__":
    main()
