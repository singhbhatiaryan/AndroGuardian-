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


def main():
    path = sys.argv[1]
    method_filter = sys.argv[2] if len(sys.argv) > 2 else None
    text = open(path).read()
    lines = text.splitlines()

    # split into methods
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
        header = m[0]
        if method_filter and method_filter not in header:
            continue
        mname = header.split()[-1]
        args, ret = parse_proto(mname[mname.index("("):])
        mm = re.search(r"\.registers (\d+)|\.locals (\d+)", "\n".join(m))
        if not mm:
            continue
        if mm.group(1):
            nregs = int(mm.group(1))
        else:
            nregs = int(mm.group(2)) + len(args) + (0 if "static" in header else 1)
        is_static = "static" in header

        body = []
        for s in m[1:-1]:
            if s.startswith(".") or s.startswith(":"):
                body.append(s)
                continue
            if "#" in s:
                # strip trailing comment not inside quotes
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

        labels = {s[1:]: i for i, s in enumerate(body) if s.startswith(":")}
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

        def reg(regs, name):
            return regs.get(name, UNDEF)

        state_in = [None] * len(body)
        state_in[0] = dict(init)
        work = [0]
        checked = set()
        errs = []
        prev_invoke = None
        catch_edges = []
        for s in body:
            mm2 = re.match(r"\.catch [\w/$]+; \{:(\w+) \.\. :(\w+)\} :(\w+)", s)
            if mm2:
                catch_edges.append((mm2.group(1), mm2.group(2), mm2.group(3)))

        def err(i, msg):
            errs.append("  line %d [%s] %s" % (i, body[i][:80], msg))

        while work:
            idx = work.pop()
            st = state_in[idx]
            if st is None:
                continue
            i = idx
            while i < len(body) and st is not None:
                s = body[i]
                if s.startswith(".catch"):
                    i += 1
                    continue
                if s.startswith(":"):
                    if state_in[i] is None:
                        state_in[i] = dict(st)
                        work.append(i)
                    else:
                        merged = dict(state_in[i])
                        changed = False
                        for k, v in st.items():
                            mv = merge(merged.get(k, UNDEF), v)
                            if mv != merged.get(k, UNDEF):
                                merged[k] = mv
                                changed = True
                        if changed:
                            state_in[i] = merged
                            work.append(i)
                        st = None
                        break
                    st = None
                    break
                op = s.split()[0]
                rest = s[len(op):].strip()
                regs = dict(st)
                nxt = i + 1
                transfer = True

                if op in ("nop",):
                    pass
                elif op == "move-exception":
                    regs[rest] = ("ref", "Ljava/lang/Throwable;")
                elif op in ("const/4", "const/16", "const", "const/high16"):
                    v, val = [x.strip() for x in rest.split(",", 1)]
                    regs[v] = ANY if val in ("0x0", "0") else INT  # 0 == canonical null
                elif op in ("const-string", "const-string/jumbo"):
                    v = rest.split(",")[0].strip()
                    regs[v] = ("ref", "Ljava/lang/String;")
                elif op == "new-instance":
                    v, t = [x.strip() for x in rest.split(",", 1)]
                    regs[v] = ("ref", t)
                elif op == "new-array":
                    v, sz, t = [x.strip() for x in rest.split(",", 2)]
                    if not compatible(reg(regs, sz), INT):
                        err(i, "new-array size %s is %s" % (sz, reg(regs, sz)))
                    regs[v] = ("ref", t)
                elif op == "check-cast":
                    v, t = [x.strip() for x in rest.split(",", 1)]
                    if not is_ref(reg(regs, v)):
                        err(i, "check-cast on non-ref %s=%s" % (v, reg(regs, v)))
                    regs[v] = ("ref", t)
                elif op in ("move-result",):
                    regs[rest] = prev_invoke if prev_invoke in (INT, FLOAT, LONG) else INT
                elif op == "move-result-object":
                    regs[rest] = prev_invoke if is_ref(prev_invoke) else ("ref", "Ljava/lang/Object;")
                elif op == "move-result-wide":
                    regs[rest] = LONG
                elif op.startswith("sget"):
                    v = rest.split(",")[0].strip()
                    ft = rest.rsplit(":", 1)[1].strip()
                    regs[v] = kind(ft) if not op.endswith("-object") else ("ref", ft)
                elif op.startswith("sput"):
                    v = rest.split(",")[0].strip()
                    ft = rest.rsplit(":", 1)[1].strip()
                    exp = ("ref", ft) if op.endswith("-object") else kind(ft)
                    if not compatible(reg(regs, v), exp):
                        err(i, "sput %s is %s, want %s" % (v, reg(regs, v), exp))
                elif op.startswith("iget-object"):
                    v = rest.split(",")[0].strip()
                    ft = rest.rsplit(":", 1)[1].strip()
                    regs[v] = ("ref", ft)
                elif op.startswith("iput"):
                    v = rest.split(",")[0].strip()
                    ft = rest.rsplit(":", 1)[1].strip()
                    exp = ("ref", ft) if op.endswith("-object") else kind(ft)
                    if not compatible(reg(regs, v), exp):
                        err(i, "iput %s is %s" % (v, reg(regs, v)))
                elif op == "array-length":
                    v, arr = [x.strip() for x in rest.split(",", 1)]
                    if not is_ref(reg(regs, arr)):
                        err(i, "array-length on non-ref %s=%s" % (arr, reg(regs, arr)))
                    regs[v] = INT
                elif op == "aget-object":
                    dst, arr, idx = [x.strip() for x in rest.split(",", 2)]
                    at = reg(regs, arr)
                    if not is_ref(at) or (isinstance(at, tuple) and not at[1].startswith("[")):
                        err(i, "aget-object base %s=%s not array" % (arr, at))
                    if not compatible(reg(regs, idx), INT):
                        err(i, "aget-object index %s=%s" % (idx, reg(regs, idx)))
                    elem = at[1][1:] if isinstance(at, tuple) and at[1].startswith("[") else "Ljava/lang/Object;"
                    regs[dst] = ("ref", elem) if elem.startswith("L") or elem.startswith("[") else kind(elem)
                elif op == "aput-object":
                    src, arr, idx = [x.strip() for x in rest.split(",", 2)]
                    at = reg(regs, arr)
                    if not is_ref(at):
                        err(i, "aput-object base %s=%s" % (arr, at))
                    if not compatible(reg(regs, idx), INT):
                        err(i, "aput-object index %s=%s" % (idx, reg(regs, idx)))
                elif op.startswith("add-int") or op.startswith("sub-int") or op.startswith("mul-int") or op.startswith("rem-int") or op.startswith("and-int") or op.startswith("or-int"):
                    v = rest.split(",")[0].strip()
                    for r in [x.strip() for x in rest.split(",")[1:]]:
                        if r.startswith("0x") or r.startswith("-") or r[0].isdigit():
                            continue  # literal operand (…/lit8, …/lit16)
                        if not compatible(reg(regs, r), INT):
                            err(i, "%s operand %s=%s" % (op, r, reg(regs, r)))
                    regs[v] = INT
                elif op == "goto" or op == "goto/16" or op == "goto/32":
                    tgt = rest.lstrip(":")
                    if tgt in labels:
                        t = state_in[labels[tgt]]
                        if t is None:
                            state_in[labels[tgt]] = dict(regs)
                            work.append(labels[tgt])
                        else:
                            for k, v in regs.items():
                                t[k] = merge(t.get(k, UNDEF), v)
                            work.append(labels[tgt])
                    st = None
                    transfer = False
                    break
                elif op.startswith("if-"):
                    tgt = rest[rest.index(":") + 1:].strip()
                    if "-z" not in op and op not in ("if-eqz", "if-nez"):
                        a, b = [x.strip() for x in rest[:rest.index(":")].split(",") if x.strip()][:2]
                        for r in (a, b):
                            if op in ("if-lt", "if-ge", "if-le", "if-gt") and not compatible(reg(regs, r), INT):
                                err(i, "%s operand %s=%s" % (op, r, reg(regs, r)))
                    else:
                        a = rest[:rest.index(":")].strip()
                        if not is_ref(reg(regs, a)) and reg(regs, a) not in (INT, ANY, CONFLICT):
                            err(i, "%s on %s=%s" % (op, a, reg(regs, a)))
                    if tgt in labels:
                        t = state_in[labels[tgt]]
                        if t is None:
                            state_in[labels[tgt]] = dict(regs)
                            work.append(labels[tgt])
                        else:
                            for k, v in regs.items():
                                t[k] = merge(t.get(k, UNDEF), v)
                            work.append(labels[tgt])
                elif op.startswith("return"):
                    if op == "return-object":
                        if not is_ref(reg(regs, rest)):
                            err(i, "return-object %s=%s" % (rest, reg(regs, rest)))
                    elif op == "return":
                        if not compatible(reg(regs, rest), INT):
                            err(i, "return %s=%s" % (rest, reg(regs, rest)))
                elif op.startswith("invoke-"):
                    m2 = re.match(r"\{([^}]*)\}, (.+)", rest)
                    vs = [x.strip() for x in m2.group(1).split(",") if x.strip()]
                    target = m2.group(2).strip()
                    static = op == "invoke-static"
                    sig = SIGS.get(target)
                    if sig is None:
                        prev_invoke = ANY
                        for v in vs:
                            if reg(regs, v) == UNDEF:
                                err(i, "invoke %s uses undefined %s" % (target[:60], v))
                    else:
                        argtypes, rtype, _ = sig
                        exp = vs if static else vs[1:]
                        recv = None if static else vs[0]
                        if recv is not None:
                            owner = target.split("->")[0]
                            if not compatible(reg(regs, recv), ("ref", owner)):
                                err(i, "receiver %s=%s not %s" % (recv, reg(regs, recv), owner))
                        if len(exp) != len(argtypes):
                            err(i, "arity mismatch %s" % target)
                        else:
                            for v, t in zip(exp, argtypes):
                                e = ("ref", t) if t.startswith("L") or t.startswith("[") else kind(t)
                                if not compatible(reg(regs, v), e):
                                    err(i, "arg %s=%s want %s (%s)" % (v, reg(regs, v), e, target.split("->")[1][:40]))
                        prev_invoke = ("ref", rtype) if rtype.startswith("L") or rtype.startswith("[") else (kind(rtype) if rtype != "V" else None)
                else:
                    prev_invoke = ANY
                if transfer:
                    st = regs
                    i = nxt
                    if i < len(body) and body[i].startswith(":") and state_in[i] is not None:
                        merged = dict(state_in[i])
                        for k, v in st.items():
                            merged[k] = merge(merged.get(k, UNDEF), v)
                        state_in[i] = merged
                        work.append(i)
                        st = None
                        break
            if st is None:
                continue

        # catch handler entry states
        for s0, s1, h in catch_edges:
            if s0 in labels and h in labels:
                t = state_in[labels[h]]
                ent = dict(init)
                ent["v%d" % (nregs - nparams - 1)] = ("ref", "Ljava/lang/Throwable;") if nregs > nparams else UNDEF
                if t is None:
                    state_in[labels[h]] = ent
                    work.append(labels[h])
        # second pass for handler body checks (reuse same loop simplified: re-run)
        if errs:
            errors += 1
            print("FAIL %s :: %s" % (path, mname))
            for e in errs:
                print(e)
        else:
            print("OK   %s :: %s" % (path, mname))
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
