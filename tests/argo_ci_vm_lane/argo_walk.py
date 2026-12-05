"""A small Argo Workflows emulator for the Engine's rendered CI templates:
walks a steps template as the controller does and records what can be seen
from outside (the custom metrics emitted, each pod started, each pause).
outcomes.py drives it; no cluster, no Docker.

What it does, as Argo v3.7.18 does it (workflow/controller/operator.go,
steps.go, util/template):
  - a steps template runs its groups in order; a step's `when` is substituted
    and then evaluated (govaluate); a step that failed stops the template
    unless its continueOn allows it; an argument that is only a skipped
    step's output counts as not given, so the callee's default applies;
  - `{{name}}` is a lookup and `{{=expr}}` an expression (expr-lang) over the
    same names, `workflow.parameters['parent-created']` style included;
  - retryStrategy: limit (an expression too), retryPolicy, backoff (each
    wait recorded as a pause); no retry once the Run is being stopped;
    `expression`, once policy and limit allow a retry, over lastRetry.exitCode
    (a string, "-1" when the pod gave none), lastRetry.status and retries
    (processNodeRetries, buildRetryStrategyLocalScope);
  - a template's metrics are emitted once per try, with that try's status,
    inputs and outputs; a metric whose fields name a missing value is
    dropped (the controller logs an emission error);
  - a steps template's outputs take the step output they name, else the
    default;
  - a pod's declared outputs take the pod's file, else the default; a pod that
    succeeded without a file for an output with no default is an Error; a pod
    killed before its outputs were saved (pods answers "outputs": None, as
    when a Run is stopped or the pod is deleted) has none, defaults included;
  - a suspend step records its duration as a pause and succeeds;
  - a steps template's outputs are its valueFrom.parameter, substituted over
    its steps' results, else its default.
Pods (script, container) do what the caller's `pods` function says. Anything
else (withParam, DAGs, an operator or function not listed below) raises
Unsupported rather than being skipped.
"""
import json
import operator
import re
import zlib

import yaml


class Unsupported(Exception):
    pass


class Missing(Exception):
    pass


class Loader(yaml.SafeLoader):
    pass


Loader.add_constructor("tag:yaml.org,2002:value", Loader.construct_yaml_str)


def load(path):
    """{(WorkflowTemplate name, template name): template, (name, None): its spec} from a render."""
    out = {}
    with open(path) as f:
        docs = list(yaml.load_all(f, Loader=Loader))
    for d in docs:
        if d and d.get("kind") == "WorkflowTemplate":
            for t in d["spec"]["templates"]:
                out[(d["metadata"]["name"], t["name"])] = t
            out[(d["metadata"]["name"], None)] = d["spec"]
    return out


# ---- expressions: one parser for govaluate (`when`) and expr-lang ({{=}}) ----

OPS_IDS = (r"|(\?\?|\*\*|==|!=|<=|>=|=~|&&|\|\||[-+*/%<>!?:().,\[\]])|([A-Za-z_][A-Za-z0-9_]*))")
TOKEN = re.compile(r"\s*(?:(\d+(?:\.\d+)?)|('(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\")" + OPS_IDS)
# govaluate (a `when`) ends a quoted string at the first ' or ", whichever
# quote opened it (parsing.go isNotQuote), so a value with a " in it, such as
# {{workflow.labels}}'s JSON, breaks a '...' string there.
GOVALUATE_TOKEN = re.compile(r"\s*(?:(\d+(?:\.\d+)?)|('(?:[^'\"\\]|\\.)*'|\"(?:[^'\"\\]|\\.)*\")" + OPS_IDS)
BINARY = {"||": 1, "&&": 2, "==": 3, "!=": 3, "<": 3, ">": 3, "<=": 3, ">=": 3, "=~": 3,
          "+": 4, "-": 4, "*": 5, "/": 5, "%": 5, "??": 6, "**": 7}


def tokenize(s, token=TOKEN):
    out, pos = [], 0
    while pos < len(s):
        if not s[pos:].strip():
            break
        m = token.match(s, pos)
        if not m or m.end() == pos:
            raise Unsupported(f"can't read {s[pos:]!r} in {s!r}")
        num, string, op, ident = m.groups()
        if num is not None:
            out.append(("lit", float(num) if "." in num else int(num)))
        elif string is not None:
            out.append(("lit", re.sub(r"\\(.)", r"\1", string[1:-1])))
        elif op is not None:
            out.append(("op", op))
        elif ident in ("true", "false"):
            out.append(("lit", ident == "true"))
        elif ident in ("and", "or", "not", "in", "nil", "matches", "contains"):
            raise Unsupported(f"{ident} in {s!r}")
        else:
            out.append(("id", ident))
        pos = m.end()
    return out


class Parser:
    def __init__(self, text, token=TOKEN):
        self.text, self.toks, self.i = text, tokenize(text, token), 0

    def peek(self):
        return self.toks[self.i] if self.i < len(self.toks) else (None, None)

    def take(self, op=None):
        tok = self.peek()
        if op is not None and tok != ("op", op):
            raise Unsupported(f"expected {op!r} at token {self.i} of {self.text!r}")
        self.i += 1
        return tok

    def parse(self):
        node = self.ternary()
        if self.i != len(self.toks):
            raise Unsupported(f"trailing {self.toks[self.i:]} in {self.text!r}")
        return node

    def ternary(self):
        cond = self.binary(1)
        if self.peek() == ("op", "?"):
            self.take()
            yes = self.ternary()
            self.take(":")
            return ("?", cond, yes, self.ternary())
        return cond

    def binary(self, level):
        left = self.unary()
        while True:
            kind, op = self.peek()
            if kind != "op" or BINARY.get(op, 0) < level:
                return left
            self.take()
            left = (op, left, self.binary(BINARY[op] + (op != "**")))

    def unary(self):
        if self.peek() in (("op", "!"), ("op", "-")):
            op = self.take()[1]
            return ("neg" if op == "-" else "!", self.unary())
        return self.postfix(self.atom())

    def atom(self):
        kind, val = self.take()
        if kind == "lit":
            return ("lit", val)
        if kind == "id":
            return ("id", val)
        if (kind, val) == ("op", "("):
            node = self.ternary()
            self.take(")")
            return node
        raise Unsupported(f"unexpected {val!r} in {self.text!r}")

    def postfix(self, node):
        while True:
            tok = self.peek()
            if tok == ("op", "."):
                self.take()
                kind, name = self.take()
                if kind != "id":
                    raise Unsupported(f"bad member in {self.text!r}")
                node = ("get", node, ("lit", name))
            elif tok == ("op", "["):
                self.take()
                key = self.ternary()
                self.take("]")
                node = ("get", node, key)
            elif tok == ("op", "("):
                self.take()
                args = []
                while self.peek() != ("op", ")"):
                    args.append(self.ternary())
                    if self.peek() == ("op", ","):
                        self.take()
                self.take(")")
                node = ("call", node, args)
            else:
                return node


def as_int(v):
    if isinstance(v, bool) or v is None:
        raise Missing(f"asInt({v!r})")
    return int(float(v)) if isinstance(v, str) and "." in v else int(v)


FUNCS = {
    "asInt": as_int,
    # expr-lang's string(): an int as its decimal digits.
    "string": lambda v: render(v),
    "sprig": {
        "hasPrefix": lambda prefix, s: s.startswith(prefix),
        "trimAll": lambda cut, s: s.strip(cut),
        "trunc": lambda n, s: s[:n],
        "replace": lambda old, new, s: s.replace(old, new),
        # create-vm-run's share bucket (repo-ci.yaml).
        "has": lambda needle, haystack: needle in haystack,
        "splitList": lambda sep, s: s.split(sep),
    },
}


ARITH = {"+": operator.add, "-": operator.sub, "*": operator.mul, "/": operator.truediv, "%": operator.mod,
         "**": lambda a, b: float(a) ** b, "<": operator.lt, ">": operator.gt, "<=": operator.le, ">=": operator.ge}


def number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def evaluate(node, env):
    op = node[0]
    if op == "lit":
        return node[1]
    if op == "id":
        if node[1] not in env:
            raise Missing(node[1])
        return env[node[1]]
    if op == "get":
        base, key = evaluate(node[1], env), evaluate(node[2], env)
        if not isinstance(base, dict):
            raise Missing(f"{key} of {base!r}")
        return base.get(key)
    if op == "call":
        fn = evaluate(node[1], env)
        if not callable(fn):
            raise Unsupported(f"call of {fn!r}")
        return fn(*[evaluate(a, env) for a in node[2]])
    if op == "?":
        return evaluate(node[2] if evaluate(node[1], env) else node[3], env)
    if op == "!":
        return not truth(evaluate(node[1], env))
    if op == "neg":
        return -evaluate(node[1], env)
    if op == "??":
        left = evaluate(node[1], env)
        return evaluate(node[2], env) if left is None else left
    if op == "&&":
        return truth(evaluate(node[1], env)) and truth(evaluate(node[2], env))
    if op == "||":
        return truth(evaluate(node[1], env)) or truth(evaluate(node[2], env))
    a, b = evaluate(node[1], env), evaluate(node[2], env)
    if op == "==":
        return a == b and type(a) is type(b) or number(a) and number(b) and a == b
    if op == "!=":
        return not (a == b and type(a) is type(b) or number(a) and number(b) and a == b)
    if op == "=~":
        return re.search(b, a) is not None
    if op == "+" and isinstance(a, str) and isinstance(b, str):
        return a + b
    if not (number(a) and number(b)):
        raise Unsupported(f"{a!r} {op} {b!r}")
    return ARITH[op](a, b)


def truth(v):
    if not isinstance(v, bool):
        raise Unsupported(f"{v!r} is not a boolean")
    return v


def env_of(scope):
    """Argo's expression env: dotted keys made nested; a key with children loses its own value."""
    env = dict(FUNCS)
    for key in sorted(scope):
        if any(k.startswith(key + ".") for k in scope):
            continue
        *path, last = key.split(".")
        node = env
        for p in path:
            node = node.setdefault(p, {})
        node[last] = scope[key]
    return env


def render(v):
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    if v is None:
        raise Missing("an expression gave nil")
    return str(v)


def subst(text, scope):
    """Replaces every {{name}} and {{=expr}}; Missing if any names a value scope lacks."""
    def one(m):
        tag = m.group(1).strip()
        if tag.startswith("="):
            return render(evaluate(Parser(tag[1:]).parse(), env_of(scope)))
        if tag not in scope:
            raise Missing(tag)
        return str(scope[tag])
    return re.sub(r"\{\{(.*?)\}\}", one, text)


def when(text, scope):
    return truth(evaluate(Parser(subst(text, scope), GOVALUATE_TOKEN).parse(), {}))


# ---- the walk ----

POD_KINDS = ("script", "container")
SECONDS = {"": 1, "s": 1, "m": 60, "h": 3600}


class Node:
    def __init__(self, phase, outputs=None, exit_code="-1"):
        self.phase, self.outputs, self.exit_code = phase, outputs or {}, exit_code


class Run:
    """One Workflow: its globals (workflow.*), and what it did.

    pods(call) answers each pod: {"phase": ..., "outputs": {...}, "exitCode": ...};
    call has template, inputs, env and try (0 for the first)."""

    def __init__(self, templates, workflow_template, globals_, pods, shutdown=False):
        self.templates, self.wft, self.globals = templates, workflow_template, dict(globals_)
        self.pods_fn, self.shutdown = pods, shutdown
        self.metrics, self.pods, self.pauses = [], [], []

    def call(self, template, arguments, wft=None):
        wft = wft or self.wft
        if (wft, template) not in self.templates:
            raise Unsupported(f"no template {wft}/{template}")
        t = self.templates[(wft, template)]
        inputs = self.inputs(t, arguments)
        scope = {**self.globals, **{f"inputs.parameters.{k}": v for k, v in inputs.items()}}
        retry = t.get("retryStrategy")
        limit = int(subst(str(retry.get("limit", 0)), scope)) if retry else 0
        policy = (retry or {}).get("retryPolicy") or ("Always" if (retry or {}).get("expression") else "OnFailure")
        backoff = (retry or {}).get("backoff")
        n = 0
        while True:
            node = self.once(wft, t, inputs, scope, n)
            self.emit(t, scope, node)
            retriable = {"Always": ("Failed", "Error"), "OnError": ("Error",),
                         "OnFailure": ("Failed",)}.get(policy)
            if retriable is None:
                raise Unsupported(f"retryPolicy {policy}")
            if node.phase == "Succeeded" or node.phase not in retriable or n >= limit or self.shutdown:
                return node
            last = {"lastRetry.exitCode": node.exit_code, "lastRetry.status": node.phase, "retries": str(n)}
            if retry.get("expression") and not truth(evaluate(Parser(retry["expression"]).parse(), env_of(last))):
                return node
            if backoff:
                self.pauses.append((template, seconds(backoff["duration"]) * int(backoff.get("factor", 1)) ** n))
            n += 1

    def inputs(self, t, arguments):
        declared = (t.get("inputs") or {}).get("parameters") or []
        names = {p["name"] for p in declared}
        for k in arguments:
            if k not in names:
                raise Unsupported(f"{t['name']} takes no input {k}")
        out = {}
        for p in declared:
            if p["name"] in arguments:
                out[p["name"]] = arguments[p["name"]]
            elif "value" in p:
                out[p["name"]] = subst(str(p["value"]), self.globals)
            elif "default" in p:
                out[p["name"]] = str(p["default"])
            else:
                raise Missing(f"{t['name']} needs input {p['name']}")
        return out

    def once(self, wft, t, inputs, scope, n):
        if "steps" in t:
            return self.steps(wft, t, scope)
        if "suspend" in t:
            self.pauses.append((t["name"], seconds(subst(str(t["suspend"]["duration"]), scope))))
            return Node("Succeeded")
        kind = next((k for k in POD_KINDS if k in t), None)
        if kind is None:
            raise Unsupported(f"template {t['name']}: only steps, suspend, script and container")
        pod_scope = {**scope, "pod.name": f"{self.globals['workflow.name']}-{t['name']}-{len(self.pods)}"}
        env = {e["name"]: subst(str(e["value"]), pod_scope) for e in t[kind].get("env") or [] if "value" in e}
        call = {"template": t["name"], "inputs": inputs, "env": env, "try": n}
        self.pods.append(call)
        answer = self.pods_fn(call)
        phase, given = answer["phase"], answer.get("outputs", {})
        outputs = {}
        if given is None:
            return Node(phase, outputs, str(answer.get("exitCode", "-1")))
        for p in (t.get("outputs") or {}).get("parameters") or []:
            vf = p.get("valueFrom") or {}
            if p["name"] in given:
                outputs[p["name"]] = str(given[p["name"]])
            elif "default" in vf:
                outputs[p["name"]] = str(vf["default"])
            elif phase == "Succeeded":
                phase = "Error"
        return Node(phase, outputs, str(answer.get("exitCode", "-1")))

    def steps(self, wft, t, scope):
        done = {}
        for group in t["steps"]:
            nodes = []
            for step in group:
                if "withParam" in step or "withItems" in step:
                    raise Unsupported(f"step {step['name']}: withParam/withItems")
                step_scope = {**scope, **done}
                if step.get("when") and not when(step["when"], step_scope):
                    done.update(self.results(step["name"], Node("Skipped")))
                    continue
                args = {}
                for a in (step.get("arguments") or {}).get("parameters") or []:
                    only = re.fullmatch(r"\{\{steps\.([^.]+)\.outputs\.parameters\.[^}]+\}\}", str(a["value"]).strip())
                    if only and done.get(f"steps.{only.group(1)}.status") == "Skipped":
                        continue
                    args[a["name"]] = subst(str(a["value"]), step_scope)
                ref = step.get("templateRef")
                node = self.call(ref["template"] if ref else step["template"], args, ref["name"] if ref else wft)
                done.update(self.results(step["name"], node))
                nodes.append((step, node))
            for step, node in nodes:
                allowed = step.get("continueOn") or {}
                if node.phase == "Failed" and not allowed.get("failed") or node.phase == "Error" and not allowed.get("error"):
                    return Node(node.phase)
        # A steps template's outputs name its steps' (valueFrom.parameter),
        # else take their default; one with neither errors, as in Argo.
        outputs = {}
        for p in (t.get("outputs") or {}).get("parameters") or []:
            vf = p.get("valueFrom") or {}
            if "parameter" not in vf:
                raise Unsupported(f"{t['name']}: output {p['name']} is not valueFrom.parameter")
            try:
                outputs[p["name"]] = subst(str(vf["parameter"]), {**scope, **done})
            except Missing:
                if "default" not in vf:
                    return Node("Error", outputs)
                outputs[p["name"]] = str(vf["default"])
        return Node("Succeeded", outputs)

    @staticmethod
    def results(name, node):
        out = {f"steps.{name}.status": node.phase}
        out.update({f"steps.{name}.outputs.parameters.{k}": v for k, v in node.outputs.items()})
        return out

    def emit(self, t, scope, node):
        """A template's metrics for one try, as computeMetrics does."""
        pod = any(k in t for k in POD_KINDS)
        full = {**scope, "status": node.phase, "duration": "0.000000",
                **{f"outputs.parameters.{k}": v for k, v in node.outputs.items()}}
        for m in ((t.get("metrics") or {}).get("prometheus")) or []:
            fields = [l["value"] for l in m.get("labels") or []] + [m.get("when", "")]
            for f in fields:
                # SubstituteParams evaluates a pod template's {{=...}} before the
                # pod runs, while outputs.parameters.<name> is still its path.
                for expr in re.findall(r"\{\{=(.*?)\}\}", str(f)):
                    if pod and "outputs." in expr:
                        raise Unsupported(f"{t['name']}: metric {m['name']} reads outputs in {{{{={expr}}}}}")
            try:
                labels = {l["key"]: subst(str(l["value"]), full) for l in m.get("labels") or []}
                if m.get("when") and not when(m["when"], full):
                    continue
                kind = next(k for k in ("counter", "gauge", "histogram") if k in m)
                value = float(subst(str(m[kind]["value"]), full))
            except Missing:
                continue
            self.metrics.append({"name": m["name"], "labels": labels, "value": value, "kind": kind})


def seconds(text):
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([smh]?)", str(text).strip())
    if not m:
        raise Unsupported(f"duration {text!r}")
    return float(m.group(1)) * SECONDS[m.group(2)]


def labels_json(labels):
    return json.dumps(labels, separators=(",", ":"))
