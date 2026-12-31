import re
from typing import Optional

import nh3

# Chỉ giữ các thẻ mà RichTextEditor (CKEditor) sinh ra, loại bỏ script, event handler, iframe, link javascript:
RICH_TEXT_TAGS = {"p", "br", "h2", "h3", "h4", "strong", "b", "em", "i", "u", "s", "a", "ul", "ol", "li", "blockquote", "span"}
RICH_TEXT_ATTRIBUTES = {
    "a": {"href", "target"},
    "p": {"style"}, "h2": {"style"}, "h3": {"style"}, "h4": {"style"}, "li": {"style"},
}
# SEC-16: `style` stays only for what the editor writes (Alignment -> text-align,
# IndentBlock -> margin-left/right). Everything else (background:url(...), position:fixed,
# overlays that cover the page) is dropped. <img> is not allowed: the editor has no image
# plugin; job/blog images go through the separate banner and gallery fields.
RICH_TEXT_STYLE_PROPERTIES = {"text-align", "margin-left", "margin-right"}


def sanitize_rich_html(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    return nh3.clean(
        value,
        tags=RICH_TEXT_TAGS,
        attributes=RICH_TEXT_ATTRIBUTES,
        url_schemes={"http", "https", "mailto"},
        link_rel="noopener noreferrer",
        filter_style_properties=RICH_TEXT_STYLE_PROPERTIES,
    )


# Articles only: pictures the admin uploaded from the editor (Cloudinary), with a caption. Another
# host could change the picture later or count the readers.
ARTICLE_IMAGE_HOST = "https://res.cloudinary.com/"


def _article_attribute(tag: str, name: str, value: str) -> Optional[str]:
    if tag == "img" and name == "src":
        return value if value.startswith(ARTICLE_IMAGE_HOST) else None
    if tag == "figure" and name == "class":
        return "image"
    return value


def sanitize_article_html(value: Optional[str]) -> str:
    html = nh3.clean(
        value or "",
        tags=RICH_TEXT_TAGS | {"figure", "img", "figcaption"},
        attributes={**RICH_TEXT_ATTRIBUTES, "img": {"src", "alt", "width", "height"}, "figure": {"class"}},
        attribute_filter=_article_attribute,
        url_schemes={"http", "https", "mailto"},
        link_rel="noopener noreferrer",
        filter_style_properties=RICH_TEXT_STYLE_PROPERTIES,
    )
    return re.sub(r"<img(?![^>]*\ssrc=)[^>]*>", "", html)  # a picture whose address was refused
