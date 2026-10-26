"""``python -m mmfdb.curation`` -- briefings, candidate runs, status.

The commands are thin wrappers over :func:`mmfdb.curation.pipeline.run` and
:func:`mmfdb.curation.pipeline.check_status`: the CLI and the Python API run
the same code and produce the same packets.
"""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import click

from .candidate import packet_digest
from .pipeline import check_status, run
from .scientific_context import ContextError, ContextStore, sidecar_path


def _load_store(folder: str) -> ContextStore:
    return ContextStore.load(Path(folder))


@click.group()
def cli() -> None:
    """The evidence-led curation pipeline: briefings, candidates, status."""


@cli.command("briefing-add")
@click.argument("project", type=click.Path(exists=True, file_okay=False))
@click.argument("file", type=click.Path(exists=True, dir_okay=False))
def briefing_add(project: str, file: str) -> None:
    """Add briefing entries (a mapping or a list of them) to PROJECT.

    Revising an existing entry requires ``supersedes``: the exact digest of
    the version being replaced.  Human supersession is always explicit.
    """
    store = _load_store(project)
    d = json.loads(Path(file).read_text(encoding="utf-8"))
    for entry in (d if isinstance(d, list) else [d]):
        try:
            stored = store.add(entry)
        except ContextError as exc:
            raise click.ClickException(str(exc))
        click.echo(f"{stored['entry_id']} v{stored['version']} "
                   f"{stored['digest'][:12]}  {stored['statement'][:60]}")
    click.echo(f"context digest {store.context_digest()[:12]} ({sidecar_path(project)})")


@cli.command("briefing")
@click.argument("project", type=click.Path(exists=True, file_okay=False))
@click.option("--json", "as_json", is_flag=True, help="One JSON object per entry.")
def briefing(project: str, as_json: bool) -> None:
    """The briefing a candidate run -- and a reviewer -- receives."""
    store = _load_store(project)
    if as_json:
        for e in store.effective():
            click.echo(json.dumps(e, ensure_ascii=False))
    else:
        for e in store.effective():
            src = e.get("source") or {}
            click.echo(f"{e['entry_id']} v{e['version']} [{src.get('kind', '?')}: "
                       f"{src.get('by', '?')}] {e['statement'][:80]}")
            for line in (e.get("prohibited_inference") or []):
                click.echo(f"    prohibited: {line}")
            for c in (e.get("unresolved_conflicts") or []):
                click.echo(f"    conflict: {c.get('description', '')}")
        if not store.effective():
            click.echo("(no briefing entries)")
    for c in store.conflicts():
        click.echo(f"CONFLICT ({c['kind']}): {c['description']}")
    click.echo(f"context digest {store.context_digest()[:12]}")


def _load_adapter(spec: str):
    module_name, _, attr = spec.partition(":")
    if not attr:
        raise click.ClickException("--adapter must be 'module:Callable'")
    module = importlib.import_module(module_name)
    obj = getattr(module, attr)
    return obj() if isinstance(obj, type) else obj


@cli.command()
@click.argument("project", type=click.Path(file_okay=False))
@click.option("--adapter", "adapter_spec", required=True,
              help="The adapter as 'module:Callable' (a class or a factory).")
@click.option("--input", "inputs", multiple=True,
              help="A named input, NAME=PATH. Repeatable.")
@click.option("--out", "out_dir", type=click.Path(file_okay=False), default=None,
              help="Where the packet is written (default: beside PROJECT).")
@click.option("--by", default="", help="Who ran this (recorded on the packet).")
def run_cmd(project: str, adapter_spec: str, inputs: tuple[str, ...],
            out_dir: str | None, by: str) -> None:
    """Run the candidate pipeline -- the same run() the Python API calls."""
    named = {}
    for spec in inputs:
        name, _, path = spec.partition("=")
        if not name or not path:
            raise click.ClickException(f"--input must be NAME=PATH, not {spec!r}")
        named[name] = path
    try:
        adapter = _load_adapter(adapter_spec)
        packet = run(adapter, project, named, out_dir=out_dir, by=by)
    except (ContextError, ImportError, AttributeError) as exc:
        raise click.ClickException(str(exc))
    click.echo(f"packet {packet['candidate_id']} stage {packet['stage']} "
               f"({len(packet['selected_facts'])} facts, "
               f"{len(packet['unresolved_fields'])} unresolved)")
    for f in check_status(project)["findings"]:
        click.echo(f"  - {f}")


@cli.command()
@click.argument("project", type=click.Path(exists=True, file_okay=False))
def check(project: str) -> None:
    """Status: is the newest candidate current, acknowledged and clean?"""
    status = check_status(project)
    click.echo(f"project {status['project']}: context {status['context_digest'][:12]} "
               f"({status['context_entries']} entries), "
               + (f"packet {status['packets'][0]['candidate_id']} "
                  f"stage {status['packets'][0]['stage']}" if status["packets"]
                  else "no packet"))
    click.echo("ok" if status["ok"] else f"not ok ({len(status['findings'])} finding(s))")
    for f in status["findings"]:
        click.echo(f"  - {f}")
    sys.exit(0 if status["ok"] else 1)


@cli.command()
@click.argument("project", type=click.Path(exists=True, file_okay=False))
def evidence(project: str) -> None:
    """The canonical evidence bundle: context digest, packets, their digests."""
    status = check_status(project)
    click.echo(json.dumps({
        "project": status["project"],
        "context_digest": status["context_digest"],
        "conflicts": status["conflicts"],
        "packets": status["packets"],
        "ok": status["ok"],
        "findings": status["findings"],
    }, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    sys.exit(cli())
