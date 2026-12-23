#!/usr/bin/env python3
"""Quadletify - Docker Compose -> Podman Quadlet (.container/.network/.volume).

    python quadletify.py docker-compose.yml -o ~/.config/containers/systemd
    systemctl --user daemon-reload && systemctl --user start <service>
"""
import argparse
import os
import posixpath
import re
import sys
from pathlib import Path

import yaml

# ---------------------------------------------------------------- helpers

WARN = []


def warn(msg):
    WARN.append(msg)


def as_list(v):
    """Compose accepts scalar / list / mapping for most fields."""
    if v is None:
        return []
    if isinstance(v, str):
        return [v]
    if isinstance(v, dict):
        return ["{}={}".format(k, "" if x is None else x) for k, x in v.items()]
    return [x if isinstance(x, (dict, str)) else str(x) for x in v]


def sysd_value(v):
    """Quote a value if systemd would otherwise split or mangle it."""
    s = str(v)
    if s == "" or re.search(r'[\s"\'\\]', s):
        return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return s


def duration(v):
    """Compose durations (1m30s, 500ms, 30) -> systemd-friendly string."""
    s = str(v).strip()
    return s if re.search(r"[a-z]", s) else s + "s"


def abspath(p, base):
    """Host paths are always POSIX - the units run on Linux even if we convert on Windows."""
    p = os.path.expanduser(p).replace("\\", "/")
    if not p.startswith("/"):
        p = posixpath.normpath(posixpath.join(base.replace("\\", "/"), p))
    if re.match(r"^[A-Za-z]:/", p):
        warn("host path {!r} is a Windows path - systemd on the target needs a "
             "Linux path; run with -b/--base to override".format(p))
    return p


# ------------------------------------------------------- ${VAR} interpolation

VAR_RE = re.compile(
    r"\$(?:(\$)|\{([A-Za-z_]\w*)(?:(:?)([-?+])([^}]*))?\}|([A-Za-z_]\w*))")


def read_dotenv(path):
    env = {}
    if not os.path.exists(path):
        return env
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            env[k.strip()] = v.strip().strip("'\"")
    return env


def interpolate(obj, env):
    """Compose expands ${VAR}, ${VAR:-default} and $VAR before anything else runs;
    $$ is an escaped literal $. Without this, units get the raw text."""
    if isinstance(obj, dict):
        return {k: interpolate(v, env) for k, v in obj.items()}
    if isinstance(obj, list):
        return [interpolate(v, env) for v in obj]
    if not isinstance(obj, str) or "$" not in obj:
        return obj

    def sub(m):
        if m.group(1):
            return "$"
        colon, op, arg = m.group(3), m.group(4), m.group(5)
        name = m.group(2) or m.group(6)
        val = env.get(name)
        # a ":" prefix makes an empty value count as unset, same as in a shell
        is_set = val is not None and (val != "" or not colon)
        if op == "-":
            return val if is_set else arg
        if op == "+":
            return arg if is_set else ""
        if op == "?" and not is_set:
            warn("{} is required but not set: {}".format(name, arg or m.group(0)))
        elif not is_set:
            warn("{} is not set - substituted with an empty string".format(name))
        return val if is_set else ""

    return VAR_RE.sub(sub, obj)


class Unit:
    """Ordered [Section] key=value bag; duplicate keys are legal in systemd."""

    def __init__(self, kind="Container"):
        self.sections = {"Unit": [], kind: [], "Service": [], "Install": []}
        self.kind = kind

    def add(self, section, key, value):
        if value is None or value == "":
            return
        # systemd expands %x specifiers everywhere in a unit file; %% is a literal %
        self.sections[section].append((key, str(value).replace("%", "%%")))

    def __str__(self):
        out = []
        for name, items in self.sections.items():
            if not items and name != self.kind:
                continue  # but the kind group must exist even when empty: quadlet keys off it
            out.append("[" + name + "]")
            out += ["{}={}".format(k, v) for k, v in items]
            out.append("")
        return "\n".join(out)


# ---------------------------------------------------------------- mapping

RESTART = {
    "no": "no",
    "always": "always",
    "unless-stopped": "always",  # closest systemd equivalent
    "on-failure": "on-failure",
}


def port_str(p):
    """Compose port (short string or long mapping) -> PublishPort= value."""
    if isinstance(p, dict):
        target = str(p["target"])
        host = "" if p.get("published") is None else str(p["published"])
        s = host + ":" + target if host else target
        if p.get("host_ip"):
            s = str(p["host_ip"]) + ":" + s
        proto = p.get("protocol", "tcp")
        return s if proto == "tcp" else s + "/" + proto
    return str(p)


def volume_str(v, base, named):
    """Compose volume -> Volume= value. Named volumes get their .volume unit name;
    relative host paths become absolute (systemd has no compose-file cwd)."""
    if isinstance(v, dict):
        if v.get("type") == "tmpfs":
            return None  # emitted as Tmpfs= instead
        src, dst = v.get("source", ""), v["target"]
        opts = "ro" if v.get("read_only") else ""
    else:
        parts = str(v).split(":")
        if len(parts) == 1:
            return parts[0]  # anonymous volume
        src, dst, opts = parts[0], parts[1], ":".join(parts[2:])

    if src in named:
        src = src + ".volume"
    elif src.startswith((".", "~")) or "/" in src:
        src = abspath(os.path.expanduser(src), base)
    return src + ":" + dst + (":" + opts if opts else "")


def healthcheck(u, hc):
    if hc.get("disable"):
        u.add("Container", "HealthCmd", "none")
        return
    test = hc.get("test")
    if isinstance(test, list):
        # CMD-SHELL holds one shell line; CMD holds argv, so each argument keeps its quoting
        if test[:1] == ["CMD-SHELL"]:
            test = " ".join(map(str, test[1:]))
        else:
            test = " ".join(map(sysd_value, test[1:] if test[:1] == ["CMD"] else test))
    if test:
        # HealthCmd ends up in ExecStart= too, same $ expansion as Exec=
        u.add("Container", "HealthCmd", sysd_value(test).replace("$", "$$"))
    for key, field in (("HealthInterval", "interval"),
                       ("HealthTimeout", "timeout"),
                       ("HealthStartPeriod", "start_period")):
        if hc.get(field):
            u.add("Container", key, duration(hc[field]))
    if hc.get("retries"):
        u.add("Container", "HealthRetries", hc["retries"])


def limits(u, svc):
    lim = ((svc.get("deploy") or {}).get("resources") or {}).get("limits") or {}
    if lim.get("memory"):
        u.add("Container", "PodmanArgs", "--memory=" + str(lim["memory"]))
    if lim.get("cpus"):
        u.add("Container", "PodmanArgs", "--cpus=" + str(lim["cpus"]))
    if svc.get("mem_limit"):
        u.add("Container", "PodmanArgs", "--memory=" + str(svc["mem_limit"]))
    if svc.get("shm_size"):
        u.add("Container", "PodmanArgs", "--shm-size=" + str(svc["shm_size"]))


def build_container(name, svc, base, named_vols, named_nets, project):
    u = Unit()
    u.add("Unit", "Description", name + " (generated from Docker Compose)")

    dep = svc.get("depends_on")
    for d in (list(dep) if isinstance(dep, dict) else as_list(dep)):
        u.add("Unit", "Requires", d + ".service")
        u.add("Unit", "After", d + ".service")
        if isinstance(dep, dict) and (dep[d] or {}).get("condition"):
            warn("{}: depends_on condition {!r} dropped - systemd only orders by start, "
                 "add a wait loop or Quadlet Notify= if you need readiness"
                 .format(name, dep[d]["condition"]))

    if svc.get("build") and not svc.get("image"):
        warn("{}: 'build:' has no Quadlet equivalent - build the image first "
             "(podman build -t localhost/{}_{} ...) or write a .build unit"
             .format(name, project, name))
    u.add("Container", "Image",
          svc.get("image") or "localhost/{}_{}:latest".format(project, name))
    u.add("Container", "ContainerName", svc.get("container_name") or name)

    # Exec/Entrypoint end up in ExecStart=, where systemd expands $VAR - $$ keeps it literal
    for key, field in (("Entrypoint", "entrypoint"), ("Exec", "command")):
        val = svc.get(field)
        if val:
            val = val if isinstance(val, str) else " ".join(map(sysd_value, val))
            u.add("Container", key, val.replace("$", "$$"))

    for e in as_list(svc.get("environment")):
        k, sep, v = e.partition("=")
        if not sep:  # `- TZ` means "take it from the host"; Environment= cannot express that
            u.add("Container", "PodmanArgs", "--env=" + k)
            warn("{}: {} is passed through from the host, but a systemd unit starts with an "
                 "almost empty environment - set an explicit value".format(name, k))
        else:
            u.add("Container", "Environment", k + "=" + sysd_value(v))
    for f in as_list(svc.get("env_file")):
        u.add("Container", "EnvironmentFile",
              abspath(f["path"] if isinstance(f, dict) else f, base))

    for p in svc.get("ports") or []:
        u.add("Container", "PublishPort", port_str(p))
    for p in svc.get("expose") or []:
        u.add("Container", "ExposeHostPort", p)

    for v in svc.get("volumes") or []:
        s = volume_str(v, base, named_vols)
        if s:
            u.add("Container", "Volume", s)
        elif isinstance(v, dict):
            u.add("Container", "Tmpfs", v["target"])
    for t in as_list(svc.get("tmpfs")):
        u.add("Container", "Tmpfs", t)

    if svc.get("network_mode"):
        u.add("Container", "Network", str(svc["network_mode"]).replace("service:", "container:"))
    else:
        for n in (svc.get("networks") or {}):
            u.add("Container", "Network", n + ".network" if n in named_nets else n)

    for label in as_list(svc.get("labels")):
        u.add("Container", "Label", sysd_value(label))
    for c in svc.get("cap_add") or []:
        u.add("Container", "AddCapability", c)
    for c in svc.get("cap_drop") or []:
        u.add("Container", "DropCapability", c)
    for d in svc.get("devices") or []:
        u.add("Container", "AddDevice", d)
    for h in as_list(svc.get("extra_hosts")):
        u.add("Container", "AddHost", h.replace("=", ":", 1))
    for d in as_list(svc.get("dns")):
        u.add("Container", "DNS", d)
    for s in as_list(svc.get("sysctls")):
        u.add("Container", "Sysctl", s)
    for o in svc.get("security_opt") or []:
        u.add("Container", "PodmanArgs", "--security-opt=" + o)
    for ul, val in (svc.get("ulimits") or {}).items():
        if isinstance(val, dict):
            val = "{}:{}".format(val["soft"], val["hard"])
        u.add("Container", "Ulimit", "{}={}".format(ul, val))

    u.add("Container", "User", svc.get("user"))
    u.add("Container", "HostName", svc.get("hostname"))
    u.add("Container", "WorkingDir", svc.get("working_dir"))
    if svc.get("read_only"):
        u.add("Container", "ReadOnly", "true")
    if svc.get("init"):
        u.add("Container", "RunInit", "true")
    if svc.get("privileged"):
        u.add("Container", "PodmanArgs", "--privileged")
    if svc.get("stdin_open"):
        u.add("Container", "PodmanArgs", "--interactive")
    if svc.get("tty"):
        u.add("Container", "PodmanArgs", "--tty")
    if (svc.get("logging") or {}).get("driver"):
        u.add("Container", "LogDriver", svc["logging"]["driver"])
    if svc.get("healthcheck"):
        healthcheck(u, svc["healthcheck"])
    limits(u, svc)

    if svc.get("restart"):
        policy = str(svc["restart"]).split(":")[0]
        r = RESTART.get(policy)
        if r is None:
            warn("{}: unknown restart policy {!r}, using on-failure".format(name, policy))
            r = "on-failure"
        u.add("Service", "Restart", r)
    if svc.get("stop_grace_period"):
        u.add("Service", "TimeoutStopSec", duration(svc["stop_grace_period"]))

    for key in ("profiles", "scale", "configs", "secrets", "pid", "cgroup_parent"):
        if svc.get(key):
            warn("{}: '{}:' not converted".format(name, key))

    u.add("Install", "WantedBy", "default.target")
    return u


def build_volume(name, spec):
    spec = spec or {}
    u = Unit("Volume")
    u.add("Unit", "Description", "Volume " + name)
    u.add("Volume", "VolumeName", spec.get("name"))
    u.add("Volume", "Driver", spec.get("driver"))
    for k, v in (spec.get("driver_opts") or {}).items():
        u.add("Volume", "Options", "{}={}".format(k, v))
    for label in as_list(spec.get("labels")):
        u.add("Volume", "Label", sysd_value(label))
    return u


def build_network(name, spec):
    spec = spec or {}
    u = Unit("Network")
    u.add("Unit", "Description", "Network " + name)
    u.add("Network", "NetworkName", spec.get("name"))
    u.add("Network", "Driver", spec.get("driver"))
    if spec.get("internal"):
        u.add("Network", "Internal", "true")
    for cfg in ((spec.get("ipam") or {}).get("config") or []):
        u.add("Network", "Subnet", cfg.get("subnet"))
        u.add("Network", "Gateway", cfg.get("gateway"))
    for label in as_list(spec.get("labels")):
        u.add("Network", "Label", sysd_value(label))
    return u


# ---------------------------------------------------------------- driver

def convert(compose, base, project):
    """Compose dict -> {filename: unit content}. `base` resolves relative host paths."""
    volumes = compose.get("volumes") or {}
    networks = compose.get("networks") or {}
    ext_vol = {k for k, v in volumes.items() if (v or {}).get("external")}
    ext_net = {k for k, v in networks.items() if (v or {}).get("external")}
    files = {}

    for n, spec in volumes.items():
        if n not in ext_vol:  # external ones already exist, referenced by bare name
            files[n + ".volume"] = str(build_volume(n, spec))
    for n, spec in networks.items():
        if n not in ext_net:
            files[n + ".network"] = str(build_network(n, spec))
    for name, svc in (compose.get("services") or {}).items():
        files[name + ".container"] = str(build_container(
            name, svc or {}, base, set(volumes) - ext_vol, set(networks) - ext_net, project))
    return files


def main(argv=None):
    ap = argparse.ArgumentParser(description="Docker Compose -> Podman Quadlet")
    ap.add_argument("compose", nargs="+", help="docker-compose.yml (repeat to merge overrides)")
    ap.add_argument("-o", "--out", default=".", help="output dir (default: .)")
    ap.add_argument("-p", "--project", help="project name (default: compose file's dir)")
    ap.add_argument("-b", "--base", help="dir relative host paths resolve against on the "
                                         "TARGET machine (default: the compose file's dir)")
    ap.add_argument("-n", "--dry-run", action="store_true", help="print instead of writing")
    a = ap.parse_args(argv)

    src = os.path.dirname(os.path.abspath(a.compose[0]))
    base = a.base or src
    env = dict(read_dotenv(os.path.join(src, ".env")), **os.environ)

    merged = {}
    for f in a.compose:
        with open(f, encoding="utf-8") as fh:
            doc = interpolate(yaml.safe_load(fh) or {}, env)
        for key in ("services", "volumes", "networks"):
            merged.setdefault(key, {}).update(doc.get(key) or {})

    files = convert(merged, base, a.project or Path(src).name)

    for name, content in sorted(files.items()):
        if a.dry_run:
            print("### " + name + "\n" + content)
        else:
            out = Path(a.out) / name
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(content, encoding="utf-8")
            print("wrote " + str(out))

    for w in WARN:
        print("warning: " + w, file=sys.stderr)
    if not a.dry_run:
        print("\nnext: systemctl --user daemon-reload && systemctl --user start <name>",
              file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
