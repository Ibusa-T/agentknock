# agentknock (deprecated — moved to wakebit_)

`agentknock` has been renamed to **`wakebit_`** (package & CLI name: **`wakebit`**).
This package now serves solely as a thin compatibility forwarding shim to `wakebit`.

**This is the former name of wakebit. It is not affiliated with agentknock.dev**, a separate
product that also uses the command name `agentknock`.

これは `wakebit` の旧名です。同じ `agentknock` というコマンド名を使う別の製品 agentknock.dev とは関係ありません。

## End of support: 2027-03-31

- **0.8.0 is the last planned release** of `agentknock`. It accepts any newer `wakebit`, so
  you can keep upgrading `wakebit` itself.
- **Until 2027-03-31**, only serious problems in this package are fixed.
- **After that date**, there are no new `agentknock` releases and no fixes.
- Published versions stay on PyPI, so an existing install keeps running. Please move to
  `wakebit` before then.

旧名 `agentknock` のサポートは 2027年3月31日までです。0.8.0 を最後の版とする予定です。この版は新しい `wakebit` とも組み合わせられるので、`wakebit` 本体は上げ続けられます。期限までは、このパッケージの大きな不具合だけを直します。それ以降は、新しい版も修正も出しません。公開済みの版は PyPI に残るので、入れてある環境はそのまま動きます。それまでに `wakebit` へ移ってください。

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
- Running `agentknock` or `python -m agentknock` forwards to `wakebit` while printing a short deprecation notice (Japanese and English) to `stderr`.
