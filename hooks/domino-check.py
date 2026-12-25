#!/usr/bin/env python3
"""Domino rule, enforced: a change goes everywhere it appears, in one pass (AGENTS.md section 14).

UserPromptSubmit: adds the rule to a session's context once (first prompt of the session).
Stop: counts turns in which the session edited files, committed or pushed, per workspace; every third such
turn blocks the stop once and asks the agent to grep every repo in the workspace for all
changes since the last sweep and confirm each hit. The orchestrator also sweeps at
each release (AGENTS.md 11.21). State: ~/.claude/governor/domino-state.json.
Scope is the current workspace: every git repo under the working directory's root folder.
Extra places to check in a given folder come from ~/.claude/governor/domino-extra.json:
{"<folder>": "<text>"} adds the text when the working directory is that folder or inside it;
a key ending in "/." matches that folder only.
"""
import fcntl
import json
import os
import re
import sys
import tempfile

RULE = (
    "DOMINO RULE (standing): a change goes everywhere it appears, in one pass. "
    "Scope is the current workspace: every git repo under the working directory's root folder, "
    "plus any server, config, template, doc, comment or memory location those repos describe. "
    "If a repo is referenced by the workspace (named in docs, compose files, deploy scripts, "
    "cross-repo contracts, or the same GitHub org) but isn't checked out locally, clone it beside "
    "the others, check out the agreed working branch (ask if none is agreed), and apply the change "
    "there too. Before calling anything done: grep every workspace repo, plus memory, for the old "
    "value, name or behaviour; list each hit; then update it or state exactly why it doesn't apply. "
    "Cloning is allowed; pushing and pull requests still follow the owner's grants."
)

EXTRA = os.environ.get("DOMINO_EXTRA") or os.path.expanduser("~/.claude/governor/domino-extra.json")


def extra_for(cwd):
    """Texts from domino-extra.json whose folder is the working directory or holds it ("/." = that folder only)."""
    try:
        with open(EXTRA) as f:
            extra = json.load(f)
    except (OSError, ValueError):
        return ""
    if not isinstance(extra, dict):
        return ""
    cwd = os.path.realpath(cwd or "")
    out = []
    for key, text in extra.items():
        if not isinstance(text, str):
            continue
        only = key.endswith("/.")
        folder = os.path.realpath(os.path.expanduser((key[:-2] or "/") if only else key))
        if cwd == folder or (not only and cwd.startswith(folder.rstrip(os.sep) + os.sep)):
            out.append(text)
    return " ".join(out)


def workspace_root(cwd):
    """The folder holding the workspace's repos: cwd itself if it isn't inside
    a git repo, else the parent of the repo's top."""
    d = cwd
    while d and d != os.path.dirname(d):
        if os.path.exists(os.path.join(d, ".git")):
            return os.path.dirname(d)
        d = os.path.dirname(d)
    return cwd


def workspace_repos(root):
    try:
        return sorted(n for n in os.listdir(root) if os.path.exists(os.path.join(root, n, ".git")))
    except OSError:
        return []


def rule_for(cwd):
    extra = extra_for(cwd)
    return RULE + (" " + extra if extra else "")


def stop_reason(cwd):
    root = workspace_root(cwd)
    repos = ", ".join(workspace_repos(root)) or "none found"
    return (
        "Domino check before you stop. This turn changed files or committed. "
        "1) Name the change in one line. "
        f"2) Grep every repo in the workspace root {root} (repos: {repos}), plus memory, for the OLD "
        "value, name or behaviour; first clone any repo the workspace references but doesn't have "
        "checked out. 3) List every hit. 4) Update each one now, or say exactly why it doesn't apply. "
        "5) Only then finish, and tell the user which repos and places you checked. " + rule_for(cwd)
    )


EDIT_TOOLS = {"Edit", "Write", "NotebookEdit", "MultiEdit"}
# A Bash command counts as a change when a commit, a push or an in-place edit starts one of its commands
# (a grep for the words "git commit" does not).
BASH_CHANGE = re.compile(r"(?:^|[;&|(]|\n)\s*(?:git\s+(?:commit|push)|sed\s+-i)\b")


def changed_this_turn(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except (OSError, TypeError):
        return False
    entries = []
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict):
            entries.append(e)
    # The turn starts at the last real user prompt (not a tool result, not a harness note).
    start = 0
    for i, e in enumerate(entries):
        if e.get("type") != "user" or e.get("isMeta"):
            continue
        content = (e.get("message") or {}).get("content")
        if isinstance(content, str) or (
            isinstance(content, list)
            and any(isinstance(c, dict) and c.get("type") == "text" for c in content)
            and not any(isinstance(c, dict) and c.get("type") == "tool_result" for c in content)
        ):
            start = i
    for e in entries[start:]:
        if e.get("type") != "assistant":
            continue
        for c in (e.get("message") or {}).get("content") or []:
            if not isinstance(c, dict) or c.get("type") != "tool_use":
                continue
            name = c.get("name", "")
            if name in EDIT_TOOLS:
                return True
            if name == "Bash":
                cmd = (c.get("input") or {}).get("command", "")
                if isinstance(cmd, str) and BASH_CHANGE.search(cmd):
                    return True
    return False


STATE = os.environ.get("DOMINO_STATE") or os.path.expanduser("~/.claude/governor/domino-state.json")
SWEEP_EVERY = 3  # changed turns per workspace between two sweeps


def load_state():
    try:
        with open(STATE) as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    if not isinstance(st, dict):
        st = {}
    if not isinstance(st.get("rule_sessions"), list):
        st["rule_sessions"] = []
    if not isinstance(st.get("pending"), dict):
        st["pending"] = {}
    return st


def save_state(st):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(STATE), prefix=".domino-state.")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(st, f)
        os.replace(tmp, STATE)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)  # only on failure: after os.replace the temp name is gone


def update_state(change):
    """Read, change and write the state under a lock, so sessions that stop together keep each other's counts.
    Returns what change(state) returns; a state that cannot be written is not an error."""
    try:
        with open(STATE + ".lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            st = load_state()
            out = change(st)
            save_state(st)
            return out
    except OSError:
        return change(load_state())


def main():
    try:
        data = json.load(sys.stdin)
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    event = data.get("hook_event_name", "")
    cwd = data.get("cwd") or os.getcwd()
    if event == "UserPromptSubmit":
        sid = str(data.get("session_id") or "")

        def first_prompt(st):
            if sid in st["rule_sessions"]:
                return False  # the rule is already in this session's context
            st["rule_sessions"] = (st["rule_sessions"] + [sid])[-50:]
            return True
        if update_state(first_prompt):
            print(json.dumps({"hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit", "additionalContext": rule_for(cwd)}}))
    elif event == "Stop":
        if data.get("stop_hook_active"):
            return  # already blocked once this turn; don't loop
        if not changed_this_turn(data.get("transcript_path") or ""):
            return
        # Batched: one sweep covers every changed turn since the last sweep in this workspace.
        root = workspace_root(cwd)

        def count(st):
            due = st["pending"]
            due[root] = due.get(root, 0) + 1
            if due[root] < SWEEP_EVERY:
                return False
            del due[root]
            return True
        if update_state(count):
            print(json.dumps({"decision": "block", "reason": stop_reason(cwd).replace(
                "This turn changed files or committed.",
                f"The last {SWEEP_EVERY} turns changed files or committed; sweep all of them in one pass.")}))


if __name__ == "__main__":
    try:
        main()
    except Exception:  # a hook that fails must never get in the way of the session
        pass
