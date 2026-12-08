"""Nuke headless bake runner.

Invoked by DirectSubprocessProvider as:
    nuke -t baker.py --manifest /path/to/manifest.json --output-manifest /path/to/out.json

Opens the .nk script, applies all inputs and knob overrides, then saves a copy to
manifest["bake_output_path"] using nuke.scriptSaveAs. No frames are rendered.

Stdlib + nuke module only — no third-party imports.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

import nuke

# nuke -t runs this file as a script, so a sibling module imports only once this directory is on sys.path.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from read_input import set_input_file, set_output_file  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--output-manifest", required=True)
    args, _ = parser.parse_known_args()

    with open(args.manifest, encoding="utf-8") as f:
        manifest = json.load(f)

    bake_path = manifest.get("bake_output_path", "").strip()
    if not bake_path:
        print("ERROR: bake_output_path is empty in manifest", file=sys.stderr)
        sys.exit(1)

    script_path = manifest["script"]
    print(f"loading script: {script_path}", file=sys.stderr)
    nuke.scriptOpen(script_path)

    try:
        nuke.root()["proxy"].setValue(False)
    except Exception:
        pass

    for gt_name, spec in manifest.get("inputs", {}).items():
        node = nuke.toNode(spec["node"])
        if node is None:
            print(f"WARNING: input node {spec['node']!r} not found", file=sys.stderr)
            continue
        path = spec["path"].replace("\\", "/")
        set_input_file(node, path, spec.get("first"), spec.get("last"))
        print(f"input {gt_name!r}: {spec['node']}.file = {path}", file=sys.stderr)

    # Write nodes get their file knob set the same way runner.py sets it, so a baked
    # copy opened in Nuke renders where the node would have rendered. No placeholder is
    # created and nothing executes here; only the knob is rewritten.
    for gt_name, spec in manifest.get("outputs", {}).items():
        node = nuke.toNode(spec["node"])
        if node is None:
            print(f"WARNING: output node {spec['node']!r} not found", file=sys.stderr)
            continue
        if node.knob("file") is None:
            print(f"WARNING: output node {spec['node']!r} has no file knob; skipping", file=sys.stderr)
            continue
        out_path = spec["path"].replace("\\", "/")
        set_output_file(node, out_path)
        print(f"output {gt_name!r}: {spec['node']}.file = {out_path}", file=sys.stderr)

    for override in manifest.get("knob_overrides", []):
        node = nuke.toNode(override["node"])
        if node is None:
            print(f"WARNING: override node {override['node']!r} not found", file=sys.stderr)
            continue
        node[override["knob"]].setValue(override["value"])
        print(f"override {override['node']}.{override['knob']} = {override['value']}", file=sys.stderr)

    bake_path_fwd = bake_path.replace("\\", "/")
    print(f"saving baked copy: {bake_path_fwd}", file=sys.stderr)
    nuke.scriptSaveAs(bake_path_fwd, overwrite=1)

    with open(args.output_manifest, "w", encoding="utf-8") as f:
        json.dump({"succeeded": True, "outputs": {"baked_script": bake_path_fwd}}, f)
    sys.exit(0)


if __name__ == "__main__":
    main()
