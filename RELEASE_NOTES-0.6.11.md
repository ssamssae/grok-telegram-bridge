# 0.6.11 — link previews off

- Link previews are now off in every message the bridge sends. Telegram no longer opens a link in an answer on its own. Links still work.
- Why: Telegram opens a link in a message to build the preview, even if nobody taps it. If a page or file the AI reads hides an instruction, it could make the AI put a secret into a link in its answer, and that request alone could leak it.
- The option goes on every new message and every edit, also when the bridge sends again after a failure. The preview card under a message is gone. Photos and files look the same.

Validation: the public test suite (96 tests, 5 skips, Python 3.14) with four new tests, which check the request that leaves the bridge, and a mutation probe that removes the option and sees those tests fail.

This is a GitHub release. It does not upload to PyPI, restart an installed bridge, or change an existing config. The bridge changed, so restart a running bridge to use 0.6.11.
