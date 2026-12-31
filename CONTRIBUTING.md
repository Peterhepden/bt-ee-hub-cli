# Contributing

hubctl has not been tried on every model, brand and firmware it is made for. The most useful thing you can send is a report of something that does not work on yours. Open an [issue](https://github.com/Peterhepden/bt-ee-hub-cli/issues) with the first two lines of `hubctl status`, the command you ran and what it printed.

Please don't attach a `hubctl dump`. Even with passwords left out it holds your public IP address, the hub's serial number and your devices' names.

For a security problem, see [SECURITY.md](SECURITY.md).

## Setting up

You need [uv](https://docs.astral.sh/uv/) and Python 3.11 or newer.

```sh
uv sync
uv run pytest                   # unit tests, and end-to-end tests against a fake hub
uv run ruff check .             # lint
uv run ruff format --check .    # formatting
uv run mypy                     # types, in strict mode
```

CI runs the same four checks on Ubuntu and Windows with Python 3.11, 3.12, 3.13 and 3.14. It also runs the tests once with the oldest versions of the dependencies that `pyproject.toml` allows, and looks up the locked dependencies in a database of known vulnerabilities. macOS isn't in CI.

## Rules

- No test may touch a real hub. Tests use the fake one in `tests/fake_hub.py`.
- Anything that writes to the hub goes through a `Change` in `changes.py` and `_run_plan` in `cli.py`. That is what gives it the dry run, the plan ID, the snapshot and the read-back. The one exception is the temporary subscription that `ping` needs, which `transport.py` adds and removes.
- No real addresses, MAC addresses or network names in code, tests or commit messages. Use `192.168.1.x`, `203.0.113.x` and `02:00:00:...`.

## Tests

Most tests ask the fake hub directly (`tests/direct.py`), so they take milliseconds. The end-to-end tests start a real MQTT broker in the test process ([amqtt](https://github.com/Yakifo/amqtt), with TCP and WebSocket listeners) and a fake USP agent (`tests/fake_hub.py`).

The agent answers from a small TR-181 model. At the open level it shows the model and firmware and refuses writes. The real hub shows more at that level: [docs/security.md](docs/security.md#what-the-hub-shows-without-a-password) has the list.

The tests set `HUBCTL_CONFIG_DIR` to a temporary folder, so they never read or write your own hubctl files. They also put a stand-in in place of your password store, and a test that reaches for the real one fails.

The certificates and keys in `tests/data/` are throwaway ones made for the tests.

## Code layout

```text
src/hubctl/
  __init__.py     the version number, and the names the library exports
  __main__.py     lets `python -m hubctl` run the command line
  cli.py          the commands (Typer)
  hub.py          reading the hub's serial number and opening a session
  transport.py    the MQTT session: topics, matching answers to requests,
                  commands that answer later
  usp.py          building and reading USP records and messages (pure functions)
  model.py        typed views of the data model: devices, forwards, pinholes,
                  firewall, Wi-Fi, DHCP, broadband, log, ping
  changes.py      planned writes: build, plan ID, apply, read back, roll back
  snapshot.py     dump, redact, compare and browse the whole data model,
                  and the backup folder
  restore.py      plans that put a snapshot's forwards, reservations and
                  switches back
  policy.py       the policy file, and the list of risky ports
  audit.py        the policy checks, and writing a first policy from the hub
  known.py        the known-devices list
  watch.py        poll and compare, new-device detection
  notify.py       webhooks and desktop notifications
  trust.py        saving and checking the hub's certificate, and where the
                  config folder is
  credentials.py  the OS password store
  errors.py       the exceptions
  files.py        writing hubctl's own files safely
  text.py         making text from the network safe to print
  _proto/         generated from the Broadband Forum's USP 1.0 .proto files
```

The rest of the repository:

```text
docs/             the documentation
proto/            the Broadband Forum's .proto files and their licence
tests/            the tests, the fake hub and its test certificates
tools/            gen_proto.py, which rebuilds src/hubctl/_proto/
.github/          the CI and release workflows
```

The protocol is written up in [docs/protocol.md](docs/protocol.md).

## The generated protobuf code

`src/hubctl/_proto/` is generated from `proto/*.proto` and committed, so installing hubctl never needs `protoc`. To rebuild it:

```sh
uv run python tools/gen_proto.py
```

The `.proto` files are © Broadband Forum, BSD-3-Clause ([proto/LICENSE-BBF](proto/LICENSE-BBF)).
