"""Assembler for the protocol emulator core (v3 ISA). See docs/isa.md."""

import re
import sys

OPS = {"jmp": 0, "wait": 1, "in": 2, "out": 3, "push": 4, "pull": 4, "mov": 5, "set": 6, "irq": 7, "nop": 7}
JMP_COND = {"": 0, "!x": 1, "x--": 2, "!y": 3, "y--": 4, "pin": 5, "!osre": 6, "x!=y": 7}
IN_SRC = {"pins": 0, "x": 1, "y": 2, "null": 3, "isr": 6, "osr": 7}
OUT_DST = {"pins": 0, "x": 1, "y": 2, "null": 3, "pindirs": 4, "pc": 5}
MOV_DST = {"pins": 0, "x": 1, "y": 2, "isr": 3, "osr": 4, "pindirs": 5, "pc": 6, "crc": 7}
MOV_SRC = {"pins": 0, "x": 1, "y": 2, "isr": 3, "osr": 4, "null": 5, "crc": 6, "status": 7}
SET_DST = {"pins": 0, "x": 1, "y": 2, "coder": 3, "pindirs": 4}
IMEM_SIZE = 256


class AsmError(Exception):
    pass


class Program:
    def __init__(self, words, side_set, wrap_bottom, wrap_top, labels, origin=0):
        self.origin = origin
        self.words = words
        self.side_set = side_set
        self.wrap_bottom = wrap_bottom
        self.wrap_top = wrap_top
        self.labels = labels

    def execctrl(self):
        return self.wrap_top | (self.wrap_bottom << 8)


def _num(tok, line):
    try:
        return int(tok, 0)
    except ValueError:
        raise AsmError(f"line {line}: bad number '{tok}'")


def assemble(text):
    side_set = 0
    origin = 0
    lines = []
    labels = {}
    wrap_bottom = None
    wrap_top = None
    for n, raw in enumerate(text.splitlines(), 1):
        s = re.split(r";|//", raw, maxsplit=1)[0].strip().lower()
        if not s:
            continue
        if s.startswith(".side_set"):
            side_set = _num(s.split()[1], n)
            if side_set not in (0, 1, 2):
                raise AsmError(f"line {n}: .side_set must be 0, 1 or 2")
            continue
        if s.startswith(".origin"):
            if lines or labels:
                raise AsmError(f"line {n}: .origin must come before any instruction or label")
            origin = _num(s.split()[1], n)
            continue
        if s == ".wrap_target":
            wrap_bottom = origin + len(lines)
            continue
        if s == ".wrap":
            wrap_top = origin + len(lines) - 1
            continue
        while True:
            m = re.match(r"^([a-z_][a-z0-9_]*)\s*:(?!:)\s*", s)
            if not m:
                break
            lab, s = m.group(1), s[m.end():]
            if lab in labels:
                raise AsmError(f"line {n}: duplicate label '{lab}'")
            labels[lab] = origin + len(lines)
        if s:
            lines.append((n, s))
    if origin < 0 or origin + len(lines) > IMEM_SIZE:
        raise AsmError(f"program at origin {origin} with {len(lines)} instructions does not fit in {IMEM_SIZE} words")

    words = []
    for n, s in lines:
        words.append(_encode(n, s, side_set, labels))
    if wrap_bottom is None:
        wrap_bottom = origin
    if wrap_top is None:
        wrap_top = IMEM_SIZE - 1
    return Program(words, side_set, wrap_bottom, wrap_top, labels, origin)


def _encode(n, s, side_set, labels):
    delay = 0
    side = None
    m = re.search(r"\[(.*?)\]\s*$", s)
    if m:
        delay = _num(m.group(1).strip(), n)
        s = s[: m.start()].strip()
    m = re.search(r"\bside\s+(\S+)\s*$", s)
    if m:
        side = _num(m.group(1), n)
        s = s[: m.start()].strip()
    is_jmp = s.split(None, 1)[0] == "jmp"
    field = 2 if is_jmp else 5
    max_delay = (1 << (field - side_set)) - 1
    if delay > max_delay:
        raise AsmError(f"line {n}: delay {delay} > max {max_delay} with .side_set {side_set}")
    if side is not None:
        if side_set == 0:
            raise AsmError(f"line {n}: 'side' used without .side_set")
        if side >= (1 << side_set):
            raise AsmError(f"line {n}: side value {side} too big")
    elif side_set:
        raise AsmError(f"line {n}: every instruction needs 'side' when .side_set is on")
    df = ((side or 0) << (field - side_set)) | delay

    parts = s.split(None, 1)
    mnem = parts[0]
    rest = parts[1] if len(parts) > 1 else ""
    ops = [o.strip() for o in rest.split(",")] if rest else []
    if mnem not in OPS:
        raise AsmError(f"line {n}: unknown instruction '{mnem}'")
    op = OPS[mnem]

    def lookup(table, key, what):
        if key not in table:
            raise AsmError(f"line {n}: bad {what} '{key}'")
        return table[key]

    def nbits(tok):
        v = _num(tok, n)
        if not 1 <= v <= 16:
            raise AsmError(f"line {n}: bit count must be 1..16")
        return v & 0x1F

    if mnem == "jmp":
        toks = rest.replace(",", " ").split()
        if len(toks) == 1:
            cond, target = "", toks[0]
        elif len(toks) == 2:
            cond, target = toks
        else:
            raise AsmError(f"line {n}: jmp [cond] target")
        c = lookup(JMP_COND, cond, "jmp condition")
        addr = labels[target] if target in labels else _num(target, n)
        if not 0 <= addr < IMEM_SIZE:
            raise AsmError(f"line {n}: jump target out of range")
        return (df << 11) | (c << 8) | addr
    elif mnem == "wait":
        toks = rest.replace(",", " ").split()
        if len(toks) != 3 or toks[1] not in ("pin", "irq"):
            raise AsmError(f"line {n}: wait 0|1 pin|irq N")
        pol, idx = _num(toks[0], n), _num(toks[2], n)
        if pol not in (0, 1) or not 0 <= idx < 8:
            raise AsmError(f"line {n}: bad wait operands")
        arg = (pol << 7) | ((toks[1] == "irq") << 5) | idx
    elif mnem == "irq":
        toks = rest.replace(",", " ").split()
        if len(toks) == 1:
            toks = ["set"] + toks
        if len(toks) != 2 or toks[0] not in ("set", "clear"):
            raise AsmError(f"line {n}: irq [set|clear] N")
        idx = _num(toks[1], n)
        if not 0 <= idx < 8:
            raise AsmError(f"line {n}: irq flag must be 0..7")
        arg = ((toks[0] == "clear") << 6) | idx
    elif mnem == "in":
        if len(ops) != 2:
            raise AsmError(f"line {n}: in src, bits")
        arg = (lookup(IN_SRC, ops[0], "in source") << 5) | nbits(ops[1])
    elif mnem == "out":
        if len(ops) != 2:
            raise AsmError(f"line {n}: out dst, bits")
        arg = (lookup(OUT_DST, ops[0], "out destination") << 5) | nbits(ops[1])
    elif mnem in ("push", "pull"):
        mode = rest.strip() or "block"
        if mode not in ("block", "noblock"):
            raise AsmError(f"line {n}: {mnem} [block|noblock]")
        arg = ((mnem == "pull") << 7) | ((mode == "block") << 6)
    elif mnem == "mov":
        if len(ops) != 2:
            raise AsmError(f"line {n}: mov dst, src")
        src = ops[1]
        mop = 0
        if src.startswith(("!", "~")):
            mop, src = 1, src[1:].strip()
        elif src.startswith("::"):
            mop, src = 2, src[2:].strip()
        if src == "crclo":
            if mop:
                raise AsmError(f"line {n}: crclo takes no ! or ::")
            mop, src = 3, "crc"
        arg = (lookup(MOV_DST, ops[0], "mov destination") << 5) | (mop << 3) | lookup(MOV_SRC, src, "mov source")
    elif mnem == "set":
        if len(ops) != 2:
            raise AsmError(f"line {n}: set dst, imm")
        v = _num(ops[1], n)
        if not 0 <= v < 32:
            raise AsmError(f"line {n}: set value must be 0..31")
        arg = (lookup(SET_DST, ops[0], "set destination") << 5) | v
    else:
        if rest:
            raise AsmError(f"line {n}: nop takes no operands")
        op, arg = 5, (2 << 5) | 2
    return (op << 13) | (df << 8) | arg


def main():
    if len(sys.argv) != 2:
        print("usage: peasm.py prog.pe", file=sys.stderr)
        sys.exit(1)
    with open(sys.argv[1]) as f:
        prog = assemble(f.read())
    for w in prog.words:
        print(f"{w:04x}")
    print(f"; origin={prog.origin} side_set={prog.side_set} wrap_bottom={prog.wrap_bottom} wrap_top={prog.wrap_top}", file=sys.stderr)


if __name__ == "__main__":
    main()
