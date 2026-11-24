# Contributing

Thanks for helping. Bug reports, tests and focused fixes are the most useful contributions.

- **Bugs**: open an issue with what you did, what you expected and what happened. Never paste
  a Kalshi key, password or `data/.env` into an issue.
- **Security problems**: see [SECURITY.md](SECURITY.md); please do not open a public issue.
- **Changes**: open a pull request with tests. `python -m unittest discover -s tests` must
  pass without network access. Keep changes small and explain why they are needed.
- **New rule types** are welcome as proposals first (open an issue), because every rule must
  be safe to run unattended with real money and must not run user code.

## Licence of contributions

Tickwise is offered under the AGPL-3.0 and, separately, under a commercial licence by
Agiphi, Inc. So that both remain possible, by opening a pull request you confirm that you
wrote the contribution (or have the right to submit it) and you grant Agiphi, Inc. a
perpetual, worldwide, royalty-free, irrevocable licence to use, modify, sublicense and
distribute it under the AGPL-3.0 and under other licence terms. You keep your copyright.
Add a `Signed-off-by:` line to each commit (`git commit -s`) to confirm this.
