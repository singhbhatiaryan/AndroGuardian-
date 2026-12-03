#!/usr/bin/env python3
"""Crude but real dex-style register type checker for smali methods.

Runs a forward dataflow over one .smali file and flags exactly the class of
bug that caused the 2026-12 launch crash: a register holding one type is used
as another (dex verifier rejects the whole method -> VerifyError at class
load). Unknown invokes produce permissive "any" types; a conflict/undefined
register is an error only where it is USED, matching ART's rule.

Usage: python tools/verify_method_types.py <file.smali> [method-substring]
"""
import re
import sys

INT, FLOAT, LONG, UNDEF, ANY, CONFLICT = "int", "float", "long", "undef", "any", "conflict"

HIERARCHY = {
    "Ljava/lang/Object;": None,
    "Ljava/lang/Exception;": "Ljava/lang/Object;",
    "Ljava/lang/RuntimeException;": "Ljava/lang/Exception;",
    "Ljava/io/IOException;": "Ljava/lang/Exception;",
    "Ljava/io/Reader;": "Ljava/lang/Object;",
    "Ljava/io/InputStreamReader;": "Ljava/io/Reader;",
    "Ljava/io/BufferedReader;": "Ljava/io/Reader;",
    "Ljava/io/InputStream;": "Ljava/lang/Object;",
    "Ljava/net/URL;": "Ljava/lang/Object;",
    "Ljava/net/URLConnection;": "Ljava/lang/Object;",
    "Ljava/net/HttpURLConnection;": "Ljava/net/URLConnection;",
    "Ljava/lang/String;": "Ljava/lang/Object;",
    "Ljava/lang/StringBuilder;": "Ljava/lang/Object;",
    "Ljava/lang/Integer;": "Ljava/lang/Object;",
    "Landroid/app/Activity;": "Landroid/content/Context;",
    "Landroid/content/Context;": "Ljava/lang/Object;",
    "Landroid/app/Application;": "Landroid/content/Context;",
    "Landroid/os/Bundle;": "Ljava/lang/Object;",
    "Landroid/util/Log;": "Ljava/lang/Object;",
    "Landroid/os/Process;": "Ljava/lang/Object;",
    "Ljava/lang/Thread;": "Ljava/lang/Object;",
    "Ljava/lang/StringBuffer;": "Ljava/lang/Object;",
}

SIGS = {
    "Ljava/lang/Integer;->toString(I)Ljava/lang/String;": (["I"], "Ljava/lang/String;", True),
    "Ljava/lang/StringBuilder;-><init>()V": ([], "V", False),
    "Ljava/lang/StringBuilder;->append(Ljava/lang/String;)Ljava/lang/StringBuilder;": (["Ljava/lang/String;"], "Ljava/lang/StringBuilder;", False),
    "Ljava/lang/StringBuilder;->toString()Ljava/lang/String;": ([], "Ljava/lang/String;", False),
    "Ljava/net/URL;-><init>(Ljava/lang/String;)V": (["Ljava/lang/String;"], "V", False),
    "Ljava/net/URL;->openConnection()Ljava/net/URLConnection;": ([], "Ljava/net/URLConnection;", False),
    "Ljava/net/HttpURLConnection;->setConnectTimeout(I)V": (["I"], "V", False),
    "Ljava/net/HttpURLConnection;->setReadTimeout(I)V": (["I"], "V", False),
    "Ljava/net/HttpURLConnection;->setDoInput(Z)V": (["I"], "V", False),
    "Ljava/net/HttpURLConnection;->getResponseCode()I": ([], "I", False),
    "Ljava/net/HttpURLConnection;->getInputStream()Ljava/io/InputStream;": ([], "Ljava/io/InputStream;", False),
    "Ljava/io/InputStreamReader;-><init>(Ljava/io/InputStream;)V": (["Ljava/io/InputStream;"], "V", False),
    "Ljava/io/BufferedReader;-><init>(Ljava/io/Reader;)V": (["Ljava/io/Reader;"], "V", False),
    "Ljava/io/BufferedReader;->readLine()Ljava/lang/String;": ([], "Ljava/lang/String;", False),
    "Ljava/lang/String;->startsWith(Ljava/lang/String;)Z": (["Ljava/lang/String;"], "I", False),
    "Ljava/lang/String;->length()I": ([], "I", False),
    "Ljava/lang/String;->split(Ljava/lang/String;I)[Ljava/lang/String;": (["Ljava/lang/String;", "I"], "[Ljava/lang/String;", False),
    "Landroid/util/Log;->e(Ljava/lang/String;Ljava/lang/String;Ljava/lang/Throwable;)I": (["Ljava/lang/String;", "Ljava/lang/String;", "Ljava/lang/Throwable;"], "I", True),
    "Landroid/os/Process;->myPid()I": ([], "I", True),
    "Landroid/os/Process;->killProcess(I)V": (["I"], "V", True),
    "Ljava/lang/System;->exit(I)V": (["I"], "V", True),
    "Ljava/lang/Thread;->setDefaultUncaughtExceptionHandler(Ljava/lang/Thread$UncaughtExceptionHandler;)V": (["Ljava/lang/Thread$UncaughtExceptionHandler;"], "V", True),
    "Landroid/app/Activity;-><init>()V": ([], "V", False),
    "Landroid/app/Activity;->onCreate(Landroid/os/Bundle;)V": (["Landroid/os/Bundle;"], "V", False),
    "Landroid/app/Activity;->onRequestPermissionsResult(I[Ljava/lang/String;[I)V": (["I", "[Ljava/lang/String;", "[I"], "V", False),
    "Landroid/app/Activity;->requestPermissions([Ljava/lang/String;I)V": (["[Ljava/lang/String;", "I"], "V", False),
    "Landroid/app/Activity;->finish()V": ([], "V", False),
    "Landroid/app/Application;->onCreate()V": ([], "V", False),
    "Landroid/content/Context;->getApplicationContext()Landroid/content/Context;": ([], "Landroid/content/Context;", False),
}

PARAM_KINDS = {"I": INT, "Z": INT, "B": INT, "C": INT, "S": INT, "F": FLOAT, "J": LONG, "D": LONG}


def parse_proto(proto):
    """'([Ljava/lang/String;I)V' -> (['[Ljava/lang/String;', 'I'], 'V')"""
    args, i = [], proto.index("(") + 1
    while proto[i] != ")":
        start = i
        while proto[i] == "[":
            i += 1
        if proto[i] == "L":
            i = proto.index(";", i) + 1
        else:
            i += 1
        args.append(proto[start:i])
    return args, proto[proto.index(")") + 1:]


def kind(t):
    if t in ("I", "Z", "B", "C", "S"):
        return INT
    if t == "F":
        return FLOAT
    if t in ("J", "D"):
        return LONG
    return ("ref", t)


def merge(a, b):
    if a == b:
        return a
    if a == UNDEF:
        return b
    if b == UNDEF:
        return a
    if a == ANY or b == ANY:
        return ANY
    if isinstance(a, tuple) and isinstance(b, tuple) and a[0] == b[0] == "ref":
        x, y = a[1], b[1]
        while x is not None and x != y:
            x = HIERARCHY.get(x, "\x00") if x != "\x00" else None
            if x == "\x00":
                x, y = None, y  # walk other side below
                break
        if x == y:
            return a
        x, y = a[1], b[1]
        seen = set()
        while x is not None and x not in seen:
            seen.add(x)
            x = HIERARCHY.get(x)
        while y is not None:
            if y in seen:
                return ("ref", y)
            y = HIERARCHY.get(y)
        return CONFLICT
    return CONFLICT


def is_ref(t):
    return t == ANY or (isinstance(t, tuple) and t[0] == "ref")


def compatible(t, expect):
    if t in (UNDEF, CONFLICT):
        return False
    if t == ("ref", "Lthis;") and (expect == ANY or isinstance(expect, tuple)):
        return True
    if t == ANY:
        return True
    if isinstance(expect, tuple):  # ref expectation
        if not is_ref(t):
            return False
        if t == ANY or expect[1] == ANY:
            return True
        x = t[1]
        want = expect[1]
        seen = set()
        while x is not None and x not in seen:
            if x == want:
                return True
            seen.add(x)
            x = HIERARCHY.get(x, "\x00") if x not in HIERARCHY else HIERARCHY.get(x)
            if x == "\x00":
                break
        return False
    return t == expect  # scalar


def load(scalar, s):
    if scalar == "int":
        return INT
    if scalar == "float":
        return FLOAT
    return LONG


def simulate(body, i, regs, SIGS_, errors_):
    """Transfer one instruction. Returns (fall_regs_or_None, [(succ, succ_regs)])."""
    s = body[i]
    if s.startswith(".catch") or s.startswith(".line") or s.startswith(".param") or s.startswith(".local") or s.startswith(".end local"):
        return regs, []
    op = s.split()[0]
    rest = s[len(op):].strip()
    st = dict(regs)
    succ = []

    def err(msg):
        errors_.append("  insn %d [%s] %s" % (i, s[:80], msg))

    def regv(name):
        return st.get(name.strip(), UNDEF)

    if op == "nop":
        pass
    elif re.match(r"^move(-wide|-object)?(/16|/from16)?$", op):
        dst, sreg = [x.strip() for x in rest.split(",")]
        st[dst] = regv(sreg)
    elif op == "move-exception":
        st[rest] = ("ref", "Ljava/lang/Throwable;")
    elif op in ("const/4", "const/16", "const", "const/high16"):
        v, val = [x.strip() for x in rest.split(",", 1)]
        st[v] = ANY if val in ("0x0", "0") else INT
    elif op.startswith("const-wide"):
        v = rest.split(",")[0].strip()
        st[v] = LONG
        if v.startswith("v"):
            n = int(v[1:])
            st["v%d" % (n + 1)] = LONG
    elif re.match(r"^(int|long|float|double)-to-(int|long|float|double|byte|char|short)$", op):
        dst = rest.split(",")[0].strip()
        tgt = op.split("-to-")[1]
        st[dst] = LONG if tgt == "long" else FLOAT if tgt in ("float", "double") else INT
    elif op == "const-class":
        v, t = [x.strip() for x in rest.split(",", 1)]
        st[v] = ("ref", t)
    elif op in ("const-string", "const-string/jumbo"):
        st[rest.split(",")[0].strip()] = ("ref", "Ljava/lang/String;")
    elif op == "new-instance":
        v, t = [x.strip() for x in rest.split(",", 1)]
        st[v] = ("ref", t)
    elif op == "new-array":
        v, sz, t = [x.strip() for x in rest.split(",", 2)]
        if not compatible(regv(sz), INT):
            err("new-array size %s is %s" % (sz, regv(sz)))
        st[v] = ("ref", t)
    elif op == "check-cast":
        v, t = [x.strip() for x in rest.split(",", 1)]
        if not is_ref(regv(v)):
            err("check-cast on non-ref %s=%s" % (v, regv(v)))
        st[v] = ("ref", t)
    elif op == "move-result":
        st[rest] = prev_type[0] if prev_type[0] in (INT, FLOAT, LONG) else INT
    elif op == "move-result-object":
        t = prev_type[0]
        st[rest] = t if is_ref(t) else ("ref", "Ljava/lang/Object;")
    elif op == "move-result-wide":
        st[rest] = LONG
    elif op.startswith("sget"):
        v = rest.split(",")[0].strip()
        ft = rest.rsplit(":", 1)[1].strip()
        st[v] = ("ref", ft) if op.endswith("-object") else kind(ft)
    elif op.startswith("sput"):
        v = rest.split(",")[0].strip()
        ft = rest.rsplit(":", 1)[1].strip()
        exp = ("ref", ft) if op.endswith("-object") else kind(ft)
        if not compatible(regv(v), exp):
            err("sput %s is %s, want %s" % (v, regv(v), exp))
    elif op.startswith("iget"):
        v = rest.split(",")[0].strip()
        ft = rest.rsplit(":", 1)[1].strip()
        st[v] = ("ref", ft) if op.endswith("-object") else kind(ft)
    elif op.startswith("iput"):
        v = rest.split(",")[0].strip()
        ft = rest.rsplit(":", 1)[1].strip()
        exp = ("ref", ft) if op.endswith("-object") else kind(ft)
        if not compatible(regv(v), exp):
            err("iput %s is %s" % (v, regv(v)))
    elif op == "array-length":
        v, arr = [x.strip() for x in rest.split(",", 1)]
        if not is_ref(regv(arr)):
            err("array-length on non-ref %s=%s" % (arr, regv(arr)))
        st[v] = INT
    elif op == "aget-object":
        dst, arr, idx = [x.strip() for x in rest.split(",", 2)]
        at = regv(arr)
        if not is_ref(at) or (isinstance(at, tuple) and not at[1].startswith("[")):
            err("aget-object base %s=%s not array" % (arr, at))
        if not compatible(regv(idx), INT):
            err("aget-object index %s=%s" % (idx, regv(idx)))
        elem = at[1][1:] if isinstance(at, tuple) and at[1].startswith("[") else "Ljava/lang/Object;"
        st[dst] = ("ref", elem) if elem.startswith("L") or elem.startswith("[") else kind(elem)
    elif op == "aput-object":
        src_, arr, idx = [x.strip() for x in rest.split(",", 2)]
        at = regv(arr)
        if not is_ref(at):
            err("aput-object base %s=%s" % (arr, at))
        if not compatible(regv(idx), INT):
            err("aput-object index %s=%s" % (idx, regv(idx)))
        if not is_ref(regv(src_)):
            err("aput-object src %s=%s" % (src_, regv(src_)))
    elif re.match(r"^(add|sub|mul|div|rem|and|or|xor|shl|shr|ushr)-(int|long)", op):
        v = rest.split(",")[0].strip()
        for r in [x.strip() for x in rest.split(",")[1:]]:
            if r.startswith("0x") or r.startswith("-") or (r and r[0].isdigit()):
                continue
            if not compatible(regv(r), INT):
                err("%s operand %s=%s" % (op, r, regv(r)))
        st[v] = INT
    elif op.startswith("goto"):
        tgt = rest.lstrip(":").strip()
        succ.append((tgt, st))
        return None, succ
    elif op.startswith("if-"):
        parts = [x.strip() for x in rest.split(",")]
        tgt = parts[-1].lstrip(":").strip()
        if op in ("if-eqz", "if-nez"):
            t = regv(parts[0])
            if t == UNDEF:
                err("%s on undefined %s" % (op, parts[0]))
        else:
            ops_ = parts[:1] if op.endswith("z") else parts[:2]
            for r in ops_:
                if op.startswith(("if-lt", "if-ge", "if-le", "if-gt")) and not compatible(regv(r), INT):
                    err("%s operand %s=%s" % (op, r, regv(r)))
        succ.append((tgt, st))
    elif op.startswith("return"):
        if op == "return-object":
            if not is_ref(regv(rest)):
                err("return-object %s=%s" % (rest, regv(rest)))
        elif op == "return":
            if not compatible(regv(rest), INT):
                err("return %s=%s" % (rest, regv(rest)))
        return None, succ
    elif op.startswith("invoke-"):
        m2 = re.match(r"\{([^}]*)\},\s*(.+)", rest)
        argpart = m2.group(1)
        if ".." in argpart:
            a, b = [x.strip() for x in argpart.split("..")]
            start = int(a[1:])
            end = int(b[1:])
            vs = ["v%d" % n for n in range(start, end + 1)]
        else:
            vs = [x.strip() for x in argpart.split(",") if x.strip()]
        target = m2.group(2).strip()
        static = op == "invoke-static"
        sig = SIGS_.get(target)
        if sig is None:
            prev_type[0] = ANY
            for v in vs:
                if regv(v) == UNDEF:
                    err("invoke %s uses undefined %s" % (target[:60], v))
        else:
            argtypes, rtype, _ = sig
            exp = vs if static else vs[1:]
            if not static:
                owner = target.split("->")[0]
                if not compatible(regv(vs[0]), ("ref", owner)):
                    err("receiver %s=%s not %s" % (vs[0], regv(vs[0]), owner))
            if len(exp) != len(argtypes):
                err("arity mismatch %s" % target)
            else:
                for v, t in zip(exp, argtypes):
                    e = ("ref", t) if t.startswith("L") or t.startswith("[") else kind(t)
                    if not compatible(regv(v), e):
                        err("arg %s=%s want %s (%s)" % (v, regv(v), e, target.split("->")[1][:40]))
            prev_type[0] = ("ref", rtype) if rtype.startswith("L") or rtype.startswith("[") else (kind(rtype) if rtype != "V" else None)
    else:
        prev_type[0] = ANY
    return st, succ


prev_type = [None]


def run_method(m, path):
    header = m[0]
    mname = header.split()[-1]
    args, ret = parse_proto(mname[mname.index("("):])
    mm = re.search(r"\.registers (\d+)|\.locals (\d+)", "\n".join(m))
    if not mm:
        return True, ""
    if mm.group(1):
        nregs = int(mm.group(1))
    else:
        nregs = int(mm.group(2)) + len(args) + (0 if "static" in header else 1)
    is_static = "static" in header

    body = []
    for s in m[1:-1]:
        s = s.strip()
        if not s:
            continue
        if s.startswith(".registers") or s.startswith(".locals"):
            continue
        if s.startswith(".param") or s.startswith(".line") or s.startswith(".local") or s.startswith(".end local") or s.startswith(".end local"):
            continue
        if s.startswith(".catch"):
            body.append(s)
            continue
        if s.startswith(".annotation") or s.startswith(".end annotation") or s.startswith(".subannotation") or s.startswith(".end subannotation") or s.startswith(".prologue") or s.startswith(".array-data") or s.startswith(".end array-data"):
            continue
        if not s.startswith(".") and not s.startswith(":") and "#" in s:
            outq, inq = [], False
            for ch in s:
                if ch == '"':
                    inq = not inq
                if ch == "#" and not inq:
                    break
                outq.append(ch)
            s = "".join(outq).strip()
        if s:
            body.append(s)

    labels = {s[1:].strip(): i for i, s in enumerate(body) if s.startswith(":")}
    init = {}
    ai = 0
    if not is_static:
        init["p0"] = ("ref", "Lthis;")
        ai = 1
    for j, a in enumerate(args):
        init["p%d" % (j + ai)] = kind(a)
    nparams = len(args) + (0 if is_static else 1)
    for v in range(nregs - nparams):
        init["v%d" % v] = UNDEF

    state_in = {0: dict(init)}
    errors = []
    work = [0]
    seen = 0
    catch_edges = []
    for s in body:
        mm2 = re.match(r"\.catch [\w/$]+; \{:(\w+) \.\. :(\w+)\} :(\w+)", s)
        if mm2:
            catch_edges.append((mm2.group(1), mm2.group(2), mm2.group(3)))
    # catch handler entry states
    for s0, s1, h in catch_edges:
        if h in labels:
            ent = dict(init)
            if nregs > nparams:
                ent["v%d" % (nregs - nparams - 1)] = ("ref", "Ljava/lang/Throwable;")
            state_in[labels[h]] = merge_states(state_in.get(labels[h]), ent)
            work.append(labels[h])

    while work and seen < 200000:
        seen += 1
        idx = work.pop()
        st = state_in.get(idx)
        if st is None:
            continue
        i = idx
        while i < len(body):
            s = body[i]
            if s.startswith(":"):
                # label: merge and stop this straight-line run
                if i not in state_in:
                    state_in[i] = dict(st)
                    work.append(i)
                    break
                merged = merge_states(state_in[i], st)
                if merged != state_in[i]:
                    state_in[i] = merged
                    work.append(i)
                break
            if s.startswith(".catch"):
                i += 1
                continue
            fall, succ = simulate(body, i, st, SIGS, errors)
            for tgt, tregs in succ:
                if tgt not in labels:
                    errors.append("  insn %d [%s] unknown label :%s" % (i, s[:60], tgt))
                    continue
                ti = labels[tgt]
                merged = merge_states(state_in.get(ti), tregs)
                if state_in.get(ti) != merged:
                    state_in[ti] = merged
                    work.append(ti)
            if fall is None:
                break
            st = fall
            i += 1

    if errors:
        return False, "\n".join(errors)
    return True, ""


def merge_states(a, b):
    if a is None:
        return dict(b)
    if b is None:
        return dict(a)
    out = dict(a)
    for k, v in b.items():
        out[k] = merge(out.get(k, UNDEF), v)
    return out


def main():
    path = sys.argv[1]
    method_filter = sys.argv[2] if len(sys.argv) > 2 else None
    text = open(path).read()
    lines = text.splitlines()

    methods, cur = [], None
    for ln in lines:
        s = ln.strip()
        if s.startswith(".method"):
            cur = [s]
        elif cur is not None:
            cur.append(s)
            if s.startswith(".end method"):
                methods.append(cur)
                cur = None

    errors = 0
    for m in methods:
        mname = m[0].split()[-1]
        if method_filter and method_filter not in mname:
            continue
        ok, detail = run_method(m, path)
        if ok:
            print("OK   %s :: %s" % (path, mname))
        else:
            errors += 1
            print("FAIL %s :: %s" % (path, mname))
            print(detail)
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
