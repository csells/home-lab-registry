"""Verify ordinary policy maintenance after bootstrap and a disposable vault restart."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import time

HERE = Path(__file__).resolve().parent


def ports():
    # Reserve both ports together so the server cannot be configured with duplicates.
    with socket.socket() as api, socket.socket() as cluster:
        api.bind(("127.0.0.1", 0))
        cluster.bind(("127.0.0.1", 0))
        return api.getsockname()[1], cluster.getsockname()[1]


def verify(work):
    api_port, cluster_port = ports()
    api = f"127.0.0.1:{api_port}"
    cluster = f"127.0.0.1:{cluster_port}"
    (work / "store").mkdir()
    config = work / "server.hcl"
    config.write_text(
        f'api_addr = "http://{api}"\ncluster_addr = "https://{cluster}"\n'
        f'storage "raft" {{ path = "{work}/store" }}\n'
        f'listener "tcp" {{\n address = "{api}"\n cluster_address = "{cluster}"\n'
        ' tls_disable = true\n}\n'
    )
    env = dict(os.environ, HOME=str(work), BAO_ADDR=f"http://{api}", BAO_TOKEN="")

    def invoke(*args, token="", payload=None):
        return subprocess.run(["bao", *args], env=dict(env, BAO_TOKEN=token),
                              input=payload, capture_output=True, text=True, timeout=25)

    def cli(*args, **kwargs):
        result = invoke(*args, **kwargs)
        if result.returncode:
            raise RuntimeError(f"Bao {args[0]} failed: {result.stderr}")
        return result.stdout.strip()

    @contextmanager
    def running():
        with (work / "server.log").open("w") as log:
            server = subprocess.Popen(["bao", "server", "-config=" + str(config)],
                                      env=env, stdout=log, stderr=subprocess.STDOUT)
            try:
                for _ in range(100):
                    if server.poll() is not None:
                        raise RuntimeError("disposable vault exited at startup")
                    if invoke("status", "-format=json").returncode in (0, 2):
                        break
                    time.sleep(.1)
                else:
                    raise RuntimeError("disposable vault did not respond")
                yield
            finally:
                if server.poll() is None:
                    server.terminate()
                    server.wait(15)

    def unseal(share):
        cli("write", "sys/unseal", "-", payload=json.dumps({"key": share}))

    def login(identity):
        return cli("write", "-field=token", "auth/approle/login", "-", payload=identity)

    policy = "service-manager-new-service"
    original = 'path "secrets/data/new-service/*" { capabilities = ["read"] }'
    with running():
        init = json.loads(cli("operator", "init", "-key-shares=1", "-key-threshold=1", "-format=json"))
        share = init["unseal_keys_b64"][0]
        unseal(share)
        root = init.pop("root_token")
        cli("auth", "enable", "approle", token=root)
        cli("policy", "write", "maintenance", "-", token=root,
            payload=(HERE / "service-policy-maintainer.hcl").read_text())
        role = "auth/approle/role/maintenance"
        cli("write", role, "token_policies=maintenance", "token_explicit_max_ttl=1m", token=root)
        identity = json.dumps({
            "role_id": cli("read", "-field=role_id", role + "/role-id", token=root),
            "secret_id": cli("write", "-f", "-field=secret_id", role + "/secret-id", token=root),
        })
        cli("token", "revoke", "-self", token=root)
        admin = login(identity)
        if cli("token", "capabilities", "sys/policies/acl/maintenance", token=admin) != "deny":
            raise RuntimeError("maintainer can modify its own policy")
        cli("policy", "write", policy, "-", payload=original, token=admin)
        cli("token", "revoke", "-self", token=admin)

    with running():
        unseal(share)
        admin = login(identity)
        if cli("policy", "read", policy, token=admin) != original:
            raise RuntimeError("service policy did not persist")
        replacement = original.replace('["read"]', '["read", "update"]')
        for content in (replacement, original):
            cli("policy", "write", policy, "-", payload=content, token=admin)
            if cli("policy", "read", policy, token=admin) != content:
                raise RuntimeError("service policy readback mismatch")
        cli("policy", "delete", policy, token=admin)
        missing = invoke("policy", "read", policy, token=admin)
        if missing.returncode == 0 or "No policy named" not in missing.stderr + missing.stdout:
            raise RuntimeError("could not confirm service policy retirement")
        cli("token", "revoke", "-self", token=admin)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        verify(Path(directory))
    print("Fresh admin login created a service policy after root retirement. A fresh login "
          "after the disposable restart read, updated, rolled back and retired the policy.")
