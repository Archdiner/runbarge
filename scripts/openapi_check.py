import json
import urllib.request

URL = "https://console-api.akash.network/v1/doc"
EXPECTED = [
    ("/v1/deployments", "post"),
    ("/v1/deployments", "get"),
    ("/v1/deployments/{dseq}", "get"),
    ("/v1/deployments/{dseq}", "delete"),
    ("/v1/bids", "get"),
    ("/v1/leases", "post"),
    ("/v1/balances", "get"),
]


def main() -> int:
    request = urllib.request.Request(URL, headers={"User-Agent": "barge/0.1"})
    with urllib.request.urlopen(request, timeout=60) as response:
        spec = json.load(response)
    paths = spec.get("paths", {})
    missing = []
    for path, method in EXPECTED:
        if path not in paths or method not in paths[path]:
            missing.append(f"{method.upper()} {path}")
    if missing:
        print("missing endpoints:")
        for item in missing:
            print(f"  {item}")
        return 1
    print(f"{len(EXPECTED)} endpoints present, {len(paths)} total paths")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
