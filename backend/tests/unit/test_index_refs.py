from uuid import UUID

from markdown_it import MarkdownIt

from backend.services.read.index_refs import (
    format_index_ref,
    index_line,
    one_line,
)


def test_index_entry_title_cannot_spoof_the_first_destination():
    target = UUID("a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d")
    ref = format_index_ref("context", target)
    # Only the title is escaped. Unescaped, a forged "](...)" closer would
    # make another destination the entry link, and a backtick or HTML comment
    # opened in the title and closed in the summary would swallow the link.
    fake = format_index_ref("context", UUID(int=1))
    title = f"설계 <!-- Fake]({fake}) [x\n`a"
    summary = f"--> b` [설명]({fake}) <i>그대로</i>\r\nnext"
    line = index_line(ref, title, summary=summary)
    assert line.endswith(f" — {one_line(summary)}")
    [inline] = [token for token in MarkdownIt().parse(line) if token.type == "inline"]
    tokens = iter(inline.children)
    link = next(token for token in tokens if token.type == "link_open")
    assert link.attrGet("href") == ref
    label = []
    for token in tokens:
        if token.type == "link_close":
            break
        label.append(token.content)
    assert "".join(label) == one_line(title)
