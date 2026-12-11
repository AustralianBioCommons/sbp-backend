"""Tests for result-specific formatting helpers."""

from __future__ import annotations

from io import BytesIO
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock, patch
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from botocore.response import StreamingBody
from sqlalchemy import select

from app.db.models.core import AppUser, DataTransfer, RunOutput, S3Object, Workflow, WorkflowRun
from app.services.results_utils import (
    WORKFLOW_OUTPUT_SPECS,
    ClassifiedOutput,
    OutputTransferItem,
    WorkflowResultsSpec,
    _build_s3_uri,
    build_alphafold2_proteinfold_output_listing_prefixes,
    build_boltz_proteinfold_output_listing_prefixes,
    build_colabfold_proteinfold_output_listing_prefixes,
    build_rfdiffusion_output_listing_prefixes,
    build_wisps_output_listing_prefixes,
    classify_alphafold2_proteinfold_output,
    classify_boltz_proteinfold_output,
    classify_colabfold_proteinfold_output,
    classify_rfdiffusion_output_key,
    classify_shared_outputs,
    classify_wisps_output_key,
    extract_proteinfold_max_score,
    extract_rfdiffusion_design_count,
    extract_rfdiffusion_max_score,
    extract_wisps_max_score,
    format_log_entries,
    get_category_downloads_zipped,
    get_proteinfold_score_file,
    get_result_output_downloads,
    get_result_report_download,
    get_rfdiffusion_score_file,
    get_run_service_usage,
    get_sample_id_for_result,
    get_tool_name,
    get_wisps_score_file,
    list_workflow_outputs_from_s3,
    make_wisps_classifier,
    read_result_output_file,
    reset_completed_output_transfers,
    resolve_fasta_form_data,
    resolve_pdb_presigned_urls,
    resolve_submitted_form_data,
    run_has_missing_required_categories,
    s3_uri_to_key,
    sync_workflow_outputs,
    write_all_results_to_zip,
)
from app.services.s3 import S3ServiceError
from tests.datagen import (
    AppUserFactory,
    DataTransferFactory,
    RunOutputFactory,
    S3ObjectFactory,
    WorkflowFactory,
    WorkflowRunFactory,
    WorkflowRunWithGadiFactory,
)


def _make_run_output(run: WorkflowRun, object_key: str) -> RunOutput:
    """Build a RunOutput row linked to a throwaway DataTransfer for test fixtures."""
    transfer = DataTransfer(
        workflow_run=run,
        direction="output",
        provider="s3",
        source_location=f"/work/{object_key}",
        destination_location=f"s3://bucket/{object_key}",
        recursive=False,
    )
    return RunOutput(run_id=run.id, s3_object_id=object_key, data_transfer=transfer)


def test_format_log_entries_extracts_timestamp_level_and_strips_ansi():
    result = format_log_entries(
        [
            "2026-03-10T10:00:00Z INFO Starting workflow",
            "plain line without metadata",
            "2026-03-10 10:01:00 WARNING Queue is full",
            "  \u001b[0;34mworkDir                   : \u001b[0;32m/scratch/yz52/sbp/workdir\u001b[0m",
        ]
    )

    assert len(result) == 4
    assert result[0].timestamp == "2026-03-10T10:00:00Z"
    assert result[0].level == "INFO"
    assert result[0].message == "INFO Starting workflow"
    assert result[1].timestamp is None
    assert result[1].level == "INFO"
    assert result[1].message == "plain line without metadata"
    assert result[2].level == "WARN"
    assert "\u001b[" not in result[3].message
    assert result[3].message == "workDir                   : /scratch/yz52/sbp/workdir"


def test_resolve_submitted_form_data_prefers_stored_payload():
    run = SimpleNamespace(submitted_form_data={"id": "stored", "binder_name": "binder"})

    assert resolve_submitted_form_data(run) == {"id": "stored", "binder_name": "binder"}


def test_resolve_submitted_form_data_builds_fallback_payload():
    run = SimpleNamespace(
        submitted_form_data=None,
        sample_id="sample-1",
        binder_name="binder-a",
        metrics=SimpleNamespace(final_design_count=7),
    )

    assert resolve_submitted_form_data(run) == {
        "id": "sample-1",
        "binder_name": "binder-a",
        "number_of_final_designs": 7,
        "_source": "fallback_local",
        "_warning": "submitted_form_data_missing",
    }


def test_resolve_submitted_form_data_returns_none_when_nothing_available():
    run = SimpleNamespace(submitted_form_data=None, sample_id=None, binder_name=None, metrics=None)

    assert resolve_submitted_form_data(run) is None


def test_get_tool_name_uses_tool_column():
    run = SimpleNamespace(tool="colabfold", submitted_form_data=None)
    assert get_tool_name(run) == "colabfold"


def test_get_tool_name_strips_and_lowercases_tool_column():
    run = SimpleNamespace(tool="  BindCraft  ", submitted_form_data=None)
    assert get_tool_name(run) == "bindcraft"


def test_get_tool_name_falls_back_to_form_data_tool_key():
    run = SimpleNamespace(tool=None, submitted_form_data={"tool": "alphafold2"})
    assert get_tool_name(run) == "alphafold2"


def test_get_tool_name_strips_and_lowercases_form_data_tool_key():
    run = SimpleNamespace(tool=None, submitted_form_data={"tool": "  AlphaFold2  "})
    assert get_tool_name(run) == "alphafold2"


def test_get_tool_name_falls_back_to_form_data_mode_key():
    run = SimpleNamespace(tool=None, submitted_form_data={"mode": "boltz"})
    assert get_tool_name(run) == "boltz"


def test_get_tool_name_tool_column_takes_priority():
    run = SimpleNamespace(tool="colabfold", submitted_form_data={"mode": "alphafold2"})
    assert get_tool_name(run) == "colabfold"


def test_get_tool_name_returns_none_when_nothing_available():
    run = SimpleNamespace(tool=None, submitted_form_data=None)
    assert get_tool_name(run) is None


def test_s3_uri_to_key_handles_empty_non_s3_and_invalid_s3_values():
    assert s3_uri_to_key(None) is None
    assert s3_uri_to_key("   ") is None
    assert s3_uri_to_key("plain/key.txt") == "plain/key.txt"
    assert s3_uri_to_key("s3://bucket") is None
    assert s3_uri_to_key("s3://bucket/path/to/file.txt") == "path/to/file.txt"


def test_get_sample_id_for_result_uses_fallback_order_and_strips():
    run_with_sample_id = SimpleNamespace(
        submitted_form_data={"sample_id": " form-sample-1 ", "samplesheetId": " sheet-1 "},
        sample_id="sample-1",
        binder_name="binder-1",
        form_id="form-1",
    )
    run_with_form_sample_id = SimpleNamespace(
        submitted_form_data={"sample_id": " form-sample-1 ", "id": "id-1"},
        sample_id=None,
        binder_name="binder-1",
        form_id="form-1",
    )
    run_with_form_id = SimpleNamespace(
        submitted_form_data={"id": " id-1 ", "samplesheetId": "sheet-1"},
        sample_id=None,
        binder_name="binder-1",
        form_id="form-1",
    )
    run_with_samplesheet_id = SimpleNamespace(
        submitted_form_data={"samplesheetId": " sheet-1 "},
        sample_id=None,
        binder_name="binder-1",
        form_id="form-1",
    )
    run_with_binder = SimpleNamespace(sample_id=None, binder_name=" binder-1 ", form_id="form-1")
    run_with_form = SimpleNamespace(sample_id=None, binder_name=None, form_id=" form-2 ")
    run_empty = SimpleNamespace(sample_id=None, binder_name=None, form_id=None)

    assert get_sample_id_for_result(run_with_sample_id) == "sample-1"
    assert get_sample_id_for_result(run_with_form_sample_id) == "form-sample-1"
    assert get_sample_id_for_result(run_with_form_id) == "id-1"
    assert get_sample_id_for_result(run_with_samplesheet_id) == "sheet-1"
    assert get_sample_id_for_result(run_with_binder) == "binder-1"
    assert get_sample_id_for_result(run_with_form) == "form-2"
    assert get_sample_id_for_result(run_empty) is None


def test_bindcraft_spec_reuses_rfdiffusion_output_collection():
    """BindCraft and RFdiffusion are both fold-design front ends for the same
    downstream ProteinDJ pipeline, so their output collection must be identical."""
    bindcraft_spec = WORKFLOW_OUTPUT_SPECS["de-novo-design"]["bindcraft"]
    rfdiffusion_spec = WORKFLOW_OUTPUT_SPECS["de-novo-design"]["rfdiffusion"]

    assert bindcraft_spec.get_prefixes is rfdiffusion_spec.get_prefixes
    assert bindcraft_spec.classifier is rfdiffusion_spec.classifier
    assert bindcraft_spec.get_score_file is rfdiffusion_spec.get_score_file
    assert bindcraft_spec.extract_max_score is rfdiffusion_spec.extract_max_score
    assert bindcraft_spec.required_categories == rfdiffusion_spec.required_categories
    assert bindcraft_spec.supports_snapshots == rfdiffusion_spec.supports_snapshots


def test_build_s3_uri_uses_bucket_when_configured(mock_settings):
    mock_settings.aws.s3_bucket = "test-bucket"
    assert (
        _build_s3_uri("path/to/file.txt", settings=mock_settings)
        == "s3://test-bucket/path/to/file.txt"
    )
    mock_settings.aws.s3_bucket = ""
    assert _build_s3_uri("path/to/file.txt", settings=mock_settings) == "path/to/file.txt"


def test_workflow_results_spec_get_transfer_items_maps_output_prefixes(mock_settings):
    run = WorkflowRunWithGadiFactory.build(
        id=uuid4(),
        owner_user_id=uuid4(),
        sample_id="sampleZ",
        tool=None,
        submitted_form_data=None,
    )

    spec = WorkflowResultsSpec(
        kind="de-novo-design",
        tool="bindcraft",
        required_categories=set(),
        get_prefixes=lambda _run: [
            f"{run.id}/",
            f"{run.id}/ranker/",
            f"{run.id}/ranker/",
            f"{run.id}/generate/report.html",
            "other-run/ranker/",
        ],
        classifier=lambda _key, _sample_id: None,
        get_score_file=lambda _keys, _sample_id: None,
        extract_max_score=AsyncMock(return_value=None),
    )

    assert spec.get_transfer_items(run, settings=mock_settings) == [
        OutputTransferItem(
            source_location=f"/test/output/de-novo-design/{run.id}/ranker/",
            destination_location=f"s3://test-s3-bucket/{run.id}/ranker/",
            recursive=True,
        ),
        OutputTransferItem(
            source_location=f"/test/output/de-novo-design/{run.id}/generate/report.html",
            destination_location=f"s3://test-s3-bucket/{run.id}/generate/report.html",
            recursive=False,
        ),
        OutputTransferItem(
            source_location=f"/test/output/de-novo-design/{run.id}/UsageReport.csv",
            destination_location=f"s3://test-s3-bucket/{run.id}/UsageReport.csv",
            recursive=False,
        ),
    ]


def test_builtin_specs_get_transfer_prefixes_excludes_run_root_but_keeps_usage_report(
    mock_settings,
):
    run = WorkflowRunWithGadiFactory.build(
        id=uuid4(),
        owner_user_id=uuid4(),
        sample_id="T1024",
        tool=None,
        submitted_form_data=None,
    )

    bindcraft_spec = WORKFLOW_OUTPUT_SPECS["de-novo-design"]["bindcraft"]
    boltz_spec = WORKFLOW_OUTPUT_SPECS["single-prediction"]["boltz"]
    alphafold2_spec = WORKFLOW_OUTPUT_SPECS["single-prediction"]["alphafold2"]
    colabfold_spec = WORKFLOW_OUTPUT_SPECS["single-prediction"]["colabfold"]
    wisps_spec = WORKFLOW_OUTPUT_SPECS["interaction-screening"]["boltz"]
    rfdiffusion_spec = WORKFLOW_OUTPUT_SPECS["de-novo-design"]["rfdiffusion"]

    assert bindcraft_spec.get_transfer_prefixes(run) == [
        f"{run.id}/results/",
        f"{run.id}/UsageReport.csv",
    ]
    assert boltz_spec.get_transfer_prefixes(run) == [
        f"{run.id}/reports/",
        f"{run.id}/boltz/top_ranked_structures/",
        f"{run.id}/mmseqs/",
        f"{run.id}/boltz/T1024/",
        f"{run.id}/UsageReport.csv",
    ]
    assert alphafold2_spec.get_transfer_prefixes(run) == [
        f"{run.id}/reports/",
        f"{run.id}/alphafold2/split_msa_prediction/top_ranked_structures/",
        f"{run.id}/alphafold2/split_msa_prediction/T1024/",
        f"{run.id}/UsageReport.csv",
    ]
    assert colabfold_spec.get_transfer_prefixes(run) == [
        f"{run.id}/reports/",
        f"{run.id}/colabfold/top_ranked_structures/",
        f"{run.id}/mmseqs/",
        f"{run.id}/colabfold/T1024/",
        f"{run.id}/UsageReport.csv",
    ]
    assert wisps_spec.get_transfer_prefixes(run) == [
        f"{run.id}/multiqc/",
        f"{run.id}/collect/",
        f"{run.id}/ipsae/",
        f"{run.id}/boltz_predictions/cif/",
        f"{run.id}/boltz_predictions/pae/",
        f"{run.id}/colabfold_predictions/pdb/",
        f"{run.id}/colabfold_predictions/pae/",
        f"{run.id}/colabfold_predictions/confidence/",
        f"{run.id}/UsageReport.csv",
    ]
    assert rfdiffusion_spec.get_transfer_prefixes(run) == [
        f"{run.id}/results/",
        f"{run.id}/UsageReport.csv",
    ]

    assert boltz_spec.get_transfer_items(run, settings=mock_settings) == [
        OutputTransferItem(
            source_location=f"/test/output/single-prediction/{run.id}/reports/",
            destination_location=f"s3://test-s3-bucket/{run.id}/reports/",
            recursive=True,
        ),
        OutputTransferItem(
            source_location=(
                f"/test/output/single-prediction/{run.id}/boltz/top_ranked_structures/"
            ),
            destination_location=f"s3://test-s3-bucket/{run.id}/boltz/top_ranked_structures/",
            recursive=True,
        ),
        OutputTransferItem(
            source_location=f"/test/output/single-prediction/{run.id}/mmseqs/",
            destination_location=f"s3://test-s3-bucket/{run.id}/mmseqs/",
            recursive=True,
        ),
        OutputTransferItem(
            source_location=f"/test/output/single-prediction/{run.id}/boltz/T1024/",
            destination_location=f"s3://test-s3-bucket/{run.id}/boltz/T1024/",
            recursive=True,
        ),
        OutputTransferItem(
            source_location=f"/test/output/single-prediction/{run.id}/UsageReport.csv",
            destination_location=f"s3://test-s3-bucket/{run.id}/UsageReport.csv",
            recursive=False,
        ),
    ]

    assert colabfold_spec.get_transfer_items(run, settings=mock_settings) == [
        OutputTransferItem(
            source_location=f"/test/output/single-prediction/{run.id}/reports/",
            destination_location=f"s3://test-s3-bucket/{run.id}/reports/",
            recursive=True,
        ),
        OutputTransferItem(
            source_location=(
                f"/test/output/single-prediction/{run.id}/colabfold/top_ranked_structures/"
            ),
            destination_location=f"s3://test-s3-bucket/{run.id}/colabfold/top_ranked_structures/",
            recursive=True,
        ),
        OutputTransferItem(
            source_location=f"/test/output/single-prediction/{run.id}/mmseqs/",
            destination_location=f"s3://test-s3-bucket/{run.id}/mmseqs/",
            recursive=True,
        ),
        OutputTransferItem(
            source_location=f"/test/output/single-prediction/{run.id}/colabfold/T1024/",
            destination_location=f"s3://test-s3-bucket/{run.id}/colabfold/T1024/",
            recursive=True,
        ),
        OutputTransferItem(
            source_location=f"/test/output/single-prediction/{run.id}/UsageReport.csv",
            destination_location=f"s3://test-s3-bucket/{run.id}/UsageReport.csv",
            recursive=False,
        ),
    ]


def test_workflow_results_spec_create_output_transfers_is_idempotent(
    test_db, persistent_models, mock_settings
):
    user = AppUserFactory.create_sync()
    run = WorkflowRunWithGadiFactory.create_sync(owner=user, sample_id="T1024")
    spec = WORKFLOW_OUTPUT_SPECS["single-prediction"]["boltz"]
    existing_transfer = DataTransfer(
        workflow_run_id=run.id,
        direction="output",
        provider="globus",
        source_location=f"/test/output/single-prediction/{run.id}/reports/",
        destination_location=f"s3://test-s3-bucket/{run.id}/reports/",
        recursive=False,
        status="in_progress",
        transfer_id="task-existing",
    )
    test_db.add(existing_transfer)
    test_db.commit()

    first_result = spec.create_output_transfers(test_db, run, settings=mock_settings)
    second_result = spec.create_output_transfers(test_db, run, settings=mock_settings)

    output_transfers = test_db.scalars(
        select(DataTransfer).where(
            DataTransfer.workflow_run_id == run.id,
            DataTransfer.provider == "globus",
            DataTransfer.direction == "output",
        )
    ).all()
    assert len(first_result) == 5
    assert len(second_result) == 5
    assert len(output_transfers) == 5
    assert first_result[0].id == existing_transfer.id
    assert first_result[0].status == "in_progress"
    assert first_result[0].transfer_id == "task-existing"
    assert first_result[0].recursive is True
    assert [transfer.id for transfer in second_result] == [transfer.id for transfer in first_result]
    assert [transfer.status for transfer in first_result[1:]] == [
        "pending",
        "pending",
        "pending",
        "pending",
    ]
    assert [transfer.recursive for transfer in first_result] == [True, True, True, True, False]


def test_colabfold_create_output_transfers_creates_expected_rows(
    test_db, persistent_models, mock_settings
):
    user = AppUserFactory.create_sync()
    run = WorkflowRunWithGadiFactory.create_sync(owner=user, sample_id="T1024")
    spec = WORKFLOW_OUTPUT_SPECS["single-prediction"]["colabfold"]

    result = spec.create_output_transfers(test_db, run, settings=mock_settings)

    output_transfers = test_db.scalars(
        select(DataTransfer).where(
            DataTransfer.workflow_run_id == run.id,
            DataTransfer.provider == "globus",
            DataTransfer.direction == "output",
        )
    ).all()
    assert len(result) == 5
    assert len(output_transfers) == 5
    assert [transfer.status for transfer in result] == ["pending"] * 5
    assert [transfer.recursive for transfer in result] == [True, True, True, True, False]
    assert [(transfer.source_location, transfer.destination_location) for transfer in result] == [
        (
            f"/test/output/single-prediction/{run.id}/reports/",
            f"s3://test-s3-bucket/{run.id}/reports/",
        ),
        (
            f"/test/output/single-prediction/{run.id}/colabfold/top_ranked_structures/",
            f"s3://test-s3-bucket/{run.id}/colabfold/top_ranked_structures/",
        ),
        (
            f"/test/output/single-prediction/{run.id}/mmseqs/",
            f"s3://test-s3-bucket/{run.id}/mmseqs/",
        ),
        (
            f"/test/output/single-prediction/{run.id}/colabfold/T1024/",
            f"s3://test-s3-bucket/{run.id}/colabfold/T1024/",
        ),
        (
            f"/test/output/single-prediction/{run.id}/UsageReport.csv",
            f"s3://test-s3-bucket/{run.id}/UsageReport.csv",
        ),
    ]


def test_run_has_missing_required_categories_true_when_category_absent(test_db, persistent_models):
    """A required category with no recorded output at all must be detected as missing."""
    user = AppUserFactory.create_sync()
    workflow = WorkflowFactory.create_sync(name="de-novo-design", tool="bindcraft")
    run = WorkflowRunFactory.create_sync(owner=user, workflow=workflow, tool="bindcraft")

    stats_object = S3ObjectFactory.create_sync(
        object_key=f"{run.id}/results/ranked_designs.csv",
        uri=f"s3://bucket/{run.id}/results/ranked_designs.csv",
    )
    RunOutputFactory.create_sync(
        run_id=run.id,
        s3_object_id=stats_object.object_key,
        data_transfer=DataTransferFactory.create_sync(workflow_run=run, direction="output"),
    )
    # "pdb" is also required but has no output here.
    assert run_has_missing_required_categories(test_db, run) is True


def test_run_has_missing_required_categories_false_when_satisfied(test_db, persistent_models):
    user = AppUserFactory.create_sync()
    workflow = WorkflowFactory.create_sync(name="de-novo-design", tool="bindcraft")
    run = WorkflowRunFactory.create_sync(owner=user, workflow=workflow, tool="bindcraft")

    outputs = {
        "pdb": f"{run.id}/results/ranked_designs/{run.id}.pdb",
        "stats_csv": f"{run.id}/results/ranked_designs.csv",
    }
    for key in outputs.values():
        s3_object = S3ObjectFactory.create_sync(object_key=key, uri=f"s3://bucket/{key}")
        RunOutputFactory.create_sync(
            run_id=run.id,
            s3_object_id=s3_object.object_key,
            data_transfer=DataTransferFactory.create_sync(workflow_run=run, direction="output"),
        )

    assert run_has_missing_required_categories(test_db, run) is False


def test_reset_completed_output_transfers_resets_only_completed_globus_rows(
    test_db, persistent_models
):
    run = WorkflowRunFactory.create_sync()
    completed_one = DataTransferFactory.create_sync(
        workflow_run=run,
        direction="output",
        provider="globus",
        status="completed",
        transfer_id="task-1",
    )
    completed_two = DataTransferFactory.create_sync(
        workflow_run=run,
        direction="output",
        provider="globus",
        status="completed",
        transfer_id="task-2",
    )
    failed = DataTransferFactory.create_sync(
        workflow_run=run,
        direction="output",
        provider="globus",
        status="failed",
        transfer_id="task-3",
    )
    s3_provider = DataTransferFactory.create_sync(
        workflow_run=run,
        direction="output",
        provider="s3",
        status="pending",
    )

    reset_count = reset_completed_output_transfers(test_db, run)

    assert reset_count == 2
    test_db.refresh(completed_one)
    test_db.refresh(completed_two)
    test_db.refresh(failed)
    test_db.refresh(s3_provider)
    assert completed_one.status == "pending"
    assert completed_one.transfer_id is None
    assert completed_two.status == "pending"
    assert completed_two.transfer_id is None
    assert failed.status == "failed"
    assert s3_provider.status == "pending"


def test_rfdiffusion_helpers_classify_keys_and_build_prefixes():
    run = WorkflowRunFactory.build(id=uuid4(), owner_user_id=uuid4(), sample_id="sampleZ")

    assert classify_rfdiffusion_output_key(" ") is None
    assert classify_rfdiffusion_output_key("folder/") is None
    assert classify_rfdiffusion_output_key(f"{run.id}/ranked_designs.csv") is None
    assert classify_rfdiffusion_output_key(f"{run.id}/results/other.txt") is None
    assert classify_rfdiffusion_output_key(
        f"{run.id}/results/ranked_designs.csv"
    ) == ClassifiedOutput(
        "stats_csv",
        "ranked_designs.csv",
    )
    assert classify_rfdiffusion_output_key(
        f"{run.id}/results/ranked_designs.tar.gz"
    ) == ClassifiedOutput(
        "pdb",
        "ranked_designs.tar.gz",
    )
    assert classify_rfdiffusion_output_key(
        f"{run.id}/results/ranked_designs/1_fold_0_seq_5_af2pred.pdb"
    ) == ClassifiedOutput(
        "pdb",
        "1_fold_0_seq_5_af2pred.pdb",
    )
    assert classify_rfdiffusion_output_key(f"{run.id}/results/ranked_designs/notes.txt") is None

    assert build_rfdiffusion_output_listing_prefixes(run) == [
        f"{run.id}/",
        f"{run.id}/results/",
    ]
    assert build_rfdiffusion_output_listing_prefixes(SimpleNamespace(id=None)) == []


def test_get_rfdiffusion_score_file_uses_ranked_designs_csv():
    assert (
        get_rfdiffusion_score_file(
            [
                " ",
                "run-1/results/other.csv",
                " run-1/results/ranked_designs.csv ",
            ],
            sample_id="sampleZ",
        )
        == "run-1/results/ranked_designs.csv"
    )
    assert get_rfdiffusion_score_file(["run-1/results/other.csv"], sample_id=None) is None


@pytest.mark.asyncio
async def test_extract_rfdiffusion_max_score_reads_first_ranked_design_score():
    csv_text = "rank,design,af2_iptm\n1,sampleZ_0,0.913\n2,sampleZ_1,0.881\n"

    with patch(
        "app.services.results_utils.read_s3_file",
        new_callable=AsyncMock,
        return_value=csv_text,
    ) as read_file:
        score = await extract_rfdiffusion_max_score("run-1/results/ranked_designs.csv")

    assert score == pytest.approx(0.913)
    read_file.assert_awaited_once_with("run-1/results/ranked_designs.csv", settings=ANY)


@pytest.mark.asyncio
async def test_extract_rfdiffusion_max_score_returns_none_without_score_value():
    """
    Test extract_rfdiffusion_max_score returns None when no af2_iptm score is available
    """
    for csv_text in [
        "rank,design,af2_iptm\n",
        "rank,design,af2_iptm\n1,sampleZ_0, \n",
        "rank,design,other_score\n1,sampleZ_0,0.913\n",
    ]:
        with patch(
            "app.services.results_utils.read_s3_file",
            new_callable=AsyncMock,
            return_value=csv_text,
        ):
            assert await extract_rfdiffusion_max_score("run-1/results/ranked_designs.csv") is None


@pytest.mark.asyncio
async def test_extract_rfdiffusion_design_count_counts_ranked_design_rows():
    csv_text = "rank,design,af2_iptm\n1,sampleZ_0,0.913\n2,sampleZ_1,0.881\n"

    with patch(
        "app.services.results_utils.read_s3_file",
        new_callable=AsyncMock,
        return_value=csv_text,
    ) as read_file:
        count = await extract_rfdiffusion_design_count("run-1/results/ranked_designs.csv")

    assert count == 2
    read_file.assert_awaited_once_with("run-1/results/ranked_designs.csv", settings=ANY)


@pytest.mark.asyncio
async def test_extract_rfdiffusion_design_count_returns_zero_for_empty_results():
    with patch(
        "app.services.results_utils.read_s3_file",
        new_callable=AsyncMock,
        return_value="rank,design,af2_iptm\n",
    ):
        assert await extract_rfdiffusion_design_count("run-1/results/ranked_designs.csv") == 0


@pytest.mark.asyncio
async def test_get_all_downloads_zipped_writes_category_label_files_and_reads_each_output(
    test_db, persistent_models, tmp_path
):
    user = AppUserFactory.create_sync()
    run = WorkflowRunFactory.create_sync(
        owner=user,
        workflow=Workflow(
            name="de-novo-design",
            repo_url="https://github.com/test/de-novo-design",
            default_revision="main",
            config_path="/config/de-novo-design.config",
        ),
        tool="bindcraft",
        seqera_run_id="wf-zip-results",
    )

    output_contents = {
        f"{run.id}/results/ranked_designs.csv": b"score\n0.9\n",
        f"{run.id}/results/ranked_designs/model.pdb": b"ATOM\n" * 300_000,
    }
    outputs = [S3Object(object_key=key, uri=f"s3://bucket/{key}") for key in output_contents]
    test_db.add_all([user, run, *outputs])
    test_db.commit()
    test_db.add_all([_make_run_output(run, item.object_key) for item in outputs])
    test_db.commit()

    streams = {
        key: MagicMock(wraps=StreamingBody(BytesIO(content), len(content)))
        for key, content in output_contents.items()
    }
    zip_path = tmp_path / "results.zip"
    with (
        patch(
            "app.services.results_utils.stream_s3_bytes",
            side_effect=lambda key, **kwargs: streams[key],
        ) as mock_stream_s3_bytes,
        zip_path.open("wb") as destination,
    ):
        await write_all_results_to_zip(destination, test_db, run)

    with ZipFile(zip_path) as zip_file:
        assert set(zip_file.namelist()) == {
            "stats_csv/ranked_designs.csv",
            "pdb/model.pdb",
        }
        assert zip_file.read("stats_csv/ranked_designs.csv") == b"score\n0.9\n"
        assert zip_file.read("pdb/model.pdb") == b"ATOM\n" * 300_000
        assert all(info.compress_type == ZIP_DEFLATED for info in zip_file.infolist())
        model_info = zip_file.getinfo("pdb/model.pdb")
        assert model_info.compress_size < model_info.file_size

    assert mock_stream_s3_bytes.call_count == len(output_contents)
    assert {call.args[0] for call in mock_stream_s3_bytes.call_args_list} == set(output_contents)

    for stream in streams.values():
        stream.close.assert_called_once()
        assert all(0 < call.args[0] <= 1024 * 1024 for call in stream.read.call_args_list)
    assert streams[f"{run.id}/results/ranked_designs/model.pdb"].read.call_count > 2


@pytest.mark.asyncio
async def test_get_all_downloads_zipped_keeps_only_lowest_rank_pae_and_drops_plddt(
    test_db, persistent_models, tmp_path
):
    """Single-prediction proteinfold runs publish one *_pae.tsv per model rank
    and a *_plddt.tsv summary; the portal should only ever surface the
    top-ranked model's PAE and never the plddt.tsv file.
    """
    user = AppUserFactory.create_sync()
    run = WorkflowRunFactory.create_sync(
        owner=user,
        workflow=Workflow(
            name="single-prediction",
            repo_url="https://github.com/test/single-prediction",
            default_revision="main",
            config_path="/config/single-prediction.config",
        ),
        tool="boltz",
        sample_id="T1024",
        seqera_run_id="wf-boltz-pae-ranks",
    )

    output_contents = {
        f"{run.id}/boltz/T1024/paes/T1024_0_pae.tsv": b"rank-0-pae\n",
        f"{run.id}/boltz/T1024/paes/T1024_1_pae.tsv": b"rank-1-pae\n",
        f"{run.id}/boltz/T1024/T1024_plddt.tsv": b"plddt\n",
        f"{run.id}/boltz/T1024/T1024_ptm.tsv": b"0\t0.9\n",
    }
    outputs = [S3Object(object_key=key, uri=f"s3://bucket/{key}") for key in output_contents]
    test_db.add_all([user, run, *outputs])
    test_db.commit()
    test_db.add_all([_make_run_output(run, item.object_key) for item in outputs])
    test_db.commit()

    zip_path = tmp_path / "results.zip"
    with (
        patch(
            "app.services.results_utils.stream_s3_bytes",
            side_effect=lambda key, **kwargs: StreamingBody(
                BytesIO(output_contents[key]), len(output_contents[key])
            ),
        ),
        zip_path.open("wb") as destination,
    ):
        await write_all_results_to_zip(destination, test_db, run)

    with ZipFile(zip_path) as zip_file:
        assert set(zip_file.namelist()) == {
            "stats_csv/T1024_0_pae.tsv",
            "stats_csv/T1024_ptm.tsv",
        }


@pytest.mark.asyncio
async def test_get_result_report_download_persists_result_found_only_on_retry(
    test_db, persistent_models
):
    """A report missed by the quiet sync attempt but found by the un-suppressed
    retry must still be persisted as a RunOutput/DataTransfer row, not just
    handed back to the caller for this one response.
    """
    user = AppUserFactory.create_sync()
    run = WorkflowRunFactory.create_sync(
        owner=user,
        workflow=Workflow(
            name="single-prediction",
            repo_url="https://github.com/test/single-prediction",
            default_revision="main",
            config_path="/config/single-prediction.config",
        ),
        tool="boltz",
        sample_id="T1024",
        seqera_run_id="wf-report-retry",
    )
    test_db.commit()

    report_key = f"{run.id}/reports/T1024_report.html"
    reports_prefix = f"{run.id}/reports/"
    calls_per_prefix: dict[str, int] = {}

    async def fake_list_s3_files(prefix: str, settings=None):
        calls_per_prefix[prefix] = calls_per_prefix.get(prefix, 0) + 1
        # Only found on the second (loud, suppress_s3_errors=False) listing pass.
        if prefix == reports_prefix and calls_per_prefix[prefix] >= 2:
            return [{"key": report_key}]
        return []

    with (
        patch(
            "app.services.results_utils.list_s3_files",
            new=AsyncMock(side_effect=fake_list_s3_files),
        ),
        patch(
            "app.services.results_utils.generate_presigned_url",
            new=AsyncMock(return_value="https://example.com/presigned"),
        ),
    ):
        report = await get_result_report_download(test_db, run)

    assert report is not None
    assert report.key == report_key

    run_output = test_db.scalars(select(RunOutput).where(RunOutput.run_id == run.id)).one()
    assert run_output.s3_object_id == report_key
    data_transfer = test_db.get(DataTransfer, run_output.data_transfer_id)
    assert data_transfer is not None
    assert data_transfer.provider == "s3"
    assert data_transfer.status == "completed"
    assert data_transfer.destination_location.endswith(report_key)


@pytest.mark.asyncio
async def test_read_result_output_file_persists_newly_discovered_output(test_db, persistent_models):
    """read_result_output_file used to fall back to a raw, non-persisting S3
    listing for a key not yet in the DB. It must now persist what it finds,
    same as the other result-serving functions.
    """
    user = AppUserFactory.create_sync()
    run = WorkflowRunFactory.create_sync(
        owner=user,
        workflow=Workflow(
            name="de-novo-design",
            repo_url="https://github.com/test/de-novo-design",
            default_revision="main",
            config_path="/config/de-novo-design.config",
        ),
        tool="bindcraft",
        seqera_run_id="wf-file-persist",
    )
    test_db.commit()

    stats_key = f"{run.id}/results/ranked_designs.csv"
    results_prefix = f"{run.id}/results/"

    async def fake_list_s3_files(prefix: str, settings=None):
        if prefix == results_prefix:
            return [{"key": stats_key}]
        return []

    with (
        patch(
            "app.services.results_utils.list_s3_files",
            new=AsyncMock(side_effect=fake_list_s3_files),
        ),
        patch(
            "app.services.results_utils.read_s3_bytes",
            new=AsyncMock(return_value=b"score\n0.9\n"),
        ),
    ):
        content, label = await read_result_output_file(test_db, run, stats_key)

    assert content == b"score\n0.9\n"
    assert label == "ranked_designs.csv"

    run_output = test_db.scalars(select(RunOutput).where(RunOutput.run_id == run.id)).one()
    assert run_output.s3_object_id == stats_key


@pytest.mark.parametrize(
    ("tool", "key"),
    [
        ("boltz", "run-1/boltz/T1024/T1024_ptm.tsv"),
        ("alphafold2", "run-1/alphafold2/split_msa_prediction/T1024/T1024_ptm.tsv"),
        ("colabfold", "run-1/colabfold/T1024/T1024_ptm.tsv"),
    ],
)
def test_get_proteinfold_score_file_matches_single_prediction_tool_paths(tool, key):
    keys = [
        f"run-1/{tool}/T1024/T1024_0_pae.tsv",
        key,
        f"run-1/{tool}/T1024/other.tsv",
    ]

    assert get_proteinfold_score_file(keys, "T1024") == key


@pytest.mark.asyncio
async def test_extract_proteinfold_max_score_reads_ranked_tsv():
    tsv_text = "1\t0.42\n0\t0.91\n2\t0.11\n"

    with patch(
        "app.services.results_utils.read_s3_file",
        new_callable=AsyncMock,
        return_value=tsv_text,
    ) as read_file:
        score = await extract_proteinfold_max_score("run-1/boltz/T1024/T1024_ptm.tsv")

    assert score == 0.91
    read_file.assert_awaited_once_with("run-1/boltz/T1024/T1024_ptm.tsv", settings=ANY)


def test_all_workflow_output_specs_have_score_hooks():
    for workflow_specs in WORKFLOW_OUTPUT_SPECS.values():
        for spec in workflow_specs.values():
            assert spec.get_score_file is not None
            assert spec.extract_max_score is not None


@pytest.mark.asyncio
async def test_list_workflow_outputs_from_s3_continues():
    """
    Test list_wokflow_outputs_from_s3 continues past S3 errors when suppress_s3_errors is True
    """
    run = WorkflowRun(
        id=uuid4(),
        owner_user_id=uuid4(),
        sample_id="sampleZ",
        seqera_run_id="seqera-run-1",
    )

    async def extract_max_score(_key: str) -> float | None:
        return None

    spec = WorkflowResultsSpec(
        kind="de-novo-design",
        tool="rfdiffusion",
        required_categories=set(),
        get_prefixes=lambda _run: ["failed-prefix/", "ok-prefix/"],
        classifier=classify_rfdiffusion_output_key,
        get_score_file=lambda _keys, _sample_id: None,
        extract_max_score=extract_max_score,
    )

    with patch(
        "app.services.results_utils.list_s3_files",
        new=AsyncMock(
            side_effect=[
                S3ServiceError("failed to list"),
                [{"key": "ok-prefix/results/ranked_designs.csv"}],
            ]
        ),
    ) as list_s3_files_mock:
        outputs = await list_workflow_outputs_from_s3(run, spec, suppress_s3_errors=True)

    assert outputs == {
        "ok-prefix/results/ranked_designs.csv": ClassifiedOutput(
            category="stats_csv",
            label="ranked_designs.csv",
        )
    }
    assert list_s3_files_mock.await_count == 2


@pytest.mark.asyncio
async def test_workflow_results_spec_get_max_score_returns_none_without_score_file(test_db):
    user = AppUser(
        auth0_user_id="auth0|score-none-user",
        name="Score None User",
        email="score-none@example.com",
    )
    run = WorkflowRun(
        owner=user,
        seqera_run_id="score-none-run",
        sample_id="T1024",
        work_dir="workdir-score-none",
    )
    test_db.add_all([user, run])
    test_db.commit()

    extractor = AsyncMock(return_value=0.91)
    spec = WorkflowResultsSpec(
        kind="single-prediction",
        tool="boltz",
        required_categories=set(),
        get_prefixes=lambda _run: [],
        classifier=lambda _key, _sample_id: None,
        get_score_file=lambda _keys, _sample_id: None,
        extract_max_score=extractor,
    )

    assert await spec.get_max_score(test_db, run) is None
    extractor.assert_not_awaited()


@pytest.mark.asyncio
async def test_workflow_results_spec_get_max_score_extracts_selected_run_output(test_db):
    user = AppUser(
        auth0_user_id="auth0|score-selected-user",
        name="Score Selected User",
        email="score-selected@example.com",
    )
    run = WorkflowRun(
        owner=user,
        seqera_run_id="score-selected-run",
        sample_id="T1024",
        work_dir="workdir-score-selected",
    )
    ignored = S3Object(
        object_key="run-1/boltz/T1024/T1024_0_pae.tsv",
        uri="s3://bucket/run-1/boltz/T1024/T1024_0_pae.tsv",
    )
    score_object = S3Object(
        object_key="run-1/boltz/T1024/T1024_ptm.tsv",
        uri="s3://bucket/run-1/boltz/T1024/T1024_ptm.tsv",
    )
    test_db.add_all([user, run, ignored, score_object])
    test_db.flush()
    test_db.add_all(
        [
            _make_run_output(run, ignored.object_key),
            _make_run_output(run, score_object.object_key),
        ]
    )
    test_db.commit()

    extractor = AsyncMock(return_value=0.91)
    spec = WorkflowResultsSpec(
        kind="single-prediction",
        tool="boltz",
        required_categories=set(),
        get_prefixes=lambda _run: [],
        classifier=lambda _key, _sample_id: None,
        get_score_file=get_proteinfold_score_file,
        extract_max_score=extractor,
    )

    assert await spec.get_max_score(test_db, run) == 0.91
    extractor.assert_awaited_once_with("run-1/boltz/T1024/T1024_ptm.tsv", settings=ANY)


@pytest.mark.asyncio
async def test_workflow_results_spec_get_service_units_uses_usage_report_key(
    test_db, persistent_models
):
    user = AppUserFactory.create_sync()
    run = WorkflowRunFactory.create_sync(
        owner=user,
        work_dir="workdir-usage-selected",
    )
    ignored = S3ObjectFactory.create_sync(
        object_key="run-1/boltz/T1024/T1024_ptm.tsv",
        uri="s3://bucket/run-1/boltz/T1024/T1024_ptm.tsv",
    )
    usage_object = S3ObjectFactory.create_sync(
        object_key="run-1/UsageReport.csv",
        uri="s3://bucket/run-1/UsageReport.csv",
    )
    RunOutputFactory.create_sync(
        run_id=run.id,
        s3_object_id=ignored.object_key,
        data_transfer=DataTransferFactory.create_sync(workflow_run=run, direction="output"),
    )
    RunOutputFactory.create_sync(
        run_id=run.id,
        s3_object_id=usage_object.object_key,
        data_transfer=DataTransferFactory.create_sync(workflow_run=run, direction="output"),
    )

    spec = WorkflowResultsSpec(
        kind="single-prediction",
        tool="boltz",
        required_categories=set(),
        get_prefixes=lambda _run: [],
        classifier=lambda _key, _sample_id: None,
        get_score_file=get_proteinfold_score_file,
        extract_max_score=AsyncMock(return_value=0.91),
    )

    with patch(
        "app.services.results_utils.get_run_service_usage",
        new_callable=AsyncMock,
        return_value=3.45,
    ) as get_run_service_usage_mock:
        service_units = await spec.get_service_units(test_db, run)

    assert service_units == 3.45
    get_run_service_usage_mock.assert_awaited_once_with("run-1/UsageReport.csv", settings=ANY)


def test_boltz_proteinfold_helpers_classify_keys_and_build_prefixes():
    run = WorkflowRunFactory.build(id=uuid4(), owner_user_id=uuid4(), sample_id="T1024")

    assert classify_boltz_proteinfold_output(" ") is None
    assert classify_boltz_proteinfold_output("folder/") is None

    # With sample_id, paths use the sample_id name
    assert classify_boltz_proteinfold_output(
        f"{run.id}/reports/T1024_boltz_report.html", "T1024"
    ) == ClassifiedOutput("report", "T1024_boltz_report.html")
    assert classify_boltz_proteinfold_output(
        f"{run.id}/boltz/top_ranked_structures/T1024.pdb", "T1024"
    ) == ClassifiedOutput("pdb", "T1024.pdb")
    assert classify_boltz_proteinfold_output(
        f"{run.id}/boltz/top_ranked_structures/T1024.cif", "T1024"
    ) == ClassifiedOutput("pdb", "T1024.cif")
    assert classify_boltz_proteinfold_output(
        f"{run.id}/boltz/T1024/abcd1234.tsv", "T1024"
    ) == ClassifiedOutput("stats_csv", "abcd1234.tsv")
    assert classify_boltz_proteinfold_output(
        f"{run.id}/boltz/T1024/paes/abcd1234.tsv", "T1024"
    ) == ClassifiedOutput("stats_csv", "abcd1234.tsv")
    assert classify_boltz_proteinfold_output(
        f"{run.id}/mmseqs/T1024.a3m", "T1024"
    ) == ClassifiedOutput("alignment", "T1024.a3m")

    # plddt.tsv is never surfaced, regardless of sample_id
    assert (
        classify_boltz_proteinfold_output(f"{run.id}/boltz/T1024/T1024_plddt.tsv", "T1024") is None
    )

    # "single_prediction" paths do not match when sample_id is set
    assert (
        classify_boltz_proteinfold_output(
            f"{run.id}/boltz/top_ranked_structures/single_prediction.pdb", "T1024"
        )
        is None
    )
    assert (
        classify_boltz_proteinfold_output(f"{run.id}/boltz/single_prediction/abcd1234.tsv", "T1024")
        is None
    )
    assert (
        classify_boltz_proteinfold_output(f"{run.id}/mmseqs/single_prediction.a3m", "T1024") is None
    )

    # Without sample_id, falls back to matching "single_prediction"
    assert classify_boltz_proteinfold_output(
        f"{run.id}/boltz/top_ranked_structures/single_prediction.pdb"
    ) == ClassifiedOutput("pdb", "single_prediction.pdb")
    assert classify_boltz_proteinfold_output(
        f"{run.id}/boltz/single_prediction/abcd1234.tsv"
    ) == ClassifiedOutput("stats_csv", "abcd1234.tsv")
    assert classify_boltz_proteinfold_output(
        f"{run.id}/mmseqs/single_prediction.a3m"
    ) == ClassifiedOutput("alignment", "single_prediction.a3m")

    assert build_boltz_proteinfold_output_listing_prefixes(run) == [
        f"{run.id}/",
        f"{run.id}/reports/",
        f"{run.id}/boltz/top_ranked_structures/",
        f"{run.id}/mmseqs/",
        f"{run.id}/boltz/T1024/",
    ]


def test_alphafold2_proteinfold_helpers_classify_keys_and_build_prefixes():
    run = WorkflowRunFactory.build(id=uuid4(), owner_user_id=uuid4(), sample_id="T1024")

    # With sample_id, paths use the sample_id name
    assert classify_alphafold2_proteinfold_output(
        f"{run.id}/reports/T1024_alphafold2_report.html", "T1024"
    ) == ClassifiedOutput("report", "T1024_alphafold2_report.html")
    assert classify_alphafold2_proteinfold_output(
        f"{run.id}/alphafold2/split_msa_prediction/top_ranked_structures/T1024.pdb", "T1024"
    ) == ClassifiedOutput("pdb", "T1024.pdb")
    assert classify_alphafold2_proteinfold_output(
        f"{run.id}/alphafold2/split_msa_prediction/T1024/abcd1234.tsv", "T1024"
    ) == ClassifiedOutput("stats_csv", "abcd1234.tsv")
    assert classify_alphafold2_proteinfold_output(
        f"{run.id}/alphafold2/split_msa_prediction/T1024/paes/T1024_0_pae.tsv", "T1024"
    ) == ClassifiedOutput("stats_csv", "T1024_0_pae.tsv")
    # No alignment expected for alphafold2
    assert (
        classify_alphafold2_proteinfold_output(f"{run.id}/mmseqs/results/T1024.a3m", "T1024")
        is None
    )

    # "single_prediction" paths do not match when sample_id is set
    assert (
        classify_alphafold2_proteinfold_output(
            f"{run.id}/alphafold2/split_msa_prediction/top_ranked_structures/single_prediction.pdb",
            "T1024",
        )
        is None
    )
    assert (
        classify_alphafold2_proteinfold_output(
            f"{run.id}/alphafold2/split_msa_prediction/single_prediction/abcd1234.tsv", "T1024"
        )
        is None
    )

    # Without sample_id, falls back to matching "single_prediction"
    assert classify_alphafold2_proteinfold_output(
        f"{run.id}/alphafold2/split_msa_prediction/top_ranked_structures/single_prediction.pdb"
    ) == ClassifiedOutput("pdb", "single_prediction.pdb")
    assert classify_alphafold2_proteinfold_output(
        f"{run.id}/alphafold2/split_msa_prediction/single_prediction/abcd1234.tsv"
    ) == ClassifiedOutput("stats_csv", "abcd1234.tsv")
    assert classify_alphafold2_proteinfold_output(
        f"{run.id}/alphafold2/split_msa_prediction/single_prediction/paes/T1024_0_pae.tsv"
    ) == ClassifiedOutput("stats_csv", "T1024_0_pae.tsv")

    assert build_alphafold2_proteinfold_output_listing_prefixes(run) == [
        f"{run.id}/",
        f"{run.id}/reports/",
        f"{run.id}/alphafold2/split_msa_prediction/top_ranked_structures/",
        f"{run.id}/alphafold2/split_msa_prediction/T1024/",
    ]


def test_colabfold_proteinfold_helpers_classify_keys_and_build_prefixes():
    run = WorkflowRunFactory.build(id=uuid4(), owner_user_id=uuid4(), sample_id="T1024")

    # With sample_id, paths use the sample_id name
    assert classify_colabfold_proteinfold_output(
        f"{run.id}/reports/T1024_colabfold_report.html", "T1024"
    ) == ClassifiedOutput("report", "T1024_colabfold_report.html")
    assert classify_colabfold_proteinfold_output(
        f"{run.id}/colabfold/top_ranked_structures/T1024.pdb", "T1024"
    ) == ClassifiedOutput("pdb", "T1024.pdb")
    assert classify_colabfold_proteinfold_output(
        f"{run.id}/colabfold/T1024/abcd1234.tsv", "T1024"
    ) == ClassifiedOutput("stats_csv", "abcd1234.tsv")
    assert classify_colabfold_proteinfold_output(
        f"{run.id}/colabfold/T1024/paes/T1024_0_pae.tsv", "T1024"
    ) == ClassifiedOutput("stats_csv", "T1024_0_pae.tsv")
    assert classify_colabfold_proteinfold_output(
        f"{run.id}/mmseqs/T1024.a3m", "T1024"
    ) == ClassifiedOutput("alignment", "T1024.a3m")

    # "single_prediction" paths do not match when sample_id is set
    assert (
        classify_colabfold_proteinfold_output(
            f"{run.id}/colabfold/top_ranked_structures/single_prediction.pdb", "T1024"
        )
        is None
    )
    assert (
        classify_colabfold_proteinfold_output(
            f"{run.id}/colabfold/single_prediction/abcd1234.tsv", "T1024"
        )
        is None
    )
    assert (
        classify_colabfold_proteinfold_output(f"{run.id}/mmseqs/single_prediction.a3m", "T1024")
        is None
    )

    # Without sample_id, falls back to matching "single_prediction"
    assert classify_colabfold_proteinfold_output(
        f"{run.id}/colabfold/top_ranked_structures/single_prediction.pdb"
    ) == ClassifiedOutput("pdb", "single_prediction.pdb")
    assert classify_colabfold_proteinfold_output(
        f"{run.id}/colabfold/single_prediction/abcd1234.tsv"
    ) == ClassifiedOutput("stats_csv", "abcd1234.tsv")
    assert classify_colabfold_proteinfold_output(
        f"{run.id}/colabfold/single_prediction/paes/T1024_0_pae.tsv"
    ) == ClassifiedOutput("stats_csv", "T1024_0_pae.tsv")
    assert classify_colabfold_proteinfold_output(
        f"{run.id}/mmseqs/single_prediction.a3m"
    ) == ClassifiedOutput("alignment", "single_prediction.a3m")

    assert build_colabfold_proteinfold_output_listing_prefixes(run) == [
        f"{run.id}/",
        f"{run.id}/reports/",
        f"{run.id}/colabfold/top_ranked_structures/",
        f"{run.id}/mmseqs/",
        f"{run.id}/colabfold/T1024/",
    ]


@pytest.mark.asyncio
async def test_resolve_pdb_presigned_urls_replaces_starting_pdb_s3_uri():
    presigned = "https://my-bucket.s3.amazonaws.com/uploads/target.pdb?X-Amz-Signature=test"
    form_data = {"binder_name": "PDL1", "starting_pdb": "s3://my-bucket/uploads/target.pdb"}

    with patch(
        "app.services.results_utils.generate_presigned_url",
        new=AsyncMock(return_value=presigned),
    ):
        result = await resolve_pdb_presigned_urls(form_data)

    assert result["binder_name"] == "PDL1"
    assert result["starting_pdb"] == presigned


@pytest.mark.asyncio
async def test_resolve_pdb_presigned_urls_sanitizes_content_disposition_filename():
    presigned = "https://my-bucket.s3.amazonaws.com/uploads/target.pdb?X-Amz-Signature=test"
    form_data = {
        "starting_pdb": 's3://my-bucket/uploads/bad"name\r\nX-Injected: yes.pdb',
    }

    with patch(
        "app.services.results_utils.generate_presigned_url",
        new=AsyncMock(return_value=presigned),
    ) as mocked_presign:
        result = await resolve_pdb_presigned_urls(form_data)

    assert result["starting_pdb"] == presigned
    mocked_presign.assert_awaited_once()
    content_disposition = mocked_presign.await_args.kwargs["response_content_disposition"]
    assert content_disposition.startswith('attachment; filename="')
    assert "\r" not in content_disposition
    assert "\n" not in content_disposition
    assert '"name' not in content_disposition
    assert "X-Injected: yes" not in content_disposition


@pytest.mark.asyncio
async def test_resolve_pdb_presigned_urls_logs_presign_failures(caplog):
    form_data = {"starting_pdb": "s3://my-bucket/uploads/target.pdb"}

    with (
        caplog.at_level("WARNING", logger="app.services.results_utils"),
        patch(
            "app.services.results_utils.generate_presigned_url",
            new=AsyncMock(side_effect=S3ServiceError("presign failed")),
        ),
    ):
        result = await resolve_pdb_presigned_urls(form_data)

    assert result == form_data
    assert "Failed to generate presigned starting_pdb URL" in caplog.text
    assert "uploads/target.pdb" in caplog.text


@pytest.mark.asyncio
async def test_resolve_pdb_presigned_urls_passthrough_when_no_starting_pdb():
    form_data = {"binder_name": "PDL1", "min_length": 60}
    result = await resolve_pdb_presigned_urls(form_data)
    assert result == form_data


@pytest.mark.asyncio
async def test_resolve_pdb_presigned_urls_passthrough_when_not_s3_uri():
    form_data = {"starting_pdb": "https://cdn.example.com/target.pdb"}
    result = await resolve_pdb_presigned_urls(form_data)
    assert result == form_data


@pytest.mark.asyncio
async def test_resolve_pdb_presigned_urls_returns_none_for_none_input():
    result = await resolve_pdb_presigned_urls(None)
    assert result is None


# ---------------------------------------------------------------------------
# resolve_fasta_form_data
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_fasta_form_data_returns_none_for_none_input():
    result = await resolve_fasta_form_data(None)
    assert result is None


@pytest.mark.asyncio
async def test_resolve_fasta_form_data_drops_split_output_dir():
    form_data = {
        "splitOutputDir": "/cluster/tmp/abc",
        "fastaS3Uri": "https://cdn.example.com/seq.fa",
    }
    result = await resolve_fasta_form_data(form_data)
    assert "splitOutputDir" not in result
    assert result["fastaS3Uri"] == "https://cdn.example.com/seq.fa"


@pytest.mark.asyncio
async def test_resolve_fasta_form_data_replaces_fasta_s3_uri_with_presigned():
    presigned = "https://my-bucket.s3.amazonaws.com/uploads/seq.fa?X-Amz-Signature=abc"
    form_data = {"fastaS3Uri": "s3://my-bucket/uploads/seq.fa", "otherKey": "value"}

    with patch(
        "app.services.results_utils.generate_presigned_url",
        new=AsyncMock(return_value=presigned),
    ):
        result = await resolve_fasta_form_data(form_data)

    assert result["fastaS3Uri"] == presigned
    assert result["otherKey"] == "value"


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["fastaS3Uri", "queryFastaS3Uri", "targetFastaS3Uri"])
async def test_resolve_fasta_form_data_wisps_fasta_opens_inline_as_text(key):
    """WISPS FASTA links open in the browser (copyable) instead of downloading."""
    form_data = {key: "s3://my-bucket/uploads/run_query.fasta"}

    with patch(
        "app.services.results_utils.generate_presigned_url",
        new=AsyncMock(return_value="https://signed"),
    ) as mock_presign:
        result = await resolve_fasta_form_data(form_data)

    assert result[key] == "https://signed"
    kwargs = mock_presign.await_args.kwargs
    assert kwargs["file_key"] == "uploads/run_query.fasta"
    assert kwargs["response_content_type"] == "text/plain; charset=utf-8"
    assert kwargs["response_content_disposition"].startswith('inline; filename="run_query.fasta"')


@pytest.mark.asyncio
async def test_resolve_fasta_form_data_fasta_file_url_stays_a_download():
    form_data = {"fastaFileUrl": "s3://my-bucket/uploads/seq.fa"}

    with patch(
        "app.services.results_utils.generate_presigned_url",
        new=AsyncMock(return_value="https://signed"),
    ) as mock_presign:
        await resolve_fasta_form_data(form_data)

    kwargs = mock_presign.await_args.kwargs
    assert kwargs["response_content_type"] is None
    assert kwargs["response_content_disposition"].startswith("attachment;")


@pytest.mark.asyncio
async def test_resolve_fasta_form_data_replaces_fasta_file_url_with_presigned():
    presigned = "https://my-bucket.s3.amazonaws.com/uploads/seq.fa?X-Amz-Signature=xyz"
    form_data = {"fastaFileUrl": "s3://my-bucket/uploads/seq.fa"}

    with patch(
        "app.services.results_utils.generate_presigned_url",
        new=AsyncMock(return_value=presigned),
    ):
        result = await resolve_fasta_form_data(form_data)

    assert result["fastaFileUrl"] == presigned


@pytest.mark.asyncio
async def test_resolve_fasta_form_data_skips_non_s3_http_url():
    form_data = {"fastaS3Uri": "https://cdn.example.com/seq.fa"}

    with patch(
        "app.services.results_utils.generate_presigned_url",
        new=AsyncMock(),
    ) as mock_presign:
        result = await resolve_fasta_form_data(form_data)

    assert result["fastaS3Uri"] == "https://cdn.example.com/seq.fa"
    mock_presign.assert_not_awaited()


@pytest.mark.asyncio
async def test_resolve_fasta_form_data_skips_none_value():
    form_data = {"fastaS3Uri": None, "fastaFileUrl": None}

    with patch(
        "app.services.results_utils.generate_presigned_url",
        new=AsyncMock(),
    ) as mock_presign:
        result = await resolve_fasta_form_data(form_data)

    assert result["fastaS3Uri"] is None
    assert result["fastaFileUrl"] is None
    mock_presign.assert_not_awaited()


@pytest.mark.asyncio
async def test_resolve_fasta_form_data_keeps_original_on_s3_error(caplog):
    form_data = {"fastaS3Uri": "s3://my-bucket/uploads/seq.fa"}

    with (
        caplog.at_level("WARNING", logger="app.services.results_utils"),
        patch(
            "app.services.results_utils.generate_presigned_url",
            new=AsyncMock(side_effect=S3ServiceError("presign failed")),
        ),
    ):
        result = await resolve_fasta_form_data(form_data)

    assert result["fastaS3Uri"] == "s3://my-bucket/uploads/seq.fa"
    assert "Failed to generate presigned URL" in caplog.text


# ---------------------------------------------------------------------------
# classify_wisps_output_key
# ---------------------------------------------------------------------------


def test_classify_wisps_output_key_report():
    run_id = str(uuid4())
    result = classify_wisps_output_key(f"{run_id}/multiqc/multiqc_report.html", None, "boltz")
    assert result == ClassifiedOutput(category="report", label="multiqc_report.html")


def test_classify_wisps_output_key_confidence_scores_csv():
    run_id = str(uuid4())
    result = classify_wisps_output_key(
        f"{run_id}/collect/boltz_confidence_scores_full.csv", None, "boltz"
    )
    assert result == ClassifiedOutput(
        category="stats_csv", label="boltz_confidence_scores_full.csv"
    )


def test_classify_wisps_output_key_ipsae_scores_csv():
    run_id = str(uuid4())
    result = classify_wisps_output_key(f"{run_id}/ipsae/ipsae_scores.csv", None, "boltz")
    assert result == ClassifiedOutput(category="stats_csv", label="ipsae_scores.csv")


def test_classify_wisps_output_key_boltz_predicted_structure():
    run_id = str(uuid4())
    result = classify_wisps_output_key(
        f"{run_id}/boltz_predictions/cif/sample1_model_0.cif", None, "boltz"
    )
    assert result == ClassifiedOutput(category="pdb", label="sample1_model_0.cif")


def test_classify_wisps_output_key_colabfold_predicted_structure():
    run_id = str(uuid4())
    result = classify_wisps_output_key(
        f"{run_id}/colabfold_predictions/pdb/sample1_model_0.pdb", None, "colabfold"
    )
    assert result == ClassifiedOutput(category="pdb", label="sample1_model_0.pdb")


def test_classify_wisps_output_key_boltz_pae_npz():
    run_id = str(uuid4())
    result = classify_wisps_output_key(
        f"{run_id}/boltz_predictions/pae/sample1_model_0.npz", None, "boltz"
    )
    assert result == ClassifiedOutput(category="pae", label="sample1_model_0.npz")


def test_classify_wisps_output_key_colabfold_pae_npz():
    run_id = str(uuid4())
    result = classify_wisps_output_key(
        f"{run_id}/colabfold_predictions/pae/sample1_model_0.npz", None, "colabfold"
    )
    assert result == ClassifiedOutput(category="pae", label="sample1_model_0.npz")


def test_classify_wisps_output_key_colabfold_confidence_json():
    """Confidence JSONs join the existing (hidden) "pae" bucket rather than a
    new category, and get a "confidence_" prefix when the filename doesn't
    already say so, so they're distinguishable from the .npz PAE files."""
    run_id = str(uuid4())
    result = classify_wisps_output_key(
        f"{run_id}/colabfold_predictions/confidence/sample1_model_0.json", None, "colabfold"
    )
    assert result == ClassifiedOutput(category="pae", label="confidence_sample1_model_0.json")


def test_classify_wisps_output_key_colabfold_confidence_json_keeps_existing_name():
    run_id = str(uuid4())
    result = classify_wisps_output_key(
        f"{run_id}/colabfold_predictions/confidence/sample1_model_0_confidence.json",
        None,
        "colabfold",
    )
    assert result == ClassifiedOutput(category="pae", label="sample1_model_0_confidence.json")


def test_classify_wisps_output_key_boltz_confidence_json_not_classified():
    """Confidence JSON collection is colabfold-specific; boltz runs don't
    produce this folder, so a stray file there must not be picked up."""
    run_id = str(uuid4())
    result = classify_wisps_output_key(
        f"{run_id}/colabfold_predictions/confidence/sample1_model_0.json", None, "boltz"
    )
    assert result is None


def test_classify_wisps_output_key_tool_restricts_to_matching_predictions_folder():
    """A run's classifier only matches its own tool's prediction folder - the other
    tool's folder never exists for that run, so it must never be misclassified."""
    run_id = str(uuid4())
    boltz_cif = f"{run_id}/boltz_predictions/cif/sample1_model_0.cif"
    colabfold_pdb = f"{run_id}/colabfold_predictions/pdb/sample1_model_0.pdb"

    assert classify_wisps_output_key(boltz_cif, None, "boltz") == ClassifiedOutput(
        category="pdb", label="sample1_model_0.cif"
    )
    assert classify_wisps_output_key(colabfold_pdb, None, "boltz") is None

    assert classify_wisps_output_key(colabfold_pdb, None, "colabfold") == ClassifiedOutput(
        category="pdb", label="sample1_model_0.pdb"
    )
    assert classify_wisps_output_key(boltz_cif, None, "colabfold") is None


def test_make_wisps_classifier_binds_tool():
    run_id = str(uuid4())
    boltz_classifier = make_wisps_classifier("boltz")
    colabfold_classifier = make_wisps_classifier("colabfold")

    boltz_pae = f"{run_id}/boltz_predictions/pae/sample1.npz"
    colabfold_pae = f"{run_id}/colabfold_predictions/pae/sample1.npz"

    assert boltz_classifier(boltz_pae, None) == ClassifiedOutput(
        category="pae", label="sample1.npz"
    )
    assert boltz_classifier(colabfold_pae, None) is None
    assert colabfold_classifier(colabfold_pae, None) == ClassifiedOutput(
        category="pae", label="sample1.npz"
    )
    assert colabfold_classifier(boltz_pae, None) is None


def test_classify_wisps_output_key_returns_none_for_unmatched():
    run_id = str(uuid4())
    assert classify_wisps_output_key(f"{run_id}/other/unknown_file.txt", None, "boltz") is None


def test_classify_wisps_output_key_returns_none_for_trailing_slash():
    run_id = str(uuid4())
    assert classify_wisps_output_key(f"{run_id}/multiqc/", None, "boltz") is None


def test_classify_wisps_output_key_returns_none_for_blank():
    assert classify_wisps_output_key("   ", None, "boltz") is None


# ---------------------------------------------------------------------------
# get_wisps_score_file
# ---------------------------------------------------------------------------


def test_get_wisps_score_file_returns_matching_key():
    run_id = str(uuid4())
    keys = [
        f"{run_id}/multiqc/multiqc_report.html",
        f"{run_id}/collect/boltz_confidence_scores_full.csv",
        f"{run_id}/ipsae/ipsae_scores.csv",
    ]
    result = get_wisps_score_file(keys, None)
    assert result == f"{run_id}/collect/boltz_confidence_scores_full.csv"


def test_get_wisps_score_file_returns_none_when_no_match():
    run_id = str(uuid4())
    keys = [
        f"{run_id}/multiqc/multiqc_report.html",
        f"{run_id}/ipsae/ipsae_scores.csv",
    ]
    assert get_wisps_score_file(keys, None) is None


# ---------------------------------------------------------------------------
# extract_wisps_max_score
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_extract_wisps_max_score_returns_max_iptm():
    csv_text = "iptm,other\n0.42,x\n0.91,y\n0.11,z\n"

    with patch(
        "app.services.results_utils.read_s3_file",
        new_callable=AsyncMock,
        return_value=csv_text,
    ) as mock_read:
        score = await extract_wisps_max_score("run/collect/boltz_confidence_scores_full.csv")

    assert score == 0.91
    mock_read.assert_awaited_once_with("run/collect/boltz_confidence_scores_full.csv", settings=ANY)


@pytest.mark.asyncio
async def test_extract_wisps_max_score_returns_none_for_empty_csv():
    csv_text = "iptm,other\n"

    with patch(
        "app.services.results_utils.read_s3_file",
        new_callable=AsyncMock,
        return_value=csv_text,
    ):
        score = await extract_wisps_max_score("run/collect/boltz_confidence_scores_full.csv")

    assert score is None


@pytest.mark.asyncio
async def test_extract_wisps_max_score_skips_non_numeric_iptm():
    csv_text = "iptm,other\nN/A,x\n0.75,y\nnot_a_number,z\n"

    with patch(
        "app.services.results_utils.read_s3_file",
        new_callable=AsyncMock,
        return_value=csv_text,
    ):
        score = await extract_wisps_max_score("run/collect/boltz_confidence_scores_full.csv")

    assert score == 0.75


# ---------------------------------------------------------------------------
# get_run_service_usage
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_run_service_usage():
    csv_text = (
        "Name,Queue,Service Units\n"
        "prepare,normalbw,0.00\n"
        "search,normalbw,0.20\n"
        "predict,gpuhopper,3.25\n"
    )

    with patch(
        "app.services.results_utils.read_s3_file",
        new_callable=AsyncMock,
        return_value=csv_text,
    ) as mock_read:
        service_usage = await get_run_service_usage("run-1/UsageReport.csv")

    assert service_usage == 3.45
    mock_read.assert_awaited_once_with("run-1/UsageReport.csv", settings=ANY)


# ---------------------------------------------------------------------------
# build_wisps_output_listing_prefixes
# ---------------------------------------------------------------------------


def test_build_wisps_output_listing_prefixes():
    run = WorkflowRunFactory.build(
        id=uuid4(),
        owner_user_id=uuid4(),
        sample_id="sample1",
        tool=None,
        submitted_form_data=None,
    )
    prefixes = build_wisps_output_listing_prefixes(run)
    assert len(prefixes) == 9
    assert f"{run.id}/" in prefixes
    assert f"{run.id}/multiqc/" in prefixes
    assert f"{run.id}/collect/" in prefixes
    assert f"{run.id}/ipsae/" in prefixes
    assert f"{run.id}/boltz_predictions/cif/" in prefixes
    assert f"{run.id}/colabfold_predictions/pdb/" in prefixes
    assert f"{run.id}/boltz_predictions/pae/" in prefixes
    assert f"{run.id}/colabfold_predictions/pae/" in prefixes
    assert f"{run.id}/colabfold_predictions/confidence/" in prefixes


def test_build_wisps_output_listing_prefixes_colabfold_tool_only():
    run = SimpleNamespace(id=uuid4(), tool="colabfold", submitted_form_data=None)
    prefixes = build_wisps_output_listing_prefixes(run)
    assert f"{run.id}/colabfold_predictions/pdb/" in prefixes
    assert f"{run.id}/colabfold_predictions/pae/" in prefixes
    assert f"{run.id}/colabfold_predictions/confidence/" in prefixes
    assert f"{run.id}/boltz_predictions/cif/" not in prefixes
    assert f"{run.id}/boltz_predictions/pae/" not in prefixes


def test_build_wisps_output_listing_prefixes_returns_empty_when_no_id():
    run = SimpleNamespace(id=None)
    assert build_wisps_output_listing_prefixes(run) == []


# ---------------------------------------------------------------------------
# wisps-based workflows flag structures as a hidden category, zipped like
# bindcraft's ranked designs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sync_workflow_outputs_links_files_to_globus_folder_transfer(
    test_db, persistent_models
):
    """Files delivered by a recursive Globus folder transfer link back to it
    instead of each getting their own bookkeeping DataTransfer row."""
    run = WorkflowRunWithGadiFactory.create_sync(
        workflow=Workflow(
            name="interaction-screening",
            repo_url="https://github.com/test/interaction-screening",
            default_revision="main",
            config_path="/config/interaction-screening.config",
        ),
        tool="boltz",
        seqera_run_id="wf-wisps-link-1",
    )
    test_db.commit()
    spec = WORKFLOW_OUTPUT_SPECS["interaction-screening"]["boltz"]
    globus_transfers = spec.create_output_transfers(test_db, run)

    archive_key = f"{run.id}/downloads/results.zip"
    files_by_prefix = {
        f"{run.id}/multiqc/": [f"{run.id}/multiqc/multiqc_report.html"],
        f"{run.id}/collect/": [f"{run.id}/collect/boltz_confidence_scores_full.csv"],
        f"{run.id}/boltz_predictions/cif/": [
            f"{run.id}/boltz_predictions/cif/pair{i}_model_0.cif" for i in range(3)
        ],
        f"{run.id}/boltz_predictions/pae/": [
            f"{run.id}/boltz_predictions/pae/pair{i}_model_0.npz" for i in range(3)
        ],
        f"{run.id}/": [f"{run.id}/UsageReport.csv", archive_key],
    }

    async def fake_list_s3_files(prefix: str, settings=None):
        return [{"key": key} for key in files_by_prefix.get(prefix, [])]

    with patch(
        "app.services.results_utils.list_s3_files",
        new=AsyncMock(side_effect=fake_list_s3_files),
    ):
        keys = await sync_workflow_outputs(test_db, run, spec)

    assert len(keys) == 9
    assert archive_key not in keys
    transfers = test_db.scalars(
        select(DataTransfer).where(DataTransfer.workflow_run_id == run.id)
    ).all()
    assert {transfer.id for transfer in transfers} == {t.id for t in globus_transfers}

    transfers_by_id = {transfer.id: transfer for transfer in transfers}
    run_outputs = test_db.scalars(select(RunOutput).where(RunOutput.run_id == run.id)).all()
    assert len(run_outputs) == 9
    for run_output in run_outputs:
        transfer = transfers_by_id[run_output.data_transfer_id]
        assert transfer.covers(_build_s3_uri(run_output.s3_object_id))
        expected_folder = run_output.s3_object_id.rsplit("/", 1)[0] + "/"
        if run_output.s3_object_id.endswith("UsageReport.csv"):
            assert not transfer.recursive
        else:
            assert transfer.destination_location.endswith(expected_folder)


@pytest.mark.asyncio
async def test_get_result_output_downloads_flags_zip_categories_for_interaction_screening(
    test_db, persistent_models
):
    user = AppUserFactory.create_sync()
    run = WorkflowRunFactory.create_sync(
        owner=user,
        workflow=Workflow(
            name="interaction-screening",
            repo_url="https://github.com/test/interaction-screening",
            default_revision="main",
            config_path="/config/interaction-screening.config",
        ),
        tool="boltz",
        seqera_run_id="wf-wisps-downloads-1",
    )
    output_keys = [
        f"{run.id}/multiqc/multiqc_report.html",
        f"{run.id}/collect/boltz_confidence_scores_full.csv",
        f"{run.id}/boltz_predictions/cif/sample1_model_0.cif",
        f"{run.id}/boltz_predictions/pae/sample1_model_0.npz",
    ]
    outputs = [S3Object(object_key=key, uri=f"s3://bucket/{key}") for key in output_keys]
    test_db.add_all([user, run, *outputs])
    test_db.commit()
    test_db.add_all([_make_run_output(run, item.object_key) for item in outputs])
    test_db.commit()

    with patch(
        "app.services.results_utils.generate_presigned_url",
        new_callable=AsyncMock,
        side_effect=lambda key, **_kwargs: f"https://signed.example/{key}",
    ):
        result = await get_result_output_downloads(test_db, run)

    # Hidden categories still appear in downloads, just also flagged.
    assert [item.category for item in result.downloads] == [
        "report",
        "stats_csv",
        "pdb",
        "pae",
    ]
    assert result.zip_categories == ["pdb", "pae"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "structure_key", "structure_content"),
    [
        ("boltz", "boltz_predictions/cif/sample1_model_0.cif", b"data_sample1\n"),
        ("colabfold", "colabfold_predictions/pdb/sample1_model_0.pdb", b"ATOM\n"),
    ],
)
async def test_get_category_downloads_zipped_bundles_wisps_structures(
    test_db, persistent_models, tool, structure_key, structure_content
):
    user = AppUserFactory.create_sync()
    run = WorkflowRunFactory.create_sync(
        owner=user,
        workflow=Workflow(
            name="bulk-prediction",
            repo_url="https://github.com/test/bulk-prediction",
            default_revision="main",
            config_path="/config/bulk-prediction.config",
        ),
        tool=tool,
        seqera_run_id=f"wf-wisps-zip-{tool}",
    )
    output_contents = {
        f"{run.id}/multiqc/multiqc_report.html": b"<html>report</html>",
        f"{run.id}/{structure_key}": structure_content,
    }
    outputs = [S3Object(object_key=key, uri=f"s3://bucket/{key}") for key in output_contents]
    test_db.add_all([user, run, *outputs])
    test_db.commit()
    test_db.add_all([_make_run_output(run, item.object_key) for item in outputs])
    test_db.commit()

    async def read_bytes(key: str, **_kwargs) -> bytes:
        return output_contents[key]

    with patch(
        "app.services.results_utils.read_s3_bytes",
        new=AsyncMock(side_effect=read_bytes),
    ):
        zip_buffer = await get_category_downloads_zipped(test_db, run, "pdb")

    structure_filename = structure_key.rsplit("/", 1)[-1]
    with ZipFile(BytesIO(zip_buffer.getvalue())) as zip_file:
        assert set(zip_file.namelist()) == {f"pdb/{structure_filename}"}
        assert zip_file.read(f"pdb/{structure_filename}") == structure_content


@pytest.mark.asyncio
async def test_get_category_downloads_zipped_bundles_colabfold_confidence_with_pae(
    test_db, persistent_models
):
    """Colabfold confidence/*.json files join the existing "pae" bucket, so
    the "pae" bundle download for a colabfold run contains both the .npz
    files and the confidence JSONs (renamed to make them distinguishable)."""
    user = AppUserFactory.create_sync()
    run = WorkflowRunFactory.create_sync(
        owner=user,
        workflow=Workflow(
            name="interaction-screening",
            repo_url="https://github.com/test/interaction-screening",
            default_revision="main",
            config_path="/config/interaction-screening.config",
        ),
        tool="colabfold",
        seqera_run_id="wf-wisps-zip-confidence",
    )
    output_contents = {
        f"{run.id}/multiqc/multiqc_report.html": b"<html>report</html>",
        f"{run.id}/colabfold_predictions/pae/sample1_model_0.npz": b"npz-bytes",
        f"{run.id}/colabfold_predictions/confidence/sample1_model_0.json": b'{"ptm": 0.9}',
    }
    outputs = [S3Object(object_key=key, uri=f"s3://bucket/{key}") for key in output_contents]
    test_db.add_all([user, run, *outputs])
    test_db.commit()
    test_db.add_all([_make_run_output(run, item.object_key) for item in outputs])
    test_db.commit()

    async def read_bytes(key: str, **_kwargs) -> bytes:
        return output_contents[key]

    with patch(
        "app.services.results_utils.read_s3_bytes",
        new=AsyncMock(side_effect=read_bytes),
    ):
        zip_buffer = await get_category_downloads_zipped(test_db, run, "pae")

    with ZipFile(BytesIO(zip_buffer.getvalue())) as zip_file:
        assert set(zip_file.namelist()) == {
            "pae/sample1_model_0.npz",
            "pae/confidence_sample1_model_0.json",
        }
        assert zip_file.read("pae/confidence_sample1_model_0.json") == b'{"ptm": 0.9}'


@pytest.mark.asyncio
async def test_get_category_downloads_zipped_returns_none_without_matches(
    test_db, persistent_models
):
    user = AppUserFactory.create_sync()
    run = WorkflowRunFactory.create_sync(
        owner=user,
        workflow=Workflow(
            name="interaction-screening",
            repo_url="https://github.com/test/interaction-screening",
            default_revision="main",
            config_path="/config/interaction-screening.config",
        ),
        tool="boltz",
        seqera_run_id="wf-wisps-zip-empty",
    )
    test_db.add_all([user, run])
    test_db.commit()

    with patch(
        "app.services.results_utils.list_s3_files",
        new_callable=AsyncMock,
        return_value=[],
    ):
        assert await get_category_downloads_zipped(test_db, run, "pdb") is None


# ---------------------------------------------------------------------------
# WORKFLOW_OUTPUT_SPECS interaction-screening entry
# ---------------------------------------------------------------------------


def test_workflow_output_specs_has_interaction_screening():
    assert "interaction-screening" in WORKFLOW_OUTPUT_SPECS
    specs = WORKFLOW_OUTPUT_SPECS["interaction-screening"]
    assert "boltz" in specs
    assert "colabfold" in specs
    for spec in specs.values():
        assert spec.kind == "interaction-screening"
        assert spec.get_score_file is not None
        assert spec.extract_max_score is not None


def test_classify_shared_outputs_usage_report_csv():
    result = classify_shared_outputs("runs/run-1/UsageReport.csv")

    assert result == ClassifiedOutput(category="usage", label="UsageReport.csv")


def test_workflow_results_spec_classify_output_uses_shared_outputs():
    """Test WorkflowResultsSpec classifies shared outputs before workflow-specific outputs."""

    async def extract_max_score(_key: str) -> float | None:
        return None

    classifier = MagicMock(return_value=ClassifiedOutput(category="pdb", label="ignored.pdb"))
    spec = WorkflowResultsSpec(
        kind="single-prediction",
        tool="boltz",
        required_categories=set(),
        get_prefixes=lambda _run: [],
        classifier=classifier,
        get_score_file=lambda _keys, _sample_id: None,
        extract_max_score=extract_max_score,
    )

    result = spec.classify_output("runs/run-1/UsageReport.csv", sample_id="T1024")

    assert result == ClassifiedOutput(category="usage", label="UsageReport.csv")
    classifier.assert_not_called()
