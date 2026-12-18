# SPDX-FileCopyrightText: © 2024 Tiny Tapeout
# SPDX-License-Identifier: Apache-2.0

import os
import random
import sys

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, RisingEdge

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


class Host:
    def __init__(self, dut):
        self.dut = dut

    def _set(self, cs, sck, mosi):
        self.dut.ui_in.value = cs | sck << 1 | mosi << 2

    def _miso(self):
        return (int(self.dut.uo_out.value) >> 7) & 1

    async def xfer(self, data):
        clk = self.dut.clk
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

    async def load(self, prog):
        for i, w in enumerate(prog.words):
            await self.xfer([0x10, prog.origin + i, w >> 8, w & 0xFF])

    async def cfg(self, reg, val):
        await self.xfer([0x20, reg, val >> 8, val & 0xFF])

    async def run(self):
        await self.xfer([0x30])

    async def halt(self):
        await self.xfer([0x31])

    async def restart(self):
        await self.xfer([0x32])

    async def restart_at(self, addr):
        await self.xfer([0x33, addr])

    async def status(self):
        return (await self.xfer([0x60, 0, 0, 0]))[3]

    async def push(self, v):
        while (await self.status()) & ST_TXF:
            pass
        await self.xfer([0x40, (v >> 8) & 0xFF, v & 0xFF])

    async def pop(self, timeout=200):
        for _ in range(timeout):
            if not (await self.status()) & ST_RXE:
                r = await self.xfer([0x50, 0, 0, 0, 0])
                return r[3] << 8 | r[4]
        raise AssertionError("RX FIFO stayed empty")

    async def sram_write(self, a, v):
        await self.xfer([0x70, a, v >> 8, v & 0xFF])

    async def sram_read(self, a):
        r = await self.xfer([0x71, a, 0, 0, 0])
        return r[3] << 8 | r[4]


async def reset(dut):
    cocotb.start_soon(Clock(dut.clk, 16, unit="ns").start())
    dut.ena.value = 1
    dut.ui_in.value = 1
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
    dut.uio_in.value = bits[0] << miso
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
            dut.uio_in.value = cur << miso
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
