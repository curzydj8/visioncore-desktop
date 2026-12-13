"""Minimal agent example: query the VisionCore till-core API."""
import json
import urllib.request

BASE = "http://127.0.0.1:8765"

def get(path):
    with urllib.request.urlopen(BASE + path, timeout=30) as resp:
        return json.load(resp)

if __name__ == "__main__":
    print(get("/health"))
    print(get("/windows"))
    snap = get("/snapshot")
    print("elements:", len(snap.get("elements", {}).get("elements", [])))
