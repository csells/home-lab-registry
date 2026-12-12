"""Run over the dashboard's registered operator SSH connection. Emit only the API response."""
import base64
import http.client
import json
from pathlib import Path
import shutil
import sys
import time


def request(operation, origin):
    path = {"search": "/api/backups/browse", "read": "/api/backups/session"}[operation]
    payload = sys.stdin.buffer.read()
    credentials = json.loads(Path("/opt/machine-dashboard/private/login.json").read_bytes())
    basic = base64.b64encode((credentials["username"] + ":" + credentials["password"]).encode()).decode()
    headers = {"Authorization": "Basic " + basic, "Content-Type": "application/json", "Origin": origin}
    deadline, delay = time.monotonic() + 20, 0.25
    while True:
        connection = http.client.HTTPConnection("127.0.0.1", 8089, timeout=115)
        try:
            connection.request("POST", path, body=payload, headers=headers)
            response = connection.getresponse()
            if response.status == 200:
                shutil.copyfileobj(response, sys.stdout.buffer)
                return
            if response.status != 429 or time.monotonic() + delay > deadline:
                sys.exit(f"Dashboard archive API returned HTTP {response.status}.")
        finally:
            connection.close()
        time.sleep(delay)
        delay = min(2, delay * 2)


if __name__ == "__main__":
    try:
        request(*sys.argv[1:])
    except (OSError, ValueError, KeyError, http.client.HTTPException):
        sys.exit("Dashboard archive API or native authentication unavailable.")
