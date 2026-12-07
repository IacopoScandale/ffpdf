import os
import tempfile
from pathlib import Path
from typing import Any

from pypdf import PdfReader, PdfWriter
from pypdf.errors import PdfReadError, PdfStreamError
from pypdf.generic import (
    ArrayObject,
    ByteStringObject,
    DictionaryObject,
    NameObject,
    PdfObject,
    TextStringObject,
)

from ffpdf.data.pdf_utils import collect_named_dests, copy_outline, write_named_dests
from ffpdf.data.strings import SUB_MERGE
from ffpdf.data.utils import (
    add_one_to_counter,
    choose_out_pdf_name,
    convert_image_to_pdf,
    expand_input_paths,
    flush_tmp_dir,
    is_image,
    open_result_in_default_app,
    text_error,
    text_muted,
    text_warning,
)


def _prefix_internal_links(reader: PdfReader, prefix: str) -> None:
    """
    Rename all named destinations and their corresponding /Link annotations
    by prepending a unique prefix to avoid collisions across LaTeX/hyperref PDFs.

    Updates entries in the modern `/Names -> /Dests` name tree, legacy root
    `/Dests` dictionaries, and page-level `/Link` annotations (both direct
    `/Dest` targets and `/GoTo` actions).

    Args:
        reader: Source `PdfReader` whose internal destinations and link
            annotations will be modified in place.
        prefix: Unique string prefix to prepend to each destination name
            (e.g., `"doc1_"`).

    Example:
        >>> reader = PdfReader("chapter1.pdf")
        >>> _prefix_internal_links(reader, prefix="doc1_")
        # Destination "section.1" becomes "doc1_section.1" across the name tree
        # and all page-level /Link annotations.
    """
    root_ref = reader.trailer.get("/Root")
    root = root_ref.get_object() if root_ref is not None else None
    if not isinstance(root, DictionaryObject):
        return

    # 1. Rename Named Destinations in the /Names -> /Dests dictionary (LaTeX/hyperref standard)
    if "/Names" in root:
        names_dict = root["/Names"].get_object()
        if isinstance(names_dict, DictionaryObject) and "/Dests" in names_dict:
            dests_tree = names_dict["/Dests"].get_object()
            if isinstance(dests_tree, DictionaryObject):
                _rename_dests_name_tree(dests_tree, prefix)

    # 2. Rename any legacy /Dests entries in the root catalog (PDF 1.1 style)
    if "/Dests" in root:
        dests_dict = root["/Dests"].get_object()
        if isinstance(dests_dict, DictionaryObject):
            new_dests = DictionaryObject()
            for key, val in dests_dict.items():
                new_key = NameObject(f"/{prefix}{str(key).lstrip('/')}")
                new_dests[new_key] = val
            root[NameObject("/Dests")] = new_dests

    # 3. Update all links in the annotations of every page
    for page in reader.pages:
        if "/Annots" not in page:
            continue

        annots = page["/Annots"].get_object()
        if not isinstance(annots, ArrayObject):
            continue

        for annot_ref in annots:
            annot = annot_ref.get_object()
            if not isinstance(annot, DictionaryObject):
                continue
            if annot.get("/Subtype") != "/Link":
                continue

            # Case A: Direct destination on the annotation (/Dest)
            if "/Dest" in annot:
                annot[NameObject("/Dest")] = _rewrite_dest(annot["/Dest"], prefix)

            # Case B: /GoTo action inside /A (most common case with hyperref)
            elif "/A" in annot:
                action = annot["/A"].get_object()
                if (
                    isinstance(action, DictionaryObject)
                    and action.get("/S") == "/GoTo"
                    and "/D" in action
                ):
                    action[NameObject("/D")] = _rewrite_dest(action["/D"], prefix)


def _rename_dests_name_tree(node: DictionaryObject, prefix: str) -> None:
    """
    Recursively traverse the `/Dests` Name Tree and prepend `prefix` to each key.

    Also recalculates the `/Limits` bounds (`[min_key, max_key]`) on both leaf
    and intermediate nodes so PDF viewers can still locate entries via binary
    search.

    Args:
        node: Current Name Tree node dictionary (`/Names` leaf or `/Kids` branch).
        prefix: Unique string prefix to prepend to each destination key.

    Example:
        >>> dests_tree = reader.trailer["/Root"]["/Names"]["/Dests"].get_object()
        >>> _rename_dests_name_tree(dests_tree, prefix="doc2_")
        # Updates /Names keys from ["fig.1", ..., "sec.2", ...] to
        # ["doc2_fig.1", ..., "doc2_sec.2", ...] and refreshes /Limits.
    """
    if "/Names" in node:
        names_array = node["/Names"].get_object()
        if isinstance(names_array, ArrayObject):
            # The /Names array consists of pairs: [name1, dest1, name2, dest2, ...]
            for idx in range(0, len(names_array) - 1, 2):
                old_name = str(names_array[idx])
                names_array[idx] = TextStringObject(f"{prefix}{old_name}")

            # Also update /Limits if present, otherwise some viewers fail binary search
            if "/Limits" in node and len(names_array) >= 2:
                node[NameObject("/Limits")] = ArrayObject(
                    [
                        names_array[0],
                        names_array[-2],
                    ]
                )

    if "/Kids" in node:
        kids = node["/Kids"].get_object()
        if isinstance(kids, ArrayObject):
            for kid_ref in kids:
                kid = kid_ref.get_object()
                if isinstance(kid, DictionaryObject):
                    _rename_dests_name_tree(kid, prefix)

            # Update /Limits of the intermediate node using the first and last children
            if "/Limits" in node and len(kids) > 0:
                first_kid = kids[0].get_object()
                last_kid = kids[-1].get_object()
                if (
                    isinstance(first_kid, DictionaryObject)
                    and isinstance(last_kid, DictionaryObject)
                    and "/Limits" in first_kid
                    and "/Limits" in last_kid
                ):
                    first_limits = first_kid["/Limits"].get_object()
                    last_limits = last_kid["/Limits"].get_object()
                    if (
                        isinstance(first_limits, ArrayObject)
                        and isinstance(last_limits, ArrayObject)
                        and len(first_limits) >= 1
                        and len(last_limits) >= 2
                    ):
                        node[NameObject("/Limits")] = ArrayObject(
                            [
                                first_limits[0],
                                last_limits[1],
                            ]
                        )


def _rewrite_dest(dest: PdfObject, prefix: str) -> PdfObject:
    """
    Prepend `prefix` to a destination identifier if it is a string or a NameObject.

    Explicit destination arrays (e.g., `[page_ref, /XYZ, left, top, zoom]`) are
    returned unchanged because `pypdf` automatically remaps their page object
    references when pages are added to the writer.

    Args:
        dest: PDF destination object (e.g., `TextStringObject`, `ByteStringObject`,
            `NameObject`, or `ArrayObject`).
        prefix: Unique string prefix to prepend to named destination targets.

    Returns:
        The prefixed destination object, or `dest` unchanged if it is an
        explicit destination array.

    Example:
        >>> _rewrite_dest(TextStringObject("section.1"), "doc1_")
        TextStringObject('doc1_section.1')
        >>> _rewrite_dest(NameObject("/page.3"), "doc1_")
        NameObject('/doc1_page.3')
    """
    if isinstance(dest, (TextStringObject, ByteStringObject)):
        return TextStringObject(f"{prefix}{dest!s}")
    if isinstance(dest, NameObject):
        return NameObject(f"/{prefix}{str(dest).lstrip('/')}")
    # If it is an ArrayObject (e.g., [page_ref, /XYZ, left, top, zoom]), the page
    # object reference is already automatically remapped by pypdf during add_page()
    return dest


def _build_compacted_paths(files: list[Path]) -> dict[Path, list[str]]:
    """
    Build a mapping from each input file path to a list of compacted path segments
    for the PDF outline hierarchy.

    Computes paths relative to the deepest common ancestor directory across all
    inputs, collapses single-child directory chains (including into the filename
    itself when a folder contains only one item) into slash-joined labels, and
    prepends the common parent folder's name to top-level entries whenever inputs
    are organized into subfolders (e.g., `["101/chap-1", "1.jpg"]`).

    Args:
        files: Ordered list of input file paths to include in the outline tree.

    Returns:
        Dictionary mapping each normalized input `Path` to its ordered list of
        compacted outline node titles.

    Example:
        >>> files = [
        ...     Path("101/chap-1/1.jpg"),
        ...     Path("101/chap-1/2.jpg"),
        ...     Path("101/chap-2/1.jpg"),
        ... ]
        >>> _build_compacted_paths(files)
        {
            PosixPath('101/chap-1/1.jpg'): ['101/chap-1', '1.jpg'],
            PosixPath('101/chap-1/2.jpg'): ['101/chap-1', '2.jpg'],
            PosixPath('101/chap-2/1.jpg'): ['101/chap-2', '1.jpg'],
        }
    """
    if not files:
        return {}

    norm_files = [Path(f) for f in files]

    # Strip any common prefix (e.g., /home/user/... or C:\...) to avoid redundant root nodes
    try:
        if len(norm_files) > 1:
            common = Path(os.path.commonpath([f.resolve().parent for f in norm_files]))
        else:
            common = norm_files[0].resolve().parent
    except ValueError:
        # Different drives on Windows
        common = None

    rel_map: dict[Path, Path] = {}
    for f in norm_files:
        if common is not None:
            try:
                rel_map[f] = f.resolve().relative_to(common)
            except ValueError:
                rel_map[f] = Path(f.name)
        else:
            rel_map[f] = Path(f.name)

    tree: dict[str, Any] = {}
    for rel_f in rel_map.values():
        curr = tree
        for part in rel_f.parts[:-1]:
            if part not in curr or not isinstance(curr[part], dict):
                curr[part] = {}
            curr = curr[part]
        curr[rel_f.parts[-1]] = None

    compacted_rel: dict[Path, list[str]] = {}

    def _traverse(
        node: dict[str, Any], raw_parts: tuple[str, ...], display_parts: list[str]
    ) -> None:
        """
        Recursively walk the directory tree, collapsing chains of single-child
        directories into slash-separated display labels.

        Args:
            node: Current subtree dictionary mapping entry names to child dicts or `None` (files).
            raw_parts: Uncompacted path segments accumulated from the relative root to `node`.
            display_parts: Compacted path labels accumulated so far for the outline hierarchy.
        """
        for name, child in node.items():
            next_raw = raw_parts + (name,)

            # Compact all the way into the filename if the folder has only a single item!
            while isinstance(child, dict) and len(child) == 1:
                only_child_name, only_child_val = next(iter(child.items()))
                name = f"{name}/{only_child_name}"
                next_raw = next_raw + (only_child_name,)
                child = only_child_val

            next_display = display_parts + [name]

            if child is None:
                compacted_rel[Path(*next_raw)] = next_display
            else:
                _traverse(child, next_raw, next_display)

    _traverse(tree, (), [])

    # Prepend the common parent folder (e.g. "101/") to top-level entries
    # only when all inputs share that single immediate parent folder
    has_subfolders = any(isinstance(v, dict) for v in tree.values())
    prefix_dir = common.name if (common and common.name and has_subfolders) else ""

    result: dict[Path, list[str]] = {}
    for orig, rel in rel_map.items():
        parts = list(compacted_rel[rel])
        if prefix_dir and parts:
            parts[0] = f"{prefix_dir}/{parts[0]}"
        result[orig] = parts

    return result


def comm_merge(
    files: list[Path],
    out_pdf: Path | None = None,
    preview: bool = False,
    outline: bool = False,
) -> None:
    """
    Merge multiple PDF and image files into a single PDF document, optionally
    generating a nested outline hierarchy and preserving internal links.

    Images are converted to single-page temporary PDFs before merging. For each
    source PDF, internal named destinations are prefixed and remapped so intra-file
    links (such as LaTeX `hyperref` tables of contents) remain functional without
    colliding across merged documents.

    Args:
        files: Ordered list of file or directory paths to merge.
        out_pdf: Destination path for the merged PDF file. If `None` and
            `preview` is `False`, the user is prompted to choose a filename.
        preview: If `True`, write the merged PDF to a temporary file and open it
            with the OS default application instead of saving to `out_pdf`.
        outline: If `True`, populate the output PDF's bookmark outline with the
            compacted directory/file hierarchy and each source PDF's internal
            outline tree.
    """
    files = expand_input_paths(files)
    total: int = len(files)
    width: int = len(str(total))
    # print(files)

    # writer object to write pages
    writer = PdfWriter()
    readers = []

    current_page = 0
    outline_nodes = {}  # keep track of created dir nodes
    compacted_paths = _build_compacted_paths(files) if outline else {}

    # collect all dests to write them all only a single time at the end
    all_named_dests: dict[str, PdfObject] = {}

    for i, file in enumerate(files, start=1):
        print(text_muted(f"[{i:>{width}}/{total}] adding {file}"))
        orig_file = file

        # convert images found in pdf tmp files
        if is_image(file):
            file = convert_image_to_pdf(file)

        # read every pdf page and add it to the writer
        try:
            reader = PdfReader(file)
        except (PdfReadError, PdfStreamError, OSError):
            print(f"{text_error('Error:')} cannot read file '{file.name}'")
            continue

        if reader.is_encrypted:
            print(
                f"{text_warning('Warning:')} skipped file '{file.name}' because it is encrypted"
            )
            continue

        # save in memory to avoid overwriting it due to lazy loading
        readers.append(reader)

        # current file start page number in the output PDF numbering
        start_page = current_page

        # 1. FIRST copy the original outline (while Named Destinations still match!)
        if len(reader.pages) > 0 and outline:
            parts = compacted_paths.get(Path(orig_file), list(Path(orig_file).parts))
            parent = None

            for depth in range(1, len(parts)):
                sub_path = tuple(parts[:depth])
                if sub_path not in outline_nodes:
                    folder_name = parts[depth - 1]
                    outline_nodes[sub_path] = writer.add_outline_item(
                        title=folder_name,
                        page_number=start_page,
                        parent=parent,
                    )
                parent = outline_nodes[sub_path]

            file_name = parts[-1]
            file_node = writer.add_outline_item(
                title=file_name,
                page_number=start_page,
                parent=parent,
            )

            try:
                if reader.outline:
                    copy_outline(
                        reader=reader,
                        writer=writer,
                        outline=reader.outline,
                        page_offset=start_page,
                        parent=file_node,
                    )
            except (
                PdfReadError,
                PdfStreamError,
                KeyError,
                ValueError,
                IndexError,
            ) as e:
                print(f"{text_error('Outline warning:')} {file.name}: {e!r}")

        # 2. THEN prefix internal links, add pages, and copy Named Destinations into writer
        _prefix_internal_links(reader, prefix=f"doc{i}_")

        for page in reader.pages:
            writer.add_page(page)
            current_page += 1

        collect_named_dests(
            reader, writer, page_offset=start_page, out_dests=all_named_dests
        )

    if len(writer.pages) == 0:
        print(f"{text_warning('Warning:')} no valid pages to merge")
        flush_tmp_dir()
        return

    # write all dests here once at the end
    write_named_dests(writer, all_named_dests)

    if preview:
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp_file:
            preview_path = Path(tmp_file.name)
            writer.write(tmp_file)

        open_result_in_default_app(preview_path)
    else:
        if not out_pdf:
            out_pdf = Path(choose_out_pdf_name())

        # save merged pdf
        writer.write(out_pdf)

    # remove all tmp pdf files previously created
    flush_tmp_dir()

    # +1 to usage counter
    add_one_to_counter(SUB_MERGE)
