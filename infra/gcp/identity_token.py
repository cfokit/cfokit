"""Keep a Google identity token for the Claude API in the file the agent reads (ADR-0085).

The agent's sidecar on Cloud Run runs this, from the app image, with the standard library alone.
The agent itself never asks the metadata server for anything (ADR-0004): it is given
`ANTHROPIC_IDENTITY_TOKEN_FILE`, which the Anthropic SDK reads again at every exchange.

The first token is written before the readiness port opens, so the agent, which starts only once
this container's startup probe passes, never finds the file missing. A token lasts an hour and
is replaced every ten minutes; a failed refresh is retried sooner and leaves the last one in
place.
"""

from __future__ import annotations

import os
import socket
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

AUDIENCE = "https://api.anthropic.com"
# `format=full` puts the service account's email in the token, which the federation rule
# matches.
URL = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity?"
    + urllib.parse.urlencode({"audience": AUDIENCE, "format": "full"})
)
REFRESH_SECONDS = 600
RETRY_SECONDS = 30
# The startup probe's port in run.tf. Nothing is served on it: a listening socket is the signal.
READY_PORT = 8090


def fetch() -> str:
    request = urllib.request.Request(URL, headers={"Metadata-Flavor": "Google"})
    with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
        token: str = response.read().decode("ascii").strip()
    if not token:
        raise OSError("the metadata server returned no token")
    return token


def write(path: Path, token: str) -> None:
    # Replaced whole, so a reader never sees half a token.
    partial = path.with_name(path.name + ".partial")
    partial.write_text(token, encoding="ascii")
    partial.replace(path)


def main() -> int:
    path = Path(os.environ["ANTHROPIC_IDENTITY_TOKEN_FILE"])
    write(path, fetch())  # A failure here fails the instance's start, as it should.
    with socket.create_server(("", READY_PORT)):
        wait = REFRESH_SECONDS
        while True:
            time.sleep(wait)
            try:
                write(path, fetch())
                wait = REFRESH_SECONDS
            except OSError as error:
                # The token itself is never written to the log (NFR-05).
                name = type(error).__name__
                sys.stderr.write(f"identity token not refreshed: {name}\n")
                sys.stderr.flush()
                wait = RETRY_SECONDS


if __name__ == "__main__":
    sys.exit(main())
