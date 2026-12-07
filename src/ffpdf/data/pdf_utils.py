from typing import Any

from pypdf import PdfReader, PdfWriter
from pypdf.errors import PdfReadError, PdfStreamError
from pypdf.generic import (
    ArrayObject,
    Destination,
    DictionaryObject,
    IndirectObject,
    NameObject,
    PdfObject,
    TextStringObject,
)


def copy_outline(
    reader: PdfReader,
    writer: PdfWriter,
    outline: list[Any],
    page_offset: int,
    parent: IndirectObject | None = None,
) -> None:
    """
    Recursively copy a PDF outline tree into a writer, shifting page numbers.

    Traverses `pypdf`'s nested outline structure (where `Destination` objects
    represent bookmark entries and nested `list`s represent children of the
    immediately preceding entry), recalculates each target page using
    `page_offset`, and preserves original text styling (RGB color, bold, and
    italic flags). Broken or external destinations without a valid page number
    are skipped without aborting the remaining outline items.

    Args:
        reader: Source `PdfReader` owning the original outline destinations.
        writer: Target `PdfWriter` receiving the copied outline items.
        outline: Outline list (or nested sublist) extracted from `reader.outline`.
        page_offset: Zero-based starting page index of `reader` inside `writer`,
            added to each destination's original page number.
        parent: Optional outline item reference in `writer` under which the
            copied entries will be nested. If `None`, items are added at the root level.

    Example:
        >>> reader = PdfReader("chapter2.pdf")
        >>> writer = PdfWriter()
        >>> # Suppose chapter1 had 12 pages (indices 0..11)
        >>> copy_outline(reader, writer, reader.outline, page_offset=12)
    """
    last_added_item = parent

    for item in outline:
        if isinstance(item, list):
            # In pypdf, a list represents child bookmarks of the last inserted item
            copy_outline(reader, writer, item, page_offset, parent=last_added_item)
        elif isinstance(item, Destination):
            try:
                orig_page = reader.get_destination_page_number(item)
            except (PdfReadError, PdfStreamError, KeyError, ValueError, IndexError):
                # Skip a single malformed bookmark without losing subsequent ones
                continue

            # Some broken or external bookmarks may return None
            if orig_page is None:
                continue

            new_page = orig_page + page_offset

            # preserves eventual original colors and styles (bold / italic)
            raw_color = getattr(item, "color", None)
            color = tuple(raw_color) if raw_color is not None else None

            font_format = getattr(item, "font_format", None)
            bold = bool(font_format & 2) if isinstance(font_format, int) else False
            italic = bool(font_format & 1) if isinstance(font_format, int) else False

            last_added_item = writer.add_outline_item(
                title=f"{item.title}",
                page_number=new_page,
                parent=parent,
                color=color,
                bold=bold,
                italic=italic,
            )


def _collect_dests_from_tree(
    node: DictionaryObject,
    out: list[tuple[str, PdfObject]],
    visited: set[int] | None = None,
) -> None:
    """
    Recursively extract all `(name, destination)` pairs from a `/Dests` Name Tree.

    Args:
        node: Current Name Tree node dictionary to traverse.
        out: Accumulator list populated in place with `(destination_name, raw_destination)`
            tuples.
        visited: Set of already-visited PDF indirect object IDs (`idnum`) used to
            prevent infinite recursion on cyclic/corrupted Name Trees.

    Example:
        >>> pairs: list[tuple[str, PdfObject]] = []
        >>> dests_tree = reader.trailer["/Root"]["/Names"]["/Dests"].get_object()
        >>> _collect_dests_from_tree(dests_tree, pairs)
        >>> pairs[0]
        ('doc1_section.1', IndirectObject(42, 0, ...))
    """
    if visited is None:
        visited = set()

    if node.indirect_reference is not None:
        if node.indirect_reference.idnum in visited:
            return
        visited.add(node.indirect_reference.idnum)

    if "/Names" in node:
        arr = node["/Names"].get_object()
        if isinstance(arr, ArrayObject):
            for idx in range(0, len(arr) - 1, 2):
                out.append((str(arr[idx]), arr[idx + 1]))

    if "/Kids" in node:
        kids = node["/Kids"].get_object()
        if isinstance(kids, ArrayObject):
            for kid_ref in kids:
                if isinstance(kid_ref, IndirectObject) and kid_ref.idnum in visited:
                    continue
                # Note: the check at the top of the recursive call also adds it,
                # but checking here avoids dereferencing the object unnecessarily.
                kid = kid_ref.get_object()
                if isinstance(kid, DictionaryObject):
                    _collect_dests_from_tree(kid, out, visited)


def collect_named_dests(
    reader: PdfReader,
    writer: PdfWriter,
    page_offset: int,
    out_dests: dict[str, PdfObject],
) -> None:
    """
    Extract already-prefixed Named Destinations from `reader`, remap their page
    references to the cloned pages in `writer`, and store them in `out_dests`.

    Designed to be called once per merged source document before finalizing the
    sorted `/Root -> /Names -> /Dests` tree with `write_named_dests()`.

    Args:
        reader: Source `PdfReader` containing the prefixed named destinations.
        writer: Target `PdfWriter` that already contains the pages added from
            `reader` starting at `page_offset`.
        page_offset: Zero-based starting page index of `reader` inside `writer`.
        out_dests: Accumulator dictionary mapping destination names to remapped
            destination `ArrayObject`s, updated in place.

    Example:
        >>> all_dests: dict[str, PdfObject] = {}
        >>> start_page = len(writer.pages)
        >>> for page in reader.pages:
        ...     writer.add_page(page)
        >>> collect_named_dests(reader, writer, start_page, all_dests)
    """
    root_ref = reader.trailer.get("/Root")
    reader_root = root_ref.get_object() if root_ref is not None else None
    if not isinstance(reader_root, DictionaryObject):
        return

    pairs: list[tuple[str, PdfObject]] = []

    # 1. Collect from /Names -> /Dests (Name Tree)
    if "/Names" in reader_root:
        names_dict = reader_root["/Names"].get_object()
        if isinstance(names_dict, DictionaryObject) and "/Dests" in names_dict:
            dests_tree = names_dict["/Dests"].get_object()
            if isinstance(dests_tree, DictionaryObject):
                _collect_dests_from_tree(dests_tree, pairs)

    # 2. Collect from /Dests in root (PDF 1.1)
    if "/Dests" in reader_root:
        dests_dict = reader_root["/Dests"].get_object()
        if isinstance(dests_dict, DictionaryObject):
            for key, val in dests_dict.items():
                pairs.append((str(key).lstrip("/"), val))

    if not pairs:
        return

    # Map original page idnum -> corresponding page in writer
    page_map: dict[int, IndirectObject] = {}
    for idx, orig_page in enumerate(reader.pages):
        if orig_page.indirect_reference is not None:
            writer_page = writer.pages[page_offset + idx]
            if writer_page.indirect_reference is not None:
                page_map[orig_page.indirect_reference.idnum] = (
                    writer_page.indirect_reference
                )

    # Remap destination object (e.g., [page_ref, /XYZ, left, top, zoom])
    for name, raw_dest in pairs:
        dest_obj = (
            raw_dest.get_object() if isinstance(raw_dest, IndirectObject) else raw_dest
        )

        # In PDF, a destination in the Name Tree can be an Array or a Dict with key /D
        if isinstance(dest_obj, DictionaryObject) and "/D" in dest_obj:
            arr = dest_obj["/D"].get_object()
        else:
            arr = dest_obj

        if isinstance(arr, ArrayObject) and len(arr) > 0:
            first = arr[0]
            if isinstance(first, IndirectObject) and first.idnum in page_map:
                out_dests[name] = ArrayObject([page_map[first.idnum], *arr[1:]])


def write_named_dests(
    writer: PdfWriter,
    dests: dict[str, PdfObject],
) -> None:
    """
    Write all accumulated Named Destinations into `writer`'s sorted
    `/Root -> /Names -> /Dests` name tree in a single pass.

    Merges `dests` with any destinations already present in `writer`, sorts all
    keys lexicographically as required by the PDF specification, and updates the
    `/Limits` array.

    Args:
        writer: Target `PdfWriter` whose `/Dests` name tree will be populated.
        dests: Mapping of destination names to remapped destination objects.

    Example:
        >>> write_named_dests(writer, all_dests)
    """
    if not dests:
        return

    writer_root = writer.root_object
    if "/Names" not in writer_root:
        writer_root[NameObject("/Names")] = DictionaryObject()
    writer_names = writer_root["/Names"].get_object()
    if not isinstance(writer_names, DictionaryObject):
        return

    if "/Dests" not in writer_names:
        writer_names[NameObject("/Dests")] = DictionaryObject()
    writer_dests = writer_names["/Dests"].get_object()
    if not isinstance(writer_dests, DictionaryObject):
        return

    existing: dict[str, PdfObject] = {}
    if "/Names" in writer_dests:
        arr = writer_dests["/Names"].get_object()
        if isinstance(arr, ArrayObject):
            for idx in range(0, len(arr) - 1, 2):
                existing[str(arr[idx])] = arr[idx + 1]

    existing.update(dests)

    # The /Names array in a PDF Name Tree MUST be lexicographically sorted
    sorted_keys = sorted(existing.keys())
    flat_names = ArrayObject()
    for k in sorted_keys:
        flat_names.append(TextStringObject(k))
        flat_names.append(existing[k])

    writer_dests[NameObject("/Names")] = flat_names
    writer_dests[NameObject("/Limits")] = ArrayObject(
        [TextStringObject(sorted_keys[0]), TextStringObject(sorted_keys[-1])]
    )


def copy_named_dests(
    reader: PdfReader,
    writer: PdfWriter,
    page_offset: int,
) -> None:
    """
    Copy already-prefixed Named Destinations from `reader` into `writer`,
    remapping page references to the newly added pages in `writer`.

    Convenience wrapper combining `collect_named_dests()` and `write_named_dests()`
    for single-document operations.

    Args:
        reader: Source `PdfReader` containing the prefixed named destinations.
        writer: Target `PdfWriter` whose `/Root -> /Names -> /Dests` tree will
            be created or updated.
        page_offset: Zero-based starting page index of `reader` inside `writer`.

    Example:
        >>> start_page = len(writer.pages)
        >>> for page in reader.pages:
        ...     writer.add_page(page)
        >>> copy_named_dests(reader, writer, page_offset=start_page)
    """
    dests: dict[str, PdfObject] = {}
    collect_named_dests(reader, writer, page_offset, dests)
    write_named_dests(writer, dests)
