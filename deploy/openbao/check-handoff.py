"""Run on the staging guest with two issuer responses (principal and expiry only) on stdin."""
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time

here = Path(__file__).resolve().parent
grants = json.load(sys.stdin)
if len(grants) != 2 or grants[0]["principal"] == grants[1]["principal"]:
    sys.exit("provide two distinct authenticated grant summaries")

def check():
    with tempfile.TemporaryDirectory() as home, socket.socket() as port:
        port.bind(("127.0.0.1", 0))
        address = "127.0.0.1:" + str(port.getsockname()[1])
        port.close()
        env = dict(os.environ, HOME=home, BAO_ADDR="http://" + address)
        root = secrets.token_hex(32)
        proc = subprocess.Popen(["bao", "server", "-dev", "-dev-no-store-token",
                                 "-dev-listen-address=" + address],
                                env=dict(env, BAO_DEV_ROOT_TOKEN_ID=root),
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        def run(argv, token, data=None, fail=None):
            result=subprocess.run(argv, input=data, env=dict(env, BAO_TOKEN=token),
                                  text=True, capture_output=True, timeout=20)
            if fail is not None:
                if not result.returncode or fail not in result.stderr:
                    raise RuntimeError("missing expected denial: " + str(argv[:2]))
            elif result.returncode:
                raise RuntimeError(result.stderr)
            return result.stdout.strip()
        def bao(*args, token=root, **kwargs):
            return run(["bao", *args], token, **kwargs)
        try:
            for _ in range(100):
                if proc.poll() is not None: raise RuntimeError("vault exited")
                try: bao("status"); break
                except RuntimeError: time.sleep(.1)
            bao("secrets","enable","-path=secrets","-version=2","kv")
            bao("write","auth/token/roles/lab-task","-",data=(here/"task-role.json").read_text())
            bao("policy","write","launcher","-",data=(here/"launcher-policy.hcl").read_text())
            bao("policy","write","assignment-operator","-",data=(here/"assignment-operator.example.hcl").read_text())
            bao("policy","write","service-manager-example","-",data='path "secrets/data/home-lab/example/*" { capabilities=["create","read","update","delete"] }\npath "secrets/metadata/home-lab/example/*" { capabilities=["read","delete","list"] }')
            def principal(policy):
                return bao("token","create","-orphan","-policy="+policy,"-field=token","-ttl=10m")
            bao("auth","enable","approle")
            bao("policy","write","policy-maintainer","-",data=(here/"policy-maintainer.example.hcl").read_text())
            role="auth/approle/role/policy-maintainer"
            bao("write",role,"token_policies=policy-maintainer","token_explicit_max_ttl=120s")
            machine_login=json.dumps({"role_id":bao("read","-field=role_id",role+"/role-id"),
                                      "secret_id":bao("write","-f","-field=secret_id",role+"/secret-id")})
            accessor=json.loads(bao("auth","list","-format=json"))["token/"]["accessor"]
            launcher=principal("launcher")
            operator=principal("assignment-operator")
            bao("token","revoke","-self")
            def issue(grant):
                wrap=run([str(here/"issue-task-login")],launcher,json.dumps(grant))
                auth=json.loads(bao("unwrap","-format=json",token=wrap))["auth"]
                bao("unwrap","-format=json",token=wrap,fail="wrapping token")
                if auth["renewable"] or not 0 < auth["lease_duration"] <= 120:
                    raise RuntimeError("unexpected task session lifetime")
                return auth
            first, peer = [issue(g) for g in grants]
            if not first["entity_id"] or first["entity_id"]==peer["entity_id"]:
                raise RuntimeError("issuer principals resolved to the same entity")
            target="home-lab/example/production/marker"
            args=["kv","get","-mount=secrets","-field=marker",target]
            bao(*args,token=first["client_token"],fail="403")
            for grant, auth in zip(grants, (first, peer)):
                alias=run([str(here/"issue-task-login"),"--alias",grant["principal"]],"")
                entity=run([str(here/"assign-manager"),"grant","example","--task-alias",alias,"--accessor",accessor],operator)
                if entity!=auth["entity_id"]:raise RuntimeError("unexpected entity from operator lookup")
                for layer in ("staging","production"):
                    run([str(here/"verify-kv"),"secrets","home-lab/example/"+layer],auth["client_token"])
            bao("kv","put","-mount=secrets",target,"marker=present",token=peer["client_token"])
            # Maintain and roll back an existing service policy after retirement
            # of bootstrap authority. The peer's open token is the data-plane oracle.
            admin=json.loads(bao("write","-format=json","auth/approle/login","-",data=machine_login,token=""))["auth"]["client_token"]
            original=bao("policy","read","service-manager-example",token=admin)
            rule='path "secrets/data/home-lab/example/production/marker" { capabilities=["deny"] }'
            try:
                bao("policy","write","service-manager-example","-",data=original+"\n"+rule,token=admin)
                bao(*args,token=peer["client_token"],fail="403")
            finally:
                bao("policy","write","service-manager-example","-",data=original,token=admin)
            if bao(*args,token=peer["client_token"])!="present":
                raise RuntimeError("administrative rollback did not restore access")
            run([str(here/"assign-manager"),"withdraw","example","--entity",first["entity_id"]],operator)
            fresh=issue(grants[0])
            if fresh["entity_id"]!=first["entity_id"]:raise RuntimeError("changed identity on reissue")
            for session in (fresh,first):bao(*args,token=session["client_token"],fail="403")
            if bao(*args,token=peer["client_token"])!="present":raise RuntimeError("peer lost access")
            print("Two issuer principals, distinct entities, single-use delivery, four CRUD checks, withdrawal, reissue and post-bootstrap policy rollback passed.")
        finally:
            proc.terminate()
            proc.wait(10)
check()
