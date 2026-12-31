"""Check the actual browser component against a disposable session archive on loopback."""
from contextlib import closing
import http.server
import io
import json
from pathlib import Path
import sqlite3
import sys
from threading import Thread
import traceback
from urllib.parse import parse_qs, urlencode, urlsplit

from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support.expected_conditions import staleness_of

import archive_query
import local_archive


def qualify(work, library, dashboard, *, revisions_only=False, streams_only=False, providers_only=False):
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, mime, data):
            self.send_response(200)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.headers.get("Host") != address:
                self.send_error(403)
            elif self.path == "/":
                self.reply("text/html", b'<!DOCTYPE html><meta charset=utf-8><link rel=stylesheet href="/app.css">'
                           b'<div id=app></div><script src="/browser.js"></script>')
            elif self.path in ("/browser.js", "/app.css"):
                self.reply("text/javascript" if self.path.endswith(".js") else "text/css",
                           (dashboard / self.path[1:]).read_bytes())
            else:
                self.send_error(404)

        def do_POST(self):
            if (self.path != "/api/backups/browse" or self.headers.get("Host") != address
                    or self.headers.get("Origin") != "http://" + address):
                return self.send_error(403)
            try:
                size = int(self.headers["Content-Length"])
                if not 0 < size <= 16384:
                    return self.send_error(400)
                req = json.loads(self.rfile.read(size))
                if req["op"] == "collection-preview":
                    dest = io.BytesIO()
                    local_archive.serve(library, req, dest)
                    data = dest.getvalue()
                else:
                    data = json.dumps(archive_query.query(work, req)).encode()
            except Exception as exc:
                print("query", type(exc).__name__, file=sys.stderr)
                return self.send_error(400)
            self.reply("application/json", data)

    options = webdriver.ChromeOptions()
    options.add_argument("--headless")
    options.add_argument("--disable-background-networking")
    options.add_argument("--disable-sync")
    options.add_argument("--no-first-run")
    options.add_argument("--window-size=1280,1050")
    with http.server.HTTPServer(("127.0.0.1", 0), Handler) as server, webdriver.Chrome(
            service=Service("/usr/bin/chromedriver"), options=options) as driver:
        address = "127.0.0.1:" + str(server.server_port)
        Thread(target=server.serve_forever, daemon=True).start()
        wait = WebDriverWait(driver, 30)

        def element(css):
            return wait.until(lambda d: next(iter(d.find_elements(By.CSS_SELECTOR, css)), None))

        def check(query, **filters):
            expected = archive_query.query(work, dict(op="collection-search", path="/", query=query, **filters))
            return compare_page(expected)

        def compare_page(expected):
            wait.until(lambda d: d.find_elements(By.CSS_SELECTOR, ".snapshot-count")
                       and d.find_element(By.CSS_SELECTOR, ".snapshot-count").text == str(expected["total"])+" entries")
            urls = driver.find_elements(By.CSS_SELECTOR, ".snapshot-list li > a")
            actual = [parse_qs(urlsplit(a.get_attribute("href")).fragment.split("?", 1)[1]) for a in urls]
            if [(a["path"][0], a["pin"][0]) for a in actual] != [(r["path"], r["pin"]) for r in expected["entries"]]:
                raise ValueError("Different result set")
            return urls

        def compare_query(request, expected):
            # Start from an empty page so equal result counts cannot satisfy
            # the wait using a previous query. Keep terms in the local fragment.
            params = {k: v for k, v in request.items() if k not in ("history", "op")}
            if request.get("history"):
                params["revisions"] = "1"
            driver.get("about:blank")
            driver.get("http://" + address + "/#backups?collection=1&" + urlencode(params))
            compare_page(expected)
            if request.get("turn_id"):
                rows = driver.find_elements(By.CSS_SELECTOR, ".snapshot-list li > a")
                for link, hit in zip(rows, expected["entries"], strict=True):
                    if "Byte " + str(hit["turn_offset"]) not in link.text:
                        raise ValueError("Browser turn offset differs")

        if revisions_only or streams_only or providers_only:
            from qualify_revision_fields import qualify as check_revisions, qualify_streams, qualify_providers

            def check_details(request, expected):
                compare_query(request, expected)
                details = driver.find_elements(By.CSS_SELECTOR, ".snapshot-list li .session-links")
                for node, hit in zip(details, expected["entries"], strict=True):
                    session = hit["session"]
                    if session["metadata_scope"] != "revision":
                        if providers_only or streams_only:
                            summary = node.find_element(By.CSS_SELECTOR, "summary")
                            summary.click()
                            if any(request[key] not in node.text for key in ("model", "application", "project_id",
                                                                             "started_from") if key in request):
                                raise ValueError("Missing current provider details")
                            summary.click()
                        continue
                    summary = node.find_element(By.CSS_SELECTOR, "summary")
                    if "Earlier revision" not in summary.text:
                        raise ValueError("Missing revision label")
                    summary.click()
                    fields = session["revision_fields"]
                    if session["observed_at"] not in node.text:
                        raise ValueError("Missing observation time")
                    if any(value not in node.text for field in ("model", "reasoning_effort", "parent_thread_id")
                           for value in fields.get(field, [])):
                        raise ValueError("Missing revision details")
                    if not fields.get("model") and "No model recorded" not in node.text:
                        raise ValueError("Missing model ambiguity")
                    summary.click()
                    break

            check_history = qualify_streams if streams_only else check_revisions
            if providers_only:
                check_history = qualify_providers
            print(json.dumps(check_history(work, library, check_details)))
            server.shutdown()
            return

        with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
            model, pin = db.execute("""SELECT e.model,f.hash FROM turn_events e JOIN search_files f ON f.path=e.source
                                       WHERE e.model IS NOT NULL ORDER BY f.path,e.offset LIMIT 1""").fetchone()
            owner, = db.execute("SELECT owner FROM session_fields WHERE field='application' LIMIT 1").fetchone()
            from archive_index import goose_copies, mirror_pairs, session_key
            present = {session_key(p) for p, in db.execute("SELECT path FROM search_files")}
            native, bb = next(iter(mirror_pairs(db).items()))
            copies = goose_copies(db)
            repeated = {}
            for key in present:
                machine, provider, identity = key.split("/", 2)
                if provider == "goose":
                    repeated.setdefault(identity, set()).add(machine)
            shared = next(key.split("/", 2)[2] for key in copies)
            different = next(identity for identity, machines in repeated.items() if len(machines) > 1
                             and len({pin for pin, in db.execute(
                                 "SELECT DISTINCT hash FROM search_files WHERE path LIKE ?",
                                 (f"/%/goose/%/{identity}/current/session.json",))}) > 1)
            child, parent = next((key, value) for key, value in db.execute(
                "SELECT owner,value FROM session_fields WHERE field='parent_thread_id' ORDER BY owner")
                if key in present and key.rsplit("/", 1)[0] + "/" + value in present)
            fork, original = next((key, value) for key, value in db.execute(
                "SELECT owner,value FROM session_fields WHERE field='source_thread_id' ORDER BY owner")
                if key.split("/")[1] in ("pi", "claude-code") and key in present
                and key.rsplit("/", 1)[0] + "/" + value in present)
            workspace, directory = db.execute("""
                SELECT owner,value FROM session_fields WHERE field='working_dir'
                AND owner LIKE '%/bb/%' AND length(value) BETWEEN 1 AND 220
                ORDER BY owner LIMIT 1""").fetchone()
        driver.get("http://" + address + "/#backups?collection=1&path=/")
        element(".snapshot-count")
        element("summary").click()
        element("[name=turn_model]").send_keys(model)
        element("[name=revisions]").click()
        element("button[type=submit]").click()
        element("[role=alert]")
        element("[name=revisions]").click()
        element("button[type=submit]").click()
        turns = check("mime:*", turn_model=model)
        summary = element(".session-limitations summary")
        summary.click()
        result = archive_query.query(work, dict(op="collection-search", path="/", query="mime:*",
                                                turn_model=model, include_sessions=True))
        coverage = result["limitations"]["turn_coverage"]
        limits = element(".session-limitations").text
        for key, label in (("turn_streams", "streams could not be parsed"),
                           ("non_text", "non-text objects are available")):
            if not result["limitations"][key] or f'{result["limitations"][key]} {label}' not in limits:
                raise ValueError("Browser omitted an index limitation")
        if not coverage or not any(v["with_turn_settings"] for v in coverage.values()):
            raise ValueError("Turn coverage unavailable")
        for provider, counts in coverage.items():
            if element(f'[data-coverage="{provider}"]').text != (
                    f'{provider} · {counts["with_turn_settings"]} of {counts["locations"]}'):
                raise ValueError("Browser coverage differs from operator")
        summary.click()
        turns[0].click()
        element("pre")
        if parse_qs(urlsplit(driver.current_url).fragment.split("?", 1)[1])["pin"] != [pin]:
            raise ValueError("Preview lost the exact pin")
        driver.back()
        check("mime:*", turn_model=model)
        element("[name=turn_model]").clear()
        identity = owner.rsplit("/", 1)[-1]
        element("[name=session_id]").send_keys(identity)
        element("[name=revisions]").click()
        element("button[type=submit]").click()
        matches = check("mime:*", session_id=identity, history=True)
        if not matches:
            raise ValueError("Missing BB result")
        element("[name=session_id]").send_keys("-mismatch")
        element("button[type=submit]").click()
        check("mime:*", session_id=identity + "-mismatch", history=True)
        machine, provider, session = workspace.split("/", 2)
        params = dict(machine=machine, provider=provider, session_id=session)
        driver.get("http://" + address + "/#backups?" + urlencode(dict(
            collection="1", path="/", query="mime:*", **params)))
        check("mime:*", **params)
        element("[name=working_dir]").send_keys(directory)
        element("button[type=submit]").click()
        if not check("mime:*", working_dir=directory, **params):
            raise ValueError("Missing workspace match")
        element("[name=working_dir]").send_keys("-mismatch")
        element("button[type=submit]").click()
        if check("mime:*", working_dir=directory + "-mismatch", **params):
            raise ValueError("Workspace predicate ignored")
        for origin, related, up, down in (
                (child, parent, "parent_thread_id", "child_thread_id"),
                (fork, original, "source_thread_id", "fork_thread_id")):
            machine, provider, child_id = origin.split("/", 2)
            scope = dict(machine=machine, provider=provider)
            params = dict(collection="1", path="/", query="mime:*", session_id=child_id, **scope)
            driver.get("http://" + address + "/#backups?" + urlencode(params))
            check("mime:*", session_id=child_id, **scope)
            for relation, target in ((up, related), (down, child_id)):
                element(".session-links summary").click()
                links = driver.find_elements(By.CSS_SELECTOR, f".session-links[open] [data-relation={relation}]")
                match = next(a for a in links if parse_qs(urlsplit(a.get_attribute("href")).fragment.split("?", 1)[1])
                             ["session_id"] == [target])
                match.click()
                wait.until(staleness_of(match))
                if not check("mime:*", session_id=target, **scope):
                    raise ValueError("Missing related session")
        driver.get("http://" + address + "/#backups?" + urlencode(dict(
            collection="1", path="/", query="mime:*", session_id=bb.split("/")[-1])))
        check("mime:*", session_id=bb.split("/")[-1])
        element("[name=conversations]").click()
        element("button[type=submit]").click()
        groups = check("mime:*", session_id=bb.split("/")[-1], conversations=True)
        if len(groups) != 1:
            raise ValueError("Ambiguous conversation")
        element(".session-links summary").click()
        locations = set()
        for anchor in driver.find_elements(By.CSS_SELECTOR, ".session-links[open] > a"):
            fields = parse_qs(urlsplit(anchor.get_attribute("href")).fragment.split("?", 1)[1])
            locations.add("/".join(fields[k][0] for k in ("machine", "provider", "session_id")))
        if locations != {bb, native}:
            raise ValueError("Mirror origin missing")
        for identity in (shared, different):
            params = dict(collection="1", path="/", query="mime:*", session_id=identity,
                          provider="goose", conversations="1")
            driver.get("http://" + address + "/#backups?" + urlencode(params))
            wait.until(staleness_of(groups[0]))
            groups = check("mime:*", session_id=identity, provider="goose", conversations=True)
            if identity == shared:
                if len(groups) != 1:
                    raise ValueError("Duplicate Goose mirror")
                element(".session-links summary").click()
                machines = {parse_qs(urlsplit(a.get_attribute("href")).fragment.split("?", 1)[1])["machine"][0]
                            for a in driver.find_elements(By.CSS_SELECTOR, ".session-links[open] > a")}
                if machines != repeated[identity]:
                    raise ValueError("Missing cross-machine origin")
            elif len(groups) < 2:
                raise ValueError("Divergent copies were collapsed")
        from qualify_seed_search import check_settings, check_retained_text
        with closing(sqlite3.connect((work / "locations.db").as_uri() + "?mode=ro", uri=True)) as db:
            settings = check_settings(work, library, db, compare=compare_query)
            text = check_retained_text(work, library, db, compare=compare_query)
        server.shutdown()
        print(json.dumps(dict(turn_hits=len(turns), revisions=len(matches), coverage_providers=len(coverage), preview=True, negative=True,
                              family=True, mirror_locations=len(locations), cross_machine=len(copies),
                              divergent_kept=True, workspace=True, settings=settings, fork=True, limits=True, **text)))


if __name__ == "__main__":
    try:
        qualify(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve(), Path("dashboard"),
                revisions_only=sys.argv[3:] == ["--revisions"], streams_only=sys.argv[3:] == ["--streams"],
                providers_only=sys.argv[3:] == ["--providers"])
    except Exception as exc:
        print(type(exc).__name__, [f.lineno for f in traceback.extract_tb(exc.__traceback__)])
        sys.exit(1)
