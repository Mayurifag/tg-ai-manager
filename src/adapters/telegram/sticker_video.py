import asyncio
import json
import math
import os
from contextlib import aclosing, suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from telethon import errors, functions as api, types as tl, utils
from telethon.tl import patched

from src.adapters.telegram.media import MediaBusy, message_media_protected
from src.adapters.telegram.query_errors import unavailable
from src.adapters.telegram.sticker_catalog import sticker_attr
from src.adapters.telegram.sticker_rpc import StickerError

MAX_SOURCE_BYTES = 64 * 1024 * 1024
MAX_VIDEO_STICKER_BYTES = 256 * 1024
SOURCE_FORMATS = "mov,matroska,avi,mpegts,mpeg,flv,ogg"


async def run_video_tool(tool, *args, capture=False):
    try:
        process = await asyncio.create_subprocess_exec(
            tool,
            *args,
            env={"PATH": os.environ.get("PATH", os.defpath)},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE if capture else asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError as error:
        raise StickerError("Video stickers require FFmpeg and ffprobe.") from error
    try:
        output, _ = await process.communicate()
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
    if process.returncode != 0:
        raise StickerError(
            "Could not encode this clip. Check the start time and video format."
        )
    return output


async def encode_video_sticker(
    source, output, start, duration, *, round_video=False, preview=False
):
    info = json.loads(
        await run_video_tool(
            "ffprobe",
            "-v",
            "error",
            "-protocol_whitelist",
            "file",
            "-format_whitelist",
            SOURCE_FORMATS,
            "-select_streams",
            "V:0",
            "-show_entries",
            "stream=codec_name:stream_tags=alpha_mode:format=duration",
            "-of",
            "json",
            str(source),
            capture=True,
        )
    )
    streams = info.get("streams", [])
    seconds = None
    if preview:
        try:
            seconds = float(info["format"]["duration"])
        except KeyError, ValueError, TypeError:
            pass
        if seconds is None or not math.isfinite(seconds) or seconds <= 0:
            raise StickerError("Could not read the source video’s duration.")
    edge = 256 if preview else 512
    scale = (
        f"fps=24,scale=w='if(gte(dar,1),{edge},max(2,2*trunc({edge // 2}*dar)))':"
        f"h='if(gte(dar,1),max(2,2*trunc({edge // 2}/dar)),{edge})',setsar=1"
    )
    decoder = []
    if streams:
        codec = streams[0].get("codec_name")
        if codec in ("vp8", "vp9") and any(
            k.lower() == "alpha_mode" and v == "1"
            for k, v in streams[0].get("tags", {}).items()
        ):
            decoder = ["-c:v", "libvpx-vp9" if codec == "vp9" else "libvpx"]
    if round_video:
        matte = (
            "crop='min(iw,ih)':'min(iw,ih)',"
            + scale
            + ",format=yuva420p,split[color][mask];"
            "[mask]alphaextract,geq=lum='p(X,Y)*clip(W/2-hypot(X+0.5-W/2,Y+0.5-H/2)+0.5,0,1)'[alpha];"
            "[color][alpha]alphamerge"
        )
    else:
        matte = (
            scale + ",format=rgba,split=3[color][mask][original];"
            "[mask]format=gbrp,lutrgb=r='gte(val,245)*255':g='gte(val,245)*255':b='gte(val,245)*255',"
            "format=gray,lut=y='gte(val,254)*255',pad=iw+2:ih+2:1:1:white,"
            "floodfill=x=0:y=0:s0=-1:d0=128,crop=iw-2:ih-2:1:1,"
            "lut=y='if(eq(val,128),0,255)'[edge];"
            "[original]alphaextract[a];[a][edge]blend=all_mode=darken[alpha];"
            "[color][alpha]alphamerge"
        )
    for quality in ("40",) if preview else ("33", "43", "55"):
        await run_video_tool(
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
            "-protocol_whitelist",
            "file",
            "-format_whitelist",
            SOURCE_FORMATS,
            "-threads",
            "2",
            "-max_pixels",
            "16777216",
            "-ss",
            f"{start:.6f}",
            *decoder,
            "-i",
            str(source),
            "-t",
            f"{duration:.6f}",
            "-map",
            "0:V:0",
            "-map_metadata",
            "-1",
            "-map_chapters",
            "-1",
            "-filter_threads",
            "1",
            "-vf",
            matte,
            "-c:v",
            "libvpx-vp9",
            "-pix_fmt",
            "yuva420p",
            "-threads",
            "2",
            "-deadline",
            "realtime" if preview else "good",
            "-cpu-used",
            "4",
            "-b:v",
            "384k" if preview else "0",
            "-crf",
            quality,
            *([] if preview else ["-fs", "1048576"]),
            "-f",
            "webm",
            str(output),
        )
        if preview or output.stat().st_size <= MAX_VIDEO_STICKER_BYTES:
            break
    else:
        raise StickerError(
            "The clip exceeds Telegram’s 256 KiB sticker limit. Choose a shorter clip."
        )

    details = json.loads(
        await run_video_tool(
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_name,width,height:format=duration",
            "-of",
            "json",
            str(output),
            capture=True,
        )
    )
    streams = details.get("streams", [])
    length = float(details.get("format", {}).get("duration", 0))
    if len(streams) != 1 or not 0 < length <= 3:
        raise StickerError("The selected time does not contain a valid video clip.")
    stream = streams[0]
    width, height = stream["width"], stream["height"]
    if stream["codec_name"] != "vp9" or max(width, height) != edge:
        raise StickerError("Could not encode the video in Telegram’s sticker format.")
    return (
        output.read_bytes(),
        tl.DocumentAttributeVideo(length, width, height, nosound=True),
        seconds,
    )


async def load_video_document(media, chat_id, message_id, document_id):
    try:
        async with asyncio.timeout(20):
            message = await media._message(chat_id, message_id, refresh=True)
            return await _check_video_source(media, message, chat_id, document_id)
    except (LookupError, MediaBusy, OSError, ValueError, errors.RPCError) as error:
        raise unavailable(error) from error


async def _check_video_source(media, message, chat_id, document_id):
    if not isinstance(message, patched.Message) or message.chat_id != chat_id:
        raise StickerError("This video message is no longer available.")
    if message_media_protected(message):
        raise StickerError(
            "Protected or disappearing videos cannot be made into stickers."
        )
    attachment = message.media
    if not isinstance(attachment, tl.MessageMediaDocument):
        raise StickerError("This message does not contain a video.")
    document = attachment.document
    if not isinstance(document, tl.Document) or document.id != document_id:
        raise StickerError("The video message changed. Refresh and try again.")
    if sticker_attr(document) or not (
        document.mime_type.startswith("video/")
        or any(isinstance(a, tl.DocumentAttributeVideo) for a in document.attributes)
    ):
        raise StickerError("This message does not contain a supported video.")
    if not 0 < document.size <= MAX_SOURCE_BYTES:
        raise StickerError("Choose a video no larger than 64 MiB.")
    if isinstance(message.peer_id, tl.PeerUser):
        user = utils.get_input_user(await message.get_input_chat())
        if not isinstance(user, tl.InputUserSelf):
            result = await media.client(api.users.GetFullUserRequest(user))
            if (
                result.full_user.noforwards_my_enabled
                or result.full_user.noforwards_peer_enabled
            ):
                raise StickerError("This private chat does not allow saving media.")
    else:
        chat = await message.get_chat()
        if not isinstance(chat, (tl.Chat, tl.Channel)) or getattr(chat, "min", False):
            raise StickerError("Cannot confirm this chat allows saving media.")
        if chat.noforwards:
            raise StickerError("This chat does not allow saving media.")
    return document


async def clip_from_message(
    media, op, chat_id, message_id, document_id, start, duration
):
    with TemporaryDirectory(prefix="telegram-video-sticker-") as directory:
        source = Path(directory) / "source"
        op.message = "Downloading the chat video…"
        try:
            document = await load_video_document(
                media, chat_id, message_id, document_id
            )
            async with aclosing(
                media.open_document_stream(
                    chat_id, message_id, document, 0, document.size
                )
            ) as stream:
                with source.open("wb") as file:
                    async for chunk in stream:
                        file.write(chunk)
        except (MediaBusy, OSError, ValueError, errors.RPCError) as error:
            raise unavailable(error) from error

        op.message = "Encoding the video sticker…"
        try:
            async with asyncio.timeout(45):
                clip = await encode_video_sticker(
                    source,
                    Path(directory) / "sticker.webm",
                    start,
                    duration,
                    preview=op.kind == "preview",
                    round_video=any(
                        isinstance(a, tl.DocumentAttributeVideo) and a.round_message
                        for a in document.attributes
                    ),
                )
        except TimeoutError as error:
            raise StickerError(
                "Encoding took too long. Choose a shorter or smaller video."
            ) from error
        await load_video_document(media, chat_id, message_id, document_id)
        return clip
