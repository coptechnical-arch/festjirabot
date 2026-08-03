"""ADF -> Telegram HTML rendering.

Fixtures mirror what Jira Cloud actually returns for descriptions and comments.
"""

from __future__ import annotations

from typing import Any

import pytest

from app.jira.adf import ATTACHMENT_MARKER, render_adf, truncate_html


def doc(*content: Any) -> dict[str, Any]:
    return {"type": "doc", "version": 1, "content": list(content)}


def para(*content: Any) -> dict[str, Any]:
    return {"type": "paragraph", "content": list(content)}


def text(value: str, *marks: dict[str, Any]) -> dict[str, Any]:
    node: dict[str, Any] = {"type": "text", "text": value}
    if marks:
        node["marks"] = list(marks)
    return node


# --- text and marks --------------------------------------------------


def test_plain_paragraph() -> None:
    assert render_adf(doc(para(text("Привіт, світе")))) == "Привіт, світе"


def test_marks_map_to_telegram_tags() -> None:
    node = doc(
        para(
            text("жирний", {"type": "strong"}),
            text(" "),
            text("курсив", {"type": "em"}),
            text(" "),
            text("код", {"type": "code"}),
            text(" "),
            text("закреслений", {"type": "strike"}),
        )
    )
    assert render_adf(node) == ("<b>жирний</b> <i>курсив</i> <code>код</code> <s>закреслений</s>")


def test_stacked_marks_nest() -> None:
    node = doc(para(text("both", {"type": "strong"}, {"type": "em"})))
    assert render_adf(node) == "<i><b>both</b></i>"


def test_links_become_anchors() -> None:
    node = doc(
        para(
            text(
                "тікет",
                {"type": "link", "attrs": {"href": "https://fest.atlassian.net/browse/A-1"}},
            )
        )
    )
    assert render_adf(node) == '<a href="https://fest.atlassian.net/browse/A-1">тікет</a>'


def test_dangerous_link_schemes_are_dropped() -> None:
    node = doc(para(text("клік", {"type": "link", "attrs": {"href": "javascript:alert(1)"}})))
    assert render_adf(node) == "клік"


def test_html_special_characters_are_escaped() -> None:
    node = doc(para(text('<script>alert("x") & co</script>')))
    assert render_adf(node) == '&lt;script&gt;alert("x") &amp; co&lt;/script&gt;'


def test_hard_break_becomes_newline() -> None:
    node = doc(para(text("рядок"), {"type": "hardBreak"}, text("другий")))
    assert render_adf(node) == "рядок\nдругий"


# --- blocks ----------------------------------------------------------


def test_heading_renders_bold() -> None:
    node = doc({"type": "heading", "attrs": {"level": 2}, "content": [text("Заголовок")]})
    assert render_adf(node) == "<b>Заголовок</b>"


def test_bullet_list() -> None:
    node = doc(
        {
            "type": "bulletList",
            "content": [
                {"type": "listItem", "content": [para(text("перше"))]},
                {"type": "listItem", "content": [para(text("друге"))]},
            ],
        }
    )
    assert render_adf(node) == "• перше\n• друге"


def test_ordered_list_numbers_items() -> None:
    node = doc(
        {
            "type": "orderedList",
            "attrs": {"order": 1},
            "content": [
                {"type": "listItem", "content": [para(text("один"))]},
                {"type": "listItem", "content": [para(text("два"))]},
            ],
        }
    )
    assert render_adf(node) == "1. один\n2. два"


def test_nested_lists_are_indented() -> None:
    node = doc(
        {
            "type": "bulletList",
            "content": [
                {
                    "type": "listItem",
                    "content": [
                        para(text("верхній")),
                        {
                            "type": "bulletList",
                            "content": [{"type": "listItem", "content": [para(text("вкладений"))]}],
                        },
                    ],
                }
            ],
        }
    )
    assert render_adf(node) == "• верхній\n  • вкладений"


def test_code_block_keeps_content_verbatim() -> None:
    node = doc(
        {
            "type": "codeBlock",
            "attrs": {"language": "python"},
            "content": [text('print("<hi>")')],
        }
    )
    assert render_adf(node) == (
        '<pre><code class="language-python">print(&quot;&lt;hi&gt;&quot;)</code></pre>'
    ).replace("&quot;", '"')


def test_code_block_ignores_marks_inside() -> None:
    node = doc({"type": "codeBlock", "content": [text("x = 1", {"type": "strong"})]})
    assert render_adf(node) == "<pre>x = 1</pre>"


def test_blockquote_is_prefixed() -> None:
    node = doc({"type": "blockquote", "content": [para(text("цитата"))]})
    assert render_adf(node) == "| цитата"


def test_rule_becomes_a_separator() -> None:
    node = doc(para(text("до")), {"type": "rule"}, para(text("після")))
    assert render_adf(node) == "до\n———\nпісля"


def test_panel_gets_an_icon() -> None:
    node = doc(
        {
            "type": "panel",
            "attrs": {"panelType": "warning"},
            "content": [para(text("обережно"))],
        }
    )
    assert render_adf(node) == "⚠️ обережно"


def test_table_flattens_to_rows() -> None:
    node = doc(
        {
            "type": "table",
            "content": [
                {
                    "type": "tableRow",
                    "content": [
                        {"type": "tableHeader", "content": [para(text("Поле"))]},
                        {"type": "tableHeader", "content": [para(text("Значення"))]},
                    ],
                },
                {
                    "type": "tableRow",
                    "content": [
                        {"type": "tableCell", "content": [para(text("Статус"))]},
                        {"type": "tableCell", "content": [para(text("Done"))]},
                    ],
                },
            ],
        }
    )
    assert render_adf(node) == "<b>Поле | Значення</b>\nСтатус | Done"


# --- inline extras ---------------------------------------------------


def test_mention_renders_as_bold_handle() -> None:
    node = doc(
        para(
            {
                "type": "mention",
                "attrs": {"id": "acc-1", "text": "@Марія Коваленко"},
            }
        )
    )
    assert render_adf(node) == "<b>@Марія Коваленко</b>"


def test_emoji_uses_its_unicode_text() -> None:
    node = doc(para({"type": "emoji", "attrs": {"shortName": ":smile:", "text": "😄"}}))
    assert render_adf(node) == "😄"


def test_inline_card_becomes_a_link() -> None:
    node = doc(para({"type": "inlineCard", "attrs": {"url": "https://example.test/a"}}))
    assert render_adf(node) == ('<a href="https://example.test/a">https://example.test/a</a>')


def test_media_is_replaced_with_a_marker() -> None:
    node = doc(
        {
            "type": "mediaSingle",
            "content": [{"type": "media", "attrs": {"id": "x", "type": "file"}}],
        }
    )
    assert render_adf(node) == ATTACHMENT_MARKER


# --- robustness ------------------------------------------------------


def test_unknown_node_falls_back_to_its_children() -> None:
    node = doc({"type": "someFutureThing", "content": [para(text("врятований текст"))]})
    assert render_adf(node) == "врятований текст"


def test_unknown_leaf_node_is_dropped_quietly() -> None:
    node = doc(para(text("до "), {"type": "weirdInline", "attrs": {"x": 1}}, text("після")))
    assert render_adf(node) == "до після"


@pytest.mark.parametrize(
    "garbage",
    [None, "", 42, [], {}, {"type": "doc"}, {"content": "not-a-list"}],
)
def test_garbage_input_never_raises(garbage: Any) -> None:
    assert isinstance(render_adf(garbage), str)


def test_deeply_nested_lists_do_not_explode() -> None:
    node: dict[str, Any] = para(text("дно"))
    for _ in range(30):
        node = {
            "type": "bulletList",
            "content": [{"type": "listItem", "content": [node]}],
        }
    assert "дно" in render_adf(doc(node))


def test_missing_text_field_is_ignored() -> None:
    node = doc(para({"type": "text"}, text("ок")))
    assert render_adf(node) == "ок"


# --- truncation ------------------------------------------------------


def test_long_text_is_truncated_with_an_ellipsis() -> None:
    node = doc(para(text("а" * 5000)))
    rendered = render_adf(node, max_len=100)
    assert len(rendered) <= 101
    assert rendered.endswith("…")


def test_truncation_never_splits_a_tag() -> None:
    node = doc(para(text("x" * 40), text("посилання", {"type": "strong"})))
    rendered = render_adf(node, max_len=45)
    assert "<b" not in rendered or rendered.count("<b>") == rendered.count("</b>")


def test_truncation_closes_open_tags() -> None:
    rendered = truncate_html("<b>" + "y" * 100 + "</b>", 20)
    assert rendered.endswith("</b>…")


def test_truncation_of_nested_tags_closes_in_reverse_order() -> None:
    rendered = truncate_html("<i><b>" + "z" * 100 + "</b></i>", 30)
    assert rendered.endswith("</b></i>…")


def test_short_text_is_returned_unchanged() -> None:
    assert truncate_html("<b>ok</b>", 3500) == "<b>ok</b>"


def test_zero_budget_yields_empty_string() -> None:
    assert truncate_html("anything", 0) == ""


# --- realistic documents ---------------------------------------------


def test_realistic_description() -> None:
    node = doc(
        {"type": "heading", "attrs": {"level": 3}, "content": [text("Що зробити")]},
        para(text("Треба полагодити "), text("логін", {"type": "strong"}), text(".")),
        {
            "type": "bulletList",
            "content": [
                {"type": "listItem", "content": [para(text("перевірити токен"))]},
                {"type": "listItem", "content": [para(text("додати тест"))]},
            ],
        },
        {"type": "codeBlock", "content": [text("pytest -q")]},
        para(
            {"type": "mention", "attrs": {"text": "@Іван"}},
            text(" глянь, будь ласка"),
        ),
    )
    assert render_adf(node) == (
        "<b>Що зробити</b>\n"
        "Треба полагодити <b>логін</b>.\n"
        "• перевірити токен\n"
        "• додати тест\n"
        "<pre>pytest -q</pre>\n"
        "<b>@Іван</b> глянь, будь ласка"
    )


def test_empty_document_renders_empty() -> None:
    assert render_adf(doc()) == ""


# --- less common nodes and edges -------------------------------------


def test_status_lozenge_renders_in_brackets() -> None:
    node = doc(para({"type": "status", "attrs": {"text": "READY", "color": "green"}}))
    assert render_adf(node) == "[READY]"


def test_status_without_text_is_dropped() -> None:
    assert render_adf(doc(para({"type": "status", "attrs": {}}))) == ""


def test_date_node_renders_its_timestamp() -> None:
    node = doc(para({"type": "date", "attrs": {"timestamp": "1735689600000"}}))
    assert render_adf(node) == "1735689600000"


def test_expand_is_flattened_to_its_content() -> None:
    node = doc(
        {
            "type": "expand",
            "attrs": {"title": "Деталі"},
            "content": [para(text("сховане"))],
        }
    )
    assert render_adf(node) == "сховане"


def test_inline_card_without_a_url_is_dropped() -> None:
    assert render_adf(doc(para({"type": "inlineCard", "attrs": {}}))) == ""


def test_inline_card_reads_the_nested_data_url() -> None:
    node = doc(para({"type": "inlineCard", "attrs": {"data": {"url": "https://a.test"}}}))
    assert render_adf(node) == '<a href="https://a.test">https://a.test</a>'


def test_malformed_marks_are_skipped() -> None:
    node = doc(para({"type": "text", "text": "текст", "marks": ["strong", None, 42]}))
    assert render_adf(node) == "текст"


def test_link_mark_without_href_stays_plain() -> None:
    node = doc(para(text("текст", {"type": "link", "attrs": {}})))
    assert render_adf(node) == "текст"


def test_top_level_list_input_is_rendered() -> None:
    assert render_adf({"type": "doc", "content": [para(text("а")), para(text("б"))]}) == "а\nб"


def test_stray_content_inside_a_list_is_kept() -> None:
    node = doc(
        {
            "type": "bulletList",
            "content": [
                para(text("не пункт")),
                {"type": "listItem", "content": [para(text("пункт"))]},
            ],
        }
    )
    rendered = render_adf(node)
    assert "не пункт" in rendered
    assert "• пункт" in rendered


def test_empty_list_items_are_skipped() -> None:
    node = doc(
        {
            "type": "bulletList",
            "content": [
                {"type": "listItem", "content": []},
                {"type": "listItem", "content": [para(text("є"))]},
            ],
        }
    )
    assert render_adf(node) == "• є"


def test_list_item_outside_a_list_still_renders() -> None:
    node = doc({"type": "listItem", "content": [para(text("сирітка"))]})
    assert render_adf(node) == "сирітка"


def test_table_ignores_non_row_children_and_empty_rows() -> None:
    node = doc(
        {
            "type": "table",
            "content": [
                para(text("сміття")),
                {"type": "tableRow", "content": [{"type": "tableCell", "content": []}]},
                {
                    "type": "tableRow",
                    "content": [
                        {"type": "tableCell", "content": [para(text("A"))]},
                        "не клітинка",
                    ],
                },
            ],
        }
    )
    assert render_adf(node) == "A"


def test_empty_panel_is_dropped() -> None:
    assert render_adf(doc({"type": "panel", "attrs": {"panelType": "info"}, "content": []})) == ""


def test_empty_heading_is_dropped() -> None:
    assert render_adf(doc({"type": "heading", "attrs": {"level": 1}, "content": []})) == ""


def test_mention_without_a_name_falls_back() -> None:
    assert render_adf(doc(para({"type": "mention", "attrs": {}}))) == "<b>@user</b>"


def test_code_block_language_must_be_alphanumeric() -> None:
    node = doc({"type": "codeBlock", "attrs": {"language": 'c++ evil"x'}, "content": [text("a")]})
    assert render_adf(node) == "<pre>a</pre>"


def test_self_closing_tags_do_not_confuse_the_closer() -> None:
    assert truncate_html("<b>текст<br/>ще</b>", 200) == "<b>текст<br/>ще</b>"


def test_stray_closing_tag_is_tolerated() -> None:
    assert truncate_html("</b>текст", 200) == "</b>текст"


def test_nested_lists_and_raw_strings_in_content() -> None:
    node = {"type": "doc", "content": [[para(text("зі списку"))], "сирий рядок", 7]}
    assert render_adf(node) == "зі списку"


def test_truncation_prefers_a_word_boundary() -> None:
    words = " ".join(f"слово{i}" for i in range(50))
    cut = truncate_html(words, 60)
    assert not cut.rstrip("…").endswith("слов")
    assert cut.endswith("…")


def test_unbalanced_closing_tag_pops_the_stack() -> None:
    # <i> is closed by </b>'s cleanup; nothing should be left dangling.
    assert truncate_html("<b><i>текст</b>", 200) == "<b><i>текст</b>"
