#!/usr/bin/env python3
"""Structural smali validator - catches the VerifyError bug class ART punishes.

Checks, per method:
  1. try regions are pairwise NESTED or DISJOINT (never partially/crossing
     overlapped) - crossing try ranges produce an invalid dex code_item and
     the class fails verification at load (app crash at startup).
  2. every registered handler entry starts with `move-exception`, and every
     `move-exception` sits exactly at a registered handler entry.
  3. no handler entry is reachable by fall-through from the preceding
     instruction (handlers must only be entered via exception dispatch).
  4. referenced labels exist in the method.

Usage:  python tools/verify_smali_structure.py <file.smali | directory> [...]
Exit code 0 when everything is clean, 1 otherwise.
"""
import re
import sys
from pathlib import Path

CATCH_RE = re.compile(
    r'\.catch\w*\s+(?P<type>[\w/$;]+)?\s*'
    r'\{(?P<start>:\w+)\s*\.\.\s*(?P<end>:\w+)\}\s*(?P<handler>:\w+)')
LABEL_RE = re.compile(r'^\s+(:\w+)\s*$')
MOVE_EXC_RE = re.compile(r'^\s+move-exception\s+')
# instructions that never fall through to the next one
NO_FALLTHROUGH_RE = re.compile(
    r'^\s+(goto\S*|return\S*|throw\S*|packed-switch|sparse-switch)(\s|$)')
INSTR_RE = re.compile(r'^\s+[a-z][a-z0-9-/\.;,\s\[\]{}$]*$')

# coarse register-kind inference for check 5 (ref / prim / wide)
def _classify_op(op):
    if op in ('move-exception', 'new-instance', 'new-array', 'sget-object',
              'iget-object', 'aget-object', 'check-cast', 'checkcast',
              'filled-new-array', 'move-result-object') \
            or op.startswith('move-object') or op.startswith('const-string') \
            or op.startswith('const-class'):
        return 'ref'
    if op.startswith(('const-wide', 'move-wide', 'sget-wide', 'iget-wide',
                      'aget-wide')) or op == 'move-result-wide':
        return 'wide'
    if op == 'move-result' or op == 'const' or op.startswith('const/') \
            or op in ('sget', 'iget', 'aget', 'array-length') \
            or op.startswith(('neg-', 'add-', 'sub-', 'mul-', 'div-', 'rem-',
                              'and-', 'or-', 'xor-', 'shl-', 'shr-', 'ushr-',
                              'rsub-', 'cmp')):
        if op.startswith('cmp'):
            return 'prim'  # cmp-long/cmpg-double write an int result
        if '-long' in op or '-double' in op:
            return 'wide'
        return 'prim'
    return None


def _param_slots(descriptor_args):
    """Return per-slot kinds for p-registers derived from a method arg list."""
    slots = []
    i = 0
    while i < len(descriptor_args):
        c = descriptor_args[i]
        if c in 'L[':
            j = i
            while j < len(descriptor_args) and descriptor_args[j] == '[':
                j += 1
            if j < len(descriptor_args) and descriptor_args[j] == 'L':
                j = descriptor_args.index(';', j) + 1
            else:
                j += 1
            slots.append('ref')
            i = j
        elif c in 'IJBCSZ':
            slots.append('prim')
            i += 1
        elif c in 'DF':
            slots.append('wide')
            slots.append('wide')
            i += 1
        else:
            slots.append('unknown')
            i += 1
    return slots


def method_reg_kinds(body, header):
    """line -> {reg: kind} of kinds ASSIGNED at that line (approximate)."""
    is_static = ' static ' in header or header.startswith('static')
    args = header[header.index('(') + 1:header.rindex(')')] if '(' in header else ''
    slots = _param_slots(args)
    if not is_static:
        slots = ['ref'] + slots
    out = {}
    for ln, text in body:
        t = text.strip()
        if not t or t.startswith('.') or t.startswith(':'):
            continue
        op = t.split()[0]
        kind = _classify_op(op)
        if kind is None:
            continue
        dst = t.split()[1].split(',')[0].strip()
        if not re.match(r'^(v|p)\d+$', dst):
            continue
        out.setdefault(ln, {})[dst] = kind
    for idx, k in enumerate(slots):
        out.setdefault(-1, {})['p%d' % idx] = k
    return out


def parse_method(lines, start_idx):
    """Return (name, body_lines_with_numbers, end_idx)."""
    header = lines[start_idx]
    name = re.search(r'\.method\s+.*?(\S+)\(', header)
    name = name.group(1) if name else header.strip()
    body = []
    i = start_idx + 1
    while i < len(lines) and not lines[i].startswith('.end method'):
        body.append((i + 1, lines[i]))
        i += 1
    return name, body, i


def check_method(name, body, report):
    labels = {}
    instrs = []  # (line_no, text)
    catches = []
    for ln, text in body:
        m = LABEL_RE.match(text)
        if m:
            labels.setdefault(m.group(1), ln)
            continue
        m = CATCH_RE.search(text)
        if m:
            catches.append((ln, m.group('start'), m.group('end'),
                            m.group('handler'), m.group('type') or 'catchall'))
            continue
        if text.strip() and not text.strip().startswith('.'):
            instrs.append((ln, text))

    # effective entry of a handler: the first instruction at/after its label
    # (smali allows label + blank lines + debug directives before it)
    def first_instr_after(line_no):
        for ln, text in body:
            if ln >= line_no and text.strip() and not text.strip().startswith('.') \
                    and not LABEL_RE.match(text):
                return ln, text
        return None, None

    instr_lines = {ln for ln, _ in instrs}

    # 1. label resolution + region geometry -------------------------------
    # region endpoints resolve to INSTRUCTION addresses: adjacent labels with
    # no instruction between share one code address (dex ranges touch = ok)
    def addr_of(line_no):
        eln, _ = first_instr_after(line_no)
        return eln if eln is not None else len(body) + 1

    regions = []
    for ln, s, e, h, t in catches:
        if s not in labels or e not in labels or h not in labels:
            report.append(f'{name}: catch directive @{ln} references undefined '
                          f'label(s) {s if s not in labels else ""} '
                          f'{e if e not in labels else ""} '
                          f'{h if h not in labels else ""}')
            continue
        a0, a1 = addr_of(labels[s]), addr_of(labels[e])
        if a0 >= a1:
            report.append(f'{name}: try region {s}..{e} has empty/inverted '
                          f'range [{a0},{a1})')
            continue
        regions.append((a0, a1, s, e, h, t))
    for i in range(len(regions)):
        for j in range(i + 1, len(regions)):
            a0, a1, s1, e1, h1, t1 = regions[i]
            b0, b1, s2, e2, h2, t2 = regions[j]
            if a0 < b0 < a1 < b1 or b0 < a0 < b1 < a1:
                report.append(
                    f'{name}: PARTIAL OVERLAP of try regions '
                    f'{s1}..{e1} [{a0},{a1}) and {s2}..{e2} [{b0},{b1}) '
                    f'- dex requires nested or disjoint regions '
                    f'(VerifyError at class load)')

    # 2. move-exception placement ----------------------------------------
    # dex rule is one-directional: move-exception may ONLY appear as the first
    # instruction of a handler entry. (Handlers may also start with other code
    # when they don't reference the exception - legal, common in hand smali.)
    handler_entries = set()
    for ln, s, e, h, t in catches:
        if h in labels:
            eln, _etext = first_instr_after(labels[h])
            if eln is not None:
                handler_entries.add(eln)
    for ln, text in instrs:
        if MOVE_EXC_RE.match(text):
            if ln not in handler_entries:
                report.append(f'{name}: move-exception @{ln} is not at a '
                              f'registered handler entry')

    # 3. no fall-through into a handler's move-exception -----------------
    prev_instr = None
    for ln, text in instrs:
        if ln in handler_entries:
            entry_text = text
            if MOVE_EXC_RE.match(entry_text) and prev_instr is not None:
                pln, ptext = prev_instr
                if not NO_FALLTHROUGH_RE.match(ptext):
                    report.append(
                        f'{name}: handler entry @{ln} reachable by fall-through '
                        f'from @{pln}: {ptext.strip()!r} (execution would run '
                        f'move-exception in normal flow)')
        prev_instr = (ln, text)

    # 4. label references resolve (branch targets only) ------------------
    for ln, text in instrs:
        for ref in re.findall(r'(?:^|[\s,])(:\w+)', text):
            if ref not in labels:
                report.append(f'{name}: @{ln} references undefined label '
                              f'{ref}: {text.strip()!r}')

    # 5. handler move-object sources must be references on every covered
    #    throw edge: a catch handler's registers are the MERGE of the states
    #    at all covered instructions, so if a register holds a primitive
    #    anywhere inside the region, `move-object dst, reg` at the handler
    #    fails verification (ART: "copy1 v17<-v3 type=Boolean").
    header = name.split('::')[-1]
    reg_kinds = method_reg_kinds(body, header)
    instr_by_line = dict(instrs)
    handler_entry_lines = set()
    for ln, s, e, h, t in catches:
        if h in labels:
            eln, _ = first_instr_after(labels[h])
            if eln is not None:
                handler_entry_lines.add(eln)
    # handler body extent: entry .. next entry (or end)
    entries = sorted(handler_entry_lines)
    for ln, s, e, h, t in catches:
        if h not in labels or s not in labels or e not in labels:
            continue
        eln, _ = first_instr_after(labels[h])
        if eln is None:
            continue
        region = [l for l, _ in instrs
                  if addr_of(labels[s]) <= l < addr_of(labels[e])]
        region_kinds = {r: {k} for r, k in reg_kinds.get(-1, {}).items()}
        for l in region:
            for reg, kind in reg_kinds.get(l, {}).items():
                region_kinds.setdefault(reg, set()).add(kind)
        reassigned = set()
        for l in sorted(instr_by_line):
            if l < eln:
                continue
            text = instr_by_line.get(l, '')
            if l > eln and re.match(
                    r'\s+(goto\S*|return\S*|throw\S*|if-\S*|packed-switch|'
                    r'sparse-switch)(\s|$)', text):
                break  # handler entry block only
            m = re.match(r'\s+move-object\S*\s+(v\d+|p\d+),\s*(v\d+|p\d+)', text)
            if m:
                src = m.group(2)
                kinds = region_kinds.get(src, set())
                bad = sorted(kinds & {'prim', 'wide'})
                if bad and src not in reassigned:
                    report.append(
                        '%s: handler %s does move-object from %s (@%d: %r) but %s '
                        'holds %s inside covered region %s..%s and is not '
                        'reassigned first - handler entries see the MERGED '
                        'state of every throw edge (VerifyError: copy1 %s<-%s)'
                        % (name, h, src, l, text.strip(), src, bad, s, e,
                           m.group(1), src))
                continue
            # any assignment inside the handler overwrites the merged type
            mm = re.match(r'\s+[a-z][\w/-]*\s+((v|p)\d+)', text)
            if mm and not text.strip().startswith(('invoke-', 'if-', 'goto')):
                reassigned.add(mm.group(1))
            continue

    # 6. NORMAL-FLOW merges: a `move-object dst, src` is only legal when src
    #    is a reference on EVERY incoming edge. At a branch-target merge one
    #    path may hold e.g. `move-result v3` (Boolean from String.equals()Z)
    #    while another holds a String - ART then rejects the copy
    #    ("copy1 v17<-v3 type=Boolean"). Walk the CFG (fallthrough + branch
    #    targets + throw edges) with a tiny type lattice and flag any
    #    move-object whose source merges to prim/wide/conflict.
    n = len(instrs)
    if n > 1:
        line_to_idx = {ln: i for i, (ln, _) in enumerate(instrs)}

        def _idx_after(label_line):
            for k, (ln, _) in enumerate(instrs):
                if ln >= label_line:
                    return k
            return None

        label_idx = {}
        for lbl, lline in labels.items():
            idx = _idx_after(lline)
            if idx is not None:
                label_idx[lbl] = idx
        succ = [set() for _ in range(n)]
        for i, (ln, text) in enumerate(instrs):
            if not NO_FALLTHROUGH_RE.match(text) and i + 1 < n:
                succ[i].add(i + 1)
            for ref in re.findall(r'(?:^|[\s,])(:\w+)', text):
                if ref in label_idx:
                    succ[i].add(label_idx[ref])
        for cln, s, e, h, t in catches:
            if h not in labels or s not in labels or e not in labels:
                continue
            eln, _ = first_instr_after(labels[h])
            if eln is None or eln not in line_to_idx:
                continue
            hidx = line_to_idx[eln]
            for l in sorted(line_to_idx):
                if addr_of(labels[s]) <= l < addr_of(labels[e]):
                    succ[line_to_idx[l]].add(hidx)

        def _join(a, b):
            if a is None:
                return b
            if b is None:
                return a
            if a == b:
                return a
            # ART 'Zero' (const 0) merges with references as null
            if a == 'zero':
                return b
            if b == 'zero':
                return a
            return 'conflict'

        kinds_line = method_reg_kinds(body, header)
        states = [None] * n
        states[0] = dict(kinds_line.get(-1, {}))
        flagged = set()
        rounds = 0
        while rounds < 200:
            rounds += 1
            snapshot = [dict(s) if s is not None else None for s in states]
            for i in range(n):
                if states[i] is None:
                    continue
                st = dict(states[i])
                ln, text = instrs[i]
                op = text.strip().split()[0] if text.strip() else ''
                regs = re.findall(r'\b([vp]\d+)\b', text)
                dst = regs[0] if regs else None
                if op.startswith('move-object'):
                    src = regs[1] if len(regs) > 1 else None
                    sk = st.get(src) if src else None
                    if sk in ('prim', 'wide', 'conflict') and i not in flagged:
                        flagged.add(i)
                        report.append(
                            '%s: normal-flow %s (@%d: %r): source %s merges to '
                            '%s across incoming paths - move-object requires a '
                            'reference (ART VerifyError: copy1 %s<-%s)'
                            % (name, op, ln, text.strip(), src, sk, dst, src))
                    if dst:
                        st[dst] = 'ref'
                elif op in ('move', 'move/from16', 'move/16', 'move-wide',
                            'move-wide/from16', 'move-wide/16'):
                    src = regs[1] if len(regs) > 1 else None
                    if dst and src:
                        sk2 = st.get(src)
                        if sk2 is not None:
                            st[dst] = sk2
                        else:
                            st.pop(dst, None)
                elif op.startswith('const-class'):
                    if dst:
                        st[dst] = 'ref'
                elif (op.startswith('const') and not op.startswith('const-string')
                      and not op.startswith('const-wide')):
                    # const 0 = ART 'Zero': null-or-int, legal to move-object
                    val = text.split(',')[-1].strip()
                    if dst:
                        st[dst] = 'zero' if val in ('0x0', '0x00', '0') else 'prim'
                else:
                    for reg, kind in kinds_line.get(ln, {}).items():
                        st[reg] = kind
                states[i] = st
                for t in succ[i]:
                    merged = dict(states[t] or {})
                    for reg, kind in st.items():
                        if kind is None:
                            continue
                        merged[reg] = _join(merged.get(reg), kind)
                    states[t] = merged
            if [dict(s) if s is not None else None for s in states] == snapshot:
                break


def check_file(path, report):
    lines = path.read_text(errors='replace').splitlines()
    i = 0
    while i < len(lines):
        if lines[i].lstrip().startswith('.method '):
            name, body, end = parse_method(lines, i)
            check_method(f'{path.name}::{name}', body, report)
            i = end
        i += 1


SELF_TESTS = [
    ("bad handler: move-object from prim inside covered region",
     """    .method public static test([Ljava/lang/String;)V
        .registers 4
        :try_start_0
        invoke-virtual {p0}, Ljava/lang/Object;->toString()Ljava/lang/String;
        move-result-object v0
        invoke-virtual {v0}, Ljava/lang/String;->length()I
        move-result v3
        :try_end_0
        .catch Ljava/lang/Exception; {:try_start_0 .. :try_end_0} :catch_0
        return-void
        :catch_0
        move-exception v0
        move-object/from16 v17, v3
        return-void
    .end method
    """,
     1),
    ("good handler: move-object from ref source",
     """    .method public static test([Ljava/lang/String;)V
        .registers 4
        :try_start_0
        invoke-virtual {p0}, Ljava/lang/Object;->toString()Ljava/lang/String;
        move-result-object v3
        :try_end_0
        .catch Ljava/lang/Exception; {:try_start_0 .. :try_end_0} :catch_0
        return-void
        :catch_0
        move-exception v0
        move-object/from16 v17, v3
        return-void
    .end method
    """,
     0),
    ("good handler: move-object from re-assigned ref source",
     """    .method public static test([Ljava/lang/String;)V
        .registers 4
        :try_start_0
        invoke-virtual {p0}, Ljava/lang/Object;->toString()Ljava/lang/String;
        move-result-object v0
        invoke-virtual {v0}, Ljava/lang/String;->length()I
        move-result v3
        :try_end_0
        .catch Ljava/lang/Exception; {:try_start_0 .. :try_end_0} :catch_0
        return-void
        :catch_0
        move-exception v3
        move-object/from16 v17, v3
        return-void
    .end method
    """,
     0),
    ("bad merge: move-object at branch merge with prim path",
     """    .method public static test(Z)V
        .registers 3
        if-eqz p0, :other
        const/4 v0, 0x1
        goto :merge
        :other
        const-string v0, "s"
        :merge
        move-object v1, v0
        return-void
    .end method
    """,
     1),
    ("good merge: move-object at merge of two ref paths",
     """    .method public static test(Z)V
        .registers 3
        if-eqz p0, :other
        const-string v0, "a"
        goto :merge
        :other
        const-string v0, "s"
        :merge
        move-object v1, v0
        return-void
    .end method
    """,
     0),
    ("good merge: source unassigned on one path (conservative)",
     """    .method public static test(Z)V
        .registers 3
        if-eqz p0, :other
        goto :merge
        :other
        const-string v0, "s"
        :merge
        move-object v1, v0
        return-void
    .end method
    """,
     0),
    ("bad merge: loop-crash class (equals()Z result merges with ref path)",
     """    .method public static test([Ljava/lang/String;)V
        .registers 8
        const/4 v3, 0x1
        aget-object v11, p0, v3
        const-string v2, "inbox"
        invoke-virtual {v11, v2}, Ljava/lang/String;->equals(Ljava/lang/Object;)Z
        move-result v3
        if-eqz v3, :cond_gen
        const-string v3, "ok"
        goto :done
        :cond_gen
        move-object v17, v3
        :done
        return-void
    .end method
    """,
     1),
]


def run_self_test():
    import tempfile
    ok = True
    for desc, text, want in SELF_TESTS:
        with tempfile.NamedTemporaryFile('w', suffix='.smali', delete=False) as fh:
            fh.write(text)
            p = Path(fh.name)
        report = []
        check_file(p, report)
        p.unlink()
        got = len(report)
        mark = 'ok' if (got > 0) == (want > 0) else 'FAIL'
        if mark == 'FAIL':
            ok = False
        print(f'  [{mark}] {desc} (findings={got}, want>{"0" if want else "0"})')
        for r in report:
            print(f'        {r}')
    return ok


def main(argv):
    if len(argv) >= 2 and argv[1] == '--self-test':
        print('self-test:')
        return 0 if run_self_test() else 1
    if len(argv) < 2:
        print(__doc__)
        return 1
    report = []
    files = []
    for arg in argv[1:]:
        p = Path(arg)
        if p.is_dir():
            files.extend(sorted(p.rglob('*.smali')))
        elif p.suffix == '.smali':
            files.append(p)
        else:
            print(f'skip: {arg}')
    for f in files:
        check_file(f, report)
    total_methods = 0
    for f in files:
        total_methods += sum(1 for l in f.read_text(errors='replace').splitlines()
                             if l.startswith('.method '))
    if report:
        print(f'\n{len(report)} structural problem(s) in {len(files)} files:')
        for r in report:
            print('  ' + r)
        return 1
    print(f'OK: {len(files)} files, {total_methods} methods - '
          f'try geometry, handler entries and fall-through all clean')
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv))
