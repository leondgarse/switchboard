# menubar/

- Not part of the `switchboard-room` PyPI package (`.github/workflows/publish.yml` stays scoped to `room/`).
- Linux runs under `/usr/bin/python3` (needs system `PyGObject` + `Gtk 3.0` + `AyatanaAppIndicator3`); macOS builds
  `Sources/main.swift` into `SwitchboardMenubar.app`. Install with `menubar/build.sh --install`.
- Config/cache paths: `~/.config/switchboard/menubar.json` and `~/.cache/switchboard/menubar/`.
- Tests: `/usr/bin/python3 -m unittest discover -s menubar/tests -v`.
