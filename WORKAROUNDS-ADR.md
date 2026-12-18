# Workarounds

## Workflow validation

`make workflow-lint` uses kjanat/actionlint v1.17.1 because rhysd/actionlint
1.7.12 rejects GitHub's `queue: max`. Switch back when an official release
includes [queue support](https://github.com/rhysd/actionlint/pull/654).
Verify that it accepts the publish job and rejects an invalid queue value.

## Telethon transport

- `recovering_client.py`, Telethon 1.46.0: reset the sender's pending ping at each
  connection boundary so a lost pong cannot trigger repeated reconnects. Remove
  when Telethon resets it itself; verify by interrupting a connection with a
  pending ping.
- `recovering_client.py`, Telethon 1.46.0: sticker and reaction mutations use one
  sender call and a packer that rejects requeues of those requests. The normal
  RPC loop retries some errors, and the sender can replay pending requests on a
  new MTProto session before the reconnect callback runs. Revisit when Telethon
  exposes a per-request no-replay option for both layers. Verify that a lost
  response never sends the same mutation again and that ordinary RPCs still
  reconnect.

## Gemini structured output

- `src/brief/extraction.py`, google-genai 3.6.1: Gemini Flash-Lite's
  `responseJsonSchema` accepts the extraction enums and nested array bounds, but
  a top-level `maxItems: 24` causes HTTP 400 because the schema has too many
  states. The provider schema omits only that bound; the app checks the complete
  response. Remove the omission when the supported model accepts the exact
  schema. Verify with a synthetic extraction request that can return 24 facts.
