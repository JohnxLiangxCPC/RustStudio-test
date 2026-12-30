import re
import subprocess


def run(env, *args):
    return subprocess.check_output(args, env=env, text=True, timeout=3)


def permissions(env, client):
    report = run(env, "pw-cli", "get-permissions", client)
    return re.findall(r"^\s*(default|\d+): ([rwxm-]{5})$", report, re.M)


def readable_graph(env, client):
    original = permissions(env, client)
    if len(original) != 1 or original[0][0] != "default" or "r" not in original[0][1]:
        raise ValueError("expected a readable private graph")
    return original
