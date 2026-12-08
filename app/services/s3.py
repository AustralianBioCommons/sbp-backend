"""S3 file upload service for PDB and other files."""

from __future__ import annotations

import csv
import io
import logging
import re
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, BinaryIO, cast

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from botocore.response import StreamingBody
from starlette.concurrency import run_in_threadpool

from ..config import Settings, get_settings

logger = logging.getLogger(__name__)


_UNSAFE_FILENAME_CHARS = re.compile(r"[^A-Za-z0-9._-]+")


def sanitize_filename(filename: str) -> str:
    """Replace characters that break shell/glob handling downstream (e.g. Nextflow
    treats ``[...]`` as a glob character class) with underscores."""
    sanitized = _UNSAFE_FILENAME_CHARS.sub("_", filename).strip("_")
    return sanitized or "file"


class S3ServiceError(Exception):
    """Raised when S3 operations fail."""


class S3ConfigurationError(Exception):
    """Raised when S3 configuration is invalid or missing."""


@dataclass
class S3UploadResult:
    """Result of an S3 upload operation."""

    success: bool
    file_key: str
    bucket: str
    file_url: str | None = None
    error: str | None = None


def _get_bucket_name(settings: Settings) -> str:
    bucket_name = settings.aws.s3_bucket.strip()
    if not bucket_name:
        raise S3ConfigurationError("AWS_S3_BUCKET environment variable not set")
    return bucket_name


def get_s3_client(settings: Settings | None = None):
    """Get configured S3 client."""
    if settings is None:
        settings = get_settings()
    aws_access_key = settings.aws.access_key_id
    aws_secret_key = settings.aws.secret_access_key
    aws_region = settings.aws.region

    if (aws_access_key and not aws_secret_key) or (aws_secret_key and not aws_access_key):
        raise S3ConfigurationError(
            "AWS credentials are incomplete. Set both AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY or neither."
        )

    client_kwargs: dict[str, Any] = {}
    if aws_region:
        client_kwargs["region_name"] = aws_region
    if aws_access_key and aws_secret_key:
        client_kwargs["aws_access_key_id"] = aws_access_key
        client_kwargs["aws_secret_access_key"] = aws_secret_key

    return boto3.client("s3", **client_kwargs)


async def upload_file_to_s3(
    file_content: BinaryIO,
    filename: str,
    content_type: str = "application/octet-stream",
    folder: str = "input",
    settings: Settings | None = None,
) -> S3UploadResult:
    """
    Upload a file to S3 private bucket.

    Args:
        file_content: Binary file content
        filename: Original filename
        content_type: MIME type of the file
        folder: S3 folder/prefix to store the file

    Returns:
        S3UploadResult with upload details

    Raises:
        S3ConfigurationError: If S3 is not properly configured
        S3ServiceError: If upload fails
    """
    if settings is None:
        settings = get_settings()
    bucket_name = _get_bucket_name(settings)

    try:
        s3_client = get_s3_client(settings=settings)

        # Generate unique file key with timestamp
        timestamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
        file_key = f"{folder}/{timestamp}_{sanitize_filename(filename)}"

        # Upload file to S3
        s3_client.upload_fileobj(
            file_content,
            bucket_name,
            file_key,
            ExtraArgs={
                "ContentType": content_type,
                "ServerSideEncryption": "AES256",  # Encrypt at rest
            },
        )

        logger.info("Successfully uploaded %s to s3://%s/%s", filename, bucket_name, file_key)

        # Generate file URL (for private bucket, this would need pre-signed URL for access)
        file_url = f"s3://{bucket_name}/{file_key}"

        return S3UploadResult(
            success=True,
            file_key=file_key,
            bucket=bucket_name,
            file_url=file_url,
        )

    except (BotoCoreError, ClientError) as exc:
        error_msg = f"Failed to upload file to S3: {str(exc)}"
        logger.error(error_msg)
        raise S3ServiceError(error_msg) from exc
    except Exception as exc:
        error_msg = f"Unexpected error during S3 upload: {str(exc)}"
        logger.error(error_msg)
        raise S3ServiceError(error_msg) from exc


async def generate_presigned_url(
    file_key: str,
    expiration: int = 3600,
    response_content_type: str | None = None,
    response_content_disposition: str | None = None,
    settings: Settings | None = None,
) -> str:
    """
    Generate a pre-signed URL for private S3 object access.

    Args:
        file_key: S3 object key
        expiration: URL expiration time in seconds (default 1 hour)
        response_content_type: Override the Content-Type header in the S3 response
        response_content_disposition: Override the Content-Disposition header (e.g. "inline")

    Returns:
        Pre-signed URL string

    Raises:
        S3ConfigurationError: If S3 is not properly configured
        S3ServiceError: If URL generation fails
    """
    if settings is None:
        settings = get_settings()
    bucket_name = _get_bucket_name(settings)

    try:
        s3_client = get_s3_client(settings=settings)
        params: dict[str, str] = {"Bucket": bucket_name, "Key": file_key}
        if response_content_type is not None:
            params["ResponseContentType"] = response_content_type
        if response_content_disposition is not None:
            params["ResponseContentDisposition"] = response_content_disposition
        url = cast(
            str,
            s3_client.generate_presigned_url(
                "get_object",
                Params=params,
                ExpiresIn=expiration,
            ),
        )
        return url

    except (BotoCoreError, ClientError) as exc:
        error_msg = f"Failed to generate pre-signed URI: {str(exc)}"
        logger.error(error_msg)
        raise S3ServiceError(error_msg) from exc
    except Exception as exc:
        error_msg = f"Unexpected error generating pre-signed URL: {str(exc)}"
        logger.error(error_msg)
        raise S3ServiceError(error_msg) from exc


async def list_s3_files(
    prefix: str = "",
    file_extension: str | None = None,
    settings: Settings | None = None,
) -> list[dict[str, Any]]:
    """
    List files in S3 bucket with optional filtering.

    Args:
        prefix: S3 prefix/folder to filter (e.g., "results/ziad-test/ranker/")
        file_extension: Filter by file extension (e.g., ".csv", ".json")

    Returns:
        List of file objects with key, size, and last_modified

    Raises:
        S3ConfigurationError: If S3 is not properly configured
        S3ServiceError: If listing fails
    """
    if settings is None:
        settings = get_settings()
    bucket_name = _get_bucket_name(settings)

    try:
        s3_client = get_s3_client(settings=settings)

        files = []
        paginator = s3_client.get_paginator("list_objects_v2")
        pages = paginator.paginate(Bucket=bucket_name, Prefix=prefix)

        for page in pages:
            if "Contents" not in page:
                continue

            for obj in page["Contents"]:
                file_key = obj["Key"]

                # Filter by extension if specified
                if file_extension and not file_key.endswith(file_extension):
                    continue

                files.append(
                    {
                        "key": file_key,
                        "size": obj["Size"],
                        "last_modified": obj["LastModified"].isoformat(),
                        "bucket": bucket_name,
                    }
                )

        logger.info("Listed %d files from s3://%s/%s", len(files), bucket_name, prefix)
        return files

    except (BotoCoreError, ClientError) as exc:
        error_msg = f"Failed to list S3 files: {str(exc)}"
        logger.error(error_msg)
        raise S3ServiceError(error_msg) from exc
    except Exception as exc:
        error_msg = f"Unexpected error listing S3 files: {str(exc)}"
        logger.error(error_msg)
        raise S3ServiceError(error_msg) from exc


async def read_csv_from_s3(
    file_key: str,
    columns: list[str] | None = None,
    settings: Settings | None = None,
) -> list[dict[str, Any]]:
    """
    Read a CSV file from S3 and return selected columns.

    Args:
        file_key: S3 object key (e.g., "results/ziad-test/ranker/s1_final_design_stats.csv")
        columns: List of column names to return. If None, returns all columns.

    Returns:
        List of dictionaries, each representing a row with selected columns

    Raises:
        S3ConfigurationError: If S3 is not properly configured
        S3ServiceError: If read fails
    """
    try:
        content = await read_s3_file(file_key, settings=settings)

        # Parse CSV
        csv_reader = csv.DictReader(io.StringIO(content))
        rows = []

        for row in csv_reader:
            if columns:
                # Filter to only selected columns
                filtered_row = {col: row.get(col) for col in columns if col in row}
                rows.append(filtered_row)
            else:
                # Return all columns
                rows.append(dict(row))

        logger.info(
            "Read %d rows from %s (columns: %s)",
            len(rows),
            file_key,
            columns or "all",
        )
        return rows

    except csv.Error as exc:
        error_msg = f"Failed to parse CSV file: {str(exc)}"
        logger.error(error_msg)
        raise S3ServiceError(error_msg) from exc
    except Exception as exc:
        error_msg = f"Unexpected error reading CSV from S3: {str(exc)}"
        logger.error(error_msg)
        raise S3ServiceError(error_msg) from exc


async def read_s3_file(file_key: str, settings: Settings | None = None) -> str:
    """
    Read a text file from S3 and return its content.
    """
    if settings is None:
        settings = get_settings()
    bucket_name = _get_bucket_name(settings)

    try:
        s3_client = get_s3_client(settings=settings)

        # Download file content
        response = s3_client.get_object(Bucket=bucket_name, Key=file_key)
        content: str = response["Body"].read().decode("utf-8")
        return content
    except (BotoCoreError, ClientError) as exc:
        error_msg = f"Failed to read CSV from S3: {str(exc)}"
        logger.error(error_msg)
        raise S3ServiceError(error_msg) from exc


def stream_s3_bytes(
    file_key: str,
    settings: Settings | None = None,
) -> StreamingBody:
    """Open an S3 object stream; the caller must close it after reading."""
    if settings is None:
        settings = get_settings()
    bucket_name = _get_bucket_name(settings)
    try:
        s3_client = get_s3_client(settings=settings)
        response = s3_client.get_object(Bucket=bucket_name, Key=file_key)
        return cast(StreamingBody, response["Body"])

    except (BotoCoreError, ClientError) as exc:
        error_msg = f"Failed to read file from S3: {str(exc)}"
        logger.error(error_msg)
        raise S3ServiceError(error_msg) from exc


async def read_s3_bytes(file_key: str, settings: Settings | None = None) -> bytes:
    """
    Read a binary file from S3 and return its content as bytes.
    """
    with closing(await run_in_threadpool(stream_s3_bytes, file_key, settings=settings)) as body:
        try:
            return await run_in_threadpool(body.read)
        except (BotoCoreError, ClientError) as exc:
            error_msg = f"Failed to read file from S3: {str(exc)}"
            logger.error(error_msg)
            raise S3ServiceError(error_msg) from exc


async def calculate_csv_column_max(
    file_key: str,
    column_name: str,
    settings: Settings | None = None,
) -> float:
    """
    Calculate the maximum value of a numeric column in a CSV file.

    Args:
        file_key: S3 object key (e.g., "results/run-123/ranker/s1_final_design_stats.csv")
        column_name: Name of the column to find max (e.g., "Average_i_pTM")

    Returns:
        Maximum value of the specified column

    Raises:
        S3ConfigurationError: If S3 is not properly configured
        S3ServiceError: If read fails or column not found
        ValueError: If column contains non-numeric values
    """
    try:
        content = await read_s3_file(file_key, settings=settings)

        # Parse CSV
        csv_reader = csv.DictReader(io.StringIO(content))
        values = []

        for row in csv_reader:
            if column_name not in row:
                raise S3ServiceError(f"Column '{column_name}' not found in CSV file")

            value = row[column_name]
            if value and value.strip():  # Skip empty values
                try:
                    values.append(float(value))
                except ValueError as exc:
                    raise ValueError(
                        f"Column '{column_name}' contains non-numeric value: {value}"
                    ) from exc

        if not values:
            raise S3ServiceError(f"No valid numeric values found in column '{column_name}'")

        max_value = max(values)

        logger.info(
            "Calculated max of column '%s' from %s: %.4f (n=%d)",
            column_name,
            file_key,
            max_value,
            len(values),
        )
        return max_value

    except csv.Error as exc:
        error_msg = f"Failed to parse CSV file: {str(exc)}"
        logger.error(error_msg)
        raise S3ServiceError(error_msg) from exc


def s3_uri_to_key(uri: str | None) -> str | None:
    if not uri:
        return None
    value = uri.strip()
    if not value:
        return None
    if not value.startswith("s3://"):
        return value
    parts = value.split("/", 3)
    if len(parts) < 4:
        return None
    return parts[3].strip() or None
