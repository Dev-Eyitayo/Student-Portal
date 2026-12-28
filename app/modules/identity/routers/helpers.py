"""Shared request parsing helpers for Identity routers."""

import json

from fastapi import HTTPException, Request, status
from pydantic import BaseModel, ValidationError
from starlette.datastructures import UploadFile as StarletteUploadFile


async def _parse_json_or_multipart[TModel: BaseModel](
    request: Request,
    schema_cls: type[TModel],
    file_fields: tuple[str, ...],
) -> tuple[TModel, dict[str, tuple[str, bytes]]]:
    content_type = (request.headers.get("content-type") or "").lower()
    if "multipart/form-data" not in content_type:
        try:
            body = await request.json()
            return schema_cls.model_validate(body), {}
        except ValidationError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=exc.errors(),
            ) from exc
        except Exception:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Please send a valid JSON or multipart form request.",
            ) from None

    form = await request.form()
    payload_raw = form.get("payload")
    data: dict[str, object] = {}
    if isinstance(payload_raw, str) and payload_raw.strip():
        try:
            parsed = json.loads(payload_raw)
            if isinstance(parsed, dict):
                data.update(parsed)
        except json.JSONDecodeError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="The multipart payload field must contain valid JSON.",
            ) from None

    for key, value in form.multi_items():
        if key == "payload" or key in file_fields:
            continue
        if isinstance(value, str):
            data[key] = value

    uploads: dict[str, tuple[str, bytes]] = {}
    for field in file_fields:
        item = form.get(field)
        if isinstance(item, StarletteUploadFile) and item.filename:
            raw_bytes = await item.read()
            if raw_bytes:
                uploads[field] = (item.content_type or "", raw_bytes)

    try:
        return schema_cls.model_validate(data), uploads
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=exc.errors(),
        ) from exc


