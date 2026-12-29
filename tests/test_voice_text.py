import pytest

from metatron.cleanup import format_dictation


@pytest.mark.parametrize("heard, typed, send", [
    ("Um, hello there, uh, friend.", "Hello there, friend.", False),
    ("That is great, exclamation mark.", "That is great!", False),
    ("Are you coming question mark", "Are you coming?", False),
    ("First point. New line. second point.", "First point.\nSecond point.", False),
    ("See you at five. Okay, send.", "See you at five.", True),
    ("see you there okay send it", "see you there", True),
    ("Send it.", "", True),
    # Ordinary English must survive untouched.
    ("Please send the report during that period.", "Please send the report during that period.", False),
    ("I will send it tomorrow.", "I will send it tomorrow.", False),
    ("The next line of code is fine.", "The next line of code is fine.", False),
])
def test_format_dictation(heard, typed, send):
    assert format_dictation(heard) == (typed, send)
