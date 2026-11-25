"""Lambda function URL entry, and the local WSGI server uses the same dispatch."""

from __future__ import annotations

import base64

from app.service import dispatch


def handler(event, _context):
    headers = {key.lower(): value for key, value in (event.get("headers") or {}).items()}
    if event.get("cookies") and "cookie" not in headers:
        headers["cookie"] = "; ".join(event["cookies"])
    body = event.get("body") or ""
    if event.get("isBase64Encoded") and body:
        raw = base64.b64decode(body)
    else:
        raw = body.encode("utf-8")
    request = event.get("requestContext", {}).get("http", {})
    scheme = headers.get("x-forwarded-proto") or "https"
    status, response_headers, payload = dispatch(
        request.get("method", "GET"),
        event.get("rawPath") or "/",
        headers,
        raw,
        scheme,
    )
    result = {"statusCode": status, "headers": {}, "body": payload}
    cookies = response_headers.pop("set-cookie", None)
    result["headers"] = response_headers
    if cookies:
        result["cookies"] = [cookies]
    return result


def wsgi(environ, start_response):
    length = int(environ.get("CONTENT_LENGTH") or 0)
    body = environ["wsgi.input"].read(length) if length else b""
    headers = {}
    for key, value in environ.items():
        if key.startswith("HTTP_"):
            headers[key[5:].replace("_", "-").lower()] = value
    if environ.get("CONTENT_TYPE"):
        headers["content-type"] = environ["CONTENT_TYPE"]
    status, response_headers, payload = dispatch(
        environ["REQUEST_METHOD"],
        environ.get("PATH_INFO") or "/",
        headers,
        body,
        environ.get("wsgi.url_scheme") or "http",
    )
    header_list = [(key, value) for key, value in response_headers.items()]
    start_response(f"{status} {'OK' if status < 400 else 'Error'}", header_list)
    return [payload.encode("utf-8")]
