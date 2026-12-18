from dataclasses import dataclass, replace
from functools import partial

from telethon import functions as api, types as tl

from src.adapters.telegram.sticker_catalog import (
    FORMATS,
    StickerPack,
    belongs,
    matches_pack,
    pack_ref,
    require_owned,
    sticker_attr,
    sticker_ref,
)
from src.adapters.telegram.sticker_rpc import (
    FILE_REFERENCE_ERRORS,
    StickerError,
    Uncertain,
    rpc_error,
)
from src.adapters.telegram.sticker_video import clip_from_message, load_video_document


@dataclass(frozen=True)
class Replacement:
    destination: str
    destination_ids: frozenset[int]
    origin: str | None = None
    origin_ids: frozenset[int] = frozenset()


class StickerCopy:
    def __init__(self, catalog, media, rpc, edits):
        self.catalog = catalog
        self.media = media
        self.rpc = rpc
        self.edits = edits

    async def copy(self, op, entries, destination, title, slug, install, covered=None):
        covered = dict(covered or {})
        sources = {}
        for source, _ in entries:
            if source not in sources:
                sources[source] = await self.catalog.load(source)
        target = (
            require_owned(await self.catalog.load(destination)) if destination else None
        )
        hashes, failed = {}, []
        copied, duplicates = 0, 0
        for i, (source, doc_id) in enumerate(entries):
            if (source, doc_id) in covered:
                continue
            op.message = f"Copying sticker {i + 1} of {len(entries)}…"
            doc = sources[source].docs.get(doc_id)
            attr = doc and sticker_attr(doc)
            if not attr or attr.mask or doc.mime_type not in FORMATS:
                failed.append(
                    {
                        "id": str(doc_id),
                        "reason": "Sticker is missing or uses an unsupported format.",
                    }
                )
                continue
            try:
                candidates = (
                    [d for d in target.docs.values() if belongs(d, target.pack)]
                    if target
                    else []
                )
                match = next((d for d in candidates if d.id == doc_id), None)
                data = None
                if match is None:
                    data = await self.media.original(source, doc)
                    for candidate in candidates:
                        if candidate.size != doc.size:
                            continue
                        if await self.media.digest(
                            source, doc, hashes, data=data
                        ) == await self.media.digest(destination, candidate, hashes):
                            match = candidate
                            break
                if match:
                    covered[source, doc_id] = match.id
                    duplicates += 1
                    continue

                uploaded = await self._upload_sticker(op, doc, attr, data)
                emoji = (
                    "".join(dict.fromkeys(sources[source].emoji[doc_id]))
                    or attr.alt
                    or "🙂"
                )
                item = tl.InputStickerSetItem(sticker_ref(uploaded), emoji)
                before = set(target.docs) if target else set()
                target = await self._write_destination(
                    op, item, target, before, title=title, slug=slug
                )
                destination = str(target.pack.id)
                self.catalog.remember(destination, target)
                op.result.update(destination=destination, slug=target.pack.short_name)
                match = await self._added_document(
                    target, before | {doc_id}, uploaded.id, doc.mime_type, data
                )
                if not match:
                    raise Uncertain(
                        "Telegram returned a pack, but the independent copy could not be verified. The original was not uninstalled."
                    )
                covered[source, doc_id] = match.id
                copied += 1
            except (StickerError, *FILE_REFERENCE_ERRORS) as error:
                reason = str(
                    rpc_error(error)
                    if isinstance(error, FILE_REFERENCE_ERRORS)
                    else error
                )
                failed.append({"id": str(doc_id), "reason": reason})
                op.result.update(
                    copied=copied,
                    duplicates=duplicates,
                    failures=failed,
                    remaining=len(entries) - i - 1,
                )
                if isinstance(error, Uncertain):
                    raise
                op.retry = dict(
                    entries=entries,
                    destination=destination,
                    title=title,
                    slug=slug,
                    install=install,
                    covered=covered,
                )
                raise StickerError(
                    "Copy stopped. The original was not uninstalled. " + reason
                ) from error

        op.result.update(copied=copied, duplicates=duplicates, failures=failed)
        if not target:
            raise StickerError("No supported stickers were copied.")
        destination = str(target.pack.id)
        op.result.update(destination=destination, slug=target.pack.short_name)
        try:
            fresh = await self.catalog.load(destination)
        except StickerError as error:
            raise Uncertain(
                "Could not recheck the destination after copying. The original was not uninstalled."
            ) from error
        verified = {d.id for d in fresh.docs.values() if belongs(d, fresh.pack)}
        if not set(covered.values()) <= verified:
            raise Uncertain(
                "The destination changed and not all stickers can be verified. The original was not uninstalled."
            )
        if failed:
            raise StickerError(
                "Some stickers could not be copied. The original was not uninstalled."
            )
        replacement = Replacement(destination, frozenset(covered.values()))
        if len(sources) == 1:
            origin, original = next(iter(sources.items()))
            if isinstance(original, StickerPack) and origin != destination:
                origin_ids = frozenset(
                    doc_id for source, doc_id in covered if source == origin
                )
                if origin_ids and self._has_pack_contents(original, origin_ids):
                    replacement = Replacement(
                        destination, replacement.destination_ids, origin, origin_ids
                    )
        if install:
            await self._install_copy(op, replacement, fresh.pack)
        else:
            install = any(p.id == fresh.pack.id for p in await self.catalog.installed())
        await self._complete_copy(op, replacement, install)
        op.message = (
            f"Copied {copied}. {duplicates} exact duplicates already covered."
            + (
                " Destination is installed."
                if install
                else " Destination is not installed."
            )
        )

    async def create_from_video(
        self,
        media,
        op,
        chat_id,
        message_id,
        document_id,
        start,
        duration,
        emoji,
        destination,
        title,
        slug,
        remember_sticker,
        auto_install,
        replace_id=None,
    ):
        target = (
            require_owned(await self.catalog.load(destination)) if destination else None
        )
        original = None
        keywords = None
        if replace_id is not None:
            if target is None:
                raise StickerError("Select a pack to replace a video sticker.")
            original = target.docs.get(replace_id)
            attr = original and sticker_attr(original)
            if (
                not original
                or original.mime_type != "video/webm"
                or not attr
                or not matches_pack(attr, target.pack)
            ):
                raise StickerError(
                    "This video sticker is no longer in the selected pack."
                )
            emoji = "".join(dict.fromkeys(target.emoji.get(replace_id, ()))) or attr.alt
            keywords = ",".join(target.keywords.get(replace_id, ())) or None
        data, dimensions, _ = await clip_from_message(
            media, op, chat_id, message_id, document_id, start, duration
        )
        op.message = "Uploading the video sticker to Telegram…"
        uploaded = await self._upload_document(
            op, "video/webm", [dimensions], emoji, data
        )
        item = tl.InputStickerSetItem(sticker_ref(uploaded), emoji, keywords=keywords)
        prior_order = list(target.docs) if target else []
        before = set(prior_order)
        op.message = "Saving the sticker to the pack…"

        target = await self._write_destination(
            op,
            item,
            target,
            before,
            title=title,
            slug=slug,
            guard_source=partial(
                load_video_document, media, chat_id, message_id, document_id
            ),
            original=original,
        )
        destination = str(target.pack.id)
        self.catalog.remember(destination, target)
        added = await self._added_document(
            target, before, uploaded.id, "video/webm", data
        )
        if not added or (
            original
            and [added.id if i == original.id else i for i in prior_order]
            != list(target.docs)
        ):
            raise Uncertain(
                "Could not verify the new video sticker. Check the pack in Telegram before trying again."
            )
        op.result.update(destination=destination, slug=target.pack.short_name)
        op.message = (
            f"Video sticker replaced in {target.pack.title}."
            if original
            else f"Video sticker saved to {target.pack.title}."
        )
        await remember_sticker(op, destination, added.id)
        if original:
            cleanup = replace(op, kind="edit", result={})
            try:
                await self.edits.edit(cleanup, "forget", [("recent", original.id)])
            except StickerError:
                op.message += (
                    " Could not confirm removal of the old sticker from Recent."
                )
        if auto_install:
            saved_message = op.message
            op.message = f"{saved_message} Checking your sticker picker…"
            try:
                await self.edits.ensure_installed(op, target.pack)
            except StickerError as error:
                op.message = f"{saved_message} Could not confirm the pack is in your sticker picker. {error}"
            else:
                op.message = f"{saved_message} The pack is in your sticker picker."
                if archived := op.result.get("archived"):
                    op.message += f" Telegram archived {len(archived)} other pack(s)."

    async def _added_document(self, target, excluded, uploaded_id, mime_type, data):
        candidates = [
            doc
            for doc in target.docs.values()
            if doc.id not in excluded
            and belongs(doc, target.pack)
            and doc.mime_type == mime_type
        ]
        if match := next((doc for doc in candidates if doc.id == uploaded_id), None):
            return match
        for doc in candidates:
            if doc.size == len(data):
                try:
                    if await self.media.original(str(target.pack.id), doc) == data:
                        return doc
                except StickerError:
                    continue
        return None

    async def _upload_sticker(self, op, doc, attr, data):
        attributes = [
            a
            for a in doc.attributes
            if isinstance(
                a,
                (
                    tl.DocumentAttributeImageSize,
                    tl.DocumentAttributeVideo,
                    tl.DocumentAttributeAnimated,
                ),
            )
        ]
        return await self._upload_document(
            op, doc.mime_type, attributes, attr.alt, data
        )

    async def _upload_document(self, op, mime_type, attributes, emoji, data):
        filename = f"sticker.{FORMATS[mime_type]}"
        attributes = [
            *attributes,
            tl.DocumentAttributeFilename(filename),
            tl.DocumentAttributeSticker(emoji, tl.InputStickerSetEmpty()),
        ]
        upload = await self.rpc.upload_bytes(op, data, filename)
        result = await self.rpc.write(
            op,
            api.messages.UploadMediaRequest(
                tl.InputPeerSelf(),
                tl.InputMediaUploadedDocument(
                    upload, mime_type, attributes, force_file=True
                ),
            ),
        )
        document = getattr(result, "document", None)
        if not isinstance(document, tl.Document):
            raise StickerError("Telegram did not return an uploaded sticker document.")
        return document

    async def _write_destination(
        self, op, item, target, before, *, title, slug, guard_source=None, original=None
    ):
        ref = pack_ref(target.pack) if target else tl.InputStickerSetShortName(slug)

        async def verify_outcome():
            result = await self.catalog.load_pack(ref)
            # A new attributable document might have a different ID. The caller
            # verifies its bytes after leaving the shared write worker.
            if result.pack.creator and any(
                d.id not in before and belongs(d, result.pack)
                for d in result.docs.values()
            ):
                return result
            return None

        async def guard():
            if target:
                current = await self.catalog.load_pack(ref)
                require_owned(current)
                if list(current.docs) != list(target.docs) or (
                    original
                    and (
                        current.emoji.get(original.id) != target.emoji.get(original.id)
                        or current.keywords.get(original.id)
                        != target.keywords.get(original.id)
                    )
                ):
                    raise StickerError(
                        "The destination changed in Telegram. Refresh before retrying."
                    )
            if guard_source:
                await guard_source()

        if original:
            request = api.stickers.ReplaceStickerRequest(sticker_ref(original), item)
        elif target:
            request = api.stickers.AddStickerToSetRequest(ref, item)
        else:
            request = api.stickers.CreateStickerSetRequest(
                tl.InputUserSelf(), title, slug, [item]
            )
        result = await self.rpc.write(
            op,
            request,
            reconcile=verify_outcome,
            guard=guard if target or guard_source else None,
        )
        if isinstance(result, tl.messages.StickerSet):
            result = StickerPack.from_result(result)
        if not isinstance(result, StickerPack):
            raise Uncertain(
                "Telegram did not return the destination pack. Check it before trying again."
            )
        if not result.pack.creator:
            raise Uncertain(
                "Could not confirm ownership of the destination. Check the pack before trying again."
            )
        return result

    async def _install_copy(self, op, replacement, pack):
        try:
            await self.edits.ensure_installed(op, pack)
        except Uncertain:
            raise
        except StickerError as error:
            await self._complete_copy(op, replacement, installed=False)
            raise StickerError(
                "All stickers are covered, but installation failed. The original was not uninstalled. "
                + str(error)
            ) from error

    async def _complete_copy(self, op, replacement, installed):
        destination, origin = replacement.destination, replacement.origin
        op.replacement = replacement
        op.result.update(
            destination=destination,
            slug=self.catalog.known_pack(destination).short_name,
            can_install=not installed,
        )
        if (
            installed
            and origin
            and any(str(p.id) == origin for p in await self.catalog.installed())
        ):
            try:
                original = await self.catalog.load(origin)
            except StickerError:
                return
            if self._has_pack_contents(original, replacement.origin_ids):
                op.result["uninstall_original"] = {
                    "name": original.pack.title,
                    "count": original.pack.count,
                }

    async def _verified_replacement(self, replacement):
        target = await self.catalog.load(replacement.destination)
        require_owned(target)
        if not replacement.destination_ids <= {
            d.id for d in target.docs.values() if belongs(d, target.pack)
        }:
            raise StickerError(
                "The destination changed. The original was not uninstalled."
            )
        return target

    @staticmethod
    def _has_pack_contents(collection, ids):
        return collection.pack.count == len(ids) and collection.docs.keys() == ids

    async def finish(self, op, replacement, uninstall):
        if uninstall:
            origin = replacement.origin
            if not origin:
                raise StickerError("No original pack is eligible for uninstall.")

            async def guard():
                target = await self._verified_replacement(replacement)
                if not any(
                    p.id == target.pack.id for p in await self.catalog.installed()
                ):
                    raise StickerError(
                        "The destination is not installed. The original was not uninstalled."
                    )
                if not self._has_pack_contents(
                    await self.catalog.load(origin), replacement.origin_ids
                ):
                    raise StickerError(
                        "The original pack changed after the copy. It was not uninstalled."
                    )

            await self.edits.uninstall(op, [origin], guard=guard)
        else:
            target = await self._verified_replacement(replacement)
            await self._install_copy(op, replacement, target.pack)
            await self._complete_copy(op, replacement, True)
            op.message = "Destination installed. The original was not uninstalled."
