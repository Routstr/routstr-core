import pytest

from routstr.upstream import json_codec


@pytest.mark.parametrize("data", [b'{"partial":', b'"\xff"', "not json"])
def test_loads_returns_none_for_invalid_input(data: bytes | str) -> None:
    assert json_codec.loads(data) is None


def test_dumps_compact_utf8_with_escaped_lone_surrogate() -> None:
    obj = json_codec.loads('{"text": "café 🚀\\ud800", "id": 18446744073709551616}')
    assert json_codec.dumps(obj) == (
        '{"text":"café 🚀\\ud800","id":18446744073709551616}'.encode()
    )


def test_dumps_replaces_nested_nonfinite_values_with_null() -> None:
    obj = json_codec.loads(b'{"values":[NaN,Infinity,-Infinity,1e999,1.25,"NaN"]}')
    assert json_codec.dumps(obj) == b'{"values":[null,null,null,null,1.25,"NaN"]}'


def test_dumps_propagates_circular_reference_error() -> None:
    circular: list[object] = []
    circular.append(circular)
    with pytest.raises(ValueError, match="Circular reference"):
        json_codec.dumps(circular)
