# openapi-mock

[![Build Status](https://github.com/adamtheturtle/openapi-mock/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/adamtheturtle/openapi-mock/actions/workflows/ci.yml) [![PyPI](https://badge.fury.io/py/openapi-mock.svg)](https://badge.fury.io/py/openapi-mock)

Serve an OpenAPI spec as a mock with HTTPX2, [respx](https://lundberg.github.io/respx/) or [responses](https://github.com/getsentry/responses).

## Installation

```console
uv pip install openapi-mock
```

Or with pip:

```console
pip install openapi-mock
```

## Usage

### With HTTPX2

```python
"""Example usage with HTTPX2."""

from http import HTTPStatus

import httpx2

from openapi_mock import create_httpx2_transport

spec = {
    "openapi": "3.0.0",
    "paths": {"/pets": {"get": {"responses": {"200": {"description": "OK"}}}}},
}
transport = create_httpx2_transport(
    spec=spec,
    base_url="https://api.example.com",
)
with httpx2.Client(transport=transport) as client:
    response = client.get(url="https://api.example.com/pets")
assert response.status_code == HTTPStatus.OK
```

### With respx (httpx)

```python
"""Example usage with respx."""

from http import HTTPStatus

import httpx
import respx

from openapi_mock import add_openapi_to_respx

spec = {
    "openapi": "3.0.0",
    "paths": {"/pets": {"get": {"responses": {"200": {"description": "OK"}}}}},
}
with respx.mock(base_url="https://api.example.com", assert_all_called=False) as m:
    add_openapi_to_respx(mock_obj=m, spec=spec, base_url="https://api.example.com")
    response = httpx.get(url="https://api.example.com/pets")
assert response.status_code == HTTPStatus.OK
```

### With responses (requests)

```python
"""Example usage with responses."""

from http import HTTPStatus

import requests
import responses

from openapi_mock import add_openapi_to_responses

spec = {
    "openapi": "3.0.0",
    "paths": {"/pets": {"get": {"responses": {"200": {"description": "OK"}}}}},
}
with responses.RequestsMock() as rsps:
    add_openapi_to_responses(spec=spec, base_url="https://api.example.com", mock=rsps)
    response = requests.get(url="https://api.example.com/pets", timeout=30)
assert response.status_code == HTTPStatus.OK
```
