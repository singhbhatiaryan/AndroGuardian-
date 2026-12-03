#!/usr/bin/env python3
"""Set android:name (application class) and/or android:label on <application>
inside a compiled (binary) AndroidManifest.xml, cloning existing attribute
encodings (see tools/axml_edit.py for why we edit the binary directly).

Usage:
  python tools/axml_set_appname.py <manifest.bin> --app-class com.example.reverseshell2.CrashApp
  python tools/axml_set_appname.py <manifest.bin> --label "MyApp"
"""
import argparse
import struct
import sys

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from axml_edit import (chunks, parse_pool, build_pool, start_element_info,
                       ANDROID_URI, RES_XML_START_ELEMENT)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("manifest")
    ap.add_argument("--app-class", default=None)
    ap.add_argument("--label", default=None)
    args = ap.parse_args()

    data = bytearray(open(args.manifest, "rb").read())
    strings, _utf8 = parse_pool(data, 8)
    uri_idx = strings.index(ANDROID_URI)
    name_attr_idx = strings.index("name")
    label_attr_idx = strings.index("label")

    app_off = None
    name_attr_template = None    # bytes of a TYPE_STRING name attribute
    label_attr = None            # dict of <application>'s label attribute
    act_off = act_size = None
    act_label_attr = None        # dict of MainActivity's label attribute

    for off, ctype, size in chunks(data):
        if ctype != RES_XML_START_ELEMENT:
            continue
        name_idx, attr_start, attr_size, attr_count, attrs = start_element_info(data, off)
        el = strings[name_idx]
        if el == "uses-permission" and name_attr_template is None:
            for a in attrs:
                if a["name"] == name_attr_idx:
                    name_attr_template = bytes(data[a["base"]:a["base"] + 20])
        if el == "application" and app_off is None:
            app_off, app_size, app_attr_start, app_attr_size, app_attr_count = off, size, attr_start, attr_size, attr_count
            for a in attrs:
                if a["name"] == label_attr_idx and a["ns"] == uri_idx:
                    label_attr = a
        if el == "activity":
            for a in attrs:
                if a["name"] == name_attr_idx and strings[a["raw"]].endswith("MainActivity"):
                    act_off, act_size = off, size
                    for b in attrs:
                        if b["name"] == label_attr_idx and b["ns"] == uri_idx:
                            act_label_attr = b

    assert app_off is not None, "no <application>"
    assert name_attr_template is not None, "no name attribute to clone"

    new_strings = []
    wanted = []
    if args.app_class:
        wanted.append(args.app_class)
    if args.label:
        wanted.append(args.label)
    base = len(strings)
    for i, s in enumerate(wanted):
        new_strings.append((s, base + i))
    idx_of = dict(new_strings)

    pool_bytes = build_pool(strings + [s for s, _ in new_strings]) if wanted else None
    old_pool_size = struct.unpack_from("<I", data, 8 + 4)[0]
    pool_start, resmap_start = 8, 8 + old_pool_size

    edits = []

    # 1. <application> gains a cloned name attribute, or its label value is swapped
    grow = bytearray(data[app_off:app_off + app_size])
    insert_at = 16 + app_attr_start + app_attr_count * app_attr_size
    if args.app_class:
        attr = bytearray(name_attr_template)
        struct.pack_into("<I", attr, 8, idx_of[args.app_class])    # rawValue
        struct.pack_into("<I", attr, 16, idx_of[args.app_class])   # typed data
        grow[insert_at:insert_at] = attr
        struct.pack_into("<HHH", grow, 24, app_attr_start, app_attr_size, app_attr_count + 1)
        struct.pack_into("<I", grow, 4, app_size + 20)
    if args.label and label_attr is not None:
        rel = label_attr["base"] - app_off
        struct.pack_into("<I", grow, rel + 8, idx_of[args.label])   # rawValue
        grow[rel + 15] = 0x03                                      # TYPE_STRING
        struct.pack_into("<I", grow, rel + 16, idx_of[args.label])  # typed data
    edits.append((app_off, app_size, bytes(grow)))

    if args.label and act_label_attr is not None:
        act = bytearray(data[act_off:act_off + act_size])
        rel = act_label_attr["base"] - act_off
        struct.pack_into("<I", act, rel + 8, idx_of[args.label])
        act[rel + 15] = 0x03
        struct.pack_into("<I", act, rel + 16, idx_of[args.label])
        edits.append((act_off, act_size, bytes(act)))

    for off, length, blob in sorted(edits, key=lambda e: -e[0]):
        data[off:off + length] = blob

    if pool_bytes is not None:
        data[pool_start:resmap_start] = pool_bytes
    struct.pack_into("<I", data, 4, len(data))
    open(args.manifest, "wb").write(data)
    print("application updated: class=%s label=%s" % (args.app_class, args.label))


if __name__ == "__main__":
    main()
