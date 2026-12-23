# Quadletify

Konwerter `docker-compose.yml` → **Podman Quadlet** (`.container`, `.volume`, `.network`).

Wrzucasz gotowy plik Compose, dostajesz natywne jednostki systemd, które Podman
generuje w usługi (`web.container` → `web.service`). Wolumeny, zmienne środowiskowe,
sieci, healthchecki i reguły restartu są mapowane na klucze Quadleta — bez pośrednictwa
manifestów Kubernetesa.

## Dlaczego

`kompose` produkuje manifesty Kubernetes: rozwlekłe, częściowo przestarzałe i wymagające
klastra. Quadlet to standardowy sposób uruchamiania kontenerów pod systemd w RHEL, Fedorze
i Debianie — działa **rootless**, integruje się z `systemctl --user`, `journalctl`
i zależnościami między usługami. Brakowało prostego mostu z Compose'a.

## Wymagania

- Python 3.11+
- `PyYAML` (jedyna zależność)
- Podman **5.0+** po stronie docelowej (część generowanych kluczy — `Entrypoint=`, `AddHost=` —
  pojawiła się dopiero w 5.0; podstawowa konwersja działa od 4.4, `.network`/`.volume` od 4.5)

```bash
pip install pyyaml
```

## Użycie

```bash
python quadletify.py docker-compose.yml -o ~/.config/containers/systemd
```

| Flaga | Znaczenie |
|---|---|
| `-o, --out DIR` | katalog wyjściowy (domyślnie `.`) |
| `-p, --project NAZWA` | nazwa projektu dla obrazów budowanych lokalnie (domyślnie nazwa katalogu z plikiem Compose) |
| `-b, --base DIR` | katalog, względem którego rozwijane są względne ścieżki hosta **na maszynie docelowej** (domyślnie katalog pliku Compose) |
| `-n, --dry-run` | wypisz na stdout zamiast zapisywać pliki |

`--base` jest potrzebne, gdy konwertujesz gdzie indziej niż wdrażasz — np. na Windowsie
albo w CI. Bez niego `./html:/srv` rozwinie się do ścieżki maszyny, na której uruchomiłeś
konwerter (konwerter ostrzeże, jeśli wyjdzie z tego ścieżka windowsowa).

```bash
python quadletify.py docker-compose.yml -b /opt/stack -o ./units
```

Kilka plików scala się przez podanie ich po kolei (override wygrywa):

```bash
python quadletify.py docker-compose.yml docker-compose.prod.yml -o ./units
```

### Gdzie kłaść wynik

| Tryb | Katalog |
|---|---|
| rootless (zalecany) | `~/.config/containers/systemd/` |
| root | `/etc/containers/systemd/` |

Potem:

```bash
systemctl --user daemon-reload
systemctl --user start web
journalctl --user -u web -f
```

Aby usługi startowały bez zalogowanego użytkownika:

```bash
loginctl enable-linger $USER
```

## Przykład

`demo.yml`:

```yaml
services:
  web:
    image: nginx:alpine
    restart: unless-stopped
    depends_on: [db]
    ports: ["8080:80"]
    volumes:
      - ./html:/usr/share/nginx/html:ro
    networks: [back]
  db:
    image: postgres:16
    restart: always
    environment:
      POSTGRES_PASSWORD: secret
    volumes:
      - dbdata:/var/lib/postgresql/data
    networks: [back]
volumes:
  dbdata:
networks:
  back:
```

Wynik — `web.container`:

```ini
[Unit]
Description=web (generated from Docker Compose)
Requires=db.service
After=db.service

[Container]
Image=nginx:alpine
ContainerName=web
PublishPort=8080:80
Volume=/opt/stack/html:/usr/share/nginx/html:ro
Network=back.network

[Service]
Restart=always

[Install]
WantedBy=default.target
```

Plus `db.container`, `dbdata.volume` i `back.network`.

## Tablica mapowania

| Compose | Quadlet | Uwagi |
|---|---|---|
| `image` | `Image=` | brak `image` przy `build:` → `localhost/<projekt>_<usługa>:latest` |
| `container_name` | `ContainerName=` | domyślnie nazwa usługi |
| `command` / `entrypoint` | `Exec=` / `Entrypoint=` | w liście argumenty ze spacjami i cudzysłowami są cytowane |
| `ports` | `PublishPort=` | obsługiwane `"8080:80"`, `"127.0.0.1:9000:9000/udp"` i składnia długa (`target`/`published`/`host_ip`/`protocol`) |
| `expose` | `ExposeHostPort=` | |
| `environment` | `Environment=` | mapa i lista; patrz [Znaki specjalne systemd](#znaki-specjalne-systemd) |
| `env_file` | `EnvironmentFile=` | ścieżka zamieniana na absolutną |
| `volumes` | `Volume=` / `Tmpfs=` | patrz [Wolumeny](#wolumeny) |
| `tmpfs` | `Tmpfs=` | |
| `networks` | `Network=<nazwa>.network` | sieci `external: true` referowane gołą nazwą |
| `network_mode` | `Network=` | `service:x` → `container:x` |
| `depends_on` | `Requires=` + `After=` | działa też ze składnią mapy; `condition:` jest pomijane z ostrzeżeniem |
| `restart` | `[Service] Restart=` | `unless-stopped` → `always` (najbliższy odpowiednik systemd) |
| `stop_grace_period` | `[Service] TimeoutStopSec=` | |
| `healthcheck` | `HealthCmd/Interval/Timeout/StartPeriod/Retries` | `CMD`/`CMD-SHELL` rozpakowywane; `disable: true` → `HealthCmd=none` |
| `user`, `hostname`, `working_dir` | `User=`, `HostName=`, `WorkingDir=` | |
| `read_only`, `init` | `ReadOnly=`, `RunInit=` | |
| `cap_add` / `cap_drop` | `AddCapability=` / `DropCapability=` | |
| `devices` | `AddDevice=` | |
| `extra_hosts` | `AddHost=` | |
| `dns`, `sysctls`, `ulimits`, `labels` | `DNS=`, `Sysctl=`, `Ulimit=`, `Label=` | |
| `logging.driver` | `LogDriver=` | |
| `deploy.resources.limits.{memory,cpus}`, `mem_limit`, `shm_size` | `PodmanArgs=--memory/--cpus/--shm-size` | Quadlet nie ma dedykowanych kluczy |
| `privileged`, `security_opt`, `stdin_open`, `tty` | `PodmanArgs=` | |
| top-level `volumes:` | `<nazwa>.volume` | `name`, `driver`, `driver_opts`, `labels` |
| top-level `networks:` | `<nazwa>.network` | `name`, `driver`, `internal`, `ipam.config` (`Subnet=`, `Gateway=`), `labels` |

### Interpolacja zmiennych

Zmienne są rozwijane **przed** konwersją, tak jak robi to `docker compose`. Źródła w kolejności
ważności: zmienne środowiskowe powłoki, potem plik `.env` leżący obok pliku Compose.

| Zapis | Znaczenie |
|---|---|
| `${VAR}`, `$VAR` | wartość zmiennej; brak → pusty ciąg + ostrzeżenie |
| `${VAR:-dom}` / `${VAR-dom}` | wartość domyślna (`:` traktuje pusty ciąg jak brak) |
| `${VAR:+alt}` | `alt`, jeśli zmienna jest ustawiona |
| `${VAR:?komunikat}` | zmienna wymagana — ostrzeżenie z komunikatem |
| `$$` | literalny znak `$` |

Bez tego kroku do jednostek trafiłby surowy tekst (`Image=nginx:${TAG}`), a Podman
nie ma czego z nim zrobić.

### Znaki specjalne systemd

Dwie rzeczy, których naiwne przepisanie 1:1 nie przetrwa:

- `%` w unicie systemd otwiera specyfikator (`%h`, `%i`, …), więc jest podwajane do `%%`.
  Compose `RATE: "50%"` → `Environment=RATE=50%%`, co Podman widzi jako `50%`.
- `$` w `Exec=` / `Entrypoint=` trafia do `ExecStart=`, gdzie systemd rozwija zmienne.
  Compose `command: sh -c "echo $$HOME"` → `Exec=sh -c "echo $$HOME"`, żeby `$HOME`
  rozwinęła powłoka w kontenerze, a nie systemd na hoście.

Zmienna bez wartości (`environment: [TZ]`, czyli „weź z hosta”) nie ma odpowiednika
w `Environment=` — leci jako `PodmanArgs=--env=TZ` wraz z ostrzeżeniem, bo usługa systemd
startuje z niemal pustym środowiskiem i najpewniej trzeba podać wartość wprost.

### Wolumeny

Trzy przypadki, trzy różne wyniki:

| W Compose | W Quadlecie | Dlaczego |
|---|---|---|
| `./html:/srv:ro` | `Volume=/opt/stack/html:/srv:ro` | systemd nie ma „katalogu pliku Compose” — ścieżki względne są rozwijane względem katalogu pierwszego pliku wejściowego |
| `dbdata:/var/lib/...` (zadeklarowany w `volumes:`) | `Volume=dbdata.volume:/var/lib/...` | referencja do wygenerowanej jednostki `.volume`, dzięki czemu systemd tworzy wolumen przed startem kontenera |
| `shared:/mnt` z `external: true` | `Volume=shared:/mnt` | wolumen już istnieje, nie generujemy dla niego jednostki |

## Czego konwerter nie zrobi

Te pola nie mają odpowiednika i **nie są cicho gubione** — trafiają na stderr jako `warning:`:

- `build:` — Quadlet nie buduje obrazów w `.container`. Zbuduj wcześniej
  (`podman build -t localhost/<projekt>_<usługa> .`) albo napisz osobną jednostkę `.build` (Podman 5.0+).
- `profiles:`, `scale:`, `configs:`, `secrets:`, `pid:`, `cgroup_parent:`
- `depends_on` z warunkami (`condition: service_healthy`) — zależność jest tworzona, ale bez warunku
- `extends:` i głęboki merge między plikami — scalanie jest płytkie, na poziomie nazw usług
- interpolacja w kluczach mapy (rozwijane są tylko wartości)

Świadomie pominięte (do dodania, gdy będzie realna potrzeba):

- wyjście w formacie Helm
- grupowanie usług w `.pod`

## Testy

```bash
python test_quadletify.py
```

Jeden plik z assertami, bez frameworka. Pokrywa wszystkie trzy składnie portów,
interpolację `${VAR}` we wszystkich formach, escapowanie `%` i `$`, trzy rodzaje wolumenów,
ścieżki POSIX przy konwersji na Windowsie, mapowanie restartu, healthcheck, limity zasobów
oraz to, że nieobsługiwane pola generują ostrzeżenie.

### Weryfikacja na prawdziwym Podmanie

Wygenerowane unity zostały przepuszczone przez generator Quadleta z **Podmana 5.4.2**
(Debian 13) — plik pokrywający każdy emitowany klucz przeszedł z `rc=0`, bez jednego
ostrzeżenia. Powtórzysz to u siebie bez uruchamiania kontenerów:

```bash
XDG_CONFIG_HOME=~/.config /usr/libexec/podman/quadlet -dryrun -user
```

Co potwierdził wynik:

- każdy klucz przełożył się na właściwą flagę `podman run` — `--entrypoint`, `--add-host`,
  `--ulimit`, `--sysctl`, `--health-cmd`, `--read-only`, `--tmpfs`, `--init` i reszta,
- `Restart=` i `TimeoutStopSec=` przetrwały do `[Service]` obok kluczy dokładanych przez Quadlet,
- `Network=back.network` i `Volume=assets.volume` rozwinęły się w `Requires=`/`After=`
  na `back-network.service` i `assets-volume.service` — systemd sam tworzy sieć i wolumen
  przed startem kontenera,
- ścieżka bind-mounta trafiła do `RequiresMountsFor=` — działa tylko dlatego, że emitujemy
  ścieżkę absolutną,
- escapowanie ma pokrycie w rzeczywistości: sam Quadlet generuje `--cidfile=%t/%N.cid`,
  czyli `ExecStart` faktycznie przechodzi przez specyfikatory systemd. `RATE=50%%`
  i `sh -c "echo $$HOME"` przeszły nietknięte.

## Struktura

```
quadletify.py        # konwerter (CLI + funkcja convert())
test_quadletify.py   # self-check
example.compose.yml  # minimalny przykład
```

`convert(compose_dict, base_dir, project) -> {nazwa_pliku: treść}` można wołać
bezpośrednio z Pythona, jeśli potrzebujesz konwersji w skrypcie zamiast z CLI.
