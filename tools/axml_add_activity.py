#!/usr/bin/env python3
"""Register a new <activity> in a compiled (binary) AndroidManifest.xml by
cloning an existing activity element (default: controlPanel) and rewriting its
android:name. See tools/axml_edit.py for why the binary is edited directly.

Usage:
  python tools/axml_add_activity.py <manifest.bin> <class.name> [template.simple.name]
"""
import struct
import sys

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from axml_edit import (chunks, parse_pool, build_pool, start_element_info,
                       RES_XML_START_ELEMENT, RES_XML_END_ELEMENT)


def main():
    manifest = sys.argv[1]
    new_class = sys.argv[2]
    template = sys.argv[3] if len(sys.argv) > 3 else "controlPanel"

    data = bytearray(open(manifest, "rb").read())
    strings, _utf8 = parse_pool(data, 8)
    name_attr_idx = strings.index("name")

    tpl_start = tpl_end = None
    tpl_name_val = None
    for off, ctype, size in chunks(data):
        if ctype == RES_XML_START_ELEMENT:
            name_idx, attr_start, attr_size, attr_count, attrs = start_element_info(data, off)
            if strings[name_idx] != "activity":
                continue
            for a in attrs:
                if a["name"] == name_attr_idx and strings[a["raw"]].endswith(template):
                    tpl_start, tpl_size = off, size
                    tpl_name_val = a["base"]
        elif ctype == RES_XML_END_ELEMENT and tpl_start is not None and tpl_end is None:
            if off > tpl_start:
                tpl_end, tpl_end_size = off, size

    assert tpl_start is not None and tpl_end is not None, "template activity not found"

    new_idx = len(strings)
    pool_bytes = build_pool(strings + [new_class])
    old_pool_size = struct.unpack_from("<I", data, 8 + 4)[0]
    pool_start, resmap_start = 8, 8 + old_pool_size

    # clone start + end elements, patch the name attribute value
    start_bytes = bytearray(data[tpl_start:tpl_start + tpl_size])
    rel = tpl_name_val - tpl_start
    struct.pack_into("<I", start_bytes, rel + 8, new_idx)   # rawValue
    struct.pack_into("<I", start_bytes, rel + 16, new_idx)  # typed data
    end_bytes = bytes(data[tpl_end:tpl_end + tpl_end_size])

    insert_at = tpl_end + tpl_end_size
    data[insert_at:insert_at] = bytes(start_bytes) + end_bytes

    data[pool_start:resmap_start] = pool_bytes
    struct.pack_into("<I", data, 4, len(data))
    open(manifest, "wb").write(data)
    print("activity registered: %s" % new_class)


if __name__ == "__main__":
    main()
