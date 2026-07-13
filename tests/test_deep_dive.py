"""Brief 02 - deep-dive engine: four-layer system-prompt assembly (worklog/deep_dive.py).

Proves the acceptance criteria: exactly one visibility block per visibility value, the
private-active stack strip, length -> word range + distinct max_tokens, stack explicit vs hidden,
the steer riding last after the subordination clause, and PROMPT_VERSION riding into the output
(and being bumpable). No network, no DB - the module is pure string assembly.
"""

import json

from worklog import deep_dive
from worklog.deep_dive import build_system_prompt, make_params, max_tokens_for


_VIS_MARKERS = {
    "public-live": "[visibility: public-live]",
    "public-prototype": "[visibility: public-prototype]",
    "private-active": "[visibility: private-active]",
    "backlog": "[visibility: backlog]",
}


# ------------------------------------------------------------------ params + defaults


def test_defaults_are_medium_balanced_public_live():
    p = make_params()
    assert p.length == "medium"
    assert p.register == "balanced"
    assert p.visibility == "public-live"
    prompt = build_system_prompt(p)
    assert "[visibility: public-live]" in prompt
    assert "600 to 900 words" in prompt


def test_make_params_fills_defaults_from_partial_kwargs():
    p = make_params(length="short", steer="hi")
    assert p.length == "short"      # provided
    assert p.steer == "hi"          # provided
    assert p.register == "balanced" # filled
    assert p.visibility == "public-live"
    assert p.stack == "inline"
    assert p.audience == "client"
    assert p.format == "md"


def test_make_params_rejects_unknown_field():
    try:
        make_params(bogus=1)
    except TypeError as e:
        assert "bogus" in str(e)
    else:
        raise AssertionError("expected TypeError for unknown param")


def test_params_are_json_serializable():
    p = make_params(steer="lead with the origin", emphasis="velocity")
    d = p.to_dict()
    s = json.dumps(d)                       # must not raise
    back = json.loads(s)
    assert back["visibility"] == "public-live"
    assert back["emphasis"] == "velocity"
    assert set(back) == {
        "length", "register", "visibility", "stack", "audience", "emphasis", "format", "steer",
    }


def test_build_system_prompt_accepts_a_dict():
    prompt = build_system_prompt({"visibility": "backlog"})
    assert "[visibility: backlog]" in prompt


# -------------------------------------------------------- AC: exactly one visibility block


def test_each_visibility_produces_exactly_one_block_and_no_other():
    for vis, marker in _VIS_MARKERS.items():
        prompt = build_system_prompt(make_params(visibility=vis))
        assert marker in prompt, f"{vis}: own marker missing"
        assert prompt.count(marker) == 1, f"{vis}: marker appears more than once"
        for other_vis, other_marker in _VIS_MARKERS.items():
            if other_vis != vis:
                assert other_marker not in prompt, f"{vis}: leaked {other_vis} marker"


def test_unknown_visibility_falls_back_to_a_single_public_live_block():
    prompt = build_system_prompt(make_params(visibility="nonsense"))
    assert prompt.count("[visibility:") == 1
    assert "[visibility: public-live]" in prompt


# -------------------------------------------------- AC: private-active strips the stack


def test_private_active_omits_stack_details():
    prompt = build_system_prompt(make_params(visibility="private-active", stack="hidden"))
    for word in ("languages", "frameworks", "repo counts", "platform targets"):
        assert word in prompt, f"private-active must instruct omitting {word!r}"
    assert "Private, active, and something I use every day" in prompt
    # Those four words / the omission instruction appear ONLY under private-active: the other
    # three visibilities (same non-explicit stack) carry none of them.
    for vis in ("public-live", "public-prototype", "backlog"):
        other = build_system_prompt(make_params(visibility=vis, stack="hidden"))
        for word in ("languages", "frameworks", "repo counts", "platform targets"):
            assert word not in other, f"{vis} unexpectedly mentions {word!r}"


def test_private_active_suppresses_stack_even_when_stack_explicit():
    # Robustness: the visibility branch wins - an explicit stack request cannot leak a stack from
    # a private project.
    prompt = build_system_prompt(make_params(visibility="private-active", stack="explicit"))
    assert "Stack line" not in prompt
    for word in ("frameworks", "platform targets"):
        assert word in prompt  # only the omission instruction, not an explicit stack


# ------------------------------------ AC: length -> word range + distinct max_tokens


def test_each_length_maps_to_word_range_and_distinct_max_tokens():
    ranges = {
        "short": "350 to 500 words",
        "medium": "600 to 900 words",
        "long": "1200 to 1800 words",
    }
    for length, word_range in ranges.items():
        prompt = build_system_prompt(make_params(length=length))
        assert word_range in prompt, f"{length}: word range {word_range!r} missing"
    tokens = [max_tokens_for(make_params(length=length)) for length in ranges]
    assert len(set(tokens)) == 3, f"max_tokens not distinct across lengths: {tokens}"


# ------------------------------------------- AC: stack explicit produces, hidden produces none


def test_stack_explicit_produces_instruction_hidden_produces_none():
    explicit = build_system_prompt(make_params(stack="explicit"))
    hidden = build_system_prompt(make_params(stack="hidden"))
    assert "Stack line" in explicit
    assert "Stack line" not in hidden


# --------------------------------------- AC: steer is last, after the subordination clause


def test_steer_is_last_and_subordination_precedes_it():
    steer_text = "Lead with the Welches solar quote and keep it tight."
    prompt = build_system_prompt(make_params(steer=steer_text))
    assert "[subordination]" in prompt
    assert prompt.index("[subordination]") < prompt.index(steer_text)
    # steer text is the final content of the whole prompt.
    assert prompt.rstrip().endswith(steer_text)


def test_empty_steer_emits_a_neutral_placeholder():
    prompt = build_system_prompt(make_params())
    assert "[steer]" in prompt
    assert "no additional steer" in prompt


def test_layers_are_in_order():
    prompt = build_system_prompt(make_params(steer="ZZZ_STEER_ZZZ"))
    i_base = prompt.index("[base]")
    i_vis = prompt.index("[visibility:")
    i_shape = prompt.index("[shape]")
    i_steer = prompt.index("[steer]")
    assert i_base < i_vis < i_shape < i_steer


# ----------------------------------------------- AC: PROMPT_VERSION rides in and is bumpable


def test_prompt_version_is_in_output_and_bumpable(monkeypatch):
    p = make_params()
    prompt = build_system_prompt(p)
    assert deep_dive.PROMPT_VERSION in prompt
    assert f"[deep-dive prompt {deep_dive.PROMPT_VERSION}]" in prompt
    monkeypatch.setattr(deep_dive, "PROMPT_VERSION", "dd-test-999")
    bumped = build_system_prompt(p)
    assert "dd-test-999" in bumped
    assert bumped != prompt


# ----------------------------------------------------- BASE honesty rules are present


def test_base_carries_honesty_rules_and_banned_words():
    prompt = build_system_prompt(make_params())
    assert "Portland, Oregon" in prompt
    assert "## Throughline" in prompt
    assert "## Current Status" in prompt
    assert "em-dashes" in prompt
    assert "ZRT" in prompt
    # banned-word list lifted from report_agent + the AI-hype bans added for the site guidelines.
    for banned in ("cutting-edge", "seamless", "synergy", "groundbreaking", "the future of"):
        assert banned in prompt
    assert "REFUSE" in prompt  # the subordination clause tells the model to refuse in prose


def test_no_em_dash_in_assembled_prompt():
    # The site's number-one rule, and this module's own discipline: never emit an em-dash. The
    # dash chars are referenced by escape so this test file itself stays pure ASCII.
    prompt = build_system_prompt(make_params(visibility="private-active", steer="anything"))
    assert chr(0x2014) not in prompt   # em-dash
    assert chr(0x2013) not in prompt   # en-dash
