"""Command-line boundary. Resolve explicit flags before creating any provider client."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Annotated, Any, NoReturn

import typer

from cli_bulk_caller import __version__
from cli_bulk_caller.config import Settings
from cli_bulk_caller.exceptions import TelnyxTranscribeError
from cli_bulk_caller.models import TranscriptionResult
from cli_bulk_caller.utils.logging import setup_logging

app = typer.Typer(
    name="cli-bulk-caller",
    help="Telnyx calls and OpenAI file transcription.",
    add_completion=False,
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,
)
Output = Annotated[Path | None, typer.Option("--output", "-o", help="Output TSV path.")]
Workers = Annotated[int | None, typer.Option("--workers", "-w", min=1, max=32)]
Unsigned = Annotated[
    bool, typer.Option("--allow-unsigned", help="Local development only. Requires a loopback host.")
]


def version_callback(value: bool) -> None:
    if value:
        typer.echo(f"cli-bulk-caller version {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        bool, typer.Option("--version", "-v", callback=version_callback, is_eager=True)
    ] = False,
    verbose: Annotated[
        bool, typer.Option("--verbose", "-V", help="Enable verbose logging.")
    ] = False,
) -> None:
    del version
    setup_logging(level="DEBUG" if verbose else "INFO")


def fail(message: str) -> NoReturn:
    typer.echo(message, err=True)
    raise typer.Exit(1)


@contextmanager
def command() -> Iterator[None]:
    try:
        yield
    except (OSError, ValueError, TelnyxTranscribeError) as exc:
        fail(str(exc))


def configure(*, local: bool = False, server: bool = True, **flags: Any) -> Settings:
    if local or not server:
        flags["webhook_port"] = 5000  # No listener in these modes.
    settings = Settings.from_env(
        **{key: value for key, value in flags.items() if value is not None}
    )
    if local:
        if flags.get("output_file") is None and "OUTPUT_FILE" not in os.environ:
            settings.output_file = Path("transcriptions.tsv")
        if flags.get("max_workers") is None and "MAX_WORKERS" not in os.environ:
            settings.max_workers = 3
    errors = (
        settings.validate_for_transcription_only() if local else settings.validate(server=server)
    )
    if errors:
        fail("\n".join(errors))
    if settings.allow_unsigned:
        typer.echo("Warning: local webhook signature verification is disabled.", err=True)
    return settings


@app.command()
def call(
    numbers_file: Annotated[Path, typer.Argument(exists=True, readable=True, dir_okay=False)],
    output: Output = None,
    workers: Workers = None,
    no_server: Annotated[
        bool, typer.Option("--no-server", help="Use a separate webhook server.")
    ] = False,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Validate the batch offline. No calls or writes.")
    ] = False,
    allow_unsigned: Unsigned = False,
) -> None:
    """Place calls after validating the entire E.164 list."""
    from cli_bulk_caller.services.call_service import load_numbers_from_file

    with command():
        numbers = load_numbers_from_file(str(numbers_file))
        if not numbers:
            fail("No phone numbers found.")
        if dry_run:
            typer.echo(f"Dry run: {len(numbers)} unique numbers. No calls made.")
            return
        from cli_bulk_caller.app import Application

        settings = configure(
            output_file=output,
            max_workers=workers,
            numbers_file=numbers_file,
            allow_unsigned=allow_unsigned,
            server=not no_server,
        )
        application = Application(settings)
        try:
            application.output_service.prepare(calls=True)
            with nullcontext() if no_server else application.listening() as listener:
                if listener:
                    typer.echo(f"Listening on {settings.webhook_host}:{listener.server_port}")
                calls = application.start_calls(numbers)
                typer.echo(
                    f"Initiated {len(calls)}/{len(numbers)} calls. {application.dial_failures} failed."
                )
                if listener and calls:
                    typer.echo("Press Ctrl+C to stop and drain accepted work.")
                    application.wait()
        finally:
            application.cleanup()
        if application.dial_failures or application.handler.failures:
            fail(f"Call processing failed. Check {application.output_service.failure_path}")


@app.command()
def transcribe(
    source: Annotated[Path, typer.Argument(exists=True, readable=True)],
    output: Output = None,
    workers: Workers = None,
    language: Annotated[
        str | None, typer.Option("--language", "-l", help="ISO 639-1 language hint.")
    ] = None,
) -> None:
    """Transcribe one local audio file or a directory."""
    from cli_bulk_caller.services import OutputService, TranscriptionService

    with command():
        settings = configure(local=True, output_file=output, max_workers=workers)
        output_service = OutputService(settings.output_file)
        output_service.prepare(calls=False)

        def complete(result: TranscriptionResult) -> None:
            if result.is_success:
                output_service.write_transcription_result(result)
            else:
                typer.echo(f"{result.filename}: {result.error_message}", err=True)

        with TranscriptionService(settings) as service:
            if source.is_file():
                result = service.transcribe_file(source, language)
                complete(result)
                results = [result]
                if result.is_success:
                    typer.echo(result.text[:500])
            else:
                results = service.transcribe_directory(source, language, on_complete=complete)
        if not results:
            fail("No supported audio files found.")
        successful = sum(result.is_success for result in results)
        typer.echo(
            f"{successful} successful, {len(results)-successful} failed. Output: {settings.output_file}"
        )
        if successful != len(results):
            raise typer.Exit(1)


@app.command()
def server(
    port: Annotated[int | None, typer.Option("--port", "-p", min=1, max=65535)] = None,
    host: Annotated[str | None, typer.Option("--host", "-h")] = None,
    output: Output = None,
    allow_unsigned: Unsigned = False,
) -> None:
    """Receive webhooks for a dedicated Telnyx connection."""
    from cli_bulk_caller.app import Application

    with command():
        settings = configure(
            webhook_host=host, webhook_port=port, output_file=output, allow_unsigned=allow_unsigned
        )
        application = Application(settings)
        try:
            application.output_service.prepare(calls=True)
            typer.echo(
                f"Starting server on {settings.webhook_host}:{settings.webhook_port}. Output: {settings.output_file}"
            )
            application.run_server()
        finally:
            application.cleanup()
        if application.handler.failures:
            fail(f"Webhook processing failed. Check {application.output_service.failure_path}")


@app.command()
def validate() -> None:
    """Check full call and signed server configuration offline."""
    with command():
        configure()
        typer.echo("Call and webhook settings valid. Provider credentials were not tested.")


def run() -> None:
    app()


if __name__ == "__main__":
    run()
