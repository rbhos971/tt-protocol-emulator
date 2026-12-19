# SPDX-FileCopyrightText: © 2024 Tiny Tapeout
# SPDX-License-Identifier: Apache-2.0

import os
import random
import sys

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, Lock, RisingEdge

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "tools"))
from peasm import assemble  # noqa: E402

FW = os.path.join(HERE, "..", "firmware")
HALF = 8

CFG_CLKDIV, CFG_PINCTRL, CFG_EXECCTRL, CFG_SHIFTCTRL, CFG_PINCTRL2 = range(5)
ST_TXE, ST_TXF, ST_RXE, ST_RXF, ST_RUN = (1 << i for i in range(5))


def fw(name):
    with open(os.path.join(FW, name)) as f:
        return assemble(f.read())


def pinctrl(out_base=0, set_base=0, in_base=0, side_base=0, side_n=0):
    return out_base | set_base << 3 | in_base << 6 | side_base << 9 | side_n << 12


def shiftctrl(out_right=1, in_right=1, autopull=0, autopush=0, pull_th=16, push_th=16):
    return out_right | in_right << 1 | autopull << 2 | autopush << 3 | (pull_th & 31) << 4 | (push_th & 31) << 9


def set_in(dut, mask, value):
    cur = getattr(dut, "_uio_shadow", 0)
    cur = (cur & ~mask) | (value & mask)
    dut._uio_shadow = cur
    dut.uio_in.value = cur


class Host:
    def __init__(self, dut, half=HALF):
        self.dut = dut
        self.half = half
        if not hasattr(dut, "_host_lock"):
            dut._host_lock = Lock()
        self.lock = dut._host_lock

    def _set(self, cs, sck, mosi):
        self.dut.ui_in.value = cs | sck << 1 | mosi << 2 | getattr(self.dut, "_fp", 0) << 3

    def _miso(self):
        return (int(self.dut.uo_out.value) >> 7) & 1

    async def xfer(self, data):
        async with self.lock:
            return await self._xfer(data)

    async def _xfer(self, data):
        clk = self.dut.clk
        HALF = self.half
        out = []
        self._set(0, 0, 0)
        await ClockCycles(clk, HALF)
        for b in data:
            r = 0
            for i in range(7, -1, -1):
                m = (b >> i) & 1
                self._set(0, 0, m)
                await ClockCycles(clk, HALF)
                r = (r << 1) | self._miso()
                self._set(0, 1, m)
                await ClockCycles(clk, HALF)
            out.append(r)
        self._set(0, 0, 0)
        await ClockCycles(clk, HALF)
        self._set(1, 0, 0)
        await ClockCycles(clk, HALF)
        return out

    async def load(self, prog, lane=0):
        for i, w in enumerate(prog.words):
            await self.xfer([0x10 | lane << 2, prog.origin + i, w >> 8, w & 0xFF])

    async def cfg(self, reg, val, lane=0):
        await self.xfer([0x20 | lane << 2, reg, val >> 8, val & 0xFF])

    async def run(self, lane=0):
        await self.xfer([0x30 | lane << 2])

    async def halt(self, lane=0):
        await self.xfer([0x31 | lane << 2])

    async def restart(self, lane=0):
        await self.xfer([0x32 | lane << 2])

    async def restart_at(self, addr, lane=0):
        await self.xfer([0x33 | lane << 2, addr])

    async def run_mask(self, mask):
        await self.xfer([0x80, mask])

    async def halt_mask(self, mask):
        await self.xfer([0x81, mask])

    async def restart_mask(self, mask):
        await self.xfer([0x82, mask])

    async def status(self, lane=0):
        return (await self.xfer([0x60 | lane << 2, 0, 0, 0]))[3]

    async def push(self, v, lane=0):
        while (await self.status(lane)) & ST_TXF:
            pass
        await self.xfer([0x40 | lane << 2, (v >> 8) & 0xFF, v & 0xFF])

    async def pop(self, timeout=200, lane=0):
        for _ in range(timeout):
            r = await self.xfer([0x50 | lane << 2, 0, 0, 0, 0])
            if not r[2] & ST_RXE:
                return r[3] << 8 | r[4]
        raise AssertionError(f"lane {lane} RX FIFO stayed empty")

    async def sram_write(self, a, v, lane=0):
        await self.xfer([0x70 | lane << 2, a, v >> 8, v & 0xFF])

    async def sram_read(self, a, lane=0):
        r = await self.xfer([0x71 | lane << 2, a, 0, 0, 0])
        return r[3] << 8 | r[4]


async def reset(dut):
    cocotb.start_soon(Clock(dut.clk, 16, unit="ns").start())
    dut.ena.value = 1
    dut.ui_in.value = 1
    dut._uio_shadow = 0
    dut.uio_in.value = 0
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 10)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 10)
    return Host(dut)


def pin(dut, i):
    return (int(dut.uio_out.value) >> i) & 1


@cocotb.test()
async def test_status_after_reset(dut):
    host = await reset(dut)
    st = await host.status()
    assert st == ST_TXE | ST_RXE, f"status {st:#04x}"
    assert int(dut.uio_oe.value) == 0


@cocotb.test()
async def test_sram_host_access(dut):
    host = await reset(dut)
    random.seed(3)
    vals = {a: random.randrange(1 << 16) for a in random.sample(range(256), 8)}
    for a, v in vals.items():
        await host.sram_write(a, v)
    for a, v in vals.items():
        got = await host.sram_read(a)
        assert got == v, f"sram[{a}] = {got:#06x}, want {v:#06x}"


@cocotb.test()
async def test_fifo_loopback(dut):
    host = await reset(dut)
    prog = assemble("""
    .wrap_target
        pull block
        mov isr, ~osr
        push block
    .wrap
    """)
    await host.load(prog)
    await host.cfg(CFG_EXECCTRL, prog.execctrl())
    await host.restart()
    await host.run()
    for v in (0x0000, 0x1234, 0xFFFF, 0xA5C3):
        await host.push(v)
        got = await host.pop()
        assert got == (~v & 0xFFFF), f"sent {v:#06x}, got {got:#06x}"


async def uart_recv(dut, bit_clks, pin_idx=0):
    while pin(dut, pin_idx) == 1:
        await ClockCycles(dut.clk, 1)
    await ClockCycles(dut.clk, bit_clks // 2)
    assert pin(dut, pin_idx) == 0, "bad start bit"
    byte = 0
    for i in range(8):
        await ClockCycles(dut.clk, bit_clks)
        byte |= pin(dut, pin_idx) << i
    await ClockCycles(dut.clk, bit_clks)
    assert pin(dut, pin_idx) == 1, "bad stop bit"
    return byte


@cocotb.test()
async def test_uart_tx_firmware(dut):
    host = await reset(dut)
    prog = fw("uart_tx.pe")
    clkdiv = 65
    await host.load(prog)
    await host.cfg(CFG_CLKDIV, clkdiv)
    await host.cfg(CFG_PINCTRL, pinctrl(out_base=0, set_base=0))
    await host.cfg(CFG_PINCTRL2, 1 | 1 << 4)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=1))
    await host.cfg(CFG_EXECCTRL, prog.execctrl())
    await host.restart()
    await host.run()
    await ClockCycles(dut.clk, 4 * clkdiv)
    assert pin(dut, 0) == 1 and (int(dut.uio_oe.value) & 1) == 1, "TX should idle high as an output"
    assert int(dut.uo_out.value) & 1 == 1, "uo_out[0] should mirror the pin"

    random.seed(4)
    msg = [0x55, 0x00, 0xFF] + [random.randrange(256) for _ in range(5)]
    got = []

    async def rx_all():
        for _ in msg:
            got.append(await uart_recv(dut, clkdiv * 8))

    rx = cocotb.start_soon(rx_all())
    for b in msg:
        await host.push(b)
    await rx
    assert got == msg, f"sent {msg}, got {got}"


async def spi_target_model(dut, resp, received, sck=1, mosi=2, miso=3):
    bits = []
    for b in resp:
        bits += [(b >> i) & 1 for i in range(7, -1, -1)]
    bits.append(0)
    k = 0
    cur = 0
    prev = 0
    rx = 0
    nrx = 0
    set_in(dut, 1 << miso, bits[0] << miso)
    while True:
        await RisingEdge(dut.clk)
        s = pin(dut, sck)
        if s and not prev:
            rx = (rx << 1) | pin(dut, mosi)
            nrx += 1
            if nrx == 8:
                received.append(rx & 0xFF)
                nrx = 0
        if prev and not s:
            k = min(k + 1, len(bits) - 1)
            cur = bits[k]
            set_in(dut, 1 << miso, cur << miso)
        prev = s


@cocotb.test()
async def test_spi_mode0_firmware(dut):
    host = await reset(dut)
    prog = fw("spi_mode0.pe")
    await host.load(prog)
    await host.cfg(CFG_CLKDIV, 4)
    await host.cfg(CFG_PINCTRL, pinctrl(out_base=2, set_base=1, in_base=3, side_base=1, side_n=1))
    await host.cfg(CFG_PINCTRL2, 1 | 2 << 4)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=0, in_right=0, autopull=1, autopush=1, pull_th=8, push_th=8))
    await host.cfg(CFG_EXECCTRL, prog.execctrl())

    random.seed(5)
    tx = [0xA5, 0x00, 0xFF] + [random.randrange(256) for _ in range(5)]
    resp = [0x3C, 0xFF, 0x00] + [random.randrange(256) for _ in range(5)]
    seen = []
    cocotb.start_soon(spi_target_model(dut, resp, seen))

    await host.restart()
    await host.run()
    got = []
    for b in tx:
        await host.push(b << 8)
        if len(got) < len(tx) and not (await host.status()) & ST_RXE:
            got.append(await host.pop() & 0xFF)
    while len(got) < len(tx):
        got.append(await host.pop() & 0xFF)
    assert seen == tx, f"target saw {seen}, want {tx}"
    assert got == resp, f"controller read {got}, want {resp}"
    assert pin(dut, 1) == 0, "SCK should idle low"


@cocotb.test()
async def test_halt_freezes_pins(dut):
    host = await reset(dut)
    prog = assemble("""
        set pindirs, 1
    loop:
        set pins, 1
        set pins, 0
        jmp loop
    """)
    await host.load(prog)
    await host.cfg(CFG_PINCTRL2, 1 | 1 << 4)
    await host.cfg(CFG_CLKDIV, 50)
    await host.restart()
    await host.run()
    await ClockCycles(dut.clk, 2000)
    await host.halt()
    a = int(dut.uio_out.value)
    await ClockCycles(dut.clk, 1000)
    assert int(dut.uio_out.value) == a, "pins changed while halted"
    assert not (await host.status()) & ST_RUN


async def measure_pulses(dut, pin_idx, n):
    widths = []
    cur = pin(dut, pin_idx)
    while pin(dut, pin_idx) == cur:
        await ClockCycles(dut.clk, 1)
    for _ in range(n):
        level = pin(dut, pin_idx)
        w = 0
        while pin(dut, pin_idx) == level:
            await ClockCycles(dut.clk, 1)
            w += 1
        widths.append((level, w))
    return widths


@cocotb.test()
async def test_jmp_side_and_delay(dut):
    host = await reset(dut)
    prog = assemble("""
    .side_set 1
        set pindirs, 1 side 0
    .wrap_target
    loop:
        nop side 1 [3]
        jmp loop side 0 [1]
    .wrap
    """)
    await host.load(prog)
    await host.cfg(CFG_CLKDIV, 10)
    await host.cfg(CFG_PINCTRL, pinctrl(side_base=0, set_base=0, side_n=1))
    await host.cfg(CFG_PINCTRL2, 1 | 1 << 4)
    await host.cfg(CFG_EXECCTRL, prog.execctrl())
    await host.restart()
    await host.run()
    widths = await measure_pulses(dut, 0, 6)
    for level, w in widths:
        want = 40 if level else 20
        assert w == want, f"level {level} lasted {w} cycles, want {want}: {widths}"


@cocotb.test()
async def test_long_program_from_sram(dut):
    host = await reset(dut)
    src = ".wrap_target\n    pull block\n" + "    nop\n" * 150 + "    mov isr, ::osr\n    push block\n.wrap\n"
    prog = assemble(src)
    assert len(prog.words) == 153
    await host.load(prog)
    await host.cfg(CFG_EXECCTRL, prog.execctrl())
    await host.restart()
    await host.run()
    for v in (0x0001, 0x8000, 0x1234):
        await host.push(v)
        got = await host.pop()
        want = int(f"{v:016b}"[::-1], 2)
        assert got == want, f"sent {v:#06x}, got {got:#06x}, want {want:#06x}"


@cocotb.test()
async def test_jump_to_high_address(dut):
    host = await reset(dut)
    entry = assemble("    jmp 200\n")
    far = assemble("""
    .origin 200
    .wrap_target
    top:
        pull block
        mov x, !osr
        mov isr, x
        push block
        jmp top
    .wrap
    """)
    await host.load(entry)
    await host.load(far)
    await host.cfg(CFG_EXECCTRL, far.execctrl())
    await host.restart()
    await host.run()
    for v in (0x0F0F, 0x0000):
        await host.push(v)
        got = await host.pop()
        assert got == (~v & 0xFFFF), f"sent {v:#06x}, got {got:#06x}"


@cocotb.test()
async def test_switch_resident_programs(dut):
    host = await reset(dut)
    uart = fw("uart_tx.pe")
    echo = assemble("""
    .origin 100
    .wrap_target
        pull block
        mov isr, ~osr
        push block
    .wrap
    """)
    await host.load(uart)
    await host.load(echo)

    async def start_uart():
        await host.halt()
        await host.cfg(CFG_CLKDIV, 65)
        await host.cfg(CFG_PINCTRL, pinctrl())
        await host.cfg(CFG_PINCTRL2, 1 | 1 << 4)
        await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=1))
        await host.cfg(CFG_EXECCTRL, uart.execctrl())
        await host.restart_at(uart.origin)
        await host.run()
        await ClockCycles(dut.clk, 4 * 65)

    async def uart_roundtrip(b):
        rx = cocotb.start_soon(uart_recv(dut, 65 * 8))
        await host.push(b)
        assert await rx == b

    await start_uart()
    await uart_roundtrip(0x4B)

    await host.halt()
    await host.cfg(CFG_CLKDIV, 0)
    await host.cfg(CFG_EXECCTRL, echo.execctrl())
    await host.restart_at(echo.origin)
    await host.run()
    await host.push(0x00FF)
    assert await host.pop() == 0xFF00

    await start_uart()
    await uart_roundtrip(0xD2)


class I2CTarget:
    """I2C target on an open-drain bus: SDA = GPIO0, SCL = GPIO1. 256-byte memory with a register pointer."""

    def __init__(self, dut, addr=0x50, stretch_after_byte=None, stretch_clks=0, sda_pin=0):
        self.dut = dut
        self.sda_pin = sda_pin
        self.addr = addr
        self.mem = [0] * 256
        self.ptr = 0
        self.mode = "idle"
        self.i = 0
        self.byte = 0
        self.rw = 0
        self.first = True
        self.ack = False
        self.ctrl_ack = False
        self.tx = 0
        self.sda_low = False
        self.scl_hold = 0
        self.rx_bytes = 0
        self.stretch_after_byte = stretch_after_byte
        self.stretch_clks = stretch_clks
        self.starts = 0
        self.stops = 0

    def _chip_low(self, i):
        oe = int(self.dut.uio_oe.value)
        out = int(self.dut.uio_out.value)
        return ((oe >> i) & 1) and not ((out >> i) & 1)

    def _load_tx(self):
        self.tx = self.mem[self.ptr]
        self.ptr = (self.ptr + 1) & 0xFF
        self.sda_low = not ((self.tx >> 7) & 1)

    async def run(self):
        dut = self.dut
        psda, pscl = 1, 1
        while True:
            await RisingEdge(dut.clk)
            if self.scl_hold:
                self.scl_hold -= 1
            p = self.sda_pin
            sda = 0 if (self._chip_low(p) or self.sda_low) else 1
            scl = 0 if (self._chip_low(p + 1) or self.scl_hold) else 1
            set_in(dut, 3 << p, (sda | scl << 1) << p)
            if scl and pscl and psda and not sda:
                self.starts += 1
                self.mode, self.i, self.byte, self.first = "addr", -1, 0, True
                self.sda_low = False
            elif scl and pscl and sda and not psda:
                self.stops += 1
                self.mode = "idle"
                self.sda_low = False
            elif scl and not pscl:
                if self.mode in ("addr", "write") and 0 <= self.i < 8:
                    self.byte = (self.byte << 1) | sda
                elif self.mode == "read" and self.i == 8:
                    self.ctrl_ack = (sda == 0)
            elif pscl and not scl and self.mode != "idle":
                self.i += 1
                if self.mode in ("addr", "write"):
                    if self.i == 8:
                        b = self.byte & 0xFF
                        if self.mode == "addr":
                            self.ack = (b >> 1) == self.addr
                            self.rw = b & 1
                        else:
                            self.ack = True
                            if self.first:
                                self.ptr = b
                                self.first = False
                            else:
                                self.mem[self.ptr] = b
                                self.ptr = (self.ptr + 1) & 0xFF
                            self.rx_bytes += 1
                        self.sda_low = self.ack
                    elif self.i == 9:
                        self.i, self.byte = 0, 0
                        self.sda_low = False
                        if not self.ack:
                            self.mode = "idle"
                        elif self.mode == "addr" and self.rw:
                            self.mode = "read"
                            self._load_tx()
                        else:
                            if self.mode == "write" and self.stretch_after_byte == self.rx_bytes:
                                self.scl_hold = self.stretch_clks
                            self.mode = "write"
                elif self.mode == "read":
                    if self.i < 8:
                        self.sda_low = not ((self.tx >> (7 - self.i)) & 1)
                    elif self.i == 8:
                        self.sda_low = False
                    else:
                        if self.ctrl_ack:
                            self.i = 0
                            self._load_tx()
                        else:
                            self.mode = "idle"
                            self.sda_low = False
            psda, pscl = sda, scl


class I2CController:
    def __init__(self, host, prog, clkdiv, lane=0):
        self.host = host
        self.lab = prog.labels
        self.clkdiv = clkdiv
        self.lane = lane

    async def start(self):
        await self.host.push(self.lab["start"] << 8, lane=self.lane)

    async def stop(self):
        await self.host.push(self.lab["stop"] << 8, lane=self.lane)
        while not (await self.host.status(self.lane)) & ST_TXE:
            pass
        await ClockCycles(self.host.dut.clk, 20 * self.clkdiv)

    async def write(self, b):
        await self.host.push(self.lab["write"] << 8 | b, lane=self.lane)
        return (await self.host.pop(lane=self.lane)) & 1

    async def read(self, nack=False):
        await self.host.push(self.lab["read"] << 8 | (0x80 if nack else 0), lane=self.lane)
        return (await self.host.pop(lane=self.lane)) & 0xFF

    async def write_regs(self, addr, reg, data):
        await self.start()
        acks = [await self.write(addr << 1), await self.write(reg)]
        for b in data:
            acks.append(await self.write(b))
        await self.stop()
        return acks

    async def read_regs(self, addr, reg, n):
        await self.start()
        acks = [await self.write(addr << 1), await self.write(reg)]
        await self.start()
        acks.append(await self.write(addr << 1 | 1))
        out = [await self.read(nack=(k == n - 1)) for k in range(n)]
        await self.stop()
        return acks, out


async def setup_i2c(dut, clkdiv=15, **target_kw):
    host = await reset(dut)
    target = I2CTarget(dut, **target_kw)
    cocotb.start_soon(target.run())
    prog = fw("i2c_controller.pe")
    await host.load(prog)
    await host.cfg(CFG_CLKDIV, clkdiv)
    await host.cfg(CFG_PINCTRL, pinctrl(out_base=0, set_base=1, in_base=0))
    await host.cfg(CFG_PINCTRL2, 1 | 1 << 4)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=0, in_right=0))
    await host.cfg(CFG_EXECCTRL, prog.execctrl())
    await host.restart()
    await host.run()
    return host, target, I2CController(host, prog, clkdiv)


@cocotb.test()
async def test_i2c_write_then_read(dut):
    host, target, i2c = await setup_i2c(dut)
    data = [0xDE, 0xAD, 0x00, 0xFF, 0x5A]
    acks = await i2c.write_regs(0x50, 0x10, data)
    assert target.stops == 1
    assert acks == [0] * (2 + len(data)), f"acks {acks}"
    assert target.mem[0x10:0x15] == data, f"target memory {target.mem[0x10:0x15]}"
    acks, got = await i2c.read_regs(0x50, 0x10, len(data))
    assert acks == [0, 0, 0], f"acks {acks}"
    assert got == data, f"read {got}, want {data}"
    assert target.starts == 3 and target.stops == 2, f"starts {target.starts} stops {target.stops}"


@cocotb.test()
async def test_i2c_nack_wrong_address(dut):
    host, target, i2c = await setup_i2c(dut)
    await i2c.start()
    ack = await i2c.write(0x51 << 1)
    await i2c.stop()
    assert ack == 1, "a missing target must NACK"
    assert target.rx_bytes == 0


@cocotb.test()
async def test_i2c_clock_stretching(dut):
    host, target, i2c = await setup_i2c(dut, stretch_after_byte=2, stretch_clks=3000)
    data = [0x11, 0x22, 0x33]
    acks = await i2c.write_regs(0x50, 0x40, data)
    assert acks == [0] * 5
    assert target.mem[0x40:0x43] == data, f"target memory {target.mem[0x40:0x43]}"


@cocotb.test()
async def test_i2c_100khz_timing(dut):
    host, target, i2c = await setup_i2c(dut, clkdiv=60)
    await i2c.start()
    rx = cocotb.start_soon(i2c.write(0x50 << 1))
    lows = []
    highs = []
    while len(highs) < 6:
        w = 0
        while not (int(dut.uio_in.value) >> 1) & 1:
            await ClockCycles(dut.clk, 1)
            w += 1
        lows.append(w)
        w = 0
        while (int(dut.uio_in.value) >> 1) & 1:
            await ClockCycles(dut.clk, 1)
            w += 1
        highs.append(w)
    assert await rx == 0
    periods = [lo + hi for lo, hi in zip(lows[2:], highs[2:])]
    for p in periods:
        assert 540 <= p <= 660, f"SCL period {p} cycles, want about 600 (100 kHz at 60 MHz): {periods}"
    for hi in highs[2:]:
        assert hi * 16.67 >= 4000, f"SCL high {hi} cycles is under the 4.0 us minimum"
    for lo in lows[2:]:
        assert lo * 16.67 >= 4700, f"SCL low {lo} cycles is under the 4.7 us minimum"


CFG_CRCPOLY, CFG_CRCSRC, CFG_CRCPOLYLO = 5, 6, 8


def crc_reference(data, width, poly, init, refin, refout, xorout):
    """Plain bit-serial CRC, written independently of the hardware's left-aligned form."""
    reg = init
    top = 1 << (width - 1)
    mask = (1 << width) - 1
    for byte in data:
        bits = [(byte >> i) & 1 for i in range(8)] if refin else [(byte >> (7 - i)) & 1 for i in range(8)]
        for b in bits:
            fb = ((reg & top) != 0) ^ b
            reg = ((reg << 1) & mask) ^ (poly if fb else 0)
    if refout:
        reg = int(f"{reg:0{width}b}"[::-1], 2)
    return reg ^ xorout


async def hw_crc(dut, data, width, poly, init, refin):
    host = await reset(dut)
    prog = fw("crc_bytes.pe")
    await host.load(prog)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=1, in_right=1 if refin else 0))
    await host.cfg(CFG_CRCPOLY, (poly << (16 - width)) & 0xFFFF)
    await host.cfg(CFG_CRCSRC, 2)
    await host.cfg(CFG_EXECCTRL, prog.execctrl())
    await host.restart()
    await host.run()
    await host.push((init << (16 - width)) & 0xFFFF)
    for b in data:
        await host.push(b)
    await host.push(0x100)
    return (await host.pop()) >> (16 - width)


def reflect(v, width):
    return int(f"{v:0{width}b}"[::-1], 2)


CHECK = b"123456789"


@cocotb.test()
async def test_crc16_ccitt(dut):
    raw = await hw_crc(dut, CHECK, 16, 0x1021, 0xFFFF, refin=False)
    assert crc_reference(CHECK, 16, 0x1021, 0xFFFF, False, False, 0) == 0x29B1
    assert raw == 0x29B1, f"CRC-16/CCITT-FALSE = {raw:#06x}, want 0x29b1"


@cocotb.test()
async def test_crc15_can(dut):
    raw = await hw_crc(dut, CHECK, 15, 0x4599, 0, refin=False)
    assert crc_reference(CHECK, 15, 0x4599, 0, False, False, 0) == 0x059E
    assert raw == 0x059E, f"CRC-15/CAN = {raw:#06x}, want 0x059e"


@cocotb.test()
async def test_crc5_usb(dut):
    raw = await hw_crc(dut, CHECK, 5, 0x05, 0x1F, refin=True)
    assert crc_reference(CHECK, 5, 0x05, 0x1F, True, True, 0x1F) == 0x19
    got = reflect(raw, 5) ^ 0x1F
    assert got == 0x19, f"CRC-5/USB = {got:#04x}, want 0x19"


@cocotb.test()
async def test_crc16_usb_random(dut):
    random.seed(7)
    data = bytes(random.randrange(256) for _ in range(10))
    raw = await hw_crc(dut, data, 16, 0x8005, 0xFFFF, refin=True)
    want = crc_reference(data, 16, 0x8005, 0xFFFF, True, True, 0xFFFF)
    assert crc_reference(CHECK, 16, 0x8005, 0xFFFF, True, True, 0xFFFF) == 0xB4C8
    got = reflect(raw, 16) ^ 0xFFFF
    assert got == want, f"CRC-16/USB = {got:#06x}, want {want:#06x}"


@cocotb.test()
async def test_crc_on_out_path_multibit(dut):
    """Multi-bit shifts (up to 8 bits each, the CRC unit's limit per instruction) feed the CRC in wire order."""
    host = await reset(dut)
    prog = assemble("""
        pull block
        mov crc, osr
    .wrap_target
        pull block
        out null, 5
        out null, 3
        out null, 8
        mov isr, crc
        push block
    .wrap
    """)
    await host.load(prog)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=0))
    await host.cfg(CFG_CRCPOLY, 0x1021)
    await host.cfg(CFG_CRCSRC, 1)
    await host.cfg(CFG_EXECCTRL, prog.execctrl())
    await host.restart()
    await host.run()
    await host.push(0xFFFF)
    crc = 0xFFFF
    for w in (0x1234, 0xBEEF, 0x0001):
        await host.push(w)
        crc = crc_reference(bytes([w >> 8, w & 0xFF]), 16, 0x1021, crc, False, False, 0)
        got = await host.pop()
        assert got == crc, f"after {w:#06x}: crc {got:#06x}, want {crc:#06x}"


CFG_LINECTRL = 7
LC_NRZI, LC_DIFF, LC_STUFF_USB, LC_STUFF_CAN = 1, 2, 1 << 2, 2 << 2
ST_STUFF_ERR = 1 << 5


def byte_bits(data, lsb_first):
    out = []
    for b in data:
        out += [(b >> i) & 1 for i in (range(8) if lsb_first else range(7, -1, -1))]
    return out


def line_encode(bits, stuff=None, nrzi=False, level=1):
    """Reference line coder: bit stuffing (USB: 0 after six 1s, CAN: complement after five equal), then NRZI."""
    out = []
    run, last = 0, 0
    st = {"level": level}

    def due():
        return (stuff == "usb" and run == 6) or (stuff == "can" and run == 5)

    def emit(raw):
        nonlocal run, last
        if stuff == "usb":
            run = run + 1 if raw else 0
        else:
            run = 1 if (run == 0 or raw != last) else run + 1
        last = raw
        line = (st["level"] if raw else 1 - st["level"]) if nrzi else raw
        st["level"] = line
        out.append(line)

    for b in bits:
        if due():
            emit(0 if stuff == "usb" else 1 - last)
        emit(b)
    if due():
        emit(0 if stuff == "usb" else 1 - last)
    return out


async def capture_line(dut, nbits, bit_clks, idle=1, pin_idx=0):
    while pin(dut, pin_idx) != idle:
        await ClockCycles(dut.clk, 1)
    while pin(dut, pin_idx) == idle:
        await ClockCycles(dut.clk, 1)
    await ClockCycles(dut.clk, bit_clks // 2)
    out = []
    for _ in range(nbits):
        out.append((pin(dut, pin_idx), pin(dut, pin_idx + 1)))
        await ClockCycles(dut.clk, bit_clks)
    return out


async def start_line_tx(dut, linectrl, out_right, clkdiv=30):
    host = await reset(dut)
    prog = assemble("""
        set pindirs, 3
        set pins, 1
        set coder, 1
    .wrap_target
        out pins, 1 [7]
    .wrap
    """)
    await host.load(prog)
    await host.cfg(CFG_CLKDIV, clkdiv)
    await host.cfg(CFG_PINCTRL, pinctrl(out_base=0, set_base=0))
    await host.cfg(CFG_PINCTRL2, 1 | 2 << 4)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=out_right, autopull=1, pull_th=8))
    await host.cfg(CFG_LINECTRL, linectrl)
    await host.cfg(CFG_EXECCTRL, prog.execctrl())
    await host.restart()
    return host


async def send_line_tx(dut, host, words, nbits, bit_clks):
    for w in words[:4]:
        await host.push(w)
    cap = cocotb.start_soon(capture_line(dut, nbits, bit_clks))
    await host.run()
    for w in words[4:]:
        await host.push(w)
    return await cap


@cocotb.test()
async def test_usb_nrzi_stuff_diff_tx(dut):
    clkdiv = 30
    host = await start_line_tx(dut, LC_NRZI | LC_DIFF | LC_STUFF_USB, out_right=1, clkdiv=clkdiv)
    data = [0x80, 0xFF, 0xFF, 0x0F, 0x3F]
    want = line_encode(byte_bits(data, True), stuff="usb", nrzi=True)
    assert len(want) > 8 * len(data), "test data should need stuffing"
    got = await send_line_tx(dut, host, data, len(want), 8 * clkdiv)
    g = [p for p, _ in got]
    assert g == want, f"D+ line first diff at {next(i for i in range(len(want)) if g[i] != want[i])}\n got  {''.join(map(str, g))}\n want {''.join(map(str, want))}"
    assert all(m == 1 - p for p, m in got), "D- must be the complement of D+"


@cocotb.test()
async def test_can_stuff_tx(dut):
    clkdiv = 30
    host = await start_line_tx(dut, LC_STUFF_CAN, out_right=0, clkdiv=clkdiv)
    data = [0x00, 0x00, 0xFF, 0x83, 0xE0]
    want = line_encode(byte_bits(data, False), stuff="can")
    assert len(want) > 8 * len(data)
    got = await send_line_tx(dut, host, [b << 8 for b in data], len(want), 8 * clkdiv)
    g = [p for p, _ in got]
    assert g == want, f"line first diff at {next(i for i in range(len(want)) if g[i] != want[i])}\n got  {''.join(map(str, g))}\n want {''.join(map(str, want))}"


async def start_line_rx(dut, linectrl, in_right, clkdiv=30):
    host = await reset(dut)
    set_in(dut, 1, 1)
    prog = assemble("""
        set coder, 1
        wait 0 pin 0
        nop [3]
    .wrap_target
        in pins, 1 [7]
    .wrap
    """)
    await host.load(prog)
    await host.cfg(CFG_CLKDIV, clkdiv)
    await host.cfg(CFG_PINCTRL, pinctrl(in_base=0))
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(in_right=in_right, autopush=1, push_th=8))
    await host.cfg(CFG_LINECTRL, linectrl)
    await host.cfg(CFG_EXECCTRL, prog.execctrl())
    await host.restart()
    await host.run()
    await ClockCycles(dut.clk, 20 * clkdiv)
    return host


async def drive_line(dut, bits, bit_clks):
    for b in bits:
        set_in(dut, 1, b)
        await ClockCycles(dut.clk, bit_clks)
    set_in(dut, 1, 1)


@cocotb.test()
async def test_usb_nrzi_destuff_rx(dut):
    clkdiv = 30
    host = await start_line_rx(dut, LC_NRZI | LC_STUFF_USB, in_right=1, clkdiv=clkdiv)
    data = [0x80, 0xFF, 0xFF, 0xA5, 0x3F, 0x00, 0x7E]
    bits = line_encode(byte_bits(data, True), stuff="usb", nrzi=True)
    drv = cocotb.start_soon(drive_line(dut, bits, 8 * clkdiv))
    got = [(await host.pop(timeout=2000)) >> 8 for _ in data]
    await drv
    assert got == data, f"received {[hex(g) for g in got]}"
    assert not (await host.status()) & ST_STUFF_ERR


@cocotb.test()
async def test_usb_stuff_error_detected(dut):
    clkdiv = 30
    host = await start_line_rx(dut, LC_NRZI | LC_STUFF_USB, in_right=1, clkdiv=clkdiv)
    raw = byte_bits([0x80], True) + [1] * 7 + [0]
    level, bits = 1, []
    for b in raw:
        level = level if b else 1 - level
        bits.append(level)
    await drive_line(dut, bits, 8 * clkdiv)
    await ClockCycles(dut.clk, 100)
    assert (await host.status()) & ST_STUFF_ERR, "seven 1s in a row must set the stuff error flag"


@cocotb.test()
async def test_crc_skips_stuff_bits(dut):
    host = await reset(dut)
    prog = assemble("""
        set pindirs, 3
        set pins, 1
        set coder, 1
        pull block
        mov crc, osr
        pull block
    bit:
        out pins, 1 [6]
        jmp !osre bit
        mov isr, crc
        push block
    park:
        jmp park
    """)
    await host.load(prog)
    await host.cfg(CFG_CLKDIV, 2)
    await host.cfg(CFG_PINCTRL2, 1 | 2 << 4)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=1, pull_th=16))
    await host.cfg(CFG_CRCPOLY, 0x8005)
    await host.cfg(CFG_CRCSRC, 1)
    await host.cfg(CFG_LINECTRL, LC_NRZI | LC_STUFF_USB)
    await host.cfg(CFG_EXECCTRL, prog.execctrl())
    await host.restart()
    await host.run()
    await host.push(0xFFFF)
    await host.push(0xFFFF)
    got = await host.pop()
    want = crc_reference(b"\xff\xff", 16, 0x8005, 0xFFFF, True, False, 0)
    assert got == want, f"CRC over stuffed data {got:#06x}, want {want:#06x} (stuff bits must not count)"


@cocotb.test()
async def test_four_lanes_concurrent(dut):
    """UART on lane 0, SPI on lane 1, I2C on lane 2 and an echo program on lane 3, all running at once."""
    host = await reset(dut)
    uart, spi, i2c_fw = fw("uart_tx.pe"), fw("spi_mode0.pe"), fw("i2c_controller.pe")
    echo = assemble("""
    .wrap_target
        pull block
        mov isr, ~osr
        push block
    .wrap
    """)

    await host.load(uart, lane=0)
    await host.cfg(CFG_CLKDIV, 65, lane=0)
    await host.cfg(CFG_PINCTRL, pinctrl(out_base=0, set_base=0), lane=0)
    await host.cfg(CFG_PINCTRL2, 1 | 1 << 4, lane=0)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=1), lane=0)
    await host.cfg(CFG_EXECCTRL, uart.execctrl(), lane=0)

    await host.load(spi, lane=1)
    await host.cfg(CFG_CLKDIV, 8, lane=1)
    await host.cfg(CFG_PINCTRL, pinctrl(out_base=2, set_base=1, in_base=3, side_base=1, side_n=1), lane=1)
    await host.cfg(CFG_PINCTRL2, 1 | 2 << 4, lane=1)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=0, in_right=0, autopull=1, autopush=1, pull_th=8, push_th=8), lane=1)
    await host.cfg(CFG_EXECCTRL, spi.execctrl(), lane=1)

    await host.load(i2c_fw, lane=2)
    await host.cfg(CFG_CLKDIV, 15, lane=2)
    await host.cfg(CFG_PINCTRL, pinctrl(out_base=4, set_base=5, in_base=4), lane=2)
    await host.cfg(CFG_PINCTRL2, 1 | 1 << 4, lane=2)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=0, in_right=0), lane=2)
    await host.cfg(CFG_EXECCTRL, i2c_fw.execctrl(), lane=2)

    await host.load(echo, lane=3)
    await host.cfg(CFG_EXECCTRL, echo.execctrl(), lane=3)

    seen_spi = []
    spi_resp = [0x3C, 0xC3, 0x5A, 0xA5]
    cocotb.start_soon(spi_target_model(dut, spi_resp, seen_spi))
    target = I2CTarget(dut, sda_pin=4)
    cocotb.start_soon(target.run())

    await host.restart_mask(0xF)
    await host.run_mask(0xF)
    await ClockCycles(dut.clk, 4 * 65)
    for lane in range(4):
        assert (await host.status(lane)) & ST_RUN, f"lane {lane} should be running"

    uart_msg = [0x48, 0x69, 0x21]
    uart_got = []

    async def uart_rx():
        for _ in uart_msg:
            uart_got.append(await uart_recv(dut, 65 * 8))

    rx = cocotb.start_soon(uart_rx())
    for b in uart_msg:
        await host.push(b, lane=0)

    spi_tx = [0x11, 0x22, 0x33, 0x44]
    spi_got = []
    for b in spi_tx:
        await host.push(b << 8, lane=1)
    for _ in spi_tx:
        spi_got.append(await host.pop(lane=1) & 0xFF)

    i2c = I2CController(host, i2c_fw, 15, lane=2)
    acks = await i2c.write_regs(0x50, 0x20, [0xCA, 0xFE])
    _, i2c_got = await i2c.read_regs(0x50, 0x20, 2)

    await host.push(0x1234, lane=3)
    echo_got = await host.pop(lane=3)

    await rx
    assert uart_got == uart_msg, f"UART {uart_got}"
    assert seen_spi == spi_tx and spi_got == spi_resp, f"SPI target saw {seen_spi}, controller read {spi_got}"
    assert acks == [0, 0, 0, 0] and i2c_got == [0xCA, 0xFE], f"I2C acks {acks}, read {i2c_got}"
    assert echo_got == 0xEDCB, f"echo {echo_got:#06x}"


@cocotb.test()
async def test_lane_srams_are_separate(dut):
    host = await reset(dut)
    for lane in range(4):
        await host.sram_write(0x42, 0x1000 * (lane + 1) + lane, lane=lane)
    for lane in range(4):
        got = await host.sram_read(0x42, lane=lane)
        assert got == 0x1000 * (lane + 1) + lane, f"lane {lane} SRAM read {got:#06x}"


async def count_edges(dut, pin_idx, clks):
    n = 0
    prev = pin(dut, pin_idx)
    for _ in range(clks):
        await ClockCycles(dut.clk, 1)
        cur = pin(dut, pin_idx)
        n += cur != prev
        prev = cur
    return n


@cocotb.test()
async def test_halt_one_lane(dut):
    host = await reset(dut)
    for lane in (0, 1):
        prog = assemble("""
            set pindirs, 1
        .wrap_target
            set pins, 1 [3]
            set pins, 0 [3]
        .wrap
        """)
        await host.load(prog, lane=lane)
        await host.cfg(CFG_PINCTRL, pinctrl(set_base=lane), lane=lane)
        await host.cfg(CFG_PINCTRL2, 1 << 4, lane=lane)
        await host.cfg(CFG_CLKDIV, 10, lane=lane)
        await host.cfg(CFG_EXECCTRL, prog.execctrl(), lane=lane)
    await host.restart_mask(0x3)
    await host.run_mask(0x3)
    await ClockCycles(dut.clk, 200)
    assert await count_edges(dut, 0, 800) >= 8 and await count_edges(dut, 1, 800) >= 8
    await host.halt(lane=1)
    assert await count_edges(dut, 1, 800) == 0, "lane 1 pin kept toggling after halt"
    assert await count_edges(dut, 0, 800) >= 8, "lane 0 stopped when lane 1 was halted"
    assert (await host.status(0)) & ST_RUN and not (await host.status(1)) & ST_RUN


@cocotb.test()
async def test_gpio_lane_priority(dut):
    host = await reset(dut)
    first = assemble("""
        set pindirs, 1
        set pins, 0
        pull block
        set pindirs, 0
    park:
        jmp park
    """)
    second = assemble("""
        set pindirs, 1
        set pins, 1
    park:
        jmp park
    """)
    await host.load(first, lane=0)
    await host.load(second, lane=1)
    for lane in (0, 1):
        await host.cfg(CFG_PINCTRL2, 1 << 4, lane=lane)
    await host.restart_mask(0x3)
    await host.run_mask(0x3)
    await ClockCycles(dut.clk, 50)
    assert pin(dut, 0) == 0, "lane 0 (driving 0) must win over lane 1 (driving 1) on GPIO0"
    await host.push(0, lane=0)
    await ClockCycles(dut.clk, 50)
    assert pin(dut, 0) == 1 and (int(dut.uio_oe.value) & 1), "lane 1 should drive GPIO0 once lane 0 lets go"



# ---------------------------------------------------------------- low-speed USB

USB_BIT = 40
PID_DATA0, PID_DATA1, PID_ACK, PID_NAK = 0xC3, 0x4B, 0xD2, 0x5A


def usb_crc16(data):
    return crc_reference(bytes(data), 16, 0x8005, 0xFFFF, True, True, 0xFFFF)


def usb_packet_bytes(pid, data=None):
    out = [0x80, pid]
    if data is not None:
        c = usb_crc16(data)
        out += list(data) + [c & 0xFF, c >> 8]
    return out


def usb_line(pid, data=None):
    """D- levels for SYNC..CRC (J = 1 on D- for low speed), then EOP as (D-, D+) pairs."""
    bits = byte_bits(usb_packet_bytes(pid, data), True)
    return line_encode(bits, stuff="usb", nrzi=True, level=1)


def crc_register_after(bits, poly=0x8005, init=0xFFFF):
    reg = init
    for b in bits:
        fb = ((reg >> 15) & 1) ^ b
        reg = ((reg << 1) & 0xFFFF) ^ (poly if fb else 0)
    return reg


async def capture_usb(dut, nbits, bit=None):
    """Wait for the lane to drive J, then record D-/D+ every clock from the first K for nbits + 4 bits."""
    while not (pin(dut, 0) == 1 and (int(dut.uio_oe.value) & 3) == 3):
        await ClockCycles(dut.clk, 1)
    while pin(dut, 0) == 1:
        await ClockCycles(dut.clk, 1)
    bit = bit or USB_BIT
    trace = []
    for _ in range((nbits + 4) * bit):
        trace.append((pin(dut, 0), pin(dut, 1), int(dut.uio_oe.value) & 3))
        await ClockCycles(dut.clk, 1)
    return trace


def check_usb_trace(trace, want_line, bit=None):
    USB_BIT_ = bit or USB_BIT
    n = len(want_line)
    mid = [trace[USB_BIT_ // 2 + k * USB_BIT_] for k in range(n + 3)]
    got = [m for m, _, _ in mid[:n]]
    assert got == want_line, f"D- first diff at bit {next(i for i in range(n) if got[i] != want_line[i])}\n got  {''.join(map(str, got))}\n want {''.join(map(str, want_line))}"
    assert all(p == 1 - m for m, p, _ in mid[:n]), "D+ must be the complement of D- during the packet"
    assert mid[n][:2] == (0, 0) and mid[n + 1][:2] == (0, 0), f"EOP: expected two SE0 bits, got {mid[n]}, {mid[n + 1]}"
    assert mid[n + 2][:2] == (1, 0), f"EOP: expected J after SE0, got {mid[n + 2]}"
    assert trace[(n + 3) * USB_BIT_ + USB_BIT_ // 2][2] == 0, "bus must be released after EOP"
    for t in range(1, (n + 3) * USB_BIT_):
        if trace[t][:2] != trace[t - 1][:2]:
            assert t % USB_BIT_ == 0, f"line changed {t % USB_BIT_} clocks off the {USB_BIT_}-clock bit grid (t = {t})"


async def usb_tx_setup(host, lane=0, name="usb_ls_tx.pe"):
    prog = fw(name)
    await host.load(prog, lane=lane)
    await host.cfg(CFG_CLKDIV, 1, lane=lane)
    await host.cfg(CFG_PINCTRL, pinctrl(out_base=0, set_base=0), lane=lane)
    await host.cfg(CFG_PINCTRL2, 1 | 2 << 4, lane=lane)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=1, autopull=1, pull_th=8), lane=lane)
    await host.cfg(CFG_CRCPOLY, 0x8005, lane=lane)
    await host.cfg(CFG_CRCSRC, 1, lane=lane)
    await host.cfg(CFG_LINECTRL, LC_NRZI | LC_DIFF | LC_STUFF_USB, lane=lane)
    await host.cfg(CFG_EXECCTRL, prog.execctrl(), lane=lane)
    return prog


async def usb_send(host, prog, pid, data=None, lane=0):
    if data is None:
        entry = prog.labels["hs"]
    elif len(data) == 0:
        entry = prog.labels["zlp"]
    else:
        entry = 0
    await host.halt(lane)
    await host.restart_at(entry, lane=lane)
    words = [0x80, pid] + list(data or [])
    for w in words[:8]:
        await host.push(w, lane=lane)
    await host.run(lane)
    for w in words[8:]:
        await host.push(w, lane=lane)


@cocotb.test()
async def test_usb_ls_tx_data_packet(dut):
    host = Host(dut, half=4)
    await reset(dut)
    prog = await usb_tx_setup(host)
    data = [0xFF, 0xFF, 0x01, 0x80, 0x3F, 0xC0, 0x7E, 0x00]
    want = usb_line(PID_DATA0, data)
    assert len(want) > 8 * (len(data) + 4), "payload should force bit stuffing"
    cap = cocotb.start_soon(capture_usb(dut, len(want)))
    await usb_send(host, prog, PID_DATA0, data)
    check_usb_trace(await cap, want)


@cocotb.test()
async def test_usb_ls_tx_odd_zlp_handshake(dut):
    host = Host(dut, half=4)
    await reset(dut)
    prog = await usb_tx_setup(host)
    for pid, data in ((PID_DATA1, [0x12, 0xFE, 0x7F]), (PID_DATA0, []), (PID_ACK, None), (PID_NAK, None)):
        want = usb_line(pid, data)
        cap = cocotb.start_soon(capture_usb(dut, len(want)))
        await usb_send(host, prog, pid, data)
        check_usb_trace(await cap, want)


async def usb_rx_setup(host, lane=0, name="usb_ls_rx.pe"):
    prog = fw(name)
    await host.load(prog, lane=lane)
    await host.cfg(CFG_CLKDIV, 1, lane=lane)
    await host.cfg(CFG_PINCTRL, pinctrl(in_base=0), lane=lane)
    await host.cfg(CFG_PINCTRL2, 1 << 8, lane=lane)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=1, in_right=1, autopush=1, push_th=8), lane=lane)
    await host.cfg(CFG_CRCPOLY, 0x8005, lane=lane)
    await host.cfg(CFG_CRCSRC, 2, lane=lane)
    await host.cfg(CFG_LINECTRL, LC_NRZI | LC_STUFF_USB, lane=lane)
    await host.cfg(CFG_EXECCTRL, prog.execctrl(), lane=lane)
    await host.restart(lane)
    await host.run(lane)
    return prog


async def usb_drive_packet(dut, pid, data=None, phase=0, bit=None):
    bit = bit or USB_BIT
    line = usb_line(pid, data)
    await ClockCycles(dut.clk, phase)
    for lvl in line:
        set_in(dut, 3, lvl | (1 - lvl) << 1)
        await ClockCycles(dut.clk, bit)
    for pair in ((0, 0), (0, 0), (1, 0)):
        set_in(dut, 3, pair[0] | pair[1] << 1)
        await ClockCycles(dut.clk, bit)


async def usb_receive(host, lane=0):
    words = []
    while True:
        w = await host.pop(timeout=5000, lane=lane)
        if w == 0xFFFF:
            crc = await host.pop(timeout=5000, lane=lane)
            return [x >> 8 for x in words], crc
        words.append(w)


@cocotb.test()
async def test_usb_ls_rx_packets(dut):
    host = Host(dut, half=4)
    await reset(dut)
    set_in(dut, 3, 1)
    await usb_rx_setup(host)
    residue = None
    for k, (pid, data) in enumerate(((PID_DATA0, [0xFF, 0xFF, 0x01, 0x80, 0x3F, 0xC0, 0x7E, 0x00]), (PID_ACK, None), (PID_DATA1, [0xA5]))):
        rx = cocotb.start_soon(usb_receive(host))
        await usb_drive_packet(dut, pid, data, phase=7 * k)
        got, crc = await rx
        assert got == usb_packet_bytes(pid, data), f"received {[hex(b) for b in got]}"
        if data is not None:
            want = crc_register_after(byte_bits(usb_packet_bytes(pid, data)[2:], True))
            residue = residue or want
            assert want == residue == 0x800D, f"reference residue {want:#06x}"
            assert crc == want, f"CRC check value {crc:#06x}, want {want:#06x}"
        await ClockCycles(dut.clk, 3 * USB_BIT)
    assert not (await host.status()) & ST_STUFF_ERR


@cocotb.test()
async def test_usb_ls_rx_detects_bad_crc(dut):
    host = Host(dut, half=4)
    await reset(dut)
    set_in(dut, 3, 1)
    await usb_rx_setup(host)
    bad = [0x80, PID_DATA0, 0x10, 0x20, 0x00, 0x00]
    line = line_encode(byte_bits(bad, True), stuff="usb", nrzi=True, level=1)
    rx = cocotb.start_soon(usb_receive(host))
    for lvl in line:
        set_in(dut, 3, lvl | (1 - lvl) << 1)
        await ClockCycles(dut.clk, USB_BIT)
    for pair in ((0, 0), (0, 0), (1, 0)):
        set_in(dut, 3, pair[0] | pair[1] << 1)
        await ClockCycles(dut.clk, USB_BIT)
    got, crc = await rx
    assert got == bad
    assert crc != 0x800D, "a corrupted CRC must not give the good-packet residue"


async def usb_bus(dut):
    """Low-speed bus: a driven line follows the chip, an undriven one idles at J (D- pulled up)."""
    while True:
        await RisingEdge(dut.clk)
        oe = int(dut.uio_oe.value)
        out = int(dut.uio_out.value)
        dm = (out & 1) if oe & 1 else 1
        dp = ((out >> 1) & 1) if oe & 2 else 0
        set_in(dut, 3, dm | dp << 1)


@cocotb.test()
async def test_usb_ls_loopback_two_lanes(dut):
    """Lane 0 transmits USB packets, lane 1 receives them from the same pins."""
    host = Host(dut, half=4)
    await reset(dut)
    cocotb.start_soon(usb_bus(dut))
    tx = await usb_tx_setup(host, lane=0)
    await usb_rx_setup(host, lane=1)
    for pid, data in ((PID_DATA1, [0x00, 0x01, 0xFF, 0xFE, 0x80, 0x7F, 0x3C]), (PID_NAK, None), (PID_DATA0, [])):
        rx = cocotb.start_soon(usb_receive(host, lane=1))
        await usb_send(host, tx, pid, data, lane=0)
        got, crc = await rx
        assert got == usb_packet_bytes(pid, data), f"lane 1 received {[hex(b) for b in got]}"
        if data is not None:
            assert crc == 0x800D, f"lane 1 CRC check {crc:#06x}"



USB_BIT_48 = 32


@cocotb.test()
async def test_usb_ls_48mhz_tx(dut):
    """The 48 MHz firmware: 32 clocks per bit, still cycle-exact."""
    host = Host(dut, half=4)
    await reset(dut)
    prog = await usb_tx_setup(host, name="usb_ls_tx_48mhz.pe")
    for pid, data in ((PID_DATA0, [0xFF, 0xFF, 0x01, 0x80, 0x3F, 0xC0, 0x7E]), (PID_DATA1, []), (PID_ACK, None)):
        want = usb_line(pid, data)
        cap = cocotb.start_soon(capture_usb(dut, len(want), bit=USB_BIT_48))
        await usb_send(host, prog, pid, data)
        check_usb_trace(await cap, want, bit=USB_BIT_48)


@cocotb.test()
async def test_usb_ls_48mhz_rx_and_loopback(dut):
    host = Host(dut, half=4)
    await reset(dut)
    set_in(dut, 3, 1)
    await usb_rx_setup(host, lane=1, name="usb_ls_rx_48mhz.pe")
    data = [0x00, 0xFF, 0xFF, 0x7F, 0x55]
    rx = cocotb.start_soon(usb_receive(host, lane=1))
    await usb_drive_packet(dut, PID_DATA0, data, bit=USB_BIT_48)
    got, crc = await rx
    assert got == usb_packet_bytes(PID_DATA0, data) and crc == 0x800D, f"driven packet: {[hex(b) for b in got]} crc {crc:#06x}"
    await ClockCycles(dut.clk, 3 * USB_BIT_48)
    cocotb.start_soon(usb_bus(dut))
    tx = await usb_tx_setup(host, lane=0, name="usb_ls_tx_48mhz.pe")
    for pid, data in ((PID_DATA1, [0x12, 0x34, 0xFF, 0xFF]), (PID_NAK, None)):
        rx = cocotb.start_soon(usb_receive(host, lane=1))
        await usb_send(host, tx, pid, data, lane=0)
        got, crc = await rx
        assert got == usb_packet_bytes(pid, data), f"loopback: {[hex(b) for b in got]}"
        if data is not None:
            assert crc == 0x800D


@cocotb.test()
async def test_crc_read_interlock(dut):
    """mov x, crc right after a CRC-feeding shift waits one cycle and then reads the updated CRC."""
    host = await reset(dut)
    prog = assemble("""
        pull block
        mov crc, osr
    .wrap_target
        pull block
        out null, 8
        mov isr, crc
        push block
        out null, 8
        mov x, crc
        mov isr, x
        push block
    .wrap
    """)
    await host.load(prog)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=0))
    await host.cfg(CFG_CRCPOLY, 0x1021)
    await host.cfg(CFG_CRCSRC, 1)
    await host.cfg(CFG_EXECCTRL, prog.execctrl())
    await host.restart()
    await host.run()
    await host.push(0xFFFF)
    crc = 0xFFFF
    for w in (0xA55A, 0x0102):
        await host.push(w)
        for b in (w >> 8, w & 0xFF):
            crc = crc_reference(bytes([b]), 16, 0x1021, crc, False, False, 0)
            got = await host.pop()
            assert got == crc, f"crc {got:#06x}, want {crc:#06x}"


# ---------------------------------------------------------------- Manchester / 10BASE-T line layer

from cocotb.triggers import Timer  # noqa: E402

LC_MAN = 1 << 4


def lc_manchester(half=0, hold=0, diff=False):
    return LC_MAN | (half & 31) << 5 | (hold & 31) << 10 | (LC_DIFF if diff else 0)


def manchester_halves(data):
    """IEEE 802.3: each bit b is sent as (not b, b); bytes LSB first."""
    out = []
    for b in byte_bits(data, True):
        out += [1 - b, b]
    return out


ETH_PREAMBLE = [0x55] * 7 + [0xD5]
SHORT_PREAMBLE = [0x55, 0x55, 0xD5]


async def man_tx_setup(host, lane=0, half=3, diff=False):
    prog = fw("manchester_tx.pe")
    await host.load(prog, lane=lane)
    await host.cfg(CFG_CLKDIV, 1, lane=lane)
    await host.cfg(CFG_PINCTRL, pinctrl(out_base=0, set_base=0), lane=lane)
    await host.cfg(CFG_PINCTRL2, (2 if diff else 1) | (2 if diff else 1) << 4, lane=lane)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=1, autopull=1, pull_th=8), lane=lane)
    await host.cfg(CFG_LINECTRL, lc_manchester(half=half, diff=diff), lane=lane)
    await host.cfg(CFG_EXECCTRL, prog.execctrl(), lane=lane)
    return prog


async def man_send(host, frame, lane=0):
    await host.halt(lane)
    await host.restart(lane)
    for b in frame[:8]:
        await host.push(b, lane=lane)
    await host.run(lane)
    for b in frame[8:]:
        await host.push(b, lane=lane)


@cocotb.test()
async def test_manchester_tx_10base_t(dut):
    """6 clocks per bit, mid-bit flip after 3, exact IEEE 802.3 waveform."""
    host = Host(dut, half=4)
    await reset(dut)
    await man_tx_setup(host, diff=True)
    frame = SHORT_PREAMBLE + [0xFF, 0x00, 0xA5, 0x3C, 0x81]
    want = manchester_halves(frame)

    async def capture():
        while not (int(dut.uio_oe.value) & 1):
            await ClockCycles(dut.clk, 1)
        while pin(dut, 0) == 0:
            await ClockCycles(dut.clk, 1)
        trace = []
        for _ in range(len(want) * 3 + 24):
            trace.append((pin(dut, 0), pin(dut, 1)))
            await ClockCycles(dut.clk, 1)
        return trace

    cap = cocotb.start_soon(capture())
    await man_send(host, frame)
    trace = await cap
    got = [0] + [trace[(k - 1) * 3 + 1][0] for k in range(1, len(want))]
    assert got == want, f"first diff at half-bit {next(i for i in range(len(want)) if got[i] != want[i])}"
    bad = [t for t, (p, n) in enumerate(trace[: (len(want) - 1) * 3]) if n != 1 - p]
    assert not bad, f"differential pin must be the complement; first bad clock {bad[:5]} of {(len(want) - 1) * 3}: {trace[bad[0] - 2: bad[0] + 3]}"
    for t in range(1, (len(want) - 1) * 3):
        if trace[t][0] != trace[t - 1][0]:
            assert t % 3 == 0, f"edge {t % 3} clocks off the 3-clock half-bit grid"
    end = (len(want) - 1) * 3
    assert [v for v, _ in trace[end + 2: end + 14]] == [1] * 12, "end of frame: line held high for 2.5 bits"


async def man_rx_setup(host, lane=0, hold=5):
    prog = fw("manchester_rx.pe")
    await host.load(prog, lane=lane)
    await host.cfg(CFG_CLKDIV, 1, lane=lane)
    await host.cfg(CFG_PINCTRL, pinctrl(in_base=0), lane=lane)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(in_right=1, autopush=1, push_th=8), lane=lane)
    await host.cfg(CFG_LINECTRL, lc_manchester(hold=hold), lane=lane)
    await host.cfg(CFG_EXECCTRL, prog.execctrl(), lane=lane)
    await host.restart(lane)
    await host.run(lane)


async def man_drive(dut, frame, bit_ns):
    """Drive a Manchester frame in real time, independent of the chip clock (16 ns)."""
    half_ps = int(bit_ns * 500)
    for h in manchester_halves(frame):
        set_in(dut, 1, h)
        await Timer(half_ps, unit="ps")
    set_in(dut, 1, 0)


async def man_receive(host, lane=0):
    got = []
    while True:
        w = await host.pop(timeout=5000, lane=lane)
        if w == 0xFFFF:
            return got
        got.append(w >> 8)


@cocotb.test()
async def test_manchester_rx_with_clock_error(dut):
    """10 Mbps from a sender whose clock is unrelated to the chip clock (6.25 chip clocks per bit), at -1%, 0, +1%."""
    host = Host(dut, half=4)
    await reset(dut)
    set_in(dut, 1, 0)
    await man_rx_setup(host)
    random.seed(11)
    for bit_ns in (100.0, 99.0, 101.0):
        frame = SHORT_PREAMBLE + [random.randrange(256) for _ in range(5)]
        rx = cocotb.start_soon(man_receive(host))
        await man_drive(dut, frame, bit_ns)
        got = await rx
        assert got == frame, f"bit {bit_ns} ns: {len(got)} bytes, first diff at {next((i for i in range(min(len(got), len(frame))) if got[i] != frame[i]), None)}"
        await ClockCycles(dut.clk, 40)


@cocotb.test()
async def test_manchester_loopback_two_lanes(dut):
    """Lane 0 sends Manchester frames, lane 1 decodes them from the same pin."""
    host = Host(dut, half=4)
    await reset(dut)

    async def wire():
        while True:
            await RisingEdge(dut.clk)
            oe, out = int(dut.uio_oe.value), int(dut.uio_out.value)
            set_in(dut, 1, (out & 1) if oe & 1 else 0)

    cocotb.start_soon(wire())
    await man_tx_setup(host, lane=0)
    await man_rx_setup(host, lane=1)
    for payload in ([0xDE, 0xAD, 0xBE, 0xEF, 0x01], [0x00] * 5, [0xFF] * 5):
        frame = SHORT_PREAMBLE + payload
        rx = cocotb.start_soon(man_receive(host, lane=1))
        await man_send(host, frame, lane=0)
        got = await rx
        assert got == frame, f"loopback got {[hex(b) for b in got]}"


# ---------------------------------------------------------------- fetch pipeline: back-to-back hazards
# The core fetches the next instruction while the current one executes, so a
# conditional jump right after an instruction that changes its condition must see
# the new value (forwarded), exactly as if each instruction ran on its own.


async def run_hazard(dut, src, clkdiv=1, shift=None, linectrl=0, pushes=()):
    host = await reset(dut)
    prog = assemble(src)
    await host.load(prog)
    await host.cfg(CFG_CLKDIV, clkdiv)
    await host.cfg(CFG_PINCTRL2, 1 | 1 << 4)
    if shift is not None:
        await host.cfg(CFG_SHIFTCTRL, shift)
    if linectrl:
        await host.cfg(CFG_LINECTRL, linectrl)
    await host.cfg(CFG_EXECCTRL, prog.execctrl())
    await host.restart()
    for w in pushes:
        await host.push(w)
    await host.run()
    return await host.pop(timeout=3000)


COUNT_LOOP = """
    {pre}
    mov y, ~null
loop:
    jmp y-- body
body:
    {body}
    jmp !osre loop
    mov isr, ~y
    push block
park:
    jmp park
"""


@cocotb.test()
async def test_hazard_osre_after_out(dut):
    """out then jmp !osre: the shift count from the out decides the jump (8 iterations, not 9)."""
    for clkdiv in (1, 3):
        n = await run_hazard(dut, COUNT_LOOP.format(pre="pull block", body="out null, 1"), clkdiv=clkdiv,
                             shift=shiftctrl(pull_th=8), pushes=[0xA5A5])
        assert n == 8, f"clkdiv {clkdiv}: loop ran {n} times"


@cocotb.test()
async def test_hazard_osre_after_autopull_empties_fifo(dut):
    """An autopull that takes the last FIFO word ends the loop on the next jmp !osre."""
    n = await run_hazard(dut, COUNT_LOOP.format(pre="", body="out null, 8"),
                         shift=shiftctrl(autopull=1, pull_th=8), pushes=[0x1111, 0x2222])
    assert n == 2, f"loop ran {n} times (one refill per word with pull_th 8)"


@cocotb.test()
async def test_hazard_osre_sees_due_stuff_bit(dut):
    """USB stuffing: after the 6th 1 the stuff bit is due, so jmp !osre must loop once more to send it."""
    n = await run_hazard(dut, COUNT_LOOP.format(pre="pull block", body="out pins, 1"),
                         shift=shiftctrl(pull_th=6), linectrl=LC_STUFF_USB, pushes=[0x003F])
    assert n == 7, f"loop ran {n} times (6 data bits + 1 stuff bit)"


@cocotb.test()
async def test_hazard_x_ne_y_after_set(dut):
    """set x right before jmp x!=y uses the new x."""
    src = """
        set y, 5
        set x, 5
        jmp x!=y bad
        set x, 1
        jmp done
    bad:
        set x, 2
    done:
        mov isr, x
        push block
    park:
        jmp park
    """
    assert await run_hazard(dut, src) == 1


@cocotb.test()
async def test_computed_jump_and_wrap(dut):
    """out pc and mov pc land on the right instruction, and wrap still applies after them."""
    src = """
        pull block
        out pc, 8
        set x, 9
    target:
        mov isr, x
        push block
        mov x, ~null
        mov pc, osr
        set x, 7
    t2:
        set x, 3
    .wrap_target
        in x, 4
    .wrap
    """
    prog = assemble(src)
    host = await reset(dut)
    await host.load(prog)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(in_right=0, autopush=1, push_th=8))
    await host.cfg(CFG_EXECCTRL, prog.execctrl())
    await host.restart()
    t, t2 = prog.labels["target"], prog.labels["t2"]
    await host.push(t2 << 8 | t)
    await host.run()
    assert await host.pop(timeout=3000) == 0, "out pc skipped to target, x is still 0"
    assert await host.pop(timeout=3000) == 0x33, "mov pc went to t2 (x=3), then the wrap repeats in x, 4"


# ---------------------------------------------------------------- CRC-32 and 10BASE-T frames with FCS

import zlib  # noqa: E402

ETH_POLY = 0x04C11DB7
CRCSRC_OUT, CRCSRC_IN, CRC32, CRC_APPEND, CRC_APPEND_INV = 1, 2, 1 << 2, 1 << 3, 1 << 4


def eth_fcs(data):
    return zlib.crc32(bytes(data)).to_bytes(4, "little")


def crc32_register(data):
    """The hardware register after the given bytes, init all ones, LSB-first input, no output flip."""
    return crc_reference(bytes(data), 32, ETH_POLY, 0xFFFFFFFF, True, False, 0)


@cocotb.test()
async def test_crc32_matches_zlib(dut):
    """32-bit mode: the register halves give the Ethernet CRC of '123456789' and of random data."""
    random.seed(32)
    for data in (CHECK, bytes(random.randrange(256) for _ in range(23))):
        host = await reset(dut)
        prog = fw("crc_bytes.pe")
        await host.load(prog)
        await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=1, in_right=1))
        await host.cfg(CFG_CRCPOLY, ETH_POLY >> 16)
        await host.cfg(CFG_CRCPOLYLO, ETH_POLY & 0xFFFF)
        await host.cfg(CFG_CRCSRC, CRCSRC_IN | CRC32)
        await host.cfg(CFG_EXECCTRL, prog.execctrl())
        await host.restart()
        await host.run()
        await host.push(0xFFFF)
        for b in data:
            await host.push(b)
        await host.push(0x100)
        reg = (await host.pop()) << 16 | await host.pop()
        assert reg == crc32_register(data), f"register {reg:#010x}"
        assert reflect(reg, 32) ^ 0xFFFFFFFF == zlib.crc32(data), "reflected and inverted = zlib.crc32"


async def eth_tx_setup(host, lane=0, diff=True):
    prog = fw("ethernet_tx.pe")
    await host.load(prog, lane=lane)
    await host.cfg(CFG_CLKDIV, 1, lane=lane)
    await host.cfg(CFG_PINCTRL, pinctrl(out_base=0, set_base=0), lane=lane)
    n = 2 if diff else 1
    await host.cfg(CFG_PINCTRL2, n | n << 4, lane=lane)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=1, autopull=1, pull_th=16), lane=lane)
    await host.cfg(CFG_CRCPOLY, ETH_POLY >> 16, lane=lane)
    await host.cfg(CFG_CRCPOLYLO, ETH_POLY & 0xFFFF, lane=lane)
    await host.cfg(CFG_CRCSRC, CRCSRC_OUT | CRC32 | CRC_APPEND | CRC_APPEND_INV | 32 << 5, lane=lane)
    await host.cfg(CFG_LINECTRL, lc_manchester(half=3, diff=diff), lane=lane)
    await host.cfg(CFG_EXECCTRL, prog.execctrl(), lane=lane)


async def eth_tx_send(host, payload, lane=0):
    assert len(payload) % 2 == 0
    words = [payload[i] | payload[i + 1] << 8 for i in range(0, len(payload), 2)]
    await host.halt(lane)
    await host.restart(lane)
    for w in words[:8]:
        await host.push(w, lane=lane)
    await host.run(lane)
    for w in words[8:]:
        await host.push(w, lane=lane)


@cocotb.test()
async def test_ethernet_tx_appends_fcs(dut):
    """Preamble, SFD, data and the on-chip FCS go out as one unbroken Manchester stream, 6 clocks per bit."""
    host = Host(dut, half=4)
    await reset(dut)
    await eth_tx_setup(host)
    random.seed(46)
    payload = [random.randrange(256) for _ in range(14)]
    want = manchester_halves(ETH_PREAMBLE + payload + list(eth_fcs(payload)))

    async def capture():
        while not (int(dut.uio_oe.value) & 1):
            await ClockCycles(dut.clk, 1)
        while pin(dut, 0) == 0:
            await ClockCycles(dut.clk, 1)
        trace = []
        for _ in range(len(want) * 3 + 24):
            trace.append((pin(dut, 0), pin(dut, 1)))
            await ClockCycles(dut.clk, 1)
        return trace

    cap = cocotb.start_soon(capture())
    await eth_tx_send(host, payload)
    trace = await cap
    got = [0] + [trace[(k - 1) * 3 + 1][0] for k in range(1, len(want))]
    diff = next((i for i in range(len(want)) if got[i] != want[i]), None)
    assert diff is None, f"first wrong half-bit {diff} (byte {diff // 16 if diff else 0} of {len(want) // 16})"
    for t in range(1, (len(want) - 1) * 3):
        if trace[t][0] != trace[t - 1][0]:
            assert t % 3 == 0, f"edge off the half-bit grid at clock {t}"
    bad = [t for t, (p, n) in enumerate(trace[: (len(want) - 1) * 3]) if n != 1 - p]
    assert not bad, f"TD- is not the complement at clock {bad[0]}"


async def eth_rx_setup(host, lane=0):
    prog = fw("ethernet_rx.pe")
    await host.load(prog, lane=lane)
    await host.cfg(CFG_CLKDIV, 1, lane=lane)
    await host.cfg(CFG_PINCTRL, pinctrl(in_base=0), lane=lane)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(in_right=1, autopush=1, push_th=8), lane=lane)
    await host.cfg(CFG_CRCPOLY, ETH_POLY >> 16, lane=lane)
    await host.cfg(CFG_CRCPOLYLO, ETH_POLY & 0xFFFF, lane=lane)
    await host.cfg(CFG_CRCSRC, CRCSRC_IN | CRC32, lane=lane)
    await host.cfg(CFG_LINECTRL, lc_manchester(hold=5), lane=lane)
    await host.cfg(CFG_EXECCTRL, prog.execctrl(), lane=lane)
    await host.restart(lane)
    await host.run(lane)


async def eth_receive(host, lane=0):
    got = []
    while True:
        w = await host.pop(timeout=5000, lane=lane)
        if w == 0xFFFF:
            break
        got.append(w >> 8)
    residue = (await host.pop(timeout=5000, lane=lane)) << 16 | await host.pop(timeout=5000, lane=lane)
    return got, residue


@cocotb.test()
async def test_ethernet_rx_checks_fcs(dut):
    """The receiver finds the SFD, returns the frame and the CRC residue: 0xC704DD7B for a good FCS."""
    good_residue = crc32_register(b"\x00" + eth_fcs(b"\x00"))
    assert good_residue == 0xC704DD7B
    host = Host(dut, half=4)
    await reset(dut)
    set_in(dut, 1, 0)
    await eth_rx_setup(host)
    random.seed(47)
    for corrupt in (False, True):
        payload = [random.randrange(256) for _ in range(6)]
        fcs = list(eth_fcs(payload))
        if corrupt:
            fcs[1] ^= 0x10
        rx = cocotb.start_soon(eth_receive(host))
        await man_drive(dut, ETH_PREAMBLE + payload + fcs, 100.0)
        got, residue = await rx
        assert got == payload + fcs, f"frame bytes {[hex(b) for b in got]}"
        if corrupt:
            assert residue != good_residue, "a corrupted FCS must not give the good residue"
        else:
            assert residue == good_residue, f"residue {residue:#010x}"
        await ClockCycles(dut.clk, 40)


@cocotb.test()
async def test_ethernet_loopback_with_fcs(dut):
    """Lane 0 sends frames with the hardware FCS, lane 1 receives them and finds the FCS good."""
    host = Host(dut, half=4)
    await reset(dut)

    async def wire():
        while True:
            await RisingEdge(dut.clk)
            oe, out = int(dut.uio_oe.value), int(dut.uio_out.value)
            set_in(dut, 1, (out & 1) if oe & 1 else 0)

    cocotb.start_soon(wire())
    await eth_tx_setup(host, lane=0, diff=False)
    await eth_rx_setup(host, lane=1)
    for payload in ([0x01, 0x02, 0x03, 0x04], [0xFF] * 4, [0x00] * 4):
        rx = cocotb.start_soon(eth_receive(host, lane=1))
        await eth_tx_send(host, payload, lane=0)
        got, residue = await rx
        assert got == payload + list(eth_fcs(payload)), f"got {[hex(b) for b in got]}"
        assert residue == 0xC704DD7B, f"residue {residue:#010x}"


@cocotb.test()
async def test_append_rearms_and_ends_loop(dut):
    """Append on autopull: mov crc arms it, a jmp !osre right after the last chunk ends the loop, and mov crc re-arms it."""
    src = """
        mov crc, null
        mov y, ~null
    l1:
        jmp y-- b1
    b1:
        out null, 8
        jmp !osre l1
        mov isr, ~y
        push block
        mov crc, null
        mov y, ~null
    l2:
        jmp y-- b2
    b2:
        out null, 8
        jmp !osre l2
        mov isr, ~y
        push block
    park:
        jmp park
    """
    host = await reset(dut)
    prog = assemble(src)
    await host.load(prog)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(autopull=1, pull_th=8))
    await host.cfg(CFG_CRCSRC, CRC_APPEND | 16 << 5)
    await host.cfg(CFG_EXECCTRL, prog.execctrl())
    await host.restart()
    await host.run()
    assert await host.pop(timeout=3000) == 2, "first append: two 8-bit chunks"
    assert await host.pop(timeout=3000) == 2, "after mov crc the append runs again"


@cocotb.test()
async def test_ethernet_link_pulses(dut):
    """Idle TX: no frame starts without data, and TD+ carries a 6-clock (100 ns) link pulse at a fixed period."""
    src = open(os.path.join(FW, "ethernet_tx.pe")).read()
    assert "    set x, 6\n" in src
    period_real = 1 + 7 * (1 + 2 * 65536) + 7 + 8
    assert 8e-3 < period_real / 60e6 < 24e-3, "the shipped firmware pulses every 8 to 24 ms"
    prog = assemble(src.replace("    set x, 6\n", "    set x, 0\n"))
    host = Host(dut, half=4)
    await reset(dut)
    await host.load(prog)
    await host.cfg(CFG_CLKDIV, 1)
    await host.cfg(CFG_PINCTRL, pinctrl(out_base=0, set_base=0))
    await host.cfg(CFG_PINCTRL2, 2 | 2 << 4)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=1, autopull=1, pull_th=16))
    await host.cfg(CFG_CRCSRC, CRCSRC_OUT | CRC32 | CRC_APPEND | CRC_APPEND_INV | 32 << 5)
    await host.cfg(CFG_LINECTRL, lc_manchester(half=3, diff=True))
    await host.cfg(CFG_EXECCTRL, prog.execctrl())
    await host.restart()
    await host.run()
    rises, width, t = [], None, 0
    prev = pin(dut, 0)
    start = None
    while len(rises) < 3:
        await ClockCycles(dut.clk, 1)
        t += 1
        v = pin(dut, 0)
        if v and not prev:
            rises.append(t)
            start = t
            assert pin(dut, 1) == 0, "TD- stays low during a link pulse"
        if prev and not v:
            w = t - start
            assert width in (None, w)
            width = w
        prev = v
        assert t < 600000, "no link pulses"
    assert width == 6, f"pulse width {width} clocks"
    assert rises[2] - rises[1] == rises[1] - rises[0] == 2 * 65536 + 11, f"period {rises[1] - rises[0]}"


@cocotb.test()
async def test_ethernet_rx_ignores_link_pulse(dut):
    """A link pulse before a frame (stray edges, then idle) must not cut the next frame short."""
    host = Host(dut, half=4)
    await reset(dut)
    set_in(dut, 1, 0)
    await eth_rx_setup(host)
    random.seed(48)
    payload = [random.randrange(256) for _ in range(6)]
    for _ in range(2):
        set_in(dut, 1, 1)
        await Timer(100, unit="ns")
        set_in(dut, 1, 0)
        await Timer(3000, unit="ns")
    rx = cocotb.start_soon(eth_receive(host))
    await man_drive(dut, ETH_PREAMBLE + payload + list(eth_fcs(payload)), 100.0)
    got, residue = await rx
    assert got == payload + list(eth_fcs(payload)), f"frame bytes {[hex(b) for b in got]}"
    assert residue == 0xC704DD7B, f"residue {residue:#010x}"


# ---------------------------------------------------------------- fast parallel port (ui_in[7:3], uo_out[4:0])

FP_POP = 4
FP_ON = 8


class FastPort:
    """Host side of the fast port, timed like the RP2350 PIO program: 4 clocks per step."""

    def __init__(self, dut, step=4):
        self.dut = dut
        self.step = step
        self.strobe = 0
        dut._fp = 0

    def _drive(self, nib):
        self.dut._fp = nib | self.strobe << 4
        self.dut.ui_in.value = (int(self.dut.ui_in.value) & 7) | self.dut._fp << 3

    def _flag(self):
        return (int(self.dut.uo_out.value) >> 4) & 1

    async def push(self, w):
        while self._flag():
            await ClockCycles(self.dut.clk, 1)
        for k in (3, 2, 1, 0):
            self._drive((w >> (4 * k)) & 15)
            await ClockCycles(self.dut.clk, self.step)
            self.strobe ^= 1
            self._drive((w >> (4 * k)) & 15)
            await ClockCycles(self.dut.clk, self.step)
        await ClockCycles(self.dut.clk, 2 * self.step)

    async def pop(self, timeout=100000):
        n = 0
        while self._flag():
            await ClockCycles(self.dut.clk, 1)
            n += 1
            assert n < timeout, "fast pop: FIFO stayed empty"
        w = 0
        for _ in range(4):
            w = w << 4 | (int(self.dut.uo_out.value) & 15)
            self.strobe ^= 1
            self._drive(0)
            await ClockCycles(self.dut.clk, 2 * self.step)
        return w


async def fast_mode(host, lane, pop):
    await host.xfer([0x83, FP_ON | (FP_POP if pop else 0) | lane])


ECHO = """
.wrap_target
    pull block
    mov isr, osr
    push block
.wrap
"""


@cocotb.test()
async def test_fastport_push_pop_with_backpressure(dut):
    """Words pushed through the fast port stop at a full FIFO and resume, then pop back out in order."""
    host = await reset(dut)
    fp = FastPort(dut)
    prog = assemble(ECHO)
    await host.load(prog, lane=2)
    await host.cfg(CFG_EXECCTRL, prog.execctrl(), lane=2)
    await host.restart(2)
    await fast_mode(host, 2, pop=False)
    random.seed(99)
    words = [random.randrange(1 << 16) for _ in range(14)]

    async def pusher():
        for w in words:
            await fp.push(w)

    task = cocotb.start_soon(pusher())
    await ClockCycles(dut.clk, 1500)
    assert not task.done(), "the lane is halted, so the pusher must be held off by the full flag"
    assert (int(dut.uo_out.value) >> 4) & 1 == 1, "full flag set with 8 words in the TX FIFO"
    await host.run(2)
    await task
    await ClockCycles(dut.clk, 50)
    await fast_mode(host, 2, pop=True)
    got = [await fp.pop() for _ in words]
    assert got == words, f"first mismatch at {next(i for i in range(len(words)) if got[i] != words[i])}"
    assert (int(dut.uo_out.value) >> 4) & 1 == 1, "empty flag after the last word"
    pat = assemble("""
        set pindirs, 31
        set pins, 21
    park:
        jmp park
    """)
    await host.load(pat, lane=3)
    await host.cfg(CFG_PINCTRL2, 5 << 4, lane=3)
    await host.restart(3)
    await host.run(3)
    await ClockCycles(dut.clk, 20)
    assert int(dut.uo_out.value) & 0x1F != 21, "fast port on: uo_out[4:0] is the port, not the GPIOs"
    await host.xfer([0x83, 0])
    await ClockCycles(dut.clk, 2)
    assert int(dut.uo_out.value) & 0x1F == 21, "fast port off: uo_out mirrors the GPIOs again"


@cocotb.test()
async def test_ethernet_full_size_frame_over_fast_port(dut):
    """A 64-byte frame streamed through the fast port goes out at line rate with no gap, FCS included."""
    host = Host(dut, half=4)
    await reset(dut)
    fp = FastPort(dut)
    await eth_tx_setup(host)
    random.seed(64)
    payload = [random.randrange(256) for _ in range(64)]
    words = [payload[i] | payload[i + 1] << 8 for i in range(0, len(payload), 2)]
    want = manchester_halves(ETH_PREAMBLE + payload + list(eth_fcs(payload)))

    async def capture():
        while pin(dut, 0) == 0:
            await ClockCycles(dut.clk, 1)
        trace = []
        for _ in range(len(want) * 3 + 6):
            trace.append(pin(dut, 0))
            await ClockCycles(dut.clk, 1)
        return trace

    await host.halt(0)
    await host.restart(0)
    await fast_mode(host, 0, pop=False)
    for w in words[:8]:
        await fp.push(w)
    cap = cocotb.start_soon(capture())
    await host.run(0)
    for w in words[8:]:
        await fp.push(w)
    trace = await cap
    got = [0] + [trace[(k - 1) * 3 + 1] for k in range(1, len(want))]
    diff = next((i for i in range(len(want)) if got[i] != want[i]), None)
    assert diff is None, f"first wrong half-bit {diff} (byte {diff // 16 if diff else 0} of {len(want) // 16})"


@cocotb.test()
async def test_ethernet_full_size_frame_rx_over_fast_port(dut):
    """A 64-byte frame received at 10 Mbit/s and drained through the fast port, FCS good."""
    host = Host(dut, half=4)
    await reset(dut)
    set_in(dut, 1, 0)
    fp = FastPort(dut)
    await eth_rx_setup(host, lane=1)
    await fast_mode(host, 1, pop=True)
    random.seed(65)
    payload = [random.randrange(256) for _ in range(64)]
    frame = payload + list(eth_fcs(payload))

    async def drain():
        got = []
        while True:
            w = await fp.pop()
            if w == 0xFFFF:
                break
            got.append(w >> 8)
        return got, (await fp.pop()) << 16 | await fp.pop()

    rx = cocotb.start_soon(drain())
    await man_drive(dut, ETH_PREAMBLE + frame, 100.0)
    got, residue = await rx
    assert got == frame, f"{len(got)} bytes, first diff at {next((i for i in range(min(len(got), len(frame))) if got[i] != frame[i]), None)}"
    assert residue == 0xC704DD7B, f"residue {residue:#010x}"


def crc_bits(bits, width, poly, init):
    c = init
    top = 1 << (width - 1)
    for b in bits:
        fb = bool(c & top) ^ b
        c = ((c << 1) & ((1 << width) - 1)) ^ (poly if fb else 0)
    return c


@cocotb.test()
async def test_crc_on_in_left_partial(dut):
    """in with a left shift feeds the low n bits of the source, most significant first, for any n up to 8."""
    host = await reset(dut)
    prog = assemble("""
        pull block
        mov crc, osr
    .wrap_target
        pull block
        mov x, osr
        in x, 3
        in x, 1
        in x, 7
        mov isr, crc
        push block
    .wrap
    """)
    await host.load(prog)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(in_right=0))
    await host.cfg(CFG_CRCPOLY, 0x1021)
    await host.cfg(CFG_CRCSRC, CRCSRC_IN)
    await host.cfg(CFG_EXECCTRL, prog.execctrl())
    await host.restart()
    await host.run()
    await host.push(0xFFFF)
    crc = 0xFFFF
    for x in (0x0005, 0x00A3, 0x7F6B, 0x0040):
        await host.push(x)
        bits = [(x >> i) & 1 for i in (2, 1, 0)] + [x & 1] + [(x >> i) & 1 for i in range(6, -1, -1)]
        crc = crc_bits(bits, 16, 0x1021, crc)
        got = await host.pop()
        assert got == crc, f"x={x:#06x}: crc {got:#06x}, want {crc:#06x}"
