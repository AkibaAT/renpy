#!/usr/bin/env python3

"""Plays a game that runs with the HTTP API."""

import json
import sys
import urllib.request

ADDRESS = sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8080"


def get(path):
    with urllib.request.urlopen(f"{ADDRESS}/api/{path}") as f:
        return json.load(f)


def post(path, **parameters):
    with urllib.request.urlopen(f"{ADDRESS}/api/{path}", json.dumps(parameters).encode()) as f:
        return json.load(f)


def main():
    print("Label:", get("status")["current_label"])
    slot = post("save", slot="example-test")["slot"]

    for _ in range(20):
        choices = get("choices")["choices"]

        if choices:
            print("Choice:", choices[0]["label"])
            assert post("choice", choice=0)["success"]
        else:
            print("Dialogue:", get("dialogue")["dialogue_info"]["what"])
            post("advance")

    assert post("load", slot=slot)["success"]
    print("Label:", get("status")["current_label"])


if __name__ == "__main__":
    main()
