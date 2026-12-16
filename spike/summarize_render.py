"""Summarize the JSON printed by `rattler-build build --render-only --with-solve`.

Usage: python summarize_render.py render.json
"""
import json
import sys

for o in json.load(open(sys.argv[1])):
    r = o["recipe"]
    bc = o["build_configuration"]
    print("===", r["package"]["name"], r["package"]["version"], r["build"].get("string"),
          "| target", bc["target_platform"], "| noarch", r["build"].get("noarch"))
    if "inherits_from" in r:
        print("  inherits_from:", json.dumps(r["inherits_from"]))
    fd = o.get("finalized_dependencies") or {}
    for env in ("build", "host"):
        e = fd.get(env)
        if not e:
            print(" ", env, ": none")
            continue
        print(" ", env, "specs:", [s.get("spec") or s.get("source") for s in e["specs"]])
        by_channel = {}
        for p in e["resolved"]:
            by_channel.setdefault(p["channel"], []).append(p["name"])
        for channel, names in by_channel.items():
            print("    from", channel, ":", sorted(names))
    for d in (fd.get("run") or {}).get("depends", []):
        print("  run:", json.dumps(d))
