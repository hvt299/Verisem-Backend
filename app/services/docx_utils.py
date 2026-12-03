"""Walk every paragraph of a DOCX file: body paragraphs and tables in document order
(nested tables included), then section headers and footers (COR-20)."""
from typing import Iterator, Optional, Tuple

from docx.document import Document
from docx.oxml.ns import qn
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph


def _cell_fill(cell: _Cell) -> Optional[str]:
    """Background colour of a table cell as 'RRGGBB', or None when it is not shaded."""
    tc_pr = cell._tc.tcPr
    shd = tc_pr.find(qn("w:shd")) if tc_pr is not None else None
    fill = shd.get(qn("w:fill")) if shd is not None else None
    if not fill or fill.lower() == "auto" or len(fill) != 6:
        return None
    return fill.upper()


def _iter_block(parent, fill: Optional[str]) -> Iterator[Tuple[Paragraph, Optional[str]]]:
    element = parent.element.body if isinstance(parent, Document) else parent._element
    for child in element.iterchildren():
        if child.tag == qn("w:p"):
            yield Paragraph(child, parent), fill
        elif child.tag == qn("w:tbl"):
            table = Table(child, parent)
            for row in table.rows:
                for cell in row.cells:
                    yield from _iter_block(cell, _cell_fill(cell) or fill)


def iter_docx_paragraphs(document: Document) -> Iterator[Tuple[Paragraph, Optional[str]]]:
    """Yield (paragraph, background fill 'RRGGBB' or None) for the whole document.
    A merged cell appears once per grid position in python-docx, so repeated cells are skipped."""
    seen = []  # the lxml elements themselves (identity), kept alive so proxies are not recycled

    def once(items):
        for para, fill in items:
            if not any(para._element is e for e in seen):
                seen.append(para._element)
                yield para, fill

    yield from once(_iter_block(document, None))
    for section in document.sections:
        for part in (section.header, section.first_page_header, section.even_page_header,
                     section.footer, section.first_page_footer, section.even_page_footer):
            # A linked part has no definition of its own; reading it would create one.
            if not part.is_linked_to_previous:
                yield from once(_iter_block(part, None))


def docx_plain_text(document: Document) -> str:
    return "\n".join(p.text for p, _ in iter_docx_paragraphs(document))
