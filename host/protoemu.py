"""Host driver for the tt_um_rbhos971_protoemu protocol emulator.

Runs on the RP2350 of the Tiny Tapeout demo board (MicroPython) and on a PC (CPython, for
simulation). The chip is reached over its host SPI port: ui_in[0] = CS_n, ui_in[1] = SCK,
ui_in[2] = MOSI, uo_out[7] = MISO (SPI mode 0, SCK below clk / 8). See docs/isa.md.

Layers:
  * a transport moves bytes: its xfer(list_of_bytes) returns the bytes read back
  * ProtoEmu speaks the host command set (load, configure, run, FIFOs, SRAM)
  * Uart, SpiController, I2CController, UsbLs and Ethernet10 set up lanes with the matching firmware
  * FastPortPio streams FIFO words through the fast parallel port (ui_in[7:3] / uo_out[4:0]) with
    two RP2350 PIO programs, for protocols faster than the SPI port can feed (10BASE-T)
"""

NUM_LANES = 4

CFG_CLKDIV = 0
CFG_PINCTRL = 1
CFG_EXECCTRL = 2
CFG_SHIFTCTRL = 3
CFG_PINCTRL2 = 4
CFG_CRCPOLY = 5
CFG_CRCSRC = 6
CFG_LINECTRL = 7
CFG_CRCPOLYLO = 8

ST_TX_EMPTY = 1 << 0
ST_TX_FULL = 1 << 1
ST_RX_EMPTY = 1 << 2
ST_RX_FULL = 1 << 3
ST_RUNNING = 1 << 4
ST_STUFF_ERR = 1 << 5

LC_NRZI = 1
LC_DIFF = 2
LC_STUFF_USB = 1 << 2
LC_STUFF_CAN = 2 << 2

CRCSRC_OFF = 0
CRCSRC_OUT = 1
CRCSRC_IN = 2
CRC32 = 1 << 2
CRC_APPEND = 1 << 3
CRC_APPEND_INV = 1 << 4

LC_MAN = 1 << 4
LC_RCV = 1 << 15
MON_EN = 1 << 11

FP_ON = 8
FP_POP = 4

ETH_POLY = 0x04C11DB7
ETH_RESIDUE = 0xC704DD7B


def pinctrl(out_base=0, set_base=0, in_base=0, side_base=0, side_n=0):
    return out_base | set_base << 3 | in_base << 6 | side_base << 9 | side_n << 12


def pinctrl2(out_count=1, set_count=1, jmp_pin=0):
    return out_count | set_count << 4 | jmp_pin << 8


def shiftctrl(out_right=1, in_right=1, autopull=0, autopush=0, pull_th=16, push_th=16):
    return (out_right | in_right << 1 | autopull << 2 | autopush << 3
            | (pull_th & 31) << 4 | (push_th & 31) << 9)


def execctrl(image):
    return image["wrap_top"] | image["wrap_bottom"] << 8


class ProtoEmuError(Exception):
    pass


class ProtoEmu:
    def __init__(self, transport):
        self.t = transport

    def _cmd(self, op, lane):
        if not 0 <= lane < NUM_LANES:
            raise ProtoEmuError("lane must be 0..3")
        return op | lane << 2

    def xfer(self, data):
        return self.t.xfer(data)

    # lane control
    def run(self, lane=0):
        self.xfer([self._cmd(0x30, lane)])

    def halt(self, lane=0):
        self.xfer([self._cmd(0x31, lane)])

    def restart(self, lane=0, addr=0):
        if addr:
            self.xfer([self._cmd(0x33, lane), addr & 0xFF])
        else:
            self.xfer([self._cmd(0x32, lane)])

    def run_mask(self, mask):
        self.xfer([0x80, mask & 0xF])

    def halt_mask(self, mask):
        self.xfer([0x81, mask & 0xF])

    def restart_mask(self, mask):
        self.xfer([0x82, mask & 0xF])

    def fast_mode(self, lane, pop=False):
        """Point the fast port at a lane: pop=False pushes into its TX FIFO, pop=True drains its RX FIFO.
        While on, uo_out[4:0] carry the port instead of the GPIO mirror."""
        self.xfer([0x83, FP_ON | (FP_POP if pop else 0) | (lane & 3)])

    def fast_off(self):
        self.xfer([0x83, 0])

    # shared flags (irq / wait irq)
    def irq_set(self, mask):
        self.xfer([0x84, mask & 0xFF])

    def irq_clear(self, mask):
        self.xfer([0x85, mask & 0xFF])

    def flags(self):
        return self.xfer([0x60, 0, 0, 0, 0])[4]

    def status(self, lane=0):
        return self.xfer([self._cmd(0x60, lane), 0, 0, 0])[3]

    # configuration and program memory
    def cfg(self, reg, value, lane=0):
        self.xfer([self._cmd(0x20, lane), reg & 15, (value >> 8) & 0xFF, value & 0xFF])

    def sram_write(self, addr, value, lane=0):
        self.xfer([self._cmd(0x70, lane), addr & 0xFF, (value >> 8) & 0xFF, value & 0xFF])

    def sram_read(self, addr, lane=0):
        r = self.xfer([self._cmd(0x71, lane), addr & 0xFF, 0, 0, 0])
        return r[3] << 8 | r[4]

    def load(self, image, lane=0, verify=False):
        """Write a firmware image (see fw_images.py) into a halted lane's SRAM."""
        org = image["origin"]
        for i, w in enumerate(image["words"]):
            self.sram_write(org + i, w, lane)
        if verify:
            for i, w in enumerate(image["words"]):
                got = self.sram_read(org + i, lane)
                if got != w:
                    raise ProtoEmuError("SRAM verify failed at %d: %04x != %04x" % (org + i, got, w))

    # FIFOs
    def push(self, word, lane=0, timeout=10000):
        for _ in range(timeout):
            if not self.status(lane) & ST_TX_FULL:
                self.xfer([self._cmd(0x40, lane), (word >> 8) & 0xFF, word & 0xFF])
                return
        raise ProtoEmuError("lane %d TX FIFO stayed full" % lane)

    def try_pop(self, lane=0):
        """One frame: returns the next RX word, or None if the FIFO was empty."""
        r = self.xfer([self._cmd(0x50, lane), 0, 0, 0, 0])
        if r[2] & ST_RX_EMPTY:
            return None
        return r[3] << 8 | r[4]

    def pop(self, lane=0, timeout=10000):
        for _ in range(timeout):
            w = self.try_pop(lane)
            if w is not None:
                return w
        raise ProtoEmuError("lane %d RX FIFO stayed empty" % lane)

    def setup_lane(self, lane, image, clkdiv=0, pins=0, pins2=pinctrl2(), shift=shiftctrl(),
                   crcpoly=0, crcsrc=CRCSRC_OFF, line=0, start=None, run=True, crcpolylo=0):
        """Halt a lane, load firmware and configuration, restart it and (by default) run it."""
        self.halt(lane)
        self.load(image, lane)
        self.cfg(CFG_CLKDIV, clkdiv, lane)
        self.cfg(CFG_PINCTRL, pins, lane)
        self.cfg(CFG_PINCTRL2, pins2, lane)
        self.cfg(CFG_SHIFTCTRL, shift, lane)
        self.cfg(CFG_CRCPOLY, crcpoly, lane)
        self.cfg(CFG_CRCPOLYLO, crcpolylo, lane)
        self.cfg(CFG_CRCSRC, crcsrc, lane)
        self.cfg(CFG_LINECTRL, line, lane)
        self.cfg(CFG_EXECCTRL, execctrl(image), lane)
        self.restart(lane, image["origin"] if start is None else start)
        if run:
            self.run(lane)


class Uart:
    """8N1 transmitter on any GPIO."""

    def __init__(self, emu, images, lane=0, tx=0, baud=115200, clk_hz=60000000):
        self.emu, self.lane = emu, lane
        div = int(round(clk_hz / (baud * 8)))
        if not 1 <= div <= 0xFFFF:
            raise ProtoEmuError("baud rate out of range for this clock")
        self.baud = clk_hz / (div * 8)
        emu.setup_lane(lane, images["uart_tx"], clkdiv=div, pins=pinctrl(out_base=tx, set_base=tx),
                       pins2=pinctrl2(1, 1), shift=shiftctrl(out_right=1))

    def write(self, data):
        for b in data:
            self.emu.push(b, self.lane)


class SpiController:
    """Mode 0, MSB first, 8-bit. Pins: SCK = sck, MOSI = sck + 1, MISO = miso. SCK = clk / (4 * clkdiv)."""

    def __init__(self, emu, images, lane=0, sck=1, miso=3, clkdiv=4):
        self.emu, self.lane = emu, lane
        emu.setup_lane(lane, images["spi_mode0"], clkdiv=clkdiv,
                       pins=pinctrl(out_base=sck + 1, set_base=sck, in_base=miso, side_base=sck, side_n=1),
                       pins2=pinctrl2(1, 2),
                       shift=shiftctrl(out_right=0, in_right=0, autopull=1, autopush=1, pull_th=8, push_th=8))

    def transfer(self, data):
        out = []
        for b in data:
            self.emu.push(b << 8, self.lane)
            w = self.emu.try_pop(self.lane)
            if w is not None:
                out.append(w & 0xFF)
        while len(out) < len(data):
            out.append(self.emu.pop(self.lane) & 0xFF)
        return out


class I2CController:
    """Open-drain I2C controller. Pins: SDA = sda, SCL = sda + 1 (external pull-ups).
    About 10 ticks per SCL period: clkdiv = clk / (f_scl * 10)."""

    def __init__(self, emu, images, lane=0, sda=0, clkdiv=60):
        self.emu, self.lane, self.clkdiv = emu, lane, clkdiv
        self.img = images["i2c_controller"]
        self.lab = self.img["labels"]
        emu.setup_lane(lane, self.img, clkdiv=clkdiv, pins=pinctrl(out_base=sda, set_base=sda + 1, in_base=sda),
                       pins2=pinctrl2(1, 1), shift=shiftctrl(out_right=0, in_right=0))

    def start(self):
        self.emu.push(self.lab["start"] << 8, self.lane)

    def stop(self):
        self.emu.push(self.lab["stop"] << 8, self.lane)
        for _ in range(10000):
            if self.emu.status(self.lane) & ST_TX_EMPTY:
                return
        raise ProtoEmuError("I2C stop did not complete")

    def write_byte(self, b):
        """Returns True if the target ACKed."""
        self.emu.push(self.lab["write"] << 8 | (b & 0xFF), self.lane)
        return (self.emu.pop(self.lane) & 1) == 0

    def read_byte(self, last=False):
        self.emu.push(self.lab["read"] << 8 | (0x80 if last else 0), self.lane)
        return self.emu.pop(self.lane) & 0xFF

    def write_regs(self, addr, reg, data):
        self.start()
        ok = self.write_byte(addr << 1) and self.write_byte(reg)
        for b in data:
            ok = ok and self.write_byte(b)
        self.stop()
        return ok

    def read_regs(self, addr, reg, n):
        self.start()
        if not (self.write_byte(addr << 1) and self.write_byte(reg)):
            self.stop()
            raise ProtoEmuError("I2C NACK from 0x%02x" % addr)
        self.start()
        if not self.write_byte(addr << 1 | 1):
            self.stop()
            raise ProtoEmuError("I2C NACK from 0x%02x (read)" % addr)
        out = [self.read_byte(last=(k == n - 1)) for k in range(n)]
        self.stop()
        return out

    def probe(self, addr):
        self.start()
        ok = self.write_byte(addr << 1)
        self.stop()
        return ok


USB_PID_OUT, USB_PID_IN, USB_PID_SETUP = 0xE1, 0x69, 0x2D
USB_PID_DATA0, USB_PID_DATA1 = 0xC3, 0x4B
USB_PID_ACK, USB_PID_NAK, USB_PID_STALL = 0xD2, 0x5A, 0x1E
USB_CRC16_RESIDUE = 0x800D


class UsbLs:
    """Low-speed USB packet layer. D- = dm, D+ = dm + 1. clk_hz must be 60 or 48 MHz.
    tx_lane sends packets, rx_lane receives them (both can watch the same pins)."""

    def __init__(self, emu, images, tx_lane=0, rx_lane=1, dm=0, clk_hz=60000000):
        if clk_hz == 60000000:
            tx, rx = images["usb_ls_tx"], images["usb_ls_rx"]
        elif clk_hz == 48000000:
            tx, rx = images["usb_ls_tx_48mhz"], images["usb_ls_rx_48mhz"]
        else:
            raise ProtoEmuError("low-speed USB needs a 60 MHz or 48 MHz clock")
        self.emu, self.tx_lane, self.rx_lane, self.tx = emu, tx_lane, rx_lane, tx
        line_tx = LC_NRZI | LC_DIFF | LC_STUFF_USB
        self.tx_cfg = dict(clkdiv=1, pins=pinctrl(out_base=dm, set_base=dm), pins2=pinctrl2(1, 2),
                           shift=shiftctrl(out_right=1, autopull=1, pull_th=8),
                           crcpoly=0x8005, crcsrc=CRCSRC_OUT, line=line_tx)
        emu.setup_lane(tx_lane, tx, run=False, **self.tx_cfg)
        if rx_lane is not None:
            emu.setup_lane(rx_lane, rx, clkdiv=1, pins=pinctrl(in_base=dm), pins2=pinctrl2(1, 1, jmp_pin=dm + 1),
                           shift=shiftctrl(out_right=1, in_right=1, autopush=1, push_th=8),
                           crcpoly=0x8005, crcsrc=CRCSRC_IN, line=LC_NRZI | LC_STUFF_USB)

    def send(self, pid, data=None):
        """data=None: handshake (ACK/NAK/STALL); data=b'' or []: zero-length data packet."""
        if data is None:
            entry = self.tx["labels"]["hs"]
        elif len(data) == 0:
            entry = self.tx["labels"]["zlp"]
        else:
            entry = 0
        lane = self.tx_lane
        self.emu.halt(lane)
        self.emu.restart(lane, entry)
        words = [0x80, pid] + list(data or [])
        for w in words[:8]:
            self.emu.push(w, lane)
        self.emu.run(lane)
        for w in words[8:]:
            self.emu.push(w, lane)

    def receive(self, timeout=100000):
        """Returns (packet bytes from SYNC on, crc_ok). crc_ok is None for packets without a CRC16."""
        got = []
        while True:
            w = self.emu.pop(self.rx_lane, timeout)
            if w == 0xFFFF:
                crc = self.emu.pop(self.rx_lane, timeout)
                has_crc = len(got) > 2 and got[1] in (USB_PID_DATA0, USB_PID_DATA1)
                return got, (crc == USB_CRC16_RESIDUE) if has_crc else None
            got.append(w >> 8)


class SoftSpi:
    """Portable bit-banged transport through any pin objects with value(). Slow (MicroPython pin calls)
    but works on every demo board revision; fine for loading programs and low-rate protocols."""

    def __init__(self, cs, sck, mosi, miso):
        self.cs, self.sck, self.mosi, self.miso = cs, sck, mosi, miso
        self.cs.value(1)
        self.sck.value(0)

    def xfer(self, data):
        out = []
        self.cs.value(0)
        for b in data:
            r = 0
            for i in range(7, -1, -1):
                self.mosi.value((b >> i) & 1)
                r = (r << 1) | self.miso.value()
                self.sck.value(1)
                self.sck.value(0)
            out.append(r)
        self.cs.value(1)
        return out


def demoboard_transport(tt=None):
    """SoftSpi on the demo board's ui_in[0..2] / uo_out[7], through the ttboard SDK pin map."""
    from machine import Pin
    if tt is None:
        from ttboard.demoboard import DemoBoard
        tt = DemoBoard.get()
    p = tt.pins
    cs, sck, mosi = p.ui_in0, p.ui_in1, p.ui_in2
    for pin in (cs, sck, mosi):
        pin.mode = Pin.OUT
    return SoftSpi(cs, sck, mosi, p.uo_out7)


def man_line(half=0, hold=0, diff=False):
    return LC_MAN | (half & 31) << 5 | (hold & 31) << 10 | (LC_DIFF if diff else 0)


class Ethernet10:
    """10BASE-T frames. TD+ = td (TD- = td + 1), RD = rd. Needs a 60 MHz clock. The transmitter
    sends link pulses while idle and appends the FCS itself; the receiver checks it.
    fast: a FastPortPio for frames longer than about 16 bytes (the SPI port is too slow to keep up)."""

    def __init__(self, emu, images, tx_lane=0, rx_lane=1, td=0, rd=2, fast=None):
        self.emu, self.tx_lane, self.rx_lane, self.fast = emu, tx_lane, rx_lane, fast
        crc = dict(crcpoly=ETH_POLY >> 16, crcpolylo=ETH_POLY & 0xFFFF)
        emu.setup_lane(tx_lane, images["ethernet_tx"], clkdiv=1, pins=pinctrl(out_base=td, set_base=td),
                       pins2=pinctrl2(2, 2), shift=shiftctrl(out_right=1, autopull=1, pull_th=16),
                       crcsrc=CRCSRC_OUT | CRC32 | CRC_APPEND | CRC_APPEND_INV | 32 << 5,
                       line=man_line(half=3, diff=True), **crc)
        if rx_lane is not None:
            emu.setup_lane(rx_lane, images["ethernet_rx"], clkdiv=1, pins=pinctrl(in_base=rd),
                           shift=shiftctrl(in_right=1, autopush=1, push_th=8),
                           crcsrc=CRCSRC_IN | CRC32, line=man_line(hold=5), **crc)

    def send(self, frame):
        """frame: destination MAC through payload (even length); preamble, SFD and FCS are added on chip."""
        if len(frame) % 2:
            raise ProtoEmuError("frame length must be even")
        words = [frame[i] | frame[i + 1] << 8 for i in range(0, len(frame), 2)]
        lane = self.tx_lane
        self.emu.halt(lane)
        if self.fast:
            self.emu.fast_mode(lane)
            self.fast.push_words(words[:8])
            self.emu.run(lane)
            self.fast.push_words(words[8:])
        else:
            for w in words[:8]:
                self.emu.push(w, lane)
            self.emu.run(lane)
            for w in words[8:]:
                self.emu.push(w, lane)

    def receive(self, timeout=100000):
        """Returns (frame bytes including the FCS, fcs_ok)."""
        if self.fast:
            self.emu.fast_mode(self.rx_lane, pop=True)
            pop = self.fast.pop_word
        else:
            def pop():
                return self.emu.pop(self.rx_lane, timeout)
        got = []
        while True:
            w = pop()
            if w == 0xFFFF:
                residue = pop() << 16 | pop()
                return got, residue == ETH_RESIDUE
            got.append(w >> 8)


class FastPortPio:
    """RP2350 side of the fast port (MicroPython, rp2 module). Not yet run on hardware.
    data_gpio: GPIO wired to ui_in[3] (ui_in[3..6] = nibble, consecutive), strobe_gpio: ui_in[7],
    flag_gpio: uo_out[0] (uo_out[0..4] consecutive; [3:0] nibble out, [4] full/empty flag).
    freq must not exceed the chip clock: each step is 4 or 8 PIO cycles, which keeps the
    nibble stable around every strobe toggle and the strobe level well over the chip's
    2-flop synchronizer. At 50 MHz one 16-bit word takes about 0.7 us (10BASE-T needs one per 1.6 us)."""

    def __init__(self, data_gpio, strobe_gpio, flag_gpio, freq=50_000_000, sm_push=4, sm_pop=5):
        import rp2
        from machine import Pin
        P = rp2.PIO

        @rp2.asm_pio(out_init=(P.OUT_LOW,) * 4, sideset_init=P.OUT_LOW, out_shiftdir=P.SHIFT_LEFT,
                     autopull=True, pull_thresh=16)
        def push_prog():
            wait(0, pin, 0).side(0)        # noqa: F821  flag = TX FIFO full
            out(pins, 4).side(0)[3]        # noqa: F821
            nop().side(1)[3]               # noqa: F821
            out(pins, 4).side(1)[3]        # noqa: F821
            nop().side(0)[3]               # noqa: F821
            out(pins, 4).side(0)[3]        # noqa: F821
            nop().side(1)[3]               # noqa: F821
            out(pins, 4).side(1)[3]        # noqa: F821
            nop().side(0)[7]               # noqa: F821

        @rp2.asm_pio(sideset_init=P.OUT_LOW, in_shiftdir=P.SHIFT_LEFT, autopush=True, push_thresh=16)
        def pop_prog():
            wait(0, pin, 4).side(0)        # noqa: F821  flag = RX FIFO empty
            in_(pins, 4).side(0)           # noqa: F821
            nop().side(1)[7]               # noqa: F821
            in_(pins, 4).side(1)           # noqa: F821
            nop().side(0)[7]               # noqa: F821
            in_(pins, 4).side(0)           # noqa: F821
            nop().side(1)[7]               # noqa: F821
            in_(pins, 4).side(1)           # noqa: F821
            nop().side(0)[7]               # noqa: F821

        data, strobe = Pin(data_gpio), Pin(strobe_gpio)
        self.sm_push = rp2.StateMachine(sm_push, push_prog, freq=freq, out_base=data, sideset_base=strobe,
                                        in_base=Pin(flag_gpio + 4))
        self.sm_pop = rp2.StateMachine(sm_pop, pop_prog, freq=freq, sideset_base=strobe, in_base=Pin(flag_gpio))
        self.sm_push.active(1)

    def push_words(self, words):
        self.sm_pop.active(0)
        self.sm_push.active(1)
        for w in words:
            self.sm_push.put(w << 16)

    def pop_word(self):
        if not self.sm_pop.active():
            while self.sm_push.tx_fifo():
                pass
            self.sm_push.active(0)
            self.sm_pop.active(1)
        return self.sm_pop.get() & 0xFFFF


def usb_crc_start(header_bytes, target=0xFFFF, poly=0x8005):
    """Full-speed USB TX (usb_fs_tx.pe): the CRC value to load so it reads `target` after SYNC and PID."""
    bits = [(b >> i) & 1 for b in header_bytes for i in range(8)]
    c = target
    for b in reversed(bits):
        fb = c & 1
        x = c ^ (poly if fb else 0)
        c = (x >> 1) | ((fb ^ b) << 15)
    return c


def can_frame_words(ident, data, rtr=0):
    """can_tx.pe: the words to push for one CAN 2.0A frame (discard count, then 15 bits per word)."""
    bits = [0] + [(ident >> i) & 1 for i in range(10, -1, -1)] + [rtr, 0, 0]
    bits += [(len(data) >> i) & 1 for i in range(3, -1, -1)]
    for b in data:
        bits += [(b >> i) & 1 for i in range(7, -1, -1)]
    d = (15 - len(bits) % 15) % 15
    bits = [0] * d + bits
    return [d] + [int("".join(map(str, bits[i:i + 15])), 2) << 1 for i in range(0, len(bits), 15)]
