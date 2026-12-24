"""tools.sh installs what a tool needs with the image's own package manager.

`. tools.sh psql` failed as root on a Debian VM image: only apk was tried, and
the error said "not root". This sources the whole of tools.sh with a PATH that
holds nothing but fakes, as root on Alpine (apk), root on Debian (apt-get),
root with neither and non-root, and checks what was installed and said.
"""

import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

TOOLS = pathlib.Path(__file__).resolve().parent.parent / "engine" / "checks-lib" / "tools.sh"

# What each package brings, for the fake package managers.
BRINGS = {
    "postgresql-client": "psql", "python3": "python3", "py3-pip": "pip", "python3-pip": "pip",
    "xz": "unxz", "xz-utils": "unxz", "unzip": "unzip", "git": "git", "curl": "curl",
}
# Makes the commands of every package named in its arguments.
INSTALL = "for a; do case $a in " + " ".join(
    f'{pkg}) : >"$FAKES/{cmd}"; chmod +x "$FAKES/{cmd}" ;;' for pkg, cmd in BRINGS.items() if cmd != "python3"
) + ' python3) printf \'#!/bin/sh\\n[ -e "$FAKES/pip" ]\\n\' >"$FAKES/python3"; chmod +x "$FAKES/python3" ;; esac; done\n'

APK = 'echo "apk $*" >>"$REC"\n' + INSTALL
# install finds nothing until update has run: the image's lists are cleared.
APT = """echo "apt-get $* TMPDIR=$TMPDIR" >>"$REC"
if [ "$1" = update ]; then : >"$FAKES/../lists"; exit "${UPDATE_RC:-0}"; fi
[ -e "$FAKES/../lists" ] || { echo "E: Unable to locate package" >&2; exit 100; }
""" + INSTALL

ALPINE, DEBIAN, NEITHER = {"apk": APK}, {"apt-get": APT}, {}


class ToolsPackages(unittest.TestCase):
    def source(self, tool, uid, manager, has=(), shell="sh", before="", **env):
        """Source tools.sh for `tool`, after running `before`. Returns (exit code, package manager calls, stderr)."""
        with tempfile.TemporaryDirectory() as root:
            fakes = os.path.join(root, "bin")
            os.makedirs(fakes)
            # Only what the test names is on PATH, so nothing real is
            # installed, downloaded or written outside the temporary folder.
            commands = {"id": f"echo {uid}\n", **{c: "exit 0\n" for c in ("mkdir", "sha256sum", "tar", "install", "curl")}}
            commands.update({c: "exit 0\n" for c in has}, **manager)
            if "no-curl" in has:
                del commands["curl"]
            for name, body in commands.items():
                path = os.path.join(fakes, name)
                pathlib.Path(path).write_text("#!/bin/sh\n" + body)
                os.chmod(path, 0o755)
            os.symlink(shutil.which("chmod"), os.path.join(fakes, "chmod"))
            rec = pathlib.Path(root, "rec")
            rec.touch()
            # /ci moved under root, as the Pull Lane router does.
            src = pathlib.Path(root, "tools.sh")
            src.write_text(TOOLS.read_text().replace("/ci/", f"{root}/ci/"))
            for d in ("src", "bin"):
                os.makedirs(os.path.join(root, "ci", d))
            for f in ("uv", "uvx"):
                pathlib.Path(root, "ci", "bin", f).touch()
            script = f'{before}\nset -- {tool}\n. "{src}"\necho sourced\n'
            r = subprocess.run(
                [shutil.which(shell), "-c", script], capture_output=True, text=True, timeout=60,
                env={"PATH": fakes, "FAKES": fakes, "REC": str(rec), "TMPDIR": f"{root}/ci/tmp", **env},
            )
            self.assertEqual(r.returncode == 0, "sourced" in r.stdout, r.stderr)
            return r.returncode, rec.read_text().splitlines(), r.stderr

    def apt(self, packages):
        return ["apt-get update -qq TMPDIR=/tmp",
                f"apt-get install -y -qq --no-install-recommends {packages} TMPDIR=/tmp"]

    # tool: (commands the image already has, apk packages, apt packages)
    CASES = {
        "psql": ((), "postgresql-client", "postgresql-client"),
        "python": ((), "python3 py3-pip", "python3 python3-pip"),
        "shellcheck": ((), "xz", "xz-utils"),
        "uv": ((), "unzip", "unzip"),
        "git-repo": ((), "git", "git"),
        "kubectl": (("no-curl",), "curl", "curl ca-certificates"),
    }

    def test_root_on_alpine_uses_apk(self):
        for shell in ("sh", "bash"):
            for tool, (has, apk, _) in self.CASES.items():
                with self.subTest(tool=tool, shell=shell):
                    code, calls, err = self.source(tool, 0, ALPINE, has, shell)
                    self.assertEqual((code, calls), (0, [f"apk add --no-cache -q {apk}"]), err)

    def test_root_on_debian_uses_apt_get_after_an_update(self):
        # TMPDIR=/tmp: apt can't verify a signature with its files on the /ci share.
        for shell in ("sh", "bash"):
            for tool, (has, _, apt) in self.CASES.items():
                with self.subTest(tool=tool, shell=shell):
                    code, calls, err = self.source(tool, 0, DEBIAN, has, shell)
                    self.assertEqual((code, calls), (0, self.apt(apt)), err)

    def test_non_root_installs_nothing_and_says_so(self):
        for manager in (ALPINE, DEBIAN, NEITHER):
            for tool, (has, apk, _) in self.CASES.items():
                with self.subTest(tool=tool, manager=list(manager)):
                    code, calls, err = self.source(tool, 1001, manager, has)
                    self.assertEqual((code, calls), (1, []))
                    self.assertIn(f"not root, so the check's image must have {apk}\n", err)
                    self.assertIn(f"could not install {tool}", err)

    def test_root_without_a_package_manager_is_not_called_non_root(self):
        for tool, (has, apk, _) in self.CASES.items():
            with self.subTest(tool=tool):
                code, calls, err = self.source(tool, 0, NEITHER, has)
                self.assertEqual((code, calls), (1, []))
                self.assertIn(f"no supported package manager (apk or apt-get) to install {apk}\n", err)
                self.assertNotIn("not root", err)

    def test_a_tool_the_image_has_installs_nothing(self):
        for uid in (0, 1001):
            for manager in (ALPINE, DEBIAN, NEITHER):
                for tool, has in {"psql": "psql", "python": "python3", "shellcheck": "unxz", "uv": "unzip"}.items():
                    with self.subTest(tool=tool, uid=uid, manager=list(manager)):
                        code, calls, err = self.source(tool, uid, manager, (has,))
                        self.assertEqual((code, calls), (0, []), err)

    def test_python_without_pip(self):
        no_pip = {"python3": '[ -e "$FAKES/pip" ]\n'}
        self.assertEqual(self.source("python", 0, {**ALPINE, **no_pip})[:2], (0, ["apk add --no-cache -q python3 py3-pip"]))
        self.assertEqual(self.source("python", 0, {**DEBIAN, **no_pip})[:2], (0, self.apt("python3 python3-pip")))
        # Non-root: python3 alone is enough, as before.
        self.assertEqual(self.source("python", 1001, {**DEBIAN, **no_pip})[:2], (0, []))

    def test_a_check_with_a_strict_ifs_still_gets_every_package(self):
        # The fakes make pip only from an argument that is its package alone.
        strict = "IFS='\n\t'"
        for shell in ("sh", "bash"):
            for manager in (ALPINE, DEBIAN):
                with self.subTest(shell=shell, manager=list(manager)):
                    checks = strict + '\ntrap \'[ -e "$FAKES/pip" ] && [ "$IFS" = "\n\t" ] && echo ok >&2\' EXIT'
                    code, calls, err = self.source("python", 0, manager, shell=shell, before=checks)
                    self.assertEqual((code, err), (0, "ok\n"), calls)

    def test_a_failed_apt_get_update_fails_the_tool(self):
        code, calls, err = self.source("psql", 0, DEBIAN, UPDATE_RC="100")
        self.assertEqual((code, calls), (1, self.apt("")[:1]))
        self.assertIn("could not install psql", err)


if __name__ == "__main__":
    unittest.main()
