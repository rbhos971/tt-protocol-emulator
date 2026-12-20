"""Clock-accurate reference model of one protocol emulator lane, written from docs/isa.md.

It covers the core ISA (jmp, wait pin/irq, in, out, push/pull, mov, set, irq), side-set,
delays, wrap, CLKDIV, autopush/autopull, the FIFOs and the shared flags. The line coder,
CRC feeding and append on autopull are left out: the protocol tests cover them end to end.

Timing rules (from the ISA doc):
- A tick is every CLKDIV clocks (0/1 = every clock), counted from the first clock after run.
- An instruction executes on a tick, then the lane idles for `delay` ticks. A stalled
  instruction retries on every tick.
- Fetching takes one clock after the lane starts and after a computed jump (out pc, mov pc);
  it overlaps idle (delay) and non-tick clocks, so it only costs a tick at CLKDIV 1 with no delay.
  Taken jmp instructions cost nothing extra.
- jmp pin samples the pin one clock before the jmp executes; everything else samples the
  pins in the clock it executes.
- jmp !osre is decided in the clock before it executes. If the jmp was fetched in that clock, it sees
  the TX FIFO including a word the host pushes in that clock; if it was already waiting (CLKDIV >= 2,
  or after a delay or a stall), it sees the FIFO as it was at the start of that clock.
- The lane sees the shared flags through a register: q(t+1) = flags(t) & ~own_clear(t).
"""

M16 = 0xFFFF


def nbits_of(arg):
    n = arg & 31
    return 16 if n == 0 or n > 16 else n


def mask(n):
    return M16 if n >= 16 else (1 << n) - 1


def rpins(p, base):
    """Pins read from base upward: bit k = pin (base + k) mod 8."""
    return ((p >> base) | (p << (8 - base))) & 0xFF


def wpins(cur, base, cnt, v):
    """Write v's low cnt bits to pins base, base+1, ... (mod 8)."""
    for k in range(min(cnt, 8)):
        j = (base + k) & 7
        cur = (cur & ~(1 << j)) | (((v >> k) & 1) << j)
    return cur


def bitrev16(v):
    return int(f"{v & M16:016b}"[::-1], 2)


class Lane:
    def __init__(self, mem, cfg, txwords):
        self.mem = list(mem)
        self.clkdiv = cfg.get(0, 0)
        pc_ = cfg.get(1, 0)
        self.out_base, self.set_base, self.in_base = pc_ & 7, (pc_ >> 3) & 7, (pc_ >> 6) & 7
        self.side_base, self.side_n = (pc_ >> 9) & 7, (pc_ >> 12) & 3
        ex = cfg.get(2, 0x00FF)
        self.wrap_top, self.wrap_bot = ex & 0xFF, ex >> 8
        sh = cfg.get(3, 0x0003)
        self.out_right, self.in_right = sh & 1, (sh >> 1) & 1
        self.autopull, self.autopush = (sh >> 2) & 1, (sh >> 3) & 1
        th = lambda v: 16 if v == 0 or v > 16 else v
        self.pull_th, self.push_th = th((sh >> 4) & 31), th((sh >> 9) & 31)
        p2 = cfg.get(4, 0)
        self.out_cnt, self.set_cnt, self.jmp_pin = p2 & 15, (p2 >> 4) & 15, (p2 >> 8) & 7
        self.crc32 = (cfg.get(6, 0) >> 2) & 1
        # state
        self.pc = 0
        self.valid = False
        self.dly = 0
        self.x = self.y = self.isr = self.osr = 0
        self.isc, self.osc = 0, 16
        self.crc = 0
        self.po = self.oe = 0
        self.txf = list(txwords)[:8]
        self.rxf = []
        self.flags = 0
        self.q = 0
        self.clock = 0
        self.loaded = 0                    # clock in which the current instruction was fetched
        self.ntx_start = [0, 0]            # TX FIFO depth at the start of the previous / this clock

    # --- helpers -------------------------------------------------------------
    def next_seq(self, p):
        return self.wrap_bot if p == self.wrap_top else (p + 1) & 0xFF

    def osre(self):
        return (self.osc < self.pull_th) or (self.autopull and len(self.txf) > 0)

    def split(self, w):
        op = w >> 13
        df = ((w >> 11) & 3) << 3 if op == 0 else (w >> 8) & 31
        if self.side_n == 1:
            side, dly = df >> 4, (df >> 3) & 1 if op == 0 else df & 15
        elif self.side_n == 2:
            side, dly = df >> 3, 0 if op == 0 else df & 7
        else:
            side, dly = None, df >> 3 if op == 0 else df
        return op, side, dly, w & 0xFF

    # --- one clock -----------------------------------------------------------
    def step(self, pins, pins_prev, host_push=None, host_pop=False):
        """Advance one clock. pins = synchronized pin input this clock, pins_prev = last clock's.
        The host's FIFO push/pop in this clock land at its end (a push into a full FIFO is dropped)."""
        tx_full0, rx_empty0 = len(self.txf) >= 8, not self.rxf
        self.ntx_start = [self.ntx_start[1], len(self.txf)]
        c = self.clock
        self.clock += 1
        iset = iclr = 0
        if c >= 1:
            d = max(self.clkdiv, 1)
            tick = (c - 1) % d == 0
            was_valid = self.valid
            if not was_valid:
                self.loaded = c            # the refill fetches this clock
            self.valid = True
            if tick:
                if self.dly:
                    self.dly -= 1
                elif was_valid:
                    iset, iclr = self.execute(pins, pins_prev)
        if host_push is not None and not tx_full0:
            self.txf.append(host_push)
        if host_pop and not rx_empty0:
            self.rxf.pop(0)
        self.q = self.flags & ~iclr & 0xFF
        self.flags = ((self.flags & ~iclr) | iset) & 0xFF

    def execute(self, pins, pins_prev):
        w = self.mem[self.pc]
        op, side, delay, arg = self.split(w)
        nb = nbits_of(arg)
        stall = False
        nxt = self.next_seq(self.pc)
        computed = None
        iset = iclr = 0
        s = dict(x=self.x, y=self.y, isr=self.isr, osr=self.osr, isc=self.isc, osc=self.osc,
                 po=self.po, oe=self.oe, crc=self.crc)
        pop_tx = push_rx = None

        if op == 0:
            cond = (w >> 8) & 7
            xv, yv = self.x, self.y
            if self.loaded == self.clock - 2:
                osre = self.osre()
            else:
                osre = (self.osc < self.pull_th) or (self.autopull and self.ntx_start[0] > 0)
            c = [True, xv == 0, xv != 0, yv == 0, yv != 0,
                 bool((pins_prev >> self.jmp_pin) & 1), osre, xv != yv][cond]
            if cond == 2:
                s["x"] = (xv - 1) & M16
            if cond == 4:
                s["y"] = (yv - 1) & M16
            if c:
                nxt = arg
        elif op == 1:
            pol = arg >> 7
            if (arg >> 5) & 3 == 1:
                n = arg & 7
                stall = ((self.q >> n) & 1) != pol
                if pol and not stall:
                    iclr = 1 << n
            else:
                stall = ((rpins(pins, self.in_base) >> (arg & 7)) & 1) != pol
        elif op == 2:
            srcsel = arg >> 5
            src = {0: rpins(pins, self.in_base), 1: self.x, 2: self.y, 6: self.isr, 7: self.osr}.get(srcsel, 0)
            data = src & mask(nb)
            if self.in_right:
                new = ((self.isr >> nb) | (data << (16 - nb))) & M16
            else:
                new = ((self.isr << nb) | data) & M16
            cnt = min(self.isc + nb, 16)
            if self.autopush and cnt >= self.push_th:
                if len(self.rxf) >= 8:
                    stall = True
                else:
                    push_rx, s["isr"], s["isc"] = new, 0, 0
            else:
                s["isr"], s["isc"] = new, cnt
        elif op == 3:
            dst = arg >> 5
            refill = self.autopull and self.osc >= self.pull_th
            if refill and not self.txf:
                stall = True
            else:
                src = self.txf[0] if refill else self.osr
                if refill:
                    pop_tx = True
                if self.out_right:
                    data, s["osr"] = src & mask(nb), (src >> nb) & M16
                else:
                    data, s["osr"] = src >> (16 - nb), (src << nb) & M16
                s["osc"] = min((0 if refill else self.osc) + nb, 16)
                if dst == 0:
                    s["po"] = wpins(self.po, self.out_base, self.out_cnt, data)
                elif dst == 1:
                    s["x"] = data
                elif dst == 2:
                    s["y"] = data
                elif dst == 4:
                    s["oe"] = wpins(self.oe, self.out_base, self.out_cnt, data)
                elif dst == 5:
                    computed = data & 0xFF
        elif op == 4:
            block = (arg >> 6) & 1
            if not arg >> 7:
                if len(self.rxf) >= 8:
                    if block:
                        stall = True
                    else:
                        s["isr"], s["isc"] = 0, 0          # dropped
                else:
                    push_rx, s["isr"], s["isc"] = self.isr, 0, 0
            else:
                if not self.txf:
                    if block:
                        stall = True
                    else:
                        s["osr"], s["osc"] = self.x, 0
                else:
                    pop_tx = True
                    s["osr"], s["osc"] = self.txf[0], 0
        elif op == 5:
            srcsel, mop, dst = arg & 7, (arg >> 3) & 3, arg >> 5
            crc_hi, crc_lo = self.crc >> 16, self.crc & M16
            src = {0: rpins(pins, self.in_base), 1: self.x, 2: self.y, 3: self.isr, 4: self.osr,
                   5: 0, 6: crc_lo if mop == 3 else crc_hi, 7: 0}[srcsel]
            data = (~src & M16) if mop == 1 else bitrev16(src) if mop == 2 else src
            if dst == 0:
                s["po"] = wpins(self.po, self.out_base, self.out_cnt, data)
            elif dst == 1:
                s["x"] = data
            elif dst == 2:
                s["y"] = data
            elif dst == 3:
                s["isr"], s["isc"] = data, 0
            elif dst == 4:
                s["osr"], s["osc"] = data, 0
            elif dst == 5:
                s["oe"] = wpins(self.oe, self.out_base, self.out_cnt, data)
            elif dst == 6:
                computed = data & 0xFF
            elif dst == 7:
                s["crc"] = (data << 16) | (data if self.crc32 else 0)
        elif op == 6:
            dst, imm = arg >> 5, arg & 31
            if dst == 0:
                s["po"] = wpins(self.po, self.set_base, self.set_cnt, imm)
            elif dst == 1:
                s["x"] = imm
            elif dst == 2:
                s["y"] = imm
            elif dst == 4:
                s["oe"] = wpins(self.oe, self.set_base, self.set_cnt, imm)
        elif op == 7:
            if (arg >> 6) & 1:
                iclr = 1 << (arg & 7)
            else:
                iset = 1 << (arg & 7)

        if not stall:
            self.x, self.y, self.isr, self.osr = s["x"], s["y"], s["isr"], s["osr"]
            self.isc, self.osc, self.po, self.oe, self.crc = s["isc"], s["osc"], s["po"], s["oe"], s["crc"]
            if pop_tx:
                self.txf.pop(0)
            if push_rx is not None:
                self.rxf.append(push_rx)
            self.dly = delay
            if computed is not None:
                self.pc = computed
                self.valid = False
            else:
                self.pc = nxt
                self.loaded = self.clock - 1
        else:
            iset = iclr = 0
        if side is not None:
            self.po = wpins(self.po, self.side_base, self.side_n, side)
        return iset, iclr

    def state(self):
        return dict(x=self.x, y=self.y, isr=self.isr, osr=self.osr, isc=self.isc, osc=self.osc,
                    po=self.po, oe=self.oe, ntx=len(self.txf), nrx=len(self.rxf), flags=self.flags)
