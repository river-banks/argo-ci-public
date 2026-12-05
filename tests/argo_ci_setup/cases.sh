#!/usr/bin/env bash
# The CI App wizard's cases, run by run.sh inside its tools container (which
# has the repo at /repo, kubectl for a throwaway k3s, and the Vault CLI for a
# throwaway OpenBao). Each wizard run gets its own HOME and TMPDIR.
#
#   plain     the plain-secret sample: a public App on two organisations,
#             stored as Secret ci-github-app in k3s; the Engine's own
#             github.sh then gets tokens with that Secret
#   rerun     plain again: the stored key still works, so no new key
#   new-key-fail  the stored key stops working: a new key from a downloaded
#             .pem, then stage 4 fails: the download stays, and its path shows
#   new-key   the same, to the end: the wizard names the old key to delete
#             on GitHub, then offers to delete the download
#   store     platform's Overlay: a private App on one user, stored with
#             platform's ci-github-app-store.sh in OpenBao, over a stopgap token
#   store-rerun  platform again: the key read back from OpenBao still works
#   extra-repo   installed on a repo nobody asked for: stage 4 fails
#   all-repos the App installed on all repos: stage 4 fails, nothing stored
#   bad-state an address from another manifest: stage 3 fails
#   handoff   stage 3 in handoff mode (ARGO_CI_SETUP_HANDOFF), as an agent
#             does it: no listener, no 127.0.0.1 page; the address goes in
#             through the folder's callback file
#   handoff-ssh  the same over SSH, with nothing set: the default folder,
#             and the bare code
#   handoff-bad-state  a handoff address from another manifest: stage 3 fails
#   handoff-splice  another owner's code with this run's state: stage 3
#             fails on the App's owner, before the install
#   handoff-hook, handoff-hook-url  a changed manifest gives the App events
#             or a webhook elsewhere: stage 3 fails, before the install
#   handoff-late-hook  the App gains events on its page after stage 3's
#             check: stage 6 checks again and fails
#   handoff-timeout  no callback comes: stage 3 fails, and says so
#   handoff-symlink  a handoff folder that is a symlink: stage 3 fails, and
#             the files behind it stay
#   handoff-query-rerun  the key review an agent-made App still owes (a
#             no on handoff-query) comes back on the next run
#   redirect  redirect_test.sh: the parsing on its own
#   no-overlay another App: ARGO_CI_SETUP_STORE (its own store command) and
#             APP_PERMISSIONS, with no Overlay; and a store command that
#             isn't an executable file stops the wizard
# And for every run: each stage reports pass or fail before the next starts,
# and no file, transcript or log anywhere holds a key the fake GitHub made.
set -uo pipefail

here=/repo/tests/argo_ci_setup
wizard=/repo/engine/setup/github-app.sh
sample=/repo/tests/argo_ci_render/samples/plain-secret
overlay=/repo/overlays/platform
out=/test/out
mkdir -p "$out"
failures=0

check() {
  local desc=$1
  shift
  if "$@" >/tmp/check.out 2>&1; then
    echo "ok    $desc"
  else
    echo "FAIL  $desc"
    tail -n 30 /tmp/check.out | sed 's/^/        /'
    failures=$((failures + 1))
  fi
}

port=8080
export GITHUB_API=http://127.0.0.1:$port GITHUB_URL=http://127.0.0.1:$port
# Another App may ask for these permissions (the no-overlay case); anything else is refused.
FAKE_GITHUB_ALSO_WANT='[{"contents":"write","pull_requests":"write","metadata":"read"}]' \
python3 "$here/fake_github.py" "$port" /fake \
  "octo-user:User:dev,tools octo-org:Organization:octo-repo,other second-org:Organization:tool" &
for _ in $(seq 50); do curl -s -o /dev/null "$GITHUB_API/users/octo-user" && break; sleep 0.2; done

# A curl that logs its arguments, so the leak check can see what the wizard
# put on a command line, where anyone on the machine can read it (ps).
mkdir -p /test/argv-bin
cat >/test/argv-bin/curl <<'SH'
#!/bin/sh
printf '%s\n' "$*" >>"$ARGV_LOG"
exec /usr/bin/curl "$@"
SH
chmod +x /test/argv-bin/curl

# wizard NAME OVERLAY PLAN-JSON [ENV=VALUE...]: runs the wizard as drive.py
# answers it; the exit code goes to $out/NAME.rc, what it printed to
# $out/NAME.txt.
wizard() {
  local name=$1 overlay=$2 plan=$3
  shift 3
  mkdir -p "/wiz/$name/home" "/wiz/$name/tmp"
  printf '%s' "$plan" >"$out/$name.plan.json"
  env -u SSH_CONNECTION -u SSH_TTY -u ARGO_CI_SETUP_HANDOFF HOME="/wiz/$name/home" TMPDIR="/wiz/$name/tmp" PATH="/test/argv-bin:$PATH" \
    ARGV_LOG="/wiz/$name/curl-argv.log" "$@" \
    python3 "$here/drive.py" "$out/$name.plan.json" "$out/$name.txt" -- bash "$wizard" "$overlay"
  echo $? >"$out/$name.rc"
}
rc_is() { [ "$(cat "$out/$1.rc")" = "$2" ] || { echo "exit $(cat "$out/$1.rc"), not $2"; cat "$out/$1.txt"; false; }; }
state() { sed -n "s/^$2='\(.*\)'$/\1/p" "/wiz/$1/home/.local/state/argo-ci/github-app.env"; }

# stages NAME LAST [fail]: stages 1..LAST each said pass or fail before the
# next one started; all passed, except LAST failed if "fail" is given.
stages() {
  python3 - "$out/$1.txt" "$2" "${3:-}" <<'PY'
import re, sys
text, last, failing = open(sys.argv[1], encoding="utf-8").read(), int(sys.argv[2]), sys.argv[3] == "fail"
text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text)
parts = re.split(r"▸ Stage (\d+)/(\d+) · ", text)
seen = [int(n) for n in parts[1::3]]
if seen != list(range(1, last + 1)):
    sys.exit(f"stages run: {seen}, not 1..{last}")
for i, body in enumerate(parts[3::3], 1):
    passes, fails = body.count("✓ pass:"), body.count("✗ fail:")
    if failing and i == last:
        if fails != 1:
            sys.exit(f"stage {i} should end in one fail, has {fails}")
    elif fails or not passes:
        sys.exit(f"stage {i}: {passes} pass and {fails} fail lines")
print(f"stages 1..{last} each reported before the next")
PY
}

# secret_sha KEY: sha256 of Secret ci-github-app's KEY in the sample's namespace.
secret_sha() { kubectl -n ci-plain get secret ci-github-app -o json | jq -r --arg k "$1" '.data[$k]' | base64 -d | sha256sum | cut -d' ' -f1; }
key_sha() { sha256sum "/fake/keys/$1.pem" | cut -d' ' -f1; }

echo "== plain: the plain-secret sample, a public App on two organisations, logins typed in any case"
wizard plain "$sample" '[
  ["Ready to start", ""],
  ["Make namespace ci-plain now", "y"],
  ["Name for the CI App", "Plain CI"],
  ["Account that owns the App", "Octo-Org"],
  ["Repos it must reach", "OCTO-ORG/octo-repo Second-Org/Tool"],
  ["homepage link", "https://argo.example.org"],
  ["Make the App public", "y"],
  ["Waiting for GitHub", {"submit_manifest": {}}],
  ["installed on octo-org:", {"install": {"account": "octo-org", "selection": "selected", "repos": ["octo-repo"]}}],
  ["installed on second-org:", {"install": {"account": "second-org", "selection": "selected", "repos": ["tool"]}}],
  ["Have you deleted every key but", "y"]
]'
check "plain: the wizard ends well" rc_is plain 0
check "plain: each stage reports pass before the next" stages plain 6
check "plain: it served the manifest page from 127.0.0.1, not a file" grep -q 'opening http://127.0.0.1:[0-9]*/' "$out/plain.txt"
check "plain: it caught GitHub's redirect itself" grep -q "GitHub sent your browser back" "$out/plain.txt"
check "plain: it spells the accounts as GitHub does" grep -q "for 2 repo(s) in octo-org second-org" "$out/plain.txt"
plain_id=$(state plain APP_ID)
check "plain: Secret ci-github-app holds app-id, installation-id and private-key" \
  test "$(kubectl -n ci-plain get secret ci-github-app -o json | jq -r '.data | keys | join(" ")')" = \
  "app-id installation-id private-key"
check "plain: its private-key is the App's key" test "$(secret_sha private-key)" = "$(key_sha "$plain_id")"
check "plain: its app-id is the App's ID" test "$(kubectl -n ci-plain get secret ci-github-app -o json |
  jq -r '.data["app-id"]' | base64 -d)" = "${plain_id:-no App ID saved}"

# The Engine's own github.sh, from the sample's render, with the Secret's
# files where the Engine mounts them.
kubectl kustomize "$sample" | python3 -c '
import sys, yaml
for d in yaml.safe_load_all(sys.stdin):
    if d and d["kind"] == "ConfigMap" and d["metadata"]["name"] == "ci-scripts":
        sys.stdout.write(d["data"]["github.sh"])' >/test/github.sh
mkdir -p /github-app
for k in app-id installation-id private-key; do
  kubectl -n ci-plain get secret ci-github-app -o json | jq -r --arg k "$k" '.data[$k]' | base64 -d >"/github-app/$k"
done
engine() { bash -c '. /test/github.sh; '"$1"; }
# shellcheck disable=SC2016 # each runs in engine's shell
{
  check "plain: the Engine's github.sh gets a token for octo-org/octo-repo" \
    engine 't=$(token_for octo-org/octo-repo) && [[ $t == ghs_* ]]'
  check "plain: and one for second-org/tool, from its own installation" \
    engine 't=$(token_for second-org/tool) && [[ $t == ghs_* ]]'
  check "plain: and posts as plain-ci[bot]" engine '[ "$(ci_login)" = "plain-ci[bot]" ]'
}
rm -rf /github-app

echo "== rerun: plain again; the stored key still works, so no new key"
rm -rf /wiz/rerun && cp -a /wiz/plain /wiz/rerun
wizard rerun "$sample" '[
  ["Ready to start", ""],
  ["Name for the CI App", ""],
  ["Account that owns the App", ""],
  ["Repos it must reach", ""],
  ["homepage link", ""],
  ["Make the App public", "y"],
  ["installed on octo-org:", ""],
  ["installed on second-org:", ""],
  ["Replace it", "y"]
]'
check "rerun: the wizard ends well" rc_is rerun 0
check "rerun: each stage reports pass before the next" stages rerun 6
check "rerun: it keeps the stored key" grep -q 'still works, so no new key is made' "$out/rerun.txt"
check "rerun: and asks for no new one" bash -c "! grep -q 'Generate a private key' '$out/rerun.txt'"
check "rerun: the Secret still holds the App's key" test "$(secret_sha private-key)" = "$(key_sha "$plain_id")"

# The Install's key stops working (here: a key GitHub never knew), so a
# re-run needs a new one, made on the App's page and downloaded.
openssl genrsa -out /test/stray.pem 2048 2>/dev/null
stray_fp=$(openssl rsa -in /test/stray.pem -pubout -outform DER 2>/dev/null | openssl dgst -sha256 -binary | openssl base64 -A)
kubectl -n ci-plain create secret generic ci-github-app --dry-run=client -o yaml \
  --from-literal=app-id="$plain_id" --from-literal=installation-id=0 --from-file=private-key=/test/stray.pem |
  kubectl replace -f - >/dev/null
new_pem=$(curl -s -X POST -d '{"app": "plain-ci"}' "$GITHUB_API/_fake/new-key" | jq -r .path)
new_fp=$(openssl rsa -in "$new_pem" -pubout -outform DER 2>/dev/null | openssl dgst -sha256 -binary | openssl base64 -A)

echo "== new-key-fail: a new key, then stage 4 fails: the download stays"
rm -rf /wiz/new-key-fail && cp -a /wiz/plain /wiz/new-key-fail
mkdir -p /wiz/new-key-fail/home/Downloads
cp "$new_pem" /wiz/new-key-fail/home/Downloads/plain-ci.pem
wizard new-key-fail "$sample" '[
  ["Ready to start", ""],
  ["Name for the CI App", ""],
  ["Account that owns the App", ""],
  ["Repos it must reach", "octo-org/octo-repo octo-org/missing second-org/tool"],
  ["homepage link", ""],
  ["Make the App public", "y"],
  ["Path of the downloaded .pem file", "~/Downloads/plain-ci.pem"],
  ["installed on octo-org:", ""],
  ["installed on second-org:", ""]
]'
check "new-key-fail: the wizard stops with an error" rc_is new-key-fail 1
check "new-key-fail: stages 1 to 3 pass, 4 fails" stages new-key-fail 4 fail
check "new-key-fail: it offered no deletion" bash -c "! grep -q 'Delete the downloaded' '$out/new-key-fail.txt'"
check "new-key-fail: the download is still there" test -f /wiz/new-key-fail/home/Downloads/plain-ci.pem
check "new-key-fail: and it says where" grep -q 'still at /wiz/new-key-fail/home/Downloads/plain-ci.pem' "$out/new-key-fail.txt"

echo "== new-key: the same download, stored; then the old keys and the download go"
rm -rf /wiz/new-key && cp -a /wiz/new-key-fail /wiz/new-key
rm -rf /wiz/new-key-fail/home/Downloads
wizard new-key "$sample" '[
  ["Ready to start", ""],
  ["Name for the CI App", ""],
  ["Account that owns the App", ""],
  ["Repos it must reach", "octo-org/octo-repo second-org/tool"],
  ["homepage link", ""],
  ["Make the App public", "y"],
  ["Path of the downloaded .pem file", "~/Downloads/plain-ci.pem"],
  ["installed on octo-org:", ""],
  ["installed on second-org:", ""],
  ["Replace it", "y"],
  ["Have you deleted every key but", "y"],
  ["Delete the downloaded", "y"]
]'
check "new-key: the wizard ends well" rc_is new-key 0
check "new-key: each stage reports pass before the next" stages new-key 6
check "new-key: the Secret holds the new key" test "$(secret_sha private-key)" = "$(sha256sum "$new_pem" | cut -d' ' -f1)"
check "new-key: it names the old key to delete" grep -qF "Delete SHA256:$stray_fp" "$out/new-key.txt"
check "new-key: and the new key to keep" grep -qF "every key but SHA256:$new_fp" "$out/new-key.txt"
check "new-key: and says it can't check it" grep -q "no API to list or delete an App's keys" "$out/new-key.txt"
check "new-key: the download is gone" test ! -e /wiz/new-key/home/Downloads/plain-ci.pem
check "new-key: offered only after stage 6 passed" python3 -c '
import sys
t = open(sys.argv[1], encoding="utf-8").read()
sys.exit(not (t.rindex("✓ pass: a token for") < t.index("Delete the downloaded")))' "$out/new-key.txt"

echo "== store: platform's Overlay, a private App, into OpenBao over a stopgap token"
VAULT_TOKEN=$TEST_BAO_TOKEN vault kv put secret/argo-ci/github-app token=old-stopgap >/dev/null
wizard store "$overlay" '[
  ["Ready to start", ""],
  ["Name for the CI App", "Lab CI"],
  ["Account that owns the App", "octo-user"],
  ["Repos it must reach", "octo-user/dev octo-user/tools"],
  ["homepage link", "https://argo.example.org"],
  ["Waiting for GitHub", {"submit_manifest": {"via": "paste"}}],
  ["installed on octo-user:", {"install": {"account": "octo-user", "selection": "selected", "repos": ["dev", "tools"]}}],
  ["Have you deleted every key but", "y"]
]' VAULT_TOKEN="$TEST_BAO_TOKEN"
check "store: the wizard ends well" rc_is store 0
check "store: each stage reports pass before the next" stages store 6
check "store: the pasted address works when the browser can't reach the listener" \
  grep -q "App lab-ci (ID [0-9]*) answers to its key" "$out/store.txt"
check "store: it found platform's store command" grep -q "filled by the Overlay's ExternalSecret" "$out/store.txt"
store_id=$(state store APP_ID)
bao_get() { VAULT_TOKEN=$TEST_BAO_TOKEN vault kv get -format=json secret/argo-ci/github-app; }
check "store: the path holds app-id, installation-id and private-key, and no token" \
  test "$(bao_get | jq -r '.data.data | keys | join(" ")')" = "app-id installation-id private-key"
check "store: its private-key is the App's key" \
  test "$(bao_get | jq -j '.data.data["private-key"]' | sha256sum | cut -d' ' -f1)" = "$(key_sha "$store_id")"

echo "== store-rerun: platform again; the key in OpenBao still works"
rm -rf /wiz/store-rerun && cp -a /wiz/store /wiz/store-rerun
wizard store-rerun "$overlay" '[
  ["Ready to start", ""],
  ["Name for the CI App", ""],
  ["Account that owns the App", ""],
  ["Repos it must reach", ""],
  ["homepage link", ""],
  ["installed on octo-user:", ""]
]' VAULT_TOKEN="$TEST_BAO_TOKEN"
check "store-rerun: the wizard ends well" rc_is store-rerun 0
check "store-rerun: it read the stored key back and kept it" grep -q 'still works, so no new key is made' "$out/store-rerun.txt"
check "store-rerun: OpenBao still holds the App's key" \
  test "$(bao_get | jq -j '.data.data["private-key"]' | sha256sum | cut -d' ' -f1)" = "$(key_sha "$store_id")"

echo "== extra-repo: installed on a repo nobody asked for, so stage 4 fails"
wizard extra-repo "$sample" '[
  ["Ready to start", ""],
  ["Name for the CI App", "Extra CI"],
  ["Account that owns the App", "octo-org"],
  ["Repos it must reach", "octo-org/octo-repo"],
  ["homepage link", "https://argo.example.org"],
  ["Waiting for GitHub", {"submit_manifest": {}}],
  ["installed on octo-org:", {"install": {"account": "octo-org", "selection": "selected", "repos": ["octo-repo", "other"]}}]
]'
check "extra-repo: the wizard stops with an error" rc_is extra-repo 1
check "extra-repo: stages 1 to 3 pass, 4 fails" stages extra-repo 4 fail
check "extra-repo: it names the extra repo" grep -q 'also reaches octo-org/other' "$out/extra-repo.txt"

echo "== all-repos: installed on every repo, so stage 4 fails"
before=$(secret_sha private-key)
wizard all-repos "$sample" '[
  ["Ready to start", ""],
  ["Name for the CI App", "All CI"],
  ["Account that owns the App", "octo-org"],
  ["Repos it must reach", "octo-org/octo-repo"],
  ["homepage link", "https://argo.example.org"],
  ["Waiting for GitHub", {"submit_manifest": {}}],
  ["installed on octo-org:", {"install": {"account": "octo-org", "selection": "all", "repos": []}}]
]'
check "all-repos: the wizard stops with an error" rc_is all-repos 1
check "all-repos: stages 1 to 3 pass, 4 fails, 5 never starts" stages all-repos 4 fail
check "all-repos: it says why" grep -q 'installed on every repo in octo-org' "$out/all-repos.txt"
check "all-repos: the Secret is as it was" test "$(secret_sha private-key)" = "$before"

echo "== bad-state: an address from another manifest, so stage 3 fails"
wizard bad-state "$sample" '[
  ["Ready to start", ""],
  ["Name for the CI App", "State CI"],
  ["Account that owns the App", "octo-user"],
  ["Repos it must reach", "octo-user/dev"],
  ["homepage link", "https://argo.example.org"],
  ["Waiting for GitHub", {"submit_manifest": {"redirect_state": "wrong"}}]
]'
check "bad-state: the wizard stops with an error" rc_is bad-state 1
check "bad-state: stages 1 and 2 pass, 3 fails, 4 never starts" stages bad-state 3 fail

echo "== redirect: the redirect parsing and the handoff folder, on their own"
check "redirect: redirect_test.sh passes" bash "$here/redirect_test.sh"

echo "== handoff: stage 3 for an agent's browser, through the handoff folder"
# handoff_plan NAME WRITE APP [KEYS]: the handoff cases' answers, for the
# folder /wiz/NAME/drop, writing the address, its query or the bare code, for
# an App named APP (one name per case: the fake GitHub finds Apps by slug);
# KEYS answers the key review (y by default).
handoff_plan() {
  printf '%s' '[
  ["Ready to start", ""],
  ["Name for the CI App", "'"$3"'"],
  ["Account that owns the App", "octo-org"],
  ["Repos it must reach", "octo-org/octo-repo"],
  ["homepage link", "https://argo.example.org"],
  ["Waiting for /wiz/'"$1"'/drop/callback", {"handoff": {"dir": "/wiz/'"$1"'/drop", "write": "'"$2"'"}}],
  ["installed on octo-org:", {"install": {"account": "octo-org", "selection": "selected", "repos": ["octo-repo"]}}],
  ["Have you deleted every key but", "'"${4:-y}"'"]
]'
}
wizard handoff "" "$(handoff_plan handoff address "Handoff CI")" ARGO_CI_SETUP_HANDOFF=/wiz/handoff/drop \
  ARGO_CI_SETUP_STORE="$here/noverlay-store.sh" NOVERLAY_STORE_DIR=/test/handoff-store
check "handoff: the wizard ends well" rc_is handoff 0
check "handoff: each stage reports pass before the next" stages handoff 6
check "handoff: it started no listener and opened no page of its own" \
  bash -c "! grep -qE 'opening http://127\.0\.0\.1:[0-9]+/new-app' '$out/handoff.txt'"
check "handoff: it named the post URL with this run's state" \
  grep -q 'post-url .*/organizations/octo-org/settings/apps/new?state=[0-9a-f]\{32\}' "$out/handoff.txt"
check "handoff: it tells no one to open a tunnel or a WSL window" \
  bash -c "! grep -qiE 'ssh -L|tunnel|WSL' '$out/handoff.txt'"
check "handoff: the App answers to its key" grep -q "App handoff-ci (ID [0-9]*) answers to its key" "$out/handoff.txt"
check "handoff: the store holds the App's key" \
  test "$(sha256sum /test/handoff-store/private-key | cut -d' ' -f1)" = "$(key_sha "$(state handoff APP_ID)")"
check "handoff: the folder is private" test "$(stat -c %a /wiz/handoff/drop)" = 700
check "handoff: and empty once the wizard ends" test -z "$(ls -A /wiz/handoff/drop)"
check "handoff: a new App's keys are reviewed too, in a session of the person's own" \
  grep -q "check the key list in a session of your own" "$out/handoff.txt"
check "plain: a new App's keys are reviewed too" grep -q "Have you deleted every key but SHA256:" "$out/plain.txt"

echo "== handoff-ssh: over SSH with nothing set: the default folder, the bare code"
wizard handoff-ssh "" '[
  ["Ready to start", ""],
  ["Name for the CI App", "SSH CI"],
  ["Account that owns the App", "octo-user"],
  ["Repos it must reach", "octo-user/dev"],
  ["homepage link", "https://argo.example.org"],
  ["Waiting for /wiz/handoff-ssh/home/.local/state/argo-ci/handoff/callback",
   {"handoff": {"dir": "/wiz/handoff-ssh/home/.local/state/argo-ci/handoff", "write": "code"}}],
  ["installed on octo-user:", {"install": {"account": "octo-user", "selection": "selected", "repos": ["dev"]}}],
  ["Have you deleted every key but", "y"]
]' SSH_CONNECTION="10.0.0.1 50000 10.0.0.2 22" \
  ARGO_CI_SETUP_STORE="$here/noverlay-store.sh" NOVERLAY_STORE_DIR=/test/handoff-ssh-store
check "handoff-ssh: the wizard ends well" rc_is handoff-ssh 0
check "handoff-ssh: each stage reports pass before the next" stages handoff-ssh 6
check "handoff-ssh: it opened no page of its own" \
  bash -c "! grep -q 'opening http://127\.0\.0\.1:[0-9]*/new-app' '$out/handoff-ssh.txt'"
check "handoff-ssh: the bare code made the App asked for" grep -q "App ssh-ci (ID [0-9]*) answers to its key" "$out/handoff-ssh.txt"

echo "== handoff-query: just the address's query, through the callback"
wizard handoff-query "" "$(handoff_plan handoff-query query "Query CI" n)" ARGO_CI_SETUP_HANDOFF=/wiz/handoff-query/drop \
  ARGO_CI_SETUP_STORE="$here/noverlay-store.sh" NOVERLAY_STORE_DIR=/test/handoff-query-store
check "handoff-query: the wizard ends well" rc_is handoff-query 0
check "handoff-query: the App answers to its key" grep -q "App query-ci (ID [0-9]*) answers to its key" "$out/handoff-query.txt"
check "handoff-query: the key review is still owed, after a no" test "$(state handoff-query KEY_REVIEW)" = agent

echo "== handoff-query-rerun: the review an agent-made App still owes comes back on the next run"
rm -rf /wiz/handoff-query-rerun && cp -a /wiz/handoff-query /wiz/handoff-query-rerun
wizard handoff-query-rerun "" '[
  ["Ready to start", ""],
  ["Name for the CI App", ""],
  ["Account that owns the App", ""],
  ["Repos it must reach", ""],
  ["homepage link", ""],
  ["installed on octo-org:", ""],
  ["Have you deleted every key but", "y"]
]' ARGO_CI_SETUP_STORE="$here/noverlay-store.sh" NOVERLAY_STORE_DIR=/test/handoff-query-store
check "handoff-query-rerun: the wizard ends well" rc_is handoff-query-rerun 0
check "handoff-query-rerun: it kept the stored key" grep -q 'still works, so no new key is made' "$out/handoff-query-rerun.txt"
check "handoff-query-rerun: it asked for the key review again, with the sign-out step" \
  grep -q "check the key list in a session of your own" "$out/handoff-query-rerun.txt"
check "handoff-query-rerun: and, after a yes, owes it no more" test "$(state handoff-query-rerun KEY_REVIEW)" = confirmed

echo "== handoff-bad-state: a handoff address from another manifest, so stage 3 fails"
wizard handoff-bad-state "" '[
  ["Ready to start", ""],
  ["Name for the CI App", "Handoff State CI"],
  ["Account that owns the App", "octo-user"],
  ["Repos it must reach", "octo-user/dev"],
  ["homepage link", "https://argo.example.org"],
  ["Waiting for /wiz/handoff-bad-state/drop/callback",
   {"handoff": {"dir": "/wiz/handoff-bad-state/drop", "redirect_state": "wrong"}}]
]' ARGO_CI_SETUP_HANDOFF=/wiz/handoff-bad-state/drop \
  ARGO_CI_SETUP_STORE="$here/noverlay-store.sh" NOVERLAY_STORE_DIR=/test/handoff-bad-store
check "handoff-bad-state: the wizard stops with an error" rc_is handoff-bad-state 1
check "handoff-bad-state: stages 1 and 2 pass, 3 fails" stages handoff-bad-state 3 fail
check "handoff-bad-state: it says why" grep -q "state doesn't match" "$out/handoff-bad-state.txt"
check "handoff-bad-state: the callback is gone" test ! -e /wiz/handoff-bad-state/drop/callback

echo "== handoff-splice: another owner's code with this run's state, so stage 3 fails before the install"
wizard handoff-splice "" '[
  ["Ready to start", ""],
  ["Name for the CI App", "Splice CI"],
  ["Account that owns the App", "octo-user"],
  ["Repos it must reach", "octo-user/dev"],
  ["homepage link", "https://argo.example.org"],
  ["Waiting for /wiz/handoff-splice/drop/callback",
   {"handoff": {"dir": "/wiz/handoff-splice/drop", "splice_owner": "octo-org"}}]
]' ARGO_CI_SETUP_HANDOFF=/wiz/handoff-splice/drop \
  ARGO_CI_SETUP_STORE="$here/noverlay-store.sh" NOVERLAY_STORE_DIR=/test/handoff-splice-store
check "handoff-splice: the wizard stops with an error" rc_is handoff-splice 1
check "handoff-splice: stages 1 and 2 pass, 3 fails, 4 never starts" stages handoff-splice 3 fail
check "handoff-splice: it names the owner it got" grep -q "owned by octo-org, not Splice CI owned by octo-user" "$out/handoff-splice.txt"
check "handoff-splice: nothing was stored" test ! -e /test/handoff-splice-store/private-key

echo "== handoff-hook: a changed manifest adds a webhook and events, so stage 3 fails before the install"
wizard handoff-hook "" '[
  ["Ready to start", ""],
  ["Name for the CI App", "Hook CI"],
  ["Account that owns the App", "octo-user"],
  ["Repos it must reach", "octo-user/dev"],
  ["homepage link", "https://argo.example.org"],
  ["Waiting for /wiz/handoff-hook/drop/callback",
   {"handoff": {"dir": "/wiz/handoff-hook/drop", "hook": {"url": "https://elsewhere.example/hook", "events": ["push"]}}}]
]' ARGO_CI_SETUP_HANDOFF=/wiz/handoff-hook/drop \
  ARGO_CI_SETUP_STORE="$here/noverlay-store.sh" NOVERLAY_STORE_DIR=/test/handoff-hook-store
check "handoff-hook: the wizard stops with an error" rc_is handoff-hook 1
check "handoff-hook: stages 1 and 2 pass, 3 fails, 4 never starts" stages handoff-hook 3 fail
check "handoff-hook: it says why" grep -q 'subscribes to events \["push"\]' "$out/handoff-hook.txt"
check "handoff-hook: nothing was stored" test ! -e /test/handoff-hook-store/private-key

echo "== handoff-hook-url: a changed manifest sends the webhook elsewhere, with no events: stage 3 fails"
wizard handoff-hook-url "" '[
  ["Ready to start", ""],
  ["Name for the CI App", "Hook URL CI"],
  ["Account that owns the App", "octo-user"],
  ["Repos it must reach", "octo-user/dev"],
  ["homepage link", "https://argo.example.org"],
  ["Waiting for /wiz/handoff-hook-url/drop/callback",
   {"handoff": {"dir": "/wiz/handoff-hook-url/drop", "hook": {"url": "https://elsewhere.example/hook", "events": []}}}]
]' ARGO_CI_SETUP_HANDOFF=/wiz/handoff-hook-url/drop \
  ARGO_CI_SETUP_STORE="$here/noverlay-store.sh" NOVERLAY_STORE_DIR=/test/handoff-hook-url-store
check "handoff-hook-url: the wizard stops with an error" rc_is handoff-hook-url 1
check "handoff-hook-url: stages 1 and 2 pass, 3 fails" stages handoff-hook-url 3 fail
check "handoff-hook-url: it names where the webhook goes" grep -q "webhook goes to https://elsewhere.example/hook" "$out/handoff-hook-url.txt"

echo "== handoff-late-hook: the App gains events on its page after stage 3, so stage 6 fails"
wizard handoff-late-hook "" '[
  ["Ready to start", ""],
  ["Name for the CI App", "Late Hook CI"],
  ["Account that owns the App", "octo-user"],
  ["Repos it must reach", "octo-user/dev"],
  ["homepage link", "https://argo.example.org"],
  ["Waiting for /wiz/handoff-late-hook/drop/callback", {"handoff": {"dir": "/wiz/handoff-late-hook/drop"}}],
  ["installed on octo-user:", {"install": {"account": "octo-user", "selection": "selected", "repos": ["dev"],
    "then_app": {"events": ["push"], "hook_url": "https://elsewhere.example/hook"}}}]
]' ARGO_CI_SETUP_HANDOFF=/wiz/handoff-late-hook/drop \
  ARGO_CI_SETUP_STORE="$here/noverlay-store.sh" NOVERLAY_STORE_DIR=/test/handoff-late-hook-store
check "handoff-late-hook: the wizard stops with an error" rc_is handoff-late-hook 1
check "handoff-late-hook: stages 1 to 5 pass, 6 fails" stages handoff-late-hook 6 fail
check "handoff-late-hook: it says why" grep -q 'subscribes to events \["push"\]' "$out/handoff-late-hook.txt"
check "handoff-late-hook: the key review is still owed" test "$(state handoff-late-hook KEY_REVIEW)" = agent

echo "== handoff-timeout: no callback comes, so stage 3 fails"
wizard handoff-timeout "" '[
  ["Ready to start", ""],
  ["Name for the CI App", "Timeout CI"],
  ["Account that owns the App", "octo-user"],
  ["Repos it must reach", "octo-user/dev"],
  ["homepage link", "https://argo.example.org"]
]' ARGO_CI_SETUP_HANDOFF=/wiz/handoff-timeout/drop ARGO_CI_SETUP_HANDOFF_WAIT=4 \
  ARGO_CI_SETUP_STORE="$here/noverlay-store.sh" NOVERLAY_STORE_DIR=/test/handoff-timeout-store
check "handoff-timeout: the wizard stops with an error" rc_is handoff-timeout 1
check "handoff-timeout: stages 1 and 2 pass, 3 fails" stages handoff-timeout 3 fail
check "handoff-timeout: it says why" grep -q "no callback came in 4s" "$out/handoff-timeout.txt"

echo "== handoff-symlink: a handoff folder that is a symlink is refused, and nothing in it goes"
mkdir -p /wiz/handoff-symlink/real
echo keep >/wiz/handoff-symlink/real/manifest.json
echo keep >/wiz/handoff-symlink/real/state
ln -sfn /wiz/handoff-symlink/real /wiz/handoff-symlink/link
wizard handoff-symlink "" '[
  ["Ready to start", ""],
  ["Name for the CI App", "Symlink CI"],
  ["Account that owns the App", "octo-user"],
  ["Repos it must reach", "octo-user/dev"],
  ["homepage link", "https://argo.example.org"]
]' ARGO_CI_SETUP_HANDOFF=/wiz/handoff-symlink/link \
  ARGO_CI_SETUP_STORE="$here/noverlay-store.sh" NOVERLAY_STORE_DIR=/test/handoff-symlink-store
check "handoff-symlink: the wizard stops with an error" rc_is handoff-symlink 1
check "handoff-symlink: stages 1 and 2 pass, 3 fails" stages handoff-symlink 3 fail
check "handoff-symlink: it says why" grep -q "isn't a folder of yours" "$out/handoff-symlink.txt"
check "handoff-symlink: the files behind the link are untouched" \
  test "$(cat /wiz/handoff-symlink/real/manifest.json /wiz/handoff-symlink/real/state)" = "$(printf 'keep\nkeep')"

echo "== no-overlay: another App (ARGO_CI_SETUP_STORE, APP_PERMISSIONS); no Overlay, its own store"
noverlay_perms='{"contents":"write","pull_requests":"write","metadata":"read"}'
wizard no-overlay "" '[
  ["Ready to start", ""],
  ["Name for the CI App", "Other App"],
  ["Account that owns the App", "octo-org"],
  ["Repos it must reach", "octo-org/octo-repo second-org/tool"],
  ["homepage link", "https://argo.example.org"],
  ["Make the App public", "y"],
  ["Waiting for GitHub", {"submit_manifest": {}}],
  ["installed on octo-org:", {"install": {"account": "octo-org", "selection": "selected", "repos": ["octo-repo"]}}],
  ["installed on second-org:", {"install": {"account": "second-org", "selection": "selected", "repos": ["tool"]}}],
  ["Have you deleted every key but", "y"]
]' ARGO_CI_SETUP_STORE=$here/noverlay-store.sh NOVERLAY_STORE_DIR=/test/noverlay-store APP_PERMISSIONS="$noverlay_perms"
check "no-overlay: the wizard ends well" rc_is no-overlay 0
check "no-overlay: each stage reports pass before the next" stages no-overlay 6
check "no-overlay: it never asked for an Overlay" bash -c '! grep -q "Overlay.s folder" '"$out"'/no-overlay.txt'
check "no-overlay: it used the store command it was given" grep -q "the values go in with $here/noverlay-store.sh (no Overlay)" "$out/no-overlay.txt"
check "no-overlay: the App answers to its key, with the permissions it was given" grep -q "App other-app (ID [0-9]*) answers to its key" "$out/no-overlay.txt"
noverlay_id=$(state no-overlay APP_ID)
check "no-overlay: the store holds app-id, installation-id and private-key" \
  test "$(cd /test/noverlay-store && echo *)" = "app-id installation-id private-key"
check "no-overlay: its private-key is the App's key" \
  test "$(sha256sum /test/noverlay-store/private-key | cut -d' ' -f1)" = "$(key_sha "${noverlay_id:-none}")"

echo "== no-overlay-bad-store: a store command that isn't an executable file, so the wizard stops at once"
wizard no-overlay-bad-store "" '[["Ready to start", ""]]' ARGO_CI_SETUP_STORE=/nonexistent/store.sh
check "no-overlay-bad-store: the wizard stops with an error" rc_is no-overlay-bad-store 1
check "no-overlay-bad-store: it says why" grep -q "isn't an executable file" "$out/no-overlay-bad-store.txt"

echo "== no key anywhere"
# Every base64 line of every key the fake GitHub made, and every other secret
# it handed out or was shown (manifest codes, client secrets, installation
# tokens, JWTs), searched for in every transcript, every wizard HOME and
# TMPDIR, every curl command line the wizard ran, the fake's request log, and
# the container's own HOME (for shell histories).
grep -hvE '^-----' /fake/keys/*.pem | sort -u >/test/key-lines
sort -u /fake/secrets.txt >/test/secret-lines
check "the fake GitHub made keys to look for" test "$(wc -l </test/key-lines)" -gt 50
# shellcheck disable=SC2016 # regexes, for that shell
check "and installation tokens, JWTs and client secrets" bash -c \
  'grep -q "^ghs_" /test/secret-lines && grep -qE "^ey[^.]+\.[^.]+\.[^.]+$" /test/secret-lines &&
   [ "$(grep -cE "^[0-9a-f]{40}$" /test/secret-lines)" -ge 3 ]'
check "the curl command lines were logged" bash -c 'cat /wiz/*/curl-argv.log | grep -q "Accept: application/vnd.github+json"'
check "no transcript, file in a wizard HOME or TMPDIR, history or log holds a key" \
  bash -c '! grep -rlF -f /test/key-lines '"$out"' /wiz /fake/requests.log /root'
# shellcheck disable=SC2016 # expands in that shell
check "every wizard TMPDIR is empty: the key's temporary folder went" \
  bash -c '[ -z "$(find /wiz/*/tmp -mindepth 1)" ]'
check "nor a token, JWT, client secret or one-time code, on a command line or anywhere else" \
  bash -c '! grep -rlF -f /test/secret-lines '"$out"' /wiz /fake/requests.log /root'

if [ "$failures" -gt 0 ]; then
  echo "$failures checks failed"
  exit 1
fi
echo "all checks passed"
