"""Disposable Linux guest only. Synthetic WAL -> Backrest hooks -> restic -> Recoll -> pinned history."""
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
from contextlib import ExitStack, closing

from archive_index import REPO, indexed, search_paths, segments
from browse import TEXT_LIMIT
from local_archive import serve
from receive_search_receipt import health
from search_receipt_feed import deliver

HERE = Path(__file__).resolve().parent
EXPORT = HERE / "exporters"
OLD = HERE.parent / "old/backup/exporters"
READER = HERE.parent / "reader/backup"


def database(stack, path, schema):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = stack.enter_context(closing(sqlite3.connect(path)))
    db.executescript("PRAGMA journal_mode=WAL; PRAGMA wal_autocheckpoint=0;" + schema)
    return db


def goose(stack, path):
    return database(stack, path, """
        CREATE TABLE sessions(id TEXT PRIMARY KEY,name,created_at,recipe_json);
        CREATE TABLE messages(id INTEGER PRIMARY KEY,message_id,session_id,role,content_json,
                              created_timestamp,timestamp,metadata_json);
    """)


def add(db, identity, word):
    db.execute("INSERT INTO sessions VALUES (?, ?, '2026-01-01', 'exclude-me')", (identity, word))
    for index, blocks in enumerate([
        [dict(type="text", text=word), dict(type="image", mimeType="image/png", data="YWJj")],
        [dict(type="toolResponse", value="result")],
        [dict(type="text", text="compacted")],
    ]):
        meta = json.dumps(dict(agentVisible=index == 2, compactionSummary=index == 2))
        db.execute("INSERT INTO messages VALUES(NULL, NULL, ?, 'user', ?, ?, NULL, ?)",
                   (identity, json.dumps(blocks), index, meta))
    db.commit()


def check_migrated_inputs(work, library, current, home, initial, custom, cli, other, legacy, assets):
    """Derive the complete first migrated cut from producer identities, before any later writes."""
    def namespace(path):
        return hashlib.sha256(str(path.relative_to(home)).encode()).hexdigest() + "."

    uid = legacy.stem
    expected = {
        f"/mac/claude-code/2026-01-01/{legacy.name}": legacy,
        "/mac/bb/2026-01-01/thr_one/current/events.json": current / "server/thr_one/events.json",
        "/mac/bb/1970-01-01/thr_later/current/events.json": current / "server/thr_later/events.json",
        "/mac/goose/2026-01-01/empty/current/transcript.md": current / "native/goose/sessions/empty/transcript.md",
    }
    for project in (cli, other):
        identity = namespace(project.parent.parent) + uid
        expected[f"/mac/claude-code/unknown-start/{identity}/current/session.jsonl"] = project / legacy.name

    attachment = "/mac/bb/1970-01-01/thr_later/current/attachments/asset"
    expected[attachment] = assets / "proj/payload"
    outputs = set()
    for identity, message in (("shared", 2), ("later", 5), (namespace(initial) + "initial", 2),
                              (namespace(custom) + "shared", 2)):
        prefix = f"/mac/goose/2026-01-01/{identity}/current/"
        folder = current / "native/goose/sessions" / identity
        expected[prefix + identity + ".jsonl"] = folder / (identity + ".jsonl")
        leaf = f"outputs/{message}-0.json"
        outputs.add(prefix + leaf)
        expected[prefix + leaf] = folder / leaf
        assert json.loads((folder / leaf).read_bytes()) == {"type": "toolResponse", "value": "result"}

    def search(query):
        result = indexed(dict(op="collection-search", query=query),
                         work / "locations.db", None, work / "config")
        hits = {row["path"]: (row["pin"], row["bytes"]) for row in result["entries"]}
        assert len(hits) == result["total"] == len(result["entries"])
        return hits

    pins = {path: (hashlib.sha256(source.read_bytes()).hexdigest(), source.stat().st_size)
            for path, source in expected.items()}
    hits = search("mime:*")
    assert len(pins) == 15 and hits == pins, (pins.items() - hits.items(), hits.items() - pins.items())
    # Identical saved responses must all resolve, even if one Recoll posting backs them.
    assert outputs == {path for path in search("result") if "/outputs/" in path}
    assert search("xyz") == {attachment: pins[attachment]}
    for path, (pin, _) in hits.items():
        data = io.BytesIO()
        serve(library, dict(op="collection-read", path=path, pin=pin), data)
        assert data.getvalue() == expected[path].read_bytes()
    print("PASS all 15 path, digest, size and byte comparisons, four tool outputs and one extensionless attachment")


def qualify(base, stack):
    home, work, stage = base / "home", base / "work", base / "stage"
    library, mount = base / "library", work / "mount"
    producer = base / "producer"
    producer.mkdir()
    os.environ["TMPDIR"] = str(producer)
    scaled = "--capacity" in sys.argv
    if scaled:
        peaks = {}
        stop = threading.Event()

        def measure():
            while not stop.wait(0.2):
                for key, dirs in (("producer", [producer]), ("controller", [stage]), ("receiver", [library, work])):
                    result = subprocess.run(["du", "-sc", "-B1", *dirs], capture_output=True)
                    if result.stdout:
                        peaks[key] = max(peaks.get(key, 0), int(result.stdout.splitlines()[-1].split()[0]))

        monitor = threading.Thread(target=measure, daemon=True)
        monitor.start()
        stack.callback(monitor.join)
        stack.callback(stop.set)
    current, dbpath = stage / "current", work / "locations.db"
    shutil.copytree(HERE / "recoll", work / "config")
    conf = work / "config/recoll.conf"
    conf.write_text(conf.read_text().replace("${ARCHIVE_SNAPSHOT_MOUNT}", str(mount)))
    password = base / "password"
    password.write_text(secrets.token_hex())
    restic = ["restic", "--repo", str(base / "repo"), "--password-file", str(password)]

    def run(*args):
        return subprocess.check_output(args, stdin=subprocess.DEVNULL)

    run(*restic, "init")
    native = home / ".local/share"
    first = goose(stack, native / "goose/sessions/sessions.db")
    add(first, "shared", "originalneedle")
    bb = database(stack, home / ".bb/bb.db", """
        CREATE TABLE threads(id, project_id, provider_id, title, created_at, updated_at,
                             environment_id, archived_at, deleted_at, visibility);
        CREATE TABLE environments(id, path);
        CREATE TABLE events(id, sequence, type, data, created_at, scope_kind, turn_id, environment_id,
                            provider_thread_id, item_id, item_kind, parent_tool_call_id, thread_id);
        CREATE TABLE project_attachments(id, stored_path, original_name, size_bytes, ready_at,
                                         deletion_claimed_at, project_id);
        CREATE TABLE project_attachment_threads(thread_id, attachment_id);
        INSERT INTO threads VALUES('thr_one','proj','provider','example',1,1,NULL,NULL,NULL,'visible');
        INSERT INTO events VALUES('ev1',1,'event','{}',1,'thread',NULL,NULL,NULL,NULL,NULL,NULL,'thr_one');
    """)
    assets = home / ".bb/attachments"
    (assets / "proj").mkdir(parents=True)
    policy = base / "policy"
    uid = "00000000-0000-4000-8000-000000000001"
    legacy = home / ".claude/projects/example" / (uid + ".jsonl")
    legacy.parent.mkdir(parents=True)
    legacy.write_text('{"text":"unchangedneedle"}')
    initial = native / secrets.token_hex(6) / "native/initial/data/sessions/sessions.db"
    add(goose(stack, initial), "initial", "preflightneedle")
    history = home / ".claude/history.jsonl"
    raw = (json.dumps(dict(sessionId=uid, display="differentpromptneedle")) + "\n").encode()
    history.write_bytes(raw)
    rules = dict(file_globs=[".claude/projects/*/*.jsonl", ".claude/history.jsonl"],
                 sqlite_globs=[".local/share/goose/sessions/sessions.db"])
    policy.write_text(json.dumps(rules))
    config = base / "controller"
    sources = [
        dict(id="native", kind="native", scope="conversation-v1", incremental=True,
             command=[sys.executable, OLD / "session_files.py", "--root", home, "--config", policy, "--since", "-"]),
        dict(id="server", kind="bb", scope="bb-v1", incremental=True, coverage_role="bb",
             command=[sys.executable, OLD / "bb_legacy.py", "--database", home / ".bb/bb.db",
                      "--attachment-root", assets, "--tar", "--since", "-"]),
    ]
    plan = dict(archive_id=REPO, restic_command=restic, sources=sources,
                minimum_free_bytes=2**30, publish_verification=True)
    config.write_text(json.dumps(plan, default=str))
    command = [sys.executable, OLD / "collect_plan.py", "--config", config, "--staging", stage]
    profiles = {s["id"]: dict(machine="mac", kind=s["kind"]) for s in sources}
    (work / "profiles.json").write_text(json.dumps(profiles))
    catalog = {"mac/bb/thr_one": dict(date="2026-01-01", members={"events.json": ""}, revisions={}),
               "mac/claude-code/" + uid: dict(date="2026-01-01", single=uid + ".jsonl",
                                             members={"session.jsonl": hashlib.sha256(legacy.read_bytes()).hexdigest()},
                                             revisions={})}
    reference = work / "reference.json"
    receiver = base / "receiver"

    def capture():
        run(*command)
        run(*restic, "backup", current)
        sid = json.loads(run(*restic, "snapshots", "--json", "--path", current))[-1]["id"]
        run(*command, "--commit", sid)
        assert (stage / "committed-snapshot").read_text().strip() == sid
        run(*command, "--check-max-age-hours", "24")
        return sid

    sid = capture()
    # Bootstrap a populated library exclusively from the real verified snapshot.
    run(*restic, "restore", sid, "--target", mount / sid)
    dest = mount / sid / current.relative_to("/")
    receipt = (dest / "capture.json").read_bytes()
    old_sid, old_config, old_policy = sid, config.read_bytes(), policy.read_bytes()
    path = "/mac/bb/2026-01-01/thr_one/current/events.json"
    pin = hashlib.sha256((dest / "server/thr_one/events.json").read_bytes()).hexdigest()
    catalog["mac/bb/thr_one"]["members"]["events.json"] = pin
    reference.write_text(json.dumps(catalog))
    receiver.write_text(json.dumps(dict(work=work, library=library, capture_root=current,
                                        expected_source_ids=list(profiles), minimum_free_bytes=2**30,
                                        reference_sha256=hashlib.sha256(reference.read_bytes()).hexdigest()), default=str))
    subprocess.run([sys.executable, "-c", """
import hashlib, json, sys
from pathlib import Path
from receive_search_receipt import register_sources
from latest_search import publish_latest
from local_archive import publish
work, dest, current, library = map(Path, sys.argv[1:5])
sid = sys.argv[5]
receipt = (dest / "capture.json").read_bytes()
register_sources(work, dest, current, json.loads(receipt), sid, hashlib.sha256(receipt).hexdigest(),
                 "2026-01-01T00:00:00Z", json.loads((work / "profiles.json").read_bytes()),
                 json.loads((work / "reference.json").read_bytes()))
publish_latest(work / "locations.db", work / "config", work / "mount")
publish(library, work / "locations.db", work / "mount", managed=True)
""", work, dest, current, library, sid], cwd=READER, check=True)
    assert (library / "current/agent-sessions" / path[1:]).read_bytes() == (dest / "server/thr_one/events.json").read_bytes()
    print("PASS deployed exporter/controller and populated reader with catalog and historical pin")
    (work / "locations.lock").touch()
    saved = base / "reader_before"
    saved.mkdir()
    run("cp", "-a", work, library, saved)
    after = json.loads(run(*restic, "snapshots", "--tag", "archive-verified:" + REPO, "--json"))[0]["time"]
    feed = dict(after=after, restic_command=restic, capture_root=str(current),
                receiver=["sh", "-c", 'SSH_ORIGINAL_COMMAND="$3" exec "$0" "$1" "$2"',
                          sys.executable, str(HERE / "receive_search_receipt.py"), str(receiver)])
    live_feed = base / "feed.json"
    live_feed.write_text(json.dumps(feed))
    sender = [sys.executable, HERE / "search_receipt_feed.py", live_feed]

    def transfer():
        subprocess.run(sender, check=True)
        assert not (work / "drive-pending.json").exists()
        assert json.loads((work / "drive-index.json").read_bytes())["snapshot"] == (
            stage / "committed-snapshot").read_text().strip()

    command[1] = EXPORT / "collect_plan.py"
    for source in sources:
        source["command"][1] = EXPORT / source["command"][1].name
    preflight = {str(p.relative_to(home)): [p.stat().st_dev, p.stat().st_ino]
                 for p in (initial, native / "goose/sessions/sessions.db")}
    rules.update(mac_conversations=True, expected_mac=dict(profiles=[".claude"], stores=preflight),
                 reviewed=dict(skipped=[f".local/share/{name}/native/sub/data/sessions/sessions.db"
                                        for name in ("warp", "staging", "test")]))
    policy.write_text(json.dumps(rules))
    sources[0]["required_coverage"] = ["mac_conversations"]
    sources[1].update(require_thread_census=True, expected_threads=["thr_one"],
                      enrolled_provider_ids=["provider", "new"])
    descriptor = json.loads(receipt)["sources"]["native"]
    sources[0].update(scope="conversation-v2",
                      additive_predecessor=dict(scope=descriptor["scope"], sha256="0"*64))
    config.write_text(json.dumps(plan, default=str))
    rejected = subprocess.run(command, capture_output=True)
    assert rejected.returncode and b"pinned source manifest" in rejected.stderr
    sources[0]["additive_predecessor"]["sha256"] = descriptor["sha256"]
    config.write_text(json.dumps(plan, default=str))
    profile = native / secrets.token_hex(6)
    custom = profile / "native" / secrets.token_hex(4) / "data/sessions/sessions.db"
    second = goose(stack, custom)
    add(second, "shared", "unseenneedle")
    external = custom.parent.parent / "attachments"
    external.mkdir()
    (external / "photo.bin").write_bytes(b"external")
    second.execute("UPDATE messages SET content_json=? WHERE id=3",
                   (json.dumps([dict(type="file", path="attachments/photo.bin")]),))
    second.commit()
    alias = profile / "alternate/agent/data"
    alias.parent.mkdir(parents=True)
    alias.symlink_to(custom.parent.parent, target_is_directory=True)
    cli = home / ".claude/profiles" / secrets.token_hex(5) / "projects/example"
    cli.mkdir(parents=True)
    (cli / "00000000-0000-4000-8000-000000000001.jsonl").write_text('{"text":"profilediscoveryneedle"}')
    other = home / ".claude/profiles" / secrets.token_hex(6) / "projects/example"
    other.mkdir(parents=True)
    (other / (uid + ".jsonl")).write_text('{"text":"alternateprofileneedle"}')
    (cli.parent.parent / "credentials.json").write_text("exclude-me")
    empty_cli = cli / "00000000-0000-4000-8000-000000000002.jsonl"
    empty_cli.touch()
    first.execute("INSERT INTO sessions VALUES ('empty', 'empty', '2026-01-01', NULL)")
    add(first, "later", "newsessionneedle")
    first.execute("UPDATE sessions SET name=? WHERE id='later'", ("sample " * (TEXT_LIMIT // 6),))
    first.execute("UPDATE messages SET metadata_json='{}' WHERE session_id='shared' AND id=1")
    first.commit()
    bb.executescript("""
        INSERT INTO events VALUES('ev3',2,'event','{}',2,'thread',NULL,NULL,NULL,NULL,NULL,NULL,'thr_one');
        INSERT INTO threads VALUES('thr_later','proj','new','new',2,2,NULL,2,NULL,'hidden');
        INSERT INTO events VALUES('ev2',1,'event','{"text":"bbnewneedle"}',2,'thread',NULL,NULL,NULL,NULL,NULL,NULL,'thr_later');
        INSERT INTO project_attachments VALUES('asset','payload','data',3,1,NULL,'proj');
        INSERT INTO project_attachment_threads VALUES('thr_later','asset');
    """)
    (assets / "proj/payload").write_bytes(b"xyz")
    if scaled:
        with closing(sqlite3.connect(home / "scale.db")) as db:
            db.executescript("PRAGMA page_size=65536; CREATE TABLE blocks(payload);")
            db.executemany("INSERT INTO blocks VALUES(zeroblob(1048576))", [()] * 3065)
            db.commit()
        rules["sqlite"] = ["scale.db"]
        policy.write_text(json.dumps(rules))
        total = 6889459712
        browser_bytes = 1280000000
        with (assets / "proj/bulk").open("wb") as stream:
            stream.truncate(browser_bytes)
        bb.execute("INSERT INTO project_attachments VALUES('bulk','bulk','data',?,1,NULL,'proj')", (browser_bytes,))
        bb.execute("INSERT INTO project_attachment_threads VALUES('thr_later','bulk')")
        bb.commit()
        with (external / "photo.bin").open("ab") as stream:
            stream.truncate(total - browser_bytes - (home / "scale.db").stat().st_size)
        print("Synthetic SQLite and two binary assets", total, "bytes")
    for name in ("warp", "staging", "test"):
        excluded = native / name / "native/sub/data/sessions"
        excluded.mkdir(parents=True)
        (excluded / "sessions.db").write_bytes(b"not a database")
    assert Path(str(custom) + "-wal").stat().st_size > 0
    sid = capture()
    migrated_sid = sid
    original = current / "native/goose/sessions/shared/shared.jsonl"
    original_pin = hashlib.sha256(original.read_bytes()).hexdigest()
    manifest = json.loads((current / "native/manifest.json").read_bytes())
    old_name = str(legacy.relative_to(home))
    assert old_name in manifest["revisions"] and not (current / "native" / old_name).exists()
    print("PASS wrong predecessor rejected, verified scope migration reused unchanged baseline")
    assert len(manifest["coverage"]["mac_conversations"]["stores"]) == 3
    assert manifest["coverage"]["mac_conversations"]["aliases"] == [str(alias.relative_to(home))]
    assert all("credentials" not in entry["path"] for entry in manifest["files"])
    assert len(manifest["conversation_folders"]) == 5
    assert manifest["sqlite_databases"] == (["scale.db"] if scaled else [])
    folder = next((current / "native/goose/sessions").glob("*.shared"))
    assert "exclude-me" not in (folder / "session.json").read_text()
    assert (folder / "attachments/1-1.png").read_bytes() == b"abc"
    assert (folder / "outputs/2-0.json").is_file()
    with (folder / "attachments/3-0.bin").open("rb") as asset:
        assert asset.read(8) == b"external"
    second.row_factory = sqlite3.Row
    assert [json.loads(line)["source"] for line in (folder / (folder.name + ".jsonl")).read_text().splitlines()] == [
        dict(r) for r in second.execute("SELECT * FROM messages ORDER BY id")]
    assert (current / "server/thr_later/attachments/asset").read_bytes() == b"xyz"
    broken = base / "break_receipt.py"
    broken.write_text(f"""import sys, os
sys.path.insert(0, {str(HERE)!r})
import receive_search_receipt as r
r.publish_latest = lambda *a, **k: os._exit(88)
r.main()
""")
    interrupted = list(feed["receiver"])
    interrupted[-2] = str(broken)
    try:
        deliver(dict(feed, receiver=interrupted))
    except RuntimeError:
        assert (work / "drive-pending.json").exists()
        assert "unfinished publication" in health(json.loads(receiver.read_bytes()))["problems"]
    else:
        raise AssertionError("Receipt failure injection did not run")
    transfer()
    transfer()
    assert not health(json.loads(receiver.read_bytes()))["problems"]
    print("PASS interrupted receipt detected, retry and acknowledgement")

    def aggregate(snapshot, data, projected):
        audit = json.loads((work / "drive-index.json").read_bytes())["claude_history"]["native"]
        digest = hashlib.sha256(data).hexdigest()
        assert audit == dict(snapshot=snapshot, sha256=digest, catalog_skipped_rows=1,
                             projected_rows=projected, invalid_rows=0, withheld_rows=0)
        assert run(*restic, "dump", snapshot, "--", current / "native/.claude/history.jsonl") == data
        if projected:
            assert (library / "current/sources" / digest / "history.jsonl").read_bytes() == data

    aggregate(migrated_sid, raw, 0)
    if not scaled:
        check_migrated_inputs(work, library, current, home, initial, custom, cli, other, legacy, assets)
    print("PASS unchanged legacy aggregate re-delivered, richer catalog skip, exact raw restic recovery")
    if scaled:
        print("Peak allocated bytes through receipt", peaks)
    with closing(sqlite3.connect(dbpath)) as db:
        for word in ("originalneedle", "unseenneedle", "newsessionneedle", "bbnewneedle", "profilediscoveryneedle",
                     "alternateprofileneedle", "unchangedneedle", "preflightneedle"):
            assert list(search_paths(work / "config", word, segments(db))), word
        paths = db.execute("SELECT path,hash FROM search_files WHERE path LIKE '/mac/claude-code/%'").fetchall()
        assert len(paths) == 3
        for logical, digest in paths:
            assert hashlib.sha256((library / "current/agent-sessions" / logical[1:]).read_bytes()).hexdigest() == digest
        empty_pin = hashlib.sha256(b"").hexdigest()
        empty_members = [str(current / "native" / name) for name in (
            "goose/sessions/empty/empty.jsonl", empty_cli.relative_to(home))]
        empty_paths = []
        for member in empty_members:
            logical, = db.execute("SELECT path FROM files WHERE member=? AND hash=?",
                                  (member, empty_pin)).fetchone()
            assert not db.execute("SELECT 1 FROM search_files WHERE path=?", (logical,)).fetchone()
            assert (library / "current/agent-sessions" / logical[1:]).read_bytes() == b""
            empty_paths.append(logical)
    print("PASS acknowledged empty Goose and CLI primaries, both browse pins present, no postings")
    first.execute("INSERT INTO messages VALUES(NULL,NULL,'empty','user',?,1,NULL,'{}')",
                  (json.dumps([dict(type="text", text="populatedgooseneedle")]),))
    first.commit()
    extra = (json.dumps(dict(sessionId="00000000-0000-4000-8000-000000000003",
                             display="onlypromptneedle")) + "\n").encode()
    history.write_bytes(raw + extra)
    empty_cli.write_text('{"text":"populatedclineedle"}')
    sid = capture()
    transfer()
    with closing(sqlite3.connect(dbpath)) as db:
        aggregate(sid, raw + extra, 1)
        projection, = db.execute("SELECT path FROM search_files WHERE path LIKE '%/prompt-history.jsonl'").fetchone()
        assert list(search_paths(work / "config", "onlypromptneedle", segments(db)))
        assert (library / "current/agent-sessions" / projection[1:]).read_bytes() == extra
        print("PASS mixed catalog skip and projection, exact prompt search, browse and source bytes")
        for logical, word in zip(empty_paths, ("populatedgooseneedle", "populatedclineedle"), strict=True):
            posted, = db.execute("SELECT hash FROM search_files WHERE path=?", (logical,)).fetchone()
            assert posted != empty_pin and list(search_paths(work / "config", word, segments(db)))
            assert hashlib.sha256((library / "current/agent-sessions" / logical[1:]).read_bytes()).hexdigest() == posted
            assert (library / "current/history" / empty_pin / logical[1:]).read_bytes() == b""
    print("PASS next populated receipt searchable with previous zero-byte pins retained")
    data = io.BytesIO()
    serve(library, dict(op="collection-read", path=path, pin=pin), data)
    assert hashlib.sha256(data.getvalue()).hexdigest() == pin
    assert (library / "current/history" / pin / path[1:]).read_bytes() == data.getvalue()
    generation = (library / "current").resolve()
    dirs = [generation, *(p for p in generation.rglob("*") if p.is_dir())]
    try:
        for directory in dirs:
            directory.chmod(0o550)
        subprocess.run([sys.executable, "-m", "unittest", "-v", "test_local_archive"], cwd=HERE,
                       env=dict(os.environ, ARCHIVE_REVIEW_ROOT=str(library)), check=True)
    finally:
        for directory in dirs:
            directory.chmod(0o750)
    print("PASS new profile, duplicate IDs, WAL, hidden rows, BB, assets, Recoll, prior pin, replay")
    if not scaled:
        # Neither the operator preflight nor the first candidate census saw
        # this layout, its session, or the additional BB thread.
        fresh = native / secrets.token_hex(5) / "profiles" / secrets.token_hex(4) / "data/sessions/sessions.db"
        future = goose(stack, fresh)
        add(future, secrets.token_hex(6), "postmigrationneedle")
        add(first, secrets.token_hex(6), "laterstandardneedle")
        bb.executescript("""
            INSERT INTO threads VALUES('thr_future','proj','new','future',3,3,NULL,NULL,NULL,'visible');
            INSERT INTO events VALUES('ev4',1,'event','{"text":"futurebbneedle"}',3,'thread',NULL,NULL,
                                      NULL,NULL,NULL,NULL,'thr_future');
        """)
        workflow = cli / uid / "workflows/child"
        workflow.mkdir(parents=True)
        (workflow / "step.json").write_text('{"step":1}')
        capture()
        transfer()
        with closing(sqlite3.connect(dbpath)) as db:
            for word in ("postmigrationneedle", "laterstandardneedle", "futurebbneedle"):
                assert list(search_paths(work / "config", word, segments(db))), word
            assert len(db.execute("SELECT path FROM search_files WHERE path LIKE '/mac/claude-code/%'").fetchall()) == 5
            assert db.execute("SELECT count(*) FROM files WHERE path LIKE '%/workflows/child/step.json'").fetchone()[0] == 1
        latest = json.loads((current / "native/manifest.json").read_bytes())
        assert str(fresh.relative_to(home)) in latest["coverage"]["mac_conversations"]["stores"]
        assert len(latest["coverage"]["mac_conversations"]["stores"]) == 4
        print("PASS unknown profile, standard session and BB thread after first candidate census")
        print("PASS later auxiliary-only Claude receipt retains all four primary streams")
        sid = (stage / "committed-snapshot").read_text().strip()
    aggregate_sid = json.loads((work / "drive-index.json").read_bytes())["claude_history"]["native"]["snapshot"]
    plan["minimum_free_bytes"] = shutil.disk_usage(base).total
    config.write_text(json.dumps(plan, default=str))
    failure = subprocess.run(command, capture_output=True)
    assert failure.returncode and b"reserve" in failure.stderr and (stage / "failed-attempt").exists()
    assert subprocess.run([*command, "--check-max-age-hours", "24"], capture_output=True).returncode
    assert (stage / "committed-snapshot").read_text().strip() == sid
    assert not list(stage.glob(".archive-incoming-*"))
    plan["minimum_free_bytes"] = 2**30
    config.write_text(json.dumps(plan, default=str))
    capture()
    assert not (stage / "failed-attempt").exists()
    assert not json.loads((current / "native/manifest.json").read_bytes())["files"]
    assert not json.loads((current / "server/manifest.json").read_bytes())["files"]
    transfer()
    assert not health(json.loads(receiver.read_bytes()))["problems"]
    aggregate(aggregate_sid, raw + extra, 1)
    assert run(*restic, "dump", migrated_sid, "--", current / "native/.claude/history.jsonl") == raw
    print("PASS unchanged streams, aggregate source pin and auxiliary members reconciled")
    # Freshness must detect disappearance even though every received byte verifies.
    first.execute("UPDATE messages SET content_json='[]' WHERE id=1")
    add(first, "larger", "more")
    bb.execute("UPDATE events SET data='{}' WHERE id='ev2'")
    bb.execute("UPDATE events SET data='[]' WHERE id='ev1'")
    custom.parent.rename(custom.parent.with_name("offline"))
    bb.execute("DELETE FROM threads WHERE id='thr_later'")
    bb.commit()
    run(*command)
    run(*restic, "backup", current)
    lost = json.loads(run(*restic, "snapshots", "--json", "--path", current))[-1]["id"]
    run(*command, "--commit", lost)
    check = subprocess.run([*command, "--check-max-age-hours", "24"], capture_output=True)
    assert check.returncode and check.stderr.count(b"conversation discovery gaps") == 2
    assert json.loads((current / "native/manifest.json").read_bytes())["coverage"]["mac_conversations"]["rewritten"]
    assert json.loads((current / "server/manifest.json").read_bytes())["coverage"]["event_gaps"]
    assert hashlib.sha256(run(*restic, "dump", migrated_sid, "--", original)).hexdigest() == original_pin
    assert (library / "objects" / original_pin).is_file()
    print("PASS equal-count BB and Goose replacements plus growth, original rows restored by pin")
    # Disable both entry points, then drain the single publication writer.
    # The restored reader must never see the queued candidate-only receipts.
    quarantine = base / "hold"
    quarantine.mkdir()
    live_feed.rename(quarantine / live_feed.name)
    receiver.rename(quarantine / receiver.name)
    with (work / "locations.lock").open("r") as writer:
        fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert not (work / "drive-pending.json").exists()
    run(*restic, "restore", old_sid, "--target", base / "rollback")
    preserved = base / "preserved"
    current.rename(preserved)
    (base / "rollback" / current.relative_to("/")).rename(current)
    (stage / "committed-snapshot").rename(base / "later-pointer")
    (stage / "committed-snapshot").write_text(old_sid + "\n")
    config.write_bytes(old_config)
    policy.write_bytes(old_policy)
    command[1] = OLD / "collect_plan.py"
    run(*command, "--check-max-age-hours", "24")
    run(*command)
    assert (preserved / "capture.json").read_bytes() == run(*restic, "dump", lost, "--", current / "capture.json")
    assert (library / "current/history" / pin / path[1:]).read_bytes() == data.getvalue()
    # Restore the paired reader checkpoint at the original absolute URLs.
    # Keep every candidate object, receipt and pointer in the later tree.
    for directory in (work, library):
        directory.rename(base / (directory.name + "_later"))
        (saved / directory.name).rename(directory)
    subprocess.run([sys.executable, "-c", """
from pathlib import Path
import io, hashlib, sys, sqlite3
from receive_search_receipt import require_populated_index
from local_archive import serve
from archive_index import search_paths, segments
work, library = map(Path, sys.argv[1:3])
path, pin = sys.argv[3:]
require_populated_index(work)
with sqlite3.connect(work / "locations.db") as db:
    assert list(search_paths(work / "config", "unchangedneedle", segments(db)))
data = io.BytesIO()
serve(library, dict(op="collection-read", path=path, pin=pin), data)
assert hashlib.sha256(data.getvalue()).hexdigest() == pin
""", work, library, path, pin], cwd=READER, check=True)
    assert (base / "work_later/drive-index.json").is_file()
    assert (base / "library_later/current/history" / pin / path[1:]).is_file()
    assert len(json.loads(run(*restic, "snapshots", "--tag", "archive-verified:" + REPO, "--json"))) >= 3
    assert not (work / "drive-index.json").exists()
    for release in (READER, HERE):
        blocked = subprocess.run([sys.executable, release / "search_receipt_feed.py", live_feed],
                                 capture_output=True)
        assert blocked.returncode and b"FileNotFoundError" in blocked.stderr
    # A sender with a cached config still cannot access the removed receiver.
    assert subprocess.run([*feed["receiver"], "status"], capture_output=True).returncode
    assert not (work / "drive-index.json").exists() and not (work / "applied").exists()
    print("PASS feed and receiver held across rollback, sender retries blocked with later markers queued")
    print("PASS previous reader checkpoint restored, predecessor search and read, later receipts retained")
    run(*restic, "check", "--read-data")
    if scaled:
        print("Peak allocated bytes through rollback", peaks)
    print("PASS exact predecessor restored, old prepare, preserved later snapshots and historical pin")
    print("PASS missing profile and BB thread detected on verified checkpoint")
    print("PASS reserve failure, freshness, pointer preservation, retry, empty delta, repository readback")


if __name__ == "__main__":
    if not __debug__ or sys.platform != "linux" or not Path("/etc/lab-lease/image").exists():
        raise SystemExit("Run with assertions on a disposable Linux lease")
    os.umask(0o077)
    with tempfile.TemporaryDirectory(dir=HERE.parent) as directory, ExitStack() as stack:
        qualify(Path(directory), stack)
