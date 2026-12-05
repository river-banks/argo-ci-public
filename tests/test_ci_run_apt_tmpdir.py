"""ci_run's CI_APT step must run apt with a TMPDIR off the /ci share.

In a vm check /ci is the VM's 9p scratch share. A file the _apt user makes
there shows up owned by the host user, so apt's gpgv method cannot read back
the temp files it splits each InRelease into, and every index failed with
"At least one invalid signature was encountered" (argo-ci #30: agent-config
#25, atlas #125). apt uses $TMPDIR whenever _apt may write to it, and ci_run
gives the job TMPDIR=/ci/tmp. This runs ci_run's container script with fake
docker, apt-get, dpkg and setpriv and checks where apt and the job ran.
"""

import os
import pathlib
import subprocess
import tempfile
import textwrap
import unittest

TOOLS = pathlib.Path(__file__).resolve().parent.parent / "engine" / "checks-lib" / "tools.sh"


def ci_run_function(root):
    """ci_run's source, with /ci moved under root (as the Pull Lane router does)."""
    lines = TOOLS.read_text().splitlines(keepends=True)
    start = next(i for i, line in enumerate(lines) if line.startswith("ci_run() {"))
    end = next(i for i in range(start, len(lines)) if lines[i].rstrip() == "}")
    return "".join(lines[start : end + 1]).replace("/ci/", f"{root}/ci/").replace(
        "dirname /ci/tmp", f"dirname {root}/ci/tmp"
    )


FAKES = {
    # Runs the container script here: the -e values become its environment.
    "docker": """\
        #!/usr/bin/env bash
        shift  # run
        envs=()
        while [ $# -gt 0 ]; do
          case "$1" in
            -e) envs+=("$2"); shift 2 ;;
            -v|-w|--network) shift 2 ;;
            --rm) shift ;;
            *) break ;;
          esac
        done
        shift  # image
        [ "$1" = bash ] && [ "$2" = -c ] || { echo "fake docker: want bash -c, got $*" >&2; exit 2; }
        exec env "${envs[@]}" PATH="$PATH" REC="$REC" bash -c "$3"
    """,
    "apt-get": 'echo "apt-get TMPDIR=$TMPDIR" >> "$REC"\n',
    "dpkg": "exit 0\n",
    "getent": "exit 0\n",
    "curl": "exit 1\n",
    # Never set the test machine's clock (ci_run sets the VM's from the mirror).
    "date": '[ "$1" = -s ] || [ "$2" = -s ] && { echo "date $*" >> "$REC"; exit 0; }\nPATH=${PATH#*:} exec date "$@"\n',
    # Never edit the test machine's own apt sources.
    "sed": '[ "$1" = -i ] && exit 0\nPATH=${PATH#*:} exec sed "$@"\n',
    "setpriv": 'echo "job TMPDIR=$TMPDIR" >> "$REC"\n',
}


class CiRunAptTmpdir(unittest.TestCase):
    def run_ci_run(self, ci_apt):
        with tempfile.TemporaryDirectory() as root:
            fakes = os.path.join(root, "fakes")
            os.makedirs(fakes)
            for name, body in FAKES.items():
                path = os.path.join(fakes, name)
                with open(path, "w") as f:
                    f.write("#!/usr/bin/env bash\n" + textwrap.dedent(body).removeprefix("#!/usr/bin/env bash\n"))
                os.chmod(path, 0o755)
            for d in ("src", "home", "tmp"):
                os.makedirs(os.path.join(root, "ci", d))
            rec = os.path.join(root, "rec")
            script = ci_run_function(root) + f'\nCI_APT="{ci_apt}" ci_run example/image:1 "true"\n'
            env = dict(os.environ, PATH=f"{fakes}:{os.environ['PATH']}", REC=rec)
            done = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(done.returncode, 0, done.stderr)
            calls = pathlib.Path(rec).read_text().splitlines()
            return root, calls

    def test_apt_runs_with_a_tmpdir_off_the_share(self):
        root, calls = self.run_ci_run("rsync")
        apt = [c for c in calls if c.startswith("apt-get ")]
        self.assertEqual(len(apt), 2, calls)  # update, install
        for call in apt:
            tmpdir = call.split("TMPDIR=", 1)[1]
            self.assertFalse(tmpdir.startswith(f"{root}/ci"), f"apt ran with TMPDIR on the /ci share: {call}")

    def test_no_mirror_answer_leaves_the_clock(self):
        _, calls = self.run_ci_run("rsync")
        self.assertEqual([c for c in calls if c.startswith("date ")], [], calls)

    def test_the_job_keeps_its_own_tmpdir(self):
        root, calls = self.run_ci_run("rsync")
        self.assertEqual(calls[-1], f"job TMPDIR={root}/ci/tmp")


if __name__ == "__main__":
    unittest.main()
