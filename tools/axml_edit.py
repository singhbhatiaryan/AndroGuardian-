#!/usr/bin/env python3
"""Surgical edits for a compiled (binary) AndroidManifest.xml.

The project's apktool setup copies AndroidManifest.xml verbatim into built
APKs, so manifest changes must happen on the binary itself. This editor makes
three kinds of edits with minimal structural change:

  * append new strings to the string pool (appends never shift existing
    indices, so the resource map and all existing references stay valid);
  * clone-and-patch whole chunks (a uses-permission element is cloned with a
    new permission string; an existing attribute entry is cloned verbatim --
    byte-identical attribute encodings, zero re-serialization);
  * patch typed-int attribute values (see also axml_set_sdk.py).

Verified afterwards with androguard's AXMLPrinter and apktool's decoder.

Usage:  python tools/axml_edit.py <manifest.bin>
"""
import struct
import sys

RES_STRING_POOL = 0x0001
RES_XML_TYPE = 0x0003
RES_XML_START_NAMESPACE = 0x0100
RES_XML_END_NAMESPACE = 0x0101
RES_XML_START_ELEMENT = 0x0102
RES_XML_END_ELEMENT = 0x0103
TYPE_STRING = 0x03
ANDROID_URI = "http://schemas.android.com/apk/res/android"

NEW_PERMISSIONS = [
    "android.permission.POST_NOTIFICATIONS",
    "android.permission.READ_MEDIA_IMAGES",
    "android.permission.READ_MEDIA_VIDEO",
    "android.permission.READ_MEDIA_AUDIO",
    "android.permission.MANAGE_EXTERNAL_STORAGE",
    "android.permission.FOREGROUND_SERVICE",
    "android.permission.QUERY_ALL_PACKAGES",
]


def parse_pool(data, off):
    (_t, header_size, _size, string_count, style_count, flags,
     strings_start, _styles_start) = struct.unpack_from("<HHIIIIII", data, off)
    utf8 = bool(flags & 0x100)
    offsets = struct.unpack_from("<%dI" % string_count, data, off + header_size)
    base = off + strings_start
    strings = []
    for s_off in offsets:
        p = base + s_off
        if utf8:
            def u8len(pos):
                b = data[pos]
                if b & 0x80:
                    return ((b & 0x7F) << 8) | data[pos + 1], pos + 2
                return b, pos + 1
            _cl, p = u8len(p)
            bl, p = u8len(p)
            strings.append(data[p:p + bl].decode("utf-8", "replace"))
        else:
            n = struct.unpack_from("<H", data, p)[0]
            p += 2
            if n & 0x8000:
                n = ((n & 0x7FFF) << 16) | struct.unpack_from("<H", data, p)[0]
                p += 2
            strings.append(data[p:p + n * 2].decode("utf-16-le", "replace"))
    return strings, utf8


def build_pool(strings):
    """UTF-16 string pool chunk covering `strings` (no styles)."""
    count = len(strings)
    header_size = 28
    offsets = []
    blob = bytearray()
    for s in strings:
        while len(blob) % 4:
            blob += b"\x00"
        offsets.append(len(blob))
        encoded = s.encode("utf-16-le")
        blob += struct.pack("<H", len(s)) + encoded + b"\x00\x00"
    while len(blob) % 4:
        blob += b"\x00"
    strings_start = header_size + 4 * count
    size = strings_start + len(blob)
    out = struct.pack("<HHIIIIII", RES_STRING_POOL, header_size, size,
                      count, 0, 0, strings_start, 0)
    out += struct.pack("<%dI" % count, *offsets)
    return out + bytes(blob)


def chunks(data):
    """Yield (offset, type, size) for every chunk after the file header."""
    off = 8
    while off + 8 <= len(data):
        ctype, _hs, size = struct.unpack_from("<HHI", data, off)
        yield off, ctype, size
        if size == 0:
            break
        off += size


def start_element_info(data, off):
    """(name_idx, attr_start, attr_size, attr_count, attrs) for a START_ELEMENT."""
    name_idx = struct.unpack_from("<I", data, off + 20)[0]
    attr_start, attr_size, attr_count = struct.unpack_from("<HHH", data, off + 24)
    attrs = []
    a_off = off + 16 + attr_start
    for i in range(attr_count):
        base = a_off + i * attr_size
        ns, aname, raw = struct.unpack_from("<III", data, base)
        vsize, res0, atype = struct.unpack_from("<HBB", data, base + 12)
        (adata,) = struct.unpack_from("<I", data, base + 16)
        attrs.append(dict(base=base, ns=ns, name=aname, raw=raw,
                          vsize=vsize, res0=res0, type=atype, data=adata))
    return name_idx, attr_start, attr_size, attr_count, attrs


def main():
    path = sys.argv[1]
    data = bytearray(open(path, "rb").read())
    strings, _utf8 = parse_pool(data, 8)

    # --- locate key structures ------------------------------------------------
    uri_idx = strings.index(ANDROID_URI)
    name_attr_idx = strings.index("name")
    exported_attr_idx = strings.index("exported")

    per_chunk = []          # offsets of uses-permission START chunks
    app_start = None        # offset of <application> START chunk
    exported_attr_bytes = None   # cloned attribute entry (exported="true")
    perm_element = None     # (start_off, end_off, name_attr) of a uses-permission
    targets = {}            # element name -> offset of START chunk (for exported)

    want_exported = {
        "com.example.reverseshell2.MainActivity": "MainActivity",
        "com.example.reverseshell2.keypadListner": "keypadListner",
    }
    last_end = None

    for off, ctype, size in chunks(data):
        if ctype == RES_XML_START_ELEMENT:
            name_idx, attr_start, attr_size, attr_count, attrs = start_element_info(data, off)
            el = strings[name_idx]
            if el == "uses-permission":
                per_chunk.append((off, size))
                if perm_element is None:
                    na = [a for a in attrs if a["name"] == name_attr_idx][0]
                    perm_element = (off, size, na)
            elif el == "application" and app_start is None:
                app_start = off
            elif el in ("activity", "receiver", "service"):
                for a in attrs:
                    if a["name"] == name_attr_idx:
                        v = a["raw"] if a["raw"] != 0xFFFFFFFF else a["data"]
                        cls = strings[v]
                        if cls in want_exported:
                            targets[want_exported[cls]] = (off, size, attr_start, attr_size, attr_count)
            for a in attrs:
                if a["name"] == exported_attr_idx and a["ns"] == uri_idx:
                    exported_attr_bytes = bytes(data[a["base"]:a["base"] + 20])
        elif ctype == RES_XML_END_ELEMENT:
            last_end = off

    assert perm_element, "no uses-permission element found"
    assert app_start, "no <application> element found"
    assert exported_attr_bytes, "no exported attribute found to clone"
    assert set(targets) == set(want_exported.values()), "targets missing: %s" % (set(want_exported.values()) - set(targets))

    # --- string pool: appends at the end ------------------------------------
    new_strings = dict((s, len(strings) + i) for i, s in enumerate(NEW_PERMISSIONS))
    pool_bytes = build_pool(strings + NEW_PERMISSIONS)

    # pool chunk span inside the file: offset 8 .. 8+old_pool_size
    old_pool_size = struct.unpack_from("<I", data, 8 + 4)[0]
    pool_start = 8
    resmap_start = pool_start + old_pool_size

    # --- edits on the chunk stream (work back-to-front) ----------------------
    edits = []   # (offset, length_to_replace, bytes_to_insert)

    # 1. clone a uses-permission element per new permission, insert before <application>
    p_off, p_size, p_name_attr = perm_element
    end_size = 24  # END_ELEMENT: header(8)+line(4)+comment(4)+ns(4)+name(4)
    # find the END_ELEMENT that closes the last uses-permission for a full pair template
    pair_template_start = bytes(data[p_off:p_off + p_size])
    # template END chunk right after the last uses-permission start chunk
    last_per_off, last_per_size = per_chunk[-1]
    end_off = last_per_off + last_per_size
    etype, _ehs, esize = struct.unpack_from("<HHI", data, end_off)
    assert etype == RES_XML_END_ELEMENT and esize == end_size
    pair_template_end = bytes(data[end_off:end_off + esize])

    inserts = bytearray()
    for perm in NEW_PERMISSIONS:
        chunk = bytearray(pair_template_start)
        a = p_name_attr
        rel = a["base"] - p_off          # attribute's offset inside the cloned chunk
        struct.pack_into("<I", chunk, rel + 8, new_strings[perm])   # rawValue
        struct.pack_into("<I", chunk, rel + 16, new_strings[perm])  # typed-value data
        inserts += chunk + pair_template_end
    edits.append((app_start, 0, bytes(inserts)))

    # 2. grow MainActivity / keypadListner with the cloned exported attribute
    for el, (off, size, attr_start, attr_size, attr_count) in sorted(targets.items(),
                                                                    key=lambda kv: -kv[1][0]):
        grow = bytearray(data[off:off + size])
        # attribute entries end at off+16+attr_start+attr_count*attr_size
        insert_at = 16 + attr_start + attr_count * attr_size
        grow[insert_at:insert_at] = exported_attr_bytes
        struct.pack_into("<HHH", grow, 24, attr_start, attr_size, attr_count + 1)
        struct.pack_into("<I", grow, 4, size + 20)
        edits.append((off, size, bytes(grow)))

    for off, length, blob in sorted(edits, key=lambda e: -e[0]):
        data[off:off + length] = blob

    # 3. splice in the rebuilt pool (shifts everything after it)
    data[pool_start:resmap_start] = pool_bytes

    # 4. fix the file header size
    struct.pack_into("<I", data, 4, len(data))

    open(path, "wb").write(data)
    print("added %d permissions; exported flags on: %s" %
          (len(NEW_PERMISSIONS), ", ".join(sorted(targets))))
    print("total size: %d bytes" % len(data))


if __name__ == "__main__":
    main()
