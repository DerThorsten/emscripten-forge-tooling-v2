"""Delete a package file from a prefix.dev channel.

Run as `python -m emforge.prefix <channel> <subdir>/<file name>`, so that the
caller can send it through `Runner.run` like any other command with an effect.

The token is `PREFIX_API_KEY` if set. Otherwise it is minted by trusted
publishing from the GitHub Actions identity of the running workflow (needs
`permissions: id-token: write`), the same way `rattler-build upload` does it.
"""

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

SERVER = "https://prefix.dev"


def _request(url: str, method: str = "GET", token: str | None = None, body: dict | None = None) -> str:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request) as response:
            return response.read().decode()
    except urllib.error.HTTPError as error:
        raise SystemExit(f"error: {method} {url} failed with {error.code}: {error.read().decode().strip()}")


def token() -> str:
    if os.environ.get("PREFIX_API_KEY"):
        return os.environ["PREFIX_API_KEY"]
    url = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL")
    if not url:
        raise SystemExit(
            "error: no credentials for prefix.dev; set PREFIX_API_KEY, or run in the "
            "GitHub workflow registered as trusted publisher (with `id-token: write`)"
        )
    id_token = json.loads(_request(f"{url}&audience=prefix.dev", token=os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"]))
    return _request(f"{SERVER}/api/oidc/mint_token", "POST", body={"token": id_token["value"]}).strip()


def delete(channel: str, package: str) -> None:
    subdir, name = package.split("/")
    path = "/".join(urllib.parse.quote(part, safe="") for part in (channel, subdir, name))
    _request(f"{SERVER}/api/v1/delete/{path}", "DELETE", token=token())


if __name__ == "__main__":
    delete(*sys.argv[1:])
