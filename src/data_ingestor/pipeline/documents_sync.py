"""Chunk the documents a document store lists, and keep tax-return consent current."""

import logging
import os
import tempfile
import uuid
from collections.abc import Callable, Iterable
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from data_ingestor.core.config import Settings
from data_ingestor.core.exceptions import DataIngestorError, DocumentNotFoundError, UnsupportedDocumentError
from data_ingestor.export import (
    ConsentAction,
    chunk_directory_lock,
    drop_stale_chunk_text,
    is_tax_return,
    reconcile_consent,
    stored_tax_return_ids,
    withdraw_stored_chunk_set,
    write_chunk_set,
)
from data_ingestor.pipeline.chunk_job import build_document_chunk_set
from data_ingestor.sources import (
    TAX_RETURNS_CATEGORY,
    DocumentRecord,
    DocumentRecordError,
    DocumentsApiClient,
)
from data_ingestor.utils.stop_signals import removed_if_stopped

if TYPE_CHECKING:  # importing it loads transformers, so the run does that only when it converts something
    from data_ingestor.chunking import HybridDocumentChunker

logger = logging.getLogger(__name__)

# The service stamps updated_at when its transaction starts, so a row can commit after a later one
# was listed; the next --updated-since must reach back past that.
# #ASSUME: no documents-API transaction outlasts 5 minutes
# #VERIFY: confirm the longest write transaction with the llc-manager owner; a longer one needs a
# wider overlap than this
UPDATED_SINCE_OVERLAP = timedelta(minutes=5)


def _as_utc(moment: datetime) -> datetime:
    # A time without a zone is read as UTC, as the documents client does when it sends one.
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


@dataclass
class SyncReport:
    """What one run did, by document ID only (titles and text can be personal)."""

    chunked: list[str] = field(default_factory=list)
    withdrawn: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    unsupported: list[tuple[str, str]] = field(default_factory=list)  # can never be chunked as they are
    newest_updated_at: datetime | None = None
    updated_since: datetime | None = None  # the caller's own mark
    failed_updated_at: list[datetime | None] = field(default_factory=list)  # None when unknown

    @property
    def ok(self) -> bool:
        """True when no document failed."""
        return not self.failed

    @property
    def next_updated_since(self) -> datetime | None:
        """The ``updated_since`` that is safe for the next run, or None to run without one.

        It is the newest ``updated_at`` listed less ``UPDATED_SINCE_OVERLAP``, and never later than
        a failed document's ``updated_at`` less the same. The caller's own mark is not moved forward
        when nothing was listed or a failed document's time is unknown.
        """
        # #CRITICAL: Data Integrity: a mark past a failed document would leave it unchunked for good
        # #VERIFY: tests/unit/test_chunk_from_llc_manager.py::test_the_next_updated_since_never_passes_a_failed_document
        bounds = [_as_utc(m) - UPDATED_SINCE_OVERLAP for m in self.failed_updated_at if m is not None]
        if self.newest_updated_at is None or None in self.failed_updated_at:
            if self.updated_since is None:
                return None
            bounds.append(_as_utc(self.updated_since))
        else:
            bounds.append(_as_utc(self.newest_updated_at) - UPDATED_SINCE_OVERLAP)
        return min(bounds)


def sync_documents(
    client: DocumentsApiClient,
    settings: Settings,
    output_dir: Path,
    *,
    updated_since: datetime | None = None,
) -> SyncReport:
    """Chunk every document updated since a time, and check consent on every tax return.

    Two listings are read: documents updated since ``updated_since`` (all documents when it is
    None), and every document in the Tax Returns category regardless of ``updated_since``.
    Each tax return is reconciled against its stored chunk set on every run, because consent can
    be withdrawn without the document changing: a withdrawn document's chunk set is rewritten
    without text. A document in the updated listing is converted and chunked again; a consented
    tax return that was not updated is left as it is.

    The run has two passes. The first settles everything that needs no conversion, so every
    withdrawal and deletion is on disk before the first file is converted: a conversion can take
    minutes, and a run can be stopped partway. The second converts and chunks what the first queued.

    The run holds ``chunk_directory_lock`` on ``output_dir``, so two runs cannot overlap.

    Consent is checked again against the document's current record just before conversion and
    just before the chunk set is written, so consent withdrawn in between never reaches disk.

    A listing with an invalid record is rejected whole, and stays so until the record is fixed.
    Before the error is raised, every stored tax return is looked up and reconciled on its own.

    A document that can never be chunked as it stands is listed in ``unsupported``, not
    ``failed``: retrying it would not help, so it neither fails the run nor holds back the next
    mark. The text of its stored chunk set is kept only when it came from the same file and
    carries the same entity and confidentiality flag, and it then takes the record's current
    labels (``drop_stale_chunk_text``).

    A tax return that was deleted in the document store no longer appears in any listing and
    answers 404. In the first pass, every stored chunk set that is a tax return by its own fields
    and is in neither listing is looked up: a document that is gone has its stored set rewritten
    without text, and one that exists but sits outside the Tax Returns category is reconciled like
    any other. A 404 met while chunking a tax return is handled the same way.

    # #CRITICAL: Security: no chunk text of a tax return is written without consent on file now,
    # and none stays on disk once the document is deleted
    # #VERIFY: tests/unit/test_chunk_from_llc_manager.py (consent withdrawn or document deleted
    # between and during steps; deleted tax returns)
    # #ASSUME: the document store answers 404 only for a document that is gone; a deleted
    # document is not told apart from one that never existed
    # #VERIFY: confirm the soft-delete behaviour of GET /api/v1/documents/{id} with the document
    # store owner

    Args:
        client: Document store client
        settings: Application settings
        output_dir: Chunk-set directory
        updated_since: Only chunk documents updated at or after this time

    Returns:
        The report; ``failed`` lists documents that must be retried, and ``next_updated_since`` is
        the mark for the next run that does not pass them

    Raises:
        DocumentSourceError: If a listing cannot be read completely
        ChunkDirectoryBusyError: If another run is using ``output_dir``
        OSError: If ``output_dir`` cannot be created or locked
    """
    with ExitStack() as held:
        # Locked before the listings when the directory exists. A first run has nothing stored to
        # protect yet, so it locks after them and a run the service refuses leaves no directory.
        existed = output_dir.is_dir()
        if existed:
            held.enter_context(chunk_directory_lock(output_dir))
        try:
            updated = client.list_documents(updated_since=updated_since)
            tax_returns = client.list_documents(category=TAX_RETURNS_CATEGORY)
        except DocumentRecordError as exc:
            if not existed:
                raise
            checked = _check_stored_only(client, settings, output_dir)
            msg = (
                f"{exc.message}; stored tax returns were still checked one by one: "
                f"withdrawn {len(checked.withdrawn)}, failed {len(checked.failed)}"
            )
            raise DocumentRecordError(msg) from exc
        if not existed:
            held.enter_context(chunk_directory_lock(output_dir))
        return _sync_listed(client, settings, output_dir, updated_since, updated, tax_returns)


def _check_stored_only(client: DocumentsApiClient, settings: Settings, output_dir: Path) -> SyncReport:
    """Reconcile each stored tax return from its own record, when a listing was rejected."""
    # #CRITICAL: Security: one invalid record rejects its listing on every run until it is fixed,
    # and that must not keep every other withdrawn or deleted return's text on disk
    # #VERIFY: tests/unit/test_chunk_from_llc_manager.py::test_one_invalid_record_in_a_listing_does_not_keep_withdrawn_or_deleted_text
    report = SyncReport()
    sync = _Sync(client, settings, output_dir, report)
    for document_id in stored_tax_return_ids(output_dir):
        sync.guarded(document_id, sync.check_stored, document_id)
    return report


def _sync_listed(
    client: DocumentsApiClient,
    settings: Settings,
    output_dir: Path,
    updated_since: datetime | None,
    updated: list[DocumentRecord],
    tax_returns: list[DocumentRecord],
) -> SyncReport:
    """Run both passes over the two listings, with the chunk directory locked."""
    report = SyncReport(
        newest_updated_at=max((r.updated_at for r in updated), default=None),
        updated_since=updated_since,
    )
    sync = _Sync(client, settings, output_dir, report)
    updated_ids = {record.id for record in updated}
    # The Tax Returns listing is read second, so for a document in both it is the newer copy.
    candidates = {record.id: record for record in [*updated, *tax_returns]}
    sync.note_updated_at(candidates.values())
    # #CRITICAL: Security: consent and deletions are settled for every document before any
    # conversion starts, so a slow, failing or killed conversion cannot leave withdrawn text behind
    # #VERIFY: tests/unit/test_chunk_from_llc_manager.py::test_every_consent_withdrawal_is_on_disk_before_the_first_conversion
    for record in sorted(candidates.values(), key=lambda r: (r.updated_at, str(r.id))):
        sync.guarded(str(record.id), sync.check_listed, record, record.id in updated_ids)
    for document_id in stored_tax_return_ids(output_dir):
        if uuid.UUID(document_id) not in candidates:
            sync.guarded(document_id, sync.check_stored, document_id)
    for record in sync.pending:
        sync.guarded(str(record.id), sync.chunk, record)
    return report


class _Sync:
    """One run's collaborators and the per-document steps."""

    def __init__(self, client: DocumentsApiClient, settings: Settings, output_dir: Path, report: SyncReport) -> None:
        self._client = client
        self._settings = settings
        self._output_dir = output_dir
        self._report = report
        self._file_mode = int(settings.chunks_file_mode, 8)
        self.pending: list[DocumentRecord] = []  # what the second pass converts
        self._dropped: set[str] = set()  # documents whose out-of-date text this run removed
        self._behind: set[str] = set()  # documents whose stored set could not be brought up to date
        self._chunker: HybridDocumentChunker | None = None
        self._updated_at: dict[str, datetime] = {}

    def note_updated_at(self, records: Iterable[DocumentRecord]) -> None:
        """Remember each document's time, so a failure can hold the next mark back to it."""
        self._updated_at.update((str(record.id), record.updated_at) for record in records)

    def guarded(self, document_id: str, step: Callable[..., None], *args: object) -> None:
        """Run one document's step; a failure is recorded and does not stop the run."""
        try:
            step(*args)
        except Exception as exc:
            # #CRITICAL: Security: whatever one document raises, the documents after it still get
            # their consent check; an error type nobody planned for must not end the run
            # #VERIFY: tests/unit/test_chunk_from_llc_manager.py::test_an_unexpected_error_in_one_document_does_not_stop_later_withdrawals
            logger.warning("Failed %s: %s", document_id, type(exc).__name__)
            self._report.failed.append((document_id, f"{failure_reason(exc)}{self._note(document_id)}"))
            self._report.failed_updated_at.append(self._updated_at.get(document_id))

    # -- consent ---------------------------------------------------------------------

    def _reconcile(self, record: DocumentRecord) -> ConsentAction:
        try:
            return reconcile_consent(
                str(record.id),
                record.document_fields(),
                self._output_dir,
                file_mode=self._file_mode,
            )
        except OSError as exc:
            raise _withdrawal_failed(exc) from exc

    def _follow_record(self, record: DocumentRecord, sha256: str | None = None) -> None:
        """Bring the stored set up to the record without waiting for a conversion to succeed."""
        document_id = str(record.id)
        # #CRITICAL: Security: a conversion can fail on every run, so text must not stay readable
        # meanwhile under an entity, confidentiality flag or file the document no longer has
        # #VERIFY: tests/unit/test_chunk_from_llc_manager.py::test_a_failed_conversion_does_not_leave_text_under_labels_the_document_no_longer_has
        try:
            dropped = drop_stale_chunk_text(
                document_id,
                record.document_fields(sha256),
                self._output_dir,
                file_mode=self._file_mode,
            )
        except OSError as exc:
            # The document is still converted: its write replaces a file that could not be read.
            # A run that does not get that far says so with the failure.
            logger.warning("Stored set of %s not brought up to date: %s", document_id, type(exc).__name__)
            self._behind.add(document_id)
            return
        self._behind.discard(document_id)
        if dropped:
            self._dropped.add(document_id)

    def _note(self, document_id: str) -> str:
        """Say what happened to the stored set of a document this run could not chunk."""
        if document_id in self._behind:
            return "; its stored chunk set could not be brought up to date"
        return "; its stored text was out of date and was removed" if document_id in self._dropped else ""

    def _settled(self, action: ConsentAction, document_id: str) -> bool:
        """Note a terminal consent outcome; True when the document needs no chunking."""
        if action is ConsentAction.WITHDRAWN:
            self._report.withdrawn.append(document_id)
            return True
        if action is ConsentAction.SKIP:
            self._report.skipped.append(document_id)
            return True
        return False

    def _withdraw_gone(self, document_id: str) -> None:
        """Rewrite a deleted tax return's stored set without text."""
        try:
            action = withdraw_stored_chunk_set(document_id, self._output_dir, file_mode=self._file_mode)
        except OSError as exc:
            raise _withdrawal_failed(exc) from exc
        self._settled(action, document_id)

    def _vanished(self, current: DocumentRecord | None, listed: DocumentRecord) -> bool:
        """True when the document is gone; a tax return's stored text is withdrawn."""
        if current is not None:
            return False
        document_id = str(listed.id)
        if is_tax_return(listed.document_fields()):
            self._withdraw_gone(document_id)
        else:
            self._report.skipped.append(document_id)
        return True

    # -- documents -------------------------------------------------------------------

    def check_stored(self, document_id: str) -> None:
        """Check a stored tax return the listings did not reach (deleted, or in another category)."""
        record = self._client.get_document(document_id)
        if record is None:
            self._withdraw_gone(document_id)
        else:
            self.note_updated_at([record])
            self.check_listed(record, in_updated=False)

    def check_listed(self, listed: DocumentRecord, in_updated: bool) -> None:
        """Reconcile consent for one document, then queue it when it needs chunking."""
        document_id = str(listed.id)
        action = self._reconcile(listed)
        if self._settled(action, document_id):
            return
        self._follow_record(listed)
        out_of_date = document_id in self._dropped or document_id in self._behind
        if not in_updated and action is not ConsentAction.CHUNK and not out_of_date:
            self._report.unchanged.append(document_id)
            return
        self.pending.append(listed)

    def chunk(self, listed: DocumentRecord) -> None:
        """Convert, chunk and write one queued document, checking it again before each step."""
        document_id = str(listed.id)
        # The listing can be out of date by the time the document is reached: use its current record.
        current = self._client.get_document(listed.id)
        if self._vanished(current, listed) or current is None:
            return
        if self._settled(self._reconcile(current), document_id):
            return
        self._follow_record(current)
        converted = self._convert(current)
        if converted is None:
            self._vanished(None, listed)
            return
        outcome, fields = converted

        # #CRITICAL: Security: consent can be withdrawn, or the document deleted, while the file
        # converts, so the record is read again before anything is written
        # #VERIFY: tests/unit/test_chunk_from_llc_manager.py::test_consent_withdrawn_while_the_document_is_converting_is_not_written
        # and test_a_record_that_changed_during_conversion_is_not_written_and_is_retried (labels, entity)
        latest = self._client.get_document(listed.id)
        if self._vanished(latest, listed) or latest is None:
            return
        if self._settled(self._reconcile(latest), document_id):
            return
        sha256 = fields["sha256"]
        if latest.updated_at != current.updated_at or latest.document_fields(sha256) != fields:
            self._follow_record(latest)
            msg = "the record changed while the file was converted; it will be retried next run"
            raise DataIngestorError(msg)
        if isinstance(outcome, UnsupportedDocumentError):
            self._set_aside(document_id, fields, outcome)
            return
        write_chunk_set(outcome, self._output_dir, file_mode=self._file_mode)
        self._behind.discard(document_id)
        self._report.chunked.append(document_id)

    def _set_aside(self, document_id: str, fields: dict[str, Any], why: UnsupportedDocumentError) -> None:
        """Report a document that can never be chunked, removing any out-of-date stored text."""
        if drop_stale_chunk_text(document_id, fields, self._output_dir, file_mode=self._file_mode):
            self._dropped.add(document_id)
        self._behind.discard(document_id)
        logger.info("Unsupported %s", document_id)
        self._report.unsupported.append((document_id, f"{why}{self._note(document_id)}"))

    def _shared_chunker(self) -> "HybridDocumentChunker":
        # Built on first use and kept: loading the tokenizer takes longer than chunking a document
        if self._chunker is None:
            from data_ingestor.chunking import HybridDocumentChunker

            self._chunker = HybridDocumentChunker.from_settings(self._settings)
        return self._chunker

    def _convert(
        self,
        current: DocumentRecord,
    ) -> tuple[dict[str, Any] | UnsupportedDocumentError, dict[str, Any]] | None:
        """Download and chunk one document; None when its file is gone because it was deleted.

        The first item is the chunk set, or the reason the document can never have one. That
        reason is returned, not raised, so the same checks run before anything on disk changes.
        """
        holding = tempfile.TemporaryDirectory(prefix="chunk-")
        # registered until the directory is gone: a stop signal deletes it too
        with removed_if_stopped(Path(holding.name)), holding as scratch:
            try:
                downloaded = self._client.download_file(current.id, Path(scratch))
            except DocumentNotFoundError:
                if self._client.get_document(current.id) is None:
                    return None
                raise
            if current.sha256 is None:
                # only the download can say that the file was replaced
                self._follow_record(current, downloaded.sha256)
            elif current.sha256 != downloaded.sha256:
                msg = "the file changed after its record was read; it will be retried next run"
                raise DataIngestorError(msg)
            fields = current.document_fields(downloaded.sha256)
            outcome: dict[str, Any] | UnsupportedDocumentError
            try:
                outcome = build_document_chunk_set(
                    self._settings,
                    downloaded.path,
                    document_id=str(current.id),
                    document_fields=fields,
                    chunker=self._shared_chunker(),
                )
            except UnsupportedDocumentError as exc:
                outcome = exc
        return outcome, fields


def failure_reason(exc: Exception) -> str:
    """Say why a document failed without quoting anything that may come from the document.

    Only this package's own errors are written to be shown. An ``OSError`` message carries file
    names, and any other message (a validation error, for one) can quote document text, so those
    are reported by their type, with the operating system's fixed text for an error number.
    """
    if isinstance(exc, DataIngestorError):
        return str(exc)
    if isinstance(exc, OSError):
        # errno is whatever the raiser passed (two strings make it a string), and this must not
        # raise: it runs while a failure is being recorded, so an error here would end the run
        known = isinstance(exc.errno, int) and 0 < exc.errno < 2**31
        detail = f": {os.strerror(exc.errno)}" if known else ""
        return f"file operation failed ({type(exc).__name__}{detail})"
    return f"unexpected {type(exc).__name__}"


def _withdrawal_failed(exc: OSError) -> DataIngestorError:
    # The stored set may still hold consented text, so say plainly that withdrawal failed.
    msg = f"consent withdrawal failed ({type(exc).__name__}); the stored chunk set was not replaced"
    return DataIngestorError(msg)
