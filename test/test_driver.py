# SPDX-License-Identifier: Apache-2.0
"""Runs the real host driver (host/protoemu.py) against the RTL.

The driver is ordinary blocking Python, as it is on the RP2350. cocotb's bridge runs it in a
thread, and every SPI frame it sends goes through the simulated host port of the chip.
"""

import os
import random
import sys

import cocotb
from cocotb.task import bridge, resume
from cocotb.triggers import ClockCycles

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "host"))
sys.path.insert(0, os.path.join(HERE, "..", "tools"))
import test as T  # noqa: E402
import protoemu as pe  # noqa: E402
import build_images  # noqa: E402

IMAGES = build_images.build()


class SimTransport:
    def __init__(self, host):
        self._xfer = resume(host.xfer)

    def xfer(self, data):
        return self._xfer(list(data))


async def driver(dut):
    await T.reset(dut)
    host = T.Host(dut, half=4)
    return pe.ProtoEmu(SimTransport(host))


@cocotb.test()
async def test_driver_uart_spi_i2c_at_once(dut):
    emu = await driver(dut)
    spi_seen = []
    spi_resp = [0x9F, 0x01, 0x02, 0x03]
    cocotb.start_soon(T.spi_target_model(dut, spi_resp, spi_seen))
    target = T.I2CTarget(dut, sda_pin=4)
    cocotb.start_soon(target.run())

    @bridge
    def setup():
        uart = pe.Uart(emu, IMAGES, lane=0, tx=0, baud=115200)
        spi = pe.SpiController(emu, IMAGES, lane=1, sck=1, miso=3, clkdiv=8)
        i2c = pe.I2CController(emu, IMAGES, lane=2, sda=4, clkdiv=15)
        return uart, spi, i2c

    uart, spi, i2c = await setup()
    assert abs(uart.baud - 115200) / 115200 < 0.005
    await ClockCycles(dut.clk, 4 * 65)
    msg = list(b"OK!")
    got = []

    async def rx():
        for _ in msg:
            got.append(await T.uart_recv(dut, 65 * 8))

    rx_task = cocotb.start_soon(rx())

    @bridge
    def traffic():
        uart.write(msg)
        spi_rx = spi.transfer([0x9F, 0x00, 0x00, 0x00])
        ok = i2c.write_regs(0x50, 0x08, [0x11, 0x22, 0x33])
        back = i2c.read_regs(0x50, 0x08, 3)
        present = i2c.probe(0x50), i2c.probe(0x23)
        return spi_rx, ok, back, present

    spi_rx, ok, back, present = await traffic()
    await rx_task
    assert got == msg, f"UART {got}"
    assert spi_seen == [0x9F, 0, 0, 0] and spi_rx == spi_resp, f"SPI saw {spi_seen}, read {spi_rx}"
    assert ok and back == [0x11, 0x22, 0x33], f"I2C ok={ok} read {back}"
    assert present == (True, False), f"I2C probe {present}"


@cocotb.test()
async def test_driver_usb_ls(dut):
    emu = await driver(dut)
    cocotb.start_soon(T.usb_bus(dut))
    random.seed(9)
    packets = [(pe.USB_PID_DATA0, bytes(random.randrange(256) for _ in range(8))),
               (pe.USB_PID_ACK, None), (pe.USB_PID_DATA1, b"")]

    @bridge
    def run():
        usb = pe.UsbLs(emu, IMAGES, tx_lane=0, rx_lane=1, dm=0, clk_hz=60000000)
        out = []
        for pid, data in packets:
            usb.send(pid, data)
            out.append(usb.receive())
        return out

    results = await run()
    for (pid, data), (got, crc_ok) in zip(packets, results):
        assert got == T.usb_packet_bytes(pid, None if data is None else list(data)), f"{[hex(b) for b in got]}"
        assert crc_ok is (None if data is None else True), f"crc_ok {crc_ok} for pid {pid:#x}"


@cocotb.test()
async def test_driver_load_verify_and_errors(dut):
    emu = await driver(dut)

    @bridge
    def run():
        emu.load(IMAGES["usb_ls_tx"], lane=3, verify=True)
        errors = []
        try:
            emu.status(lane=4)
        except pe.ProtoEmuError as e:
            errors.append(str(e))
        try:
            pe.UsbLs(emu, IMAGES, clk_hz=50000000)
        except pe.ProtoEmuError as e:
            errors.append(str(e))
        empty = emu.try_pop(lane=3)
        return errors, empty

    errors, empty = await run()
    assert len(errors) == 2, errors
    assert empty is None


class SimFastPort:
    """Stands in for FastPortPio: same push_words / pop_word interface, PIO timing from test.FastPort."""

    def __init__(self, dut):
        self.fp = T.FastPort(dut)
        self.push_words = resume(self._push)
        self.pop_word = resume(self.fp.pop)

    async def _push(self, words):
        for w in words:
            await self.fp.push(w)


@cocotb.test()
async def test_driver_ethernet_full_frames_over_fast_port(dut):
    """Ethernet10 with the fast port: a 64-byte frame out at line rate, a 64-byte frame in with its FCS checked."""
    emu = await driver(dut)
    T.set_in(dut, 4, 0)
    fast = SimFastPort(dut)

    @bridge
    def setup():
        return pe.Ethernet10(emu, IMAGES, tx_lane=0, rx_lane=1, td=0, rd=2, fast=fast)

    eth = await setup()
    random.seed(1500)
    frame = [random.randrange(256) for _ in range(64)]
    want = T.manchester_halves(T.ETH_PREAMBLE + frame + list(T.eth_fcs(frame)))

    async def capture():
        while T.pin(dut, 0) == 0:
            await ClockCycles(dut.clk, 1)
        trace = []
        for _ in range(len(want) * 3):
            trace.append(T.pin(dut, 0))
            await ClockCycles(dut.clk, 1)
        return trace

    cap = cocotb.start_soon(capture())

    @bridge
    def send():
        eth.send(frame)

    await send()
    trace = await cap
    got = [0] + [trace[(k - 1) * 3 + 1] for k in range(1, len(want))]
    assert got == want, f"first wrong half-bit {next(i for i in range(len(want)) if got[i] != want[i])}"

    rx_frame = [random.randrange(256) for _ in range(64)]
    full = rx_frame + list(T.eth_fcs(rx_frame))

    @bridge
    def receive():
        return eth.receive()

    rx = cocotb.start_soon(receive())
    await ClockCycles(dut.clk, 200)
    halves = T.manchester_halves(T.ETH_PREAMBLE + full)
    for h in halves:
        T.set_in(dut, 4, h << 2)
        await T.Timer(50, unit="ns")
    T.set_in(dut, 4, 0)
    got_rx, ok = await rx
    assert got_rx == full and ok, f"{len(got_rx)} bytes, fcs_ok={ok}"
