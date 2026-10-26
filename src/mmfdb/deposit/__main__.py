"""``python -m mmfdb.deposit`` -- review and upload records from a terminal."""

from __future__ import annotations

import sys
from pathlib import Path

import click

from . import blockers, build_package, compare, refresh_remote, scan
from . import publish as _publish
from . import upload as _upload
from .record import DepositRecord
from .zenodo import ZenodoClient


def _load(folder: str) -> DepositRecord:
    return DepositRecord.load(Path(folder))


@click.group()
def cli() -> None:
    """Review, package and upload deposition records."""


@cli.command("new")
@click.argument("root", type=click.Path(file_okay=False))
@click.argument("name")
@click.option("--title", default="", help="The Zenodo title.")
def new_cmd(root: str, name: str, title: str) -> None:
    """Make an empty record ROOT/NAME with a metadata template."""
    from .compose import new_record

    rec = new_record(root, name, title)
    click.echo(f"{rec.folder}: created; add data with `add`, fill the metadata with `metadata`")


@cli.command("add")
@click.argument("folder", type=click.Path(exists=True, file_okay=False))
@click.argument("paths", nargs=-1, required=True, type=click.Path(exists=True))
@click.option("--as", "role", type=click.Choice(["measurement", "calibration"]), required=True)
@click.option("--name", required=True, help="The item's folder name.")
@click.option("--group", default="", help="A calibration's group (setup and day).")
@click.option("--copy", is_flag=True, help="Copy even where a hard link is possible.")
def add_cmd(folder: str, paths: tuple[str, ...], role: str, name: str, group: str,
            copy: bool) -> None:
    """Put files or folders into the record as one item (never overwrites)."""
    from .compose import add_data

    rec = _load(folder)
    r = add_data(rec, paths, role, name, group, link=not copy)
    click.echo(f"{r['item']}: {r['linked']} linked, {r['copied']} copied, "
               f"{r['present']} already there")


@cli.command("metadata")
@click.argument("folder", type=click.Path(exists=True, file_okay=False))
@click.option("--set", "source", type=click.Path(exists=True, dir_okay=False),
              help="Replace the Zenodo metadata with this JSON file.")
def metadata_cmd(folder: str, source: str | None) -> None:
    """Show (or --set) the Zenodo metadata and what keeps it from being complete."""
    import json

    from .compose import zenodo_problems
    from .record import refresh_metadata_item

    rec = _load(folder)
    if source:
        rec.metadata = json.loads(Path(source).read_text(encoding="utf-8"))
        refresh_metadata_item(rec)
        rec.save()
    click.echo(json.dumps(rec.metadata, indent=2, ensure_ascii=False))
    problems = zenodo_problems(rec.metadata)
    click.echo("complete" if not problems else "to fix:\n  " + "\n  ".join(problems))


@cli.command("scan")
@click.argument("folder", type=click.Path(exists=True, file_okay=False))
def scan_cmd(folder: str) -> None:
    """Create or refresh <folder>.deposit.json (reviews are kept)."""
    rec = scan(folder)
    click.echo(f"{rec.save()}: {len(rec.items)} items {rec.counts()}")


@cli.command()
@click.argument("folder")
def status(folder: str) -> None:
    """Items, their review state and what blocks the upload."""
    rec = _load(folder)
    for i in rec.items:
        flag = f"  ! {'; '.join(i.flags)}" if i.flags else ""
        click.echo(f"{i.status:9} {i.role:12} {i.id} ({i.files} files, {i.bytes / 1e6:.1f} MB){flag}")
    b = blockers(rec)
    click.echo("upload: " + ("cleared" if not b else f"blocked ({len(b)})"))
    for line in b:
        click.echo(f"  - {line}")


@cli.command()
@click.argument("folder")
@click.argument("item_ids", nargs=-1, required=True)
@click.option("--reject", is_flag=True, help="Reject instead of approve.")
@click.option("--note", default="", help="Why.")
def review(folder: str, item_ids: tuple[str, ...], reject: bool, note: str) -> None:
    """Approve (or --reject) items by id."""
    rec = _load(folder)
    for item_id in item_ids:
        rec.set_review(item_id, "rejected" if reject else "approved", note)
    rec.save()
    click.echo(rec.counts())


@cli.command()
@click.argument("folder")
@click.argument("out_dir")
@click.option("--separate-metadata", is_flag=True,
              help="Keep the editable metadata (README.md, metadata.cif) out of the archive: "
                   "they are uploaded beside it as sidecars, so correcting them later never "
                   "re-sends the raw data (`upload --metadata-only`).")
def package(folder: str, out_dir: str, separate_metadata: bool) -> None:
    """Build the upload archive from the current content."""
    rec = _load(folder)
    p = build_package(rec, out_dir, separate_metadata=separate_metadata)
    rec.save()
    mode = rec.package.get("mode", "bundled")
    click.echo(f"{p}: {rec.package['bytes']:,} B md5 {rec.package['md5']} ({mode})")


@cli.command("review-policy")
@click.argument("folder", type=click.Path(exists=True, file_okay=False))
@click.option("--require-semantic", is_flag=True,
              help="Opt this record in: every external mutation (upload, metadata swap, "
                   "DOI reservation, publish -- sandbox AND production) then needs a "
                   "current, passing independent semantic review of the exported "
                   "artifacts. Nothing here switches it off again.")
@click.option("--require-curation-context", "require_curation", is_flag=True,
              help="Opt this record in: readiness and transfer then also need current "
                   "curation context -- acknowledged briefing entries, no unresolved "
                   "contradiction, a candidate packet bound to the CURRENT briefing "
                   "(a briefing revision re-blocks the record). Nothing here switches "
                   "it off again.")
@click.option("--campaign", default="", help="The campaign the requirement belongs to.")
@click.option("--note", default="", help="Why the requirement was set.")
def review_policy(folder: str, require_semantic: bool, require_curation: bool,
                  campaign: str, note: str) -> None:
    """Show (or, with --require-*, set) the record's review policy."""
    import json as _json

    from .semantic_review import gate_findings, required

    rec = _load(folder)
    if require_semantic:
        from .semantic_review import require_semantic_review

        if required(rec):
            raise click.ClickException(f"{rec.name}: semantic review is already required")
        require_semantic_review(rec, campaign=campaign, note=note)
    if require_curation:
        from .curation_gate import require_curation_context, required as curation_required

        if curation_required(rec):
            raise click.ClickException(f"{rec.name}: curation context is already required")
        require_curation_context(rec, campaign=campaign, note=note)
    if require_semantic or require_curation:
        rec.save()
    p = rec.review_policy
    if p:
        click.echo(_json.dumps(p, indent=2, ensure_ascii=False))
    else:
        click.echo(f"{rec.name}: no review policy -- the generic gates apply")
    for line in gate_findings(rec):
        click.echo(f"  - {line}")


@cli.command("review-report")
@click.argument("folder", type=click.Path(exists=True, file_okay=False))
@click.option("--scaffold", "scaffold_flag", is_flag=True,
              help="Print an EMPTY report for a reviewer to fill in after reading the "
                   "exported artifacts. It carries no verdict; installing it is refused "
                   "until a review actually happened. Nothing generates a PASS report.")
@click.option("--install", "install_path", type=click.Path(exists=True, dir_okay=False),
              help="Install the completed review from this JSON file (refused unless it "
                   "reviews exactly the current artifacts).")
@click.option("--out", "out_path", type=click.Path(dir_okay=False),
              help="With --scaffold: write the scaffold here instead of printing it.")
def review_report(folder: str, scaffold_flag: bool, install_path: str | None,
                  out_path: str | None) -> None:
    """Show, scaffold or install the independent semantic review report."""
    import json as _json

    from .semantic_review import (bundle_digest, current_report, effective_verdict,
                                  gate_findings, install_report, report_path, required,
                                  scaffold)

    rec = _load(folder)
    if scaffold_flag and install_path:
        raise click.ClickException("--scaffold and --install are exclusive")
    if scaffold_flag:
        s = scaffold(rec)
        text = _json.dumps(s, indent=2, ensure_ascii=False) + "\n"
        if out_path:
            Path(out_path).write_text(text, encoding="utf-8")
            click.echo(f"scaffold for digest {s['reviewed_artifact_digest'][:12]} "
                       f"written to {out_path} -- a reviewer must fill it in; "
                       "nothing in the tool can turn it into a PASS")
        else:
            click.echo(text)
        return
    if install_path:
        try:
            stored = install_report(rec, _json.loads(Path(install_path).read_text("utf-8")),
                                    source=install_path)
        except ValueError as exc:
            raise click.ClickException(str(exc))
        rec.save()
        click.echo(f"{rec.name}: review installed (verdict {stored['verdict']}, "
                   f"bound to {stored['reviewed_artifact_digest'][:12]})")
        for line in gate_findings(rec):
            click.echo(f"  - {line}")
        return
    click.echo(f"policy: {rec.review_policy or 'none'}")
    if required(rec):
        click.echo(f"reports: {report_path(rec)}")
        click.echo(f"current artifact digest: {bundle_digest(rec)}")
        report = current_report(rec)
        if report:
            click.echo(f"current report: verdict {report.get('verdict')} "
                       f"(effective {effective_verdict(report)}, "
                       f"findings {len(report.get('findings', []))}, "
                       f"reviewer {report.get('reviewer', {}).get('by')})")
        else:
            click.echo("current report: none for these bytes")
    for line in gate_findings(rec):
        click.echo(f"  - {line}")


def _client(sandbox: bool) -> ZenodoClient:
    """The client of zenodo.org or the sandbox; the token comes from the keychain or
    the host's environment variable (``ZENODO_TOKEN`` / ``ZENODO_SANDBOX_TOKEN``),
    never from the command line."""
    return ZenodoClient(base="https://sandbox.zenodo.org/api" if sandbox else
                        "https://zenodo.org/api")


_SANDBOX = click.option("--sandbox", is_flag=True, help="sandbox.zenodo.org instead of zenodo.org.")


def _host(sandbox: bool) -> str:
    """The repository a --sandbox flag points at (no client, no token read)."""
    from .zenodo import host_of
    return host_of("https://sandbox.zenodo.org/api" if sandbox else "https://zenodo.org/api")
_COLUMNS = ("name", "approved", "gate", "upload", "state", "deposition", "reserved_doi", "doi",
            "last_upload")


@cli.command()
@click.argument("root", type=click.Path(exists=True, file_okay=False))
@click.option("--json", "as_json", is_flag=True, help="One JSON object per record.")
@_SANDBOX
def records(root: str, as_json: bool, sandbox: bool) -> None:
    """Every record under ROOT: review, gate, and what Zenodo holds of it.

    UPLOAD is what `upload` would do: new, update, new version, or current
    (this package and metadata are on Zenodo already). With --sandbox the
    sandbox.zenodo.org state is shown instead of zenodo.org.
    """
    import json

    from .zenodo import record_status

    rows = []
    for state in sorted(Path(root).glob("*.deposit.json")):
        folder = state.with_name(state.name.removesuffix(".deposit.json"))
        rows.append(record_status(DepositRecord.load(folder), _host(sandbox)))
    if as_json:
        for r in rows:
            click.echo(json.dumps(r, ensure_ascii=False))
        return
    widths = {c: max([len(c)] + [len(str(r[c])) for r in rows]) for c in _COLUMNS}
    click.echo("  ".join(c.upper().ljust(widths[c]) for c in _COLUMNS))
    for r in rows:
        click.echo("  ".join(str(r[c]).ljust(widths[c]) for c in _COLUMNS))


@cli.command()
@click.argument("folders", nargs=-1, required=True)
@_SANDBOX
@click.option("--dry-run", is_flag=True, help="Say what would be uploaded; send nothing.")
@click.option("--metadata-only", is_flag=True,
              help="Swap the metadata of an unpublished draft without sending the raw archive: "
                   "the changed sidecars and the reviewed Zenodo metadata only. Refused while "
                   "anything blocks (the edited metadata must be reviewed again), for a "
                   "published record (immutable; a correction is a new version), and when the "
                   "draft does not hold the raw archive unchanged.")
def upload(folders: tuple[str, ...], sandbox: bool, dry_run: bool, metadata_only: bool) -> None:
    """Upload records: a new draft, an update of the draft, or a new version.

    A record whose package and metadata are on Zenodo already is skipped; one
    that is not cleared (anything pending, rejected or failing a check) is
    refused and named. Nothing is published.
    """
    from .zenodo import GateError, metadata_plan, upload_kind, upload_metadata

    failed = 0
    for folder in folders:
        rec = _load(folder)
        if metadata_only:
            plan = metadata_plan(rec, _host(sandbox))
            if plan["refused"]:
                click.echo(f"{rec.name}: metadata-only refused -- {plan['refused'][0]}")
                failed += 1
                continue
            if dry_run:
                names = ", ".join(o["file"] for o in plan["ops"] if o["action"] != "keep")
                click.echo(f"{rec.name}: would swap metadata on draft {plan['deposition']} "
                           f"({names or 'the Zenodo metadata only'}); the raw archive stays")
                continue
            try:
                remote = upload_metadata(rec, _client(sandbox))
                click.echo(f"{rec.name}: metadata swapped on draft {remote['deposition_id']}, "
                           + ("; ".join(compare(rec, _host(sandbox))) or "md5 verified"))
            except (GateError, RuntimeError) as exc:
                click.echo(f"{rec.name}: metadata-only failed -- {exc}")
                failed += 1
            finally:
                rec.save()
            continue
        kind = upload_kind(rec, _host(sandbox))
        b = blockers(rec)
        if kind == "current":
            click.echo(f"{rec.name}: current -- skipped")
            continue
        if b:
            click.echo(f"{rec.name}: {kind} refused -- {len(b)} blocking: {b[0]}")
            failed += 1
            continue
        if dry_run:
            click.echo(f"{rec.name}: would {kind} ({rec.package['bytes']:,} B, md5 "
                       f"{rec.package['md5']})")
            continue
        try:
            remote = _upload(rec, _client(sandbox))
            click.echo(f"{rec.name}: {kind} -> draft {remote['deposition_id']}, "
                       + ("; ".join(compare(rec, _host(sandbox))) or "md5 verified"))
        except (GateError, RuntimeError) as exc:
            click.echo(f"{rec.name}: {kind} failed -- {exc}")
            failed += 1
        finally:
            rec.save()
    sys.exit(1 if failed else 0)


@cli.command("reserve-doi")
@click.argument("folder")
@_SANDBOX
def reserve_doi_cmd(folder: str, sandbox: bool) -> None:
    """Reserve the record's DOI before publishing (needs the Zenodo metadata approved)."""
    from .zenodo import reserve_doi

    rec = _load(folder)
    try:
        doi = reserve_doi(rec, _client(sandbox))
    finally:
        rec.save()
    click.echo(f"{rec.name}: reserved DOI {doi} (registered when the record is published)")


@cli.command()
@click.argument("folder")
@_SANDBOX
def check(folder: str, sandbox: bool) -> None:
    """Read the draft back from Zenodo and compare it with the package."""
    rec = _load(folder)
    refresh_remote(rec, _client(sandbox))
    rec.save()
    click.echo(compare(rec, _host(sandbox)) or "remote matches the package")


@cli.command("migrate-remote")
@click.argument("folder")
@_SANDBOX
@click.option("--production", is_flag=True,
              help="Attach the legacy state to zenodo.org instead of the sandbox.")
def migrate_remote_cmd(folder: str, sandbox: bool, production: bool) -> None:
    """Attach a legacy flat remote state to ONE repository, explicitly.

    A sidecar written before the remote state was kept per host does not say
    which repository its deposition ids belong to; nothing acts on them until
    this command names the host (--sandbox or --production, exactly one).
    """
    from .record import migrate_remote

    if sandbox == production:  # neither, or both: ambiguous by definition
        raise click.ClickException("name one repository: --sandbox or --production")
    rec = _load(folder)
    try:
        legacy = migrate_remote(rec, _host(sandbox))
    except ValueError as exc:
        raise click.ClickException(str(exc))
    rec.save()
    click.echo(f"{rec.name}: legacy remote state (deposition "
               f"{legacy.get('deposition_id')}) attached to {_host(sandbox)}; "
               "the decision is in the record's log")


@cli.command()
@click.argument("folder")
@_SANDBOX
def history(folder: str, sandbox: bool) -> None:
    """Every upload of the record and every published version, for one repository."""
    from .zenodo import remote_view, upload_history

    rec = _load(folder)
    host = _host(sandbox)
    if rec.remote.get("_legacy"):
        click.echo(f"legacy remote state, host not recorded -- "
                   f"`python -m mmfdb.deposit migrate-remote {rec.folder} "
                   "--sandbox|--production` attaches it")
    for u in upload_history(rec, host):
        click.echo(f"{u['at'][:16]}  {u['kind']:12} {u['deposition_id']}  {u['md5']}  "
                   f"{'verified' if u.get('verified') else 'NOT verified'}")
    r = remote_view(rec, host)
    for v in r.get("published", []):
        click.echo(f"{str(v.get('published_at', ''))[:16]}  published    {v['deposition_id']}  "
                   f"DOI {v['doi']}")
    if r.get("doi"):
        click.echo(f"{str(r.get('published_at', ''))[:16]}  published    "
                   f"{r['deposition_id']}  DOI {r['doi']}")


@cli.command("approve-publish")
@click.argument("folder")
@click.option("--note", default="")
def approve_publish(folder: str, note: str) -> None:
    """Approve publishing exactly the current package."""
    rec = _load(folder)
    rec.approve_publish(note)
    rec.save()
    click.echo(f"publishing approved for md5 {rec.package['md5']}")


@cli.command()
@click.argument("folder")
@_SANDBOX
def publish(folder: str, sandbox: bool) -> None:
    """Publish the draft -- irreversible, so asked three times, the last by typing its name.

    Refused unless the draft matches the package and publishing is approved.
    """
    rec = _load(folder)
    host = _host(sandbox)
    b = blockers(rec, for_publish=True, host=host)
    if b:
        raise click.ClickException(f"not cleared for publishing on {host}: {b[0]}")
    click.confirm(f"Publish {rec.name} on {host}? Publishing is irreversible: the record gets "
                  "a DOI and can never be deleted.", abort=True)
    click.confirm(f"Are you sure? The published files ({rec.package['bytes']:,} B, md5 "
                  f"{rec.package['md5']}) can never be changed -- only a new version can "
                  "follow.", abort=True)
    typed = click.prompt("Last question: type the record's name to publish now")
    if typed.strip() != rec.name:
        raise click.ClickException("the name does not match -- nothing published")
    try:
        remote = _publish(rec, _client(sandbox))
    finally:
        rec.save()
    click.echo(f"published: {remote.get('doi')}")


if __name__ == "__main__":
    sys.exit(cli())
