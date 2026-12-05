# The Intake

Where a remote pull-agent host sends its own metrics and logs. A host that
pulls Runs from a Lane, behind a firewall that lets only outbound HTTPS
out, cannot be scraped. Its Shipper pushes instead, to the Intake: a small,
dedicated endpoint in the Install that forwards pushes to the metrics and
log stores and does nothing else. ADR 0015 has the decision.

The Intake is optional. An Install with no remote hosts leaves it off and
renders nothing of it.

## What it accepts

| Path | Method | Goes to | Used for |
|---|---|---|---|
| `/api/v1/write` | POST | the metrics store's remote-write receiver (`intake-metrics-url`) | Prometheus remote-write |
| `/loki/api/v1/push` | POST | the log store's push API (`intake-logs-url`) | Loki push |

Both need `Authorization: Bearer <push token>`. Everything else is refused
before it is forwarded:

| Request | Answer |
|---|---|
| a push path, no or a wrong token | 401 |
| a push path with the token, any method but POST | 403 |
| any other path, token or not (a query, a series list, the admin API) | 404 |

So the push token can push and cannot read. It is not a credential for the
stores: the Intake drops the `Authorization` header before it forwards, and
no path reaches a query API. The Intake's pod has no API token and no role.

## The component

An Overlay lists `components/intake` under `components:` and sets these
values in ConfigMap `argo-ci-overlay`. The build stops without any of them.

| Value | What it is |
|---|---|
| `intake-namespace` | The Intake's own namespace. The component creates it |
| `intake-host` | The name hosts push to, with no scheme or path |
| `intake-gateway`, `intake-gateway-namespace` | The Gateway API Gateway that carries that name |
| `intake-metrics-url` | The remote-write receiver, e.g. `http://prometheus.monitoring.svc:9090/api/v1/write` |
| `intake-logs-url` | The log store's push API, e.g. `http://loki.monitoring.svc:3100/loki/api/v1/push` |
| `intake-token-secret` | The name of the Secret in `intake-namespace` that holds the push token |

The metrics store has to accept remote-write (Prometheus:
`--web.enable-remote-write-receiver`, or `enableRemoteWriteReceiver` in the
operator's `prometheusSpec`). The Intake does not turn it on.

### The token

The Secret `intake-token-secret` has one key, `push.map`, whose content is
the line nginx matches the header against:

```
"Bearer <token>" 1;
```

The Install makes the Secret however it likes (a sync from a secret store that fills
the line from its secret store is the usual way), so the token is never in
git. The component renders no Secret, and the render test fails any Overlay
that puts one with data in the Intake's namespace. The token is one random
value of letters and digits; the host's Shipper is given the same value.

The Secret is optional for the pod. With none, the Intake starts and
answers 401 to every push, rather than failing to start. Rotating the token
is a new value in the secret store, then the host's Shipper getting it.

### The route

The component adds an HTTPRoute for `intake-host` that sends only the two
push paths, as exact matches, to the Service. Whatever else sits in front of
the Gateway (a TLS proxy, a name server record) is the Install's. Do not put a
browser login in front of it: a Shipper cannot answer one, and the push token
is the guard.

## What the render test proves

`tests/argo_ci_render` rule `intake`, on every Overlay and sample, and on
the bad cases `intake-reads`, `intake-no-token-check`, `intake-rbac` and
`intake-token-in-git`:

- the rendered `nginx.conf` forwards a request only when it is a POST to
  one of the two push paths with the token. The rule tries GET, HEAD, POST,
  PUT, DELETE and PATCH, with and without the token, against both push
  paths and a list of read paths (queries, series, labels, the admin API,
  federation, Loki queries and tail), and fails on any other outcome;
- the Intake forwards nowhere but the two URLs the Overlay names;
- no Secret with data, no role bound to the Intake's ServiceAccount, no
  API token mounted, non-root, a read-only root, no capabilities;
- the route carries only the two paths, on the Overlay's host and Gateway.

It cannot prove that a real store accepts the push: that is the live
check, one synthetic push of a metric and a log line after the Install is
applied.

## Labels

The Intake does not rewrite what hosts push. Hosts label their series
`host`, `lane`, `repo`, `check` and `phase`, never a pull request or a
commit, so the number of series stays bounded.
