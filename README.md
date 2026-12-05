# Battery health

Self-hosted battery health reports for Tesla vehicles over Tesla's Fleet API.
The owner signs in with Tesla, the tool observes the car for 24 hours, and you
get a report (HTML, printable to PDF, and JSON). No dongle, no commands sent to the car.

![Finished battery health report](examples/04-report.png)

**Sample report:** [examples/sample-report.html](examples/sample-report.html)
(self-contained; download or clone and open it in a browser) and the same data
as [examples/sample-report.json](examples/sample-report.json). Both come from
the built-in simulator, not a real car.

## How it works

1. **Connect.** The vehicle owner signs in with Tesla (OAuth, scope
   `vehicle_device_data`). Tokens are stored encrypted in SQLite, one account
   per Tesla user, and each user sees only their own assessments.

   ![Connect a Tesla account](examples/01-connect.png)

2. **Start an assessment.** Pick the car and enter the rated range it showed at
   100 % when new (and, optionally, usable capacity when new). These reference
   values are what state of health is measured against. A car can have one
   running assessment per user at a time.

   ![Start an assessment](examples/02-start-assessment.png)

3. **Observe.** A background sampler inside the web process polls the car for
   the length of the window (24 h by default). The report page is live from the
   first sample and marked preliminary until the window ends; "Finish now"
   closes the window early.

   ![Report while the assessment is running](examples/03-report-running.png)

4. **Report.** When the window ends the report is frozen and kept. It is
   available as a page, as print/PDF, and as JSON at
   `/assessments/<id>/report.json`.

   ![Assessment list](examples/05-assessments.png)

### Finding the reference values

State of health is measured against the two "when new" values entered at the
start, so they matter more than anything else on the form.

- **Rated range when new** is what the car's own display showed at 100 % when
  it was new, for that exact variant and wheel size. It is not necessarily the
  brochure figure. If you run [TeslaMate](https://github.com/teslamate-org/teslamate),
  its Battery Health dashboard shows this as "Max range (new)" (use the rated,
  not the ideal, range). Otherwise use the range registered for the car.
- **Usable capacity when new** is optional and adds the charge-based estimate.
  TeslaMate shows it as "Usable (new)". Leave it empty rather than guess: a
  wrong value produces a second estimate that is off by the same proportion.
  With Fleet Telemetry the app can work it out itself (see below).

**Suggestions.** The start form pre-fills both fields when it can, with a note
saying where the value came from: the values entered in your last assessment
of the same car, or, for capacity only, a typical value from
`app/reference_values.json` when exactly one entry matches the car's model,
year, plant and trim. Where one model name shipped with several packs nothing
is suggested. Range is never taken from the table, because what the car
displays at 100 % depends on market and wheel size. Check a suggestion before
starting; it is not a measurement.

**Capacity derived from range.** If capacity is left empty and Fleet Telemetry
is on, the app derives it. The car converts energy into rated range with a
fixed factor per variant, so the slope of the car's remaining energy
(`EnergyRemaining`) against its rated range (`RatedRange`) over a charge or a
drive gives that factor, and the reserve buffer drops out as the intercept.
Usable capacity when new is that factor times the range when new. It needs at
least five readings covering 60 miles (about 100 km) of rated range, so a
charge of 20 points or more. The report shows it as "about N kWh (derived from
range when new)". It is used for the charge-session estimate only: the BMS
estimate would just repeat the range estimate if scored against it.

The values cannot be changed while an assessment is running. A good sanity
check for a nearly new car: the report's estimated range at 100 % should be
within a few percent of the range entered.

### What to do with the car during the window

Nothing is required. The app only reads the car while it is already awake and
never wakes it, so a car that sleeps all day yields few readings and a
low-confidence result. Using the car normally is enough. Charging by at least
20 percentage points, ideally to above 80 %, adds the measured capacity and is
what makes a high-confidence result possible. Driving adds nothing without
Fleet Telemetry; with it, a drive is needed for the motor leakage check and the
split of energy use between driving and standing.

While an assessment runs, the report lists which of these the data so far still
lacks, and the list shrinks as the car is charged and driven.

### How state of health is estimated

Two independent estimates from polling, plus the BMS's own figure when Fleet
Telemetry is on (`app/soh.py`, `app/metrics.py`):

- **Range method.** `battery_range / (battery_level / 100)` gives the rated
  range at 100 %; divided by the range when new it gives SoH. Samples below
  50 % charge or taken with a cold pack are left out.
- **Charge method.** Over one charging session of at least 20 points,
  `kWh added / share of charge gained` gives capacity; divided by capacity when
  new it gives SoH.
- **BMS nominal pack energy** (`NominalFullPackEnergyKwh` from Fleet Telemetry)
  is used as the headline figure when both it and capacity when new are known.
  It includes the reserve buffer below 0 %, which usable capacity does not, so
  the buffer is taken off first. Measuring the buffer needs some charging or
  driving in the window; until then the range or charge estimate stays the
  headline figure and the capacity is marked as including the buffer.

Confidence (high / medium / low) reflects how well the methods agree and how
many usable samples there were.

### Polling behaviour and cost

The sampler checks `GET /vehicles/{vin}` first and only calls `vehicle_data`
when the car is already online: every 15 min while charging, every 30 min
otherwise, so at most 96 billable data calls per assessment. It never wakes a
sleeping car on its own (`BH_ALLOW_WAKE=1` adds an optional single wake at start,
which needs a scope that permits it).

At Tesla's published rates (500 data requests, 50 wakes or 150,000 telemetry
signals per USD 1, checked November 2026), one 24-hour assessment costs roughly
USD 0.10 to 0.45, depending on how much of the day the car is awake or
charging. Tesla gives each developer account a USD 10 monthly discount. See
[Tesla's pricing](https://developer.tesla.com/) for current rates.

## What is measured, and from what

| Metric | Needs | Source | Kind |
|---|---|---|---|
| State of Health | login only | rated range at 100 % vs new; charge session; BMS nominal pack energy if telemetry is on | measured / BMS |
| Battery Capacity | login only | kWh added / SoC gained over a charge, or `NominalFullPackEnergyKwh` less the reserve buffer when it could be measured | measured / BMS |
| Estimated Range | login only | `battery_range` extrapolated to 100 % | BMS |
| Battery Status | login only | SoH bands + BMS alerts | derived |
| Fast Charge Percentage | telemetry | `LifetimeDcChargeEnergyKwh` / `LifetimeEnergyChargedKwh` | lifetime counter |
| Average Charge Limit | telemetry | `ChargeLimitSoc` | window only, not lifetime |
| Battery Temperature | telemetry | `ModuleTempMin/Max` | measured |
| Moisture Detection | telemetry | `IsolationResistance` stability | **proxy** |
| Cell Balance / Voltage Spread | telemetry | `BrickVoltageMax/Min`, `BrickSocMinPercent` | measured (brick level, not cell) |
| Energy Consumption | telemetry | `LifetimeEnergyUsed` / odometer | lifetime average |
| Charging | telemetry | AC/DC power, phases, session energy | measured |
| Motor Integrity | telemetry | stator temps, HVIL, drive-unit alerts | **indicators only** |
| Internal Motor Leakage | telemetry | isolation resistance driving vs parked | **proxy** |
| Battery Cell Degradation | telemetry | whether one brick is persistently the lowest | derived |
| BMS Fault Codes | login only | `recent_alerts` | reported by car |

Every report contains every metric. The "login only" rows work with the OAuth
login alone; the rest need Fleet Telemetry (below) and say "not collected"
without it. Status thresholds are constants at the top of `app/metrics.py`;
they are rules of thumb and should be tuned on cars you know.

Everything marked "window" covers only the time the assessment ran. For a
30-day picture set `BH_WINDOW_SECONDS=2592000` and rely on Fleet Telemetry;
raise `BH_IDLE_POLL_SECONDS` (e.g. 21600) so polling stays cheap over a long window.

Not available from Tesla's documented API, so not in the report: exact
production date, energy use split by feature (sentry, preconditioning, app,
summon, cabin overheat protection), range for other wheel sizes, and which
battery module a fault code refers to.

## Supported cars

Model S, 3, X and Y, and Cybertruck: the report reads the same Fleet API data
for all of them, and the model, year and plant come from the VIN.

- **Without Fleet Telemetry** any car on the account works.
- **Fleet Telemetry** needs software 2024.26 or later. Model S and X built
  before 2018 cannot stream at all. Older Model S and X with an Intel computer
  need software 2025.20 or later, and the owner turns on third-party data
  streaming under Controls, Safety, on the car's screen instead of pairing a
  virtual key. The setup page checks both and says what is missing.
- Tri-motor (Plaid) Model S and X report the two rear motors separately; Motor
  Integrity lists front, rear left and rear right.

Only a Model Y has been run against the real API so far.

## Try it without a Tesla account

With Docker:

    docker build -t batteryhealth .
    docker run --rm -p 8000:8000 -e BH_MOCK=1 -e BH_POLL_SECONDS=1 \
      -e BH_IDLE_POLL_SECONDS=1 -e BH_WINDOW_SECONDS=40 batteryhealth

Or directly (Python 3.10+):

    pip install -r requirements.txt
    BH_MOCK=1 BH_POLL_SECONDS=1 BH_IDLE_POLL_SECONDS=1 BH_WINDOW_SECONDS=40 uvicorn app.main:app

Set `BH_MOCK_VIN` (for example `5YJSA7E5XRF000001`) to have the simulated car
identify as another model.

Open http://localhost:8000, sign in, and start an assessment with range when
new 507 and capacity 75. The simulated car drives, naps, then charges to 90 %;
the report is done after 40 seconds.

    python -m pytest tests

## Testing with real car data

Every assessment writes a run log: one JSON line for each raw answer from the
car (connectivity checks, `vehicle_data`, `recent_alerts`, Fleet Telemetry
records) plus the reference values entered and the result the live run reached.
Files land in `BH_RUN_LOG_DIR` (`runs/` locally, `/data/runs` in the image),
one per assessment, named `<start time>-<VIN>-<id>.jsonl`. The line format is
described in `app/runlog.py`.

Replay a log through the current code, without Tesla or the database:

    python -m app.replay runs/20261127T213908Z-5YJ3...-1.jsonl

Turn a real run into a test fixture:

    python -m app.replay runs/<file>.jsonl --scrub tests/fixtures/model3-2022.jsonl

`--scrub` zeroes the VIN's serial number and drops account identifiers, tokens
and the car's name; raw run logs contain the full VIN and are git-ignored.
`tests/test_replay.py` replays every file in `tests/fixtures/` and fails if the
state of health no longer matches what the live run reported, so each recorded
car becomes a regression test. `mock-model3.jsonl` is a run of the simulator.

## Production setup

You need a public hostname with HTTPS on port 443. Tesla only accepts `https://`
redirect URIs for non-local hosts and downloads your public key from
`https://<host>/.well-known/appspecific/com.tesla.3p.public-key.pem`, so
`localhost` alone is not enough, even for testing. Running the app on your own
machine works if that one key file is published on a public domain you control.

### 1. Create the Tesla application

At [developer.tesla.com](https://developer.tesla.com), create a Fleet API
application:

| Form field | Value |
|---|---|
| OAuth grant type | Authorization Code and Machine-to-Machine |
| Allowed origin URL | `https://<host>` |
| Allowed redirect URI | `https://<host>/auth/callback` |
| Allowed returned URL | leave empty |
| Scopes | Vehicle Information only (`vehicle_device_data`) |
| Billing details | optional |

For a local instance, also add `http://localhost:8000` as an origin and
`http://localhost:8000/auth/callback` as a redirect URI. The form gives you a
client ID and a client secret.

### 2. Build, configure and run

Keep the configuration and keys outside the checkout, for example in
`/etc/batteryhealth`:

    docker build -t batteryhealth .

    sudo mkdir -p /etc/batteryhealth/keys
    sudo docker run --rm --user 0 -v /etc/batteryhealth/keys:/srv/keys batteryhealth \
      python scripts/register_partner.py keygen

    sudo cp .env.example /etc/batteryhealth/.env     # then fill it in
    sudo chmod 600 /etc/batteryhealth/.env

    sudo docker run -d --name batteryhealth --restart unless-stopped \
      --env-file /etc/batteryhealth/.env \
      -p 127.0.0.1:8080:8000 \
      -v batteryhealth-data:/data \
      -v /etc/batteryhealth/keys/public-key.pem:/srv/keys/public-key.pem:ro \
      batteryhealth

- Write values in the env file without quotes: Docker passes quotes through as
  part of the value.
- Docker reads the env file only when the container is created. After editing
  it, remove and re-create the container (`docker rm -f batteryhealth`, then
  the `docker run` above); the data volume is kept.
- One replica only (SQLite + in-process sampler), with a persistent volume on
  `/data`. The process runs as UID 10001, so a bind mount or Kubernetes volume
  must be writable by that user (e.g. `fsGroup`/`chown 10001`); a Docker named
  volume works as is.

### 3. Put it behind TLS

Any reverse proxy with a valid certificate for `<host>` works. With nginx:

    server {
        listen 443 ssl;
        server_name <host>;
        ssl_certificate     /etc/letsencrypt/live/<host>/fullchain.pem;
        ssl_certificate_key /etc/letsencrypt/live/<host>/privkey.pem;
        location / {
            proxy_pass http://127.0.0.1:8080;
            proxy_set_header Host $host;
            proxy_set_header X-Forwarded-Proto https;
        }
    }

Check that `curl https://<host>/healthz` answers and that
`curl https://<host>/.well-known/appspecific/com.tesla.3p.public-key.pem`
returns the key. `BH_BASIC_AUTH` is a minimal gate in front of the UI; prefer
your SSO proxy, but leave `/.well-known/`, `/auth/callback` and `/ingest/`
reachable as needed. `GET /healthz` is the liveness/readiness endpoint.

### 4. Register the domain with Tesla (once)

    sudo docker run --rm --env-file /etc/batteryhealth/.env batteryhealth \
      python scripts/register_partner.py register <host>

Then open `https://<host>`, sign in with Tesla and start an assessment.

### Troubleshooting

| Symptom | Cause |
|---|---|
| `register` fails with `unauthorized_client` | The client secret does not match the client ID: truncated copy, stray space, or quotes in the env file. |
| `register` fails with `client_not_found` | The client ID is wrong, often because of quotes in the env file. |
| `register` fails with `424 Public key download failed` | Tesla could not fetch the key over HTTPS on port 443: proxy not configured yet, certificate invalid, or the path is blocked by an access rule. |
| Tesla's sign-in page says "Client authentication failed" | The running container still has an old client ID; re-create it after editing the env file. |
| The app exits at startup with `BH_SECRET_KEY must be set` | Set a random value of at least 16 characters. |

### Configuration

| Variable | Default | Purpose |
|---|---|---|
| `BH_SECRET_KEY` | none | Signs sessions and encrypts stored tokens. **Required** (at least 16 characters) unless `BH_MOCK=1`; the app refuses to start without it. Changing it later makes stored tokens unreadable. |
| `BH_TESLA_CLIENT_ID`, `BH_TESLA_CLIENT_SECRET` | – | Tesla developer application. |
| `BH_TESLA_REDIRECT_URI` | `http://localhost:8000/auth/callback` | Must match the application; an `https://` value also makes the session cookie secure-only. |
| `BH_TESLA_FLEET_BASE` | EU Fleet API | OAuth audience and fallback regional base URL. |
| `BH_TESLA_SCOPES` | `openid offline_access vehicle_device_data` | |
| `BH_PUBLIC_KEY_PATH` | `keys/public-key.pem` | Served at `/.well-known/appspecific/com.tesla.3p.public-key.pem`. |
| `BH_BASIC_AUTH` | off | `user:pass` gate in front of the UI. |
| `BH_INGEST_TOKEN` | off | Bearer token for `/ingest/telemetry`; the endpoint is closed without it. |
| `BH_DB_PATH` | `/data/batteryhealth.db` in the image | SQLite file. |
| `BH_RUN_LOG_DIR` | `runs` (`/data/runs` in the image) | Raw run logs, one file per assessment. Empty disables. |
| `BH_WINDOW_SECONDS` | `86400` | Observation window. |
| `BH_POLL_SECONDS` / `BH_IDLE_POLL_SECONDS` | `900` / `1800` | Poll interval while charging / otherwise. |
| `BH_TELEMETRY_ZMQ` | off | Address of fleet-telemetry's ZMQ publisher, e.g. `tcp://fleet-telemetry:5284`. |
| `BH_TELEMETRY_HOSTNAME`, `BH_TELEMETRY_PORT` | off, `443` | Where cars are told to connect. |
| `BH_TELEMETRY_CA_PATH` | none | Certificate chain cars check the telemetry server against. |
| `BH_COMMAND_PROXY_URL`, `BH_COMMAND_PROXY_CA` | off | Tesla's vehicle-command proxy and its TLS certificate. |
| `BH_LATE_TELEMETRY_SECONDS` | `21600` | How long after the window late telemetry may still rebuild a finished report. |
| `BH_ALLOW_WAKE` | `0` | Offer a single wake-up at the start of an assessment. |
| `BH_MOCK` | `0` | Simulated car instead of Tesla. |

### Fleet Telemetry (everything beyond the "login only" metrics)

With Fleet Telemetry the car streams signals to a server you run, which adds
the BMS capacity figure, brick voltages, temperatures, the AC/DC charging split
and the motor indicators to the report. It needs two of Tesla's own services
next to the app, and the car must run software 2024.26 or later:

    car ──mTLS──▶ fleet-telemetry ──ZMQ──▶ app          (data)
    app ──▶ vehicle-command proxy ──signed──▶ Tesla     (one-time configuration per car)

The car connects straight to the telemetry server and identifies itself with
its own certificate, so that connection cannot pass through an HTTPS reverse
proxy. Give the telemetry server its own public port (4443 below) and open it
in the firewall.

**1. Network.** Put the containers on one Docker network so they reach each
other by name:

    sudo docker network create batteryhealth

**2. Telemetry server.** It needs a certificate for `<host>`; the one your
reverse proxy uses will do. The server runs as UID 65532, so give it copies it
can read:

    sudo mkdir -p /etc/batteryhealth/telemetry
    sudo cp -L /etc/letsencrypt/live/<host>/fullchain.pem \
               /etc/letsencrypt/live/<host>/privkey.pem \
               /etc/letsencrypt/live/<host>/chain.pem /etc/batteryhealth/telemetry/
    sudo chown -R 65532 /etc/batteryhealth/telemetry

    sudo docker run -d --name fleet-telemetry --restart unless-stopped \
      --network batteryhealth -p 4443:4443 \
      -v "$PWD/deploy/fleet-telemetry.json:/etc/fleet-telemetry/config.json:ro" \
      -v /etc/batteryhealth/telemetry:/certs:ro \
      tesla/fleet-telemetry:v0.10.1

Repeat the copy and restart the container whenever the certificate is renewed.

**3. Command proxy.** Tesla only accepts a streaming configuration signed with
your application's private key; its `vehicle-command` proxy does the signing.
It gets the private key from `keygen` and a self-signed certificate for the
app to recognise it by. It publishes no port, so only the app can reach it:

    sudo mkdir -p /etc/batteryhealth/proxy && cd /etc/batteryhealth/proxy
    sudo openssl req -x509 -nodes -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 \
      -keyout tls-key.pem -out tls-cert.pem -days 3650 \
      -subj /CN=vehicle-command -addext "subjectAltName=DNS:vehicle-command"
    sudo cp ../keys/private-key.pem fleet-key.pem
    sudo chown -R 65532 . && sudo chmod 600 tls-key.pem fleet-key.pem

    sudo docker run -d --name vehicle-command --restart unless-stopped \
      --network batteryhealth -v /etc/batteryhealth/proxy:/config:ro \
      tesla/vehicle-command:0.4.1 \
      -tls-key /config/tls-key.pem -cert /config/tls-cert.pem \
      -key-file /config/fleet-key.pem -host 0.0.0.0 -port 4443

**4. App.** Add to the env file:

    BH_TELEMETRY_ZMQ=tcp://fleet-telemetry:5284
    BH_TELEMETRY_HOSTNAME=<host>
    BH_TELEMETRY_PORT=4443
    BH_TELEMETRY_CA_PATH=/srv/keys/telemetry-ca.pem
    BH_COMMAND_PROXY_URL=https://vehicle-command:4443
    BH_COMMAND_PROXY_CA=/srv/keys/proxy-cert.pem

and re-create the app container with the network and the two certificates:

    sudo docker rm -f batteryhealth
    sudo docker run -d --name batteryhealth --restart unless-stopped \
      --network batteryhealth --env-file /etc/batteryhealth/.env \
      -p 127.0.0.1:8080:8000 \
      -v batteryhealth-data:/data \
      -v /etc/batteryhealth/keys/public-key.pem:/srv/keys/public-key.pem:ro \
      -v /etc/batteryhealth/telemetry/chain.pem:/srv/keys/telemetry-ca.pem:ro \
      -v /etc/batteryhealth/proxy/tls-cert.pem:/srv/keys/proxy-cert.pem:ro \
      batteryhealth

**5. Car.** On a phone with the Tesla app, signed in as the car's owner, open
`https://tesla.com/_ak/<host>` and approve the key. Then, in the app, follow
"set up for <car>" under the start form and press **Enable telemetry**. The
page shows each step and any errors the car reports:

![Fleet Telemetry setup page](examples/06-telemetry-setup.png)

Telemetry values are stored only for a car with a running assessment (or one
that finished less than `BH_LATE_TELEMETRY_SECONDS` ago), so start an
assessment to see data arrive. The car buffers telemetry while it is out of
coverage; records timestamped inside a window that arrive up to 6 hours after
it closed rebuild the finished report.

Notes:

- `BH_TELEMETRY_CA_PATH` is the certificate chain the car checks the telemetry
  server against. Tesla's `check_server_cert.sh` (in the fleet-telemetry
  repository) verifies that hostname, port and chain fit together.
- The signals requested and their intervals are in `scripts/telemetry_fields.json`.
  The car sends a signal only when its value changes, and no more often than
  its interval, so a parked car is quiet for long stretches; charging or
  driving makes data arrive. Signals a car does not have (the rear left/right
  motors on anything but a tri-motor car) never arrive.
- Run the `docker run` commands with the paths they name in place. If the file
  given to `-v` does not exist, for example because `$PWD` is not the
  checkout, Docker creates an empty directory there and the telemetry server
  stops with `read /etc/fleet-telemetry/config.json: is a directory`. Remove
  that directory and the container, then start it again with the right path.
- The telemetry server and the command proxy keep no state. Removing and
  re-creating either container loses nothing, and the car reconnects on its
  own without the configuration being sent again.
- Other dispatchers work too: anything that can POST fleet-telemetry's decoded
  JSON records to `/ingest/telemetry` with `Authorization: Bearer $BH_INGEST_TOKEN`
  (see the docstring in `app/main.py`).
- Streaming costs about USD 0.04 per car and day at most, at Tesla's rates.

## Known gaps

- **Verified against one real car so far.** Sign-in, partner registration,
  polling, VIN decoding, the range-based estimate, the alerts list and Fleet
  Telemetry (key pairing, the configuration request, the certificate chain and
  24 hours of streaming) have run against a real Model Y. Not yet exercised
  with real data: the charge-based estimate, the BMS-based estimate against an
  entered capacity, the optional wake-up, and accounts with more than 100
  vehicles. What that car showed:
  - `ChargerPhases` read 2 while the car drew 11 kW, which needs three phases.
    The report repeats the car's figure and says so; it cannot tell a
    three-phase supply from a reduced one.
  - `LifetimeEnergyGainedRegen` never arrived, so the report had no
    regenerated-energy line.
  - `BrickSocMinPercent` read above `Soc`, so the two are not on the same
    scale on every car. The gap between them is shown only when it is not
    negative.
  - Module temperatures were plausible as degrees Celsius. The unit of
    `IsolationResistance` is still unconfirmed and is shown as reported.
- **Accounts are keyed on the Tesla user id** read from the sign-in's
  `id_token`. If Tesla's token response carries no `id_token`, each sign-in
  becomes a new account and earlier assessments are not listed after signing in
  again. Not yet confirmed against a real Tesla account.
- **No retention.** Telemetry rows, samples, tokens and run logs are kept until deleted by hand.

## Layout

    app/main.py        routes, OAuth callback, telemetry ingest
    app/worker.py      background sampler and report assembly
    app/soh.py         state-of-health estimation (pure functions, tested)
    app/metrics.py     metric table, thresholds, energy and brick series
    app/reference.py   suggested reference values; table in app/reference_values.json
    app/tesla.py       Fleet API client      app/mock.py   simulator
    app/db.py          SQLite schema, token encryption
    app/telemetry.py   Fleet Telemetry: subscriber, storage rules, car configuration
    app/runlog.py      per-assessment log of raw answers from the car
    app/replay.py      recompute a report from a run log; scrub logs into fixtures
    tests/fixtures/    recorded runs replayed by the tests
    scripts/           partner registration, telemetry field list
    deploy/            configuration for Tesla's fleet-telemetry server
    examples/          screenshots and a sample report
