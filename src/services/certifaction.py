"""
Client for the Certifaction local API server.

The Certifaction server runs as its own container next to Speakr and relays requests to the Certifaction cloud. Starting
a signing process takes three steps:

1. Create an empty signing process: POST <CERTIFACTION_URL>/signing-process/create -> returns ID of the signing process
2. Attach the first signature request and PDF to signing process using ID returned in the last step: POST <CERTIFACTION_URL>/request/create -> returns URL to the uploaded document
3. Attach all further signature requests to signing process using signing process ID and file URL: POST <CERTIFACTION_URL>/request/create

If the "send-email" query parameter is set on these requests, affected parties are informed by email from Certifaction
"""

import json
import os

import httpx


class CertifactionError(Exception):
    """A call to the Certifaction server failed or answered unexpectedly."""


# Base URL of the Certifaction server; http://certifaction:8082 if CERTIFACTION_URL isn't set
BASE_URL = os.environ.get('CERTIFACTION_URL', 'http://certifaction:8082').rstrip('/')


# Seconds per HTTP call to Certifaction: CERTIFACTION_TIMEOUT, or 60 if unset or not a number
try:
    TIMEOUT = float(os.environ.get('CERTIFACTION_TIMEOUT', '60'))
except ValueError:
    TIMEOUT = 60.0


def _headers(extra=None):
    """Headers for a POST to Certifaction: JSON answers, the API key if set, plus `extra`."""
    headers = {'Accept': 'application/json'}
    api_key = os.environ.get('CERTIFACTION_API_KEY')
    if api_key:
        headers['Authorization'] = api_key
    if extra:
        headers.update(extra)
    return headers


def _value(response, *keys):
    """The plain value of a Certifaction answer.

    The server answers some calls with a bare string (an id or a URL) and may wrap it as JSON;
    a JSON object is searched for the first of `keys`.
    """
    text = response.text.strip()
    try:
        data = json.loads(text)
    except ValueError:
        data = text
    if isinstance(data, dict):
        for key in keys:
            if data.get(key):
                data = data[key]
                break
        else:
            raise CertifactionError(f'unexpected answer, none of {keys} in keys {sorted(data)}')
    if not isinstance(data, str) or not data.strip():
        raise CertifactionError(f'unexpected answer: {text[:200]}')
    return data.strip()


def _post(client, path, **kwargs):
    """POST to `path` on the Certifaction server; network errors and HTTP errors raise CertifactionError."""
    try:
        response = client.post(f'{BASE_URL}{path}', **kwargs)
    except httpx.HTTPError as exc:
        raise CertifactionError(f'{path}: {type(exc).__name__}: {exc}') from exc
    if response.status_code >= 400:
        raise CertifactionError(f'{path}: HTTP {response.status_code}: {response.text[:200]}')
    return response


def start_signing_process(name, pdf_bytes, filename, emails, send_email=True):
    """Create a signing process for one PDF and request a signature from each passed email.

    The first email's request uploads the PDF; the others reference the document by the URL that
    request returned. Signers sign in the order given.

    Returns {'signing_process_id': str, 'request_urls': {email: url}}.
    """
    if not emails:
        raise ValueError('at least one email is required')

    request_urls = {}
    with httpx.Client(timeout=TIMEOUT) as client:
        # 1. Empty signing process
        response = _post(client, '/signing-process/create',
                         headers=_headers({'Content-Type': 'application/json'}),
                         json={'name': name})
        process_id = _value(response, 'process_id', 'id', 'signing_process_id')

        # 2. First request uploads the document
        first, *others = emails
        response = _post(client, '/request/create',
                         headers=_headers({'Content-Type': 'application/pdf'}),
                         params={
                             'signing-process-id': process_id,
                             'email': first,
                             'filename': filename,
                             'send-email': 'true' if send_email else 'false',
                             'sign-order': '1',
                         },
                         content=pdf_bytes)
        document_url = _value(response, 'request_url', 'url')
        request_urls[first] = document_url

        # 3. Further requests reference the uploaded document
        for order, email in enumerate(others, start=2):
            response = _post(client, '/request/create',
                             headers=_headers(),
                             params={
                                 'signing-process-id': process_id,
                                 'email': email,
                                 'send-email': 'true' if send_email else 'false',
                                 'sign-order': str(order),
                             },
                             data={'files': document_url})
            request_urls[email] = _value(response, 'request_url', 'url')

    return {'signing_process_id': process_id, 'request_urls': request_urls}
