# sing-box-cli (`sbc`)

A CLI that manages sing-box: subscriptions and configuration, the service (systemd on
Linux, a Go SCM helper on Windows, or the official sing-box desktop app's daemon), and
Clash API views (`stats`, `conns`, `proxy`, `logs`). Published on PyPI as `sing-box-cli`.

## Run

```bash
git fetch && git log --oneline HEAD..origin/main   # local checkouts are often behind
uv sync --all-extras --dev
uv run sbc --help
uv run bash scripts/pre-commit.sh   # what CI runs: format, mypy, ruff, tests + coverage, pre-commit
uv run mypy src --platform win32    # CI also runs on Windows
```

## Stack

Python 3.11–3.14, typer (rich), httpx, pydantic, plotext, sing-box-bin (the core),
SQLite (stdlib), optional `grpcio` (`[desktop]` extra), Go for `windows-service/`,
hatchling with a build hook (`hatch_build.py`) that compiles the Windows helper into
the wheel. `plotext<6` is a deliberate cap (#31): do not merge Dependabot PRs that
lift it without checking why. `sing-box-bin>=1.13` has no upper version bound.

## Layout and conventions

- `src/sing_box_cli/config/`: `store.py` is the configuration model, the desktop
  app's layout: `settings.db` + `profiles/<id>.json`, used with or without the app.
  `config.py` (`ConfigHandler`) sits on top of it. `serve*.py`: `sbc config serve`.
- `src/sing_box_cli/service/`: `manager.py` (systemd, Windows helper), `desktop.py`
  (the desktop app's daemon over its gRPC socket; grpc is imported lazily).
- The desktop app counts as installed when `sing-box-daemon.service` exists. Then its
  store is only read and updated, never created or repaired; errors are reported, not
  worked around. `/usr/bin/sing-box` is then the app, not the core.
- Linux `run --force-cli` explicitly stops the desktop app and managed services,
  then runs the bundled core with the selected profile. Store ownership stays with
  the app; exiting debug mode does not restart services or change autostart.
- Linux desktop `enable`/`disable` manage the daemon and core with bounded waits;
  `stop`/`restart` only control the core. Autostart policy remains app-owned.
- Subscription tokens live inside the stored URL (`?token=`), are sent as a bearer
  token and are never printed or logged.
- No code comments or docstrings: the `no-comments` pre-commit hook rejects new ones.
  Express intent with names, types and tests; `# KEEP: <reason> (<link>)` only for
  external constraints the code cannot express. typer help text goes in `help=`.
- Commits: Conventional Commits with a scope. PRs are squash-merged.
- `tests/api/test_monitor.py` gets reformatted by `scripts/format.sh`; that change is
  not part of any commit, revert it.

| TUI rule | Enforcement |
| --- | --- |
| Close the highlighted connection from the last painted frame. | The highlighted row supplies the render anchor and frozen close target, independent of text styling; `tests/api/test_exit.py` covers a short terminal, refresh before repaint, and refresh while the request is pending. |
| Search the same host or destination address the table displays. | `_display_host` supplies both paths; `tests/api/test_connections.py` searches for the rendered address. |
| Distinguish unavailable data, no active connections, and a search that matches none. | Refresh publishes a snapshot or an unavailable state; `tests/api/test_exit.py` checks the rendered table and count across search and recovery. |
| Keep absent proxy delay distinct from a measured timeout. | The latency renderer uses an optional delay; `tests/api/test_policy.py` covers absent, failed, and successful measurements. |

## Release

1. Add a curated `## unreleased` section at the top of `CHANGELOG.md`.
2. `uv run bump-my-version bump patch --no-commit --no-tag`; this updates
   `__init__.py`, `pyproject.toml` and the changelog heading.
3. Commit `chore(release): X → Y`, create the annotated tag `vY` with the same message,
   then push `main` and the tag. The tag's CI publishes to PyPI and the GitHub release.

Building locally from the sdist (`uv build`) may need `GOFLAGS=-buildvcs=false`.

## State

0.1.15 (2026-10-25) adds complete Linux desktop enable/disable (#44).
Real-machine lifecycle verification is pending in `docs/desktop-lifecycle/plan.md`.
Desktop debug takeover uses non-blocking stop jobs and verified process TERM/KILL.
Real-machine takeover/TUN/cache validation is pending in `docs/desktop-debug/plan.md`.
Not verified at runtime: the Windows service paths against a real SCM.
