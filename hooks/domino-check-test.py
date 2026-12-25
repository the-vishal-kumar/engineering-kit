#!/usr/bin/env python3
"""Self-check for the domino-check hook: runs it as a subprocess against a temp state file.

  python3 domino-check-test.py [path/to/domino-check.py]   (default: domino-check.py beside this file)
"""
import atexit
import json
import os
import shutil
import subprocess
import sys
import tempfile

HOOK = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)), "domino-check.py"))
TMP = tempfile.mkdtemp(prefix="domino-check-test-")
atexit.register(shutil.rmtree, TMP, ignore_errors=True)
ENV = dict(os.environ, DOMINO_STATE=os.path.join(TMP, "state.json"), DOMINO_EXTRA=os.path.join(TMP, "extra.json"))
PASSED = []


def run(event, **data):
    p = subprocess.run([sys.executable, HOOK], input=json.dumps(dict(data, hook_event_name=event)),
                       capture_output=True, text=True, env=ENV, timeout=30)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout) if p.stdout.strip() else None


def transcript(name, *tool_uses):
    """A one-turn transcript: a user prompt, then one assistant line per (tool, input)."""
    path = os.path.join(TMP, name)
    with open(path, "w") as f:
        f.write(json.dumps({"type": "user", "message": {"content": "do it"}}) + "\n")
        for tool, inp in tool_uses:
            f.write(json.dumps({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": tool, "input": inp}]}}) + "\n")
    return path


def case(name):
    def wrap(fn):
        fn()
        PASSED.append(name)
        print(f"ok  {name}")
    return wrap


WS = os.path.join(TMP, "ws")
os.makedirs(os.path.join(WS, "app", ".git"))
os.makedirs(os.path.join(WS, "lib", ".git"))
os.makedirs(os.path.join(WS, "notes"))
EDIT = transcript("edit.jsonl", ("Edit", {"file_path": "x"}))
READ = transcript("read.jsonl", ("Read", {"file_path": "x"}), ("Bash", {"command": "ls"}))
COMMIT = transcript("commit.jsonl", ("Bash", {"command": "git commit -m x"}))


@case("1 the rule is added to a session's context once")
def _():
    out = run("UserPromptSubmit", session_id="s1", cwd=WS)
    assert "DOMINO RULE" in out["hookSpecificOutput"]["additionalContext"], out
    assert run("UserPromptSubmit", session_id="s1", cwd=WS) is None
    assert run("UserPromptSubmit", session_id="s2", cwd=WS) is not None


@case("2 a stop is blocked on every third turn that changed files, naming the workspace's repos; other turns pass")
def _():
    cwd = os.path.join(WS, "app")
    assert run("Stop", cwd=cwd, transcript_path=READ) is None  # a read-only turn is not counted
    assert run("Stop", cwd=cwd, transcript_path=EDIT) is None
    assert run("Stop", cwd=cwd, transcript_path=COMMIT) is None
    out = run("Stop", cwd=os.path.join(WS, "lib"), transcript_path=EDIT)  # another repo, same workspace
    assert out["decision"] == "block" and "repos: app, lib" in out["reason"] and WS in out["reason"], out
    assert run("Stop", cwd=cwd, transcript_path=EDIT) is None  # the count starts again
    assert run("Stop", cwd=cwd, transcript_path=EDIT, stop_hook_active=True) is None  # never blocks twice in a turn


@case("3 workspaces are counted apart; a folder outside any repo is its own workspace")
def _():
    other = os.path.join(TMP, "elsewhere")
    os.makedirs(other)
    for _ in range(2):
        assert run("Stop", cwd=other, transcript_path=EDIT) is None
    out = run("Stop", cwd=other, transcript_path=EDIT)
    assert out["decision"] == "block" and "repos: none found" in out["reason"], out


@case("4 domino-extra.json adds its text in that folder and inside it; a key ending in /. matches the folder only")
def _():
    with open(ENV["DOMINO_EXTRA"], "w") as f:
        json.dump({os.path.join(WS, "app"): "also the app's deploy notes", WS + "/.": "root only", "~/nowhere": "no"}, f)
    inside = run("UserPromptSubmit", session_id="s3", cwd=os.path.join(WS, "app"))["hookSpecificOutput"]["additionalContext"]
    assert "also the app's deploy notes" in inside and "root only" not in inside, inside
    root = run("UserPromptSubmit", session_id="s4", cwd=WS)["hookSpecificOutput"]["additionalContext"]
    assert "root only" in root and "deploy notes" not in root, root
    with open(ENV["DOMINO_EXTRA"], "w") as f:
        f.write("not json")
    assert "DOMINO RULE" in run("UserPromptSubmit", session_id="s5", cwd=WS)["hookSpecificOutput"]["additionalContext"]


def raw(stdin, **env):
    return subprocess.run([sys.executable, HOOK], input=stdin, capture_output=True, text=True, env=dict(ENV, **env), timeout=30)


@case("5 bad input never fails the session: odd stdin, a missing or unreadable transcript, a broken or unwritable state")
def _():
    for stdin in ("", "not json", "[]", "null", json.dumps({"hook_event_name": "Stop", "cwd": WS, "transcript_path": None}),
                  json.dumps({"hook_event_name": "Stop", "cwd": WS, "transcript_path": os.path.join(TMP, "missing.jsonl")})):
        p = raw(stdin)
        assert p.returncode == 0 and not p.stderr and not p.stdout, (stdin, p)
    odd = os.path.join(TMP, "odd.jsonl")
    with open(odd, "wb") as f:
        f.write(b"\xff\xfe not utf-8\n[1, 2]\n\"text\"\n")
    p = raw(json.dumps({"hook_event_name": "Stop", "cwd": WS, "transcript_path": odd}))
    assert p.returncode == 0 and not p.stderr, p
    broken = os.path.join(TMP, "broken.json")
    with open(broken, "w") as f:
        json.dump({"rule_sessions": None, "pending": 3}, f)
    prompt = json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "b1", "cwd": WS})
    p = raw(prompt, DOMINO_STATE=broken)
    assert p.returncode == 0 and "DOMINO RULE" in p.stdout, p
    p = raw(prompt, DOMINO_STATE=os.path.join(TMP, "no-such-dir", "state.json"))  # cannot be written: the rule still arrives
    assert p.returncode == 0 and not p.stderr and "DOMINO RULE" in p.stdout, p


@case("6 a turn is judged from its real prompt: a harness note is not a prompt; a search for the words is not a change")
def _():
    path = os.path.join(TMP, "meta.jsonl")
    with open(path, "w") as f:
        for e in ({"type": "user", "message": {"content": "do it"}},
                  {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Edit", "input": {}}]}},
                  {"type": "user", "isMeta": True, "message": {"content": "note from the harness"}}):
            f.write(json.dumps(e) + "\n")
    ws = os.path.join(TMP, "ws6")
    os.makedirs(ws)
    grep = transcript("grep.jsonl", ("Bash", {"command": 'grep -rn "git commit" . | head'}), ("Bash", {"command": "make upload"}))
    chained = transcript("chained.jsonl", ("Bash", {"command": "cd app && git  push origin main"}))
    for t in (grep, grep, grep, grep):
        assert run("Stop", cwd=ws, transcript_path=t) is None
    assert run("Stop", cwd=ws, transcript_path=path) is None
    assert run("Stop", cwd=ws, transcript_path=chained) is None
    assert run("Stop", cwd=ws, transcript_path=path)["decision"] == "block"  # three counted turns, none of them the greps


@case("7 sessions that start together are all recorded: no crash, no lost update")
def _():
    state = os.path.join(TMP, "busy.json")
    ps = [subprocess.Popen([sys.executable, HOOK], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           text=True, env=dict(ENV, DOMINO_STATE=state)) for _ in range(30)]
    outs = [p.communicate(json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": f"c{i}", "cwd": WS}), timeout=60)
            for i, p in enumerate(ps)]
    assert all(p.returncode == 0 for p in ps) and not any(err for _, err in outs), [err for _, err in outs if err][:1]
    assert all("DOMINO RULE" in out for out, _ in outs)
    with open(state) as f:
        assert sorted(json.load(f)["rule_sessions"]) == sorted(f"c{i}" for i in range(30))
    assert [n for n in os.listdir(TMP) if n.startswith(".domino-state.")] == []  # no temp file left behind


@case("8 domino-extra.json: the root folder as a key covers everything; \"/.\" is the root folder only")
def _():
    with open(ENV["DOMINO_EXTRA"], "w") as f:
        json.dump({"/": "everywhere", "/.": "root itself"}, f)
    out = run("UserPromptSubmit", session_id="r1", cwd=WS)["hookSpecificOutput"]["additionalContext"]
    assert "everywhere" in out and "root itself" not in out, out


print(f"domino-check-test: {len(PASSED)}/{len(PASSED)} passed ({HOOK})")
