#!/usr/bin/env python3
# SPDX-License-Identifier: MulanPSL-2.0
"""Write agent results back to GitHub.

Every subcommand is idempotent through a hidden marker, so re-running a
workflow updates what it posted instead of piling up copies:

  review    one summary comment holding the assembled review of a pull
            request, plus one review whose comments anchor to changed lines.
            Earlier inline comments by the same account on the same head are
            deleted first, so every head has exactly one set of them.
  blocked   the deterministic checks refused the review (compile failure,
            timeout, dirty tree); say so and attach the checks report.
  issue     a failed workflow run becomes one issue per (workflow, failed
            jobs); a later failure of the same jobs comments on it.
  patch     a draft pull request for a patch generated from an issue; a
            later run for the same issue updates the branch and the body.

Text written by the model is treated as untrusted markdown: HTML comments and
@mentions are neutralised so a diff or an issue body cannot ping people.
"""

import argparse
import json
import os
import re
import subprocess
import sys
from urllib.parse import quote

MARKER = "<!-- rustsbi-agent-review -->"
ISSUE_MARK = "<!-- rustsbi-agent-issue"
PATCH_MARK = "<!-- rustsbi-agent-patch -->"
SEVERITY_ORDER = ["critical", "major", "minor", "nit"]
BT = chr(96)
FENCE = BT * 3
MENTION = re.compile(r"(?<![\w" + BT + r"])@([A-Za-z0-9][A-Za-z0-9-]*)")
HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)


def gh_command(args, has_stdin):
    """The gh argv for one api call: a leading "GET", "POST", "PATCH" or
    "DELETE" becomes -X <METHOD>; a request body goes in through --input -."""
    method = None
    if args and args[0] in ("GET", "POST", "PATCH", "DELETE"):
        method, args = args[0], args[1:]
    cmd = ["gh", "api"]
    if method and method != "GET":
        cmd += ["-X", method]
    if has_stdin:
        cmd += ["--input", "-"]
    return cmd + list(args)


def gh(*args, stdin=None):
    """Run one gh api call and return the parsed JSON body."""
    cmd = gh_command(args, stdin is not None)
    result = subprocess.run(cmd, input=stdin, text=True, capture_output=True)
    if result.returncode != 0:
        sys.exit("::error::gh " + " ".join(cmd[1:]) + " failed: " + result.stderr.strip())
    return json.loads(result.stdout) if result.stdout.strip() else None


def load(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def current_login():
    """The account behind GH_TOKEN. The default GITHUB_TOKEN cannot call
    /user (403 "Resource not accessible by integration") and posts as
    github-actions[bot]; AGENT_LOGIN overrides the lookup."""
    if os.environ.get("AGENT_LOGIN"):
        return os.environ["AGENT_LOGIN"]
    try:
        return gh("user")["login"]
    except SystemExit:
        if os.environ.get("GITHUB_ACTIONS") == "true":
            return "github-actions[bot]"
        raise


def strip_frontmatter(text):
    """Drop the assembled review's leading YAML frontmatter; the summary says it."""
    if text.startswith("---\n"):
        _, sep, rest = text[4:].partition("\n---\n")
        if sep:
            return rest.lstrip("\n")
    return text


def verdict_of(checks):
    """The checks report keeps the verdict at the top level; tolerate nesting."""
    return checks.get("verdict") or {k: checks.get(k) for k in ("review_allowed", "overall", "blocking_reason")}


def head_of(checks, fallback):
    head = checks.get("head") or (checks.get("scope") or {}).get("head")
    return head or fallback


def load_kv(path):
    """The review CLI's .meta sidecar: one key=value per line."""
    meta = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            key, sep, value = line.strip().partition("=")
            if sep:
                meta[key.strip()] = value.strip()
    return meta


def read_text(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def neutralise(text):
    text = HTML_COMMENT.sub("", text)
    return MENTION.sub(lambda m: BT + "@" + m.group(1) + BT, text)


# ---------------------------------------------------------------------------
# diff map: which new-file lines of which paths belong to a changed hunk


def changed_lines(base, head):
    """Return {path: [(first, last), ...]} for added or modified files."""
    diff = subprocess.run(
        ["git", "diff", "-U0", "--no-color", base, head],
        text=True,
        capture_output=True,
        check=True,
    ).stdout
    ranges = {}
    path = None
    for line in diff.splitlines():
        if line.startswith("+++ "):
            name = line[4:].strip()
            path = None if name == "/dev/null" else name[2:] if name.startswith("b/") else name
            if path is not None:
                ranges.setdefault(path, [])
        elif line.startswith("@@ ") and path is not None:
            m = re.search(r"\+(\d+)(?:,(\d+))? @@", line)
            start = int(m.group(1))
            count = 1 if m.group(2) is None else int(m.group(2))
            if count > 0:
                ranges[path].append((start, start + count - 1))
    return ranges


def anchor(path, line, ranges):
    """Pick the commentable line: the exact one, else the nearest changed one
    in the same file, else None when the file has no changed lines."""
    if not path or not isinstance(line, int) or path not in ranges:
        return None
    spans = ranges[path]
    if not spans:
        return None
    if any(a <= line <= b for a, b in spans):
        return line
    return min((x for a, b in spans for x in (a, b)), key=lambda x: (abs(x - line), x))


# ---------------------------------------------------------------------------
# rendering


def render_inline(c):
    gist = (c.get("rule_gist") or "").strip()
    header = "**" + (c.get("grounding") or "") + "** (" + c.get("severity", "minor") + ")"
    if gist:
        header += " — *" + gist + "*"
    parts = [header, "", neutralise(str(c.get("problem", "")).strip())]
    snippet = (c.get("diff") or "").strip()
    if snippet:
        lang = "rust" if str(c.get("file", "")).endswith(".rs") else ""
        parts += ["", FENCE + lang + "diff", snippet, FENCE]
    fix = str(c.get("fix", "")).strip()
    if fix:
        parts += ["", "**Fix.** " + neutralise(fix)]
    return "\n".join(parts)


def counts(comments):
    out = {s: 0 for s in SEVERITY_ORDER}
    for c in comments:
        out[c.get("severity") if c.get("severity") in out else "minor"] += 1
    return out


def summary_text(pr, meta, comments, checks, model, mode, inline):
    c = counts(comments)
    verdict = verdict_of(checks)
    return "\n".join([
        "## Agent review of " + neutralise(pr["title"].strip()),
        "",
        "Reviewed " + BT + meta.get("base", "?")[:12] + ".." + meta.get("head", "?")[:12] + BT
        + " (" + pr["url"] + ") against " + BT + "docs/src/guidelines" + BT
        + " with " + BT + model + BT + " via pi (" + mode + " mode). This comment is replaced on "
        "every run; inline comments are re-anchored per head.",
        "",
        "| critical | major | minor | nit | inline |",
        "|---|---|---|---|---|",
        "| " + " | ".join(str(c[s]) for s in SEVERITY_ORDER) + " | " + str(inline) + " |",
        "",
        "Deterministic checks (convention, build, lint, test on the affected packages): **"
        + str(verdict.get("overall", "?")) + "**.",
        "",
    ])


def review_body(report, summary):
    """The summary comment's body: the marker first (so the next run can find
    and edit this comment), then the assembled review with its SUMMARY
    placeholder replaced. Only the model-written report is neutralised; the
    marker and the summary are ours, and neutralising would strip the marker."""
    report = strip_frontmatter(report)
    if "<!-- SUMMARY -->" in report:
        report = report.replace("<!-- SUMMARY -->", summary, 1)
    else:
        report = summary + "\n\n" + report
    return MARKER + "\n" + neutralise(report)


def step_summary(post):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as f:
        for key in ("summary_comment_url", "review_url", "issue_url", "pull_request_url", "branch",
                    "inline", "unanchored", "blocked_reason", "action"):
            if key in post:
                f.write("- " + key.replace("_", " ") + ": " + str(post[key]) + "\n")


def issue_comments(repo, number, me):
    comments = gh(f"repos/{repo}/issues/{number}/comments?per_page=100")
    return [c for c in comments if c["user"]["login"] == me]


def find_summary_comment(repo, number, me):
    mine = [c for c in issue_comments(repo, number, me) if MARKER in c["body"]]
    return mine[-1] if mine else None


def upsert_issue_comment(repo, number, me, marker, body):
    """Edit the account's latest comment carrying the marker, or create it."""
    mine = [c for c in issue_comments(repo, number, me) if marker in c["body"]]
    if mine:
        return gh("PATCH", f"repos/{repo}/issues/comments/{mine[-1]['id']}", stdin=json.dumps({"body": body}))
    return gh("POST", f"repos/{repo}/issues/{number}/comments", stdin=json.dumps({"body": body}))


# ---------------------------------------------------------------------------
# subcommands


def cmd_review(a):
    pr, meta, comments, checks = load(a.pr), load_kv(a.meta), load(a.comments), load(a.checks)
    repo = os.environ["GITHUB_REPOSITORY"]
    number = pr["number"]
    me = current_login()
    head = pr["headRefOid"]
    ranges = changed_lines(meta["base"], meta["head"])

    # Split the comments into ones that anchor to a changed line and the rest.
    payload, unanchored = [], []
    for c in comments:
        file = c.get("file")
        line = anchor(file, c.get("line"), ranges)
        if line is None:
            unanchored.append(c)
            continue
        payload.append({"path": file, "line": line, "side": "RIGHT", "body": render_inline(c)})

    # The comment trigger listens for the configured login: the review account
    # when AGENT_BOT_LOGIN is set, the placeholder otherwise.
    trigger = os.environ.get("AGENT_BOT_LOGIN") or "rustsbi-agent"
    footer = ("\n\n---\nPosted by the agent review workflow. Re-run it from the Actions tab or "
              "with a comment " + BT + "@" + trigger + " review" + BT + ".\n")
    summary = summary_text(pr, meta, comments, checks, a.model, a.mode, len(payload))
    body = review_body(read_text(a.report), summary) + footer

    # 1. The summary comment: edited in place when it already exists.
    existing = find_summary_comment(repo, number, me)
    if existing:
        comment = gh("PATCH", f"repos/{repo}/issues/comments/{existing['id']}",
                     stdin=json.dumps({"body": body}))
    else:
        comment = gh("POST", f"repos/{repo}/issues/{number}/comments", stdin=json.dumps({"body": body}))
    post = {"summary_comment_url": comment["html_url"]}

    # 2. Inline comments: drop this account's earlier ones on the same head,
    #    then submit one review carrying the anchored comments.
    for r in gh(f"repos/{repo}/pulls/{number}/reviews?per_page=100"):
        if r["user"]["login"] != me or r.get("commit_id") != head:
            continue
        for c in gh(f"repos/{repo}/pulls/{number}/comments?per_page=100"):
            if c.get("pull_request_review_id") == r["id"] and c["user"]["login"] == me:
                gh("DELETE", f"repos/{repo}/pulls/comments/{c['id']}")
        if r["body"] and "Superseded by a later run" not in r["body"]:
            gh("PATCH", f"repos/{repo}/pulls/{number}/reviews/{r['id']}",
               stdin=json.dumps({"body": r["body"] + "\n\n_Superseded by a later run on the same head._"}))
    post["inline"], post["unanchored"] = len(payload), len(unanchored)
    if payload:
        text = ("Agent review of " + BT + head[:12] + BT + ": " + str(len(payload)) + " inline comment(s)"
                + (", " + str(len(unanchored)) + " without a changed line to anchor to (see the summary comment)"
                   if unanchored else "") + ".")
        review = gh("POST", f"repos/{repo}/pulls/{number}/reviews",
                    stdin=json.dumps({"commit_id": head, "event": "COMMENT", "body": text, "comments": payload}))
        post["review_url"] = review["html_url"]
    step_summary(post)
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(post, f, indent=2)
    print(json.dumps(post))


def cmd_blocked(a):
    pr = load(a.pr)
    try:
        checks = load(a.checks)
    except (OSError, ValueError):
        checks = {"verdict": {"overall": "error", "blocking_reason": "the checks did not produce a report"}}
    repo = os.environ["GITHUB_REPOSITORY"]
    number = pr["number"]
    me = current_login()
    verdict = verdict_of(checks)
    reason = verdict.get("blocking_reason", "the deterministic checks did not permit a review")
    head = head_of(checks, pr["headRefOid"])
    body = MARKER + "\n" + neutralise("\n".join([
        "## Agent review of " + pr["title"].strip(),
        "",
        BT + head[:12] + BT + ": the deterministic checks did not permit a model pass, "
        "so no review comments were written.",
        "",
        "**Reason.** " + neutralise(str(reason)) + " (overall: " + str(verdict.get("overall", "?")) + ")",
        "",
        "<details><summary>Checks report</summary>",
        "",
        read_text(a.report) if os.path.exists(a.report) else "(no report was written)",
        "</details>",
    ]))
    existing = find_summary_comment(repo, number, me)
    if existing:
        comment = gh("PATCH", f"repos/{repo}/issues/comments/{existing['id']}", stdin=json.dumps({"body": body}))
    else:
        comment = gh("POST", f"repos/{repo}/issues/{number}/comments", stdin=json.dumps({"body": body}))
    post = {"summary_comment_url": comment["html_url"], "blocked_reason": reason}
    step_summary(post)
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(post, f, indent=2)
    print(json.dumps(post))



# ---------------------------------------------------------------------------
# issue: a failed workflow run


def extract_json(text):
    """The first JSON object in the model's answer; a fence is tolerated."""
    text = HTML_COMMENT.sub("", text).strip()
    if text.startswith(FENCE):
        text = text.split("\n", 1)[1] if "\n" in text else ""
        if FENCE in text:
            text = text[: text.rfind(FENCE)]
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end < start:
        sys.exit("::error::the model returned no JSON object")
    try:
        return json.loads(text[start : end + 1])
    except json.JSONDecodeError as e:
        sys.exit("::error::the model returned invalid JSON: " + str(e))


def cmd_issue(a):
    run, analysis = load(a.run), extract_json(read_text(a.analysis))
    repo = os.environ["GITHUB_REPOSITORY"]
    me = gh("user")["login"]
    jobs = run["jobs"]
    mark = ISSUE_MARK + ' workflow="' + run["workflow_name"] + '" jobs="' + ",".join(jobs) + '" -->'
    for key in ("title", "summary", "cause", "fix"):
        if not str(analysis.get(key, "")).strip():
            sys.exit("::error::the analysis lacks the field " + key)
    # labels.txt is the repository's label names, comma- or newline-separated.
    known = {l.strip() for l in re.split(r"[,\n]", read_text(a.labels)) if l.strip()}
    labels = [l for l in analysis.get("labels") or [] if l in known]
    body = "\n".join([
        mark,
        "**Summary.** " + neutralise(str(analysis["summary"]).strip()),
        "",
        "**Failed run.** " + run["url"] + " on " + BT + run["head_branch"] + BT + " at "
        + BT + run["head_sha"][:12] + BT + " (" + run["workflow_name"] + "; jobs: "
        + ", ".join(BT + j + BT for j in jobs) + ").",
        "",
        "**Cause.** " + neutralise(str(analysis["cause"]).strip()),
        "",
        "**Proposed fix.** " + neutralise(str(analysis["fix"]).strip()),
        "",
        "<details><summary>Failed log (tail)</summary>",
        "",
        FENCE + "\n" + read_text(a.log).strip()[-6000:] + "\n" + FENCE,
        "</details>",
        "",
        "Opened by the agent issue workflow. The analysis and the fix are a model's "
        "proposal and need a maintainer's confirmation.",
    ])
    # One issue per (workflow, failed jobs): search by the marker text.
    query = "repo:" + repo + ' is:issue is:open "' + mark.strip("<!-> ").strip() + '" in:body'
    hits = gh("search/issues?q=" + quote(query))
    existing = None
    for item in hits.get("items", []):
        if mark in (item.get("body") or ""):
            existing = item
            break
    if existing:
        comment = ("Still failing: " + run["url"] + " at " + BT + run["head_sha"][:12] + BT + ".")
        if not any(comment in c["body"] for c in issue_comments(repo, existing["number"], me)):
            gh("POST", f"repos/{repo}/issues/{existing['number']}/comments", stdin=json.dumps({"body": comment}))
        post = {"issue_url": existing["html_url"], "action": "commented"}
    else:
        title = "[Bug]: " + str(analysis["title"]).strip()
        issue = gh("POST", f"repos/{repo}/issues",
                   stdin=json.dumps({"title": title[:256], "body": body, "labels": labels}))
        post = {"issue_url": issue["html_url"], "action": "opened"}
    step_summary(post)
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(post, f, indent=2)
    print(json.dumps(post))


# ---------------------------------------------------------------------------
# patch: a draft pull request from an issue


def cmd_patch(a):
    issue, meta = load(a.issue), load(a.meta)
    repo = os.environ["GITHUB_REPOSITORY"]
    me = gh("user")["login"]
    branch = meta["branch"]
    title = str(meta["commit_title"]).strip()
    body = "\n".join([
        PATCH_MARK,
        "Closes #" + str(issue["number"]),
        "",
        "**Why.** " + neutralise(str(meta.get("why", "")).strip()),
        "",
        "**What.** " + neutralise(str(meta.get("what", "")).strip()),
        "",
        "**Checks.** " + str(meta.get("checks", "not run")),
        "",
        "<details><summary>Checks report</summary>",
        "",
        read_text(a.checks_report).strip() if os.path.exists(a.checks_report) else "(no report was written)",
        "</details>",
        "",
        "Draft pull request generated by the agent patch workflow from #"
        + str(issue["number"]) + " (" + str(issue.get("html_url") or issue.get("url", "")) + "). The change needs a "
        "maintainer's review before it leaves draft.",
    ])
    pulls = gh(f"repos/{repo}/pulls?state=open&head={repo.split('/')[0]}:{branch}&base=main")
    if pulls:
        pr = gh("PATCH", f"repos/{repo}/pulls/{pulls[0]['number']}", stdin=json.dumps({"title": title, "body": body}))
        action = "updated"
    else:
        pr = gh("POST", f"repos/{repo}/pulls",
                stdin=json.dumps({"title": title, "head": branch, "base": "main", "body": body, "draft": True}))
        action = "opened"
    post = {"pull_request_url": pr["html_url"], "branch": branch, "action": action}
    step_summary(post)
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(post, f, indent=2)
    print(json.dumps(post))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("review")
    for name in ("pr", "meta", "comments", "report", "checks", "out", "model", "mode"):
        r.add_argument("--" + name, required=True)
    r.set_defaults(fn=cmd_review)
    b = sub.add_parser("blocked")
    for name in ("pr", "checks", "report", "out"):
        b.add_argument("--" + name, required=True)
    b.set_defaults(fn=cmd_blocked)
    i = sub.add_parser("issue")
    for name in ("run", "analysis", "log", "labels", "out"):
        i.add_argument("--" + name, required=True)
    i.set_defaults(fn=cmd_issue)
    p_ = sub.add_parser("patch")
    for name in ("issue", "meta", "checks-report", "out"):
        p_.add_argument("--" + name, required=True)
    p_.set_defaults(fn=cmd_patch)
    a = p.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
