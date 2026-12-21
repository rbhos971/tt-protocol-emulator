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


# ---------------------------------------------------------------- CAN 2.0A (clock recovery, stuffing, CRC-15, arbitration, ACK)

CAN_CLKDIV, CAN_BIT_NS = 3, 960.0  # 20 ticks of 3 clocks at the 16 ns test clock
LC_RCV = 1 << 15
CAN_POLY = 0x4599


def can_lc(sample):
    return LC_STUFF_CAN | LC_RCV | 20 << 5 | sample << 10


def can_bits(ident, data, rtr=0):
    """SOF through the last data bit, unstuffed."""
    bits = [0] + [(ident >> i) & 1 for i in range(10, -1, -1)] + [rtr, 0, 0]
    bits += [(len(data) >> i) & 1 for i in range(3, -1, -1)]
    for b in data:
        bits += [(b >> i) & 1 for i in range(7, -1, -1)]
    return bits


def can_crc(bits):
    c = crc_bits(bits, 15, CAN_POLY, 0)
    return [(c >> i) & 1 for i in range(14, -1, -1)]


def can_stuff(bits):
    out, run, last = [], 0, None
    for b in bits:
        out.append(b)
        run = run + 1 if b == last else 1
        last = b
        if run == 5:
            out.append(1 - b)
            last, run = 1 - b, 1
    return out


class CanBus:
    """Wired-AND bus: chip TXD = GPIO0 (read back on GPIO0), RXD = GPIO1, plus a reference node."""

    def __init__(self, dut):
        self.dut = dut
        self.tb = 1
        self.log = []
        cocotb.start_soon(self._wire())

    def chip_txd(self):
        oe, out = int(self.dut.uio_oe.value), int(self.dut.uio_out.value)
        return (out & 1) if oe & 1 else 1

    def bus(self):
        return self.chip_txd() & self.tb

    async def _wire(self):
        while True:
            await RisingEdge(self.dut.clk)
            self.dut.uio_in.value = self.chip_txd() | self.bus() << 1

    async def sof(self):
        while self.bus() == 1:
            await RisingEdge(self.dut.clk)

    async def wait_idle(self, bits=11, ns=CAN_BIT_NS):
        n = 0
        while n < bits:
            await Timer(ns, unit="ns")
            n = n + 1 if self.bus() else 0

    async def send(self, ident, data, ns=CAN_BIT_NS, sync=None):
        """Reference transmitter. Returns 'ack', 'noack' or 'lost'."""
        bits = can_bits(ident, data)
        stuffed = can_stuff(bits + can_crc(bits))
        if sync is not None:
            await sync
        for i, b in enumerate(stuffed):
            self.tb = b
            await Timer(round(ns * 0.7, 3), unit="ns")
            if b == 1 and self.bus() == 0 and i < 20:
                self.tb = 1
                return "lost"
            await Timer(round(ns * 0.3, 3), unit="ns")
        self.tb = 1
        await Timer(round(ns * 1.7, 3), unit="ns")
        acked = self.bus() == 0
        await Timer(round(ns * 10.3, 3), unit="ns")
        return "ack" if acked else "noack"

    async def receive(self, ack=True, ns=CAN_BIT_NS):
        """Reference receiver: hard sync on SOF, resync on every edge, destuff, check CRC, ACK."""
        while self.bus() == 1:
            await RisingEdge(self.dut.clk)
        t_edge = cocotb.utils.get_sim_time("ns")
        bits, raw_run, last, need = [], 0, None, None
        prev = 0
        while need is None or len(bits) < need:
            target = t_edge + ns * 0.6
            while cocotb.utils.get_sim_time("ns") < target:
                await RisingEdge(self.dut.clk)
                v = self.bus()
                if v != prev:
                    t_edge = cocotb.utils.get_sim_time("ns")
                    target = t_edge + ns * 0.6
                    prev = v
            b = self.bus()
            t_edge += ns
            if raw_run == 5:
                raw_run, last = 1, b
                continue
            raw_run = raw_run + 1 if b == last else 1
            last = b
            bits.append(b)
            if len(bits) == 19:
                dlc = min(8, int("".join(map(str, bits[15:19])), 2))
                need = 19 + 8 * dlc + 15
        crc_ok = can_crc(bits[:-15]) == bits[-15:]
        await Timer(t_edge - cocotb.utils.get_sim_time("ns") + ns, unit="ns")
        if ack:
            self.tb = 0
        await Timer(ns, unit="ns")
        self.tb = 1
        ident = int("".join(map(str, bits[1:12])), 2)
        dlc = int("".join(map(str, bits[15:19])), 2)
        data = [int("".join(map(str, bits[19 + 8 * k:27 + 8 * k])), 2) for k in range(dlc)]
        return ident, data, crc_ok


async def can_setup(host, tx_lane=1, rx_lane=0):
    if tx_lane is not None:
        prog = fw("can_tx.pe")
        await host.load(prog, lane=tx_lane)
        await host.cfg(CFG_CLKDIV, CAN_CLKDIV, lane=tx_lane)
        await host.cfg(CFG_PINCTRL, pinctrl(out_base=0, set_base=0, in_base=1), lane=tx_lane)
        await host.cfg(CFG_PINCTRL2, 1 | 1 << 4 | 1 << 8 | 1 << 11, lane=tx_lane)
        await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=0, autopull=1, pull_th=15), lane=tx_lane)
        await host.cfg(CFG_LINECTRL, can_lc(14), lane=tx_lane)
        await host.cfg(CFG_CRCPOLY, CAN_POLY << 1, lane=tx_lane)
        await host.cfg(CFG_CRCSRC, CRCSRC_OUT | CRC_APPEND | 15 << 5, lane=tx_lane)
        await host.cfg(CFG_EXECCTRL, prog.execctrl(), lane=tx_lane)
        await host.restart(tx_lane)
        await host.run(tx_lane)
    if rx_lane is not None:
        prog = fw("can_rx.pe")
        await host.load(prog, lane=rx_lane)
        await host.cfg(CFG_CLKDIV, CAN_CLKDIV, lane=rx_lane)
        await host.cfg(CFG_PINCTRL, pinctrl(set_base=0, in_base=1), lane=rx_lane)
        await host.cfg(CFG_PINCTRL2, 1 << 4, lane=rx_lane)
        await host.cfg(CFG_SHIFTCTRL, shiftctrl(in_right=0), lane=rx_lane)
        await host.cfg(CFG_LINECTRL, can_lc(12), lane=rx_lane)
        await host.cfg(CFG_CRCPOLY, CAN_POLY << 1, lane=rx_lane)
        await host.cfg(CFG_CRCSRC, CRCSRC_IN, lane=rx_lane)
        await host.cfg(CFG_EXECCTRL, prog.execctrl(), lane=rx_lane)
        await host.restart(rx_lane)
        await host.run(rx_lane)


async def can_queue(host, ident, data, lane=1):
    bits = can_bits(ident, data)
    d = (15 - len(bits) % 15) % 15
    bits = [0] * d + bits
    await host.halt(lane)
    await host.push(d, lane=lane)
    for i in range(0, len(bits), 15):
        chunk = bits[i:i + 15]
        await host.push(int("".join(map(str, chunk)), 2) << 1, lane=lane)
    await host.run(lane)


async def can_chip_receive(host, lane=0):
    hdr = await host.pop(timeout=20000, lane=lane)
    dlc = await host.pop(timeout=20000, lane=lane)
    data = [await host.pop(timeout=20000, lane=lane) for _ in range(min(dlc, 8))]
    residue = await host.pop(timeout=20000, lane=lane)
    status = await host.pop(timeout=20000, lane=lane)
    return (hdr >> 3) & 0x7FF, dlc, data, residue, status


@cocotb.test()
async def test_can_chip_transmits(dut):
    """The chip sends CAN frames (stuffing and CRC-15 in hardware); the reference node receives and ACKs them."""
    host = await reset(dut)
    bus = CanBus(dut)
    await can_setup(host, rx_lane=None)
    edges = []

    async def watch():
        prev = 1
        while True:
            await RisingEdge(dut.clk)
            v = bus.chip_txd()
            if v != prev:
                edges.append(cocotb.utils.get_sim_time("ns"))
                prev = v

    cocotb.start_soon(watch())
    for ident, data in ((0x123, [0x11, 0x22, 0x33]), (0x7FF, []), (0x000, [0x00] * 8), (0x555, [0xFF, 0x00, 0xAA, 0x55, 0x0F])):
        rx = cocotb.start_soon(bus.receive())
        edges.clear()
        await can_queue(host, ident, data)
        got = await rx
        frame_edges = [t for t in edges if t - edges[0] < CAN_BIT_NS * 120]
        for t in frame_edges:
            k = (t - edges[0]) / CAN_BIT_NS
            assert abs(k - round(k)) * CAN_BIT_NS < 20, f"TXD edge {k:.3f} bits after SOF: off the bit grid"
        assert got == (ident, data, True), f"reference node got {got}"
        assert await host.pop(timeout=20000, lane=1) == 0, "acknowledged"
        await bus.wait_idle()


@cocotb.test()
async def test_can_chip_receives_and_acks(dut):
    """The reference node sends frames at a clock 1.5% off; the chip's receive lane decodes them, checks the CRC and ACKs."""
    host = await reset(dut)
    bus = CanBus(dut)
    await can_setup(host, tx_lane=None)
    random.seed(2001)
    for ns in (CAN_BIT_NS, CAN_BIT_NS * 1.015, CAN_BIT_NS * 0.985):
        ident, data = random.randrange(2048), [random.randrange(256) for _ in range(random.randrange(9))]
        rx = cocotb.start_soon(can_chip_receive(host))
        result = await bus.send(ident, data, ns=ns)
        assert result == "ack", f"bit {ns:.1f} ns: {result}"
        got = await rx
        assert got == (ident, len(data), data, 0, 0), f"bit {ns:.1f} ns: chip got {got}"
        await bus.wait_idle()
    for ident, data in ((0x07F, [0x07, 0x80, 0xF8, 0x7F]), (0x7C1, [0x00, 0x0F, 0xFF, 0xE0])):
        stuffed = can_stuff(can_bits(ident, data) + can_crc(can_bits(ident, data)))
        assert any(stuffed[i:i + 6] in ([0, 0, 0, 0, 0, 1, 1, 1, 1][:6],) for i in range(len(stuffed))), "frame has a stuff bit inside a run"
        rx = cocotb.start_soon(can_chip_receive(host))
        assert await bus.send(ident, data) == "ack"
        assert await rx == (ident, len(data), data, 0, 0), f"long runs: chip got {await rx}"
        await bus.wait_idle()


@cocotb.test()
async def test_can_arbitration(dut):
    """Simultaneous start: the lower identifier wins bit by bit; the loser stops, and the winner's frame arrives intact."""
    host = await reset(dut)
    bus = CanBus(dut)
    await can_setup(host)
    rx_chip = cocotb.start_soon(can_chip_receive(host, lane=0))
    tb = cocotb.start_soon(bus.send(0x2A4, [0x99, 0x01], sync=bus.sof()))
    await can_queue(host, 0x2A5, [0xC3], lane=1)
    result = await tb
    assert result == "ack", f"reference node (lower id) must win: {result}"
    assert await host.pop(timeout=20000, lane=1) & 4, "chip transmitter reports lost arbitration"
    assert await rx_chip == (0x2A4, 2, [0x99, 0x01], 0, 0)
    await bus.wait_idle()
    await host.restart(1)
    await host.run(1)
    rx_tb = cocotb.start_soon(bus.receive())
    await ClockCycles(dut.clk, 10)
    rx_chip = cocotb.start_soon(can_chip_receive(host, lane=0))
    tb = cocotb.start_soon(bus.send(0x101, [0x00], sync=bus.sof()))
    await can_queue(host, 0x100, [0x5A], lane=1)
    lost = await tb
    assert lost == "lost", f"reference node (higher id) must back off: {lost}"
    assert await rx_tb == (0x100, [0x5A], True)
    assert await host.pop(timeout=20000, lane=1) == 0
    assert (await rx_chip)[:4] == (0x100, 1, [0x5A], 0)


@cocotb.test()
async def test_can_errors(dut):
    """No ACK is reported, and a frame with a bad CRC gives a nonzero residue."""
    host = await reset(dut)
    bus = CanBus(dut)
    await can_setup(host, rx_lane=None)
    rx = cocotb.start_soon(bus.receive(ack=False))
    await can_queue(host, 0x321, [0x42])
    await rx
    assert await host.pop(timeout=20000, lane=1) == 0xFFFF, "no ACK"
    await bus.wait_idle()
    host2 = host
    await host2.halt(1)
    await can_setup(host2, tx_lane=None)
    bits = can_bits(0x0F0, [0x12, 0x34])
    crc = can_crc(bits)
    crc[3] ^= 1
    stuffed = can_stuff(bits + crc)
    rx = cocotb.start_soon(can_chip_receive(host2))
    for b in stuffed:
        bus.tb = b
        await Timer(CAN_BIT_NS, unit="ns")
    bus.tb = 1
    await Timer(CAN_BIT_NS * 12, unit="ns")
    got = await rx
    assert got[:3] == (0x0F0, 2, [0x12, 0x34]) and got[3] != 0, f"bad CRC must give a nonzero residue: {got}"



# ---------------------------------------------------------------- inter-lane flags (irq / wait irq)


async def flags(host):
    return (await host.xfer([0x60, 0, 0, 0, 0]))[4]


async def load_run(host, lane, src, pins2=None, pctl=None):
    prog = assemble(src)
    await host.load(prog, lane=lane)
    if pins2 is not None:
        await host.cfg(CFG_PINCTRL2, pins2, lane=lane)
    if pctl is not None:
        await host.cfg(CFG_PINCTRL, pctl, lane=lane)
    await host.cfg(CFG_EXECCTRL, prog.execctrl(), lane=lane)
    await host.restart(lane)
    return prog


@cocotb.test()
async def test_irq_host_set_clear_read(dut):
    """The host sets, clears and reads the eight shared flags; a lane's irq set/clear shows up there too."""
    host = await reset(dut)
    assert await flags(host) == 0
    await host.xfer([0x84, 0xA5])
    assert await flags(host) == 0xA5
    await host.xfer([0x85, 0x21])
    assert await flags(host) == 0x84
    await load_run(host, 1, "irq set 1\nirq clear 7\nirq 3\npark:\njmp park\n")
    await host.run(1)
    await ClockCycles(dut.clk, 20)
    assert await flags(host) == 0x0E, f"flags {await flags(host):#04x}"
    await host.xfer([0x81, 0x0F])
    await host.xfer([0x85, 0xFF])
    for lane in range(4):
        await load_run(host, lane, f"irq set {lane + 4}\npark:\njmp park\n")
    await host.xfer([0x80, 0x0F])
    await ClockCycles(dut.clk, 20)
    assert await flags(host) == 0xF0, f"every lane sets its own flag: {await flags(host):#04x}"


@cocotb.test()
async def test_irq_broadcast_starts_lanes_together(dut):
    """Three lanes wait on one flag; when it is set they all move their pin in the same clock, and the flag is consumed."""
    host = await reset(dut)
    for lane in (1, 2, 3):
        await load_run(host, lane, f"set pindirs, 1\nwait 1 irq 6\nset pins, 1\npark:\njmp park\n",
                       pins2=1 << 4, pctl=pinctrl(set_base=lane))
        await host.run(lane)
    await ClockCycles(dut.clk, 30)
    assert int(dut.uio_out.value) & 0x0E == 0, "nobody moves before the flag"
    await host.xfer([0x84, 0x40])
    seen = None
    for _ in range(40):
        await RisingEdge(dut.clk)
        v = int(dut.uio_out.value) & 0x0E
        if v:
            seen = v
            break
    assert seen == 0x0E, f"all three pins in the same clock, got {seen:#04x}"
    assert await flags(host) & 0x40 == 0, "wait 1 irq consumes the flag"


async def pin_edges(dut, bit, n, limit=4000):
    """Clock numbers of the next n rising edges of uio_out[bit]."""
    edges, last, t = [], int(dut.uio_out.value) >> bit & 1, 0
    while len(edges) < n and t < limit:
        await RisingEdge(dut.clk)
        t += 1
        v = int(dut.uio_out.value) >> bit & 1
        if v and not last:
            edges.append(t)
        last = v
    return edges


@cocotb.test()
async def test_irq_ping_pong(dut):
    """Two lanes hand a token back and forth through flags 0 and 1; lane 0's side-set pin marks every second round trip."""
    host = await reset(dut)
    await load_run(host, 0, """
    .side_set 1
        set pindirs, 1 side 0
    .wrap_target
        irq set 0 side 1
        wait 1 irq 1 side 1
        irq set 0 side 0
        wait 1 irq 1 side 0
    .wrap
    """, pins2=1 << 4, pctl=pinctrl(side_base=0, side_n=1))
    await load_run(host, 1, """
    .wrap_target
        wait 1 irq 0
        nop [2]
        irq set 1
    .wrap
    """)
    await host.xfer([0x80, 0x03])
    e = await pin_edges(dut, 0, 12)
    await host.xfer([0x81, 0x03])
    assert len(e) == 12, f"pin stopped toggling: {e}"
    gaps = {b - a for a, b in zip(e[1:], e[2:])}
    assert gaps == {18}, f"two round trips must take exactly 18 clocks (2 clocks per flag hop, 9 per round trip), got {gaps}"
    assert await flags(host) & 0xFC == 0, "no stray flags"


@cocotb.test()
async def test_irq_consumed_once(dut):
    """wait 1 irq consumes the flag: the lane's own delayed copy must not let it pass a second time."""
    host = await reset(dut)
    await load_run(host, 0, """
        set pins, 0
        set pindirs, 1
        irq set 2
        wait 1 irq 2
        wait 1 irq 2
        set pins, 1
    stop:
        jmp stop
    """, pins2=1 << 4, pctl=pinctrl(set_base=0))
    await host.xfer([0x80, 0x01])
    await ClockCycles(dut.clk, 60)
    assert int(dut.uio_out.value) & 1 == 0, "back-to-back second wait must block"
    assert await flags(host) & 0x04 == 0, "flag consumed"
    await host.xfer([0x84, 0x04])
    await ClockCycles(dut.clk, 20)
    assert int(dut.uio_out.value) & 1 == 1, "host set releases it"
    assert await flags(host) & 0x04 == 0


@cocotb.test()
async def test_irq_wait_0_and_no_clear(dut):
    """wait 0 irq waits for a clear and leaves the flag alone; wait 1 irq stalls while the flag is clear."""
    host = await reset(dut)
    await host.xfer([0x84, 0x08])
    await load_run(host, 2, "set pindirs, 1\nwait 0 irq 3\nset pins, 1\nwait 1 irq 2\nset pins, 0\npark:\njmp park\n",
                   pins2=1 << 4, pctl=pinctrl(set_base=4))
    await host.run(2)
    await ClockCycles(dut.clk, 30)
    assert pin(dut, 4) == 0, "flag 3 is still set"
    await host.xfer([0x85, 0x08])
    await ClockCycles(dut.clk, 10)
    assert pin(dut, 4) == 1, "released by the clear"
    await ClockCycles(dut.clk, 30)
    assert pin(dut, 4) == 1, "flag 2 not set yet"
    await host.xfer([0x84, 0x04])
    await ClockCycles(dut.clk, 10)
    assert pin(dut, 4) == 0
    assert await flags(host) == 0


# ---------------------------------------------------------------- device emulation: I2C target


class EepromModel:
    """Host side of i2c_target.pe: a 24C02-style EEPROM at one address, served from the lane's FIFOs."""

    def __init__(self, host, lane, addr=0x50):
        self.host, self.lane, self.addr = host, lane, addr
        self.mem = [0xFF] * 256
        self.ptr = 0
        self.events = []
        self.first = False

    async def run(self):
        while True:
            w = await self.host.pop(timeout=10**7, lane=self.lane)
            self.events.append(w)
            if w & 0x100 and w < 0x200:
                byte = w & 0xFF
                if byte >> 1 != self.addr:
                    await self.host.push(2, lane=self.lane)
                elif byte & 1:
                    await self.host.push(1, lane=self.lane)
                else:
                    self.first = True
                    await self.host.push(0, lane=self.lane)
            elif w == 0x300:
                await self.host.push(self.mem[self.ptr] << 8, lane=self.lane)
                self.ptr = (self.ptr + 1) & 0xFF
            elif w < 0x100:
                if self.first:
                    self.ptr, self.first = w, False
                else:
                    self.mem[self.ptr] = w
                    self.ptr = (self.ptr + 1) & 0xFF


async def i2c_loopback(dut):
    host = await reset(dut)

    async def bus():
        while True:
            await RisingEdge(dut.clk)
            oe = int(dut.uio_oe.value)
            dut.uio_in.value = (0 if oe & 0x40 else 0x40) | (0 if oe & 0x80 else 0x80)

    cocotb.start_soon(bus())
    ctrl = fw("i2c_controller.pe")
    await host.load(ctrl, lane=0)
    await host.cfg(CFG_CLKDIV, 15, lane=0)
    await host.cfg(CFG_PINCTRL, pinctrl(out_base=6, set_base=7, in_base=6), lane=0)
    await host.cfg(CFG_PINCTRL2, 1 | 1 << 4, lane=0)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=0, in_right=0), lane=0)
    await host.cfg(CFG_EXECCTRL, ctrl.execctrl(), lane=0)
    tgt = fw("i2c_target.pe")
    await host.load(tgt, lane=1)
    await host.cfg(CFG_CLKDIV, 1, lane=1)
    await host.cfg(CFG_PINCTRL, pinctrl(out_base=6, set_base=7, in_base=6), lane=1)
    await host.cfg(CFG_PINCTRL2, 1 | 1 << 4 | 7 << 8, lane=1)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=0, in_right=0, pull_th=8), lane=1)
    await host.cfg(CFG_EXECCTRL, tgt.execctrl(), lane=1)
    await host.restart(0)
    await host.restart(1)
    await host.xfer([0x80, 0x03])
    eeprom = EepromModel(host, 1)
    cocotb.start_soon(eeprom.run())
    return host, eeprom, I2CController(host, ctrl, 15, lane=0)


@cocotb.test()
async def test_i2c_target_eeprom(dut):
    """The chip emulates an I2C EEPROM on one lane and drives it from its own I2C controller lane: write, repeated-start read."""
    host, eeprom, i2c = await i2c_loopback(dut)
    data = [0xDE, 0xAD, 0xBE, 0xEF]
    acks = await i2c.write_regs(0x50, 0x20, data)
    assert acks == [0] * 6, f"acks {acks}"
    assert eeprom.mem[0x20:0x24] == data
    acks, got = await i2c.read_regs(0x50, 0x21, 3)
    assert acks == [0, 0, 0] and got == data[1:], f"acks {acks}, read {[hex(b) for b in got]}"
    for _ in range(200):
        if eeprom.events.count(0x200) == 2:
            break
        await ClockCycles(dut.clk, 100)
    assert eeprom.events.count(0x200) == 2, f"two STOPs seen, events {[hex(e) for e in eeprom.events]}"


@cocotb.test()
async def test_i2c_target_nack_and_recovery(dut):
    """A wrong address is NACKed; the target then answers the next transaction normally."""
    host, eeprom, i2c = await i2c_loopback(dut)
    await i2c.start()
    assert await i2c.write(0x51 << 1) == 1, "wrong address must be NACKed"
    await i2c.stop()
    acks = await i2c.write_regs(0x50, 0x00, [0x5A])
    assert acks == [0, 0, 0] and eeprom.mem[0] == 0x5A


# ---------------------------------------------------------------- device emulation: SPI target


class SpiCtrlTB:
    """Testbench SPI controller, mode 0: MOSI = GPIO5, SCK = GPIO6, CS = GPIO7, MISO = GPIO4."""

    def __init__(self, dut, half=30):
        self.dut, self.half = dut, half
        self.v = 0x80
        dut.uio_in.value = self.v

    def _set(self, bit, val):
        self.v = (self.v & ~(1 << bit)) | (val << bit)
        self.dut.uio_in.value = self.v

    async def xfer(self, data):
        self._set(7, 0)
        await ClockCycles(self.dut.clk, self.half)
        got = []
        for b in data:
            r = 0
            for i in range(7, -1, -1):
                self._set(5, (b >> i) & 1)
                await ClockCycles(self.dut.clk, self.half)
                self._set(6, 1)
                r = r << 1 | ((int(self.dut.uio_out.value) >> 4) & 1)
                await ClockCycles(self.dut.clk, self.half)
                self._set(6, 0)
            got.append(r)
        await ClockCycles(self.dut.clk, self.half)
        self._set(7, 1)
        await ClockCycles(self.dut.clk, 4 * self.half)
        return got


@cocotb.test()
async def test_spi_target(dut):
    """The chip as an SPI peripheral: received bytes framed by CS, replies from the FIFO, 0xFF when empty, MISO released."""
    host = await reset(dut)
    spi = SpiCtrlTB(dut)
    prog = fw("spi_target.pe")
    await host.load(prog, lane=2)
    await host.cfg(CFG_CLKDIV, 1, lane=2)
    await host.cfg(CFG_PINCTRL, pinctrl(out_base=4, set_base=4, in_base=5), lane=2)
    await host.cfg(CFG_PINCTRL2, 1 | 1 << 4, lane=2)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=0, in_right=0, autopush=1, push_th=8, pull_th=8), lane=2)
    await host.cfg(CFG_EXECCTRL, prog.execctrl(), lane=2)
    await host.restart(2)
    await host.run(2)
    await ClockCycles(dut.clk, 50)
    assert int(dut.uio_oe.value) & 0x10 == 0, "MISO released while CS is high"
    random.seed(5)
    for n_reply, n_bytes in ((3, 3), (2, 4), (0, 2)):
        reply = [random.randrange(256) for _ in range(n_reply)]
        sent = [random.randrange(256) for _ in range(n_bytes)]
        for r in reply:
            await host.push(r << 8, lane=2)
        got_miso = await spi.xfer(sent)
        assert got_miso == reply + [0xFF] * (n_bytes - n_reply), f"MISO {[hex(b) for b in got_miso]}"
        got = [await host.pop(timeout=5000, lane=2) for _ in range(n_bytes + 1)]
        assert got == sent + [0x100], f"received {[hex(w) for w in got]}"
        assert int(dut.uio_oe.value) & 0x10 == 0, "MISO released after CS"


# ---------------------------------------------------------------- more protocols: WS2812, UART RX / MIDI, DMX512, IR, 1-Wire, logic analyzer


async def edges_on(dut, pinno, n_clocks, getter=None):
    """Record (clock, level) at every change of a pin for n_clocks."""
    get = getter or (lambda: pin(dut, pinno))
    out, prev = [], get()
    for t in range(n_clocks):
        await RisingEdge(dut.clk)
        v = get()
        if v != prev:
            out.append((t, v))
            prev = v
    return out


@cocotb.test()
async def test_ws2812(dut):
    """NeoPixel waveform: 0 = 5 ticks high, 1 = 10 ticks high, 15 ticks per bit, then low to latch."""
    host = await reset(dut)
    prog = fw("ws2812.pe")
    await host.load(prog)
    await host.cfg(CFG_CLKDIV, 5)
    await host.cfg(CFG_PINCTRL, pinctrl(set_base=0, side_base=0, side_n=1))
    await host.cfg(CFG_PINCTRL2, 1 << 4)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=0, autopull=1, pull_th=8))
    await host.cfg(CFG_EXECCTRL, prog.execctrl())
    await host.restart()
    colours = [0x12, 0xFF, 0x00, 0xA5, 0x3C, 0x81]
    for c in colours[:6]:
        await host.push(c << 8)
    rec = cocotb.start_soon(edges_on(dut, 0, 75 * 50))
    await host.run()
    ev = await rec
    rises = [t for t, v in ev if v == 1]
    falls = [t for t, v in ev if v == 0]
    bits = []
    for r in rises:
        f = next(t for t in falls if t > r)
        bits.append({25: 0, 50: 1}.get(f - r, f"bad high {f - r}"))
    want = [(c >> i) & 1 for c in colours for i in range(7, -1, -1)]
    assert bits == want, f"bits {bits}"
    assert all(b - a == 75 for a, b in zip(rises, rises[1:])), "1.25 us per bit, no gaps between bytes"
    assert pin(dut, 0) == 0, "line low after the data (latch)"


async def uart_drive(dut, pinmask, byte, bit_clks, stop=1):
    bits = [0] + [(byte >> i) & 1 for i in range(8)] + [stop]
    for b in bits:
        set_in(dut, pinmask, pinmask if b else 0)
        await ClockCycles(dut.clk, bit_clks)
    set_in(dut, pinmask, pinmask)


@cocotb.test()
async def test_uart_rx_midi(dut):
    """UART receive at MIDI speed (31250 baud): a note-on message arrives; a byte with a bad stop bit is dropped."""
    host = await reset(dut)
    set_in(dut, 1, 1)
    prog = fw("uart_rx.pe")
    clkdiv = 250
    await host.load(prog)
    await host.cfg(CFG_CLKDIV, clkdiv)
    await host.cfg(CFG_PINCTRL, pinctrl(in_base=0))
    await host.cfg(CFG_PINCTRL2, 0 << 8)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(in_right=1))
    await host.cfg(CFG_EXECCTRL, prog.execctrl())
    await host.restart()
    await host.run()
    await ClockCycles(dut.clk, 100)
    for b in (0x90, 0x3C):
        await uart_drive(dut, 1, b, clkdiv * 8)
    await uart_drive(dut, 1, 0x55, clkdiv * 8, stop=0)
    await ClockCycles(dut.clk, clkdiv * 16)
    await uart_drive(dut, 1, 0x64, clkdiv * 8)
    got = [(await host.pop(timeout=5000)) >> 8 for _ in range(3)]
    assert got == [0x90, 0x3C, 0x64], f"got {[hex(b) for b in got]}"
    assert (await host.status()) & ST_RXE, "the framing-error byte was dropped"


@cocotb.test()
async def test_dmx512(dut):
    """DMX512 packet: break >= 88 us, mark-after-break >= 8 us, then the start code and slots as 8N2 at 250 kbaud."""
    host = await reset(dut)
    prog = fw("dmx512_tx.pe")
    clkdiv = 31
    await host.load(prog)
    await host.cfg(CFG_CLKDIV, clkdiv)
    await host.cfg(CFG_PINCTRL, pinctrl(out_base=0, set_base=0))
    await host.cfg(CFG_PINCTRL2, 1 | 1 << 4)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=1))
    await host.cfg(CFG_EXECCTRL, prog.execctrl())
    await host.restart()
    slots = [0x00, 0xFF, 0x80, 0x01, 0x7E]
    words = [slots[0] << 1 | 1] + [s << 1 for s in slots[1:]]
    for w in words:
        await host.push(w)
    rec = cocotb.start_soon(edges_on(dut, 0, 40000))
    await host.run()
    ev = await rec
    bit = clkdiv * 8
    t_brk = ev[0][0] if ev[0][1] == 0 else ev[1][0]
    i = [k for k, (t, v) in enumerate(ev) if t == t_brk][0]
    brk = ev[i + 1][0] - t_brk
    mab = ev[i + 2][0] - ev[i + 1][0]
    assert brk * 16e-9 >= 88e-6 and mab * 16e-9 >= 8e-6, f"break {brk * 16e-3:.1f} us, MAB {mab * 16e-3:.1f} us"

    def level(t):
        lv = 1
        for tt, v in ev:
            if tt > t:
                break
            lv = v
        return lv

    t = ev[i + 2][0]
    got = []
    for _ in slots:
        while level(t) == 1:
            t += 1
        byte = sum(level(t + bit // 2 + bit * (k + 1)) << k for k in range(8))
        assert level(t + bit // 2 + bit * 9) == 1 and level(t + bit // 2 + bit * 10) == 1, "two stop bits"
        got.append(byte)
        t += bit * 11 - bit // 2
    assert got == slots, f"slots {[hex(b) for b in got]}"


def nec_words(addr, cmd, cyc):
    def mark(n):
        return (n - 1) << 1 | 1

    def space(n):
        return (n - 1) << 1

    data = [addr, addr ^ 0xFF, cmd, cmd ^ 0xFF]
    w = [mark(16 * cyc), space(8 * cyc)]
    for b in data:
        for i in range(8):
            w += [mark(cyc), space(3 * cyc if (b >> i) & 1 else cyc)]
    return w + [mark(cyc), space(cyc)]


def nec_decode(units):
    """units: alternating mark/space lengths; returns (addr, cmd) or raises."""
    m0, s0 = units[0], units[1]
    unit = m0 / 16
    assert abs(s0 / unit - 8) < 1, f"leader space {s0 / unit:.1f} units"
    bits = []
    for k in range(32):
        m, s = units[2 + 2 * k], units[3 + 2 * k]
        assert abs(m / unit - 1) < 0.3, f"bit {k} mark {m / unit:.2f}"
        bits.append(1 if s / unit > 2 else 0)
    by = [sum(bits[8 * j + i] << i for i in range(8)) for j in range(4)]
    assert by[0] ^ by[1] == 0xFF and by[2] ^ by[3] == 0xFF, f"NEC check bytes {by}"
    return by[0], by[2]


@cocotb.test()
async def test_ir_nec_tx_rx(dut):
    """NEC remote code (at 10x speed): the TX lane sends a 38 kHz-style carrier, a demodulator model makes the
    receiver's envelope, the RX lane measures marks and spaces, and the host decodes address and command."""
    host = await reset(dut)
    set_in(dut, 4, 4)
    tx = fw("ir_tx.pe")
    await host.load(tx, lane=0)
    await host.cfg(CFG_CLKDIV, 41, lane=0)
    await host.cfg(CFG_PINCTRL, pinctrl(set_base=1), lane=0)
    await host.cfg(CFG_PINCTRL2, 1 << 4, lane=0)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=1), lane=0)
    await host.cfg(CFG_EXECCTRL, tx.execctrl(), lane=0)
    rx = fw("ir_rx.pe")
    await host.load(rx, lane=1)
    await host.cfg(CFG_CLKDIV, 40, lane=1)
    await host.cfg(CFG_PINCTRL, pinctrl(in_base=2), lane=1)
    await host.cfg(CFG_PINCTRL2, 2 << 8, lane=1)
    await host.cfg(CFG_EXECCTRL, rx.execctrl(), lane=1)
    await host.restart(1)
    await host.run(1)

    async def demod():
        last_edge = -10**9
        t = 0
        prev = 0
        while True:
            await RisingEdge(dut.clk)
            t += 1
            oe = int(dut.uio_oe.value) & 2
            v = (int(dut.uio_out.value) >> 1) & 1 if oe else 0
            if v and not prev:
                last_edge = t
            prev = v
            set_in(dut, 4, 0 if t - last_edge < 41 * 4 * 3 else 4)

    cocotb.start_soon(demod())
    await host.restart(0)
    words = nec_words(0x00, 0x45, 21)
    await host.run(0)
    units = []

    async def collect():
        while len(units) < 67:
            units.append(await host.pop(timeout=200000, lane=1))

    col = cocotb.start_soon(collect())
    for w in words:
        await host.push(w, lane=0)
    await col
    assert nec_decode(units) == (0x00, 0x45), f"units {units[:6]}..."


def crc8_maxim(data):
    c = 0
    for b in data:
        for _ in range(8):
            mix = (c ^ b) & 1
            c >>= 1
            if mix:
                c ^= 0x8C
            b >>= 1
    return c


class OneWireDevice:
    """1-Wire device model on GPIO0: presence after reset, Read ROM (0x33) returns its 64-bit ROM."""

    US = 62.5

    def __init__(self, dut):
        self.dut = dut
        body = [0x28, 0x01, 0x02, 0x03, 0x04, 0x05, 0x06]
        self.rom = body + [crc8_maxim(body)]
        self.pull = False
        self.rx_bits, self.tx_bits = [], []
        self.resets = 0
        cocotb.start_soon(self._wire())
        cocotb.start_soon(self._run())

    def chip_low(self):
        return int(self.dut.uio_oe.value) & 1

    def bus(self):
        return 0 if (self.chip_low() or self.pull) else 1

    async def _wire(self):
        while True:
            await RisingEdge(self.dut.clk)
            set_in(self.dut, 1, self.bus())

    async def _run(self):
        while True:
            while self.bus() == 1:
                await RisingEdge(self.dut.clk)
            if self.tx_bits and self.tx_bits[0] == 0:
                self.tx_bits.pop(0)
                self.pull = True
                await ClockCycles(self.dut.clk, int(30 * self.US))
                self.pull = False
                while self.chip_low():
                    await RisingEdge(self.dut.clk)
                continue
            if self.tx_bits:
                self.tx_bits.pop(0)
            n = 0
            while self.chip_low():
                await RisingEdge(self.dut.clk)
                n += 1
            if n > 400 * self.US:
                self.resets += 1
                self.rx_bits, self.tx_bits = [], []
                await ClockCycles(self.dut.clk, int(30 * self.US))
                self.pull = True
                await ClockCycles(self.dut.clk, int(120 * self.US))
                self.pull = False
            elif not self.tx_bits:
                self.rx_bits.append(1 if n < 15 * self.US else 0)
                if len(self.rx_bits) == 8:
                    cmd = sum(b << i for i, b in enumerate(self.rx_bits))
                    self.rx_bits = []
                    if cmd == 0x33:
                        self.tx_bits = [(b >> i) & 1 for b in self.rom for i in range(8)]


@cocotb.test()
async def test_onewire_read_rom(dut):
    """1-Wire: reset and presence, Read ROM command, the device's 64-bit ROM read back with a valid CRC-8."""
    host = await reset(dut)
    dev = OneWireDevice(dut)
    prog = fw("onewire.pe")
    await host.load(prog)
    await host.cfg(CFG_CLKDIV, 62)
    await host.cfg(CFG_PINCTRL, pinctrl(out_base=0, set_base=0, in_base=0))
    await host.cfg(CFG_PINCTRL2, 1 | 1 << 4)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=1, in_right=1))
    await host.cfg(CFG_EXECCTRL, prog.execctrl())
    await host.restart()
    await host.run()
    lab = prog.labels
    await host.push(lab["reset"])
    pres = await host.pop(timeout=50000)
    assert pres & 0x8000 == 0, "device presence"
    await host.push(0x33 << 8 | lab["write"])
    rom = []
    for _ in range(8):
        await host.push(lab["read"])
        rom.append((await host.pop(timeout=50000)) >> 8)
    assert rom == dev.rom and crc8_maxim(rom[:7]) == rom[7], f"ROM {[hex(b) for b in rom]}"


@cocotb.test()
async def test_logic_analyzer(dut):
    """Logic analyzer: after a rising edge on the trigger pin, 16 consecutive samples of 8 pins land in the FIFO."""
    host = await reset(dut)
    prog = fw("logic_analyzer.pe")
    await host.load(prog, lane=3)
    await host.cfg(CFG_CLKDIV, 4, lane=3)
    await host.cfg(CFG_PINCTRL, pinctrl(in_base=0), lane=3)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(in_right=0, autopush=1, push_th=16), lane=3)
    await host.cfg(CFG_EXECCTRL, prog.execctrl(), lane=3)
    await host.restart(3)
    dut.uio_in.value = 0
    await host.run(3)
    await ClockCycles(dut.clk, 40)
    patterns = [0x01, 0x83, 0x45, 0xC7, 0x29, 0xEB, 0x6D, 0xFF, 0x11, 0x33]
    for p in patterns:
        dut.uio_in.value = p
        await ClockCycles(dut.clk, 8)
    words = [await host.pop(lane=3) for _ in range(8)]
    samples = [s for w in words for s in (w >> 8, w & 0xFF)]
    dedup = [s for k, s in enumerate(samples) if k == 0 or s != samples[k - 1]]
    assert all(c == 2 for c in [samples.count(p) for p in dedup[1:-1]]), f"each 8-clock pattern sampled twice: {[hex(s) for s in samples]}"
    assert dedup == patterns[:len(dedup)], f"samples {[hex(s) for s in samples]}"


# ---------------------------------------------------------------- full-speed USB (12 Mbit/s, 5 clocks per bit)

FS_BIT = 5


def usb_crc_start(header_bytes, target=0xFFFF, poly=0x8005):
    """CRC value to load before SYNC and PID so that the register reads `target` after them."""
    c = target
    for b in reversed(byte_bits(header_bytes, True)):
        fb = c & 1
        x = c ^ (poly if fb else 0)
        c = (x >> 1) | ((fb ^ b) << 15)
    return c


async def usb_fs_tx_setup(host, lane=0):
    prog = fw("usb_fs_tx.pe")
    await host.load(prog, lane=lane)
    await host.cfg(CFG_CLKDIV, 1, lane=lane)
    await host.cfg(CFG_PINCTRL, pinctrl(out_base=0, set_base=0), lane=lane)
    await host.cfg(CFG_PINCTRL2, 1 | 2 << 4, lane=lane)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=1, autopull=1, pull_th=8), lane=lane)
    await host.cfg(CFG_LINECTRL, LC_NRZI | LC_DIFF | LC_STUFF_USB, lane=lane)
    await host.cfg(CFG_CRCPOLY, 0x8005, lane=lane)
    await host.cfg(CFG_EXECCTRL, prog.execctrl(), lane=lane)
    return prog


async def usb_fs_send(host, pid, data=None, lane=0):
    await host.cfg(CFG_CRCSRC, (CRCSRC_OUT | CRC_APPEND | CRC_APPEND_INV | 16 << 5) if data is not None else 0, lane=lane)
    await host.halt(lane)
    await host.restart(lane)
    words = [usb_crc_start([0x80, pid]), 0x80, pid] + list(data or [])
    for w in words[:8]:
        await host.push(w, lane=lane)
    await host.run(lane)
    for w in words[8:]:
        await host.push(w, lane=lane)


@cocotb.test()
async def test_usb_fs_tx(dut):
    """Full-speed packets at 5 clocks per bit: DATA with the hardware CRC16, a zero-length DATA1, and an ACK."""
    assert crc_register_after(byte_bits([0x80, PID_DATA0], True), init=usb_crc_start([0x80, PID_DATA0])) == 0xFFFF
    host = Host(dut, half=4)
    await reset(dut)
    await usb_fs_tx_setup(host)
    for pid, data in ((PID_DATA0, [0x01, 0x02, 0xFF, 0xFF, 0x80]), (PID_DATA1, []), (PID_ACK, None)):
        line = usb_line(pid, data)
        cap = cocotb.start_soon(capture_usb(dut, len(line), bit=FS_BIT))
        await usb_fs_send(host, pid, data)
        check_usb_trace(await cap, line, bit=FS_BIT)


async def usb_fs_rx_setup(host, lane=0):
    prog = fw("usb_fs_rx.pe")
    await host.load(prog, lane=lane)
    await host.cfg(CFG_CLKDIV, 1, lane=lane)
    await host.cfg(CFG_PINCTRL, pinctrl(in_base=0), lane=lane)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(in_right=1, autopush=1, push_th=8), lane=lane)
    await host.cfg(CFG_LINECTRL, LC_NRZI | LC_DIFF | LC_STUFF_USB | LC_RCV | FS_BIT << 5 | 1 << 10, lane=lane)
    await host.cfg(CFG_CRCPOLY, 0x8005, lane=lane)
    await host.cfg(CFG_CRCSRC, CRCSRC_IN, lane=lane)
    await host.cfg(CFG_EXECCTRL, prog.execctrl(), lane=lane)
    await host.restart(lane)
    await host.run(lane)


async def usb_drive_schedule(dut, pid, data, sched):
    line = usb_line(pid, data)
    levels = [(lvl, 1 - lvl) for lvl in line] + [(0, 0), (0, 0), (1, 0)]
    for k, (dp, dm) in enumerate(levels):
        set_in(dut, 3, dp | dm << 1)
        await ClockCycles(dut.clk, sched[k % len(sched)])


@cocotb.test()
async def test_usb_fs_rx(dut):
    """Full-speed receive with clock recovery: exact rate, and a sender 0.8% slow or fast (one bit a clock long or short in
    25; USB allows 0.25%), resynchronising on every edge; CRC residue 0x800D.
    (Packets fit the 8-word FIFO: the simulated SPI host cannot drain 12 Mbit/s; longer packets need the fast port.)"""
    host = Host(dut, half=4)
    await reset(dut)
    set_in(dut, 3, 1)
    await usb_fs_rx_setup(host)
    for sched in ([5], [5] * 12 + [6] + [5] * 12, [5] * 12 + [4] + [5] * 12):
        for pid, data in ((PID_DATA0, [0x7E, 0xFF, 0x3F]), (PID_ACK, None), (PID_DATA1, [0xA5])):
            rx = cocotb.start_soon(usb_receive(host))
            await usb_drive_schedule(dut, pid, data, sched)
            got, crc = await rx
            assert got == usb_packet_bytes(pid, data), f"bits {sched}: received {[hex(b) for b in got]}"
            if data is not None:
                assert crc == 0x800D, f"bits {sched}: CRC residue {crc:#06x}"
            await ClockCycles(dut.clk, 40)
    assert not (await host.status()) & ST_STUFF_ERR



class SwdTarget:
    """ARM SWD target (ADIv5 DP) on SWDIO = GPIO0 (pulled up), SWCLK = GPIO1. It samples on SWCLK rising
    edges and changes SWDIO right after them. Line reset = 50+ ones; packets need start/stop/park and
    parity right, else it locks out until the next line reset. DP: IDCODE, CTRL/STAT, SELECT, RDBUFF.
    AP reads answer WAIT once, then OK."""

    IDCODE = 0x0BC11477

    def __init__(self, dut):
        self.dut = dut
        self.drive = None          # None = released, else the bit it drives
        self.ones = 0
        self.state = "lockout"
        self.bits = []
        self.queue = []
        self.after = None
        self.ctrl = 0
        self.select = 0
        self.ap = {(0xF, 0xC): 0x04770031, (0x0, 0x4): 0x20000000}
        self.ap_waits = 1
        self.log = []
        self.errors = []
        self.last_clk = 0
        cocotb.start_soon(self._run())

    def bus(self):
        oe, out = int(self.dut.uio_oe.value), int(self.dut.uio_out.value)
        if oe & 1:
            if self.drive is not None:
                self.errors.append("contention")
            return out & 1
        return 1 if self.drive is None else self.drive

    async def _run(self):
        while True:
            await RisingEdge(self.dut.clk)
            set_in(self.dut, 1, self.bus())
            clk = (int(self.dut.uio_out.value) >> 1) & (int(self.dut.uio_oe.value) >> 1) & 1
            if clk and not self.last_clk:
                self.edge(self.bus(), int(self.dut.uio_oe.value) & 1)
            self.last_clk = clk

    def respond(self, ack, data=None):
        bits = [ack & 1, ack >> 1 & 1, ack >> 2 & 1]
        if data is not None:
            bits += [(data >> i) & 1 for i in range(32)] + [bin(data).count("1") & 1]
        self.queue = bits + [None]

    def edge(self, b, host_drives):
        if self.queue:
            self.drive = self.queue.pop(0)
            if not self.queue and self.after:
                self.state, self.after, self.bits = self.after, None, []
            return
        if not host_drives:
            return
        self.ones = self.ones + 1 if b else 0
        if self.ones >= 50:
            self.state, self.bits = "reset", []
            return
        if self.state == "reset" and b == 0:
            self.state = "idle"
        elif self.state == "idle" and b == 1:
            self.state, self.bits = "req", [1]
        elif self.state == "req":
            self.bits.append(b)
            if len(self.bits) == 8:
                self.request(self.bits)
        elif self.state == "wdata":
            self.bits.append(b)
            if len(self.bits) == 33:
                v = sum(x << i for i, x in enumerate(self.bits[:32]))
                if (bin(v).count("1") & 1) != self.bits[32]:
                    self.errors.append("write parity")
                self.write(self.pending, v)
                self.state = "idle"

    def request(self, r):
        start, apndp, rnw, a2, a3, par, stop, park = r
        if stop != 0 or park != 1 or par != (apndp ^ rnw ^ a2 ^ a3):
            self.errors.append(f"bad request {r}")
            self.state = "lockout"
            return
        addr = a2 << 2 | a3 << 3
        self.log.append(("AP" if apndp else "DP", "R" if rnw else "W", addr))
        self.state = "busy"
        if apndp and self.ap_waits:
            self.ap_waits -= 1
            self.respond(2)
            self.after = "idle"
        elif rnw:
            self.respond(1, self.read(apndp, addr))
            self.after = "idle"
        else:
            self.pending = (apndp, addr)
            self.respond(1)
            self.after = "wdata"

    def read(self, ap, addr):
        if ap:
            return self.ap.get((self.select >> 4 & 0xF, addr), 0)
        if addr == 0:
            return self.IDCODE
        if addr == 4:
            acks = (self.ctrl << 1) & 0xA0000000          # CxxxPWRUPREQ (30, 28) -> CxxxPWRUPACK (31, 29)
            return self.ctrl | acks
        return 0

    def write(self, dst, v):
        ap, addr = dst
        self.log.append(("AP" if ap else "DP", "W", addr, v))
        if not ap and addr == 4:
            self.ctrl = v
        elif not ap and addr == 8:
            self.select = v


def swd_request(ap, rnw, addr):
    a2, a3 = addr >> 2 & 1, addr >> 3 & 1
    bits = [1, ap, rnw, a2, a3, ap ^ rnw ^ a2 ^ a3, 0, 1]
    return sum(b << i for i, b in enumerate(bits))


class SwdHost:
    def __init__(self, host, lab):
        self.host, self.lab = host, lab

    async def raw(self, bits):
        await self.host.push(self.lab["raw"] | (len(bits) - 1) << 8)
        for i in range(0, len(bits), 16):
            await self.host.push(sum(b << j for j, b in enumerate(bits[i:i + 16])))

    async def transfer(self, ap, rnw, addr, data=None, retries=4):
        for _ in range(retries):
            await self.host.push(self.lab["req"] | swd_request(ap, rnw, addr) << 8)
            ack = (await self.host.pop(timeout=4000)) >> 13
            if ack == 1:
                break
            await self.host.push(self.lab["own"])
            await self.raw([0] * 8)
        else:
            raise AssertionError(f"no OK ack (last {ack})")
        if rnw:
            await self.host.push(self.lab["rdata"])
            lo = await self.host.pop(timeout=4000)
            hi = await self.host.pop(timeout=4000)
            par = (await self.host.pop(timeout=4000)) >> 15
            v = lo | hi << 16
            assert par == bin(v).count("1") & 1, "read parity"
        else:
            await self.host.push(self.lab["wdata"])
            for w in (data & 0xFFFF, data >> 16, bin(data).count("1") & 1):
                await self.host.push(w)
            v = None
        await self.raw([0] * 8)
        return v


@cocotb.test()
async def test_swd_debug_port(dut):
    """SWD host firmware against an ADIv5 target model: line reset, IDCODE, power-up via CTRL/STAT,
    SELECT, and an AP read that answers WAIT once before OK."""
    host = await reset(dut)
    t = SwdTarget(dut)
    prog = fw("swd.pe")
    await host.load(prog)
    await host.cfg(CFG_CLKDIV, 8)
    await host.cfg(CFG_PINCTRL, pinctrl(out_base=0, set_base=0, in_base=0, side_base=1, side_n=1))
    await host.cfg(CFG_PINCTRL2, 1 | 2 << 4)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=1, in_right=1, autopull=1, pull_th=16))
    await host.cfg(CFG_EXECCTRL, prog.execctrl())
    await host.run()
    swd = SwdHost(host, prog.labels)
    await swd.raw([1] * 56 + [0] * 8)
    await ClockCycles(dut.clk, 64 * 16 + 100)
    assert t.state == "idle", f"line reset seen ({t.state})"
    assert await swd.transfer(0, 1, 0x0) == SwdTarget.IDCODE
    await swd.transfer(0, 0, 0x4, 0x50000000)
    assert await swd.transfer(0, 1, 0x4) == 0xF0000000, "power-up acks"
    await swd.transfer(0, 0, 0x8, 0x000000F0)
    assert await swd.transfer(1, 1, 0xC) == 0x04770031, "AP IDR after one WAIT"
    assert t.ap_waits == 0
    assert not t.errors, t.errors
    assert ("DP", "W", 4, 0x50000000) in t.log and ("DP", "W", 8, 0xF0) in t.log


class JtagTap:
    """IEEE 1149.1 TAP on TCK = GPIO2, TMS = GPIO1, TDI = GPIO0, TDO = GPIO3 (driven only in Shift states,
    else pulled up). 4-bit IR: IDCODE (1, selected by reset), USER (8, a 32-bit read/write register), BYPASS (F)."""

    IDCODE = 0x4BA00477
    NEXT = {"TLR": ("RTI", "TLR"), "RTI": ("RTI", "SDS"), "SDS": ("CDR", "SIS"), "CDR": ("SDR", "E1D"),
            "SDR": ("SDR", "E1D"), "E1D": ("PDR", "UDR"), "PDR": ("PDR", "E2D"), "E2D": ("SDR", "UDR"),
            "UDR": ("RTI", "SDS"), "SIS": ("CIR", "TLR"), "CIR": ("SIR", "E1I"), "SIR": ("SIR", "E1I"),
            "E1I": ("PIR", "UIR"), "PIR": ("PIR", "E2I"), "E2I": ("SIR", "UIR"), "UIR": ("RTI", "SDS")}

    def __init__(self, dut):
        self.dut = dut
        self.state = "TLR"
        self.ir, self.user = 1, 0
        self.sr, self.n = 0, 0
        self.tdo = 1
        self.last_tck = 0
        self.history = []
        cocotb.start_soon(self._run())

    async def _run(self):
        while True:
            await RisingEdge(self.dut.clk)
            out, oe = int(self.dut.uio_out.value), int(self.dut.uio_oe.value)
            tck = (out >> 2) & (oe >> 2) & 1
            if tck and not self.last_tck:
                self.rise(out & 1, (out >> 1) & 1)
            elif self.last_tck and not tck:
                self.tdo = self.sr & 1 if self.state in ("SDR", "SIR") else 1
            self.last_tck = tck
            set_in(self.dut, 8, self.tdo << 3)

    def dr_len(self):
        return {1: 32, 8: 32}.get(self.ir, 1)

    def rise(self, tdi, tms):
        st = self.state
        if st in ("SDR", "SIR"):
            self.sr = (self.sr >> 1) | (tdi << (self.n - 1))
        nxt = self.NEXT[st][tms]
        if nxt == "CDR":
            self.n = self.dr_len()
            self.sr = {1: self.IDCODE, 8: self.user}.get(self.ir, 0)
        elif nxt == "CIR":
            self.n, self.sr = 4, 0b0001
        elif nxt == "UDR" and self.ir == 8:
            self.user = self.sr
        elif nxt == "UIR":
            self.ir = self.sr & 0xF
        elif nxt == "TLR":
            self.ir = 1
        if nxt != st:
            self.history.append(nxt)
        self.state = nxt


class JtagHost:
    def __init__(self, host, lab):
        self.host, self.lab = host, lab

    async def clocks(self, pairs):
        """pairs = [(tdi, tms), ...]; returns the TDO bit sampled in each clock."""
        tdo = []
        for i in range(0, len(pairs), 256):
            chunk = pairs[i:i + 256]
            await self.host.push(self.lab["shift"] | (len(chunk) - 1) << 8)
            bits = [b for tdi, tms in chunk for b in (tdi, tms)]
            for j in range(0, len(bits), 16):
                await self.host.push(sum(b << k for k, b in enumerate(bits[j:j + 16])))
            words = [await self.host.pop(timeout=20000) for _ in range(len(chunk) // 16 + 1)]
            for w in words[:-1]:
                tdo += [(w >> k) & 1 for k in range(16)]
            rest = len(chunk) % 16
            tdo += [(words[-1] >> (16 - rest + k)) & 1 for k in range(rest)]
        return tdo

    async def scan(self, ir, bits_in, n):
        """From Run-Test/Idle: Shift-IR or Shift-DR with n bits (LSB first), back to Run-Test/Idle."""
        head = [(0, 1), (0, 1), (0, 0), (0, 0)] if ir else [(0, 1), (0, 0), (0, 0)]
        body = [((bits_in >> k) & 1, 1 if k == n - 1 else 0) for k in range(n)]
        tdo = await self.clocks(head + body + [(0, 1), (0, 0)])
        out = tdo[len(head):len(head) + n]
        return sum(b << k for k, b in enumerate(out))


@cocotb.test()
async def test_jtag_tap(dut):
    """JTAG host firmware against a 1149.1 TAP model: reset, IDCODE, IR scan to USER, DR write/read back,
    BYPASS (1-bit delay), and the TAP walked through the expected states."""
    host = await reset(dut)
    tap = JtagTap(dut)
    prog = fw("jtag.pe")
    await host.load(prog)
    await host.cfg(CFG_CLKDIV, 8)
    await host.cfg(CFG_PINCTRL, pinctrl(out_base=0, set_base=0, in_base=3, side_base=2, side_n=1))
    await host.cfg(CFG_PINCTRL2, 2 | 3 << 4)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=1, in_right=1, autopull=1, autopush=1, pull_th=16, push_th=16))
    await host.cfg(CFG_EXECCTRL, prog.execctrl())
    await host.run()
    j = JtagHost(host, prog.labels)
    await host.push(prog.labels["init"])
    await j.clocks([(0, 1)] * 5 + [(0, 0)])
    assert tap.state == "RTI", tap.state
    assert await j.scan(False, 0, 32) == JtagTap.IDCODE
    assert await j.scan(True, 0x8, 4) & 0b11 == 0b01, "IR capture pattern"
    assert tap.ir == 8
    await j.scan(False, 0xCAFEF00D, 32)
    assert tap.user == 0xCAFEF00D
    assert await j.scan(False, 0x12345678, 32) == 0xCAFEF00D, "read back"
    await j.scan(True, 0xF, 4)
    got = await j.scan(False, 0b1011001110, 10)
    assert got == (0b1011001110 << 1) & 0x3FF, f"bypass delays by one bit: {got:#x}"
    assert tap.history[:4] == ["RTI", "SDS", "CDR", "SDR"]


class Ps2Keyboard:
    """PS/2 keyboard on CLK = GPIO0, DATA = GPIO1 (open drain, pulled up). It clocks every bit at 16.7 kHz.
    Device to host: data changes while CLK is high, the host reads it while CLK is low. Host to device:
    after the host holds CLK low (>= 100 us), pulls DATA low and releases CLK, the keyboard clocks in 8 data
    bits, parity and stop (sampling with CLK high), then acknowledges by pulling DATA low for one clock.
    It answers 0xFF (reset) with FA AA and 0xED (LEDs) with FA, then the LED byte with FA."""

    HALF = int(30 * 62.5)           # 30 us half period: 16.7 kHz

    def __init__(self, dut):
        self.dut = dut
        self.clk_low = self.data_low = False
        self.received, self.errors = [], []
        self.leds = None
        self.expect_leds = False
        self.outq = []
        cocotb.start_soon(self._wire())
        cocotb.start_soon(self._run())

    def chip(self):
        return int(self.dut.uio_oe.value)

    def clk(self):
        return 0 if (self.chip() & 1 or self.clk_low) else 1

    def data(self):
        return 0 if (self.chip() & 2 or self.data_low) else 1

    async def _wire(self):
        while True:
            await RisingEdge(self.dut.clk)
            set_in(self.dut, 3, self.clk() | self.data() << 1)

    async def wait_us(self, us):
        """Idle gap between frames; ends early if the host starts pulling CLK low."""
        for _ in range(int(us * 62.5)):
            if self.chip() & 1:
                return
            await RisingEdge(self.dut.clk)

    async def _run(self):
        while True:
            # host request to send: CLK held low by the host for >= 100 us
            low = 0
            while self.chip() & 1:
                await RisingEdge(self.dut.clk)
                low += 1
            if low:
                if low < 100 * 62:
                    self.errors.append(f"inhibit too short: {low / 62.5:.0f} us")
                if self.data() == 0:
                    await self.receive()
                continue
            if self.outq:
                await self.send(self.outq.pop(0))
                await self.wait_us(200)
            else:
                await RisingEdge(self.dut.clk)

    async def send(self, byte):
        bits = [0] + [(byte >> i) & 1 for i in range(8)] + [1 ^ (bin(byte).count("1") & 1), 1]
        for b in bits:
            self.data_low = (b == 0)
            await ClockCycles(self.dut.clk, self.HALF // 2)
            self.clk_low = True
            await ClockCycles(self.dut.clk, self.HALF)
            self.clk_low = False
            await ClockCycles(self.dut.clk, self.HALF // 2)
        self.data_low = False

    async def receive(self):
        bits = []
        for _ in range(10):
            self.clk_low = True
            await ClockCycles(self.dut.clk, self.HALF)
            self.clk_low = False
            await ClockCycles(self.dut.clk, self.HALF // 2)
            bits.append(self.data())
            await ClockCycles(self.dut.clk, self.HALF // 2)
        data = sum(b << i for i, b in enumerate(bits[:8]))
        if (bin(data).count("1") + bits[8]) & 1 != 1:
            self.errors.append("parity")
        if bits[9] != 1:
            self.errors.append("stop")
        self.data_low = True                       # ack
        self.clk_low = True
        await ClockCycles(self.dut.clk, self.HALF)
        self.clk_low = False
        await ClockCycles(self.dut.clk, self.HALF // 2)
        self.data_low = False
        self.received.append(data)
        if self.expect_leds:
            self.leds, self.expect_leds = data, False
            self.outq.append(0xFA)
        elif data == 0xFF:
            self.outq += [0xFA, 0xAA]
        elif data == 0xED:
            self.expect_leds = True
            self.outq.append(0xFA)
        await self.wait_us(100)


def ps2_send_word(byte):
    bits = [(byte >> i) & 1 for i in range(8)] + [1 ^ (bin(byte).count("1") & 1)]
    return sum((b ^ 1) << i for i, b in enumerate(bits))


async def ps2_frame(host):
    w = await host.pop(timeout=2000)
    assert w & 0x1F == 0, f"expected a frame, got {w:#06x}"
    f = w >> 5
    assert f & 1 == 0 and f >> 10 == 1, f"start/stop {f:#x}"
    data = (f >> 1) & 0xFF
    assert (bin(data).count("1") + (f >> 9 & 1)) & 1 == 1, "odd parity"
    return data


@cocotb.test()
async def test_ps2_keyboard(dut):
    """PS/2 host firmware with a keyboard model: device-clocked receive of make/break codes, host-to-device
    commands (reset, set LEDs) with the inhibit/request-to-send sequence and the device's ack."""
    host = await reset(dut)
    kb = Ps2Keyboard(dut)
    prog = fw("ps2.pe")
    await host.load(prog)
    await host.cfg(CFG_CLKDIV, 62)
    await host.cfg(CFG_PINCTRL, pinctrl(out_base=1, set_base=0, in_base=1))
    await host.cfg(CFG_PINCTRL2, 1 | 2 << 4 | 0 << 8)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=1, in_right=1, autopull=1, pull_th=16))
    await host.cfg(CFG_EXECCTRL, prog.execctrl())
    await host.run()
    await ClockCycles(dut.clk, 2000)
    kb.outq.append(0x1C)
    assert await ps2_frame(host) == 0x1C, "make code for A"
    for cmd, replies in ((0xFF, [0xFA, 0xAA]), (0xED, [0xFA]), (0x05, [0xFA])):
        await host.push(ps2_send_word(cmd))
        assert await host.pop(timeout=2000) == 0x7FFF, f"keyboard acked {cmd:#x}"
        for r in replies:
            assert await ps2_frame(host) == r
    assert kb.leds == 0x05, "scroll + caps lock LEDs"
    kb.outq += [0xF0, 0x1C]
    assert [await ps2_frame(host), await ps2_frame(host)] == [0xF0, 0x1C], "break code"
    assert kb.received == [0xFF, 0xED, 0x05]
    assert not kb.errors, kb.errors


def lin_pid(ident):
    b = [(ident >> i) & 1 for i in range(6)]
    p0 = b[0] ^ b[1] ^ b[2] ^ b[4]
    p1 = 1 ^ (b[1] ^ b[3] ^ b[4] ^ b[5])
    return ident | p0 << 6 | p1 << 7


def lin_checksum(data, pid=None):
    """Enhanced checksum (LIN 2.x) over PID + data; classic (pid=None) over data only."""
    s = 0
    for v in ([pid] if pid is not None else []) + list(data):
        s += v
        if s > 0xFF:
            s -= 0xFF
    return ~s & 0xFF


class LinResponder:
    """LIN responder on the bus (wired AND of the chip's TX = GPIO0 and its own TX); the chip's RX = GPIO1
    sees the bus. Publishes a response for some IDs, subscribes to others; checks break, sync, PID parity
    and checksums (classic for diagnostic IDs 0x3C/0x3D)."""

    def __init__(self, dut, bit_clocks, publish, subscribe):
        self.dut, self.bit = dut, bit_clocks
        self.publish, self.subscribe = publish, subscribe
        self.tx = 1
        self.got, self.errors, self.headers = {}, [], []
        cocotb.start_soon(self._wire())
        cocotb.start_soon(self._run())

    def chip_tx(self):
        oe, out = int(self.dut.uio_oe.value), int(self.dut.uio_out.value)
        return out & 1 if oe & 1 else 1

    def bus(self):
        return self.chip_tx() & self.tx

    async def _wire(self):
        while True:
            await RisingEdge(self.dut.clk)
            set_in(self.dut, 2, self.bus() << 1)

    async def read_byte(self, timeout=None):
        n = 0
        while self.bus() == 1:
            await RisingEdge(self.dut.clk)
            n += 1
            if timeout and n > timeout:
                return None
        await ClockCycles(self.dut.clk, self.bit * 3 // 2)
        v = 0
        for i in range(8):
            v |= self.bus() << i
            await ClockCycles(self.dut.clk, self.bit)
        if self.bus() != 1:
            self.errors.append("framing")
        await ClockCycles(self.dut.clk, self.bit // 2)
        return v

    async def send_byte(self, v):
        for b in [0] + [(v >> i) & 1 for i in range(8)] + [1]:
            self.tx = b
            await ClockCycles(self.dut.clk, self.bit)
        self.tx = 1

    async def _run(self):
        while True:
            while self.bus() == 1:
                await RisingEdge(self.dut.clk)
            low = 0
            while self.bus() == 0:
                await RisingEdge(self.dut.clk)
                low += 1
            if low < 11 * self.bit:
                continue                                  # not a break
            if await self.read_byte() != 0x55:
                self.errors.append("sync")
                continue
            pid = await self.read_byte()
            ident = pid & 0x3F
            if lin_pid(ident) != pid:
                self.errors.append(f"PID parity {pid:#x}")
                continue
            self.headers.append(ident)
            enh = pid if ident < 0x3C else None
            if ident in self.publish:
                await ClockCycles(self.dut.clk, self.bit * 2)  # response space
                data = self.publish[ident]
                for v in data + [lin_checksum(data, enh)]:
                    await self.send_byte(v)
                    await ClockCycles(self.dut.clk, self.bit)  # inter-byte space
            elif ident in self.subscribe:
                n = self.subscribe[ident]
                vals = [await self.read_byte(timeout=self.bit * 40) for _ in range(n + 1)]
                if None in vals:
                    self.errors.append(f"response for {ident:#x} timed out")
                    continue
                if lin_checksum(vals[:n], enh) != vals[n]:
                    self.errors.append(f"checksum for {ident:#x}")
                self.got[ident] = vals[:n]


@cocotb.test()
async def test_lin_commander(dut):
    """LIN commander firmware with a responder: a header it answers (enhanced checksum), a frame the
    commander publishes, and a diagnostic frame with the classic checksum."""
    host = await reset(dut)
    bit = 3255                                            # 19200 baud at 62.5 MHz
    node = LinResponder(dut, bit, publish={0x10: [0x11, 0x22, 0x33, 0x44]}, subscribe={0x20: 2, 0x3C: 8})
    prog = fw("lin.pe")
    await host.load(prog)
    await host.cfg(CFG_CLKDIV, bit // 5)
    await host.cfg(CFG_PINCTRL, pinctrl(out_base=0, set_base=0, in_base=1))
    await host.cfg(CFG_PINCTRL2, 1 | 1 << 4)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=1, in_right=1))
    await host.cfg(CFG_EXECCTRL, prog.execctrl())
    await host.run()
    lab = prog.labels

    async def header(ident, extra):
        for w in [lab["brk"], lab["tx"] | 0x55 << 8, lab["tx"] | lin_pid(ident) << 8] + extra:
            await host.push(w)

    await header(0x10, [lab["rx"] | 4 << 8])
    resp = [(await host.pop(timeout=4000)) >> 8 for _ in range(5)]
    assert resp[:4] == [0x11, 0x22, 0x33, 0x44]
    assert resp[4] == lin_checksum(resp[:4], lin_pid(0x10)), "enhanced checksum"
    data = [0xAB, 0xCD]
    await header(0x20, [lab["tx"] | v << 8 for v in data + [lin_checksum(data, lin_pid(0x20))]])
    diag = [0x7F, 0x06, 0xB2, 0x00, 0xFF, 0x7F, 0xFF, 0xFF]
    await header(0x3C, [])
    for v in diag + [lin_checksum(diag)]:
        await host.push(lab["tx"] | v << 8)
    await ClockCycles(dut.clk, bit * 120)
    assert node.got == {0x20: data, 0x3C: diag}, node.got
    assert node.headers == [0x10, 0x20, 0x3C]
    assert not node.errors, node.errors


class DaliGear:
    """DALI control gear on the bus (wired AND of the chip's TX = GPIO0 and its own pull-down); the chip's
    RX = GPIO1 sees the bus. Decodes forward frames (start, 16 bits MSB first, Manchester 1 = low-high,
    stop >= 2 bits), and answers queries with a backward frame (start, 8 bits, stop) 9 Te later, on a
    clock `skew` times slower than nominal to exercise the controller's resync. Handles broadcast direct
    arc power (0xFE, level), RECALL MAX (0xFF 0x05, no reply), QUERY STATUS (0x90) and QUERY ACTUAL LEVEL (0xA0)."""

    def __init__(self, dut, bit, skew=1.06):
        self.dut, self.bit, self.skew = dut, bit, skew
        self.low = False
        self.level, self.frames, self.errors = 0, [], []
        cocotb.start_soon(self._wire())
        cocotb.start_soon(self._run())

    def chip_tx(self):
        oe, out = int(self.dut.uio_oe.value), int(self.dut.uio_out.value)
        return out & 1 if oe & 1 else 1

    def bus(self):
        return 0 if (self.low or not self.chip_tx()) else 1

    async def _wire(self):
        while True:
            await RisingEdge(self.dut.clk)
            set_in(self.dut, 2, self.bus() << 1)

    async def _run(self):
        b = self.bit
        while True:
            while self.bus() == 1:
                await RisingEdge(self.dut.clk)
            halves = []
            await ClockCycles(self.dut.clk, b // 4)
            for _ in range(17):
                halves.append(self.bus())
                await ClockCycles(self.dut.clk, b // 2)
                halves.append(self.bus())
                await ClockCycles(self.dut.clk, b // 2)
            bits = []
            for i in range(17):
                h1, h2 = halves[2 * i], halves[2 * i + 1]
                if h1 == h2:
                    self.errors.append(f"bit {i} not Manchester")
                bits.append(h2)
            for _ in range(2 * b // 4):
                if self.bus() == 0:
                    self.errors.append("stop bits")
                    break
                await RisingEdge(self.dut.clk)
            if bits[0] != 1:
                self.errors.append("start bit")
            frame = sum(v << (15 - i) for i, v in enumerate(bits[1:]))
            self.frames.append(frame)
            reply = self.handle(frame >> 8, frame & 0xFF)
            if reply is not None:
                await ClockCycles(self.dut.clk, 9 * b // 2)
                await self.send(reply)

    def handle(self, addr, data):
        if addr == 0xFE:
            self.level = data
        elif addr == 0xFF and data == 0x05:
            self.level = 0xFE
        elif addr == 0xFF and data == 0x90:
            return 0x04 if self.level else 0x00
        elif addr == 0xFF and data == 0xA0:
            return self.level
        return None

    async def send(self, v):
        half = int(self.bit * self.skew) // 2
        for bit in [1] + [(v >> (7 - i)) & 1 for i in range(8)]:
            self.low = bit == 1
            await ClockCycles(self.dut.clk, half)
            self.low = bit == 0
            await ClockCycles(self.dut.clk, half)
        self.low = False


@cocotb.test()
async def test_dali_controller(dut):
    """DALI controller firmware (run 10x faster than 1200 baud to keep the simulation short) with a control
    gear model: arc power, queries answered by backward frames on a 6% slow clock, and a command with no reply
    (the receive times out)."""
    host = await reset(dut)
    bit = 5208                                          # 1200 baud x 10 at 62.5 MHz
    gear = DaliGear(dut, bit)
    prog = fw("dali.pe")
    await host.load(prog)
    await host.cfg(CFG_CLKDIV, bit // 16)
    await host.cfg(CFG_PINCTRL, pinctrl(set_base=0, in_base=1))
    await host.cfg(CFG_PINCTRL2, 1 << 4 | 1 << 8)
    await host.cfg(CFG_SHIFTCTRL, shiftctrl(out_right=0, in_right=0))
    await host.cfg(CFG_EXECCTRL, prog.execctrl())
    await host.run()
    lab = prog.labels

    async def fwd(frame, answer=False):
        await host.push(lab["fwd"] << 8)
        await host.push(frame)
        if answer:
            await host.push(lab["rx"] << 8 | 120)
            return await host.pop(timeout=4000)
        await ClockCycles(dut.clk, 22 * bit)
        return None

    await fwd(0xFE80)
    assert gear.level == 0x80
    assert await fwd(0xFFA0, True) == 0x80, "QUERY ACTUAL LEVEL"
    assert await fwd(0xFF90, True) == 0x04, "QUERY STATUS: lamp on"
    assert await fwd(0xFF05, True) == 0xFFFF, "RECALL MAX has no backward frame"
    assert gear.level == 0xFE
    assert await fwd(0xFFA0, True) == 0xFE
    assert gear.frames == [0xFE80, 0xFFA0, 0xFF90, 0xFF05, 0xFFA0]
    assert not gear.errors, gear.errors


@cocotb.test()
async def test_usb_fs_rx_lanes_2_3(dut):
    """Clock recovery works on every lane: full-speed USB receive on lanes 2 and 3 (sender 0.8% off)."""
    host = Host(dut, half=4)
    await reset(dut)
    set_in(dut, 3, 1)
    for lane in (2, 3):
        await usb_fs_rx_setup(host, lane=lane)
        rx = cocotb.start_soon(usb_receive(host, lane=lane))
        await usb_drive_schedule(dut, PID_DATA0, [0x7E, 0xFF, 0x3F], [5] * 12 + [6] + [5] * 12)
        got, crc = await rx
        assert got == usb_packet_bytes(PID_DATA0, [0x7E, 0xFF, 0x3F]), f"lane {lane}: {[hex(b) for b in got]}"
        assert crc == 0x800D, f"lane {lane}: CRC residue {crc:#06x}"
        await host.halt(lane)
        await ClockCycles(dut.clk, 40)
