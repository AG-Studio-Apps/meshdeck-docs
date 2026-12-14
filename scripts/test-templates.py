#!/usr/bin/env python3
"""Deploy every template in templates.json on the local Docker daemon, confirm
its containers come up running, and tear them down. Exits non-zero if any fail —
so a template with a bad image (e.g. a repo that no longer exists) or invalid
compose is caught in CI before it reaches the app."""
import json, os, subprocess, sys, tempfile, time

CATALOG = os.path.join(os.path.dirname(__file__), "..", "templates.json")
# Host ports for the deploys: below Linux's ephemeral range (32768-60999), so a runner's own
# outgoing connection can't already hold one ("failed programming external connectivity",
# 2026-11-09 kavita, 2026-11-16 pgadmin, each on a 390xx port). ~100 port variables today.
PORT = [20000]

def value_for(v):
    if "PORT" in v["key"]:
        PORT[0] += 1
        return str(PORT[0])
    return "Testpass123!" if v["isSecret"] else (v["defaultValue"] or "test")

def run(args, env, timeout):
    return subprocess.run(args, env=env, capture_output=True, text=True, timeout=timeout)

def default_port_collisions(t):
    """Two port vars sharing a default host port would clash on a default deploy — but CI
    assigns unique ports, so it wouldn't otherwise be caught. Return {port: [keys]} for clashes."""
    seen = {}
    for v in t["variables"]:
        if "PORT" in v["key"] and v.get("defaultValue"):
            seen.setdefault(v["defaultValue"], []).append(v["key"])
    return {p: ks for p, ks in seen.items() if len(ks) > 1}

def validate(t):
    """A super stack (e.g. a VPN killswitch) can't fully deploy in CI — its download client has
    no network until the VPN connects with real credentials, and it pulls ~10 heavy images. So
    validate the compose parses and interpolates (NOT a runtime guarantee); the owner verifies
    the VPN path live."""
    env = dict(os.environ)
    for v in t["variables"]:
        env[v["key"]] = value_for(v)
    with tempfile.NamedTemporaryFile("w", suffix=".yml", delete=False) as f:
        f.write(t["compose"]); path = f.name
    try:
        res = run(["docker", "compose", "-f", path, "config", "-q"], env, 60)
        if res.returncode != 0:
            return False, (res.stderr.strip().splitlines() or [""])[-1][:200]
        return True, "config valid (super stack — not deployed in CI)"
    except subprocess.TimeoutExpired:
        return False, "config timed out"
    finally:
        os.unlink(path)

def test(t):
    proj = "mdtest-" + t["id"]
    env = dict(os.environ)
    for v in t["variables"]:
        env[v["key"]] = value_for(v)
    with tempfile.NamedTemporaryFile("w", suffix=".yml", delete=False) as f:
        f.write(t["compose"]); path = f.name
    base = ["docker", "compose", "-p", proj, "-f", path]
    try:
        # The weekly full sweep pulls ~60 images; a registry's rate limit (toomanyrequests) or a stalled
        # download is not a template fault, so the pull is retried with a backoff before the deploy
        # (2026-10-26: freshrss, bookstack rate-limited; 2026-12-14: nextcloud's pull ran past 240 s, then
        # the same image pulled in 34 s for nextcloud-suite). Layers that finished downloading are kept, so a retry
        # picks up where the last try got to.
        for wait in (5, 15, 45, None):
            try:
                pull = run(base + ["pull", "--quiet"], env, 240)
                if pull.returncode == 0 or "toomanyrequests" not in pull.stderr.lower():
                    break
                reason = "registry rate limit"
            except subprocess.TimeoutExpired:
                if wait is None:
                    return False, "image pull timed out (4 tries)"
                reason = "image pull timed out"
            if wait is None:
                break
            print(f"      {t['id']:16} {reason}; pulling again in {wait}s", flush=True)
            time.sleep(wait)
        up = run(base + ["up", "-d"], env, 240)
        if up.returncode != 0:
            return False, (up.stderr.strip().splitlines() or [""])[-1][:200]
        # Poll up to 60s: a multi-service app waits on its DB's healthcheck.
        states, bad = [], []
        for _ in range(12):
            time.sleep(5)
            ps = run(base + ["ps", "--format", "json"], env, 30)
            states = [json.loads(l) for l in ps.stdout.strip().splitlines() if l.strip()]
            bad = [s for s in states if s.get("State") != "running" or "Restarting" in (s.get("Status") or "")]
            if states and not bad:
                return True, ", ".join(s.get("Service") for s in states)
        if not states:
            return False, "no containers started"
        return False, ", ".join(f"{s.get('Service')}={s.get('State')}" for s in bad)
    except subprocess.TimeoutExpired as e:
        return False, f"timed out ({e.cmd[6]})"
    finally:
        # A teardown that runs past its limit must not stop the sweep: a TimeoutExpired here would escape
        # test() and skip every template after this one. Its result stands; ports are unique per template,
        # so a stack left running can't collide with the next deploy, and the runner is discarded at the end.
        try:
            run(base + ["down", "-v", "--remove-orphans"], env, 120)
        except subprocess.TimeoutExpired:
            print(f"      {t['id']:16} teardown timed out; carrying on", flush=True)
        os.unlink(path)

# Super stacks that can't fully deploy in CI: a real VPN credential (killswitch) gates startup
# (media-stack, media-stack-wg), or the stack is too heavy for a shared runner (immich: ~3 GB of
# images + a first-boot DB migration; localai: ~5 GB of images + a first-boot model download).
# These are config-validated, not deployed; the owner verifies them live. Every other super stack
# (e.g. observability, smart-home) deploys fully.
VALIDATE_ONLY = {"media-stack", "media-stack-wg", "immich", "localai", "authentik"}

def changed_ids(cat):
    """Template ids that are new or whose definition changed vs the previous commit — so a push
    tests only what it touched (the catalog is large; pulling every image each push trips registry
    rate limits). Returns None to mean "test everything": TEST_ALL is set (manual/scheduled run), or
    there is no previous commit to diff against."""
    if os.environ.get("TEST_ALL"):
        return None
    prev = subprocess.run(["git", "show", "HEAD~1:templates.json"], capture_output=True, text=True)
    if prev.returncode != 0:
        return None  # shallow clone / first commit — no baseline, test all
    old = {t["id"]: t for t in json.loads(prev.stdout)["templates"]}
    return {t["id"] for t in cat["templates"] if old.get(t["id"]) != t}

def main():
    cat = json.load(open(CATALOG))
    only = changed_ids(cat)
    templates = cat["templates"] if only is None else [t for t in cat["templates"] if t["id"] in only]
    if only is not None:
        print(f"Testing {len(templates)} changed template(s), skipping "
              f"{len(cat['templates']) - len(templates)} unchanged.", flush=True)
        if not templates:
            print("No template changes to test."); return
    failures = []
    for t in templates:
        clashes = default_port_collisions(t)
        if clashes:
            print(f"FAIL  {t['id']:16} default port collision: {clashes}", flush=True)
            failures.append(t["id"])
            continue
        ok, detail = validate(t) if t["id"] in VALIDATE_ONLY else test(t)
        print(f"{'OK  ' if ok else 'FAIL'}  {t['id']:16} {detail}", flush=True)
        if not ok:
            failures.append(t["id"])
    total = len(templates)
    print(f"\n{total - len(failures)}/{total} templates OK")
    if failures:
        print("FAILED:", ", ".join(failures))
        sys.exit(1)

if __name__ == "__main__":
    main()
