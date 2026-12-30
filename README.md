# cli-bulk-caller

Transcribe local audio or play a prompt and transcribe responses on authorized Telnyx calls.
Use only numbers you have permission to call and record. Calls and transcription can incur charges.

## Install and inspect a batch offline

Python 3.10 or newer. Both command names and the module entry point use the same CLI.

```sh
python -m pip install .
cli-bulk-caller --help
tt --version
python -m cli_bulk_caller call numbers.txt --dry-run
```

Use one E.164 number per line, including the leading `+`. Blank lines and surrounding
whitespace are ignored. The entire list must pass syntax checks before dialing. Duplicate
numbers are collapsed in input order. Dry run only reports the unique count. It needs
no credentials, opens no listener and writes no results. It cannot verify ownership,
reachability or permission.

## Local transcription

Set `OPENAI_API_KEY` in the environment or in a `.env` file in the working directory.
No Telnyx account is needed.

```sh
tt transcribe recording.mp3
tt transcribe ./recordings --language tr --workers 3 --output notes.tsv
```

The directory scan is nonrecursive. Supported files are MP3, WAV, M4A, OGG, FLAC,
WEBM, MP4, MPEG and MPGA. Empty files and audio larger than 25,000,000 bytes fail
before upload. The default [OpenAI transcription model](https://developers.openai.com/api/docs/guides/speech-to-text)
is `gpt-transcribe`. The optional ISO 639-1 hint is sent as `languages` for this
model and as `language` for legacy models explicitly configured by the operator.
With no hint, the model detects the language. The TSV language column records the hint.

The SDK's implicit retries are disabled. Connection failures, 408, 409, 429 and 5xx
responses get exponential backoff capped at 30 seconds per delay. Upload retries
rewind the same audio. Authentication and other permanent errors stop immediately.
A mixed directory keeps successful rows and exits nonzero, as does an empty scan.

## Calls and webhooks

Copy `.env.example` to `.env` and replace the placeholders. Use a dedicated outbound
Telnyx connection. Configure its public HTTPS webhook URL to forward to `/webhook`
with the original body and signature headers intact. Keep the local listener behind
an appropriate HTTP front end. The bundled Werkzeug listener is for development.
Use `cli_bulk_caller.app:create_app()` with a single-process WSGI server for deployment.
On graceful worker shutdown call `app.extensions["cli_bulk_caller"].cleanup()`.

```sh
tt validate
tt call numbers.txt --dry-run
# The following command actually dials. Run only after checking the batch and webhook.
tt call numbers.txt --output calls.tsv
```

`validate` checks the full signed server configuration offline. It does not authenticate
to a provider. The integrated listener binds before the first dial. Bind failure stops
the batch. The listener and dialer share one registry. Each [Telnyx dial](https://developers.telnyx.com/api-reference/call-commands/dial)
uses a stable command ID derived from the connection, caller and destination. No SDK
dial retry occurs. After a timeout check the provider before trying again, since the
call may have started. Provider duplicate suppression is not a local guarantee.

Leave the process running while awaiting events. Ctrl+C while listening stops intake
and drains accepted jobs. To use a separate listener, start `tt server` first, then
use `tt call numbers.txt --no-server`. Use distinct output paths for separate processes.
The listener owns transcription results. The dialer reports its own initiation failures.

| Command | Options |
| --- | --- |
| All | `--version/-v`, `--verbose/-V` before the subcommand |
| `call <numbers_file>` | `--output/-o`, `--workers/-w`, `--no-server`, `--dry-run`, `--allow-unsigned` |
| `server` | `--host/-h`, `--port/-p`, `--output/-o`, `--allow-unsigned` |
| `transcribe <source>` | `--output/-o`, `--workers/-w`, `--language/-l` |
| `validate` | No options |

Explicit flags take precedence over the environment, then the working directory's
`.env`, then defaults. If switching between local files and calls, select separate
TSV files. In particular, `OUTPUT_FILE` now applies to both modes.

| Setting | Default or requirement |
| --- | --- |
| `OPENAI_API_KEY` | Required except for dry run |
| `TRANSCRIPTION_MODEL` | `gpt-transcribe` |
| `TELNYX_API_KEY`, `TELNYX_CONNECTION_ID` | Required for calls and server |
| `TELNYX_FROM_NUMBER`, `AUDIO_URL` | E.164 caller and HTTP(S) prompt URL for calls and server |
| `TELNYX_PUBLIC_KEY` | Base64 Ed25519 verification key for the listener |
| `WEBHOOK_HOST`, `WEBHOOK_PORT` | `0.0.0.0`, `5000` (1–65535) |
| `OUTPUT_FILE` | `results.tsv` for calls, `transcriptions.tsv` for local files |
| `MAX_WORKERS` | 5 for calls, 3 for local files (1–32) |
| `RECORDING_FORMAT`, `RECORDING_CHANNELS` | `mp3` or `wav`, `single` or `dual` |
| `MAX_RETRIES`, `RETRY_DELAY` | 10 attempts per download or upload (1–10), initial delay 2 seconds |

## Delivery and recovery

- GET `/`, `/health` and `/webhook/health` are health checks. `/health` includes
  active calls and failed events.
- POST `/webhook` (with or without trailing slash) accepts Telnyx event envelopes.
  POST `/webhook/call-recording-saved` also accepts a bare recording payload.
  The [Telnyx Python SDK](https://github.com/team-telnyx/telnyx-python) checks the
  Ed25519 signature and timestamp before processing. Missing, invalid or expired
  signatures receive 401. Only for isolated local fixtures, `--allow-unsigned`
  requires binding to `127.0.0.1` or `::1`. Never expose that mode via a proxy.
- `call.initiated` and `call.answered` identify the call. Answer starts playback
  followed by recording. `call.hangup` records duration when available.
  `call.recording.saved` uses `recording_urls` or `public_recording_urls` and
  correlates by control or leg ID. Downloads require HTTPS except for loopback
  fixtures on a loopback listener. Redirects are disabled. Unknown calls require
  the configured caller in `from` and a valid `to`. Foreign connections and inbound
  events are ignored. A recording with only an unknown leg ID receives 503 with
  `Retry-After: 1`. Retry the same event after the dial response or a webhook
  links that leg to a control ID. No work or receipt is created for the refusal.
  Recent completed call metadata is kept for late events
  (up to 1,024 calls). A restart loses in-memory call metadata.
- A 200 response with `queued` acknowledges admission. Jobs run in order per call.
  Controls and recordings use separate worker pools. Full or closing queues return
  503. The queue is memory-only. A hard stop can lose acknowledged jobs.
- Call TSV columns remain **From Number**, **To Number**, **Transcription** and
  **Duration (seconds)**. Missing duration is written as zero. File TSV columns are
  **Filename**, **Transcription**, **Duration (seconds)** and **Language**.
  Use a TSV reader that understands quoted tabs and newlines. Existing compatible
  files are appended and flushed per row. Other headers are rejected. Python
  `OutputService` also supports CSV, JSON arrays and JSON Lines (`jsonl`).
- `<output>.failures.tsv` records failed numbers, stage and sanitized reason.
  Review failures separately. Successful and reported failed events get hashed
  receipts in `<output>.receipts.sqlite3`. Keep this file with its results across
  restarts. Duplicate event or recording IDs are suppressed, falling back to one
  recording per leg or control when no recording ID exists. A process crash between
  writing the TSV and committing its receipt can leave a row without a receipt.
  Reconcile output before replay. Use one server process per output, and protect
  output directories as sensitive data.

## Development

```sh
python -m pip install -e '.[dev]'
pytest
ruff check src tests
black --check src tests
mypy src
uv build --wheel
```

Tests use synthetic fixtures, temporary working directories and loopback-only
provider endpoints. No live provider account is required.

## License

MIT
