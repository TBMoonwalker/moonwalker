from helper.utils import Utils, canonical_json


def test_split_symbol_handles_base_containing_quote_substring() -> None:
    utils = Utils()

    assert utils.split_symbol("MUSDCUSDC", "USDC") == "MUSDC/USDC"


def test_split_symbol_raises_when_unsuffixed_pair_does_not_match_quote() -> None:
    utils = Utils()

    try:
        utils.split_symbol("MUSDCBTC", "USDC")
    except ValueError as exc:
        assert "does not end with quote currency" in str(exc)
    else:
        raise AssertionError("Expected ValueError for mismatched quote currency")


def test_canonical_json_pins_compact_sorted_bytes() -> None:
    """The shared writer's exact bytes are a persistence contract.

    Value: protects=the byte format every migrated persistence site
    compares against (command idempotency keys, recovery-manifest
    digests, change detection); fails_when=separators or sort_keys
    drift, which silently breaks cross-writer byte comparison while
    every round-trip test still passes; why_new=the extraction folded
    ~14 inline json.dumps calls into this one mutation point;
    seam=none; no_claim=value-level semantics: the deliberate
    default=str / allow_nan=False variants keep their own writers.
    """
    value = {"b": [1, 2], "a": {"z": None, "c": True}, "A": 0}

    # Sorted in byte order (uppercase before lowercase), compact
    # separators, nested containers included.
    assert canonical_json(value) == '{"A":0,"a":{"c":true,"z":null},"b":[1,2]}'
