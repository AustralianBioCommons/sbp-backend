"""Helpers for result-specific route responses and artifact discovery."""

from __future__ import annotations

import csv
import logging
import re
from collections.abc import Awaitable, Callable
from contextlib import closing
from dataclasses import dataclass
from io import BytesIO, StringIO
from shutil import copyfileobj
from tempfile import TemporaryFile
from typing import IO, Any, Literal, Protocol, cast, get_args
from urllib.parse import quote
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

from botocore.exceptions import BotoCoreError
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ..config import Settings, get_settings
from ..db.models.core import DataTransfer, RunOutput, S3Object, WorkflowRun
from ..schemas.backend import DataTransferMode
from ..schemas.workflows.shared import (
    ResultDownloadItem,
    ResultLogEntry,
    WorkflowName,
    WorkflowTool,
)
from .data_movement import DataMovement, uses_native_data
from .s3 import (
    S3ConfigurationError,
    S3ServiceError,
    generate_presigned_url,
    list_s3_files,
    read_s3_bytes,
    read_s3_file,
    stream_s3_bytes,
    upload_file_to_s3,
)
from .s3 import s3_uri_to_key as s3_uri_to_key

OutputCategory = Literal["report", "stats_csv", "pdb", "snapshot", "alignment", "pae", "usage"]


class OutputClassifier(Protocol):
    """Function that classifies a workflow output key into a category."""

    def __call__(self, key: str, sample_id: str | None) -> ClassifiedOutput | None: ...


class GetScoreFile(Protocol):
    """Return the path to the score file for a workflow run."""

    def __call__(self, keys: list[str], sample_id: str | None) -> str | None: ...


class ExtractMaxScore(Protocol):
    """Extract a max score from an S3 object."""

    def __call__(
        self, score_file: str, settings: Settings | None = None
    ) -> Awaitable[float | None]: ...


class ExtractDesignCount(Protocol):
    """Count the designs that passed the pipeline's own filters, from an S3 object."""

    def __call__(
        self, score_file: str, settings: Settings | None = None
    ) -> Awaitable[int | None]: ...


@dataclass(frozen=True)
class ClassifiedOutput:
    category: OutputCategory
    label: str


@dataclass(frozen=True)
class OutputTransferItem:
    """One Gadi-to-S3 transfer item needed before result metadata sync."""

    source_location: str
    destination_location: str
    recursive: bool = True


@dataclass(frozen=True)
class WorkflowResultsSpec:
    """
    Defines the output categories for a workflow, along
    with functions to classify outputs into these categories
    """

    kind: WorkflowName
    tool: WorkflowTool
    required_categories: set[OutputCategory]
    get_prefixes: Callable[[WorkflowRun], list[str]]
    classifier: OutputClassifier
    get_score_file: GetScoreFile
    extract_max_score: ExtractMaxScore
    # Only set for workflows whose score file is a list of designs that already
    # passed the pipeline's own filters (de-novo-design); None everywhere else.
    extract_design_count: ExtractDesignCount | None = None
    supports_snapshots: bool = False
    # Flagged in `get_result_output_downloads`'s `zip_categories` for a UI
    # to bundle as one zip instead of listing individually; still returned
    # in `downloads` itself for callers that read files directly.
    hidden_download_categories: frozenset[OutputCategory] = frozenset()
    get_prediction_pae_keys: Callable[[WorkflowRun, str], tuple[str, ...]] | None = None

    def get_transfer_prefixes(self, run: WorkflowRun) -> list[str]:
        """Return run-scoped output prefixes that should be transferred from Gadi."""
        prefixes = _non_root_output_prefixes(run, self.get_prefixes(run))
        backend = run.get_backend()
        if run.id and backend.service_usage_enabled:
            prefixes.append(f"{run.id}/UsageReport.csv")
        return prefixes

    def get_transfer_items(
        self,
        run: WorkflowRun,
        settings: Settings | None = None,
    ) -> list[OutputTransferItem]:
        """Return Gadi-to-S3 transfer items for this workflow run's outputs."""
        settings = settings or get_settings()
        return _build_output_transfer_items(
            run,
            workflow_name=self.kind,
            prefixes=self.get_transfer_prefixes(run),
            settings=settings,
        )

    def create_output_transfers(
        self,
        db: Session,
        run: WorkflowRun,
        settings: Settings | None = None,
    ) -> list[DataTransfer]:
        """Create pending Globus output transfers for this run"""
        transfer_items = self.get_transfer_items(run, settings=settings)
        if not transfer_items:
            return []

        existing_transfers = db.scalars(
            select(DataTransfer).where(
                DataTransfer.workflow_run_id == run.id,
                DataTransfer.provider == "globus",
                DataTransfer.direction == "output",
            )
        ).all()
        transfers_by_location = {
            (transfer.source_location, transfer.destination_location): transfer
            for transfer in existing_transfers
        }

        changed = False
        output_transfers: list[DataTransfer] = []
        for item in transfer_items:
            key = (item.source_location, item.destination_location)
            data_transfer = transfers_by_location.get(key)
            if data_transfer is None:
                data_transfer = DataTransfer(
                    workflow_run_id=run.id,
                    direction="output",
                    provider="globus",
                    source_location=item.source_location,
                    destination_location=item.destination_location,
                    recursive=item.recursive,
                    status="pending",
                )
                db.add(data_transfer)
                transfers_by_location[key] = data_transfer
                changed = True
            elif data_transfer.recursive != item.recursive:
                data_transfer.recursive = item.recursive
                db.add(data_transfer)
                changed = True
            output_transfers.append(data_transfer)

        if changed:
            db.commit()

        return output_transfers

    def classify_output(self, key: str, sample_id: str | None) -> ClassifiedOutput | None:
        """
        Classify a workflow output into a category.
        First checks for outputs that are shared across workflows,
        then the unique outputs for the specific workflow.
        """
        shared_output = classify_shared_outputs(key)
        if shared_output is not None:
            return shared_output
        return self.classifier(key, sample_id)

    async def get_max_score(self, db: Session, run: WorkflowRun, settings: Settings | None = None):
        settings = settings or get_settings()
        keys = _get_run_output_keys(db, run)
        sample_id = get_sample_id_for_result(run)
        score_file = self.get_score_file(keys, sample_id)
        if score_file is None:
            return None
        try:
            return await self.extract_max_score(score_file, settings=settings)
        except Exception as e:
            logger.warning("Failed to extract max score from %r: %s", score_file, e, exc_info=True)
            return None

    async def get_design_count(
        self, db: Session, run: WorkflowRun, settings: Settings | None = None
    ) -> int | None:
        if self.extract_design_count is None:
            return None
        settings = settings or get_settings()
        keys = _get_run_output_keys(db, run)
        sample_id = get_sample_id_for_result(run)
        score_file = self.get_score_file(keys, sample_id)
        if score_file is None:
            return None
        try:
            return await self.extract_design_count(score_file, settings=settings)
        except Exception as e:
            logger.warning(
                "Failed to extract design count from %r: %s", score_file, e, exc_info=True
            )
            return None

    def get_usage_file(self, keys: list[str]) -> str | None:
        for key in keys:
            normalized = key.strip()
            if not normalized:
                continue
            basename = normalized.rsplit("/", 1)[-1]
            if basename == "UsageReport.csv":
                return normalized
        return None

    async def get_service_units(
        self, db: Session, run: WorkflowRun, settings: Settings | None = None
    ) -> float | None:
        settings = settings or get_settings()
        keys = _get_run_output_keys(db, run)
        usage_file = self.get_usage_file(keys)
        if usage_file is None:
            return None
        try:
            return await get_run_service_usage(usage_file, settings=settings)
        except Exception as e:
            logger.warning("Failed to get service usage from %r: %s", usage_file, e, exc_info=True)
            return None


_LOG_LEVEL_PATTERN = re.compile(r"\b(TRACE|DEBUG|INFO|WARN|WARNING|ERROR|FATAL)\b")
_LOG_TIMESTAMP_PATTERN = re.compile(
    r"^(?P<timestamp>\d{4}-\d{2}-\d{2}[T ][0-9:.+-]+Z?)\s*(?P<rest>.*)$"
)
_ANSI_ESCAPE_PATTERN = re.compile(r"\x1B\[[0-?]*[ -/]*[@-~]")
_HEADER_UNSAFE_FILENAME_CHARS = re.compile(r'[\x00-\x1f\x7f"\\]+')
_FILENAME_FALLBACK_UNSAFE_CHARS = re.compile(r"[^A-Za-z0-9._-]+")

logger = logging.getLogger(__name__)


def classify_shared_outputs(key: str) -> ClassifiedOutput | None:
    """
    Classify outputs that are shared across workflows. Currently
    only the usage report, but other common outputs can be added
    """
    normalized = key.strip()
    if not normalized or normalized.endswith("/"):
        return None

    basename = normalized.rsplit("/", 1)[-1]
    if basename == "UsageReport.csv":
        return ClassifiedOutput(category="usage", label=basename)

    return None


def _sanitize_content_disposition_filename(filename: str) -> str:
    sanitized = _HEADER_UNSAFE_FILENAME_CHARS.sub("_", filename).strip()
    return sanitized or "download"


def get_safe_zip_filename(folder: str, filename: str) -> str:
    """Return a safe filename for a ZIP archive."""
    UNSAFE_ZIP_CHARS = re.compile(r'[\x00-\x1f\x7f"\\]+')
    safe_folder = UNSAFE_ZIP_CHARS.sub("_", folder).strip()
    safe_filename = UNSAFE_ZIP_CHARS.sub("_", filename).strip()
    return f"{safe_folder}/{safe_filename}"


def _format_attachment_content_disposition(filename: str) -> str:
    return _format_content_disposition(filename, "attachment")


def _format_content_disposition(filename: str, disposition: str) -> str:
    sanitized = _sanitize_content_disposition_filename(filename)
    ascii_fallback = sanitized.encode("ascii", "ignore").decode("ascii")
    ascii_fallback = _FILENAME_FALLBACK_UNSAFE_CHARS.sub("_", ascii_fallback).strip("._")
    ascii_fallback = ascii_fallback or "download"
    encoded_filename = quote(sanitized, safe="")
    return f"{disposition}; filename=\"{ascii_fallback}\"; filename*=UTF-8''{encoded_filename}"


def resolve_submitted_form_data(run: WorkflowRun) -> dict[str, Any] | None:
    """Resolve settings for the results view from stored form data or local fallback fields.

    Preferred source is `workflow_runs.submitted_form_data`, which contains the original
    workflow form payload. When that payload is missing (for older runs), this function
    reconstructs a minimal settings dictionary from local columns (`sample_id`,
    `binder_name`, and `run_metrics.final_design_count`) and includes explicit metadata:
    `_source="fallback_local"` and `_warning="submitted_form_data_missing"`.

    Returns `None` only when neither stored form data nor fallback fields are available.
    """
    stored = getattr(run, "submitted_form_data", None)
    if isinstance(stored, dict):
        return stored

    fallback: dict[str, Any] = {}
    sample_id = getattr(run, "sample_id", None)
    binder_name = getattr(run, "binder_name", None)
    metrics = getattr(run, "metrics", None)

    if sample_id:
        fallback["id"] = sample_id
    if binder_name:
        fallback["binder_name"] = binder_name
    final_design_count = getattr(metrics, "final_design_count", None)
    if final_design_count is not None:
        fallback["number_of_final_designs"] = final_design_count

    if fallback:
        fallback["_source"] = "fallback_local"
        fallback["_warning"] = "submitted_form_data_missing"

    return fallback or None


_INLINE_FASTA_KEYS = ("fastaS3Uri", "queryFastaS3Uri", "targetFastaS3Uri")


async def resolve_fasta_form_data(
    form_data: dict[str, Any] | None,
    settings: Settings | None = None,
) -> dict[str, Any] | None:
    """Hide internal WISPS fields and replace FASTA S3 URIs with presigned download URLs.

    - Removes ``splitOutputDir`` (WISPS internal cluster path, not user-facing)
    - Replaces ``fastaS3Uri`` (bulk-prediction), ``queryFastaS3Uri``/``targetFastaS3Uri``
      (interaction-screening) and ``fastaFileUrl`` (single-prediction) with
      time-limited presigned URLs when they contain ``s3://`` URIs. The WISPS
      FASTAs open inline as plain text (so users can copy sequences straight from
      the browser); single-prediction's stays a download.
    """
    if not form_data:
        return form_data
    settings = settings or get_settings()

    result = {k: v for k, v in form_data.items() if k != "splitOutputDir"}

    for key in (*_INLINE_FASTA_KEYS, "fastaFileUrl"):
        uri = result.get(key)
        if not isinstance(uri, str) or not uri.startswith("s3://"):
            continue
        file_key = s3_uri_to_key(uri)
        if not file_key:
            continue
        filename = file_key.rsplit("/", 1)[-1] if "/" in file_key else file_key
        inline = key in _INLINE_FASTA_KEYS
        try:
            result[key] = await generate_presigned_url(
                file_key=file_key,
                expiration=3600,
                response_content_type="text/plain; charset=utf-8" if inline else None,
                response_content_disposition=_format_content_disposition(
                    filename, "inline" if inline else "attachment"
                ),
                settings=settings,
            )
        except S3ConfigurationError, S3ServiceError:
            logger.warning(
                "Failed to generate presigned URL for %r (S3 key %r)",
                key,
                file_key,
                exc_info=True,
            )

    return result


async def resolve_pdb_presigned_urls(
    form_data: dict[str, Any] | None,
    settings: Settings | None = None,
) -> dict[str, Any] | None:
    """Replace the ``starting_pdb`` S3 URI in form data with a presigned download URL.

    If the ``starting_pdb`` field contains an ``s3://`` URI, it is resolved to a
    time-limited presigned HTTPS download URL. All other fields are returned
    unchanged. S3 errors are silently suppressed so the rest of the settings
    remain visible even when presigning fails.
    """
    if not form_data:
        return form_data
    settings = settings or get_settings()

    pdb_value = form_data.get("starting_pdb")
    if not isinstance(pdb_value, str) or not pdb_value.startswith("s3://"):
        return form_data

    file_key = s3_uri_to_key(pdb_value)
    if not file_key:
        return form_data

    filename = file_key.rsplit("/", 1)[-1] if "/" in file_key else file_key
    try:
        presigned_url = await generate_presigned_url(
            file_key=file_key,
            expiration=3600,
            response_content_disposition=_format_attachment_content_disposition(filename),
            settings=settings,
        )
        return {**form_data, "starting_pdb": presigned_url}
    except S3ConfigurationError, S3ServiceError:
        logger.warning(
            "Failed to generate presigned starting_pdb URL for S3 key %r; "
            "returning original form data",
            file_key,
            exc_info=True,
        )
        return form_data


async def resolve_run_form_data(
    run: WorkflowRun, settings: Settings | None = None
) -> dict[str, Any] | None:
    """Return the fully-resolved settings dict for a workflow run's result view.

    Steps:
    1. Extract stored form data (or reconstruct a fallback from local columns).
    2. Replace the ``starting_pdb`` S3 URI with a presigned download URL.
    3. Replace FASTA S3 URIs with presigned download URLs and strip internal fields.
    """
    settings = settings or get_settings()
    form_data = resolve_submitted_form_data(run)
    form_data = await resolve_pdb_presigned_urls(form_data, settings=settings)
    form_data = await resolve_fasta_form_data(form_data, settings=settings)
    return form_data


def format_log_entries(entries: list[str] | None) -> list[ResultLogEntry]:
    """Normalize raw Seqera log lines for frontend display."""
    formatted: list[ResultLogEntry] = []
    for index, raw_entry in enumerate(entries or []):
        raw = str(raw_entry)
        line = _ANSI_ESCAPE_PATTERN.sub("", raw).strip()
        timestamp: str | None = None
        message = line

        timestamp_match = _LOG_TIMESTAMP_PATTERN.match(line)
        if timestamp_match:
            timestamp = timestamp_match.group("timestamp")
            message = timestamp_match.group("rest").strip() or line

        level = "INFO"
        level_match = _LOG_LEVEL_PATTERN.search(message)
        if level_match:
            matched_level = level_match.group(1)
            level = "WARN" if matched_level == "WARNING" else matched_level

        formatted.append(
            ResultLogEntry(
                index=index,
                raw=raw,
                message=message or raw,
                level=level,
                timestamp=timestamp,
            )
        )
    return formatted


def run_has_missing_required_categories(db: Session, run: WorkflowRun) -> bool:
    """Whether this run's currently recorded RunOutputs miss a required category."""
    try:
        spec = get_output_spec(run)
    except ValueError:
        return False
    outputs = collect_classified_outputs(db, run, spec)
    return bool(missing_required_categories(outputs, spec))


def reset_completed_output_transfers(db: Session, run: WorkflowRun) -> int:
    """Reset this run's completed Globus output transfers to pending.

    Used when a required category is still missing after a resync - a
    "completed" transfer only proves it copied successfully at the time,
    not that the file is still there now. Returns the number reset.
    """
    completed_transfers = db.scalars(
        select(DataTransfer).where(
            DataTransfer.workflow_run_id == run.id,
            DataTransfer.provider == "globus",
            DataTransfer.direction == "output",
            DataTransfer.status == "completed",
        )
    ).all()
    for transfer in completed_transfers:
        transfer.reset_to_pending(session=db, commit=False)
    if completed_transfers:
        db.commit()
    return len(completed_transfers)


def _non_root_output_prefixes(run: WorkflowRun, prefixes: list[str]) -> list[str]:
    """Return run-scoped output prefixes, excluding the broad run root prefix."""
    if not run.id:
        return []

    root_prefix = f"{run.id}/"
    result: list[str] = []
    for prefix in prefixes:
        normalized = prefix.strip().lstrip("/")
        if not normalized or normalized == root_prefix:
            continue
        if normalized.startswith(root_prefix) and normalized not in result:
            result.append(normalized)
    return result


def _build_output_transfer_items(
    run: WorkflowRun,
    *,
    workflow_name: str,
    prefixes: list[str],
    settings: Settings,
) -> list[OutputTransferItem]:
    """Map S3 output prefixes to their corresponding Gadi output directories."""
    if not run.id:
        return []

    run_prefix = f"{run.id}/"
    movement = DataMovement.for_run(run, settings)
    if movement.mode == DataTransferMode.NATIVE:
        return []
    source_root = movement.output_location(run.id, workflow_name)
    items: list[OutputTransferItem] = []
    seen: set[tuple[str, str]] = set()

    for prefix in prefixes:
        normalized = prefix.strip().lstrip("/")
        if not normalized or not normalized.startswith(run_prefix):
            continue

        relative_path = normalized.removeprefix(run_prefix)
        source_location = f"{source_root}/{relative_path}" if relative_path else f"{source_root}/"
        destination_location = _build_s3_uri(normalized, settings=settings)
        key = (source_location, destination_location)
        if key in seen:
            continue
        seen.add(key)
        items.append(
            OutputTransferItem(
                source_location=source_location,
                destination_location=destination_location,
                recursive=normalized.endswith("/"),
            )
        )

    return items


def get_sample_id_for_result(run: WorkflowRun) -> str | None:
    """Return the best available result identifier for artifact path discovery.

    The lookup order is:
    1. `run.sample_id`
    2. `run.submitted_form_data["sample_id"]`
    3. `run.submitted_form_data["id"]`
    4. `run.submitted_form_data["samplesheetId"]`
    5. `run.binder_name`
    6. `run.form_id`

    The first non-empty value is stripped and returned as a string. Returns `None`
    when all candidate fields are missing or blank.
    """
    sample_id = getattr(run, "sample_id", None)
    value = str(sample_id).strip() if sample_id is not None else ""
    if value:
        return value

    form_data = getattr(run, "submitted_form_data", None)
    if isinstance(form_data, dict):
        for key in ("sample_id", "id", "samplesheetId"):
            raw_form_id = form_data.get(key)
            form_id = str(raw_form_id).strip() if raw_form_id is not None else ""
            if form_id:
                return form_id

    sample_id = getattr(run, "binder_name", None) or getattr(run, "form_id", None)
    value = str(sample_id).strip() if sample_id is not None else ""
    return value or None


def _get_run_output_keys(db: Session, run: WorkflowRun) -> list[str]:
    rows = db.execute(
        select(S3Object.object_key, S3Object.uri)
        .join(RunOutput, RunOutput.s3_object_id == S3Object.object_key)
        .where(RunOutput.run_id == run.id)
    ).all()
    keys: list[str] = []
    for object_key, uri in rows:
        for raw_key in (object_key, s3_uri_to_key(uri)):
            if not isinstance(raw_key, str):
                continue
            key = raw_key.strip()
            if key and key not in keys:
                keys.append(key)
    return keys


def get_workflow_name(run: WorkflowRun) -> WorkflowName | None:
    if run.workflow is None:
        return None

    workflow_name: str = run.workflow.name
    assert workflow_name in get_args(
        WorkflowName
    ), f"Workflow name {workflow_name!r} not recognized: expected one of {get_args(WorkflowName)}"
    return cast(WorkflowName, workflow_name)


def get_tool_name(run: WorkflowRun) -> WorkflowTool | None:
    """
    Get the tool name for a workflow run.

    Prefer the
    """
    if run.tool is not None:
        tool = str(run.tool).strip().lower()
        if tool:
            return cast(WorkflowTool, tool)

    # Fall back to submitted form data if not available in run.tool
    form_data = getattr(run, "submitted_form_data", None)
    if isinstance(form_data, dict):
        for key in ("tool", "mode"):
            raw = form_data.get(key)
            if raw and str(raw).strip():
                return cast(WorkflowTool, str(raw).strip().lower())

    return None


def get_output_spec(run: WorkflowRun) -> WorkflowResultsSpec:
    workflow_name = get_workflow_name(run)
    if workflow_name is None:
        raise ValueError(f"Workflow name not found for run {run.id}")
    tool_name = get_tool_name(run)
    if tool_name is None:
        raise ValueError(f"Tool name not found for run {run.id}")

    spec = WORKFLOW_OUTPUT_SPECS.get(workflow_name, {}).get(tool_name)
    if spec is not None:
        return spec
    raise ValueError(
        f"Couldn't find a matching output spec: workflow={workflow_name!r}, tool={tool_name!r}"
    )


def get_proteinfold_score_file(keys: list[str], sample_id: str | None) -> str | None:
    sample_id_pattern = re.escape(sample_id) if sample_id else "single-prediction"
    score_pattern = rf"/{sample_id_pattern}/.*{sample_id_pattern}_ptm\.(tsv|csv)"
    for key in keys:
        if re.search(score_pattern, key):
            return key
    return None


async def extract_proteinfold_max_score(
    score_file: str, settings: Settings | None = None
) -> float | None:
    settings = settings or get_settings()
    content = await read_s3_file(score_file, settings=settings)
    tsv = csv.reader(StringIO(content), delimiter="\t")
    # Max score should be the row with the lowest index
    max_row = min((row for row in tsv), key=lambda row: int(row[0]))
    return float(max_row[1])


def classify_proteinfold_output_key(
    key: str,
    *,
    pdb_pattern: str,
    stats_pattern: str,
    alignment_pattern: str | None = None,
) -> ClassifiedOutput | None:
    report_pattern = r"/reports/[^/]+_report\.html"
    normalized = key.strip()
    if not normalized or normalized.endswith("/"):
        return None
    filename = normalized.rsplit("/", 1)[-1]

    # plddt.tsv is no longer surfaced to the portal; plddt is already
    # captured in the per-model report/structure outputs.
    if filename.lower().endswith("_plddt.tsv"):
        return None

    if re.search(report_pattern, normalized):
        return ClassifiedOutput(category="report", label=filename)
    if re.search(pdb_pattern, normalized):
        return ClassifiedOutput(category="pdb", label=filename)
    if re.search(stats_pattern, normalized):
        return ClassifiedOutput(category="stats_csv", label=filename)
    if alignment_pattern is not None and re.search(alignment_pattern, normalized):
        return ClassifiedOutput(category="alignment", label=filename)
    return None


def classify_boltz_proteinfold_output(
    key: str, sample_id: str | None = None
) -> ClassifiedOutput | None:
    sample_id_pattern = re.escape(sample_id) if sample_id else "single_prediction"
    return classify_proteinfold_output_key(
        key,
        pdb_pattern=rf"/boltz/top_ranked_structures/{sample_id_pattern}\.(?:cif|pdb)",
        # Find across all subfolders
        stats_pattern=rf"/boltz/{sample_id_pattern}/.+\.tsv",
        alignment_pattern=rf"/mmseqs/(results/)?{sample_id_pattern}\.a3m",
    )


def classify_alphafold2_proteinfold_output(
    key: str, sample_id: str | None = None
) -> ClassifiedOutput | None:
    sample_id_pattern = re.escape(sample_id) if sample_id else "single_prediction"
    return classify_proteinfold_output_key(
        key,
        pdb_pattern=rf"/alphafold2/split_msa_prediction/top_ranked_structures/{sample_id_pattern}\.pdb",
        stats_pattern=rf"/alphafold2/split_msa_prediction/{sample_id_pattern}/.+\.tsv",
    )


def classify_colabfold_proteinfold_output(
    key: str, sample_id: str | None = None
) -> ClassifiedOutput | None:
    sample_id_pattern = re.escape(sample_id) if sample_id else "single_prediction"
    return classify_proteinfold_output_key(
        key,
        pdb_pattern=rf"/colabfold/top_ranked_structures/{sample_id_pattern}\.pdb",
        stats_pattern=rf"/colabfold/{sample_id_pattern}/.+\.tsv",
        alignment_pattern=rf"/mmseqs/{sample_id_pattern}\.a3m",
    )


def build_boltz_proteinfold_output_listing_prefixes(run: WorkflowRun) -> list[str]:
    run_uuid = str(getattr(run, "id", "") or "").strip()
    if not run_uuid:
        return []

    sample_id = get_sample_id_for_result(run)

    prefixes = [
        f"{run_uuid}/",
        f"{run_uuid}/reports/",
        f"{run_uuid}/boltz/top_ranked_structures/",
        f"{run_uuid}/mmseqs/",
    ]

    if sample_id:
        prefixes.append(f"{run_uuid}/boltz/{sample_id}/")
    else:
        prefixes.append(f"{run_uuid}/boltz/")

    return prefixes


def build_alphafold2_proteinfold_output_listing_prefixes(run: WorkflowRun) -> list[str]:
    run_uuid = str(getattr(run, "id", "") or "").strip()
    if not run_uuid:
        return []

    sample_id = get_sample_id_for_result(run)

    prefixes = [
        f"{run_uuid}/",
        f"{run_uuid}/reports/",
        f"{run_uuid}/alphafold2/split_msa_prediction/top_ranked_structures/",
    ]

    if sample_id:
        prefixes.append(f"{run_uuid}/alphafold2/split_msa_prediction/{sample_id}/")
    else:
        prefixes.append(f"{run_uuid}/alphafold2/split_msa_prediction/")

    return prefixes


def classify_wisps_output_key(
    key: str, sample_id: str | None, tool: str
) -> ClassifiedOutput | None:
    """Classify one WISPS output key.

    ``tool`` restricts the structure/PAE match to that tool's own prediction
    folder, so a stale file under the other tool's folder is never picked up.
    """
    normalized = key.strip()
    if not normalized or normalized.endswith("/"):
        return None
    basename = normalized.rsplit("/", 1)[-1]
    lowered = normalized.lower()
    normalized_tool = tool.strip().lower()

    if "/multiqc/" in lowered and basename.lower() == "multiqc_report.html":
        return ClassifiedOutput(category="report", label=basename)
    if "/collect/" in lowered and basename.lower().endswith("_confidence_scores_full.csv"):
        return ClassifiedOutput(category="stats_csv", label=basename)
    if "/ipsae/" in lowered and basename.lower() == "ipsae_scores.csv":
        return ClassifiedOutput(category="stats_csv", label=basename)

    if normalized_tool == "boltz":
        if "/boltz_predictions/cif/" in lowered and basename.lower().endswith(".cif"):
            return ClassifiedOutput(category="pdb", label=basename)
        if "/boltz_predictions/pae/" in lowered and basename.lower().endswith(".npz"):
            return ClassifiedOutput(category="pae", label=basename)
    if normalized_tool == "colabfold":
        if "/colabfold_predictions/pdb/" in lowered and basename.lower().endswith(".pdb"):
            return ClassifiedOutput(category="pdb", label=basename)
        if "/colabfold_predictions/pae/" in lowered and basename.lower().endswith(".npz"):
            return ClassifiedOutput(category="pae", label=basename)
        if "/colabfold_predictions/confidence/" in lowered and basename.lower().endswith(".json"):
            label = basename if "confidence" in basename.lower() else f"confidence_{basename}"
            return ClassifiedOutput(category="pae", label=label)
    return None


def make_wisps_classifier(tool: WorkflowTool) -> OutputClassifier:
    """Bind a WISPS classifier to one tool's own prediction folder."""

    def _classify(key: str, sample_id: str | None) -> ClassifiedOutput | None:
        return classify_wisps_output_key(key, sample_id, tool=tool)

    return _classify


def get_wisps_prediction_pae_keys(run: WorkflowRun, key: str) -> tuple[str, ...]:
    """Return exact PAE candidates for a run-scoped WISPS structure."""
    tool = get_tool_name(run)
    prefix = f"{run.id}/{tool}_predictions"
    if tool == "boltz":
        match = re.fullmatch(rf"{re.escape(prefix)}/cif/(.+_model_\d+)\.cif", key)
        if match:
            return (f"{prefix}/pae/pae_{match[1]}.npz", f"{prefix}/pae/{match[1]}.npz")
    if tool == "colabfold":
        match = re.fullmatch(rf"{re.escape(prefix)}/pdb/(.+)_unrelaxed_rank_(\d+)(.*)\.pdb", key)
        if match:
            return (f"{prefix}/confidence/{match[1]}_scores_rank_{match[2]}{match[3]}.json",)
    return ()


def get_wisps_score_file(keys: list[str], sample_id: str | None) -> str | None:
    for key in keys:
        normalized = key.strip().lower()
        basename = normalized.rsplit("/", 1)[-1]
        if "/collect/" in normalized and basename.endswith("_confidence_scores_full.csv"):
            return key.strip()
    return None


async def extract_wisps_max_score(
    score_file: str, settings: Settings | None = None
) -> float | None:
    settings = settings or get_settings()
    content = await read_s3_file(score_file, settings=settings)
    csv_reader = csv.DictReader(StringIO(content))
    values: list[float] = []
    for row in csv_reader:
        value = row.get("iptm")
        if value and value.strip():
            try:
                values.append(float(value))
            except ValueError:
                pass
    return max(values) if values else None


async def extract_bulk_prediction_max_score(
    score_file: str, settings: Settings | None = None
) -> float | None:
    settings = settings or get_settings()
    content = await read_s3_file(score_file, settings=settings)
    csv_reader = csv.DictReader(StringIO(content))
    values: list[float] = []
    for row in csv_reader:
        ## get max_score from ptm column
        value = row.get("ptm")
        if value and value.strip():
            try:
                values.append(float(value))
            except ValueError:
                pass
    return max(values) if values else None


def build_wisps_output_listing_prefixes(run: WorkflowRun) -> list[str]:
    run_uuid = str(getattr(run, "id", "") or "").strip()
    if not run_uuid:
        return []

    prefixes = [
        f"{run_uuid}/",
        f"{run_uuid}/multiqc/",
        f"{run_uuid}/collect/",
        f"{run_uuid}/ipsae/",
    ]

    # Only list the run's own tool's folder; unknown tool lists both.
    tool = (get_tool_name(run) or "").strip().lower()
    if tool in ("", "boltz"):
        prefixes.append(f"{run_uuid}/boltz_predictions/cif/")
        prefixes.append(f"{run_uuid}/boltz_predictions/pae/")
    if tool in ("", "colabfold"):
        prefixes.append(f"{run_uuid}/colabfold_predictions/pdb/")
        prefixes.append(f"{run_uuid}/colabfold_predictions/pae/")
        prefixes.append(f"{run_uuid}/colabfold_predictions/confidence/")

    return prefixes


def build_colabfold_proteinfold_output_listing_prefixes(run: WorkflowRun) -> list[str]:
    run_uuid = str(getattr(run, "id", "") or "").strip()
    if not run_uuid:
        return []

    sample_id = get_sample_id_for_result(run)

    prefixes = [
        f"{run_uuid}/",
        f"{run_uuid}/reports/",
        f"{run_uuid}/colabfold/top_ranked_structures/",
        f"{run_uuid}/mmseqs/",
    ]

    if sample_id:
        prefixes.append(f"{run_uuid}/colabfold/{sample_id}/")
    else:
        prefixes.append(f"{run_uuid}/colabfold/")

    return prefixes


def classify_rfdiffusion_output_key(
    key: str, sample_id: str | None = None
) -> ClassifiedOutput | None:
    normalized = key.strip()
    if not normalized or normalized.endswith("/"):
        return None
    basename = normalized.rsplit("/", 1)[-1]
    lowered = normalized.lower()
    if "/results/" not in lowered:
        return None
    if basename == "ranked_designs.csv":
        return ClassifiedOutput(category="stats_csv", label=basename)
    if basename == "ranked_designs.tar.gz":
        return ClassifiedOutput(category="pdb", label=basename)
    if "/ranked_designs/" in lowered and basename.lower().endswith(".pdb"):
        return ClassifiedOutput(category="pdb", label=basename)
    return None


def get_rfdiffusion_score_file(keys: list[str], sample_id: str | None) -> str | None:
    for key in keys:
        normalized = key.strip()
        if not normalized:
            continue
        basename = normalized.rsplit("/", 1)[-1]
        if basename == "ranked_designs.csv":
            return normalized
    return None


async def extract_rfdiffusion_max_score(
    score_file: str, settings: Settings | None = None
) -> float | None:
    settings = settings or get_settings()
    content = await read_s3_file(score_file, settings=settings)
    csv_reader = csv.DictReader(StringIO(content))
    row = next(csv_reader, None)
    if row is None:
        return None
    value = row.get("af2_iptm")
    if value and value.strip():
        return float(value)
    return None


async def extract_rfdiffusion_design_count(
    score_file: str, settings: Settings | None = None
) -> int | None:
    """Rows in ranked_designs.csv are exactly the designs that passed
    ProteinDJ's own filters - the dashboard's design count should be this,
    not the number of trajectories requested at launch."""
    settings = settings or get_settings()
    content = await read_s3_file(score_file, settings=settings)
    csv_reader = csv.DictReader(StringIO(content))
    return sum(1 for _ in csv_reader)


def build_rfdiffusion_output_listing_prefixes(run: WorkflowRun) -> list[str]:
    run_uuid = str(getattr(run, "id", "") or "").strip()
    if not run_uuid:
        return []
    return [f"{run_uuid}/", f"{run_uuid}/results/"]


def _make_wisps_spec(tool: WorkflowTool) -> WorkflowResultsSpec:
    return WorkflowResultsSpec(
        kind="interaction-screening",
        tool=tool,
        required_categories={"report", "stats_csv"},
        get_prefixes=build_wisps_output_listing_prefixes,
        get_score_file=get_wisps_score_file,
        extract_max_score=extract_wisps_max_score,
        classifier=make_wisps_classifier(tool),
        hidden_download_categories=frozenset({"pdb", "pae"}),
        get_prediction_pae_keys=get_wisps_prediction_pae_keys,
    )


def _make_bulk_prediction_spec(tool: WorkflowTool) -> WorkflowResultsSpec:
    return WorkflowResultsSpec(
        kind="bulk-prediction",
        tool=tool,
        required_categories={"report", "stats_csv"},
        get_prefixes=build_wisps_output_listing_prefixes,
        get_score_file=get_wisps_score_file,
        hidden_download_categories=frozenset({"pdb", "pae"}),
        extract_max_score=extract_bulk_prediction_max_score,
        classifier=make_wisps_classifier(tool),
        get_prediction_pae_keys=get_wisps_prediction_pae_keys,
    )


WORKFLOW_OUTPUT_SPECS: dict[WorkflowName, dict[WorkflowTool, WorkflowResultsSpec]] = {
    "de-novo-design": {
        # BindCraft and RFdiffusion are both just fold-design front ends for the
        # same downstream ProteinDJ pipeline (sequence design, structure
        # prediction, ranking), so they publish identical results/ outputs and
        # share every output-collection function here.
        "bindcraft": WorkflowResultsSpec(
            kind="de-novo-design",
            tool="bindcraft",
            required_categories={"stats_csv", "pdb"},
            get_prefixes=build_rfdiffusion_output_listing_prefixes,
            get_score_file=get_rfdiffusion_score_file,
            extract_max_score=extract_rfdiffusion_max_score,
            extract_design_count=extract_rfdiffusion_design_count,
            classifier=classify_rfdiffusion_output_key,
            hidden_download_categories=frozenset({"pdb"}),
        ),
        "rfdiffusion": WorkflowResultsSpec(
            kind="de-novo-design",
            tool="rfdiffusion",
            required_categories={"stats_csv", "pdb"},
            get_prefixes=build_rfdiffusion_output_listing_prefixes,
            get_score_file=get_rfdiffusion_score_file,
            extract_max_score=extract_rfdiffusion_max_score,
            extract_design_count=extract_rfdiffusion_design_count,
            classifier=classify_rfdiffusion_output_key,
            hidden_download_categories=frozenset({"pdb"}),
        ),
    },
    "single-prediction": {
        "boltz": WorkflowResultsSpec(
            kind="single-prediction",
            tool="boltz",
            required_categories={"report", "pdb", "stats_csv", "alignment"},
            get_prefixes=build_boltz_proteinfold_output_listing_prefixes,
            get_score_file=get_proteinfold_score_file,
            extract_max_score=extract_proteinfold_max_score,
            classifier=classify_boltz_proteinfold_output,
        ),
        "alphafold2": WorkflowResultsSpec(
            kind="single-prediction",
            tool="alphafold2",
            required_categories={"report", "pdb", "stats_csv"},
            get_prefixes=build_alphafold2_proteinfold_output_listing_prefixes,
            get_score_file=get_proteinfold_score_file,
            extract_max_score=extract_proteinfold_max_score,
            classifier=classify_alphafold2_proteinfold_output,
        ),
        "colabfold": WorkflowResultsSpec(
            kind="single-prediction",
            tool="colabfold",
            required_categories={"report", "pdb", "stats_csv", "alignment"},
            get_prefixes=build_colabfold_proteinfold_output_listing_prefixes,
            get_score_file=get_proteinfold_score_file,
            extract_max_score=extract_proteinfold_max_score,
            classifier=classify_colabfold_proteinfold_output,
        ),
    },
    "interaction-screening": {
        "boltz": _make_wisps_spec("boltz"),
        "colabfold": _make_wisps_spec("colabfold"),
    },
    "bulk-prediction": {
        "boltz": _make_bulk_prediction_spec("boltz"),
        "colabfold": _make_bulk_prediction_spec("colabfold"),
    },
}


def missing_required_categories(
    outputs: dict[str, ClassifiedOutput],
    spec: WorkflowResultsSpec,
) -> set[OutputCategory]:
    found = {output.category for output in outputs.values()}
    return set(spec.required_categories) - found


_PAE_TSV_RANK_PATTERN = re.compile(r"^(?P<prefix>.*)_(?P<rank>\d+)_pae\.tsv$", re.IGNORECASE)


def _drop_non_lowest_rank_pae(outputs: dict[str, ClassifiedOutput]) -> dict[str, ClassifiedOutput]:
    """Keep only the lowest-ranked ``*_pae.tsv`` per sample directory.

    Proteinfold tools publish one PAE file per predicted model rank, but the
    portal only needs the top-ranked model's PAE. Different tools number
    their lowest rank 0 or 1, so pick the minimum found rather than a fixed
    number.
    """
    lowest_rank_by_group: dict[str, tuple[int, str]] = {}
    pae_keys: set[str] = set()
    for key, output in outputs.items():
        if output.category != "stats_csv":
            continue
        match = _PAE_TSV_RANK_PATTERN.match(output.label)
        if not match:
            continue
        pae_keys.add(key)
        directory = key.rsplit("/", 1)[0] if "/" in key else ""
        group = f"{directory}::{match.group('prefix')}"
        rank = int(match.group("rank"))
        current = lowest_rank_by_group.get(group)
        if current is None or rank < current[0]:
            lowest_rank_by_group[group] = (rank, key)

    keep_keys = {key for _, key in lowest_rank_by_group.values()}
    drop_keys = pae_keys - keep_keys
    if not drop_keys:
        return outputs
    return {key: output for key, output in outputs.items() if key not in drop_keys}


def collect_classified_outputs(
    db: Session,
    run: WorkflowRun,
    spec: WorkflowResultsSpec,
) -> dict[str, ClassifiedOutput]:
    outputs = {}
    sample_id = get_sample_id_for_result(run)
    for key in _get_run_output_keys(db, run):
        classified = spec.classify_output(key, sample_id)
        if classified:
            outputs[key] = classified
    return _drop_non_lowest_rank_pae(outputs)


def _filter_outputs_by_category(
    outputs: dict[str, ClassifiedOutput],
    category: OutputCategory,
) -> dict[str, ClassifiedOutput]:
    return {key: output for key, output in outputs.items() if output.category == category}


def _build_s3_uri(key: str, settings: Settings | None = None) -> str:
    settings = settings or get_settings()
    bucket_name = settings.aws.s3_bucket
    if bucket_name:
        return f"s3://{bucket_name}/{key}"
    return key


def _sync_run_output_records(
    db: Session, run: WorkflowRun, keys: list[str], settings: Settings | None = None
) -> None:
    existing_keys = set(_get_run_output_keys(db, run))
    changed = False

    # Every workflow config publishes its results under this same run-scoped
    # prefix, whether the pipeline calls the param "outdir" (proteinfold,
    # wisps) or "out_dir" (proteindj) - the value is identical.
    run_outdir = _build_s3_uri(str(run.id), settings=settings)

    # Most specific first, so a file under a nested folder links to that
    # folder's transfer rather than a broader one.
    globus_transfers = sorted(
        db.scalars(
            select(DataTransfer).where(
                DataTransfer.workflow_run_id == run.id,
                DataTransfer.provider == "globus",
                DataTransfer.direction == "output",
            )
        ).all(),
        key=lambda transfer: len(transfer.destination_location),
        reverse=True,
    )

    for key in keys:
        normalized = key.strip()
        if not normalized or normalized in existing_keys:
            continue

        s3_object = db.get(S3Object, normalized)
        if s3_object is None:
            s3_object = S3Object(
                object_key=normalized,
                uri=_build_s3_uri(normalized, settings=settings),
            )
            db.add(s3_object)

        output_transfer = next(
            (transfer for transfer in globus_transfers if transfer.covers(s3_object.uri)), None
        )
        if output_transfer is None and not uses_native_data(run):
            output_transfer = DataTransfer(
                workflow_run_id=run.id,
                direction="output",
                provider="s3",
                source_location=run_outdir,
                destination_location=s3_object.uri,
                recursive=False,
                # Bookkeeping link, not a real job - the key was just found in
                # S3 and no Globus output transfer delivered it.
                status="completed",
            )
            db.add(output_transfer)
        db.add(RunOutput(run_id=run.id, s3_object_id=normalized, data_transfer=output_transfer))
        existing_keys.add(normalized)
        changed = True

    if changed:
        db.commit()


async def list_workflow_outputs_from_s3(
    run: WorkflowRun,
    spec: WorkflowResultsSpec,
    *,
    suppress_s3_errors: bool = True,
    settings: Settings | None = None,
) -> dict[str, ClassifiedOutput]:
    """Discover workflow result artifacts in S3"""
    settings = settings or get_settings()
    outputs: dict[str, ClassifiedOutput] = {}
    sample_id = get_sample_id_for_result(run)

    for prefix in spec.get_prefixes(run):
        try:
            files = await list_s3_files(prefix=prefix, settings=settings)
        except (S3ConfigurationError, S3ServiceError) as exc:
            if suppress_s3_errors:
                logger.warning(
                    "Failed to list workflow outputs from S3",
                    extra={
                        "runId": str(run.id),
                        "seqeraRunId": run.seqera_run_id,
                        "workflowKind": spec.kind,
                        "workflowTool": spec.tool,
                        "prefix": prefix,
                        "error": str(exc),
                    },
                )
                continue
            raise

        for item in files:
            key = str(item.get("key", "")).strip()
            if not key or key in outputs:
                continue

            classified = spec.classify_output(key, sample_id)
            if classified is not None:
                outputs[key] = classified

    return _drop_non_lowest_rank_pae(outputs)


async def sync_workflow_outputs(
    db: Session,
    run: WorkflowRun,
    spec: WorkflowResultsSpec,
    *,
    suppress_s3_errors: bool = True,
    settings: Settings | None = None,
) -> list[str]:
    settings = settings or get_settings()
    outputs = await list_workflow_outputs_from_s3(
        run,
        spec,
        suppress_s3_errors=suppress_s3_errors,
        settings=settings,
    )

    keys = list(outputs)
    if keys:
        _sync_run_output_records(db, run, keys, settings=settings)

    return keys


_CATEGORY_ORDER: dict[str, int] = {
    "report": 0,
    "stats_csv": 1,
    "pdb": 2,
    "alignment": 3,
    "pae": 4,
}


def _get_output_sort_key(item: tuple[str, ClassifiedOutput]):
    """Sort output items by category, label, and key"""
    key, output = item
    return (_CATEGORY_ORDER.get(output.category, 99), output.label.lower(), key)


async def _collect_outputs_with_fallback(
    db: Session,
    run: WorkflowRun,
    spec: WorkflowResultsSpec,
    *,
    is_complete: Callable[[dict[str, ClassifiedOutput]], bool],
    settings: Settings | None = None,
) -> dict[str, ClassifiedOutput]:
    """Collect classified outputs, falling back to an S3 listing that persists
    whatever it finds as RunOutput/DataTransfer rows.
    """
    settings = settings or get_settings()
    outputs = collect_classified_outputs(db, run, spec)
    if is_complete(outputs):
        return outputs

    await sync_workflow_outputs(db, run, spec, settings=settings)
    outputs = collect_classified_outputs(db, run, spec)
    if is_complete(outputs):
        return outputs

    # Raise S3 errors if we're still not complete
    await sync_workflow_outputs(db, run, spec, suppress_s3_errors=False, settings=settings)
    return collect_classified_outputs(db, run, spec)


@dataclass(frozen=True)
class ResultOutputDownloads:
    """A run's downloads, plus which categories among them are hidden."""

    downloads: list[ResultDownloadItem]
    # Present, hidden categories - lets a UI offer them as one zip download
    # instead of individual files, without per-workflow/tool knowledge.
    zip_categories: list[OutputCategory]


async def get_result_output_downloads(
    db: Session, run: WorkflowRun, settings: Settings | None = None
) -> ResultOutputDownloads:
    """Return pre-signed non-snapshot links for every result artifact.

    Hidden-category outputs stay in `downloads` (a caller reading files
    directly, e.g. a structure viewer, still needs them) but are also flagged
    in `zip_categories`, for a plain listing UI to bundle as one zip.
    """
    settings = settings or get_settings()
    results_spec = get_output_spec(run)
    outputs = await _collect_outputs_with_fallback(
        db,
        run,
        results_spec,
        is_complete=lambda outputs: not missing_required_categories(outputs, results_spec),
        settings=settings,
    )

    downloads: list[ResultDownloadItem] = []
    zip_categories_present: set[OutputCategory] = set()

    # Sort and filter outputs
    for key, output in sorted(outputs.items(), key=_get_output_sort_key):
        if output.category in ("snapshot", "usage"):
            continue
        if output.category in results_spec.hidden_download_categories:
            zip_categories_present.add(output.category)
        downloads.append(
            ResultDownloadItem(
                label=output.label,
                key=key,
                url=await generate_presigned_url(key, settings=settings),
                category=output.category,
            )
        )

    zip_categories = sorted(
        zip_categories_present, key=lambda category: _CATEGORY_ORDER.get(category, 99)
    )
    return ResultOutputDownloads(downloads=downloads, zip_categories=zip_categories)


async def write_all_results_to_zip(
    zip_file: IO[bytes], db: Session, run: WorkflowRun, settings: Settings | None = None
) -> int:
    """Write downloadable results to a disk-backed ZIP and return the entry count."""
    settings = settings or get_settings()
    results_spec = get_output_spec(run)
    outputs = collect_classified_outputs(db, run, results_spec)
    # Exclude snapshots
    downloads = [
        (key, output)
        for key, output in outputs.items()
        if output.category not in ("snapshot", "usage")
    ]

    used_filenames: set[str] = set()
    with ZipFile(zip_file, "w", compression=ZIP_DEFLATED) as zip_obj:
        for key, output in downloads:
            output_name = get_safe_zip_filename(output.category, output.label)
            # Simple protection against duplicate filenames
            if output_name in used_filenames:
                output_name = get_safe_zip_filename(
                    output.category, f"{len(used_filenames)}_{output.label}"
                )
            with closing(await run_in_threadpool(stream_s3_bytes, key, settings=settings)) as body:
                with zip_obj.open(output_name, "w", force_zip64=True) as entry:
                    try:
                        await run_in_threadpool(
                            copyfileobj,
                            body,
                            entry,
                            length=1024 * 1024,
                        )
                    except BotoCoreError as exc:
                        raise S3ServiceError(f"Failed to read file from S3: {exc}") from exc

            used_filenames.add(output_name)

    return len(downloads)


async def upload_result_archive(db: Session, run: WorkflowRun, settings: Settings) -> str | None:
    """Upload the run's ZIP and return its S3 key, or None for an empty archive."""
    with TemporaryFile(mode="w+b") as archive:
        if not await write_all_results_to_zip(archive, db, run, settings=settings):
            return None
        archive.seek(0)
        upload = await upload_file_to_s3(
            archive,
            filename=f"{uuid4()}.zip",
            content_type="application/zip",
            folder=f"{run.id}/downloads",
            settings=settings,
        )
    return upload.file_key


async def get_category_downloads_zipped(
    db: Session,
    run: WorkflowRun,
    category: OutputCategory,
    settings: Settings | None = None,
) -> BytesIO | None:
    """Zip a run's outputs in one category. Returns `None` if there are none."""
    settings = settings or get_settings()
    results_spec = get_output_spec(run)
    outputs = await _collect_outputs_with_fallback(
        db,
        run,
        results_spec,
        is_complete=lambda outputs: bool(_filter_outputs_by_category(outputs, category)),
        settings=settings,
    )
    category_outputs = _filter_outputs_by_category(outputs, category)
    if not category_outputs:
        return None

    used_filenames: set[str] = set()
    zip_file = BytesIO()
    with ZipFile(zip_file, "w") as zip_obj:
        for key, output in sorted(category_outputs.items(), key=_get_output_sort_key):
            content = await read_s3_bytes(key, settings=settings)
            output_name = get_safe_zip_filename(output.category, output.label)
            # Simple protection against duplicate filenames
            if output_name in used_filenames:
                output_name = get_safe_zip_filename(
                    output.category, f"{len(used_filenames)}_{output.label}"
                )
            zip_obj.writestr(output_name, content)
            used_filenames.add(output_name)
    zip_file.seek(0)
    return zip_file


async def get_prediction_downloads_zipped(
    db: Session, run: WorkflowRun, key: str, settings: Settings | None = None
) -> BytesIO:
    """Zip one structure with its exact model's PAE artifact."""
    try:
        results_spec = get_output_spec(run)
    except ValueError as exc:
        raise KeyError(key) from exc
    pae_keys = (
        results_spec.get_prediction_pae_keys(run, key)
        if results_spec.get_prediction_pae_keys is not None
        else ()
    )
    if not pae_keys:
        raise KeyError(key)

    settings = settings or get_settings()
    outputs = await _collect_outputs_with_fallback(
        db,
        run,
        results_spec,
        is_complete=lambda outputs: key in outputs
        and any(candidate in outputs for candidate in pae_keys),
        settings=settings,
    )
    if key not in outputs or outputs[key].category != "pdb":
        raise KeyError(key)
    pae_key = next((candidate for candidate in pae_keys if candidate in outputs), None)
    if pae_key is None or outputs[pae_key].category != "pae":
        raise FileNotFoundError("No matching PAE file found for this prediction")

    zip_file = BytesIO()
    with ZipFile(zip_file, "w") as zip_obj:
        for output_key in (key, pae_key):
            output = outputs[output_key]
            content = await read_s3_bytes(output_key, settings=settings)
            zip_obj.writestr(get_safe_zip_filename(output.category, output.label), content)
    zip_file.seek(0)
    return zip_file


async def read_result_output_file(
    db: Session, run: WorkflowRun, key: str, settings: Settings | None = None
) -> tuple[bytes, str]:
    """
    Read one result file and return (content, label).

    Only reads keys this run produced, so callers cannot reach other objects in
    the bucket.

    Raises:
        KeyError: If the key is not one of this run's outputs.
    """
    settings = settings or get_settings()
    results_spec = get_output_spec(run)
    outputs = await _collect_outputs_with_fallback(
        db,
        run,
        results_spec,
        is_complete=lambda outputs: key in outputs,
        settings=settings,
    )

    output = outputs.get(key)
    if output is None or output.category in ("snapshot", "usage"):
        raise KeyError(key)

    return await read_s3_bytes(key, settings=settings), output.label


async def get_result_report_download(
    db: Session, run: WorkflowRun, settings: Settings | None = None
) -> ResultDownloadItem | None:
    """Return a single pre-signed HTML report link for the result view."""
    settings = settings or get_settings()
    results_spec = get_output_spec(run)
    outputs = await _collect_outputs_with_fallback(
        db,
        run,
        results_spec,
        is_complete=lambda outputs: bool(_filter_outputs_by_category(outputs, "report")),
        settings=settings,
    )
    report_outputs = _filter_outputs_by_category(outputs, "report")

    if not report_outputs:
        return None

    if len(report_outputs) > 1:
        raise ValueError(
            f"Multiple report outputs found for run {run.id!r}: {report_outputs.keys()}"
        )
    report_key, report_output = report_outputs.popitem()
    return ResultDownloadItem(
        label=report_output.label,
        key=report_key,
        url=await generate_presigned_url(
            report_key,
            response_content_type="text/html",
            response_content_disposition="inline",
            settings=settings,
        ),
        category=report_output.category,
    )


async def get_result_snapshot_downloads(
    db: Session, run: WorkflowRun, settings: Settings | None = None
) -> list[ResultDownloadItem]:
    """Return pre-signed snapshot image links for the result view."""
    settings = settings or get_settings()
    results_spec = get_output_spec(run)
    if not results_spec.supports_snapshots:
        return []

    outputs = await _collect_outputs_with_fallback(
        db,
        run,
        results_spec,
        is_complete=lambda outputs: bool(_filter_outputs_by_category(outputs, "snapshot")),
        settings=settings,
    )
    snapshot_outputs = _filter_outputs_by_category(outputs, "snapshot")

    downloads = []
    for snapshot_key, snapshot_output in sorted(snapshot_outputs.items(), key=_get_output_sort_key):
        downloads.append(
            ResultDownloadItem(
                label=snapshot_output.label,
                key=snapshot_key,
                url=await generate_presigned_url(snapshot_key, settings=settings),
                category=snapshot_output.category,
            )
        )
    return downloads


async def get_run_service_usage(usage_file: str, settings: Settings | None = None) -> float | None:
    settings = settings or get_settings()
    content = await read_s3_file(usage_file, settings=settings)
    csv_reader = csv.DictReader(StringIO(content))
    su_values: list[float] = []
    for row in csv_reader:
        value = row.get("Service Units")
        if value:
            su_values.append(float(value.strip()))
    return sum(su_values)
