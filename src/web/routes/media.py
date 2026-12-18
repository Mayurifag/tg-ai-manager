import asyncio
from base64 import b64encode
import re
from urllib.parse import quote

from quart import (
    Blueprint,
    Response,
    abort,
    current_app,
    make_response,
    jsonify,
    redirect,
    request,
    stream_with_context,
)
from telethon.tl.types import DocumentAttributeFilename
from werkzeug.http import dump_options_header
from werkzeug.utils import secure_filename

from src.container import _get_tg_adapter, account_check, account_path
from src.adapters.telegram.media import MediaBusy, MediaTooLarge
from src.adapters.telegram.sticker_rpc import StickerError
from src.domain.errors import AccountChanged, TelegramUnavailable
from src.requests import BadRequest, query_values, require_int

from src.web.private_media import image_scope, private_media

media_bp = Blueprint("media", __name__)


@media_bp.errorhandler(MediaBusy)
async def media_busy(_error):
    return jsonify({"error": "Media is busy; try again"}), 503


@media_bp.errorhandler(MediaTooLarge)
async def media_too_large(_error):
    return jsonify({"error": "Media exceeds the in-memory preview limit"}), 413


INLINE_MEDIA_TYPES = {
    "image/jpeg",
    "image/png",
    "image/webp",
    "image/gif",
    "video/webm",
}


async def _media_response(chat_id: int, msg_id: int, size_type: str):
    content = await _get_tg_adapter().download_media(chat_id, msg_id, size_type)
    if not content:
        abort(404)
    if content.data is None:
        response = redirect(account_path(f"/media/stream/{chat_id}/{msg_id}"))
    else:
        response = await make_response(content.data)
        response.mimetype = (
            content.mime_type
            if content.mime_type in INLINE_MEDIA_TYPES
            else "application/octet-stream"
        )
        if response.mimetype == "application/octet-stream":
            response.headers["Content-Disposition"] = "attachment"
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@media_bp.route("/media/<int(signed=True):chat_id>/<int(signed=True):msg_id>")
async def get_message_media(chat_id: int, msg_id: int):
    return await _media_response(chat_id, msg_id, "preview")


@media_bp.route("/media/<int(signed=True):chat_id>/<int(signed=True):msg_id>/full")
async def get_message_media_full(chat_id: int, msg_id: int):
    return await _media_response(chat_id, msg_id, "full")


@media_bp.route("/media/<int(signed=True):chat_id>/<int(signed=True):msg_id>/poster")
async def get_message_media_poster(chat_id: int, msg_id: int):
    return await _media_response(chat_id, msg_id, "poster")


@media_bp.route("/media/stream/<int(signed=True):chat_id>/<int(signed=True):msg_id>")
@media_bp.get(
    "/media/sticker-source/<int(signed=True):chat_id>/<int:msg_id>/<int:doc_id>"
)
async def stream_document(chat_id: int, msg_id: int, doc_id: int | None = None):
    adapter = _get_tg_adapter()
    if doc_id is None:
        document = await adapter.get_stream_document(chat_id, msg_id)
    else:
        try:
            document = await adapter.get_sticker_source(chat_id, msg_id, doc_id)
        except StickerError as error:
            return jsonify(error=str(error)), 400
    if (
        not document
        or not isinstance(getattr(document, "size", None), int)
        or document.size < 0
    ):
        abort(404)
    size = document.size
    start, end = 0, size
    # Range is defined for GET, not HEAD. A HEAD response describes the full
    # document without opening a Telegram stream or occupying a stream slot.
    raw_range = request.headers.get("Range") if request.method == "GET" else None
    if raw_range:
        requested = request.range
        interval = None
        if (
            size
            and requested
            and requested.units == "bytes"
            and len(requested.ranges) == 1
        ):
            first, _ = requested.ranges[0]
            interval = (
                (max(0, size + first), size)
                if first < 0
                else requested.range_for_length(size)
            )
        if interval is None:
            response = await make_response("", 416)
            response.headers["Content-Range"] = f"bytes */{size}"
            response.headers["Cache-Control"] = "no-store"
            return response
        start, end = interval

    mime_type = getattr(document, "mime_type", "") or "application/octet-stream"
    response_mimetype = (
        mime_type
        if mime_type == "image/gif"
        or re.fullmatch(r"(?:video|audio)/[a-zA-Z0-9!#$&^_.+-]+", mime_type)
        else "application/octet-stream"
    )
    content_disposition = None
    if response_mimetype == "application/octet-stream":
        filename = next(
            (
                attr.file_name
                for attr in getattr(document, "attributes", [])
                if isinstance(attr, DocumentAttributeFilename)
            ),
            "file",
        )
        filename = (
            "".join(
                "_" if char in "/\\" else char
                for char in filename
                if 32 <= ord(char) != 127
            )
            or "file"
        )
        fallback = secure_filename(filename) or "file"
        content_disposition = (
            dump_options_header("attachment", {"filename": fallback})
            + "; filename*=UTF-8''"
            + quote(filename, safe="")
        )
    stream = (
        adapter.stream_document(chat_id, msg_id, document, start, end - start)
        if request.method == "GET"
        else None
    )
    try:
        # Quart's make_response accepts async generators, but not arbitrary
        # async iterators such as the lease that owns our stream capacity.
        response = Response(stream)
        response.status_code = 206 if raw_range else 200
        response.mimetype = response_mimetype
        if content_disposition:
            response.headers["Content-Disposition"] = content_disposition
        response.headers["Content-Length"] = str(end - start)
        response.headers["Accept-Ranges"] = "bytes"
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        if raw_range:
            response.headers["Content-Range"] = f"bytes {start}-{end - 1}/{size}"
        response.timeout = None
        return response
    except BaseException:
        if stream is not None:
            await stream.aclose()
        raise


@media_bp.get("/media/images/<any(avatar,custom_emoji):kind>")
async def visible_images(kind: str):
    try:
        raw = query_values({"ids"}).get("ids", "").split(",")
        if not 1 <= len(raw) <= 4 or len(set(raw)) != len(raw):
            raise BadRequest("Expected up to four distinct image IDs")
        ids = [require_int({"id": value}, "id") for value in raw]
        if any(
            str(i) != value or (kind == "custom_emoji" and i < 0)
            for i, value in zip(ids, raw, strict=True)
        ):
            raise BadRequest("Invalid image ID")
    except BadRequest as error:
        return jsonify(error=str(error)), 400
    adapter = _get_tg_adapter()
    check = account_check()
    scope = request.headers.get("X-Image-Scope")
    accept = request.headers.get("Accept")
    if (
        scope is not None or accept in {"image/*", "application/x-ndjson"}
    ) and scope != image_scope(adapter):
        raise AccountChanged()
    boundary = b"tg-visible-image-part"
    slots = current_app.extensions.get("visible_image_slots")
    if slots is None:
        slots = current_app.extensions["visible_image_slots"] = asyncio.Semaphore(12)

    async def part(image_id: int):
        async with slots:
            check()
            return await image_data(image_id)

    async def image_data(image_id: int):
        if kind == "avatar":
            data = await adapter.get_chat_avatar(image_id)
            mime = "image/jpeg"
        else:
            item = await adapter.get_custom_emoji_media(image_id)
            if (
                item
                and item.mime_type in INLINE_MEDIA_TYPES
                and item.mime_type.startswith("image/")
            ):
                data, mime = item.data, item.mime_type
            else:
                data, mime = None, None
        check()
        return data, mime

    if accept == "image/*" and len(ids) == 1:
        data, mime = await part(ids[0])
        if not data or not mime:
            abort(404)
        response = await private_media(data, mime)
        response.vary.update(("Accept", "X-Image-Scope"))
        return response
    if accept == "application/x-ndjson":
        dumps = current_app.json.dumps

        async def line(image_id):
            try:
                data, mime = await part(image_id)
                if not data:
                    return [str(image_id), "missing"]
                if len(data) > 72_000:
                    return [str(image_id), "single"]
                return [str(image_id), mime, b64encode(data).decode("ascii")]
            except MediaBusy, TelegramUnavailable, TimeoutError:
                return [str(image_id), "retry"]
            except MediaTooLarge:
                return [str(image_id), "missing"]

        @stream_with_context
        async def stream():
            tasks = [asyncio.create_task(line(i)) for i in ids]
            try:
                for task in asyncio.as_completed(tasks):
                    result = await task
                    check()
                    yield dumps(result) + "\n"
            except AccountChanged:
                return
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

        response = Response(stream(), mimetype="application/x-ndjson")
        response.headers["X-Accel-Buffering"] = "no"
        response.vary.add("Accept")
        return response

    async def image_part(image_id):
        data, mime = await part(image_id)
        if not data or not mime:
            return b""
        field = f'Content-Disposition: form-data; name="{image_id}"'.encode()
        if (len(data) > 512 * 1024 and len(ids) > 1) or boundary in data:
            return b"--" + boundary + b"\r\n" + field + b"\r\n\r\nsingle\r\n"
        return (
            b"--"
            + boundary
            + b"\r\n"
            + field
            + b'; filename="image"\r\nContent-Type: '
            + mime.encode()
            + b"\r\n\r\n"
            + data
            + b"\r\n"
        )

    tasks = [asyncio.create_task(image_part(i)) for i in ids]
    try:
        parts = await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    check()
    successful = []
    failure = None
    for part_result in parts:
        if isinstance(part_result, (MediaBusy, MediaTooLarge, TelegramUnavailable)):
            failure = part_result
        elif isinstance(part_result, BaseException):
            raise part_result
        else:
            successful.append(part_result)
    if failure and not any(successful):
        raise failure
    body = b"".join(successful) + b"--" + boundary + b"--\r\n"
    response = (
        await make_response(body)
        if failure
        else await private_media(body, "multipart/form-data")
    )
    response.content_type = "multipart/form-data; boundary=" + boundary.decode()
    response.vary.add("Accept")
    return response


@media_bp.route("/media/avatar/<int(signed=True):chat_id>")
async def get_avatar(chat_id: int):
    avatar = await _get_tg_adapter().get_chat_avatar(chat_id)
    if avatar:
        return await private_media(avatar, "image/jpeg")

    return "", 404


@media_bp.route("/media/custom_emoji/<int(signed=True):doc_id>")
async def get_custom_emoji(doc_id: int):
    # Direct access to adapter needed as this method is specific to media mixin
    adapter = _get_tg_adapter()
    if not adapter:
        return "", 404

    content = await adapter.get_custom_emoji_media(doc_id)
    if content and content.data is not None:
        return await private_media(
            content.data,
            content.mime_type
            if content.mime_type in INLINE_MEDIA_TYPES
            else "application/octet-stream",
        )

    return "", 404
