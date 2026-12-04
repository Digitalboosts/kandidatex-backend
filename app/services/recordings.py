"""Interview recordings and screenshots in S3-compatible storage (Neon object storage).

Everything lives in one bucket, under a prefix for videos and another for screenshots. The recorder
uploads numbered chunks; each is stored as a temporary object, and ``commit`` joins them in order
into the final video, so a video is never visible half-written. (S3 multipart parts must be at least
5 MB, so recorder chunks cannot be used as parts directly.) Retrying a chunk with the same index
just replaces it.

boto3 is blocking, so every call runs in a worker thread."""

import asyncio
import logging
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import quote

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from ..config import get_settings
from ..errors import ApiError

logger = logging.getLogger(__name__)

VIDEO_PREFIX = "kandidatex_vedio"  # folder for recordings
IMAGE_PREFIX = "kandidatex_images"  # separate folder for screenshots
CHUNK_PREFIX = "recording-chunks"  # temporary, deleted once the video is assembled
PART_BYTES = 8 * 1024 * 1024  # S3 requires at least 5 MB for every part except the last

_client: Any = None


def _s3() -> Any:
    global _client
    settings = get_settings()
    if not (
        settings.aws_endpoint_url_s3
        and settings.aws_access_key_id
        and settings.aws_secret_access_key
        and settings.aws_region
    ):
        raise ApiError(503, "recording_storage_not_configured", "Recording storage is not configured")
    if _client is None:
        _client = boto3.client(
            "s3",
            region_name=settings.aws_region.strip(),
            endpoint_url=settings.aws_endpoint_url_s3.strip(),
            aws_access_key_id=settings.aws_access_key_id.strip(),
            aws_secret_access_key=settings.aws_secret_access_key.strip(),
            config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
        )
    return _client


async def _call(method: str, **params: Any) -> Any:
    operation = getattr(_s3(), method)
    return await asyncio.to_thread(operation, Bucket=get_settings().s3_bucket, **params)


def _is_missing(exc: ClientError) -> bool:
    return exc.response.get("Error", {}).get("Code") in ("NoSuchKey", "404")


async def close() -> None:
    global _client
    if _client:
        _client.close()
    _client = None


def blob_path(interviewer_id: str, interview_id: str, recording_id: str, content_type: str) -> str:
    extension = "mp4" if content_type == "video/mp4" else "webm"
    return f"{interviewer_id}/{interview_id}/{recording_id}.{extension}"


def _chunk_key(path: str, index: int) -> str:
    return f"{CHUNK_PREFIX}/{path}/{index:08d}"


async def stage_chunk(path: str, index: int, data: bytes) -> None:
    await _call("put_object", Key=_chunk_key(path, index), Body=data)


async def _chunk_sizes(path: str) -> dict[str, int]:
    """Key -> size of every uploaded chunk of this video (the listing is paged, 1000 at a time)."""
    sizes: dict[str, int] = {}
    params: dict[str, Any] = {"Prefix": f"{CHUNK_PREFIX}/{path}/"}
    while True:
        page = await _call("list_objects_v2", **params)
        sizes.update({item["Key"]: item["Size"] for item in page.get("Contents", [])})
        if not page.get("IsTruncated"):
            return sizes
        params["ContinuationToken"] = page["NextContinuationToken"]


async def _read(key: str) -> bytes:
    response = await _call("get_object", Key=key)
    return await asyncio.to_thread(response["Body"].read)


async def _assemble(key: str, content_type: str, chunk_keys: list[str], total: int) -> None:
    """Writes the chunks, in order, to one object. Holds only about one part in memory."""
    if total <= PART_BYTES:
        data = b"".join([await _read(chunk) for chunk in chunk_keys])
        await _call("put_object", Key=key, Body=data, ContentType=content_type)
        return
    upload_id = (await _call("create_multipart_upload", Key=key, ContentType=content_type))["UploadId"]
    try:
        parts: list[dict[str, Any]] = []
        buffer = bytearray()

        async def flush() -> None:
            number = len(parts) + 1
            result = await _call("upload_part", Key=key, UploadId=upload_id, PartNumber=number, Body=bytes(buffer))
            parts.append({"PartNumber": number, "ETag": result["ETag"]})
            buffer.clear()

        for chunk in chunk_keys:
            buffer += await _read(chunk)
            if len(buffer) >= PART_BYTES:
                await flush()
        if buffer:
            await flush()
        await _call("complete_multipart_upload", Key=key, UploadId=upload_id, MultipartUpload={"Parts": parts})
    except BaseException:
        await _call("abort_multipart_upload", Key=key, UploadId=upload_id)
        raise


async def commit(path: str, content_type: str, chunk_count: int) -> int:
    """Publishes chunks 0..chunk_count-1 and returns the video size in bytes."""
    sizes = await _chunk_sizes(path)
    wanted = [_chunk_key(path, i) for i in range(chunk_count)]
    missing = [i for i, key in enumerate(wanted) if key not in sizes]
    if missing:
        raise ApiError(400, "chunks_missing", f"{len(missing)} chunk(s) were never uploaded", {"missing": missing[:20]})
    total = sum(sizes[key] for key in wanted)
    await _assemble(f"{VIDEO_PREFIX}/{path}", content_type, wanted, total)
    for key in sizes:  # includes any extra chunks beyond chunk_count
        try:
            await _call("delete_object", Key=key)
        except Exception:  # noqa: BLE001 - the video is saved; a leftover chunk only wastes space
            logger.warning("Could not delete the temporary chunk %s", key, exc_info=True)
    return total


async def read_range(path: str, offset: int, length: int) -> AsyncIterator[bytes]:
    try:
        response = await _call(
            "get_object", Key=f"{VIDEO_PREFIX}/{path}", Range=f"bytes={offset}-{offset + length - 1}"
        )
    except ClientError as exc:
        if _is_missing(exc):
            raise ApiError(404, "not_found", "Recording file not found") from None
        raise
    body = response["Body"]
    try:
        while chunk := await asyncio.to_thread(body.read, 1024 * 1024):
            yield chunk
    finally:
        body.close()


def image_blob_path(interviewer_id: str, interview_id: str, alert_id: str, content_type: str) -> str:
    extension = {"image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"}.get(content_type, "png")
    return f"{interviewer_id}/{interview_id}/{alert_id}.{extension}"


async def upload_image(path: str, data: bytes, content_type: str) -> str:
    """Stores a screenshot and returns its plain object URL (no signature) for the database."""
    key = f"{IMAGE_PREFIX}/{path}"
    await _call("put_object", Key=key, Body=data, ContentType=content_type)
    settings = get_settings()
    return f"{settings.aws_endpoint_url_s3.strip().rstrip('/')}/{settings.s3_bucket}/{quote(key)}"


def signed_image_url(path: str) -> str:
    """Temporary link that opens the private screenshot (made on demand, never stored)."""
    return _s3().generate_presigned_url(
        "get_object",
        Params={"Bucket": get_settings().s3_bucket, "Key": f"{IMAGE_PREFIX}/{path}"},
        ExpiresIn=get_settings().s3_url_expires_seconds,
    )


async def download_image(path: str) -> bytes:
    try:
        return await _read(f"{IMAGE_PREFIX}/{path}")
    except ClientError as exc:
        if _is_missing(exc):
            raise ApiError(404, "not_found", "Screenshot file not found") from None
        raise


# ================================================================================================
# OLD IMPLEMENTATION: Azure Blob Storage (replaced by S3 above, kept for reference)
# ================================================================================================
# """Interview recordings in Azure Blob Storage.
#
# The recorder uploads numbered chunks; each becomes an uncommitted block of one block blob, and
# ``commit`` publishes them in order, so a video is never visible half-written. Retrying a chunk
# with the same index just replaces that block."""
#
# import base64
# from collections.abc import AsyncIterator
#
# from azure.core.exceptions import ResourceExistsError, ResourceNotFoundError
# from azure.storage.blob import BlobBlock, ContentSettings
# from azure.storage.blob.aio import BlobServiceClient, ContainerClient
#
# from ..config import get_settings
# from ..errors import ApiError
#
# _service: BlobServiceClient | None = None
# _ready_containers: set[str] = set()
#
#
# def _container(name: str | None = None) -> ContainerClient:
#     global _service
#     settings = get_settings()
#     if not (settings.azure_storage_endpoint and settings.azure_storage_sas_token):
#         raise ApiError(503, "recording_storage_not_configured", "Recording storage is not configured")
#     if _service is None:
#         _service = BlobServiceClient(
#             account_url=settings.azure_storage_endpoint.strip(), credential=settings.azure_storage_sas_token.strip()
#         )
#     return _service.get_container_client(name or settings.azure_video_container)
#
#
# async def _ready_container(name: str | None = None) -> ContainerClient:
#     container = _container(name)
#     if container.container_name not in _ready_containers:
#         try:
#             await container.create_container()  # private by default
#         except ResourceExistsError:
#             pass
#         _ready_containers.add(container.container_name)
#     return container
#
#
# async def close() -> None:
#     global _service
#     if _service:
#         await _service.close()
#     _service = None
#     _ready_containers.clear()
#
#
# def blob_path(interviewer_id: str, interview_id: str, recording_id: str, content_type: str) -> str:
#     extension = "mp4" if content_type == "video/mp4" else "webm"
#     return f"{interviewer_id}/{interview_id}/{recording_id}.{extension}"
#
#
# def _block_id(index: int) -> str:
#     return base64.b64encode(f"{index:08d}".encode()).decode()
#
#
# async def stage_chunk(path: str, index: int, data: bytes) -> None:
#     blob = (await _ready_container()).get_blob_client(path)
#     await blob.stage_block(_block_id(index), data)
#
#
# async def commit(path: str, content_type: str, chunk_count: int) -> int:
#     """Publishes chunks 0..chunk_count-1 and returns the video size in bytes."""
#     blob = (await _ready_container()).get_blob_client(path)
#     try:
#         _, uncommitted = await blob.get_block_list("uncommitted")
#     except ResourceNotFoundError:
#         uncommitted = []
#     sizes = {block.id: block.size for block in uncommitted}
#     wanted = [_block_id(i) for i in range(chunk_count)]
#     missing = [i for i, block_id in enumerate(wanted) if block_id not in sizes]
#     if missing:
#         raise ApiError(400, "chunks_missing", f"{len(missing)} chunk(s) were never uploaded", {"missing": missing[:20]})
#     await blob.commit_block_list(
#         [BlobBlock(block_id=block_id) for block_id in wanted],
#         content_settings=ContentSettings(content_type=content_type),
#     )
#     return sum(sizes[block_id] for block_id in wanted)
#
#
# async def read_range(path: str, offset: int, length: int) -> AsyncIterator[bytes]:
#     blob = (await _ready_container()).get_blob_client(path)
#     try:
#         stream = await blob.download_blob(offset=offset, length=length)
#     except ResourceNotFoundError:
#         raise ApiError(404, "not_found", "Recording file not found") from None
#     async for chunk in stream.chunks():
#         yield chunk
#
#
# def image_blob_path(interviewer_id: str, interview_id: str, alert_id: str, content_type: str) -> str:
#     extension = {"image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"}.get(content_type, "png")
#     return f"{interviewer_id}/{interview_id}/{alert_id}.{extension}"
#
#
# async def upload_image(path: str, data: bytes, content_type: str) -> str:
#     """Stores a screenshot in the image container and returns its blob URL (no SAS token)."""
#     blob = (await _ready_container(get_settings().azure_image_container)).get_blob_client(path)
#     await blob.upload_blob(data, overwrite=True, content_settings=ContentSettings(content_type=content_type))
#     return blob.url.split("?", 1)[0]
#
#
# async def download_image(path: str) -> bytes:
#     blob = (await _ready_container(get_settings().azure_image_container)).get_blob_client(path)
#     try:
#         return await (await blob.download_blob()).readall()
#     except ResourceNotFoundError:
#         raise ApiError(404, "not_found", "Screenshot file not found") from None
