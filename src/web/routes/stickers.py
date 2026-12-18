import re
import sqlite3
from base64 import b64encode
from contextlib import aclosing

from quart import (
    Blueprint,
    Response,
    abort,
    current_app,
    jsonify,
    render_template,
    request,
)
from telethon import types as tl

from src.adapters.telegram.media import MediaBusy, MediaTooLarge
from src.adapters.telegram.sticker_catalog import LISTS, sticker_attr
from src.adapters.telegram.sticker_rpc import StickerError, StickerReadUnavailable
from src.container import _get_tg_adapter, account_path, get_account, get_user_repo
from src.domain.errors import AccountChanged
from src.requests import (
    BadRequest,
    require_account_token,
    require_int,
    validate_reaction,
)
from src.web.private_media import private_media

stickers_bp = Blueprint("stickers", __name__)
PACK_ID = re.compile(r"[1-9][0-9]{0,18}")
SLUG = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")


def workspace():
    adapter = _get_tg_adapter()
    if request.path.startswith(account_path("/api/")):
        require_account_token(adapter)
    service = adapter.stickers
    service.check()
    return service


def pack_id(value):
    if (
        not isinstance(value, str)
        or not PACK_ID.fullmatch(value)
        or int(value) >= 2**63
    ):
        raise StickerError("Invalid pack or sticker ID.")
    return value


def source_id(value):
    return value if value in ("favorites", "recent") else pack_id(value)


def list_of(values, parse, limit):
    if not isinstance(values, list) or not 0 < len(values) <= limit:
        raise StickerError(f"Select between 1 and {limit} items.")
    return list(dict.fromkeys(parse(value) for value in values))


def entry(value):
    if not isinstance(value, list) or len(value) != 2:
        raise StickerError("Invalid sticker selection.")
    return source_id(value[0]), int(pack_id(value[1]))


def title(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 64:
        raise StickerError("Enter a pack title with 1–64 characters.")
    return value.strip()


def pack_destination(body):
    destination = body.get("destination")
    if destination is not None:
        return dict(destination=pack_id(destination), title=None, slug=None)
    name, slug = title(body.get("title")), body.get("slug")
    if not isinstance(slug, str) or not SLUG.fullmatch(slug) or "__" in slug:
        raise StickerError(
            "Use 1–64 English letters, digits or underscores for the link. Start with a letter and avoid double underscores."
        )
    return dict(destination=None, title=name, slug=slug)


def parse_operation(body):
    kind = body.get("kind")
    if kind in ("scan", "uninstall"):
        return kind, {
            "sources": list_of(
                body.get("sources"), pack_id, 250 if kind == "scan" else 1000
            )
        }
    if kind == "install":
        return kind, {"source": pack_id(body.get("source"))}
    if kind == "rename":
        return kind, {
            "source": pack_id(body.get("source")),
            "title": title(body.get("title")),
        }
    if kind == "reorder":
        source = body.get("source")
        if source != "installed":
            source = pack_id(source)
        before = list_of(body.get("before"), lambda value: int(pack_id(value)), 1000)
        order = list_of(body.get("order"), lambda value: int(pack_id(value)), 1000)
        moved = int(pack_id(body.get("moved")))
        if set(before) != set(order) or moved not in before:
            raise StickerError("Submit the complete order with the same items.")
        return kind, dict(source=source, before=before, order=order, moved=moved)
    if kind in ("copy", "edit"):
        entries = list_of(body.get("entries"), entry, 1000)
        if kind == "edit":
            action = body.get("action")
            if action not in ("favorite", "unfavorite", "forget", "remove") or any(
                (action == "unfavorite" and source != "favorites")
                or (action == "forget" and source != "recent")
                or (action == "remove" and source in LISTS)
                for source, _ in entries
            ):
                raise StickerError(
                    "This action is not allowed for the selected stickers."
                )
            return kind, dict(action=action, entries=entries)
        return kind, dict(
            entries=entries,
            install=body.get("install") is True,
            **pack_destination(body),
        )
    raise StickerError("Unknown sticker action.")


@stickers_bp.errorhandler(StickerError)
async def invalid_action(error):
    return jsonify(error=str(error)), 400


@stickers_bp.errorhandler(StickerReadUnavailable)
async def unavailable_artwork(error):
    if error.retry_after is not None:
        return jsonify(error=str(error)), 429, {"Retry-After": str(error.retry_after)}
    return jsonify(error=str(error)), 503


@stickers_bp.errorhandler(MediaBusy)
@stickers_bp.errorhandler(MediaTooLarge)
@stickers_bp.errorhandler(OSError)
async def media_unavailable(_error):
    return jsonify(error="Sticker media is unavailable. Refresh and try again."), 503


@stickers_bp.get("/stickers")
async def page():
    service = workspace()
    service.prefetch()
    return await render_template(
        "stickers/workspace.html.j2", pack_preview=service.cached_summaries()
    )


@stickers_bp.get("/api/stickers/packs")
async def packs():
    return jsonify(await workspace().summaries())


@stickers_bp.get("/api/stickers/dialog/<int(signed=True):chat_id>/destinations")
async def video_destinations(chat_id):
    service = workspace()
    repo, user_id = get_user_repo(), get_account().account_id
    preferred = await repo.chat_sticker_pack(user_id, chat_id)
    target = None
    if "message_id" in request.args or "document_id" in request.args:
        try:
            msg_id = require_int({"msg_id": request.args.get("message_id")}, "msg_id")
        except BadRequest as error:
            raise StickerError("Invalid video message ID.") from error
        target = await repo.video_sticker_target(
            user_id,
            chat_id,
            msg_id,
            int(pack_id(request.args.get("document_id"))),
        )
    return jsonify(packs=await service.summaries(), preferred=preferred, target=target)


@stickers_bp.get(
    "/api/stickers/message/<int(signed=True):chat_id>/<int(signed=True):msg_id>"
)
async def message_pack(chat_id, msg_id):
    service = workspace()
    document = await _get_tg_adapter().get_stream_document(chat_id, msg_id)
    attribute = sticker_attr(document) if document else None
    reference = getattr(attribute, "stickerset", None)
    if not isinstance(reference, (tl.InputStickerSetID, tl.InputStickerSetShortName)):
        return jsonify(error="This sticker has no pack."), 404
    return jsonify(await service.preview(reference))


def video_clip(body, chat_id, msg_id):
    if not isinstance(body, dict):
        raise StickerError("Invalid video sticker request.")
    start, duration = body.get("start"), body.get("duration")
    if (
        not isinstance(start, (int, float))
        or isinstance(start, bool)
        or not 0 <= start <= 86400
    ):
        raise StickerError("Enter a start time from 0 to 86,400 seconds.")
    if (
        not isinstance(duration, (int, float))
        or isinstance(duration, bool)
        or not 0.1 <= duration <= 3
    ):
        raise StickerError("Enter a clip length from 0.1 to 3 seconds.")
    return dict(
        chat_id=chat_id,
        message_id=msg_id,
        document_id=int(pack_id(body.get("document_id"))),
        start=start,
        duration=duration,
    )


@stickers_bp.post(
    "/api/stickers/message/<int(signed=True):chat_id>/<int:msg_id>/video/preview"
)
async def video_preview(chat_id, msg_id):
    service = workspace()
    clip = video_clip(await request.get_json(silent=True), chat_id, msg_id)
    data, seconds = await service.video_preview(**clip)
    return current_app.response_class(
        data,
        mimetype="video/webm",
        headers={"Cache-Control": "no-store", "X-Source-Duration": str(seconds)},
    )


@stickers_bp.post(
    "/api/stickers/message/<int(signed=True):chat_id>/<int:msg_id>/video",
    defaults={"replace": False},
)
@stickers_bp.post(
    "/api/stickers/message/<int(signed=True):chat_id>/<int:msg_id>/video/replace",
    defaults={"replace": True},
)
async def video_sticker(chat_id, msg_id, replace):
    service = workspace()
    body = await request.get_json(silent=True)
    clip = video_clip(body, chat_id, msg_id)
    if replace:
        settings = dict(
            destination=pack_id(body.get("destination")),
            replace_id=int(pack_id(body.get("sticker_id"))),
            title=None,
            slug=None,
            emoji=None,
        )
    else:
        emoji = body.get("emoji")
        try:
            emoji = validate_reaction(emoji.strip() if isinstance(emoji, str) else None)
        except BadRequest as error:
            raise StickerError("Enter one emoji for the sticker.") from error
        if emoji.isascii():
            raise StickerError("Enter one emoji for the sticker.")
        settings = dict(emoji=emoji, **pack_destination(body))
    repo, user_id = get_user_repo(), get_account().account_id
    user = await repo.get_user(user_id)
    if user is None:
        raise AccountChanged()

    async def remember_sticker(op, destination, sticker_id):
        try:
            await repo.remember_video_sticker(
                user_id,
                chat_id,
                msg_id,
                clip["document_id"],
                destination,
                sticker_id,
                clip["start"],
                clip["duration"],
            )
        except sqlite3.Error:
            op.message += " Could not remember the sticker for this video."

    operation = service.start(
        "video",
        dict(
            **clip,
            remember_sticker=remember_sticker,
            auto_install=user.auto_install_video_packs,
            **settings,
        ),
    )
    return jsonify(id=operation), 202


@stickers_bp.get("/api/stickers/pack/<slug>")
async def pack_by_slug(slug):
    if not SLUG.fullmatch(slug):
        abort(404)
    return jsonify(await workspace().preview(tl.InputStickerSetShortName(slug)))


@stickers_bp.get("/api/stickers/items/<source>")
async def items(source):
    return jsonify(await workspace().items(source_id(source)))


@stickers_bp.post("/api/stickers/art/grid")
async def grid_art():
    service = workspace()
    entries = list_of(await request.get_json(silent=True), entry, 1000)
    dumps = current_app.json.dumps

    async def stream():
        try:
            async with aclosing(service.grid_artwork(entries)) as results:
                async for source, doc_id, image, retry_after in results:
                    data = b64encode(image.data).decode() if image else None
                    yield dumps([f"{source}/{doc_id}", data, retry_after]) + "\n"
        except AccountChanged:
            return

    response = Response(stream(), mimetype="application/x-ndjson")
    response.headers["X-Accel-Buffering"] = "no"
    # The Telegram deadlines apply per lookup or download, not to the batch.
    response.timeout = None
    return response


@stickers_bp.get("/api/stickers/art/<source>/<sticker>/<mode>")
@stickers_bp.get(
    "/api/stickers/art/<source>/display", defaults={"sticker": None, "mode": "display"}
)
async def art(source, sticker, mode):
    if mode not in ("thumb", "full", "display"):
        abort(404)
    service = workspace()
    source, doc_id = (
        (pack_id(source), None)
        if sticker is None
        else (source_id(source), int(pack_id(sticker)))
    )
    item = await service.artwork(source, doc_id, mode)
    if not item:
        abort(404)
    response = await private_media(item.data, item.mime_type)
    response.vary.add("X-Account-Token")
    return response


@stickers_bp.post("/api/stickers/operations")
async def create_operation():
    service = workspace()
    body = await request.get_json(silent=True)
    if not isinstance(body, dict):
        raise StickerError("Expected a sticker action.")
    kind, args = parse_operation(body)
    return jsonify(id=service.start(kind, args)), 202


@stickers_bp.get("/api/stickers/operations/<op_id>")
async def operation_status(op_id):
    op = workspace().operation(op_id)
    if not op:
        return jsonify(
            error="This sticker operation expired. Refresh to check Telegram’s current state."
        ), 404
    return jsonify(op.snapshot())


@stickers_bp.post("/api/stickers/operations/<op_id>/<action>")
async def update_operation(op_id, action):
    service = workspace()
    op = service.operation(op_id)
    if not op:
        return jsonify(
            error="This sticker operation expired. Refresh to check Telegram’s current state."
        ), 404
    if action == "cancel" and op.kind == "scan" and op.state == "running":
        op.cancel_requested = True
        op.message = "Canceling scan…"
        return jsonify(op.snapshot())
    if action == "retry" and op.retry and op.state != "running":
        next_id = service.start(op.kind, op.retry)
        op.retry = None
        return jsonify(id=next_id), 202
    follow_up = {"uninstall": "uninstall_original", "install": "can_install"}.get(
        action
    )
    if (
        follow_up
        and op.state != "running"
        and op.replacement
        and op.result.get(follow_up)
    ):
        next_id = service.start(
            "finish_copy",
            {"replacement": op.replacement, "uninstall": action == "uninstall"},
        )
        op.replacement = None
        del op.result[follow_up]
        return jsonify(id=next_id), 202
    raise StickerError("This follow-up is no longer available.")
