"""The block-level content graph.

`ch.blocks` is a flat, ordered tuple; nesting (list items, table cells,
definition terms/definitions) lives inside the owning block. Identity is
positional — `{chapter_index}/b{ordinal}` — so it survives republishing and can
anchor annotations and reading positions.

Nothing is dropped because it is inconvenient: `<script>`, `<nav>`, `<table>`
and MathML are all reported as what they are. Sanitising for display is the
consumer's decision, and is unrecoverable if done here.
"""

from __future__ import annotations

import re
from dataclasses import replace
from types import MappingProxyType

from .hrefs import normalize_href, split_fragment
from .model import (
    DEFINITION_LIST,
    FIGURE,
    FOOTNOTE_REF,
    HEADING,
    LIST,
    MATH,
    PAGE_BREAK,
    PARAGRAPH,
    PREFORMATTED,
    QUOTE,
    TABLE,
    Block,
    Image,
)
from .xmlutil import epub_type, local_name, text_of


def _freeze_block(block: Block) -> Block:
    """Return a copy of `block` whose `attributes` can no longer be written.

    `Block` is a frozen dataclass, which stops a field being rebound but not
    the dict that field points at. The parsed graph is memoised and shared, so
    one consumer's write would be every later reader's read — and the same
    `Block` objects are served to reentrant parses. `items` and `rows` are
    frozen recursively.
    """
    new_items = tuple(_freeze_block(item) for item in block.items)
    new_rows = tuple(tuple(_freeze_block(cell) for cell in row) for row in block.rows)
    return replace(
        block,
        attributes=MappingProxyType(dict(block.attributes)),
        items=new_items,
        rows=new_rows,
    )


HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
QUOTE_TAGS = {"blockquote", "q"}
PREFORMATTED_TAGS = {"pre", "code", "kbd", "samp", "tt"}
MATH_TAGS = {"math"}
CONTAINER_TAGS = {"aside", "section", "nav", "header", "footer", "article", "div"}
# `epub:type="pagebreak"` appears 516 times in the corpus.
PAGEBREAK_MARKERS = {"pagebreak", "page-break"}
# 11,106 footnote markers across 26 books in the corpus. `foot` is a token of
# its own, not a prefix of `footnote`: 自由的窄廊 writes every marker as
# `href="ch1.xhtml#foot-1"` with `class="ref"` — no semantic type, no footnote
# class — and names each note's element `id="foot-1"`, so the fragment is the
# only thing that says what the link is.
FOOTNOTE_CLASS = re.compile(r"(^|[-_ ])(fn|footnote|foot|noteref|endnote)([-_ ]|$)")
# Word and Calibre pipelines name footnotes with compact ids that carry no
# separator and no semantics: fn674, _ftn5, note12, endnote-2. The token
# list mirrors FOOTNOTE_CLASS; the compact forms are what those exports emit.
COMPACT_FRAGMENT = re.compile(r"^(?:_?ftn|fn|footnote|foot|note|endnote)[-_.]?\d+$")
# A marker printed as a circled or parenthesised digit — ①②③, ⑴⑵, ❶❷. A CJK
# edition uses these where a Latin book prints a bare `1`; the marker then
# carries no semantic type, no footnote class and an id no scheme recognises
# (Cambridge History of Republican China prints 6,336 of them). The note's own
# back-link is the same shape, so the printed text alone cannot decide which is
# which — direction does (see `_sweep_symbol_markers`).
FOOTNOTE_SYMBOL = re.compile(
    "[\u2460-\u2473\u24ea\u2474-\u2487\u2488-\u249b\u2776-\u2793]+"
)

MEDIA_TYPES_BY_SUFFIX = {
    "jpg": "image/jpeg", "jpeg": "image/jpeg", "jpe": "image/jpeg",
    "png": "image/png", "gif": "image/gif", "svg": "image/svg+xml",
    "webp": "image/webp", "tiff": "image/tiff", "bmp": "image/bmp",
}


class _Builder:
    """Walks one content document, emitting blocks in document order.

    A single monotonic counter numbers every block, top-level and nested, so
    ids are unique within a chapter and stable across re-parses.
    """

    def __init__(self, book, chapter_index: int, href: str):
        self.book = book
        self.chapter_index = chapter_index
        self.href = href
        self.blocks: list[Block] = []
        self._ordinal = 0
        self._by_dom_id: dict[str, str] = {}
        self._dom_id_block: dict[str, Block] = {}
        self._emitted: dict[int, tuple[object, Block]] = {}
        # Elements whose own tail was already folded into a block's text by
        # `text_of`. The walker emits loose text around blocks, and must not
        # emit these tails a second time. Refs are held so `id()` stays valid
        # (see `_emitted` above for why identity is kept this way).
        self._tail_consumed: set[int] = set()
        self._tail_refs: list = []
        self._pending_element = None
        self._pending_dom_id: str | None = None
        self._seen_refs: dict[int, object] = {}  # id(element) -> element
        self.base = href  # relative hrefs resolve against this document

    # -- emission --------------------------------------------------------

    def make(self, kind: str, **kwargs) -> Block:
        """Create a block with the next ordinal."""
        self._ordinal += 1
        block = Block(id=f"c{self.chapter_index:04d}/b{self._ordinal:04d}",
                      kind=kind, **kwargs)
        dom_id, self._pending_dom_id = self._pending_dom_id, None
        element, self._pending_element = self._pending_element, None
        if element is not None:
            # Which element this block was emitted from. The element is held
            # strongly: keying on `id(element)` alone would alias once lxml
            # recycles a proxy, which silently mis-attributes every later id.
            self._emitted[id(element)] = (element, block)
        if dom_id:
            self._by_dom_id.setdefault(dom_id, block.id)
            self._dom_id_block.setdefault(dom_id, block)
            block.attributes["dom_ids"] = block.attributes.get("dom_ids", ()) + (dom_id,)
        self.blocks.append(block)
        return block

    def emit(self, element, kind: str, **kwargs) -> Block:
        """Create a block, recording the element's DOM id for link resolution."""
        self._pending_dom_id = element.get("id")
        self._pending_element = element
        return self.make(kind, **kwargs)

    def _text(self, element, *, skip_tags=(), skip_sep: str = "") -> str:
        """`text_of`, recording that the element's own tail is now spoken for.

        `text_of` reads an element's tail as well as its content, so a block
        built from it already carries the prose that follows the element. The
        walker emits loose text around blocks and consults this record so that
        prose is never counted twice.
        """
        self._tail_consumed.add(id(element))
        self._tail_refs.append(element)
        return text_of(element, skip_tags=skip_tags, skip_sep=skip_sep)

    def sub(self, fn, *args, **kwargs) -> tuple[Block, ...]:
        """Build nested blocks *without* adding them to the flat sequence.

        Nesting lives inside the owning block: nested blocks are reached
        through `Block.items` / `Block.rows`, not through `ch.blocks`. The
        ordinal counter keeps advancing, so nested ids stay unique and stable.
        """
        outer_blocks = self.blocks
        self.blocks = []
        try:
            fn(*args, **kwargs)
            return tuple(self.blocks)
        finally:
            self.blocks = outer_blocks

    # -- walking ---------------------------------------------------------

    def walk(self, parent, in_footnote: bool = False) -> None:
        """Visit children in order, keeping the loose text around them.

        Text that owns no block lives in two places a child-only walk never
        reads: the parent's own `.text`, before its first child, and each
        child's `.tail`. Real books put whole paragraphs there. A chapter of
        *On China* holds its lead-in prose in the div's own text beside a
        nested div; a chapter of *Sheng Si Suo* holds 13,700 characters in
        `<br/>` tails inside a div that also contains a list, and parsed to
        185 characters (PITFALLS §1). A child whose tail `text_of` already
        folded into its block is skipped, so nothing is counted twice.
        """
        self._loose_text(parent.text, in_footnote)
        for child in parent:
            if isinstance(getattr(child, "tag", None), str):
                self.visit(child, in_footnote)
                if id(child) in self._tail_consumed:
                    continue  # its tail is already part of its own block
            self._loose_text(getattr(child, "tail", None), in_footnote)

    def _loose_text(self, text, in_footnote: bool) -> None:
        """Prose sitting between blocks becomes a paragraph of its own.

        Only whitespace is ignored: blank lines between elements are layout,
        not content, and emitting them would add empty blocks everywhere.
        """
        if not text:
            return
        collapsed = " ".join(text.split())
        if not collapsed:
            return
        attributes = {"footnote": True} if in_footnote else {}
        self.make(PARAGRAPH, text=collapsed, attributes=attributes)

    def visit(self, element, in_footnote: bool = False) -> None:
        tag = local_name(element)
        types = set(epub_type(element))

        if tag == "head":
            # `<title>` and head metadata are not body prose; keep only
            # `<script>`/`<style>` per "parse, don't judge".
            for child in element:
                if local_name(child) in ("script", "style"):
                    self.visit(child, in_footnote)
            return
        if PAGEBREAK_MARKERS & types or tag == "pagebreak":
            self.emit(element, PAGE_BREAK)
            return
        if tag in HEADING_TAGS:
            self.emit(element, HEADING, text=self._text(element) or None,
                      images=self._images_of(_iter_tag(element, "img")),
                      attributes={"level": int(tag[1])})
            return
        if tag == "img":
            self._figure_images(element, self._images_of([element]))
            return
        if tag == "p":
            self._paragraph(element, in_footnote)
            return
        if tag in QUOTE_TAGS:
            self.emit(element, QUOTE, text=self._text(element) or None,
                      images=self._images_of(_iter_tag(element, "img")))
            return
        if tag in PREFORMATTED_TAGS:
            self.emit(element, PREFORMATTED, text=self._text(element) or None,
                      images=self._images_of(_iter_tag(element, "img")))
            return
        if tag in MATH_TAGS or "mathml" in types:
            self.emit(element, MATH, text=self._text(element) or None,
                      attributes=_math_attrs(element))
            return
        if tag == "table":
            self._table(element)
            return
        if tag == "svg":
            # A cover wrapped in SVG: report the images it references.
            images = self._svg_images(element)
            if images:
                self.emit(element, FIGURE, images=images)
            else:
                self.walk(element, in_footnote)
            return
        if tag in ("ul", "ol"):
            self._list(element, in_footnote)
            return
        if tag == "dl":
            self._definition_list(element)
            return
        if tag == "figure":
            self._figure(element)
            return
        if tag == "a" and self._is_footnote_ref(element):
            self._footnote_ref(element)
            return
        if tag in ("script", "style"):
            # Parse, don't judge: reported, with its text, as its own block.
            self.emit(element, PARAGRAPH, text=self._text(element) or None,
                      attributes={"element": tag})
            return
        if tag in CONTAINER_TAGS:
            self._div(element, in_footnote, types)
            return
        if _holds_bare_text(element):
            # Prose sitting directly in a wrapper, with no <p> of its own.
            self._paragraph(element, in_footnote)
            return
        # Unknown inline or wrapper: recurse, so nothing is silently lost.
        self.walk(element, in_footnote)

    def _container(self, element, in_footnote: bool, types: set[str]) -> None:
        """A structural element: recurse, keeping its `epub:type` refinement.

        Corpus-observed refinements: footnote, bodymatter, frontmatter,
        backmatter, landmarks, titlepage, warning.
        """
        role = next(iter(sorted(types)), None)
        note = in_footnote or role in ("footnote", "footnote-body", "endnote")
        before = len(self.blocks)
        self.walk(element, note)
        produced = self.blocks[before:]
        if role:
            for block in produced:
                block.attributes.setdefault("role", role)
        # A container's own `id` is a link target as well — real books hang a
        # note id on the wrapping `<div epub:type="footnote">` rather than on
        # the paragraph inside it. Ownership is settled uniformly for every
        # element by `_claim_stray_ids` after the walk, so nothing to do here.

    def _div(self, element, in_footnote: bool, types: set[str]) -> None:
        """Decide whether a container element is a paragraph or just structure.

        Three real conventions, all of which cost text when mishandled:

        - Calibre marks body text by class (`p-indent`, `p-br`, `p-blanc`) and
          emits no `<p>` at all. Treating every div as structure lost all 79
          chapters of *Killing Lincoln*.
        - Chinese novels put whole pages of prose directly in a `<div>` with
          only `<br/>` between paragraphs. Recursing finds nothing, so ~130
          readable books parsed to empty.
        - A genuine wrapper (`<section>`, `<aside>`) holds blocks and is left
          to recurse.
        """
        if local_name(element) == "div" and (
            _is_paragraph_div(element) or _holds_bare_text(element)
        ):
            self._paragraph(element, in_footnote)
            return
        self._container(element, in_footnote, types)

    def _paragraph(self, element, in_footnote: bool) -> None:
        images = self._images_of(_iter_tag(element, "img"))
        maths = list(_iter_tag(element, "math"))
        if images and not text_of(element, include_tail=False):
            self._figure_images(element, images)
            return
        attributes: dict = {}
        if in_footnote:
            attributes["footnote"] = True
        text = self._text(element, skip_tags=MATH_TAGS) or None
        self.emit(element, PARAGRAPH, text=text,
                  images=images, attributes=attributes)
        # Inline math is still a first-class block; it just is not also prose.
        for math in maths:
            self.emit(math, MATH, text=text_of(math, include_tail=False) or None,
                      attributes=_math_attrs(math))
        # A noteref marker inside prose is a graph edge of its own, so that
        # `target_id` resolution has something to attach to.
        for anchor in _iter_tag(element, "a"):
            if self._is_footnote_ref(anchor):
                self._footnote_ref(anchor)

    # -- footnotes -------------------------------------------------------

    @staticmethod
    def _is_footnote_ref(element) -> bool:
        """A link out to a note: `epub:type="noteref"`, a class, or href shape.

        The href shape covers both the separator-style fragments real books
        emit (`fn_1`, `note-2`) and the compact ids of Word/Calibre pipelines
        (`fn674`, `_ftn5`, `note12`) — the fragment is compared after
        decoding, whatever file the href points into.
        """
        if "noteref" in set(epub_type(element)):
            return True
        if FOOTNOTE_CLASS.search(element.get("class") or ""):
            return True
        href = element.get("href") or ""
        if not href:
            return False
        _, fragment = split_fragment(href)
        if not fragment:
            return False
        return bool(FOOTNOTE_CLASS.search(fragment) or COMPACT_FRAGMENT.match(fragment))

    def _footnote_ref(self, element) -> None:
        """A noteref marker: a graph edge, resolved to `target_id`."""
        href = element.get("href") or ""
        _, frag = split_fragment(href)
        attributes = {"href": href}
        if frag:
            attributes["fragment"] = frag
        # The marker's printed text is the anchor's own content — not the
        # prose that follows it, which text_of folds in from the tail.
        text = " ".join("".join(element.itertext()).split()) or None
        # Remember this exact anchor element so the completion sweeps do not
        # report it a second time. Holding the element strongly prevents lxml
        # from recycling the proxy and aliasing `id(element)`.
        self._seen_refs[id(element)] = element
        self.emit(element, FOOTNOTE_REF, text=text, attributes=attributes)

    def _sweep_symbol_markers(self, root) -> None:
        """Report markers printed as a footnote symbol rather than named as one.

        A CJK edition may print a note's marker as a circled digit (①②③) and
        give it no semantic type, no footnote class and an id no scheme
        recognises. The note's own back-link is the same shape, so the printed
        text alone cannot decide which is which — direction does: a marker
        points *forward* to its note, a back-link points back to the marker.
        Only forward links are reported, so a note's back-link stays a native
        link and still jumps to the marker.
        """
        order = {block.id: i for i, block in enumerate(self.blocks)}
        for element in _iter_tag(root, "a"):
            if id(element) in self._seen_refs:
                continue
            text = " ".join("".join(element.itertext()).split())
            if not FOOTNOTE_SYMBOL.fullmatch(text):
                continue
            _, fragment = split_fragment(element.get("href") or "")
            if not fragment:
                continue
            owner = _owning_block(self, element)
            target = self._by_dom_id.get(fragment)
            # A note's own anchor heads the note's paragraph; a marker sits
            # inside prose. An anchor that opens its own block is therefore the
            # note's back-link, not a marker — and this holds across documents,
            # where the marker and its note cannot be compared by position.
            if owner is not None and (owner.text or "").lstrip().startswith(text):
                continue
            # Same document: a target that does not follow the marker is the
            # marker's own back-link too. A target this document does not own
            # (a marker into another chapter) cannot be compared, and is taken
            # as forward.
            if owner is not None and target is not None:
                if order.get(target, 0) <= order.get(owner.id, 0):
                    continue
            self._footnote_ref(element)

    def _resolve_footnotes(self, blocks) -> None:
        """Turn footnote fragments into block ids — the graph edge.

        Resolution prefers a DOM id seen in this document; a link to another
        content document is resolved through the spine instead.
        """
        for block in self._all_blocks(blocks):
            attributes = block.attributes
            frag = attributes.pop("fragment", None)
            if not frag and attributes.get("href"):
                _, frag = split_fragment(attributes["href"])
            if not frag:
                continue
            target = self._by_dom_id.get(frag) or self._cross_document(attributes["href"])
            attributes["target_id"] = target

    @staticmethod
    def _all_blocks(blocks):
        for block in blocks:
            yield from block

    def _cross_document(self, href: str) -> str | None:
        """A link leaving this chapter: find the id in the target chapter."""
        raw, frag = split_fragment(href)
        if not frag:
            return None
        if raw:
            # Resolve against this content document's directory, then the OP's.
            chapter = self.book.chapter_for(raw, frag, base=self.href)
            if chapter is None or chapter.index == self.chapter_index:
                return None
        else:
            # A bare `#fn_5` names no document, and the id recurs across
            # chapters, so try every document that declares it and take the
            # first that both lies in the spine and actually owns the id.
            for holder in self.book.find_element_id(frag) or ():
                if holder == self.href:
                    continue
                chapter = self.book.chapter_for(holder, frag)
                if chapter is None or chapter.index == self.chapter_index:
                    continue
                for block in chapter.blocks:  # parses that chapter on demand
                    for node in block:  # the target may be nested
                        if frag in node.attributes.get("dom_ids", ()):
                            return node.id
            # A target in a notes file outside the spine is a real reference
            # with no addressable block, so it stays unresolved by design.
            return None
        for block in chapter.blocks:  # parses that chapter on demand
            for node in block:  # the target may be nested (a list item, a cell)
                if frag in node.attributes.get("dom_ids", ()):
                    return node.id
        return None

    # -- containers ------------------------------------------------------

    def _list(self, element, in_footnote: bool) -> None:
        """A list owns its items; a nested list lives inside its item."""
        ordered = local_name(element) == "ol"
        items = self.sub(self._list_items, element, in_footnote)
        self.emit(element, LIST, items=items, ordered=ordered,
                  attributes={"start": element.get("start")})

    def _list_items(self, element, in_footnote: bool) -> None:
        for li in element:
            if local_name(li) != "li":
                continue
            nested = self.sub(self._nested_lists, li, in_footnote) if self._has_list(li) else ()
            self._pending_dom_id = li.get("id")
            self._pending_element = li
            text = self._text(li, skip_tags=("ul", "ol", "dl"), skip_sep=" ") or None
            images = self._images_of(_iter_tag(li, "img", skip_tags=("ul", "ol", "dl")))
            self.make(LIST, text=text, items=nested, images=images,
                      attributes={"element": "li"})

    def _nested_lists(self, li, in_footnote: bool) -> None:
        for child in li:
            name = local_name(child)
            if name in ("ul", "ol"):
                self._list(child, in_footnote)
            elif name == "dl":
                self._definition_list(child)

    @staticmethod
    def _has_list(element) -> bool:
        return any(local_name(c) in ("ul", "ol", "dl") for c in element)

    def _definition_list(self, element) -> None:
        """`dt`/`dd` pairs; each definition carries the term it glosses."""
        items = self.sub(self._definition_items, element)
        self.emit(element, DEFINITION_LIST, items=items)

    def _definition_items(self, element) -> None:
        term = ""
        for child in element:
            tag = local_name(child)
            if tag == "dt":
                text = self._text(child)
                term = f"{term} {text}" if term else text
            elif tag == "dd":
                # `make` rather than `emit`: the dd's own block must register as
                # the owner of its id, so that a noteref pointing at `#fn1`
                # resolves to the definition's text and not to the whole list.
                self._pending_dom_id = child.get("id")
                self._pending_element = child
                images = self._images_of(_iter_tag(child, "img", skip_tags=("ul", "ol", "dl")))
                self.make(DEFINITION_LIST, text=self._text(child) or None,
                          images=images,
                          attributes={"term": term, "glossdef": True})
                term = ""

    def _table(self, element) -> None:
        # Cells are numbered too (ids must be unique within the chapter) but
        # they belong to the table, not to the flat `ch.blocks` sequence.
        outer, self.blocks = self.blocks, []
        try:
            rows = []
            for tr in _iter_tag(element, "tr"):
                cells = [
                    self._cell(cell)
                    for cell in tr
                    if local_name(cell) in ("td", "th")
                ]
                if cells:
                    rows.append(tuple(cells))
        finally:
            self.blocks = outer
        self.emit(element, TABLE, rows=tuple(rows),
                  header_rows=_header_rows(rows),
                  attributes={"caption": self._caption_of(element)})

    def _cell(self, cell) -> Block:
        self._pending_dom_id = cell.get("id")
        self._pending_element = cell
        return self.make(PARAGRAPH, text=self._text(cell) or None,
                         images=self._images_of(_iter_tag(cell, "img")),
                         attributes={"element": local_name(cell)})

    @staticmethod
    def _caption_of(element) -> str | None:
        for child in element:
            if local_name(child) == "caption":
                return text_of(child) or None
        return None

    def _figure(self, element) -> None:
        images = self._images_of(_iter_tag(element, "img"))
        caption = ""
        for child in element:
            if local_name(child) == "figcaption":
                caption = text_of(child)
        self.emit(element, FIGURE, images=images, text=caption or None,
                  attributes={"caption": caption or None})

    def _figure_images(self, element, images) -> None:
        self.emit(element, FIGURE, images=tuple(images))

    # -- images ----------------------------------------------------------

    def _images_of(self, img_elements) -> tuple[Image, ...]:
        """Resolve `<img src>` to zip members.

        No size is measured: the renderer sizes images from the book's own
        attributes while rendering the same XHTML.
        """
        images: list[Image] = []
        for img in img_elements:
            src = (img.get("src") or img.get("{http://www.w3.org/1999/xlink}href")
                   or img.get("xlink:href") or img.get("href"))
            if not src:
                continue
            path = normalize_href(src, self.base)
            if not path or not self.book.has(path):
                continue  # external or dangling: not a member of this archive
            images.append(Image(path=path, media_type=self._media_type_for(path),
                                alt=img.get("alt"), _book=self.book))
        return tuple(images)

    def _svg_images(self, element) -> tuple[Image, ...]:
        """Images embedded in SVG, as `<image xlink:href="...">`.

        Real books wrap a cover in an SVG with a `viewBox` and an `<image>`
        child rather than using `<img>`; those references are still images in
        the archive and are reported as such.
        """
        found = []
        for node in element.iter():
            if local_name(node) != "image":
                continue
            # lxml's HTML parser leaves `xlink:href` as a literal prefixed name
            # rather than expanding it to a Clark-notation attribute, while an
            # XML parse expands it. Accept whichever form arrived.
            src = (node.get("{http://www.w3.org/1999/xlink}href")
                   or node.get("xlink:href") or node.get("href"))
            if not src:
                continue
            path = normalize_href(src, self.base)
            if not path or not self.book.has(path):
                continue
            found.append(Image(path=path, media_type=self._media_type_for(path),
                               _book=self.book))
        return tuple(found)

    def _media_type_for(self, path: str) -> str | None:
        for entry in self.book.manifest.values():
            if entry["href"] == path:
                return entry["media_type"]
        suffix = path.rsplit(".", 1)[-1].lower()
        return MEDIA_TYPES_BY_SUFFIX.get(suffix)


def _iter_tag(element, name: str, *, skip_tags=()):
    """Yield descendants (and self when unfiltered) matching `local_name`."""
    if not skip_tags:
        for node in element.iter():
            if local_name(node) == name:
                yield node
        return
    for child in element:
        tag = local_name(child)
        if tag == name:
            yield child
        if tag and tag not in skip_tags:
            yield from _iter_tag(child, name, skip_tags=skip_tags)


# Calibre and the publishers that copy it mark body text with a class rather than
# with `<p>`: `p-indent`, `p-br`, `p-blanc`. A div wearing one of these is a
# paragraph, not structure.
#
# Only the explicit convention is honoured. A "does this div merely hold text?"
# heuristic looks tempting and is wrong: it swallows `<body>` and `<section>`,
# collapsing a whole document into a single block.
PARAGRAPH_DIV_CLASS = re.compile(r"(^|\s)p-(indent|br|blanc|continuance)\b")


def _is_paragraph_div(element) -> bool:
    """True when a `<div>` is a Calibre-style paragraph rather than a container."""
    return bool(PARAGRAPH_DIV_CLASS.search(element.get("class") or ""))


# Tags that make an element a block in its own right. A wrapper containing any
# of these is structure, not a paragraph, however much text it also holds.
BLOCK_TAGS = frozenset({
    "address", "article", "aside", "blockquote", "dd", "div", "dl", "dt",
    "figure", "figcaption", "footer", "form", "h1", "h2", "h3", "h4", "h5",
    "h6", "header", "hr", "img", "li", "math", "nav", "ol", "p", "pre",
    "section", "table", "tbody", "td", "tfoot", "th", "thead", "tr", "ul",
})


def _holds_bare_text(element) -> bool:
    """True when a wrapper's own prose is the content, with no block inside.

    Chinese novels in the corpus put whole pages of text directly in a `<div>`,
    separated by `<br/>`, with no `<p>` anywhere. Recursing into such an element
    finds nothing, and the text is silently lost — 130+ books that a reader can
    plainly read came out empty.

    Two details make this harder than it looks:

    - The prose lives in the *tails* between the `<br/>` elements, not in the
      element's own `.text`, which is usually just indentation whitespace.
    - The wrapper may also hold a heading, so "contains a block" is not by
      itself disqualifying. What disqualifies it is a block that *contains the
      prose* — a `<p>` or `<div>` means the text is already someone's job.
      A heading followed by loose text is a page, and the loose text is the
      part that would otherwise be lost.
    """
    own = (element.text or "").strip()
    tails = "".join(
        (child.tail or "")
        for child in element
        if local_name(child) == "br"
    ).strip()
    if not (own or tails):
        return False
    for child in element:
        tag = local_name(child)
        if not tag:
            continue
        if tag in HEADING_TAGS or tag in ("br", "hr", "img", "span", "a", "em",
                                          "strong", "b", "i", "sup", "sub"):
            continue  # inline or heading: not a container for the prose
        if tag in BLOCK_TAGS:
            return False  # a real block inside: the text is already handled
    return True


def _header_rows(rows) -> int:
    """Count the leading rows made entirely of `<th>` cells."""
    count = 0
    for row in rows:
        if all(cell.attributes.get("element") == "th" for cell in row):
            count += 1
        else:
            break
    return count


def _math_attrs(element) -> dict:
    """Preserve the MathML structure as an attribute payload.

    Math has 0 occurrences across the corpus (301 books, 15,350 chapters), so
    this path is spec-derived and exercised only by hand-written fixtures:
    specification-correct, empirically unvalidated until a real math EPUB
    appears.
    """
    def walk(node):
        tag = node.tag if isinstance(node.tag, str) else None
        if tag is None:
            return None
        return {
            "tag": tag.rsplit("}", 1)[-1].rsplit(":", 1)[-1],
            "text": (node.text or "").strip() or None,
            "children": [c for c in (walk(child) for child in node) if c],
        }

    return {"mathml": walk(element)}


def parse_document(book, chapter_index: int, href: str) -> tuple[Block, ...]:
    """Parse one content document into its ordered block tuple.

    The built blocks are stashed before footnote resolution runs: resolving
    a cross-document marker parses the target chapter, and two chapters
    whose notes reference each other would otherwise re-enter each other's
    parse until the stack gives up (four corpus books did exactly that).
    A reentrant `Chapter.blocks` access is served from the stash, so every
    chapter parses once no matter how the references weave.
    """
    root = book.read_parsed(href)
    if root is None:
        return ()
    builder = _Builder(book, chapter_index, href)
    builder.walk(root)
    _claim_stray_ids(builder, root)
    _sweep_unclaimed_refs(builder, root)
    builder._sweep_symbol_markers(root)
    blocks = tuple(builder.blocks)
    stash_key = (id(book), chapter_index)
    parse_stash[stash_key] = blocks
    try:
        builder._resolve_footnotes(builder.blocks)
        # Freeze attribute dicts to enforce immutability of Block after parsing.
        frozen_blocks = tuple(_freeze_block(b) for b in builder.blocks)
        return frozen_blocks
    finally:
        parse_stash.pop(stash_key, None)


# Blocks built but not yet footnote-resolved, keyed by (id(book), index).
# Lives only for the duration of one parse; see parse_document.
parse_stash: dict = {}


def _sweep_unclaimed_refs(builder: "_Builder", root) -> None:
    """Report footnote markers that no block branch carried inline.

    Paragraphs report the anchors inside them; headings, quotes, table
    cells and captions have no such loop, and a marker hung on a chapter
    title (edition notes, as in one real export) would otherwise vanish.
    Swept markers join the end of the flat sequence: their position is the
    document's, their internal order is the graph's own.
    """
    for element in _iter_tag(root, "a"):
        if id(element) in builder._seen_refs:
            continue
        if _Builder._is_footnote_ref(element):
            builder._footnote_ref(element)


def _claim_stray_ids(builder, root) -> None:
    """Point every remaining element `id` at the block that contains it.

    Publishers hang ids on wrappers rather than on the text they wrap: a note
    id on `<div epub:type="footnote">`, a backlink id on a bare `<span>`. Those
    are still link targets, so each unclaimed id is attributed to the nearest
    enclosing block. Without this, a book's endnotes parse but never resolve.

    An id must resolve to exactly one block, and the block that owns the
    *nearest enclosing element* is the right one: a `<div id="fn_5">` inside a
    list `<li>` should point at that li's block, not at the enclosing `<ol>`.
    Ownership is decided by the DOM, by finding the closest ancestor-or-self
    that a block was emitted from.
    """
    for node in root.iter():
        if not isinstance(getattr(node, "tag", None), str):
            continue
        dom_id = node.get("id")
        if not dom_id:
            continue
        block = _owning_block(builder, node)
        if block is None:
            continue
        builder._by_dom_id[dom_id] = block.id
        _attach_dom_id(builder, block, dom_id)


def _attach_dom_id(builder, block, dom_id: str) -> None:
    prev = builder._dom_id_block.get(dom_id)
    if prev is not None and prev is not block:
        stale = prev.attributes.get("dom_ids", ())
        if dom_id in stale:
            prev.attributes["dom_ids"] = tuple(d for d in stale if d != dom_id)
    known = block.attributes.get("dom_ids", ())
    if dom_id not in known:
        block.attributes["dom_ids"] = known + (dom_id,)
    builder._dom_id_block[dom_id] = block


def _owning_block(builder, node):
    """The block that owns the element carrying `id`, or None.

    Ownership is the DOM's own answer, not a guess. A block was emitted *from*
    one element and owns that element, so ownership resolves in three steps,
    most specific first:

    1. the element itself, if a block was emitted from it;
    2. a block emitted from one of its *descendants* — a `<div id="fn">` that
       merely wraps a `<p>` owns that paragraph's block;
    3. the nearest ancestor-or-self that emitted a block.

    Step 3 alone leaves ids unresolved whenever a publisher wraps content in
    bare `<div>`s: a real book's 40 endnotes all sat on a `<div>` whose only
    child was the paragraph holding the note's text.
    """
    entry = builder._emitted.get(id(node))
    if entry is not None:
        return entry[1]
    for descendant in node.iterdescendants():
        entry = builder._emitted.get(id(descendant))
        if entry is not None:
            return entry[1]
    for candidate in node.iterancestors():
        entry = builder._emitted.get(id(candidate))
        if entry is not None:
            return entry[1]
    return None
