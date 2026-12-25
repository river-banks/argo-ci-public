"""The one fake of github.sh (engine/scripts.yaml) for
tests that run a real step script (the poller's find, ci-rerun) without GitHub.

A step script does `. /ci-scripts/github.sh`. A test swaps that path for the
library built here: github.sh's network-facing functions stood in for, and the
pure ones taken from the real github.sh so they can't drift from it.

  Stood in for              Behaviour
  installation_token        prints "fixture"
  ci_login                  prints "ci-bot"
  watched_repos             prints $FAKE_REPOS, one per word; returns ${FAKE_FOUND:-0}
                            (github.sh returns 1 if repos can't be listed, 2 if a repo
                            with Checks is not visible, after printing the rest)
  gh_api                    the test's own fake of the GitHub REST API: runs `gh_api_command`
  ci_statuses REPO SHA ..   prints $FAKE_STATUSES (a JSON list; default []); if
                            $FAKE_STATUSES_SHA is set, only for that SHA, else []
  set_status R SHA S C D    appends a line to $FAKE_POSTS (read it with read_posts);
                            fails, posting nothing, while $FAKE_POST_FAILS is set
  run_priority R REF SHA    $FAKE_PRIORITY (default 1) for pull/*, else $FAKE_MAIN_PRIORITY (default 0)

  Real, from github.sh      run_tier_spec, raise_runs (by default; `real=` to choose)

Use it by building the library, writing it to a file, and giving the step
script the environment from `env()`:

    lib = library(invoke + ' --fake github api "$@"')
    path.write_text(lib)
    source = source.replace('. /ci-scripts/github.sh', '. ' + shlex.quote(str(path)))
    subprocess.run(['sh'], input=source, env={**os.environ, **env(posts_file, ...)})
"""
from pathlib import Path
import re
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / 'engine/scripts.yaml'
POST_FIELDS = ('repo', 'sha', 'state', 'context', 'description', 'link')


def real_functions(*names):
    """The real shell functions NAMES from scripts.yaml's github.sh."""
    text = yaml.safe_load(SCRIPTS.read_text())['data']['github.sh']
    return ''.join(re.search(r'^ *%s\(\) \{\n.*?^ *\}\n' % name, text, re.S | re.M).group(0) + '\n'
                   for name in names)


def library(gh_api_command, real=('run_tier_spec', 'raise_runs')):
    """The fake github.sh as shell text. GH_API_COMMAND is the body of gh_api;
    it gets the same arguments (METHOD PATH [BODY])."""
    return (
        'installation_token() { printf fixture; }\n'
        'ci_login() { printf ci-bot; }\n'
        'watched_repos() { printf "%s\\n" $FAKE_REPOS; return ${FAKE_FOUND:-0}; }\n'
        # Calls left (#54): never used up, and the repo list says nothing.
        'GH_CALLS=${GH_CALLS:-/tmp/gh-calls-fake}\n'
        'gh_calls_start() { :; }\ngh_empty() { return 1; }\ngh_skip() { return 1; }\ngh_closed() { return 1; }\n'
        'gh_note() { :; }\ngh_calls_left() { echo "{}"; }\nrepo_row() { return 1; }\n'
        'pulls_due() { moved=0; return 0; }\n'
        'gh_api() { ' + gh_api_command + '; }\n'
        'ci_statuses() { if [ -n "${FAKE_STATUSES_SHA:-}" ] && [ "$2" != "$FAKE_STATUSES_SHA" ]; then printf "[]";'
        ' else printf "%s" "${FAKE_STATUSES:-[]}"; fi; }\n'
        'set_status() { [ -z "${FAKE_POST_FAILS:-}" ] || return 1;'
        ' printf "%s\\t%s\\t%s\\t%s\\t%s\\t%s\\n" "$1" "$2" "$3" "$4" "$5" "$TARGET_URL" >>"$FAKE_POSTS"; }\n'
        'run_priority() { case "$2" in pull/*) echo "${FAKE_PRIORITY:-1}" ;; *) echo "${FAKE_MAIN_PRIORITY:-0}" ;; esac; }\n'
    ) + real_functions(*real)


def env(posts_file, repos='', statuses='[]', statuses_sha='', found=0, post_fails=False, priority=1, main_priority=0):
    """The environment variables the fake library reads."""
    return {'FAKE_POSTS': str(posts_file), 'FAKE_REPOS': repos, 'FAKE_STATUSES': statuses, 'FAKE_STATUSES_SHA': statuses_sha,
            'FAKE_FOUND': str(found), 'FAKE_POST_FAILS': '1' if post_fails else '',
            'FAKE_PRIORITY': str(priority), 'FAKE_MAIN_PRIORITY': str(main_priority)}


def read_posts(posts_file):
    """The Statuses set_status was asked to post, in order, as dicts of POST_FIELDS."""
    posts_file = Path(posts_file)
    if not posts_file.exists():
        return []
    return [dict(zip(POST_FIELDS, line.split('\t'))) for line in posts_file.read_text().splitlines()]
