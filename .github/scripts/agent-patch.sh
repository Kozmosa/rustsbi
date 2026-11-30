#!/usr/bin/env bash
# Draft a patch for one issue: pi (DeepSeek) edits the checkout, then the
# change is verified, formatted and written to a commit message file. The
# publish step (agent-patch-push.sh) commits and pushes with a token that this
# script never sees, so the model cannot leak it.
#
# Usage: agent-patch.sh <issue-number>
# Environment: GH_TOKEN (issues: read), DEEPSEEK_API_KEY, PI_MODEL, PI_THINKING,
#   RCR_PI_BIN, RCR_CLI (optional; built when missing).
set -euo pipefail

issue=$1
out="$RUNNER_TEMP/agent-patch"
rm -rf "$out"
mkdir -p "$out"
root="$(git rev-parse --show-toplevel)"
scripts="$root/.github/scripts"
skill="$root/.agents/skills/rustsbi-code-review"

[ -n "${DEEPSEEK_API_KEY:-}" ] || { echo "::error::DEEPSEEK_API_KEY is not set"; exit 1; }
[ -z "$(git status --porcelain)" ] || { echo "::error::the checkout is not clean"; exit 1; }
gh issue view "$issue" --json number,title,body,url,author,labels > "$out/issue.json"

python3 - "$out" <<'PY'
import json, os, sys
out = sys.argv[1]
issue = json.load(open(os.path.join(out, "issue.json")))
prompt = open(".github/agent/prompts/patch-draft.md", encoding="utf-8").read()
labels = ", ".join(l["name"] for l in issue["labels"])
values = {
    "TITLE": issue["title"], "AUTHOR": issue["author"]["login"],
    "LABELS": "Labels: " + labels if labels else "Labels: (none)",
    "BODY": issue["body"] or "(empty body)",
}
for key, value in values.items():
    prompt = prompt.replace("{{" + key + "}}", value)
open(os.path.join(out, "prompt.md"), "w", encoding="utf-8").write(prompt)
PY

PI_EVENTS="$out/pi-events.jsonl" "$scripts/pi-run.sh" "$out/prompt.md" read,edit,write,bash,grep,find \
  > "$out/answer.md"

# A change must exist, and it must not carry the model credential.
if [ -z "$(git status --porcelain)" ]; then
  echo "::error::the model produced no change; its answer: $(head -c 2000 "$out/answer.md")"
  exit 1
fi
if printf '%s\n' "${paths_arr[@]}" | xargs -r grep -Fl -- "$DEEPSEEK_API_KEY" 2>/dev/null | grep -q .; then
  echo "::error::the change contains the model credential; refusing to continue"
  exit 1
fi

cargo fmt --all
# Changed paths, NUL-separated so spaces and renames survive: tracked changes
# against HEAD plus untracked files, keeping only files that still exist.
changed_paths() {
  { git diff --name-only -z HEAD; git ls-files --others --exclude-standard -z; } \
    | while IFS= read -r -d '' p; do [ -e "$p" ] && printf '%s\0' "$p"; done
}
mapfile -d '' paths_arr < <(changed_paths)
paths="${paths_arr[*]}"

if [ -z "${RCR_CLI:-}" ]; then
  RCR_CLI="$skill/scripts/rustsbi-review-cli/target/release/rustsbi-review-cli"
  [ -x "$RCR_CLI" ] || cargo build --release --locked \
    --manifest-path "$skill/scripts/rustsbi-review-cli/Cargo.toml"
fi
set +e
# The raw args carry the output path as their last token (as the skill does).
"$RCR_CLI" checks "files $paths $out/patch.md" "$out/patch.md"
checks_rc=$?
set -e
echo "checks: exit $checks_rc"

python3 - "$out" "$checks_rc" <<'PY'
import json, os, re, sys
out, checks_rc = sys.argv[1], int(sys.argv[2])
answer = open(os.path.join(out, "answer.md"), encoding="utf-8").read()
answer = re.sub(r"<!--.*?-->", "", answer, flags=re.S).strip()
if answer.startswith(chr(96) * 3):
    answer = answer.split("\n", 1)[1] if "\n" in answer else ""
    answer = answer[: answer.rfind(chr(96) * 3)] if chr(96) * 3 in answer else answer
start, end = answer.find("{"), answer.rfind("}")
if start < 0 or end < start:
    sys.exit("::error::the model returned no JSON object: " + answer[:500])
try:
    meta = json.loads(answer[start : end + 1])
except json.JSONDecodeError as e:
    sys.exit("::error::the model returned invalid JSON: " + str(e))
verdict = "the deterministic checks did not complete"
try:
    report = json.load(open(os.path.join(out, "patch.md.checks.json")))
    verdict = report.get("overall", verdict)
    if not report.get("review_allowed", False):
        verdict += " (" + str(report.get("blocking_reason", "blocked")) + ")"
except (OSError, ValueError):
    pass
meta.setdefault("why", "")
meta.setdefault("what", "")
meta["checks"] = str(meta.get("checks", "(not reported)")).strip() + "; deterministic checks: " + verdict
issue = json.load(open(os.path.join(out, "issue.json")))
title = str(meta.get("commit_title", "")).strip()
if not re.match(r"^[a-z]+(\([a-z0-9_./-]+\))?!?: .{1,60}$", title) or len(title) > 72:
    fallback = re.sub(r"^\[[^\]]*\]:\s*", "", issue["title"]).rstrip(".").strip()
    title = "fix: " + fallback[: 72 - 5]
    meta["commit_title_fallback"] = True
meta["commit_title"] = title
meta["branch"] = "agent/issue-" + str(issue["number"])
json.dump(meta, open(os.path.join(out, "meta.json"), "w", encoding="utf-8"), indent=2)
body = str(meta.get("commit_body", meta.get("what", ""))).strip()
open(os.path.join(out, "commit.txt"), "w", encoding="utf-8").write(title + "\n\n" + body + "\n")
print(json.dumps({"title": title, "checks": verdict, "branch": meta["branch"]}))
PY
