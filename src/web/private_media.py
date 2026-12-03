import hashlib

from quart import make_response, request


def image_scope(adapter):
    return hashlib.sha256(adapter.account_token.encode()).hexdigest()[:32]


async def private_media(data: bytes, mime: str):
    tag = hashlib.sha256(data).hexdigest()
    unchanged = request.if_none_match.contains_weak(tag)
    response = await make_response(
        b"" if unchanged else data, 304 if unchanged else 200
    )
    response.set_etag(tag)
    response.mimetype = mime
    response.headers["Cache-Control"] = "private, no-cache"
    response.vary.add("Cookie")
    if mime == "application/octet-stream":
        response.headers["Content-Disposition"] = "attachment"
    return response
