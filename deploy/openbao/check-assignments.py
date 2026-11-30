"""Exercise assignment against an ephemeral real OpenBao on an isolated Linux guest."""
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import tempfile
import time

HERE = Path(__file__).resolve().parent


def main():
    with tempfile.TemporaryDirectory() as directory:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            addr = "127.0.0.1:" + str(sock.getsockname()[1])
        env = dict(os.environ, HOME=directory, BAO_ADDR="http://" + addr)
        root = secrets.token_hex(32)
        server = subprocess.Popen(["bao", "server", "-dev", "-dev-no-store-token",
                                   "-dev-listen-address=" + addr],
                                  env=dict(env, BAO_DEV_ROOT_TOKEN_ID=root),
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def run(command, token, data=None, deny=False):
            result = subprocess.run(command, input=data, text=True, capture_output=True,
                                    env=dict(env, BAO_TOKEN=token), timeout=20)
            if deny:
                if result.returncode == 0 or "403" not in result.stderr:
                    raise RuntimeError("expected HTTP 403: " + str(command[:2]))
            elif result.returncode:
                raise RuntimeError(result.stderr)
            return result.stdout.strip()

        def bao(*args, token=root, data=None, deny=False):
            return run(["bao", *args], token, data, deny)

        def assign(action, entity, token, service="example"):
            run([str(HERE / "assign-manager"), action, service, "--entity", entity], token)

        try:
            for _ in range(100):
                if server.poll() is not None:
                    raise RuntimeError("staging server exited")
                try:
                    bao("status")
                    break
                except RuntimeError:
                    time.sleep(.1)
            bao("secrets", "enable", "-path=secrets", "-version=2", "kv")
            bao("auth", "enable", "approle")
            policy = '''path "secrets/data/home-lab/example/*" { capabilities=["create","read","update","delete"] }
path "secrets/metadata/home-lab/example/*" { capabilities=["read","delete","list"] }'''
            bao("policy", "write", "service-manager-example", "-", data=policy)
            operator_policy = (HERE / "assignment-operator.example.hcl").read_text()
            bao("policy", "write", "assignment-operator", "-", data=operator_policy)
            legacy_path = "other/production/marker"
            bao("policy", "write", "service-manager-other", "-", data=policy.replace("home-lab/example/", "other/"))
            bao("policy", "write", "other-operator", "-", data=operator_policy.replace("example", "other"))
            bao("kv", "put", "-mount=secrets", legacy_path, "marker=control")
            accessor = json.loads(bao("auth", "list", "-format=json"))["approle/"]["accessor"]
            logins = {}
            for name in ("operator", "other-operator", "first", "peer", "unassigned", "short-lived"):
                role = "auth/approle/role/" + name
                policies = {"operator": "assignment-operator", "other-operator": "other-operator"}
                ttl = 5 if name == "short-lived" else 240
                bao("write", role, f"token_explicit_max_ttl={ttl}s", "token_policies="+policies.get(name, "default"))
                logins[name] = {
                    "role_id": bao("read", "-field=role_id", role + "/role-id"),
                    "secret_id": bao("write", "-f", "-field=secret_id", role + "/secret-id"),
                }
            bao("token", "revoke", "-self")
            def login(name):
                return json.loads(bao("write", "-format=json", "auth/approle/login", "-",
                                      token="", data=json.dumps(logins[name])))["auth"]
            operator = login("operator")["client_token"]
            if bao("token", "capabilities", "sys/policies/acl/service-manager-example", token=operator) != "read":
                raise RuntimeError("assignment operator has unexpected policy capabilities")
            auth = {name: login(name) for name in ("first", "peer", "unassigned")}
            assert len({a["entity_id"] for a in auth.values()}) == len(auth)
            for name in ("first", "peer"):
                verified = run([str(HERE / "assign-manager"), "grant", "example", "--approle",
                                name, "--accessor", accessor], operator)
                assert verified == auth[name]["entity_id"]
            assign("grant", auth["first"]["entity_id"], operator)
            target = "home-lab/example/production/marker"
            token = auth["first"]["client_token"]
            peer = auth["peer"]["client_token"]
            bao("kv", "put", "-mount=secrets", target, "marker=present", token=peer)
            args = ["kv", "get", "-mount=secrets", "-field=marker", target]
            assert bao(*args, token=token) == "present"
            other_operator = login("other-operator")["client_token"]
            other = auth["unassigned"]
            assign("grant", other["entity_id"], other_operator, "other")
            legacy_read = ["kv", "get", "-mount=secrets", "-field=marker", legacy_path]
            assert bao(*legacy_read, token=other["client_token"]) == "control"
            bao(*legacy_read, token=token, deny=True)
            bao(*args, token=auth["unassigned"]["client_token"], deny=True)
            for label in ("first", "peer"):
                for environment in ("staging", "production"):
                    run([str(HERE / "verify-kv"), "secrets", "home-lab/example/" + environment],
                        auth[label]["client_token"])
            # Prove the previously issued token works immediately before withdrawal.
            assert bao(*args, token=token) == "present"
            operator = login("operator")["client_token"]
            start = time.monotonic()
            assign("withdraw", auth["first"]["entity_id"], operator)
            bao(*args, token=token, deny=True)
            bao(*args, token=login("first")["client_token"], deny=True)
            assert bao(*args, token=peer) == "present"
            assert bao(*args, token=login("peer")["client_token"]) == "present"
            assign("withdraw", auth["first"]["entity_id"], operator)
            elapsed = time.monotonic() - start
            assert elapsed < 240 and server.poll() is None
            print(f"Three distinct AppRole entities; four full CRUD checks. Old and fresh sessions denied after withdrawal in {elapsed:.2f}s. Peer retained access.")
            former = auth["first"]["entity_id"]
            assign("grant", former, other_operator, "other")
            fresh = login("first")["client_token"]
            for session in (fresh, token):
                assert bao(*legacy_read, token=session) == "control"
                bao(*args, token=session, deny=True)
            bao(*legacy_read, token=peer, deny=True)
            for parent in ("other/staging", "other/production"):
                run([str(HERE / "verify-kv"), "secrets", parent], fresh)

            short = login("short-lived")
            assign("grant", short["entity_id"], operator)
            assert bao(*args, token=short["client_token"]) == "present"
            time.sleep(short["lease_duration"] + 1)
            bao(*args, token=short["client_token"], deny=True)
            replacement = login("short-lived")
            assert replacement["entity_id"] == short["entity_id"]
            assert bao(*args, token=replacement["client_token"]) == "present"
            assert bao(*args, token=peer) == "present"
            print("Reassignment retained isolation across canonical and legacy paths. Natural expiry and fresh sign-in passed.")
        finally:
            server.terminate()
            server.wait(10)


if __name__ == "__main__":
    main()
