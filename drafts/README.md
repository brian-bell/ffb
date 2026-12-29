# Saved drafts

[`example-2026.json`](example-2026.json) is a fictional ten-team, two-round snake
practice draft. It uses NFL players, not actual league participants or picks.
**Board settings → Replay example draft** opens it on the current board.

To revisit a real draft, keep the saved draft state JSON under an ignored
`private/` directory or outside the checkout. **Board settings → Open saved
draft…** reads it in that browser tab. It is not uploaded, published, or built
into the app. Replay uses the current board and does not write live or mock
picks. The file contains `configured`, `draft`, `teams`, and `picks`, as in the
example and the authenticated `/api/draft` response. To preserve a historical
replay, recover its saved JSON locally from a previous checkout or Git revision
before using the new version. Do not put the file in `tracker/public/`.

For offline ranker comparison, pass the private file as `npm run backtest --
--draft PATH --board PATH` from `tracker/`.
