# agentknock (deprecated — moved to wakebit_)

`agentknock` has been renamed to **`wakebit_`** (package & CLI name: **`wakebit`**).
This package now serves solely as a thin compatibility forwarding shim to `wakebit`.

## Migrate to `wakebit`

Install the new package directly:

```bash
pip install wakebit
```

- **New GitHub repository**: https://github.com/Ibusa-T/wakebit (the old `Ibusa-T/agentknock` URL redirects automatically)
- **Python API**: `import wakebit` (the `AgentKnock` class was renamed to `Wakebit`)
- **CLI**: `wakebit op ...`, `wakebit watch ...`, `wakebit wait ...`
- **Environment variables**: `WAKEBIT_NOTIFIER` and `WAKEBIT_POLL_INTERVAL_SEC` (legacy `AGENTKNOCK_NOTIFIER` and `AGENTKNOCK_POLL_INTERVAL_SEC` remain supported as fallbacks for now)

## Compatibility behavior

- Importing `agentknock` emits a `DeprecationWarning` and forwards top-level symbols (`agentknock.AgentKnock` is an alias for `wakebit.Wakebit`) and all submodules (`agentknock.*` -> `wakebit.*`) to the `wakebit` package.
- Running `agentknock` or `python -m agentknock` forwards to `wakebit` while printing a one-line deprecation notice to `stderr`.
