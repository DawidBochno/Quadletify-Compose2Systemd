"""Run: python test_quadletify.py  (prints OK or raises)"""
import yaml

from quadletify import WARN, convert, interpolate

COMPOSE = """
services:
  web:
    image: nginx:alpine
    restart: unless-stopped
    depends_on: [db]
    ports:
      - "8080:80"
      - target: 443
        published: 8443
        protocol: tcp
      - "127.0.0.1:9000:9000/udp"
    environment:
      TZ: Europe/Warsaw
      GREETING: hello world
      EMPTY:
    env_file: ./web.env
    volumes:
      - ./html:/usr/share/nginx/html:ro
      - assets:/srv/assets
      - type: tmpfs
        target: /run/cache
    networks: [front, back]
    labels:
      - "traefik.enable=true"
    cap_drop: [ALL]
    healthcheck:
      test: ["CMD", "curl", "-f", "http://localhost/"]
      interval: 30s
      retries: 3
      start_period: 5
    deploy:
      resources:
        limits: {memory: 512m, cpus: "0.5"}
  db:
    image: postgres:16
    restart: always
    environment:
      - POSTGRES_PASSWORD=secret
    volumes:
      - dbdata:/var/lib/postgresql/data
      - shared:/mnt/shared
    networks: [back]
    user: "999:999"
    stop_grace_period: 1m
volumes:
  assets:
  dbdata:
    driver: local
  shared:
    external: true
networks:
  front:
  back:
    internal: true
"""

files = convert(yaml.safe_load(COMPOSE), "/opt/stack", "demo")
web, db = files["web.container"], files["db.container"]

assert set(files) == {"web.container", "db.container", "assets.volume",
                      "dbdata.volume", "front.network", "back.network"}, files.keys()

# ordering + restart mapping
assert "Requires=db.service" in web and "After=db.service" in web
assert "[Service]\nRestart=always" in web  # unless-stopped -> always
assert "Restart=always" in db

# ports, all three syntaxes
assert "PublishPort=8080:80" in web
assert "PublishPort=8443:443" in web
assert "PublishPort=127.0.0.1:9000:9000/udp" in web

# env: mapping + list + quoting of values with spaces
assert "Environment=TZ=Europe/Warsaw" in web
assert 'Environment=GREETING="hello world"' in web
assert 'Environment=EMPTY=""' in web
assert "Environment=POSTGRES_PASSWORD=secret" in db
assert "EnvironmentFile=/opt/stack/web.env" in web

# volumes: relative -> absolute, named -> .volume, external -> bare, tmpfs
assert "Volume=/opt/stack/html:/usr/share/nginx/html:ro" in web
assert "Volume=assets.volume:/srv/assets" in web
assert "Tmpfs=/run/cache" in web
assert "Volume=dbdata.volume:/var/lib/postgresql/data" in db
assert "Volume=shared:/mnt/shared" in db  # external: no unit generated

# networks
assert "Network=front.network" in web and "Network=back.network" in web
assert "Internal=true" in files["back.network"]
assert "Driver=local" in files["dbdata.volume"]
assert "[Volume]" in files["assets.volume"]  # group must exist even when empty

# misc
assert "HealthCmd=\"curl -f http://localhost/\"" in web
assert "HealthInterval=30s" in web and "HealthStartPeriod=5s" in web
assert "PodmanArgs=--memory=512m" in web and "PodmanArgs=--cpus=0.5" in web
assert "DropCapability=ALL" in web
assert "User=999:999" in db and "TimeoutStopSec=1m" in db
assert web.endswith("[Install]\nWantedBy=default.target\n")

# ${VAR} interpolation happens before conversion, exactly as compose does it
env = {"TAG": "1.2.3", "EMPTY": ""}
assert interpolate("nginx:${TAG}", env) == "nginx:1.2.3"
assert interpolate("$TAG-x", env) == "1.2.3-x"
assert interpolate("${MISSING:-fallback}", env) == "fallback"
assert interpolate("${EMPTY:-fallback}", env) == "fallback"
assert interpolate("$$LITERAL", env) == "$LITERAL"  # $$ is an escaped dollar
assert interpolate("${EMPTY-fallback}", env) == ""  # no colon: empty still counts as set
assert interpolate("${TAG:+yes}", env) == "yes"
assert interpolate("${MISSING:+yes}", env) == ""
assert interpolate({"a": ["${TAG}"]}, env) == {"a": ["1.2.3"]}  # walks nested structures

WARN.clear()
assert interpolate("${MISSING:?set me}", env) == ""  # not silently used as a default
assert any("set me" in w for w in WARN), WARN

# systemd-specific escaping: % is a specifier, $ is expanded inside ExecStart
esc = convert(yaml.safe_load(
    'services:\n  a:\n    image: i\n    command: sh -c "echo $HOME"\n'
    '    environment: {RATE: "50%"}\n'), "/x", "p")["a.container"]
assert "Environment=RATE=50%%" in esc, esc
assert 'Exec=sh -c "echo $$HOME"' in esc, esc

# list form is argv: arguments with spaces or quotes must stay one argument
argv = convert(yaml.safe_load(
    'services:\n  a:\n    image: i\n    command: ["sh", "-c", "echo $HOME done"]\n'
    '    entrypoint: ["/bin/x"]\n'
    '    healthcheck: {test: ["CMD", "sh", "-c", "exit 0"]}\n'
    '  b:\n    image: i\n    healthcheck: {test: ["CMD-SHELL", "test $HOME || exit 1"]}\n'), "/x", "p")
a, b = argv["a.container"], argv["b.container"]
assert 'Exec=sh -c "echo $$HOME done"' in a, a
assert "Entrypoint=/bin/x" in a, a
assert r'HealthCmd="sh -c \"exit 0\""' in a, a
assert 'HealthCmd="test $$HOME || exit 1"' in b, b

# host paths stay POSIX even when converting on Windows
win = convert(yaml.safe_load('services:\n  a:\n    image: i\n    volumes: ["./d:/d"]\n'),
              "/opt/stack", "p")["a.container"]
assert "Volume=/opt/stack/d:/d" in win, win

# unsupported bits are reported, not silently dropped
WARN.clear()
convert(yaml.safe_load(
    "services:\n  a:\n    build: .\n    restart: sometimes\n    environment: [TZ]\n"
    "    depends_on:\n      b:\n        condition: service_healthy\n"), "/x", "p")
assert any("build:" in w for w in WARN), WARN
assert any("sometimes" in w for w in WARN), WARN
assert any("service_healthy" in w for w in WARN), WARN
assert any("TZ is passed through" in w for w in WARN), WARN

print("OK")
