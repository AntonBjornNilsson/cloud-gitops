"""
Exposure map: which hostnames answer from where, and what stands in front of them.

Every INTERVAL seconds, for every (host, path) that an Ingress, a Traefik
IngressRoute or a cfgate HTTPRoute serves:

- declared: works out from the live objects what *should* happen on each side
    internet  Cloudflare edge -> Access -> tunnel -> Traefik "public" entrypoint
    home      LAN and Tailscale (subnet router) -> Traefik "websecure" entrypoint
  from Ingress entrypoints/middlewares, the HTTPRoutes and Access applications
  in cfgate-system, and Authelia's access_control rules (groups per host).
- observed: sends one request without cookies per side and sorts the answer.
    home      straight to Traefik's websecure Service, TLS SNI = host
    internet  looks the name up in public DNS (DNS over HTTPS) and connects to
              the address it returns, so the request goes out through the WAN
              and Cloudflare's edge like any visitor's
- mismatch: 1 when the observed answer is not one the declared state allows.

Serves Prometheus text on :PORT/metrics; /healthz fails if the last run is stale.

LOCAL=1 runs one pass from a workstation with the current kube context
(kubectl proxy on 127.0.0.1:8001) and prints a table instead of serving.
"""

import concurrent.futures
import http.client
import http.server
import json
import os
import re
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

INTERVAL = int(os.environ.get("INTERVAL", "600"))
PORT = int(os.environ.get("PORT", "9090"))
TIMEOUT = float(os.environ.get("TIMEOUT", "10"))
WORKERS = int(os.environ.get("WORKERS", "6"))
TRAEFIK_ADDR = os.environ.get("TRAEFIK_ADDR", "traefik.traefik.svc.cluster.local:443")
DOH_URL = os.environ.get("DOH_URL", "https://1.1.1.1/dns-query")
AUTH_HOSTS = {h.strip() for h in os.environ.get("AUTH_HOSTS", "").split(",") if h.strip()}
CFGATE_NS = os.environ.get("CFGATE_NAMESPACE", "cfgate-system")
AUTHELIA_CM = os.environ.get("AUTHELIA_CONFIGMAP", "authelia/authelia")
LOCAL = os.environ.get("LOCAL") == "1"
USER_AGENT = "homelab-exposure-map"

# Declared state on one side, cheapest gate first.
D_NONE, D_APP, D_AUTHELIA, D_ACCESS_APP, D_ACCESS_AUTHELIA = 0, 1, 2, 3, 4
# Observed answer to an anonymous request.
O_ERROR, O_UNPUBLISHED, O_APP, O_AUTHELIA, O_ACCESS = -1, 0, 1, 2, 3
O_FIREWALL, O_NOT_FOUND, O_UNAVAILABLE = 5, 6, 7

# What the probe should get, in words, per side and declared state (the label
# "expected" on homelab_exposure_probe_detail; alerts and the dashboard show it).
EXPECTED = {
    "internet": {
        D_NONE: "not in public DNS (or 404)",
        D_APP: "the app itself (or 404, or a Cloudflare firewall block)",
        D_AUTHELIA: "Authelia login (or a Cloudflare firewall block)",
        D_ACCESS_APP: "Cloudflare Access login (or a Cloudflare firewall block)",
        D_ACCESS_AUTHELIA: "Cloudflare Access login (or a Cloudflare firewall block)",
    },
    "home": {
        D_NONE: "404 (no route)",
        D_APP: "the app itself (or 404)",
        D_AUTHELIA: "Authelia login",
    },
}

# Observed answers each declared state allows. A 404 counts as "not reachable"
# and as "reached an app that has nothing at this path": Traefik's and Go's 404
# look the same. A Cloudflare firewall block counts for any published state
# (e.g. the webhook rule only lets GitHub through); it means DNS is published.
ALLOWED = {
    "internet": {
        D_NONE: {O_UNPUBLISHED, O_NOT_FOUND},
        D_APP: {O_APP, O_NOT_FOUND, O_FIREWALL},
        D_AUTHELIA: {O_AUTHELIA, O_FIREWALL},
        D_ACCESS_APP: {O_ACCESS, O_FIREWALL},
        D_ACCESS_AUTHELIA: {O_ACCESS, O_FIREWALL},
    },
    "home": {
        D_NONE: {O_NOT_FOUND},
        D_APP: {O_APP, O_NOT_FOUND},
        D_AUTHELIA: {O_AUTHELIA},
    },
}


# --- Kubernetes API --------------------------------------------------------------

SA = "/var/run/secrets/kubernetes.io/serviceaccount"


def kube_get(path):
    if LOCAL:
        req = urllib.request.Request("http://127.0.0.1:8001" + path)
        ctx = None
    else:
        host = os.environ["KUBERNETES_SERVICE_HOST"]
        port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
        req = urllib.request.Request(f"https://{host}:{port}{path}")
        with open(f"{SA}/token") as f:
            req.add_header("Authorization", "Bearer " + f.read().strip())
        ctx = ssl.create_default_context(cafile=f"{SA}/ca.crt")
    with urllib.request.urlopen(req, timeout=30, context=ctx) as r:
        return json.load(r)


def kube_list(path):
    """Items of a list call; [] if the resource type does not exist (CRD missing)."""
    try:
        return kube_get(path).get("items", [])
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return []
        raise


# --- Authelia access_control -------------------------------------------------------

QUOTED = re.compile(r"'([^']*)'|\"([^\"]*)\"")


def _values(text):
    found = [a or b for a, b in QUOTED.findall(text)]
    if found:
        return found
    text = text.strip().strip("[]- ").strip()
    return [text] if text else []


def parse_access_rules(config):
    """The rules list of access_control in Authelia's configuration.yaml, read
    line by line (the image has no YAML parser; the chart renders it regularly).
    Each rule: {policy, domain: [...], domain_regex: [...], subject: [[...], ...]}."""
    lines = config.splitlines()
    try:
        start = next(i for i, l in enumerate(lines) if l.rstrip() == "access_control:")
    except StopIteration:
        return []
    rules, cur, key, item_indent = [], None, None, None
    in_rules = False
    for line in lines[start + 1:]:
        if line and not line[0].isspace():
            break  # next top-level key
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if s == "rules:":
            in_rules = True
            continue
        if not in_rules:
            continue
        if item_indent is None and s.startswith("- "):
            item_indent = indent
        if indent == item_indent and s.startswith("- "):
            cur = {"policy": "", "domain": [], "domain_regex": [], "subject": []}
            rules.append(cur)
            s = s[2:]
            indent += 2
        if cur is None:
            continue
        m = re.match(r"^([a-z_]+):\s*(.*)$", s)
        if m and indent == item_indent + 2:
            key, rest = m.group(1), m.group(2)
            if key == "policy":
                cur["policy"] = rest.strip("'\" ")
            elif key in ("domain", "domain_regex") and rest:
                cur[key] += _values(rest)
            elif key == "subject" and rest:
                cur["subject"].append(_values(rest))
            continue
        if s.startswith("- ") and key in ("domain", "domain_regex"):
            cur[key] += _values(s[2:])
        elif s.startswith("- ") and key == "subject":
            cur["subject"].append(_values(s[2:]))
    return rules


def authelia_groups(rules, host):
    """Who Authelia lets in on host: groups/users of every non-deny rule whose
    domain matches (ignores resources/networks/methods; good enough for a map)."""
    who = []
    for r in rules:
        if r["policy"] == "deny":
            continue
        hit = any(host == d or (d.startswith("*.") and host.endswith(d[1:])) for d in r["domain"])
        hit = hit or any(re.fullmatch(rx, host) for rx in r["domain_regex"])
        if not hit:
            continue
        if not r["subject"]:
            who.append("any user")
        for group in r["subject"]:
            who.append("+".join(s.split(":", 1)[-1] if s.startswith("group:") else s for s in group))
    seen = []
    for w in who:
        if w not in seen:
            seen.append(w)
    return ", ".join(seen)


# --- Declared state ----------------------------------------------------------------

def path_score(path, kind, value):
    """Specificity of a path match (higher wins), or None if it does not match."""
    if kind in ("Exact",):
        return (2, len(value)) if path == value else None
    if kind in ("Prefix", "PathPrefix", "ImplementationSpecific", None):
        v = value or "/"
        if v == "/" or path == v or path.startswith(v.rstrip("/") + "/"):
            return (1, len(v))
        return None
    return None  # RegularExpression and friends: not modelled


def traefik_routes(ingresses, ingressroutes):
    """Traefik routers: [{host, path, kind, entrypoints, authelia, source}]."""
    routes = []
    for ing in ingresses:
        meta, spec = ing["metadata"], ing.get("spec", {})
        if spec.get("ingressClassName", "traefik") != "traefik":
            continue
        ann = meta.get("annotations", {})
        eps = ann.get("traefik.ingress.kubernetes.io/router.entrypoints", "websecure")
        mws = ann.get("traefik.ingress.kubernetes.io/router.middlewares", "")
        for rule in spec.get("rules", []):
            for p in rule.get("http", {}).get("paths", []):
                routes.append({
                    "host": rule.get("host", ""),
                    "path": p.get("path", "/"),
                    "kind": p.get("pathType", "Prefix"),
                    "entrypoints": {e.strip() for e in eps.split(",")},
                    "authelia": "authelia" in mws,
                    "namespace": meta["namespace"],
                    "name": meta["name"],
                })
    for ir in ingressroutes:
        meta = ir["metadata"]
        eps = set(ir.get("spec", {}).get("entryPoints") or ["websecure"])
        for r in ir.get("spec", {}).get("routes", []):
            match = r.get("match", "")
            hosts = re.findall(r"Host\(`([^`]+)`\)", match)
            paths = re.findall(r"Path(?:Prefix)?\(`([^`]+)`\)", match) or ["/"]
            authelia = any("authelia" in m.get("name", "") for m in r.get("middlewares", []))
            for h in hosts:
                routes.append({
                    "host": h, "path": paths[0], "kind": "Prefix", "entrypoints": eps,
                    "authelia": authelia, "namespace": meta["namespace"], "name": meta["name"],
                })
    return routes


def tunnel_rules(httproutes, access_apps, access_policies):
    """Tunnel rules: [{host, path, kind, dns, route, section, policies, access}]."""
    decision = {p["metadata"]["name"]: p.get("spec", {}).get("decision", "") for p in access_policies}
    apps = {}
    for app in access_apps:
        t = app.get("spec", {}).get("targetRef", {})
        if t.get("kind") != "HTTPRoute":
            continue
        names = [r.get("name", "") for r in app["spec"].get("policyRefs", [])]
        apps.setdefault((t.get("name"), t.get("sectionName")), []).extend(names)
    out = []
    for route in httproutes:
        meta, spec = route["metadata"], route.get("spec", {})
        dns = bool(meta.get("annotations", {}).get("homelab/dns-zone"))
        for rule in spec.get("rules", []):
            section = rule.get("name")
            policies = apps.get((meta["name"], section), []) + (apps.get((meta["name"], None), []) if section else [])
            matches = [m.get("path", {}) for m in rule.get("matches", [])] or [{"type": "PathPrefix", "value": "/"}]
            for host in spec.get("hostnames", []):
                for m in matches:
                    out.append({
                        "host": host, "path": m.get("value", "/"), "kind": m.get("type", "PathPrefix"),
                        "dns": dns, "route": meta["name"], "section": section or "",
                        "policies": policies,
                        "access": any(decision.get(p) == "allow" for p in policies),
                    })
    return out


def best(candidates, host, path):
    scored = [(path_score(path, c["kind"], c["path"]), c) for c in candidates if c["host"] == host]
    scored = [(s, c) for s, c in scored if s is not None]
    return max(scored, key=lambda sc: sc[0])[1] if scored else None


def declared_targets():
    ingresses = kube_list("/apis/networking.k8s.io/v1/ingresses")
    ingressroutes = kube_list("/apis/traefik.io/v1alpha1/ingressroutes")
    httproutes = kube_list(f"/apis/gateway.networking.k8s.io/v1/namespaces/{CFGATE_NS}/httproutes")
    apps = kube_list(f"/apis/cfgate.io/v1alpha1/namespaces/{CFGATE_NS}/cloudflareaccessapplications")
    policies = kube_list(f"/apis/cfgate.io/v1alpha1/namespaces/{CFGATE_NS}/cloudflareaccesspolicies")
    ns, name = AUTHELIA_CM.split("/", 1)
    try:
        cm = kube_get(f"/api/v1/namespaces/{ns}/configmaps/{name}")
        config = next(iter(cm.get("data", {}).values()), "")
        rules = parse_access_rules(config)
    except Exception as e:  # groups are a nice-to-have; the map still works
        print(f"authelia config: {e}", file=sys.stderr)
        rules = None

    traefik = traefik_routes(ingresses, ingressroutes)
    tunnel = tunnel_rules(httproutes, apps, policies)

    keys = []
    for r in traefik + tunnel:
        k = (r["host"], r["path"] or "/")
        if r["host"] and k not in keys:
            keys.append(k)

    targets = []
    for host, path in keys:
        tr = best(traefik, host, path)
        tu = best(tunnel, host, path)
        home = D_NONE
        if tr and "websecure" in tr["entrypoints"]:
            home = D_AUTHELIA if tr["authelia"] else D_APP
        internet = D_NONE
        if tr and tu and tu["dns"] and "public" in tr["entrypoints"]:
            if tu["access"]:
                internet = D_ACCESS_AUTHELIA if tr["authelia"] else D_ACCESS_APP
            else:
                internet = D_AUTHELIA if tr["authelia"] else D_APP
        authelia = bool(tr and tr["authelia"])
        groups = "" if not authelia else ("?" if rules is None else authelia_groups(rules, host) or "nobody")
        targets.append({
            "host": host, "path": path,
            "declared": {"internet": internet, "home": home},
            "app_namespace": tr["namespace"] if tr else "",
            "ingress": tr["name"] if tr else "",
            "route": f'{tu["route"]}{"/" + tu["section"] if tu["section"] else ""}' if tu else "",
            "access_policies": ", ".join(tu["policies"]) if tu and internet else "",
            "authelia_groups": groups,
        })
    return targets


# --- Probes ------------------------------------------------------------------------

TLS = ssl.create_default_context()
# Second try after a certificate failure, to still see which gate answers
INSECURE = ssl.create_default_context()
INSECURE.check_hostname = False
INSECURE.verify_mode = ssl.CERT_NONE


class PinnedHTTPS(http.client.HTTPSConnection):
    """HTTPS to a fixed address, with SNI, Host and certificate check for the host."""

    def __init__(self, host, addr, port, ctx):
        super().__init__(host, port, timeout=TIMEOUT, context=ctx)
        self._addr = addr

    def connect(self):
        sock = socket.create_connection((self._addr, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def public_a(host):
    """IPv4 addresses public DNS returns for host; [] for NXDOMAIN / no A record."""
    url = DOH_URL + "?" + urllib.parse.urlencode({"name": host, "type": "A"})
    req = urllib.request.Request(url, headers={"Accept": "application/dns-json", "User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        data = json.load(r)
    if data.get("Status") not in (0, 3):
        raise RuntimeError(f"DNS status {data.get('Status')}")
    return [a["data"] for a in data.get("Answer", []) if a.get("type") == 1]


def request(host, path, addr, port, ctx):
    conn = PinnedHTTPS(host, addr, port, ctx)
    try:
        conn.request("GET", path, headers={
            "Accept": "text/html,application/xhtml+xml",
            "User-Agent": USER_AGENT,
        })
        resp = conn.getresponse()
        resp.read(65536)
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}
    finally:
        conn.close()


def classify(host, status, headers):
    loc = headers.get("location", "")
    if 300 <= status < 400 and loc:
        u = urllib.parse.urlsplit(urllib.parse.urljoin(f"https://{host}/", loc))
        target = u.hostname or ""
        if target.endswith(".cloudflareaccess.com") or u.path.startswith("/cdn-cgi/access/"):
            return O_ACCESS, f"{status} to Cloudflare Access"
        if target in AUTH_HOSTS and u.path in ("", "/") and "rd=" in u.query:
            return O_AUTHELIA, f"{status} to Authelia"
        return O_APP, f"{status} to {target + u.path if target != host else u.path}"
    cloudflare = headers.get("server", "") == "cloudflare"
    if status == 403 and cloudflare and ("cf-mitigated" in headers or "cf-ray" in headers):
        return O_FIREWALL, f"{status} Cloudflare firewall"
    if status == 404:
        return O_NOT_FOUND, "404"
    if status in (502, 503, 504) or (cloudflare and 520 <= status <= 530):
        return O_UNAVAILABLE, str(status)
    return O_APP, str(status)


def probe(host, path, side):
    """(observed code, detail, http status or 0, certificate valid)."""
    try:
        if side == "home":
            addr, _, port = TRAEFIK_ADDR.rpartition(":")
            port = int(port)
        else:
            ips = public_a(host)
            if not ips:
                return O_UNPUBLISHED, "not in public DNS", 0, True
            addr, port = ips[0], 443
        cert_ok, note = True, ""
        try:
            status, headers = request(host, path, addr, port, TLS)
        except ssl.SSLCertVerificationError as e:
            cert_ok, note = False, f"bad certificate ({e.verify_message}), "
            status, headers = request(host, path, addr, port, INSECURE)
    except (OSError, http.client.HTTPException, RuntimeError, ValueError) as e:
        return O_ERROR, type(e).__name__ + (f": {e}" if str(e) else ""), 0, False
    code, detail = classify(host, status, headers)
    return code, note + detail, status, cert_ok


# --- Metrics -----------------------------------------------------------------------

def esc(v):
    return str(v).replace("\\", "\\\\").replace("\n", " ").replace('"', '\\"')


def labels(**kw):
    return "{" + ",".join(f'{k}="{esc(v)}"' for k, v in kw.items()) + "}"


def render(targets, started, duration, errors):
    out = []

    def metric(name, help_, rows):
        out.append(f"# HELP {name} {help_}")
        out.append(f"# TYPE {name} gauge")
        out.extend(f"{name}{lbl} {val}" for lbl, val in rows)

    def per_side(key):
        return [(labels(target=t["host"] + t["path"], host=t["host"], path=t["path"], side=s), t[key][s])
                for t in targets for s in ("internet", "home")]

    metric("homelab_exposure_info", "One series per host and path, with what serves it.",
           [(labels(target=t["host"] + t["path"], host=t["host"], path=t["path"],
                    app_namespace=t["app_namespace"], ingress=t["ingress"], route=t["route"],
                    access_policies=t["access_policies"], authelia_groups=t["authelia_groups"]), 1)
            for t in targets])
    metric("homelab_exposure_declared",
           "Gates the config puts in front of host+path on a side: 0 not reachable, 1 app login only, "
           "2 Authelia, 3 Cloudflare Access then app login, 4 Cloudflare Access then Authelia.",
           per_side("declared"))
    metric("homelab_exposure_observed",
           "Answer to an anonymous request: -1 error, 0 not in public DNS, 1 app answered, 2 Authelia login, "
           "3 Cloudflare Access login, 5 Cloudflare firewall, 6 404, 7 unavailable (5xx).",
           per_side("observed"))
    metric("homelab_exposure_mismatch",
           "1 if the observed answer is not one the declared state allows, or the certificate is invalid.",
           per_side("mismatch"))
    metric("homelab_exposure_certificate_ok", "0 if the certificate served for the host failed verification.",
           per_side("cert_ok"))
    metric("homelab_exposure_http_status", "HTTP status of the probe (0: no response).", per_side("status"))
    metric("homelab_exposure_probe_detail",
           "What the probe got (detail) and what the config expects it to get (expected), in words.",
           [(labels(target=t["host"] + t["path"], host=t["host"], path=t["path"], side=s, detail=t["detail"][s],
                    expected=EXPECTED[s].get(t["declared"][s], "?") + ", valid certificate"), 1)
            for t in targets for s in ("internet", "home")])
    metric("homelab_exposure_targets", "Host+path combinations found.", [("", len(targets))])
    metric("homelab_exposure_last_run_timestamp_seconds", "When the last pass finished.", [("", f"{started + duration:.0f}")])
    metric("homelab_exposure_run_duration_seconds", "How long the last pass took.", [("", f"{duration:.2f}")])
    metric("homelab_exposure_run_errors", "1 if the last pass could not read the cluster.", [("", errors)])
    return "\n".join(out) + "\n"


# --- Main loop ---------------------------------------------------------------------

state = {"text": "", "last": 0.0}


def run_once():
    started = time.time()
    targets = declared_targets()
    with concurrent.futures.ThreadPoolExecutor(WORKERS) as pool:
        jobs = {(i, s): pool.submit(probe, t["host"], t["path"], s)
                for i, t in enumerate(targets) for s in ("internet", "home")}
        for (i, s), job in jobs.items():
            t = targets[i]
            code, detail, status, cert_ok = job.result()
            t.setdefault("observed", {})[s] = code
            t.setdefault("detail", {})[s] = detail
            t.setdefault("status", {})[s] = status
            t.setdefault("cert_ok", {})[s] = int(cert_ok)
            allowed = ALLOWED[s].get(t["declared"][s], set())
            t.setdefault("mismatch", {})[s] = 0 if code in allowed and cert_ok else 1
    targets.sort(key=lambda t: (t["host"], t["path"]))
    return targets, started, time.time() - started


def loop():
    while True:
        try:
            targets, started, duration = run_once()
            state["text"] = render(targets, started, duration, 0)
            state["last"] = time.time()
            bad = sum(t["mismatch"][s] for t in targets for s in ("internet", "home"))
            print(f"pass: {len(targets)} targets, {bad} mismatches, {duration:.1f}s", flush=True)
        except Exception as e:
            print(f"pass failed: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            # Keep the last results, flag the failed pass
            state["text"] = re.sub(r"(?m)^homelab_exposure_run_errors .*$", "homelab_exposure_run_errors 1",
                                   state["text"])
        time.sleep(INTERVAL)


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/metrics":
            body, code = (state["text"].encode(), 200) if state["text"] else (b"no pass yet\n", 503)
        elif self.path == "/healthz":
            # Fresh: a pass finished within 3 intervals (or the process is younger than that)
            fresh = time.time() - (state["last"] or START) < 3 * INTERVAL
            body, code = (b"ok\n", 200) if fresh else (b"stale\n", 503)
        else:
            body, code = b"not found\n", 404
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


START = time.time()

if __name__ == "__main__":
    if LOCAL:
        names = {D_NONE: "-", D_APP: "app", D_AUTHELIA: "authelia", D_ACCESS_APP: "access>app",
                 D_ACCESS_AUTHELIA: "access>authelia"}
        targets, _, duration = run_once()
        for t in targets:
            print(f'{t["host"] + t["path"]:<55} '
                  + "  ".join(f'{s}: {names[t["declared"][s]]:<15} {t["detail"][s]:<32} {"MISMATCH" if t["mismatch"][s] else "ok"}'
                              for s in ("internet", "home"))
                  + f'  [{t["authelia_groups"]}] [{t["access_policies"]}]')
        print(f"{len(targets)} targets in {duration:.1f}s")
        sys.exit(0)
    threading.Thread(target=loop, daemon=True).start()
    http.server.ThreadingHTTPServer(("", PORT), Handler).serve_forever()
