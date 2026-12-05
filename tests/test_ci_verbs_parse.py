"""ci-verbs' parse() turns one `/argo-ci <verb> ...` line into a template's
arguments, or says why not. Whatever an agent types, only a listed app, a
listed namespace, a known kind or a name pattern gets through to a Workflow."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
import yaml

COMPONENT = Path(__file__).resolve().parents[1] / 'engine/components/verbs'


def parse_source():
    cron = yaml.safe_load((COMPONENT / 'verbs.yaml').read_text())
    src = cron['spec']['workflowSpec']['templates'][0]['script']['source']
    return src[src.index('word='):src.index('# reply REPO')]


def parse(line, restart='ns/app\n', read='argo-ci\nargocd\n', helm='web ns https://x web 1.0.0 a/values.yaml\n'):
    with tempfile.TemporaryDirectory() as d:
        Path(d, 'restart-apps').write_text(restart)
        Path(d, 'read-namespaces').write_text(read)
        Path(d, 'helm-releases').write_text(helm)
        script = parse_source().replace('/verbs-config', d) + \
            '\nwhy=; if parse "$LINE"; then echo "$verb"; echo "$args"; echo "$target"; else echo "NO $why"; fi\n'
        r = subprocess.run(['sh', '-c', script], capture_output=True, text=True, env={'PATH': '/usr/bin:/bin', 'LINE': line})
    return r.stdout.splitlines()


class VerbParseTests(unittest.TestCase):
    def test_stop_run_takes_only_a_ci_run_name(self):
        out = parse('/argo-ci stop-run ci-acme-platform-0123456789ab')
        self.assertEqual(out[0], 'stop-run')
        self.assertEqual(json.loads(out[1]), [{'name': 'run', 'value': 'ci-acme-platform-0123456789ab'}])
        self.assertTrue(parse('/argo-ci stop-run ci-acme-platform-0123456789ab-vm')[0] == 'stop-run')
        for bad in ('ci-x', 'verb-c1', 'ci-a-0123456789AB', 'ci-a-0123456789ab; rm', ''):
            self.assertTrue(parse('/argo-ci stop-run ' + bad)[0].startswith('NO'), bad)

    def test_restart_takes_only_a_listed_app(self):
        self.assertEqual(parse('/argo-ci restart ns/app')[0], 'restart')
        for bad in ('ns/other', 'ns', 'kube-system/coredns', 'ns/app extra'):
            self.assertTrue(parse('/argo-ci restart ' + bad)[0].startswith('NO'), bad)
        self.assertTrue(parse('/argo-ci restart ns/app', restart='')[0].startswith('NO'))

    def test_get_takes_a_known_kind_in_a_listed_namespace(self):
        self.assertEqual(parse('/argo-ci get pods argo-ci')[0], 'get')
        self.assertEqual(parse('/argo-ci get applications argocd root')[0], 'get')
        for bad in ('secrets argo-ci', 'configmaps argo-ci', 'pods kube-system', 'pods argo-ci *', 'pods'):
            self.assertTrue(parse('/argo-ci get ' + bad)[0].startswith('NO'), bad)

    def test_logs_bounds_the_lines_and_names(self):
        out = parse('/argo-ci logs argo-ci pod-1 main 50')
        self.assertEqual(json.loads(out[1])[3], {'name': 'lines', 'value': '50'})
        self.assertEqual(json.loads(parse('/argo-ci logs argo-ci pod-1')[1])[3]['value'], '100')
        for bad in ('argo-ci pod-1 500', 'argo-ci pod-1 0', 'kube-system pod-1', 'argo-ci Pod_1', 'argo-ci pod-1 main 50 x'):
            self.assertTrue(parse('/argo-ci logs ' + bad)[0].startswith('NO'), bad)

    def test_diff_and_apply_take_a_listed_release_and_an_optional_full_sha(self):
        sha = 'a' * 40
        for verb in ('diff', 'apply'):
            out = parse(f'/argo-ci {verb} web')
            self.assertEqual((out[0], out[2]), (verb, 'helm-web'))
            self.assertEqual(json.loads(out[1]), [{'name': 'release', 'value': 'web'}, {'name': 'ref', 'value': ''}])
            self.assertEqual(json.loads(parse(f'/argo-ci {verb} web {sha}')[1])[1], {'name': 'ref', 'value': sha})
            for bad in ('other', 'web abc', f'web {sha}0', 'web ' + 'A' * 40, 'web main', 'Web', 'web x y', ''):
                self.assertTrue(parse(f'/argo-ci {verb} ' + bad)[0].startswith('NO'), bad)
            self.assertTrue(parse(f'/argo-ci {verb} web', helm='')[0].startswith('NO'))

    def test_unknown_verb_is_refused(self):
        self.assertTrue(parse('/argo-ci reboot node-1')[0].startswith('NO'))


def scrub(text):
    tpl = next(t for t in yaml.safe_load_all((COMPONENT / 'templates.yaml').read_text())
               if t and t['metadata']['name'] == 'verb-logs')
    src = tpl['spec']['templates'][0]['script']['source']
    fn = src[src.index('scrub()'):src.index('\n', src.index('scrub()'))]
    r = subprocess.run(['sh', '-c', fn + '\nscrub'], input=text, capture_output=True, text=True, env={'PATH': '/usr/bin:/bin'})
    return r.stdout


class ScrubTests(unittest.TestCase):
    def test_credentials_in_a_log_are_hidden(self):
        for line, secret in (('Authorization: Bearer SAMPLECRED123', 'SAMPLECRED123'),
                             ('x-api-key=abc123 ok', 'abc123'),
                             ('password: "hunter2"', 'hunter2'),
                             ('Basic dXNlcjpwYXNz', 'dXNlcjpwYXNz')):
            self.assertNotIn(secret, scrub(line + '\n'), line)
        self.assertEqual(scrub('plain line\n'), 'plain line\n')


class PollerTests(unittest.TestCase):
    def test_a_comment_must_be_created_not_just_edited_inside_the_window(self):
        cron = yaml.safe_load((COMPONENT / 'verbs.yaml').read_text())
        src = cron['spec']['workflowSpec']['templates'][0]['script']['source']
        self.assertIn('.created_at > $since', src)

    def test_permission_is_always_looked_up(self):
        cron = yaml.safe_load((COMPONENT / 'verbs.yaml').read_text())
        src = cron['spec']['workflowSpec']['templates'][0]['script']['source']
        self.assertNotIn('OWNER|MEMBER|COLLABORATOR', src)
        self.assertIn('collaborators/$3/permission', src)

    def test_poller_may_report_its_step_result(self):
        docs = [d for d in yaml.safe_load_all((COMPONENT / 'rbac.yaml').read_text()) if d]
        binding = next(d for d in docs if d['kind'] == 'RoleBinding' and d['roleRef']['name'] == 'ci-step')
        self.assertIn('ci-verbs', [s['name'] for s in binding['subjects']])


if __name__ == '__main__':
    unittest.main()
