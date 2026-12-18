# SPDX-FileCopyrightText: © 2024 Tiny Tapeout
# SPDX-License-Identifier: Apache-2.0

import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles

CLKS_PER_BIT = 521


def tx(dut):
    return int(dut.uo_out.value) & 1


def busy(dut):
    return (int(dut.uo_out.value) >> 1) & 1


async def reset(dut):
    clock = Clock(dut.clk, 16, unit="ns")
    cocotb.start_soon(clock.start())
    dut.ena.value = 1
    dut.ui_in.value = 0
    dut.uio_in.value = 0
    dut.rst_n.value = 0
    await ClockCycles(dut.clk, 10)
    dut.rst_n.value = 1
    await ClockCycles(dut.clk, 10)


async def pulse(dut, pin, byte):
    dut.ui_in.value = byte
    dut.uio_in.value = 1 << pin
    await ClockCycles(dut.clk, 4)
    dut.uio_in.value = 0
    await ClockCycles(dut.clk, 4)


async def uart_send(dut, byte):
    await pulse(dut, 0, byte)


async def uart_recv(dut):
    while tx(dut) == 1:
        await ClockCycles(dut.clk, 1)
    await ClockCycles(dut.clk, CLKS_PER_BIT // 2)
    assert tx(dut) == 0, "bad start bit"
    byte = 0
    for i in range(8):
        await ClockCycles(dut.clk, CLKS_PER_BIT)
        byte |= tx(dut) << i
    await ClockCycles(dut.clk, CLKS_PER_BIT)
    assert tx(dut) == 1, "bad stop bit"
    return byte


@cocotb.test()
async def test_idle(dut):
    await reset(dut)
    assert tx(dut) == 1
    assert busy(dut) == 0


@cocotb.test()
async def test_uart_bytes(dut):
    await reset(dut)
    random.seed(1)
    values = [0x55, 0xA5, 0x00, 0xFF] + [random.randrange(256) for _ in range(6)]
    for v in values:
        rx = cocotb.start_soon(uart_recv(dut))
        await uart_send(dut, v)
        got = await rx
        assert got == v, f"sent {v:#04x}, got {got:#04x}"
        while busy(dut):
            await ClockCycles(dut.clk, 1)
        dut._log.info(f"ok {v:#04x}")


async def play_and_check(dut, msg):
    for b in msg:
        await pulse(dut, 1, b)
    got = []

    async def rx_all():
        for _ in msg:
            got.append(await uart_recv(dut))

    rx = cocotb.start_soon(rx_all())
    await pulse(dut, 2, 0)
    await rx
    assert bytes(got) == msg, f"expected {msg!r}, got {bytes(got)!r}"
    while busy(dut):
        await ClockCycles(dut.clk, 1)


@cocotb.test()
async def test_sram_play(dut):
    await reset(dut)
    await play_and_check(dut, b"Hello")
    await ClockCycles(dut.clk, 50)
    assert tx(dut) == 1 and busy(dut) == 0


@cocotb.test()
async def test_sram_random(dut):
    await reset(dut)
    random.seed(2)
    msg = bytes(random.randrange(256) for _ in range(12))
    await play_and_check(dut, msg)
