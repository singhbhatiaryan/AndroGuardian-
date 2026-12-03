#!/usr/bin/env python3
"""Patch minSdkVersion / targetSdkVersion / versionCode typed integers inside
a compiled (binary) AndroidManifest.xml in place.

Why this exists: the project's apktool configuration treats AndroidManifest.xml
as a raw file (it is copied verbatim into built APKs, never recompiled), so SDK
values must be edited in the binary directly. Only the 4-byte typed-value data
fields change -- no chunk offsets, string pools, or resource maps are touched.

Usage:
    python tools/axml_set_sdk.py <manifest.bin> [--min 21] [--target 28] [--version-code 1337]
    python tools/axml_set_sdk.py <manifest.bin>            # just print current values

Verified against androguard's AXMLPrinter and apktool's AXmlResourceParser.
"""
import argparse
import struct
import sys

RES_STRING_POOL = 0x0001
RES_XML_START_ELEMENT = 0x0102
TYPE_INT_DEC = 0x10


def parse_string_pool(data, off):
    (ctype, header_size, size, string_count, _style_count, flags,
     strings_start, _styles_start) = struct.unpack_from("<HHIIIIII", data, off)
    assert ctype == RES_STRING_POOL, "not a string pool chunk"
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
            _char_len, p = u8len(p)
            byte_len, p = u8len(p)
            strings.append(data[p:p + byte_len].decode("utf-8", "replace"))
        else:
            n = struct.unpack_from("<H", data, p)[0]
            p += 2
            if n & 0x8000:
                n = ((n & 0x7FFF) << 16) | struct.unpack_from("<H", data, p)[0]
                p += 2
            strings.append(data[p:p + n * 2].decode("utf-16-le", "replace"))
    return strings


def walk_elements(data, strings):
    """Yield (element_name, [(attr_name, attr_type, attr_data, data_offset)]).

    AXML START_ELEMENT layout (offsets from chunk start):
      0  type u16, headerSize u16 (=16), size u32
      8  lineNumber u32, comment u32
     16  ns u32, name u32                      <- attrExt starts here
     24  attributeStart u16, attributeSize u16, attributeCount u16,
         idIndex u16, classIndex u16, styleIndex u16
     attrs at (16 + attributeStart), each attributeSize bytes:
       ns u32, name u32, rawValue u32, size u16, res0 u8, dataType u8, data u32
    """
    off = 8
    total = len(data)
    while off + 8 <= total:
        ctype, _header_size, size = struct.unpack_from("<HHI", data, off)
        if ctype == RES_XML_START_ELEMENT:
            name_idx = struct.unpack_from("<I", data, off + 20)[0]
            attr_start, attr_size, attr_count = struct.unpack_from("<HHH", data, off + 24)
            attrs = []
            a_off = off + 16 + attr_start
            for i in range(attr_count):
                base = a_off + i * attr_size
                _ns, aname, _raw = struct.unpack_from("<III", data, base)
                atype = data[base + 15]
                (adata,) = struct.unpack_from("<I", data, base + 16)
                attrs.append((strings[aname], atype, adata, base + 16))
            yield strings[name_idx], attrs
        if size == 0:
            break
        off += size


def set_values(path, minimum=None, target=None, version_code=None, show=True):
    data = bytearray(open(path, "rb").read())
    ctype, _hs, _sz = struct.unpack_from("<HHI", data, 8)
    if ctype != RES_STRING_POOL:
        raise SystemExit("unexpected manifest layout: string pool not at offset 8")
    strings = parse_string_pool(data, 8)

    wanted = {
        "minSdkVersion": minimum,
        "targetSdkVersion": target,
        "versionCode": version_code,
    }
    found = {}
    for elem, attrs in walk_elements(data, strings):
        for name, atype, adata, doff in attrs:
            if name in wanted and wanted[name] is not None:
                if atype != TYPE_INT_DEC:
                    raise SystemExit("%s is not a typed int (type 0x%02x)" % (name, atype))
                old = adata
                struct.pack_into("<I", data, doff, wanted[name])
                found[name] = (old, wanted[name])
            elif name in wanted:
                found.setdefault(name, (adata, adata))
    if show:
        for name in ("minSdkVersion", "targetSdkVersion", "versionCode"):
            if name in found:
                old, new = found[name]
                print("%s: %d -> %d" % (name, old, new))
            else:
                print("%s: NOT FOUND" % name)
    if found and any(v[0] != v[1] for v in found.values()):
        open(path, "wb").write(data)
        print("patched %s" % path)
    elif show:
        print("nothing to change")
    return found


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("manifest")
    ap.add_argument("--min", type=int, default=None)
    ap.add_argument("--target", type=int, default=None)
    ap.add_argument("--version-code", type=int, default=None)
    args = ap.parse_args(argv)
    set_values(args.manifest, args.min, args.target, args.version_code)


if __name__ == "__main__":
    main()
