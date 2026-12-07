"""Package for serving an OpenAPI spec as a mock with HTTPX2, respx or responses."""

import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from http import HTTPStatus
from typing import TypeGuard

import httpx
import httpx2
import responses
import respx
from beartype import beartype
from openapi_pydantic import (
    Components,
    Example,
    MediaType,
    OpenAPI,
    Operation,
    Reference,
    Schema,
)
from openapi_pydantic import Response as OAResponse
from openapi_pydantic.v3.v3_1.datatype import DataType
from pydantic import JsonValue, TypeAdapter, ValidationError

_JSON_VALUE_ADAPTER = TypeAdapter[JsonValue](type=JsonValue)


@beartype
def _validated_json_value(*, value: object) -> JsonValue:
    """Return a value after validating that it can be encoded as JSON."""
    return _JSON_VALUE_ADAPTER.validate_python(value, strict=True)


@beartype
def _is_dict(value: object, /) -> TypeGuard[dict[str, object]]:
    """Narrow a dictionary to string-keyed OpenAPI data."""
    return isinstance(value, dict)


@beartype
def _is_responses_dict(value: object, /) -> TypeGuard[dict[str | int, object]]:
    """Narrow a dictionary to an OpenAPI responses mapping."""
    return isinstance(value, dict)


@beartype
def _preprocess_schema(*, schema: Mapping[str, object]) -> dict[str, object]:
    """Normalize a schema dict, filtering non-dict property schemas."""
    result = dict(schema)
    props = result.get("properties")
    if _is_dict(props):
        typed_props: dict[str, object] = props
        result["properties"] = {
            k: _preprocess_schema(schema=v)
            for k, v in typed_props.items()
            if _is_dict(v)
        }
    items = result.get("items")
    if _is_dict(items):
        result["items"] = _preprocess_schema(schema=items)
    return result


@beartype
def _preprocess_content(*, content: Mapping[str, object]) -> dict[str, object]:
    """Normalize a content dict, filtering non-dict media types."""
    result: dict[str, object] = {}
    for media_type_key, media_type_val in content.items():
        if not _is_dict(media_type_val):
            continue
        media_copy: dict[str, object] = dict(media_type_val)
        media_schema = media_copy.get("schema")
        if _is_dict(media_schema):
            media_copy["schema"] = _preprocess_schema(
                schema=media_schema,
            )
        elif media_schema is not None:
            # Boolean schemas (True/False) and other non-dict values are
            # not supported by openapi-pydantic. Remove them.
            _ = media_copy.pop("schema", None)
        result[media_type_key] = media_copy
    return result


@beartype
def _preprocess_responses(
    *,
    raw_responses: Mapping[str | int, object],
) -> dict[str, object]:
    """Normalize response dicts: int keys to str, add description, filter invalid."""
    new_responses: dict[str, object] = {}
    for status_key, resp_val in raw_responses.items():
        str_key = f"{status_key}"
        if not _is_dict(resp_val):
            continue
        resp_copy: dict[str, object] = dict(resp_val)
        if "description" not in resp_copy:
            resp_copy["description"] = ""
        content = resp_copy.get("content")
        if _is_dict(content):
            resp_copy["content"] = _preprocess_content(
                content=content,
            )
        new_responses[str_key] = resp_copy
    return new_responses


@beartype
def _preprocess_spec(*, spec: Mapping[str, object]) -> dict[str, object]:
    """Normalize a raw spec dict for openapi-pydantic parsing.

    Converts YAML int keys to str, adds missing required fields,
    and filters out non-dict values where dicts are expected.
    """
    result = dict(spec)

    if "info" not in result:
        result["info"] = {"title": "", "version": ""}
    # The v3.1 models accept only "3.1.0" or "3.1.1". Since v3.1 is a
    # superset of v3.0, we always parse as 3.1 regardless of the original
    # version. The version string is not used by our mocking logic.
    result["openapi"] = "3.1.0"

    paths = result.get("paths")
    if not _is_dict(paths):
        return result

    typed_paths: dict[str, object] = paths
    new_paths: dict[str, object] = {}
    for path_key, path_item in typed_paths.items():
        if not _is_dict(path_item):
            continue
        typed_path_item: dict[str, object] = path_item
        new_path_item: dict[str, object] = {}
        for key, value in typed_path_item.items():
            if _is_dict(value):
                op_copy: dict[str, object] = dict(value)
                raw_resp = op_copy.get("responses")
                if _is_responses_dict(raw_resp):
                    op_copy["responses"] = _preprocess_responses(
                        raw_responses=raw_resp,
                    )
                new_path_item[key] = op_copy
            elif key in {
                "$ref",
                "description",
                "parameters",
                "servers",
                "summary",
            }:
                new_path_item[key] = value
        new_paths[path_key] = new_path_item
    result["paths"] = new_paths
    return result


@beartype
def _parse_spec(*, spec: Mapping[str, object]) -> OpenAPI | None:
    """Parse a raw spec dict into an OpenAPI model.

    Returns None on failure.
    """
    preprocessed = _preprocess_spec(spec=spec)
    try:
        return OpenAPI.model_validate(obj=preprocessed)
    except ValidationError:
        return None


@beartype
def _resolve_schema_ref(
    *,
    ref_or_obj: Schema | Reference,
    components: Components | None,
) -> Schema | None:
    """Resolve a Schema or Reference to a Schema.

    Returns None if unresolvable.
    """
    match ref_or_obj:
        case Reference():
            if components is None or components.schemas is None:
                return None
            prefix = "#/components/schemas/"
            if not ref_or_obj.ref.startswith(prefix):
                return None
            name = ref_or_obj.ref[len(prefix) :]
            return components.schemas.get(name)
        case schema:
            return schema


@beartype
def _resolve_response_ref(
    *,
    ref_or_obj: OAResponse | Reference,
    components: Components | None,
) -> OAResponse | None:
    """Resolve a Response or Reference to a Response.

    Returns None if unresolvable.
    """
    match ref_or_obj:
        case Reference():
            if components is None or components.responses is None:
                return None
            prefix = "#/components/responses/"
            if not ref_or_obj.ref.startswith(prefix):
                return None
            name = ref_or_obj.ref[len(prefix) :]
            target = components.responses.get(name)
            if isinstance(target, Reference):
                return None
            return target
        case response:
            return response


@beartype
def _resolve_example_ref(
    *,
    ref_or_obj: Example | Reference,
    components: Components | None,
) -> Example | None:
    """Resolve an Example or Reference to an Example.

    Returns None if unresolvable.
    """
    match ref_or_obj:
        case Reference():
            if components is None or components.examples is None:
                return None
            prefix = "#/components/examples/"
            if not ref_or_obj.ref.startswith(prefix):
                return None
            name = ref_or_obj.ref[len(prefix) :]
            target = components.examples.get(name)
            if isinstance(target, Reference):
                return None
            return target
        case example:
            return example


@beartype
def _generate_object_from_schema(
    *, schema: Schema, components: Components | None
) -> dict[str, JsonValue]:
    """Generate a mock JSON object from schema properties."""
    result: dict[str, JsonValue] = {}
    properties = schema.properties
    if properties is None:
        return result
    for prop_name, prop_schema_or_ref in properties.items():
        resolved = _resolve_schema_ref(
            ref_or_obj=prop_schema_or_ref,
            components=components,
        )
        if resolved is not None:
            result[prop_name] = _generate_from_schema(
                schema=resolved,
                components=components,
            )
    return result


@beartype
def _generate_from_schema(
    *,
    schema: Schema,
    components: Components | None,
) -> JsonValue:
    """Generate mock JSON from a Schema model.

    Handles type, properties, items. Supports type as array (OpenAPI 3.1).
    Resolves $ref.
    """
    schema_type = schema.type
    # OpenAPI 3.1 / JSON Schema 2020-12: type can be array, e.g. ["string", "null"]
    match schema_type:
        case [*schema_types] if len(schema_types) > 0:
            schema_type = next(
                (item for item in schema_types if item != DataType.NULL),
                schema_types[0],
            )
        case _:
            pass

    match schema_type:
        case DataType.OBJECT:
            return _generate_object_from_schema(
                schema=schema,
                components=components,
            )
        case DataType.ARRAY:
            items = schema.items
            if items is not None:
                resolved = _resolve_schema_ref(
                    ref_or_obj=items,
                    components=components,
                )
                if resolved is not None:
                    return [
                        _generate_from_schema(
                            schema=resolved,
                            components=components,
                        )
                    ]
            return []
        case DataType.STRING:
            return ""
        case DataType.NUMBER | DataType.INTEGER:
            return 0
        case DataType.BOOLEAN:
            return False
        case DataType.NULL:
            return None
        case _:
            return {}


@beartype
def _get_example_from_content(
    *,
    media_type: MediaType,
    components: Components | None,
) -> JsonValue:
    """Get example value from a MediaType.

    Checks OpenAPI 3.0 example then 3.1 examples. Returns None if not found.
    """
    example_value: object = media_type.example
    if example_value is not None:
        try:
            return _validated_json_value(value=example_value)
        except ValidationError:
            return None
    examples = media_type.examples
    if examples is None or len(examples) == 0:
        return None
    first_ex_or_ref = next(iter(examples.values()))
    resolved = _resolve_example_ref(
        ref_or_obj=first_ex_or_ref,
        components=components,
    )
    if resolved is None:
        return None
    resolved_value: object = resolved.value
    try:
        return _validated_json_value(value=resolved_value)
    except ValidationError:
        return None


@beartype
def _select_status_key(*, raw_responses: Mapping[str, object]) -> str:
    """Select the best status key from a preprocessed responses dict.

    Prefers 200, then 201, then first 2xx, then first available key.
    """
    for preferred in (f"{HTTPStatus.OK.value}", f"{HTTPStatus.CREATED.value}"):
        if preferred in raw_responses:
            return preferred
    for key in raw_responses:
        if (
            key.isdigit()
            and HTTPStatus.OK.value <= int(key) < HTTPStatus.MULTIPLE_CHOICES.value
        ):
            return key
    return next(iter(raw_responses), f"{HTTPStatus.OK.value}")


@dataclass(frozen=True, kw_only=True)
class _MockResponse:
    """The status and body for a mocked operation."""

    status_code: int | HTTPStatus
    json_body: JsonValue


@beartype
def _get_response_body(
    *,
    operation: Operation,
    components: Components | None,
) -> _MockResponse:
    """Get the status and body for the best response in an operation.

    Prefers 200, then 201, then first 2xx, then first response.
    Uses example if present, else generates from schema.
    """
    raw_responses = operation.responses
    if raw_responses is None or len(raw_responses) == 0:
        return _MockResponse(status_code=HTTPStatus.OK, json_body={})

    status_key = _select_status_key(raw_responses=raw_responses)

    default_status: int | HTTPStatus = HTTPStatus.OK
    if status_key.isdigit():
        code = int(status_key)
        try:
            default_status = HTTPStatus(value=code)
        except ValueError:
            default_status = code

    response_or_ref = raw_responses[status_key]
    response = _resolve_response_ref(
        ref_or_obj=response_or_ref,
        components=components,
    )
    if response is None:
        return _MockResponse(status_code=default_status, json_body={})

    content = response.content
    if content is None:
        return _MockResponse(status_code=default_status, json_body={})
    media = content.get("application/json")
    if media is None:
        return _MockResponse(status_code=default_status, json_body={})

    example = _get_example_from_content(media_type=media, components=components)
    if example is not None:
        return _MockResponse(status_code=default_status, json_body=example)

    schema_or_ref = media.media_type_schema
    if schema_or_ref is not None:
        resolved = _resolve_schema_ref(
            ref_or_obj=schema_or_ref,
            components=components,
        )
        if resolved is not None:
            return _MockResponse(
                status_code=default_status,
                json_body=_generate_from_schema(
                    schema=resolved,
                    components=components,
                ),
            )
    return _MockResponse(status_code=default_status, json_body={})


@dataclass(frozen=True, kw_only=True)
class _MockOperation:
    """An OpenAPI operation and the route it handles."""

    path: str
    method: str
    operation: Operation


@beartype
def _iter_operations(
    *,
    parsed: OpenAPI,
) -> Iterator[_MockOperation]:
    """Yield operations and their routes from a parsed OpenAPI model."""
    paths = parsed.paths
    if paths is None:
        return
    for path, path_item in paths.items():
        operations = (
            ("get", path_item.get),
            ("post", path_item.post),
            ("put", path_item.put),
            ("delete", path_item.delete),
            ("patch", path_item.patch),
            ("head", path_item.head),
            ("options", path_item.options),
            ("trace", path_item.trace),
        )
        for method, operation in operations:
            if operation is not None:
                yield _MockOperation(path=path, method=method, operation=operation)


@beartype
def add_openapi_to_respx(
    *,
    mock_obj: respx.MockRouter | respx.Router,
    spec: Mapping[str, object],
    base_url: str,
) -> None:
    """Add mock routes from an OpenAPI spec to a respx mock/router.

    Args:
        mock_obj: The respx MockRouter or Router to add routes to.
        spec: OpenAPI 3.0 or 3.1 spec as a dict (from JSON or YAML).
        base_url: Base URL for all routes. Must match ``respx.mock()``.
    """
    parsed = _parse_spec(spec=spec)
    if parsed is None:
        return

    components = parsed.components

    for route in _iter_operations(parsed=parsed):
        path = route.path
        method = route.method
        response = _get_response_body(
            operation=route.operation,
            components=components,
        )
        status_code = response.status_code
        json_body = response.json_body
        if "{" in path:
            path_pattern = _path_to_pattern(path=path)
            _ = mock_obj.route(
                method=method.upper(),
                path__regex=re.compile(pattern=f"^{path_pattern}$"),
            ).mock(return_value=httpx.Response(status_code=status_code, json=json_body))
        else:
            _ = mock_obj.route(
                method=method.upper(),
                path=path,
            ).mock(return_value=httpx.Response(status_code=status_code, json=json_body))


@beartype
def _path_to_pattern(*, path: str) -> str:
    """Convert OpenAPI path to path pattern (e.g. /pets/{id} -> /pets/[^/]+)."""
    path_part = path if path.startswith("/") else f"/{path}"
    segments = path_part.split(sep="/")
    pattern_parts = [
        "[^/]+"
        if re.match(pattern=r"^\{[^}]*\}$", string=seg) is not None
        else re.escape(pattern=seg)
        for seg in segments
    ]
    return "/".join(pattern_parts)


@beartype
def _path_to_url_pattern(
    *,
    base_url: str,
    path: str,
) -> str:
    """Convert OpenAPI path to full URL regex pattern for path param matching."""
    base = base_url.rstrip("/")
    return f"{re.escape(pattern=base)}{_path_to_pattern(path=path)}"


@beartype
def create_httpx2_transport(
    *,
    spec: Mapping[str, object],
    base_url: str,
) -> httpx2.MockTransport:
    """Create a native HTTPX2 transport loaded from an OpenAPI spec.

    Requests that match an operation in the spec receive the same generated
    response as the respx and responses backends. Unmatched requests raise
    :class:`httpx2.ConnectError` locally rather than reaching the network.

    Args:
        spec: OpenAPI 3.0 or 3.1 spec as a dict (from JSON or YAML).
        base_url: Base URL for all routes.

    Returns:
        httpx2.MockTransport: A mock transport for ``httpx2.Client`` or
            ``httpx2.AsyncClient``.
    """
    routes: list[tuple[str, re.Pattern[str], int, JsonValue]] = []
    parsed = _parse_spec(spec=spec)
    if parsed is not None:
        components = parsed.components
        for route in _iter_operations(parsed=parsed):
            path = route.path
            method = route.method
            response = _get_response_body(
                operation=route.operation,
                components=components,
            )
            status_code = response.status_code
            json_body = response.json_body
            code = (
                int(status_code) if isinstance(status_code, HTTPStatus) else status_code
            )
            url_pattern = _path_to_url_pattern(base_url=base_url, path=path)
            routes.append(
                (
                    method.upper(),
                    re.compile(pattern=f"^{url_pattern}(?:\\?.*)?$"),
                    code,
                    json_body,
                )
            )

    def handler(request: httpx2.Request, /) -> httpx2.Response:
        """Return the generated response for a matching OpenAPI operation."""
        for method, url_pattern, status_code, json_body in routes:
            if (
                method == request.method
                and url_pattern.fullmatch(string=str(object=request.url)) is not None
            ):
                return httpx2.Response(
                    status_code=status_code,
                    json=json_body,
                    request=request,
                )
        message = f"No OpenAPI operation matched {request.method} {request.url}"
        raise httpx2.ConnectError(message=message, request=request)

    return httpx2.MockTransport(handler=handler)


@beartype
def add_openapi_to_responses(
    *,
    spec: Mapping[str, object],
    base_url: str,
    mock: responses.RequestsMock | None = None,
) -> None:
    """Add mock routes from an OpenAPI spec to the responses library.

    Use with ``@responses.activate`` or the ``responses`` pytest fixture.
    When using ``with responses.RequestsMock() as rsps``, pass ``mock=rsps``.

    Args:
        spec: OpenAPI 3.0 or 3.1 spec as a dict (from JSON or YAML).
        base_url: Base URL for all routes (e.g. ``https://api.example.com``).
        mock: Optional RequestsMock instance. If given, routes are added to
            this mock instead of the default. Use when using ``responses.RequestsMock``
            as a context manager.
    """
    parsed = _parse_spec(spec=spec)
    if parsed is None:
        return

    add_fn = mock.add if mock is not None else responses.add
    components = parsed.components

    for route in _iter_operations(parsed=parsed):
        path = route.path
        method = route.method
        response = _get_response_body(
            operation=route.operation,
            components=components,
        )
        status_code = response.status_code
        json_body = response.json_body
        code = int(status_code) if isinstance(status_code, HTTPStatus) else status_code
        url_pattern = _path_to_url_pattern(base_url=base_url, path=path)
        if method == "head":
            _ = add_fn(
                method=method.upper(),
                url=re.compile(pattern=f"^{url_pattern}(?:\\?.*)?$"),
                status=code,
            )
            continue
        _ = add_fn(
            method=method.upper(),
            url=re.compile(pattern=f"^{url_pattern}(?:\\?.*)?$"),
            json=json_body,
            status=code,
        )
