import pytest

from gemba.pages.chat_format import formatted


@pytest.mark.parametrize("marker", ["*", "_"])
def test_italic_text_with_each_marker(marker):
    assert formatted(f"A {marker}small change{marker}.") == "<p>A <em>small change</em>.</p>"


@pytest.mark.parametrize("rule", ["---", "***", "___", "  ---  "])
def test_rule_separates_adjacent_paragraphs(rule):
    assert formatted(f"before\n{rule}\nafter") == "<p>before</p><hr><p>after</p>"


def test_italic_keeps_code_link_destinations_and_identifiers_literal():
    assert formatted("`*code*` foo_bar_baz [*label*](https://example.test/a_b_c)") == (
        '<p><code>*code*</code> foo_bar_baz <a href="https://example.test/a_b_c"><em>label</em></a></p>')


def test_italic_preserves_bold_and_escaped_html():
    assert formatted("**bold** and *<script>*") == (
        "<p><strong>bold</strong> and <em>&lt;script&gt;</em></p>")


def test_rules_in_code_blocks_and_longer_lines_stay_literal():
    assert formatted("```\n---\n***\n___\n```\n--- text") == (
        "<pre>---\n***\n___</pre><p>--- text</p>")
